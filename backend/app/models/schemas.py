"""Models following frozen OpenAPI contract revision 1."""
from datetime import datetime
from enum import StrEnum
from typing import Literal, get_args

from pydantic import BaseModel, Field


class SafetyState(StrEnum):
    DISARMED = "DISARMED"
    ARMED_MANUAL = "ARMED_MANUAL"
    ARMED_AUTONOMOUS = "ARMED_AUTONOMOUS"
    ESTOP_LATCHED = "ESTOP_LATCHED"
    FAULT_LOCKED = "FAULT_LOCKED"


class BagSessionState(StrEnum):
    RESERVED = "RESERVED"
    RECORDING = "RECORDING"
    FINALIZING = "FINALIZING"
    FINALIZED = "FINALIZED"
    TRANSFERRING = "TRANSFERRING"
    VERIFIED = "VERIFIED"
    CLEANUP_DONE = "CLEANUP_DONE"
    RECOVERY_NEEDED = "RECOVERY_NEEDED"
    FAILED = "FAILED"


class ErrorResponse(BaseModel):
    detail: str
    code: str = Field(default_factory=str)
    offending_publishers: list[str] = Field(default_factory=list)


class SystemHealthResponse(BaseModel):
    status: Literal["ok"]
    version: str
    host: str
    pid: int
    db_wal_active: bool
    safety_state: SafetyState
    config_revision: int


class PickFolderRequest(BaseModel):
    initial_dir: str | None = None


class PickFolderResponse(BaseModel):
    selected_path: str | None
    cancelled: bool
    free_mib: int | None = None


class RobotConnectRequest(BaseModel):
    host: str
    username: str
    port: int = 22
    auth_mode: Literal['key', 'password'] = 'key'
    key_path: str | None = None
    password: str | None = Field(default=None, repr=False)
    rosbridge_remote_port: int = 9090
    video_port: int = 8080
    profile_name: str | None = None


class RobotResourceMetrics(BaseModel):
    mem_available_mib: int
    swap_free_mib: int
    disk_free_mib: int
    wifi_ssid: str | None = None


class TopicHealthStatus(BaseModel):
    topic: str
    hz: float
    age_sec: float
    status: Literal['healthy', 'warn', 'fault']


class RobotStatusResponse(BaseModel):
    connected: bool
    ssh_connected: bool
    rosbridge_connected: bool
    safety_state: SafetyState
    config_revision: int
    host: str | None = None
    tunneled_rosbridge_port: int | None = None
    video_stream_url: str | None = None
    control_lease_owner: str | None = None
    active_trial_id: str | None = None
    resources: RobotResourceMetrics | None = None
    camera_health: TopicHealthStatus | None = None


RosBringupService = Literal['start_app_node', 'start_app_node.service']
ROS_BRINGUP_SERVICES = frozenset(get_args(RosBringupService))


class RestartRosRequest(BaseModel, extra='forbid'):
    service_name: RosBringupService = 'start_app_node.service'


class RestartRosResponse(BaseModel):
    restarted: bool
    service_name: str
    safety_state: SafetyState
    message: str


class EstopRequest(BaseModel):
    reason: str = 'operator_button'
    client_id: str | None = None


class ClearLatchRequest(BaseModel):
    client_id: str
    keys_idle: bool
    confirm_clear: bool
    control_lease_id: str | None = Field(default=None, repr=False)


class ArmManualRequest(BaseModel):
    client_id: str
    control_lease_id: str | None = Field(default=None, repr=False)


class ArmManualResponse(BaseModel):
    safety_state: SafetyState
    control_lease_id: str
    session_epoch: int
    teleop_lease_ms: Literal[250]
    max_v: float
    max_w: float


class DisarmRequest(BaseModel):
    client_id: str | None = None
    reason: str = 'operator_disarm'


class SafetyStateResponse(BaseModel):
    safety_state: SafetyState
    session_epoch: int
    config_revision: int
    lease_owner: str | None = None
    control_lease_id: str | None = None
    active_trial_id: str | None = None
    reason: str | None = None
    ssh_fallback_used: bool = False


class ControlLeasePayload(BaseModel):
    client_id: str
    role: Literal['controller', 'observer']
    control_lease_id: str | None
    lease_owner_client_id: str | None
    session_epoch: int
    safety_state: SafetyState
    config_revision: int


class CaptureGoalRequest(BaseModel, strict=True):
    filename: str
    topic: str = "/astra_cam/rgb/image_raw"
    overwrite: bool = False


class CaptureGoalResponse(BaseModel):
    filename: str
    saved_robot_path: str
    preview_data_url: str | None = None
    width: int | None = None
    height: int | None = None
    captured_at: datetime


class RobotParamsResponse(BaseModel):
    max_v: float
    max_w: float
    frame_rate: float
    config_revision: int
    editable: bool
    robot_yaml_path: str


class RobotParamsUpdateRequest(BaseModel, strict=True):
    max_v: float = Field(ge=0.05, le=0.22)
    max_w: float = Field(ge=0.10, le=0.55)
    frame_rate: float = Field(ge=1.0, le=10.0)


class ProfileSummary(BaseModel):
    id: str
    name: str = Field(default_factory=str)
    category: str = Field(default_factory=str)
    schema_version: str
    adapter_type: str
    execution_target: Literal["robot", "local_pc"]
    recording_policy: Literal["required", "optional", "none"]
    resource_claims: list[str] = Field(default_factory=list)
    bag_preset: str | None = None


class ProfileListResponse(BaseModel):
    profiles: list[ProfileSummary]


class SelectOption(BaseModel):
    label: str
    value: str | int | float


class ActionButton(BaseModel):
    label: str = Field(default_factory=str)
    endpoint: str = Field(default_factory=str)


class ProfileParameterSpec(BaseModel):
    key: str
    label: str
    description: str | None = None
    widget: Literal["text", "integer", "number", "boolean", "select", "select_dynamic",
                    "robot_file", "robot_dir", "local_file"]
    default: str | int | float | bool
    required: bool = False
    min: float | None = None
    max: float | None = None
    step: float | None = None
    source: str | None = None
    root: str | None = None
    allowed_extensions: list[str] = Field(default_factory=list)
    options: list[SelectOption] = Field(default_factory=list)
    action_button: ActionButton | None = None


class ProfileSensorStreamSpec(BaseModel):
    topic: str
    msg_type: str
    frame_id: str
    encoding: str | None = None
    unit: str | None = None


class ProfileSensorContract(BaseModel):
    streams: list[ProfileSensorStreamSpec] = Field(min_length=1)
    max_timestamp_skew_sec: float = Field(gt=0)
    sync_policy: Literal["approximate_time", "latest_fresh_drop_stale"] | None = None
    on_sensor_loss: Literal["fault_lock", "soft_stop"]


class ProfileDefinition(ProfileSummary):
    schema_version: Literal["1.0"]
    description: str | None = None
    resource_claims: list[str] = Field(...)
    preflight: dict
    artifacts: dict | None = None
    sensor_contract: ProfileSensorContract | None = None
    ui_extension_id: str | None = None
    processes: list[dict]
    parameters: list[ProfileParameterSpec]


class DynamicOption(BaseModel):
    label: str
    value: str


class DynamicOptionsResponse(BaseModel):
    source: str
    options: list[DynamicOption]


class WeightUploadResponse(BaseModel):
    model_key: str
    remote_path: str
    sha256: str
    size_bytes: int
    registered_in_models_yaml: bool
    robot_free_mib_after: int


class ProfileLaunchRequest(BaseModel, strict=True):
    client_id: str
    parameters: dict[str, str | int | float | bool]
    # Optional proof: omission still requires the active controller's client_id.
    control_lease_id: str | None = Field(default=None, repr=False)
    record_bag: bool = True
    bag_experiment_group: str = "default_exp"
    bag_prefix: str = "run"
    bag_tag: str = "vint"
    pc_dest_dir: str | None = None
    auto_delete_robot_copy: bool = False


class TrialLaunchResponse(BaseModel):
    trial_id: str
    profile_id: str
    generation_id: int
    safety_state: SafetyState
    bag_session_id: str | None = None
    started_at: datetime


class TrialStopRequest(BaseModel):
    reason: str = "operator_stop"


class TrialStopResponse(BaseModel):
    trial_id: str
    stopped: bool
    safety_state: SafetyState
    bag_session_id: str | None = None


class BagPresetSummary(BaseModel):
    id: str
    label: str
    topics: list[str]
    estimated_mb_per_min: float
    bandwidth_warning: str | None = None


class BagStartRequest(BaseModel):
    experiment_group: str
    prefix: str
    tag: str
    preset_id: str
    pc_dest_dir: str
    auto_delete_robot_copy: bool = False


class BagSessionRecord(BaseModel):
    session_id: str
    experiment_group: str
    filename: str
    preset_id: str
    state: BagSessionState
    robot_path: str
    pc_dest_dir: str
    pc_final_path: str | None = None
    remote_sha256: str | None = None
    local_sha256: str | None = None
    size_bytes: int | None = None
    message_count: int | None = None
    auto_delete_robot_copy: bool
    remote_deleted: bool = False
    error_message: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class BagSessionListResponse(BaseModel):
    sessions: list[BagSessionRecord]
    presets: list[BagPresetSummary]


class EvalCompareRequest(BaseModel):
    ref_bag_path: str
    vint_bag_path: str
    goal_thresh: float = 0.50
    speed: float = 0.85
    generate_gif: bool = True


class EvalExtractRequest(BaseModel):
    input_dir: str
    rate_hz: float = 4.0
    max_pause_sec: float = 4.0
    force: bool = False


class EvalJobRecord(BaseModel):
    job_id: str
    job_type: Literal['compare', 'extract']
    state: Literal['QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED']
    job_dir: str
    return_code: int | None = None
    error_message: str | None = None
    created_at: str
    completed_at: str | None = None


class EvalCompareMetrics(BaseModel):
    schema_version: Literal['1.0']
    reached_goal: bool | None = None
    final_goal_dist_m: float | None = None
    path_length_ref_m: float | None = None
    path_length_vint_m: float | None = None
    spl_ref: float
    spl_euclid: float
    # The comparison script reports None when no scan clearance is available.
    min_clearance_m: float | None = None


class RunManifest(BaseModel):
    schema_version: Literal['1.0'] = '1.0'
    job_id: str
    script_path: str
    script_sha256: str
    argv: list[str]
    input_hashes: dict[str, str]
    termination_reason: str | None = None
    created_at: str


class EvalArtifactInfo(BaseModel):
    filename: str
    media_type: str
    size_bytes: int
    url: str


class EvalJobDetail(BaseModel):
    job: EvalJobRecord
    metrics: EvalCompareMetrics | None = None
    run_manifest: RunManifest | None = None
    artifacts: list[EvalArtifactInfo]
