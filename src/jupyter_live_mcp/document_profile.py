# Copyright (c) 2026 jlee-ax
"""Install only the exact trusted document adapter into private managed state."""

from __future__ import annotations

import errno
import hashlib
import importlib.resources
import json
import os
import secrets
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

from jupyter_live_mcp.document_provenance import (
    lock_owner,
    owner_lock_conflicts,
    owner_lock_format,
    owner_record,
)
from jupyter_live_mcp.runtime_models import SessionRuntimeError

DOCUMENT_PROFILE: Final = "local-document-v1"
DOCUMENT_OWNER_FILE: Final = "document-owner"
DOCUMENT_SERVER_MODULE: Final = "jupyter_live_document_runtime_v1"
DOCUMENT_PROVENANCE_MODULE: Final = "jupyter_live_document_provenance_v1"
DOCUMENT_ROUTE: Final = "/_jupyter-live/document-v1"
DOCUMENT_OWNER_HEADER: Final = "X-Jupyter-Live-Document-Owner"
DOCUMENT_CHILD_TOOL: Final = "_jupyter_live_document_selection_v1"
_MAX_OWNER_BYTES: Final = 128

_VERSIONS: Final = {
    "jupyter-server": "2.21.3",
    "jupyter-client": "8.10.0",
    "ipykernel": "7.4.0",
    "jupyter-server-nbmodel": "0.2.10",
    "jupyterlab": "4.7.0",
    "jupyter-server-ydoc": "2.4.2",
    "jupyter-server-fileid": "0.10.0",
    "jupyter-ydoc": "3.5.0",
    "pycrdt": "0.13.1",
    "jupyter-events": "0.12.1",
    "jupyter-mcp-server": "1.1.4",
    "jupyter-kernel-client": "1.2.1",
    "jupyter-nbmodel-client": "1.5.1",
    "code-sandboxes": "0.17.0",
    "mcp": "1.30.0",
}
_VERSION_PROBE: Final = """
import json, sys
from importlib.metadata import version
print(json.dumps({p:version(p) for p in sys.argv[1:]}))
"""
_SOURCES: Final = (
    "document_provenance.py",
    "document_server_runtime.py",
    "document_backend_observer.py",
)
# Read and hash the same bytes that are executed in the selected interpreter.
# No user path imports, sys.path modification, or global installation.
_VERIFIED_LOAD: Final = """
import hashlib, sys, types
from pathlib import Path
def load_document_module(name, path, digest):
    source = Path(path).read_bytes()
    if hashlib.sha256(source).hexdigest() != digest:
        raise RuntimeError("Managed document adapter source differs")
    module = types.ModuleType(name)
    module.__file__ = path
    sys.modules[name] = module
    exec(compile(source, path, "exec"), module.__dict__)
    return module
"""
_CHILD_BOOTSTRAP: Final = (
    _VERIFIED_LOAD
    + """
path, digest = sys.argv[1:3]
sys.argv = [path, *sys.argv[3:]]
load_document_module("__main__", path, digest)
"""
)


def document_profile_supported(python: str) -> bool:
    """Check the exact installed local stack without importing Jupyter on attach."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or owner_lock_format() is None:
        return False
    try:
        # diff-guard-ok: fixed read-only metadata probe in the selected interpreter.
        process = subprocess.run(  # noqa: S603
            [python, "-I", "-c", _VERSION_PROBE, *_VERSIONS],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return cast("object", json.loads(process.stdout)) == _VERSIONS
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _source(name: str) -> bytes:
    if name not in _SOURCES:
        message = "Unknown managed document source."
        raise SessionRuntimeError(message)
    return importlib.resources.files("jupyter_live_mcp").joinpath(name).read_bytes()


def source_digest(name: str) -> str:
    """Digest of an exact bundled managed adapter source."""
    return hashlib.sha256(_source(name)).hexdigest()


def install_document_sources(state: Path) -> None:
    """Copy fixed trusted sources into the private managed runtime only."""
    for name in _SOURCES:
        source = _source(name)
        fd = os.open(state / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            _ = stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())


def document_server_config(state: Path) -> str:
    """Load only the verified bundled adapter bytes in the selected server."""
    provenance = str(state / "document_provenance.py")
    adapter = str(state / "document_server_runtime.py")
    # The source bytes are independently verified before executing the fixed
    # module. Keep Jupyter's real default AsyncLargeFileManager semantics.
    return "".join(
        (
            _VERIFIED_LOAD,
            "from jupyter_server.serverapp import ServerApp\n",
            "from jupyter_server.services.contents.largefilemanager import AsyncLargeFileManager\n",
            "assert ServerApp().contents_manager_class is AsyncLargeFileManager\n",
            f"load_document_module({DOCUMENT_PROVENANCE_MODULE!r}, {provenance!r}, ",
            f"{source_digest('document_provenance.py')!r})\n",
            f"_live_document = load_document_module({DOCUMENT_SERVER_MODULE!r}, {adapter!r}, ",
            f"{source_digest('document_server_runtime.py')!r})\n",
            f"_live_document.configure({str(state)!r})\n",
            "c.ServerApp.contents_manager_class = _live_document.DocumentContentsManager\n",
            f"c.ServerApp.jpserver_extensions[{DOCUMENT_SERVER_MODULE!r}] = True\n",
        )
    )


def document_child_args(state: Path) -> list[str]:
    """Start the same pinned upstream CLI with one private typed observer."""
    return [
        "-I",
        "-c",
        _CHILD_BOOTSTRAP,
        str(state / "document_backend_observer.py"),
        source_digest("document_backend_observer.py"),
        "start",
        "--transport",
        "stdio",
    ]


_OwnerStamp = tuple[int, int, int, int, int]
_ACTIVE_OWNER_INODES: set[tuple[int, int]] = set()


def _owner_stamp(details: os.stat_result) -> _OwnerStamp:
    if (
        not stat.S_ISREG(details.st_mode)
        or details.st_uid != os.getuid()
        or details.st_nlink != 1
        or stat.S_IMODE(details.st_mode) & 0o077
        or not 0 < details.st_size <= _MAX_OWNER_BYTES
    ):
        message = "Managed document owner capability is not private exact state."
        raise SessionRuntimeError(message)
    return (
        details.st_dev,
        details.st_ino,
        details.st_size,
        details.st_mtime_ns,
        details.st_ctime_ns,
    )


def _current_stamp(path: Path) -> _OwnerStamp | None:
    try:
        return _owner_stamp(path.lstat())
    except FileNotFoundError:
        return None


@dataclass(slots=True)
class DocumentOwner:
    """One capability inode exclusively locked by the live selected owner."""

    capability: str = field(repr=False)
    descriptor: int | None = field(repr=False)
    stamp: _OwnerStamp = field(repr=False)

    def close(self) -> None:
        """Release only this owner's exact process-bound descriptor."""
        if self.descriptor is not None:
            try:
                os.close(self.descriptor)
            except OSError as error:
                if error.errno != errno.EBADF:
                    raise
            self.descriptor = None
            _ACTIVE_OWNER_INODES.discard(self.stamp[:2])


def _owned_path(path: Path, owner: DocumentOwner) -> _OwnerStamp:
    fd = owner.descriptor
    if (
        fd is None
        or _owner_stamp(os.fstat(fd)) != owner.stamp
        or _current_stamp(path) != owner.stamp
    ):
        message = "Managed document owner capability could not be revoked."
        raise SessionRuntimeError(message)
    return owner.stamp


def _stale_path(path: Path) -> _OwnerStamp | None:
    before = _current_stamp(path)
    if before is None:
        return None
    if before[:2] in _ACTIVE_OWNER_INODES:
        # Opening/closing any descriptor to our live inode releases process
        # record locks. Rotation must explicitly carry its existing owner.
        message = "An active document owner requires exact rotation."
        raise SessionRuntimeError(message)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        actual = _owner_stamp(os.fstat(fd))
        data = os.read(fd, _MAX_OWNER_BYTES + 1)
        _ = owner_record(data)
        if (
            actual != before
            or _owner_stamp(os.fstat(fd)) != before
            or _current_stamp(path) != before
            or len(data) != before[2]
            or owner_lock_conflicts(fd)
        ):
            message = "Managed document owner is not an exact released record."
            raise SessionRuntimeError(message)
        return before
    finally:
        os.close(fd)


def new_document_owner(state: Path, *, prior: DocumentOwner | None = None) -> DocumentOwner:
    """Install an exact new locked capability under the selected lease.

    Rotate only the recorded owned inode; a new attachment may replace an
    exact private, released previous record, never a foreign replacement.
    """
    path = state / DOCUMENT_OWNER_FILE
    expected = _stale_path(path) if prior is None else _owned_path(path, prior)
    owner = secrets.token_urlsafe(32)
    name: str | None = None
    fd: int | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=state, prefix=".document-owner-", mode="w", encoding="ascii", delete=False
        ) as stream:
            name = stream.name
            _ = stream.write(f"{os.getpid()}:{owner}")
            stream.flush()
            os.fsync(stream.fileno())
            fd = os.dup(stream.fileno())
        # POSIX locks are process-owned; acquire only after the temporary
        # stream closes and retain the one non-inherited descriptor.
        lock_owner(fd, owner)
        current = _current_stamp(path) if prior is None else _owned_path(path, prior)
        if current != expected:
            message = "Managed document owner path changed; no replacement was installed."
            raise SessionRuntimeError(message)
        _ = Path(name).replace(path)
        name = None
        stamp = _owner_stamp(os.fstat(fd))
        if _current_stamp(path) != stamp:
            message = "Managed document owner path changed during installation."
            raise SessionRuntimeError(message)
        result = DocumentOwner(owner, fd, stamp)
        _ACTIVE_OWNER_INODES.add(stamp[:2])
        fd = None
        return result
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)
        if fd is not None:
            os.close(fd)


def revoke_document_owner(state: Path, owner: DocumentOwner) -> None:
    """Revoke the original process lock without unlinking a foreign inode."""
    path = state / DOCUMENT_OWNER_FILE
    try:
        if _current_stamp(path) is not None:
            _ = _owned_path(path, owner)
            path.unlink()
    finally:
        owner.close()
