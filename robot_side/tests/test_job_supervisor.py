# -*- coding: utf-8 -*-
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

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


def _call_supervisor_cli(payload, timeout_sec=25):
    # type: (Dict[str, Any], float) -> Dict[str, Any]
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


