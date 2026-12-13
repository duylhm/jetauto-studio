"""Protected explicit safety transitions."""
from fastapi import APIRouter, Request
from app.models.schemas import (EstopRequest, ClearLatchRequest, ArmManualRequest,
    ArmManualResponse, DisarmRequest, SafetyStateResponse, ErrorResponse)
from app.security import PROTECTED_RESPONSES

router = APIRouter(prefix='/api/safety', tags=['safety'], responses=PROTECTED_RESPONSES)


@router.post('/estop', operation_id='triggerEstop', response_model=SafetyStateResponse)
async def estop(request: Request, body: EstopRequest | None = None):
    return await request.app.state.safety_coordinator.trigger_estop(**(body or EstopRequest()).model_dump())


@router.post('/clear', operation_id='clearSafetyLatch', response_model=SafetyStateResponse,
             responses={409: {'model': ErrorResponse}})
async def clear(body: ClearLatchRequest, request: Request):
    return await request.app.state.safety_coordinator.clear_latch(**body.model_dump())


@router.post('/arm-manual', operation_id='armManualTeleop', response_model=ArmManualResponse,
             responses={409: {'model': ErrorResponse}})
async def arm_manual(body: ArmManualRequest, request: Request):
    return await request.app.state.safety_coordinator.arm_manual(body.client_id)


@router.post('/disarm', operation_id='disarmSafety', response_model=SafetyStateResponse)
async def disarm(request: Request, body: DisarmRequest | None = None):
    return await request.app.state.safety_coordinator.disarm(**(body or DisarmRequest()).model_dump())
