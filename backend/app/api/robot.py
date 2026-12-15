"""Protected robot connection and bringup operations."""
from datetime import datetime, timezone
import logging
from fastapi import APIRouter, Request, HTTPException
from app.models.schemas import (RobotConnectRequest, RobotStatusResponse, RestartRosRequest,
                                RestartRosResponse, ErrorResponse)
from app.security import PROTECTED_RESPONSES
from app.models.schemas import (CaptureGoalRequest, CaptureGoalResponse, RobotParamsResponse,
                                RobotParamsUpdateRequest, SafetyState)
from app.services.profile_registry import PathContainmentError, robot_path
from app.services.rosbridge_client import robot_stamp
from app.services.sftp_transfer import GOALS, ROBOT, read_config, replace_config

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/api/robot', tags=['robot'], responses=PROTECTED_RESPONSES)


@router.post('/connect', operation_id='connectRobot', response_model=RobotStatusResponse,
             responses={502: {'model': ErrorResponse}})
async def connect_robot(body: RobotConnectRequest, request: Request):
    coord = request.app.state.safety_coordinator
    await coord.disarm(reason='ssh_reconnect')
    step = 'ssh'
    try:
        await coord.rosbridge.disconnect()
        await coord.transport.connect(**body.model_dump(include={'host', 'port', 'username', 'auth_mode', 'key_path', 'password'}))
        step = 'ssh_tunnel'
        port = await coord.transport.open_local_tunnel(body.rosbridge_remote_port)
        step = 'rosbridge'
        await coord.rosbridge.connect(f'ws://127.0.0.1:{port}')
        if hasattr(coord.rosbridge, 'wait_for_safety_state'):
            step = 'safety_gate'
            if coord.rosbridge.latest_robot_safety_state is None:
                for attempt in range(4):
                    try:
                        await coord.rosbridge.wait_for_safety_state(timeout=1.2)
                        break
                    except TimeoutError:
                        if attempt < 3 and hasattr(coord.rosbridge, 'publish_safety_cmd'):
                            await coord.rosbridge.publish_safety_cmd('RECONNECT')
                        else:
                            raise
            else:
                await coord.rosbridge.wait_for_safety_state(timeout=1.2)
        if hasattr(coord.rosbridge, 'query_robot_time') and hasattr(coord.rosbridge, 'sync_clock_offset'):
            robot_now = await coord.rosbridge.query_robot_time()
            if robot_now is not None:
                coord.rosbridge.sync_clock_offset(robot_now)
        await coord.on_reconnect(coord.rosbridge.latest_robot_safety_state)
        rgb_topic = '/astra_cam/rgb/image_raw'
        if hasattr(coord.rosbridge, 'query_topics'):
            try:
                topics = set(await coord.rosbridge.query_topics())
                if rgb_topic not in topics and '/depth_cam/rgb/image_raw' in topics:
                    rgb_topic = '/depth_cam/rgb/image_raw'
            except Exception:
                pass
        coord.video_stream_url = f'http://{body.host}:{body.video_port}/stream?topic={rgb_topic}&type=mjpeg'
        return await coord.robot_status()
    except Exception as exc:
        logger.warning('Robot connection failed at step=%s (%s: %s)', step, type(exc).__name__, exc)
        await coord.disarm(reason='connect_failed')
        try:
            await coord.rosbridge.disconnect()
        finally:
            await coord.transport.disconnect()
        raise HTTPException(502, f'Robot connection failed ({step}: {type(exc).__name__})') from exc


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


@router.post('/capture-goal', operation_id='captureGoalImage', response_model=CaptureGoalResponse,
             responses={409: {'model': ErrorResponse}, 422: {'model': ErrorResponse}})
async def capture_goal(body: CaptureGoalRequest, request: Request):
    try:
        if '/' in body.filename:
            raise PathContainmentError('Expected a goal filename')
        path = robot_path(GOALS, body.filename, ('.png', '.jpg'))
    except PathContainmentError as exc:
        raise HTTPException(422, str(exc)) from exc
    if body.topic != '/astra_cam/rgb/image_raw':
        raise HTTPException(422, 'Unsupported goal camera topic')
    try:
        metadata = await request.app.state.transport.capture_goal(path, body.topic, body.overwrite)
    except FileExistsError as exc:
        raise HTTPException(409, 'Goal image already exists') from exc
    except Exception as exc:
        raise HTTPException(409, 'Goal capture failed') from exc
    return CaptureGoalResponse(filename=body.filename, saved_robot_path=path,
        width=metadata.get('width'), height=metadata.get('height'), captured_at=datetime.now(timezone.utc))


def params_response(coord, data):
    return RobotParamsResponse(**{k: data[k] for k in ('max_v', 'max_w', 'frame_rate')},
        config_revision=coord.config_revision, editable=coord.state == SafetyState.DISARMED,
        robot_yaml_path=ROBOT)


@router.get('/params', operation_id='getRobotParams', response_model=RobotParamsResponse,
            responses={409: {'model': ErrorResponse}})
async def get_params(request: Request):
    coord = request.app.state.safety_coordinator
    _, data = await read_config(coord.transport, ROBOT)
    try:
        verified = RobotParamsUpdateRequest.model_validate({k: data[k] for k in ('max_v', 'max_w', 'frame_rate')})
    except (ValueError, KeyError) as exc:
        raise HTTPException(409, 'Robot parameters outside verified envelope') from exc
    return params_response(coord, verified.model_dump())


@router.put('/params', operation_id='updateRobotParams', response_model=RobotParamsResponse,
            responses={409: {'model': ErrorResponse}, 422: {'model': ErrorResponse}})
async def update_params(body: RobotParamsUpdateRequest, request: Request):
    coord = request.app.state.safety_coordinator
    coord.assert_not_arming()
    async with coord._transition:
        def check():
            if (coord.state != SafetyState.DISARMED or not coord.disarm_confirmed
                    or coord._safety_revision != revision):
                raise HTTPException(409, 'DISARMED required for parameter updates')

        revision = coord._safety_revision
        check()
        original, data = await read_config(coord.transport, ROBOT)
        check()
        data.update(body.model_dump())
        config_revision = coord.config_revision + 1
        try:
            await replace_config(coord.transport, ROBOT, original, data)
            check()
            await coord._command('UPDATE_CONFIG', SafetyState.DISARMED, before_send=check,
                max_v=body.max_v, max_w=body.max_w, config_revision=config_revision)
            check()
        except Exception:
            # A partially updated file/gate must never enable another arm.
            await coord.trigger_fault('Robot configuration update unconfirmed')
            raise
        coord.max_v, coord.max_w = body.max_v, body.max_w
        coord.config_revision = config_revision
        await coord.notify()
        return params_response(coord, data)
