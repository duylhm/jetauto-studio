"""PD waypoint follower. Only the motion safety gate can publish actuator Twist."""
import json
import math
import threading
import time

try:
    from .safety_constants import MAX_V, MAX_W, TOPIC_CMD_VEL_AUTO, TOPIC_WAYPOINT, TOPIC_SAFETY_STATE, TOPIC_SAFETY_CMD
    from .vint_core import deployment_paths
except ImportError:
    from safety_constants import MAX_V, MAX_W, TOPIC_CMD_VEL_AUTO, TOPIC_WAYPOINT, TOPIC_SAFETY_STATE, TOPIC_SAFETY_CMD
    from vint_core import deployment_paths


class StampedWaypointPacket:
    def __init__(self, dx, dy, hx, hy, generation_id, expiry_mono,
                 trial_id="", obs_stamp=0.0, obs_arrival_mono=None, obs_age_at_arrival_sec=0.0):
        self.value = dict(dx=dx, dy=dy, hx=hx, hy=hy, generation_id=generation_id,
                          expiry_mono=expiry_mono, trial_id=trial_id, obs_stamp=obs_stamp,
                          obs_arrival_mono=obs_arrival_mono, obs_age_at_arrival_sec=obs_age_at_arrival_sec)

    def to_dict(self):
        return dict(self.value)


class SafePDControllerCore:
    def __init__(self):
        self.previous_heading = None
        self.previous_generation = None

    def compute_cmd(self, packet, expected_gen_id, now_mono, max_v, max_w, dt):
        try:
            dx, dy, hx, hy, expiry = [float(packet[k]) for k in
                                     ("dx", "dy", "hx", "hy", "expiry_mono")]
            gen = packet["generation_id"]
            if (isinstance(gen, bool) or not isinstance(gen, int) or gen != expected_gen_id or
                    not all(math.isfinite(v) for v in (dx, dy, hx, hy, expiry, now_mono, max_v, max_w, dt)) or
                    now_mono > expiry or dt <= 0 or max_v <= 0 or max_w <= 0):
                self.previous_heading = None
                return None
        except (KeyError, TypeError, ValueError, OverflowError):
            self.previous_heading = None
            return None
        heading = math.atan2(dy, dx) if math.hypot(dx, dy) > 1e-6 else math.atan2(hy, hx)
        derivative = 0.0
        if self.previous_heading is not None and self.previous_generation == gen:
            delta = heading - self.previous_heading
            derivative = math.atan2(math.sin(delta), math.cos(delta)) / dt
        self.previous_heading, self.previous_generation = heading, gen
        v = max(0.0, min(dx / dt, max_v, MAX_V)) if abs(heading) < math.pi / 2 else 0.0
        limit = min(max_w, MAX_W)
        w = max(-limit, min(limit, heading / dt + .05 * derivative))
        return v, w


def command_payload(packet, command, now_mono):
    """Gate's JSON String contract, with age derived from original monotonic arrival."""
    age = now_mono - float(packet["obs_arrival_mono"]) + float(packet.get("obs_age_at_arrival_sec", 0.0))
    if (not math.isfinite(age) or age < 0 or not packet["trial_id"] or
            not math.isfinite(float(packet["obs_stamp"])) or float(packet["obs_stamp"]) <= 0):
        raise ValueError("Invalid observation identity or age")
    valid = math.isfinite(age) and 0 <= age <= 1.0 and now_mono <= packet["expiry_mono"]
    return dict(v=float(command[0]) if valid else 0.0,
                w=float(command[1]) if valid else 0.0,
                trial_id=packet["trial_id"], generation_id=packet["generation_id"],
                obs_stamp=packet["obs_stamp"], obs_age_sec=age)


def run_ros_node():
    import rospy
    import yaml
    from std_msgs.msg import String
    rospy.init_node("JETAUTO_PD_CONTROLLER", anonymous=False)
    pub = rospy.Publisher(TOPIC_CMD_VEL_AUTO, String, queue_size=1)
    safety_pub = rospy.Publisher(TOPIC_SAFETY_CMD, String, queue_size=1)
    lock = threading.Lock()
    state = {"state": "DISARMED", "generation_id": 0, "active_trial_id": ""}
    latest = [None]
    core = SafePDControllerCore()

    def on_state(msg):
        with lock:
            try:
                state.update(json.loads(msg.data))
            except (ValueError, TypeError):
                state["state"] = "DISARMED"
            if state["state"] != "ARMED_AUTONOMOUS":
                latest[0] = None
                core.previous_heading = None

    def on_waypoint(msg):
        with lock:
            try:
                latest[0] = json.loads(msg.data)
            except (ValueError, TypeError):
                latest[0] = None

    def zero():
        pub.publish(String(data=json.dumps(dict(v=0.0, w=0.0,
                    trial_id=state["active_trial_id"], generation_id=state["generation_id"],
                    obs_stamp=rospy.get_time(), obs_age_sec=0.0))))

    rospy.Subscriber(TOPIC_SAFETY_STATE, String, on_state, queue_size=1)
    rospy.Subscriber(TOPIC_WAYPOINT, String, on_waypoint, queue_size=1)
    rospy.on_shutdown(zero)
    try:
        with open(deployment_paths()["robot"]) as stream:
            config = yaml.safe_load(stream)
        max_v, max_w = float(config.get("max_v", MAX_V)), float(config.get("max_w", MAX_W))
        frame_rate = float(config.get("frame_rate", 4.0))
        if not 0 < max_v <= MAX_V or not 0 < max_w <= MAX_W or not 1 <= frame_rate <= 10:
            raise ValueError("Invalid controller limits")
        rate = rospy.Rate(20)
        while not rospy.is_shutdown():
            with lock:
                pkt = latest[0]
                now = time.monotonic()
                if (state["state"] == "ARMED_AUTONOMOUS" and pkt is not None and
                        pkt.get("trial_id") == state["active_trial_id"] and
                        pkt.get("generation_id") == state["generation_id"]):
                    cmd = core.compute_cmd(pkt, state["generation_id"], now, max_v, max_w, 1.0 / frame_rate)
                    if cmd is not None:
                        pub.publish(String(data=json.dumps(command_payload(pkt, cmd, now))))
                    else:
                        safety_pub.publish(String(data=json.dumps(dict(command="FAULT", reason="Invalid or expired waypoint"))))
                        latest[0] = None
            rate.sleep()
    finally:
        zero()


if __name__ == "__main__":
    run_ros_node()
