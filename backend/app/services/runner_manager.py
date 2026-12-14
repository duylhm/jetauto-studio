"""Resource admission and generation-bound, readiness-gated robot trials."""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from graphlib import TopologicalSorter
from threading import Lock
from uuid import uuid4

from fastapi import HTTPException

from app.models.schemas import ProfileLaunchRequest, SafetyState, TrialLaunchResponse, TrialStopResponse


class ResourceBusyError(HTTPException):
    def __init__(self):
        super().__init__(409, "Profile resources are busy")


class ResourceClaimTable:
    def __init__(self):
        self._owners = {}
        self._lock = Lock()

    def acquire(self, owner: str, resources: list[str]):
        with self._lock:
            if any(r in self._owners and self._owners[r] != owner for r in resources):
                raise ResourceBusyError()
            self._owners.update(dict.fromkeys(resources, owner))

    def release(self, owner: str):
        with self._lock:
            self._owners = {r: o for r, o in self._owners.items() if o != owner}


@dataclass
class Trial:
    trial_id: str
    profile_id: str
    generation_id: int
    started_at: datetime
    required_recording: bool
    state: str = "LOADING"
    bag_session_id: str | None = None
    jobs: list = field(default_factory=list)
    started_jobs: set[str] = field(default_factory=set)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    monitor: asyncio.Task | None = None
    stopping: bool = False
    cleanup_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    process_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cleanup_complete: bool = False
    cleanup_error: str | None = None


class RunnerManager:
    def __init__(self, registry, transport, rosbridge, coordinator, bag_manager=None):
        self.registry, self.transport, self.rosbridge = registry, transport, rosbridge
        self.coordinator, self.bag_manager = coordinator, bag_manager
        self.claims = ResourceClaimTable()
        self.trials: dict[str, Trial] = {}
        self._generation = 0
        coordinator.runner_manager = self

    def on_runner_status(self, data):
        trial = self.trials.get(data.get("trial_id"))
        if (trial is None or trial.stopping or type(data.get("generation_id")) is not int
                or data["generation_id"] != trial.generation_id):
            return
        state = data.get("runner_state", data.get("state"))
        if state == "READY" and trial.state == "LOADING":
            trial.ready.set()
        elif state == "FAULT" and trial.state in ("LOADING", "RUNNING"):
            trial.state = "FAILED"
            trial.ready.set()  # Wake launch to reject rather than time out.

    def _check_sensors(self, profile):
        camera = self.rosbridge.get_camera_health()
        self._healthy(camera, 5.0, 1.0)
        for requirement in profile.preflight["required_topics"]:
            topic = requirement["topic"]
            health = (camera if topic == "/astra_cam/rgb/image_raw"
                      else self.rosbridge.get_topic_health(topic))
            self._healthy(health, requirement["min_hz"], requirement["max_age_sec"])

    @staticmethod
    def _healthy(health, min_hz, max_age):
        # Comparisons also reject NaN and infinite ages.
        if (health is None or health.status == "fault"
                or not health.hz >= min_hz or not 0 <= health.age_sec <= max_age):
            raise HTTPException(409, "Required sensor is unhealthy")

    def _check_launch(self, profile, body, trial=None, revision=None):
        coord = self.coordinator
        self._require_controller(body)
        if (coord.state != SafetyState.DISARMED or (trial is None and not coord.disarm_confirmed)
                or not self.transport.is_connected or not self.rosbridge.is_connected
                or (revision is not None and revision != coord._safety_revision)
                or (trial is not None and (trial.stopping or trial.state != "LOADING"))):
            raise HTTPException(409, "Connected, DISARMED robot required")
        if profile.execution_target != "robot":
            raise HTTPException(409, "Unsupported execution target")
        if profile.recording_policy == "required" and (
                not body.record_bag or not profile.bag_preset):
            raise HTTPException(409, "Required bag recorder unavailable")
        self._check_sensors(profile)

    def _require_controller(self, body):
        if body.control_lease_id is None:
            self.coordinator._require_owner(body.client_id)
        else:
            self.coordinator.require_control_lease(body.client_id, body.control_lease_id)

    async def _audit_publishers(self):
        publishers = await self.rosbridge.query_cmd_vel_publishers()
        competing = [p for p in publishers if p != "/JETAUTO_SAFETY_GATE"]
        if competing:
            raise HTTPException(409, dict(detail="Competing cmd_vel publishers", offending_publishers=competing))

    async def launch(self, profile_id: str, body: ProfileLaunchRequest):
        profile = self.registry.get_profile(profile_id)
        specs = self.registry.build_process_specs(profile_id, body.parameters)
        path_checks = self.registry.collect_robot_path_checks(profile_id, body.parameters)
        self._check_launch(profile, body)
        metrics = await self.transport.probe_system_health()
        self.coordinator.check_gpu_admission(metrics)
        if (metrics.mem_available_mib < profile.preflight.get("min_mem_available_mib", 900)
                or metrics.disk_free_mib < profile.preflight.get("min_disk_free_mib", 1536)):
            raise HTTPException(409, "Profile resource preflight failed")
        await self._audit_publishers()
        self._check_launch(profile, body)
        trial_id = "trial-" + uuid4().hex
        self.claims.acquire(trial_id, profile.resource_claims)
        self._generation = max(self._generation, self.coordinator.highest_generation_id) + 1
        trial = Trial(trial_id, profile_id, self._generation, datetime.now(timezone.utc),
                      profile.recording_policy == "required")
        self.trials[trial_id] = trial
        revision = self.coordinator._safety_revision
        try:
            if body.record_bag and profile.recording_policy != "none":
                try:
                    async with trial.process_lock:
                        self._check_launch(profile, body, trial, revision)
                        if self.bag_manager is None:
                            raise HTTPException(409, "Bag recorder unavailable")
                        session = await self.bag_manager.reserve_and_start(
                            preset_id=profile.bag_preset, experiment_group=body.bag_experiment_group,
                            prefix=body.bag_prefix, tag=body.bag_tag,
                            pc_dest_dir=body.pc_dest_dir or str(self.coordinator.settings.default_pc_bag_dir),
                            auto_delete_robot_copy=body.auto_delete_robot_copy)
                        trial.bag_session_id = session.session_id
                        if session.state != "RECORDING":
                            raise HTTPException(409, "Bag recording did not start")
                except Exception as exc:
                    if trial.required_recording and not trial.stopping:
                        await self._recording_failed(trial)
                        raise HTTPException(409, "Required bag recorder failed") from exc
                    raise
            self._check_launch(profile, body, trial, revision)
            # Monitoring starts before model loading: required recording must
            # survive inference/context initialization as well as active motion.
            trial.monitor = asyncio.create_task(self._monitor(trial))
            by_id = {spec.id: spec for spec in specs}
            for process_id in TopologicalSorter({s.id: s.depends_on for s in specs}).static_order():
                self._check_launch(profile, body, trial, revision)
                spec = by_id[process_id]
                job_id = trial_id if spec.role == "model" else trial_id + "-" + spec.id
                argv = [spec.interpreter, *spec.argv]
                if spec.role == "model":
                    argv += ["--trial-id", trial_id, "--generation-id", str(trial.generation_id)]
                async with trial.process_lock:
                    self._check_launch(profile, body, trial, revision)
                    # Retain uncertain starts for rollback after transport loss.
                    trial.jobs.append((spec, job_id))
                    payload = dict(
                        action="start_job", job_id=job_id, role=spec.role, argv=argv,
                        cwd=spec.cwd, env=spec.env, stop_policy=spec.stop_policy)
                    if path_checks:
                        payload["path_checks"] = path_checks
                    result = await self.transport.run_supervisor_cmd(payload)
                    if (isinstance(result, dict) and result.get("ok") is False
                            and result.get("error_code") == "PRE_SPAWN_REJECTED"
                            and result.get("spawned") is False and not result.get("job")):
                        # Only an explicit PRE_SPAWN_REJECTED marker proves start_job
                        # failed before Popen. Generic errors retain claims fail-closed.
                        trial.jobs.remove((spec, job_id))
                        raise HTTPException(409, "Process did not start")
                    if result.get("ok") is not True or result.get("job", {}).get("state") != "RUNNING":
                        raise HTTPException(409, "Process did not start")
                    trial.started_jobs.add(job_id)
                await self._wait_ready(trial, spec)
            if not trial.ready.is_set():
                raise HTTPException(409, "Real runner readiness required")
            await self._audit_publishers()
            await self._check_jobs(trial)
            self._check_launch(profile, body, trial, revision)
            await self.coordinator.arm_autonomous(trial_id, trial.generation_id,
                lambda: self._check_launch(profile, body, trial, revision))
            self._require_controller(body)
            if (trial.stopping or trial.state != "LOADING"
                    or self.coordinator.state != SafetyState.ARMED_AUTONOMOUS
                    or self.coordinator.active_trial_id != trial_id):
                raise HTTPException(409, "Trial arm superseded")
            trial.state = "RUNNING"
            return TrialLaunchResponse(trial_id=trial_id, profile_id=profile_id,
                generation_id=trial.generation_id, safety_state=self.coordinator.state,
                bag_session_id=trial.bag_session_id, started_at=trial.started_at)
        except (Exception, asyncio.CancelledError):
            if trial.state not in ("FAILED_RECORDING", "STOPPED"):
                trial.state = "FAILED"
            await self._cleanup(trial)
            raise

    async def _wait_ready(self, trial, spec):
        readiness = spec.readiness
        async with asyncio.timeout(readiness["timeout_sec"]):
            kind = readiness["type"]
            if kind == "ros_status_ack":
                if readiness.get("topic") != "/jetauto_studio/runner_status":
                    raise HTTPException(409, "Unsupported runner status topic")
                await trial.ready.wait()
            elif kind == "ros_node_alive":
                while readiness["node"] not in await self.rosbridge.query_nodes():
                    if trial.stopping:
                        raise HTTPException(409, "Trial stopped during readiness")
                    await asyncio.sleep(.05)
            elif kind == "topic_hz":
                while True:
                    health = self.rosbridge.get_topic_health(readiness["topic"])
                    if health and health.status != "fault" and health.hz >= readiness["min_hz"] and 0 <= health.age_sec <= 1:
                        break
                    if trial.stopping:
                        raise HTTPException(409, "Trial stopped during readiness")
                    await asyncio.sleep(.05)
            elif kind != "immediate":
                raise HTTPException(409, "Unknown readiness policy")

    async def _check_jobs(self, trial):
        result = await self.transport.run_supervisor_cmd({"action": "reconcile_jobs"})
        if trial.stopping:
            return
        if result.get("ok") is not True or not isinstance(result.get("jobs"), dict):
            raise RuntimeError("Supervisor audit unavailable")
        jobs = result["jobs"]
        if trial.required_recording and trial.bag_session_id and (
                jobs.get(trial.bag_session_id, {}).get("state") != "RUNNING"):
            await self._recording_failed(trial)
            raise HTTPException(409, "Required bag recorder failed")
        if any(jobs.get(job_id, {}).get("state") != "RUNNING" for job_id in trial.started_jobs):
            raise RuntimeError("Trial process exited")

    async def _recording_failed(self, trial):
        trial.state = "FAILED_RECORDING"
        trial.ready.set()
        try:
            # Braking and teardown must precede potentially slow browser I/O.
            await self.coordinator.trigger_fault("Required bag recorder failed")
        finally:
            await self.coordinator.broadcast(dict(type="trial.status", trial_id=trial.trial_id,
                profile_id=trial.profile_id, generation_id=trial.generation_id,
                runner_state=trial.state, close_hits=0, confirm_frames=2,
                message="Required bag recorder failed",
                stamp_ms=int(datetime.now(timezone.utc).timestamp()*1000)))

    async def _monitor(self, trial):
        try:
            while not trial.stopping:
                await asyncio.sleep(.05)
                if trial.stopping:
                    break
                await self._check_jobs(trial)
                if trial.state == "FAILED":
                    raise RuntimeError("Runner fault")
        except asyncio.CancelledError:
            raise
        except Exception:
            if not trial.stopping:
                if trial.state != "FAILED_RECORDING":
                    trial.state = "FAILED"
                    await self.coordinator.trigger_fault("Trial supervision failed")
                trial.ready.set()
                try:
                    await self._cleanup(trial, disarm=False)
                except HTTPException as exc:
                    # Cleanup records the latch and keeps claims. Retain the
                    # error for inspection instead of leaking a task exception.
                    trial.cleanup_error = str(exc.detail)

    def mark_stopping(self):
        # Invalidate supervision before a safety command can stop remote jobs.
        for trial in self.trials.values():
            if not trial.cleanup_complete:
                trial.stopping = True
                trial.ready.set()

    async def stop_active(self, reason, *, estop=False):
        self.mark_stopping()
        for trial in list(self.trials.values()):
            # Coordinator callbacks during our own DISARM/FAULT are reentrant.
            if not trial.cleanup_complete and not trial.cleanup_lock.locked():
                await self._cleanup(trial, disarm=False, reason=reason, estop=estop)

    async def _cleanup(self, trial, *, disarm=True, reason="trial_stop", estop=False):
        async with trial.cleanup_lock:
            if trial.cleanup_complete:
                return
            trial.stopping = True
            trial.ready.set()
            if trial.monitor and trial.monitor is not asyncio.current_task():
                trial.monitor.cancel()
                await asyncio.gather(trial.monitor, return_exceptions=True)
            if disarm:
                await self.coordinator.disarm(reason=reason)
            failures = []
            async with trial.process_lock:
                for spec, job_id in sorted(trial.jobs, key=lambda item: item[0].stop_order):
                    try:
                        result = await self.transport.run_supervisor_cmd(
                            dict(action="stop_job", job_id=job_id,
                                 estop=estop and spec.role != "recorder"))
                        unknown = "Unknown job_id: " + job_id
                        if (job_id not in trial.started_jobs and isinstance(result, dict)
                                and result.get("ok") is False and not result.get("job")
                                and result.get("error_code") == "UNKNOWN_JOB_ID"
                                and result.get("job_never_recorded") is True
                                and result.get("error") in (unknown, repr(unknown))):
                            # start_job persists a STARTING record before Popen, so
                            # UNKNOWN_JOB_ID proves Popen was never reached.
                            continue
                        job = result.get("job", {})
                        if (result.get("ok") is not True or job.get("state") not in ("STOPPED", "EXITED")
                                or job.get("timed_out")):
                            raise RuntimeError("Process stop unconfirmed")
                    except Exception as exc:
                        failures.append(exc)
            if trial.bag_session_id:
                try:
                    session = await self.bag_manager.stop_and_sync(trial.bag_session_id)
                    if session.state not in ("FINALIZED", "VERIFIED", "CLEANUP_DONE"):
                        raise RuntimeError("Bag finalization unconfirmed")
                except Exception as exc:
                    failures.append(exc)
            if failures:
                trial.cleanup_error = "Trial cleanup unconfirmed; resources retained"
                # A completed disarm remains DISARMED even when process
                # teardown is uncertain. Claims still block resource reuse.
                if self.coordinator.state != SafetyState.DISARMED:
                    await self.coordinator.trigger_fault("Trial cleanup unconfirmed")
                raise HTTPException(409, "Trial cleanup unconfirmed; resources retained")
            self.claims.release(trial.trial_id)
            trial.cleanup_complete = True
            if trial.state not in ("FAILED", "FAILED_RECORDING"):
                trial.state = "STOPPED"

    async def stop(self, trial_id: str, reason="operator_stop"):
        trial = self.trials.get(trial_id)
        if trial is None:
            raise HTTPException(404, "Unknown trial")
        if trial.state != "STOPPED":
            await self._cleanup(trial, reason=reason)
            if trial.state not in ("FAILED", "FAILED_RECORDING"):
                trial.state = "STOPPED"
        return TrialStopResponse(trial_id=trial_id, stopped=True,
            safety_state=self.coordinator.state, bag_session_id=trial.bag_session_id)

    async def close(self):
        for trial in list(self.trials.values()):
            if trial.state in ("LOADING", "RUNNING") or (trial.monitor and not trial.monitor.done()):
                await self.stop(trial.trial_id, "backend_shutdown")
