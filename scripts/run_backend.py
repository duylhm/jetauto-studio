"""Single-worker loopback production launcher for JetAuto Lab Studio FastAPI backend."""
from __future__ import annotations

import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = REPO_ROOT / "backend"
for candidate in (str(REPO_ROOT), str(BACKEND_ROOT)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import uvicorn  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from app.config import BACKEND_DIR, StudioSettings  # noqa: E402
from app.main import create_app  # noqa: E402

DEFAULT_EXTERNAL_BAGS_DIR = Path(r"C:\Users\nduy1\Desktop\jetauto_bags_copy")


def resolve_eval_scripts_dir(env: dict[str, str] | None = None) -> Path:
    source = env if env is not None else os.environ
    configured = source.get("JETAUTO_EVAL_SCRIPTS_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if (DEFAULT_EXTERNAL_BAGS_DIR / "compare_vint_demo.py").is_file():
        return DEFAULT_EXTERNAL_BAGS_DIR.resolve()
    return (BACKEND_DIR / "eval_scripts").resolve()


def resolve_default_bag_dir(env: dict[str, str] | None = None) -> Path:
    source = env if env is not None else os.environ
    configured = source.get("JETAUTO_DEFAULT_BAG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if DEFAULT_EXTERNAL_BAGS_DIR.is_dir():
        return DEFAULT_EXTERNAL_BAGS_DIR.resolve()
    return (BACKEND_DIR / "data" / "bags").resolve()


def build_prod_settings(env: dict[str, str] | None = None) -> StudioSettings:
    source = env if env is not None else os.environ
    token = source.get("JETAUTO_SESSION_TOKEN", "").strip()
    if len(token) < 32:
        raise RuntimeError(
            "JETAUTO_SESSION_TOKEN must be set to a cryptographic per-session token (>= 32 chars) via scripts/start.ps1"
        )
    kwargs: dict[str, object] = {
        "session_token": token,
        "eval_scripts_dir": resolve_eval_scripts_dir(source),
        "default_pc_bag_dir": resolve_default_bag_dir(source),
        "enable_instance_lock": True,
    }
    db_override = source.get("JETAUTO_DB_PATH", "").strip()
    if db_override:
        kwargs["db_path"] = Path(db_override).expanduser().resolve()
    lock_override = source.get("JETAUTO_LOCKFILE_PATH", "").strip()
    if lock_override:
        kwargs["lockfile_path"] = Path(lock_override).expanduser().resolve()
    return StudioSettings(**kwargs)


def create_prod_app(env: dict[str, str] | None = None) -> FastAPI:
    settings = build_prod_settings(env)
    return create_app(settings)


def main() -> int:
    app = create_prod_app()
    settings: StudioSettings = app.state.settings
    # Strictly loopback 127.0.0.1:8000, single process, no --reload while operating hardware.
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        workers=1,
        reload=False,
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
