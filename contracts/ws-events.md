# Frozen Local WebSocket Event Contract (`/ws`, `contract_revision = 1`)

FastAPI exposes a single authenticated WebSocket endpoint on loopback for low-latency teleop commands, control lease coordination, `10 Hz` downsampled sensor telemetry, live safety state, bag sync progress, and job console logs.

> **Note:** Per OpenAPI 3.1 / FastAPI `app.openapi()` conventions, `/ws` is documented exclusively in this contract and is intentionally omitted from `paths:` in `contracts/openapi.yaml`.

---

## 1. Endpoint, Authentication & Reconnect Rules

- **URL:** `ws://127.0.0.1:8000/ws?token=<session_token>&client_id=<client_uuid>`
- **Security Checks on Handshake:**
  1. `Origin` header MUST match `http://localhost:5173` or `http://127.0.0.1:5173` (missing/untrusted `Origin` → close with code `4403`).
  2. Query `token` (or `Authorization: Bearer <token>`) MUST match the backend's active per-session random token (mismatch → close with code `4401`).
- **Single Active Control Lease (`controller` vs. `observer`):**
  - At most **one** connected `client_id` holds `control_lease_id` (`role: "controller"`).
  - Additional browser tabs connect with `role: "observer"` (read-only telemetry + E-STOP permitted; drive commands rejected).
  - **Observer Disconnect Isolation:** Closing or refreshing an `observer` tab MUST NOT disarm or interrupt the active `controller` tab.
  - **Controller Disconnect Deadman:** Closing or losing WebSocket connectivity from the active `controller` tab immediately revokes `control_lease_id`, publishes zero velocity `Twist(0, 0, 0)`, and transitions `SafetyCoordinator` to `DISARMED`.
- **Reconnect Invariant:** Every fresh `/ws` connection or reconnection starts in `DISARMED` (or current `ESTOP_LATCHED` / `FAULT_LOCKED` if latched on robot) and **never auto-resumes** motion.

---

## 2. Inbound Frames (Frontend Client → FastAPI Backend)

Every inbound message is a UTF-8 JSON object discriminated by `"type"`.

### 2.1 `lease.claim`
Requests control lease assignment for `client_id`.
```json
{
  "type": "lease.claim",
  "client_id": "tab-8f1c2a",
  "force_takeover": false
}
```

### 2.2 `lease.release`
Voluntarily releases control lease and disarms manual teleop if active.
```json
{
  "type": "lease.release",
  "client_id": "tab-8f1c2a"
}
```

### 2.3 `teleop.cmd`
Sent at `20 Hz` while drive keys are held in `ARMED_MANUAL`, plus one immediate `{ "v": 0.0, "w": 0.0 }` frame upon key release, `window.blur`, `document.visibilitychange`, or unmount. Backend drops any packet whose `control_lease_id` does not match the active owner, whose `session_epoch` is stale, or whose `seq` is not strictly increasing (`seq > last_seq`).
```json
{
  "type": "teleop.cmd",
  "client_id": "tab-8f1c2a",
  "control_lease_id": "lease-0194f0",
  "session_epoch": 3,
  "seq": 142,
  "v": 0.22,
  "w": 0.55,
  "client_mono_ms": 184520.4
}
```

### 2.4 `safety.estop`
Permitted from **any** authenticated tab (`controller` or `observer`) at any time. Immediately latches `ESTOP_LATCHED`.
```json
{
  "type": "safety.estop",
  "client_id": "tab-8f1c2a",
  "reason": "spacebar_shortcut"
}
```

### 2.5 `safety.manual_override`
Requests Safe Handover from `ARMED_AUTONOMOUS` to `ARMED_MANUAL` for the active `control_lease_id` owner (cancels active trial, zeros velocity, increments `session_epoch`, never routes through `ESTOP_LATCHED`).
```json
{
  "type": "safety.manual_override",
  "client_id": "tab-8f1c2a",
  "control_lease_id": "lease-0194f0"
}
```

### 2.6 `ping`
Application-level latency probe.
```json
{
  "type": "ping",
  "client_mono_ms": 184550.0
}
```

---

## 3. Outbound Frames (FastAPI Backend → Frontend Client)

Every outbound message is a UTF-8 JSON object discriminated by `"type"`.

### 3.1 `session.welcome`
Emitted immediately after `/ws` handshake succeeds, and re-emitted on lease ownership changes (`lease.updated`).
```json
{
  "type": "session.welcome",
  "client_id": "tab-8f1c2a",
  "role": "controller",
  "control_lease_id": "lease-0194f0",
  "lease_owner_client_id": "tab-8f1c2a",
  "session_epoch": 3,
  "safety_state": "DISARMED",
  "config_revision": 1
}
```

### 3.2 `safety.state`
Broadcast immediately on every safety state transition, lease change, or config revision update.
```json
{
  "type": "safety.state",
  "safety_state": "ARMED_MANUAL",
  "lease_owner_client_id": "tab-8f1c2a",
  "control_lease_id": "lease-0194f0",
  "session_epoch": 3,
  "active_trial_id": null,
  "generation_id": 0,
  "fault_reason": null,
  "competing_publishers": [],
  "config_revision": 1,
  "stamp_ms": 1765550400123
}
```

### 3.3 `robot.health`
Broadcast at `1–2 Hz` (and immediately on threshold crossing).
```json
{
  "type": "robot.health",
  "connected": true,
  "ssh_connected": true,
  "rosbridge_connected": true,
  "camera_hz": 25.1,
  "camera_age_sec": 0.04,
  "camera_status": "healthy",
  "mem_available_mib": 1520,
  "swap_free_mib": 3910,
  "disk_free_mib": 6120,
  "disk_status": "ok",
  "wifi_ssid": "PTN HTTT",
  "stamp_ms": 1765550400500
}
```
*(`camera_status`: `"healthy"` when `>= 10.0 Hz` and `age <= 1.0 s`; `"warn"` when `5.0 <= hz < 10.0` and `age <= 1.0 s`; `"fault"` when `hz < 5.0` or `age > 1.0 s`.)*

### 3.4 `telemetry.radar`
Downsampled to at most `10 Hz` from `/odom`, `/scan`, and `/waypoint`.
```json
{
  "type": "telemetry.radar",
  "odom": {
    "x": 1.24,
    "y": -0.08,
    "yaw_rad": 0.12,
    "vx": 0.18,
    "wz": 0.03,
    "stamp_sec": 1765550400.11
  },
  "scan": {
    "frame_id": "laser_frame",
    "angle_min": -3.14159,
    "angle_max": 3.14159,
    "angle_increment": 0.01745,
    "range_min": 0.15,
    "range_max": 12.0,
    "ranges": [1.42, 1.44, 1.45],
    "stamp_sec": 1765550400.10
  },
  "waypoint": {
    "dx": 0.165,
    "dy": 0.022,
    "hx": 0.99,
    "hy": 0.14,
    "trial_id": "trial-20261212-01",
    "generation_id": 1,
    "stamp_ms": 1765550400100,
    "expiry_ms": 1765550401100
  },
  "extrinsics": {
    "dx": 0.0,
    "dy": 0.0,
    "yaw_offset_rad": 0.0
  }
}
```

### 3.5 `trial.status`
Broadcast on autonomous runner lifecycle changes (`/jetauto_studio/runner_status`).
```json
{
  "type": "trial.status",
  "trial_id": "trial-20261212-01",
  "profile_id": "vint_short_horizon",
  "runner_state": "READY",
  "generation_id": 1,
  "close_hits": 0,
  "confirm_frames": 2,
  "message": "First fresh ViNT inference completed (512 ms)",
  "stamp_ms": 1765550400200
}
```

### 3.6 `bag.state`
Broadcast whenever a `.bag` recording/transfer session transitions across `RESERVED` → `RECORDING` → `FINALIZING` → `FINALIZED` → `TRANSFERRING` → `VERIFIED` → `CLEANUP_DONE` (or `RECOVERY_NEEDED` / `FAILED`). `session` conforms 1-to-1 to `BagSessionRecord` in `contracts/openapi.yaml`.
```json
{
  "type": "bag.state",
  "session": {
    "session_id": "bag-0194f1",
    "experiment_group": "exp1",
    "filename": "short_01_vint01.bag",
    "preset_id": "short_horizon_rgb_lidar",
    "state": "VERIFIED",
    "robot_path": "/home/jetauto/bags/exp1/short_01_vint01.bag",
    "pc_dest_dir": "C:/Users/nduy1/Desktop/jetauto_bags_copy/exp1",
    "pc_final_path": "C:/Users/nduy1/Desktop/jetauto_bags_copy/exp1/short_01_vint01.bag",
    "remote_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "local_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "size_bytes": 48234496,
    "message_count": 1840,
    "auto_delete_robot_copy": false,
    "remote_deleted": false,
    "error_message": null,
    "created_at": "2026-12-12T14:30:00Z",
    "updated_at": "2026-12-12T14:31:15Z"
  }
}
```

### 3.7 `eval.status`
Broadcast on local `EvalRunner` job progress and completion.
```json
{
  "type": "eval.status",
  "job_id": "eval-20261212-001",
  "job_type": "compare",
  "state": "SUCCEEDED",
  "message": "Metrics and trajectory GIF generated",
  "stamp_ms": 1765550412000
}
```

### 3.8 `console.log`
Line-buffered log output from robot `job_supervisor` or local `EvalRunner`.
```json
{
  "type": "console.log",
  "job_id": "trial-20261212-01",
  "role": "model",
  "stream": "stdout",
  "line": "[vint_short_runner] Ready: context=6, infer_ms=518",
  "stamp_ms": 1765550400210
}
```

### 3.9 `error` & `pong`
```json
{
  "type": "error",
  "code": "LEASE_REQUIRED",
  "message": "Tab does not hold active control_lease_id"
}
```
```json
{
  "type": "pong",
  "client_mono_ms": 184550.0,
  "server_mono_ms": 184551.2
}
```
