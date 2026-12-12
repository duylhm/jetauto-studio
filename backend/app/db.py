"""Durable local state. Each connection is transactional and always closed."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS connection_profiles (
 id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, host TEXT NOT NULL,
 port INTEGER NOT NULL DEFAULT 22, username TEXT NOT NULL, auth_mode TEXT NOT NULL DEFAULT 'key',
 key_path TEXT, rosbridge_remote_port INTEGER NOT NULL DEFAULT 9090,
 video_port INTEGER NOT NULL DEFAULT 8080, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS bag_sessions (
 session_id TEXT PRIMARY KEY, experiment_group TEXT NOT NULL, filename TEXT NOT NULL,
 preset_id TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
 ('RESERVED','RECORDING','FINALIZING','FINALIZED','TRANSFERRING','VERIFIED','CLEANUP_DONE','RECOVERY_NEEDED','FAILED')),
 robot_path TEXT NOT NULL, pc_dest_dir TEXT NOT NULL, pc_final_path TEXT,
 remote_sha256 TEXT, local_sha256 TEXT, size_bytes INTEGER, message_count INTEGER,
 auto_delete_robot_copy INTEGER NOT NULL DEFAULT 0 CHECK(auto_delete_robot_copy IN (0,1)),
 remote_deleted INTEGER NOT NULL DEFAULT 0 CHECK(remote_deleted IN (0,1)), error_message TEXT,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS bag_sessions_state_idx ON bag_sessions(state);
CREATE TABLE IF NOT EXISTS filename_reservations (
 filename TEXT PRIMARY KEY, session_id TEXT NOT NULL UNIQUE REFERENCES bag_sessions(session_id),
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS deletion_receipts (
 session_id TEXT PRIMARY KEY REFERENCES bag_sessions(session_id),
 state TEXT NOT NULL CHECK(state = 'VERIFIED'),
 remote_sha256 TEXT NOT NULL CHECK(length(remote_sha256) = 64),
 local_sha256 TEXT NOT NULL CHECK(local_sha256 = remote_sha256),
 message_count INTEGER NOT NULL CHECK(message_count > 0),
 connections INTEGER NOT NULL CHECK(connections > 0),
 index_readable INTEGER NOT NULL CHECK(index_readable = 1),
 auto_delete_robot_copy INTEGER NOT NULL CHECK(auto_delete_robot_copy = 1),
 verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS eval_jobs (
 job_id TEXT PRIMARY KEY, job_type TEXT NOT NULL CHECK(job_type IN ('compare','extract')),
 state TEXT NOT NULL CHECK(state IN ('QUEUED','RUNNING','SUCCEEDED','FAILED')),
 job_dir TEXT NOT NULL, return_code INTEGER, error_message TEXT, request_json TEXT,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TEXT
);
CREATE INDEX IF NOT EXISTS eval_jobs_state_idx ON eval_jobs(state);
CREATE TABLE IF NOT EXISTS run_manifests (
 job_id TEXT PRIMARY KEY REFERENCES eval_jobs(job_id), schema_version TEXT NOT NULL DEFAULT '1.0',
 script_path TEXT NOT NULL, script_sha256 TEXT NOT NULL, argv TEXT NOT NULL,
 input_hashes TEXT NOT NULL, manifest_json TEXT,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


class StudioDB:
    def __init__(self, db_path: Path):
        self.path = Path(db_path)

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    def wal_active(self) -> bool:
        with self.connect() as conn:
            return conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
