# Frozen Safety Invariants Contract (`contract_revision = 1`)

This contract is the single source of truth for safety states, state transitions, ROS topic boundaries, monotonic leases, and numerical thresholds across `robot_side/`, `backend/`, and `frontend/`.

---

## 1. Three-Layer Defense-in-Depth Boundary

> [!CAUTION]
> Software on Windows or user-space Python on Jetson Nano cannot arrest motion if the Jetson Linux kernel or motor MCU freezes completely. JetAuto Lab Studio enforces a transparent 3-layer defense-in-depth architecture:

1. **Layer 1 — Physical Cutoff & Bench Protocol:** Physical chassis power switch and bench wheels-up verification are mandatory before floor operation; MCU idle timeout is measured during Milestone 1 hardware acceptance.
2. **Layer 2 — Robot-Side Motion Safety Gate (`robot_side/motion_safety_gate.py`, ROS node `/JETAUTO_SAFETY_GATE`):**
   - Pure Python **3.6.9**, **ZERO `torch`/GPU imports**.
   - **Single Exclusive Actuator Publisher:** `/JETAUTO_SAFETY_GATE` is the **ONLY** node permitted to publish `/jetauto_controller/cmd_vel`.
   - Before entering `ARMED_MANUAL` or `ARMED_AUTONOMOUS`, the gate inspects active publishers on `/jetauto_controller/cmd_vel`. If any publisher other than `/JETAUTO_SAFETY_GATE` is present (e.g., Hiwonder mobile app node, legacy `pd_controller.py`, ad-hoc `rostopic pub`), arming MUST be **rejected** with the offending node names while remaining `DISARMED`.
   - Runs a `20 Hz` (`50 ms`) `time.monotonic()` loop clamping velocity (`linear.y = 0.0` always) and zeroing actuators immediately upon lease expiry or E-STOP.
3. **Layer 3 — PC `SafetyCoordinator` & Browser Hygiene:**
   - Single active `control_lease_id` across browser tabs (extra tabs default to read-only `observer`; disconnecting an `observer` tab NEVER revokes the active controller, whereas disconnecting the active controller tab immediately disarms and sends zero velocity).
   - Browser clears all held keys and emits one immediate `{v: 0.0, w: 0.0}` packet on `window.blur`, `document.visibilitychange`, WebSocket close, or route unmount.
   - If `rosbridge` disconnects during E-STOP, backend triggers a best-effort SSH fallback zero command; primary network-loss protection remains Layer 2 monotonic lease expiry (`250 ms`).

---

## 2. Safety ROS Topics & Process Isolation

| Topic / Channel | Direction & Owner | Purpose & Contract |
| :--- | :--- | :--- |
| `/jetauto_controller/cmd_vel` | Published **ONLY** by `/JETAUTO_SAFETY_GATE` (`geometry_msgs/Twist`) | Final clamped wheel velocity (`linear.x`, `linear.y == 0.0`, `angular.z`). |
| `/jetauto_studio/cmd_vel_teleop` | Backend `RosbridgeClient` → `/JETAUTO_SAFETY_GATE` | Manual teleop commands carrying `(v, w, session_epoch, seq, lease_id)`. |
| `/jetauto_studio/cmd_vel_auto` | `pd_controller_safe.py` → `/JETAUTO_SAFETY_GATE` | Autonomous velocity commands carrying `(v, w, trial_id, generation_id, obs_stamp)`. |
| `/jetauto_studio/safety_cmd` | Backend `RosbridgeClient` → `/JETAUTO_SAFETY_GATE` | Control transitions (`ARM_MANUAL`, `ARM_AUTONOMOUS`, `DISARM`, `MANUAL_OVERRIDE`, `ESTOP`, `CLEAR_LATCH`). |
| `/jetauto_studio/safety_state` | `/JETAUTO_SAFETY_GATE` → Backend `RosbridgeClient` | Live authoritative state (`state`, `lease_owner`, `session_epoch`, `active_trial_id`, `generation_id`, `fault_reason`, `config_revision`). |
| `/jetauto_studio/runner_status` | `vint_short_runner.py` / `warm_vint_runner.py` → Backend & Gate | Reports `LOADING` → `CONTEXT_FILLING` → `READY` (**only after `>= 1` fresh inference completes**) / `REACHED_GOAL` / `FAULT`. |

**Recorder PGID Isolation:** `robot_side/job_supervisor.py` spawns every `rosbag record` job in its own dedicated process group (`start_new_session=True`) with `stop_policy = "SIGINT_ONLY"`. Even during `ESTOP`, `rosbag record` receives **ONLY `SIGINT`** (up to `20 s` finalization window) and is **NEVER killed with `SIGKILL`**.

---

## 3. Authoritative Safety States & State Transition Table

Valid `SafetyState` values:
`DISARMED` | `ARMED_MANUAL` | `ARMED_AUTONOMOUS` | `ESTOP_LATCHED` | `FAULT_LOCKED`

| Current State | Event | Guard Condition | Next State | Mandatory Actions |
| :--- | :--- | :--- | :--- | :--- |
| *(Cold Robot Boot)* | Robot safety gate startup | Always | `DISARMED` | Initialize actuator output to `Twist(0, 0, 0)`, **never auto-resume**. |
| *(WS or SSH Reconnect)* | Link reconnect from any state | Reconcile live robot state | `DISARMED` *(from `DISARMED` / `ARMED_*`)*; **preserves `ESTOP_LATCHED` or `FAULT_LOCKED`** *(if latched)* | Publish `Twist(0, 0, 0)`, revoke any `ARMED_MANUAL` / `ARMED_AUTONOMOUS` lease immediately (**never auto-resume**), and preserve `ESTOP_LATCHED` or `FAULT_LOCKED` when reconciled from the robot until explicit `CLEAR_LATCH`. |
| `DISARMED` | `ARM_MANUAL` | Zero competing publishers on `/jetauto_controller/cmd_vel`, no active hardware fault, caller holds `control_lease_id` | `ARMED_MANUAL` | Issue `manual_lease`, record `session_epoch`, start `250 ms` monotonic lease timer. |
| `DISARMED` | `ARM_AUTONOMOUS` | Zero competing publishers, preflight pass, runner achieved **Real Readiness** (`>= 1` fresh inference for `(trial_id, generation_id)`), sensor watchdog healthy | `ARMED_AUTONOMOUS` | Issue `auto_lease` bound to `(trial_id, generation_id)`, enable `/jetauto_studio/cmd_vel_auto` with `1000 ms` lease. |
| `ARMED_MANUAL` | Lease expiry (`> 250 ms`), `DISARM`, controller tab disconnect, `blur` / `visibilitychange`, or Wi-Fi drop | — | `DISARMED` | Gate outputs `Twist(0, 0, 0)` immediately and revokes `manual_lease`. |
| `ARMED_AUTONOMOUS` | `SOFT_STOP` or `GOAL_REACHED` (`close_hits >= confirm_frames`) | — | `DISARMED` | Gate outputs `Twist(0, 0, 0)`, stops `pd_controller_safe` & ends active trial (preserving resident GPU daemon in Phase 2 if healthy). |
| `ARMED_AUTONOMOUS` | `MANUAL_OVERRIDE` (operator presses drive key during autonomy) | Safe Handover policy; caller holds `control_lease_id` | `ARMED_MANUAL` *(zeroed until fresh manual command)* | **1.** Revoke `auto_lease` & cancel active trial; **2.** Zero output `Twist(0, 0, 0)`; **3.** Transition cleanly to `ARMED_MANUAL` with new `session_epoch` (**never routes through `ESTOP_LATCHED`**). |
| `ARMED_AUTONOMOUS` | Sensor watchdog failure (`camera_hz < 5.0`, `obs_age > 1.0 s`, stagnant `header.stamp`), inference timeout, or recorder crash when `recording_policy == "required"` | — | `FAULT_LOCKED` | Gate outputs `Twist(0, 0, 0)` immediately, aborts trial, logs `fault_reason`. Sensor recovery **never auto-resumes**. |
| *(Any State)* | **`ESTOP`** (Red button, global `Space`, or `POST /api/safety/estop`) | Always permitted | `ESTOP_LATCHED` | **1.** Gate latches `Twist(0, 0, 0)` on next tick (`<= 50 ms`) **before** process teardown; **2.** Stop controller & active trial; **3.** Send `SIGINT` (never `SIGKILL`) to active `rosbag record`. |
| `ESTOP_LATCHED` or `FAULT_LOCKED` | `CLEAR_LATCH` (`POST /api/safety/clear`) | Explicit operator confirmation + `keys_idle == true` + `fault_resolved == true` | `DISARMED` | Clear latch while keeping robot stationary in `DISARMED` awaiting explicit re-arm. |
| `ARMED_MANUAL` or `ARMED_AUTONOMOUS` | `RESTART_ROS_SERVICE` (`POST /api/robot/restart-ros`) | — | **REJECTED (`409 Conflict`)** | Forbidden while armed; operator must transition to `DISARMED` or `ESTOP_LATCHED` first. |

---

## 4. Authoritative Numerical Thresholds & Stopping Budgets

All tiers (`robot_side/safety_constants.py`, `backend/app/config.py`, `frontend/src/types/contracts.ts`) share these exact constants:

| Constant / Parameter | Authoritative Value | Hard Rule / Enforcement | Technical Basis & Coast Budget |
| :--- | :--- | :--- | :--- |
| `max_v` | `0.22 m/s` | Hard ceiling `0.22 m/s` (`PUT /api/robot/params` enforces `0.05 <= max_v <= 0.22`, editable **only** when `DISARMED`) | Verified envelope for 4.8 kg Hiwonder JetAuto Pro (`robot.yaml`). |
| `max_w` | `0.55 rad/s` | Hard ceiling `0.55 rad/s` (`0.10 <= max_w <= 0.55`, editable **only** when `DISARMED`) | Verified angular envelope (`robot.yaml`). |
| `linear_y` | `0.0 m/s` | Forced `0.0` on every `Twist` tick | Prevents unintended lateral holonomic drift. |
| `frame_rate` | `4.0 Hz` | Editable (`1.0..10.0 Hz`) **only** when `DISARMED` with `.bak` backup + `config_revision++` | Controls `dt = 1 / frame_rate` and waypoint meter scale `max_v / frame_rate`. |
| `gate_loop_hz` | `20 Hz` (`50 ms` tick) | Fixed `time.monotonic()` loop | `<= 50 ms` robot-side revocation resolution. |
| `teleop_send_hz` / `teleop_lease_ms` | `20 Hz` / `250 ms` | Monotonic expiry at robot | At `0.22 m/s`, `250 ms + 50 ms` tick = `~6.6 cm` worst-case pre-brake coast. |
| `auto_waypoint_lease_ms` | `1000 ms` | Tuned via `measured_p95_infer_ms + 300 ms`, hard ceiling `1200 ms` (never `2000 ms`) | With `~520 ms` ViNT inference, `1000 ms` caps coast budget to `~0.22 m`. |
| `camera_min_hz` / `camera_warn_hz` | `5.0 Hz` / `10.0 Hz` | Warn `< 10.0 Hz`; preflight block & runtime `FAULT_LOCKED` if `< 5.0 Hz` | Unified across preflight, runtime watchdog, and `TopSafetyBar` badge (`~25 Hz` nominal Astra Pro). |
| `camera_max_age_sec` | `1.0 s` | Checked **both BEFORE and AFTER** `model()` inference + strictly increasing `header.stamp > prev_stamp` | Detects frozen `0 Hz` / repeated-frame Astra camera mid-inference and drops stale waypoints before publishing. |
| `robot_disk_block_mb` | `1536 MiB` | Block trial launch, bag start, and weight upload (`free_mib - upload_mib < 1536`) | Safety margin above ROS Melodic `rosbag` `1024 MiB` min-space cutoff. |
| `robot_disk_warn_mb` | `2560 MiB` | Display amber disk warning badge | Early operator warning on `~6.27 GB` free SD/eMMC space. |
| `recorder_auto_stop_mb` | `1280 MiB` | `job_supervisor` polls every `2 s` and sends `SIGINT` to `recorder` jobs below `1280 MiB` | Gracefully finalizes `.bag` index `256 MiB` before `rosbag`'s `1024 MiB` hard abort. |
| `bag_finalize_timeout_sec` | `20 s` | Wait up to `20 s` after `SIGINT` for `exit_code == 0` and `.bag.active` disappearance | On timeout or corrupt verification, transitions to `RECOVERY_NEEDED` and **never deletes** remote files. |
| `robot_mem_available_min_mb` | `900 MiB` | Block GPU model launch when `/proc/meminfo` `MemAvailable < 900 MiB` | **ZRAM/Swap MUST NEVER be counted** toward free CUDA memory on Jetson Nano 4GB. |

---

## 5. Durable `.bag` Verification & Remote Deletion-Receipt Precondition

Remote `.bag` deletion on the robot is **strictly forbidden** unless a `VERIFIED` deletion receipt is persisted in SQLite (`backend/data/studio.db`, table `deletion_receipts`) proving ALL of the following preconditions:
1. Exact cryptographic digest match: `remote_sha256 == local_sha256`.
2. Verified ROS1 bag readability via `rosbags` index check (`rosbags.rosbag1.Reader`) with `connections > 0` and `message_count > 0` prior to atomic `.bag.part` → `.bag` rename.
3. Explicit operator opt-in: `auto_delete_robot_copy == true`.

If SHA-256 verification fails, `rosbags` index parsing fails, `message_count == 0`, or `.bag.active` persists past `20 s`, the session MUST transition to `RECOVERY_NEEDED` and leave the robot copy untouched.
