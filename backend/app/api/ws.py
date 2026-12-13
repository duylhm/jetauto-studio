"""Authenticated tab-bound websocket event protocol."""
import time
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException
from app.security import verify_ws_auth

router = APIRouter()


@router.websocket('/ws')
async def websocket_endpoint(websocket: WebSocket):
    if not await verify_ws_auth(websocket, websocket.app.state.settings):
        return
    client_id = websocket.query_params.get('client_id')
    if not client_id:
        await websocket.close(code=4401)
        return
    coord = websocket.app.state.safety_coordinator
    await websocket.accept()
    registered = False
    try:
        registered = await coord.register_client(client_id, websocket)
        if not registered:
            return
        while True:
            try:
                frame = await websocket.receive_json()
                if not isinstance(frame, dict):
                    raise ValueError('Object required')
                kind = frame.get('type')
                if kind != 'ping' and frame.get('client_id') != client_id:
                    raise HTTPException(409, 'Client identity mismatch')
                if kind == 'ping':
                    await websocket.send_json({'type': 'pong', 'client_mono_ms': frame.get('client_mono_ms'), 'server_mono_ms': time.monotonic()*1000})
                elif kind == 'lease.claim':
                    payload = coord.claim_control(client_id)
                    await websocket.send_json({'type': 'session.welcome', **payload.model_dump(mode='json')})
                    await coord.notify()
                elif kind == 'lease.release':
                    await coord.release_control(client_id)
                elif kind == 'teleop.cmd':
                    accepted = await coord.handle_teleop_cmd(client_id, frame['control_lease_id'], frame['session_epoch'], frame['seq'], frame['v'], frame['w'])
                    if not accepted:
                        raise HTTPException(409, 'Invalid control lease or stale teleop frame')
                elif kind == 'safety.estop':
                    await coord.trigger_estop(reason=frame.get('reason', 'operator_button'), client_id=client_id)
                elif kind == 'safety.manual_override':
                    await coord.manual_override(client_id, frame['control_lease_id'])
                else:
                    raise ValueError('Unknown event')
            except (HTTPException, ValueError, KeyError, TypeError) as exc:
                await websocket.send_json({'type': 'error', 'code': 'LEASE_REQUIRED' if isinstance(exc, HTTPException) else 'INVALID_FRAME', 'message': str(exc)})
    except WebSocketDisconnect:
        pass
    finally:
        if registered:
            await coord.disconnect_client(client_id, websocket)
