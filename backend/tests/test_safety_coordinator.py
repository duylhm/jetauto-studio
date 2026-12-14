import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest
import websockets
import yaml

from app.config import StudioSettings
from app.main import create_app
from app.models.schemas import RobotResourceMetrics, SafetyState, TopicHealthStatus
from app.services.robot_transport import AsyncSSHTransport, parse_meminfo_mib
from app.services.rosbridge_client import RosbridgeClient
from app.services.safety_coordinator import SafetyCoordinator
from robot_side.motion_safety_gate import SafetyGateCore


REPO_ROOT = Path(__file__).resolve().parents[2]
AUTH_HEADERS = {
    "Authorization": "Bearer secret-tok",
    "Origin": "http://localhost:5173",
}


def settings_for(tmp_path: Path) -> StudioSettings:
    return StudioSettings(
        session_token="secret-tok",
        db_path=tmp_path / "studio.db",
        lockfile_path=tmp_path / "studio.lock",
        enable_instance_lock=False,
    )


class FakeTransport:
    def __init__(self, connected: bool = True, metrics: RobotResourceMetrics | None = None):
        self.is_connected = connected
        self.host: str | None = "192.168.1.50" if connected else None
        self.tunneled_port: int | None = 19090 if connected else None
        self.metrics = metrics or RobotResourceMetrics(
            mem_available_mib=1520,
            swap_free_mib=3900,
            disk_free_mib=6120,
            wifi_ssid="PTN HTTT",
        )
        self.connect_calls: list[dict[str, Any]] = []
        self.disconnect_calls = 0
        self.tunnel_ports_requested: list[int] = []
        self.supervisor_cmds: list[dict[str, Any]] = []
        self.restarted_services: list[str] = []
        self.zero_velocity_calls = 0

    async def connect(
        self,
        host: str,
        port: int = 22,
        username: str = "jetauto",
        auth_mode: str = "key",
        key_path: str | None = None,
        password: str | None = None,
    ) -> None:
        self.connect_calls.append(
            {
                "host": host,
                "port": port,
                "username": username,
                "auth_mode": auth_mode,
                "key_path": key_path,
                "password": password,
            }
        )
        self.is_connected = True
        self.host = host

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.is_connected = False
        self.tunneled_port = None

    async def open_local_tunnel(self, remote_port: int = 9090) -> int:
        self.tunnel_ports_requested.append(remote_port)
        self.tunneled_port = 29090
        return 29090

    async def run_supervisor_cmd(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.supervisor_cmds.append(dict(payload))
        if payload["action"] == "stop_job":
            return {"ok": True, "job": {"job_id": payload["job_id"], "state": "STOPPED"}}
        return {"ok": True, "jobs": {}}

    async def sftp_put_atomic(self, local_path: Path | str, remote_path: str) -> None:
        return None

    async def sftp_get_atomic(self, remote_path: str, local_path: Path | str) -> None:
        return None

    async def remote_sha256(self, remote_path: str) -> str:
        return "0" * 64

    async def probe_system_health(self) -> RobotResourceMetrics:
        return self.metrics

    async def restart_ros_service(self, service_name: str = "start_app_node.service") -> str:
        self.restarted_services.append(service_name)
        return f"Restarted {service_name}"

    async def ssh_zero_velocity(self, reason: str = "estop") -> None:
        self.zero_velocity_calls += 1


class FakeRosbridge:
    def __init__(self, connected: bool = True):
        self.is_connected = connected
        self._wall_clock = lambda: .2
        self.connected_url: str | None = None
        self.teleop_Log: list[dict[str, Any]] = []
        self.safety_cmds: list[dict[str, Any]] = []
        self.competing_publishers: list[str] = []
        self.latest_robot_safety_state: dict[str, Any] | None = None
        self.camera_health_snapshot = TopicHealthStatus(
            topic="/astra_cam/rgb/camera_info",
            hz=25.0,
            age_sec=0.04,
            status="healthy",
        )
        self._safety_state_cb = None
        self._runner_status_cb = None
        self._telemetry_cb = None
        self._disconnect_cb = None

    def set_callbacks(
        self,
        on_safety_state=None,
        on_runner_status=None,
        on_telemetry=None,
        on_disconnect=None,
    ) -> None:
        self._safety_state_cb = on_safety_state
        self._runner_status_cb = on_runner_status
        self._telemetry_cb = on_telemetry
        self._disconnect_cb = on_disconnect

    async def connect(self, url: str) -> None:
        self.connected_url = url
        self.is_connected = True

    async def disconnect(self) -> None:
        self.is_connected = False

    async def publish_teleop(
        self,
        v: float,
        w: float,
        session_epoch: int,
        seq: int,
        lease_id: str,
    ) -> None:
        if not self.is_connected:
            raise ConnectionError("Rosbridge not connected")
        self.teleop_Log.append(
            {
                "v": v,
                "w": w,
                "session_epoch": session_epoch,
                "seq": seq,
                "lease_id": lease_id,
            }
        )

    async def publish_safety_cmd(self, command: str, **fields: Any) -> None:
        if not self.is_connected:
            raise ConnectionError("Rosbridge not connected")
        self.safety_cmds.append({"command": command, **fields})
        if command == "DISARM" and self._safety_state_cb:
            await self._safety_state_cb({"state": "DISARMED"})

    async def command_and_wait(self, command, expected_state, before_send=None, **fields):
        if before_send:
            before_send()
        await self.publish_safety_cmd(command, **fields)
        return {"state": expected_state, "session_epoch": fields.get("session_epoch", 0)}

    async def query_cmd_vel_publishers(self) -> list[str]:
        return list(self.competing_publishers)

    def get_camera_health(self) -> TopicHealthStatus | None:
        return self.camera_health_snapshot if self.is_connected else None

    def mark_camera_fault(self, robot_stamp=None):
        self.camera_health_snapshot = None


def test_observer_disconnect_preserves_controller_while_controller_disconnect_disarms(tmp_path: Path):
    transport = FakeTransport(connected=True)
    rosbridge = FakeRosbridge(connected=True)
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=rosbridge)
    ws_headers = {"Origin": "http://localhost:5173", "Host": "127.0.0.1:8000"}

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        with client.websocket_connect(
            "/ws?token=secret-tok&client_id=tab-ctrl",
            headers=ws_headers,
        ) as ws_ctrl:
            welcome_ctrl = ws_ctrl.receive_json()
            assert welcome_ctrl["type"] == "session.welcome"
            assert welcome_ctrl["role"] == "controller"
            assert welcome_ctrl["lease_owner_client_id"] == "tab-ctrl"
            lease_id = welcome_ctrl["control_lease_id"]
            assert lease_id
            initial_state_evt = ws_ctrl.receive_json()
            assert initial_state_evt["type"] == "safety.state"

            arm_resp = client.post(
                "/api/safety/arm-manual",
                json={"client_id": "tab-ctrl", "control_lease_id": lease_id},
                headers=AUTH_HEADERS,
            )
            assert arm_resp.status_code == 200
            arm_data = arm_resp.json()
            assert arm_data["safety_state"] == "ARMED_MANUAL"
            assert arm_data["control_lease_id"] == lease_id
            assert arm_data["teleop_lease_ms"] == 250

            armed_evt = ws_ctrl.receive_json()
            assert armed_evt["type"] == "safety.state"
            assert armed_evt["safety_state"] == "ARMED_MANUAL"

            safety_cmd_count_before_obs = len(rosbridge.safety_cmds)

            # Observer connects and disconnects: controller MUST stay ARMED_MANUAL
            with client.websocket_connect(
                "/ws?token=secret-tok&client_id=tab-obs",
                headers=ws_headers,
            ) as ws_obs:
                welcome_obs = ws_obs.receive_json()
                assert welcome_obs["type"] == "session.welcome"
                assert welcome_obs["role"] == "observer"
                assert welcome_obs["lease_owner_client_id"] == "tab-ctrl"
                assert ws_obs.receive_json()["type"] == "safety.state"

            assert app.state.safety_coordinator.state == SafetyState.ARMED_MANUAL
            assert app.state.safety_coordinator.lease_owner_client_id == "tab-ctrl"
            assert len(rosbridge.safety_cmds) == safety_cmd_count_before_obs

        # Active controller ws_ctrl closed: MUST immediately disarm and publish zero velocity
        assert app.state.safety_coordinator.state == SafetyState.DISARMED
        assert app.state.safety_coordinator.control_lease_id is None
        assert rosbridge.teleop_Log[-1]["v"] == 0.0
        assert rosbridge.teleop_Log[-1]["w"] == 0.0
        assert rosbridge.safety_cmds[-1]["command"] == "DISARM"


async def test_stale_epoch_non_increasing_seq_and_wrong_lease_teleop_rejected(tmp_path: Path):
    transport = FakeTransport(connected=True)
    rosbridge = FakeRosbridge(connected=True)
    coord = SafetyCoordinator(settings=settings_for(tmp_path), transport=transport, rosbridge=rosbridge)

    lease = coord.claim_control("tab-1")
    assert lease.role == "controller"
    assert lease.control_lease_id is not None

    arm_res = await coord.arm_manual("tab-1")
    epoch = arm_res.session_epoch
    lease_id = arm_res.control_lease_id

    # Valid packet seq=10
    accepted = await coord.handle_teleop_cmd(
        client_id="tab-1",
        control_lease_id=lease_id,
        session_epoch=epoch,
        seq=10,
        v=0.18,
        w=-0.20,
    )
    assert accepted is True
    assert len(rosbridge.teleop_Log) == 1
    assert rosbridge.teleop_Log[-1]["seq"] == 10

    # Duplicate seq=10 and out-of-order seq=9 MUST be rejected
    assert not await coord.handle_teleop_cmd("tab-1", lease_id, epoch, 10, 0.15, 0.0)
    assert not await coord.handle_teleop_cmd("tab-1", lease_id, epoch, 9, 0.15, 0.0)
    assert len(rosbridge.teleop_Log) == 1

    # Stale session_epoch MUST be rejected even with larger seq
    assert not await coord.handle_teleop_cmd("tab-1", lease_id, epoch - 1, 20, 0.15, 0.0)
    assert len(rosbridge.teleop_Log) == 1

    # Wrong client_id or wrong control_lease_id MUST be rejected
    assert not await coord.handle_teleop_cmd("tab-2", lease_id, epoch, 21, 0.15, 0.0)
    assert not await coord.handle_teleop_cmd("tab-1", "lease-wrong", epoch, 22, 0.15, 0.0)
    assert len(rosbridge.teleop_Log) == 1

    # Next strictly increasing seq=11 is clamped to verified envelope and forwarded
    assert await coord.handle_teleop_cmd("tab-1", lease_id, epoch, 11, 0.99, -0.99)
    assert len(rosbridge.teleop_Log) == 2
    assert rosbridge.teleop_Log[-1]["v"] == pytest.approx(0.22)
    assert rosbridge.teleop_Log[-1]["w"] == pytest.approx(-0.55)


async def test_reconnect_forces_disarmed_from_armed_but_preserves_latches(tmp_path: Path):
    transport = FakeTransport(connected=True)
    rosbridge = FakeRosbridge(connected=True)
    coord = SafetyCoordinator(settings=settings_for(tmp_path), transport=transport, rosbridge=rosbridge)

    coord.claim_control("tab-1")
    await coord.arm_manual("tab-1")
    assert coord.state == SafetyState.ARMED_MANUAL

    await coord.on_reconnect()
    assert coord.state == SafetyState.DISARMED
    assert rosbridge.teleop_Log[-1]["v"] == 0.0
    assert rosbridge.teleop_Log[-1]["w"] == 0.0

    # Autonomous state also drops to DISARMED on reconnect
    coord.set_autonomous_armed(trial_id="trial-01", generation_id=1)
    assert coord.state == SafetyState.ARMED_AUTONOMOUS
    await coord.on_reconnect()
    assert coord.state == SafetyState.DISARMED
    assert coord.active_trial_id is None

    # ESTOP_LATCHED and FAULT_LOCKED reconciled from robot or local latch MUST be preserved
    await coord.on_reconnect(robot_state={"state": "FAULT_LOCKED", "fault_reason": "camera stalled"})
    assert coord.state == SafetyState.FAULT_LOCKED
    assert coord.fault_reason == "camera stalled"

    await coord.trigger_estop(reason="bench_estop")
    await coord.on_reconnect(robot_state={"state": "DISARMED"})
    assert coord.state == SafetyState.ESTOP_LATCHED

    rosbridge.camera_health_snapshot = TopicHealthStatus(
        topic="/astra_cam/rgb/camera_info", hz=25, age_sec=0.04, status="healthy")
    cleared = await coord.clear_latch(client_id="tab-1", keys_idle=True, confirm_clear=True)
    assert cleared.safety_state == SafetyState.DISARMED


@pytest.mark.parametrize("autonomous", [False, True])
@pytest.mark.parametrize("clear_stamp", [900, 1000, 3000, None])
async def test_clear_after_arm_reconciles_restart_only_with_ordered_ack(tmp_path, autonomous, clear_stamp):
    transport, ros = FakeTransport(), FakeRosbridge()
    ros._wall_clock = lambda: 0.0
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    coord.claim_control("owner")

    async def command(command, expected_state, before_send=None, **fields):
        if before_send:
            before_send()
        ack = dict(state=expected_state, session_epoch=fields.get("session_epoch", 1),
                   generation_id=fields.get("generation_id", 0), active_trial_id=fields.get("trial_id"))
        stamp = clear_stamp if command == "CLEAR_LATCH" else 1000
        if stamp is not None:
            ack["stamp_ms"] = stamp
        await coord.on_robot_state(ack)
        return ack

    ros.command_and_wait = command
    if autonomous:
        await coord.arm_autonomous("trial", 1, lambda: None)
        await coord.trigger_fault("camera stalled")
        ros.camera_health_snapshot = TopicHealthStatus(topic="/astra_cam/rgb/camera_info",
                                                       hz=25, age_sec=.04, status="healthy")
    else:
        await coord.arm_manual("owner")
        await coord.trigger_estop()
    if clear_stamp is None or clear_stamp <= 1000:
        with pytest.raises(HTTPException) as rejected:
            await coord.clear_latch("owner", True, True)
        assert rejected.value.status_code == 409
        with pytest.raises(HTTPException):
            await coord.verify_safe_to_restart_ros()
        return
    await coord.clear_latch("owner", True, True)
    assert coord.state == SafetyState.DISARMED
    assert coord.disarm_confirmed
    assert coord.robot_reported_state == SafetyState.DISARMED
    await coord.verify_safe_to_restart_ros()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        response = await client.post("/api/robot/restart-ros")
    assert response.status_code == 200
    assert response.json()["restarted"] is True
    assert transport.restarted_services == ["start_app_node.service"]


async def test_clear_waits_for_ack_newer_than_latest_latch_over_rosbridge(tmp_path):
    packets, received = asyncio.Queue(), asyncio.Queue()
    clearing = asyncio.Event()

    def report(state, stamp):
        data = dict(state=state, stamp=stamp, session_epoch=1, generation_id=0)
        return json.dumps(dict(topic="/jetauto_studio/safety_state",
                               msg=dict(data=json.dumps(data))))

    class Socket:
        def __aiter__(self):
            return self

        async def __anext__(self):
            return await packets.get()

        async def send(self, raw):
            packet = json.loads(raw)
            if packet["topic"] != "/jetauto_studio/safety_cmd":
                return
            fields = json.loads(packet["msg"]["data"])
            if fields["command"] == "ARM_MANUAL":
                packets.put_nowait(report("ARMED_MANUAL", 100))
            elif fields["command"] == "CLEAR_LATCH":
                clearing.set()

    ros = RosbridgeClient()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control("owner")
    ros.query_cmd_vel_publishers = FakeRosbridge().query_cmd_vel_publishers

    async def observe(data):
        await coord.on_robot_state(data)
        received.put_nowait(data)

    ros.set_callbacks(on_safety_state=observe)
    ros._ws, ros.is_connected = Socket(), True
    reader = asyncio.create_task(ros._receive())
    pending = None
    try:
        await coord.arm_manual("owner")
        assert (await received.get())["stamp"] == 100
        packets.put_nowait(report("ESTOP_LATCHED", 300))
        assert (await received.get())["stamp"] == 300
        # A pending DISARM requires authoritative confirmation before restart.
        await coord.disarm()
        pending = asyncio.create_task(coord.clear_latch("owner", True, True))
        await asyncio.wait_for(clearing.wait(), 1)
        packets.put_nowait(report("DISARMED", 200))
        assert (await received.get())["stamp"] == 200
        # Drain runnable command/wait tasks without a wall-clock timing race.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not pending.done()
        assert coord.state == "ESTOP_LATCHED"
        assert not coord.disarm_confirmed
        with pytest.raises(HTTPException):
            await coord.verify_safe_to_restart_ros()

        packets.put_nowait(report("DISARMED", 350))
        assert (await asyncio.wait_for(pending, 1)).safety_state == "DISARMED"
        assert coord.disarm_confirmed
        await coord.verify_safe_to_restart_ros()
    finally:
        if pending:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.parametrize("evidence", [
    {"stamp": 200, "session_epoch": 1}, {"stamp": 300, "session_epoch": 1},
    {"session_epoch": 1}, {"stamp": 0, "session_epoch": 1},
    {"stamp": float("inf"), "session_epoch": 1},
    {"stamp": float("nan"), "session_epoch": 1},
    {"stamp": 350}, {"stamp": 350, "session_epoch": True},
    {"stamp": 350, "session_epoch": 1.0}, {"stamp": 350, "session_epoch": 0},
])
async def test_clear_rejects_invalid_evidence_after_stamped_latch(tmp_path, evidence):
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control("owner")
    await coord.on_robot_state(dict(state="ARMED_MANUAL", stamp=100, session_epoch=1))
    await coord.on_robot_state(dict(state="ESTOP_LATCHED", stamp=300, session_epoch=1))
    await coord.disarm()

    async def acknowledge(command, expected_state, before_send, **fields):
        before_send()
        assert fields["session_epoch"] == 1
        return dict(state=expected_state, **evidence)

    ros.command_and_wait = acknowledge
    with pytest.raises(HTTPException) as rejected:
        await coord.clear_latch("owner", True, True)
    assert rejected.value.status_code == 409
    assert coord.state == "ESTOP_LATCHED" and not coord.disarm_confirmed
    assert coord.robot_reported_state == "ESTOP_LATCHED"
    with pytest.raises(HTTPException):
        await coord.verify_safe_to_restart_ros()


async def test_clear_requires_ack_after_autonomous_arm_clock_skew_boundary(tmp_path):
    ros = FakeRosbridge()
    ros._wall_clock = lambda: 100.1
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control("owner")
    coord.set_autonomous_armed("trial", 1)
    await coord.on_robot_state(dict(state="ESTOP_LATCHED", stamp=100.14, session_epoch=0))
    stamp = 100.15

    async def acknowledge(command, expected_state, before_send, **fields):
        before_send()
        return dict(state=expected_state, stamp=stamp, session_epoch=fields["session_epoch"])

    ros.command_and_wait = acknowledge
    with pytest.raises(HTTPException):
        await coord.clear_latch("owner", True, True)
    assert coord.state == "ESTOP_LATCHED"
    stamp = 100.151
    assert (await coord.clear_latch("owner", True, True)).safety_state == "DISARMED"
    await coord.verify_safe_to_restart_ros()


@pytest.mark.parametrize("delayed", [
    {"state": "ESTOP_LATCHED", "stamp": 200},
    {"state": "FAULT_LOCKED", "stamp": 300},
    {"state": "DISARMED"},
])
async def test_rosbridge_command_ignores_stale_latch_and_unstamped_reports(delayed):
    ros = RosbridgeClient()
    ros.is_connected = True
    ros.latest_robot_safety_state = dict(state="ESTOP_LATCHED", stamp=300, session_epoch=1)
    sent = asyncio.Event()

    async def publish(command, **fields):
        sent.set()

    ros.publish_safety_cmd = publish
    pending = asyncio.create_task(ros.command_and_wait("CLEAR_LATCH", "DISARMED", session_epoch=1))
    try:
        await sent.wait()
        ros.latest_robot_safety_state = dict(delayed, session_epoch=1)
        ros._state_version += 1
        ros._state_changed.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not pending.done()
        ros.latest_robot_safety_state = dict(state="DISARMED", stamp=350, session_epoch=1)
        ros._state_version += 1
        ros._state_changed.set()
        assert (await pending)["stamp"] == 350
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_restart_ros_returns_409_while_armed_and_200_when_disarmed_or_latched(tmp_path: Path):
    transport = FakeTransport(connected=True)
    rosbridge = FakeRosbridge(connected=True)
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=rosbridge)
    coord: SafetyCoordinator = app.state.safety_coordinator

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        # 200 when DISARMED
        ok_disarmed = await client.post("/api/robot/restart-ros", json={}, headers=AUTH_HEADERS)
        assert ok_disarmed.status_code == 200
        assert ok_disarmed.json()["restarted"] is True
        assert ok_disarmed.json()["service_name"] == "start_app_node.service"

        # 409 when ARMED_MANUAL
        coord.claim_control("tab-1")
        await coord.arm_manual("tab-1")
        conflict_manual = await client.post("/api/robot/restart-ros", json={}, headers=AUTH_HEADERS)
        assert conflict_manual.status_code == 409

        # 409 when ARMED_AUTONOMOUS
        await coord.disarm()
        coord.set_autonomous_armed(trial_id="trial-99", generation_id=1)
        conflict_auto = await client.post("/api/robot/restart-ros", json={}, headers=AUTH_HEADERS)
        assert conflict_auto.status_code == 409

        # 200 when ESTOP_LATCHED
        await coord.trigger_estop(reason="operator_estop")
        await coord.on_robot_state({"state": "ESTOP_LATCHED", "session_epoch": coord.session_epoch})
        ok_estop = await client.post("/api/robot/restart-ros", headers=AUTH_HEADERS)
        assert ok_estop.status_code == 200
        assert ok_estop.json()["safety_state"] == "ESTOP_LATCHED"


def test_check_gpu_admission_excludes_zram_swap_and_checks_disk(tmp_path: Path):
    coord = SafetyCoordinator(
        settings=settings_for(tmp_path),
        transport=FakeTransport(),
        rosbridge=FakeRosbridge(),
    )

    # Low MemAvailable (750 MiB < 900 MiB) MUST reject even when SwapFree is 3500 MiB
    low_ram_high_swap = RobotResourceMetrics(
        mem_available_mib=750,
        swap_free_mib=3500,
        disk_free_mib=6000,
    )
    with pytest.raises(HTTPException) as exc_ram:
        coord.check_gpu_admission(low_ram_high_swap)
    assert exc_ram.value.status_code == 409

    # Low DiskFree (1500 MiB < 1536 MiB) MUST reject
    low_disk = RobotResourceMetrics(
        mem_available_mib=1400,
        swap_free_mib=0,
        disk_free_mib=1500,
    )
    with pytest.raises(HTTPException) as exc_disk:
        coord.check_gpu_admission(low_disk)
    assert exc_disk.value.status_code == 409

    # Exact threshold boundary (900 MiB RAM, 1536 MiB disk, 0 swap) passes
    admitted = RobotResourceMetrics(
        mem_available_mib=900,
        swap_free_mib=0,
        disk_free_mib=1536,
    )
    coord.check_gpu_admission(admitted)


async def test_estop_latches_forwards_to_rosbridge_and_falls_back_to_ssh(tmp_path: Path):
    transport = FakeTransport(connected=True)
    rosbridge = FakeRosbridge(connected=True)
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=rosbridge)
    coord: SafetyCoordinator = app.state.safety_coordinator

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        lease = coord.claim_control("tab-1").control_lease_id
        await coord.arm_manual("tab-1")

        # 1. Rosbridge connected -> E-STOP forwarded over rosbridge, no SSH fallback needed
        r_estop = await client.post(
            "/api/safety/estop",
            json={"reason": "spacebar_shortcut", "client_id": "tab-1"},
            headers=AUTH_HEADERS,
        )
        assert r_estop.status_code == 200
        body = r_estop.json()
        assert body["safety_state"] == "ESTOP_LATCHED"
        assert body["ssh_fallback_used"] is False
        assert any(c["command"] == "ESTOP" for c in rosbridge.safety_cmds)

        # System health endpoint reflects synchronized ESTOP_LATCHED state
        r_health = await client.get("/api/system/health")
        assert r_health.json()["safety_state"] == "ESTOP_LATCHED"

        # Clear latch rejects held keys or unconfirmed clear
        r_held = await client.post(
            "/api/safety/clear",
            json={"client_id": "tab-1", "control_lease_id": lease, "keys_idle": False, "confirm_clear": True},
            headers=AUTH_HEADERS,
        )
        assert r_held.status_code == 409

        r_clear = await client.post(
            "/api/safety/clear",
            json={"client_id": "tab-1", "control_lease_id": lease, "keys_idle": True, "confirm_clear": True},
            headers=AUTH_HEADERS,
        )
        assert r_clear.status_code == 200
        assert r_clear.json()["safety_state"] == "DISARMED"

        # 2. Rosbridge disconnected -> E-STOP triggers best-effort SSH fallback (stop_all + zero vel)
        rosbridge.is_connected = False
        r_fallback = await client.post(
            "/api/safety/estop",
            json={"reason": "rosbridge_lost_emergency"},
            headers=AUTH_HEADERS,
        )
        assert r_fallback.status_code == 200
        fb_body = r_fallback.json()
        assert fb_body["safety_state"] == "ESTOP_LATCHED"
        assert fb_body["ssh_fallback_used"] is True
        assert {"action": "stop_all", "estop": True} in transport.supervisor_cmds
        assert transport.zero_velocity_calls == 1


async def test_arm_manual_competing_publishers_connect_status_and_disconnect(tmp_path: Path):
    transport = FakeTransport(connected=False)
    rosbridge = FakeRosbridge(connected=False)
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=rosbridge)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
            # Connect robot via SSH + local tunnel :9090
            r_conn = await client.post(
                "/api/robot/connect",
                json={
                    "host": "192.168.1.88",
                    "username": "jetauto",
                    "rosbridge_remote_port": 9090,
                    "video_port": 8080,
                    "profile_name": "lab-bench",
                },
                headers=AUTH_HEADERS,
            )
            assert r_conn.status_code == 200
            status_json = r_conn.json()
            assert status_json["connected"] is True
            assert status_json["ssh_connected"] is True
            assert status_json["rosbridge_connected"] is True
            assert status_json["safety_state"] == "DISARMED"
            assert status_json["tunneled_rosbridge_port"] == 29090
            assert rosbridge.connected_url == "ws://127.0.0.1:29090"

            # Arm without control lease -> 409
            r_no_lease = await client.post(
                "/api/safety/arm-manual",
                json={"client_id": "tab-unclaimed"},
                headers=AUTH_HEADERS,
            )
            assert r_no_lease.status_code == 409

            # Claim lease, but competing cmd_vel publisher present -> 409 with offending_publishers
            lease = app.state.safety_coordinator.claim_control("tab-1").control_lease_id
            rosbridge.competing_publishers = ["/hiwonder_app_node"]
            r_competing = await client.post(
                "/api/safety/arm-manual",
                json={"client_id": "tab-1", "control_lease_id": lease},
                headers=AUTH_HEADERS,
            )
            assert r_competing.status_code == 409
            assert r_competing.json()["offending_publishers"] == ["/hiwonder_app_node"]
            assert app.state.safety_coordinator.state == SafetyState.DISARMED

            # Clear competing publisher -> arm succeeds, then disconnect disarms and closes tunnel
            rosbridge.competing_publishers = ["/JETAUTO_SAFETY_GATE"]
            r_armed = await client.post(
                "/api/safety/arm-manual",
                json={"client_id": "tab-1", "control_lease_id": lease},
                headers=AUTH_HEADERS,
            )
            assert r_armed.status_code == 200
            assert r_armed.json()["safety_state"] == "ARMED_MANUAL"

            r_status = await client.get("/api/robot/status", headers=AUTH_HEADERS)
            assert r_status.status_code == 200
            assert r_status.json()["resources"]["mem_available_mib"] == 1520
            assert r_status.json()["camera_health"]["status"] == "healthy"

            r_disc = await client.post("/api/robot/disconnect", headers=AUTH_HEADERS)
            assert r_disc.status_code == 200
            assert r_disc.json()["connected"] is False
            assert r_disc.json()["safety_state"] == "DISARMED"


def test_observer_ws_can_trigger_estop_and_manual_override_handover(tmp_path: Path):
    transport = FakeTransport(connected=True)
    rosbridge = FakeRosbridge(connected=True)
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=rosbridge)
    ws_headers = {"Origin": "http://localhost:5173", "Host": "127.0.0.1:8000"}

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        with client.websocket_connect("/ws?token=secret-tok&client_id=tab-1", headers=ws_headers) as ws1:
            welcome1 = ws1.receive_json()
            lease_id = welcome1["control_lease_id"]
            ws1.receive_json()  # initial safety.state

            # Simulate autonomous trial running, then safe manual_override handover
            app.state.safety_coordinator.set_autonomous_armed(trial_id="trial-7", generation_id=2)
            ws1.send_json(
                {
                    "type": "safety.manual_override",
                    "client_id": "tab-1",
                    "control_lease_id": lease_id,
                }
            )
            override_evt = ws1.receive_json()
            assert override_evt["type"] == "safety.state"
            assert override_evt["safety_state"] == "ARMED_MANUAL"
            assert override_evt["active_trial_id"] is None

            # Observer tab connects and triggers global E-STOP over WS
            with client.websocket_connect("/ws?token=secret-tok&client_id=tab-2", headers=ws_headers) as ws2:
                assert ws2.receive_json()["role"] == "observer"
                ws2.receive_json()  # initial safety.state
                ws2.send_json({"type": "safety.estop", "client_id": "tab-2", "reason": "observer_spacebar"})
                estop_evt = ws2.receive_json()
                assert estop_evt["type"] == "safety.state"
                assert estop_evt["safety_state"] == "ESTOP_LATCHED"


async def test_asyncssh_transport_tunnel_stdin_supervisor_and_meminfo(tmp_path: Path):
    sample_meminfo = (
        "MemTotal:        4059100 kB\n"
        "MemFree:          210000 kB\n"
        "MemAvailable:     768000 kB\n"
        "SwapTotal:       4059092 kB\n"
        "SwapFree:        3584000 kB\n"
    )
    mem_mib, swap_mib = parse_meminfo_mib(sample_meminfo)
    assert mem_mib == 750
    assert swap_mib == 3500

    ran_commands: list[tuple[str, str | None]] = []
    forwarded: list[tuple[str, int, str, int]] = []
    sftp_ops: list[tuple[str, Any]] = []

    class DummyListener:
        def __init__(self):
            self.closed = False

        def get_port(self) -> int:
            return 49152

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    class DummyRunResult:
        def __init__(self, stdout: str, exit_status: int = 0, stderr: str = ""):
            self.stdout = stdout
            self.exit_status = exit_status
            self.stderr = stderr

    class DummySFTP:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def put(self, local_file: str, remote_file: str) -> None:
            sftp_ops.append(("put", (local_file, remote_file)))

        async def posix_rename(self, oldpath: str, newpath: str) -> None:
            sftp_ops.append(("posix_rename", (oldpath, newpath)))

        async def get(self, remote_file: str, local_file: str) -> None:
            sftp_ops.append(("get", (remote_file, local_file)))
            Path(local_file).write_bytes(b"bag-bytes")

    class DummySSHConn:
        def __init__(self):
            self.closed = False

        async def forward_local_port(
            self,
            listen_host: str,
            listen_port: int,
            dest_host: str,
            dest_port: int,
        ) -> DummyListener:
            forwarded.append((listen_host, listen_port, dest_host, dest_port))
            return DummyListener()

        async def run(self, command: str, input: str | None = None, check: bool = False) -> DummyRunResult:
            ran_commands.append((command, input))
            if "job_supervisor.py" in command:
                return DummyRunResult(json.dumps({"ok": True, "job": {"job_id": "rec-1"}}))
            return DummyRunResult(
                json.dumps(
                    {
                        "mem_available_mib": 1024,
                        "swap_free_mib": 2048,
                        "disk_free_mib": 5000,
                        "wifi_ssid": "LabWiFi",
                    }
                )
            )

        def start_sftp_client(self) -> DummySFTP:
            return DummySFTP()

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    async def fake_connect(**kwargs: Any) -> DummySSHConn:
        return DummySSHConn()

    transport = AsyncSSHTransport(connect_fn=fake_connect)
    await transport.connect(host="192.168.1.50", username="jetauto")
    local_port = await transport.open_local_tunnel(remote_port=9090)
    assert local_port == 49152
    assert forwarded == [("127.0.0.1", 0, "127.0.0.1", 9090)]

    dangerous_payload = {
        "action": "start_job",
        "job_id": "rec-1",
        "argv": ["/usr/bin/python3", "runner.py", "--goal", "my goal; rm -rf /"],
    }
    resp = await transport.run_supervisor_cmd(dangerous_payload)
    assert resp["ok"] is True
    cmd_str, stdin_str = ran_commands[0]
    assert cmd_str == "/usr/bin/python3 /home/jetauto/jetauto_studio_agent/job_supervisor.py"
    assert json.loads(stdin_str or "") == dangerous_payload

    local_weight = tmp_path / "model.pth"
    local_weight.write_bytes(b"weights")
    await transport.sftp_put_atomic(local_weight, "/home/jetauto/models/custom.pth")
    assert sftp_ops[0] == ("put", (str(local_weight), "/home/jetauto/models/custom.pth.part"))
    assert sftp_ops[1] == (
        "posix_rename",
        ("/home/jetauto/models/custom.pth.part", "/home/jetauto/models/custom.pth"),
    )

    dest_bag = tmp_path / "pulled" / "run01.bag"
    await transport.sftp_get_atomic("/home/jetauto/bags/run01.bag", dest_bag)
    assert dest_bag.read_bytes() == b"bag-bytes"
    assert not Path(f"{dest_bag}.part").exists()

    await transport.disconnect()
    assert transport.is_connected is False


async def test_rosbridge_client_loopback_protocol_and_camera_freshness():
    received_by_server: list[dict[str, Any]] = []
    safety_states_seen: list[dict[str, Any]] = []
    disconnected_event = asyncio.Event()
    server_ready_messages = asyncio.Event()

    async def handler(ws):
        try:
            async for raw in ws:
                pkt = json.loads(raw)
                received_by_server.append(pkt)
                if len(received_by_server) >= 8:
                    server_ready_messages.set()
                if pkt.get("op") == "publish" and pkt.get("topic") == "/jetauto_studio/safety_cmd":
                    await ws.send(
                        json.dumps(
                            {
                                "op": "publish",
                                "topic": "/jetauto_studio/safety_state",
                                "msg": {
                                    "data": json.dumps(
                                        {
                                            "state": "DISARMED",
                                            "session_epoch": 1,
                                            "config_revision": 1,
                                        }
                                    )
                                },
                            }
                        )
                    )
                    # Advance both clocks once per received CameraInfo header.
                    for idx in range(12):
                        clock_now[0] = 100 + (idx + 1) * .04
                        await ws.send(
                            json.dumps(
                                {
                                    "op": "publish",
                                    "topic": "/astra_cam/rgb/camera_info",
                                    "msg": {
                                        "header": {
                                            "stamp": {"secs": 100, "nsecs": (idx + 1) * 40_000_000}
                                        }
                                    },
                                }
                            )
                        )
                        async with asyncio.timeout(1):
                            while client.frame_count <= idx:
                                await asyncio.sleep(0)
        except websockets.ConnectionClosed:
            return

    clock_now = [100.0]

    def fake_clock() -> float:
        return clock_now[0]

    client = RosbridgeClient(clock_fn=fake_clock, wall_clock_fn=fake_clock)
    client.set_callbacks(
        on_safety_state=safety_states_seen.append,
        on_disconnect=lambda: disconnected_event.set(),
    )

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        await client.connect(f"ws://127.0.0.1:{port}")
        await asyncio.wait_for(server_ready_messages.wait(), timeout=2.0)

        subscribed_topics = {
            m["topic"] for m in received_by_server if m.get("op") == "subscribe"
        }
        assert {
            "/jetauto_studio/safety_state",
            "/odom",
            "/scan",
            "/waypoint",
            "/astra_cam/rgb/camera_info",
        } <= subscribed_topics
        assert "/astra_cam/rgb/image_raw" not in subscribed_topics
        info = next(m for m in received_by_server if m["topic"] == "/astra_cam/rgb/camera_info")
        assert info["type"] == "sensor_msgs/CameraInfo"
        assert info["queue_length"] == 1

        await client.publish_safety_cmd("DISARM", reason="test")
        await client.publish_teleop(v=0.1, w=0.2, session_epoch=1, seq=1, lease_id="lease-1")

        for _ in range(30):
            if safety_states_seen and client.frame_count >= 12:
                break
            await asyncio.sleep(0.01)

        cam = client.get_camera_health()
        assert cam is not None
        assert cam.status == "healthy"
        assert cam.hz >= 10.0

        # Advance monotonic clock past 1.0s without new frames -> camera_health turns "fault"
        clock_now[0] += 1.5
        stale_cam = client.get_camera_health()
        assert stale_cam is not None
        assert stale_cam.status == "fault"

    await asyncio.wait_for(disconnected_event.wait(), timeout=2.0)
    assert client.is_connected is False


def test_task5_openapi_parity_with_frozen_contract(tmp_path: Path):
    contract = yaml.safe_load((REPO_ROOT / "contracts" / "openapi.yaml").read_text("utf-8"))
    live = create_app(settings_for(tmp_path)).openapi()

    assert "/ws" not in live["paths"]

    task5_routes = [
        ("/api/robot/connect", "post", "connectRobot", ("200", "401", "403", "502")),
        ("/api/robot/disconnect", "post", "disconnectRobot", ("200", "401", "403")),
        ("/api/robot/status", "get", "getRobotStatus", ("200", "401")),
        ("/api/robot/restart-ros", "post", "restartRosService", ("200", "401", "403", "409")),
        ("/api/safety/estop", "post", "triggerEstop", ("200", "401", "403")),
        ("/api/safety/clear", "post", "clearSafetyLatch", ("200", "401", "403", "409")),
        ("/api/safety/arm-manual", "post", "armManualTeleop", ("200", "401", "403", "409")),
        ("/api/safety/disarm", "post", "disarmSafety", ("200", "401", "403")),
    ]
    for path, method, op_id, expected_statuses in task5_routes:
        assert path in live["paths"], f"Missing {path}"
        route_spec = live["paths"][path][method]
        assert route_spec["operationId"] == op_id
        for code in expected_statuses:
            assert code in route_spec["responses"], f"Missing {code} on {method.upper()} {path}"

    for schema_name in (
        "RobotConnectRequest",
        "RobotResourceMetrics",
        "TopicHealthStatus",
        "RobotStatusResponse",
        "RestartRosRequest",
        "RestartRosResponse",
        "EstopRequest",
        "ClearLatchRequest",
        "ArmManualRequest",
        "ArmManualResponse",
        "DisarmRequest",
        "SafetyStateResponse",
    ):
        frozen_req = set(contract["components"]["schemas"][schema_name].get("required", []))
        live_req = set(live["components"]["schemas"][schema_name].get("required", []))
        assert live_req == frozen_req, f"Required mismatch on {schema_name}: {live_req} != {frozen_req}"


async def test_disarm_during_arm_publish_cannot_restore_manual_motion(tmp_path):
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control('controller')
    original = ros.publish_safety_cmd

    async def interrupted(command, **fields):
        await original(command, **fields)
        if command == 'ARM_MANUAL':
            await coord.disarm(reason='concurrent_disconnect')

    ros.publish_safety_cmd = interrupted
    with pytest.raises(HTTPException):
        await coord.arm_manual('controller')
    assert coord.state == SafetyState.DISARMED


async def test_repeated_robot_estop_snapshot_invalidates_inflight_clear(tmp_path):
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control('controller')
    await coord.trigger_estop()
    original = ros.publish_safety_cmd

    async def interrupted(command, **fields):
        await original(command, **fields)
        if command == 'CLEAR_LATCH':
            await coord.on_robot_state({'state': 'ESTOP_LATCHED', 'session_epoch': coord.session_epoch})

    ros.publish_safety_cmd = interrupted
    with pytest.raises(HTTPException):
        await coord.clear_latch('controller', True, True)
    assert coord.state == SafetyState.ESTOP_LATCHED


async def test_rosbridge_initial_state_and_command_ack_are_authoritative():
    async def handler(ws):
        async for raw in ws:
            packet = json.loads(raw)
            if packet.get('op') == 'subscribe' and packet.get('topic') == '/jetauto_studio/safety_state':
                await ws.send(json.dumps({'op': 'publish', 'topic': '/jetauto_studio/safety_state',
                    'msg': {'data': json.dumps({'state': 'FAULT_LOCKED', 'session_epoch': 9, 'fault_reason': 'camera stalled'})}}))
            if packet.get('op') == 'publish' and packet.get('topic') == '/jetauto_studio/safety_cmd':
                await ws.send(json.dumps({'op': 'publish', 'topic': '/jetauto_studio/safety_state',
                    'msg': {'data': json.dumps({'state': 'DISARMED', 'session_epoch': 9})}}))

    async with websockets.serve(handler, '127.0.0.1', 0) as server:
        client = RosbridgeClient()
        try:
            await client.connect(f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}')
            initial = await client.wait_for_safety_state()
            assert initial['state'] == 'FAULT_LOCKED'
            ack = await client.command_and_wait('CLEAR_LATCH', expected_state='DISARMED', keys_idle=True, fault_resolved=True)
            assert ack['state'] == 'DISARMED'
        finally:
            await client.disconnect()


async def test_health_event_has_contract_envelope(tmp_path):
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    events = []

    async def capture(packet):
        events.append(packet)

    coord.broadcast = capture
    await coord.broadcast_health()
    assert events[0]['type'] == 'robot.health'
    assert events[0]['disk_status'] == 'ok'
    assert events[0]['mem_available_mib'] == 1520
    assert events[0]['camera_status'] == 'healthy'


async def test_estop_reaches_robot_before_browser_broadcast(tmp_path):
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    checked = []

    async def stalled_browser(event):
        if event.get('safety_state') == 'ESTOP_LATCHED':
            assert any(cmd['command'] == 'ESTOP' for cmd in ros.safety_cmds)
            checked.append(True)

    coord.broadcast = stalled_browser
    await coord.trigger_estop()
    assert checked


async def test_estop_does_not_hide_unresolved_camera_fault(tmp_path):
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control('controller')
    await coord.on_reconnect({'state': 'FAULT_LOCKED', 'fault_reason': 'camera stalled'})
    await coord.trigger_estop()
    ros.camera_health_snapshot = TopicHealthStatus(topic='/astra_cam/rgb/camera_info', hz=0.0, age_sec=2, status='fault')
    with pytest.raises(HTTPException):
        await coord.clear_latch('controller', True, True)
    assert coord.state == SafetyState.ESTOP_LATCHED


async def test_ssh_loss_disarms_even_if_rosbridge_object_is_still_connected(tmp_path):
    transport, ros = FakeTransport(), FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), transport, ros)
    coord.claim_control('controller')
    await coord.arm_manual('controller')
    transport.is_connected = False
    await coord.broadcast_health()
    assert coord.state == SafetyState.DISARMED
    assert ros.teleop_Log[-1]['v'] == 0.0


async def test_task5_websocket_handshake_rejects_before_leasing(tmp_path):
    from starlette.websockets import WebSocketDisconnect
    app = create_app(settings_for(tmp_path), transport=FakeTransport(), rosbridge=FakeRosbridge())
    with TestClient(app) as client:
        for headers, token, code in [
            ({'Host': '127.0.0.1:8000'}, 'secret-tok', 4403),
            ({'Host': '127.0.0.1:8000', 'Origin': 'http://localhost:5173'}, 'wrong', 4401),
        ]:
            with pytest.raises(WebSocketDisconnect) as rejected:
                with client.websocket_connect(f'/ws?token={token}&client_id=attacker', headers=headers):
                    pass
            assert rejected.value.code == code
            assert app.state.safety_coordinator.control_lease_id is None


async def test_robot_runner_and_waypoint_payloads_are_normalized_for_browser(tmp_path):
    ros = RosbridgeClient(clock_fn=lambda: 5.0)
    packets = []
    ros.set_callbacks(on_telemetry=packets.append)
    await ros._radar('/waypoint', {'data': json.dumps({
        'dx': .165, 'dy': .022, 'hx': .99, 'hy': .14,
        'trial_id': 'trial-1', 'generation_id': 2,
        'obs_stamp': 100.25, 'obs_arrival_mono': 90.0, 'expiry_mono': 91.0})})
    assert packets[0]['waypoint'] == {
        'dx': .165, 'dy': .022, 'hx': .99, 'hy': .14,
        'trial_id': 'trial-1', 'generation_id': 2, 'stamp_ms': 100250, 'expiry_ms': 101250}
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    events = []

    async def collect(event):
        events.append(event)

    coord.broadcast = collect
    await coord.on_runner_status({'state': 'READY', 'trial_id': 'trial-1', 'generation_id': 2, 'reason': 'fresh inference'})
    assert events[0]['runner_state'] == 'READY'
    assert events[0]['message'] == 'fresh inference'
    assert 'state' not in events[0]
    assert 'stamp_ms' in events[0]


async def test_ssh_emergency_sources_ros_environment_and_keeps_reason_on_stdin():
    commands = []

    class Conn:
        async def run(self, command, input=None, check=False):
            commands.append((command, input))
            class Result:
                stdout = ''
            return Result()

    transport = AsyncSSHTransport()
    transport._conn = Conn()
    await transport.ssh_zero_velocity(reason='space; $(danger)')
    command, payload = commands[0]
    assert '/opt/ros/melodic/setup.bash' in command
    assert 'space; $(danger)' not in command
    assert json.loads(payload)['reason'] == 'space; $(danger)'


@pytest.mark.parametrize("zero_fails", [False, True, "cancelled"])
async def test_disconnect_brakes_with_live_gate_lease_and_always_disarms(tmp_path, zero_fails):
    gate = SafetyGateCore(clock_fn=lambda: 10.0)
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    lease = coord.claim_control("owner").control_lease_id
    arm = await coord.arm_manual("owner")
    assert gate.arm_manual(arm.session_epoch, lease, [])[0]
    before_disarm = []

    async def teleop(v, w, session_epoch, seq, lease_id):
        if zero_fails == "cancelled" and v == 0:
            raise asyncio.CancelledError()
        if zero_fails and v == 0:
            raise ConnectionError("zero lost")
        gate.on_teleop_cmd(v, w, session_epoch, seq)
        if v == 0:
            before_disarm.append((lease_id, seq, gate.tick()))

    async def command(command, **fields):
        if command == "DISARM":
            gate.soft_stop()

    ros.publish_teleop, ros.publish_safety_cmd = teleop, command
    assert await coord.handle_teleop_cmd("owner", lease, arm.session_epoch, 7, .17, .1)
    assert gate.tick() == (.17, 0, .1)
    if zero_fails == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await coord.release_control("owner")
    else:
        await coord.release_control("owner")
    if not zero_fails:
        assert before_disarm == [(lease, 8, (0, 0, 0))]
    assert gate.state == "DISARMED"


async def test_queued_clear_cannot_clear_newer_estop_on_gate(tmp_path):
    gate, ros = SafetyGateCore(), RosbridgeClient()
    ros.is_connected = True
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control("owner")
    first_sent = asyncio.Event()
    commands = []

    async def deliver(command, **fields):
        commands.append(command)
        if command == "ESTOP":
            gate.trigger_estop(fields["reason"])
        elif command == "CLEAR_LATCH":
            gate.clear_latch(keys_idle=fields["keys_idle"], fault_resolved=fields["fault_resolved"])
            if not first_sent.is_set():
                first_sent.set()
                return  # Hold the first acknowledgement while the next clear queues.
        ros.latest_robot_safety_state = gate.snapshot()
        ros._state_version += 1
        ros._state_changed.set()
        await coord.on_robot_state(gate.snapshot())

    async def discard_zero(*args):
        pass

    ros.publish_safety_cmd, ros.publish_teleop = deliver, discard_zero
    await coord.trigger_estop("old")
    first = asyncio.create_task(coord.clear_latch("owner", True, True))
    await asyncio.wait_for(first_sent.wait(), 1)
    queued = asyncio.create_task(coord.clear_latch("owner", True, True))
    await asyncio.sleep(0)
    await asyncio.wait_for(coord.trigger_estop("new"), .5)
    results = await asyncio.gather(first, queued, return_exceptions=True)
    assert all(isinstance(r, HTTPException) and r.status_code == 409 for r in results)
    assert gate.state == coord.state == "ESTOP_LATCHED"
    assert commands == ["ESTOP", "CLEAR_LATCH", "ESTOP"]


@pytest.mark.parametrize("reported", [None, "ARMED_MANUAL", "ARMED_AUTONOMOUS"])
async def test_restart_blocks_unconfirmed_disarm_and_remote_armed_state(tmp_path, reported):
    transport, ros = FakeTransport(), FakeRosbridge()
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    coord.claim_control("owner")
    arm = await coord.arm_manual("owner")

    async def fail_disarm(command, **fields):
        raise ConnectionError("publication lost")

    ros.publish_safety_cmd = fail_disarm
    await coord.disarm()
    if reported:
        await coord.on_robot_state({"state": reported})
    assert coord.state == "DISARMED"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        assert not transport.restarted_services
        await coord.on_robot_state({"state": "DISARMED", "session_epoch": arm.session_epoch})
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        ros.publish_safety_cmd = FakeRosbridge().publish_safety_cmd
        await coord.disarm()
        await coord.on_robot_state({"state": "DISARMED", "session_epoch": arm.session_epoch, "stamp_ms": 202})
        assert (await client.post("/api/robot/restart-ros")).status_code == 200
        await coord.on_robot_state({"state": "ARMED_AUTONOMOUS"})
        assert (await client.post("/api/robot/restart-ros")).status_code == 409


@pytest.mark.parametrize("caller,reason", [
    ("observer", None), ("owner", "required recorder crashed"), ("owner", "unknown gate error"),
    ("owner", ""), ("owner", "camera conversion failed: bad encoding"),
    ("owner", "stale observation after inference"),
])
async def test_clear_rejects_observer_or_unverified_fault_despite_healthy_camera(tmp_path, caller, reason):
    ros = FakeRosbridge()
    app = create_app(settings_for(tmp_path), transport=FakeTransport(), rosbridge=ros)
    coord = app.state.safety_coordinator
    lease = coord.claim_control("owner").control_lease_id
    coord.claim_control("observer")
    if reason is not None:
        await coord.on_robot_state({"state": "FAULT_LOCKED", "fault_reason": reason})
        await coord.on_robot_state({"state": "FAULT_LOCKED", "fault_reason": "camera stalled"})
    await coord.trigger_estop()
    await coord.on_robot_state({"state": "ESTOP_LATCHED", "fault_reason": "operator_button"})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        response = await client.post("/api/safety/clear", json={
            "client_id": caller, "control_lease_id": lease, "keys_idle": True, "confirm_clear": True})
        assert response.status_code == 409
    assert not any(cmd["command"] == "CLEAR_LATCH" for cmd in ros.safety_cmds)


class Tab:
    def __init__(self, fail_at=None):
        self.frames = []
        self.closed = None
        self.fail_at = fail_at

    async def send_json(self, event):
        self.frames.append(event)
        if len(self.frames) == self.fail_at:
            raise ConnectionError("browser gone")

    async def close(self, code):
        self.closed = code


async def test_concurrent_registration_reserves_only_one_controller(tmp_path):
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    reconnect = coord.on_reconnect

    async def delayed(snapshot):
        await asyncio.sleep(0)
        await reconnect(snapshot)

    coord.on_reconnect = delayed
    a, b = Tab(), Tab()
    results = await asyncio.gather(coord.register_client("id", a), coord.register_client("id", b))
    assert sorted(results) == [False, True]
    rejected = (a, b)[results.index(False)]
    assert rejected.closed == 4409 and not rejected.frames


@pytest.mark.parametrize("fail_at", [1, 2])
async def test_failed_registration_rolls_back_and_stale_close_cannot_evict_replacement(tmp_path, fail_at):
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    stale, new = Tab(fail_at), Tab()
    with pytest.raises(ConnectionError):
        await coord.register_client("id", stale)
    assert not coord.clients and not coord.control_lease_id and not coord.lease_owner_client_id
    assert await coord.register_client("id", new)
    await coord.disconnect_client("id", stale)
    assert coord.clients["id"] is new
    assert coord.control_lease_id == new.frames[0]["control_lease_id"]


async def test_refreshing_observer_never_revokes_controller(tmp_path):
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    owner, observer = Tab(), Tab()
    await coord.register_client("owner", owner)
    arm = await coord.arm_manual("owner")
    await coord.register_client("observer", observer)
    await coord.disconnect_client("observer", observer)
    await coord.register_client("observer", Tab())
    assert coord.state == "ARMED_MANUAL"
    assert await coord.handle_teleop_cmd("owner", arm.control_lease_id, arm.session_epoch, 1, .1, 0)


async def test_estop_ssh_fallback_precedes_even_first_browser_send(tmp_path):
    transport = FakeTransport()
    coord = SafetyCoordinator(settings_for(tmp_path), transport, FakeRosbridge(connected=False))
    seen = []

    async def browser(event):
        seen.append(transport.zero_velocity_calls)

    coord.broadcast = browser
    await coord.trigger_estop()
    assert seen and seen[0] == 1


@pytest.mark.parametrize("failure", [None, "wrong_epoch", "missing_ack", "running", "ssh_loss"])
async def test_override_commits_only_after_cancel_and_matching_gate_ack(tmp_path, failure):
    transport, ros = FakeTransport(), FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), transport, ros)
    lease = coord.claim_control("owner").control_lease_id
    coord.set_autonomous_armed("trial-1", 4)
    pending = []

    async def stop(payload):
        pending.append((payload["job_id"], coord.state, coord.active_trial_id))
        if failure == "ssh_loss":
            raise ConnectionError()
        return {"ok": True, "job": {"job_id": "trial-1",
                                    "state": "RUNNING" if failure == "running" else "STOPPED"}}

    async def ack(command, expected_state, **fields):
        pending.append((command, coord.state, coord.active_trial_id))
        if failure == "missing_ack":
            raise TimeoutError()
        return {"state": "ARMED_MANUAL", "session_epoch": 99 if failure == "wrong_epoch" else 1}

    transport.run_supervisor_cmd, ros.command_and_wait = stop, ack
    if failure:
        with pytest.raises(HTTPException) as error:
            await coord.manual_override("owner", lease)
        assert error.value.status_code == 409
        assert coord.state in ("DISARMED", "FAULT_LOCKED")
        assert ros.safety_cmds[-1]["command"] == "DISARM"
    else:
        result = await coord.manual_override("owner", lease)
        assert result.safety_state == "ARMED_MANUAL" and result.session_epoch == 1
        assert coord.active_trial_id is None
        assert {item[0] for item in pending} == {"trial-1", "MANUAL_OVERRIDE"}
    assert pending and all(item[1:] == ("ARMED_AUTONOMOUS", "trial-1") for item in pending)


@pytest.mark.parametrize("interval,lag,expected", [
    (.5, 0, "fault"), (.04, 1.2, "fault"), (.04, 0, "healthy"), (.2, 0, "warn"),
    (0, .2, "fault"),
])
async def test_camera_25hz_headers_require_fresh_monotonic_delivery(interval, lag, expected):
    from app.services.rosbridge_client import CAMERA

    now = [0.0]
    wall = [1_800_000_000.0]
    client = RosbridgeClient(clock_fn=lambda: now[0], wall_clock_fn=lambda: wall[0])
    client.is_connected = True
    samples = []

    async def messages():
        for idx in range(5):
            now[0] = idx * interval
            wall[0] = 1_800_000_000 + now[0] + lag
            yield json.dumps({"op": "publish", "topic": CAMERA, "msg": {
                "header": {"stamp": {"secs": 1_800_000_000, "nsecs": idx * 40_000_000}}}})
            samples.append(client.get_camera_health())

    client._ws = messages()
    await client._receive()
    assert samples[-1].status == expected
    if interval == .5:
        assert samples[1].age_sec < 1 and samples[1].hz == pytest.approx(2)
    if lag > 1:
        assert samples[-1].age_sec > 1
    if interval == .2:
        now[0] += .1  # Between receipts at the allowed 5 Hz boundary.
        client.is_connected = True
        assert client.get_camera_health().status == "warn"


def test_stagnant_camera_info_stamp_immediately_faults_despite_fast_delivery():
    now = [100.0]
    client = RosbridgeClient(clock_fn=lambda: now[0], wall_clock_fn=lambda: now[0])
    client.is_connected = True
    for idx in range(5):
        now[0] = 100 + .04 * idx
        msg = {"header": {"stamp": {"secs": 100, "nsecs": idx * 40_000_000}}}
        client._observe_camera(msg)
    assert client.get_camera_health().status == "healthy"
    now[0] += .04
    client._observe_camera(msg)
    assert client.get_camera_health().status == "fault"


async def test_restart_ros_allowlist_at_api_and_transport(tmp_path):
    transport = FakeTransport()
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=FakeRosbridge())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        for name in ("sshd.service", "start_app_node.service.extra", "--all"):
            response = await client.post("/api/robot/restart-ros", json={"service_name": name})
            assert response.status_code in (422, 403)
        assert (await client.post("/api/robot/restart-ros", json={"service": "sshd"})).status_code == 422
        assert not transport.restarted_services
        for name in ("start_app_node", "start_app_node.service"):
            response = await client.post("/api/robot/restart-ros", json={"service_name": name})
            assert response.status_code == 200 and response.json()["service_name"] == name
    with pytest.raises(ValueError):
        await AsyncSSHTransport().restart_ros_service("sshd.service")


async def test_runner_fault_under_estop_cannot_be_cleared_by_camera_health(tmp_path):
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control("owner")
    await coord.trigger_estop()
    await coord.on_runner_status({"state": "FAULT", "reason": "inference timeout"})
    with pytest.raises(HTTPException) as conflict:
        await coord.clear_latch("owner", True, True)
    assert conflict.value.status_code == 409
    assert all(cmd["command"] != "CLEAR_LATCH" for cmd in ros.safety_cmds)


@pytest.mark.parametrize("superseding_state", ["DISARMED", "ARMED_AUTONOMOUS"])
async def test_gate_ack_superseded_during_trial_cancel_cannot_authorize_teleop(tmp_path, superseding_state):
    transport, ros = FakeTransport(), FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), transport, ros)
    lease = coord.claim_control("owner").control_lease_id
    coord.set_autonomous_armed("trial", 1)
    acked = asyncio.Event()

    async def gate_ack(command, expected_state, **fields):
        data = {"state": "ARMED_MANUAL", "session_epoch": fields["session_epoch"]}
        await coord.on_robot_state(data)
        acked.set()
        return data

    async def delayed_cancel(payload):
        await acked.wait()
        await coord.on_robot_state({"state": superseding_state, "session_epoch": 1})
        return {"ok": True, "job": {"job_id": "trial", "state": "STOPPED"}}

    ros.command_and_wait = gate_ack
    transport.run_supervisor_cmd = delayed_cancel
    with pytest.raises(HTTPException) as rejected:
        await coord.manual_override("owner", lease)
    assert rejected.value.status_code == 409
    assert coord.state == "DISARMED"
    assert ros.safety_cmds[-1]["command"] == "DISARM"


@pytest.mark.parametrize("snapshot", ["older_epoch", "missing_epoch", "older_stamp"])
async def test_stale_disarmed_report_cannot_unlock_restart_after_lost_disarm(tmp_path, snapshot):
    gate, ros, transport = SafetyGateCore(), FakeRosbridge(), FakeTransport()
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    lease = coord.claim_control("owner").control_lease_id
    stale = gate.snapshot()
    arm = await coord.arm_manual("owner")
    assert gate.arm_manual(arm.session_epoch, lease, [])[0]
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=200))
    ros.is_connected = False
    await coord.disarm()
    ros.is_connected = True
    if snapshot == "missing_epoch":
        del stale["session_epoch"]
    elif snapshot == "older_stamp":
        stale.update(session_epoch=arm.session_epoch, stamp_ms=199)
    await coord.on_robot_state(stale)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert gate.state == "ARMED_MANUAL"
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        assert not transport.restarted_services
        gate.soft_stop()
        await coord.disarm()
        await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=201))
        assert (await client.post("/api/robot/restart-ros")).status_code == 200


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("during", [False, True])
async def test_restart_refused_during_command_and_after_lost_gate_ack(tmp_path, override, during):
    gate, ros, transport = SafetyGateCore(), FakeRosbridge(), FakeTransport()
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    lease = coord.claim_control("owner").control_lease_id
    stale = gate.snapshot()
    applied, lose_ack = asyncio.Event(), asyncio.Event()

    async def deliver(command, expected_state, before_send=None, **fields):
        if before_send:
            before_send()
        if command == "MANUAL_OVERRIDE":
            assert gate.manual_override(**fields)[0]
        else:
            assert gate.arm_manual(active_cmd_vel_publishers=[], **fields)[0]
        applied.set()
        await lose_ack.wait()
        raise TimeoutError()

    ros.command_and_wait = deliver
    if override:
        assert gate.arm_autonomous("trial", 1, True, True, [])[0]
        coord.set_autonomous_armed("trial", 1)
        operation = coord.manual_override("owner", lease)
    else:
        operation = coord.arm_manual("owner")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        pending = asyncio.create_task(operation)
        try:
            await asyncio.wait_for(applied.wait(), 1)
            assert gate.state == "ARMED_MANUAL"
            if during:
                result = await asyncio.wait_for(client.post("/api/robot/restart-ros"), .5)
                assert result.status_code == 409
        finally:
            lose_ack.set()
            with pytest.raises(HTTPException):
                await pending
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        await coord.on_robot_state(stale)
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        assert gate.state == "ARMED_MANUAL" and not transport.restarted_services
        gate.soft_stop()
        await coord.disarm()
        await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=201))
        if override:
            # The earlier autonomous arm retains its 50 ms skew floor even
            # after a manual handover whose acknowledgement was lost.
            assert (await client.post("/api/robot/restart-ros")).status_code == 409
            await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=251))
        assert (await client.post("/api/robot/restart-ros")).status_code == 200


async def test_restart_rejected_during_publisher_audit(tmp_path):
    ros = FakeRosbridge()
    app = create_app(settings_for(tmp_path), transport=FakeTransport(), rosbridge=ros)
    coord = app.state.safety_coordinator
    coord.claim_control("owner")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        responses = []

        async def audit():
            responses.append(await asyncio.wait_for(client.post("/api/robot/restart-ros"), .5))
            return []

        ros.query_cmd_vel_publishers = audit
        await coord.arm_manual("owner")
        assert responses[0].status_code == 409


@pytest.mark.parametrize("source", ["gate", "runner", "runner_then_gate"])
async def test_camera_clear_needs_advancing_post_fault_captures_and_receipts(tmp_path, source):
    now = [100.]
    ros = RosbridgeClient(clock_fn=lambda: now[0], wall_clock_fn=lambda: now[0])
    ros.is_connected = True
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control("owner")
    ros.command_and_wait = FakeRosbridge().command_and_wait

    def frame(arrival_ms, stamp_ms):
        now[0] = 100 + arrival_ms / 1000
        ros._observe_camera({"header": {"stamp": {"secs": 100, "nsecs": stamp_ms * 1_000_000}}})

    async def blocked():
        with pytest.raises(HTTPException) as rejected:
            await coord.clear_latch("owner", True, True)
        assert rejected.value.status_code == 409

    reason = "camera has no observations"
    if source == "runner_then_gate":
        await coord.on_runner_status({"state": "FAULT", "reason": reason})
    for t in range(60, 200, 30):
        frame(t, t)
    assert ros.get_camera_health().status == "healthy"
    now[0] = 100.2
    if source != "runner":
        await coord.on_robot_state({"state": "FAULT_LOCKED", "fault_reason": reason, "stamp_ms": 100200})
    else:
        await coord.on_robot_state({"state": "ESTOP_LATCHED"})
        await coord.on_runner_status({"state": "FAULT", "reason": reason, "stamp_ms": 100200})
    await blocked()  # No post-fault observations.
    frame(220, 180)
    frame(240, 200)
    await blocked()  # Buffered captures from before or exactly at the fault.
    frame(280, 280)
    await blocked()  # One valid frame cannot establish a rate.
    frame(320, 280)
    await blocked()
    frame(480, 480)
    await blocked()
    frame(680, 680)
    frame(880, 880)
    await blocked()
    frame(980, 980)
    assert (await coord.clear_latch("owner", True, True)).safety_state == "DISARMED"


@pytest.mark.parametrize("action", ["clear", "arm-manual"])
def test_public_ws_owner_id_cannot_authorize_rest_or_ws_mutation(tmp_path, action):
    app = create_app(settings_for(tmp_path), transport=FakeTransport(), rosbridge=FakeRosbridge())
    headers = {"Origin": AUTH_HEADERS["Origin"], "Host": "127.0.0.1:8000"}
    with TestClient(app, base_url="http://127.0.0.1:8000", headers=AUTH_HEADERS) as client:
        with (client.websocket_connect("/ws?client_id=owner&token=secret-tok", headers=headers) as owner,
              client.websocket_connect("/ws?client_id=observer&token=secret-tok", headers=headers) as observer):
            lease = owner.receive_json()["control_lease_id"]
            assert lease
            assert observer.receive_json()["control_lease_id"] is None
            public_id = observer.receive_json()["lease_owner_client_id"]
            assert public_id == "owner"
            payload = {"client_id": public_id}
            if action == "clear":
                client.post("/api/safety/estop")
                assert observer.receive_json()["safety_state"] == "ESTOP_LATCHED"
                payload.update(keys_idle=True, confirm_clear=True)
                observer.send_json({"type": "safety.clear", **payload})
                assert observer.receive_json()["type"] == "error"
                assert app.state.safety_coordinator.state == "ESTOP_LATCHED"
            url = "/api/safety/" + action
            assert client.post(url, json=payload).status_code == 409
            assert client.post(url, json=dict(payload, control_lease_id="fake")).status_code == 409
            result = client.post(url, json=dict(payload, control_lease_id=lease))
            assert result.status_code == 200
            assert result.json()["control_lease_id"] == (lease if action == "arm-manual" else None)


def test_public_rest_and_observer_frames_never_expose_control_lease(tmp_path):
    app = create_app(settings_for(tmp_path), transport=FakeTransport(), rosbridge=FakeRosbridge())
    headers = {"Origin": AUTH_HEADERS["Origin"], "Host": "127.0.0.1:8000"}
    with TestClient(app, base_url="http://127.0.0.1:8000", headers=AUTH_HEADERS) as client:
        with (client.websocket_connect("/ws?client_id=owner&token=secret-tok", headers=headers) as owner,
              client.websocket_connect("/ws?client_id=observer&token=secret-tok", headers=headers) as observer):
            lease = owner.receive_json()["control_lease_id"]
            assert lease
            public = [observer.receive_json(), observer.receive_json(), client.get("/api/robot/status").json()]
            for action in ("estop", "disarm"):
                public.append(client.post("/api/safety/" + action).json())
                public.append(observer.receive_json())
            assert all(lease not in json.dumps(packet) for packet in public)


async def test_arm_response_cannot_return_replacement_lease_during_notify(tmp_path):
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    original = coord.claim_control("owner").control_lease_id

    async def rotate(event):
        if event["safety_state"] == "ARMED_MANUAL":
            await coord.release_control("owner")
            coord.claim_control("replacement")

    coord.broadcast = rotate
    with pytest.raises(HTTPException) as conflict:
        await coord.arm_manual("owner")
    assert conflict.value.status_code == 409
    assert coord.control_lease_id != original


async def test_joining_observer_reconciles_estop_during_initial_state_send(tmp_path):
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    await coord.register_client("controller", Tab())
    await coord.arm_manual("controller")

    class JoiningObserver(Tab):
        async def send_json(self, event):
            if len(self.frames) == 1:
                assert event["safety_state"] == "ARMED_MANUAL"
                await coord.trigger_estop()
            await super().send_json(event)

    observer = JoiningObserver()
    assert await coord.register_client("observer", observer)
    assert observer.frames[-1]["type"] == "safety.state"
    assert observer.frames[-1]["safety_state"] == "ESTOP_LATCHED"


@pytest.mark.parametrize("fail_at", [None, 3])
async def test_observer_welcome_reconciles_owner_loss_without_claiming_lease(tmp_path, fail_at):
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    controller = Tab()
    await coord.register_client("controller", controller)

    class Observer(Tab):
        async def send_json(self, event):
            await super().send_json(event)
            if len(self.frames) == 1:
                await coord.disconnect_client("controller", controller)

    observer = Observer(fail_at)
    if fail_at:
        with pytest.raises(ConnectionError):
            await coord.register_client("observer", observer)
        assert not coord.clients
    else:
        assert await coord.register_client("observer", observer)
        welcome, state = observer.frames[-2:]
        assert welcome["type"] == "session.welcome" and welcome["role"] == "observer"
        assert welcome["lease_owner_client_id"] is state["lease_owner_client_id"] is None
    assert coord.control_lease_id is None


async def test_queued_arm_cannot_rearm_gate_after_controller_disconnect(tmp_path):
    ros, gate = RosbridgeClient(), SafetyGateCore()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    ros.is_connected = True
    coord.claim_control("owner")
    audited = asyncio.Event()

    async def audit():
        audited.set()
        return []

    async def deliver(command, **fields):
        if command == "DISARM":
            gate.soft_stop()
        elif command == "ARM_MANUAL":
            assert gate.arm_manual(active_cmd_vel_publishers=[], **fields)[0]
        ros.latest_robot_safety_state = gate.snapshot()
        ros._state_version += 1
        ros._state_changed.set()
        await coord.on_robot_state(gate.snapshot())

    ros.query_cmd_vel_publishers = audit
    ros.publish_safety_cmd = deliver
    ros.publish_teleop = FakeRosbridge().publish_teleop
    async with ros._command_lock:
        pending = asyncio.create_task(coord.arm_manual("owner"))
        await asyncio.wait_for(audited.wait(), 1)
        await coord.release_control("owner")
    with pytest.raises(HTTPException) as rejected:
        await pending
    assert rejected.value.status_code == 409
    assert gate.state == "DISARMED"
    coord.assert_can_restart_ros()


async def test_delayed_prearm_disarmed_cannot_confirm_failed_autonomous_stop(tmp_path):
    gate, ros, transport = SafetyGateCore(), FakeRosbridge(), FakeTransport()
    ros._wall_clock = lambda: 100.08
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100000))
    delayed = dict(gate.snapshot(), stamp_ms=100010)
    assert gate.arm_autonomous("trial", 1, True, True, [])[0]
    coord.set_autonomous_armed("trial", 1)  # Drop the gate's armed report.
    assert delayed["session_epoch"] == gate.snapshot()["session_epoch"]
    attempts = []

    async def lost(command, **fields):
        attempts.append(command)
        raise ConnectionError("DISARM lost")

    ros.publish_safety_cmd = lost
    await coord.disarm()
    await coord.on_robot_state(delayed)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        assert gate.state == "ARMED_AUTONOMOUS"
        assert not coord.disarm_confirmed and not transport.restarted_services
        assert attempts == ["DISARM"]
        ros.publish_safety_cmd = FakeRosbridge().publish_safety_cmd
        await coord.disarm()
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        gate.soft_stop()
        await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100140))
        assert (await client.post("/api/robot/restart-ros")).status_code == 200
        assert gate.state == "DISARMED" and coord.disarm_confirmed


async def test_restart_waits_for_newer_disarm_after_autonomous_arm(tmp_path):
    gate, ros, transport = SafetyGateCore(), FakeRosbridge(), FakeTransport()
    wall = [99.98]
    ros._wall_clock = lambda: wall[0]
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    await coord.on_robot_state(dict(gate.snapshot(), timestamp=100.0))
    assert gate.arm_autonomous("trial", 1, True, True, [])[0]
    coord.set_autonomous_armed("trial", 1)
    await coord.on_robot_state(dict(gate.snapshot(), timestamp=100.04))
    wall[0] = 100.1
    await coord.disarm()
    gate.soft_stop()
    await coord.on_robot_state(dict(gate.snapshot(), timestamp=100.04))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        assert not transport.restarted_services
        await coord.disarm()
        await coord.on_robot_state(dict(gate.snapshot(), timestamp=100.05))
        assert (await client.post("/api/robot/restart-ros")).status_code == 200


async def test_restart_cannot_stop_an_unsolicited_remote_arm(tmp_path):
    gate, ros, transport = SafetyGateCore(), FakeRosbridge(), FakeTransport()
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    assert gate.arm_autonomous("trial", 1, True, True, [])[0]
    await app.state.safety_coordinator.on_robot_state(dict(gate.snapshot(), stamp_ms=100040))

    async def deliver(command, **fields):
        if command == "DISARM":
            gate.soft_stop()

    ros.publish_safety_cmd = deliver
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        assert gate.state == "ARMED_AUTONOMOUS" and not transport.restarted_services


@pytest.mark.parametrize("fault_time", [
    {"stamp_ms": 100040}, {"timestamp": 100.040}, {"stamp": {"secs": 100, "nsecs": 40_000_000}},
])
async def test_camera_clear_with_40ms_skew_requires_five_post_fault_captures(tmp_path, fault_time):
    pc = [100.]
    ros = RosbridgeClient(clock_fn=lambda: pc[0] - 90, wall_clock_fn=lambda: pc[0])
    ros.is_connected = True
    commands = FakeRosbridge()
    ros.command_and_wait = commands.command_and_wait
    app = create_app(settings_for(tmp_path), transport=FakeTransport(), rosbridge=ros)
    coord = app.state.safety_coordinator
    lease = coord.claim_control("owner").control_lease_id
    body = dict(client_id="owner", control_lease_id=lease, keys_idle=True, confirm_clear=True)
    await coord.on_robot_state(dict(state="FAULT_LOCKED", fault_reason="camera stalled", **fault_time))

    def frame(receipt_ms, capture_ms):
        pc[0] = 100 + receipt_ms / 1000
        ros._observe_camera({"header": {"stamp": {"secs": 100, "nsecs": capture_ms * 1_000_000}}})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        frame(5, 5)
        frame(30, 30)
        assert (await client.post("/api/safety/clear", json=body)).status_code == 409
        frame(35, 40)  # Exactly at the robot fault boundary.
        for capture in (80, 280, 480, 680):
            frame(capture - 40, capture)
        assert (await client.post("/api/safety/clear", json=body)).status_code == 409
        assert not commands.safety_cmds
        frame(840, 880)
        assert ros.get_camera_health().hz == pytest.approx(5)
        assert (await client.post("/api/safety/clear", json=body)).status_code == 200
        assert [cmd["command"] for cmd in commands.safety_cmds] == ["CLEAR_LATCH"]


@pytest.mark.parametrize("during_send, stamp_ms", [
    (True, 100010), (False, 100010), (False, 100090), (False, 100150),
])
async def test_delayed_matching_generation_after_lost_arm_is_not_delivery_proof(tmp_path, during_send, stamp_ms):
    gate, ros = SafetyGateCore(), FakeRosbridge()
    ros._wall_clock = lambda: 100.1
    transport = FakeTransport()
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100000))
    assert gate.arm_autonomous("old", 1, True, True, [])[0]
    gate.soft_stop()
    # Neither the previous generation nor the new arm was observed by the PC.
    delayed = dict(gate.snapshot(), stamp_ms=stamp_ms)
    assert gate.arm_autonomous("new", 1, True, True, [])[0]
    coord.set_autonomous_armed("new", 1)

    async def buffered(command, **fields):
        if during_send:
            await coord.on_robot_state(delayed)

    ros.publish_safety_cmd = buffered
    await coord.disarm()
    if not during_send:
        await coord.on_robot_state(delayed)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
    assert not transport.restarted_services
    assert gate.state == "ARMED_AUTONOMOUS"
    assert not coord.disarm_confirmed
    gate.soft_stop()
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100151))
    coord.assert_can_restart_ros()


@pytest.mark.parametrize("disarm", ["none", "before_delayed_arm", "after_delayed_arm"])
async def test_delayed_matching_arm_and_stop_cannot_unlock_restart(tmp_path, disarm):
    gate, ros, transport = SafetyGateCore(), FakeRosbridge(), FakeTransport()
    wall = [100.100]
    ros._wall_clock = lambda: wall[0]
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100000))
    assert gate.arm_autonomous("trial", 1, True, True, [])[0]
    delayed_arm = dict(gate.snapshot(), stamp_ms=100070)
    gate.soft_stop()
    delayed_stop = dict(gate.snapshot(), stamp_ms=100090)

    # The PC missed both reports. The new trial reuses both identifiers.
    assert gate.arm_autonomous("trial", 1, True, True, [])[0]
    coord.set_autonomous_armed("trial", 1)
    if disarm == "before_delayed_arm":
        await coord.disarm()
    await coord.on_robot_state(delayed_arm)
    if disarm == "after_delayed_arm":
        await coord.disarm()
    await coord.on_robot_state(delayed_stop)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
        assert gate.state == "ARMED_AUTONOMOUS" and not transport.restarted_services
        assert not coord.disarm_confirmed
        if disarm == "none":
            assert coord.state == "ARMED_AUTONOMOUS" and coord.active_trial_id == "trial"
        wall[0] = 100.111  # Robot clock leads the PC by 40 ms.
        gate.soft_stop()
        await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100150))
        assert not coord.disarm_confirmed
        await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100151))
        assert coord.disarm_confirmed
        assert (await client.post("/api/robot/restart-ros")).status_code == 200
    assert [cmd["command"] for cmd in ros.safety_cmds] == ([] if disarm == "none" else ["DISARM"])


@pytest.mark.parametrize("remote", ["ARMED_AUTONOMOUS", "DISARMED", "ARMED_MANUAL"])
async def test_reconnect_confirms_stop_of_newer_gate_arm(tmp_path, remote):
    gate, ros, transport = SafetyGateCore(), FakeRosbridge(), FakeTransport()
    wall = [100.0]
    ros._wall_clock = lambda: wall[0]
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    assert gate.arm_autonomous("first", 1, True, True, [])[0]
    coord.set_autonomous_armed("first", 1)
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100005))
    ros.is_connected = False
    await coord.on_link_loss()
    gate.soft_stop()
    if remote == "ARMED_MANUAL":
        assert gate.arm_manual(1, "lease", [])[0]
    else:
        assert gate.arm_autonomous("second", 2, True, True, [])[0]
        if remote == "DISARMED":
            gate.soft_stop()
    assert gate.state == remote
    ros.is_connected = True
    wall[0] = 100.100 if remote == "DISARMED" else 100.020
    await coord.on_reconnect(dict(gate.snapshot(), timestamp=wall[0]))
    assert not coord.disarm_confirmed
    assert [cmd["command"] for cmd in ros.safety_cmds] == ["DISARM"]
    gate.soft_stop()
    if remote == "ARMED_AUTONOMOUS":
        await coord.on_robot_state(dict(gate.snapshot(), generation_id=1, stamp_ms=100025))
        assert not coord.disarm_confirmed
    await coord.on_robot_state(dict(gate.snapshot(), timestamp=wall[0] + 0.010))
    if remote != "DISARMED":
        # A remote arm cannot erase the original autonomous arm skew floor.
        assert not coord.disarm_confirmed
        await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100051))
    else:
        # A previously unseen generation cannot acknowledge a reconnect
        # DISARM until its stop stamp exceeds the send time plus skew.
        assert not coord.disarm_confirmed
        await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100150))
        assert not coord.disarm_confirmed
        await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100151))
    assert coord.disarm_confirmed
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert (await client.post("/api/robot/restart-ros")).status_code == 200


async def test_later_explicit_disarm_can_confirm_immediately_after_lost_arm(tmp_path):
    wall = [100.1]
    ros = FakeRosbridge()
    ros._wall_clock = lambda: wall[0]
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.set_autonomous_armed("trial", 1)
    stopped = dict(state="DISARMED", generation_id=1, session_epoch=0)
    await coord.disarm()
    await coord.on_robot_state(dict(stopped, stamp_ms=100110))
    assert not coord.disarm_confirmed
    wall[0] = 100.3
    await coord.disarm()
    await coord.on_robot_state(dict(stopped, stamp_ms=100249))
    assert not coord.disarm_confirmed
    await coord.on_robot_state(dict(stopped, stamp_ms=100301))
    coord.assert_can_restart_ros()


@pytest.mark.parametrize("stale_ms", [100030, 100040])
async def test_unordered_arm_preserves_witness_for_gate_self_disarm(tmp_path, stale_ms):
    gate = SafetyGateCore()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    assert gate.arm_autonomous("trial", 2, True, True, [])[0]
    coord.set_autonomous_armed("trial", 2)
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100040))
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=stale_ms))
    gate.soft_stop()
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100050))
    assert coord.state == "DISARMED" and coord.active_trial_id is None
    coord.assert_can_restart_ros()


@pytest.mark.parametrize("source", ["gate", "local"])
async def test_generation_id_must_strictly_increase(tmp_path, source):
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    if source == "gate":
        await coord.on_robot_state(dict(state="DISARMED", session_epoch=0, generation_id=4))
    else:
        coord.set_autonomous_armed("old", 4)
        await coord.disarm()
    for generation in (3, 4):
        with pytest.raises(HTTPException) as rejected:
            coord.set_autonomous_armed("new", generation)
        assert rejected.value.status_code == 409
        assert rejected.value.detail == "generation_id must strictly increase"
    coord.set_autonomous_armed("new", 5)


@pytest.mark.parametrize("prior_arm", [False, True])
async def test_prearm_snapshot_cannot_end_active_trial_or_prompt_restart_stop(tmp_path, prior_arm):
    gate, ros, transport = SafetyGateCore(), FakeRosbridge(), FakeTransport()
    app = create_app(settings_for(tmp_path), transport=transport, rosbridge=ros)
    coord = app.state.safety_coordinator
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100000))
    if prior_arm:
        assert gate.arm_autonomous("old", 1, True, True, [])[0]
        old = dict(gate.snapshot(), stamp_ms=100005)
        gate.soft_stop()
    delayed = dict(gate.snapshot(), stamp_ms=100010)
    assert gate.arm_autonomous("new", 2, True, True, [])[0]
    coord.set_autonomous_armed("new", 2)
    if prior_arm:
        await coord.on_robot_state(old)
    previous = coord._last_gate_report
    await coord.on_robot_state(delayed)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        assert (await client.post("/api/robot/restart-ros")).status_code == 409
    assert not ros.safety_cmds and not transport.restarted_services
    assert coord._last_gate_report is previous
    assert coord.state == "ARMED_AUTONOMOUS" and coord.active_trial_id == "new"
    assert not coord.disarm_confirmed


async def test_repeated_arm_reports_from_another_epoch_cannot_prove_self_stop(tmp_path):
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), FakeRosbridge())
    coord.set_autonomous_armed("trial", 1)
    report = dict(state="ARMED_AUTONOMOUS", active_trial_id="trial", generation_id=1, session_epoch=2)
    for ms in (100010, 100020):
        await coord.on_robot_state(dict(report, stamp_ms=ms))
    await coord.on_robot_state(dict(report, state="DISARMED", stamp_ms=100030))
    assert coord.state == "ARMED_AUTONOMOUS" and not coord.disarm_confirmed


@pytest.mark.parametrize("manual", [True, False])
async def test_gate_self_disarm_requires_matching_confirmed_arm(tmp_path, manual):
    gate, ros = SafetyGateCore(), FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    if manual:
        lease = coord.claim_control("owner").control_lease_id
        arm = await coord.arm_manual("owner")
        assert gate.arm_manual(arm.session_epoch, lease, [])[0]
    else:
        assert gate.arm_autonomous("trial", 1, True, True, [])[0]
        coord.set_autonomous_armed("trial", 1)
    armed = dict(gate.snapshot(), stamp_ms=100040)
    await coord.on_robot_state(dict(armed, state="DISARMED", stamp_ms=100030))
    assert coord.state == gate.state and not coord.disarm_confirmed
    await coord.on_robot_state(armed)
    gate.soft_stop()
    stopped = dict(gate.snapshot(), stamp_ms=100050)
    for invalid in (dict(stopped, generation_id=3), dict(stopped, generation_id=not manual),
                    dict(stopped, session_epoch=5),
                    dict(stopped, stamp_ms=100040)):
        await coord.on_robot_state(invalid)
        assert coord._last_gate_report == armed and not coord.disarm_confirmed
    await coord.on_robot_state(stopped)
    assert coord.state == "DISARMED" and coord.active_trial_id is None
    coord.assert_can_restart_ros()


@pytest.mark.parametrize("source", ["gate", "runner"])
async def test_unstamped_fault_before_first_frame_rejects_buffered_captures(tmp_path, source):
    pc = [100.]
    ros = RosbridgeClient(clock_fn=lambda: pc[0] - 90, wall_clock_fn=lambda: pc[0])
    ros.is_connected = True
    commands = FakeRosbridge()
    ros.command_and_wait = commands.command_and_wait
    app = create_app(settings_for(tmp_path), transport=FakeTransport(), rosbridge=ros)
    coord = app.state.safety_coordinator
    lease = coord.claim_control("owner").control_lease_id
    body = dict(client_id="owner", control_lease_id=lease, keys_idle=True, confirm_clear=True)
    if source == "gate":
        await coord.on_robot_state(dict(state="FAULT_LOCKED", fault_reason="camera stalled"))
    else:
        await coord.on_robot_state(dict(state="ESTOP_LATCHED"))
        await coord.on_runner_status(dict(state="FAULT", reason="camera stalled"))

    def frame(receipt, capture):
        pc[0] = receipt / 1000
        secs, ms = divmod(capture, 1000)
        ros._observe_camera({"header": {"stamp": {"secs": secs, "nsecs": ms * 1_000_000}}})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000",
                           headers=AUTH_HEADERS) as client:
        for receipt, capture in enumerate(range(99950, 100031, 20), 100001):
            frame(receipt, capture)
        assert (await client.post("/api/safety/clear", json=body)).status_code == 409
        frame(100010, 100050)
        for capture in (100080, 100280, 100480, 100680):
            frame(capture - 40, capture)
        assert (await client.post("/api/safety/clear", json=body)).status_code == 409
        assert not commands.safety_cmds
        frame(100840, 100880)
        assert ros.get_camera_health().hz == pytest.approx(5)
        assert (await client.post("/api/safety/clear", json=body)).status_code == 200


async def test_disarmed_report_superseding_manual_ack_still_interrupts_arm(tmp_path):
    ros = FakeRosbridge()
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.claim_control("owner")

    async def superseded(command, expected_state, before_send, **fields):
        before_send()
        ack = dict(state="ARMED_MANUAL", session_epoch=fields["session_epoch"], stamp_ms=100)
        await coord.on_robot_state(ack)
        await coord.on_robot_state(dict(ack, state="DISARMED", stamp_ms=101))
        return ack

    ros.command_and_wait = superseded
    with pytest.raises(HTTPException) as rejected:
        await coord.arm_manual("owner")
    assert rejected.value.status_code == 409
    assert coord.state == "DISARMED" and not coord.disarm_confirmed


def test_unstamped_fault_uses_conservative_clock_floor_with_pc_40ms_ahead():
    pc = [100.04]
    ros = RosbridgeClient(clock_fn=lambda: pc[0], wall_clock_fn=lambda: pc[0])
    ros.is_connected = True
    ros._observe_camera({"header": {"stamp": {"secs": 100, "nsecs": 0}}})
    ros.mark_camera_fault()
    for ms in (10, 20, 30, 40, 50):
        pc[0] = 100.04 + ms / 1000
        ros._observe_camera({"header": {"stamp": {"secs": 100, "nsecs": ms * 1_000_000}}})
    assert ros.get_camera_health().status == "fault"
    for ms in (100, 110, 120, 130, 140):
        pc[0] = 100.04 + ms / 1000
        ros._observe_camera({"header": {"stamp": {"secs": 100, "nsecs": ms * 1_000_000}}})
    assert ros.get_camera_health().status == "healthy"


@pytest.mark.parametrize("remote", ["ARMED_MANUAL", "ARMED_AUTONOMOUS"])
async def test_delayed_remote_arm_preserves_autonomous_skew_guard(tmp_path, remote):
    ros = FakeRosbridge()
    ros._wall_clock = lambda: 100.100
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    coord.set_autonomous_armed("current", 1)
    ros.is_connected = False
    await coord.on_link_loss()
    ros.is_connected = True
    ros._wall_clock = lambda: 100.110
    prior = dict(state=remote, session_epoch=1, generation_id=2, stamp_ms=100070)
    await coord.on_reconnect(prior)
    for ms in (100090, 100150):
        await coord.on_robot_state(dict(prior, state="DISARMED", stamp_ms=ms))
        with pytest.raises(HTTPException, match="409"):
            coord.assert_can_restart_ros()
        assert not coord.disarm_confirmed
    await coord.on_robot_state(dict(prior, state="DISARMED", stamp_ms=100151))
    coord.assert_can_restart_ros()


async def test_intermediate_generation_stop_cannot_ack_reconnect_disarm(tmp_path):
    ros = FakeRosbridge()
    ros._wall_clock = lambda: 100.
    coord = SafetyCoordinator(settings_for(tmp_path), FakeTransport(), ros)
    gate = SafetyGateCore()
    coord.set_autonomous_armed("first", 1)
    ros.is_connected = False
    await coord.on_link_loss()
    assert gate.arm_autonomous("second", 2, True, True, [])[0]
    gate.soft_stop()
    stale = gate.snapshot()
    assert gate.arm_autonomous("third", 3, True, True, [])[0]
    ros.is_connected = True
    ros._wall_clock = lambda: 100.110
    await coord.on_reconnect(dict(stale, stamp_ms=100080))
    for ms in (100090, 100160):
        await coord.on_robot_state(dict(stale, stamp_ms=ms))
        assert not coord.disarm_confirmed and gate.state == "ARMED_AUTONOMOUS"
        with pytest.raises(HTTPException, match="409"):
            coord.assert_can_restart_ros()
    gate.soft_stop()
    await coord.on_robot_state(dict(gate.snapshot(), stamp_ms=100161))
    coord.assert_can_restart_ros()
