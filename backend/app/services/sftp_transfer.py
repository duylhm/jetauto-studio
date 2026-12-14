"""Atomic configuration and weight transfers over the robot transport."""
import asyncio
import hashlib
from pathlib import Path
import posixpath
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi import HTTPException
import yaml

from app.models.schemas import ProfileDefinition, WeightUploadResponse
from app.services.profile_registry import robot_path
from app.services.robot_transport import RobotTransport

DEPLOY = "/home/jetauto/visualnav-transformer/deployment"
MODELS = DEPLOY + "/config/models.yaml"
ROBOT = DEPLOY + "/config/robot.yaml"
GOALS = DEPLOY + "/topomaps/images"
MODEL_SOURCE = "robot:vint_models_yaml"
MODEL_KEY = r"^[a-zA-Z0-9_-]{1,64}$"


async def read_config(transport, path):
    if hasattr(transport, "read_remote_text"):
        original = await transport.read_remote_text(path)
    else:
        with TemporaryDirectory() as temp:
            target = Path(temp) / "config.yaml"
            await transport.sftp_get_atomic(path, target)
            original = target.read_bytes().decode("utf-8")
    data = yaml.safe_load(original)
    if not isinstance(data, dict):
        raise HTTPException(409, "Invalid remote configuration")
    return original, data


async def write_text(transport, path, text):
    if hasattr(transport, "write_remote_text_atomic"):
        await transport.write_remote_text_atomic(path, text)
    else:
        with TemporaryDirectory() as temp:
            source = Path(temp) / "config.yaml"
            source.write_bytes(text.encode("utf-8"))
            await transport.sftp_put_atomic(source, path)


async def replace_config(transport, path, original, data):
    updated = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    await write_text(transport, path + ".bak", original)
    await write_text(transport, path, updated)


async def model_keys(transport, source):
    if source != MODEL_SOURCE:
        raise HTTPException(404, "Unknown options source")
    _, models = await read_config(transport, MODELS)
    return sorted(key for key in models if isinstance(key, str))


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class SFTPWeightUploader:
    def __init__(self, transport: RobotTransport):
        self.transport = transport
        self._lock = asyncio.Lock()

    async def upload_weight(self, profile: ProfileDefinition, local_path: Path, model_key: str,
                            model_type: str = "vint") -> WeightUploadResponse:
        artifacts = profile.artifacts or {}
        if not re.fullmatch(MODEL_KEY, model_key) or not re.fullmatch(MODEL_KEY, model_type):
            raise HTTPException(422, "Invalid model key or type")
        ext = local_path.suffix.lower()
        if (artifacts.get("trust_boundary") != "local_lab_trusted"
                or ext not in artifacts.get("accept_extensions", [])
                or not artifacts.get("weights_dir") or not artifacts.get("register_in_models_yaml")):
            raise HTTPException(409, "Unsupported weight upload")
        # Never replace the currently registered checkpoint before verifying the new one.
        remote = robot_path(artifacts["weights_dir"], f"{uuid4().hex}-{model_key}{ext}")
        registry = artifacts["register_in_models_yaml"]
        size = local_path.stat().st_size
        if not size:
            raise HTTPException(409, "Empty checkpoint")
        digest = await asyncio.to_thread(_digest, local_path)
        async with self._lock:
            free = (await self.transport.probe_system_health()).disk_free_mib
            remaining = free - (size + 1048575) // 1048576
            if remaining < 1536:
                raise HTTPException(409, "Insufficient disk margin after upload")
            original, models = await read_config(self.transport, registry)
            template = models.get(model_type)
            if not isinstance(template, dict) or not template.get("config_path"):
                raise HTTPException(409, "Model type has no registered configuration")
            await self.transport.sftp_put_atomic(local_path, remote)
            if await self.transport.remote_sha256(remote) != digest:
                raise HTTPException(409, "Remote weight checksum mismatch")
            models[model_key] = dict(template, ckpt_path=posixpath.relpath(remote, DEPLOY))
            await replace_config(self.transport, registry, original, models)
            return WeightUploadResponse(model_key=model_key, remote_path=remote, sha256=digest,
                                        size_bytes=size, registered_in_models_yaml=True,
                                        robot_free_mib_after=remaining)
