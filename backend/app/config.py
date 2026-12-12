"""Local runtime settings and process lifetime lock."""
import os
from pathlib import Path
import secrets
from typing import Literal

from pydantic import BaseModel, Field, ConfigDict


BACKEND_DIR = Path(__file__).resolve().parents[1]


class StudioSettings(BaseModel):
    model_config = ConfigDict(frozen=True)
    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: Literal[8000] = 8000
    session_token: str = Field(default_factory=lambda: secrets.token_hex(32), min_length=1, repr=False)
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "127.0.0.1:8000", "localhost", "localhost:8000")
    allowed_origins: tuple[str, ...] = ("http://localhost:5173", "http://127.0.0.1:5173")
    db_path: Path = BACKEND_DIR / "data" / "studio.db"
    lockfile_path: Path = BACKEND_DIR / "data" / "studio.lock"
    default_pc_bag_dir: Path = BACKEND_DIR / "data" / "bags"
    eval_scripts_dir: Path = BACKEND_DIR / "eval_scripts"
    enable_instance_lock: bool = True
    max_v: Literal[0.22] = 0.22
    max_w: Literal[0.55] = 0.55
    linear_y: Literal[0.0] = 0.0
    frame_rate: Literal[4.0] = 4.0
    gate_loop_hz: Literal[20] = 20
    teleop_send_hz: Literal[20] = 20
    teleop_lease_ms: Literal[250] = 250
    auto_waypoint_lease_ms: Literal[1000] = 1000
    auto_waypoint_lease_max_ms: Literal[1200] = 1200
    camera_min_hz: Literal[5.0] = 5.0
    camera_warn_hz: Literal[10.0] = 10.0
    camera_max_age_sec: Literal[1.0] = 1.0
    robot_disk_block_mb: Literal[1536] = 1536
    robot_disk_warn_mb: Literal[2560] = 2560
    recorder_auto_stop_mb: Literal[1280] = 1280
    bag_finalize_timeout_sec: Literal[20] = 20
    robot_mem_available_min_mb: Literal[900] = 900


class InstanceLock:
    def __init__(self, lockfile_path: Path):
        self.path = Path(lockfile_path)
        self._file = None

    def acquire(self) -> None:
        if self._file is not None:
            raise RuntimeError("Duplicate JetAuto Studio backend instance")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise RuntimeError("Duplicate JetAuto Studio backend instance") from exc
        self._file = handle

    def release(self) -> None:
        handle, self._file = self._file, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
