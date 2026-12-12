"""Models following frozen OpenAPI contract revision 1."""
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel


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
    code: str | None = None
    offending_publishers: list[str] | None = None


class SystemHealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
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
