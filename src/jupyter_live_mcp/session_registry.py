# Copyright (c) 2026 jlee-ax
"""Private session records and a crash-released cooperative controller lock."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from jupyter_live_mcp.runtime_models import SessionRuntimeError

if TYPE_CHECKING:
    from jupyter_live_mcp.runtime_models import SessionInfo

_SESSION_NAME = re.compile(r"session-[a-z0-9_]+")


def _private_path(path: Path, *, directory: bool = False, private_mode: bool = True) -> None:
    """Check a managed path without following its final symlink."""
    message = "Managed session state is missing or is not private regular state."
    try:
        info = path.lstat()
    except OSError:
        raise SessionRuntimeError(message) from None
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not kind or (
        os.name == "posix"
        and (info.st_uid != os.getuid() or (private_mode and stat.S_IMODE(info.st_mode) & 0o077))
    ):
        raise SessionRuntimeError(message)


def private_state_root(root: Path) -> Path:
    """Require a private root beneath ancestors not replaceable by another UID."""
    _private_path(root, directory=True)
    resolved = root.resolve(strict=True)
    if os.name == "posix":
        for parent in resolved.parents:
            details = parent.stat()
            trusted_owner = details.st_uid in {0, os.getuid()}
            mutable = bool(stat.S_IMODE(details.st_mode) & 0o022)
            sticky = bool(details.st_mode & stat.S_ISVTX)
            if not trusted_owner or (mutable and not sticky):
                message = "Managed state root has an ancestor writable by another user."
                raise SessionRuntimeError(message)
    return resolved


def managed_state(root: Path, requested: Path, *, require_token: bool = True) -> Path:
    """Restrict to an owned session within the root; receipt-only reads need no token."""
    message = "Select an existing private session directory from list_preserved_sessions."
    try:
        canonical = private_state_root(root)
        state = requested.expanduser().absolute()
        matching = bool(_SESSION_NAME.fullmatch(state.name)) and state.parent.resolve() == canonical
    except (OSError, RuntimeError):
        raise SessionRuntimeError(message) from None
    if not matching:
        raise SessionRuntimeError(message)
    state = canonical / state.name
    _private_path(state, directory=True)
    _private_path(state / "session.json", private_mode=False)
    if require_token:
        _private_path(state / "token")
    return state


def write_session(state: Path, info: SessionInfo) -> None:
    """Atomically replace metadata using a private file in the same directory."""
    name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=state, prefix=".session-", mode="w", encoding="utf-8", delete=False
        ) as stream:
            name = stream.name
            _ = stream.write(info.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        _ = Path(name).replace(state / "session.json")
        name = None
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


class SessionLease:
    """One cooperating live controller per session; OS releases lock on exit.

    SQLite's exclusive transaction is held in a separate lock file. No credentials
    or metadata are stored in it. It does not fence external Jupyter clients.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Hold the exclusive transaction for this controller lifetime."""
        self._connection: sqlite3.Connection = connection

    @classmethod
    def acquire(cls, state: Path) -> SessionLease:
        """Fail immediately if another controller has the lease."""
        lock = state / "controller-lock.sqlite"
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        _private_path(lock)
        try:
            connection = sqlite3.connect(lock, timeout=0, isolation_level=None)
        except sqlite3.Error:
            message = "This session's controller lock is unavailable."
            raise SessionRuntimeError(message) from None
        try:
            _ = connection.execute("BEGIN EXCLUSIVE")
        except sqlite3.Error:
            connection.close()
            message = "This session is already controlled or its controller lock is unavailable."
            raise SessionRuntimeError(message) from None
        return cls(connection)

    def close(self) -> None:
        """Release the lease without affecting the Jupyter process."""
        self._connection.close()
