# -*- coding: utf-8 -*-
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from robot_side import job_supervisor as supervisor_module
from robot_side.job_supervisor import (
    JobSupervisorCore,
    _spawn_with_posix_detached_log_pump,
    parse_proc_stat_start_ticks,
)


def _write_dummy_worker_script(script_path):
    # type: (Path) -> Path
    script_path.write_text(
        "\n".join(
            [
                "import sys",
                "import time",
                "mode = sys.argv[1] if len(sys.argv) > 1 else 'sleep'",
                "if mode == 'spam_logs':",
                "    line = 'X' * 120",
                "    for idx in range(40):",
                "        print('{:03d}:{}'.format(idx, line), flush=True)",
                "    print('SPAM_DONE', flush=True)",
                "    time.sleep(10.0)",
                "elif mode == 'exit_fast':",
                "    print('FAST_EXIT', flush=True)",
                "    sys.exit(2)",
                "else:",
                "    print('WORKER_READY', flush=True)",
                "    time.sleep(20.0)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return script_path


def _wait_until(predicate, timeout_sec=3.0, poll_sec=0.03):
    # type: (Any, float, float) -> bool
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(poll_sec)
    return bool(predicate())


@pytest.mark.parametrize("candidate,directory,allowed", [
    ("root", False, False), ("root", True, True),
    ("root/file", False, True), ("outside/file", False, False),
    ("root-suffix/file", False, False),
])
def test_start_job_enforces_resolved_path_containment(tmp_path, candidate, directory, allowed):
    marker = tmp_path / "spawned"
    sup = JobSupervisorCore(str(tmp_path / "state"))
    kwargs = dict(job_id="checked", role="controller", stop_policy="SIGINT_THEN_TERM",
                  argv=[sys.executable, "-c", "open({!r}, 'w').close()".format(str(marker))],
                  cwd=str(tmp_path), env={}, path_checks=[dict(
                      root=str(tmp_path / "root"), path=str(tmp_path / candidate), directory=directory)])
    if not allowed:
        with pytest.raises(ValueError, match="Resolved robot path escapes declared root"):
            sup.start_job(**kwargs)
        assert not marker.exists() and not (tmp_path / "state/jobs/checked.json").exists()
    else:
        sup.start_job(**kwargs)
        assert _wait_until(marker.exists)
        assert _wait_until(lambda: sup.reconcile_jobs()["checked"]["state"] == "EXITED")


def test_start_job_rejects_symlink_escape_before_spawn(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        os.symlink(str(outside), str(root / "link"), target_is_directory=True)
    except OSError as exc:
        pytest.skip("Symlink creation unavailable: {}".format(exc))
    sup = JobSupervisorCore(str(tmp_path / "state"))
    with pytest.raises(ValueError, match="Resolved robot path escapes declared root"):
        sup.start_job("escape", "controller", [sys.executable, "-c", "pass"],
                      str(tmp_path), {}, "SIGINT_THEN_TERM", path_checks=[dict(
                          root=str(root), path=str(root / "link/file"))])
    assert not (tmp_path / "state/jobs/escape.json").exists()


def test_cli_rejects_path_escape_before_spawning(tmp_path):
    marker = tmp_path / "spawned"
    payload = dict(
        action="start_job", state_dir=str(tmp_path / "state"), job_id="escape",
        role="controller", stop_policy="SIGINT_THEN_TERM", cwd=str(tmp_path), env={},
        argv=[sys.executable, "-c", "open({!r}, 'w').close()".format(str(marker))],
        path_checks=[dict(root=str(tmp_path / "root"), path=str(tmp_path / "elsewhere/file"))])
    proc = subprocess.run([sys.executable, supervisor_module.__file__],
                          input=json.dumps(payload).encode("utf-8"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
    result = json.loads(proc.stdout.decode("utf-8"))
    assert proc.returncode == 1 and not proc.stderr
    assert not result["ok"]
    assert "Resolved robot path escapes declared root" in result["error"]
    assert not marker.exists()


def test_resolved_symlink_target_is_checked_even_when_lexically_contained(tmp_path, monkeypatch):
    root, link = str(tmp_path / "root"), str(tmp_path / "root/link/file")
    realpath = os.path.realpath
    monkeypatch.setattr(supervisor_module.os.path, "realpath",
                        lambda path: str(tmp_path / "outside/file") if path == link else realpath(path))
    sup = JobSupervisorCore(str(tmp_path / "state"))
    with pytest.raises(ValueError, match="Resolved robot path escapes declared root"):
        sup.start_job("escape", "controller", [sys.executable, "-c", "pass"], str(tmp_path),
                      {}, "SIGINT_THEN_TERM", path_checks=[dict(root=root, path=link)])
    assert not (tmp_path / "state/jobs/escape.json").exists()


@pytest.mark.parametrize("poll_sec", [None, "0.05"])
def test_detached_recorder_autonomously_finalizes_on_disk_drop(tmp_path, monkeypatch, poll_sec):
    monkeypatch.delenv("JETAUTO_MONITOR_DISK_POLL_SEC", raising=False)
    worker = _write_cli_recorder(tmp_path / "recorder.py")
    worker.write_text(worker.read_text(encoding="utf-8").replace(
        "os.replace(bag + '.active', bag)", "time.sleep(0.2)\nos.replace(bag + '.active', bag)"),
        encoding="utf-8")
    bag, signals, polls = tmp_path / "disk.bag", tmp_path / "signals", tmp_path / "polls"
    repo_root = str(Path(__file__).resolve().parents[2])
    wrapper = tmp_path / "disk_wrapper.py"
    wrapper.write_text(
        "import os, signal, sys\nsys.path.insert(0, {!r})\nfrom robot_side import job_supervisor as m\n".format(repo_root)
        + "bag, signals, polls = {!r}, {!r}, {!r}\n".format(str(bag), str(signals), str(polls))
        + "def disk_free(path):\n"
        "    with open(polls, 'a') as fh:\n"
        "        fh.write(path + '|' + os.environ.get('JETAUTO_MONITOR_AUTO_STOP_MIB', '')\n"
        "                 + '|' + os.environ.get('JETAUTO_MONITOR_DISK_POLL_SEC', '') + '\\n')\n"
        "    with open(polls) as fh:\n"
        "        count = len(fh.readlines())\n"
        "    return 1279 if count > 1 and os.path.exists(bag + '.active') else 1280\n"
        "m.default_disk_free_mib = disk_free\n"
        "original_signal = os.killpg if os.name == 'posix' else os.kill\n"
        "def send_signal(pid, sig):\n"
        "    with open(signals, 'a') as fh:\n"
        "        fh.write(str(sig) + '\\n')\n"
        "    if os.name == 'posix':\n"
        "        original_signal(pid, sig)\n"
        "    else:\n"
        "        open(bag + '.release', 'w').close()\n"
        "if os.name == 'posix':\n"
        "    os.killpg = send_signal\n"
        "else:\n"
        "    os.kill = send_signal\n"
        "m.__file__ = __file__\nsys.exit(m.main())\n",
        encoding="utf-8")
    try:
        env = dict(JETAUTO_MONITOR_AUTO_STOP_MIB="0")
        if poll_sec is not None:
            env["JETAUTO_MONITOR_DISK_POLL_SEC"] = poll_sec
        started = _call_supervisor_cli(dict(
            action="start_job", state_dir=str(tmp_path / "state"), job_id="disk",
            role="recorder", stop_policy="SIGINT_ONLY", cwd=str(tmp_path),
            argv=[sys.executable, str(worker), str(bag), "0"],
            env=env),
            supervisor_script=wrapper)
        assert started["ok"]
        # No further supervisor invocation: the detached monitor owns the guard.
        assert _wait_until(bag.exists, timeout_sec=6), "detached recorder did not finalize on low disk"
        assert not (tmp_path / "disk.bag.active").exists()
        exit_path = tmp_path / "state/jobs/disk.exit.json"
        assert _wait_until(exit_path.exists)
        assert json.loads(exit_path.read_text(encoding="utf-8"))["exit_code"] == 0
        import signal
        expected = signal.SIGINT if os.name == "posix" else signal.CTRL_BREAK_EVENT
        assert signals.read_text().splitlines() == [str(expected)]
        poll_lines = polls.read_text().splitlines()
        assert len(poll_lines) >= 2  # Exactly 1280 MiB must not stop the recorder.
        assert all(line.endswith("|1280|" + (poll_sec or "2.0")) for line in poll_lines)
        assert all(line.startswith(str(tmp_path / "state/jobs")) for line in poll_lines)
    finally:
        (tmp_path / "disk.bag.release").write_text("release")


def test_nine_argument_exec_monitor_cli_without_disk_config_remains_supported(tmp_path, monkeypatch):
    monkeypatch.delenv("JETAUTO_MONITOR_AUTO_STOP_MIB", raising=False)
    exit_path = tmp_path / "worker.exit.json"
    child_executable = shutil.which("whoami")
    assert child_executable is not None
    argv = [sys.executable, supervisor_module.__file__, "--exec-monitor", str(exit_path),
            "boot", str(tmp_path / "worker.log"), "1024", "1", "--", child_executable]
    proc = subprocess.run(argv, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
    assert proc.returncode == 0 and not proc.stderr
    assert json.loads(proc.stdout.decode("utf-8"))["ok"]
    assert json.loads(exit_path.read_text(encoding="utf-8"))["exit_code"] == 0


def test_start_job_spawns_new_session_and_records_identity(tmp_path):
    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    sup = JobSupervisorCore(
        state_dir=str(tmp_path / "state"),
        boot_id_fn=lambda: "boot-alpha-001",
        disk_free_mib_fn=lambda: 4096.0,
    )

    with pytest.raises(ValueError):
        sup.start_job(
            "bad-recorder",
            "recorder",
            [sys.executable, str(worker)],
            str(tmp_path),
            {},
            "SIGINT_THEN_TERM",
        )

    rec = sup.start_job(
        job_id="rec-01",
        role="recorder",
        argv=[sys.executable, str(worker)],
        cwd=str(tmp_path),
        env={"PYTHONUNBUFFERED": "1"},
        stop_policy="SIGINT_ONLY",
    )
    try:
        assert rec["job_id"] == "rec-01"
        assert rec["boot_id"] == "boot-alpha-001"
        assert isinstance(rec["pid"], int) and rec["pid"] > 0
        assert isinstance(rec["pgid"], int) and rec["pgid"] > 0
        assert isinstance(rec["proc_start_ticks"], int) and rec["proc_start_ticks"] > 0
        assert rec["state"] == "RUNNING"

        persisted_path = tmp_path / "state" / "jobs" / "rec-01.json"
        assert persisted_path.is_file()
        persisted = json.loads(persisted_path.read_text(encoding="utf-8"))
        assert persisted["boot_id"] == "boot-alpha-001"
        assert persisted["pid"] == rec["pid"]
        assert persisted["pgid"] == rec["pgid"]
        assert persisted["proc_start_ticks"] == rec["proc_start_ticks"]
    finally:
        sup.stop_job("rec-01", estop=False)


def test_stop_job_estop_on_recorder_sends_sigint_only_and_never_sigkill(tmp_path):
    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    sent_signals = []  # type: List[Tuple[int, str]]
    held_procs = []  # type: List[Any]

    def fake_stubborn_signal(pgid, sig_name, proc=None):
        # type: (int, str, Any) -> None
        sent_signals.append((int(pgid), str(sig_name)))
        if proc is not None and proc not in held_procs:
            held_procs.append(proc)
        # Only actually terminate on SIGKILL so we prove whether SIGKILL is ever reached!
        if sig_name == "SIGKILL" and proc is not None and proc.poll() is None:
            proc.kill()

    sup = JobSupervisorCore(
        state_dir=str(tmp_path / "state"),
        boot_id_fn=lambda: "boot-01",
        disk_free_mib_fn=lambda: 4096.0,
    )
    # Use a dedicated supervisor with short timeouts and the stubborn signal observer
    sup_stubborn = JobSupervisorCore(
        state_dir=str(tmp_path / "state_stubborn"),
        boot_id_fn=lambda: "boot-01",
        disk_free_mib_fn=lambda: 4096.0,
        signal_fn=fake_stubborn_signal,
        sigint_only_timeout_sec=0.12,
        int_grace_sec=0.05,
        term_grace_sec=0.05,
    )
    rec = sup_stubborn.start_job(
        job_id="bag-rec",
        role="recorder",
        argv=[sys.executable, str(worker)],
        cwd=str(tmp_path),
        env={},
        stop_policy="SIGINT_ONLY",
    )
    ctrl = sup_stubborn.start_job(
        job_id="pd-ctrl",
        role="controller",
        argv=[sys.executable, str(worker)],
        cwd=str(tmp_path),
        env={},
        stop_policy="SIGINT_THEN_TERM",
    )
    try:
        stopped_rec = sup_stubborn.stop_job("bag-rec", estop=True)
        rec_sigs = [sig for (pg, sig) in sent_signals if pg == rec["pgid"]]
        assert rec_sigs == ["SIGINT"]
        assert "SIGKILL" not in rec_sigs
        assert "SIGTERM" not in rec_sigs
        assert stopped_rec["signals_sent"] == ["SIGINT"]

        # Contrast: SIGINT_THEN_TERM controller escalates SIGINT -> SIGTERM -> SIGKILL
        stopped_ctrl = sup_stubborn.stop_job("pd-ctrl", estop=True)
        ctrl_sigs = [sig for (pg, sig) in sent_signals if pg == ctrl["pgid"]]
        assert ctrl_sigs == ["SIGINT", "SIGTERM", "SIGKILL"]
        assert stopped_ctrl["state"] == "STOPPED"
    finally:
        for p in held_procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)
        # Also verify real default signal path stops recorder cleanly with zero SIGKILL
        real_rec = sup.start_job(
            job_id="bag-real",
            role="recorder",
            argv=[sys.executable, str(worker)],
            cwd=str(tmp_path),
            env={},
            stop_policy="SIGINT_ONLY",
        )
        assert real_rec["state"] == "RUNNING"
        real_stopped = sup.stop_job("bag-real", estop=True)
        assert real_stopped["signals_sent"] == ["SIGINT"]
        assert real_stopped["state"] == "STOPPED"


def test_reconcile_jobs_marks_mismatched_proc_start_ticks_stale_without_signaling(tmp_path):
    # Verify Linux /proc/<pid>/stat field 22 parser with tricky comm containing spaces & parens
    sample_stat = (
        "4242 (python3 (rosbag worker)) S 100 4242 4242 0 -1 4194304 "
        "120 0 1 0 15 4 0 0 20 0 3 0 987654321 12345678 500 18446744073709551615"
    )
    assert parse_proc_stat_start_ticks(sample_stat) == 987654321

    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    signaled = []  # type: List[Tuple[int, str]]

    def spy_signal(pgid, sig_name, proc=None):
        # type: (int, str, Any) -> None
        signaled.append((int(pgid), str(sig_name)))

    state_dir = tmp_path / "state"
    sup1 = JobSupervisorCore(
        state_dir=str(state_dir),
        boot_id_fn=lambda: "boot-live",
        disk_free_mib_fn=lambda: 4096.0,
    )
    rec = sup1.start_job(
        job_id="runner-1",
        role="model",
        argv=[sys.executable, str(worker)],
        cwd=str(tmp_path),
        env={},
        stop_policy="SIGINT_THEN_TERM",
    )
    try:
        # Matching boot_id + proc_start_ticks stays RUNNING
        reconciled_ok = sup1.reconcile_jobs()
        assert reconciled_ok["runner-1"]["state"] == "RUNNING"

        # Tamper stored proc_start_ticks on disk to simulate OS PID reuse
        job_json_path = state_dir / "jobs" / "runner-1.json"
        tampered = json.loads(job_json_path.read_text(encoding="utf-8"))
        tampered["proc_start_ticks"] = int(rec["proc_start_ticks"]) + 777
        job_json_path.write_text(json.dumps(tampered), encoding="utf-8")

        sup2 = JobSupervisorCore(
            state_dir=str(state_dir),
            boot_id_fn=lambda: "boot-live",
            disk_free_mib_fn=lambda: 4096.0,
            signal_fn=spy_signal,
        )
        reconciled_stale = sup2.reconcile_jobs()
        assert reconciled_stale["runner-1"]["state"] == "STALE"
        assert signaled == []

        # Calling stop_job on a stale/reused PID must also NEVER signal the live process
        stop_res = sup2.stop_job("runner-1", estop=True)
        assert stop_res["state"] == "STALE"
        assert signaled == []
    finally:
        # Restore true proc_start_ticks so sup1 stops the real dummy worker cleanly
        restored = json.loads((state_dir / "jobs" / "runner-1.json").read_text(encoding="utf-8"))
        restored["proc_start_ticks"] = rec["proc_start_ticks"]
        restored["state"] = "RUNNING"
        (state_dir / "jobs" / "runner-1.json").write_text(
            json.dumps(restored), encoding="utf-8"
        )
        sup1.stop_job("runner-1", estop=False)


def test_check_disk_guard_sends_sigint_to_recorders_when_below_1280_mib(tmp_path):
    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    free_mib_box = [2048.0]

    sup = JobSupervisorCore(
        state_dir=str(tmp_path / "state"),
        boot_id_fn=lambda: "boot-disk",
        disk_free_mib_fn=lambda: free_mib_box[0],
    )
    sup.start_job(
        job_id="rec-bag",
        role="recorder",
        argv=[sys.executable, str(worker)],
        cwd=str(tmp_path),
        env={},
        stop_policy="SIGINT_ONLY",
    )
    sup.start_job(
        job_id="model-proc",
        role="model",
        argv=[sys.executable, str(worker)],
        cwd=str(tmp_path),
        env={},
        stop_policy="SIGINT_THEN_TERM",
    )
    try:
        assert sup.check_disk_guard(auto_stop_mib=1280) == []

        free_mib_box[0] = 1200.0
        auto_stopped = sup.check_disk_guard(auto_stop_mib=1280)
        assert auto_stopped == ["rec-bag"]

        jobs = sup.reconcile_jobs()
        assert jobs["rec-bag"]["state"] == "STOPPED"
        assert jobs["rec-bag"]["signals_sent"] == ["SIGINT"]
        assert jobs["model-proc"]["state"] == "RUNNING"
    finally:
        sup.stop_job("model-proc", estop=False)


def test_start_group_with_rollback_and_log_rotation(tmp_path):
    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    state_dir = tmp_path / "state"
    sup = JobSupervisorCore(
        state_dir=str(state_dir),
        boot_id_fn=lambda: "boot-group",
        disk_free_mib_fn=lambda: 4096.0,
        log_max_bytes=600,
        log_backups=2,
    )

    specs = [
        {
            "job_id": "job-1-spammer",
            "role": "model",
            "argv": [sys.executable, str(worker), "spam_logs"],
            "cwd": str(tmp_path),
            "env": {"PYTHONUNBUFFERED": "1"},
            "stop_policy": "SIGINT_THEN_TERM",
        },
        {
            "job_id": "job-2-fails-ready",
            "role": "controller",
            "argv": [sys.executable, str(worker)],
            "cwd": str(tmp_path),
            "env": {"PYTHONUNBUFFERED": "1"},
            "stop_policy": "SIGINT_THEN_TERM",
        },
    ]

    def readiness_check(job_rec):
        # type: (Dict[str, Any]) -> bool
        if job_rec["job_id"] == "job-1-spammer":
            log_file = Path(job_rec["log_path"])
            return _wait_until(
                lambda: (state_dir / "logs" / "job-1-spammer.log.2").is_file()
                and log_file.is_file(),
                timeout_sec=4.0,
            )
        return False

    with pytest.raises(RuntimeError):
        sup.start_group_with_rollback(specs, readiness_fn=readiness_check)

    reconciled = sup.reconcile_jobs()
    assert reconciled["job-1-spammer"]["state"] == "STOPPED"
    assert reconciled["job-2-fails-ready"]["state"] == "STOPPED"

    # Verify log rotation respected log_max_bytes=600 and kept at most log_backups=2 backups
    logs_dir = state_dir / "logs"
    active_log = logs_dir / "job-1-spammer.log"
    backup_1 = logs_dir / "job-1-spammer.log.1"
    backup_2 = logs_dir / "job-1-spammer.log.2"
    backup_3 = logs_dir / "job-1-spammer.log.3"

    assert active_log.is_file()
    assert backup_1.is_file()
    assert backup_2.is_file()
    assert not backup_3.exists()

    for lf in (active_log, backup_1, backup_2):
        assert lf.stat().st_size <= 600


def test_supervisor_cli_stdin_json_dispatch(tmp_path):
    supervisor_script = Path(__file__).resolve().parents[1] / "job_supervisor.py"
    payload = json.dumps(
        {
            "action": "reconcile_jobs",
            "state_dir": str(tmp_path / "cli_state"),
        }
    )
    proc = subprocess.Popen(
        [sys.executable, str(supervisor_script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    out, err = proc.communicate(payload, timeout=10)
    assert proc.returncode == 0, "CLI failed: {}".format(err)
    resp = json.loads(out)
    assert resp["ok"] is True
    assert resp["jobs"] == {}


def _call_supervisor_cli(payload, timeout_sec=25, supervisor_script=None):
    # type: (Dict[str, Any], float, Any) -> Dict[str, Any]
    if supervisor_script is None:
        supervisor_script = Path(__file__).resolve().parents[1] / "job_supervisor.py"
    proc = subprocess.Popen(
        [sys.executable, str(supervisor_script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    try:
        out, err = proc.communicate(json.dumps(payload), timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate(timeout=5)
        raise
    assert proc.returncode == 0, "CLI failed: {} {}".format(out, err)
    return json.loads(out)


def _write_cli_recorder(script_path):
    # type: (Path) -> Path
    script_path.write_text(
        "import os, signal, sys, time\n"
        "bag, exit_code = sys.argv[1], int(sys.argv[2])\n"
        "interrupted = False\n"
        "def stop(signum, frame):\n"
        "    global interrupted\n"
        "    interrupted = True\n"
        "signal.signal(signal.SIGINT, stop)\n"
        "if hasattr(signal, 'SIGBREAK'):\n"
        "    signal.signal(signal.SIGBREAK, stop)\n"
        "with open(bag + '.active', 'w') as fh:\n"
        "    fh.write('dummy recorder')\n"
        "print('RECORDING_READY', flush=True)\n"
        "deadline = time.monotonic() + 30\n"
        "while not interrupted and time.monotonic() < deadline:\n"
        "    if os.path.exists(bag + '.release'):\n"
        "        break\n"
        "    time.sleep(0.02)\n"
        "os.replace(bag + '.active', bag)\n"
        "sys.exit(exit_code)\n",
        encoding="utf-8",
    )
    return script_path


def test_cli_cross_invocation_recorder_sigint_persists_zero_exit_code(tmp_path):
    worker = _write_cli_recorder(tmp_path / "recorder.py")
    bag = tmp_path / "capture.bag"
    active = tmp_path / "capture.bag.active"
    state_dir = str(tmp_path / "state")
    try:
        started_at = time.monotonic()
        started = _call_supervisor_cli({
            "action": "start_job", "state_dir": state_dir,
            "job_id": "bag-cli-0", "role": "recorder", "stop_policy": "SIGINT_ONLY",
            "argv": [sys.executable, str(worker), str(bag), "0"],
            "cwd": str(tmp_path), "env": {"PYTHONUNBUFFERED": "1"},
        }, timeout_sec=5)
        assert time.monotonic() - started_at < 5
        assert started["ok"] is True
        assert started["job"]["state"] == "RUNNING"
        assert _wait_until(active.exists)

        stopped = _call_supervisor_cli({
            "action": "stop_job", "state_dir": state_dir,
            "job_id": "bag-cli-0", "estop": False,
        })
        assert stopped["ok"] is True
        assert stopped["job"]["state"] == "STOPPED"
        assert stopped["job"]["exit_code"] == 0
        assert stopped["job"]["signals_sent"] == ["SIGINT"]
        assert bag.exists()
        assert not active.exists()
        log_path = Path(started["job"]["log_path"])
        assert "RECORDING_READY" in log_path.read_text(encoding="utf-8")

        listed = _call_supervisor_cli({"action": "list_jobs", "state_dir": state_dir})
        assert listed["jobs"]["bag-cli-0"]["exit_code"] == 0
    finally:
        # Local fixture escape hatch if a broken signal path leaves the worker alive.
        (tmp_path / "capture.bag.release").write_text("release", encoding="utf-8")


@pytest.mark.parametrize("exit_code,action", [(3, "list_jobs"), (5, "stop_job")])
def test_cli_cross_invocation_nonzero_exit_code_persisted_on_reconcile_and_stop(
    tmp_path, exit_code, action
):
    worker = _write_cli_recorder(tmp_path / "recorder.py")
    bag = tmp_path / "nonzero.bag"
    state_dir = str(tmp_path / "state")
    argv = ([sys.executable, "-c", "import sys; sys.exit(3)"] if action == "list_jobs"
            else [sys.executable, str(worker), str(bag), "5"])
    try:
        started = _call_supervisor_cli({
            "action": "start_job", "state_dir": state_dir,
            "job_id": "nonzero", "role": "worker", "stop_policy": "SIGINT_THEN_TERM",
            "argv": argv, "cwd": str(tmp_path), "env": {"PYTHONUNBUFFERED": "1"},
        }, timeout_sec=5)
        assert started["job"]["state"] == "RUNNING"
        if action == "list_jobs":
            def has_exited():
                return _call_supervisor_cli({
                    "action": "list_jobs", "state_dir": state_dir,
                })["jobs"]["nonzero"]["state"] == "EXITED"
            assert _wait_until(has_exited)
        else:
            assert _wait_until((tmp_path / "nonzero.bag.active").exists)
        response = _call_supervisor_cli({
            "action": action, "state_dir": state_dir, "job_id": "nonzero", "estop": False,
        })
        job = response["jobs"]["nonzero"] if action == "list_jobs" else response["job"]
        assert response["ok"] is True
        assert job["state"] == ("EXITED" if action == "list_jobs" else "STOPPED")
        assert job["exit_code"] == exit_code
        listed = _call_supervisor_cli({"action": "list_jobs", "state_dir": state_dir})
        assert listed["jobs"]["nonzero"]["exit_code"] == exit_code
    finally:
        (tmp_path / "nonzero.bag.release").write_text("release", encoding="utf-8")


@pytest.mark.parametrize("bad_field,bad_value", [
    ("boot_id", "previous-boot"), ("proc_start_ticks", 999), ("pid", 999),
    ("exit_code", "0"), ("exit_code", False), ("proc_start_ticks", None),
])
def test_reconcile_rejects_exit_status_from_wrong_identity_or_invalid_code(
    tmp_path, bad_field, bad_value
):
    sup = JobSupervisorCore(
        str(tmp_path), boot_id_fn=lambda: "boot-current", proc_start_ticks_fn=lambda pid: None,
    )
    record = {
        "job_id": "guarded", "boot_id": "boot-current", "pid": 123,
        "proc_start_ticks": 456, "state": "RUNNING", "exit_code": None,
    }
    jobs_dir = tmp_path / "jobs"
    (jobs_dir / "guarded.json").write_text(json.dumps(record), encoding="utf-8")
    result = dict(record)
    result["exit_code"] = 0
    result[bad_field] = bad_value
    (jobs_dir / "guarded.exit.json").write_text(json.dumps(result), encoding="utf-8")

    job = sup.reconcile_jobs()["guarded"]
    assert job["state"] == "EXITED"
    assert job["exit_code"] is None
    assert sup.stop_job("guarded")["exit_code"] is None


def test_cli_detached_spawn_failure_reports_error_without_running_job(tmp_path):
    supervisor_script = Path(__file__).resolve().parents[1] / "job_supervisor.py"
    proc = subprocess.Popen(
        [sys.executable, str(supervisor_script)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
    )
    out, err = proc.communicate(json.dumps({
        "action": "start_job", "state_dir": str(tmp_path / "state"),
        "job_id": "missing", "role": "worker", "stop_policy": "SIGINT_THEN_TERM",
        "argv": [str(tmp_path / "missing-binary")], "cwd": str(tmp_path),
    }), timeout=5)
    assert proc.returncode == 1, err
    response = json.loads(out)
    assert response["ok"] is False
    assert response["error"]
    assert not (tmp_path / "state" / "jobs" / "missing.json").exists()


def test_cli_restart_discards_previous_exit_status_and_temporary_file(tmp_path):
    worker = _write_cli_recorder(tmp_path / "recorder.py")
    bag = tmp_path / "restart.bag"
    state_dir = str(tmp_path / "state")
    start = {
        "action": "start_job", "state_dir": state_dir, "job_id": "restart",
        "role": "recorder", "stop_policy": "SIGINT_ONLY", "cwd": str(tmp_path),
        "argv": [sys.executable, str(worker), str(bag), "0"],
        "env": {"PYTHONUNBUFFERED": "1"},
    }
    # Exercise a persisted job id across two independently monitored lifetimes.
    try:
        for attempt in range(2):
            _call_supervisor_cli(start, timeout_sec=5)
            assert _wait_until((tmp_path / "restart.bag.active").exists)
            exit_path = tmp_path / "state" / "jobs" / "restart.exit.json"
            assert not exit_path.exists()
            assert not Path(str(exit_path) + ".tmp").exists()
            running = _call_supervisor_cli({"action": "list_jobs", "state_dir": state_dir})
            assert running["jobs"]["restart"]["state"] == "RUNNING"
            assert running["jobs"]["restart"]["exit_code"] is None
            stopped = _call_supervisor_cli({
                "action": "stop_job", "state_dir": state_dir, "job_id": "restart",
            })
            assert stopped["job"]["exit_code"] == 0
            if attempt == 0:
                Path(str(exit_path) + ".tmp").write_text("stale", encoding="utf-8")
    finally:
        (tmp_path / "restart.bag.release").write_text("release", encoding="utf-8")


def test_stop_all_under_estop_preserves_recorder_sigint_only_isolation(tmp_path):
    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    sup = JobSupervisorCore(
        state_dir=str(tmp_path / "state"),
        boot_id_fn=lambda: "boot-estop",
        disk_free_mib_fn=lambda: 4096.0,
    )
    sup.start_job("rec-1", "recorder", [sys.executable, str(worker)], str(tmp_path), {}, "SIGINT_ONLY")
    sup.start_job("ctrl-1", "controller", [sys.executable, str(worker)], str(tmp_path), {}, "SIGINT_THEN_TERM")

    results = sup.stop_all(estop=True)
    assert results["rec-1"]["signals_sent"] == ["SIGINT"]
    assert "SIGKILL" not in results["rec-1"]["signals_sent"]
    assert results["rec-1"]["state"] == "STOPPED"
    assert results["ctrl-1"]["state"] == "STOPPED"


def test_start_job_rejects_duplicate_alive_job_id_and_allows_restart_after_exit(tmp_path):
    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    state_dir = tmp_path / "state"
    sup = JobSupervisorCore(
        state_dir=str(state_dir),
        boot_id_fn=lambda: "boot-dup",
        disk_free_mib_fn=lambda: 4096.0,
    )

    first = sup.start_job(
        job_id="fixed-model",
        role="model",
        argv=[sys.executable, str(worker)],
        cwd=str(tmp_path),
        env={},
        stop_policy="SIGINT_THEN_TERM",
    )
    try:
        with pytest.raises(ValueError, match="already running"):
            sup.start_job(
                job_id="fixed-model",
                role="model",
                argv=[sys.executable, str(worker)],
                cwd=str(tmp_path),
                env={},
                stop_policy="SIGINT_THEN_TERM",
            )

        # Persisted metadata must still reference the original live PID (never orphaned)
        persisted = json.loads(
            (state_dir / "jobs" / "fixed-model.json").read_text(encoding="utf-8")
        )
        assert persisted["pid"] == first["pid"]
        assert persisted["state"] == "RUNNING"
    finally:
        stopped = sup.stop_job("fixed-model", estop=False)
        assert stopped["state"] == "STOPPED"

    # Once stopped, starting the same job_id again is permitted
    restarted = sup.start_job(
        job_id="fixed-model",
        role="model",
        argv=[sys.executable, str(worker), "exit_fast"],
        cwd=str(tmp_path),
        env={},
        stop_policy="SIGINT_THEN_TERM",
    )
    assert _wait_until(
        lambda: sup.reconcile_jobs()["fixed-model"]["state"] == "EXITED",
        timeout_sec=3.0,
    )

    # Once naturally exited (reconciled DEAD -> EXITED), starting same job_id again also works
    third = sup.start_job(
        job_id="fixed-model",
        role="model",
        argv=[sys.executable, str(worker)],
        cwd=str(tmp_path),
        env={},
        stop_policy="SIGINT_THEN_TERM",
    )
    try:
        assert third["state"] == "RUNNING"
        assert third["pid"] != restarted["pid"] or third["proc_start_ticks"] != restarted["proc_start_ticks"]
    finally:
        sup.stop_job("fixed-model", estop=False)


def test_posix_detached_log_pump_closes_r_fd_and_w_fd_on_first_popen_failure(tmp_path):
    allocated_fds = []  # type: List[int]
    closed_fds = []  # type: List[int]

    def tracked_pipe():
        # type: () -> Tuple[int, int]
        r_fd, w_fd = os.pipe()
        allocated_fds.extend([r_fd, w_fd])
        return (r_fd, w_fd)

    def tracked_close(fd):
        # type: (int) -> None
        closed_fds.append(fd)
        os.close(fd)

    def failing_first_popen(*args, **kwargs):
        # type: (*Any, **Any) -> Any
        raise FileNotFoundError("simulated missing binary on first Popen")

    with pytest.raises(FileNotFoundError, match="simulated missing binary"):
        _spawn_with_posix_detached_log_pump(
            argv_list=["/nonexistent/binary"],
            resolved_cwd=str(tmp_path),
            merged_env=os.environ.copy(),
            log_path=str(tmp_path / "job.log"),
            log_max_bytes=4096,
            log_backups=2,
            popen_fn=failing_first_popen,
            pipe_fn=tracked_pipe,
            close_fn=tracked_close,
        )

    assert len(allocated_fds) == 2
    assert set(closed_fds) == set(allocated_fds)
    # Confirm neither descriptor remains open in the OS fd table
    for fd in allocated_fds:
        with pytest.raises(OSError):
            os.close(fd)


@pytest.mark.parametrize("failure", ["open", "write", "close"])
def test_log_pump_enospc_drains_stream_to_eof(tmp_path, monkeypatch, failure):
    # Losing the log must never close the child's pipe before EOF.
    class TrackedStream(io.BytesIO):
        def close(self):
            self.drained = self.tell() == len(self.getvalue())
            super(TrackedStream, self).close()

    def enospc(*args, **kwargs):
        raise OSError(28, "No space left on device")

    if failure == "open":
        monkeypatch.setattr(supervisor_module, "RotatingJobLogWriter", enospc)
    else:
        monkeypatch.setattr(supervisor_module.RotatingJobLogWriter, failure, enospc)
    stream = TrackedStream(b"first\n" + b"later\n" * 1000)
    supervisor_module._pump_stream_to_rotating_log(stream, str(tmp_path / "log"), 64, 1)
    assert stream.closed
    assert stream.drained


@pytest.mark.parametrize("failure", ["open", "write"])
def test_log_pump_enospc_error_keeps_monitor_and_recorder_stoppable(tmp_path, failure):
    worker = _write_cli_recorder(tmp_path / "recorder.py")
    # Exceed pipe capacity, then acknowledge that the monitor drained all output.
    source = worker.read_text(encoding="utf-8").replace(
        "print('RECORDING_READY', flush=True)",
        "for idx in range(512):\n"
        "    print('X' * 1024, flush=True)\n"
        "open(bag + '.drained', 'w').close()",
    )
    worker.write_text(source, encoding="utf-8")
    state_dir = tmp_path / "state"
    if failure == "open":
        (state_dir / "logs" / "full.log").mkdir(parents=True)
    # The wrapper is also used by the detached monitor subprocess, so write
    # failure injection crosses CLI boundaries without any production test hook.
    repo_root = str(Path(__file__).resolve().parents[2])
    wrapper = tmp_path / "supervisor_wrapper.py"
    wrapper.write_text(
        "import sys\nsys.path.insert(0, {!r})\nfrom robot_side import job_supervisor as m\n".format(repo_root)
        + "def enospc(self, data):\n"
        "    raise OSError(28, 'No space left on device')\n"
        + ("m.RotatingJobLogWriter.write = enospc\n" if failure == "write" else "")
        + "m.__file__ = __file__\nsys.exit(m.main())\n",
        encoding="utf-8",
    )
    bag = tmp_path / "full.bag"
    try:
        started = _call_supervisor_cli({
            "action": "start_job", "state_dir": str(state_dir), "job_id": "full",
            "role": "recorder", "stop_policy": "SIGINT_ONLY",
            "argv": [sys.executable, str(worker), str(bag), "0"],
            "cwd": str(tmp_path), "env": {"PYTHONUNBUFFERED": "1"},
        }, timeout_sec=5, supervisor_script=wrapper)
        assert _wait_until((tmp_path / "full.bag.drained").exists)
        job = started["job"]
        assert job["child_pid"] != job["pid"]
        assert job["child_start_ticks"] is not None
        running = _call_supervisor_cli({"action": "list_jobs", "state_dir": str(state_dir)})
        assert running["jobs"]["full"]["state"] == "RUNNING"
        assert supervisor_module.read_live_proc_start_ticks(job["pid"]) == job["proc_start_ticks"]
        stopped = _call_supervisor_cli({
            "action": "stop_job", "state_dir": str(state_dir), "job_id": "full",
            "estop": True,
        })["job"]
        assert stopped["state"] == "STOPPED"
        assert stopped["signals_sent"] == ["SIGINT"]
        assert stopped["exit_code"] == 0
        assert bag.exists()
        assert not (tmp_path / "full.bag.active").exists()
        persisted = json.loads((state_dir / "jobs" / "full.exit.json").read_text(encoding="utf-8"))
        assert persisted["exit_code"] == 0
    finally:
        (tmp_path / "full.bag.release").write_text("release", encoding="utf-8")


@pytest.mark.parametrize("action", ["stop_job", "stop_all", "check_disk_guard"])
def test_monitor_death_with_surviving_verified_child_remains_alive_and_stoppable(tmp_path, action):
    live_ticks = {202: 22}
    signals = []

    def signal_child(pgid, sig_name, proc):
        assert pgid == 101
        assert proc is None
        signals.append(sig_name)
        live_ticks.pop(202)

    sup = JobSupervisorCore(
        str(tmp_path), boot_id_fn=lambda: "boot", proc_start_ticks_fn=live_ticks.get,
        signal_fn=signal_child, disk_free_mib_fn=lambda: 100.0,
        sigint_only_timeout_sec=0.05,
    )
    sup._persist_record({
        "job_id": "survivor", "boot_id": "boot", "pid": 101, "pgid": 101,
        "proc_start_ticks": 11, "child_pid": 202, "child_start_ticks": 22,
        "role": "recorder", "stop_policy": "SIGINT_ONLY", "state": "RUNNING",
        "exit_code": None, "signals_sent": [],
    })
    assert sup.reconcile_jobs()["survivor"]["state"] == "RUNNING"
    if action == "stop_job":
        stopped = sup.stop_job("survivor", estop=True)
    elif action == "stop_all":
        stopped = sup.stop_all(estop=True)["survivor"]
    else:
        assert sup.check_disk_guard() == ["survivor"]
        stopped = sup.reconcile_jobs()["survivor"]
    assert signals == ["SIGINT"]
    assert stopped["signals_sent"] == ["SIGINT"]
    assert stopped["state"] == "STOPPED"


@pytest.mark.parametrize("child_ticks", [None, 23])
def test_monitor_death_never_signals_unverified_child(tmp_path, child_ticks):
    signals = []
    sup = JobSupervisorCore(
        str(tmp_path), boot_id_fn=lambda: "boot",
        proc_start_ticks_fn=lambda pid: child_ticks if pid == 202 else None,
        signal_fn=lambda *args: signals.append(args),
    )
    sup._persist_record({
        "job_id": "unverified", "boot_id": "boot", "pid": 101, "pgid": 101,
        "proc_start_ticks": 11, "child_pid": 202, "child_start_ticks": 22,
        "state": "RUNNING", "stop_policy": "SIGINT_ONLY",
    })
    assert sup.stop_job("unverified", estop=True)["state"] == "EXITED"
    assert signals == []


@pytest.mark.skipif(os.name != "nt", reason="Windows recovered-child signal target")
@pytest.mark.parametrize("monitor_ticks", [None, 99])
def test_windows_monitor_death_signals_verified_child_not_stale_monitor(tmp_path, monkeypatch, monitor_ticks):
    live_ticks = {101: monitor_ticks, 202: 22}
    targets = []

    def kill(pid, sig):
        targets.append(pid)
        live_ticks.pop(202, None)

    sup = JobSupervisorCore(
        str(tmp_path), boot_id_fn=lambda: "boot", proc_start_ticks_fn=live_ticks.get,
        sigint_only_timeout_sec=0.05,
    )
    sup._persist_record({
        "job_id": "survivor", "boot_id": "boot", "pid": 101, "pgid": 101,
        "proc_start_ticks": 11, "child_pid": 202, "child_start_ticks": 22,
        "role": "recorder", "state": "RUNNING", "stop_policy": "SIGINT_ONLY",
    })
    monkeypatch.setattr(supervisor_module.os, "kill", kill)
    stopped = sup.stop_job("survivor", estop=True)
    assert targets == [202]
    assert stopped["signals_sent"] == ["SIGINT"]
    assert stopped["state"] == "STOPPED"


@pytest.mark.parametrize("failure", ["unexpected-pump", "exit-open", "exit-replace"])
def test_exec_monitor_reaps_child_and_handles_exit_status_io_failure(tmp_path, failure):
    repo_root = str(Path(__file__).resolve().parents[2])
    wrapper = tmp_path / "monitor_wrapper.py"
    wrapper.write_text(
        "import builtins, sys\nsys.path.insert(0, {!r})\nfrom robot_side import job_supervisor as m\n".format(repo_root)
        + "original_open = builtins.open\noriginal_replace = m.os.replace\n"
        "def broken_pump(*args):\n    raise ValueError('unexpected log failure')\n"
        "def broken_open(path, *args, **kwargs):\n"
        "    if str(path).endswith('.exit.json.tmp'):\n"
        "        raise OSError(28, 'No space left on device')\n"
        "    return original_open(path, *args, **kwargs)\n"
        "def broken_replace(src, dst):\n"
        "    if str(src).endswith('.exit.json.tmp'):\n"
        "        raise OSError(28, 'No space left on device')\n"
        "    return original_replace(src, dst)\n"
        + {
            "unexpected-pump": "m._pump_stream_to_rotating_log = broken_pump\n",
            "exit-open": "builtins.open = broken_open\n",
            "exit-replace": "m.os.replace = broken_replace\n",
        }[failure]
        + "sys.exit(m.main())\n",
        encoding="utf-8",
    )
    done = tmp_path / "child.done"
    exit_path = tmp_path / "child.exit.json"
    proc = subprocess.Popen(
        [sys.executable, str(wrapper), "--exec-monitor", str(exit_path), "boot",
         str(tmp_path / "log"), "64", "1", "--", sys.executable, "-c",
         "import sys, time; time.sleep(0.2); open(sys.argv[1], 'w').close()", str(done)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
    )
    out, err = proc.communicate(timeout=5)
    assert proc.returncode == 0, err
    assert err == ""
    assert json.loads(out)["ok"] is True
    assert done.exists(), "monitor returned before reaping its child"
    assert not Path(str(exit_path) + ".tmp").exists()
    if failure == "unexpected-pump":
        assert json.loads(exit_path.read_text(encoding="utf-8"))["exit_code"] == 0
    else:
        assert not exit_path.exists()


def test_post_spawn_record_persistence_failure_retains_starting_record_and_never_claims_pre_spawn(
    tmp_path, monkeypatch
):
    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    state_dir = tmp_path / "state"
    sup = JobSupervisorCore(
        state_dir=str(state_dir),
        boot_id_fn=lambda: "boot-persist-fail",
        disk_free_mib_fn=lambda: 4096.0,
    )
    orig_persist = sup._persist_record
    calls = []

    def fail_running_persist(rec):
        calls.append(rec.get("state"))
        if rec.get("state") == "RUNNING":
            raise OSError("disk error persisting post-spawn RUNNING record")
        return orig_persist(rec)

    monkeypatch.setattr(sup, "_persist_record", fail_running_persist)
    with pytest.raises(OSError, match="persisting post-spawn RUNNING record"):
        sup.start_job(
            job_id="post-spawn-fail",
            role="model",
            argv=[sys.executable, str(worker)],
            cwd=str(tmp_path),
            env={},
            stop_policy="SIGINT_THEN_TERM",
        )
    assert calls == ["STARTING", "RUNNING"]
    saved = json.loads((state_dir / "jobs" / "post-spawn-fail.json").read_text(encoding="utf-8"))
    assert saved["state"] == "STARTING"
    assert saved["pid"] is None
    # stop_job MUST NOT return Unknown job_id or terminal STOPPED/EXITED
    stop_res = sup.stop_job("post-spawn-fail", estop=False)
    assert stop_res["state"] == "STARTING"


def test_stop_before_delayed_start_writes_durable_tombstone_preventing_late_spawn(tmp_path):
    from robot_side.job_supervisor import PreSpawnRejectionError

    worker = _write_dummy_worker_script(tmp_path / "worker.py")
    state_dir = tmp_path / "state"
    sup_stop = JobSupervisorCore(
        state_dir=str(state_dir),
        boot_id_fn=lambda: "boot-race",
        disk_free_mib_fn=lambda: 4096.0,
    )
    sup_start = JobSupervisorCore(
        state_dir=str(state_dir),
        boot_id_fn=lambda: "boot-race",
        disk_free_mib_fn=lambda: 4096.0,
    )

    # Simulate stop_job arriving while a delayed start_job has not yet entered its STARTING write
    cancelled = sup_stop.stop_job("delayed-trial", estop=False)
    assert cancelled["state"] == "STOPPED"
    assert cancelled["cancelled_before_start"] is True
    assert cancelled["timed_out"] is False

    # Resuming start_job MUST observe the durable cancellation tombstone and abort pre-spawn!
    with pytest.raises(PreSpawnRejectionError, match="cancelled before spawn"):
        sup_start.start_job(
            job_id="delayed-trial",
            role="model",
            argv=[sys.executable, str(worker)],
            cwd=str(tmp_path),
            env={},
            stop_policy="SIGINT_THEN_TERM",
        )

    persisted = json.loads((state_dir / "jobs" / "delayed-trial.json").read_text(encoding="utf-8"))
    assert persisted["state"] == "STOPPED"
    assert persisted["cancelled_before_start"] is True




