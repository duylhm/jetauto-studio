# JetAuto Lab Studio v1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build JetAuto Lab Studio v1 (Milestones 0–2 of the approved spec) — a safety-first local Windows web application (React/TypeScript + FastAPI + Python 3.6 robot-side gate/supervisor) and Codex 5-role Multi-Agent Orchestrator for operating, deploying models to, recording/syncing `.bag` files from, and evaluating runs on a real Hiwonder JetAuto Pro robot.

**Architecture:** A single-instance FastAPI backend (`127.0.0.1:8000`, SQLite WAL, AsyncSSH + SSH local tunnel to `:9090` `rosbridge_websocket`) coordinates with two pure-Python 3.6 robot-side daemons (`motion_safety_gate.py` as the sole `/jetauto_controller/cmd_vel` publisher with monotonic command leases, and `job_supervisor.py` managing PGIDs and `SIGINT`-only `rosbag record`). A strict-TypeScript React + Vite frontend (`localhost:5173`) renders live `:8080` MJPEG video, a 2D sensor-frame radar, simultaneous multi-key teleop with focus/blur deadman hygiene, declarative YAML Profile DSL v1 forms, SHA-256 verified `.bag` sync, and isolated local evaluation jobs (`compare_vint_demo.py` / `extract_jetauto_bag.py`). *(Milestone 3 — Warm-GPU Daemon & Long-Horizon/Multi-Sensor profiles — is intentionally scoped into a follow-up Phase 2 plan once Milestone 1–2 hardware fault-injection acceptance passes.)*

**Tech Stack:** Windows PowerShell (`pwsh`), Python `3.14.8` (`fastapi>=0.168`, `uvicorn>=0.56`, `asyncssh>=2.24`, `websockets`, `jsonschema>=4.26`, `pyyaml`, `rosbags`, `sqlite3`, `pytest>=9.2`, `pytest-asyncio>=1.5`, `httpx`), Robot Python `3.6.9` + ROS1 Melodic (`rospy`, `rosgraph`, `torch 1.10`), Node `v26.13` + `pnpm 11.25` (React 19, Vite, TypeScript `strict: true`, Tailwind CSS, `shadcn/ui`, `zustand`, `vitest`, `@testing-library/react`), OpenAI Codex `codex-cli 0.174.0-alpha.17`.

**Spec:** `docs/superpowers/specs/2026-12-12-jetauto-studio-design.md`

## Global Constraints

- **Robot Python Floor:** Every file under `robot_side/` MUST remain compatible with **Python 3.6.9** on Ubuntu 18.04 / JetPack 4.6.4 (NO walrus `:=`, NO `match/case`, NO builtin generic annotations `list[str]`/`dict[str, int]` without `typing`, NO `Path.is_relative_to`). Never upgrade robot system Python. Never use Python 3.14 `ast.parse(..., feature_version=(3, 6))` (unsupported below 3.7); validate via Py3.6 syntax scanner + real robot `/usr/bin/python3 -m py_compile`.
- **Robot Shell & Env:** Never build shell command strings via interpolation (`bash -lc "...{input}..."`) and never emit `#` comments to interactive `zsh`. Pass explicit `argv: list[str]`, `cwd`, and fixed `env` (`LD_PRELOAD=/usr/lib/aarch64-linux-gnu/libgomp.so.1`, `MPLCONFIGDIR=/tmp/mpl_cache`, `ROS_MASTER_URI=http://127.0.0.1:11311`, `ROS_HOSTNAME=127.0.0.1`, `PYTHONUNBUFFERED=1`).
- **Single Actuator Publisher & Envelope:** `robot_side/motion_safety_gate.py` is the ONLY node permitted to publish `/jetauto_controller/cmd_vel`. Enforce `linear.y = 0.0`, `max_v = 0.22` m/s, `max_w = 0.55` rad/s, `gate_loop_hz = 20` Hz (`50 ms` monotonic tick), `teleop_lease_ms = 250`, `auto_waypoint_lease_ms = 1000`. Boot and every reconnect default to `DISARMED` (never auto-resume).
- **Unified Sensor & Resource Thresholds:** `camera_min_hz = 5.0`, `camera_max_age_sec = 1.0` (checked before AND after inference, plus monotonic `header.stamp` progression). Disk: block `< 1536 MiB`, warn `< 2560 MiB`, auto-stop recorder via `SIGINT` at `1280 MiB` (aligned with Melodic `rosbag` `1024 MiB` + `256 MiB` buffer). Memory: block GPU model launch when `MemAvailable < 900 MiB` (never count ZRAM/Swap as free CUDA RAM).
- **Local Backend Security & Isolation:** Bind `127.0.0.1:8000` only, enforce OS single-instance lockfile, `--workers 1` (no `--reload` while armed), Host/Origin allowlist (`localhost:5173`, `127.0.0.1:5173`), and per-session Bearer token on all mutation REST endpoints and `/ws`. Connect to robot `:9090` via SSH local port-forward tunnel by default. Run all blocking operations (Folder Picker, SFTP, SSH exec, Eval subprocesses) off the asyncio safety event loop.
- **Data & Scientific Integrity:** Persist durable state in SQLite WAL (`backend/data/studio.db`). Never send `SIGKILL` to `rosbag record` (`SIGINT_ONLY` in isolated PGID). Never delete a remote `.bag` without persisted `VERIFIED` receipt proving SHA-256 match + readable `rosbags` index (`messages > 0`). Label evaluation metrics verbatim as `Proxy SPL (Odom-aligned Ref)`, `Proxy SPL (Odom-aligned Euclid)`, and `Min Raw LiDAR Range (sensor-origin, unadjusted for footprint)`.
- **Frontend & Codex Rules:** TypeScript `strict: true`, zero `any`. `.codex/config.toml` uses `max_concurrent_threads_per_session = 3` (child cap, excludes root) and `max_depth = 1` + explicit no-nested-delegation instructions in `.codex/agents/*.toml`. Enforce disjoint file ownership via `scripts/check_scope.ps1`; only `orchestrator` deploys over SSH to the physical robot.

## Review Focus

1. **Missed `keyup` on browser `blur` / `Alt+Tab` / tab switch while holding `W+A`:** `teleopController` must clear held keys immediately on `window.blur`, `document.visibilitychange`, WS close, and route unmount, emit one immediate `{v: 0, w: 0}` frame, and stop heartbeat frames so the robot disarms within `250 ms` *(tested in Task 7)*.
2. **Competing publisher attached to `/jetauto_controller/cmd_vel` at Arm time:** `SafetyGateCore` must inspect active ROS publishers on `/jetauto_controller/cmd_vel`, reject `ARM_MANUAL` and `ARM_AUTONOMOUS` whenever any publisher other than `/JETAUTO_SAFETY_GATE` exists, return the offending node names, and stay `DISARMED` *(tested in Task 2)*.
3. **Camera freezes mid-inference or `header.stamp` stops advancing while transport stays alive:** `vint_short_runner.py` must re-verify `now_mono - obs_arrival_mono <= 1.0` and `obs_header_stamp > prev_obs_stamp` *after* `model()` finishes; stale outputs are dropped without publishing, and `SafetyGateCore` transitions `ARMED_AUTONOMOUS -> FAULT_LOCKED` with zero `Twist` *(tested in Task 3)*.
4. **Byte-size-matching but truncated/corrupt `.bag.part` when `auto_delete_robot_copy=True`:** `BagSessionManager` must verify BOTH exact SHA-256 match AND `rosbags.rosbag1.Reader` readability (`connections > 0` and `message_count > 0`) before persisting `VERIFIED`; corrupt transfers move to `RECOVERY_NEEDED` and never delete the robot `.bag` *(tested in Task 9)*.
5. **Path traversal (`../../etc/passwd`) or shell metacharacters (`goal; rm -rf.png`) in Profile parameters:** `ProfileRegistry` must enforce lexical + resolved root containment on `robot_file`/`robot_dir`/`local_file` parameters and emit typed `argv: list[str]` without shell string interpolation *(tested in Task 8)*.

---

## File Structure

### Root & Codex Orchestrator (`orchestrator` write scope: `contracts/**`, `docs/**`, `scripts/**`, root files)
- `AGENTS.md` — Root Orchestrator 4-phase workflow, CCR protocol, single-deployer rule, 3-tier verification gates.
- `.gitignore` — Ignores `.venv/`, `node_modules/`, `backend/data/*.db*`, `dist/`, `.pytest_cache/`, `__pycache__/`.
- `.codex/config.toml` — Canonical Codex multi-agent config (`max_concurrent_threads_per_session = 3`, `max_depth = 1`).
- `.codex/agents/backend_engineer.toml` — Scoped worker config for `backend/**`.
- `.codex/agents/frontend_engineer.toml` — Scoped worker config for `frontend/**`.
- `.codex/agents/robot_ros_engineer.toml` — Scoped worker config for `profiles/**` and `robot_side/**`.
- `.codex/agents/qa_safety_reviewer.toml` — Independent read-only auditor & integrated-commit test runner.
- `contracts/openapi.yaml` — REST API contract for all `/api/*` endpoints.
- `contracts/ws-events.md` — Inbound/outbound WebSocket JSON frame schemas (`/ws`).
- `contracts/profile.schema.json` — JSON Schema Draft 2020-12 for Profile DSL `schema_version: "1.0"`.
- `contracts/safety-invariants.md` — Authoritative state transition table & numerical thresholds.
- `contracts/sensor-frames.md` — `base_link`, `/scan` extrinsics, `/odom` start-frame, `/waypoint` meter scaling contract.
- `scripts/check_scope.ps1` — Git diff allowlist validator per agent role.
- `scripts/verify_all.ps1` — Unified Tier 1 + Tier 2 automated verification gate.
- `scripts/start.ps1` — Generates per-session Bearer token and launches single-worker FastAPI + Vite UI.
- `docs/handoffs/hardware-acceptance-checklist.md` — Tier 3 live robot fault-injection acceptance protocol.
- `tests/orchestrator/test_codex_scaffold.py` — Validates `.codex/`, `contracts/`, and `scripts/check_scope.ps1`.
- `tests/integration/test_end_to_end_contracts.py` — Verifies FastAPI routes/schemas match `contracts/openapi.yaml`.

### Robot-Side Runtime & Profiles (`robot_ros_engineer` write scope: `robot_side/**`, `profiles/**`)
- `robot_side/__init__.py`
- `robot_side/safety_constants.py` — Python 3.6 constants for topics, states, leases, velocity/resource bounds.
- `robot_side/motion_safety_gate.py` — `SafetyGateCore` (pure state machine + lease/clamp/publisher-audit logic) + `rospy` node `/JETAUTO_SAFETY_GATE`.
- `robot_side/job_supervisor.py` — `JobSupervisorCore` (`Popen` without shell/PTY, PGID isolation, `boot_id` + `proc_start_ticks`, `SIGINT_ONLY` recorder group, disk auto-stop monitor, log rotation) + JSON CLI entrypoint.
- `robot_side/vint_core.py` — Shared Python 3.6 ViNT loader, `VINT_DEPLOY_DIR` path resolver, image preprocessor, single-step inference, and post-inference freshness validator.
- `robot_side/vint_short_runner.py` — Standard single-goal runner publishing stamped `(trial_id, generation_id, obs_stamp, expiry_mono)` waypoints and `/jetauto_studio/runner_status` real readiness ACKs, plus `--capture-goal`.
- `robot_side/pd_controller_safe.py` — Safe PD controller rejecting expired/wrong-generation waypoints, publishing to `/jetauto_studio/cmd_vel_auto`, sending zero command on exit.
- `robot_side/deploy_to_robot.ps1` — Uploads `robot_side/*.py` to `~/jetauto_studio_agent/`, writes `deploy_manifest.json` (git commit + SHA-256s), runs `/usr/bin/python3 -m py_compile`.
- `robot_side/tests/test_py36_compat.py` — Static + AST check forbidding Python 3.7+ syntax/APIs across `robot_side/*.py`.
- `robot_side/tests/test_motion_safety_gate.py` — Unit tests for transitions, leases, clamp, competing publishers, E-STOP latch.
- `robot_side/tests/test_job_supervisor.py` — Unit tests for PGID lifecycle, `SIGINT_ONLY` recorder isolation, PID reuse detection, partial-startup rollback.
- `robot_side/tests/test_vint_runner_safety.py` — Unit tests for post-inference staleness drop, stagnant `header.stamp` fault, real readiness gate, `pd_controller_safe` generation filtering.
- `robot_side/tests/test_profiles_schema.py` — Validates all `profiles/*.yaml` against `contracts/profile.schema.json`.
- `profiles/bag_presets.yaml` — Topic presets (`short_horizon_rgb_lidar`, `dataset_rgb_odom`, `multisensor_rgb_depth_lidar_tf` with bandwidth warnings).
- `profiles/vint_short_horizon.yaml` — Profile DSL v1 definition for Short-Horizon ViNT.

### Windows FastAPI Backend (`backend_engineer` write scope: `backend/**`)
- `backend/pyproject.toml` — Dependencies & `pytest` config for Python 3.14.
- `backend/app/__init__.py`
- `backend/app/config.py` — Settings, authoritative thresholds, single-instance lockfile helper.
- `backend/app/security.py` — Per-session Bearer token + `Host`/`Origin` allowlist middleware & WS authenticator.
- `backend/app/db.py` — SQLite WAL connection & schema migrations (`studio.db`).
- `backend/app/models/schemas.py` — Strict Pydantic v2 models aligned with `contracts/`.
- `backend/app/services/local_system.py` — Off-loop Windows native folder picker & disk free space check.
- `backend/app/services/robot_transport.py` — `RobotTransport` protocol + `AsyncSSHTransport` (exec `argv` safely via JSON payload to `job_supervisor.py`, SFTP `.part` transfer, remote SHA-256, SSH local port-forward to `:9090`).
- `backend/app/services/rosbridge_client.py` — Async WebSocket client to tunneled `:9090` with reconnect disarm, topic Hz/stamp tracker, and downsampled `10 Hz` telemetry frames.
- `backend/app/services/safety_coordinator.py` — Single-tab `control_lease_id` manager, `session_epoch`/`seq` validator, resource admission checker (`MemAvailable`, disk), E-STOP orchestrator, `ARMED_*` guard blocking ROS service restarts.
- `backend/app/services/profile_registry.py` — Loads/validates `profiles/*.yaml`, enforces path containment, builds typed `argv[]`, manages atomic `resource_claims`.
- `backend/app/services/sftp_transfer.py` — Weight upload with disk admission check + `models.yaml` `.bak` registration, and `.bag` SFTP pull + SHA-256 + `rosbags` index verification.
- `backend/app/services/bag_manager.py` — Durable SQLite `.bag` state machine (`RESERVED` -> `CLEANUP_DONE` / `RECOVERY_NEEDED`).
- `backend/app/services/eval_runner.py` — Isolated per-job async runner for `compare_vint_demo.py` and `extract_jetauto_bag.py --qa-dir`, generating `run_manifest.json`.
- `backend/app/api/{system,robot,safety,profiles,bags,eval,ws}.py` — Focused FastAPI routers.
- `backend/app/main.py` — FastAPI app factory with lifespan lockfile & background coordinator cleanup.
- `backend/tests/{test_security_and_db,test_safety_coordinator,test_profile_registry,test_bag_manager,test_eval_runner}.py`

### Existing External Eval Scripts (Targeted backward-compatible patch in Task 9)
- Modify: `C:\Users\nduy1\Desktop\jetauto_bags_copy\extract_jetauto_bag.py` — Add optional `--qa-dir` CLI flag (defaults to `script_dir / "qa_plots"`).
- Modify: `C:\Users\nduy1\Desktop\jetauto_bags_copy\compare_vint_demo.py` — Add `"schema_version": "1.0"` to `<stem>_metrics.json`.

### React + Vite Frontend (`frontend_engineer` write scope: `frontend/**`)
- `frontend/package.json`, `frontend/tsconfig.json`, `frontend/vite.config.ts`, `frontend/index.html`
- `frontend/src/types/contracts.ts` — Strict TypeScript types mirroring `contracts/openapi.yaml`, `ws-events.md`, and `profile.schema.json`.
- `frontend/src/api/studioClient.ts` — REST + reconnecting `/ws` client with session token header/query.
- `frontend/src/stores/studioStore.ts` — Zustand store for connection, safety state, control lease, telemetry, active jobs.
- `frontend/src/extensions/registry.ts` — Typed Panel Extension Registry (`registerPanelExtension`, `getPanelExtension`) for future sensor visualizers.
- `frontend/src/lib/teleopController.ts` — Pure multi-key state reducer (`W/A/S/D/Q/E/Arrows`), `20 Hz` loop, instant zero/reset on `blur` / `visibilitychange` / disconnect / unmount.
- `frontend/src/lib/radarProjection.ts` — Pure coordinate transformer (`base_link` & start-odom frames, `/scan` extrinsics, `NaN`/`Inf`/range filtering, `1000 ms` waypoint expiry fade).
- `frontend/src/components/{TopSafetyBar,CameraFeed,RadarCanvas2D,DynamicProfileForm,ConsoleViewer}.tsx`
- `frontend/src/pages/{ControlPage,ModelsPage,BagsPage,EvalPage}.tsx`
- `frontend/src/App.tsx`, `frontend/src/main.tsx`
- `frontend/tests/{TopSafetyBar.test.tsx,teleopController.test.ts,radarProjection.test.ts,DynamicProfileForm.test.tsx,EvalPage.test.tsx}`

---

### Task 1: Repository Bootstrap, Codex Multi-Agent Config, Scope Guard & Frozen Contracts

**Owner Role:** `orchestrator`

**Files:**
- Create: `.gitignore`
- Create: `AGENTS.md`
- Create: `.codex/config.toml`
- Create: `.codex/agents/backend_engineer.toml`
- Create: `.codex/agents/frontend_engineer.toml`
- Create: `.codex/agents/robot_ros_engineer.toml`
- Create: `.codex/agents/qa_safety_reviewer.toml`
- Create: `scripts/check_scope.ps1`
- Create: `contracts/openapi.yaml`
- Create: `contracts/ws-events.md`
- Create: `contracts/profile.schema.json`
- Create: `contracts/safety-invariants.md`
- Create: `contracts/sensor-frames.md`
- Test: `tests/orchestrator/test_codex_scaffold.py`

**Interfaces:**
- Consumes: Approved spec `docs/superpowers/specs/2026-12-12-jetauto-studio-design.md`.
- Produces:
  - `scripts/check_scope.ps1 -Role <backend_engineer|frontend_engineer|robot_ros_engineer|qa_safety_reviewer> -Paths <string[]>` (or `-BaseRef <git_ref>`): exits `0` when all changed paths match role allowlist, exits `1` with offending paths otherwise.
  - Frozen schemas in `contracts/profile.schema.json` (Draft 2020-12 requiring `schema_version == "1.0"`, `id`, `adapter_type`, `execution_target`, `resource_claims`, `recording_policy`, `preflight`, `processes[].{id,role,interpreter,cwd,argv,readiness,stop_policy}`, `parameters[].{key,label,widget,default}` with widget enum `["text","integer","number","boolean","select","select_dynamic","robot_file","robot_dir","local_file"]`), `contracts/openapi.yaml` (all REST paths & schemas), `contracts/ws-events.md`, `contracts/safety-invariants.md`, and `contracts/sensor-frames.md`.

- [ ] **Step 1: Initialize git repository, clean `.venv`, and write failing scaffold/contract tests in `tests/orchestrator/test_codex_scaffold.py`**

Initialize git and bootstrap the shared clean Python 3.14 `.venv` in `C:\Users\nduy1\Desktop\jetauto-studio`:

```powershell
git -C C:\Users\nduy1\Desktop\jetauto-studio init
python -m venv C:\Users\nduy1\Desktop\jetauto-studio\.venv
& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pip.exe install --only-binary=:all: pytest>=9.2 pytest-asyncio>=1.5 jsonschema>=4.26 pyyaml
```

Create `tests/orchestrator/test_codex_scaffold.py`:

```python
import json
import subprocess
import tomllib
from pathlib import Path
import jsonschema
import yaml

ROOT = Path(__file__).resolve().parents[2]

def test_codex_config_and_roles_schema():
    cfg = tomllib.loads((ROOT / ".codex" / "config.toml").read_text("utf-8"))
    assert cfg["agents"]["max_concurrent_threads_per_session"] == 3
    assert cfg["agents"]["max_depth"] == 1
    assert "features" not in cfg  # do not rely on deprecated multi_agent toggle

    expected_roles = {"backend_engineer", "frontend_engineer", "robot_ros_engineer", "qa_safety_reviewer"}
    found = set()
    for p in (ROOT / ".codex" / "agents").glob("*.toml"):
        data = tomllib.loads(p.read_text("utf-8"))
        assert set(data.keys()) <= {"name", "description", "developer_instructions", "model_reasoning_effort"}
        assert {"name", "description", "developer_instructions"} <= set(data.keys())
        assert "Do NOT spawn nested subagents" in data["developer_instructions"]
        found.add(data["name"])
    assert found == expected_roles

def test_check_scope_enforces_role_boundaries():
    script = str(ROOT / "scripts" / "check_scope.ps1")
    ok = subprocess.run(
        ["pwsh", "-NoProfile", "-File", script, "-Role", "backend_engineer", "-Paths", "backend/app/main.py,backend/tests/test_a.py"],
        capture_output=True, text=True
    )
    assert ok.returncode == 0
    bad = subprocess.run(
        ["pwsh", "-NoProfile", "-File", script, "-Role", "backend_engineer", "-Paths", "backend/app/main.py,frontend/src/App.tsx"],
        capture_output=True, text=True
    )
    assert bad.returncode == 1
    assert "frontend/src/App.tsx" in (bad.stdout + bad.stderr)

def test_contracts_parse_cleanly():
    schema = json.loads((ROOT / "contracts" / "profile.schema.json").read_text("utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    openapi = yaml.safe_load((ROOT / "contracts" / "openapi.yaml").read_text("utf-8"))
    for route in ["/api/safety/estop", "/api/safety/arm-manual", "/api/robot/connect", "/api/robot/restart-ros",
                  "/api/robot/capture-goal", "/api/profiles", "/api/bags/start", "/api/eval/compare", "/api/system/pick-folder"]:
        assert route in openapi["paths"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe tests/orchestrator/test_codex_scaffold.py -v`
Expected: FAIL with `FileNotFoundError` for `.codex/config.toml`.

- [ ] **Step 3: Create `.gitignore`, `AGENTS.md`, `.codex/config.toml`, `.codex/agents/*.toml`, `scripts/check_scope.ps1`, and all 5 `contracts/*` files**

Implement:
1. `.codex/config.toml` and the 4 `.codex/agents/*.toml` files with strict keys (`name`, `description`, `developer_instructions`, `model_reasoning_effort`) and explicit no-nested-delegation + 5-section handoff rules.
2. `AGENTS.md` codifying the 5 roles, Targeted Dispatch, Git worktree isolation, `check_scope.ps1` pre-merge gate, non-blocking CCR flow, single-robot-deployer rule, and 3-tier verification gates (escalation after 2 failed P0 loops remains `FAIL`).
3. `scripts/check_scope.ps1` accepting `-Role` and either `-Paths` (comma-separated string for unit tests) or `-BaseRef` (`git diff --name-only <BaseRef>...HEAD`), enforcing:
   - `backend_engineer`: `^backend/`
   - `frontend_engineer`: `^frontend/`
   - `robot_ros_engineer`: `^(profiles|robot_side)/`
   - `qa_safety_reviewer`: `^docs/handoffs/qa-` (zero product files)
4. All 5 contract files under `contracts/` matching the spec's exact states, topics, thresholds, endpoints, and Widget Vocabulary v1.

- [ ] **Step 4: Run scaffold tests and Codex `--strict-config` + role-discovery smoke check**

Run:
```powershell
& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe tests/orchestrator/test_codex_scaffold.py -v
& "C:\Program Files\WindowsApps\OpenAI.Codex_26.1201.5006.0_x64__2p2nqsd0c76g0\app\resources\codex.exe" exec --strict-config --ephemeral -s read-only -C "C:\Users\nduy1\Desktop\jetauto-studio" "List the custom subagent role names configured in this repository and end with READY."
```
Expected: `pytest` PASS (3/3) and `codex.exe exec --strict-config` exits `0` listing `backend_engineer`, `frontend_engineer`, `robot_ros_engineer`, `qa_safety_reviewer` and `READY` with zero config warnings/errors.

- [ ] **Step 5: Commit**

```powershell
git add .gitignore AGENTS.md .codex scripts/check_scope.ps1 contracts docs/superpowers tests/orchestrator/test_codex_scaffold.py
git commit -m "chore: bootstrap repo, codex multi-agent config, scope guard, and frozen contracts"
```

---

### Task 2: Robot-Side Motion Safety Gate & Process Supervisor (Python 3.6 Compatible)

**Owner Role:** `robot_ros_engineer`

**Files:**
- Create: `robot_side/__init__.py`
- Create: `robot_side/safety_constants.py`
- Create: `robot_side/motion_safety_gate.py`
- Create: `robot_side/job_supervisor.py`
- Create: `robot_side/deploy_to_robot.ps1`
- Test: `robot_side/tests/test_py36_compat.py`
- Test: `robot_side/tests/test_motion_safety_gate.py`
- Test: `robot_side/tests/test_job_supervisor.py`

**Interfaces:**
- Consumes: `contracts/safety-invariants.md`.
- Produces:
  - `robot_side/safety_constants.py`: `STATES = ("DISARMED", "ARMED_MANUAL", "ARMED_AUTONOMOUS", "ESTOP_LATCHED", "FAULT_LOCKED")`, `MAX_V = 0.22`, `MAX_W = 0.55`, `TELEOP_LEASE_SEC = 0.250`, `AUTO_WAYPOINT_LEASE_SEC = 1.000`, `GATE_LOOP_HZ = 20`, topic constants.
  - `SafetyGateCore(clock_fn=time.monotonic, max_v=0.22, max_w=0.55)` in `robot_side/motion_safety_gate.py` with methods:
    - `arm_manual(session_epoch: int, lease_id: str, active_cmd_vel_publishers: List[str]) -> Tuple[bool, str]`
    - `arm_autonomous(trial_id: str, generation_id: int, runner_ready: bool, sensor_healthy: bool, active_cmd_vel_publishers: List[str]) -> Tuple[bool, str]`
    - `on_teleop_cmd(v: float, w: float, session_epoch: int, seq: int) -> None`
    - `on_auto_cmd(v: float, w: float, trial_id: str, generation_id: int, obs_age_sec: float) -> None`
    - `manual_override(session_epoch: int, lease_id: str) -> Tuple[bool, str]`
    - `trigger_estop(reason: str) -> None`
    - `trigger_fault(reason: str) -> None`
    - `clear_latch(keys_idle: bool, fault_resolved: bool) -> Tuple[bool, str]`
    - `soft_stop() -> None`
    - `tick() -> Tuple[float, float, float]` returning `(vx, vy, wz)` where `vy == 0.0` always.
  - `JobSupervisorCore(state_dir: str, boot_id_fn, disk_free_mib_fn, log_max_bytes: int = 5242880, log_backups: int = 3)` in `robot_side/job_supervisor.py` with methods:
    - `start_job(job_id: str, role: str, argv: List[str], cwd: str, env: Dict[str, str], stop_policy: str) -> Dict[str, Any]` (`stop_policy in ("SIGINT_ONLY", "SIGINT_THEN_TERM")`)
    - `start_group_with_rollback(specs: List[Dict[str, Any]], readiness_fn) -> List[Dict[str, Any]]` (rolls back already-started jobs if any dependent job fails or times out readiness)
    - `stop_job(job_id: str, estop: bool = False) -> Dict[str, Any]` (when `stop_policy == "SIGINT_ONLY"`, NEVER escalates to `SIGKILL` even on `estop=True`)
    - `reconcile_jobs() -> Dict[str, Dict[str, Any]]` (verifies `boot_id` + `/proc/<pid>/stat` field 22 `starttime` ticks before signaling)
    - `check_disk_guard(auto_stop_mib: int = 1280) -> List[str]` (sends `SIGINT` to active `recorder` jobs when free disk `< 1280 MiB`).

- [ ] **Step 1: Write failing Python 3.6 compatibility, safety gate, and supervisor tests**

Create `robot_side/tests/test_py36_compat.py`, `robot_side/tests/test_motion_safety_gate.py`, and `robot_side/tests/test_job_supervisor.py`:

```python
# robot_side/tests/test_motion_safety_gate.py
from robot_side.motion_safety_gate import SafetyGateCore

class FakeClock:
    def __init__(self, t=100.0): self.t = t
    def __call__(self): return self.t
    def advance(self, dt): self.t += dt

def test_rejects_arm_when_competing_cmd_vel_publisher_exists():  # Review Focus #2
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    ok, reason = gate.arm_manual(1, "tab-1", ["/JETAUTO_SAFETY_GATE", "/hiwonder_app_teleop"])
    assert not ok
    assert "/hiwonder_app_teleop" in reason
    assert gate.state == "DISARMED"

def test_teleop_lease_expiry_and_clamp_and_zero_vy():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    assert gate.arm_manual(1, "tab-1", ["/JETAUTO_SAFETY_GATE"])[0]
    gate.on_teleop_cmd(v=0.9, w=-2.0, session_epoch=1, seq=1)
    assert gate.tick() == (0.22, 0.0, -0.55)
    clock.advance(0.26)  # > 250 ms lease
    assert gate.tick() == (0.0, 0.0, 0.0)
    assert gate.state == "DISARMED"

def test_estop_latches_immediately_and_requires_idle_clear():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    gate.arm_manual(1, "tab-1", [])
    gate.on_teleop_cmd(0.15, 0.1, 1, 1)
    gate.trigger_estop("user_spacebar")
    assert gate.tick() == (0.0, 0.0, 0.0)
    assert gate.state == "ESTOP_LATCHED"
    assert not gate.clear_latch(keys_idle=False, fault_resolved=True)[0]
    assert gate.clear_latch(keys_idle=True, fault_resolved=True)[0]
    assert gate.state == "DISARMED"

def test_manual_override_revokes_autonomy_without_estop_contradiction():
    clock = FakeClock()
    gate = SafetyGateCore(clock_fn=clock)
    assert gate.arm_autonomous("trial-1", 1, runner_ready=True, sensor_healthy=True, active_cmd_vel_publishers=[])[0]
    gate.on_auto_cmd(0.20, 0.0, "trial-1", 1, obs_age_sec=0.1)
    ok, _ = gate.manual_override(session_epoch=2, lease_id="tab-1")
    assert ok
    assert gate.state == "ARMED_MANUAL"
    assert gate.tick() == (0.0, 0.0, 0.0)  # zeroed until fresh manual cmd arrives
```

And in `robot_side/tests/test_job_supervisor.py`, assert:
1. `start_job` spawns a real Python dummy script with `start_new_session=True`, records `boot_id`, `pid`, `pgid`, and `proc_start_ticks`.
2. `stop_job(..., estop=True)` on a `role="recorder"`, `stop_policy="SIGINT_ONLY"` job sends `SIGINT` only and never sends `SIGKILL`.
3. `reconcile_jobs()` marks a job stale without signaling if stored `proc_start_ticks` differs from live process identity.
4. `check_disk_guard(auto_stop_mib=1280)` sends `SIGINT` to running recorder jobs when `disk_free_mib_fn()` returns `1200`.
5. `start_group_with_rollback` terminates job 1 cleanly when job 2 fails readiness, and log files rotate at `log_max_bytes` keeping at most `log_backups` files.

And in `robot_side/tests/test_py36_compat.py`, walk AST of every `robot_side/*.py` to assert zero `ast.NamedExpr` (`:=`), zero `ast.Match`, zero `from __future__ import annotations`, zero builtin generic subscripts (`list[...]`, `dict[...]`, `tuple[...]`), and zero `"torch"` imports inside `motion_safety_gate.py` or `job_supervisor.py`.

- [ ] **Step 2: Run tests to verify failure**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe robot_side/tests -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'robot_side'`.

- [ ] **Step 3: Implement `safety_constants.py`, `motion_safety_gate.py`, `job_supervisor.py`, and `deploy_to_robot.ps1`**

Keep `rospy` imports lazy inside `run_ros_node()` so `SafetyGateCore` and `JobSupervisorCore` run standalone in `pytest` on Windows and on Jetson Nano without Torch. On Windows `os.killpg` fallback in `job_supervisor.py`: use `os.killpg` on POSIX (`os.name == "posix"`) and `proc.send_signal` / `proc.terminate` shim when running unit tests on Windows. `deploy_to_robot.ps1` uploads `robot_side/*.py` via `scp`, writes `deploy_manifest.json` (git commit + SHA-256 per file), and runs `ssh <host> "/usr/bin/python3 -m py_compile ~/jetauto_studio_agent/*.py"`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe robot_side/tests -v`
Expected: PASS (all safety gate, supervisor, and Py3.6 compatibility tests green).

- [ ] **Step 5: Commit**

```powershell
git add robot_side
git commit -m "feat(robot): add python3.6 motion safety gate and pgid job supervisor"
```

---

### Task 3: Shared ViNT Core, Post-Inference Freshness Runner, Safe PD Controller & Starter Profiles

**Owner Role:** `robot_ros_engineer`

**Files:**
- Create: `robot_side/vint_core.py`
- Create: `robot_side/vint_short_runner.py`
- Create: `robot_side/pd_controller_safe.py`
- Create: `profiles/bag_presets.yaml`
- Create: `profiles/vint_short_horizon.yaml`
- Test: `robot_side/tests/test_vint_runner_safety.py`
- Test: `robot_side/tests/test_profiles_schema.py`

**Interfaces:**
- Consumes: `robot_side/safety_constants.py`, `contracts/profile.schema.json`.
- Produces:
  - `FreshnessGuard(max_age_sec: float = 1.0)` in `robot_side/vint_core.py` with:
    - `record_observation(header_stamp_sec: float, arrival_mono: float) -> bool` (returns `False` if `header_stamp_sec <= last_header_stamp_sec`)
    - `validate_post_inference(obs_header_stamp: float, obs_arrival_mono: float, now_mono: float) -> Tuple[bool, str]`
  - `StampedWaypointPacket` serializable dict/Float32 envelope `(dx, dy, hx, hy, generation_id, expiry_mono)` and `SafePDControllerCore.compute_cmd(packet, expected_gen_id: int, now_mono: float, max_v: float, max_w: float, dt: float) -> Optional[Tuple[float, float]]` in `robot_side/pd_controller_safe.py`.
  - `RunnerReadinessTracker` in `robot_side/vint_short_runner.py`: transitions `LOADING -> CONTEXT_FILLING -> READY` **only after** `context_count > context_size` AND `successful_fresh_inferences >= 1`.
  - `profiles/vint_short_horizon.yaml` and `profiles/bag_presets.yaml` (`short_horizon_rgb_lidar`, `dataset_rgb_odom`, `multisensor_rgb_depth_lidar_tf`).

- [ ] **Step 1: Write failing runner freshness, PD generation-filter, and profile schema tests**

```python
# robot_side/tests/test_vint_runner_safety.py
from robot_side.vint_core import FreshnessGuard
from robot_side.vint_short_runner import RunnerReadinessTracker
from robot_side.pd_controller_safe import SafePDControllerCore

def test_drops_waypoint_when_post_inference_age_exceeds_1s_or_stamp_stagnant():  # Review Focus #3
    fg = FreshnessGuard(max_age_sec=1.0)
    assert fg.record_observation(header_stamp_sec=10.0, arrival_mono=50.0) is True
    assert fg.record_observation(header_stamp_sec=10.0, arrival_mono=50.1) is False  # stagnant stamp!
    ok, reason = fg.validate_post_inference(obs_header_stamp=10.0, obs_arrival_mono=50.0, now_mono=51.2)
    assert not ok and "stale" in reason

def test_readiness_never_triggers_before_first_fresh_inference():
    tracker = RunnerReadinessTracker(context_size=5)
    tracker.on_context_len(6)
    assert not tracker.is_ready  # "Waiting for 6 image observations" is NOT ready!
    tracker.on_fresh_inference_completed()
    assert tracker.is_ready

def test_pd_controller_rejects_wrong_generation_or_expired_waypoint():
    ctrl = SafePDControllerCore()
    pkt = {"dx": 0.05, "dy": 0.0, "hx": 1.0, "hy": 0.0, "generation_id": 1, "expiry_mono": 101.0}
    assert ctrl.compute_cmd(pkt, expected_gen_id=2, now_mono=100.5, max_v=0.22, max_w=0.55, dt=0.25) is None
    assert ctrl.compute_cmd(pkt, expected_gen_id=1, now_mono=101.1, max_v=0.22, max_w=0.55, dt=0.25) is None
    v, w = ctrl.compute_cmd(pkt, expected_gen_id=1, now_mono=100.5, max_v=0.22, max_w=0.55, dt=0.25)
    assert 0.0 < v <= 0.22 and w == 0.0
```

Also write `robot_side/tests/test_profiles_schema.py` validating `profiles/vint_short_horizon.yaml` against `contracts/profile.schema.json` and asserting `bag_presets.yaml` includes `/tf`, `/tf_static`, `/astra_cam/rgb/camera_info`, `/astra_cam/depth/camera_info`, `/scan`, `/imu` in `multisensor_rgb_depth_lidar_tf` with `estimated_mb_per_min` warning metadata.

- [ ] **Step 2: Run tests to verify failure**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe robot_side/tests/test_vint_runner_safety.py robot_side/tests/test_profiles_schema.py -v`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `vint_core.py`, `vint_short_runner.py`, `pd_controller_safe.py`, `profiles/bag_presets.yaml`, and `profiles/vint_short_horizon.yaml`**

Resolve ViNT imports and `config/robot.yaml` + `config/models.yaml` strictly from `os.environ["VINT_DEPLOY_DIR"]` (never `../config/robot.yaml`), support `--capture-goal <abs_or_root_rel_png>` cleanly, and publish zero velocity in `try/finally` of `pd_controller_safe.py` to `/jetauto_studio/cmd_vel_auto`.

- [ ] **Step 4: Run all `robot_side` tests (including Py3.6 AST gate)**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe robot_side/tests -v`
Expected: PASS (100% green, including `test_py36_compat.py` across the new files).

- [ ] **Step 5: Commit**

```powershell
git add robot_side profiles
git commit -m "feat(robot): add shared vint core, post-inference freshness runner, safe pd controller, and dsl v1 profiles"
```

---

### Task 4: FastAPI Security Foundation, Single-Instance Lockfile, SQLite WAL Store & Local System APIs

**Owner Role:** `backend_engineer`

**Files:**
- Create: `backend/pyproject.toml`
- Create: `backend/app/__init__.py`
- Create: `backend/app/config.py`
- Create: `backend/app/security.py`
- Create: `backend/app/db.py`
- Create: `backend/app/models/__init__.py`
- Create: `backend/app/models/schemas.py`
- Create: `backend/app/services/__init__.py`
- Create: `backend/app/services/local_system.py`
- Create: `backend/app/api/__init__.py`
- Create: `backend/app/api/system.py`
- Create: `backend/app/main.py`
- Test: `backend/tests/test_security_and_db.py`

**Interfaces:**
- Consumes: `contracts/openapi.yaml`, `contracts/safety-invariants.md`.
- Produces:
  - `StudioSettings` (`host="127.0.0.1"`, `port=8000`, `session_token: str`, `allowed_origins: tuple[str, ...]`, `db_path: Path`, `lockfile_path: Path`, `default_pc_bag_dir: Path`, `eval_scripts_dir: Path`, authoritative safety thresholds).
  - `InstanceLock(lockfile_path: Path).acquire() / .release()` using Windows `msvcrt.locking` (or `fcntl` on POSIX) raising `RuntimeError("Duplicate JetAuto Studio backend instance")` if already locked.
  - `StudioDB(db_path: Path)` in `backend/app/db.py`: initializes SQLite with `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;` and tables `connection_profiles`, `bag_sessions`, `filename_reservations`, `deletion_receipts`, `eval_jobs`, `run_manifests`.
  - `create_app(settings: StudioSettings) -> FastAPI` enforcing Bearer token + Origin/Host allowlist on all non-health mutation routes and WebSockets.

- [ ] **Step 1: Install backend dependencies into `.venv` and write failing security/DB tests**

Create `backend/pyproject.toml` (`fastapi>=0.168`, `uvicorn>=0.56`, `asyncssh>=2.24`, `websockets`, `jsonschema>=4.26`, `pyyaml`, `rosbags`, `httpx`, `pytest>=9.2`, `pytest-asyncio>=1.5`) and install into the shared `.venv`:

```powershell
& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pip.exe install --only-binary=:all: -e "C:\Users\nduy1\Desktop\jetauto-studio\backend[dev]"
```

Write `backend/tests/test_security_and_db.py`:

```python
import pytest
from httpx import ASGITransport, AsyncClient
from app.config import InstanceLock, StudioSettings
from app.db import StudioDB
from app.main import create_app

def test_single_instance_lock_blocks_second_owner(tmp_path):
    lock1 = InstanceLock(tmp_path / "studio.lock")
    lock2 = InstanceLock(tmp_path / "studio.lock")
    lock1.acquire()
    try:
        with pytest.raises(RuntimeError, match="Duplicate"):
            lock2.acquire()
    finally:
        lock1.release()

def test_sqlite_wal_and_tables_created(tmp_path):
    db = StudioDB(tmp_path / "studio.db")
    db.init_schema()
    with db.connect() as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode.lower() == "wal"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"connection_profiles", "bag_sessions", "filename_reservations", "deletion_receipts", "eval_jobs", "run_manifests"} <= tables

@pytest.mark.asyncio
async def test_origin_and_bearer_token_guard_blocks_untrusted_requests(tmp_path):
    settings = StudioSettings(session_token="secret-tok", db_path=tmp_path / "s.db", lockfile_path=tmp_path / "s.lock")
    app = create_app(settings, pick_folder_fn=lambda initial: "C:/Bags")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        r_no_tok = await client.post("/api/system/pick-folder", json={})
        assert r_no_tok.status_code == 401
        r_evil_origin = await client.post(
            "/api/system/pick-folder", json={},
            headers={"Authorization": "Bearer secret-tok", "Origin": "https://evil.example"}
        )
        assert r_evil_origin.status_code == 403
        r_ok = await client.post(
            "/api/system/pick-folder", json={},
            headers={"Authorization": "Bearer secret-tok", "Origin": "http://localhost:5173"}
        )
        assert r_ok.status_code == 200 and r_ok.json()["selected_path"] == "C:/Bags"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe backend/tests/test_security_and_db.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app'`.

- [ ] **Step 3: Implement `config.py`, `security.py`, `db.py`, `schemas.py`, `local_system.py`, `api/system.py`, and `main.py`**

Run `pick_folder` via `await asyncio.to_thread(...)` invoking PowerShell STA `System.Windows.Forms.FolderBrowserDialog` (injectable via `pick_folder_fn` for unit tests) so the asyncio safety loop never blocks.

- [ ] **Step 4: Run test to verify it passes**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe backend/tests/test_security_and_db.py -v`
Expected: PASS (3/3).

- [ ] **Step 5: Commit**

```powershell
git add backend
git commit -m "feat(backend): add fastapi security middleware, single-instance lock, and sqlite wal store"
```

---

### Task 5: Robot Transport (AsyncSSH + Tunnel `:9090`), Rosbridge Client & PC Safety Coordinator

**Owner Role:** `backend_engineer`

**Files:**
- Create: `backend/app/services/robot_transport.py`
- Create: `backend/app/services/rosbridge_client.py`
- Create: `backend/app/services/safety_coordinator.py`
- Create: `backend/app/api/robot.py`
- Create: `backend/app/api/safety.py`
- Create: `backend/app/api/ws.py`
- Modify: `backend/app/main.py` (mount `robot`, `safety`, `ws` routers)
- Test: `backend/tests/test_safety_coordinator.py`

**Interfaces:**
- Consumes: `StudioSettings`, `StudioDB`, `contracts/ws-events.md`, `contracts/safety-invariants.md`.
- Produces:
  - `RobotTransport` protocol (`connect`, `disconnect`, `open_local_tunnel(remote_port=9090) -> int`, `run_supervisor_cmd(payload: dict) -> dict`, `sftp_put_atomic`, `sftp_get_atomic`, `remote_sha256`, `probe_system_health() -> RobotResourceMetrics`) + `AsyncSSHTransport` implementation in `backend/app/services/robot_transport.py`.
  - `RosbridgeClient` in `backend/app/services/rosbridge_client.py`: connects to `ws://127.0.0.1:<tunneled_port>`, subscribes to `/jetauto_studio/safety_state`, `/odom`, `/scan`, `/waypoint`, and `/astra_cam/rgb/image_raw` header metadata, publishes `/jetauto_studio/cmd_vel_teleop` and `/jetauto_studio/safety_cmd`.
  - `SafetyCoordinator` in `backend/app/services/safety_coordinator.py`:
    - Single active `control_lease_id` (`claim_control(client_id) -> ControlLeasePayload`, observer disconnect does NOT revoke active controller; active controller WS disconnect immediately disarms & publishes zero teleop).
    - Monotonic `session_epoch` & `seq` check (drops out-of-order or old-epoch teleop frames).
    - Reconnect handler forcing `DISARMED`.
    - `assert_can_restart_ros()` raising `HTTPException(409)` when `state in ("ARMED_MANUAL", "ARMED_AUTONOMOUS")`.
    - `check_gpu_admission(metrics: RobotResourceMetrics)` checking `metrics.mem_available_mib >= 900` (ignoring swap/ZRAM!) and `metrics.disk_free_mib >= 1536`.

- [ ] **Step 1: Write failing tests in `backend/tests/test_safety_coordinator.py`**

Pin tests for:
1. Observer tab disconnect leaves active controller `ARMED_MANUAL` untouched; active controller tab disconnect immediately sends disarm + zero velocity.
2. Stale `session_epoch` or non-increasing `seq` teleop packets are rejected without forwarding to `RosbridgeClient`.
3. `POST /api/robot/restart-ros` returns `409 Conflict` while state is `ARMED_MANUAL` or `ARMED_AUTONOMOUS`, and `200` when `DISARMED`.
4. `check_gpu_admission` rejects launch when `mem_available_mib = 750` even if `swap_free_mib = 3500` (ZRAM/Swap excluded!).
5. `POST /api/safety/estop` latches `ESTOP_LATCHED`, forwards E-STOP to `RosbridgeClient`, and triggers best-effort SSH fallback if `RosbridgeClient` is disconnected.

- [ ] **Step 2: Run test to verify failure**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe backend/tests/test_safety_coordinator.py -v`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `robot_transport.py`, `rosbridge_client.py`, `safety_coordinator.py`, and `api/{robot,safety,ws}.py`**

Ensure `AsyncSSHTransport.run_supervisor_cmd` invokes `/usr/bin/python3 /home/jetauto/jetauto_studio_agent/job_supervisor.py` passing JSON over stdin (zero shell interpolation of user parameters!). Wire `/ws?token=...&client_id=...` in `api/ws.py`.

- [ ] **Step 4: Run backend test suite**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe backend/tests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add backend
git commit -m "feat(backend): add asyncssh tunnel transport, rosbridge client, and single-lease safety coordinator"
```

---

### Task 6: Frontend Scaffold, Typed Contract Client, TopSafetyBar & Global E-STOP

**Owner Role:** `frontend_engineer`

**Files:**
- Create: `frontend/package.json`
- Create: `frontend/tsconfig.json`
- Create: `frontend/vite.config.ts`
- Create: `frontend/index.html`
- Create: `frontend/src/types/contracts.ts`
- Create: `frontend/src/api/studioClient.ts`
- Create: `frontend/src/stores/studioStore.ts`
- Create: `frontend/src/extensions/registry.ts`
- Create: `frontend/src/components/TopSafetyBar.tsx`
- Create: `frontend/src/App.tsx`
- Create: `frontend/src/main.tsx`
- Test: `frontend/tests/TopSafetyBar.test.tsx`

**Interfaces:**
- Consumes: `contracts/openapi.yaml`, `contracts/ws-events.md`, `contracts/safety-invariants.md`.
- Produces:
  - `StudioClient` in `frontend/src/api/studioClient.ts` (typed REST methods + auto-reconnecting `/ws` stream that resets local safety view to `DISARMED` on disconnect).
  - `useStudioStore` in `frontend/src/stores/studioStore.ts`.
  - `TopSafetyBar` in `frontend/src/components/TopSafetyBar.tsx` (persistent header across all 4 tabs, connection selector, `Camera Hz` badge turning danger-red when `< 5.0 Hz` or `age > 1.0 s`, `MemAvailable`/`Disk` badges, `Controller` vs `Observer` lease badge, and red `E-STOP (Space)` button + global `keydown` listener).
  - `registerPanelExtension` / `getPanelExtension` in `frontend/src/extensions/registry.ts`.

- [ ] **Step 1: Scaffold Vite + React + TypeScript strict + Vitest in `frontend/` and write failing `TopSafetyBar.test.tsx`**

Configure `tsconfig.json` with `"strict": true, "noImplicitAny": true, "noUnusedLocals": true`, install dependencies with `pnpm install`, and write `frontend/tests/TopSafetyBar.test.tsx`:

```tsx
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TopSafetyBar } from "../src/components/TopSafetyBar";

describe("TopSafetyBar", () => {
  it("triggers E-STOP on global Space key unless focus is inside an editable field", () => {
    const onEstop = vi.fn();
    render(
      <div>
        <TopSafetyBar safetyState="ARMED_MANUAL" cameraHz={25.2} cameraAgeSec={0.04}
          memAvailableMib={1500} diskFreeMib={6100} isController={true} onEstop={onEstop} onClearLatch={vi.fn()} />
        <input aria-label="bag-prefix" />
      </div>
    );
    const input = screen.getByLabelText("bag-prefix");
    input.focus();
    fireEvent.keyDown(input, { code: "Space", key: " " });
    expect(onEstop).not.toHaveBeenCalled();

    input.blur();
    fireEvent.keyDown(window, { code: "Space", key: " " });
    expect(onEstop).toHaveBeenCalledTimes(1);
  });

  it("renders camera fault alert badge when cameraHz < 5.0 or cameraAgeSec > 1.0", () => {
    render(
      <TopSafetyBar safetyState="DISARMED" cameraHz={0.0} cameraAgeSec={2.4}
        memAvailableMib={1500} diskFreeMib={6100} isController={false} onEstop={vi.fn()} onClearLatch={vi.fn()} />
    );
    expect(screen.getByTestId("camera-health-badge").dataset.status).toBe("fault");
    expect(screen.getByText(/Observer/i)).toBeTruthy();
  });
});
```

- [ ] **Step 2: Run test to verify failure**

Run: `pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend test -- --run`
Expected: FAIL (`Cannot find module '../src/components/TopSafetyBar'`).

- [ ] **Step 3: Implement `contracts.ts`, `studioClient.ts`, `studioStore.ts`, `extensions/registry.ts`, `TopSafetyBar.tsx`, and 4-tab shell `App.tsx`**

Use dark high-contrast lab console styling with Tailwind CSS. Read session token from `window.__JETAUTO_TOKEN__` or URL query `?token=` (stored in `sessionStorage`).

- [ ] **Step 4: Run `tsc --noEmit` and `vitest`**

Run:
```powershell
pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend exec tsc --noEmit
pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend test -- --run
```
Expected: `tsc` exits `0` (zero errors, zero `any`) and `vitest` PASS.

- [ ] **Step 5: Commit**

```powershell
git add frontend
git commit -m "feat(frontend): scaffold strict-ts app, contract client, extension registry, and global e-stop bar"
```

---

### Task 7: Live Control Page — Multi-Key Teleop Hygiene, Camera Stream & 2D Sensor-Frame Radar

**Owner Role:** `frontend_engineer`

**Files:**
- Create: `frontend/src/lib/teleopController.ts`
- Create: `frontend/src/lib/radarProjection.ts`
- Create: `frontend/src/components/CameraFeed.tsx`
- Create: `frontend/src/components/RadarCanvas2D.tsx`
- Create: `frontend/src/pages/ControlPage.tsx`
- Modify: `frontend/src/App.tsx` (wire `ControlPage` into Tab 1)
- Test: `frontend/tests/teleopController.test.ts`
- Test: `frontend/tests/radarProjection.test.ts`

**Interfaces:**
- Consumes: `contracts/sensor-frames.md`, `useStudioStore`, `StudioClient`.
- Produces:
  - `TeleopController` in `frontend/src/lib/teleopController.ts`:
    - `pressKey(code: string)`, `releaseKey(code: string)`, `emergencyReset(reason: "blur" | "hidden" | "disconnect" | "unmount")`
    - `computeVelocity(maxV: number, maxW: number): { v: number; w: number }` (`KeyW` `+v`, `KeyS` `-v`, `KeyA` `+w`, `KeyD` `-w`; simultaneous `KeyW + KeyA` outputs `{ v: maxV, w: maxW }`; opposing `KeyW + KeyS` cancels to `v: 0`).
  - `projectLaserScanToBaseLink(scan: LaserScanFrame, extrinsics: { dx: number; dy: number; yawOffsetRad: number }): Array<{ x: number; y: number }>` and `isWaypointFresh(waypointStampMs: number, nowMs: number, leaseMs?: number): boolean` in `frontend/src/lib/radarProjection.ts`.
  - `ControlPage` combining `CameraFeed` (`http://<robotHost>:8080/stream?topic=/astra_cam/rgb/image_raw` with topic switcher & error overlay), `RadarCanvas2D`, multi-key teleop pad, `Claim Control` lease button, and `Restart ROS Service` button (disabled while armed).

- [ ] **Step 1: Write failing `teleopController.test.ts` (pinning Review Focus #1) and `radarProjection.test.ts`**

```ts
// frontend/tests/teleopController.test.ts
import { describe, expect, it, vi } from "vitest";
import { TeleopController } from "../src/lib/teleopController";

describe("TeleopController", () => {
  it("combines W+A simultaneously for smooth arc motion and cancels opposing W+S", () => {
    const sent: Array<{ v: number; w: number; seq: number }> = [];
    const ctrl = new TeleopController((pkt) => sent.push(pkt));
    ctrl.pressKey("KeyW");
    ctrl.pressKey("KeyA");
    expect(ctrl.computeVelocity(0.22, 0.55)).toEqual({ v: 0.22, w: 0.55 });
    ctrl.pressKey("KeyS");
    expect(ctrl.computeVelocity(0.22, 0.55)).toEqual({ v: 0, w: 0.55 });
  });

  it("zeros velocity immediately and clears held keys on window blur or tab hidden", () => { // Review Focus #1
    const sent: Array<{ v: number; w: number; seq: number }> = [];
    const ctrl = new TeleopController((pkt) => sent.push(pkt));
    ctrl.pressKey("KeyW");
    ctrl.pressKey("KeyD");
    ctrl.emergencyReset("blur");
    expect(ctrl.computeVelocity(0.22, 0.55)).toEqual({ v: 0, w: 0 });
    expect(sent.at(-1)?.v).toBe(0);
    expect(sent.at(-1)?.w).toBe(0);
  });
});
```

And in `frontend/tests/radarProjection.test.ts`, assert `projectLaserScanToBaseLink` filters `NaN`, `Infinity`, `< rangeMin`, `> rangeMax`, applies `(dx, dy, yawOffsetRad)` rotation accurately, and `isWaypointFresh(1000, 2100, 1000)` returns `false`.

- [ ] **Step 2: Run tests to verify failure**

Run: `pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend test -- --run`
Expected: FAIL (`Cannot find module '../src/lib/teleopController'`).

- [ ] **Step 3: Implement `teleopController.ts`, `radarProjection.ts`, `CameraFeed.tsx`, `RadarCanvas2D.tsx`, and `ControlPage.tsx`**

Bind `window.addEventListener("blur", ...)`, `document.addEventListener("visibilitychange", ...)`, WS disconnect listener, and React effect cleanup to `ctrl.emergencyReset(...)`.

- [ ] **Step 4: Run `tsc --noEmit` and `vitest`**

Run:
```powershell
pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend exec tsc --noEmit
pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend test -- --run
```
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add frontend
git commit -m "feat(frontend): add live control page with multi-key teleop hygiene, camera stream, and 2d radar"
```

---

### Task 8: Profile Registry (DSL v1), SFTP Weight Uploader, Goal Capture & Runner Manager

**Owner Role:** `backend_engineer`

**Files:**
- Create: `backend/app/services/profile_registry.py`
- Create: `backend/app/services/sftp_transfer.py`
- Create: `backend/app/services/runner_manager.py`
- Create: `backend/app/api/profiles.py`
- Modify: `backend/app/api/robot.py` (add `POST /api/robot/capture-goal` and `GET/PUT /api/robot/params`)
- Modify: `backend/app/main.py` (mount `profiles` router)
- Test: `backend/tests/test_profile_registry.py`

**Interfaces:**
- Consumes: `contracts/profile.schema.json`, `profiles/*.yaml`, `RobotTransport`, `SafetyCoordinator`.
- Produces:
  - `ProfileRegistry(profiles_dir: Path, schema_path: Path)` in `backend/app/services/profile_registry.py`:
    - `list_profiles() -> list[ProfileSummary]`, `get_profile(profile_id: str) -> ProfileDefinition`
    - `build_process_specs(profile_id: str, user_params: dict[str, Any]) -> list[ResolvedProcessSpec]` (validates param bounds, enforces strict root containment on `robot_file`/`robot_dir`/`local_file`, substitutes `{param.<key>}` into discrete `argv: list[str]` items without shell quoting).
  - `ResourceClaimTable` in `backend/app/services/runner_manager.py`: atomically acquires/releases `gpu_model_slot`, `camera_rgb`, `motion_lease`, `bag_io`; rejects concurrent GPU launches (`409 Conflict`).
  - `SFTPWeightUploader.upload_weight(...)` in `backend/app/services/sftp_transfer.py`: checks `robot_free_mib - upload_size_mib >= 1536`, uploads via `.part` + atomic rename, backs up `models.yaml` to `models.yaml.bak` before registering new model key.
  - `PUT /api/robot/params`: allowed ONLY when `SafetyCoordinator.state == "DISARMED"`, enforces `0.05 <= max_v <= 0.22` and `0.10 <= max_w <= 0.55`, backs up `robot.yaml.bak`, increments `config_revision`.

- [ ] **Step 1: Write failing tests in `backend/tests/test_profile_registry.py` (pinning Review Focus #5)**

```python
import pytest
from pathlib import Path
from app.services.profile_registry import PathContainmentError, ProfileRegistry

ROOT = Path(__file__).resolve().parents[2]

def test_rejects_path_traversal_and_preserves_metacharacters_as_literal_argv():  # Review Focus #5
    reg = ProfileRegistry(ROOT / "profiles", ROOT / "contracts" / "profile.schema.json")
    with pytest.raises(PathContainmentError):
        reg.build_process_specs("vint_short_horizon", {"goal": "../../etc/passwd"})

    specs = reg.build_process_specs("vint_short_horizon", {"goal": "my goal; echo pwned.png", "waypoint": 3})
    runner_argv = specs[0].argv
    assert "/home/jetauto/visualnav-transformer/deployment/topomaps/images/my goal; echo pwned.png" in runner_argv
    assert "3" in runner_argv
```

Also add tests asserting:
1. Duplicate `gpu_model_slot` claim raises `ResourceBusyError` (`409`).
2. `upload_weight` aborts before upload when `robot_free_mib - file_mib < 1536`.
3. `PUT /api/robot/params` rejects `max_v = 0.35` (`422`) and rejects updates while `ARMED_AUTONOMOUS` (`409`).

- [ ] **Step 2: Run test to verify failure**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe backend/tests/test_profile_registry.py -v`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement `profile_registry.py`, `sftp_transfer.py`, `runner_manager.py`, `api/profiles.py`, and goal-capture / robot-params endpoints**

Enforce POSIX root containment using `posixpath.normpath` + prefix check so Windows `Path` backslashes never corrupt Linux robot paths! When `recording_policy == "required"`, wire `RunnerManager` so an unexpected recorder exit immediately calls `SafetyCoordinator.trigger_fault("Required bag recorder failed")` and marks the trial `FAILED_RECORDING`.

- [ ] **Step 4: Run backend tests**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe backend/tests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add backend
git commit -m "feat(backend): add profile dsl v1 registry, path-safe argv builder, sftp weight uploader, and runner manager"
```

---

### Task 9: Durable `.bag` Session State Machine, SHA-256 Verified Sync & EvalRunner

**Owner Role:** `backend_engineer` *(with small backward-compatible CLI additions to local eval scripts approved in Spec §5.7 & §8)*

**Files:**
- Modify: `C:\Users\nduy1\Desktop\jetauto_bags_copy\extract_jetauto_bag.py:498-525`
- Modify: `C:\Users\nduy1\Desktop\jetauto_bags_copy\compare_vint_demo.py:822-836`
- Create: `backend/app/services/bag_manager.py`
- Create: `backend/app/services/eval_runner.py`
- Create: `backend/app/api/bags.py`
- Create: `backend/app/api/eval.py`
- Modify: `backend/app/main.py` (mount `bags` and `eval` routers)
- Test: `backend/tests/test_bag_manager.py`
- Test: `backend/tests/test_eval_runner.py`

**Interfaces:**
- Consumes: `StudioDB`, `RobotTransport`, `profiles/bag_presets.yaml`, external scripts `extract_jetauto_bag.py` and `compare_vint_demo.py`.
- Produces:
  - `BagSessionManager` in `backend/app/services/bag_manager.py`:
    - `reserve_and_start(experiment_group: str, prefix: str, tag: str, preset_id: str, pc_dest_dir: Path, auto_delete_robot_copy: bool) -> BagSessionRecord` (atomic SQLite reservation checking DB + robot `.bag`/`.bag.active` + local `.bag`/`.bag.part`, enforces `disk_free_mib >= 1536`, starts `rosbag record -O <abs_robot_path>` via `job_supervisor` with `stop_policy="SIGINT_ONLY"`).
    - `stop_and_sync(session_id: str) -> BagSessionRecord`: drives `RECORDING -> FINALIZING -> FINALIZED -> TRANSFERRING -> VERIFIED -> CLEANUP_DONE`; if `.bag.active` persists or exit != 0 after `20 s`, transitions to `RECOVERY_NEEDED` without deleting anything; verifies remote vs local **SHA-256** AND `verify_rosbag1_readable(local_part_path) -> bool` (`connections > 0` and `message_count > 0`) before atomic `.part -> .bag` rename and SQLite `deletion_receipts` insert; deletes remote file ONLY after receipt commit when `auto_delete_robot_copy=True`.
  - `EvalRunner` in `backend/app/services/eval_runner.py`:
    - `start_compare(ref_bag: Path, vint_bag: Path, goal_thresh: float = 0.50, speed: float = 0.85, gif: bool = True) -> EvalJobRecord`
    - `start_extract(input_dir: Path, rate: float = 4.0, max_pause_sec: float = 4.0, force: bool = False) -> EvalJobRecord` (passes `--output-dir <job_dir>/extracted_dataset --qa-dir <job_dir>/qa_plots`).
    - Writes `<job_dir>/run_manifest.json` (`schema_version: "1.0"`, input bag SHA-256s, script SHA-256, CLI argv, timestamps, `termination_reason`).

- [ ] **Step 1: Write failing `test_bag_manager.py` (pinning Review Focus #4) and `test_eval_runner.py`**

```python
# backend/tests/test_bag_manager.py
import hashlib
import pytest
from app.db import StudioDB
from app.services.bag_manager import BagSessionManager

@pytest.mark.asyncio
async def test_corrupt_bag_with_matching_size_and_sha_never_deletes_remote_copy(tmp_path):  # Review Focus #4
    db = StudioDB(tmp_path / "studio.db")
    db.init_schema()
    corrupt_bytes = b"NOT_A_VALID_ROSBAG_V2_HEADER" * 20
    sha = hashlib.sha256(corrupt_bytes).hexdigest()

    deleted_remote = []
    fake_transport = FakeBagTransport(remote_bytes=corrupt_bytes, remote_sha=sha, on_delete=deleted_remote.append)
    mgr = BagSessionManager(db=db, transport=fake_transport)

    rec = await mgr.reserve_and_start("exp1", "short_01", "vint", "short_horizon_rgb_lidar", tmp_path / "pc_bags", auto_delete_robot_copy=True)
    done = await mgr.stop_and_sync(rec.session_id)

    assert done.state == "RECOVERY_NEEDED"
    assert deleted_remote == []  # MUST NOT delete robot bag!
```

Also test:
1. Two concurrent `reserve_and_start` calls with identical `(exp1, short_01, vint)` allocate `short_01_vint01.bag` and `short_01_vint02.bag` with zero collision.
2. Valid ROS1 bag passes SHA-256 + `rosbags` index check, writes `deletion_receipts`, and reaches `CLEANUP_DONE`.
3. `EvalRunner` passes `--qa-dir <job_dir>/qa_plots` to `extract_jetauto_bag.py` and writes `run_manifest.json` with exact SHA-256s.

- [ ] **Step 2: Run tests to verify failure**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe backend/tests/test_bag_manager.py backend/tests/test_eval_runner.py -v`
Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Patch `--qa-dir` / `schema_version` in external scripts and implement `bag_manager.py`, `eval_runner.py`, `api/bags.py`, and `api/eval.py`**

In `C:\Users\nduy1\Desktop\jetauto_bags_copy\extract_jetauto_bag.py`, add `parser.add_argument("--qa-dir", type=Path, default=None, ...)` and `qa_dir = args.qa_dir if args.qa_dir is not None else (script_dir / "qa_plots")`. In `compare_vint_demo.py`, set `metrics["schema_version"] = "1.0"` before writing `<stem>_metrics.json`. Verify both existing scripts still pass `python -m py_compile`.

- [ ] **Step 4: Run backend test suite and compile-check external scripts**

Run:
```powershell
python -m py_compile "C:\Users\nduy1\Desktop\jetauto_bags_copy\extract_jetauto_bag.py" "C:\Users\nduy1\Desktop\jetauto_bags_copy\compare_vint_demo.py"
& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe backend/tests -v
```
Expected: PASS.

- [ ] **Step 5: Commit**

```powershell
git add backend
git commit -m "feat(backend): add durable sqlite bag state machine, sha256+rosbags verified sync, and isolated eval runner"
```

---

### Task 10: Dynamic Models Page, Bags & Sync Page, and Scientific Evaluation Viewer

**Owner Role:** `frontend_engineer`

**Files:**
- Create: `frontend/src/components/DynamicProfileForm.tsx`
- Create: `frontend/src/components/ConsoleViewer.tsx`
- Create: `frontend/src/pages/ModelsPage.tsx`
- Create: `frontend/src/pages/BagsPage.tsx`
- Create: `frontend/src/pages/EvalPage.tsx`
- Modify: `frontend/src/App.tsx` (wire Tabs 2, 3, and 4)
- Test: `frontend/tests/DynamicProfileForm.test.tsx`
- Test: `frontend/tests/EvalPage.test.tsx`

**Interfaces:**
- Consumes: `ProfileDefinition`, `BagSessionRecord`, `EvalJobDetail`, `StudioClient`.
- Produces:
  - `DynamicProfileForm` rendering all 9 Widget Vocabulary v1 types (`text`, `integer`, `number`, `boolean`, `select`, `select_dynamic`, `robot_file` with optional `action_button` goal capture + thumbnail preview, `robot_dir`, `local_file`); **fail-closed**: disables Launch button and shows explicit error banner if any parameter uses an unknown `widget`.
  - `ModelsPage` (Profile picker, weight `.pth` upload with progress, `DynamicProfileForm`, Robot Params panel locked when not `DISARMED`, `ConsoleViewer`).
  - `BagsPage` (Preset picker with MB/min warning, experiment group/prefix/tag inputs, Windows `Browse Folder` button, live `BagSessionRecord` state pill including `RECOVERY_NEEDED` guidance).
  - `EvalPage` (Compare & Extract runners, `run_manifest.json` badge, scientific metric labels `Proxy SPL (Odom-aligned Ref)`, `Proxy SPL (Odom-aligned Euclid)`, and `Min Raw LiDAR Range (sensor-origin, unadjusted for footprint)`, PNG/GIF viewer).

- [ ] **Step 1: Write failing `DynamicProfileForm.test.tsx` and `EvalPage.test.tsx`**

```tsx
// frontend/tests/DynamicProfileForm.test.tsx
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DynamicProfileForm } from "../src/components/DynamicProfileForm";

describe("DynamicProfileForm", () => {
  it("fails closed and disables Launch when encountering an unsupported widget type", () => {
    const badProfile = {
      id: "future_3d", name: "Future 3D", schema_version: "1.0",
      parameters: [{ key: "voxel", label: "Voxel Grid", widget: "pointcloud_3d_picker", default: "" }]
    };
    render(<DynamicProfileForm profile={badProfile as never} dynamicOptions={{}} onLaunch={vi.fn()} onCaptureGoal={vi.fn()} />);
    expect(screen.getByRole("button", { name: /Launch/i })).toHaveProperty("disabled", true);
    expect(screen.getByText(/Unsupported widget: pointcloud_3d_picker/i)).toBeTruthy();
  });
});
```

And in `frontend/tests/EvalPage.test.tsx`, assert rendered metrics display exact strings `Proxy SPL (Odom-aligned Ref)`, `Proxy SPL (Odom-aligned Euclid)`, and `Min Raw LiDAR Range (sensor-origin, unadjusted for footprint)` (never bare `"Min Obstacle Clearance"`).

- [ ] **Step 2: Run tests to verify failure**

Run: `pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend test -- --run`
Expected: FAIL (`Cannot find module`).

- [ ] **Step 3: Implement `DynamicProfileForm.tsx`, `ConsoleViewer.tsx`, `ModelsPage.tsx`, `BagsPage.tsx`, `EvalPage.tsx`, and wire `App.tsx`**

Keep components modular, accessible (proper `<label>` bindings), and strictly typed (`zero any`).

- [ ] **Step 4: Run `tsc --noEmit`, `vitest`, and `vite build`**

Run:
```powershell
pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend exec tsc --noEmit
pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend test -- --run
pnpm --dir C:\Users\nduy1\Desktop\jetauto-studio\frontend run build
```
Expected: All 3 commands exit `0`.

- [ ] **Step 5: Commit**

```powershell
git add frontend
git commit -m "feat(frontend): add dynamic profile dsl form, bag sync manager ui, and scientific eval viewer"
```

---

### Task 11: Cross-Stack Contract Verification Gate, Unified Launcher & Hardware Fault-Injection Playbook

**Owner Role:** `orchestrator` + `qa_safety_reviewer`

**Files:**
- Create: `tests/integration/test_end_to_end_contracts.py`
- Create: `scripts/verify_all.ps1`
- Create: `scripts/start.ps1`
- Create: `docs/handoffs/hardware-acceptance-checklist.md`

**Interfaces:**
- Consumes: All deliverables from Tasks 1–10.
- Produces:
  - `scripts/verify_all.ps1`: single command executing Tier 1 + Tier 2 checks (scaffold/Codex `--strict-config`, `robot_side` Py3.6 AST + unit tests, `profiles/*.yaml` JSON Schema validation, `backend` pytest suite, cross-stack `test_end_to_end_contracts.py`, `frontend` `tsc --noEmit` + `vitest` + `vite build`). Exits non-zero on any failure.
  - `scripts/start.ps1`: generates cryptographic `32-byte` hex session token, starts single-worker FastAPI (`127.0.0.1:8000`, no `--reload`) and Vite UI (`localhost:5173/?token=...`), and cleans up child processes on exit.
  - `docs/handoffs/hardware-acceptance-checklist.md`: mandatory Tier 3 live JetAuto Pro fault-injection test sheet (bench wheels-up first, then floor test).

- [ ] **Step 1: Write cross-stack contract test `tests/integration/test_end_to_end_contracts.py`**

```python
from pathlib import Path
import yaml
from app.config import StudioSettings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]

def test_fastapi_routes_match_frozen_openapi_contract(tmp_path):
    contract = yaml.safe_load((ROOT / "contracts" / "openapi.yaml").read_text("utf-8"))
    settings = StudioSettings(session_token="tok", db_path=tmp_path / "c.db", lockfile_path=tmp_path / "c.lock")
    app = create_app(settings)
    live_openapi = app.openapi()

    for path, methods in contract["paths"].items():
        assert path in live_openapi["paths"], f"Missing route in FastAPI: {path}"
        for method in methods.keys():
            if method.lower() in {"get", "post", "put", "delete", "patch"}:
                assert method.lower() in live_openapi["paths"][path], f"Missing {method.upper()} on {path}"
```

- [ ] **Step 2: Run contract test to verify alignment (and fix any route mismatch immediately if found)**

Run: `& C:\Users\nduy1\Desktop\jetauto-studio\.venv\Scripts\pytest.exe tests/integration/test_end_to_end_contracts.py -v`
Expected: PASS.

- [ ] **Step 3: Implement `scripts/verify_all.ps1`, `scripts/start.ps1`, and `docs/handoffs/hardware-acceptance-checklist.md`**

`docs/handoffs/hardware-acceptance-checklist.md` must include pass/fail sign-off rows for:
1. Physical power switch / emergency lift bench test & MCU idle timeout measurement.
2. Competing publisher rejection test (`rostopic pub /jetauto_controller/cmd_vel ...` running -> Studio refuses to arm).
3. Wi-Fi disconnect while driving on bench (`W` held -> disable Wi-Fi -> wheels stop in `<= 300 ms`, state `DISARMED`, reconnect stays `DISARMED`).
4. FastAPI process kill (`Stop-Process`) while driving on bench -> robot `motion_safety_gate.py` zeroes wheels in `<= 300 ms`.
5. Browser `Alt+Tab` blur & tab close while holding `W+A` -> instant stop.
6. Camera freeze simulation (pause/unplug Astra RGB during Short-Horizon trial) -> post-inference guard drops waypoint, robot brakes to `FAULT_LOCKED`, replugging camera does NOT auto-resume.
7. Measured floor stopping distance at `0.22 m/s` + verification that `rosbag record` survives E-STOP via `SIGINT` without leaving `.bag.active`.

- [ ] **Step 4: Run full `scripts/verify_all.ps1` end-to-end gate**

Run: `pwsh -NoProfile -File C:\Users\nduy1\Desktop\jetauto-studio\scripts\verify_all.ps1`
Expected: Exit code `0` with all Python, Contract, Robot Py3.6, Frontend TS/Vitest/Build, and Codex `--strict-config` gates green.

- [ ] **Step 5: Commit**

```powershell
git add tests/integration scripts/verify_all.ps1 scripts/start.ps1 docs/handoffs/hardware-acceptance-checklist.md
git commit -m "chore: add unified verification gate, secure launcher, and tier-3 hardware fault-injection checklist"
```
