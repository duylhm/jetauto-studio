"""Protected profile discovery, artifacts and trial lifecycle endpoints."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from app.models.schemas import (DynamicOptionsResponse, ErrorResponse, ProfileDefinition,
    ProfileLaunchRequest, ProfileListResponse, TrialLaunchResponse, TrialStopRequest,
    TrialStopResponse, WeightUploadResponse)
from app.security import PROTECTED_RESPONSES
from app.services.profile_registry import ProfileValidationError
from app.services.sftp_transfer import MODEL_KEY, model_keys

router = APIRouter(prefix="/api/profiles", tags=["profiles"], responses={
    **PROTECTED_RESPONSES, 422: {"model": ErrorResponse}})


def get_definition(request, profile_id):
    try:
        return request.app.state.profile_registry.get_profile(profile_id)
    except KeyError as exc:
        raise HTTPException(404, "Unknown profile") from exc


@router.get("", operation_id="listProfiles", response_model=ProfileListResponse)
async def list_profiles(request: Request):
    return ProfileListResponse(profiles=request.app.state.profile_registry.list_profiles())


@router.get("/options/{source}", operation_id="getProfileDynamicOptions",
            response_model=DynamicOptionsResponse, responses={404: {"model": ErrorResponse}})
async def dynamic_options(source: str, request: Request):
    keys = await model_keys(request.app.state.transport, source)
    return DynamicOptionsResponse(source=source, options=[dict(label=key, value=key) for key in keys])


@router.post("/runs/{trial_id}/stop", operation_id="stopProfileTrial",
             response_model=TrialStopResponse, responses={404: {"model": ErrorResponse},
                                                         409: {"model": ErrorResponse}})
async def stop_trial(trial_id: str, request: Request, body: TrialStopRequest | None = None):
    return await request.app.state.runner_manager.stop(trial_id, (body or TrialStopRequest()).reason)


@router.get("/{profile_id}", operation_id="getProfile", response_model=ProfileDefinition,
            responses={404: {"model": ErrorResponse}})
async def get_profile(profile_id: str, request: Request):
    return get_definition(request, profile_id)


@router.post("/{profile_id}/upload-weight", operation_id="uploadProfileWeight",
             response_model=WeightUploadResponse, responses={409: {"model": ErrorResponse},
                                                            404: {"model": ErrorResponse}})
async def upload_weight(profile_id: str, request: Request, file: UploadFile = File(...),
                        model_key: str = Form(..., pattern=MODEL_KEY), model_type: str = Form("vint")):
    profile = get_definition(request, profile_id)
    # Use only the suffix from the untrusted filename, never its path.
    suffix = Path(file.filename or "").suffix.lower()
    try:
        with TemporaryDirectory() as temp:
            target = Path(temp) / ("checkpoint" + suffix)
            with target.open("wb") as stream:
                while chunk := await file.read(1024 * 1024):
                    await asyncio.to_thread(stream.write, chunk)
            return await request.app.state.weight_uploader.upload_weight(profile, target, model_key, model_type)
    finally:
        await file.close()


@router.post("/{profile_id}/launch", operation_id="launchProfileTrial",
             response_model=TrialLaunchResponse, responses={409: {"model": ErrorResponse},
                                                           404: {"model": ErrorResponse}})
async def launch_trial(profile_id: str, body: ProfileLaunchRequest, request: Request):
    get_definition(request, profile_id)
    try:
        return await request.app.state.runner_manager.launch(profile_id, body)
    except ProfileValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (TimeoutError, ConnectionError, RuntimeError) as exc:
        raise HTTPException(409, "Trial launch failed") from exc
