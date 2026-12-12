import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_starter_profile_validates_against_frozen_schema():
    import jsonschema
    profile = yaml.safe_load((ROOT / "profiles/vint_short_horizon.yaml").read_text(encoding="utf-8"))
    schema = json.loads((ROOT / "contracts/profile.schema.json").read_text())
    jsonschema.Draft202012Validator(schema).validate(profile)
    assert profile["recording_policy"] == "required"
    assert "motion_lease" in profile["resource_claims"]
    assert {p["role"] for p in profile["processes"]} >= {"model", "controller"}


def test_bag_presets_include_calibration_tf_and_bandwidth_warning():
    presets = yaml.safe_load((ROOT / "profiles/bag_presets.yaml").read_text())
    assert {"short_horizon_rgb_lidar", "dataset_rgb_odom", "multisensor_rgb_depth_lidar_tf"} <= set(presets)
    multi = presets["multisensor_rgb_depth_lidar_tf"]
    assert {"/tf", "/tf_static", "/astra_cam/rgb/camera_info",
            "/astra_cam/depth/camera_info", "/scan", "/imu"} <= set(multi["topics"])
    for preset in presets.values():
        assert preset["estimated_mb_per_min"] > 0
        assert preset["warning"]


def test_starter_profile_parameter_tokens_and_runtime_environment():
    profile = yaml.safe_load((ROOT / "profiles/vint_short_horizon.yaml").read_text(encoding="utf-8"))
    model, controller = profile["processes"]
    assert model["role"] == "model" and controller["role"] == "controller"
    assert model["argv"] == [
        "vint_short_runner.py", "--model", "{param.model}", "--goal", "{param.goal}",
        "--waypoint", "{param.waypoint}", "--close-threshold", "{param.close_threshold}",
        "--confirm-frames", "{param.confirm_frames}"]
    assert model["readiness"]["timeout_sec"] == 180
    for process in (model, controller):
        assert process["env"] == dict(
            VINT_DEPLOY_DIR="/home/jetauto/visualnav-transformer/deployment",
            LD_PRELOAD="/usr/lib/aarch64-linux-gnu/libgomp.so.1", MPLCONFIGDIR="/tmp/mpl_cache",
            ROS_MASTER_URI="http://127.0.0.1:11311", ROS_HOSTNAME="127.0.0.1", PYTHONUNBUFFERED="1")
    params = {p["key"]: p for p in profile["parameters"]}
    assert set(params) == {"model", "goal", "waypoint", "close_threshold", "confirm_frames"}
    assert params["model"]["widget"] == "select_dynamic"
    assert params["model"]["source"] == "robot:vint_models_yaml"
    assert params["model"]["default"] == "vint"
    assert params["goal"]["widget"] == "robot_file"
    assert params["goal"]["root"] == "/home/jetauto/visualnav-transformer/deployment/topomaps/images"
    assert params["goal"]["allowed_extensions"] == [".png", ".jpg"]
    assert params["goal"]["default"] == "short_01_goal.png"
    assert params["goal"]["action_button"] == {
        "label": "Chụp ảnh đích", "endpoint": "/api/robot/capture-goal"}
    for key, widget, low, high, default in (
            ("waypoint", "integer", 0, 4, 2), ("close_threshold", "number", .5, 10., 2.5),
            ("confirm_frames", "integer", 1, 5, 2)):
        assert [params[key][k] for k in ("widget", "min", "max", "default")] == [widget, low, high, default]
    assert params["close_threshold"]["step"] == .1
