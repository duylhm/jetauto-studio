import sqlite3
import threading

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocket

from app.config import InstanceLock, StudioSettings
from app.db import StudioDB
from app.main import create_app
from app.models.schemas import SystemHealthResponse
from app.security import verify_ws_auth


def settings_for(tmp_path):
    return StudioSettings(session_token="secret-tok", db_path=tmp_path / "s.db",
                          lockfile_path=tmp_path / "s.lock")


def test_generated_openapi_matches_frozen_security_and_health_contract(tmp_path):
    schema = create_app(settings_for(tmp_path)).openapi()
    bearer = schema["components"]["securitySchemes"]["BearerAuth"]
    assert bearer["type"] == "http"
    assert bearer["scheme"] == "bearer"
    assert schema["security"] == [{"BearerAuth": []}]
    health = schema["paths"]["/api/system/health"]["get"]
    assert health["security"] == []
    picker = schema["paths"]["/api/system/pick-folder"]["post"]
    assert picker.get("security", schema["security"]) == [{"BearerAuth": []}]
    for status in ("401", "403"):
        assert picker["responses"][status]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ErrorResponse"
        }
    error = schema["components"]["schemas"]["ErrorResponse"]
    assert error["required"] == ["detail"]
    assert error["properties"]["detail"]["type"] == "string"
    assert error["properties"]["code"]["type"] == "string"
    assert error["properties"]["offending_publishers"]["type"] == "array"
    assert error["properties"]["offending_publishers"]["items"]["type"] == "string"
    assert "status" in schema["components"]["schemas"]["SystemHealthResponse"]["required"]
    assert "status" in SystemHealthResponse.model_json_schema()["required"]


def test_single_instance_lock_blocks_second_owner(tmp_path):
    first, second = InstanceLock(tmp_path / "studio.lock"), InstanceLock(tmp_path / "studio.lock")
    first.acquire()
    try:
        with pytest.raises(RuntimeError, match="Duplicate JetAuto Studio backend instance"):
            second.acquire()
        second.release()
    finally:
        first.release()
    second.acquire()
    second.release()


def test_sqlite_wal_tables_and_durability(tmp_path):
    db = StudioDB(tmp_path / "studio.db")
    db.init_schema()
    db.init_schema()
    with db.connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"connection_profiles", "bag_sessions", "filename_reservations", "deletion_receipts", "eval_jobs", "run_manifests"} <= tables
        conn.execute("INSERT INTO connection_profiles (id, name, host, username) VALUES ('p', 'bench', 'robot', 'jetauto')")
    with db.connect() as conn:
        assert conn.execute("SELECT name FROM connection_profiles WHERE id='p'").fetchone()[0] == "bench"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO filename_reservations (filename, session_id) VALUES ('a.bag', 'missing')")


@pytest.mark.parametrize("headers,status", [
    ({}, 401),
    ({"Authorization": "Bearer wrong"}, 401),
    ({"Authorization": "Basic secret-tok"}, 401),
    ({"Authorization": "Bearer secret-tok", "Origin": "https://evil.example"}, 403),
    ({"Authorization": "Bearer secret-tok", "Host": "evil.example"}, 403),
    ({"Authorization": "Bearer secret-tok", "Origin": "http://localhost:5173"}, 200),
])
async def test_origin_and_bearer_token_guard(tmp_path, headers, status):
    app = create_app(settings_for(tmp_path), pick_folder_fn=lambda initial: "C:/Bags")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        response = await client.post("/api/system/pick-folder", json={}, headers=headers)
        assert response.status_code == status
        if status == 200:
            assert response.json()["selected_path"] == "C:/Bags"
            assert response.json()["cancelled"] is False


async def test_health_public_protected_get_and_cors(tmp_path):
    app = create_app(settings_for(tmp_path))
    @app.get("/api/protected")
    async def protected():
        return {"ok": True}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
            health = await client.get("/api/system/health")
            assert health.status_code == 200
            assert health.json() | {} == {"status": "ok", "version": "1.0.0", "host": "127.0.0.1", "pid": health.json()["pid"], "db_wal_active": True, "safety_state": "DISARMED", "config_revision": 1}
            assert (await client.get("/api/protected")).status_code == 401
            assert (await client.get("/api/system/health", headers={"Origin": "null"})).status_code == 403
            response = await client.options("/api/system/pick-folder", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"})
            assert response.status_code == 200
            assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


async def test_picker_off_event_loop_and_cancel(tmp_path):
    loop_thread = threading.get_ident()
    def picker(initial):
        assert threading.get_ident() != loop_thread
        assert initial == "C:/Initial"
        return None
    app = create_app(settings_for(tmp_path), pick_folder_fn=picker)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        response = await client.post("/api/system/pick-folder", json={"initial_dir": "C:/Initial"}, headers={"Authorization": "Bearer secret-tok"})
        assert response.json() == {"selected_path": None, "cancelled": True, "free_mib": None}


async def test_lifespan_lock_cleanup(tmp_path):
    settings = settings_for(tmp_path)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        with pytest.raises(RuntimeError, match="Duplicate"):
            async with create_app(settings).router.lifespan_context(app):
                pass
    lock = InstanceLock(settings.lockfile_path)
    lock.acquire()
    lock.release()


@pytest.mark.parametrize("origin,token,accepted", [(None, "secret-tok", False), ("https://evil.example", "secret-tok", False), ("http://localhost:5173", "bad", False), ("http://localhost:5173", "secret-tok", True)])
async def test_ws_auth(tmp_path, origin, token, accepted):
    settings = settings_for(tmp_path)
    messages = []
    async def receive():
        return {"type": "websocket.connect"}
    async def send(message):
        messages.append(message)
    headers = [(b"host", b"127.0.0.1:8000")]
    if origin:
        headers.append((b"origin", origin.encode()))
    socket = WebSocket({"type": "websocket", "path": "/ws", "headers": headers,
                        "query_string": f"token={token}".encode()}, receive, send)
    assert await verify_ws_auth(socket, settings) is accepted
    code = 4403 if origin not in settings.allowed_origins else 4401
    assert messages == ([] if accepted else [{"type": "websocket.close", "code": code, "reason": ""}])
