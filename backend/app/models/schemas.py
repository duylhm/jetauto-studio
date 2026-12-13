"""Models following frozen OpenAPI contract revision 1."""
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
