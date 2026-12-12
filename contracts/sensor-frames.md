# Frozen Sensor Coordinate Frames & Scientific Metric Contract (`contract_revision = 1`)

This contract specifies the right-handed ROS coordinate frames, 2D radar canvas transformations, LiDAR scan filtering, waypoint meter scaling/expiry, and mandatory verbatim scientific metric labels.

---

## 1. Coordinate Frame Conventions (ROS REP-103 vs. 2D Radar Canvas)

### 1.1 `base_link` (Robot Body Frame — ROS REP-103)
- Origin `(0, 0)`: geometric center of the JetAuto Pro chassis footprint.
- **`+X_base` (meters):** straight ahead through the robot's front nose.
- **`+Y_base` (meters):** straight to the robot's left side.
- **`+Z_base` (meters):** vertically upward; yaw `theta` (`rad`) increases counter-clockwise around `+Z_base`.

### 1.2 2D Canvas Screen Mapping (`RadarCanvas2D`)
For a canvas viewport centered at `(cx, cy)` with scale `px_per_meter`:
- Forward (`+X_base`) points **UP** on screen (`screen_y = cy - x_frame * px_per_meter`).
- Left (`+Y_base`) points **LEFT** on screen (`screen_x = cx - y_frame * px_per_meter`).

### 1.3 Supported Radar Display Modes
1. **Robot-Centric (`base_link` — default for live teleop):**
   - Robot icon is fixed at `(0, 0)` pointing straight up.
   - LiDAR points `(x_b, y_b)` and active waypoint `(dx, dy)` are rendered directly in `base_link`.
2. **Local Start-Odom Frame (`start_odom` — trajectory view aligned with `compare_vint_demo.py`):**
   - Given initial session/trial odometry pose `(x_0, y_0, yaw_0)` and live `/odom` pose `(x, y, yaw)`:
     - `dx_o = x - x_0`, `dy_o = y - y_0`
     - `x_start =  dx_o * cos(yaw_0) + dy_o * sin(yaw_0)`
     - `y_start = -dx_o * sin(yaw_0) + dy_o * cos(yaw_0)`
     - `yaw_start = atan2(sin(yaw - yaw_0), cos(yaw - yaw_0))`
   - Any `base_link` point `(x_b, y_b)` maps into `start_odom` via:
     - `x_s = x_start + x_b * cos(yaw_start) - y_b * sin(yaw_start)`
     - `y_s = y_start + x_b * sin(yaw_start) + y_b * cos(yaw_start)`

---

## 2. LiDAR `/scan` (`sensor_msgs/LaserScan`) Filtering & Extrinsic Transform

### 2.1 Mandatory Beam Sanitization
For every range sample `r = ranges[i]` at beam index `i` (`0 <= i < ranges.length`):
1. Reject immediately if `!Number.isFinite(r)` (drops `NaN`, `+Infinity`, `-Infinity`).
2. Reject immediately if `r < range_min` or `r > range_max` (or `r <= 0`).

### 2.2 Polar-to-`base_link` Extrinsic Projection
Let extrinsic calibration from `laser_frame` to `base_link` be `(dx, dy, yaw_offset_rad)`, sourced from `/tf_static` when available and falling back to verified JetAuto Pro extrinsics (`{ dx: 0.0, dy: 0.0, yaw_offset_rad: 0.0 }` unless overridden by `robot_extrinsics.yaml`):
1. Beam angle in `laser_frame`:
   `alpha_i = angle_min + i * angle_increment`
2. Sensor-local Cartesian coordinates:
   `x_laser = r * cos(alpha_i)`
   `y_laser = r * sin(alpha_i)`
3. Rigid 2D transform into `base_link`:
   `x_base = dx + x_laser * cos(yaw_offset_rad) - y_laser * sin(yaw_offset_rad)`
   `y_base = dy + x_laser * sin(yaw_offset_rad) + y_laser * cos(yaw_offset_rad)`
   (Equivalently, `x_base = dx + r * cos(alpha_i + yaw_offset_rad)`, `y_base = dy + r * sin(alpha_i + yaw_offset_rad)`.)

---

## 3. Predicted `/waypoint` Meter Scaling, Heading & Expiry Contract

1. **Meter Scaling in `base_link`:**
   - ViNT outputs normalized trajectory displacements `[u_x, u_y]` (and optional 4D unit heading `[hx, hy] = [cos(psi), sin(psi)]`).
   - Conversion to metric `base_link` coordinates uses `metric_waypoint_spacing = max_v / frame_rate` (at `max_v = 0.22 m/s`, `frame_rate = 4.0 Hz` → `0.055 m` per normalized unit):
     `dx_m = u_x * (max_v / frame_rate)`
     `dy_m = u_y * (max_v / frame_rate)`
2. **Generation & Monotonic Expiry Envelope:**
   - Every internal waypoint packet carries `(dx, dy, hx, hy, trial_id, generation_id, obs_stamp, expiry_mono)`.
   - `pd_controller_safe.py` drops any packet where `packet.generation_id != expected_gen_id` or `now_mono > packet.expiry_mono`.
3. **2D Radar Freshness Rule (`isWaypointFresh`):**
   - A waypoint with timestamp `waypoint_stamp_ms` is fresh at `now_ms` **if and only if**:
     `now_ms - waypoint_stamp_ms <= lease_ms` (default `lease_ms = 1000` ms, matching `auto_waypoint_lease_ms`).
   - When `now_ms - waypoint_stamp_ms > lease_ms`, the UI MUST fade/hide the waypoint vector immediately so stale pre-stop predictions are never shown as live guidance.

---

## 4. Camera Stream Contract (`web_video_server :8080`)

- Default live preview URL: `http://<robot_host>:8080/stream?topic=/astra_cam/rgb/image_raw&type=mjpeg`
- **Important Distinction:** MJPEG HTTP connection liveness does **not** prove ROS topic freshness (`web_video_server` can hold the last frame or stall when `/astra_cam/rgb/image_raw` freezes at `0 Hz`). Camera health badges and autonomy watchdogs MUST strictly use ROS message rate (`camera_hz >= 5.0 Hz`), message age (`camera_age_sec <= 1.0 s`), and monotonic `header.stamp` advancement from `RosbridgeClient` / robot-side `FreshnessGuard`.

---

## 5. Scientific Evaluation Metric Labels (Mandatory Verbatim Strings)

To prevent misreporting odometry-aligned proxy metrics or sensor-origin LiDAR ranges as true obstacle-free global paths or footprint-adjusted clearance in research reports, `EvalRunner` documentation and `EvalPage` MUST render these exact labels verbatim:

| Metric JSON Key (`<stem>_metrics.json`) | Mandatory Verbatim UI Label | Scientific Caveat / Subtitle |
| :--- | :--- | :--- |
| `spl_ref` | `Proxy SPL (Odom-aligned Ref)` | Assumes shared start pose `(x0, y0, yaw0)` and reflects wheel/visual odometry drift; not global shortest collision-free geodesic SPL. |
| `spl_euclid` | `Proxy SPL (Odom-aligned Euclid)` | Euclidean start-to-goal baseline in start-aligned odometry frame; ignores obstacle topology. |
| `min_clearance_m` | `Min Raw LiDAR Range (sensor-origin, unadjusted for footprint)` | Raw minimum valid `/scan` beam range measured from `laser_frame` origin without subtracting chassis half-width/length footprint. |
