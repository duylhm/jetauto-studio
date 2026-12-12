import json
import subprocess
import tomllib
from pathlib import Path

import jsonschema
import yaml

ROOT = Path(__file__).resolve().parents[2]

EXPECTED_OPENAPI_ROUTES = {
    "/api/system/health": {"get"},
    "/api/system/pick-folder": {"post"},
    "/api/robot/connect": {"post"},
    "/api/robot/disconnect": {"post"},
    "/api/robot/status": {"get"},
    "/api/robot/restart-ros": {"post"},
    "/api/robot/capture-goal": {"post"},
    "/api/robot/params": {"get", "put"},
    "/api/safety/estop": {"post"},
    "/api/safety/clear": {"post"},
    "/api/safety/arm-manual": {"post"},
    "/api/safety/disarm": {"post"},
    "/api/profiles": {"get"},
    "/api/profiles/{profile_id}": {"get"},
    "/api/profiles/options/{source}": {"get"},
    "/api/profiles/{profile_id}/upload-weight": {"post"},
    "/api/profiles/{profile_id}/launch": {"post"},
    "/api/profiles/runs/{trial_id}/stop": {"post"},
    "/api/bags": {"get"},
    "/api/bags/start": {"post"},
    "/api/bags/{session_id}/stop": {"post"},
    "/api/eval/compare": {"post"},
    "/api/eval/extract": {"post"},
    "/api/eval/jobs/{job_id}": {"get"},
    "/api/eval/jobs/{job_id}/artifacts/{filename}": {"get"},
}


def test_codex_config_and_roles_schema():
    cfg = tomllib.loads((ROOT / ".codex" / "config.toml").read_text("utf-8"))
    assert set(cfg.keys()) == {"agents"}
    assert cfg["agents"] == {
        "max_concurrent_threads_per_session": 3,
        "max_depth": 1,
    }
    assert "features" not in cfg  # do not rely on deprecated multi_agent toggle

    expected_roles = {
        "backend_engineer",
        "frontend_engineer",
        "robot_ros_engineer",
        "qa_safety_reviewer",
    }
    found = set()
    for p in (ROOT / ".codex" / "agents").glob("*.toml"):
        data = tomllib.loads(p.read_text("utf-8"))
        assert set(data.keys()) <= {
            "name",
            "description",
            "developer_instructions",
            "model_reasoning_effort",
        }
        assert {"name", "description", "developer_instructions"} <= set(data.keys())
        assert "Do NOT spawn nested subagents" in data["developer_instructions"]
        found.add(data["name"])
    assert found == expected_roles

    agents_md = (ROOT / "AGENTS.md").read_text("utf-8")
    for required_term in [
        "orchestrator",
        "backend_engineer",
        "frontend_engineer",
        "robot_ros_engineer",
        "qa_safety_reviewer",
        "check_scope.ps1",
        "CCR_NEEDED",
    ]:
        assert required_term in agents_md

    gitignore = (ROOT / ".gitignore").read_text("utf-8")
    for pattern in [
        ".venv/",
        "node_modules/",
        "backend/data/*.db*",
        "backend/data/*.lock",
        ".superpowers/",
        ".worktrees/",
        "dist/",
        ".pytest_cache/",
        "__pycache__/",
    ]:
        assert pattern in gitignore


def test_check_scope_enforces_role_boundaries():
    script = str(ROOT / "scripts" / "check_scope.ps1")
    ok = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            script,
            "-Role",
            "backend_engineer",
            "-Paths",
            "backend/app/main.py,backend/tests/test_a.py",
        ],
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr

    bad = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            script,
            "-Role",
            "backend_engineer",
            "-Paths",
            "backend/app/main.py,frontend/src/App.tsx",
        ],
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 1
    assert "frontend/src/App.tsx" in (bad.stdout + bad.stderr)

    # Also verify robot_ros_engineer, frontend_engineer, qa_safety_reviewer, and Windows backslashes
    ok_robot = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            script,
            "-Role",
            "robot_ros_engineer",
            "-Paths",
            r"robot_side\motion_safety_gate.py,profiles/vint_short_horizon.yaml",
        ],
        capture_output=True,
        text=True,
    )
    assert ok_robot.returncode == 0, ok_robot.stdout + ok_robot.stderr

    ok_qa = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            script,
            "-Role",
            "qa_safety_reviewer",
            "-Paths",
            "docs/handoffs/qa-milestone1.md",
        ],
        capture_output=True,
        text=True,
    )
    assert ok_qa.returncode == 0, ok_qa.stdout + ok_qa.stderr

    bad_qa = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            script,
            "-Role",
            "qa_safety_reviewer",
            "-Paths",
            "backend/app/main.py",
        ],
        capture_output=True,
        text=True,
    )
    assert bad_qa.returncode == 1
    assert "backend/app/main.py" in (bad_qa.stdout + bad_qa.stderr)


def test_contracts_parse_cleanly():
    schema = json.loads((ROOT / "contracts" / "profile.schema.json").read_text("utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)

    widget_enum = schema["$defs"]["parameter"]["properties"]["widget"]["enum"]
    assert widget_enum == [
        "text",
        "integer",
        "number",
        "boolean",
        "select",
        "select_dynamic",
        "robot_file",
        "robot_dir",
        "local_file",
    ]

    sample_profile = {
        "schema_version": "1.0",
        "id": "vint_short_horizon",
        "name": "ViNT Short-Horizon (1 Goal Image)",
        "category": "navigation",
        "adapter_type": "vint_single_goal",
        "execution_target": "robot",
        "resource_claims": ["gpu_model_slot", "camera_rgb", "motion_lease"],
        "recording_policy": "required",
        "preflight": {
            "required_topics": [
                {
                    "topic": "/astra_cam/rgb/image_raw",
                    "msg_type": "sensor_msgs/Image",
                    "min_hz": 5.0,
                    "max_age_sec": 1.0,
                }
            ]
        },
        "artifacts": {
            "trust_boundary": "local_lab_trusted",
            "weights_dir": "/home/jetauto/visualnav-transformer/deployment/model_weights",
            "accept_extensions": [".pth"],
            "register_in_models_yaml": "/home/jetauto/visualnav-transformer/deployment/config/models.yaml",
        },
        "processes": [
            {
                "id": "model_runner",
                "role": "model",
                "interpreter": "/usr/bin/python3",
                "cwd": "/home/jetauto/jetauto_studio_agent",
                "env": {"ROS_MASTER_URI": "http://127.0.0.1:11311"},
                "argv": ["vint_short_runner.py", "--model", "{param.model}"],
                "readiness": {
                    "type": "ros_status_ack",
                    "topic": "/jetauto_studio/runner_status",
                    "timeout_sec": 180,
                },
                "stop_policy": "SIGINT_THEN_TERM",
            }
        ],
        "parameters": [
            {
                "key": "model",
                "label": "Model Key (models.yaml)",
                "widget": "select_dynamic",
                "source": "robot:vint_models_yaml",
                "default": "vint",
            },
            {
                "key": "goal",
                "label": "Goal Image",
                "widget": "robot_file",
                "root": "/home/jetauto/visualnav-transformer/deployment/topomaps/images",
                "allowed_extensions": [".png", ".jpg"],
                "default": "short_01_goal.png",
                "action_button": {
                    "label": "Capture Goal",
                    "endpoint": "/api/robot/capture-goal",
                },
            },
        ],
        "bag_preset": "short_horizon_rgb_lidar",
    }
    jsonschema.validate(instance=sample_profile, schema=schema)

    openapi = yaml.safe_load((ROOT / "contracts" / "openapi.yaml").read_text("utf-8"))
    assert openapi["openapi"].startswith("3.1.")
    assert "/ws" not in openapi["paths"]

    actual_routes = {}
    http_verbs = {"get", "post", "put", "delete", "patch"}
    for path, methods in openapi["paths"].items():
        actual_routes[path] = {m.lower() for m in methods.keys() if m.lower() in http_verbs}
    assert actual_routes == EXPECTED_OPENAPI_ROUTES
    assert sum(len(v) for v in actual_routes.values()) == 26

    for doc_name in ["ws-events.md", "safety-invariants.md", "sensor-frames.md"]:
        content = (ROOT / "contracts" / doc_name).read_text("utf-8")
        assert len(content.strip()) > 200
