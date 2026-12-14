"""Real isolated subprocesses, provenance, metrics and artifact confinement."""
import asyncio
import hashlib
import json
from pathlib import Path
import sys

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.db import StudioDB
from app.services.eval_runner import EvalRunner


SCRIPT = '''import argparse, json
from pathlib import Path
p = argparse.ArgumentParser()
for name in ['ref', 'vint', 'out-dir', 'input-dir', 'output-dir', 'qa-dir', 'goal-thresh', 'speed', 'rate', 'max-pause-sec']:
    p.add_argument('--' + name)
p.add_argument('--gif', action='store_true')
p.add_argument('--force', action='store_true')
a = p.parse_args()
d = Path(a.out_dir or a.qa_dir)
d.mkdir(parents=True, exist_ok=True)
(d / 'args.json').write_text(json.dumps(vars(a)))
(d / 'plot.png').write_bytes(b'PNG-data')
(d / 'demo.gif').write_bytes(b'GIF-data')
if a.ref:
    (d / 'trial_metrics.json').write_text(json.dumps(dict(schema_version='1.0', success=True, goal_error_m=0.2, ref_len_m=2.0, vint_len_m=2.5, spl_ref=0.8, spl_euclid=0.7, min_clearance_m=None)))
print('evaluation completed', flush=True)
'''


def setup_runner(tmp_path, coordinator=None):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    for name in ['compare_vint_demo.py', 'extract_jetauto_bag.py']:
        (scripts / name).write_bytes(SCRIPT.encode())
    db = StudioDB(tmp_path / 'studio.db')
    db.init_schema()
    return EvalRunner(db, scripts_dir=scripts, jobs_dir=tmp_path / 'jobs', coordinator=coordinator, python_executable=sys.executable)


async def wait_done(runner, job_id):
    async with asyncio.timeout(15):
        while (detail := await runner.get_detail(job_id)).job.state in ('QUEUED', 'RUNNING'):
            await asyncio.sleep(0.01)
        if task := runner._tasks.get(job_id):
            await asyncio.gather(task, return_exceptions=True)
    return await runner.get_detail(job_id)


@pytest.mark.asyncio
async def test_compare_metrics_manifest_hashes_and_streaming(tmp_path):
    class Events:
        def __init__(self):
            self.frames = []
        async def broadcast(self, frame):
            self.frames.append(frame)
    events = Events()
    runner = setup_runner(tmp_path, events)
    ref, vint = tmp_path / 'ref.bag', tmp_path / 'vint.bag'
    ref.write_bytes(b'reference input')
    vint.write_bytes(b'vint input')
    job = await runner.start_compare(ref, vint)
    detail = await wait_done(runner, job.job_id)
    assert detail.job.state == 'SUCCEEDED'
    assert detail.metrics.reached_goal is True
    assert detail.metrics.final_goal_dist_m == 0.2
    assert detail.metrics.path_length_ref_m == 2.0 and detail.metrics.path_length_vint_m == 2.5
    assert detail.metrics.spl_ref == 0.8 and detail.metrics.spl_euclid == 0.7
    assert detail.metrics.min_clearance_m is None
    manifest = json.loads((Path(job.job_dir) / 'run_manifest.json').read_text())
    assert manifest['schema_version'] == '1.0'
    assert manifest['input_hashes'] == {str(ref): hashlib.sha256(ref.read_bytes()).hexdigest(), str(vint): hashlib.sha256(vint.read_bytes()).hexdigest()}
    assert manifest['script_sha256'] == hashlib.sha256(SCRIPT.encode()).hexdigest()
    assert manifest['termination_reason'] == 'completed'
    with runner.db.connect() as conn:
        row = conn.execute('SELECT * FROM run_manifests WHERE job_id=?', (job.job_id,)).fetchone()
        assert json.loads(row['manifest_json']) == manifest
        assert json.loads(row['input_hashes']) == manifest['input_hashes']
        assert row['script_sha256'] == manifest['script_sha256']
    assert any(e['type'] == 'console.log' and e['line'] == 'evaluation completed' for e in events.frames)
    assert any(e['type'] == 'eval.status' and e['state'] == 'SUCCEEDED' for e in events.frames)
    await runner.close()


@pytest.mark.asyncio
async def test_extract_uses_isolated_output_and_qa_directories(tmp_path):
    runner = setup_runner(tmp_path)
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    bag = inputs / 'input.bag'
    bag.write_bytes(b'dataset')
    job = await runner.start_extract(inputs, rate=3.0, max_pause_sec=2.0, force=True)
    detail = await wait_done(runner, job.job_id)
    assert detail.job.state == 'SUCCEEDED'
    args = json.loads((Path(job.job_dir) / 'qa_plots' / 'args.json').read_text())
    assert args['output_dir'] == str(Path(job.job_dir) / 'extracted_dataset')
    assert args['qa_dir'] == str(Path(job.job_dir) / 'qa_plots')
    assert args['rate'] == '3.0' and args['max_pause_sec'] == '2.0' and args['force']
    assert detail.run_manifest.input_hashes == {str(bag): hashlib.sha256(b'dataset').hexdigest()}
    await runner.close()


def test_eval_rest_artifacts_and_traversal(tmp_path):
    from app.config import StudioSettings
    from app.main import create_app
    runner = setup_runner(tmp_path)
    app = create_app(StudioSettings(db_path=runner.db.path, enable_instance_lock=False, session_token='test-token'))
    app.state.eval_runner = runner
    bag = tmp_path / 'ref.bag'
    bag.write_bytes(b'bag input')
    headers = {'Authorization': 'Bearer test-token', 'Origin': 'http://localhost:5173'}
    with TestClient(app, base_url='http://127.0.0.1:8000', headers=headers) as client:
        job = client.post('/api/eval/compare', json={'ref_bag_path': str(bag), 'vint_bag_path': str(bag)})
        assert job.status_code == 200
        job_id = job.json()['job_id']
        detail = client.portal.call(wait_done, runner, job_id)
        assert detail.job.state == 'SUCCEEDED'
        response = client.get(f'/api/eval/jobs/{job_id}')
        assert response.status_code == 200 and response.json()['metrics']['spl_ref'] == 0.8
        for name, media, data in [('plot.png', 'image/png', b'PNG-data'), ('demo.gif', 'image/gif', b'GIF-data'), ('run_manifest.json', 'application/json', None)]:
            artifact = client.get(f'/api/eval/jobs/{job_id}/artifacts/{name}')
            assert artifact.status_code == 200 and artifact.headers['content-type'].startswith(media)
            if data:
                assert artifact.content == data
        for name in ['%2E%2E%2Fsecret.json', '%2E%2E%5Csecret.json', 'missing.png']:
            assert client.get(f'/api/eval/jobs/{job_id}/artifacts/{name}').status_code in (404, 422)
        assert client.get('/api/eval/jobs/missing').status_code == 404
        extract = client.post('/api/eval/extract', json={'input_dir': str(tmp_path)})
        assert extract.status_code == 200
        assert client.portal.call(wait_done, runner, extract.json()['job_id']).job.state == 'SUCCEEDED'


@pytest.mark.asyncio
@pytest.mark.parametrize('wait_until_running', [False, True])
async def test_shutdown_marks_jobs_failed_and_finishes_manifests(tmp_path, wait_until_running):
    runner = setup_runner(tmp_path)
    (runner.scripts_dir / 'compare_vint_demo.py').write_text('import time\nprint("running", flush=True)\ntime.sleep(60)\n')
    bag = tmp_path / 'input.bag'
    bag.write_bytes(b'input')
    job = await runner.start_compare(bag, bag)
    if wait_until_running:
        async with asyncio.timeout(10):
            while (await runner.get_detail(job.job_id)).job.state != 'RUNNING':
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
    await runner.close()
    detail = await runner.get_detail(job.job_id)
    assert detail.job.state == 'FAILED'
    assert detail.run_manifest.termination_reason == 'cancelled'
    assert detail.job.completed_at


@pytest.mark.asyncio
async def test_concurrent_start_paused_in_queued_broadcast_during_close_never_escapes_shutdown(tmp_path, monkeypatch):
    queued, release, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class PausedEvents:
        async def broadcast(self, frame):
            if frame.get('state') == 'QUEUED':
                queued.set()
                await release.wait()

    runner = setup_runner(tmp_path, PausedEvents())
    bag = tmp_path / 'input.bag'
    bag.write_bytes(b'input')
    spawned = []
    original_spawn = asyncio.create_subprocess_exec

    async def track_spawn(*args, **kwargs):
        spawned.append(args)
        return await original_spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', track_spawn)

    async def close():
        closing.set()
        await runner.close()

    start = asyncio.create_task(runner.start_compare(bag, bag))
    shutdown = None
    try:
        async with asyncio.timeout(10):
            await queued.wait()
            shutdown = asyncio.create_task(close())
            # close() sets _closed before its first await; no timing sleeps.
            await closing.wait()
            release.set()
            result, _ = await asyncio.gather(start, shutdown, return_exceptions=True)
        assert isinstance(result, HTTPException) and result.status_code == 409
        assert shutdown.exception() is None
        assert runner._tasks == {}
        assert spawned == []
        with runner.db.connect() as conn:
            rows = conn.execute('SELECT job_id FROM eval_jobs').fetchall()
        assert len(rows) == 1
        detail = await runner.get_detail(rows[0]['job_id'])
        assert detail.job.state == 'FAILED'
        assert detail.job.completed_at
        assert detail.job.error_message == 'Backend shutdown cancelled evaluation'
        assert detail.run_manifest.termination_reason == 'cancelled'
        manifest = json.loads((Path(detail.job.job_dir) / 'run_manifest.json').read_text())
        assert manifest['termination_reason'] == 'cancelled'
    finally:
        release.set()
        await asyncio.gather(start, *([shutdown] if shutdown else []), return_exceptions=True)
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('body', ['import sys\nprint("failed", file=sys.stderr)\nsys.exit(7)', 'print("no metrics")'])
async def test_process_failure_or_missing_metrics_cannot_succeed(tmp_path, body):
    runner = setup_runner(tmp_path)
    (runner.scripts_dir / 'compare_vint_demo.py').write_text(body)
    bag = tmp_path / 'input.bag'
    bag.write_bytes(b'input')
    job = await runner.start_compare(bag, bag)
    done = await wait_done(runner, job.job_id)
    assert done.job.state == 'FAILED' and done.job.error_message
    assert done.run_manifest.termination_reason == 'failed'
    await runner.close()


def test_task9_openapi_routes_and_artifact_media_types(tmp_path):
    from app.config import StudioSettings
    from app.main import create_app
    schema = create_app(StudioSettings(db_path=tmp_path / 'studio.db')).openapi()
    for path, method, operation, model in [
        ('/api/bags', 'get', 'listBagSessions', 'BagSessionListResponse'),
        ('/api/bags/start', 'post', 'startBagRecording', 'BagSessionRecord'),
        ('/api/bags/{session_id}/stop', 'post', 'stopAndSyncBagSession', 'BagSessionRecord'),
        ('/api/eval/compare', 'post', 'startEvalCompare', 'EvalJobRecord'),
        ('/api/eval/extract', 'post', 'startEvalExtract', 'EvalJobRecord'),
        ('/api/eval/jobs/{job_id}', 'get', 'getEvalJob', 'EvalJobDetail'),
    ]:
        route = schema['paths'][path][method]
        assert route['operationId'] == operation
        assert route['responses']['200']['content']['application/json']['schema']['$ref'] == f'#/components/schemas/{model}'
    artifact = schema['paths']['/api/eval/jobs/{job_id}/artifacts/{filename}']['get']
    assert artifact['operationId'] == 'getEvalArtifact'
    assert set(artifact['responses']['200']['content']) == {'image/png', 'image/gif', 'application/json'}
