"""Schema-validated DSL v1 definitions and literal process arguments."""
import json
import math
import posixpath
import re
from dataclasses import dataclass
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError
import yaml

from app.models.schemas import ProfileDefinition, ProfileParameterSpec, ProfileSummary


class ProfileValidationError(ValueError):
    pass


class PathContainmentError(ProfileValidationError):
    pass


@dataclass(frozen=True)
class ResolvedProcessSpec:
    id: str
    role: str
    interpreter: str
    cwd: str
    argv: list[str]
    env: dict[str, str]
    readiness: dict
    stop_policy: str
    stop_order: int
    depends_on: list[str]


def robot_path(root: str, value: str, extensions=(), *, directory=False) -> str:
    if not root or not posixpath.isabs(root) or "\\" in value or "\0" in value or not value:
        raise PathContainmentError("Invalid robot path")
    base = posixpath.normpath(root)
    path = posixpath.normpath(posixpath.join(base, value))
    if path == base and directory:
        return path
    if (path == base or not path.startswith(base.rstrip("/") + "/")
            or (extensions and posixpath.splitext(path)[1].lower() not in extensions)):
        raise PathContainmentError("Path outside root or unsupported extension")
    return path


def _resolve(param: ProfileParameterSpec, value):
    widget = param.widget
    if widget in ("integer", "number"):
        if (type(value) not in (int, float) or (widget == "integer" and type(value) is not int)
                or (type(value) is float and not math.isfinite(value))
                or (param.min is not None and value < param.min)
                or (param.max is not None and value > param.max)):
            raise ProfileValidationError(f"Invalid numeric value for {param.key}")
    elif widget == "boolean":
        if type(value) is not bool:
            raise ProfileValidationError(f"Expected boolean for {param.key}")
    elif widget == "select":
        if type(value) is bool or value not in [item.value for item in param.options]:
            raise ProfileValidationError(f"Invalid option for {param.key}")
    elif not isinstance(value, str) or (param.required and not value):
        raise ProfileValidationError(f"Expected string for {param.key}")
    elif widget in ("robot_file", "robot_dir"):
        return robot_path(param.root, value, param.allowed_extensions, directory=widget == "robot_dir")
    elif widget == "local_file":
        if not param.root or "\0" in value or ":" in value[2:] or ".." in Path(value).parts:
            raise PathContainmentError("Invalid local file")
        root = Path(param.root).resolve()
        path = (root / value).resolve()
        if (path == root or not path.is_relative_to(root)
                or (param.allowed_extensions and path.suffix.lower() not in param.allowed_extensions)):
            raise PathContainmentError("Invalid local file")
        return str(path)
    if isinstance(value, str) and "\0" in value:
        raise ProfileValidationError("NUL in argument")
    return value


class ProfileRegistry:
    def __init__(self, profiles_dir: Path, schema_path: Path):
        validator = Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8")))
        self._profiles = {}
        for path in sorted(profiles_dir.iterdir()):
            if path.name == "bag_presets.yaml" or path.suffix not in (".yaml", ".yml"):
                continue
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                validator.validate(raw)
                profile = ProfileDefinition.model_validate(raw)
                keys = [p.key for p in profile.parameters]
                graph = {p["id"]: p.get("depends_on", []) for p in profile.processes}
                if (profile.id in self._profiles or len(set(keys)) != len(keys)
                        or len(graph) != len(profile.processes)):
                    raise ProfileValidationError("Duplicate profile, parameter or process ID")
                if any(dep not in graph for deps in graph.values() for dep in deps):
                    raise ProfileValidationError("Unknown process dependency")
                list(TopologicalSorter(graph).static_order())
                self._profiles[profile.id] = profile
            except (ValueError, ValidationError, yaml.YAMLError) as exc:
                raise ProfileValidationError(f"Invalid profile {path.name}: {exc}") from exc

    def list_profiles(self) -> list[ProfileSummary]:
        return [ProfileSummary.model_validate(p.model_dump()) for p in self._profiles.values()]

    def get_profile(self, profile_id: str) -> ProfileDefinition:
        return self._profiles[profile_id].model_copy(deep=True)

    def collect_robot_path_checks(self, profile_id: str, user_params: dict[str, Any]) -> list[dict[str, Any]]:
        # Lexical validation on Windows cannot resolve Linux symlinks. Send
        # every declared robot path to the supervisor for realpath admission.
        profile = self.get_profile(profile_id)
        return [dict(root=posixpath.normpath(param.root),
                     path=_resolve(param, user_params.get(param.key, param.default)),
                     directory=param.widget == "robot_dir")
                for param in profile.parameters if param.widget in ("robot_file", "robot_dir")]

    def build_process_specs(self, profile_id: str, user_params: dict[str, Any]) -> list[ResolvedProcessSpec]:
        profile = self.get_profile(profile_id)
        if user_params.keys() - {param.key for param in profile.parameters}:
            raise ProfileValidationError("Unknown parameter")
        values = {p.key: _resolve(p, user_params.get(p.key, p.default)) for p in profile.parameters}

        def substitute(match):
            key = match.group(1)
            if key not in values:
                raise ProfileValidationError(f"Unknown placeholder {key}")
            return str(values[key])

        specs = []
        for proc in profile.processes:
            argv = [re.sub(r"\{param\.([^{}]+)\}", substitute, arg) for arg in proc["argv"]]
            specs.append(ResolvedProcessSpec(**{"env": {}, "depends_on": [], "stop_order": 0,
                                                **proc, "argv": argv}))
        return specs
