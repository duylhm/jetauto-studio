# AGENTS.md — JetAuto Lab Studio Codex Multi-Agent Orchestration Rules

This document governs multi-agent development in `jetauto-studio` under `codex-cli 0.174.0-alpha.17` and the Codex Desktop App. All agents MUST obey these boundaries, safety invariants, and verification gates.

---

## 1. Five-Role Architecture & Disjoint Directory Ownership

Codex TOML roles do not enforce filesystem ACLs natively. Disjoint directory ownership is enforced via **isolated Git worktrees** and the pre-merge gate **`scripts/check_scope.ps1`**.

| Role | Config Location | Allowed Write Scope (`check_scope.ps1` Regex) | Responsibilities & Hard Boundaries |
| :--- | :--- | :--- | :--- |
| **`orchestrator`** *(Root)* | `AGENTS.md` (primary session) | `contracts/**`, `docs/**`, `scripts/**`, `tests/orchestrator/**`, `tests/integration/**`, root files | Owns and freezes `contracts/*`; manages Git worktrees and sequential merges; resolves Contract Change Requests (`CCR_NEEDED`); **sole agent permitted to SSH/deploy to the physical robot**; owns final milestone sign-off. |
| **`backend_engineer`** | `.codex/agents/backend_engineer.toml` | `^backend/` | FastAPI (`127.0.0.1:8000`), OS lockfile, Host/Origin + Bearer auth, SQLite WAL (`studio.db`), AsyncSSH + `:9090` tunnel, `RosbridgeClient`, `SafetyCoordinator`, `ProfileRegistry`, `BagSessionManager`, `EvalRunner`, `backend/tests/**`. |
| **`frontend_engineer`** | `.codex/agents/frontend_engineer.toml` | `^frontend/` | React + Vite + TypeScript (`strict: true`, zero `any`), `TopSafetyBar` (`Space` E-STOP), multi-key teleop with `blur`/`visibilitychange`/disconnect deadman reset, 2D Radar, `DynamicProfileForm` (fail-closed on unknown widgets), Panel Extension Registry, `vitest`. |
| **`robot_ros_engineer`** | `.codex/agents/robot_ros_engineer.toml` | `^(profiles\|robot_side)/` | Pure Python **3.6.9** ROS1 Melodic runtime (`motion_safety_gate.py`, `job_supervisor.py`, `vint_core.py`, `vint_short_runner.py`, `warm_vint_runner.py`, `pd_controller_safe.py`), `deploy_to_robot.ps1`, Profile DSL v1 YAMLs & bag presets. |
| **`qa_safety_reviewer`** | `.codex/agents/qa_safety_reviewer.toml` | `^docs/handoffs/qa-` *(zero product code files)* | Independent read-only auditor on **integrated commits** post-merge: checks contract drift, runs `check_scope.ps1` and `verify_all.ps1`, audits P0 safety/scientific invariants, and outputs `PASS \| FAIL` with `file:line` evidence. |

**No Nested Delegation:** `.codex/config.toml` sets `max_concurrent_threads_per_session = 3` (child cap excluding root) and `max_depth = 1`. Because MultiAgent V2 ignores `max_depth`, every worker role explicitly forbids recursion: **workers must NEVER spawn nested subagents**.

---

## 2. Orchestration Workflow, Targeted Dispatch & Worktree Isolation

### 2.1 Targeted Dispatch
Do NOT spawn all 4 subagents for localized changes:
- Single-layer task (e.g., adding one YAML profile or fixing a frontend component): dispatch **only** the owning implementer role + `qa_safety_reviewer`.
- Multi-layer milestone: run the full 4-phase orchestration pipeline below.

### 2.2 Four-Phase Milestone Pipeline
1. **Phase 1 — Contract Freeze (`orchestrator`):**
   - Update and validate `contracts/openapi.yaml`, `contracts/ws-events.md`, `contracts/profile.schema.json`, `contracts/safety-invariants.md`, and `contracts/sensor-frames.md` before dispatching parallel workers.
2. **Phase 2 — Isolated Git Worktree Execution (Parallel Workers):**
   - Each parallel worker operates in its own Git worktree/branch (`git worktree add .worktrees/<role>-<task> -b wt/<role>-<task> <base_commit>`) branched from the exact same `base_commit` and frozen `contracts/` tree.
3. **Phase 3 — Pre-Merge Scope Gate & Sequential Merge (`orchestrator`):**
   - Before merging any worker branch `wt/<role>-<task>`, `orchestrator` MUST run:
     ```powershell
     pwsh -NoProfile -File scripts/check_scope.ps1 -Role <role_name> -BaseRef <base_commit> -HeadRef wt/<role>-<task>
     ```
   - `check_scope.ps1` diffs `<base_commit>...wt/<role>-<task>` in the current Git repository (or `-RepoRoot`), fails closed (`exit 1`) on an empty diff (`0` changed files) unless `-AllowEmpty` is explicitly passed for read-only audits, and rejects any branch touching out-of-scope paths.
   - `orchestrator` merges compliant branches sequentially onto the integration branch and resolves integration wiring if needed.
4. **Phase 4 — Integrated Commit QA Audit (`qa_safety_reviewer`):**
   - `qa_safety_reviewer` runs against the **merged integrated commit** (never solely on unmerged feature branches).

---

## 3. Non-Blocking Contract Change Request (`CCR_NEEDED`) Protocol

Workers are strictly forbidden from editing `contracts/` or inventing ad-hoc undocumented endpoints/fields.
1. When a worker hits a contract gap or ambiguity, it stops editing dependent code and returns status `CCR_NEEDED` with:
   - `ccr_id`
   - `affected_interfaces` (specific route, WS frame, schema key, or safety threshold)
   - `proposed_change`
   - `blocking_reason`
2. **Non-Blocking Resolution:** `orchestrator` pauses **only** tasks dependent on `affected_interfaces`; unrelated workers continue uninterrupted.
3. `orchestrator` updates `contracts/*`, increments `contract_revision`, commits the contract update, and instructs only the affected worker branches to rebase onto the updated contract commit.

---

## 4. Mandatory 5-Section Worker Handoff Format

Every worker subagent must end its turn with these 5 sections:
1. **Status:** `DONE` | `CCR_NEEDED` | `BLOCKED` | `FAIL` (for `qa_safety_reviewer`: include explicit `PASS` | `FAIL` verdict).
2. **Scope & Files Changed:** Exact repo-relative paths modified (or audited commit SHA for QA).
3. **Verification Evidence:** Exact commands executed and pass/fail outputs.
4. **Contract Alignment & CCRs:** Confirmation of compliance with `contracts/*` or structured `CCR_NEEDED` details.
5. **Safety & Residual Risks:** Notes on P0 safety invariants, edge cases, or hardware implications.

---

## 5. Single-Robot-Deployer Rule (Physical Hardware Protection)

- **ONLY `orchestrator` (or the human operator)** is permitted to open SSH/SFTP sessions, run `robot_side/deploy_to_robot.ps1`, start/stop `systemd` or ROS nodes, or run fault-injection tests against the physical Hiwonder JetAuto Pro (`Jetson Nano 4GB`).
- Worker subagents (`backend_engineer`, `frontend_engineer`, `robot_ros_engineer`, `qa_safety_reviewer`) MUST run offline against local unit/mock/contract fixtures and MUST NEVER access the live robot concurrently.

---

## 6. Three-Tier Verification Gates & P0 Escalation Policy

### Verification Tiers
- **Tier 1 — Automated Unit, Schema & Scope Gate:**
  - `pytest` (`tests/orchestrator`, `robot_side/tests`, `backend/tests`), `tsc --noEmit`, `vitest`, `contracts/profile.schema.json` validation, and `scripts/check_scope.ps1`.
- **Tier 2 — Integrated Commit & Environment Compatibility Gate:**
  - Cross-stack contract parity (`tests/integration/test_end_to_end_contracts.py`), `codex exec --strict-config` validation, clean Windows Python 3.14 `.venv` import/test proof, Python 3.6.9 static AST compatibility check across `robot_side/*.py` + real `/usr/bin/python3 -m py_compile` on JetAuto Pro during deployment, and `vite build` via `scripts/verify_all.ps1`.
- **Tier 3 — Live Robot Hardware Fault-Injection Acceptance (`orchestrator` + Human Operator):**
  - Executed per `docs/handoffs/hardware-acceptance-checklist.md` (wheels lifted on bench first, then floor stop-distance verification): physical cutoff/MCU idle check, competing `cmd_vel` publisher rejection, Wi-Fi drop stop (`<= 300 ms`), FastAPI kill stop (`<= 300 ms`), browser `Alt+Tab`/close deadman stop, camera `0 Hz` / stagnant `header.stamp` post-inference `FAULT_LOCKED` brake without auto-resume, and `rosbag record` `SIGINT` survival under E-STOP.

### Fix-Loop Cap & Strict P0 Escalation Rule
- Every QA report binds to a concrete `git_commit` SHA (and `deploy_manifest.json` hash for Tier 3).
- At most **2 automated fix-and-reverify loops** are permitted after a `FAIL` verdict.
- **Hard Rule:** If **any P0 safety, actuator-exclusivity, sensor-freshness, security, or `.bag` data-integrity failure** remains unresolved after 2 fix loops, the milestone status **REMAINS `FAIL`** and must be escalated to the human user for decision. **Escalation is NEVER a `PASS` or implicit sign-off.**
