"""Cross-stack contract parity tests across contracts/, robot_side/, backend/, frontend/, and scripts/."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
for candidate in (str(ROOT), str(ROOT / "backend"), str(ROOT / "scripts")):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

from app.config import StudioSettings  # noqa: E402
from app.main import create_app  # noqa: E402
from robot_side import safety_constants as robot_const  # noqa: E402
import run_backend  # noqa: E402

# Complete OpenAPI 3.1 Path Item HTTP operation keys
HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}

MANDATORY_SCIENTIFIC_LABELS = (
    "Proxy SPL (Odom-aligned Ref)",
    "Proxy SPL (Odom-aligned Euclid)",
    "Min Raw LiDAR Range (sensor-origin, unadjusted for footprint)",
)


def test_fastapi_routes_operations_and_security_match_frozen_openapi_contract(tmp_path: Path) -> None:
    contract = yaml.safe_load((ROOT / "contracts" / "openapi.yaml").read_text(encoding="utf-8"))
    settings = StudioSettings(
        session_token="t" * 64,
        db_path=tmp_path / "c.db",
        lockfile_path=tmp_path / "c.lock",
        enable_instance_lock=False,
    )
    app = create_app(settings)
    live_openapi = app.openapi()

    assert "BearerAuth" in contract["components"]["securitySchemes"]
    assert "BearerAuth" in live_openapi["components"]["securitySchemes"]
    contract_default_sec = contract.get("security", [])
    live_default_sec = live_openapi.get("security", [])
    assert contract_default_sec == [{"BearerAuth": []}]
    assert live_default_sec == [{"BearerAuth": []}]

    contract_paths = contract["paths"]
    live_paths = live_openapi["paths"]
    assert set(contract_paths.keys()) == set(live_paths.keys()), (
        f"OpenAPI path drift! Contract={sorted(contract_paths)} vs Live={sorted(live_paths)}"
    )
    assert len(contract_paths) == 25

    op_count = 0
    for path, methods in contract_paths.items():
        assert path in live_paths, f"Missing route in FastAPI: {path}"
        live_methods = {m.lower() for m in live_paths[path].keys() if m.lower() in HTTP_METHODS}
        expected_methods = {m.lower() for m in methods.keys() if m.lower() in HTTP_METHODS}
        assert expected_methods == live_methods, f"Method mismatch on {path}: {expected_methods} vs {live_methods}"
        for method in expected_methods:
            op_count += 1
            contract_op = methods[method]
            live_op = live_paths[path][method]
            expected_op_id = contract_op["operationId"]
            live_op_id = live_op["operationId"]
            assert live_op_id == expected_op_id, (
                f"operationId drift on {method.upper()} {path}: expected {expected_op_id!r}, got {live_op_id!r}"
            )
            expected_sec = contract_op.get("security", contract_default_sec)
            actual_sec = live_op.get("security", live_default_sec)
            assert actual_sec == expected_sec, (
                f"Effective security drift on {method.upper()} {path}: expected {expected_sec!r}, got {actual_sec!r}"
            )

    # Specifically ensure /api/system/health is the ONLY unauthenticated HTTP operation
    assert live_paths["/api/system/health"]["get"].get("security") == []
    assert op_count == 26


def test_safety_thresholds_states_and_widgets_align_across_all_layers(tmp_path: Path) -> None:
    settings = StudioSettings(
        session_token="s" * 64,
        db_path=tmp_path / "s.db",
        lockfile_path=tmp_path / "s.lock",
        enable_instance_lock=False,
    )
    profile_schema = json.loads((ROOT / "contracts" / "profile.schema.json").read_text(encoding="utf-8"))
    fe_contracts = (ROOT / "frontend" / "src" / "types" / "contracts.ts").read_text(encoding="utf-8")

    # Parse all exported scalar numeric constants from frontend/src/types/contracts.ts
    fe_numbers: dict[str, float] = {
        name: float(raw_val)
        for name, raw_val in re.findall(
            r"^export const ([A-Z0-9_]+)\s*=\s*(-?\d+(?:\.\d+)?);",
            fe_contracts,
            flags=re.MULTILINE,
        )
    }

    # Complete shared numerical safety envelope parity across robot_side, backend, and frontend
    expected_shared = {
        "MAX_V": (robot_const.MAX_V, settings.max_v, 0.22),
        "MAX_W": (robot_const.MAX_W, settings.max_w, 0.55),
        "LINEAR_Y": (robot_const.FORCED_LINEAR_Y, settings.linear_y, 0.0),
        "FRAME_RATE": (robot_const.DEFAULT_FRAME_RATE_HZ, settings.frame_rate, 4.0),
        "GATE_LOOP_HZ": (robot_const.GATE_LOOP_HZ, settings.gate_loop_hz, 20.0),
        "TELEOP_SEND_HZ": (robot_const.TELEOP_SEND_HZ, settings.teleop_send_hz, 20.0),
        "TELEOP_LEASE_MS": (robot_const.TELEOP_LEASE_MS, settings.teleop_lease_ms, 250.0),
        "AUTO_WAYPOINT_LEASE_MS": (robot_const.AUTO_WAYPOINT_LEASE_MS, settings.auto_waypoint_lease_ms, 1000.0),
        "AUTO_WAYPOINT_LEASE_MAX_MS": (
            int(round(robot_const.AUTO_WAYPOINT_LEASE_MAX_SEC * 1000)),
            settings.auto_waypoint_lease_max_ms,
            1200.0,
        ),
        "CAMERA_MIN_HZ": (robot_const.CAMERA_MIN_HZ, settings.camera_min_hz, 5.0),
        "CAMERA_WARN_HZ": (robot_const.CAMERA_WARN_HZ, settings.camera_warn_hz, 10.0),
        "CAMERA_MAX_AGE_SEC": (robot_const.CAMERA_MAX_AGE_SEC, settings.camera_max_age_sec, 1.0),
        "ROBOT_DISK_BLOCK_MB": (robot_const.ROBOT_DISK_BLOCK_MB, settings.robot_disk_block_mb, 1536.0),
        "ROBOT_DISK_WARN_MB": (robot_const.ROBOT_DISK_WARN_MB, settings.robot_disk_warn_mb, 2560.0),
        "RECORDER_AUTO_STOP_MB": (robot_const.RECORDER_AUTO_STOP_MB, settings.recorder_auto_stop_mb, 1280.0),
        "BAG_FINALIZE_TIMEOUT_SEC": (
            robot_const.BAG_FINALIZE_TIMEOUT_SEC,
            settings.bag_finalize_timeout_sec,
            20.0,
        ),
        "ROBOT_MEM_AVAILABLE_MIN_MB": (
            robot_const.ROBOT_MEM_AVAILABLE_MIN_MB,
            settings.robot_mem_available_min_mb,
            900.0,
        ),
    }

    for fe_name, (robot_val, backend_val, canonical) in expected_shared.items():
        assert fe_name in fe_numbers, f"Missing exported numeric threshold {fe_name} in frontend contracts.ts"
        fe_val = fe_numbers[fe_name]
        assert float(robot_val) == float(backend_val) == float(fe_val) == float(canonical), (
            f"Threshold drift for {fe_name}: robot={robot_val}, backend={backend_val}, frontend={fe_val}, canonical={canonical}"
        )

    # Five safety states parity
    expected_states = ["DISARMED", "ARMED_MANUAL", "ARMED_AUTONOMOUS", "ESTOP_LATCHED", "FAULT_LOCKED"]
    assert list(robot_const.STATES) == expected_states
    states_block = re.search(
        r"SAFETY_STATES\s*=\s*\[(.*?)\]\s*as const",
        fe_contracts,
        flags=re.DOTALL,
    )
    assert states_block is not None
    assert re.findall(r'"([A-Z_]+)"', states_block.group(1)) == expected_states

    # Widget Vocabulary v1 parity between JSON Schema, profiles/*.yaml, and frontend contracts.ts
    schema_widgets = profile_schema["$defs"]["parameter"]["properties"]["widget"]["enum"]
    widget_block = re.search(
        r"WIDGET_VOCABULARY_V1\s*=\s*\[(.*?)\]\s*as const",
        fe_contracts,
        flags=re.DOTALL,
    )
    assert widget_block is not None
    fe_widgets = re.findall(r'"([a-z0-9_]+)"', widget_block.group(1))
    assert fe_widgets == schema_widgets
    assert len(fe_widgets) == 9

    for yaml_path in sorted((ROOT / "profiles").glob("*.yaml")):
        if yaml_path.name == "bag_presets.yaml":
            continue
        doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        jsonschema.validate(instance=doc, schema=profile_schema)


def test_mandatory_verbatim_scientific_metric_labels_match_sensor_contract() -> None:
    sensor_contract = (ROOT / "contracts" / "sensor-frames.md").read_text(encoding="utf-8")
    eval_page = (ROOT / "frontend" / "src" / "pages" / "EvalPage.tsx").read_text(encoding="utf-8")
    for label in MANDATORY_SCIENTIFIC_LABELS:
        assert label in sensor_contract, f"Contract missing label: {label}"
        assert label in eval_page, f"EvalPage.tsx missing verbatim scientific label: {label}"


def test_prod_backend_launcher_requires_cryptographic_token_and_binds_loopback(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="JETAUTO_SESSION_TOKEN"):
        run_backend.create_prod_app(env={})

    with pytest.raises(RuntimeError, match="JETAUTO_SESSION_TOKEN"):
        run_backend.create_prod_app(env={"JETAUTO_SESSION_TOKEN": "too-short"})

    token = "a1b2c3d4" * 8
    app = run_backend.create_prod_app(
        env={
            "JETAUTO_SESSION_TOKEN": token,
            "JETAUTO_DB_PATH": str(tmp_path / "prod.db"),
            "JETAUTO_LOCKFILE_PATH": str(tmp_path / "prod.lock"),
        }
    )
    settings: StudioSettings = app.state.settings
    assert settings.host == "127.0.0.1"
    assert settings.port == 8000
    assert settings.session_token == token
    assert settings.enable_instance_lock is True
