# Copyright (c) 2026 jlee-ax
"""Bounded source-read provenance shared with the managed Jupyter adapter.

This module is stdlib-only so its exact shipped source can run in the selected
interpreter. It never reads notebook content, applies a YDoc update or opens a
kernel connection.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import struct
import sys
import weakref
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, cast
from uuid import UUID

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

PhysicalID = tuple[int, int]
FileStamp = tuple[int, int, int, int, int]
MAX_SOURCE_TASKS: Final = 32
MAX_ROOM_PROOFS: Final = 32
_NATIVE_64BIT: Final = 8
_OWNER_LENGTH: Final = 43


def owner_lock_format() -> str | None:
    """Known native 64-bit POSIX record-lock ABI; unknown platforms fail closed."""
    if struct.calcsize("P") != _NATIVE_64BIT:
        return None
    if sys.platform == "linux":
        return "@hhqqi4x"
    if sys.platform == "darwin":
        return "@qqihh"
    return None


def owner_record(data: bytes) -> tuple[int, str]:
    """Decode the exact private controller process and its unique capability."""
    prefix, sep, secret = data.decode("ascii").partition(":")
    pid = int(prefix)
    if (
        sep != ":"
        or str(pid) != prefix
        or not 0 < pid < 2**31
        or len(secret) != _OWNER_LENGTH
        or not all(char.isascii() and (char.isalnum() or char in "-_") for char in secret)
    ):
        message = "Unverified document owner record."
        raise ValueError(message)
    return pid, secret


def owner_lock_offset(secret: str) -> int:
    """Derive the unique non-content byte range from the owner capability."""
    return 1 + int.from_bytes(hashlib.sha256(secret.encode("ascii")).digest()[:6], "big")


def lock_owner(fd: int, secret: str) -> None:
    """Hold the exact process-owned write lock without modifying notebook data."""
    import fcntl  # noqa: PLC0415

    if owner_lock_format() is None:
        message = "Document owner record lock is unsupported."
        raise ValueError(message)
    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, owner_lock_offset(secret), os.SEEK_SET)


def _record_query(
    fd: int, requested: int, start: int, length: int
) -> tuple[int, int, int, int, int] | None:
    """Normalize the exact native flock structure without acquiring a lock."""
    import fcntl  # noqa: PLC0415

    layout = owner_lock_format()
    if layout is None:
        return None
    query = (
        (requested, os.SEEK_SET, start, length, 0)
        if sys.platform == "linux"
        else (start, length, 0, requested, os.SEEK_SET)
    )
    answer = fcntl.fcntl(fd, fcntl.F_GETLK, struct.pack(layout, *query))
    observed = cast("tuple[int, int, int, int, int]", struct.unpack(layout, answer))
    if sys.platform != "linux":
        return observed[3], observed[4], observed[0], observed[1], observed[2]
    return observed


def owner_lock_held(fd: int, data: bytes) -> bool:
    """Require the exact controller PID and range, not any unrelated holder."""
    import fcntl  # noqa: PLC0415

    pid, secret = owner_record(data)
    offset = owner_lock_offset(secret)
    return _record_query(fd, fcntl.F_RDLCK, offset, 1) == (
        fcntl.F_WRLCK,
        os.SEEK_SET,
        offset,
        1,
        pid,
    )


def owner_lock_conflicts(fd: int) -> bool:
    """Reject any conflicting record lock before adopting a stale owner inode."""
    import fcntl  # noqa: PLC0415

    result = _record_query(fd, fcntl.F_WRLCK, 0, 0)
    return result is None or result[0] != fcntl.F_UNLCK


_SQLITE_PENDING_BYTE: Final = 0x40000000
_SQLITE_EXCLUSIVE_LENGTH: Final = 512


def lease_lock_held(fd: int, pid: int) -> bool:
    """Require the actual selected SQLite EXCLUSIVE lock from another process.

    The pinned local POSIX VFS holds pending, reserved, and all 510 shared
    bytes as this exact write range. Unknown ABI/VFS or other lock shapes are
    unsupported for document continuity; never acquire or read the database.
    """
    import fcntl  # noqa: PLC0415

    if pid == os.getpid():
        return False
    return _record_query(fd, fcntl.F_RDLCK, _SQLITE_PENDING_BYTE + 2, 510) == (
        fcntl.F_WRLCK,
        os.SEEK_SET,
        _SQLITE_PENDING_BYTE,
        _SQLITE_EXCLUSIVE_LENGTH,
        pid,
    )


def physical_id(info: os.stat_result) -> PhysicalID:
    """Accept only a regular local file without hard-link alias ambiguity."""
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_ino <= 0:
        message = "Unverified notebook physical identity."
        raise ValueError(message)
    return info.st_dev, info.st_ino


def _stamp(info: os.stat_result) -> FileStamp:
    dev, ino = physical_id(info)
    return dev, ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def canonical_notebook_path(root: Path, relative: str) -> Path:
    """Require exact canonical local notebook path, including every ancestor."""
    path = PurePosixPath(relative)
    if (
        os.name != "posix"
        or path.is_absolute()
        or path.suffix != ".ipynb"
        or str(path) != relative
        or "\\" in relative
        or "\x00" in relative
        or ".." in path.parts
        or root.resolve(strict=True) != root
    ):
        message = "Unverified notebook path."
        raise ValueError(message)
    result = root.joinpath(*path.parts)
    if result.resolve(strict=True) != result:
        message = "Unverified notebook path."
        raise ValueError(message)
    return result


def open_notebook_identity(root: Path, relative: str) -> int:
    """Hold a no-follow regular notebook descriptor; never read its content."""
    expected = canonical_notebook_path(root, relative)
    parts = PurePosixPath(relative).parts
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            matched = physical_id(os.fstat(fd)) == physical_id(expected.lstat())
        except BaseException:
            os.close(fd)
            raise
        if not matched:
            os.close(fd)
            message = "Notebook physical identity changed."
            raise ValueError(message)
        return fd
    finally:
        os.close(parent)


def matching_identity(root: Path, path: str, identity: PhysicalID) -> bool:
    """Compare current canonical physical object to an existing held identity."""
    try:
        return physical_id(canonical_notebook_path(root, path).lstat()) == identity
    except (OSError, ValueError, RuntimeError):
        return False


def valid_file_id(value: str) -> bool:
    """Check the pinned file-id manager UUID representation."""
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _task() -> asyncio.Task[object] | None:
    return cast("asyncio.Task[object] | None", asyncio.current_task())


@dataclass(slots=True)
class SourceTicket:
    """One potential full disk notebook read in one actual originating task."""

    path: str
    task: weakref.ReferenceType[asyncio.Task[object]]
    eligible: bool
    opens: int = 0
    descriptor: int | None = None
    stamp: FileStamp | None = None
    completed: bool = False
    room: str | None = None

    def revoke(self) -> None:
        """Irrevocably deny provenance and close any retained descriptor."""
        self.eligible = False
        if self.descriptor is not None:
            fd, self.descriptor = self.descriptor, None
            os.close(fd)


@dataclass(slots=True)
class RoomProof:
    """Actual source provenance for one exact ready in-process room object."""

    path: str
    room: object
    ticket: SourceTicket | None
    origin: weakref.ReferenceType[asyncio.Task[object]]
    descriptor: int | None = None
    identity: PhysicalID | None = None
    ready: bool = False
    revoked: bool = False

    def revoke(self) -> None:
        """Poison past readiness without permitting evidence substitution."""
        self.revoked = True
        if self.ticket is not None:
            self.ticket.revoke()
            self.ticket = None
        if self.descriptor is not None:
            fd, self.descriptor = self.descriptor, None
            os.close(fd)


class SourceMappingUnavailableError(RuntimeError):
    """The exact live source mapping cannot be verified."""


class SourceAuthority:
    """Track only bounded actual read/room provenance in one event loop.

    The caller provides exact room lookup/readiness and live path identity.
    Every full source read revokes a previously affected binding before the
    caller enters stock ContentsManager.get. No post-application event is
    required for that revocation.
    """

    def __init__(
        self,
        root: Path,
        lookup: Callable[[str], object | None],
        ready: Callable[[object], bool],
        affected: Callable[[str, Mapping[str, RoomProof]], set[str]],
    ) -> None:
        """Create bounded provenance collections for one managed server."""
        self._root: Path = root
        self._lookup: Callable[[str], object | None] = lookup
        self._room_ready: Callable[[object], bool] = ready
        self._affected: Callable[[str, Mapping[str, RoomProof]], set[str]] = affected
        self._pending: weakref.WeakKeyDictionary[asyncio.Task[object], SourceTicket] = (
            weakref.WeakKeyDictionary()
        )
        self._poison: weakref.WeakSet[asyncio.Task[object]] = weakref.WeakSet()
        self._registered: weakref.WeakSet[asyncio.Task[object]] = weakref.WeakSet()
        self._rooms: dict[str, RoomProof] = {}
        self._mapping_failed: bool = False

    @property
    def mapping_available(self) -> bool:
        """Return whether the managed server epoch has observed no shared mapping fault."""
        return not self._mapping_failed

    def mapping_unavailable(self) -> None:
        """Fence this optional provenance epoch without retrying the stock database.

        A transient SQLite fault can otherwise admit fresh provisional tickets
        that repeatedly block overlapping unrelated stock reads. Only a new
        validated managed server creates a new authority; no saved proof or
        subsequent apparent mapping recovery resets this fence.
        """
        if self._mapping_failed:
            return
        self._mapping_failed = True
        for proof in self._rooms.values():
            proof.revoke()
        for task, ticket in self._pending.items():
            self._poison_task(task)
            ticket.revoke()

    def _revoke_path(self, path: str) -> bool:
        # Original path and actual physical revocation are independent of the
        # optional file-ID database. No mapping call is needed for dead proofs.
        for proof in self._rooms.values():
            if proof.path == path:
                proof.revoke()
        if self._mapping_failed:
            return True
        active = {room_id: proof for room_id, proof in self._rooms.items() if not proof.revoked}
        if not active and not any(ticket.eligible for ticket in self._pending.values()):
            return False
        try:
            affected = self._affected(path, active)
        except SourceMappingUnavailableError:
            # A failed/unsupported shared mapping cannot identify which room
            # or in-flight source this full read might affect. Revoke before
            # delegating to stock, without another database query.
            self.mapping_unavailable()
            return True
        for room_id in affected:
            proof = active.get(room_id)
            if proof is not None:
                proof.revoke()
        return False

    def _revoke_identity(self, identity: PhysicalID) -> None:
        for proof in self._rooms.values():
            if proof.identity == identity or (
                proof.ticket is not None
                and proof.ticket.stamp is not None
                and proof.ticket.stamp[:2] == identity
            ):
                proof.revoke()

    def _raw_identity(self, relative: str) -> PhysicalID | None:
        path = PurePosixPath(relative)
        if path.is_absolute() or ".." in path.parts or "\x00" in relative:
            return None
        try:
            resolved = self._root.joinpath(*path.parts).resolve(strict=True)
            if resolved.is_relative_to(self._root):
                details = resolved.stat()
                if stat.S_ISREG(details.st_mode):
                    return details.st_dev, details.st_ino
        except (OSError, RuntimeError, ValueError):
            return None
        return None

    def _revoke_physical(
        self, identity: PhysicalID, *, exclude: SourceTicket | None = None
    ) -> bool:
        # Physical revocation must precede eligibility (including nlink),
        # task attribution, and capacity checks. Raw aliases cannot evade it.
        self._revoke_identity(identity)
        competing = False
        for task, ticket in self._pending.items():
            if ticket is not exclude and (
                (ticket.stamp is not None and ticket.stamp[:2] == identity)
                or self._raw_identity(ticket.path) == identity
            ):
                competing = True
                self._poison_task(task)
                ticket.revoke()
        if competing and exclude is not None:
            owner = exclude.task()
            if owner is not None:
                self._poison_task(owner)
            exclude.revoke()
        return competing

    def raw_read(self, relative: str) -> bool:
        """Revoke aliased source objects before any stock full content read."""
        identity = self._raw_identity(relative)
        return identity is not None and self._revoke_physical(identity)

    def raw_opened(self, fd: int) -> None:
        """Revoke by the actual opened descriptor even without a source ticket."""
        try:
            details = os.fstat(fd)
            if stat.S_ISREG(details.st_mode):
                _ = self._revoke_physical((details.st_dev, details.st_ino))
        except OSError:
            return

    def _discard(self, task: asyncio.Task[object]) -> None:
        ticket = self._pending.pop(task, None)
        if ticket is not None:
            if ticket.room is not None:
                proof = self._rooms.get(ticket.room)
                if proof is not None and proof.ticket is ticket:
                    proof.revoke()
            ticket.revoke()
        self._registered.discard(task)
        self._poison.discard(task)

    def _poison_task(self, task: asyncio.Task[object]) -> None:
        if task in self._registered:
            self._poison.add(task)
            for proof in self._rooms.values():
                if proof.origin() is task:
                    proof.revoke()

    def _prior_read(self, task: asyncio.Task[object], inherited: SourceTicket | None) -> bool:
        old = self._pending.pop(task, None)
        if old is not None:
            old.revoke()
        self._poison_task(task)
        if inherited is not None:
            inherited.revoke()
            owner = inherited.task()
            if owner is not None:
                self._poison_task(owner)
        return old is not None or inherited is not None

    def begin(self, path: str, inherited: SourceTicket | None) -> SourceTicket | None:
        """Revoke before stock read; ambiguous/nested/competing tasks never qualify."""
        physical_competitor = self.raw_read(path)
        mapping_uncertain = self._revoke_path(path)
        if mapping_uncertain and inherited is not None:
            inherited.revoke()
            inherited_task = inherited.task()
            if inherited_task is not None:
                self._poison_task(inherited_task)
        task = _task()
        if task is None:
            return None
        already_registered = task in self._registered
        prior = self._prior_read(task, inherited)
        if mapping_uncertain:
            return None
        ambiguous = already_registered or prior or physical_competitor
        for competitor, previous in self._pending.items():
            if previous.path == path:
                ambiguous = True
                self._poison.add(competitor)
                previous.revoke()
        if not already_registered and len(self._registered) >= MAX_SOURCE_TASKS:
            return None
        if not already_registered:
            self._registered.add(task)
            task.add_done_callback(self._discard)
        if ambiguous:
            self._poison.add(task)
        ticket = SourceTicket(path, weakref.ref(task), task not in self._poison)
        self._pending[task] = ticket
        return ticket

    def opened(self, ticket: SourceTicket, path: Path, fd: int) -> None:
        """Observe the actual source file descriptor, not an independently opened path."""
        ticket.opens += 1
        try:
            details = os.fstat(fd)
            if stat.S_ISREG(details.st_mode):
                _ = self._revoke_physical((details.st_dev, details.st_ino), exclude=ticket)
            identity = physical_id(details)
        except (OSError, ValueError):
            ticket.revoke()
            return
        if ticket.opens != 1 or not ticket.eligible or ticket.task() is not _task():
            ticket.revoke()
            return
        try:
            canonical = canonical_notebook_path(self._root, ticket.path)
            if path != canonical or physical_id(canonical.lstat()) != identity:
                ticket.revoke()
                return
            ticket.stamp = _stamp(os.fstat(fd))
            ticket.descriptor = os.dup(fd)
        except (OSError, ValueError, RuntimeError):
            ticket.revoke()

    @staticmethod
    def closed(ticket: SourceTicket, fd: int) -> None:
        """Check stock descriptor remained stable through its actual content read."""
        try:
            if ticket.stamp != _stamp(os.fstat(fd)):
                ticket.revoke()
        except (OSError, ValueError):
            ticket.revoke()

    @staticmethod
    def completed(ticket: SourceTicket, *, notebook: bool) -> None:
        """Admit only a successfully returned unique full notebook source."""
        ticket.completed = True
        if (
            not notebook
            or ticket.opens != 1
            or ticket.descriptor is None
            or ticket.task() is not _task()
        ):
            ticket.revoke()

    def event(self, data: Mapping[str, object]) -> None:
        """Apply synchronous official collaboration load/ready/reload/clean evidence."""
        room_id, action, path = data.get("room"), data.get("action"), data.get("path")
        if not isinstance(room_id, str) or not room_id.startswith("json:notebook:"):
            return
        old = self._rooms.get(room_id)
        if action == "clean":
            if old is not None:
                old.revoke()
                _ = self._rooms.pop(room_id, None)
            return
        if action == "overwrite":
            if old is not None:
                old.revoke()
            return
        if (
            not isinstance(action, str)
            or action not in {"load", "initialize"}
            or not isinstance(path, str)
        ):
            return
        task = _task()
        ticket = None if task is None else self._pending.get(task)
        room = self._lookup(room_id)
        if action == "load":
            self._loaded(room_id, path, room, ticket, data.get("msg"))
        elif data.get("msg") == "Room initialized":
            self._initialized(room_id, path, room, task, ticket)

    def _loaded(
        self,
        room_id: str,
        path: str,
        room: object | None,
        ticket: SourceTicket | None,
        message: object,
    ) -> None:
        old = self._rooms.get(room_id)
        if old is not None:
            old.revoke()
        if (
            old is not None
            or message != "Content loaded from disk."
            or ticket is None
            or not ticket.eligible
            or not ticket.completed
            or ticket.path != path
            or ticket.descriptor is None
            or ticket.room is not None
            or room is None
            or self._room_ready(room)
            or len(self._rooms) >= MAX_ROOM_PROOFS
        ):
            if ticket is not None:
                ticket.revoke()
            return
        ticket.room = room_id
        self._rooms[room_id] = RoomProof(path, room, ticket, ticket.task)

    def _initialized(
        self,
        room_id: str,
        path: str,
        room: object | None,
        task: asyncio.Task[object] | None,
        ticket: SourceTicket | None,
    ) -> None:
        proof = self._rooms.get(room_id)
        if proof is None:
            return
        if proof.ready:
            proof.revoke()
            return
        if (
            proof.revoked
            or ticket is None
            or proof.ticket is not ticket
            or not ticket.eligible
            or ticket.descriptor is None
            or ticket.task() is not task
            or task is None
            or room is None
            or proof.room is not room
            or path != proof.path
            or not self._room_ready(room)
        ):
            proof.revoke()
            return
        try:
            source = physical_id(os.fstat(ticket.descriptor))
        except (OSError, ValueError):
            proof.revoke()
            return
        proof.descriptor, ticket.descriptor = ticket.descriptor, None
        proof.identity = source
        proof.ticket = None
        proof.ready = True
        _ = self._pending.pop(task, None)

    def proof(
        self, room_id: str, room: object, path: str, expected: PhysicalID
    ) -> RoomProof | None:
        """Require exact original live room and actual physical source descriptor."""
        item = self._rooms.get(room_id)
        if (
            item is None
            or item.revoked
            or not item.ready
            or item.room is not room
            or item.descriptor is None
            or item.identity != expected
            or self._lookup(room_id) is not room
        ):
            return None
        try:
            if physical_id(os.fstat(item.descriptor)) != expected:
                item.revoke()
                return None
        except (OSError, ValueError):
            item.revoke()
            return None
        if not matching_identity(self._root, path, expected):
            item.revoke()
            return None
        return item

    def invalidate(self, room_id: str) -> None:
        """Revoke observed physical identity loss; later path restoration is not evidence."""
        proof = self._rooms.get(room_id)
        if proof is not None:
            proof.revoke()

    def close(self) -> None:
        """Close bounded physical provenance on managed server shutdown."""
        for ticket in self._pending.values():
            ticket.revoke()
        self._pending.clear()
        for proof in self._rooms.values():
            proof.revoke()
        self._rooms.clear()
        self._poison.clear()
        self._registered.clear()
