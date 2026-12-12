# -*- coding: utf-8 -*-
import ast
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Set, Tuple

ROBOT_SIDE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = ROBOT_SIDE_DIR.parent

FORBIDDEN_BUILTIN_SUBSCRIPTS = frozenset(
    ["list", "dict", "tuple", "set", "frozenset", "type"]
)
FORBIDDEN_TYPING_NAMES = frozenset(
    ["Literal", "Final", "TypedDict", "Protocol", "runtime_checkable", "Annotated", "Self"]
)
FORBIDDEN_ATTR_CALLS = frozenset(
    [
        "is_relative_to",
        "removeprefix",
        "removesuffix",
        "monotonic_ns",
        "time_ns",
        "perf_counter_ns",
    ]
)
SUBPROCESS_CALL_NAMES = frozenset(
    ["run", "Popen", "call", "check_call", "check_output"]
)
FORBIDDEN_SUBPROCESS_KWARGS = frozenset(["capture_output", "text"])
NO_TORCH_MODULES = (
    "safety_constants.py",
    "motion_safety_gate.py",
    "job_supervisor.py",
)
REQUIRED_MODULES = NO_TORCH_MODULES + (
    "vint_core.py", "vint_short_runner.py", "pd_controller_safe.py",
)


def _iter_robot_side_py_files():
    # type: () -> List[Path]
    files = sorted(ROBOT_SIDE_DIR.rglob("*.py"))
    return [p for p in files if "__pycache__" not in p.parts]


def _annotation_has_pep604_union(node):
    # type: (ast.AST) -> bool
    for child in ast.walk(node):
        if isinstance(child, ast.BinOp) and isinstance(child.op, ast.BitOr):
            return True
    return False


def _collect_py36_violations(py_path):
    # type: (Path) -> List[str]
    source = py_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_path))
    rel = py_path.relative_to(REPO_ROOT).as_posix()
    violations = []  # type: List[str]

    named_expr_cls = getattr(ast, "NamedExpr", None)
    match_cls = getattr(ast, "Match", None)

    annotation_nodes = []  # type: List[Tuple[int, ast.AST]]

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", 0)

        if named_expr_cls is not None and isinstance(node, named_expr_cls):
            violations.append("{}:{}: forbidden walrus operator (:=)".format(rel, lineno))

        if match_cls is not None and isinstance(node, match_cls):
            violations.append("{}:{}: forbidden match/case syntax".format(rel, lineno))

        if isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                for alias in node.names:
                    if alias.name == "annotations":
                        violations.append(
                            "{}:{}: forbidden from __future__ import annotations".format(rel, lineno)
                        )
            if node.module == "dataclasses" or (
                node.module is not None and node.module.startswith("dataclasses.")
            ):
                violations.append("{}:{}: forbidden dataclasses import".format(rel, lineno))
            if node.module == "typing":
                for alias in node.names:
                    if alias.name in FORBIDDEN_TYPING_NAMES:
                        violations.append(
                            "{}:{}: forbidden Python 3.8+ typing.{}".format(rel, lineno, alias.name)
                        )

        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "dataclasses" or alias.name.startswith("dataclasses."):
                    violations.append("{}:{}: forbidden dataclasses import".format(rel, lineno))

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            posonly = getattr(node.args, "posonlyargs", ())
            if len(posonly) > 0:
                violations.append(
                    "{}:{}: forbidden positional-only arguments (/)".format(rel, lineno)
                )
            for arg in (
                list(node.args.args)
                + list(node.args.kwonlyargs)
                + [node.args.vararg, node.args.kwarg]
            ):
                if arg is not None and getattr(arg, "annotation", None) is not None:
                    annotation_nodes.append((getattr(arg, "lineno", lineno), arg.annotation))
            returns_ann = getattr(node, "returns", None)
            if returns_ann is not None:
                annotation_nodes.append((lineno, returns_ann))

        if isinstance(node, ast.AnnAssign) and node.annotation is not None:
            annotation_nodes.append((lineno, node.annotation))

        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Name) and node.value.id in FORBIDDEN_BUILTIN_SUBSCRIPTS:
                violations.append(
                    "{}:{}: forbidden builtin generic subscript {}[...]".format(
                        rel, lineno, node.value.id
                    )
                )

        if isinstance(node, ast.Call):
            func_name = None
            is_shlex_join = False
            if isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
                if func_name in FORBIDDEN_ATTR_CALLS:
                    violations.append(
                        "{}:{}: forbidden Python 3.7+ attribute .{}()".format(
                            rel, lineno, func_name
                        )
                    )
                if (
                    func_name == "join"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "shlex"
                ):
                    is_shlex_join = True
            elif isinstance(node.func, ast.Name):
                func_name = node.func.id

            if is_shlex_join:
                violations.append("{}:{}: forbidden shlex.join()".format(rel, lineno))

            if func_name in SUBPROCESS_CALL_NAMES:
                for kw in node.keywords:
                    if kw.arg in FORBIDDEN_SUBPROCESS_KWARGS:
                        violations.append(
                            "{}:{}: forbidden Python 3.7+ subprocess kwarg {}=...".format(
                                rel, lineno, kw.arg
                            )
                        )

    for ann_line, ann_node in annotation_nodes:
        if _annotation_has_pep604_union(ann_node):
            violations.append(
                "{}:{}: forbidden PEP 604 union annotation (X | Y)".format(rel, ann_line)
            )

    return violations


def test_required_robot_side_modules_exist_and_are_py36_compatible():
    for module_name in REQUIRED_MODULES:
        target = ROBOT_SIDE_DIR / module_name
        assert target.is_file(), "Missing required module: {}".format(target)

    py_files = _iter_robot_side_py_files()
    assert len(py_files) >= 4

    all_violations = []  # type: List[str]
    for py_file in py_files:
        all_violations.extend(_collect_py36_violations(py_file))

    assert all_violations == [], "Python 3.6 compatibility violations:\n" + "\n".join(
        all_violations
    )


def test_safety_gate_and_supervisor_have_zero_torch_or_top_level_rospy_imports():
    for module_name in NO_TORCH_MODULES:
        py_path = ROBOT_SIDE_DIR / module_name
        assert py_path.is_file(), "Missing required module: {}".format(py_path)
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))

        torch_refs = []  # type: List[str]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "torch" or alias.name.startswith("torch."):
                        torch_refs.append("{}:{}".format(module_name, node.lineno))
            elif isinstance(node, ast.ImportFrom):
                if node.module == "torch" or (
                    node.module is not None and node.module.startswith("torch.")
                ):
                    torch_refs.append("{}:{}".format(module_name, node.lineno))

        assert torch_refs == [], "Forbidden torch import in {}: {}".format(
            module_name, torch_refs
        )

        for top_node in tree.body:
            if isinstance(top_node, ast.Import):
                for alias in top_node.names:
                    assert not alias.name.startswith("rospy"), (
                        "Top-level rospy import must stay lazy inside run_ros_node(): "
                        + module_name
                    )
            elif isinstance(top_node, ast.ImportFrom):
                mod = top_node.module or ""
                assert not mod.startswith("rospy"), (
                    "Top-level rospy import must stay lazy inside run_ros_node(): "
                    + module_name
                )


def test_deploy_to_robot_dry_run_writes_sha256_manifest(tmp_path):
    script_path = ROBOT_SIDE_DIR / "deploy_to_robot.ps1"
    assert script_path.is_file(), "Missing deploy script: {}".format(script_path)

    manifest_path = tmp_path / "deploy_manifest.json"
    proc = subprocess.Popen(
        [
            "pwsh",
            "-NoProfile",
            "-File",
            str(script_path),
            "-DryRun",
            "-ManifestOut",
            str(manifest_path),
        ],
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    out, err = proc.communicate(timeout=15)
    assert proc.returncode == 0, "deploy_to_robot.ps1 -DryRun failed:\n{}\n{}".format(
        out, err
    )
    assert manifest_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert len(manifest.get("git_commit", "")) == 40
    files_map = manifest.get("files", {})  # type: dict

    expected_py = sorted(p.name for p in ROBOT_SIDE_DIR.glob("*.py"))
    assert sorted(files_map.keys()) == expected_py

    for fname in expected_py:
        expected_sha = hashlib.sha256((ROBOT_SIDE_DIR / fname).read_bytes()).hexdigest()
        assert files_map[fname]["sha256"] == expected_sha


def test_flat_remote_agent_dir_imports_without_robot_side_parent_package(tmp_path):
    flat_dir = tmp_path / "jetauto_studio_agent"
    flat_dir.mkdir(parents=True, exist_ok=True)
    for py_file in ROBOT_SIDE_DIR.glob("*.py"):
        shutil.copy2(str(py_file), str(flat_dir / py_file.name))

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import safety_constants, motion_safety_gate, job_supervisor; "
            "import vint_core, vint_short_runner, pd_controller_safe; "
            "g = motion_safety_gate.SafetyGateCore(); assert g.state == 'DISARMED'",
        ],
        cwd=str(flat_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 0, "Flat deploy import failed:\n{}\n{}".format(out, err)


def test_new_navigation_modules_keep_heavy_imports_lazy():
    for module_name in ("vint_core.py", "vint_short_runner.py", "pd_controller_safe.py"):
        tree = ast.parse((ROBOT_SIDE_DIR / module_name).read_text(encoding="utf-8"))
        for node in tree.body:
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            assert not any(name.split(".")[0] in ("torch", "rospy") for name in names)

