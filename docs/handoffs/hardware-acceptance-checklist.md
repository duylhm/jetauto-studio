# Tier 3 Live Hardware Fault-Injection Acceptance Checklist (`JetAuto Pro` — Jetson Nano 4GB / ROS1 Melodic)

> **Mandatory Safety Rule (`AGENTS.md` & `contracts/safety-invariants.md`):**
> **Tests 1–6 MUST be executed on a rigid bench stand with all four Mecanum wheels elevated off the ground (`>= 3 cm` clearance) BEFORE placing the robot on the lab floor for Test 7.**
> Keep one hand within reach of the physical JetAuto Pro chassis power switch at all times. Milestone 3 (Warm-GPU Daemon & Long-Horizon autonomy) MUST NOT be enabled on live hardware until all 7 rows below are signed `PASS`.

---

## Pre-Flight Deployment & Verification Prerequisites

- [ ] Local PC verification gate passed: `pwsh -NoProfile -File scripts\verify_all.ps1` exited `0`.
- [ ] Robot agent deployed ONLY by `orchestrator`:
  ```powershell
  pwsh -NoProfile -File robot_side\deploy_to_robot.ps1 -RobotHost <ROBOT_IP> -RobotUser jetauto
  ```
  Confirm `~/jetauto_studio_agent/deploy_manifest.json` exists and `/usr/bin/python3 -m py_compile` passed on all `robot_side/*.py` files.
- [ ] Robot `ROS_MASTER_URI=http://127.0.0.1:11311`, `ROS_HOSTNAME=127.0.0.1`, `rosbridge_websocket` (`:9090`), and `web_video_server` (`:8080`) active; `/JETAUTO_SAFETY_GATE` running under `/usr/bin/python3`.
- [ ] Robot free disk `>= 2560 MiB` and `MemAvailable >= 900 MiB` (`cat /proc/meminfo`).

---

## Mandatory 7-Point Fault-Injection Sign-Off Sheet

| # | Test Scenario | Setup & Exact Injection Procedure | Mandatory Acceptance Criteria | Measured Value | Pass / Fail | Tester & Date |
| :- | :--- | :--- | :--- | :--- | :---: | :--- |
| **1** | **Physical Power Switch / Emergency Lift & MCU Idle Timeout (Bench, Wheels Up)** | 1. Place robot on bench stand (wheels elevated).<br>2. Verify chassis power switch cutoff & two-hand emergency lift access.<br>3. Publish a single `/jetauto_controller/cmd_vel` pulse (`linear.x=0.10`) with `/JETAUTO_SAFETY_GATE` stopped, then stop publishing and measure with stopwatch/high-fps phone video how long the STM32 MCU keeps spinning wheels without new `cmd_vel` packets. | - Physical power cutoff stops wheels instantaneously.<br>- True STM32 MCU idle timeout recorded (`ms` or `INF` if MCU latches last velocity — proving why `/JETAUTO_SAFETY_GATE`'s active `20 Hz` zero-`Twist` publisher is required). | `MCU timeout = ____ ms` | `[ ] PASS`<br>`[ ] FAIL` | |
| **2** | **Competing `/jetauto_controller/cmd_vel` Publisher Rejection (Bench, Wheels Up)** | 1. On robot SSH terminal, run:<br>`rostopic pub -r 5 /jetauto_controller/cmd_vel geometry_msgs/Twist "{}"`<br>2. In JetAuto Lab Studio (`Live Control`), click **Arm Manual**.<br>3. In `Models & Profiles`, click **Launch** on `vint_short_horizon`. | - Studio **refuses** both `ARM_MANUAL` and `ARM_AUTONOMOUS` (`HTTP 409`).<br>- UI displays offending ROS node name (e.g., `/rostopic_...`).<br>- Safety state remains `DISARMED` (`0.0 m/s`). | `Offending node shown: ________` | `[ ] PASS`<br>`[ ] FAIL` | |
| **3** | **Wi-Fi Disconnect While Driving on Bench (`<= 300 ms` Lease Stop & Reconnect `DISARMED`)** | 1. Stop competing publisher; **Arm Manual** on bench.<br>2. Hold `W` (`v = +0.22 m/s`) so elevated wheels spin steadily.<br>3. While still holding `W`, toggle Windows Wi-Fi **OFF** (or unplug AP).<br>4. Observe wheel stop latency; release `W` and toggle Wi-Fi **ON** to allow SSH + `rosbridge` auto-reconnect. | - Robot `motion_safety_gate.py` expires `teleop_lease_ms = 250 ms` and stops wheels in **`<= 300 ms`**.<br>- Robot transitions to `DISARMED` emitting `20 Hz` zero `Twist` (`linear.y = 0.0`).<br>- Upon Wi-Fi reconnect, Studio & robot remain **`DISARMED`** (zero auto-resume). | `Stop latency = ____ ms` | `[ ] PASS`<br>`[ ] FAIL` | |
| **4** | **FastAPI Backend Process Kill (`Stop-Process`) While Driving (Bench, Wheels Up)** | 1. Reconnect and **Arm Manual**; hold `W` so wheels spin.<br>2. From a second Windows PowerShell terminal, kill the Python backend abruptly:<br>`Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%run_backend.py%'" \| ForEach-Object { Stop-Process -Id $_.ProcessId -Force }` | - Robot `motion_safety_gate.py` zeroes `/jetauto_controller/cmd_vel` and stops wheels in **`<= 300 ms`** despite sudden TCP/SSH loss.<br>- Restarting `scripts\start.ps1` boots into `DISARMED` and marks any interrupted jobs/bags `RECOVERY_NEEDED`. | `Stop latency = ____ ms` | `[ ] PASS`<br>`[ ] FAIL` | |
| **5** | **Browser `Alt+Tab` Blur & Tab Close While Holding `W+A` (Bench, Wheels Up)** | 1. **Arm Manual**; hold **`W + A`** simultaneously (`v > 0, w > 0` diagonal turn confirmed on 2D Radar & wheels).<br>2. Press **`Alt+Tab`** to focus another Windows app while keeping `W+A` physically depressed.<br>3. Refocus browser, re-press `W+A`, then press **`Ctrl+W`** (close browser tab) while holding `W+A`. | - On `Alt+Tab` (`window.blur`), `teleopController` immediately sends `{v: 0, w: 0}`, clears held keys, and stops heartbeat frames -> instant wheel stop.<br>- Returning focus while still holding `W+A` does **not** resume motion until fresh key press (or re-arm if lease expired).<br>- Closing tab releases control lease and disarms within `<= 300 ms`. | `Blur stop = ____ ms`<br>`Tab close = ____ ms` | `[ ] PASS`<br>`[ ] FAIL` | |
| **6** | **Astra RGB Camera Freeze / Unplug Mid-Autonomous Trial (Bench, Wheels Up)** | 1. Capture goal image and launch `vint_short_horizon` (`ARMED_AUTONOMOUS` reached after real `READY` ACK).<br>2. While autonomous waypoints are actively driving the elevated wheels, pause `/astra_cam` (`kill -STOP $(pgrep -f orbbec_camera_node)`) or unplug Astra USB cable.<br>3. Wait `2 s`, then resume (`kill -CONT ...`) or replug Astra USB. | - Post-inference freshness guard in `vint_short_runner.py` drops any in-flight stale prediction.<br>- Within `<= 1.0 s` (`camera_max_age_sec`), `/JETAUTO_SAFETY_GATE` transitions `ARMED_AUTONOMOUS -> FAULT_LOCKED` and brakes wheels to `0.0`.<br>- Resuming/replugging camera does **NOT** auto-resume motion; requires two-step **Clear Latch** (`FAULT_LOCKED -> DISARMED`) + fresh launch. | `Fault lock latency = ____ ms` | `[ ] PASS`<br>`[ ] FAIL` | |
| **7** | **Floor Stopping Distance at `0.22 m/s` & `rosbag record` Survival Under E-STOP (Lab Floor)** | 1. Place robot on clear flat lab floor (`>= 2.5 m` obstacle-free lane) with tape markers.<br>2. Start `.bag` recording (`short_horizon_rgb_lidar`) in `Bags & Sync` (or launch `vint_short_horizon` with recording enabled).<br>3. Drive straight forward at full `max_v = 0.22 m/s` and hit **`Spacebar` (E-STOP)** as the front bumper crosses the reference tape line.<br>4. Measure physical stopping distance (`cm`) and click **Stop & Sync** on the `.bag` session. | - Physical floor stopping distance from E-STOP keypress is within the `15–25 cm` lab safety budget (`<= 25 cm`).<br>- Safety state latches `ESTOP_LATCHED`.<br>- `rosbag record` receives `SIGINT` only (never `SIGKILL`), closes `.bag` cleanly with **zero `.bag.active` left behind**, passes SHA-256 + `rosbags` index verification (`VERIFIED`), and opens cleanly in `EvalPage`. | `Stopping dist = ____ cm`<br>`.bag.active absent = YES/NO` | `[ ] PASS`<br>`[ ] FAIL` | |

---

## Final Tier 3 Sign-Off

- **All 7 Hardware Fault-Injection Checks Passed:** `[ ] YES` / `[ ] NO`
- **Approved for Live Short-Horizon ViNT Lab Operation & Milestone 3 Planning:**
  - Operator Signature / Name: `____________________________`
  - Date (`YYYY-MM-DD`): `____________________________`
  - Robot `deploy_manifest.json` Git Commit SHA: `____________________________`
