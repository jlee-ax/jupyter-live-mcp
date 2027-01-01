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
import posixpath
import stat
import struct
import sys
import unicodedata
import weakref
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, cast
from uuid import UUID

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import Literal

PhysicalID = tuple[int, int]
FileStamp = tuple[int, int, int, int, int]
FileSnapshot = tuple[int, int, int, int, bytes]
MAX_SOURCE_TASKS: Final = 32
MAX_ROOM_PROOFS: Final = 32
# Bound path, room and inode history independently of the 32 recent
# returns that can still prove descriptor continuity across a status change.
_MAX_RETIRED_KEYS: Final = 3 * 4096
# Darwin sys/unistd.h. CPython does not expose this name in pathconf_names.
_DARWIN_PC_CASE_SENSITIVE: Final = 11
# Darwin sys/stat.h. The filesystem can attach a document ID to a new file.
_DARWIN_UF_TRACKED: Final = 0x40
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


def same_snapshot(previous: FileSnapshot | None, current: FileSnapshot | None) -> bool:
    """Compare exact content and attributes after proving identity, length and mtime."""
    if previous is None or current is None:
        return False
    if previous == current:
        return True
    # Only the addition of Darwin's document tracking flag is incidental.
    return (
        sys.platform == "darwin"
        and previous[:3] == current[:3]
        and previous[3] | _DARWIN_UF_TRACKED == current[3]
        and previous[4] == current[4]
    )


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


def open_notebook_parent(root: Path, relative: str) -> int:
    """Return the caller-owned directory descriptor after a no-follow walk."""
    _ = canonical_notebook_path(root, relative)
    parts = PurePosixPath(relative).parts
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
    except BaseException:
        os.close(parent)
        raise
    return parent


def open_notebook_identity(root: Path, relative: str) -> int:
    """Hold a no-follow regular notebook descriptor; never read its content."""
    parent = open_notebook_parent(root, relative)
    try:
        expected = root / relative
        fd = os.open(expected.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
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


def _native_name_bytes(name: str) -> bytes:
    if "\x00" in name:
        message = "Invalid notebook name."
        raise ValueError(message)
    # U+FEFF can start a filename. Pass native UTF-16 code units, so it is
    # never mistaken for a byte order mark.
    return name.encode("utf-16-le" if sys.byteorder == "little" else "utf-16-be")


def _check_name_conversion(*, ok: bool) -> None:
    if not ok:
        message = "Unable to compare the notebook name."
        raise ValueError(message)


@cache
def _darwin_normalizer(*, insensitive: bool) -> Callable[[str], str]:
    # Use the system Unicode tables for spellings newer than the runtime.
    # Keep only the functions, never a document name or its contents.
    import ctypes as c  # noqa: PLC0415

    cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ref, index = c.c_void_p, c.c_long
    create = cf.CFStringCreateMutable
    create.argtypes, create.restype = (ref, index), ref
    append = cf.CFStringAppendCharacters
    append.argtypes, append.restype = (ref, c.POINTER(c.c_uint16), index), None
    rule = cf.CFStringCreateWithCString
    rule.argtypes, rule.restype = (ref, c.c_char_p, c.c_uint32), ref
    apply = cf.CFStringTransform
    apply.argtypes, apply.restype = (ref, ref, ref, c.c_bool), c.c_bool
    fold = cf.CFStringFold
    fold.argtypes, fold.restype = (ref, c.c_ulong, ref), None
    length = cf.CFStringGetLength
    length.argtypes, length.restype = (ref,), index
    copy = cf.CFStringGetCString
    copy.argtypes, copy.restype = (ref, c.c_char_p, index, c.c_uint32), c.c_bool
    release = cf.CFRelease
    release.argtypes, release.restype = (ref,), None

    def transform(name: str) -> str:
        utf8 = 0x08000100  # kCFStringEncodingUTF8
        raw = _native_name_bytes(name)
        units = (c.c_uint16 * (len(raw) // 2)).from_buffer_copy(raw)
        item = cast("int | None", create(None, 0))
        if item is None:
            raise MemoryError
        try:
            append(item, units, len(units))
            # Use the system ICU transform. CFStringNormalize can leave
            # newer characters such as Todhri composed on the same Mac.
            nfd = cast("int | None", rule(None, b"Any-NFD", utf8))
            if nfd is None:
                raise MemoryError
            try:
                reverse = c.c_bool()  # False selects the forward transform.
                _check_name_conversion(ok=cast("bool", apply(item, None, nfd, reverse)))
                if insensitive:
                    fold(item, 1, None)  # kCFCompareCaseInsensitive
                    _check_name_conversion(ok=cast("bool", apply(item, None, nfd, reverse)))
            finally:
                release(nfd)
            # Each UTF-16 code unit needs at most three UTF-8 bytes.
            size = 3 * cast("int", length(item)) + 1
            buf = c.create_string_buffer(size)
            _check_name_conversion(ok=cast("bool", copy(item, buf, size, utf8)))
            return bytes(buf).partition(b"\0")[0].decode()
        finally:
            release(item)

    return transform


def _fold_case(root: Path) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        return os.pathconf(root, _DARWIN_PC_CASE_SENSITIVE) != 1
    except (OSError, ValueError):
        # A spelling match is only grounds for refusing an uncertain return.
        return True


def _history_keys(
    path: str, room_id: str, identity: PhysicalID | None
) -> tuple[bytes | PhysicalID, ...]:
    # Keep neither the filename nor the room id beyond the recent returns.
    # A key match alone never authorizes a return.
    labels = (
        hashlib.sha256(b"path:" + path.encode("utf-8", "surrogatepass")).digest(),
        hashlib.sha256(b"room:" + room_id.encode("utf-8", "surrogatepass")).digest(),
    )
    return labels if identity is None else (*labels, identity)


def _task() -> asyncio.Task[object] | None:
    return cast("asyncio.Task[object] | None", asyncio.current_task())


@dataclass(frozen=True, slots=True)
class SourceContent:
    """Persisted fields and the exact Jupyter trust flags for one read."""

    persisted: bytes
    trusted: tuple[bool | None, ...] = ()


@dataclass(frozen=True, slots=True)
class RetirementRead:
    """The final live model and Jupyter's disk view of the same saved bytes."""

    stamp: FileStamp
    snapshot: FileSnapshot
    live: SourceContent
    disk: SourceContent


@dataclass(eq=False, slots=True)
class _RetiredSource:
    room: str
    stamp: FileStamp
    content: SourceContent
    matched_previous_read: bool
    moved: bool
    verified: RetirementRead | None = None
    descriptor: int | None = None

    def close(self) -> None:
        if self.descriptor is not None:
            fd, self.descriptor = self.descriptor, None
            os.close(fd)


@dataclass(frozen=True, slots=True)
class _ClosedRead:
    """A verified idle retirement without an open descriptor or live document."""

    spelling: bytes
    stamp: FileStamp
    snapshot: FileSnapshot
    content: SourceContent
    matched_previous_read: bool


@dataclass(slots=True)
class SourceTicket:
    """One potential full disk notebook read in one actual originating task."""

    path: str
    task: weakref.ReferenceType[asyncio.Task[object]]
    eligible: bool
    opens: int = 0
    descriptor: int | None = None
    # An opened file can veto a later first load even if this task never
    # qualified. Never substitute this observation for an admission stamp.
    observed: PhysicalID | None = None
    stamp: FileStamp | None = None
    completed: bool = False
    room: str | None = None
    after_clean: _RetiredSource | None = None
    closed_read: _ClosedRead | None = None
    disk_content: SourceContent | None = None
    snapshot: FileSnapshot | None = None
    requires_disk_reload: bool = False
    identical_return: bool = False

    def has_original_read(self, now: FileStamp) -> bool:
        """Keep the first load's original baseline for a subsequent byte comparison."""
        return self.stamp == now or (
            self.stamp is not None
            and self.snapshot is not None
            and self.after_clean is None
            and self.closed_read is None
            and self.stamp[:4] == now[:4]
        )

    def needs_snapshot(self) -> bool:
        """Only a change in the status time of a pinned, saved file qualifies."""
        prior = self.after_clean
        return (
            prior is not None
            and prior.descriptor is not None
            and prior.verified is not None
            and self.stamp is not None
            and self.stamp != prior.stamp
            and self.stamp[:4] == prior.stamp[:4]
            and self.disk_content == prior.verified.disk
            and not prior.moved
        )

    def compare_snapshot(self, snapshot: FileSnapshot | None) -> None:
        """Prove that the previous and new reads overlap on the same file."""
        prior = self.after_clean
        if (
            snapshot is None
            or prior is None
            or prior.descriptor is None
            or self.descriptor is None
            or prior.verified is None
            or not same_snapshot(prior.verified.snapshot, snapshot)
            or not self.needs_snapshot()
        ):
            return
        try:
            self.identical_return = (
                _stamp(os.fstat(prior.descriptor))
                == self.stamp
                == _stamp(os.fstat(self.descriptor))
            )
        except (OSError, ValueError):
            self.revoke()

    def revoke(self) -> None:
        """Irrevocably deny provenance and close any retained descriptor."""
        self.eligible = False
        if self.descriptor is not None:
            fd, self.descriptor = self.descriptor, None
            os.close(fd)


@dataclass(frozen=True, slots=True)
class _RoomPaths:
    # A folder shortcut can itself be renamed. Either spelling can appear
    # in a subsequent Jupyter move, even after the shortcut is gone.
    reported: str
    resolved: str


@dataclass(slots=True)
class RoomProof:
    """Actual source provenance for one exact ready in-process room object."""

    path: str
    room: object
    ticket: SourceTicket | None
    origin: weakref.ReferenceType[asyncio.Task[object]]
    descriptor: int | None = None
    observed: PhysicalID | None = None
    identity: PhysicalID | None = None
    ready: bool = False
    revoked: bool = False
    resync: Literal["store", "diverged", "disk", "unchanged"] | None = None
    checked: tuple[FileStamp, SourceContent] | None = None
    baseline: tuple[FileStamp, FileSnapshot] | None = None
    retiring: RetirementRead | None = None
    current: _RoomPaths | None = None
    moved: bool = False

    @property
    def current_path(self) -> str:
        """Return the last physical spelling, never the shortcut for a proof."""
        return self.path if self.current is None else self.current.resolved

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
        loaded_content: Callable[[object], SourceContent | None] | None = None,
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
        # At most one read-only descriptor per verified native return. No
        # binding, revision, notebook bytes or live room is retained.
        self._cleaned: dict[str, _RetiredSource] = {}
        self._retired: dict[bytes | PhysicalID, _ClosedRead | None] = {}
        # A live editor may keep working after we declined the initial load.
        # Track its last pair of names until cleanup. This cannot grant edits.
        self._refused_paths: dict[str, _RoomPaths] = {}
        self._fold_case: bool = _fold_case(root)
        self._history_incomplete: bool = False
        self._loaded_content: Callable[[object], SourceContent | None] | None = loaded_content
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
        self._clear_returns()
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
                # A peer may edit under the new name before anyone binds a
                # second time. A vanished room alone cannot attest that path.
                if proof.path != path and self._lookup(room_id) is proof.room:
                    self._remember_rename(room_id, proof, path)
                proof.revoke()
        return False

    def _revoke_identity(self, identity: PhysicalID, path: str | None) -> None:
        for room_id, proof in self._rooms.items():
            if proof.observed == identity:
                # Preserve the observed name even if this read revokes the
                # room before the file-ID lookup, or the room is already stale.
                self._remember_rename(room_id, proof, path)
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
        self, identity: PhysicalID, *, path: str | None = None, exclude: SourceTicket | None = None
    ) -> bool:
        # Physical revocation must precede eligibility (including nlink),
        # task attribution, and capacity checks. Raw aliases cannot evade it.
        self._revoke_identity(identity, path)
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
        return identity is not None and self._revoke_physical(identity, path=relative)

    def _untracked_notebook(self, identity: PhysicalID) -> None:
        # The initial read exceeded the task limit, or more than one
        # physical source was opened. These observations only veto reuse.
        if self._loaded_content is not None:
            _ = self._consume("", "", identity)
            if len(self._retired) < _MAX_RETIRED_KEYS:
                self._retired[identity] = None

    def raw_opened(
        self, fd: int, *, untracked_notebook: bool = False, path: Path | None = None
    ) -> None:
        """Revoke by the actual opened descriptor even without a source ticket."""
        try:
            details = os.fstat(fd)
            if stat.S_ISREG(details.st_mode):
                identity = (details.st_dev, details.st_ino)
                relative = (
                    path.relative_to(self._root).as_posix()
                    if path is not None and path.is_relative_to(self._root)
                    else None
                )
                _ = self._revoke_physical(identity, path=relative)
                if untracked_notebook:
                    self._untracked_notebook(identity)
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
        self._previous_read(ticket)
        self._pending[task] = ticket
        return ticket

    def _previous_read(self, ticket: SourceTicket) -> None:
        ticket.after_clean = self._cleaned.get(ticket.path)
        if ticket.after_clean is None and self._retired:
            key = _history_keys(self._history_name(ticket.path), "", None)[0]
            ticket.closed_read = self._retired.get(key)

    def opened(self, ticket: SourceTicket, path: Path, fd: int) -> None:
        """Observe the actual source file descriptor, not an independently opened path."""
        ticket.opens += 1
        try:
            details = os.fstat(fd)
            if stat.S_ISREG(details.st_mode):
                actual = (details.st_dev, details.st_ino)
                _ = self._revoke_physical(actual, path=ticket.path, exclude=ticket)
                if ticket.observed is not None and ticket.observed != actual:
                    self._untracked_notebook(ticket.observed)
                ticket.observed = actual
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

    def _history_name(self, path: str) -> str:
        # Match the spelling of an API move to Jupyter's relative path. On
        # Mac, decomposed Unicode and different case may name the same file.
        # Never substitute this key for an exact path when granting a proof.
        name = posixpath.normpath(path.strip("/"))
        if sys.platform != "darwin":
            return name
        if name.isascii():
            return name.lower() if self._fold_case else name
        # Decompose before folding as well. For instance Greek combining
        # marks may change their order if case is folded first.
        name = unicodedata.normalize("NFD", name)
        if any(unicodedata.category(char) == "Cn" for char in name):
            try:
                # Finish through the same fold as the parent directory:
                # CoreFoundation and Python can choose different forms
                # for a letter that both recognize (e.g. Cherokee).
                name = _darwin_normalizer(insensitive=self._fold_case)(name)
            except (AttributeError, ImportError, MemoryError, OSError, ValueError):
                self._history_incomplete = True
        return unicodedata.normalize("NFD", name.casefold()) if self._fold_case else name

    def _clear_returns(self) -> None:
        for saved in self._cleaned.values():
            saved.close()
        self._cleaned.clear()
        self._retired = dict.fromkeys(self._retired)

    def _release_oldest(self) -> None:
        path = next(iter(self._cleaned))
        saved = self._cleaned.pop(path)
        saved.close()
        # Keep only an exact return. A status change requires overlapping
        # descriptors, which are no longer available after eviction.
        if saved.verified is None or saved.moved:
            return
        keys = _history_keys(self._history_name(path), saved.room, saved.stamp[:2])
        if self._history_incomplete or not all(key in self._retired for key in keys):
            return
        read = _ClosedRead(
            hashlib.sha256(path.encode("utf-8", "surrogatepass")).digest(),
            saved.stamp,
            saved.verified.snapshot,
            saved.content,
            saved.matched_previous_read,
        )
        for key in keys:
            self._retired[key] = read

    def _take_closed(
        self, room: str, path: str, identity: PhysicalID | None, ticket: SourceTicket | None
    ) -> _RetiredSource | None:
        keys = _history_keys(self._history_name(path), room, identity)
        read = ticket.closed_read if ticket is not None else None
        matches = read is not None and all(self._retired.get(key) is read for key in keys)
        # A conflicting path, ID or inode consumes the evidence even if
        # this opening fails before the notebook is ready.
        for key in keys:
            if key in self._retired:
                self._retired[key] = None
        if (
            not matches
            or ticket is None
            or read is None
            or self._history_incomplete
            or identity != read.stamp[:2]
            or ticket.stamp != read.stamp
            or ticket.snapshot != read.snapshot
            or ticket.path != path
            or hashlib.sha256(path.encode("utf-8", "surrogatepass")).digest() != read.spelling
        ):
            return None
        ticket.after_clean = _RetiredSource(
            room, read.stamp, read.content, read.matched_previous_read, moved=False
        )
        return ticket.after_clean

    def _consume(
        self,
        room_id: str,
        path: str,
        identity: PhysicalID | None,
        ticket: SourceTicket | None = None,
    ) -> _RetiredSource | None:
        # Only the next opening may use this evidence, even if that opening
        # cannot be proved. Such a room may still have live browser edits.
        prior = self._cleaned.pop(path, None)
        closed = self._take_closed(room_id, path, identity, ticket) if self._retired else None
        if prior is not None:
            prior.close()
        else:
            prior = closed
        key = self._history_name(path)
        for other, saved in tuple(self._cleaned.items()):
            if (
                saved.room == room_id
                or identity == saved.stamp[:2]
                or self._history_name(other) == key
            ):
                self._cleaned.pop(other).close()
                prior = None
        return prior

    def _remember(self, path: str, room_id: str, identity: PhysicalID | None) -> None:
        for key in _history_keys(self._history_name(path), room_id, identity):
            if len(self._retired) < _MAX_RETIRED_KEYS:
                self._retired[key] = None

    def _remember_rename(self, room_id: str, proof: RoomProof, path: object) -> None:
        # A single room may be edited under several names. A later notebook
        # at one of those names must not appear to be an unrelated first
        # load merely because its file ID and inode have both changed.
        if self._loaded_content is not None and isinstance(path, str) and path != proof.path:
            self._remember(path, room_id, proof.observed)
            _ = self._consume(room_id, path, proof.observed)

    def _indexed_parent(self, parent: Path) -> Path:
        # An unindexed folder can move while the loader keeps its old
        # spelling. Preserve that missing suffix for refusals only. Resolve
        # the existing prefix strictly, including any directory shortcut.
        existing = parent
        while existing != self._root:
            try:
                _ = existing.lstat()
            except FileNotFoundError:
                existing = existing.parent
            else:
                break
        return existing.resolve(strict=True) / parent.relative_to(existing)

    def _move_name(self, path: str, *, indexed_only: bool = False) -> str:
        # Stock Jupyter reports a move after the old entry is gone. Resolve
        # its parent only, while an in-project directory alias still exists.
        # Exact path and descriptor checks on a new load remain mandatory.
        name = posixpath.normpath(path.strip("/"))
        parent, _, leaf = name.rpartition("/")
        if not parent:
            return name
        try:
            directory = self._root / parent
            resolved = (
                self._indexed_parent(directory) if indexed_only else directory.resolve(strict=True)
            )
            folder = resolved.relative_to(self._root)
        except (OSError, RuntimeError, ValueError):
            self._history_incomplete = True
            return name
        return (folder / leaf).as_posix()

    def _track_names(
        self, room_id: str, path: str, identity: PhysicalID | None, *, indexed_only: bool = False
    ) -> _RoomPaths:
        # Keep both names in the refusal history. Resolving the parent of
        # the full notebook name also handles a move of the shortcut itself.
        _ = self._consume(room_id, path, identity)
        self._remember(path, room_id, identity)
        current = self._move_name(path, indexed_only=indexed_only)
        if current != path:
            _ = self._consume(room_id, current, identity)
            self._remember(current, room_id, identity)
        return _RoomPaths(posixpath.normpath(path.strip("/")), current)

    def _moved_path(self, prefix: str, path: str, target: str) -> str | None:
        name = self._history_name(path)
        if name == prefix or name.startswith(prefix + "/"):
            # Preserve the suffix even when the shortcut changes
            # the depth of the directory or the spelling folds.
            return "/".join([target, *path.split("/")[prefix.count("/") + 1 :]])
        return None

    def _moved_loader(
        self,
        room_id: str,
        indexed_path: Callable[[object], str | None] | None,
        prefix: str,
        target: str,
    ) -> str | None:
        if indexed_path is None or not self.mapping_available:
            return None
        room = self._lookup(room_id)
        if room is None:
            return None
        try:
            current = indexed_path(room)
        except SourceMappingUnavailableError:
            self.mapping_unavailable()
            return None
        return None if current is None else self._moved_path(prefix, current, target)

    def renamed(
        self,
        old_path: str,
        new_path: str,
        *,
        indexed_path: Callable[[object], str | None] | None = None,
    ) -> None:
        """Remember intermediate notebook names even without a read or a second bind."""
        if self._loaded_content is None or not (self._rooms or self._refused_paths):
            return
        source = posixpath.normpath(old_path.strip("/"))
        target = posixpath.normpath(new_path.strip("/"))
        if "." in (source, target) or source == target:
            return
        reported = self._history_name(source)
        resolved = self._history_name(self._move_name(source))

        def moved(
            previous: _RoomPaths, room_id: str, identity: PhysicalID | None
        ) -> _RoomPaths | None:
            # An unindexed parent can move without changing the loader's
            # path. A later move of their common ancestor can then match
            # both names, with a different suffix for each child.
            named = self._moved_path(reported, previous.reported, target)
            loaded = self._moved_loader(room_id, indexed_path, reported, target)
            physical = self._moved_path(resolved, previous.resolved, target)
            # The loader can follow several moves after the original file
            # left that directory. Only a move of the physical path changes
            # the name used to check the original descriptor.
            tracked = {
                path: self._track_names(room_id, path, identity, indexed_only=path != physical)
                for path in dict.fromkeys((named, loaded, physical))
                if path is not None
            }
            if not tracked:
                return None
            editor = loaded or named
            return _RoomPaths(
                previous.reported if editor is None else tracked[editor].reported,
                previous.resolved if physical is None else tracked[physical].resolved,
            )

        self._update_room_paths(moved)

    def _update_room_paths(
        self, moved: Callable[[_RoomPaths, str, PhysicalID | None], _RoomPaths | None]
    ) -> None:
        # Both kinds of room can still contain unsaved editor changes.
        for room_id, proof in self._rooms.items():
            previous = proof.current or _RoomPaths(proof.path, proof.path)
            current = moved(previous, room_id, proof.observed)
            if current is not None:
                proof.current = current
                proof.moved = True
        for room_id, previous in self._refused_paths.items():
            current = moved(previous, room_id, None)
            if current is not None:
                self._refused_paths[room_id] = current

    def _retain(self, room_id: str, old: RoomProof, path: object, message: object) -> None:
        current = old.current_path
        if (
            not old.ready
            or old.revoked
            or old.descriptor is None
            or message != "Room deleted."
            or self._loaded_content is None
            or (isinstance(path, str) and path != current)
        ):
            return
        try:
            stamp = _stamp(os.fstat(old.descriptor))
            # A move is never evidence of a successful save. Check the
            # current name against the original descriptor and require the
            # final live content to match a new disk read on the next open.
            if current != old.path and (
                path != current or not matching_identity(self._root, current, stamp[:2])
            ):
                return
            previous = self._loaded_content(old.room)
        except (OSError, ValueError, RuntimeError):
            return
        if previous is not None:
            if len(self._cleaned) >= MAX_ROOM_PROOFS:
                self._release_oldest()
            saved = _RetiredSource(
                room_id, stamp, previous, old.checked == (stamp, previous), old.moved
            )
            if (
                not old.moved
                and current == old.path
                and old.retiring is not None
                and old.retiring.stamp == stamp
                and old.retiring.live == previous
                and old.retiring.disk.persisted == previous.persisted
            ):
                saved.verified = old.retiring
                saved.descriptor, old.descriptor = old.descriptor, None
            replaced = self._cleaned.get(current)
            if replaced is not None:
                replaced.close()
            self._cleaned[current] = saved

    def _clean(self, room_id: str, old: RoomProof | None, path: object, message: object) -> None:
        tracked = self._refused_paths.pop(room_id, None) if message == "Room deleted." else None
        if old is None:
            # Loader deletion also follows a normal room deletion. Do not
            # consume the authoritative retirement on that second signal.
            if message == "Room deleted." and self._loaded_content is not None:
                known = path if isinstance(path, str) else ""
                _ = self._consume(room_id, known, None)
                self._remember(known, room_id, None)
                if tracked and tracked.resolved != known:
                    _ = self._consume(room_id, tracked.resolved, None)
                    self._remember(tracked.resolved, room_id, None)
            return
        if self._loaded_content is not None:
            self._remember_rename(room_id, old, path)
            self._remember(old.path, room_id, old.observed)
            _ = self._consume(room_id, old.path, old.observed)
            self._retain(room_id, old, path, message)
        old.revoke()
        _ = self._rooms.pop(room_id, None)

    def _overlapping_room(self, ticket: SourceTicket) -> bool:
        # A revoked room can still hold unsaved browser edits until its
        # cleanup event. A file rename can give the same inode another ID.
        if self._loaded_content is None:
            return False
        conflict = False
        name = self._history_name(ticket.path)
        for other in self._rooms.values():
            if (
                name == self._history_name(other.path)
                or (other.current is not None and name == self._history_name(other.current_path))
                or (ticket.observed is not None and other.observed == ticket.observed)
            ):
                other.revoke()
                conflict = True
        return conflict

    def _prior_room(self, room_id: str, ticket: SourceTicket) -> bool:
        # Once saturated, only a fully verified return can be distinguished
        # from a forgotten room. Unguarded Jupyter use is unaffected.
        if (
            ticket.stamp is None
            or self._history_incomplete
            or len(self._retired) >= _MAX_RETIRED_KEYS
        ):
            return True
        keys = _history_keys(self._history_name(ticket.path), room_id, ticket.stamp[:2])
        # A platform conversion failure can surface during this lookup.
        return self._history_incomplete or not self._retired.keys().isdisjoint(keys)

    def _resync(
        self,
        old: RoomProof,
        room: object | None,
        ticket: SourceTicket | None,
        data: Mapping[str, object],
    ) -> None:
        action, path = data.get("action"), data.get("path")
        # Only the pinned stock sequence within the SAME initialization
        # may proceed to the authoritative disk load. A matching store by
        # itself never creates a proof.
        if (
            old.revoked
            or old.ticket is not ticket
            or ticket is None
            or not ticket.eligible
            or old.room is not room
            or old.path != path
            or self._room_ready(old.room)
        ):
            old.revoke()
        elif (
            old.resync == "store"
            and action == "initialize"
            and data.get("msg") == "The file is out-of-sync with the ystore."
        ):
            old.resync = "diverged"
        elif (
            old.resync == "diverged"
            and action == "load"
            and data.get("msg") == "Content loaded from disk."
        ):
            old.resync = "disk"
        else:
            old.revoke()

    def event(self, data: Mapping[str, object]) -> None:
        """Apply synchronous official collaboration load/ready/reload/clean evidence."""
        room_id, action, path = data.get("room"), data.get("action"), data.get("path")
        if not isinstance(room_id, str) or not room_id.startswith("json:notebook:"):
            return
        old = self._rooms.get(room_id)
        if action == "clean":
            self._clean(room_id, old, path, data.get("msg"))
            return
        if action == "overwrite":
            if old is not None:
                old.revoke()
            return
        if isinstance(action, str) and action in {"load", "initialize"}:
            self._loading_event(room_id, action, path, data)

    def _loading_event(
        self, room_id: str, action: str, path: object, data: Mapping[str, object]
    ) -> None:
        old = self._rooms.get(room_id)
        if (
            old is not None
            and old.resync is not None
            and not old.ready
            and (
                not isinstance(path, str)
                or (
                    old.resync in {"disk", "unchanged"}
                    and (action != "initialize" or data.get("msg") != "Room initialized")
                )
            )
        ):
            old.revoke()
            return
        if not isinstance(path, str):
            _ = self._consume(room_id, "", None)
            return
        task = _task()
        ticket = None if task is None else self._pending.get(task)
        room = self._lookup(room_id)
        if old is not None and old.resync in {"store", "diverged"}:
            self._resync(old, room, ticket, data)
            return
        if action == "load":
            self._loaded(room_id, path, room, ticket, data.get("msg"))
        elif data.get("msg") == "Room initialized":
            self._initialized(room_id, path, room, task, ticket)
        else:
            return
        observed = self._rooms.get(room_id)
        if self._loaded_content is not None and (observed is None or observed.revoked):
            # A refused first load may still leave a live browser room.
            # Keep the identity from the actual read across a later rename.
            current = self._track_names(room_id, path, ticket.observed if ticket else None)
            if observed is None and room_id not in self._refused_paths:
                if len(self._refused_paths) < MAX_ROOM_PROOFS:
                    self._refused_paths[room_id] = current
                else:
                    # A later move may touch any name we cannot track.
                    self._history_incomplete = True

    def _return_path(
        self,
        room_id: str,
        ticket: SourceTicket,
        prior: _RetiredSource | None,
        room: object,
        *,
        from_store: bool,
    ) -> Literal["store", "disk", "unchanged"] | None:
        if (
            prior is None
            or prior is not ticket.after_clean
            or prior.room != room_id
            or (prior.stamp != ticket.stamp and not ticket.identical_return)
            or ticket.disk_content is None
            or prior.content.persisted != ticket.disk_content.persisted
            or self._loaded_content is None
        ):
            return None
        if not from_store:
            return "disk"
        # An unchanged second return can skip the stock disk reapplication.
        # Require the previous complete read through retirement, a new actual
        # read, raw store data before initialization and the final live view.
        if (
            not ticket.requires_disk_reload
            and prior.matched_previous_read
            and prior.content == ticket.disk_content
            and self._loaded_content(room) == ticket.disk_content
        ):
            return "unchanged"
        return "store"

    def _loaded(
        self,
        room_id: str,
        path: str,
        room: object | None,
        ticket: SourceTicket | None,
        message: object,
    ) -> None:
        old = self._rooms.get(room_id)
        prior = self._consume(room_id, path, ticket.observed if ticket else None, ticket)
        if old is not None:
            old.revoke()
        if (
            old is not None
            or ticket is None
            or not ticket.eligible
            or not ticket.completed
            or ticket.path != path
            or ticket.descriptor is None
            or ticket.room is not None
            or room is None
            or self._room_ready(room)
            or self._overlapping_room(ticket)
            or len(self._rooms) >= MAX_ROOM_PROOFS
        ):
            if ticket is not None:
                ticket.revoke()
            return
        proof = RoomProof(path, room, ticket, ticket.task, observed=ticket.observed)
        from_store = message == "Content loaded from the store SQLiteYStore"
        if not from_store and message != "Content loaded from disk.":
            ticket.revoke()
            return
        if from_store or ticket.after_clean is not None or self._prior_room(room_id, ticket):
            proof.resync = self._return_path(room_id, ticket, prior, room, from_store=from_store)
            if proof.resync is None:
                ticket.revoke()
                return
        ticket.room = room_id
        self._rooms[room_id] = proof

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
            _ = self._consume(room_id, path, ticket.observed if ticket else None)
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
            details = os.fstat(ticket.descriptor)
            source = physical_id(details)
            if proof.resync is None and self._prior_room(room_id, ticket):
                proof.revoke()
                return
            if proof.resync is not None and (
                proof.resync not in {"disk", "unchanged"}
                or path in self._cleaned
                or self._loaded_content is None
                or ticket.disk_content is None
                or self._loaded_content(room) != ticket.disk_content
                or ticket.stamp != _stamp(details)
                or ticket.stamp != _stamp(canonical_notebook_path(self._root, path).lstat())
            ):
                proof.revoke()
                return
        except (OSError, ValueError, RuntimeError):
            proof.revoke()
            return
        if (
            ticket.stamp is not None
            and ticket.disk_content is not None
            and self._loaded_content is not None
            and (
                proof.resync is not None
                or (
                    ticket.has_original_read(_stamp(details))
                    and self._loaded_content(room) == ticket.disk_content
                )
            )
        ):
            proof.checked = (ticket.stamp, ticket.disk_content)
            if ticket.snapshot is not None:
                proof.baseline = (ticket.stamp, ticket.snapshot)
            proof.moved = ticket.after_clean is not None and ticket.after_clean.moved
        proof.descriptor, ticket.descriptor = ticket.descriptor, None
        proof.identity = source
        proof.ticket = None
        proof.ready = True
        _ = self._pending.pop(task, None)

    def saving_room(self, file: Path, content: SourceContent) -> RoomProof | None:
        """Associate a stock save with its original, still-active live model."""
        if self._loaded_content is None:
            return None
        for proof in self._rooms.values():
            if proof.ready and not proof.revoked and file == self._root / proof.current_path:
                current = self._loaded_content(proof.room)
                if current is not None and current.persisted == content.persisted:
                    return proof
        return None

    def reopened_move(self, room_id: str, path: str) -> object | None:
        """Expose only a verified return during the originating initialization."""
        item = self._rooms.get(room_id)
        task = _task()
        if (
            task is None
            or item is None
            or item.revoked
            or not item.ready
            or not item.moved
            or item.checked is None
            or item.path != path
            or item.origin() is not task
        ):
            return None
        return item.room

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
        self._remember_rename(room_id, item, path)
        if item.current_path != path:
            item.current = _RoomPaths(path, path)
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
        self._clear_returns()
        self._retired.clear()
        self._refused_paths.clear()
        self._history_incomplete = False
        self._poison.clear()
        self._registered.clear()
