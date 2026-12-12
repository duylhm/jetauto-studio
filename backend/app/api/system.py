import asyncio
import os

from fastapi import APIRouter, Request

from app.models.schemas import PickFolderRequest, PickFolderResponse, SystemHealthResponse
from app.security import PROTECTED_RESPONSES
from app.services.local_system import folder_free_mib

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/health", response_model=SystemHealthResponse, operation_id="getSystemHealth",
            openapi_extra={"security": []})
async def health(request: Request):
    state = request.app.state
    return SystemHealthResponse(status="ok", version="1.0.0", host=state.settings.host, pid=os.getpid(),
                                db_wal_active=await asyncio.to_thread(state.db.wal_active),
                                safety_state=state.safety_state, config_revision=state.config_revision)


@router.post("/pick-folder", response_model=PickFolderResponse, operation_id="pickLocalFolder",
             responses=PROTECTED_RESPONSES)
async def pick_local_folder(body: PickFolderRequest, request: Request):
    selected = await asyncio.to_thread(request.app.state.pick_folder_fn, body.initial_dir)
    return PickFolderResponse(selected_path=selected, cancelled=selected is None,
                              free_mib=await asyncio.to_thread(folder_free_mib, selected))
