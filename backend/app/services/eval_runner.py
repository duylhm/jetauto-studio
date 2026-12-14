"""Isolated local evaluations with durable provenance and streamed output."""
import asyncio
import json
import math
import os
from pathlib import Path
import sys
import time
from urllib.parse import quote
from uuid import uuid4

from fastapi import HTTPException

from app.config import BACKEND_DIR
from app.db import StudioDB
from app.models.schemas import EvalArtifactInfo, EvalCompareMetrics, EvalJobDetail, EvalJobRecord, RunManifest
from app.services.bag_manager import sha256_file, utc_now


MEDIA_TYPES = {'.png': 'image/png', '.gif': 'image/gif', '.json': 'application/json'}


class EvalRunner:
    def __init__(self, db: StudioDB, scripts_dir: Path = BACKEND_DIR / 'eval_scripts',
                 jobs_dir: Path = BACKEND_DIR / 'data/eval_jobs', coordinator=None,
                 python_executable: str = sys.executable):
        self.db = db
        self.scripts_dir, self.jobs_dir = Path(scripts_dir).resolve(), Path(jobs_dir).resolve()
        self.coordinator, self.python_executable = coordinator, python_executable
        self._tasks: dict[str, asyncio.Task] = {}
        self._closed = False
        self._admitting = 0
        self._admit_idle = asyncio.Event()
        self._admit_idle.set()

    async def _broadcast(self, frame):
        if self.coordinator:
            await self.coordinator.broadcast(dict(frame, stamp_ms=int(time.time() * 1000)))

    def _get(self, job_id):
        with self.db.connect() as conn:
            row = conn.execute('SELECT * FROM eval_jobs WHERE job_id=?', (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, 'Unknown evaluation job')
        return EvalJobRecord.model_validate(dict(row))

    async def _state(self, job_id, state, return_code=None, error_message=None):
        def write():
            with self.db.connect() as conn:
                conn.execute('UPDATE eval_jobs SET state=?, return_code=?, error_message=?, completed_at=? WHERE job_id=?',
                    (state, return_code, error_message, utc_now() if state in ('SUCCEEDED', 'FAILED') else None, job_id))
            return self._get(job_id)
        job = await asyncio.to_thread(write)
        await self._broadcast(dict(type='eval.status', job_id=job_id, job_type=job.job_type,
                                    state=state, message=error_message or state))
        return job

    def _manifest(self, job_dir, manifest):
        data = manifest.model_dump(mode='json')
        path = job_dir / 'run_manifest.json'
        part = path.with_suffix('.json.part')
        with part.open('w', encoding='utf-8') as stream:
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(part, path)
        with self.db.connect() as conn:
            conn.execute('''INSERT INTO run_manifests
                (job_id,schema_version,script_path,script_sha256,argv,input_hashes,manifest_json)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET manifest_json=excluded.manifest_json''',
                (manifest.job_id, manifest.schema_version, manifest.script_path, manifest.script_sha256,
                 json.dumps(manifest.argv), json.dumps(manifest.input_hashes), json.dumps(data)))

    async def _start(self, kind, inputs, options):
        if self._closed:
            raise HTTPException(409, 'Evaluation runner is shutting down')
        self._admitting += 1
        self._admit_idle.clear()
        try:
            script = self.scripts_dir / ('compare_vint_demo.py' if kind == 'compare' else 'extract_jetauto_bag.py')
            if not script.is_file() or not inputs or any(not path.is_file() for path in inputs):
                raise HTTPException(422, 'Evaluation script and input bags must exist')
            job_id = 'eval-' + uuid4().hex
            directory = self.jobs_dir / job_id
            await asyncio.to_thread(directory.mkdir, parents=True)
            argv = [self.python_executable, '-u', str(script), *options(directory)]
            if self._closed:
                try:
                    await asyncio.to_thread(directory.rmdir)
                except OSError:
                    pass
                raise HTTPException(409, 'Evaluation runner is shutting down')
            def prepare():
                hashes = {str(path): sha256_file(path) for path in inputs}
                now = utc_now()
                manifest = RunManifest(job_id=job_id, script_path=str(script), script_sha256=sha256_file(script),
                                       argv=argv, input_hashes=hashes, created_at=now)
                with self.db.connect() as conn:
                    conn.execute('INSERT INTO eval_jobs (job_id,job_type,state,job_dir,request_json,created_at) VALUES (?,?,\'QUEUED\',?,?,?)',
                        (job_id, kind, str(directory), json.dumps(argv[3:]), now))
                self._manifest(directory, manifest)
                return manifest, self._get(job_id)
            try:
                manifest, job = await asyncio.to_thread(prepare)
            except OSError as exc:
                raise HTTPException(422, 'Evaluation inputs are unreadable') from exc
            await self._broadcast(dict(type='eval.status', job_id=job_id, job_type=kind, state='QUEUED', message='QUEUED'))
            if self._closed:
                manifest.termination_reason = 'cancelled'
                await asyncio.to_thread(self._manifest, directory, manifest)
                await self._state(job_id, 'FAILED', error_message='Backend shutdown cancelled evaluation')
                raise HTTPException(409, 'Evaluation runner is shutting down')
            # No await between the final shutdown check and task registration.
            task = asyncio.create_task(self._run(job, manifest))
            self._tasks[job_id] = task
            task.add_done_callback(lambda finished: self._tasks.pop(job_id, None))
            return job
        finally:
            self._admitting -= 1
            if self._admitting == 0:
                self._admit_idle.set()

    @staticmethod
    def _positive(*values):
        if any(not math.isfinite(value) or value <= 0 for value in values):
            raise HTTPException(422, 'Evaluation rates and thresholds must be finite and positive')

    async def start_compare(self, ref_bag: Path, vint_bag: Path, goal_thresh: float = 0.50,
                            speed: float = 0.85, gif: bool = True):
        self._positive(goal_thresh, speed)
        ref, vint = Path(ref_bag).resolve(), Path(vint_bag).resolve()
        return await self._start('compare', [ref, vint], lambda directory: [
            '--ref', str(ref), '--vint', str(vint), '--out-dir', str(directory),
            '--goal-thresh', str(goal_thresh), '--speed', str(speed), *(['--gif'] if gif else [])])

    async def start_extract(self, input_dir: Path, rate: float = 4.0, max_pause_sec: float = 4.0,
                            force: bool = False):
        self._positive(rate, max_pause_sec)
        source = Path(input_dir).resolve()
        if not source.is_dir():
            raise HTTPException(422, 'Input directory does not exist')
        inputs = await asyncio.to_thread(lambda: sorted(source.glob('*.bag')))
        return await self._start('extract', inputs, lambda directory: [
            '--input-dir', str(source), '--output-dir', str(directory / 'extracted_dataset'),
            '--qa-dir', str(directory / 'qa_plots'), '--rate', str(rate),
            '--max-pause-sec', str(max_pause_sec), *(['--force'] if force else [])])

    async def _pump(self, stream, job, name):
        # Chunking bounds memory even when a child prints an exceptionally long line.
        pending = b''
        while chunk := await stream.read(8192):
            pending += chunk
            while b'\n' in pending or len(pending) >= 65536:
                if b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                else:
                    line, pending = pending[:65536], pending[65536:]
                await self._broadcast(dict(type='console.log', job_id=job.job_id, role=job.job_type,
                    stream=name, line=line.decode('utf-8', errors='replace').rstrip('\r')))
        if pending:
            await self._broadcast(dict(type='console.log', job_id=job.job_id, role=job.job_type,
                stream=name, line=pending.decode('utf-8', errors='replace').rstrip('\r')))

    def _metrics(self, directory):
        files = sorted(directory.glob('*_metrics.json'))
        if not files:
            return None
        source = json.loads(files[0].read_text(encoding='utf-8'))
        aliases = {'success': 'reached_goal', 'goal_error_m': 'final_goal_dist_m',
                   'ref_len_m': 'path_length_ref_m', 'vint_len_m': 'path_length_vint_m'}
        for old, new in aliases.items():
            if old in source and new not in source:
                source[new] = source[old]
        return EvalCompareMetrics.model_validate(source)

    async def _run(self, job, manifest):
        process = None
        pumps = []
        state, code, error, reason = 'FAILED', None, None, 'failed'
        try:
            await self._state(job.job_id, 'RUNNING')
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(*manifest.argv, cwd=job.job_dir,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE))
            try:
                process = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                # Do not lose ownership of a process created during cancellation.
                process = await spawn
                raise
            pumps = [asyncio.create_task(self._pump(process.stdout, job, 'stdout')),
                     asyncio.create_task(self._pump(process.stderr, job, 'stderr'))]
            code = await process.wait()
            await asyncio.gather(*pumps)
            if code != 0:
                raise RuntimeError(f'Evaluation process exited with code {code}')
            if job.job_type == 'compare' and await asyncio.to_thread(self._metrics, Path(job.job_dir)) is None:
                raise ValueError('Comparison produced no metrics')
            state, reason = 'SUCCEEDED', 'completed'
        except asyncio.CancelledError:
            error, reason = 'Backend shutdown cancelled evaluation', 'cancelled'
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        finally:
            if process is not None and process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                code = process.returncode
            if pumps:
                await asyncio.gather(*pumps, return_exceptions=True)
            manifest.termination_reason = reason
            try:
                await asyncio.to_thread(self._manifest, Path(job.job_dir), manifest)
            except Exception as exc:
                state, error = 'FAILED', f'Manifest persistence failed: {exc}'
            await self._state(job.job_id, state, code, error)

    def _artifact_paths(self, directory):
        # Extraction QA lives one directory below the job root. Expose basenames
        # only, retaining a single-segment, traversal-free contract URL.
        candidates = sorted(directory.glob('*')) + sorted((directory / 'qa_plots').glob('*'))
        found = {}
        for path in candidates:
            if (path.is_file() and path.suffix.lower() in MEDIA_TYPES
                    and path.resolve().is_relative_to(directory.resolve()) and path.name not in found):
                found[path.name] = path
        return found

    async def get_detail(self, job_id: str):
        def read():
            job = self._get(job_id)
            directory = Path(job.job_dir)
            with self.db.connect() as conn:
                row = conn.execute('SELECT manifest_json FROM run_manifests WHERE job_id=?', (job_id,)).fetchone()
            manifest = RunManifest.model_validate_json(row['manifest_json']) if row else None
            artifacts = [EvalArtifactInfo(filename=name, media_type=MEDIA_TYPES[path.suffix.lower()],
                size_bytes=path.stat().st_size, url=f'/api/eval/jobs/{job_id}/artifacts/{quote(name, safe="")}')
                for name, path in self._artifact_paths(directory).items()]
            try:
                metrics = self._metrics(directory) if job.job_type == 'compare' else None
            except (ValueError, OSError):
                metrics = None
            return EvalJobDetail(job=job, metrics=metrics, run_manifest=manifest, artifacts=artifacts)
        return await asyncio.to_thread(read)

    async def artifact(self, job_id, filename):
        if filename in ('.', '..') or any(char in filename for char in ('/', '\\', '\x00', ':')):
            raise HTTPException(404, 'Unknown artifact')
        def lookup():
            job = self._get(job_id)
            path = self._artifact_paths(Path(job.job_dir)).get(filename)
            if path is None:
                raise HTTPException(404, 'Unknown artifact')
            return path, MEDIA_TYPES[path.suffix.lower()]
        return await asyncio.to_thread(lookup)

    async def recover_interrupted(self):
        def read():
            with self.db.connect() as conn:
                return [(row['job_id'], row['manifest_json']) for row in conn.execute('''
                    SELECT eval_jobs.job_id,run_manifests.manifest_json FROM eval_jobs
                    LEFT JOIN run_manifests USING (job_id) WHERE state IN ('QUEUED','RUNNING')''')]
        for job_id, data in await asyncio.to_thread(read):
            if data:
                manifest = RunManifest.model_validate_json(data)
                manifest.termination_reason = 'backend_restarted'
                job = await asyncio.to_thread(self._get, job_id)
                await asyncio.to_thread(self._manifest, Path(job.job_dir), manifest)
            await self._state(job_id, 'FAILED', error_message='Backend restarted during evaluation')

    async def close(self):
        self._closed = True
        await self._admit_idle.wait()
        pending = list(self._tasks.items())
        for _, task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*(task for _, task in pending), return_exceptions=True)
        # A task cancelled before its first instruction never enters _run's
        # finally block. Its durable QUEUED row still needs a terminal manifest.
        for job_id, _ in pending:
            detail = await self.get_detail(job_id)
            if detail.job.state in ('QUEUED', 'RUNNING'):
                if detail.run_manifest:
                    detail.run_manifest.termination_reason = 'cancelled'
                    await asyncio.to_thread(self._manifest, Path(detail.job.job_dir), detail.run_manifest)
                await self._state(job_id, 'FAILED', error_message='Backend shutdown cancelled evaluation')
