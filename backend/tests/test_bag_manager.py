"""Receipt ordering and real ROS1 readability protect the only robot copy."""
import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from rosbags.rosbag1 import Writer
from rosbags.typesys import Stores, get_typestore

from app.db import StudioDB
from app.services.bag_manager import BagSessionManager


class FakeBagTransport:
    is_connected = True
    host = 'robot'
    tunneled_port = None

    def __init__(self, remote_bytes=b'', remote_sha=None, on_delete=None):
        self.remote_bytes = remote_bytes
        self.remote_sha = remote_sha or hashlib.sha256(remote_bytes).hexdigest()
        self.on_delete = on_delete or (lambda path: None)
        self.files = set()
        self.commands = []
        self.disk_free_mib = 1536
        self.active = False
        self.exit_code = 0
        self.job_id = None

    async def ensure_remote_dir(self, path):
        pass

    async def disconnect(self):
        self.is_connected = False

    async def ssh_zero_velocity(self, reason='estop'):
        pass

    async def probe_system_health(self):
        return SimpleNamespace(disk_free_mib=self.disk_free_mib, mem_available_mib=1000,
                               swap_free_mib=0, wifi_ssid=None)

    async def list_remote_files(self, path):
        return sorted(self.files)

    async def run_supervisor_cmd(self, payload):
        self.commands.append(payload)
        if payload['action'] == 'start_job':
            self.job_id = payload['job_id']
            self.files.add(Path(payload['argv'][3]).name)
            return {'ok': True, 'job': {'job_id': self.job_id, 'state': 'RUNNING'}}
        job = {'job_id': self.job_id, 'state': 'STOPPED', 'exit_code': self.exit_code}
        if self.active:
            self.files.add(next(f for f in self.files if f.endswith('.bag')) + '.active')
        if payload['action'] == 'stop_job':
            assert payload['estop'] is False
            return {'ok': True, 'job': job}
        return {'ok': True, 'jobs': {self.job_id: job}}

    async def remote_sha256(self, path):
        return self.remote_sha

    async def sftp_get_atomic(self, remote_path, local_path):
        Path(local_path).write_bytes(self.remote_bytes)

    async def delete_remote_file(self, path):
        self.on_delete(path)


def database(tmp_path):
    db = StudioDB(tmp_path / 'studio.db')
    db.init_schema()
    return db


def rosbag_bytes(tmp_path, messages=True):
    path = tmp_path / ('valid.bag' if messages else 'empty.bag')
    store = get_typestore(Stores.ROS1_NOETIC)
    with Writer(path) as writer:
        conn = writer.add_connection('/test', 'std_msgs/msg/String', typestore=store)
        if messages:
            msg = store.types['std_msgs/msg/String'](data='recorded')
            writer.write(conn, 1_000_000_000, store.serialize_ros1(msg, conn.msgtype))
    return path.read_bytes()


@pytest.mark.asyncio
async def test_corrupt_bag_with_matching_size_and_sha_never_deletes_remote_copy(tmp_path):
    db = StudioDB(tmp_path / "studio.db")
    db.init_schema()
    corrupt_bytes = b"NOT_A_VALID_ROSBAG_V2_HEADER" * 20
    sha = hashlib.sha256(corrupt_bytes).hexdigest()
    deleted_remote = []
    fake_transport = FakeBagTransport(remote_bytes=corrupt_bytes, remote_sha=sha, on_delete=deleted_remote.append)
    mgr = BagSessionManager(db=db, transport=fake_transport)
    rec = await mgr.reserve_and_start("exp1", "short_01", "vint", "short_horizon_rgb_lidar", tmp_path / "pc_bags", auto_delete_robot_copy=True)
    done = await mgr.stop_and_sync(rec.session_id)
    assert done.state == "RECOVERY_NEEDED"
    assert deleted_remote == []
    assert not (tmp_path / 'pc_bags' / rec.filename).exists()


@pytest.mark.asyncio
async def test_atomic_reservations_across_managers_and_existing_collisions(tmp_path):
    db, transport = database(tmp_path), FakeBagTransport()
    managers = [BagSessionManager(db, transport), BagSessionManager(db, transport)]
    async def start(manager):
        return await manager.reserve_and_start('exp1', 'short_01', 'vint', 'short_horizon_rgb_lidar', tmp_path, False)
    records = await asyncio.gather(*(start(m) for m in managers))
    assert {r.filename for r in records} == {'short_01_vint01.bag', 'short_01_vint02.bag'}
    transport.files.update({'short_01_vint03.bag', 'short_01_vint04.bag.active'})
    (tmp_path / 'short_01_vint05.bag').touch()
    (tmp_path / 'short_01_vint06.bag.part').touch()
    rec = await start(managers[0])
    assert rec.filename == 'short_01_vint07.bag'
    cmd = transport.commands[-1]
    assert cmd['job_id'] == rec.session_id
    assert cmd['role'] == 'recorder' and cmd['stop_policy'] == 'SIGINT_ONLY'
    assert cmd['argv'][:4] == ['rosbag', 'record', '-O', rec.robot_path]


@pytest.mark.asyncio
async def test_disk_admission_and_unsafe_names_fail_before_start(tmp_path):
    transport = FakeBagTransport()
    transport.disk_free_mib = 1535
    mgr = BagSessionManager(database(tmp_path), transport)
    with pytest.raises(HTTPException) as exc:
        await mgr.reserve_and_start('exp1', 'run', 'vint', 'short_horizon_rgb_lidar', tmp_path, False)
    assert exc.value.status_code == 409
    for field in range(3):
        args = ['exp1', 'run', 'vint']
        args[field] = '../bad;name'
        with pytest.raises(HTTPException) as exc:
            await mgr.reserve_and_start(*args, 'short_horizon_rgb_lidar', tmp_path, False)
        assert exc.value.status_code == 422
    assert transport.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['active', 'exit', 'sha', 'zero'])
async def test_finalize_and_integrity_failures_preserve_remote(tmp_path, failure):
    deleted = []
    transport = FakeBagTransport(rosbag_bytes(tmp_path, messages=failure != 'zero'), on_delete=deleted.append)
    transport.active = failure == 'active'
    transport.exit_code = 1 if failure == 'exit' else 0
    if failure == 'sha':
        transport.remote_sha = 'a' * 64
    mgr = BagSessionManager(database(tmp_path), transport, finalize_timeout_sec=0.03, poll_interval_sec=0.005)
    rec = await mgr.reserve_and_start('exp1', 'run', 'vint', 'short_horizon_rgb_lidar', tmp_path / 'dest', True)
    done = await mgr.stop_and_sync(rec.session_id)
    assert done.state == 'RECOVERY_NEEDED'
    assert deleted == []
    assert not (tmp_path / 'dest' / rec.filename).exists()
    with mgr.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM deletion_receipts').fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('auto_delete', [True, False])
async def test_valid_bag_receipt_commits_before_optional_remote_delete(tmp_path, auto_delete):
    db = database(tmp_path)
    deleted = []
    def check_receipt(path):
        with db.connect() as conn:
            receipt = conn.execute('SELECT * FROM deletion_receipts').fetchone()
            assert receipt['state'] == 'VERIFIED'
            assert receipt['remote_sha256'] == receipt['local_sha256']
            assert receipt['message_count'] == receipt['connections'] == receipt['index_readable'] == 1
        deleted.append(path)
    payload = rosbag_bytes(tmp_path)
    transport = FakeBagTransport(payload, on_delete=check_receipt)
    mgr = BagSessionManager(db, transport)
    rec = await mgr.reserve_and_start('exp1', 'run', 'vint', 'short_horizon_rgb_lidar', tmp_path / 'dest', auto_delete)
    done = await mgr.stop_and_sync(rec.session_id)
    assert done.state == ('CLEANUP_DONE' if auto_delete else 'VERIFIED')
    assert done.remote_deleted == auto_delete
    assert Path(done.pc_final_path).read_bytes() == payload
    assert not Path(done.pc_final_path + '.part').exists()
    assert len(deleted) == int(auto_delete)
    # Repeated stop cannot signal or delete twice, including after service recreation.
    again = await BagSessionManager(db, transport).stop_and_sync(rec.session_id)
    assert again == done
    assert len(deleted) == int(auto_delete)


def test_bag_rest_and_websocket_events(tmp_path):
    from app.config import StudioSettings
    from app.main import create_app
    settings = StudioSettings(db_path=tmp_path / 'api.db', enable_instance_lock=False, session_token='test-token')
    app = create_app(settings, transport=FakeBagTransport(rosbag_bytes(tmp_path)))
    headers = {'Authorization': 'Bearer test-token', 'Origin': 'http://localhost:5173'}
    with TestClient(app, base_url='http://127.0.0.1:8000', headers=headers) as client:
        with client.websocket_connect('/ws?client_id=bag-test&token=test-token', headers={'Origin': 'http://localhost:5173', 'Host': '127.0.0.1:8000'}) as ws:
            listing = client.get('/api/bags')
            assert listing.status_code == 200
            assert listing.json()['presets'][0]['bandwidth_warning']
            started = client.post('/api/bags/start', json=dict(experiment_group='exp1', prefix='run', tag='ref', preset_id='short_horizon_rgb_lidar', pc_dest_dir=str(tmp_path / 'dest')))
            assert started.status_code == 200
            sid = started.json()['session_id']
            done = client.post(f'/api/bags/{sid}/stop')
            assert done.status_code == 200 and done.json()['state'] == 'VERIFIED'
            assert len(client.get('/api/bags').json()['sessions']) == 1
            assert client.post('/api/bags/missing/stop').status_code == 404
            while True:
                event = ws.receive_json()
                if event['type'] == 'bag.state' and event['session']['state'] == 'VERIFIED':
                    assert event['session']['session_id'] == sid
                    break


@pytest.mark.asyncio
async def test_two_managers_cannot_finalize_the_same_recorder_twice(tmp_path):
    transport = FakeBagTransport(rosbag_bytes(tmp_path))
    db = database(tmp_path)
    mgr = BagSessionManager(db, transport)
    record = await mgr.reserve_and_start('exp1', 'run', 'vint', 'short_horizon_rgb_lidar', tmp_path / 'dest', False)
    entered, release = asyncio.Event(), asyncio.Event()
    original = transport.run_supervisor_cmd
    async def delayed_stop(payload):
        if payload['action'] == 'stop_job':
            entered.set()
            await release.wait()
        return await original(payload)
    transport.run_supervisor_cmd = delayed_stop
    first = asyncio.create_task(mgr.stop_and_sync(record.session_id))
    await entered.wait()
    try:
        with pytest.raises(HTTPException) as exc:
            await BagSessionManager(db, transport).stop_and_sync(record.session_id)
        assert exc.value.status_code == 409
    finally:
        release.set()
        done = await first
    assert done.state == 'VERIFIED'
    assert sum(c['action'] == 'stop_job' for c in transport.commands) == 1


@pytest.mark.asyncio
async def test_receipt_database_failure_never_deletes_verified_remote(tmp_path):
    db = database(tmp_path)
    with db.connect() as conn:
        conn.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON deletion_receipts BEGIN SELECT RAISE(ABORT, 'disk write failure'); END")
    deleted = []
    transport = FakeBagTransport(rosbag_bytes(tmp_path), on_delete=deleted.append)
    mgr = BagSessionManager(db, transport)
    record = await mgr.reserve_and_start('exp1', 'run', 'vint', 'short_horizon_rgb_lidar', tmp_path / 'dest', True)
    done = await mgr.stop_and_sync(record.session_id)
    assert done.state == 'RECOVERY_NEEDED' and deleted == []
    assert done.remote_deleted is False


@pytest.mark.asyncio
async def test_restart_retains_uncertain_recorder_and_reservation(tmp_path):
    db, transport = database(tmp_path), FakeBagTransport()
    mgr = BagSessionManager(db, transport)
    record = await mgr.reserve_and_start('exp1', 'run', 'vint', 'short_horizon_rgb_lidar', tmp_path, False)
    restarted = BagSessionManager(db, transport)
    await restarted.recover_interrupted()
    assert (await restarted.get(record.session_id)).state == 'RECOVERY_NEEDED'
    next_record = await restarted.reserve_and_start('exp1', 'run', 'vint', 'short_horizon_rgb_lidar', tmp_path, False)
    assert next_record.filename == 'run_vint02.bag'


@pytest.mark.asyncio
async def test_local_flush_failure_prevents_publication_and_remote_deletion(tmp_path, monkeypatch):
    deleted = []
    transport = FakeBagTransport(rosbag_bytes(tmp_path), on_delete=deleted.append)
    mgr = BagSessionManager(database(tmp_path), transport)
    record = await mgr.reserve_and_start('exp1', 'run', 'vint', 'short_horizon_rgb_lidar', tmp_path / 'dest', True)
    def disk_failure(fd):
        raise OSError('Local disk flush failed')
    monkeypatch.setattr('app.services.bag_manager.os.fsync', disk_failure)
    done = await mgr.stop_and_sync(record.session_id)
    assert done.state == 'RECOVERY_NEEDED' and deleted == []
    assert not (tmp_path / 'dest' / record.filename).exists()
