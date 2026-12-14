"""PC-side lease ownership and fail-closed safety coordination."""
import asyncio
from contextlib import asynccontextmanager
import hmac
import math
import time
import uuid
from fastapi import HTTPException
from app.models.schemas import (SafetyState, SafetyStateResponse, ArmManualResponse,
                                ControlLeasePayload, RobotStatusResponse)
from app.services.rosbridge_client import MAX_CLOCK_SKEW_SEC, robot_stamp

LATCHES = (SafetyState.ESTOP_LATCHED, SafetyState.FAULT_LOCKED)
ARMED = (SafetyState.ARMED_MANUAL, SafetyState.ARMED_AUTONOMOUS)
# Only freshness failures can be verified from CameraInfo. In particular,
# healthy headers say nothing about RGB conversion, inference or a recorder.
CAMERA_FRESHNESS_FAULTS = frozenset({
    'camera stalled', 'camera has no observations', 'camera rate below 5.0 hz',
    'camera rate below 5.0 hz after inference', 'invalid camera header age',
    'stagnant or invalid observation stamp',
})


class SafetyCoordinator:
    def __init__(self, settings, transport, rosbridge, app=None):
        self.settings, self.transport, self.rosbridge, self.app = settings, transport, rosbridge, app
        self.state = SafetyState.DISARMED
        self._last_gate_report = None
        self._arms_in_flight = 0
        self._gate_epoch = 0
        self._gate_robot_ts = 0.0
        self._last_arm_robot_ts = None
        self._arm_generation = None
        self._arm_epoch = None
        self._autonomous_arm_wall = None
        self._confirmed_arm = None
        self._highest_generation_id = 0
        self._pending_autonomous = None
        self.runner_manager = None
        self.max_v, self.max_w = settings.max_v, settings.max_w
        self._disarm_wall = None
        self._early_disarm = None
        self._disarm_ack = None
        self._disarm_published = False
        self.disarm_confirmed = True  # No outstanding DISARM request at startup.
        self.control_lease_id = self.lease_owner_client_id = None
        self.session_epoch = 0
        self.last_seq = -1
        self.config_revision = 1
        self.active_trial_id = None
        self.generation_id = 0
        self.fault_reason = None
        self._active_faults = set()
        self.competing_publishers = []
        self.clients = {}
        self._registration = asyncio.Lock()
        self._transition = asyncio.Lock()
        self._safety_revision = 0
        self._estops_pending = 0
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
            active_trial_id=self.active_trial_id,
            reason=reason or self.fault_reason, ssh_fallback_used=ssh_fallback_used)

    def claim_control(self, client_id):
        if not self.lease_owner_client_id:
            self.lease_owner_client_id = client_id
            self.control_lease_id = 'lease-' + uuid.uuid4().hex
        return self._lease_payload(client_id)

    def _lease_payload(self, client_id):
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

    def _safety_payload(self):
        return dict(type='safety.state', safety_state=self.state,
            lease_owner_client_id=self.lease_owner_client_id, control_lease_id=None,
            session_epoch=self.session_epoch, active_trial_id=self.active_trial_id,
            generation_id=self.generation_id, fault_reason=self.fault_reason,
            competing_publishers=self.competing_publishers, config_revision=self.config_revision)

    async def notify(self):
        self._sync()
        await self.broadcast(dict(self._safety_payload(), stamp_ms=int(time.time()*1000)))

    async def register_client(self, client_id, ws):
        async with self._registration:
            if client_id in self.clients:
                await ws.close(code=4409)
                return False
            # A departing controller already revoked its lease. Reconcile an
            # empty session, never a returning observer alongside a controller.
            if not self.clients and not self.lease_owner_client_id:
                await self.on_reconnect(self.rosbridge.latest_robot_safety_state)
            payload = self.claim_control(client_id)
            try:
                async with asyncio.timeout(2):
                    while True:
                        state = self._safety_payload()
                        await ws.send_json({'type': 'session.welcome', **payload.model_dump(mode='json')})
                        await ws.send_json(dict(state, stamp_ms=int(time.time()*1000)))
                        # No await between reconciliation and joining broadcasts.
                        # Re-read ownership without claiming a newly vacant lease.
                        current = self._lease_payload(client_id)
                        if payload == current and state == self._safety_payload():
                            self.clients[client_id] = ws
                            return True
                        payload = current
            except (Exception, asyncio.CancelledError):
                await self.release_control(client_id)
                raise

    async def release_control(self, client_id):
        if client_id != self.lease_owner_client_id:
            return
        # Revoke locally before awaiting any I/O.
        lease = self.control_lease_id
        self.lease_owner_client_id = self.control_lease_id = None
        await self.disarm(reason='controller_disconnect', zero_lease=lease)

    async def disconnect_client(self, client_id, ws):
        # No await before removal and revocation. A slow welcome elsewhere
        # must never hold up the controller disconnect deadman.
        if self.clients.get(client_id) is not ws:
            return
        del self.clients[client_id]
        await self.release_control(client_id)

    async def _zero(self, epoch, seq, lease):
        if self.rosbridge.is_connected:
            await self.rosbridge.publish_teleop(0.0, 0.0, epoch, seq, lease or '')

    def _invalidate(self):
        self._safety_revision += 1
        self.session_epoch += 1
        self.last_seq = -1
        self.active_trial_id = None

    def _begin_disarm(self):
        self.disarm_confirmed = False
        self._disarm_published = False
        self._disarm_wall = None
        self._early_disarm = None
        self._disarm_ack = object()
        return self._disarm_ack

    async def _publish_disarm(self, ack, reason):
        wall = getattr(self.rosbridge, '_wall_clock', time.time)()
        await self.rosbridge.publish_safety_cmd('DISARM', reason=reason)
        if self._disarm_ack is ack and self.rosbridge.is_connected:
            self._disarm_wall = wall
            self._disarm_published = True
            if self._early_disarm is not None:
                self._record_robot_state(self._early_disarm)
                self._early_disarm = None

    def _after_autonomous_arm(self, stamp) -> bool:
        # A prior trial can reuse both identifiers, even in a matching arm report.
        if self._autonomous_arm_wall is None:
            return True
        upper = math.nextafter(self._autonomous_arm_wall + MAX_CLOCK_SKEW_SEC, math.inf)
        return stamp is not None and stamp > upper

    def _confirm_disarm(self, data) -> bool:
        stamp = robot_stamp(data)
        generation = data.get('generation_id')
        if not self._after_autonomous_arm(stamp):
            return False
        if self._disarm_ack is not None:
            if not self._disarm_published:
                # Only startup reconciliation may use a reply received during send.
                if self._last_arm_robot_ts is None:
                    self._early_disarm = dict(data)
                return False
            if self._last_arm_robot_ts is not None or self._gate_robot_ts or stamp is not None:
                if stamp is None or stamp < self._disarm_wall - MAX_CLOCK_SKEW_SEC:
                    return False
            if self._arm_generation is not None:
                if type(generation) is not int or generation < self._arm_generation:
                    return False
                # An unseen intermediate generation may have stopped before reconnect.
                if generation > self._arm_generation:
                    upper = math.nextafter(self._disarm_wall + MAX_CLOCK_SKEW_SEC, math.inf)
                    if stamp is None or stamp <= upper:
                        return False
        elif self._last_arm_robot_ts is not None:
            # Lease expiry or goal completion must follow a witnessed active arm.
            if self.state not in ARMED or self._confirmed_arm is None:
                return False
            state, epoch, gen, confirmed_stamp = self._confirmed_arm
            if (state != self.state or epoch != data.get('session_epoch')
                    or type(generation) is not int or generation != gen
                    or stamp is None or stamp <= confirmed_stamp):
                return False
        if self._last_arm_robot_ts is not None:
            if stamp is None or stamp <= self._last_arm_robot_ts:
                return False
            self._last_arm_robot_ts = self._arm_generation = self._arm_epoch = self._confirmed_arm = None
            self._autonomous_arm_wall = None
        self.disarm_confirmed = True
        self._disarm_ack = None
        return True

    async def disarm(self, client_id=None, reason='operator_disarm', zero_lease=None):
        brake = self.session_epoch, self.last_seq + 1, zero_lease or self.control_lease_id
        ack = self._begin_disarm()
        if self.state not in LATCHES:
            self.state = SafetyState.DISARMED
        self._invalidate()
        self._sync()
        if self.runner_manager:
            self.runner_manager.mark_stopping()
        try:
            await self._zero(*brake)
        except Exception:
            pass
        finally:
            # Attempt DISARM even if the socket handler was cancelled mid-zero.
            try:
                if self.rosbridge.is_connected:
                    await self._publish_disarm(ack, reason)
            except Exception:
                pass  # Keep restart blocked pending authoritative reconciliation.
            finally:
                await self._stop_trials(reason)
        await self.notify()
        return self.snapshot(reason)

    async def _stop_trials(self, reason, *, estop=False):
        if self.runner_manager:
            try:
                await self.runner_manager.stop_active(reason, estop=estop)
            except Exception:
                # Unconfirmed cleanup retains claims; it must not interrupt
                # braking or publication of the safety transition.
                pass

    async def on_reconnect(self, robot_state=None):
        if robot_state:
            self._record_robot_state(robot_state)
        return await self.disarm(reason='link_reconnect')

    async def on_link_loss(self):
        async def ssh_brake():
            if self.transport.is_connected:
                try:
                    await asyncio.wait_for(self.transport.ssh_zero_velocity('rosbridge_disconnected'), 3)
                except Exception:
                    pass

        # The independent SSH brake must not wait for bag finalization.
        await asyncio.gather(self.disarm(reason='rosbridge_disconnected'), ssh_brake())

    @property
    def robot_reported_state(self):
        return self._last_gate_report['state'] if self._last_gate_report else None

    def _record_fault(self, reason, data):
        cause = str(reason or 'unknown').strip().casefold()
        self._active_faults.add(cause)
        # The runner and the gate may report the same fault at different
        # times. Recovery must follow the most recent report from either.
        if cause in CAMERA_FRESHNESS_FAULTS:
            self.rosbridge.mark_camera_fault(robot_stamp(data))

    def _record_robot_state(self, data):
        remote = SafetyState(data['state'])
        # The gate retains its last arm epoch on stop. The PC independently
        # increments session_epoch on invalidation, so it isn't an ack floor.
        epoch, stamp = data.get('session_epoch'), robot_stamp(data)
        generation = data.get('generation_id')
        if type(generation) is int:
            self._highest_generation_id = max(self._highest_generation_id, generation)
        ordered = type(epoch) is int and epoch >= self._gate_epoch and (
            not self._gate_robot_ts or (stamp is not None and stamp > self._gate_robot_ts))
        if (remote in ARMED and self.state in ARMED and self._confirmed_arm is not None
                and stamp is not None and stamp <= self._gate_robot_ts):
            return
        if remote == SafetyState.DISARMED:
            if not ordered or not self._confirm_disarm(data):
                if ordered and self._arms_in_flight:
                    self._safety_revision += 1
                return
        if ordered:
            self._gate_epoch = epoch
            self._gate_robot_ts = stamp or 0.0
        self._last_gate_report = dict(data)
        if remote in ARMED:
            self._gate_robot_ts = max(self._gate_robot_ts, stamp or 0.0)
            # A delayed copy of the arm must not cancel an outstanding DISARM.
            delayed_arm = (self._disarm_ack is not None and remote == SafetyState.ARMED_AUTONOMOUS
                           and type(epoch) is int and epoch == self._arm_epoch
                           and type(generation) is int and generation == self._arm_generation
                           and stamp is not None and not self._after_autonomous_arm(stamp))
            self._invalidate_disarm(preserve_request=delayed_arm)
            if self.state not in ARMED and not self._arms_in_flight:
                if (remote == SafetyState.ARMED_AUTONOMOUS and type(generation) is int
                        and (self._arm_epoch is None or self._arm_generation is None
                             or generation > self._arm_generation)):
                    self._arm_epoch, self._arm_generation = epoch, generation
                elif (remote == SafetyState.ARMED_MANUAL and type(epoch) is int
                      and (self._arm_epoch is None or epoch > self._arm_epoch)):
                    self._arm_epoch, self._arm_generation = epoch, None
            matches = (self._arm_generation is None if remote == SafetyState.ARMED_MANUAL else
                       generation == self._arm_generation and
                       data.get('active_trial_id', self.active_trial_id) == self.active_trial_id)
            if (ordered and matches and stamp is not None and epoch == self._arm_epoch
                    and type(generation) is int):
                self._confirmed_arm = (remote, epoch, generation, stamp)
        elif remote in LATCHES:
            self.disarm_confirmed = ordered and (self._disarm_ack is None or self._disarm_published)
        self.session_epoch = max(self.session_epoch, self._gate_epoch)
        self.config_revision = max(self.config_revision, int(data.get('config_revision', 1)))
        self.competing_publishers = data.get('competing_publishers', [])
        if remote in LATCHES:
            self._safety_revision += 1
            if remote == SafetyState.FAULT_LOCKED:
                self._record_fault(data.get('fault_reason'), data)
            if self.state != SafetyState.ESTOP_LATCHED:
                self.state = remote
                self.fault_reason = data.get('fault_reason')
            self.active_trial_id = None
        elif remote == SafetyState.DISARMED and self.state not in LATCHES:
            self.state = remote
            self.active_trial_id = None
        # Remote armed snapshots never independently authorize local motion.
        return remote == SafetyState.DISARMED or remote in LATCHES

    async def on_robot_state(self, data):
        if self._record_robot_state(data):
            await self._stop_trials('robot_' + data['state'].lower(),
                                    estop=self.state == SafetyState.ESTOP_LATCHED)
        await self.notify()

    async def on_runner_status(self, data):
        if self.runner_manager:
            self.runner_manager.on_runner_status(data)
            trial = self.runner_manager.trials.get(data.get('trial_id'))
            if (trial and not trial.stopping and trial.state == 'RUNNING'
                    and type(data.get('generation_id')) is int
                    and data['generation_id'] == trial.generation_id
                    and data.get('runner_state', data.get('state')) == 'REACHED_GOAL'):
                await self.disarm(reason='reached_goal')
        if data.get('runner_state', data.get('state')) == 'FAULT':
            # The gate preserves its E-STOP reason if a runner fails while
            # latched. Retain this independent evidence for the clear guard.
            self._safety_revision += 1
            reason = data.get('reason') or data.get('message') or 'unknown'
            self._record_fault(reason, data)
        await self.broadcast(dict(type='trial.status', trial_id=data.get('trial_id', ''),
            profile_id=data.get('profile_id', ''), runner_state=data.get('runner_state', data.get('state', 'FAULT')),
            generation_id=data.get('generation_id', 0), close_hits=data.get('close_hits', 0),
            confirm_frames=data.get('confirm_frames', 2), message=data.get('message', data.get('reason', '')),
            stamp_ms=data.get('stamp_ms', int(time.time()*1000))))

    def _require_owner(self, client_id):
        if not self.control_lease_id or client_id != self.lease_owner_client_id:
            raise HTTPException(409, 'Active control lease required')

    def require_control_lease(self, client_id, proof):
        self._require_owner(client_id)
        if not isinstance(proof, str) or not hmac.compare_digest(proof.encode(), self.control_lease_id.encode()):
            raise HTTPException(409, 'Active control lease required')

    @asynccontextmanager
    async def _arm_transition(self):
        self._arms_in_flight += 1
        try:
            async with self._transition:
                yield
        finally:
            self._arms_in_flight -= 1

    def _issuing_arm(self, epoch, generation=None):
        # Even a timeout can mean the gate applied the command.
        self._gate_epoch = self._arm_epoch = epoch
        self._arm_generation = generation
        if generation is not None:
            self._autonomous_arm_wall = getattr(self.rosbridge, '_wall_clock', time.time)()
        self._invalidate_disarm()

    def _invalidate_disarm(self, *, preserve_request=False):
        self.disarm_confirmed = False
        if not preserve_request:
            self._disarm_ack = None
            self._disarm_published = False
        self._last_arm_robot_ts = self._gate_robot_ts
        self._confirmed_arm = None

    async def arm_manual(self, client_id):
        self._require_owner(client_id)
        if self.state != SafetyState.DISARMED or not self.rosbridge.is_connected or not self.transport.is_connected:
            raise HTTPException(409, 'Connected DISARMED robot required')
        epoch, lease = self.session_epoch, self.control_lease_id
        async with self._arm_transition():
            try:
                publishers = await self.rosbridge.query_cmd_vel_publishers()
            except Exception as exc:
                raise HTTPException(409, 'Publisher audit unavailable') from exc
            self.competing_publishers = [p for p in publishers if p != '/JETAUTO_SAFETY_GATE']
            if self.competing_publishers:
                raise HTTPException(409, detail={'detail': 'Competing actuator publishers',
                                               'offending_publishers': self.competing_publishers})
            self.require_control_lease(client_id, lease)
            if self.state != SafetyState.DISARMED or epoch != self.session_epoch:
                raise HTTPException(409, 'Safety state changed during audit')
            self.session_epoch += 1
            self.last_seq = -1
            arm_epoch = self.session_epoch

            def issue_arm():
                # DISARM and E-STOP bypass the ROS command lock while queued.
                self.require_control_lease(client_id, lease)
                if (self.state != SafetyState.DISARMED or self.session_epoch != arm_epoch
                        or not self.transport.is_connected or not self.rosbridge.is_connected):
                    raise HTTPException(409, 'Arming interrupted')
                self._issuing_arm(arm_epoch)

            prior_report = self._last_gate_report
            revision = self._safety_revision
            await self._command('ARM_MANUAL', SafetyState.ARMED_MANUAL, before_send=issue_arm,
                                session_epoch=arm_epoch, lease_id=lease)
            if self._last_gate_report is not prior_report and self.robot_reported_state != SafetyState.ARMED_MANUAL:
                raise HTTPException(409, 'Gate acknowledgement superseded')
            if (self.disarm_confirmed or self.state != SafetyState.DISARMED or revision != self._safety_revision
                    or lease != self.control_lease_id or arm_epoch != self.session_epoch):
                raise HTTPException(409, 'Arming interrupted')
            self.state = SafetyState.ARMED_MANUAL
        await self.notify()
        self.require_control_lease(client_id, lease)
        return self.arm_response()

    def arm_response(self):
        return ArmManualResponse(safety_state=self.state, control_lease_id=self.control_lease_id,
            session_epoch=self.session_epoch, teleop_lease_ms=250, max_v=self.max_v, max_w=self.max_w)

    async def handle_teleop_cmd(self, client_id, control_lease_id, session_epoch, seq, v, w, **unused):
        if (self.state != SafetyState.ARMED_MANUAL or client_id != self.lease_owner_client_id
            or control_lease_id != self.control_lease_id or session_epoch != self.session_epoch
            or type(seq) is not int or seq <= self.last_seq or not math.isfinite(v) or not math.isfinite(w)):
            return False
        self.last_seq = seq
        try:
            await self.rosbridge.publish_teleop(max(-self.max_v, min(self.max_v, v)),
                max(-self.max_w, min(self.max_w, w)), session_epoch, seq, control_lease_id)
            return True
        except Exception:
            await self.on_link_loss()
            return False

    async def trigger_estop(self, reason='operator_button', client_id=None):
        brake = self.session_epoch, self.last_seq + 1, self.control_lease_id
        self.state = SafetyState.ESTOP_LATCHED
        self._invalidate()
        self._sync()
        if self.runner_manager:
            self.runner_manager.mark_stopping()
        self._estops_pending += 1
        try:
            # Bypass the command/ack lock even if a CLEAR_LATCH is waiting.
            fallback = not self.rosbridge.is_connected
            if not fallback:
                try:
                    await self.rosbridge.publish_safety_cmd('ESTOP', reason=reason)
                    await self._zero(*brake)
                except Exception:
                    fallback = True
            if fallback and self.transport.is_connected:
                try:
                    await asyncio.wait_for(self.transport.ssh_zero_velocity(reason=reason), 3)
                except Exception:
                    pass
            # Supervisor-wide braking and browser delivery must not wait for
            # trial cleanup or depend on its success.
            if self.transport.is_connected:
                await asyncio.gather(
                    self._stop_trials(reason, estop=True),
                    self.transport.run_supervisor_cmd({'action': 'stop_all', 'estop': True}),
                    self.notify(), return_exceptions=True)
            else:
                await self._stop_trials(reason, estop=True)
                await self.notify()
        finally:
            self._estops_pending -= 1
        return self.snapshot(reason, fallback)

    def _check_clear(self, client_id, revision):
        self._require_owner(client_id)
        if (self.state not in LATCHES or self._estops_pending or revision != self._safety_revision
                or not self.rosbridge.is_connected or not self.transport.is_connected):
            raise HTTPException(409, 'A stable latch and connected robot are required')
        # Keep all FAULT causes across later E-STOPs. The gate echoes the
        # operator reason as fault_reason on ESTOP, which is not a new fault.
        if self.state == SafetyState.FAULT_LOCKED and not self._active_faults:
            raise HTTPException(409, 'Unknown gate fault')
        for cause in self._active_faults:
            if cause not in CAMERA_FRESHNESS_FAULTS:
                # The current supervisor has no trial-bound recorder recovery
                # proof. A different running recorder cannot resolve this.
                raise HTTPException(409, f'Unverified fault: {cause}')
            health = self.rosbridge.get_camera_health()
            if not health or health.status == 'fault' or not (health.hz >= 5 and 0 <= health.age_sec <= 1):
                raise HTTPException(409, 'Underlying camera fault persists')

    async def clear_latch(self, client_id, keys_idle, confirm_clear):
        if not keys_idle or not confirm_clear:
            raise HTTPException(409, 'Idle keys and explicit confirmation required')
        previous, revision = self.state, self._safety_revision
        self._check_clear(client_id, revision)
        floor_ts = max(self._gate_robot_ts, self._last_arm_robot_ts or 0.0)
        floor_epoch = self._gate_epoch

        def issue_clear():
            nonlocal floor_ts, floor_epoch
            self._check_clear(client_id, revision)
            floor_ts = max(self._gate_robot_ts, self._last_arm_robot_ts or 0.0)
            floor_epoch = self._gate_epoch

        ack = await self._command('CLEAR_LATCH', SafetyState.DISARMED,
                            before_send=issue_clear, session_epoch=floor_epoch,
                            keys_idle=True, fault_resolved=True)
        if self.state != previous or revision != self._safety_revision:
            raise HTTPException(409, 'Safety state changed while clearing')
        stamp = robot_stamp(ack)
        if floor_ts > 0.0 or stamp is not None:
            if (stamp is None or stamp <= floor_ts
                    or type(ack.get('session_epoch')) is not int or ack['session_epoch'] < floor_epoch
                    or not self._after_autonomous_arm(stamp)):
                raise HTTPException(409, 'Clear acknowledgement lacks ordered gate evidence')
        # CLEAR_LATCH is an explicit disarm acknowledgement even while the
        # local latch intentionally rejects ordinary DISARMED broadcasts.
        self._last_gate_report = dict(ack)
        if type(ack.get('session_epoch')) is int:
            self._gate_epoch = max(self._gate_epoch, ack['session_epoch'])
        if stamp is not None:
            self._gate_robot_ts = max(self._gate_robot_ts, stamp)
        self._last_arm_robot_ts = self._arm_generation = self._arm_epoch = self._confirmed_arm = None
        self._autonomous_arm_wall = None
        self.disarm_confirmed = True
        self._disarm_ack = None
        self._disarm_published = False
        self.state = SafetyState.DISARMED
        self.fault_reason = None
        self._active_faults.clear()
        self._invalidate()
        await self.notify()
        return self.snapshot()

    async def trigger_fault(self, reason):
        self._record_fault(reason, {})
        if self.state == SafetyState.ESTOP_LATCHED:
            return
        self.state, self.fault_reason = SafetyState.FAULT_LOCKED, reason
        self._invalidate()
        self._sync()
        if self.runner_manager:
            self.runner_manager.mark_stopping()
        try:
            await self.rosbridge.publish_safety_cmd('FAULT', reason=reason)
        except Exception:
            if self.transport.is_connected:
                try:
                    await asyncio.wait_for(self.transport.ssh_zero_velocity(reason=reason), 3)
                except Exception:
                    pass
        await self._stop_trials(reason)
        await self.notify()

    @property
    def highest_generation_id(self):
        return self._highest_generation_id

    async def arm_autonomous(self, trial_id, generation_id, revalidate):
        async with self._arm_transition():
            revision = self._safety_revision

            def issue():
                revalidate()
                if (generation_id <= self._highest_generation_id or not self.disarm_confirmed
                        or self.state != SafetyState.DISARMED or revision != self._safety_revision):
                    raise HTTPException(409, 'Autonomous arm interrupted')
                self._pending_autonomous = (trial_id, generation_id)
                self._issuing_arm(self._gate_epoch, generation_id)

            try:
                ack = await self._command('ARM_AUTONOMOUS', SafetyState.ARMED_AUTONOMOUS,
                    before_send=issue, trial_id=trial_id, generation_id=generation_id,
                    runner_ready=True, sensor_healthy=True)
                revalidate()
                if (self._pending_autonomous is None or self.disarm_confirmed
                        or revision != self._safety_revision or ack.get('active_trial_id') != trial_id
                        or type(ack.get('generation_id')) is not int or ack['generation_id'] != generation_id):
                    raise HTTPException(409, 'Autonomous acknowledgement interrupted')
                self.set_autonomous_armed(trial_id, generation_id)
            except (Exception, asyncio.CancelledError):
                if self._pending_autonomous is not None:
                    await self.disarm(reason='autonomous_arm_failed')
                raise
            finally:
                self._pending_autonomous = None
        await self.notify()

    def set_autonomous_armed(self, trial_id, generation_id):
        pending = self._pending_autonomous == (trial_id, generation_id)
        if (type(generation_id) is not int or generation_id < self._highest_generation_id
                or (generation_id == self._highest_generation_id and not pending)):
            raise HTTPException(409, 'generation_id must strictly increase')
        if self.state != SafetyState.DISARMED:
            raise HTTPException(409, 'DISARMED required')
        self._highest_generation_id = generation_id
        # Autonomous arms retain the manual epoch, including through soft_stop.
        if not pending:
            self._issuing_arm(self._gate_epoch, generation_id)
        self.state = SafetyState.ARMED_AUTONOMOUS
        self.active_trial_id, self.generation_id = trial_id, generation_id
        self._sync()

    async def manual_override(self, client_id, control_lease_id):
        async with self._arm_transition():
            self.require_control_lease(client_id, control_lease_id)
            if self.state != SafetyState.ARMED_AUTONOMOUS:
                raise HTTPException(409, 'Active autonomous trial and control lease required')
            trial, revision = self.active_trial_id, self._safety_revision
            epoch = self.session_epoch + 1
            prior_report = self._last_gate_report

            def check_handover():
                if (not trial or self.active_trial_id != trial or revision != self._safety_revision
                        or self.state != SafetyState.ARMED_AUTONOMOUS or control_lease_id != self.control_lease_id
                        or not self.transport.is_connected or not self.rosbridge.is_connected):
                    raise HTTPException(409, 'Handover interrupted')

            def issue_override():
                check_handover()
                self._issuing_arm(epoch)

            async def cancel_trial():
                if self.runner_manager and trial in self.runner_manager.trials:
                    # Handover requires confirmed cancellation, unlike braking.
                    await self.runner_manager.stop_active('manual_override')
                    return
                result = await self.transport.run_supervisor_cmd(
                    {'action': 'stop_job', 'job_id': trial, 'estop': False})
                job = result.get('job') or {}
                if (result.get('ok') is not True or job.get('job_id') != trial
                        or job.get('state') not in ('EXITED', 'STOPPED') or job.get('timed_out')):
                    raise RuntimeError('Trial cancellation unconfirmed')

            try:
                check_handover()
                if self.runner_manager:
                    self.runner_manager.mark_stopping()
                # The gate atomically revokes autonomy and zeros the wheels.
                # No local teleop is authorized while cancellation is pending.
                async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                    group.create_task(self._command('MANUAL_OVERRIDE', SafetyState.ARMED_MANUAL,
                        before_send=issue_override, session_epoch=epoch, lease_id=control_lease_id))
                    group.create_task(cancel_trial())
                check_handover()
                latest = self._last_gate_report
                if latest is not prior_report and (
                        latest['state'] != SafetyState.ARMED_MANUAL or latest.get('session_epoch') != epoch):
                    raise HTTPException(409, 'Gate acknowledgement superseded')
            except (Exception, asyncio.CancelledError) as exc:
                await self.disarm(reason='handover_failed')
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise HTTPException(409, 'Manual handover failed') from exc
            self.session_epoch, self.last_seq = epoch, -1
            self.active_trial_id = None
            self.state = SafetyState.ARMED_MANUAL
        await self.notify()
        self.require_control_lease(client_id, control_lease_id)
        return self.arm_response()

    def assert_not_arming(self):
        # A restart must never initiate a stop of a known active remote trial.
        remote_armed = self.robot_reported_state in ARMED and self._disarm_ack is None
        if self._arms_in_flight or self.state in ARMED or remote_armed:
            raise HTTPException(409, 'Cannot restart ROS while arming or armed')

    async def verify_safe_to_restart_ros(self):
        self.assert_can_restart_ros()

    def assert_can_restart_ros(self):
        self.assert_not_arming()
        pending = self.state == SafetyState.DISARMED and self._last_arm_robot_ts is not None
        if pending or self.robot_reported_state in ARMED or not self.disarm_confirmed:
            raise HTTPException(409, 'Cannot restart ROS while armed or disarm unconfirmed')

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
            ack = await self.rosbridge.command_and_wait(command, expected_state=expected_state, **fields)
            if (ack.get('state') != expected_state
                    or ('session_epoch' in fields and ack.get('session_epoch') != fields['session_epoch'])):
                raise RuntimeError('Mismatched safety acknowledgement')
            if expected_state in ARMED:
                self._gate_robot_ts = max(self._gate_robot_ts, robot_stamp(ack) or 0.0)
                if self._last_arm_robot_ts is not None:
                    self._last_arm_robot_ts = self._gate_robot_ts
            return ack
        except HTTPException:
            raise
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
