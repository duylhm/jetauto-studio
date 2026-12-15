# -*- coding: utf-8 -*-
"""Layer-2 Robot-Side Motion Safety Gate (Pure Python 3.6.9, ZERO torch imports).

Single exclusive publisher permitted on /jetauto_controller/cmd_vel.
"""

import json
import math
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

try:
    from robot_side.safety_constants import (
        AUTO_WAYPOINT_LEASE_SEC,
        CAMERA_MAX_AGE_SEC,
        FORCED_LINEAR_Y,
        GATE_LOOP_HZ,
        LATCHED_STATES,
        MAX_V,
        MAX_W,
        MIN_MAX_V,
        MIN_MAX_W,
        SAFETY_GATE_NODE_NAME,
        STATE_ARMED_AUTONOMOUS,
        STATE_ARMED_MANUAL,
        STATE_DISARMED,
        STATE_ESTOP_LATCHED,
        STATE_FAULT_LOCKED,
        TELEOP_LEASE_SEC,
        TOPIC_CMD_VEL,
        TOPIC_CMD_VEL_AUTO,
        TOPIC_CMD_VEL_TELEOP,
        TOPIC_SAFETY_CMD,
        TOPIC_SAFETY_STATE,
    )
except ImportError:
    from safety_constants import (  # type: ignore
        AUTO_WAYPOINT_LEASE_SEC,
        CAMERA_MAX_AGE_SEC,
        FORCED_LINEAR_Y,
        GATE_LOOP_HZ,
        LATCHED_STATES,
        MAX_V,
        MAX_W,
        MIN_MAX_V,
        MIN_MAX_W,
        SAFETY_GATE_NODE_NAME,
        STATE_ARMED_AUTONOMOUS,
        STATE_ARMED_MANUAL,
        STATE_DISARMED,
        STATE_ESTOP_LATCHED,
        STATE_FAULT_LOCKED,
        TELEOP_LEASE_SEC,
        TOPIC_CMD_VEL,
        TOPIC_CMD_VEL_AUTO,
        TOPIC_CMD_VEL_TELEOP,
        TOPIC_SAFETY_CMD,
        TOPIC_SAFETY_STATE,
    )


def _clamp(val, low, high):
    # type: (float, float, float) -> float
    if val < low:
        return low
    if val > high:
        return high
    return val


def _normalize_ros_node_name(name):
    # type: (str) -> str
    cleaned = str(name or "").strip()
    if not cleaned:
        return ""
    if not cleaned.startswith("/"):
        return "/" + cleaned
    return cleaned


class SafetyGateCore(object):
    """Deterministic state machine & monotonic command lease gate for /jetauto_controller/cmd_vel."""

    def __init__(
        self,
        clock_fn=time.monotonic,
        max_v=MAX_V,
        max_w=MAX_W,
        teleop_lease_sec=TELEOP_LEASE_SEC,
        auto_lease_sec=AUTO_WAYPOINT_LEASE_SEC,
        max_obs_age_sec=CAMERA_MAX_AGE_SEC,
        gate_node_name=SAFETY_GATE_NODE_NAME,
    ):
        # type: (Callable[[], float], float, float, float, float, float, str) -> None
        if max_v <= 0.0 or not math.isfinite(float(max_v)):
            raise ValueError("max_v must be positive and finite")
        if max_w <= 0.0 or not math.isfinite(float(max_w)):
            raise ValueError("max_w must be positive and finite")

        self._clock_fn = clock_fn
        self._max_v = min(float(max_v), MAX_V)
        self._max_w = min(float(max_w), MAX_W)
        self._teleop_lease_sec = float(teleop_lease_sec)
        self._auto_lease_sec = float(auto_lease_sec)
        self._max_obs_age_sec = float(max_obs_age_sec)
        self._gate_node_norm = _normalize_ros_node_name(gate_node_name)

        self._lock = threading.RLock()
        self.state = STATE_DISARMED  # Cold boot starts DISARMED, never auto-resumes
        self.lease_id = None  # type: Optional[str]
        self.session_epoch = 0
        self._last_teleop_seq = None  # type: Optional[int]
        self.active_trial_id = None  # type: Optional[str]
        self.generation_id = 0
        self.fault_reason = None  # type: Optional[str]
        self.estop_reason = None  # type: Optional[str]
        self.competing_publishers = []  # type: List[str]
        self.config_revision = 1

        self._cmd_v = 0.0
        self._cmd_w = 0.0
        self._lease_expiry_mono = 0.0

    def _zero_motion_unlocked(self, clear_leases):
        # type: (bool) -> None
        self._cmd_v = 0.0
        self._cmd_w = 0.0
        if clear_leases:
            self._lease_expiry_mono = 0.0
            self.lease_id = None
            self._last_teleop_seq = None
            self.active_trial_id = None

    def _find_competing_publishers(self, active_cmd_vel_publishers):
        # type: (Iterable[str]) -> List[str]
        competing = []  # type: List[str]
        for raw_pub in active_cmd_vel_publishers or []:
            text = str(raw_pub or "").strip()
            if not text:
                continue
            if _normalize_ros_node_name(text) != self._gate_node_norm:
                competing.append(text)
        return competing

    def arm_manual(self, session_epoch, lease_id, active_cmd_vel_publishers):
        # type: (int, str, List[str]) -> Tuple[bool, str]
        with self._lock:
            if self.state != STATE_DISARMED:
                return (
                    False,
                    "Cannot arm_manual while in state {}".format(self.state),
                )
            lease_clean = str(lease_id or "").strip()
            if not lease_clean:
                return (False, "Control lease_id is required to arm manual teleop")
            epoch_int = int(session_epoch)
            if epoch_int < 1:
                return (False, "session_epoch must be >= 1")

            competing = self._find_competing_publishers(active_cmd_vel_publishers)
            self.competing_publishers = list(competing)
            if competing:
                self._zero_motion_unlocked(clear_leases=True)
                return (
                    False,
                    "Competing /jetauto_controller/cmd_vel publisher(s): {}".format(
                        ", ".join(competing)
                    ),
                )

            now = float(self._clock_fn())
            self._zero_motion_unlocked(clear_leases=True)
            self.state = STATE_ARMED_MANUAL
            self.session_epoch = epoch_int
            self.lease_id = lease_clean
            self._last_teleop_seq = None
            self._lease_expiry_mono = now + self._teleop_lease_sec
            return (True, STATE_ARMED_MANUAL)

    def arm_autonomous(
        self,
        trial_id,
        generation_id,
        runner_ready,
        sensor_healthy,
        active_cmd_vel_publishers,
    ):
        # type: (str, int, bool, bool, List[str]) -> Tuple[bool, str]
        with self._lock:
            if self.state != STATE_DISARMED:
                return (
                    False,
                    "Cannot arm_autonomous while in state {}".format(self.state),
                )
            competing = self._find_competing_publishers(active_cmd_vel_publishers)
            self.competing_publishers = list(competing)
            if competing:
                self._zero_motion_unlocked(clear_leases=True)
                return (
                    False,
                    "Competing /jetauto_controller/cmd_vel publisher(s): {}".format(
                        ", ".join(competing)
                    ),
                )

            trial_clean = str(trial_id or "").strip()
            if not trial_clean:
                return (False, "trial_id is required for autonomous arming")
            gen_int = int(generation_id)
            if gen_int < 1:
                return (False, "generation_id must be >= 1")
            if not bool(runner_ready):
                return (
                    False,
                    "Runner has not achieved real readiness (>= 1 fresh inference)",
                )
            if not bool(sensor_healthy):
                return (False, "Sensor watchdog is not healthy")

            now = float(self._clock_fn())
            self._zero_motion_unlocked(clear_leases=True)
            self.state = STATE_ARMED_AUTONOMOUS
            self.active_trial_id = trial_clean
            self.generation_id = gen_int
            self._lease_expiry_mono = now + self._auto_lease_sec
            return (True, STATE_ARMED_AUTONOMOUS)

    def on_teleop_cmd(self, v, w, session_epoch, seq):
        # type: (float, float, int, int) -> None
        with self._lock:
            if self.state != STATE_ARMED_MANUAL:
                return
            now = float(self._clock_fn())
            if now > self._lease_expiry_mono:
                self._zero_motion_unlocked(clear_leases=True)
                self.state = STATE_DISARMED
                return

            if int(session_epoch) != self.session_epoch:
                return
            seq_int = int(seq)
            if self._last_teleop_seq is not None and seq_int <= self._last_teleop_seq:
                return

            self._last_teleop_seq = seq_int
            vf = float(v)
            wf = float(w)
            if not (math.isfinite(vf) and math.isfinite(wf)):
                self._cmd_v = 0.0
                self._cmd_w = 0.0
                return

            self._cmd_v = _clamp(vf, -self._max_v, self._max_v)
            self._cmd_w = _clamp(wf, -self._max_w, self._max_w)
            self._lease_expiry_mono = now + self._teleop_lease_sec

    def on_auto_cmd(self, v, w, trial_id, generation_id, obs_age_sec):
        # type: (float, float, str, int, float) -> None
        with self._lock:
            if self.state != STATE_ARMED_AUTONOMOUS:
                return
            now = float(self._clock_fn())
            if now > self._lease_expiry_mono:
                self.trigger_fault("Autonomous waypoint lease expired")
                return

            if str(trial_id) != self.active_trial_id:
                return
            if int(generation_id) != self.generation_id:
                return

            age_f = float(obs_age_sec)
            if (not math.isfinite(age_f)) or age_f < 0.0 or age_f > self._max_obs_age_sec:
                self.trigger_fault(
                    "Stale or invalid observation age ({:.3f}s > {:.3f}s)".format(
                        age_f, self._max_obs_age_sec
                    )
                )
                return

            vf = float(v)
            wf = float(w)
            if not (math.isfinite(vf) and math.isfinite(wf)):
                self.trigger_fault("Non-finite autonomous velocity command")
                return

            self._cmd_v = _clamp(vf, -self._max_v, self._max_v)
            self._cmd_w = _clamp(wf, -self._max_w, self._max_w)
            remaining_obs_sec = max(0.0, self._max_obs_age_sec - age_f)
            self._lease_expiry_mono = now + min(self._auto_lease_sec, remaining_obs_sec)

    def manual_override(self, session_epoch, lease_id):
        # type: (int, str) -> Tuple[bool, str]
        with self._lock:
            if self.state != STATE_ARMED_AUTONOMOUS:
                return (
                    False,
                    "manual_override requires ARMED_AUTONOMOUS (current: {})".format(
                        self.state
                    ),
                )
            lease_clean = str(lease_id or "").strip()
            if not lease_clean:
                return (False, "Control lease_id is required for manual_override")
            epoch_int = int(session_epoch)
            if epoch_int < 1:
                return (False, "session_epoch must be >= 1")

            now = float(self._clock_fn())
            # Revoke auto_lease & cancel active trial, zero velocity until fresh manual cmd
            self._zero_motion_unlocked(clear_leases=True)
            self.state = STATE_ARMED_MANUAL
            self.session_epoch = epoch_int
            self.lease_id = lease_clean
            self._last_teleop_seq = None
            self._lease_expiry_mono = now + self._teleop_lease_sec
            return (True, STATE_ARMED_MANUAL)

    def trigger_estop(self, reason):
        # type: (str) -> None
        with self._lock:
            reason_clean = str(reason or "estop").strip() or "estop"
            self._zero_motion_unlocked(clear_leases=True)
            self.state = STATE_ESTOP_LATCHED
            self.estop_reason = reason_clean
            self.fault_reason = reason_clean

    def trigger_fault(self, reason):
        # type: (str) -> None
        with self._lock:
            reason_clean = str(reason or "fault").strip() or "fault"
            self._zero_motion_unlocked(clear_leases=True)
            if self.state == STATE_ESTOP_LATCHED:
                if not self.fault_reason:
                    self.fault_reason = reason_clean
                return
            self.state = STATE_FAULT_LOCKED
            self.fault_reason = reason_clean

    def clear_latch(self, keys_idle, fault_resolved):
        # type: (bool, bool) -> Tuple[bool, str]
        with self._lock:
            if not bool(keys_idle):
                return (False, "Cannot clear latch while drive keys are held")
            if not bool(fault_resolved):
                return (False, "Cannot clear latch while fault condition persists")
            if self.state not in LATCHED_STATES:
                if self.state == STATE_DISARMED:
                    return (True, STATE_DISARMED)
                return (
                    False,
                    "Cannot clear_latch from armed state {}".format(self.state),
                )

            self._zero_motion_unlocked(clear_leases=True)
            self.fault_reason = None
            self.estop_reason = None
            self.state = STATE_DISARMED
            return (True, STATE_DISARMED)

    def soft_stop(self):
        # type: () -> None
        with self._lock:
            self._zero_motion_unlocked(clear_leases=True)
            if self.state not in LATCHED_STATES:
                self.state = STATE_DISARMED

    def on_reconnect(self):
        # type: () -> str
        """Drops ARMED_MANUAL / ARMED_AUTONOMOUS to DISARMED while preserving latches."""
        with self._lock:
            self._zero_motion_unlocked(clear_leases=True)
            if self.state not in LATCHED_STATES:
                self.state = STATE_DISARMED
            return self.state

    def update_limits(self, max_v, max_w, config_revision=None):
        # type: (float, float, Optional[int]) -> Tuple[bool, str]
        with self._lock:
            if self.state != STATE_DISARMED:
                return (
                    False,
                    "Velocity limits can only be edited while DISARMED (current: {})".format(
                        self.state
                    ),
                )
            vf = float(max_v)
            wf = float(max_w)
            if (not math.isfinite(vf)) or vf < MIN_MAX_V or vf > MAX_V:
                return (
                    False,
                    "max_v {:.3f} outside verified envelope [{:.2f}, {:.2f}]".format(
                        vf, MIN_MAX_V, MAX_V
                    ),
                )
            if (not math.isfinite(wf)) or wf < MIN_MAX_W or wf > MAX_W:
                return (
                    False,
                    "max_w {:.3f} outside verified envelope [{:.2f}, {:.2f}]".format(
                        wf, MIN_MAX_W, MAX_W
                    ),
                )
            self._max_v = vf
            self._max_w = wf
            if config_revision is not None:
                self.config_revision = int(config_revision)
            else:
                self.config_revision += 1
            return (True, "LIMITS_UPDATED")

    def tick(self):
        # type: () -> Tuple[float, float, float]
        with self._lock:
            now = float(self._clock_fn())
            if self.state == STATE_ARMED_MANUAL:
                if now > self._lease_expiry_mono:
                    self._zero_motion_unlocked(clear_leases=True)
                    self.state = STATE_DISARMED
                    return (0.0, FORCED_LINEAR_Y, 0.0)
                vx = _clamp(self._cmd_v, -self._max_v, self._max_v)
                wz = _clamp(self._cmd_w, -self._max_w, self._max_w)
                return (vx, FORCED_LINEAR_Y, wz)

            if self.state == STATE_ARMED_AUTONOMOUS:
                if now > self._lease_expiry_mono:
                    self.trigger_fault("Autonomous waypoint lease expired")
                    return (0.0, FORCED_LINEAR_Y, 0.0)
                vx = _clamp(self._cmd_v, -self._max_v, self._max_v)
                wz = _clamp(self._cmd_w, -self._max_w, self._max_w)
                return (vx, FORCED_LINEAR_Y, wz)

            self._cmd_v = 0.0
            self._cmd_w = 0.0
            return (0.0, FORCED_LINEAR_Y, 0.0)

    def snapshot(self):
        # type: () -> Dict[str, Any]
        with self._lock:
            return {
                "state": self.state,
                "lease_owner": self.lease_id,
                "session_epoch": self.session_epoch,
                "active_trial_id": self.active_trial_id,
                "generation_id": self.generation_id,
                "fault_reason": self.fault_reason,
                "competing_publishers": list(self.competing_publishers),
                "config_revision": self.config_revision,
            }


MAX_FUTURE_OBS_SKEW_SEC = 0.05


def compute_obs_age_from_payload(
    payload,
    now_sec,
    future_skew_tol_sec=MAX_FUTURE_OBS_SKEW_SEC,
):
    # type: (Dict[str, Any], float, float) -> float
    """Compute observation age (seconds) from a cmd_vel_auto payload without masking NaN or future stamps.

    Returns float('nan') or a negative age (< 0.0) when payload timestamp data is missing,
    non-finite, non-positive (<= 0.0), or in the future beyond future_skew_tol_sec (0.05s),
    so SafetyGateCore.on_auto_cmd latches FAULT_LOCKED immediately.
    """
    if not isinstance(payload, dict):
        return float("nan")

    age_val = None
    if payload.get("obs_age_sec") is not None:
        try:
            age_val = float(payload["obs_age_sec"])
        except (TypeError, ValueError, OverflowError):
            return float("nan")
        if not math.isfinite(age_val) or age_val < 0.0:
            return float("nan")

    if payload.get("obs_stamp") is None:
        return age_val if age_val is not None else -1.0

    try:
        obs_stamp = float(payload["obs_stamp"])
        now_f = float(now_sec)
        tol_f = float(future_skew_tol_sec)
    except (TypeError, ValueError, OverflowError):
        return float("nan")

    if (not math.isfinite(obs_stamp)) or (not math.isfinite(now_f)) or (not math.isfinite(tol_f)):
        return float("nan")
    if obs_stamp <= 0.0:
        return -1.0
    tol_f = max(0.0, tol_f)

    raw_age = now_f - obs_stamp
    if raw_age < 0.0:
        if obs_stamp <= (now_f + tol_f):
            raw_age = 0.0
        else:
            return raw_age
    if age_val is None:
        return raw_age
    if raw_age - age_val > max(0.25, tol_f):
        return float("nan")
    return max(age_val, raw_age)


def _query_ros_cmd_vel_publishers(rosgraph_mod, topic_name):
    # type: (Any, str) -> List[str]
    try:
        master = rosgraph_mod.Master(SAFETY_GATE_NODE_NAME)
        pubs, _, _ = master.getSystemState()
        for pub_topic, node_list in pubs:
            if pub_topic == topic_name:
                return [str(n) for n in node_list]
    except Exception as exc:
        # Fail closed on master query failure by returning a synthetic blocker marker
        return ["/__rosmaster_query_failed__:{}".format(exc)]
    return []


def run_ros_node():
    # type: () -> None
    """Run /JETAUTO_SAFETY_GATE on ROS1 Melodic (rospy imported lazily)."""
    import rosgraph  # type: ignore
    import rospy  # type: ignore
    from geometry_msgs.msg import Twist  # type: ignore
    from std_msgs.msg import String  # type: ignore

    rospy.init_node("JETAUTO_SAFETY_GATE", anonymous=False)
    gate = SafetyGateCore(clock_fn=time.monotonic)

    cmd_pub = rospy.Publisher(TOPIC_CMD_VEL, Twist, queue_size=1)
    state_pub = rospy.Publisher(TOPIC_SAFETY_STATE, String, queue_size=5, latch=True)

    def publish_state():
        # type: () -> None
        payload = gate.snapshot()
        payload["stamp_ms"] = int(time.time() * 1000.0)
        state_pub.publish(String(data=json.dumps(payload)))

    def publish_zero_twist():
        # type: () -> None
        msg = Twist()
        msg.linear.x = 0.0
        msg.linear.y = FORCED_LINEAR_Y
        msg.linear.z = 0.0
        msg.angular.x = 0.0
        msg.angular.y = 0.0
        msg.angular.z = 0.0
        cmd_pub.publish(msg)

    def on_teleop_msg(msg):
        # type: (Any) -> None
        try:
            data = json.loads(msg.data)
            gate.on_teleop_cmd(
                v=float(data.get("v", 0.0)),
                w=float(data.get("w", 0.0)),
                session_epoch=int(data.get("session_epoch", 0)),
                seq=int(data.get("seq", 0)),
            )
        except Exception:
            return

    def on_auto_msg(msg):
        # type: (Any) -> None
        try:
            data = json.loads(msg.data)
            obs_age = compute_obs_age_from_payload(data, rospy.get_time())
            prev_state = gate.state
            gate.on_auto_cmd(
                v=float(data.get("v", 0.0)),
                w=float(data.get("w", 0.0)),
                trial_id=str(data.get("trial_id", "")),
                generation_id=int(data.get("generation_id", 0)),
                obs_age_sec=obs_age,
            )
            if gate.state != prev_state:
                publish_state()
        except Exception as exc:
            gate.trigger_fault("Malformed cmd_vel_auto payload: {}".format(exc))
            publish_state()

    def on_safety_cmd_msg(msg):
        # type: (Any) -> None
        try:
            data = json.loads(msg.data)
            cmd = str(data.get("command") or data.get("cmd") or "").upper()
            if cmd == "ESTOP":
                gate.trigger_estop(str(data.get("reason", "remote_estop")))
                publish_zero_twist()
            elif cmd == "ARM_MANUAL":
                pubs = _query_ros_cmd_vel_publishers(rosgraph, TOPIC_CMD_VEL)
                gate.arm_manual(
                    session_epoch=int(data.get("session_epoch", 0)),
                    lease_id=str(data.get("lease_id") or data.get("control_lease_id") or ""),
                    active_cmd_vel_publishers=pubs,
                )
            elif cmd == "ARM_AUTONOMOUS":
                pubs = _query_ros_cmd_vel_publishers(rosgraph, TOPIC_CMD_VEL)
                gate.arm_autonomous(
                    trial_id=str(data.get("trial_id", "")),
                    generation_id=int(data.get("generation_id", 0)),
                    runner_ready=bool(data.get("runner_ready", False)),
                    sensor_healthy=bool(data.get("sensor_healthy", False)),
                    active_cmd_vel_publishers=pubs,
                )
            elif cmd in ("DISARM", "SOFT_STOP"):
                gate.soft_stop()
                publish_zero_twist()
            elif cmd == "RECONNECT":
                gate.on_reconnect()
                publish_zero_twist()
            elif cmd == "MANUAL_OVERRIDE":
                gate.manual_override(
                    session_epoch=int(data.get("session_epoch", 0)),
                    lease_id=str(data.get("lease_id") or data.get("control_lease_id") or ""),
                )
                publish_zero_twist()
            elif cmd == "FAULT":
                gate.trigger_fault(str(data.get("reason", "remote_fault")))
                publish_zero_twist()
            elif cmd == "CLEAR_LATCH":
                gate.clear_latch(
                    keys_idle=bool(data.get("keys_idle", False)),
                    fault_resolved=bool(data.get("fault_resolved", False)),
                )
            elif cmd == "UPDATE_CONFIG":
                rev_raw = data.get("config_revision")
                rev_val = int(rev_raw) if rev_raw is not None else None
                gate.update_limits(
                    max_v=float(data.get("max_v", MAX_V)),
                    max_w=float(data.get("max_w", MAX_W)),
                    config_revision=rev_val,
                )
        except Exception as exc:
            gate.trigger_fault("Malformed safety_cmd payload: {}".format(exc))
            publish_zero_twist()
        publish_state()

    rospy.Subscriber(TOPIC_CMD_VEL_TELEOP, String, on_teleop_msg, queue_size=10)
    rospy.Subscriber(TOPIC_CMD_VEL_AUTO, String, on_auto_msg, queue_size=10)
    rospy.Subscriber(TOPIC_SAFETY_CMD, String, on_safety_cmd_msg, queue_size=10)
    rospy.on_shutdown(publish_zero_twist)

    publish_zero_twist()
    publish_state()

    rate = rospy.Rate(GATE_LOOP_HZ)
    last_published_state = gate.state
    ticks_since_state_pub = 0
    while not rospy.is_shutdown():
        vx, vy, wz = gate.tick()
        twist = Twist()
        twist.linear.x = vx
        twist.linear.y = vy
        twist.linear.z = 0.0
        twist.angular.x = 0.0
        twist.angular.y = 0.0
        twist.angular.z = wz
        cmd_pub.publish(twist)

        ticks_since_state_pub += 1
        if gate.state != last_published_state or ticks_since_state_pub >= 10:
            last_published_state = gate.state
            ticks_since_state_pub = 0
            publish_state()
        rate.sleep()


if __name__ == "__main__":
    run_ros_node()
