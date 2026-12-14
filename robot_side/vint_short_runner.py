"""Short horizon runner with pre/post inference freshness and latched faults."""
import argparse
from collections import deque
import json
import math
import threading
import time

try:
    from .vint_core import FreshnessGuard, deployment_paths, load_vint, capture_goal, resolve_goal_path
    from .safety_constants import (MAX_V, DEFAULT_FRAME_RATE_HZ, CAMERA_MIN_HZ,
                                  TOPIC_CAMERA_RGB, TOPIC_RUNNER_STATUS, TOPIC_WAYPOINT, TOPIC_SAFETY_CMD)
except ImportError:
    from vint_core import FreshnessGuard, deployment_paths, load_vint, capture_goal, resolve_goal_path
    from safety_constants import (MAX_V, DEFAULT_FRAME_RATE_HZ, CAMERA_MIN_HZ,
                                  TOPIC_CAMERA_RGB, TOPIC_RUNNER_STATUS, TOPIC_WAYPOINT, TOPIC_SAFETY_CMD)


class RunnerReadinessTracker:
    def __init__(self, context_size):
        if context_size < 0:
            raise ValueError("Negative context size")
        self.context_size = context_size
        self.context_count = 0
        self.successful_fresh_inferences = 0
        self.state = "LOADING"

    @property
    def is_ready(self):
        return self.state == "READY"

    def _update(self):
        self.state = ("READY" if self.context_count > self.context_size and
                      self.successful_fresh_inferences >= 1 else "CONTEXT_FILLING")

    def on_context_len(self, count):
        self.context_count = count
        self._update()

    def on_fresh_inference_completed(self):
        self.successful_fresh_inferences += 1
        self._update()


class ShortHorizonRunner:
    def __init__(self, infer, goal, context_size, trial_id, generation_id,
                 publish_waypoint, publish_status, clock_fn=time.monotonic,
                 max_v=MAX_V, frame_rate=DEFAULT_FRAME_RATE_HZ,
                 close_threshold=2.5, confirm_frames=2):
        if not 0 < max_v <= MAX_V or not 1 <= frame_rate <= 10:
            raise ValueError("Invalid velocity or frame rate")
        self.close_threshold = float(close_threshold)
        self.confirm_frames = int(confirm_frames)
        if not 0.5 <= self.close_threshold <= 10.0 or self.confirm_frames < 1:
            raise ValueError("Invalid goal confirmation configuration")
        self.close_hits = 0
        self.reached_goal = False
        self.infer, self.goal = infer, goal
        self.trial_id, self.generation_id = trial_id, generation_id
        self.publish_waypoint, self.publish_status = publish_waypoint, publish_status
        self.clock = clock_fn
        self.spacing = max_v / frame_rate
        self.guard = FreshnessGuard()
        self.tracker = RunnerReadinessTracker(context_size)
        self.context = deque(maxlen=context_size + 1)
        self.arrivals = deque(maxlen=128)
        self.lock = threading.RLock()
        self.fault = ""
        self.last_used_stamp = None
        self.started = self.clock()
        self.status("LOADING")

    def status(self, state, reason=""):
        self.publish_status(dict(state=state, trial_id=self.trial_id,
                                 generation_id=self.generation_id, reason=reason,
                                 close_hits=self.close_hits, confirm_frames=self.confirm_frames))

    def fail(self, reason):
        if not self.fault:
            self.fault = reason
            self.status("FAULT", reason)

    def on_observation(self, image, header_stamp_sec, arrival_mono=None, header_age_sec=0.0):
        with self.lock:
            arrival = self.clock() if arrival_mono is None else arrival_mono
            if not math.isfinite(header_age_sec) or not 0 <= header_age_sec <= 1.0:
                self.fail("invalid camera header age")
                return
            if not self.guard.record_observation(header_stamp_sec, arrival):
                self.fail(self.guard.fault_reason)
                return
            # Retain capture age present at receipt; never reset age on ROS delivery.
            self.context.append((image, header_stamp_sec, arrival, header_age_sec))
            self.arrivals.append((arrival, header_stamp_sec))
            self.tracker.on_context_len(len(self.context))

    def camera_rate_proven(self, now):
        # Five distinct frames, with both receipt and capture cadence >= 5 Hz.
        # Including the gap to now prevents old evidence surviving inference stalls.
        recent = [item for item in self.arrivals if now - 1.0 < item[0] <= now]
        if len(recent) < 5:
            return False
        first, last = recent[-5], recent[-1]
        max_span = 4.0 / CAMERA_MIN_HZ
        return (0 < last[0] - first[0] <= max_span + 1e-9 and
                0 < last[1] - first[1] <= max_span + 1e-9)

    def step(self):
        with self.lock:
            if self.fault or self.reached_goal:
                return None
            now = self.clock()
            if not self.context:
                if now - self.started > 1.0:
                    self.fail("camera has no observations")
                return None
            image, stamp, arrival, header_age = self.context[-1]
            capture_mono = arrival - header_age
            ok, reason = self.guard.validate_post_inference(stamp, capture_mono, now)
            if not ok:
                self.fail(reason)
                return None
            if not self.camera_rate_proven(now):
                if now - self.started >= 1.0:
                    self.fail("camera rate below 5.0 Hz")
                return None
            if len(self.context) <= self.tracker.context_size or stamp == self.last_used_stamp:
                return None
            context = [item[0] for item in self.context]
            self.last_used_stamp = stamp
        try:
            prediction = self.infer(context, self.goal)
        except Exception as exc:
            with self.lock:
                self.fail("inference failed: {}".format(exc))
            return None
        with self.lock:
            now = self.clock()
            ok, reason = self.guard.validate_post_inference(stamp, capture_mono, now)
            if self.reached_goal:
                return None
            if self.fault or not ok:
                self.fail(reason)
                return None
            if not self.camera_rate_proven(now):
                self.fail("camera rate below 5.0 Hz after inference")
                return None
            distance = None
            waypoint = prediction
            if isinstance(prediction, dict):
                waypoint = prediction.get("waypoint")
                distance = prediction.get("distance")
            elif (isinstance(prediction, tuple) and len(prediction) == 2 and
                  isinstance(prediction[0], (list, tuple))):
                waypoint, distance = prediction
            if distance is not None:
                try:
                    distance = float(distance)
                    if not math.isfinite(distance):
                        raise ValueError("non-finite distance")
                except (TypeError, ValueError, OverflowError):
                    self.fail("Invalid distance prediction")
                    return None
            try:
                values = [float(v) for v in waypoint]
                if len(values) not in (2, 4) or not all(math.isfinite(v) for v in values):
                    raise ValueError("Invalid waypoint prediction")
            except (TypeError, ValueError, OverflowError) as exc:
                self.fail(str(exc))
                return None
            self.tracker.on_fresh_inference_completed()
            if distance is not None:
                self.close_hits = self.close_hits + 1 if distance <= self.close_threshold else 0
            if self.close_hits >= self.confirm_frames:
                self.reached_goal = True
                self.status("REACHED_GOAL", "goal reached")
                return None
            pkt = dict(dx=values[0] * self.spacing, dy=values[1] * self.spacing,
                       hx=values[2] if len(values) == 4 else 1.0,
                       hy=values[3] if len(values) == 4 else 0.0,
                       trial_id=self.trial_id, generation_id=self.generation_id,
                       obs_stamp=stamp, obs_arrival_mono=arrival, obs_age_at_arrival_sec=header_age,
                       expiry_mono=capture_mono + 1.0)
            self.status(self.tracker.state)
            self.publish_waypoint(pkt)
            return pkt


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="vint")
    parser.add_argument("--goal")
    parser.add_argument("--capture-goal")
    parser.add_argument("--waypoint", type=int, choices=range(5), default=2)
    parser.add_argument("--close-threshold", type=float, default=2.5)
    parser.add_argument("--confirm-frames", type=int, choices=range(1, 6), default=2)
    parser.add_argument("--trial-id", default="")
    parser.add_argument("--generation-id", type=int, default=0)
    args = parser.parse_args(argv)
    if not args.goal and not args.capture_goal:
        parser.error("--goal or --capture-goal is required")
    if not 0.5 <= args.close_threshold <= 10.0:
        parser.error("--close-threshold must be between 0.5 and 10.0")
    return args


def main():
    args = parse_args()
    import rospy
    from sensor_msgs.msg import Image
    from std_msgs.msg import String
    from cv_bridge import CvBridge
    from PIL import Image as PILImage
    import yaml
    rospy.init_node("JETAUTO_VINT_SHORT_RUNNER", anonymous=False)
    status_pub = rospy.Publisher(TOPIC_RUNNER_STATUS, String, queue_size=5, latch=True)
    waypoint_pub = rospy.Publisher(TOPIC_WAYPOINT, String, queue_size=1)
    safety_pub = rospy.Publisher(TOPIC_SAFETY_CMD, String, queue_size=1)

    def status(payload):
        status_pub.publish(String(data=json.dumps(payload)))
        if payload["state"] == "FAULT":
            safety_pub.publish(String(data=json.dumps(dict(command="FAULT", reason=payload["reason"]))))
        elif payload["state"] == "REACHED_GOAL":
            safety_pub.publish(String(data=json.dumps(dict(command="DISARM", reason="reached_goal"))))

    status(dict(state="LOADING", trial_id=args.trial_id, generation_id=args.generation_id))
    bridge = CvBridge()
    try:
        if args.capture_goal:
            msg = rospy.wait_for_message(TOPIC_CAMERA_RGB, Image, timeout=5.0)
            capture_goal(PILImage.fromarray(bridge.imgmsg_to_cv2(msg, "rgb8")), args.capture_goal)
            return
        with open(deployment_paths()["robot"]) as stream:
            robot = yaml.safe_load(stream)
        config, infer = load_vint(args.model, waypoint=args.waypoint)
        goal = PILImage.open(resolve_goal_path(args.goal)).convert("RGB")
        runner = ShortHorizonRunner(infer, goal, config["context_size"], args.trial_id,
                                   args.generation_id,
                                   lambda pkt: waypoint_pub.publish(String(data=json.dumps(pkt))), status,
                                   max_v=float(robot.get("max_v", MAX_V)),
                                   frame_rate=float(robot.get("frame_rate", DEFAULT_FRAME_RATE_HZ)),
                                   close_threshold=args.close_threshold, confirm_frames=args.confirm_frames)
        status(dict(state="CONTEXT_FILLING", trial_id=args.trial_id, generation_id=args.generation_id))

        def observe(msg):
            arrival = time.monotonic()
            try:
                stamp = msg.header.stamp.to_sec()
                age = rospy.get_time() - stamp
                if not math.isfinite(age) or not 0 <= age <= 1.0:
                    with runner.lock:
                        runner.fail("invalid camera header age")
                    return
                runner.on_observation(PILImage.fromarray(bridge.imgmsg_to_cv2(msg, "rgb8")), stamp, arrival,
                                      header_age_sec=age)
            except Exception as exc:
                with runner.lock:
                    runner.fail("camera conversion failed: {}".format(exc))

        rospy.Subscriber(TOPIC_CAMERA_RGB, Image, observe, queue_size=1)
        rate = rospy.Rate(float(robot.get("frame_rate", DEFAULT_FRAME_RATE_HZ)))
        while not rospy.is_shutdown() and not runner.fault:
            if not runner.reached_goal:
                runner.step()
            rate.sleep()
    except Exception as exc:
        status(dict(state="FAULT", trial_id=args.trial_id, generation_id=args.generation_id, reason=str(exc)))
        raise


if __name__ == "__main__":
    main()
