# JetAuto Lab Studio — System Architecture & Codex Multi-Agent Design Doc (v2)

**Date:** 2026-12-12  
**Target Repository:** `C:\Users\nduy1\Desktop\jetauto-studio` *(chỉ khởi tạo sau khi Design Doc được duyệt)*  
**Status:** v2 — Đã tiếp thu đầy đủ review độc lập từ Codex (`codex-cli 0.174.0-alpha.17`, `gpt-6.1-sol`, `reasoning_effort=high`), chờ duyệt trước khi chạy `writing-plans`.

---

## 1. Mục tiêu & Lý do (Intent & Why)

Vận hành thực tế robot **Hiwonder JetAuto Pro** (Jetson Nano 4GB, Ubuntu 18.04, ROS1 Melodic) cho nghiên cứu điều hướng thị giác (ViNT và các policy tự viết sau này) hiện đang tốn công và tiềm ẩn rủi ro phần cứng: phải mở 3–4 cửa sổ SSH cùng lúc, nhớ thứ tự `Ctrl+C`, chịu rủi ro bánh xe trôi tự do khi mất lệnh dừng, camera Astra Pro treo im ở `0 Hz`, chờ ~116 giây CUDA warm-up sau mỗi lần khởi động lại model, lái SSH chỉ nhận 1 phím, và tự `scp`/chạy script chấm điểm thủ công.

**JetAuto Lab Studio** là công cụ vận hành lab nội bộ trên Windows giúp điều khiển, nạp/chạy model, ghi/đồng bộ `.bag` và đánh giá định lượng **nhanh – an toàn phần cứng – dễ mở rộng – dễ bảo trì**, không cần cài ROS lên Windows và không làm quá tải Jetson Nano 4GB. Dự án đi kèm kiến trúc **Codex Multi-Agent Orchestrator** chuẩn hóa theo đúng runtime `codex-cli 0.174.0-alpha.17` / Codex Desktop App với phân vai rõ ràng và cơ chế kiểm soát phạm vi sửa đổi thực tế.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
1. **An toàn phần cứng đặt tại robot (Safety-First):** Mọi lệnh di chuyển đều qua **Robot-Side Motion Safety Gate** độc lập với inference, có monotonic command lease, clamp tốc độ ở envelope đã kiểm chứng và E-STOP latch ngay trên Jetson Nano — dừng được xe kể cả khi Windows crash, trình duyệt treo hoặc rớt Wi-Fi.
2. **Thao tác lab tập trung trên 1 cửa sổ Windows:** Xem trực tiếp camera Astra Pro (`:8080`), radar 2D (`/odom` + `/scan` + `/waypoint`), lái đa phím mượt (`W+A`, `W+D`) với deadman switch, theo dõi sức khỏe robot (`Camera Hz`, `MemAvailable`, `Swap pressure`, `Disk`, `Wi-Fi SSID`).
3. **Mở rộng model/script qua Profile DSL v1 (`profiles/*.yaml`):** Hỗ trợ họ ViNT (`vint.pth`, `gnm`, bản fine-tune) và các policy/script tự viết sau này (LiDAR+RGB-D fusion, NoMaD, ROS node tùy chỉnh) thông qua khai báo YAML versioned, tách bạch adapter và UI widgets đã chuẩn hóa.
4. **Tùy chọn Warm-GPU Daemon (tách biệt vòng đời daemon & trial):** Giữ model ViNT nóng trên GPU giữa các lượt thử liên tiếp để tránh lặp lại ~116 giây warm-up mà không đánh đổi an toàn E-STOP hay tạo hai bản sao logic suy luận.
5. **Pipeline `.bag` bền vững & Chấm điểm tích hợp:** Ghi đúng đường dẫn tuyệt đối `-O`, đặt tên không trùng nguyên tử, dừng `SIGINT`, xác thực SHA-256 + khả năng đọc index trước khi dọn đĩa robot, và chạy [compare_vint_demo.py](file:///C:/Users/nduy1/Desktop/jetauto_bags_copy/compare_vint_demo.py) / [extract_jetauto_bag.py](file:///C:/Users/nduy1/Desktop/jetauto_bags_copy/extract_jetauto_bag.py) trong thư mục job cô lập.
6. **Codex Multi-Agent Orchestrator thực chiến:** 5 vai trò gọn gàng cho v1, phân nhánh worktree tách biệt, kiểm tra diff-scope tự động và cổng QA tách riêng mock/integration/hardware acceptance.

### Non-Goals
- Không cài ROS1 lên Windows; không xây cloud server, multi-user auth, hay giao diện trình diễn cầu kỳ.
- Không huấn luyện neural network ngay trong app; không đóng gói Tauri/Electron `.exe` ở v1.
- Không tự sửa firmware MCU hay `hw_wifi.py` trong v1.
- **Không cam kết "zero UI changes cho mọi loại cảm biến tương lai":** lời hứa không sửa code UI chỉ áp dụng cho các workflow dùng **bộ widget tham số & artifact đã công bố trong Profile DSL v1**; các bộ hiển thị cảm biến mới (vd. 3D pointcloud, overlay LiDAR-Depth đặc thù) đi qua **Frontend Panel Extension Registry**.

### Anti-Goals (Thất bại ngay cả khi app vẫn chạy)
- Mất Wi-Fi, crash FastAPI, đóng/mất focus tab trình duyệt hoặc bấm E-STOP mà robot vẫn tiếp tục lăn bánh.
- Có hơn 1 node cùng publish vào `/jetauto_controller/cmd_vel` gây tranh chấp lệnh điều khiển.
- Khởi chạy hoặc duy trì tự hành khi camera Astra Pro bị treo (`0 Hz` hoặc timestamp không tăng), hoặc phát waypoint từ dữ liệu cũ sau inference dài.
- Ghi đè `.bag`, kill `rosbag record` bằng `SIGKILL`, hoặc xóa `.bag` trên robot khi chưa verify SHA-256 + đọc thử được index.
- Báo cáo số liệu nghiên cứu sai bản chất (nhầm proxy SPL thành shortest collision-free path hoặc nhầm raw LiDAR range thành collision margin đã trừ kích thước xe).
- Agent Codex sửa chéo phạm vi thư mục hoặc bỏ qua cổng an toàn P0.

---

## 3. Ràng buộc Môi trường & Hạ tầng (Verified Constraints)

| Thành phần | Ràng buộc đã xác minh | Hợp đồng triển khai bắt buộc |
| :--- | :--- | :--- |
| **JetAuto Pro (Robot)** | Jetson Nano 4GB (`aarch64`), Ubuntu 18.04, JetPack 4.6.4, CUDA 10.2, ROS1 Melodic (`ROS_PYTHON_VERSION=2` mặc định hệ thống, nhưng stack ViNT đã cấu hình sẵn trên **Python 3.6.9** với `torch 1.10.0a0`, `cv2 4.5.5`, `rospy`). `~6.27 GB` disk trống, `~1.79 GB` RAM trống + `~3.93 GB` ZRAM/Swap. Shell mặc định `zsh`. | **Không nâng cấp Python hệ thống robot.** Mọi code `robot_side/` viết chuẩn Python **3.6.9**, kiểm chứng biên dịch & import bằng **Python 3.6 thực** (không dùng `ast.parse` trên Py3.14 vì chỉ hỗ trợ `>= 3.7`). Mọi lệnh chạy qua wrapper có `env` cố định (`LD_PRELOAD=/usr/lib/aarch64-linux-gnu/libgomp.so.1`, `MPLCONFIGDIR=/tmp/mpl_cache`, `ROS_MASTER_URI=http://127.0.0.1:11311`, `ROS_HOSTNAME=127.0.0.1`, `PYTHONUNBUFFERED=1`), không sinh lệnh kiểu `bash -lc "...{input}..."`. |
| **Cổng sẵn có trên Robot** | `web_video_server` (`:8080`), `rosbridge_websocket` (`:9090`), SSH/SFTP (`:22`), `start_app_node.service`. | Truy cập `:9090` qua **SSH Local Port-Forward Tunnel** (`127.0.0.1:<local_port> -> robot 127.0.0.1:9090`) làm mặc định để ngăn client lạ trong LAN gửi thẳng lệnh ROS và vượt tường lửa hotspot; yêu cầu kiểm soát firewall/bind trên robot. |
| **Windows PC (Host)** | Windows + PowerShell (`pwsh`), `git 2.51.2`, OpenSSH `9.5p2`, `node v26.13.0`, `pnpm 11.25.0`, **Python `3.14.8`** (có sẵn `websockets`, `rosbags`, `cv2`, `matplotlib`, `PIL`, `numpy`, `yaml`). | Milestone 0 bắt buộc chạy **clean-venv installation & import proof** cho `fastapi`, `uvicorn`, `pydantic`, SSH/SFTP library (`asyncssh`/`paramiko` hoặc OpenSSH adapter đáp ứng đủ hợp đồng lifecycle/cancellation) và chạy thử `compare_vint_demo.py` / `extract_jetauto_bag.py` trong venv mới. |
| **Codex Runtime** | Codex Desktop App (`gpt-6.1-sol`) + `codex-cli 0.174.0-alpha.17`. | Dùng canonical config key đã kiểm chứng đúng tag `0.174.0-alpha.17` (xem Mục 6), kiểm chứng bằng `--strict-config` + smoke test discovery/spawn. |

---

## 4. Các Hướng Kiến trúc Đã Cân nhắc & Lựa chọn

| Hướng | Tóm tắt | Đánh đổi | Quyết định |
| :--- | :--- | :--- | :--- |
| **1. React/Vite (TS strict) + FastAPI (Python)** | Local Web App (`localhost:5173` ↔ `127.0.0.1:8000`) | Quản lý 2 thư mục `frontend/` & `backend/`, cài `pnpm`+`pip` 1 lần. Tách bạch rõ hợp đồng, Canvas 2D mượt, giữ đa phím `keydown/keyup` chuẩn, tái sử dụng trực tiếp script Python `rosbags` và có đường lên Tauri/Electron sau này. | **Đã chọn** |
| **2. NiceGUI (100% Python)** | 1 ngôn ngữ Python cho cả UI & Backend | Dựng nhanh ban đầu nhưng Canvas LiDAR 2D real-time và đa phím hold-to-drive phải nhúng JS thủ công, khó bảo trì về lâu dài. | Loại |
| **3. PySide6 (Qt6 Desktop)** | Cửa sổ desktop gốc | Rủi ro wheel Qt6 trên Python 3.14.8, code UI dài dòng khi xây dynamic form & stream async. | Loại |
| **4. Streamlit / Gradio** | Rerun UI | Không phù hợp teleop đa phím real-time và quản lý daemon dài hạn. | Loại sớm |

---

## 5. Kiến trúc Hệ thống: JetAuto Lab Studio

### 5.1 Topology Kết nối & Bảo mật Cục bộ

```text
+---------------------------------------------------------------------------------+
| Windows PC (127.0.0.1 ONLY — Single Backend Process + Lockfile, --workers 1)    |
|                                                                                 |
|  [React + Vite UI :5173]  <-- REST (/api/*) + 1 Local WS (/ws) + Session Token  |
|    - Single Active Control Lease (1 tab điều khiển; tab phụ chỉ ở chế độ xem)    |
|    - Clear keys on blur / visibilitychange / disconnect / page-switch           |
|                             |                                                   |
|                [FastAPI Backend :8000] (Host/Origin allowlist + Bearer Token)   |
|                 |- SafetyCoordinator & ControlLeaseManager                      |
|                 |- RosbridgeClient  ----(SSH Tunnel :22 -> 127.0.0.1:9090)---+  |
|                 |- SupervisorClient ----(SSH/SFTP :22)-----------------------+  |
|                 |- ProfileRegistry (DSL v1 JSON Schema)                      |  |
|                 |- BagSessionManager (SQLite state machine + SHA-256 sync)   |  |
|                 |- EvalRunner (isolated per-job dir + run_manifest.json)     |  |
|                 |- LocalSystem (Windows Folder Picker — chạy off-event-loop) |  |
+---------------------------------------+--------------------------------------+--+
                                        | Wi-Fi (PTN HTTT / duy / AP)          |
                             [:8080 MJPEG preview]                     [:22 SSH/SFTP]
                                        |                                      |
+---------------------------------------v--------------------------------------v--+
| Hiwonder JetAuto Pro (Jetson Nano 4GB, Ubuntu 18.04, ROS1 Melodic, Py 3.6.9)    |
|                                                                                 |
|  [robot_side/motion_safety_gate.py]  <--- SINGLE EXCLUSIVE PUBLISHER            |
|     - Sub: /jetauto_studio/cmd_vel_teleop  (v, w, session_epoch, seq, lease)    |
|     - Sub: /jetauto_studio/cmd_vel_auto    (v, w, trial_id, gen_id, obs_stamp)  |
|     - Sub: /jetauto_studio/safety_cmd      (arm/disarm/estop/reset/config_rev)  |
|     - Pub: /jetauto_controller/cmd_vel     (CHỈ GATE ĐƯỢC PHÁT VÀO TOPIC NÀY!)  |
|     - Pub: /jetauto_studio/safety_state    (state, lease_owner, estop, rev)     |
|                                                                                 |
|  [robot_side/job_supervisor.py]  (PGID isolation, boot_id + start_time, logs)   |
|     - Manages: pd_controller_safe.py, navigate_short.py / warm_vint_runner.py   |
|     - Manages: rosbag record (PGID riêng, CHỈ SIGINT, không bị E-STOP SIGKILL)  |
+---------------------------------------------------------------------------------+
```

**Bảo vệ truy cập (P1 Security Fix):**
- Backend chỉ bind `127.0.0.1:8000`, dùng OS lockfile khóa **duy nhất 1 instance** (cấm chạy `--workers > 1` hoặc `--reload` khi vận hành lab).
- Tất cả REST mutation API và `/ws` bắt buộc kiểm tra **Host/Origin allowlist** (`localhost:5173`, `127.0.0.1:5173`) + **per-session random Bearer token** sinh lúc khởi chạy `start.ps1` (ngăn tab web bất kỳ trên trình duyệt gọi lén `localhost:8000`).
- Các tác vụ blocking (Windows Folder Picker, SFTP, SSH I/O, Eval subprocess) chạy trên worker thread/process riêng — **tuyệt đối không chặn asyncio safety event loop**.

### 5.2 Kiến trúc An toàn Phần cứng 3 Lớp (Thay thế "Guaranteed E-STOP" ở v1)

> [!CAUTION]
> Phần mềm trên PC (và ngay cả tiến trình Python trên Jetson Nano) **không thể** bảo đảm dừng tuyệt đối nếu chính kernel Jetson treo cứng. Do đó v2 thay tuyên bố "guaranteed E-STOP" bằng kiến trúc **Defense-in-Depth 3 lớp** với giới hạn bảo đảm minh bạch:

1. **Lớp 1 — Physical Stop & Chassis/MCU Timeout (Bắt buộc xác minh ở Milestone 1):**
   - Quy trình dừng vật lý (công tắc nguồn/cơ cấu nhấc bánh thử bench) đã test trước lần chạy mặt đất đầu tiên.
   - Đo thực tế xem board điều khiển động cơ/MCU của JetAuto Pro có tự dừng khi `/jetauto_odom_publisher` ngừng nhận lệnh không và thời gian trễ dừng vật lý là bao nhiêu.
2. **Lớp 2 — Robot-Side Motion Safety Gate (`robot_side/motion_safety_gate.py`, Pure Python 3.6, ZERO Torch/GPU):**
   - **Single Exclusive Publisher:** Là node **duy nhất** được publish `/jetauto_controller/cmd_vel`. Trước khi cho phép chuyển sang `ARMED_*`, Gate kiểm tra `rosmaster` (`rosgraph.Master`) để chắc chắn không còn publisher cạnh tranh nào khác (vd. app Hiwonder, `pd_controller.py` bản cũ, node teleop rời) đang gắn vào `/jetauto_controller/cmd_vel`; nếu phát hiện publisher lạ → từ chối arm và báo lỗi rõ tên node.
   - **Monotonic Lease & Clamp tại robot:** Chạy vòng lặp `20 Hz` bằng `time.monotonic()`. Ép cứng `linear.y = 0.0`, clamp `v ∈ [-max_v, max_v]`, `w ∈ [-max_w, max_w]` theo envelope đã xác minh. Khi lease hết hạn (do mất Wi-Fi, FastAPI crash, hoặc inference quá hạn), Gate lập tức phát `Twist(0, 0)` và chuyển về `DISARMED`.
   - **E-STOP Latch tại robot:** Nhận lệnh E-STOP → **chặn actuator về `Twist(0, 0)` ngay lập tức ở tick kế tiếp (<= 50 ms) TRƯỚC KHI** supervisor dừng bất kỳ tiến trình nào. E-STOP giữ trạng thái `ESTOP_LATCHED` cho tới khi người dùng gửi lệnh `CLEAR_ESTOP` tường minh (và xác nhận không còn phím nào đang giữ).
   - **Runtime Sensor Watchdog liên tục:** Trong khi `ARMED_AUTONOMOUS`, kiểm tra liên tục: (a) publisher cảm biến còn sống, (b) gói tin mới đến đúng hạn, và (c) **`header.stamp` tăng đơn điệu** (tránh bẫy node sống nhưng ảnh/timestamp đứng yên!).
   - **Post-Inference Freshness & Generation Token:** Runner (`navigate_short.py` bản tích hợp / `warm_vint_runner.py`) kiểm tra tuổi ảnh **cả trước VÀ sau khi inference xong**; mọi waypoint nội bộ mang kèm `(trial_id, generation_id, obs_stamp, expiry_mono)`. `pd_controller_safe.py` và Gate từ chối ngay gói tin quá hạn hoặc lệch `generation_id` từ lượt cũ!
3. **Lớp 3 — PC Safety Coordinator & UI:**
   - **Control Lease 1 tab:** Chỉ 1 trình duyệt tab giữ `control_lease_id`; tab mở thêm tự động ở chế độ Observer (đóng tab Observer không tác động trạng thái lái).
   - **Browser Key Hygiene:** Xóa ngay trạng thái phím đang giữ khi xảy ra `blur`, `visibilitychange`, WS disconnect, hoặc đổi trang; gửi `session_epoch` + `seq` tăng dần; sau reconnect luôn bỏ toàn bộ command cũ và giữ `DISARMED`.
   - **Best-Effort Secondary Fallback:** Khi `rosbridge` rớt, Backend vẫn gọi SSH `rostopic pub -1` nhưng chỉ coi là lớp dự phòng bổ trợ — lớp bảo vệ chính khi đứt mạng là **lease expiry tại Lớp 2**.

#### Bảng Chuyển Trạng thái An toàn (Authoritative State Transition Table)

| Trạng thái hiện tại | Sự kiện | Điều kiện (Guard) | Trạng thái mới | Hành động bắt buộc |
| :--- | :--- | :--- | :--- | :--- |
| *(Boot / Reconnect)* | Khởi động hoặc nối lại WS/SSH | Luôn luôn | `DISARMED` | Phát `Twist(0,0)`, **không bao giờ auto-resume**, đồng bộ lại trạng thái thực từ robot. |
| `DISARMED` | `ARM_MANUAL` | Không có publisher lạ trên `cmd_vel`, không lỗi phần cứng, tab có `control_lease` | `ARMED_MANUAL` | Cấp `manual_lease`, bật monotonic timer `250 ms`. |
| `DISARMED` | `ARM_AUTONOMOUS` | Preflight pass + model đạt **Real Readiness** (`trial_id`, `generation_id`, đã infer thành công >= 1 frame tươi) + sensor watchdog xanh | `ARMED_AUTONOMOUS` | Cấp `auto_lease`, mở cổng `/jetauto_studio/cmd_vel_auto`. |
| `ARMED_MANUAL` | Hết lease (`>250 ms`) / nhả phím / tab blur / mất Wi-Fi | — | `DISARMED` | Gate phát `Twist(0,0)` ngay lập tức, thu hồi `manual_lease`. |
| `ARMED_AUTONOMOUS` | `SOFT_STOP` hoặc `GOAL_REACHED` | `reached_goal` xác nhận đủ `confirm_frames` | `DISARMED` | Gate phát `Twist(0,0)`, hủy active trial (giữ warm daemon nếu có), dừng `pd_controller`. |
| `ARMED_AUTONOMOUS` | `MANUAL_OVERRIDE` (bấm phím lái khi đang tự hành) | Theo cấu hình mặc định: **Safe Handover** | `DISARMED` → (bấm lại để `ARM_MANUAL`) *(hoặc chuyển `ARMED_MANUAL` sau ACK disarmed)* | **1.** Thu hồi `auto_lease` & hủy trial; **2.** Xác nhận `Twist(0,0)` + `DISARMED`; **3.** Chỉ cấp `manual_lease` sau khi autonomy đã ngừng hẳn (**không** đi qua `ESTOP_LATCHED` để tránh mâu thuẫn với quy tắc clear E-STOP). |
| `ARMED_AUTONOMOUS` | Lỗi sensor watchdog / inference timeout / recorder lỗi khi `recording_policy=required` | — | `FAULT_LOCKED` | Gate phát `Twist(0,0)` ngay, hủy trial, ghi lý do lỗi vào manifest. Phục hồi sensor **không tự resume**. |
| *(Bất kỳ trạng thái nào)* | **`ESTOP`** (nút đỏ / `Space` / API) | Luôn cho phép | `ESTOP_LATCHED` | **1.** Gate khóa cứng `Twist(0,0)` trước; **2.** Dừng controller & hủy active trial (giữ warm GPU trừ khi fault); **3.** Gửi `SIGINT` mềm cho `rosbag record` (KHÔNG `SIGKILL`). |
| `ESTOP_LATCHED` / `FAULT_LOCKED` | `CLEAR_FAULT` / `CLEAR_ESTOP` | Người dùng xác nhận tường minh + không còn phím lái đang giữ + nguyên nhân lỗi đã hết | `DISARMED` | Xóa latch; robot vẫn đứng yên ở `DISARMED` chờ lệnh arm mới. |
| `ARMED_*` | `RESTART_ROS_SERVICE` (`start_app_node`) | — | **TỪ CHỐI** | Cấm khởi động lại camera/ROS service khi đang `ARMED_*`; bắt buộc về `DISARMED` hoặc `ESTOP_LATCHED` trước. |

#### Bảng Ngưỡng Tác động & Quỹ Quãng đường Dừng (Single Source of Truth)

Mọi component (Preflight, Profile, Gate, UI) đọc chung 1 bảng hằng số phiên bản hóa (`config_revision`), loại bỏ hoàn toàn sai lệch ngưỡng giữa các tầng:

| Tham số | Giá trị mặc định (Verified) | Giới hạn cứng / Quy tắc | Cơ sở kỹ thuật & Stopping Budget |
| :--- | :--- | :--- | :--- |
| `max_v` | `0.22 m/s` | Khóa trần mặc định **`0.22 m/s`** (thay đổi cần quy trình calibration riêng khi `DISARMED`) | Envelope đã xác minh trên JetAuto Pro 4.8 kg (`robot.yaml`). |
| `max_w` | `0.55 rad/s` | Khóa trần mặc định **`0.55 rad/s`** | Envelope đã xác minh trên JetAuto Pro (`robot.yaml`). |
| `frame_rate` | `4 Hz` | Chỉ đổi khi `DISARMED` + atomic write + runtime ACK | Ảnh hưởng trực tiếp `DT = 1/frame_rate` và scaling waypoint `MAX_V / RATE`. |
| `gate_loop_hz` | `20 Hz` (`50 ms`) | Cố định | Độ phân giải thu hồi lệnh tại robot `<= 50 ms`. |
| `teleop_send_hz` / `teleop_lease_ms` | `20 Hz` / `250 ms` | End-to-end stop budget đo thực tế ở Milestone 1 | Ở `0.22 m/s`, `250 ms` lease + `50 ms` gate tick = `~6.6 cm` trôi trước khi phát lệnh phanh `0.0`. |
| `auto_waypoint_lease_ms` | **`1000 ms`** *(hiệu chỉnh bằng đo thực tế; không tự nâng lên 2000 ms!)* | Công thức: `measured_p95_infer_ms + 300 ms`, trần cứng `1200 ms` | Với ViNT `~520 ms`, `1000 ms` tương đương `~0.22 m` coast budget (so với `0.44 m` nguy hiểm nếu đặt `2000 ms`). |
| `camera_min_hz` (Preflight & Runtime) | `5.0 Hz` (cảnh báo `< 10 Hz`, ngắt fault nếu `age > 1.0 s` hoặc `stamp` đứng yên `> 1.0 s`) | Thống nhất 1 giá trị cho Preflight, Runtime Watchdog và UI badge | Camera Astra Pro chạy thực tế `~25 Hz`; ngưỡng `1.0 s` phát hiện treo nhanh trước khi phát nhiều waypoint mù. |
| `robot_disk_block_mb` / `warn_mb` | Block **`< 1536 MiB`**, Warn **`< 2560 MiB`**, Auto-stop recorder tại **`1280 MiB`** | Đồng bộ với ROS Melodic `rosbag` mặc định (`min_space = 1024 MiB`, buffer `256 MiB`) | Tránh lệch ngưỡng gây `rosbag` tự chết giữa chừng; cộng thêm kiểm tra dung lượng cho file upload `.part` + `.bak`. |
| `robot_mem_available_min_mb` | Block launch GPU **`< 900 MiB MemAvailable`** *(hoặc swap thrashing)* | **Không cộng ZRAM/Swap vào RAM trống cho CUDA** | ZRAM tiêu thụ RAM vật lý trên Jetson Nano 4GB. |

### 5.3 Process Supervisor trên Robot (`robot_side/job_supervisor.py`)

Thay cho file `.pid` rời rạc và `kill -0` ở v1:
- **Kiến trúc:** Một tiến trình Python 3.6 nhẹ (`job_supervisor.py`, khởi chạy on-demand hoặc systemd user service, expose Unix socket / JSON CLI nội bộ qua SSH).
- **Quản lý định danh tiến trình chuẩn:** Khởi chạy từng process bằng `subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True, stdin=DEVNULL)` (**không PTY**, **không shell string interpolation**). Lưu bền vững metadata trên đĩa robot (`~/.jetauto_studio/jobs/<job_id>.json`): `job_id`, `role`, `pid`, `pgid`, `boot_id` (`/proc/sys/kernel/random/boot_id`), `proc_start_ticks` (trường 22 của `/proc/<pid>/stat`), `argv`, `exit_code`, `log_path`.
- **Reconnect Reconciliation:** Khi Windows nối lại SSH, Backend truy vấn supervisor đối chiếu `(boot_id, pid, proc_start_ticks)` để nhận diện đúng tiến trình đang sống — **không bao giờ kill nhầm PID bị hệ điều hành tái sử dụng**.
- **Rollback khi khởi chạy nhiều tiến trình thất bại một phần:** Nếu process B (`pd_controller_safe`) fail hoặc process A quá hạn readiness timeout, supervisor tự thu hồi sạch toàn bộ các process đã bật trong nhóm đó.
- **Tách nhóm tín hiệu cho Recorder:** `rosbag record` luôn thuộc PGID riêng với chính sách `stop_policy = SIGINT_ONLY` (thời gian chờ tối đa `20s`), tách hoàn toàn khỏi leo thang `SIGTERM → SIGKILL` của tiến trình điều khiển khi E-STOP. Log tự xoay vòng (max `5 MB × 3` file/job) để không ăn mòn ổ đĩa `6.27 GB`.

### 5.4 Profile DSL v1 (`profiles/*.yaml`) & Khả năng Mở rộng Thực tế

```yaml
schema_version: "1.0"
id: vint_short_horizon
name: "ViNT Short-Horizon (1 Goal Image)"
category: navigation          # navigation | data_collection | utility | custom
adapter_type: vint_single_goal # Khai báo tường minh loader/adapter; .pth/.pt/.onnx KHÔNG tự hoán đổi
execution_target: robot       # robot | local_pc
resource_claims:
  - gpu_model_slot            # Khóa nguyên tử, tránh OOM khi bật 2 model CUDA cùng lúc
  - camera_rgb
  - motion_lease
recording_policy: required    # required (lỗi recorder => abort trial) | optional | none
preflight:
  required_topics:
    - topic: "/astra_cam/rgb/image_raw"
      msg_type: "sensor_msgs/Image"
      min_hz: 5.0
      max_age_sec: 1.0
    - topic: "/odom"
      msg_type: "nav_msgs/Odometry"
      min_hz: 5.0
      max_age_sec: 1.0
artifacts:
  trust_boundary: local_lab_trusted
  weights_dir: "/home/jetauto/visualnav-transformer/deployment/model_weights"
  accept_extensions: [".pth"]
  register_in_models_yaml: "/home/jetauto/visualnav-transformer/deployment/config/models.yaml"
processes:
  - id: model_runner
    role: model
    interpreter: "/usr/bin/python3"
    cwd: "/home/jetauto/jetauto_studio_agent"
    env:
      VINT_DEPLOY_DIR: "/home/jetauto/visualnav-transformer/deployment"
      LD_PRELOAD: "/usr/lib/aarch64-linux-gnu/libgomp.so.1"
      MPLCONFIGDIR: "/tmp/mpl_cache"
      ROS_MASTER_URI: "http://127.0.0.1:11311"
      ROS_HOSTNAME: "127.0.0.1"
      PYTHONUNBUFFERED: "1"
    argv:
      - "vint_short_runner.py"
      - "--model"
      - "{param.model}"
      - "--goal"
      - "{param.goal}"
      - "--waypoint"
      - "{param.waypoint}"
      - "--close-threshold"
      - "{param.close_threshold}"
      - "--confirm-frames"
      - "{param.confirm_frames}"
    readiness:
      type: ros_status_ack    # Yêu cầu status topic báo READY sau >= 1 lần inference thành công trên ảnh tươi
      topic: "/jetauto_studio/runner_status"
      timeout_sec: 180        # Đủ cho ~116s CUDA warm-up ở cold start
    stop_policy: SIGINT_THEN_TERM
  - id: pd_ctrl
    role: controller
    depends_on: ["model_runner"]
    interpreter: "/usr/bin/python3"
    cwd: "/home/jetauto/jetauto_studio_agent"
    argv: ["pd_controller_safe.py", "--cmd-out", "/jetauto_studio/cmd_vel_auto"]
    readiness:
      type: ros_node_alive
      node: "/JETAUTO_PD_CONTROLLER"
      timeout_sec: 10
    stop_policy: SIGINT_THEN_TERM
    stop_order: 1
parameters:
  - key: model
    label: "Model Key (models.yaml)"
    widget: select_dynamic
    source: "robot:vint_models_yaml"
    default: "vint"
  - key: goal
    label: "Goal Image"
    widget: robot_file
    root: "/home/jetauto/visualnav-transformer/deployment/topomaps/images"
    allowed_extensions: [".png", ".jpg"]
    default: "short_01_goal.png"
    action_button:
      label: "Chụp ảnh đích"
      endpoint: "/api/robot/capture-goal"
  - key: waypoint
    label: "Waypoint Index"
    widget: integer
    min: 0
    max: 4
    default: 2
  - key: close_threshold
    label: "Close Threshold"
    widget: number
    min: 0.5
    max: 10.0
    step: 0.1
    default: 2.5
  - key: confirm_frames
    label: "Confirm Frames"
    widget: integer
    min: 1
    max: 5
    default: 2
bag_preset: short_horizon_rgb_lidar
```

**Làm rõ ranh giới mở rộng (tránh ảo tưởng về YAML):**
- **Parameter & Artifact Widget Vocabulary v1** (được hỗ trợ không cần sửa Frontend): `text`, `integer`, `number`, `boolean`, `select`, `select_dynamic` (truy vấn qua `/api/profiles/options/{source}`), `robot_file`, `robot_dir`, `local_file`; artifact outputs: `metrics_json`, `image_preview`, `gif_preview`, `log_stream`. Nếu gặp widget không nhận diện được, UI hiển thị cảnh báo rõ và khóa nút Launch (fail-closed).
- **Đường mở rộng cảm biến & model mới (LiDAR+RGB-D fusion, NoMaD):**
  - *NoMaD:* [navigate_short.py](file:///C:/Users/nduy1/Desktop/visualnav-transformer/deployment/src/navigate_short.py) chủ động từ chối `model_type == "nomad"` và NoMaD yêu cầu Python `>= 3.8` + `diffusion_policy` (không chạy native trên Nano Py3.6). Profile DSL hỗ trợ `execution_target` để sau này có thể chạy NoMaD dạng offboard trên GPU PC hoặc adapter riêng mà không sửa kiến trúc cốt lõi.
  - *LiDAR + RGB-D Fusion:* Profile khai báo thêm khối `sensor_contract` (topic, msg type, encoding, đơn vị, `frame_id`, max timestamp skew, sync/drop policy, sensor-loss action). Bổ sung **Bag Presets** chuẩn hóa gồm `/tf`, `/tf_static`, `/astra_cam/rgb/camera_info`, `/astra_cam/depth/camera_info`, `/astra_cam/depth/image_raw`, `/imu`, `/scan` để tái lập fusion offline đầy đủ (và cảnh báo rõ băng thông/dung lượng khi bật raw RGB/Depth!).
  - *Custom UI Visualizers:* Khi cần hiển thị chuyên biệt ngoài 2D Radar + Camera (vd. Depth colormap fusion overlay), thêm component vào `frontend/src/extensions/registry.ts` gắn theo `ui_extension_id` trong Profile.

### 5.5 Warm-GPU Daemon (`robot_side/warm_vint_runner.py`) & Parity với Standard Runner

- **Không lặp code ViNT:** Trích xuất 1 module nhỏ dùng chung (`robot_side/vint_core.py`: load model + config hash, preprocess ảnh/goal, single-step inference + post-inference freshness check) dùng cho **cả** `vint_short_runner.py` (standard) và `warm_vint_runner.py` (resident daemon).
- **Tách 2 State Machine độc lập:**
  - *Resident Daemon Lifecycle:* `IDLE → LOADING → WARMING → READY → UNLOADING | FAULT` (khóa singleton bằng `flock`, lưu `model_identity = sha256(ckpt + model_yaml + robot_yaml)`, hỗ trợ idle-unload timeout giải phóng RAM khi không dùng lâu).
  - *Trial Lifecycle:* `TRIAL_IDLE → TRIAL_RUNNING → TRIAL_REACHED | TRIAL_CANCELLED | TRIAL_FAULT`.
- **Giải quyết mâu thuẫn v1:**
  - `resource_claims` nhận biết **resident daemon đang giữ `gpu_model_slot` cho cùng `model_identity`** → Preflight không tự chặn chính nó! (Nếu yêu cầu model khác → unload daemon cũ xong mới nạp model mới).
  - Bấm **E-STOP** chỉ hủy `TRIAL_RUNNING` và disarm Motion Safety Gate ngay lập tức, **vẫn giữ `READY` trên GPU** (trừ khi nguyên nhân là CUDA OOM / daemon fault).
  - **Atomic Goal Swap (`generation_id`):** Lệnh ROS service `/jetauto_studio/warm_vint/start_trial` tăng `generation_id`, nạp goal tensor mới, reset `context_queue` (theo policy `require_fresh_context` hoặc dùng frame mới nhất <= 1.0s), reset `close_hits = 0`, `reached_goal = False`, và reset `pd_controller_safe`. Mọi kết quả inference cũ hoàn thành trễ bị loại bỏ vì lệch `generation_id`.
- **Kỳ vọng hiệu năng trung thực:** Thời gian đổi mục tiêu `< 2s` là **mục tiêu benchmark cho cùng resident model khi camera đang live** (không áp dụng khi đổi checkpoint hoặc khởi động lạnh). Bắt buộc có **Parity Test** kiểm chứng standard runner và warm runner cho cùng waypoint/distance trên cùng chuỗi ảnh đầu vào.

### 5.6 Hợp đồng Triển khai Script Robot & Tọa độ 2D Radar

- **Đường dẫn triển khai chuẩn (`~/jetauto_studio_agent/`):**
  - Toàn bộ `robot_side/` được đồng bộ nguyên gói vào `~/jetauto_studio_agent/` kèm file `deploy_manifest.json` (chứa `git_commit` + SHA-256 từng file).
  - Các script nhận `VINT_DEPLOY_DIR=/home/jetauto/visualnav-transformer/deployment` qua env/arg (tự thêm `src` vào `sys.path` tường minh, đọc `config/robot.yaml` và `config/models.yaml` bằng đường dẫn tuyệt đối) — chấm dứt lỗi relative path `../config/robot.yaml` khi đổi `cwd`!
- **Hợp đồng Hệ tọa độ cho 2D Canvas Radar (Builder-Check #8):**
  - **Chế độ hiển thị:** *Robot-Centric (`base_link`: +X hướng mũi xe lên trên, +Y sang trái)* hoặc *Local Start-Odom Frame* (xoay theo `(x0, y0, yaw0)` giống `compare_vint_demo.py`).
  - **LiDAR `/scan`:** Đọc góc lệch lắp đặt (`yaw_offset`, `dx`, `dy` giữa `laser_frame` và `base_link`) từ `/tf_static` (fallback về file `robot_extrinsics.yaml` đã đo trên JetAuto Pro); lọc bỏ mọi tia `NaN`, `Inf`, `< range_min`, `> range_max`.
  - **Predicted `/waypoint`:** Vẽ trong frame cục bộ `base_link` của robot từ `(0, 0)` đến `(dx, dy)` (đơn vị mét sau khi nhân `MAX_V / RATE`) cùng mũi tên hướng `(hx, hy)` nếu vector 4D; gắn timestamp để làm mờ/ẩn khi quá hạn `> auto_waypoint_lease_ms`.

### 5.7 Pipeline `.bag` Bền vững (SQLite State Machine) & EvalRunner

**Durable State Store (`backend/data/studio.db` — SQLite WAL mode):**
Bắt buộc dùng SQLite (không dùng JSON rời rạc) để lưu bền vững: `connection_profiles`, `bag_sessions`, `filename_reservations`, `transfer_receipts`, `eval_jobs`, `run_manifests` — sống sót qua restart Backend và phục hồi trạng thái chính xác.

**State Machine cho mỗi phiên ghi `.bag`:**
`RESERVED` → `RECORDING` → `FINALIZING` → `FINALIZED` → `TRANSFERRING` → `VERIFIED` → `CLEANUP_DONE` *(nhánh lỗi: `RECOVERY_NEEDED` / `FAILED`)*.

1. **Atomic Reservation:** Trước khi khởi chạy `rosbag record -O <robot_abs_path>`, Backend kiểm tra đồng thời bảng `filename_reservations` + file trên robot (kể cả `.bag.active`) + thư mục Windows đích (kể cả `.bag.part`) rồi khóa tên duy nhất (`<prefix>_<tag><seq>.bag`) trong transaction SQLite.
2. **Recording & Continuous Disk Guard:** Supervisor chạy `rosbag record` ở PGID riêng, định kỳ kiểm tra dung lượng đĩa robot mỗi 2 giây; nếu xuống dưới `1280 MiB` → tự gửi `SIGINT` kết thúc an toàn và báo cảnh báo.
3. **Finalization:** Gửi `SIGINT`, chờ process thoát sạch (`exit_code == 0`) VÀ `.bag.active` biến mất VÀ file `.bag` cuối cùng tồn tại. Nếu quá thời gian chờ (`20s`) → chuyển sang **`RECOVERY_NEEDED`**, giữ nguyên `.bag.active` để xử lý thủ công — **không bao giờ tự xóa hoặc đánh dấu thành công**.
4. **Verified SFTP Transfer & Optional Cleanup:**
   - Tải qua SFTP vào `<pc_folder>\<name>.bag.part` (thư mục PC chọn bằng native Windows Folder Picker qua `/api/system/pick-folder`, mặc định `C:\Users\nduy1\Desktop\jetauto_bags_copy`).
   - Tính **SHA-256** trên robot và trên PC + mở thử file `.bag.part` bằng `rosbags.rosbag1.Reader` xác nhận đọc được metadata/connections/messages > 0.
   - Đổi tên nguyên tử `.part → .bag`, lưu **`deletion_receipt`** vào SQLite.
   - **Chỉ sau khi có receipt `VERIFIED`** và người dùng bật `auto_delete_robot_copy`, mới xóa đúng file khớp đường dẫn + SHA-256 trên robot.

**EvalRunner & Tính chặt chẽ Số liệu Nghiên cứu:**
- **Cô lập từng job:** Mỗi lượt chạy tạo thư mục riêng `<eval_root>/job_<timestamp>_<id>/`.
- **Sửa quirk của [extract_jetauto_bag.py](file:///C:/Users/nduy1/Desktop/jetauto_bags_copy/extract_jetauto_bag.py):** Bổ sung tham số tương thích ngược `--qa-dir <path>` (mặc định vẫn là `<script_dir>/qa_plots` nếu chạy CLI rời) để `EvalRunner` truyền đường dẫn riêng theo từng job, xóa bỏ xung đột file QA giữa các lượt chạy; kiểm soát cờ `--force` có cảnh báo xác nhận.
- **Version hóa output của [compare_vint_demo.py](file:///C:/Users/nduy1/Desktop/jetauto_bags_copy/compare_vint_demo.py) & Run Manifest:**
  - Thêm `schema_version: "1.0"` vào `<stem>_metrics.json`; Backend đọc trực tiếp JSON chuẩn hóa (không parse stdout đoán tên file).
  - Sinh **`run_manifest.json`** cho mọi đánh giá: SHA-256 của `--ref` và `--vint` bag, hash checkpoint/config/goal (nếu lấy từ phiên chạy của studio), hash script đánh giá, tham số CLI, và `termination_reason`.
  - **Chuẩn hóa nhãn khoa học trên UI & tài liệu:**
    - `spl_ref` / `spl_euclid` hiển thị rõ là **`Proxy SPL (Odom-aligned Ref / Euclid)`** kèm chú thích giả định *trùng điểm/hướng xuất phát và chịu sai số trôi odometry, không phải shortest collision-free path toàn cục*.
    - `min_clearance_m` hiển thị rõ là **`Min Raw LiDAR Range (sensor-origin, chưa trừ kích thước thân xe)`** — không gán nhãn là khoảng cách an toàn va chạm đã xác minh cho tới khi bổ sung mô hình footprint.

---

## 6. Kiến trúc Codex Multi-Agent Orchestrator

### 6.1 Sơ đồ Thư mục (Ánh xạ 1-1 với Phạm vi Quyền Sở hữu)

```text
C:\Users\nduy1\Desktop\jetauto-studio\
├── AGENTS.md                           # Luật điều phối Root Orchestrator, CCR & Gate
├── .codex/
│   ├── config.toml                     # Multi-agent config chuẩn codex-cli 0.174.0-alpha.17
│   └── agents/
│       ├── backend_engineer.toml       # Phạm vi: backend/**
│       ├── frontend_engineer.toml      # Phạm vi: frontend/**
│       ├── robot_ros_engineer.toml     # Phạm vi: profiles/**, robot_side/**
│       └── qa_safety_reviewer.toml     # Read-only audit + chạy test trên integrated commit
├── contracts/                          # Do Root Orchestrator sở hữu & đóng băng theo milestone
│   ├── openapi.yaml
│   ├── ws-events.md
│   ├── profile.schema.json
│   ├── safety-invariants.md
│   └── sensor-frames.md
├── backend/                            # FastAPI + SQLite + SSH/SFTP + Rosbridge + EvalRunner + pytest
├── frontend/                           # React + Vite + TS strict + Tailwind + shadcn/ui + extensions/ + vitest
├── profiles/                           # Declarative YAML Profile DSL v1 + bag_presets.yaml
├── robot_side/                         # Python 3.6.9: motion_safety_gate.py, job_supervisor.py,
│                                       # vint_core.py, vint_short_runner.py, warm_vint_runner.py,
│                                       # pd_controller_safe.py, deploy_to_robot.ps1
├── scripts/
│   ├── start.ps1                       # Khởi chạy Backend (1 worker, token) + Frontend
│   ├── check_scope.ps1                 # Diff-scope allowlist gate chống agent sửa lấn file
│   └── verify_all.ps1                  # Cổng kiểm chứng tự động hợp nhất
└── docs/
    ├── superpowers/specs/              # Design Doc được duyệt
    └── handoffs/                       # CCR logs, QA reports, Hardware acceptance receipts
```

### 6.2 Cấu hình Codex Chính xác cho `codex-cli 0.174.0-alpha.17`

> [!IMPORTANT]
> Đã đối chiếu trực tiếp với mã nguồn `codex-cli 0.174.0-alpha.17` (`config_toml.rs`, `agent_role_config.rs`, `strict_config.rs`, `core/src/agent/role.rs`):
> - Key `[features] multi_agent` đã **deprecated** (mặc định bật) → không dùng để khẳng định hành vi.
> - Key chuẩn giới hạn luồng là **`max_concurrent_threads_per_session`** (và giới hạn này tính **child threads, KHÔNG tính root/primary**). Đặt `= 3` để cho phép tối đa 3 worker song song cùng với Root.
> - `max_depth = 1` chỉ có hiệu lực ở MultiAgent V1 và **bị bỏ qua ở V2** → phải cấm đệ quy bằng hướng dẫn tường minh trong mọi file `.codex/agents/*.toml`.
> - Codex TOML **KHÔNG hỗ trợ** ACL đường dẫn file (`write_scope`) hay ép `sandbox_mode` riêng cho child trong file role (khai báo field lạ sẽ lỗi `--strict-config`). Quyền sở hữu thư mục được cưỡng chế bằng **Git Worktree riêng + `scripts/check_scope.ps1`**!

**`.codex/config.toml` mẫu:**
```toml
[agents]
max_concurrent_threads_per_session = 3
max_depth = 1
```
*(Bỏ qua `model` ở mức project và role để kế thừa phiên làm việc của người dùng, trừ khi người dùng hoặc lệnh spawn chỉ định riêng. Ở Milestone 0 chạy smoke test: `codex exec --strict-config` + kiểm tra thực tế danh sách role được load và spawn được từng role.)*

**`.codex/agents/backend_engineer.toml` mẫu (3 file role còn lại dùng đúng cấu trúc 3 khóa bắt buộc `name`, `description`, `developer_instructions` + tùy chọn `model_reasoning_effort`):**
```toml
name = "backend_engineer"
description = "Implements and maintains the FastAPI backend, SSH/SFTP/rosbridge connectivity, SQLite bag state machine, and EvalRunner strictly inside backend/."
model_reasoning_effort = "medium"
developer_instructions = """
You own ONLY files under `backend/`. Never modify `frontend/`, `contracts/`, `profiles/`, `robot_side/`, or root configs.
Do NOT spawn nested subagents.
Follow `contracts/` strictly as the source of truth. If you discover a contract gap or ambiguity, STOP modifying dependent code and return status `CCR_NEEDED` with a structured Contract Change Request to the root orchestrator.
Run `pytest` inside `backend/` before reporting `DONE`, and return the 5-section handoff summary.
"""
```

### 6.3 Phân vai 5 Agent Gọn cho v1 (Hợp nhất Contract vào Root)

Theo góp ý tinh gọn từ review, gộp vai trò `contract_architect` vào **`orchestrator` (Root Agent)** cho v1 (chỉ tách specialist riêng sau này nếu khối lượng schema tăng lớn):

| Role | Định nghĩa tại | Phạm vi sở hữu (cưỡng chế bằng `check_scope.ps1`) | Trách nhiệm & Giới hạn |
| :--- | :--- | :--- | :--- |
| **1. `orchestrator`** *(Root)* | `AGENTS.md` | `contracts/**`, `docs/**`, `scripts/**`, root files, merge tuần tự | Sở hữu & đóng băng `contracts/` theo milestone; điều phối worktree; xử lý CCR; **là tác nhân duy nhất được phép chạy SSH/deploy lên robot thật** (cấm nhiều agent cùng SSH vào 1 robot); giữ cổng ký duyệt cuối. |
| **2. `backend_engineer`** | `.codex/agents/backend_engineer.toml` | `backend/**` | FastAPI (4 module rạch ròi: `connectivity/`, `safety/`, `storage_bags/`, `eval/`), SQLite WAL, Host/Origin/Token auth, `pytest` unit + fault-simulation tests. |
| **3. `frontend_engineer`** | `.codex/agents/frontend_engineer.toml` | `frontend/**` | React TS strict + Tailwind + `shadcn/ui`, `TopSafetyBar`, Multi-key teleop + blur/visibility hygiene, 2D Radar, Dynamic Profile Form (theo Widget Vocabulary v1), Extension Registry, `tsc --noEmit` + `vitest`. |
| **4. `robot_ros_engineer`** | `.codex/agents/robot_ros_engineer.toml` | `profiles/**`, `robot_side/**` | Python 3.6.9 `motion_safety_gate.py`, `job_supervisor.py`, `vint_core.py`, `vint_short_runner.py`, `warm_vint_runner.py`, `pd_controller_safe.py`, YAML Profile DSL v1 & bag presets. |
| **5. `qa_safety_reviewer`** | `.codex/agents/qa_safety_reviewer.toml` | **Read-only với code sản phẩm** *(chạy test bằng cache/temp ngoài repo hoặc `docs/handoffs/qa-*.md` nếu được giao)* | Audit **trên integrated commit sau khi merge** (không chỉ trên branch rời): đối chiếu contract drift, chạy `verify_all.ps1`, chạy `check_scope.ps1`, audit checklist an toàn P0 và xuất báo cáo `PASS | FAIL` kèm `file:line`. |

### 6.4 Cơ chế Điều phối, Worktree, CCR & Cổng Kiểm chứng 3 Tầng

1. **Targeted Dispatch (Không bắt buộc chạy đủ 5 agent cho sửa nhỏ):** Thay đổi nhỏ chỉ ảnh hưởng 1 tầng (vd. thêm 1 profile YAML) chỉ gọi đúng agent sở hữu + `qa_safety_reviewer`.
2. **Git Worktree Isolation & Sequential Merge:**
   - Khi chạy song song ở Phase 2, mỗi implementer nhận **1 Git worktree/branch riêng** tách từ cùng `base_commit` và cùng `contract_hash`.
   - Trước khi merge nhánh nào vào main/integration branch, `orchestrator` chạy **`scripts/check_scope.ps1 -Role <role> -Base <base_commit>`** — fail ngay nếu có file nằm ngoài allowlist!
   - `orchestrator` merge tuần tự, giải quyết xung đột (nếu có) rồi mới chạy `qa_safety_reviewer` trên **integrated commit**.
3. **Non-Blocking CCR Protocol (Tránh Deadlock):**
   - Khi worker gửi `CCR_NEEDED` (gồm `ccr_id`, `affected_interfaces`, `proposed_change`), `orchestrator` chỉ tạm dừng các task phụ thuộc interface đó (các worker độc lập vẫn tiếp tục). `orchestrator` cập nhật `contracts/`, tăng `contract_revision`, và thông báo các nhánh liên quan rebase theo revision mới.
4. **Quy tắc Cổng QA & Fix Loop:**
   - Mọi kết quả test/review gắn chặt với `git_commit` và `deploy_manifest.json` hash.
   - Tối đa 2 vòng sửa tự động sau `FAIL`. **Nếu sau 2 vòng vẫn còn bất kỳ lỗi P0 nào → Milestone vẫn là `FAIL` và chuyển người dùng quyết định; leo thang (escalation) tuyệt đối KHÔNG được coi là sign-off.**
5. **Tách 3 Tầng Bằng chứng Kiểm chứng:**
   - **Tầng 1 (Automated Unit & Contract):** `pytest`, `tsc --noEmit`, `vitest`, JSON Schema validate `profiles/*.yaml`, `check_scope.ps1`.
   - **Tầng 2 (Integrated Commit & Environment Proof):** Kiểm thử trên commit đã merge + kiểm tra biên dịch/import Python 3.6 thực cho `robot_side/` + clean-venv check trên Windows Python 3.14.
   - **Tầng 3 (Live Robot Hardware Acceptance — chạy bởi Root/Người dùng):** Bắt buộc pass fault-injection trên JetAuto Pro (cắt Wi-Fi khi xe đang chạy, kill FastAPI khi đang giữ `W`, mất focus trình duyệt, bơm publisher cạnh tranh vào `cmd_vel`, treo camera `0 Hz`, rút nguồn/physical stop) trước khi đánh dấu Milestone an toàn hoàn tất.

---

## 7. Lộ trình Triển khai Theo Pha (Safety-First Roadmap)

> [!IMPORTANT]
> Đã đưa **Robot-Side Motion Safety Gate + Fault-Injection Acceptance** lên **trước lần lái có điện đầu tiên (Milestone 1)**, và hoãn Long-Horizon / trình sửa Custom Profile đầy đủ tới sau khi Short-Horizon + Recovery đạt chuẩn.

- **Milestone 0 — Scaffold, Multi-Agent & Environment Proof (Chưa đụng phần cứng):**
  - Khởi tạo `C:\Users\nduy1\Desktop\jetauto-studio`, `AGENTS.md`, `.codex/config.toml`, 4 file `.codex/agents/*.toml`, `contracts/*`, `scripts/check_scope.ps1`, `scripts/verify_all.ps1`.
  - Chứng minh: `codex exec --strict-config` pass + role discovery/spawn smoke test pass; Windows Python 3.14 clean-venv cài và import sạch FastAPI/SSH/rosbags; kiểm tra biên dịch Python 3.6 thực trên JetAuto Pro.
- **Milestone 1 — Robot-Side Safety Gate, Teleop & Fault-Injection Acceptance:**
  - `robot_side/motion_safety_gate.py` (single publisher `/jetauto_controller/cmd_vel`, lease, clamp, E-STOP latch, competing-publisher audit) + `robot_side/job_supervisor.py` + `deploy_to_robot.ps1` (sinh `deploy_manifest.json`).
  - Backend: SSH tunnel tới `:9090`, `RosbridgeClient`, `SafetyCoordinator`, Host/Origin/Token auth, single-instance lockfile.
  - Frontend: `TopSafetyBar` (E-STOP + `Space` + Health), `ControlPage` (Astra MJPEG `:8080`, 2D Radar theo `sensor-frames.md`, đa phím `W+A/W+D` + blur/visibility hygiene).
  - **Cổng ra bắt buộc (Tầng 3):** Pass toàn bộ bài test fault-injection khi bánh xe kê cao rồi chạy thật: mất Wi-Fi, kill FastAPI, đóng tab khi giữ `W`, publisher lạ, E-STOP `<= 50 ms` gate latency, đo stopping distance thực tế ở `0.22 m/s`.
- **Milestone 2 — Short-Horizon ViNT Standard, Durable `.bag` Sync & EvalRunner:**
  - `robot_side/vint_core.py`, `vint_short_runner.py` (post-inference freshness + `generation_id` + real readiness ACK), `pd_controller_safe.py` (publish vào `/jetauto_studio/cmd_vel_auto`).
  - `profiles/vint_short_horizon.yaml` + `ProfileRegistry` + SFTP weight uploader (có disk admission check) + `ModelsPage` (dynamic form, Capture Goal + thumbnail, Robot Params panel chỉ sửa khi `DISARMED`).
  - `BagSessionManager` (SQLite state machine, atomic reservation, continuous disk guard aligned Melodic `1 GiB`, `SIGINT` finalize, SHA-256 + `rosbags` index check + deletion receipt) + Windows Folder Picker + `BagsPage`.
  - `EvalRunner` + vá `--qa-dir` tương thích ngược cho `extract_jetauto_bag.py` + `schema_version` / `run_manifest.json` cho `compare_vint_demo.py` + `EvalPage` (Proxy SPL & Raw LiDAR Range labeling chuẩn).
  - **Cổng ra:** Chạy trọn chu trình Short-Horizon thật (chụp đích → ghi ref/vint → sync SHA-256 về đúng folder Windows → xem Proxy SPL + GIF trong app) và pass bài test rút camera giữa chừng (`0 Hz` → tự phanh + `FAULT_LOCKED`).
- **Milestone 3 — Warm-GPU Daemon, Long-Horizon & Multi-Sensor Extensibility:**
  - `robot_side/warm_vint_runner.py` (tách Resident vs Trial lifecycle, atomic goal swap, parity test đạt 100% khớp với standard runner) + `profiles/vint_short_warm.yaml`.
  - `profiles/vint_long_horizon.yaml` + `profiles/custom_policy_template.yaml` + bag preset cho LiDAR+RGB-D (`/tf`, `/tf_static`, `camera_info`, `/depth`, `/imu`) + chứng minh thêm 1 custom policy mới hoạt động đúng hợp đồng mở rộng.

---

## 8. Các Quyết định Giao cho Builder & Các Lựa chọn Mình Đã Chốt

**Đã chốt làm chuẩn trong v2 (bạn kiểm tra lại khi duyệt):**
1. **Dùng SQLite WAL (`backend/data/studio.db`)** thay vì JSON rời để bảo đảm atomic filename reservation, job/transfer recovery sau restart và deletion receipt cho `.bag`.
2. **Mặc định dùng SSH Local Port-Forward Tunnel cho `:9090`** để không mở lỏng `rosbridge` ra toàn LAN và ổn định khi đổi Wi-Fi (`duy` / `PTN HTTT`).
3. **Khóa trần mặc định tốc độ ở `0.22 m/s` & `0.55 rad/s`**, và dùng `auto_waypoint_lease_ms = 1000 ms` (hiệu chỉnh bằng số đo thực tế ở Milestone 1 thay vì đặt `2000 ms`).
4. **Tinh gọn từ 6 xuống 5 vai trò Codex** cho v1 (gộp Contract vào Root `orchestrator`, thêm `scripts/check_scope.ps1` + Git worktree làm cơ chế cưỡng chế thật).
5. **Chỉnh nhẹ tương thích ngược** cho `extract_jetauto_bag.py` (`--qa-dir`) và `compare_vint_demo.py` (`schema_version` + `run_manifest.json`) mà vẫn giữ nguyên 100% cách chạy CLI cũ.

**Để ngỏ cho Implementation Plan / Builder chọn sau khi kiểm chứng thực tế ở Milestone 0:**
- Chọn thư viện SSH/SFTP cụ thể (`asyncssh` vs `paramiko` vs OpenSSH wrapper) sau khi chạy clean-venv wheel check trên Python 3.14.8, bọc sau interface `RobotTransport`.
- Chi tiết màu sắc/theme giao diện (khuyến nghị dark lab-console độ tương phản cao, nút E-STOP đỏ nổi bật).
- Cơ chế triển khai `job_supervisor.py` (on-demand qua SSH vs user systemd service trên Jetson Nano).
