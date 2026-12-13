"""ASGI guards shared by REST routes and future WebSocket routers."""
import hmac

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.websockets import WebSocket

from app.config import StudioSettings
from app.models.schemas import ErrorResponse


# Shared OpenAPI documentation for protected routers; middleware enforces these errors.
PROTECTED_RESPONSES = {
    401: {"model": ErrorResponse, "description": "Missing or invalid per-session Bearer token"},
    403: {"model": ErrorResponse, "description": "Untrusted Origin or Host header"},
}


def _token_matches(token: str | None, settings: StudioSettings) -> bool:
    return token is not None and hmac.compare_digest(token.encode("utf-8"), settings.session_token.encode("utf-8"))


def _bearer(headers: Headers) -> str | None:
    scheme, sep, token = headers.get("authorization", "").partition(" ")
    return token if sep and scheme.lower() == "bearer" else None


def _trusted(headers: Headers, settings: StudioSettings, require_origin: bool = False) -> bool:
    hosts, origins = headers.getlist("host"), headers.getlist("origin")
    return (len(hosts) == 1 and hosts[0].lower() in settings.allowed_hosts
            and len(origins) <= 1
            and (not require_origin or len(origins) == 1)
            and (not origins or origins[0] in settings.allowed_origins))


async def verify_ws_auth(websocket: WebSocket, settings: StudioSettings) -> bool:
    if not _trusted(websocket.headers, settings, require_origin=True):
        await websocket.close(code=4403)
        return False
    if not _token_matches(_bearer(websocket.headers) or websocket.query_params.get("token"), settings):
        await websocket.close(code=4401)
        return False
    return True


class SecurityMiddleware:
    def __init__(self, app, settings: StudioSettings):
        self.app, self.settings = app, settings

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            websocket = WebSocket(scope, receive, send)
            if not await verify_ws_auth(websocket, self.settings):
                return
        elif scope["type"] == "http":
            headers = Headers(scope=scope)
            path = scope["path"]
            if not _trusted(headers, self.settings):
                await JSONResponse({"detail": "Untrusted Origin or Host header"}, status_code=403)(scope, receive, send)
                return
            preflight = (scope["method"] == "OPTIONS" and headers.get("origin")
                         and headers.get("access-control-request-method"))
            health = path == "/api/system/health" and scope["method"] == "GET"
            if (path == "/api" or path.startswith("/api/")) and not health and not preflight:
                if not _token_matches(_bearer(headers), self.settings):
                    await JSONResponse({"detail": "Missing or invalid per-session Bearer token"}, status_code=401,
                                       headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                    return
        await self.app(scope, receive, send)
