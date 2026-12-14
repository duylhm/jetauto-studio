"""Application factory. Deployment must use loopback and exactly one worker."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi

from app.api.system import router
from app.config import InstanceLock, StudioSettings
from app.db import StudioDB
from app.models.schemas import SafetyState
from app.security import SecurityMiddleware
from app.services.local_system import pick_folder
from app.services.robot_transport import AsyncSSHTransport
from app.services.rosbridge_client import RosbridgeClient
from app.services.safety_coordinator import SafetyCoordinator
from app.services.profile_registry import ProfileRegistry
from app.services.sftp_transfer import SFTPWeightUploader
from app.services.runner_manager import RunnerManager
from app.services.bag_manager import BagSessionManager
from app.services.eval_runner import EvalRunner
from app.api import bags, eval, profiles, robot, safety, ws


def create_app(settings: StudioSettings, pick_folder_fn=None, *, transport=None, rosbridge=None,
               bag_manager=None, **overrides) -> FastAPI:
    enable_lock = overrides.pop("enable_instance_lock", settings.enable_instance_lock)
    if overrides:
        settings = settings.model_copy(update=overrides)
        # Revalidate so overrides cannot bypass the loopback binding constraint.
        settings = StudioSettings.model_validate(settings.model_dump())
    db = StudioDB(settings.db_path)
    lock = InstanceLock(settings.lockfile_path)

    @asynccontextmanager
    async def lifespan(app):
        if enable_lock:
            await asyncio.to_thread(lock.acquire)
        try:
            await asyncio.to_thread(db.init_schema)
            if hasattr(app.state.bag_manager, 'recover_interrupted'):
                await app.state.bag_manager.recover_interrupted()
            await app.state.eval_runner.recover_interrupted()
            monitor = asyncio.create_task(app.state.safety_coordinator.monitor_health())
            try:
                yield
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
        finally:
            try:
                await app.state.safety_coordinator.disarm(reason='backend_shutdown')
                await app.state.runner_manager.close()
            finally:
                try:
                    await app.state.eval_runner.close()
                finally:
                    try:
                        await app.state.rosbridge.disconnect()
                    finally:
                        try:
                            await app.state.transport.disconnect()
                        finally:
                            if enable_lock:
                                await asyncio.to_thread(lock.release)

    app = FastAPI(title="JetAuto Lab Studio Local Control & Evaluation API", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.instance_lock = lock
    app.state.pick_folder_fn = pick_folder_fn or pick_folder
    app.state.safety_state = SafetyState.DISARMED
    app.state.config_revision = 1
    app.state.transport = transport if transport is not None else AsyncSSHTransport()
    app.state.rosbridge = rosbridge if rosbridge is not None else RosbridgeClient()
    app.state.safety_coordinator = SafetyCoordinator(settings, app.state.transport, app.state.rosbridge, app)
    root = Path(__file__).resolve().parents[2]
    app.state.profile_registry = ProfileRegistry(root / 'profiles', root / 'contracts/profile.schema.json')
    app.state.weight_uploader = SFTPWeightUploader(app.state.transport)
    app.state.bag_manager = bag_manager if bag_manager is not None else BagSessionManager(
        db, app.state.transport, coordinator=app.state.safety_coordinator)
    app.state.eval_runner = EvalRunner(db, scripts_dir=settings.eval_scripts_dir,
        jobs_dir=settings.db_path.parent / 'eval_jobs', coordinator=app.state.safety_coordinator)
    app.state.runner_manager = RunnerManager(app.state.profile_registry, app.state.transport,
        app.state.rosbridge, app.state.safety_coordinator, app.state.bag_manager)
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.allowed_origins),
                       allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                       allow_headers=["Authorization", "Content-Type"])
    app.add_middleware(SecurityMiddleware, settings=settings)
    app.include_router(router)
    app.include_router(robot.router)
    app.include_router(safety.router)
    app.include_router(ws.router)
    app.include_router(profiles.router)
    app.include_router(bags.router)
    app.include_router(eval.router)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request, exc):
        return JSONResponse({'detail': '; '.join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors())}, status_code=422)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request, exc):
        detail = exc.detail if isinstance(exc.detail, dict) else {'detail': exc.detail}
        return JSONResponse(detail, status_code=exc.status_code, headers=exc.headers)

    def openapi():
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
            # Authentication is enforced by ASGI middleware, outside FastAPI dependencies.
            schema.setdefault("components", {}).setdefault("securitySchemes", {})["BearerAuth"] = {
                "type": "http", "scheme": "bearer",
                "description": "Per-session random 32-byte hex token minted by scripts/start.ps1",
            }
            schema["security"] = [{"BearerAuth": []}]
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi
    return app
