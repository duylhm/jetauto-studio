"""Offline DSL, transfer and autonomous admission regressions."""
import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
import yaml

from app.services.profile_registry import PathContainmentError, ProfileRegistry, ProfileValidationError
from app.services.runner_manager import ResourceBusyError, ResourceClaimTable
from app.main import create_app
from test_safety_coordinator import AUTH_HEADERS, FakeRosbridge, FakeTransport, settings_for

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = "/home/jetauto/visualnav-transformer/deployment"
MODELS = DEPLOY + "/config/models.yaml"
ROBOT = DEPLOY + "/config/robot.yaml"
GOALS = DEPLOY + "/topomaps/images"
PROFILE = "/api/profiles/vint_short_horizon"
PARAMS = dict(max_v=0.15, max_w=0.4, frame_rate=5.0)


def test_rejects_path_traversal_and_preserves_metacharacters_as_literal_argv():  # Review Focus #5
    reg = ProfileRegistry(ROOT / "profiles", ROOT / "contracts" / "profile.schema.json")
    with pytest.raises(PathContainmentError):
        reg.build_process_specs("vint_short_horizon", {"goal": "../../etc/passwd"})

    specs = reg.build_process_specs("vint_short_horizon", {"goal": "my goal; echo pwned.png", "waypoint": 3})
    runner_argv = specs[0].argv
    assert "/home/jetauto/visualnav-transformer/deployment/topomaps/images/my goal; echo pwned.png" in runner_argv
    assert "3" in runner_argv
    for bad in ("..\\evil.png", "/etc/passwd", "/etc/bad.png", "a\x00.png", "bad.sh", "../images2/a.png"):
        with pytest.raises(PathContainmentError):
            reg.build_process_specs("vint_short_horizon", {"goal": bad})


def test_schema_bounds_and_presets(tmp_path):
    schema = ROOT / "contracts/profile.schema.json"
    reg = ProfileRegistry(ROOT / "profiles", schema)
    assert [item.id for item in reg.list_profiles()] == ["vint_short_horizon"]
    for bad in ({"waypoint": 5}, {"waypoint": True}, {"extra": 0}, {"close_threshold": float("nan")}):
        with pytest.raises(ProfileValidationError):
            reg.build_process_specs("vint_short_horizon", bad)
    (tmp_path / "broken.yaml").write_text("schema_version: '2.0'")
    with pytest.raises(ProfileValidationError):
        ProfileRegistry(tmp_path, schema)


def test_duplicate_gpu_claim_is_atomic():
    table = ResourceClaimTable()
    table.acquire("a", ["gpu_model_slot"])
    with pytest.raises(ResourceBusyError):
        table.acquire("b", ["camera_rgb", "gpu_model_slot"])
    table.acquire("c", ["camera_rgb"])
    table.release("a")
    table.acquire("d", ["gpu_model_slot"])


class Robot(FakeTransport):
    def __init__(self):
        super().__init__()
        self.files = {ROBOT: b"max_v: 0.22\nmax_w: 0.55\nframe_rate: 4.0\nextra: 9\n",
                      MODELS: b"vint:\n  config_path: config/vint.yaml\n  ckpt_path: model_weights/vint.pt\n"}
        self.puts = []
        self.jobs = {}
        self.model_started = asyncio.Event()
        self.bad_sha = False

    async def sftp_get_atomic(self, remote_path, local_path):
        Path(local_path).write_bytes(self.files[remote_path])

    async def sftp_put_atomic(self, local_path, remote_path):
        self.puts.append(remote_path)
        self.files[remote_path + ".part"] = Path(local_path).read_bytes()
        self.files[remote_path] = self.files.pop(remote_path + ".part")

    async def remote_sha256(self, remote_path):
        return "0" * 64 if self.bad_sha else hashlib.sha256(self.files[remote_path]).hexdigest()

    async def capture_goal(self, path, topic, overwrite):
        assert topic == "/astra_cam/rgb/image_raw"
        if not overwrite and path in self.files:
            raise FileExistsError
        self.files[path] = b"frame"
        return {"width": 640, "height": 480}

    async def run_supervisor_cmd(self, payload):
        self.supervisor_cmds.append(payload)
        if payload["action"] == "reconcile_jobs":
            return {"ok": True, "jobs": self.jobs.copy()}
        job_id = payload["job_id"]
        if payload["action"] == "start_job":
            self.jobs[job_id] = dict(job_id=job_id, role=payload["role"], state="RUNNING")
            if payload["role"] == "model":
                argv = payload["argv"]
                self.ids = dict(trial_id=argv[argv.index("--trial-id") + 1],
                                generation_id=int(argv[argv.index("--generation-id") + 1]))
                self.model_started.set()
        else:
            self.jobs[job_id]["state"] = "STOPPED"
        return {"ok": True, "job": self.jobs[job_id]}

    async def reserve_and_start(self, **kwargs):
        assert kwargs["preset_id"] == "short_horizon_rgb_lidar"
        self.jobs["bag"] = dict(job_id="bag", role="recorder", state="RUNNING")
        return SimpleNamespace(session_id="bag", state="RECORDING")

    async def stop_and_sync(self, session_id):
        self.jobs[session_id]["state"] = "STOPPED"
        return SimpleNamespace(state="FINALIZED")


class Bridge(FakeRosbridge):
    async def command_and_wait(self, command, expected_state, before_send=None, **fields):
        ack = await super().command_and_wait(command, expected_state, before_send, **fields)
        ack.update(active_trial_id=fields.get("trial_id"), generation_id=fields.get("generation_id", 0),
                   config_revision=fields.get("config_revision", 1), stamp_ms=1000)
        await self._safety_state_cb(ack)
        return ack

    async def query_nodes(self):
        return ["/JETAUTO_PD_CONTROLLER"]

    def get_topic_health(self, topic):
        assert topic == "/scan"
        return self.get_camera_health().model_copy(update={"topic": topic})


@pytest.fixture
async def lab(tmp_path):
    robot, ros = Robot(), Bridge()
    app = create_app(settings_for(tmp_path), transport=robot, rosbridge=ros, bag_manager=robot)
    coord = app.state.safety_coordinator
    lease = coord.claim_control("ctrl").control_lease_id
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        yield SimpleNamespace(robot=robot, ros=ros, coord=coord, client=client, app=app,
                              body=dict(client_id="ctrl", control_lease_id=lease, parameters={}))


async def test_contract_and_options(lab):
    frozen = yaml.safe_load((ROOT / "contracts/openapi.yaml").read_text(encoding="utf-8"))
    schema = lab.app.openapi()
    for path, methods in frozen["paths"].items():
        if path.startswith("/api/profiles") or path in ("/api/robot/params", "/api/robot/capture-goal"):
            for method, expected in methods.items():
                op = schema["paths"][path][method]
                assert op["operationId"] == expected["operationId"]
                for code, response in expected["responses"].items():
                    result = op["responses"][code]["content"]["application/json"]["schema"]
                    assert result["$ref"].endswith("/ErrorResponse") if code != "200" else (
                        result == response["content"]["application/json"]["schema"])
    assert len((await lab.client.get("/api/profiles")).json()["profiles"]) == 1
    assert (await lab.client.get(PROFILE)).json()["parameters"][0]["key"] == "model"
    assert (await lab.client.get("/api/profiles/bad")).status_code == 404
    assert (await lab.client.get("/api/profiles/options/bad")).status_code == 404
    result = await lab.client.get("/api/profiles/options/robot:vint_models_yaml")
    assert result.json()["options"] == [{"label": "vint", "value": "vint"}]


async def upload(lab, filename="custom.pth", key="custom"):
    return await lab.client.post(PROFILE + "/upload-weight", data={"model_key": key},
                                 files={"file": (filename, b"weights")})


async def test_upload_guards_and_registration(lab):
    robot = lab.robot
    old = robot.files[MODELS]
    robot.metrics.disk_free_mib = 1536
    assert (await upload(lab)).status_code == 409
    robot.metrics.disk_free_mib = 1537
    assert (await upload(lab, "file.sh")).status_code == 409
    assert (await upload(lab, key="../bad")).status_code == 422
    assert robot.puts == []
    result = await upload(lab)
    assert result.status_code == 200
    data = result.json()
    assert data["sha256"] == hashlib.sha256(b"weights").hexdigest()
    assert robot.files[data["remote_path"]] == b"weights"
    assert robot.files[MODELS + ".bak"] == old
    assert robot.puts == [data["remote_path"], MODELS + ".bak", MODELS]
    entry = yaml.safe_load(robot.files[MODELS])["custom"]
    assert entry["config_path"] == "config/vint.yaml"
    assert entry["ckpt_path"].endswith("custom.pth")
    assert not any(name.endswith(".part") for name in robot.files)


async def test_bad_sha_never_registers(lab):
    lab.robot.bad_sha = True
    assert (await upload(lab)).status_code == 409
    assert MODELS not in lab.robot.puts


async def test_disarmed_only_config_revision_backup_and_gate(lab):
    path = "/api/robot/params"
    old = lab.robot.files[ROBOT]
    for bad in (dict(max_v=0.35), dict(max_w=0.80), dict(frame_rate=11)):
        assert (await lab.client.put(path, json=PARAMS | bad)).status_code == 422
    for state in ("ARMED_AUTONOMOUS", "ARMED_MANUAL", "FAULT_LOCKED", "ESTOP_LATCHED"):
        lab.coord.state = state
        assert (await lab.client.put(path, json=PARAMS)).status_code == 409
    assert not lab.robot.puts
    lab.coord.state = "DISARMED"
    result = await lab.client.put(path, json=PARAMS)
    assert result.status_code == 200
    assert lab.robot.files[ROBOT + ".bak"] == old
    assert yaml.safe_load(lab.robot.files[ROBOT])["extra"] == 9
    assert lab.ros.safety_cmds[-1] == dict(command="UPDATE_CONFIG", max_v=.15, max_w=.4, config_revision=2)
    assert result.json()["config_revision"] == lab.coord.config_revision == 2
    assert (await lab.client.get(path)).json() == result.json()
    assert lab.coord.arm_response().max_v == .15


async def test_capture_containment_and_exclusive_create(lab):
    path = "/api/robot/capture-goal"
    for bad in ("../x.png", "/etc/img.jpg", "a\\x.png", "image.sh", "a\x00.png"):
        assert (await lab.client.post(path, json={"filename": bad})).status_code == 422
    for name in ("goal 1.png", "goal.jpg"):
        result = await lab.client.post(path, json={"filename": name})
        assert result.status_code == 200 and result.json()["saved_robot_path"] == GOALS + "/" + name
        assert lab.robot.files[GOALS + "/" + name] == b"frame"
        assert (await lab.client.post(path, json={"filename": name})).status_code == 409
        assert (await lab.client.post(path, json=dict(filename=name, overwrite=True))).status_code == 200


@pytest.mark.parametrize("failure", ["mem", "disk", "hz", "age", "publisher", "armed", "lease", "proof",
                                     "busy", "skip_bag"])
async def test_launch_preflight_fails_before_start(lab, failure):
    if failure == "mem":
        lab.robot.metrics.mem_available_mib = 899
    if failure == "disk":
        lab.robot.metrics.disk_free_mib = 1535
    if failure == "hz":
        lab.ros.camera_health_snapshot.hz = 4.99
    if failure == "age":
        lab.ros.camera_health_snapshot.age_sec = 1.01
    if failure == "publisher":
        lab.ros.competing_publishers = ["/JETAUTO_SAFETY_GATE", "/other"]
    if failure == "armed":
        lab.coord.state = "ARMED_MANUAL"
    if failure == "lease":
        lab.body["client_id"] = "observer"
    if failure == "proof":
        lab.body["control_lease_id"] = "wrong-proof"
    if failure == "busy":
        lab.app.state.runner_manager.claims.acquire("other", ["gpu_model_slot"])
    if failure == "skip_bag":
        lab.body["record_bag"] = False
    response = await lab.client.post(PROFILE + "/launch", json=lab.body)
    assert response.status_code == 409
    assert not lab.robot.jobs and not lab.ros.safety_cmds


async def start(lab):
    lab.robot.model_started.clear()
    task = asyncio.create_task(lab.client.post(PROFILE + "/launch", json=lab.body))
    await asyncio.wait_for(lab.robot.model_started.wait(), 2)
    return task


@pytest.mark.parametrize("reject_symlink", [False, True])
async def test_launch_forwards_all_robot_path_checks_before_arming(lab, tmp_path, reject_symlink):
    raw = yaml.safe_load((ROOT / "profiles/vint_short_horizon.yaml").read_text(encoding="utf-8"))
    raw["parameters"].append(dict(key="data_dir", label="Data directory", widget="robot_dir",
                                  root=DEPLOY + "/data/../data", default=".", required=True))
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    (profile_dir / "profile.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    manager = lab.app.state.runner_manager
    manager.registry = ProfileRegistry(profile_dir, ROOT / "contracts/profile.schema.json")
    lab.body["parameters"] = {"goal": "linked.png"}
    expected = [dict(root=GOALS, path=GOALS + "/linked.png", directory=False),
                dict(root=DEPLOY + "/data", path=DEPLOY + "/data", directory=True)]
    run = lab.robot.run_supervisor_cmd

    async def supervisor(payload):
        if payload["action"] == "start_job":
            assert payload.get("path_checks") == expected
            if reject_symlink:
                lab.robot.supervisor_cmds.append(payload)
                return {"ok": False, "error": "Resolved path outside root"}
        if payload["action"] == "stop_job" and payload["job_id"] not in lab.robot.jobs:
            return {"ok": True, "job": {"state": "STOPPED"}}
        return await run(payload)

    lab.robot.run_supervisor_cmd = supervisor
    if reject_symlink:
        response = await lab.client.post(PROFILE + "/launch", json=lab.body)
        assert response.status_code == 409
        assert lab.coord.state == "DISARMED"
        assert not any(c["command"].startswith("ARM_") for c in lab.ros.safety_cmds)
        assert not lab.ros.teleop_Log or all(c["v"] == c["w"] == 0 for c in lab.ros.teleop_Log)
    else:
        trial = await running_trial(lab)
        starts = [c for c in lab.robot.supervisor_cmds if c["action"] == "start_job"]
        assert len(starts) == 2
        assert all(c["path_checks"] == expected for c in starts)
        await manager.stop(trial.trial_id)


async def test_only_matching_real_ready_can_arm_and_stop_then_relaunch(lab):
    lab.robot.metrics.mem_available_mib = 900
    lab.robot.metrics.disk_free_mib = 1536
    lab.ros.camera_health_snapshot.hz = 5
    lab.ros.camera_health_snapshot.age_sec = 1
    await lab.coord.on_robot_state(dict(state="DISARMED", session_epoch=0, generation_id=6))
    for generation in [7, 8]:
        task = await start(lab)
        ids = lab.robot.ids
        assert ids["generation_id"] == generation
        for bad in (dict(state="LOADING"), dict(state="CONTEXT_FILLING"), dict(trial_id="wrong"),
                    dict(generation_id=generation-1)):
            await lab.ros._runner_status_cb(dict(ids, state="READY") | bad)
            await asyncio.sleep(0)
            assert not task.done() and lab.coord.state == "DISARMED"
        assert not any(c["command"] == "ARM_AUTONOMOUS" for c in lab.ros.safety_cmds)
        await lab.ros._runner_status_cb(dict(ids, state="READY"))
        result = await asyncio.wait_for(task, 2)
        assert result.status_code == 200 and result.json()["generation_id"] == generation
        assert lab.coord.state == "ARMED_AUTONOMOUS"
        assert lab.ros.safety_cmds[-1] == dict(ids, command="ARM_AUTONOMOUS", runner_ready=True,
                                               sensor_healthy=True)
        trial = ids["trial_id"]
        stopped = await lab.client.post(f"/api/profiles/runs/{trial}/stop")
        assert stopped.json()["stopped"] and lab.coord.state == "DISARMED"
        assert all(job["state"] == "STOPPED" for job in lab.robot.jobs.values())
        await lab.coord.on_robot_state(dict(state="DISARMED", session_epoch=0, generation_id=generation,
                                            stamp_ms=2000 + generation))
        lab.ros.safety_cmds.clear()


async def test_lease_revoked_during_loading_prevents_arm(lab):
    task = await start(lab)
    await lab.coord.release_control("ctrl")
    await lab.ros._runner_status_cb(dict(lab.robot.ids, state="READY"))
    assert (await asyncio.wait_for(task, 2)).status_code == 409
    assert not any(c["command"] == "ARM_AUTONOMOUS" for c in lab.ros.safety_cmds)
    assert all(job["state"] == "STOPPED" for job in lab.robot.jobs.values())


async def test_required_recorder_exit_faults_and_marks_trial(lab):
    task = await start(lab)
    await lab.ros._runner_status_cb(dict(lab.robot.ids, state="READY"))
    result = await asyncio.wait_for(task, 2)
    assert result.status_code == 200
    trial = result.json()["trial_id"]
    lab.robot.jobs["bag"]["state"] = "EXITED"
    async with asyncio.timeout(2):
        while lab.coord.state != "FAULT_LOCKED" or lab.robot.jobs[trial]["state"] != "STOPPED":
            await asyncio.sleep(.01)
    assert lab.coord.fault_reason == "Required bag recorder failed"
    assert lab.app.state.runner_manager.trials[trial].state == "FAILED_RECORDING"
    assert dict(command="FAULT", reason=lab.coord.fault_reason) in lab.ros.safety_cmds


async def test_required_recorder_failure_while_loading_prevents_arm(lab):
    task = await start(lab)
    trial = lab.robot.ids["trial_id"]
    lab.robot.jobs["bag"]["state"] = "EXITED"
    result = await asyncio.wait_for(task, 2)
    assert result.status_code == 409
    assert lab.coord.state == "FAULT_LOCKED"
    assert lab.coord.fault_reason == "Required bag recorder failed"
    assert lab.app.state.runner_manager.trials[trial].state == "FAILED_RECORDING"
    assert all(job["state"] == "STOPPED" for job in lab.robot.jobs.values())
    assert not any(cmd["command"] == "ARM_AUTONOMOUS" for cmd in lab.ros.safety_cmds)


@pytest.mark.parametrize("when", ["preflight", "after_ready"])
async def test_required_lidar_health_rechecked_before_arm(lab, when):
    task = await start(lab) if when == "after_ready" else None
    lab.ros.get_topic_health = lambda topic: None
    if task:
        await lab.ros._runner_status_cb(dict(lab.robot.ids, state="READY"))
        result = await asyncio.wait_for(task, 2)
        assert all(job["state"] == "STOPPED" for job in lab.robot.jobs.values())
    else:
        result = await lab.client.post(PROFILE + "/launch", json=lab.body)
        assert not lab.robot.jobs
    assert result.status_code == 409
    assert not any(cmd["command"] == "ARM_AUTONOMOUS" for cmd in lab.ros.safety_cmds)


async def test_controller_start_in_flight_is_not_a_process_exit(lab):
    run = lab.robot.run_supervisor_cmd
    controller_pending, audited, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def delayed(payload):
        if payload["action"] == "start_job" and payload["role"] == "controller":
            controller_pending.set()
            await release.wait()
        result = await run(payload)
        if payload["action"] == "reconcile_jobs" and controller_pending.is_set():
            audited.set()
        return result

    lab.robot.run_supervisor_cmd = delayed
    task = await start(lab)
    await lab.ros._runner_status_cb(dict(lab.robot.ids, state="READY"))
    try:
        await asyncio.wait_for(audited.wait(), 2)
        assert lab.coord.state == "DISARMED" and not task.done()
    finally:
        release.set()
    assert (await asyncio.wait_for(task, 2)).status_code == 200
    trial = lab.robot.ids["trial_id"]
    await lab.client.post(f"/api/profiles/runs/{trial}/stop")
    starts = [c for c in lab.robot.supervisor_cmds if c["action"] == "start_job"]
    stops = [c for c in lab.robot.supervisor_cmds if c["action"] == "stop_job"]
    assert [c["role"] for c in starts] == ["model", "controller"]
    assert all(c["argv"][0] == "/usr/bin/python3" for c in starts)
    assert [c["job_id"] for c in stops] == [starts[1]["job_id"], starts[0]["job_id"]]


async def test_invalid_params_returns_error_response_shape(lab):
    result = await lab.client.put("/api/robot/params", json=PARAMS | {"max_v": .35})
    assert result.status_code == 422 and isinstance(result.json()["detail"], str)


async def running_trial(lab):
    task = await start(lab)
    await lab.ros._runner_status_cb(dict(lab.robot.ids, state="READY"))
    response = await asyncio.wait_for(task, 2)
    assert response.status_code == 200
    return lab.app.state.runner_manager.trials[response.json()["trial_id"]]


@pytest.mark.parametrize("rejected_role", ["model", "controller"])
async def test_pre_spawn_path_rejection_releases_claims_and_allows_relaunch(lab, rejected_role):
    run = lab.robot.run_supervisor_cmd
    rejected_id = None

    async def supervisor(payload):
        nonlocal rejected_id
        if payload["action"] == "start_job" and payload["role"] == rejected_role:
            assert payload.get("path_checks")
            rejected_id = payload["job_id"]
            return {
                "ok": False,
                "error": "Resolved robot path escapes declared root",
                "error_code": "PRE_SPAWN_REJECTED",
                "spawned": False,
            }
        if payload["action"] == "stop_job" and payload["job_id"] not in lab.robot.jobs:
            return {
                "ok": False,
                "error": "'Unknown job_id: {}'".format(payload["job_id"]),
                "error_code": "UNKNOWN_JOB_ID",
                "job_never_recorded": True,
            }
        result = await run(payload)
        if payload["action"] == "start_job" and payload["role"] == "model":
            await lab.ros._runner_status_cb(dict(lab.robot.ids, state="READY"))
        return result

    lab.body["parameters"] = {"goal": "linked.png"}
    lab.robot.run_supervisor_cmd = supervisor
    response = await lab.client.post(PROFILE + "/launch", json=lab.body)
    assert response.status_code == 409
    assert response.json()["detail"] == "Process did not start"
    assert lab.coord.state == "DISARMED"
    assert rejected_id not in lab.robot.jobs
    assert all(job["state"] == "STOPPED" for job in lab.robot.jobs.values())
    manager = lab.app.state.runner_manager
    manager.claims.acquire("next", ["gpu_model_slot", "camera_rgb", "lidar_scan", "motion_lease", "bag_io"])
    manager.claims.release("next")

    await lab.coord.on_robot_state(dict(state="DISARMED", session_epoch=0, generation_id=0))
    lab.robot.run_supervisor_cmd = run
    trial = await running_trial(lab)
    await manager.stop(trial.trial_id)


@pytest.mark.parametrize("start_failure", [TimeoutError, ConnectionError, asyncio.CancelledError])
@pytest.mark.parametrize("stop_mode", ["disconnect", "unknown_job_id", "durable_tombstone"])
async def test_uncertain_start_releases_claims_only_after_durable_stop_tombstone_and_retains_on_unknown(
    lab, start_failure, stop_mode
):
    run = lab.robot.run_supervisor_cmd

    async def supervisor(payload):
        if payload["action"] == "start_job":
            raise start_failure("Start reply lost")
        if payload["action"] == "stop_job":
            if stop_mode == "durable_tombstone":
                return {
                    "ok": True,
                    "job": {
                        "job_id": payload["job_id"],
                        "state": "STOPPED",
                        "timed_out": False,
                        "cancelled_before_start": True,
                    },
                }
            if stop_mode == "unknown_job_id":
                return {
                    "ok": False,
                    "error": "'Unknown job_id: {}'".format(payload["job_id"]),
                    "error_code": "UNKNOWN_JOB_ID",
                    "job_never_recorded": True,
                }
            raise ConnectionError("Stop unavailable")
        return await run(payload)

    lab.robot.run_supervisor_cmd = supervisor
    durable_stopped = stop_mode == "durable_tombstone"
    if durable_stopped and start_failure is asyncio.CancelledError:
        with pytest.raises(start_failure):
            await lab.client.post(PROFILE + "/launch", json=lab.body)
    else:
        response = await lab.client.post(PROFILE + "/launch", json=lab.body)
        assert response.status_code == 409
        assert response.json()["detail"] == (
            "Trial launch failed" if durable_stopped else "Trial cleanup unconfirmed; resources retained")
    trial, = lab.app.state.runner_manager.trials.values()
    assert lab.coord.state == "DISARMED"
    await lab.coord.on_robot_state(dict(state="DISARMED", session_epoch=0, generation_id=0))
    if durable_stopped:
        assert trial.cleanup_complete
        manager = lab.app.state.runner_manager
        manager.claims.acquire("next", ["gpu_model_slot", "camera_rgb", "lidar_scan", "motion_lease", "bag_io"])
        manager.claims.release("next")
        lab.robot.run_supervisor_cmd = run
        relaunched = await running_trial(lab)
        await manager.stop(relaunched.trial_id)
    else:
        assert_trial_claims_retained(lab, trial)
        response = await lab.client.post(PROFILE + "/launch", json=lab.body)
        assert response.status_code == 409
        assert response.json()["detail"] == "Profile resources are busy"


def assert_trial_released(lab, trial, *, estop=False):
    assert trial.stopping and trial.state == "STOPPED"
    assert trial.cleanup_complete
    assert all(job["state"] == "STOPPED" for job in lab.robot.jobs.values())
    stops = [cmd for cmd in lab.robot.supervisor_cmds if cmd["action"] == "stop_job"]
    assert [cmd["job_id"] for cmd in stops] == [trial.trial_id + "-safe_controller", trial.trial_id]
    assert all(cmd["estop"] is estop for cmd in stops)
    # Prove every claim can be reacquired, including bag_io and motion_lease.
    manager = lab.app.state.runner_manager
    manager.claims.acquire("next", ["gpu_model_slot", "camera_rgb", "lidar_scan", "motion_lease", "bag_io"])
    manager.claims.release("next")


@pytest.mark.parametrize("recording", ["required", "optional"])
async def test_manual_override_cancels_trial_without_supervision_fault(lab, recording):
    lab.app.state.profile_registry.get_profile("vint_short_horizon").recording_policy = recording
    trial = await running_trial(lab)
    result = await lab.coord.manual_override("ctrl", lab.body["control_lease_id"])
    await asyncio.sleep(.12)  # Let the pre-handover supervision interval elapse.
    assert result.safety_state == lab.coord.state == "ARMED_MANUAL"
    assert lab.coord.fault_reason is None
    assert_trial_released(lab, trial)


@pytest.mark.parametrize("transition, expected", [
    ("disarm", "DISARMED"), ("estop", "ESTOP_LATCHED"),
    ("link_loss", "DISARMED"), ("reconnect", "DISARMED"),
    ("robot_disarm", "DISARMED"), ("robot_estop", "ESTOP_LATCHED"),
    ("robot_fault", "FAULT_LOCKED"), ("goal", "DISARMED"),
])
async def test_safety_transition_stops_trial_and_releases_claims(lab, transition, expected):
    trial = await running_trial(lab)
    if transition.startswith("robot_"):
        await lab.coord.on_robot_state(dict(state="ARMED_AUTONOMOUS",
            active_trial_id=trial.trial_id, session_epoch=lab.coord.session_epoch,
            generation_id=trial.generation_id, stamp_ms=1100))
        await lab.coord.on_robot_state(dict(state=expected, session_epoch=lab.coord.session_epoch,
            generation_id=trial.generation_id, stamp_ms=2000, fault_reason="robot fault"))
    elif transition == "goal":
        await lab.ros._runner_status_cb(dict(lab.robot.ids, state="REACHED_GOAL"))
    elif transition == "estop":
        await lab.coord.trigger_estop()
    elif transition == "link_loss":
        lab.ros.is_connected = False
        await lab.coord.on_link_loss()
        assert lab.robot.zero_velocity_calls == 1
    elif transition == "reconnect":
        await lab.coord.on_reconnect()
    else:
        await lab.coord.disarm()
    assert lab.coord.state == expected
    assert_trial_released(lab, trial, estop=expected == "ESTOP_LATCHED")


@pytest.mark.parametrize("failure", ["failed", "exception", "value_error", "missing", "lost_after_admission"])
async def test_required_recorder_start_failure_faults_and_releases(lab, failure):
    manager = lab.app.state.runner_manager
    events = []
    lab.coord.broadcast = lambda event: collect_event(events, event)
    original = lab.robot.reserve_and_start

    async def failed_start(**kwargs):
        if failure == "exception":
            raise RuntimeError("Recorder startup failed")
        if failure == "value_error":
            raise ValueError("Invalid recorder startup response")
        session = await original(**kwargs)
        session.state = "FAILED"
        return session

    if failure == "missing":
        manager.bag_manager = None
    elif failure == "lost_after_admission":
        audit = manager._audit_publishers

        async def lose_bag_manager():
            await audit()
            manager.bag_manager = None

        manager._audit_publishers = lose_bag_manager
    else:
        lab.robot.reserve_and_start = failed_start
    response = await lab.client.post(PROFILE + "/launch", json=lab.body)
    assert response.status_code == 409
    assert lab.coord.state == "FAULT_LOCKED"
    assert lab.coord.fault_reason == "Required bag recorder failed"
    trial, = manager.trials.values()
    assert trial.state == "FAILED_RECORDING" and trial.cleanup_complete
    assert all(job["state"] == "STOPPED" for job in lab.robot.jobs.values())
    assert any(e.get("type") == "trial.status" and e.get("runner_state") == "FAILED_RECORDING"
               and e.get("trial_id") == trial.trial_id for e in events)
    manager.claims.acquire("next", ["gpu_model_slot", "camera_rgb", "lidar_scan", "motion_lease", "bag_io"])


async def collect_event(events, event):
    events.append(event)


async def test_owner_can_launch_without_optional_lease_proof(lab):
    lab.body.pop("control_lease_id")
    trial = await running_trial(lab)
    await lab.app.state.runner_manager.stop(trial.trial_id)
    assert_trial_released(lab, trial)


async def test_observer_without_lease_proof_is_rejected(lab):
    lab.body.pop("control_lease_id")
    lab.body["client_id"] = "observer"
    assert (await lab.client.post(PROFILE + "/launch", json=lab.body)).status_code == 409
    assert not lab.robot.jobs


async def test_required_recorder_fault_precedes_slow_browser_delivery(lab):
    delivering, release = asyncio.Event(), asyncio.Event()

    async def failed_start(**kwargs):
        raise RuntimeError("Recorder unavailable")

    async def slow_browser(event):
        if event.get("type") == "trial.status":
            delivering.set()
            await release.wait()

    lab.robot.reserve_and_start = failed_start
    lab.coord.broadcast = slow_browser
    task = asyncio.create_task(lab.client.post(PROFILE + "/launch", json=lab.body))
    try:
        await asyncio.wait_for(delivering.wait(), 2)
        assert lab.coord.state == "FAULT_LOCKED"
        assert lab.coord.fault_reason == "Required bag recorder failed"
    finally:
        release.set()
        await asyncio.wait_for(task, 2)


async def test_disarm_cancelled_during_zero_still_cleans_trial(lab):
    trial = await running_trial(lab)

    async def cancelled_zero(*args):
        raise asyncio.CancelledError

    lab.coord._zero = cancelled_zero
    with pytest.raises(asyncio.CancelledError):
        await lab.coord.disarm()
    assert lab.coord.state == "DISARMED"
    assert_trial_released(lab, trial)


def fail_model_stop(lab, trial, failure):
    run = lab.robot.run_supervisor_cmd

    async def unconfirmed(payload):
        if payload["action"] == "stop_job" and payload["job_id"] == trial.trial_id:
            lab.robot.supervisor_cmds.append(payload)
            if failure == "exception":
                raise RuntimeError("Model stop unavailable")
            return {"ok": False, "job": lab.robot.jobs[trial.trial_id].copy()}
        if payload["action"] == "stop_all":
            lab.robot.supervisor_cmds.append(payload)
            for job in lab.robot.jobs.values():
                if job["role"] != "recorder":
                    job["state"] = "STOPPED"
            return {"ok": True, "jobs": lab.robot.jobs.copy()}
        return await run(payload)

    lab.robot.run_supervisor_cmd = unconfirmed


def assert_trial_claims_retained(lab, trial):
    assert trial.stopping and not trial.cleanup_complete
    for resource in ["gpu_model_slot", "camera_rgb", "lidar_scan", "motion_lease", "bag_io"]:
        with pytest.raises(ResourceBusyError):
            lab.app.state.runner_manager.claims.acquire("next", [resource])


@pytest.mark.parametrize("transition, expected", [("estop", "ESTOP_LATCHED"), ("disarm", "DISARMED")])
@pytest.mark.parametrize("failure", ["response", "exception"])
async def test_safety_stop_survives_unconfirmed_model_stop(lab, transition, expected, failure):
    trial = await running_trial(lab)
    fail_model_stop(lab, trial, failure)
    events = []
    lab.coord.broadcast = lambda event: collect_event(events, event)

    response = await lab.client.post("/api/safety/" + transition)

    assert response.status_code == 200
    assert response.json()["safety_state"] == lab.coord.state == expected
    assert any(e.get("type") == "safety.state" and e.get("safety_state") == expected for e in events)
    if transition == "estop":
        assert {"action": "stop_all", "estop": True} in lab.robot.supervisor_cmds
        assert lab.robot.jobs[trial.trial_id]["state"] == "STOPPED"
    else:
        assert lab.robot.jobs[trial.trial_id]["state"] == "RUNNING"
    assert_trial_claims_retained(lab, trial)


@pytest.mark.parametrize("failure", ["response", "exception"])
async def test_manual_override_rejects_unconfirmed_managed_trial_stop(lab, failure):
    trial = await running_trial(lab)
    fail_model_stop(lab, trial, failure)

    with pytest.raises(HTTPException) as rejected:
        await lab.coord.manual_override("ctrl", lab.body["control_lease_id"])

    assert rejected.value.status_code == 409
    assert lab.coord.state != "ARMED_MANUAL"
    assert_trial_claims_retained(lab, trial)


async def test_estop_stop_all_and_broadcast_do_not_wait_for_trial_cleanup(lab):
    trial = await running_trial(lab)
    run = lab.robot.run_supervisor_cmd
    stopping, stopped_all, broadcast, release = (asyncio.Event() for _ in range(4))

    async def delayed_stop(payload):
        if payload["action"] == "stop_job" and payload["job_id"] == trial.trial_id:
            stopping.set()
            await release.wait()
        if payload["action"] == "stop_all":
            assert payload["estop"] is True
            lab.robot.supervisor_cmds.append(payload)
            stopped_all.set()
            return {"ok": True, "jobs": {}}
        return await run(payload)

    async def receive(event):
        if event.get("type") == "safety.state" and event.get("safety_state") == "ESTOP_LATCHED":
            broadcast.set()

    lab.robot.run_supervisor_cmd = delayed_stop
    lab.coord.broadcast = receive
    task = asyncio.create_task(lab.client.post("/api/safety/estop"))
    try:
        await asyncio.wait_for(stopping.wait(), 2)
        await asyncio.wait_for(asyncio.gather(stopped_all.wait(), broadcast.wait()), .5)
    finally:
        release.set()
        response = await asyncio.wait_for(task, 2)
    assert response.status_code == 200


async def test_production_asyncssh_transport_with_real_supervisor_cli_distinguishes_pre_spawn_from_post_spawn(
    lab, tmp_path
):
    import json
    import subprocess
    import sys
    from app.services.robot_transport import AsyncSSHTransport

    supervisor_py = ROOT / "robot_side" / "job_supervisor.py"
    state_dir = tmp_path / "sup_state"
    allowed_root = tmp_path / "goals"
    allowed_root.mkdir()
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"secret")

    class LocalSupervisorSSHConn:
        async def run(self, command, input=None, check=False):
            req = json.loads(input or "{}")
            req["state_dir"] = str(state_dir)
            if req.get("action") == "start_job" and req.get("path_checks"):
                # Map Linux path_check onto real local filesystem escape target
                req["path_checks"] = [
                    {"root": str(allowed_root), "path": str(outside), "directory": False}
                ]
            proc = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, str(supervisor_py)],
                input=json.dumps(req),
                text=True,
                capture_output=True,
                timeout=10,
            )
            if check and proc.returncode != 0:
                raise RuntimeError(f"SSH check=True failed (rc={proc.returncode})")
            return SimpleNamespace(stdout=proc.stdout, stderr=proc.stderr, exit_status=proc.returncode)

        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def connect_local(**_kw):
        return LocalSupervisorSSHConn()

    ssh_transport = AsyncSSHTransport(connect_fn=connect_local)
    await ssh_transport.connect(host="127.0.0.1", username="jetauto")

    orig_run = lab.robot.run_supervisor_cmd

    async def route_model_through_real_ssh_supervisor(payload):
        if payload.get("action") == "start_job" and payload.get("role") == "model":
            return await ssh_transport.run_supervisor_cmd(payload)
        return await orig_run(payload)

    lab.robot.run_supervisor_cmd = route_model_through_real_ssh_supervisor
    lab.body["parameters"] = {"goal": "escape.png"}

    # 1. Real job_supervisor.py exits 1 with PRE_SPAWN_REJECTED (spawned=False) -> AsyncSSHTransport
    # parses structured JSON -> RunnerManager releases all 5 claims!
    resp = await lab.client.post(PROFILE + "/launch", json=lab.body)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Process did not start"
    mgr = lab.app.state.runner_manager
    mgr.claims.acquire("probe", ["gpu_model_slot", "camera_rgb", "lidar_scan", "motion_lease", "bag_io"])
    mgr.claims.release("probe")

    # 2. By contrast, a non-PRE_SPAWN_REJECTED ok:False response (e.g. post-spawn persistence error)
    # MUST retain all 5 claims fail-closed!
    await lab.coord.on_robot_state(dict(state="DISARMED", session_epoch=0, generation_id=0))

    async def post_spawn_persist_error(payload):
        if payload["action"] == "start_job" and payload.get("role") == "model":
            return {"ok": False, "error": "post-spawn persist error", "error_code": "SUPERVISOR_ERROR"}
        if payload["action"] == "stop_job" and not payload["job_id"].startswith("bag-"):
            return {"ok": True, "job": {"job_id": payload["job_id"], "state": "STARTING"}}
        return await orig_run(payload)

    lab.robot.run_supervisor_cmd = post_spawn_persist_error
    resp2 = await lab.client.post(PROFILE + "/launch", json=lab.body)
    assert resp2.status_code == 409
    for resource in ["gpu_model_slot", "camera_rgb", "lidar_scan", "motion_lease", "bag_io"]:
        with pytest.raises(ResourceBusyError):
            mgr.claims.acquire("blocked", [resource])

