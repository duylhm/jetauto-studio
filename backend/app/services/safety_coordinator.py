"""PC-side lease ownership and fail-closed safety coordination."""
import asyncio
import math
import time
import uuid
from fastapi import HTTPException
from app.models.schemas import (SafetyState, SafetyStateResponse, ArmManualResponse,
                                ControlLeasePayload, RobotStatusResponse)

LATCHES = (SafetyState.ESTOP_LATCHED, SafetyState.FAULT_LOCKED)
ARMED = (SafetyState.ARMED_MANUAL, SafetyState.ARMED_AUTONOMOUS)


class SafetyCoordinator:
    def __init__(self, settings, transport, rosbridge, app=None):
        self.settings, self.transport, self.rosbridge, self.app = settings, transport, rosbridge, app
        self.state = SafetyState.DISARMED
        self.control_lease_id = self.lease_owner_client_id = None
        self.session_epoch = 0
        self.last_seq = -1
        self.config_revision = 1
        self.active_trial_id = None
        self.generation_id = 0
        self.fault_reason = None
        self.competing_publishers = []
        self.clients = {}
        self._seen_clients = set()
        self._transition = asyncio.Lock()
        self._safety_revision = 0
        self.video_stream_url = None
        rosbridge.set_callbacks(on_safety_state=self.on_robot_state, on_disconnect=self.on_link_loss,
                                on_telemetry=self.broadcast, on_runner_status=self.on_runner_status)

    def _sync(self):
        if self.app:
            self.app.state.safety_state = self.state
            self.app.state.config_revision = self.config_revision

    def snapshot(self, reason=None, ssh_fallback_used=False):
        self._sync()
        return SafetyStateResponse(safety_state=self.state, session_epoch=self.session_epoch,
            config_revision=self.config_revision, lease_owner=self.lease_owner_client_id,
            control_lease_id=self.control_lease_id, active_trial_id=self.active_trial_id,
            reason=reason or self.fault_reason, ssh_fallback_used=ssh_fallback_used)

    def claim_control(self, client_id):
        if not self.lease_owner_client_id:
            self.lease_owner_client_id = client_id
            self.control_lease_id = 'lease-' + uuid.uuid4().hex
        return ControlLeasePayload(client_id=client_id,
            role='controller' if client_id == self.lease_owner_client_id else 'observer',
            control_lease_id=self.control_lease_id if client_id == self.lease_owner_client_id else None,
            lease_owner_client_id=self.lease_owner_client_id, session_epoch=self.session_epoch,
            safety_state=self.state, config_revision=self.config_revision)

    async def broadcast(self, event):
        for ws in list(self.clients.values()):
            try:
                await asyncio.wait_for(ws.send_json(event), .2)
            except Exception:
                # The receive loop owns disconnect/revocation, never transfer ownership here.
                pass

    async def notify(self):
        self._sync()
        await self.broadcast(dict(type='safety.state', safety_state=self.state,
            lease_owner_client_id=self.lease_owner_client_id, control_lease_id=self.control_lease_id,
            session_epoch=self.session_epoch, active_trial_id=self.active_trial_id,
            generation_id=self.generation_id, fault_reason=self.fault_reason,
            competing_publishers=self.competing_publishers, config_revision=self.config_revision,
            stamp_ms=int(time.time()*1000)))

    async def register_client(self, client_id, ws):
        if client_id in self.clients:
            await ws.close(code=4409)
            return False
        if client_id in self._seen_clients or not self.clients:
            await self.on_reconnect(self.rosbridge.latest_robot_safety_state)
        self._seen_clients.add(client_id)
        self.clients[client_id] = ws
        payload = self.claim_control(client_id)
        await ws.send_json({'type': 'session.welcome', **payload.model_dump(mode='json')})
        # Only new client needs initial snapshot; observers don't disrupt controller.
        event = dict(type='safety.state', safety_state=self.state, lease_owner_client_id=self.lease_owner_client_id,
                     control_lease_id=self.control_lease_id, session_epoch=self.session_epoch,
                     active_trial_id=self.active_trial_id, generation_id=self.generation_id,
                     fault_reason=self.fault_reason, competing_publishers=self.competing_publishers,
                     config_revision=self.config_revision, stamp_ms=int(time.time()*1000))
        await ws.send_json(event)
        return True

    async def release_control(self, client_id):
        if client_id != self.lease_owner_client_id:
            return
        # Revoke locally before awaiting any I/O.
        lease = self.control_lease_id
        self.lease_owner_client_id = self.control_lease_id = None
        await self.disarm(reason='controller_disconnect', zero_lease=lease)

    async def disconnect_client(self, client_id):
        self.clients.pop(client_id, None)
        await self.release_control(client_id)

    async def _zero(self, lease=None):
        if self.rosbridge.is_connected:
            await self.rosbridge.publish_teleop(0.0, 0.0, self.session_epoch, self.last_seq + 1,
                                               lease or self.control_lease_id or '')

    def _invalidate(self):
        self._safety_revision += 1
        self.session_epoch += 1
        self.last_seq = -1
        self.active_trial_id = None

    async def disarm(self, client_id=None, reason='operator_disarm', zero_lease=None):
        if self.state not in LATCHES:
            self.state = SafetyState.DISARMED
        self._invalidate()
        self._sync()
        try:
            await self._zero(zero_lease)
            if self.rosbridge.is_connected:
                await self.rosbridge.publish_safety_cmd('DISARM', reason=reason)
        except Exception:
            pass  # Robot-side monotonic lease expiry remains mandatory.
        await self.notify()
        return self.snapshot(reason)

    async def on_reconnect(self, robot_state=None):
        if robot_state:
            self.session_epoch = max(self.session_epoch, int(robot_state.get('session_epoch', 0)))
            remote = SafetyState(robot_state.get('state', 'DISARMED'))
            if remote in LATCHES and self.state != SafetyState.ESTOP_LATCHED:
                self.state = remote
                self.fault_reason = robot_state.get('fault_reason')
        return await self.disarm(reason='link_reconnect')

    async def on_link_loss(self):
        await self.disarm(reason='rosbridge_disconnected')

    async def on_robot_state(self, data):
        remote = SafetyState(data['state'])
        self.session_epoch = max(self.session_epoch, int(data.get('session_epoch', 0)))
        self.config_revision = max(self.config_revision, int(data.get('config_revision', 1)))
        self.competing_publishers = data.get('competing_publishers', [])
        if remote in LATCHES:
            self._safety_revision += 1
            if self.state != SafetyState.ESTOP_LATCHED:
                self.state = remote
                self.fault_reason = data.get('fault_reason')
            self.active_trial_id = None
        elif remote == SafetyState.DISARMED and self.state not in LATCHES:
            self.state = remote
            self.active_trial_id = None
        # Remote armed snapshots never independently authorize local motion.
        await self.notify()

    async def on_runner_status(self, data):
        await self.broadcast(dict(type='trial.status', trial_id=data.get('trial_id', ''),
            profile_id=data.get('profile_id', ''), runner_state=data.get('runner_state', data.get('state', 'FAULT')),
            generation_id=data.get('generation_id', 0), close_hits=data.get('close_hits', 0),
            confirm_frames=data.get('confirm_frames', 2), message=data.get('message', data.get('reason', '')),
            stamp_ms=data.get('stamp_ms', int(time.time()*1000))))

    def _require_owner(self, client_id):
        if not self.control_lease_id or client_id != self.lease_owner_client_id:
            raise HTTPException(409, 'Active control lease required')

    async def arm_manual(self, client_id):
        self._require_owner(client_id)
        if self.state != SafetyState.DISARMED or not self.rosbridge.is_connected or not self.transport.is_connected:
            raise HTTPException(409, 'Connected DISARMED robot required')
        epoch, lease = self.session_epoch, self.control_lease_id
        try:
            publishers = await self.rosbridge.query_cmd_vel_publishers()
        except Exception as exc:
            raise HTTPException(409, 'Publisher audit unavailable') from exc
        self.competing_publishers = [p for p in publishers if p != '/JETAUTO_SAFETY_GATE']
        if self.competing_publishers:
            raise HTTPException(409, detail={'detail': 'Competing actuator publishers',
                                           'offending_publishers': self.competing_publishers})
        async with self._transition:
            self._require_owner(client_id)
            if self.state != SafetyState.DISARMED or epoch != self.session_epoch or lease != self.control_lease_id:
                raise HTTPException(409, 'Safety state changed during audit')
            self.session_epoch += 1
            self.last_seq = -1
            arm_epoch = self.session_epoch
            await self._command('ARM_MANUAL', SafetyState.ARMED_MANUAL, session_epoch=arm_epoch, lease_id=lease)
            if self.state != SafetyState.DISARMED or lease != self.control_lease_id or arm_epoch != self.session_epoch:
                raise HTTPException(409, 'Arming interrupted')
            self.state = SafetyState.ARMED_MANUAL
        await self.notify()
        return self.arm_response()

    def arm_response(self):
        return ArmManualResponse(safety_state=self.state, control_lease_id=self.control_lease_id,
            session_epoch=self.session_epoch, teleop_lease_ms=250, max_v=self.settings.max_v, max_w=self.settings.max_w)

    async def handle_teleop_cmd(self, client_id, control_lease_id, session_epoch, seq, v, w, **unused):
        if (self.state != SafetyState.ARMED_MANUAL or client_id != self.lease_owner_client_id
            or control_lease_id != self.control_lease_id or session_epoch != self.session_epoch
            or type(seq) is not int or seq <= self.last_seq or not math.isfinite(v) or not math.isfinite(w)):
            return False
        self.last_seq = seq
        try:
            await self.rosbridge.publish_teleop(max(-self.settings.max_v, min(self.settings.max_v, v)),
                max(-self.settings.max_w, min(self.settings.max_w, w)), session_epoch, seq, control_lease_id)
            return True
        except Exception:
            await self.on_link_loss()
            return False

    async def trigger_estop(self, reason='operator_button', client_id=None):
        self.state = SafetyState.ESTOP_LATCHED
        self._invalidate()
        self._sync()
        fallback = not self.rosbridge.is_connected
        try:
            await self.rosbridge.publish_safety_cmd('ESTOP', reason=reason)
            await self._zero()
        except Exception:
            fallback = True
        await self.notify()
        # Zero/latch first, process teardown second; supervisor preserves SIGINT_ONLY.
        if self.transport.is_connected:
            if fallback:
                try:
                    await asyncio.wait_for(self.transport.ssh_zero_velocity(reason=reason), 3)
                except Exception:
                    pass
            try:
                await self.transport.run_supervisor_cmd({'action': 'stop_all', 'estop': True})
            except Exception:
                pass
        await self.notify()
        return self.snapshot(reason, fallback)

    async def clear_latch(self, client_id, keys_idle, confirm_clear):
        if not keys_idle or not confirm_clear or self.state in ARMED or not self.rosbridge.is_connected:
            raise HTTPException(409, 'Idle keys, explicit confirmation, and connected robot required')
        if self.state == SafetyState.FAULT_LOCKED or self.fault_reason:
            health = self.rosbridge.get_camera_health()
            if not health or health.status == 'fault':
                raise HTTPException(409, 'Underlying sensor fault persists')
        previous, revision = self.state, self._safety_revision
        await self._command('CLEAR_LATCH', SafetyState.DISARMED, keys_idle=True, fault_resolved=True)
        if self.state != previous or revision != self._safety_revision:
            raise HTTPException(409, 'Safety state changed while clearing')
        self.state = SafetyState.DISARMED
        self.fault_reason = None
        self._invalidate()
        await self.notify()
        return self.snapshot()

    def set_autonomous_armed(self, trial_id, generation_id):
        if self.state != SafetyState.DISARMED:
            raise HTTPException(409, 'DISARMED required')
        self.state = SafetyState.ARMED_AUTONOMOUS
        self.active_trial_id, self.generation_id = trial_id, generation_id
        self._sync()

    async def manual_override(self, client_id, control_lease_id):
        self._require_owner(client_id)
        if self.state != SafetyState.ARMED_AUTONOMOUS or control_lease_id != self.control_lease_id:
            raise HTTPException(409, 'Active autonomous trial and control lease required')
        trial = self.active_trial_id
        self._invalidate()
        await self._zero()
        await self.rosbridge.publish_safety_cmd('MANUAL_OVERRIDE', session_epoch=self.session_epoch, lease_id=self.control_lease_id)
        if self.state != SafetyState.ARMED_AUTONOMOUS:
            raise HTTPException(409, 'Handover interrupted')
        self.state = SafetyState.ARMED_MANUAL
        if trial and self.transport.is_connected:
            await self.transport.run_supervisor_cmd({'action': 'stop_job', 'job_id': trial, 'estop': False})
        await self.notify()
        return self.arm_response()

    def assert_can_restart_ros(self):
        if self.state in ARMED:
            raise HTTPException(409, 'Cannot restart ROS while armed')

    def check_gpu_admission(self, metrics):
        if metrics.mem_available_mib < 900 or metrics.disk_free_mib < 1536:
            raise HTTPException(409, 'Requires MemAvailable >= 900 MiB and disk free >= 1536 MiB')

    async def robot_status(self):
        resources = None
        if self.transport.is_connected:
            try:
                resources = await self.transport.probe_system_health()
            except Exception:
                pass
        return RobotStatusResponse(connected=self.transport.is_connected and self.rosbridge.is_connected,
            ssh_connected=self.transport.is_connected, rosbridge_connected=self.rosbridge.is_connected,
            safety_state=self.state, config_revision=self.config_revision, host=self.transport.host,
            tunneled_rosbridge_port=self.transport.tunneled_port, video_stream_url=self.video_stream_url,
            control_lease_owner=self.lease_owner_client_id, active_trial_id=self.active_trial_id,
            resources=resources, camera_health=self.rosbridge.get_camera_health())

    async def _command(self, command, expected_state, **fields):
        try:
            if hasattr(self.rosbridge, 'command_and_wait'):
                return await self.rosbridge.command_and_wait(command, expected_state=expected_state, **fields)
            await self.rosbridge.publish_safety_cmd(command, **fields)
        except Exception as exc:
            raise HTTPException(409, 'Robot did not confirm safety transition') from exc

    async def broadcast_health(self):
        if self.state in ARMED and not (self.transport.is_connected and self.rosbridge.is_connected):
            await self.disarm(reason='robot_link_lost')
        status = await self.robot_status()
        camera, resources = status.camera_health, status.resources
        await self.broadcast(dict(type='robot.health', connected=status.connected,
            ssh_connected=status.ssh_connected, rosbridge_connected=status.rosbridge_connected,
            camera_hz=camera.hz if camera else 0.0, camera_age_sec=camera.age_sec if camera else 1e9,
            camera_status=camera.status if camera else 'fault',
            mem_available_mib=resources.mem_available_mib if resources else None,
            swap_free_mib=resources.swap_free_mib if resources else None,
            disk_free_mib=resources.disk_free_mib if resources else None,
            disk_status=('block' if resources.disk_free_mib < 1536 else 'warn' if resources.disk_free_mib < 2560 else 'ok') if resources else 'unknown',
            wifi_ssid=resources.wifi_ssid if resources else None, stamp_ms=int(time.time()*1000)))

    async def monitor_health(self):
        while True:
            try:
                await self.broadcast_health()
            except Exception:
                pass
            await asyncio.sleep(.5)
