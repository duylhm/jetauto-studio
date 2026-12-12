"""Application factory. Deployment must use loopback and exactly one worker."""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi

from app.api.system import router
from app.config import InstanceLock, StudioSettings
from app.db import StudioDB
from app.models.schemas import SafetyState
from app.security import SecurityMiddleware
from app.services.local_system import pick_folder


def create_app(settings: StudioSettings, pick_folder_fn=None, **overrides) -> FastAPI:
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
            yield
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
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.allowed_origins),
                       allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                       allow_headers=["Authorization", "Content-Type"])
    app.add_middleware(SecurityMiddleware, settings=settings)
    app.include_router(router)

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
