"""Safety behavior tests: stale inference must never reach the actuator gate."""
import json
import math
import sys
import types

import pytest

from robot_side.vint_core import FreshnessGuard, deployment_paths, load_model_config
from robot_side.vint_short_runner import RunnerReadinessTracker, ShortHorizonRunner
from robot_side.pd_controller_safe import SafePDControllerCore, StampedWaypointPacket, command_payload
from robot_side.motion_safety_gate import SafetyGateCore, compute_obs_age_from_payload


def packet(**overrides):
    value = dict(dx=0.05, dy=0.0, hx=1.0, hy=0.0, generation_id=1,
                 expiry_mono=101.0, trial_id="trial", obs_stamp=10.0,
                 obs_arrival_mono=100.0)
    value.update(overrides)
    return value


def prime_camera(runner, stamp=10.0, arrival=50.0):
    for offset in (-.4, -.3, -.2, -.1, 0):
        runner.on_observation("image", stamp + offset, arrival + offset)


@pytest.mark.parametrize("as_tuple", [False, True])
def test_goal_confirmation_resets_then_latches_without_more_waypoints(as_tuple):
    now, outputs, statuses, calls = [50.0], [], [], []
    distances = iter([1.5, 3.0, 1.5, 1.5])
    def infer(context, goal):
        calls.append(context)
        distance = next(distances)
        return ([1, 0], distance) if as_tuple else dict(waypoint=[1, 0], distance=distance)
    runner = ShortHorizonRunner(infer, None, 0, "trial", 1, outputs.append,
                                statuses.append, clock_fn=lambda: now[0],
                                close_threshold=1.5, confirm_frames=2)
    prime_camera(runner)
    for i, hits in enumerate([1, 0, 1, 2]):
        now[0] = 50.0 + i * .1
        if i:
            runner.on_observation("next", 10.0 + i * .1)
        result = runner.step()
        assert runner.close_hits == hits
        assert statuses[-1]["close_hits"] == hits
        assert statuses[-1]["confirm_frames"] == 2
        assert (result is None) == (i == 3)
    assert runner.reached_goal and not runner.fault
    assert statuses[-1]["state"] == "REACHED_GOAL"
    assert statuses[-1]["reason"] == "goal reached"
    assert len(outputs) == 3
    now[0] += 10
    assert runner.step() is None
    assert len(calls) == 4 and len(outputs) == 3


@pytest.mark.parametrize("distance", [math.nan, math.inf, -math.inf, "bad"])
def test_invalid_distance_faults_without_waypoint(distance):
    outputs, statuses = [], []
    runner = ShortHorizonRunner(lambda c, g: dict(waypoint=[1, 0], distance=distance),
                                None, 0, "trial", 1, outputs.append, statuses.append,
                                clock_fn=lambda: 50.0)
    prime_camera(runner)
    assert runner.step() is None
    assert runner.fault == "Invalid distance prediction"
    assert not outputs


@pytest.mark.parametrize("threshold,frames", [(math.nan, 2), (.49, 2), (10.1, 2), (2.5, 0)])
def test_invalid_goal_confirmation_configuration_is_rejected(threshold, frames):
    with pytest.raises(ValueError):
        ShortHorizonRunner(lambda c, g: [1, 0], None, 0, "trial", 1,
                           lambda p: None, lambda p: None,
                           close_threshold=threshold, confirm_frames=frames)


def test_stale_inference_cannot_confirm_goal():
    now, outputs, statuses = [50.0], [], []
    def infer(context, goal):
        now[0] += 1.1
        return dict(waypoint=[1, 0], distance=0)
    runner = ShortHorizonRunner(infer, None, 0, "trial", 1, outputs.append,
                                statuses.append, clock_fn=lambda: now[0], confirm_frames=1)
    prime_camera(runner)
    assert runner.step() is None
    assert runner.fault and not runner.reached_goal and runner.close_hits == 0
    assert not outputs


def test_load_vint_returns_selected_waypoint_and_distance(monkeypatch):
    from robot_side import vint_core as module
    class Tensor:
        def __init__(self, value):
            self.value = value
        def __getitem__(self, index):
            return Tensor(self.value[index])
        def __float__(self):
            return float(self.value)
        def detach(self):
            return self
        def cpu(self):
            return self
        def numpy(self):
            return self
        def reshape(self, *args):
            return self
        def tolist(self):
            return self.value
        def to(self, device):
            return self
    class Model:
        def eval(self):
            pass
        def __call__(self, obs, target):
            return Tensor([[1.25]]), Tensor([[[9, 9], [2, 3]]])
    class NoGrad:
        def __enter__(self):
            pass
        def __exit__(self, *args):
            pass
    torch = types.ModuleType("torch")
    torch.device, torch.no_grad = lambda name: name, NoGrad
    torch.cuda = types.SimpleNamespace(is_available=lambda: False)
    utils = types.ModuleType("utils")
    utils.load_model = lambda *args: Model()
    utils.transform_images = lambda *args, **kwargs: Tensor([])
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "utils", utils)
    monkeypatch.setattr(module, "load_model_config", lambda name: (dict(image_size=96), "model.pth"))
    monkeypatch.setattr(module, "deployment_paths", lambda: dict(src="unused"))
    monkeypatch.setattr(sys, "path", list(sys.path))
    config, infer = module.load_vint("vint", waypoint=1)
    assert infer(["image"], "goal") == dict(waypoint=[2, 3], distance=1.25)


def test_main_disarms_on_goal_and_remains_idle_until_shutdown(tmp_path, monkeypatch):
    from robot_side import vint_short_runner as module
    pil = types.ModuleType("PIL")
    pil.Image = types.SimpleNamespace(open=lambda path: types.SimpleNamespace(convert=lambda mode: "goal"),
                                      fromarray=lambda value: "image")
    monkeypatch.setitem(sys.modules, "PIL", pil)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/robot.yaml").write_text("max_v: 0.22\nframe_rate: 4\n")
    goal = tmp_path / "goal.png"
    monkeypatch.setenv("VINT_DEPLOY_DIR", str(tmp_path))
    monkeypatch.setattr(module, "resolve_goal_path", lambda path: str(goal))
    monkeypatch.setattr(sys, "argv", ["runner", "--goal", "goal.png",
                                     "--close-threshold", "1.5", "--confirm-frames", "3"])
    now, calls, messages, callback, cycles = [50.0], [], [], [], [0]
    distances = iter([2.0, 1.0, 1.0, 1.0])
    def infer(context, goal):
        calls.append(context)
        return dict(waypoint=[1, 0], distance=next(distances))
    monkeypatch.setattr(module, "load_vint", lambda *a, **kw: (dict(context_size=0), infer))
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    runner_class = module.ShortHorizonRunner
    def runner_with_clock(*args, **kwargs):
        kwargs["clock_fn"] = lambda: now[0]
        return runner_class(*args, **kwargs)
    monkeypatch.setattr(module, "ShortHorizonRunner", runner_with_clock)
    class String:
        def __init__(self, data):
            self.data = data
    class Publisher:
        def __init__(self, topic, *args, **kwargs):
            self.topic = topic
        def publish(self, msg):
            messages.append((self.topic, json.loads(msg.data)))
    def observe(stamp):
        callback[0](types.SimpleNamespace(header=types.SimpleNamespace(
            stamp=types.SimpleNamespace(to_sec=lambda: stamp))))
    def subscribe(topic, cls, cb, **kwargs):
        callback.append(cb)
        for i in range(5):
            now[0] = 49.6 + i * .1
            observe(9.6 + i * .1)
    class Rate:
        def __init__(self, hz):
            pass
        def sleep(self):
            cycles[0] += 1
            if cycles[0] <= 3:
                now[0] += .1
                observe(10.0 + cycles[0] * .1)
    ros = types.ModuleType("rospy")
    ros.init_node = lambda *a, **kw: None
    ros.Publisher, ros.Subscriber, ros.Rate = Publisher, subscribe, Rate
    ros.is_shutdown = lambda: cycles[0] >= 6
    ros.get_time = lambda: now[0] - 40.0 + .001
    sensor = types.ModuleType("sensor_msgs.msg")
    sensor.Image = object
    msgs = types.ModuleType("std_msgs.msg")
    msgs.String = String
    bridge = types.ModuleType("cv_bridge")
    bridge.CvBridge = lambda: types.SimpleNamespace(imgmsg_to_cv2=lambda *a: None)
    for name, value in [("rospy", ros), ("sensor_msgs.msg", sensor),
                        ("std_msgs.msg", msgs), ("cv_bridge", bridge)]:
        monkeypatch.setitem(sys.modules, name, value)
    module.main()
    assert cycles[0] == 6 and len(calls) == 4
    assert len([p for topic, p in messages if topic == module.TOPIC_WAYPOINT]) == 3
    assert [p for topic, p in messages if topic == module.TOPIC_SAFETY_CMD] == [
        dict(command="DISARM", reason="reached_goal")]
    reached = [p for topic, p in messages if p.get("state") == "REACHED_GOAL"]
    assert len(reached) == 1 and reached[0]["close_hits"] == reached[0]["confirm_frames"] == 3


def test_drops_waypoint_when_post_inference_age_exceeds_1s_or_stamp_stagnant():
    fg = FreshnessGuard(max_age_sec=1.0)
    assert fg.record_observation(10.0, 50.0)
    assert not fg.record_observation(10.0, 50.1)
    ok, reason = fg.validate_post_inference(10.0, 50.0, 51.2)
    assert not ok and "stale" in reason
    assert not fg.validate_post_inference(10.0, 50.0, 50.2)[0]


@pytest.mark.parametrize("stamp,arrival,now", [(math.nan, 1, 1), (0, 1, 1),
                                               (10, math.inf, 1), (10, 2, 1)])
def test_freshness_fails_closed_on_invalid_times(stamp, arrival, now):
    fg = FreshnessGuard()
    fg.record_observation(stamp, arrival)
    assert not fg.validate_post_inference(stamp, arrival, now)[0]


def test_readiness_requires_full_context_and_fresh_inference():
    tracker = RunnerReadinessTracker(context_size=5)
    assert tracker.state == "LOADING"
    tracker.on_context_len(5)
    tracker.on_fresh_inference_completed()
    assert not tracker.is_ready
    tracker.on_context_len(6)
    assert tracker.is_ready


def test_context_alone_is_not_ready():
    tracker = RunnerReadinessTracker(5)
    tracker.on_context_len(6)
    assert tracker.state == "CONTEXT_FILLING"
    tracker.on_fresh_inference_completed()
    assert tracker.is_ready


@pytest.mark.parametrize("updates", [dict(generation_id=2), dict(expiry_mono=100.4),
                                    dict(dx=math.nan), dict(hy=math.inf),
                                    dict(generation_id=1.5)])
def test_pd_controller_rejects_invalid_packets(updates):
    assert SafePDControllerCore().compute_cmd(packet(**updates), 1, 100.5, .22, .55, .25) is None


def test_pd_controller_forward_turn_and_clamps():
    ctrl = SafePDControllerCore()
    assert ctrl.compute_cmd(packet(), 1, 100.5, .22, .55, .25) == (.2, 0.0)
    v, w = ctrl.compute_cmd(packet(dx=10, dy=10), 1, 100.5, 5, 5, .25)
    assert 0 <= v <= .22 and 0 < w <= .55
    assert ctrl.compute_cmd(packet(), 1, 100.5, .22, .55, 0) is None
    assert ctrl.compute_cmd(packet(dx=-1), 1, 100.5, .22, .55, .25)[0] == 0


def test_command_json_is_accepted_by_real_gate_with_original_observation_age():
    pkt = StampedWaypointPacket(**packet()).to_dict()
    payload = json.loads(json.dumps(command_payload(pkt, (.1, .2), 100.5)))
    assert payload["trial_id"] == "trial" and payload["generation_id"] == 1
    assert payload["obs_stamp"] == 10.0
    assert compute_obs_age_from_payload(payload, 10.5) == .5
    gate = SafetyGateCore(clock_fn=lambda: 100.5)
    assert gate.arm_autonomous("trial", 1, True, True, ["/JETAUTO_SAFETY_GATE"])[0]
    gate.on_auto_cmd(payload["v"], payload["w"], payload["trial_id"],
                     payload["generation_id"], compute_obs_age_from_payload(payload, 10.5))
    assert gate.tick() == (.1, 0.0, .2)
    assert command_payload(pkt, (.1, .2), 101.1)["v"] == 0


def test_deployment_paths_and_nomad_rejection(tmp_path, monkeypatch):
    monkeypatch.setenv("VINT_DEPLOY_DIR", str(tmp_path))
    paths = deployment_paths()
    assert paths["src"] == str(tmp_path / "src")
    assert paths["robot"] == str(tmp_path / "config" / "robot.yaml")
    assert paths["models"] == str(tmp_path / "config" / "models.yaml")
    assert paths["topomaps"] == str(tmp_path / "topomaps" / "images")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "models.yaml").write_text("bad: {config_path: config/bad.yaml, ckpt_path: bad.pth}\n")
    (tmp_path / "config" / "bad.yaml").write_text("model_type: nomad\n")
    with pytest.raises(ValueError, match="nomad"):
        load_model_config("bad")


def test_runner_post_inference_drop_latches_fault_and_does_not_publish():
    now = [50.0]
    outputs, statuses = [], []
    def infer(context, goal):
        now[0] = 51.2
        return [1, 0, 1, 0]
    runner = ShortHorizonRunner(infer, None, 0, "trial", 1,
                                outputs.append, statuses.append, clock_fn=lambda: now[0])
    prime_camera(runner)
    assert runner.step() is None
    assert outputs == [] and statuses[-1]["state"] == "FAULT"
    now[0] = 51.3
    runner.on_observation("new", 11.0, 51.3)
    assert runner.step() is None  # recovery never auto-resumes


def test_runner_scales_waypoint_and_preserves_observation_deadline():
    outputs, statuses = [], []
    runner = ShortHorizonRunner(lambda c, g: [1, 2, 1, 0], None, 1,
                                "trial", 1, outputs.append, statuses.append,
                                clock_fn=lambda: 50.2)
    runner.on_observation("a", 10, 50)
    assert runner.step() is None
    for stamp, arrival in ((10.025, 50.025), (10.05, 50.05), (10.075, 50.075), (10.1, 50.1)):
        runner.on_observation("b", stamp, arrival)
    pkt = runner.step()
    assert pkt["dx"] == .055 and pkt["dy"] == .11
    assert pkt["expiry_mono"] == 51.1 and pkt["obs_stamp"] == 10.1
    assert statuses[-1]["state"] == "READY"
    assert runner.step() is None  # same frame cannot renew leases


def test_runner_detects_camera_freeze_during_inference():
    outputs, statuses = [], []
    holder = []
    def infer(context, goal):
        holder[0].on_observation("frozen", 10, 50.1)
        return [1, 0]
    runner = ShortHorizonRunner(infer, None, 0, "trial", 1,
                                outputs.append, statuses.append, clock_fn=lambda: 50.2)
    holder.append(runner)
    prime_camera(runner)
    assert runner.step() is None
    assert not outputs and statuses[-1]["state"] == "FAULT"


def test_capture_goal_path_is_root_relative_and_no_overwrite(tmp_path, monkeypatch):
    from robot_side.vint_core import capture_goal
    monkeypatch.setenv("VINT_DEPLOY_DIR", str(tmp_path))
    class Image:
        def save(self, stream, format):
            stream.write(b"png")
    path = capture_goal(Image(), "goal.png")
    assert path == str(tmp_path / "goal.png")
    with pytest.raises(FileExistsError):
        capture_goal(Image(), "goal.png")


def test_runner_rechecks_camera_rate_after_inference():
    now = [50.0]
    outputs, statuses = [], []
    def infer(context, goal):
        now[0] = 51.05
        return [1, 0]
    runner = ShortHorizonRunner(infer, None, 0, "trial", 1,
                                outputs.append, statuses.append, clock_fn=lambda: now[0])
    prime_camera(runner, arrival=50.1)
    now[0] = 50.2
    assert runner.step() is None
    assert not outputs and "rate" in statuses[-1]["reason"]


def test_context_zero_single_observation_at_point_nine_cannot_publish_or_ready():
    now = [0.0]
    outputs, statuses, calls = [], [], []
    def infer(context, goal):
        calls.append(context)
        return [1, 0]
    runner = ShortHorizonRunner(infer, None, 0, "trial", 1, outputs.append,
                                statuses.append, clock_fn=lambda: now[0])
    now[0] = .9
    runner.on_observation("one", 10.0)
    assert runner.step() is None
    assert not calls and not outputs and not runner.tracker.is_ready
    assert all(s["state"] != "READY" for s in statuses)
    # A live burst can establish evidence; count is independent of context_size.
    for i in range(1, 5):
        now[0] = .9 + i * .02
        runner.on_observation("next", 10.0 + i * .02)
        result = runner.step()
        if i < 4:
            assert result is None and not outputs and not runner.tracker.is_ready
    assert result is not None and len(outputs) == 1 and runner.tracker.is_ready


@pytest.mark.parametrize("header_interval", [.22, .1])
def test_context_zero_low_rate_startup_never_reaches_ready(header_interval):
    now = [0.0]
    outputs, statuses = [], []
    runner = ShortHorizonRunner(lambda c, g: [1, 0], None, 0, "trial", 1,
                                outputs.append, statuses.append, clock_fn=lambda: now[0])
    for i in range(5):
        now[0] = i * .22
        runner.on_observation("slow", 10.0 + i * header_interval)
        assert runner.step() is None
        assert not outputs and not runner.tracker.is_ready
    now[0] = 1.01
    assert runner.step() is None
    assert "rate" in runner.fault
    assert all(s["state"] != "READY" for s in statuses)


def test_context_zero_slow_capture_stamps_cannot_use_fast_arrival_burst():
    now = [0.0]
    outputs, statuses = [], []
    runner = ShortHorizonRunner(lambda c, g: [1, 0], None, 0, "trial", 1,
                                outputs.append, statuses.append, clock_fn=lambda: now[0])
    for i in range(5):
        now[0] = i * .1
        runner.on_observation("slow capture", 10.0 + i * .25)
        assert runner.step() is None
    assert not outputs and not runner.tracker.is_ready


def test_context_zero_accepts_exact_five_hz_evidence():
    now = [0.0]
    outputs, statuses = [], []
    runner = ShortHorizonRunner(lambda c, g: [1, 0], None, 0, "trial", 1,
                                outputs.append, statuses.append, clock_fn=lambda: now[0])
    for i in range(5):
        now[0] = i * .2
        runner.on_observation("image", 10.0 + i * .2)
        result = runner.step()
        if i < 4:
            assert result is None and not runner.tracker.is_ready
    assert result is not None and len(outputs) == 1 and runner.tracker.is_ready


def test_rate_is_rechecked_after_inference_before_one_second():
    now = [0.0]
    outputs, statuses = [], []
    def infer(context, goal):
        # A newer valid callback arrives while inference is unlocked, but the
        # last five capture stamps no longer prove the required rate.
        now[0] = .9
        runner.on_observation("slow capture", 11.0)
        return [1, 0]
    runner = ShortHorizonRunner(infer, None, 0, "trial", 1, outputs.append,
                                statuses.append, clock_fn=lambda: now[0])
    prime_camera(runner, stamp=10.0, arrival=.4)
    now[0] = .4
    assert runner.step() is None
    assert "after inference" in runner.fault
    assert not outputs and not runner.tracker.is_ready


@pytest.mark.parametrize("value", [None, "", "   ", "missing", "file"])
def test_deployment_paths_fail_closed_without_valid_environment(tmp_path, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("VINT_DEPLOY_DIR", raising=False)
    else:
        if value == "file":
            (tmp_path / "file").write_text("not a directory")
        monkeypatch.setenv("VINT_DEPLOY_DIR", str(tmp_path / value) if value in ("missing", "file") else value)
    with pytest.raises(RuntimeError, match="VINT_DEPLOY_DIR"):
        deployment_paths()


def test_goal_resolution_accepts_absolute_and_topomap_relative(tmp_path, monkeypatch):
    from robot_side.vint_core import resolve_goal_path
    monkeypatch.setenv("VINT_DEPLOY_DIR", str(tmp_path))
    goal = tmp_path / "topomaps" / "images" / "goal.png"
    assert resolve_goal_path("goal.png") == str(goal)
    assert resolve_goal_path(str(goal)) == str(goal)
    with pytest.raises(ValueError, match="inside topomaps/images"):
        resolve_goal_path("../outside.png")


def test_profile_cli_flags_and_optional_trial_identity():
    from robot_side.vint_short_runner import parse_args
    args = parse_args(["--model", "vint", "--goal", "short_01_goal.png", "--waypoint", "3",
                       "--close-threshold", "1.5", "--confirm-frames", "4"])
    assert (args.model, args.waypoint, args.close_threshold, args.confirm_frames) == ("vint", 3, 1.5, 4)
    assert args.trial_id == "" and args.generation_id == 0
    args = parse_args(["--goal", "goal.png", "--trial-id", "trial", "--generation-id", "7"])
    assert (args.waypoint, args.close_threshold, args.confirm_frames) == (2, 2.5, 2)
    assert (args.trial_id, args.generation_id) == ("trial", 7)


def test_runner_counts_header_age_before_arrival_in_deadline():
    outputs, statuses = [], []
    runner = ShortHorizonRunner(lambda c, g: [1, 0], None, 0, "trial", 1,
                                outputs.append, statuses.append, clock_fn=lambda: 50.5)
    runner.on_observation("image", 10, 50, header_age_sec=.7)
    assert runner.step() is None
    assert not outputs and statuses[-1]["state"] == "FAULT"


@pytest.mark.parametrize("updates", [dict(obs_stamp=math.nan), dict(obs_arrival_mono=math.inf),
                                    dict(obs_arrival_mono=102), dict(trial_id="")])
def test_command_payload_rejects_malformed_observation_identity(updates):
    with pytest.raises(ValueError):
        command_payload(packet(**updates), (.1, .2), 100.5)


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("missing_deployment", [False, True])
def test_controller_runtime_json_finally_zero_and_expiry_fault(tmp_path, monkeypatch, expired, missing_deployment):
    from robot_side import pd_controller_safe as module
    (tmp_path / "config").mkdir()
    (tmp_path / "config/robot.yaml").write_text("max_v: 0.1\nmax_w: 0.2\nframe_rate: 2.0\n")
    monkeypatch.setenv("VINT_DEPLOY_DIR", str(tmp_path))
    if missing_deployment:
        monkeypatch.delenv("VINT_DEPLOY_DIR")
    monkeypatch.setattr(module.time, "monotonic", lambda: 101.1 if expired else 100.5)
    messages = []
    class String:
        def __init__(self, data):
            self.data = data
    class Publisher:
        def __init__(self, topic, *args, **kwargs):
            self.topic = topic
        def publish(self, msg):
            messages.append((self.topic, json.loads(msg.data)))
    def subscribe(topic, cls, callback, **kwargs):
        if topic.endswith("safety_state"):
            callback(String(json.dumps(dict(state="ARMED_AUTONOMOUS", active_trial_id="trial", generation_id=1))))
        else:
            callback(String(json.dumps(packet())) )
    class Rate:
        def __init__(self, hz):
            pass
        def sleep(self):
            raise RuntimeError("end fake ROS loop")
    ros = types.ModuleType("rospy")
    ros.init_node = lambda *a, **kw: None
    ros.Publisher, ros.Subscriber, ros.Rate = Publisher, subscribe, Rate
    ros.on_shutdown = lambda callback: None
    ros.is_shutdown = lambda: False
    ros.get_time = lambda: 10.5
    msgs = types.ModuleType("std_msgs.msg")
    msgs.String = String
    monkeypatch.setitem(sys.modules, "rospy", ros)
    monkeypatch.setitem(sys.modules, "std_msgs", types.ModuleType("std_msgs"))
    monkeypatch.setitem(sys.modules, "std_msgs.msg", msgs)
    with pytest.raises(RuntimeError, match="VINT_DEPLOY_DIR" if missing_deployment else "end fake ROS loop"):
        module.run_ros_node()
    assert messages[-1][0] == "/jetauto_studio/cmd_vel_auto"
    assert messages[-1][1]["v"] == messages[-1][1]["w"] == 0.0
    if missing_deployment:
        assert all(payload.get("v", 0) == payload.get("w", 0) == 0 for topic, payload in messages)
    elif expired:
        assert any(topic == "/jetauto_studio/safety_cmd" and payload["command"] == "FAULT"
                   for topic, payload in messages)
    else:
        assert messages[0][1]["v"] == .1  # dx / dt = .05 / .5
