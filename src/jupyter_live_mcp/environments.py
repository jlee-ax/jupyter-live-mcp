# Copyright (c) 2026 jlee-ax
"""Discover, inspect and explicitly prepare user-selected Python environments."""

import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from pathlib import Path
from typing import Final

from packaging.requirements import Requirement
from packaging.version import InvalidVersion, Version
from pydantic import ValidationError

from jupyter_live_mcp.environment_models import (
    CondaEnvironments,
    EnvironmentInfo,
    EnvironmentOperationError,
    InterpreterProbe,
)

REQUIRED_PACKAGES: Final = (
    "jupyterlab>=4,<5",
    "jupyter-collaboration>=4,<5",
    "ipykernel>=6,<8",
    "jupyter-mcp-server==1.1.4",
    "code-sandboxes==0.17.0",
)
MINIMUM_PYTHON: Final = Version("3.11")
MAX_CANDIDATES: Final = 32
connection_working_dir: ContextVar[Path | None] = ContextVar("connection_working_dir", default=None)
PROBE: Final = """
import hashlib
import importlib.metadata
import json
import os
import re
import sys
packages = {}
for name in sys.argv[2:]:
    try:
        packages[name] = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        packages[name] = None
fingerprint = None
if sys.argv[1] == "1":
    distributions = []
    for distribution in importlib.metadata.distributions():
        metadata = distribution.metadata
        distributions.append((
            re.sub(r"[-_.]+", "-", metadata.get("Name") or "").lower(),
            metadata.get("Version") or "",
        ))
    identity = json.dumps({
        "prefix": os.path.realpath(sys.prefix),
        "executable": os.path.realpath(sys.executable),
        "version": ".".join(map(str, sys.version_info[:3])),
        "platform": sys.platform,
        "distributions": sorted(distributions),
    }, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(identity.encode("utf-8")).hexdigest()
print(json.dumps({"prefix": sys.prefix,
                  "version": ".".join(map(str, sys.version_info[:3])),
                  "packages": packages, "fingerprint": fingerprint}))
"""


def _which(name: str) -> str | None:
    """Resolve PATH relative to the calling relay, never the daemon state directory."""
    cwd = connection_working_dir.get()
    if cwd is None:
        return shutil.which(name)
    path = os.pathsep.join(str(cwd / entry) for entry in os.get_exec_path())
    return shutil.which(name, path=path)


def _run(command: list[str], timeout: int) -> str:
    """Run an explicit executable with bounded duration and isolated input."""
    cwd = connection_working_dir.get()
    env = None if cwd is None else {**os.environ, "PWD": str(cwd)}
    try:
        result = subprocess.run(  # noqa: S603 - argv, never a shell; user selects executable.
            command,
            capture_output=True,
            text=True,
            check=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            cwd=cwd,
            env=env,
        )
    except FileNotFoundError as exc:
        message = "Executable not found. Check the path or select a different Python."
        raise EnvironmentOperationError(command[0], message) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvironmentOperationError(
            command[0], f"operation failed ({type(exc).__name__})"
        ) from exc
    return result.stdout


def inspect_environment(python: Path, *, include_fingerprint: bool = True) -> EnvironmentInfo:
    """Inspect a Python path without resolving away a virtualenv's symlink."""
    selected, _ = inspect_packages(python, include_fingerprint=include_fingerprint)
    return selected


def inspect_packages(
    python: Path, *packages: str, include_fingerprint: bool = True
) -> tuple[EnvironmentInfo, dict[str, str | None]]:
    """Collect the environment and exact optional package versions in one fresh process."""
    invocation = python.expanduser().absolute()
    requirements = tuple(Requirement(value) for value in REQUIRED_PACKAGES)
    raw = _run(
        [
            str(invocation),
            "-I",
            "-c",
            PROBE,
            "1" if include_fingerprint else "0",
            *(r.name for r in requirements),
            *packages,
        ],
        10,
    )
    try:
        probe = InterpreterProbe.model_validate_json(raw)
        missing: list[str] = []
        if Version(probe.version) < MINIMUM_PYTHON:
            missing.append(f"Python>=3.11 (found {probe.version})")
        for requirement in requirements:
            installed = probe.packages.get(requirement.name)
            if installed is None:
                missing.append(str(requirement))
            elif Version(installed) not in requirement.specifier:
                missing.append(f"{requirement} (found {installed})")
    except (ValidationError, InvalidVersion) as exc:
        raise EnvironmentOperationError(str(invocation), "invalid interpreter metadata") from exc
    info = EnvironmentInfo(
        python=str(invocation),
        prefix=probe.prefix,
        version=probe.version,
        name=Path(probe.prefix).name,
        missing_packages=tuple(missing),
        ready=not missing,
        fingerprint=probe.fingerprint,
    )
    return info, probe.packages


def _environment_python(prefix: Path) -> Path:
    """Select the interpreter layout for the current operating system."""
    if os.name == "nt" and (prefix / "python.exe").is_file():
        return prefix / "python.exe"
    return prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def discover_environments(project: Path) -> list[EnvironmentInfo]:
    """Inspect bounded known locations; do not walk unrelated directories."""
    cwd = connection_working_dir.get() or Path.cwd()
    candidates = [_environment_python(cwd / project / name) for name in (".venv", "venv")]
    candidates.extend(
        _environment_python(cwd / Path(prefix).expanduser())
        for key in ("VIRTUAL_ENV", "CONDA_PREFIX")
        if (prefix := os.environ.get(key))
    )
    candidates.append(Path(sys.executable))
    if path_python := _which("python"):
        candidates.append(Path(path_python))
    if conda := _which("conda"):
        try:
            conda_envs = CondaEnvironments.model_validate_json(
                _run([conda, "env", "list", "--json"], 10)
            )
        except (EnvironmentOperationError, ValidationError):
            conda_envs = CondaEnvironments(envs=())
        candidates.extend(
            _environment_python(cwd / Path(p).expanduser())
            for p in conda_envs.envs[:MAX_CANDIDATES]
        )
    paths = dict.fromkeys(cwd / candidate.expanduser() for candidate in candidates[:MAX_CANDIDATES])
    return _discover([path for path in paths if path.is_file()])


def _discover(paths: list[Path]) -> list[EnvironmentInfo]:
    if not paths:
        return []
    # Only independent, read-only interpreter probes overlap. A relay's PWD
    # must reach every subprocess. Resolve duplicate prefixes in priority order.
    by_prefix: dict[str, EnvironmentInfo] = {}
    with ThreadPoolExecutor(max_workers=min(4, len(paths))) as workers:
        probes = [
            workers.submit(copy_context().run, inspect_environment, path, include_fingerprint=False)
            for path in paths
        ]
        for future in probes:
            try:
                info = future.result()
            except EnvironmentOperationError:
                continue
            _ = by_prefix.setdefault(info.prefix, info)
    return list(by_prefix.values())


def create_environment(base_python: Path, target: Path) -> EnvironmentInfo:
    """Create a new venv only when explicitly requested, never over an existing path."""
    base = inspect_environment(base_python)
    if Version(base.version) < MINIMUM_PYTHON:
        raise EnvironmentOperationError(
            base.python, f"Python>=3.11 required (found {base.version})"
        )
    destination = target.expanduser().absolute()
    try:
        destination.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise EnvironmentOperationError(
            str(destination), "cannot create target; choose a new writable path"
        ) from exc
    # Preserve any partial environment: a failed command does not prove that
    # the target is safe to remove or reuse.
    recovery = (
        "The target may contain a partial environment. Choose a new unused target path to retry."
    )
    try:
        _ = _run([base.python, "-I", "-m", "venv", str(destination)], 120)
    except EnvironmentOperationError as exc:
        raise EnvironmentOperationError(
            str(destination), f"Virtual environment creation failed: {exc.reason}. {recovery}"
        ) from exc
    try:
        return inspect_environment(_environment_python(destination))
    except EnvironmentOperationError as exc:
        raise EnvironmentOperationError(
            str(destination), f"Virtual environment inspection failed: {exc.reason}. {recovery}"
        ) from exc


def install_dependencies(python: Path) -> EnvironmentInfo:
    """Install required packages into the explicitly selected interpreter using uv."""
    info = inspect_environment(python)
    if Version(info.version) < MINIMUM_PYTHON:
        raise EnvironmentOperationError(
            info.python, f"Python>=3.11 required (found {info.version})"
        )
    uv = _which("uv")
    if uv is None:
        raise EnvironmentOperationError(info.python, "uv is required to install dependencies")
    _ = _run([uv, "pip", "install", "--python", info.python, *REQUIRED_PACKAGES], 600)
    return inspect_environment(Path(info.python))
