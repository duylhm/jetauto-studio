import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_starter_profile_validates_against_frozen_schema():
    import jsonschema
    profile = yaml.safe_load((ROOT / "profiles/vint_short_horizon.yaml").read_text())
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
