"""Durable recording and verified synchronization endpoints."""
from fastapi import APIRouter, Request
from app.models.schemas import BagStartRequest, BagSessionRecord, BagSessionListResponse, ErrorResponse
from app.security import PROTECTED_RESPONSES

router = APIRouter(prefix='/api/bags', tags=['bags'], responses=PROTECTED_RESPONSES)


@router.get('', operation_id='listBagSessions', response_model=BagSessionListResponse)
async def list_bags(request: Request):
    return await request.app.state.bag_manager.list_sessions()


@router.post('/start', operation_id='startBagRecording', response_model=BagSessionRecord,
             responses={409: {'model': ErrorResponse}, 422: {'model': ErrorResponse}})
async def start_bag(body: BagStartRequest, request: Request):
    return await request.app.state.bag_manager.reserve_and_start(**body.model_dump())


@router.post('/{session_id}/stop', operation_id='stopAndSyncBagSession', response_model=BagSessionRecord,
             responses={404: {'model': ErrorResponse}})
async def stop_bag(session_id: str, request: Request):
    return await request.app.state.bag_manager.stop_and_sync(session_id)
