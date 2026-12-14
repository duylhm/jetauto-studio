"""Durable recorder lifecycle; deletion requires a committed verification receipt."""
import asyncio
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
from uuid import uuid4

from fastapi import HTTPException
from rosbags.rosbag1 import Reader
import yaml

from app.db import StudioDB
from app.models.schemas import BagPresetSummary, BagSessionRecord, BagSessionListResponse
from app.services.robot_transport import RobotTransport
from app.services.safety_coordinator import SafetyCoordinator


def sha256_file(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_rosbag1_readable(path: Path) -> tuple[bool, int, int]:
    """Check index and read every message/chunk, including decompression errors."""
    try:
        with Reader(path) as reader:
            connections, messages = len(reader.connections), reader.message_count
            actual = sum(1 for _ in reader.messages())
            return connections > 0 and messages > 0 and actual == messages, connections, messages
    except Exception:
        return False, 0, 0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def publish_verified_bag(part: Path, final: Path) -> None:
    # Make file contents durable before a receipt can authorize remote deletion.
    with part.open('r+b') as stream:
        os.fsync(stream.fileno())
    os.replace(part, final)
    if os.name != 'nt':
        directory_fd = os.open(final.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


class BagSessionManager:
    def __init__(self, db: StudioDB, transport: RobotTransport,
                 presets_path: Path = Path(__file__).resolve().parents[3] / 'profiles/bag_presets.yaml',
                 coordinator: SafetyCoordinator | None = None, *,
                 robot_bag_dir: str = '/home/jetauto/bags', finalize_timeout_sec: float = 20,
                 poll_interval_sec: float = 0.2):
        self.db, self.transport, self.coordinator = db, transport, coordinator
        self.robot_bag_dir = PurePosixPath(robot_bag_dir)
        self.finalize_timeout_sec = min(20, max(0.001, finalize_timeout_sec))
        self.poll_interval_sec = poll_interval_sec
        raw = yaml.safe_load(Path(presets_path).read_text(encoding='utf-8'))
        self.presets = {key: BagPresetSummary(id=key, label=value.get('label', key),
            topics=value['topics'], estimated_mb_per_min=value['estimated_mb_per_min'],
            bandwidth_warning=value.get('warning')) for key, value in raw.items()}
        self._stop_locks: dict[str, asyncio.Lock] = {}

    def _get(self, session_id):
        with self.db.connect() as conn:
            row = conn.execute('SELECT * FROM bag_sessions WHERE session_id=?', (session_id,)).fetchone()
        if row is None:
            raise HTTPException(404, 'Unknown bag session')
        return BagSessionRecord.model_validate(dict(row))

    async def get(self, session_id):
        return await asyncio.to_thread(self._get, session_id)

    async def list_sessions(self):
        def read():
            with self.db.connect() as conn:
                return [BagSessionRecord.model_validate(dict(row)) for row in conn.execute(
                    'SELECT * FROM bag_sessions ORDER BY created_at, session_id')]
        return BagSessionListResponse(sessions=await asyncio.to_thread(read), presets=list(self.presets.values()))

    def _update(self, session_id, state, **fields):
        fields.update(state=state, updated_at=utc_now())
        with self.db.connect() as conn:
            conn.execute('UPDATE bag_sessions SET ' + ', '.join(f'{key}=?' for key in fields)
                         + ' WHERE session_id=?', (*fields.values(), session_id))
        return self._get(session_id)

    async def _state(self, session_id, state, **fields):
        record = await asyncio.to_thread(self._update, session_id, state, **fields)
        if self.coordinator:
            await self.coordinator.broadcast(dict(type='bag.state', session=record.model_dump(mode='json')))
        return record

    def _reserve(self, group, prefix, tag, preset_id, dest, auto_delete, remote_files):
        # BEGIN IMMEDIATE serializes separate manager instances/processes as well
        # as concurrent requests. No network awaits occur while holding this lock.
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            number = 1
            while True:
                filename = f'{prefix}_{tag}{number:02d}.bag'
                if (filename not in remote_files and filename + '.active' not in remote_files
                        and not (dest / filename).exists() and not (dest / (filename + '.part')).exists()
                        and not conn.execute('SELECT 1 FROM filename_reservations WHERE filename=?', (filename,)).fetchone()):
                    break
                number += 1
            session_id = 'bag-' + uuid4().hex
            robot_path = str(self.robot_bag_dir / group / filename)
            now = utc_now()
            conn.execute('''INSERT INTO bag_sessions
                (session_id,experiment_group,filename,preset_id,state,robot_path,pc_dest_dir,
                 auto_delete_robot_copy,created_at,updated_at) VALUES (?,?,?,?,'RESERVED',?,?,?,?,?)''',
                (session_id, group, filename, preset_id, robot_path, str(dest), int(auto_delete), now, now))
            conn.execute('INSERT INTO filename_reservations (filename,session_id) VALUES (?,?)', (filename, session_id))
        return self._get(session_id)

    async def reserve_and_start(self, experiment_group: str, prefix: str, tag: str,
                                preset_id: str, pc_dest_dir: Path, auto_delete_robot_copy: bool = False):
        if any(not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', name) for name in (experiment_group, prefix, tag)):
            raise HTTPException(422, 'Invalid experiment group, prefix or tag')
        if preset_id not in self.presets:
            raise HTTPException(422, 'Unknown bag preset')
        try:
            metrics = await self.transport.probe_system_health()
            if metrics.disk_free_mib < 1536:
                raise HTTPException(409, 'Recording requires at least 1536 MiB free')
            directory = str(self.robot_bag_dir / experiment_group)
            await self.transport.ensure_remote_dir(directory)
            remote_files = set(await self.transport.list_remote_files(directory))
            dest = Path(pc_dest_dir).resolve()
            await asyncio.to_thread(dest.mkdir, parents=True, exist_ok=True)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(409, 'Recorder preflight failed') from exc
        record = await asyncio.to_thread(self._reserve, experiment_group, prefix, tag, preset_id,
                                         dest, auto_delete_robot_copy, remote_files)
        try:
            await self._state(record.session_id, 'RESERVED')
            response = await self.transport.run_supervisor_cmd(dict(action='start_job',
                job_id=record.session_id, role='recorder', stop_policy='SIGINT_ONLY',
                argv=['rosbag', 'record', '-O', record.robot_path, *self.presets[preset_id].topics],
                cwd=directory, env={}))
            if response.get('ok') is not True or response.get('job', {}).get('state') != 'RUNNING':
                raise RuntimeError('Recorder did not start')
            return await self._state(record.session_id, 'RECORDING')
        except (Exception, asyncio.CancelledError) as exc:
            await self._state(record.session_id, 'RECOVERY_NEEDED', error_message=str(exc) or 'Start cancelled')
            raise

    async def _finalize(self, record):
        async with asyncio.timeout(self.finalize_timeout_sec):
            result = await self.transport.run_supervisor_cmd(dict(action='stop_job', job_id=record.session_id, estop=False))
            while True:
                if result.get('ok') is not True:
                    raise RuntimeError('Recorder status unavailable')
                job = result.get('job') or result.get('jobs', {}).get(record.session_id, {})
                code = job.get('exit_code')
                if code is not None and code != 0:
                    raise RuntimeError('Recorder exited unsuccessfully')
                files = await self.transport.list_remote_files(str(PurePosixPath(record.robot_path).parent))
                if (job.get('state') in ('STOPPED', 'EXITED') and code == 0
                        and record.filename + '.active' not in files and record.filename in files):
                    return
                await asyncio.sleep(self.poll_interval_sec)
                result = await self.transport.run_supervisor_cmd(dict(action='list_jobs'))

    def _receipt(self, session_id, connections):
        with self.db.connect() as conn:
            conn.execute('''INSERT INTO deletion_receipts
                (session_id,state,remote_sha256,local_sha256,message_count,connections,index_readable,auto_delete_robot_copy)
                SELECT session_id,'VERIFIED',remote_sha256,local_sha256,message_count,?,1,auto_delete_robot_copy
                FROM bag_sessions WHERE session_id=? AND state='VERIFIED' ''', (connections, session_id))
        # Read using a fresh connection: the receipt must already be committed.
        with self.db.connect() as conn:
            if not conn.execute('SELECT 1 FROM deletion_receipts WHERE session_id=?', (session_id,)).fetchone():
                raise RuntimeError('No committed deletion receipt')

    def _claim_finalization(self, session_id):
        with self.db.connect() as conn:
            return conn.execute("UPDATE bag_sessions SET state='FINALIZING',updated_at=? "
                "WHERE session_id=? AND state='RECORDING'", (utc_now(), session_id)).rowcount == 1

    async def stop_and_sync(self, session_id: str):
        async with self._stop_locks.setdefault(session_id, asyncio.Lock()):
            record = await self.get(session_id)
            if record.state in ('VERIFIED', 'CLEANUP_DONE', 'RECOVERY_NEEDED', 'FAILED'):
                return record
            # CAS protects against separate manager instances, not just this
            # instance's async lock. Startup recovery handles interrupted rows.
            if not await asyncio.to_thread(self._claim_finalization, session_id):
                raise HTTPException(409, 'Bag session is already being finalized')
            try:
                await self._state(session_id, 'FINALIZING')
                await self._finalize(record)
                await self._state(session_id, 'FINALIZED')
                remote_sha = await self.transport.remote_sha256(record.robot_path)
                if not re.fullmatch('[0-9a-f]{64}', remote_sha):
                    raise ValueError('Invalid remote SHA-256')
                await self._state(session_id, 'TRANSFERRING', remote_sha256=remote_sha)
                final = Path(record.pc_dest_dir) / record.filename
                part = Path(str(final) + '.part')
                # Transport may itself use .part internally; its published target
                # is still .bag.part here, never an unverified final .bag.
                await self.transport.sftp_get_atomic(record.robot_path, part)
                local_sha = await asyncio.to_thread(sha256_file, part)
                if local_sha != remote_sha:
                    raise ValueError('Bag SHA-256 mismatch')
                ok, connections, messages = await asyncio.to_thread(verify_rosbag1_readable, part)
                if not ok:
                    raise ValueError('Unreadable or empty ROS1 bag')
                size = await asyncio.to_thread(lambda: part.stat().st_size)
                if final.exists():
                    raise FileExistsError('Local final bag already exists')
                await asyncio.to_thread(publish_verified_bag, part, final)
                await self._state(session_id, 'VERIFIED', pc_final_path=str(final),
                    local_sha256=local_sha, size_bytes=size, message_count=messages, error_message=None)
                if record.auto_delete_robot_copy:
                    await asyncio.to_thread(self._receipt, session_id, connections)
                    await self.transport.delete_remote_file(record.robot_path)
                    return await self._state(session_id, 'CLEANUP_DONE', remote_deleted=1)
                return await self.get(session_id)
            except asyncio.CancelledError:
                await self._state(session_id, 'RECOVERY_NEEDED', error_message='Sync cancelled')
                raise
            except Exception as exc:
                return await self._state(session_id, 'RECOVERY_NEEDED', error_message=str(exc) or type(exc).__name__)

    async def recover_interrupted(self):
        """On backend restart preserve uncertain remote recordings for inspection."""
        sessions = (await self.list_sessions()).sessions
        for record in sessions:
            if record.state in ('RESERVED', 'RECORDING', 'FINALIZING', 'FINALIZED', 'TRANSFERRING'):
                await self._state(record.session_id, 'RECOVERY_NEEDED', error_message='Backend restarted during recording/sync')
