"""Protected robot connection and bringup operations."""
from fastapi import APIRouter, Request, HTTPException
from app.models.schemas import (RobotConnectRequest, RobotStatusResponse, RestartRosRequest,
                                RestartRosResponse, ErrorResponse)
from app.security import PROTECTED_RESPONSES

router = APIRouter(prefix='/api/robot', tags=['robot'], responses=PROTECTED_RESPONSES)


@router.post('/connect', operation_id='connectRobot', response_model=RobotStatusResponse,
             responses={502: {'model': ErrorResponse}})
async def connect_robot(body: RobotConnectRequest, request: Request):
    coord = request.app.state.safety_coordinator
    await coord.disarm(reason='ssh_reconnect')
    try:
        await coord.rosbridge.disconnect()
        await coord.transport.connect(**body.model_dump(include={'host', 'port', 'username', 'auth_mode', 'key_path', 'password'}))
        port = await coord.transport.open_local_tunnel(body.rosbridge_remote_port)
        await coord.rosbridge.connect(f'ws://127.0.0.1:{port}')
        if hasattr(coord.rosbridge, 'wait_for_safety_state'):
            await coord.rosbridge.wait_for_safety_state()
        await coord.on_reconnect(coord.rosbridge.latest_robot_safety_state)
        coord.video_stream_url = f'http://{body.host}:{body.video_port}/stream?topic=/astra_cam/rgb/image_raw&type=mjpeg'
        return await coord.robot_status()
    except Exception as exc:
        await coord.disarm(reason='connect_failed')
        try:
            await coord.rosbridge.disconnect()
        finally:
            await coord.transport.disconnect()
        raise HTTPException(502, 'Robot connection failed') from exc


@router.post('/disconnect', operation_id='disconnectRobot', response_model=RobotStatusResponse)
async def disconnect_robot(request: Request):
    coord = request.app.state.safety_coordinator
    await coord.disarm(reason='robot_disconnect')
    try:
        await coord.rosbridge.disconnect()
    finally:
        await coord.transport.disconnect()
    return await coord.robot_status()


@router.get('/status', operation_id='getRobotStatus', response_model=RobotStatusResponse)
async def robot_status(request: Request):
    return await request.app.state.safety_coordinator.robot_status()


@router.post('/restart-ros', operation_id='restartRosService', response_model=RestartRosResponse,
             responses={409: {'model': ErrorResponse}})
async def restart_ros(request: Request, body: RestartRosRequest | None = None):
    coord = request.app.state.safety_coordinator
    # Reject an in-flight arm immediately, then recheck after any lock wait.
    coord.assert_not_arming()
    async with coord._transition:
        await coord.verify_safe_to_restart_ros()
        service = (body or RestartRosRequest()).service_name
        message = await coord.transport.restart_ros_service(service)
        return RestartRosResponse(restarted=True, service_name=service, safety_state=coord.state, message=message)
