import type { BagSessionRecord, EvalJobDetail, ProfileDefinition, RobotHealthFrame } from "../src/types/contracts";

export const profile: ProfileDefinition = {
  id: "vint_test", name: "ViNT Test", schema_version: "1.0", adapter_type: "vint",
  execution_target: "robot", resource_claims: ["motion_lease"], recording_policy: "none",
  preflight: {}, processes: [], parameters: [
    { key: "name", label: "Name", widget: "text", default: "trial", required: true },
    { key: "count", label: "Count", widget: "integer", default: 2, min: 1, max: 4 },
    { key: "speed", label: "Speed", widget: "number", default: 0.2, min: 0.05, max: 0.22 },
    { key: "enabled", label: "Enabled", widget: "boolean", default: false },
    { key: "mode", label: "Mode", widget: "select", default: 2, options: [{ label: "Two", value: 2 }] },
    { key: "model", label: "Model", widget: "select_dynamic", default: "vint", source: "robot:models" },
    { key: "goal", label: "Goal", widget: "robot_file", default: "/goals/a.png", action_button: { label: "Capture Goal", endpoint: "/api/robot/capture-goal" } },
    { key: "dir", label: "Robot directory", widget: "robot_dir", default: "/robot" },
    { key: "local", label: "Local file", widget: "local_file", default: "C:/ref.bag" },
  ],
};
export const health: RobotHealthFrame = {
  type: "robot.health", connected: true, ssh_connected: true, rosbridge_connected: true,
  camera_hz: 25, camera_age_sec: 0.01, camera_status: "healthy", mem_available_mib: 900,
  swap_free_mib: 2000, disk_free_mib: 1536, disk_status: "ok", wifi_ssid: null, stamp_ms: 1,
};
export const bag: BagSessionRecord = {
  session_id: "bag-1", experiment_group: "exp1", filename: "test.bag", preset_id: "rgb",
  state: "RECORDING", robot_path: "/bags/test.bag", pc_dest_dir: "C:/bags", auto_delete_robot_copy: false,
};
export const detail: EvalJobDetail = {
  job: { job_id: "eval-1", job_type: "compare", state: "SUCCEEDED", job_dir: "C:/eval", created_at: "2026-12-14" },
  metrics: { schema_version: "1.0", spl_ref: 0.8, spl_euclid: 0.7, min_clearance_m: null },
  run_manifest: { schema_version: "1.0", job_id: "eval-1", script_path: "compare.py", script_sha256: "a".repeat(64), argv: ["--ref", "ref.bag"], input_hashes: { "ref.bag": "b".repeat(64) }, created_at: "2026-12-14" },
  artifacts: ["plot.png", "trajectory.gif"].map(filename => ({ filename, media_type: filename.endsWith("png") ? "image/png" : "image/gif", size_bytes: 100, url: `/api/eval/jobs/eval-1/artifacts/${filename}` })),
};
