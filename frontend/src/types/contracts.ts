// contracts/safety-invariants.md §4
export const MAX_V = 0.22;
export const MAX_W = 0.55;
export const MIN_V = 0.05;
export const MIN_W = 0.10;
export const LINEAR_Y = 0.0;
export const FRAME_RATE = 4.0;
export const FRAME_RATE_MIN = 1.0;
export const FRAME_RATE_MAX = 10.0;
export const GATE_LOOP_HZ = 20;
export const GATE_TICK_MS = 50;
export const TELEOP_SEND_HZ = 20;
export const TELEOP_LEASE_MS = 250;
export const AUTO_WAYPOINT_LEASE_MS = 1000;
export const AUTO_WAYPOINT_LEASE_MAX_MS = 1200;
export const AUTO_WAYPOINT_MARGIN_MS = 300;
export const CAMERA_MIN_HZ = 5.0;
export const CAMERA_WARN_HZ = 10.0;
export const CAMERA_MAX_AGE_SEC = 1.0;
export const ROBOT_DISK_BLOCK_MB = 1536;
export const ROBOT_DISK_WARN_MB = 2560;
export const RECORDER_AUTO_STOP_MB = 1280;
export const RECORDER_POLL_SEC = 2;
export const BAG_FINALIZE_TIMEOUT_SEC = 20;
export const ROBOT_MEM_AVAILABLE_MIN_MB = 900;

export const SAFETY_THRESHOLDS = {
  MAX_V,
  MAX_W,
  MIN_V,
  MIN_W,
  LINEAR_Y,
  FRAME_RATE,
  FRAME_RATE_MIN,
  FRAME_RATE_MAX,
  GATE_LOOP_HZ,
  GATE_TICK_MS,
  TELEOP_SEND_HZ,
  TELEOP_LEASE_MS,
  AUTO_WAYPOINT_LEASE_MS,
  AUTO_WAYPOINT_LEASE_MAX_MS,
  AUTO_WAYPOINT_MARGIN_MS,
  CAMERA_MIN_HZ,
  CAMERA_WARN_HZ,
  CAMERA_MAX_AGE_SEC,
  ROBOT_DISK_BLOCK_MB,
  ROBOT_DISK_WARN_MB,
  RECORDER_AUTO_STOP_MB,
  RECORDER_POLL_SEC,
  BAG_FINALIZE_TIMEOUT_SEC,
  ROBOT_MEM_AVAILABLE_MIN_MB,
} as const;

export const WIDGET_VOCABULARY_V1 = [
  "text",
  "integer",
  "number",
  "boolean",
  "select",
  "select_dynamic",
  "robot_file",
  "robot_dir",
  "local_file",
] as const;
export type WidgetV1 = (typeof WIDGET_VOCABULARY_V1)[number];

// OpenAPI revision 1, with CCR-001 private proof on arm and clear.
export const SAFETY_STATES = [
  "DISARMED", "ARMED_MANUAL", "ARMED_AUTONOMOUS", "ESTOP_LATCHED", "FAULT_LOCKED",
] as const;
export type SafetyState = (typeof SAFETY_STATES)[number];

export function isLatched(state: SafetyState) {
  return state === "ESTOP_LATCHED" || state === "FAULT_LOCKED";
}

export type BagSessionState =
  | "RESERVED"
  | "RECORDING"
  | "FINALIZING"
  | "FINALIZED"
  | "TRANSFERRING"
  | "VERIFIED"
  | "CLEANUP_DONE"
  | "RECOVERY_NEEDED"
  | "FAILED";

export interface ErrorResponse {
  detail: string;
  code?: string;
  offending_publishers?: string[];
}

export interface SystemHealthResponse {
  status: "ok";
  version: string;
  host: string;
  pid: number;
  db_wal_active: boolean;
  safety_state: SafetyState;
  config_revision: number;
}

export interface PickFolderRequest {
  initial_dir?: string | null;
}

export interface PickFolderResponse {
  selected_path: string | null;
  cancelled: boolean;
  free_mib?: number | null;
}

export interface RobotConnectRequest {
  host: string;
  port?: number;
  username: string;
  auth_mode?: "key" | "password";
  key_path?: string | null;
  password?: string | null;
  rosbridge_remote_port?: number;
  video_port?: number;
  profile_name?: string | null;
}

export interface RobotResourceMetrics {
  mem_available_mib: number;
  swap_free_mib: number;
  disk_free_mib: number;
  wifi_ssid?: string | null;
}

export interface TopicHealthStatus {
  topic: string;
  hz: number;
  age_sec: number;
  status: "healthy" | "warn" | "fault";
}

export interface RobotStatusResponse {
  connected: boolean;
  ssh_connected: boolean;
  rosbridge_connected: boolean;
  host?: string | null;
  tunneled_rosbridge_port?: number | null;
  video_stream_url?: string | null;
  safety_state: SafetyState;
  control_lease_owner?: string | null;
  active_trial_id?: string | null;
  config_revision: number;
  resources?: RobotResourceMetrics | null;
  camera_health?: TopicHealthStatus | null;
}

export interface RestartRosRequest {
  service_name?: string;
}

export interface RestartRosResponse {
  restarted: boolean;
  service_name: string;
  safety_state: SafetyState;
  message: string;
}

export interface CaptureGoalRequest {
  filename: string;
  topic?: string;
  overwrite?: boolean;
}

export interface CaptureGoalResponse {
  filename: string;
  saved_robot_path: string;
  preview_data_url?: string | null;
  width?: number | null;
  height?: number | null;
  captured_at: string;
}

export interface RobotParamsResponse {
  max_v: number;
  max_w: number;
  frame_rate: number;
  config_revision: number;
  editable: boolean;
  robot_yaml_path: string;
}

export interface RobotParamsUpdateRequest {
  max_v: number;
  max_w: number;
  frame_rate: number;
}

export interface EstopRequest {
  reason?: string;
  client_id?: string | null;
}

export interface ClearLatchRequest {
  client_id: string;
  keys_idle: boolean;
  confirm_clear: boolean;
  control_lease_id?: string | null;
}

export interface ArmManualRequest {
  client_id: string;
  control_lease_id?: string | null;
}

export interface ArmManualResponse {
  safety_state: SafetyState;
  control_lease_id: string;
  session_epoch: number;
  teleop_lease_ms: 250;
  max_v: number;
  max_w: number;
}

export interface DisarmRequest {
  client_id?: string | null;
  reason?: string;
}

export interface SafetyStateResponse {
  safety_state: SafetyState;
  lease_owner?: string | null;
  control_lease_id?: string | null;
  session_epoch: number;
  active_trial_id?: string | null;
  reason?: string | null;
  ssh_fallback_used?: boolean;
  config_revision: number;
}

export interface ProfileSummary {
  id: string;
  name?: string;
  category?: string;
  schema_version: string;
  adapter_type: string;
  execution_target: "robot" | "local_pc";
  recording_policy: "required" | "optional" | "none";
  resource_claims?: string[];
  bag_preset?: string | null;
}

export interface ProfileListResponse {
  profiles: ProfileSummary[];
}

export interface ProfileParameterSpec {
  key: string;
  label: string;
  description?: string | null;
  widget: WidgetV1;
  default: string | number | boolean;
  required?: boolean;
  min?: number | null;
  max?: number | null;
  step?: number | null;
  source?: string | null;
  root?: string | null;
  allowed_extensions?: string[];
  options?: {
    label: string;
    value: string | number;
  }[];
  action_button?: {
    label?: string;
    endpoint?: string;
  } | null;
}

export interface ProfileSensorStreamSpec {
  topic: string;
  msg_type: string;
  frame_id: string;
  encoding?: string | null;
  unit?: string | null;
}

export interface ProfileSensorContract {
  streams: [ProfileSensorStreamSpec, ...ProfileSensorStreamSpec[]];
  max_timestamp_skew_sec: number;
  sync_policy?: "approximate_time" | "latest_fresh_drop_stale" | null;
  on_sensor_loss: "fault_lock" | "soft_stop";
}

export interface ProfileDefinition {
  schema_version: "1.0";
  id: string;
  name?: string;
  description?: string | null;
  category?: string;
  adapter_type: string;
  execution_target: "robot" | "local_pc";
  resource_claims: string[];
  recording_policy: "required" | "optional" | "none";
  preflight: Record<string, unknown>;
  artifacts?: Record<string, unknown> | null;
  sensor_contract?: ProfileSensorContract | null;
  ui_extension_id?: string | null;
  bag_preset?: string | null;
  processes: Record<string, unknown>[];
  parameters: ProfileParameterSpec[];
}

export interface DynamicOptionsResponse {
  source: string;
  options: {
    label: string;
    value: string;
  }[];
}

export interface WeightUploadResponse {
  model_key: string;
  remote_path: string;
  sha256: string;
  size_bytes: number;
  registered_in_models_yaml: boolean;
  robot_free_mib_after: number;
}

export interface ProfileLaunchRequest {
  client_id: string;
  control_lease_id?: string | null;
  parameters: Record<string, string | number | boolean>;
  record_bag?: boolean;
  bag_experiment_group?: string;
  bag_prefix?: string;
  bag_tag?: string;
  pc_dest_dir?: string | null;
  auto_delete_robot_copy?: boolean;
}

export interface TrialLaunchResponse {
  trial_id: string;
  profile_id: string;
  generation_id: number;
  safety_state: SafetyState;
  bag_session_id?: string | null;
  started_at: string;
}

export interface TrialStopRequest {
  reason?: string;
}

export interface TrialStopResponse {
  trial_id: string;
  stopped: boolean;
  safety_state: SafetyState;
  bag_session_id?: string | null;
}

export interface BagPresetSummary {
  id: string;
  label: string;
  topics: string[];
  estimated_mb_per_min: number;
  bandwidth_warning?: string | null;
}

export interface BagStartRequest {
  experiment_group: string;
  prefix: string;
  tag: string;
  preset_id: string;
  pc_dest_dir: string;
  auto_delete_robot_copy?: boolean;
}

export interface BagSessionRecord {
  session_id: string;
  experiment_group: string;
  filename: string;
  preset_id: string;
  state: BagSessionState;
  robot_path: string;
  pc_dest_dir: string;
  pc_final_path?: string | null;
  remote_sha256?: string | null;
  local_sha256?: string | null;
  size_bytes?: number | null;
  message_count?: number | null;
  auto_delete_robot_copy: boolean;
  remote_deleted?: boolean;
  error_message?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface BagSessionListResponse {
  sessions: BagSessionRecord[];
  presets: BagPresetSummary[];
}

export interface EvalCompareRequest {
  ref_bag_path: string;
  vint_bag_path: string;
  goal_thresh?: number;
  speed?: number;
  generate_gif?: boolean;
}

export interface EvalExtractRequest {
  input_dir: string;
  rate_hz?: number;
  max_pause_sec?: number;
  force?: boolean;
}

export interface EvalJobRecord {
  job_id: string;
  job_type: "compare" | "extract";
  state: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED";
  job_dir: string;
  return_code?: number | null;
  error_message?: string | null;
  created_at: string;
  completed_at?: string | null;
}

export interface EvalCompareMetrics {
  schema_version: "1.0";
  reached_goal?: boolean;
  final_goal_dist_m?: number;
  path_length_ref_m?: number;
  path_length_vint_m?: number;
  spl_ref: number;
  spl_euclid: number;
  min_clearance_m: number | null;
}

export interface RunManifest {
  schema_version: "1.0";
  job_id: string;
  script_path: string;
  script_sha256: string;
  argv: string[];
  input_hashes: Record<string, string>;
  termination_reason?: string | null;
  created_at: string;
}

export interface EvalArtifactInfo {
  filename: string;
  media_type: string;
  size_bytes: number;
  url: string;
}

export interface EvalJobDetail {
  job: EvalJobRecord;
  metrics?: EvalCompareMetrics | null;
  run_manifest?: RunManifest | null;
  artifacts: EvalArtifactInfo[];
}

export interface WeightUploadRequest {
  file: File;
  model_key: string;
  model_type?: string;
}

export interface StudioRestApi {
  getSystemHealth(): Promise<SystemHealthResponse>;
  pickLocalFolder(body: PickFolderRequest): Promise<PickFolderResponse>;
  connectRobot(body: RobotConnectRequest): Promise<RobotStatusResponse>;
  disconnectRobot(): Promise<RobotStatusResponse>;
  getRobotStatus(): Promise<RobotStatusResponse>;
  restartRosService(body?: RestartRosRequest): Promise<RestartRosResponse>;
  captureGoalImage(body: CaptureGoalRequest): Promise<CaptureGoalResponse>;
  getRobotParams(): Promise<RobotParamsResponse>;
  updateRobotParams(body: RobotParamsUpdateRequest): Promise<RobotParamsResponse>;
  triggerEstop(body?: EstopRequest): Promise<SafetyStateResponse>;
  clearSafetyLatch(body: ClearLatchRequest): Promise<SafetyStateResponse>;
  armManualTeleop(body: ArmManualRequest): Promise<ArmManualResponse>;
  disarmSafety(body?: DisarmRequest): Promise<SafetyStateResponse>;
  listProfiles(): Promise<ProfileListResponse>;
  getProfile(profile_id: string): Promise<ProfileDefinition>;
  getProfileDynamicOptions(source: string): Promise<DynamicOptionsResponse>;
  uploadProfileWeight(profile_id: string, body: WeightUploadRequest): Promise<WeightUploadResponse>;
  launchProfileTrial(profile_id: string, body: ProfileLaunchRequest): Promise<TrialLaunchResponse>;
  stopProfileTrial(trial_id: string, body?: TrialStopRequest): Promise<TrialStopResponse>;
  listBagSessions(): Promise<BagSessionListResponse>;
  startBagRecording(body: BagStartRequest): Promise<BagSessionRecord>;
  stopAndSyncBagSession(session_id: string): Promise<BagSessionRecord>;
  startEvalCompare(body: EvalCompareRequest): Promise<EvalJobRecord>;
  startEvalExtract(body: EvalExtractRequest): Promise<EvalJobRecord>;
  getEvalJob(job_id: string): Promise<EvalJobDetail>;
  getEvalArtifact(job_id: string, filename: string): Promise<Blob>;
}

// /ws directions are relative to the browser.
export type ClientFrame =
  | { type: "lease.claim"; client_id: string; force_takeover: boolean }
  | { type: "lease.release"; client_id: string }
  | { type: "teleop.cmd"; client_id: string; control_lease_id: string; session_epoch: number;
      seq: number; v: number; w: number; client_mono_ms: number }
  | { type: "safety.estop"; client_id: string; reason: string }
  | { type: "safety.manual_override"; client_id: string; control_lease_id: string }
  | { type: "ping"; client_mono_ms: number };

interface SessionFields {
  control_lease_id: string | null;
  lease_owner_client_id: string | null;
  session_epoch: number;
  safety_state: SafetyState;
  config_revision: number;
}

export interface SessionWelcome extends SessionFields {
  type: "session.welcome";
  client_id: string;
  role: "controller" | "observer";
}

export interface SafetyStateFrame extends SessionFields {
  type: "safety.state";
  active_trial_id: string | null;
  generation_id: number;
  fault_reason: string | null;
  competing_publishers: string[];
  stamp_ms: number;
}

export interface RobotHealthFrame {
  type: "robot.health";
  connected: boolean;
  ssh_connected: boolean;
  rosbridge_connected: boolean;
  camera_hz: number;
  camera_age_sec: number;
  camera_status: TopicHealthStatus["status"];
  mem_available_mib: number | null;
  swap_free_mib: number | null;
  disk_free_mib: number | null;
  disk_status: "ok" | "warn" | "block" | "unknown";
  wifi_ssid: string | null;
  stamp_ms: number;
}

export interface LaserScanFrame {
  frame_id: string;
  angle_min: number;
  angle_max: number;
  angle_increment: number;
  range_min: number;
  range_max: number;
  ranges: Array<number | null>;
  stamp_sec: number;
}

export interface RadarOdomFrame {
  x: number;
  y: number;
  yaw_rad: number;
  vx: number;
  wz: number;
  stamp_sec: number;
}

export interface RadarWaypointFrame {
  dx: number;
  dy: number;
  hx: number;
  hy: number;
  trial_id: string;
  generation_id: number;
  stamp_ms: number;
  expiry_ms: number;
}

export interface TelemetryRadarFrame {
  type: "telemetry.radar";
  odom: RadarOdomFrame | null;
  scan: LaserScanFrame | null;
  waypoint: RadarWaypointFrame | null;
  extrinsics: { dx: number; dy: number; yaw_offset_rad: number };
}

export type RadarFrame = TelemetryRadarFrame;

export interface TrialStatusFrame {
  type: "trial.status";
  trial_id: string;
  profile_id: string;
  runner_state: string;
  generation_id: number;
  close_hits: number;
  confirm_frames: number;
  message: string;
  stamp_ms: number;
}

export interface EvalStatusFrame extends Pick<EvalJobRecord, "job_id" | "job_type" | "state"> {
  type: "eval.status";
  message: string;
  stamp_ms: number;
}

export interface ConsoleLogFrame {
  type: "console.log";
  job_id: string;
  role: string;
  stream: "stdout" | "stderr";
  line: string;
  stamp_ms: number;
}

export type ServerFrame =
  | SessionWelcome
  | SafetyStateFrame
  | RobotHealthFrame
  | RadarFrame
  | TrialStatusFrame
  | { type: "bag.state"; session: BagSessionRecord }
  | EvalStatusFrame
  | ConsoleLogFrame
  | { type: "error"; code: string; message: string }
  | { type: "pong"; client_mono_ms: number; server_mono_ms: number };
