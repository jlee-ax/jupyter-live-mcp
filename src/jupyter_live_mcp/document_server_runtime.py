# Copyright (c) 2026 jlee-ax
"""Private existing-room adapter in the pinned managed Jupyter interpreter.

The controller loads these exact shipped bytes, not a package installed into
the selected environment. Only the inspected optional runtime boundary below
depends on Jupyter/RTC. No recovery call loads from ContentsManager or opens
a document/kernel WebSocket.
"""

from __future__ import annotations

# Exact pinned DocumentRoom private fields are the audited existing-room route;
# only explicit revision-checked edits may mutate an existing room.
# ruff: noqa: SLF001
# pyright: reportPrivateUsage=false
import asyncio
import atexit
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol, cast

from typing_extensions import override

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping
    from typing import BinaryIO

    from pydantic import JsonValue

    from jupyter_live_mcp._document_runtime_types import (
        APIHandler,
        ArbitraryFileIdManager,
        Array,
        AsyncLargeFileManager,
        AsyncMappingKernelManager,
        Doc,
        DocumentRoom,
        ExtensionManager,
        HTTPError,
        LogLevel,
        Map,
        Text,
        YDocExtension,
        _CellEvent,
        authenticated,
        authorized,
        exception_logger,
        from_dict,
        rejoin_lines,
        url_path_join,
        writes,
    )
    from jupyter_live_mcp.document_provenance import (
        FileSnapshot,
        FileStamp,
        PhysicalID,
        RetirementRead,
        RoomProof,
        SourceAuthority,
        SourceContent,
        SourceMappingUnavailableError,
        SourceTicket,
        lease_lock_held,
        matching_identity,
        open_notebook_identity,
        open_notebook_parent,
        owner_lock_held,
        owner_record,
        physical_id,
        same_snapshot,
        valid_file_id,
    )

else:
    from jupyter_live_document_provenance_v1 import (
        RetirementRead,
        SourceAuthority,
        SourceContent,
        SourceMappingUnavailableError,
        lease_lock_held,
        matching_identity,
        open_notebook_identity,
        open_notebook_parent,
        owner_lock_held,
        owner_record,
        physical_id,
        same_snapshot,
        valid_file_id,
    )
    from jupyter_server.auth import authorized
    from jupyter_server.base.handlers import APIHandler
    from jupyter_server.services.contents.largefilemanager import AsyncLargeFileManager
    from jupyter_server.services.kernels.kernelmanager import AsyncMappingKernelManager
    from jupyter_server.utils import url_path_join
    from jupyter_server_fileid.manager import ArbitraryFileIdManager
    from jupyter_server_ydoc.app import YDocExtension
    from jupyter_server_ydoc.rooms import DocumentRoom
    from jupyter_server_ydoc.utils import LogLevel
    from jupyter_server_ydoc.websocketserver import exception_logger
    from nbformat import from_dict, writes
    from nbformat.v4.rwbase import rejoin_lines
    from pycrdt import Array, Doc, Map, Text
    from tornado.web import HTTPError, authenticated

_CURRENT: ContextVar[SourceTicket | None] = ContextVar("live_doc_source", default=None)
_RAW_READ: ContextVar[Literal["file", "notebook"] | None] = ContextVar(
    "live_doc_raw_read", default=None
)
_state_directory: Path | None = None
_native_documents = False
_AWARENESS = "https://schema.jupyter.org/jupyter_collaboration/awareness/v1"
_PROFILE = "local-document-v1"
_ROUTE = "/_jupyter-live/document-v1"
_OWNER_HEADER = "X-Jupyter-Live-Document-Owner"
_EVENT_SCHEMA = "https://schema.jupyter.org/jupyter_collaboration/session/v1"
_MAX_BINDINGS = 32
_MAX_CELLS = 1024
_MAX_NODES = 32768
_MAX_CHARS = 900_000
_MAX_RESPONSE = 4 * 1024 * 1024
_MAX_OWNER = 128
_HOST_LENGTH = 24
_MAX_REQUEST = 16 * 1024
_MAX_MAPPED_PATH = 4096
_REGISTRY_VERSION = 2


class _UnavailableError(RuntimeError):
    """Fixed safe boundary for uncertain document evidence."""


class _HistoryError(RuntimeError):
    """The recorded room could not be reconstructed from its store."""


def configure(state: str, *, native: bool = False) -> None:
    """Set only the trusted private state directory selected by the launcher."""
    global _state_directory, _native_documents  # noqa: PLW0603
    path = Path(state)
    details = path.lstat()
    if (
        _state_directory is not None
        or not path.is_absolute()
        or path.resolve(strict=True) != path
        or not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.getuid()
        or stat.S_IMODE(details.st_mode) & 0o077
    ):
        raise _UnavailableError
    _state_directory = path
    _native_documents = native


def _file_path(manager: ArbitraryFileIdManager, file_id: str) -> str | None:
    try:
        value = cast("object", manager.get_path(file_id))
    except (RuntimeError, OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        raise SourceMappingUnavailableError from None
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > _MAX_MAPPED_PATH or "\x00" in value:
        raise SourceMappingUnavailableError
    return value


def _indexed_room_path(room: object) -> str | None:
    if type(room) is not DocumentRoom:
        return None
    loader = room._file
    manager = loader._file_id_manager
    if type(manager) is not ArbitraryFileIdManager:
        raise SourceMappingUnavailableError
    return _file_path(manager, loader.file_id)


_MAX_DISK = 8 * 1024 * 1024


def _disk_state(info: os.stat_result) -> tuple[int, int, int, int, int]:
    if info.st_size > _MAX_DISK:
        raise _UnavailableError
    return (*physical_id(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _snapshot(info: os.stat_result, raw: bytes) -> FileSnapshot:
    return (
        info.st_mode,
        info.st_uid,
        info.st_gid,
        getattr(info, "st_flags", 0),
        hashlib.sha256(raw).digest(),
    )


def _opened_snapshot(fd: int, stamp: FileStamp) -> FileSnapshot | None:
    # Read without moving the stock loader's file position. A later path
    # lookup cannot establish the original bytes after this read has ended.
    try:
        info = os.fstat(fd)
        if _disk_state(info) != stamp:
            return None
        raw = os.pread(fd, stamp[2] + 1, 0)
        if len(raw) != stamp[2] or _disk_state(os.fstat(fd)) != stamp:
            return None
        return _snapshot(info, raw)
    except (OSError, ValueError, RuntimeError):
        return None


def _file_snapshot(root: Path, path: str, stamp: FileStamp) -> FileSnapshot | None:
    # Optional evidence for a change in status time. Keep the byte digest,
    # never the notebook payload.
    try:
        fd = open_notebook_identity(root, path)
        try:
            snapshot = _opened_snapshot(fd, stamp)
            if _disk_state((root / path).lstat()) != stamp:
                return None
            return snapshot
        finally:
            os.close(fd)
    except (OSError, ValueError, RuntimeError):
        return None


def _saved_notebook(raw: bytes) -> object | None:
    # Parse a private copy, preserving cell IDs (including duplicates). Do not
    # ask ContentsManager for another editable model or run notebook repairs.
    data = cast("object", json.loads(raw.decode("utf-8"), object_pairs_hook=_object))
    if not isinstance(data, dict):
        return None
    book = from_dict(cast("dict[str, object]", data))
    rejoin_lines(book)
    return book


def _saved_content(raw: bytes) -> SourceContent | None:
    return _source_content(_saved_notebook(raw), allow_empty=True)


def _same_read(
    proof: RoomProof, stamp: FileStamp, snapshot: FileSnapshot | None, content: SourceContent
) -> bool:
    # The load-time defaults are valid through a status-time change only
    # while the same model, file and exact saved bytes are still proved.
    checked = proof.checked
    if checked is None or checked[1] != content:
        return False
    if checked[0] == stamp:
        return True
    baseline = proof.baseline
    return (
        baseline is not None
        and checked[0] == baseline[0]
        and stamp[:4] == checked[0][:4]
        and same_snapshot(baseline[1], snapshot)
    )


class _ShortWriteError(OSError):
    def __init__(self, count: int) -> None:
        super().__init__("Incomplete notebook write.")
        self.count: int = count


def _write_bytes(fd: int, data: bytes) -> None:
    # Do not truncate the existing notebook before a complete write.
    count = os.pwrite(fd, data, 0)
    if count != len(data):
        raise _ShortWriteError(count)
    os.ftruncate(fd, len(data))
    os.fsync(fd)


@dataclass
class _Save:
    root: Path
    path: str
    state: FileStamp
    expected: SourceContent | None = None
    confirmed_state: FileStamp | None = None
    cell: _Revision | None = None
    unchanged_read: bool = False
    original: FileSnapshot | None = None
    confirmed_snapshot: FileSnapshot | None = None
    proof: RoomProof | None = None
    published: tuple[FileStamp, FileSnapshot] | None = None
    read_only: bool = False

    @classmethod
    def prepare(cls, root: Path, path: str) -> _Save:
        # Take the initial stamp and bytes on the same open file. The caller
        # checks the bound room and the file again before applying the edit.
        fd = open_notebook_identity(root, path)
        try:
            info = os.fstat(fd)
            state = _disk_state(info)
            raw = os.pread(fd, state[2] + 1, 0)
            after = _disk_state(os.fstat(fd))
            if len(raw) != state[2] or after[:4] != state[:4]:
                raise _UnavailableError
            original = _snapshot(info, raw)
            if after != state:
                # A status-only change during the read needs a second, stable
                # observation of the exact same bytes and file attributes.
                stable = _file_snapshot(root, path, after)
                if stable is None or not same_snapshot(original, stable):
                    raise _UnavailableError
                original = stable
            return cls(root, path, after, original=original)
        finally:
            os.close(fd)

    def check_prepared(self, initial: FileStamp, proof: RoomProof) -> None:
        # The file may have changed before the worker opened it. Only the
        # room's previously verified bytes can qualify a status-time change.
        if initial != self.state and (
            initial[:4] != self.state[:4]
            or proof.baseline is None
            or not same_snapshot(proof.baseline[1], self.original)
        ):
            raise _UnavailableError
        if not self._same_file(self.state, self.original):
            raise _UnavailableError
        self.check_baseline(proof)

    def check_baseline(self, proof: RoomProof) -> None:
        # A peer can change this same inode before the call, or while
        # waiting on the loader. The post-lock read is not proof of origin.
        baseline = proof.baseline
        current = self.original
        if baseline is None or current is None or self.state[:4] != baseline[0][:4]:
            raise _ConflictError
        previous = baseline[1]
        before, now = previous[0], current[0]
        # A notebook can be opened read-only, or become read-only while
        # the kernel runs. Only an explicit owner-write change can resume it.
        reduced = (
            bool(before & 0o222)
            and not now & 0o222
            and not now & ~before
            and now & ~0o666 == before & ~0o666
        )
        resumed = not before & 0o222 and now == before | stat.S_IWUSR
        if (now != before and not reduced and not resumed) or not same_snapshot(
            previous, (before, *current[1:])
        ):
            raise _ConflictError
        self.read_only = not bool(now & 0o222)
        self.proof = proof

    def check_action(self, action: str) -> None:
        # Only an already executed cell has a result to preserve in memory.
        # A new edit would otherwise leak into the next successful save.
        if self.read_only and action not in {"publish", "publish_read_v1"}:
            raise _ConflictError

    def _same_file(
        self, stamp: FileStamp, snapshot: FileSnapshot | None, fd: int | None = None
    ) -> bool:
        current = _disk_state((self.root / self.path).lstat())
        if fd is not None:
            opened = _disk_state(os.fstat(fd))
            if opened[:4] != current[:4]:
                return False
            current = opened
        if current == stamp:
            return True
        # A status-time update can arrive even while preparing the backup.
        # Re-read only the same pinned file. A same-length external edit
        # with its original mtime restored must still fail this comparison.
        return (
            current[:4] == stamp[:4]
            and snapshot is not None
            and same_snapshot(snapshot, _file_snapshot(self.root, self.path, current))
        )

    def watch_cell(self, room: DocumentRoom, handle: str, index: int | None) -> None:
        if index is None:
            return  # Structural edits still require the entire document to match.
        # A later peer edit elsewhere does not undo a completed save of
        # this cell. Observe before yielding, including edits followed by undo.
        self.cell = _Revision.capture(handle, room._document.ycells, index)

    def matches(self, room: DocumentRoom) -> bool:
        if (
            self.expected is None
            or self.confirmed_state is None
            or not self._same_file(self.confirmed_state, self.confirmed_snapshot)
        ):
            return False
        current = _reloaded_content(room, allow_empty=True)
        if self.cell is None:
            return current == self.expected
        return current is not None and self.cell.unchanged(room._document.ycells)

    def check_write(self, os_path: str, notebook: object) -> None:
        # The room may have changed while the stock serializer was preparing
        # its model. Do not authorize another path, version or set of outputs.
        content = _source_content(notebook, allow_empty=True)
        target = self.root / self.path
        if (
            self.read_only
            or Path(os_path) != target
            or self.expected is None
            or content is None
            or content.persisted != self.expected.persisted
            or (self.cell is not None and not self.cell.unchanged(self.cell.cells))
            or not matching_identity(self.root, self.path, (self.state[0], self.state[1]))
            or not self._same_file(self.state, self.original)
        ):
            raise _UnavailableError

    def _restore_original(self, fd: int, original: bytes, attempted: bytes) -> None:
        # Never roll back over a different writer on the same inode.
        stamp = _disk_state(os.fstat(fd))
        current = os.pread(fd, stamp[2] + 1, 0)
        if (
            current not in (original, attempted, attempted + original[len(attempted) :])
            or _disk_state((self.root / self.path).lstat()) != stamp
            or _disk_state(os.fstat(fd)) != stamp
        ):
            raise _UnavailableError
        # RTC treats a newer mtime as an external edit and reloads the file
        # over the live notebook. Restore the original modification time only
        # after checking the full rollback on the same, still-current file.
        _write_bytes(fd, original)
        restored = os.fstat(fd)
        stamp = _disk_state(restored)
        if (
            stamp[:3] != self.state[:3]
            or os.pread(fd, len(original) + 1, 0) != original
            or _disk_state((self.root / self.path).lstat()) != stamp
            or _disk_state(os.fstat(fd)) != stamp
        ):
            raise _UnavailableError
        os.utime(fd, ns=(restored.st_atime_ns, self.state[3]))
        os.fsync(fd)

    def _replace_contents(self, directory: int, fd: int, data: bytes) -> None:
        name = Path(self.path).name
        original = os.pread(fd, self.state[2] + 1, 0)
        if (
            len(original) != self.state[2]
            or not self._same_file(self.state, self.original, fd)
            or (self.original is not None and hashlib.sha256(original).digest() != self.original[4])
        ):
            raise _UnavailableError
        # Use Jupyter's recovery name without overwriting an existing backup.
        backup = ".~" + name
        copy = os.open(
            backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory
        )
        keep = False
        try:
            _write_bytes(copy, original)
            if not matching_identity(
                self.root, self.path, (self.state[0], self.state[1])
            ) or not self._same_file(self.state, self.original, fd):
                raise _UnavailableError
            try:
                _write_bytes(fd, data)
            except OSError as error:
                # Restore only this descriptor. Never replace a newer path.
                keep = True
                written = data
                if isinstance(error, _ShortWriteError):
                    written = data[: error.count] + original[error.count :]
                self._restore_original(fd, original, written)
                keep = False
                raise
        finally:
            try:
                if not keep and os.path.samestat(
                    os.fstat(copy), os.stat(backup, dir_fd=directory, follow_symlinks=False)
                ):
                    os.unlink(backup, dir_fd=directory)
            finally:
                os.close(copy)

    def publish(self, notebook: object, validation: dict[str, object] | None) -> None:
        # Match nbformat.write, including its final newline, before touching
        # the target. Opening with O_TRUNC would invalidate the identity test.
        text = writes(notebook, capture_validation_error=validation)
        data = (text if text.endswith("\n") else text + "\n").encode()
        if len(data) > _MAX_DISK or self.expected is None:
            raise _UnavailableError
        content = _saved_content(data)
        if content is None or content.persisted != self.expected.persisted:
            raise _UnavailableError
        parent = open_notebook_parent(self.root, self.path)
        try:
            fd = os.open(
                Path(self.path).name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
            try:
                if _disk_state(os.fstat(fd))[:4] != self.state[:4]:
                    raise _UnavailableError
                self._replace_contents(parent, fd, data)
                written = os.fstat(fd)
                self.published = (_disk_state(written), _snapshot(written, data))
            finally:
                os.close(fd)
        finally:
            os.close(parent)

    def remember(self) -> None:
        # Only publish the bytes this save actually wrote. Never advance a
        # room's baseline by observing an arbitrary newer file at edit time.
        proof = self.proof
        if proof is not None and not proof.revoked and self.published is not None:
            proof.baseline = self.published

    def confirmed(self) -> bool:
        return self.confirmed_copy() is not None

    def confirmed_copy(self) -> object | None:
        self.confirmed_state = None
        self.confirmed_snapshot = None
        if self.expected is None:
            return None
        fd = open_notebook_identity(self.root, self.path)
        try:
            info = os.fstat(fd)
            before = _disk_state(info)
            if before[:2] != self.state[:2]:
                return None
            raw = os.pread(fd, before[2] + 1, 0)
            snapshot = _snapshot(info, raw)
            book = _saved_notebook(raw)
            content = _source_content(
                book,
                allow_empty=True,
                initialize=self.unchanged_read and self._same_file(self.state, self.original, fd),
            )
            if (
                len(raw) == before[2]
                and content is not None
                and self.expected.persisted == content.persisted
                and self._same_file(before, snapshot, fd)
            ):
                self.confirmed_state = before
                self.confirmed_snapshot = snapshot
                return book
            return None
        finally:
            os.close(fd)


_SAVING: ContextVar[_Save | None] = ContextVar("live_document_save", default=None)


def _check_reload(*, content: bool) -> None:
    # The pinned autosaver reloads the disk model on a concurrent external
    # write. Keep an unsaved live edit instead.
    if content and _SAVING.get() is not None:
        raise _UnavailableError


class DocumentContentsManager(AsyncLargeFileManager):
    """Observe actual stock reads; preserve stock upload/repair/save behavior."""

    authority: ClassVar[SourceAuthority | None] = None

    @override
    async def _save_notebook(
        self, os_path: str, nb: object, capture_validation_error: dict[str, object] | None = None
    ) -> None:
        saving = _SAVING.get()
        if saving is not None:
            saving.check_write(os_path, nb)
            await asyncio.to_thread(saving.publish, nb, capture_validation_error)
            saving.remember()
            return
        observed = self._stock_save(os_path, nb)
        await super()._save_notebook(os_path, nb, capture_validation_error)
        if observed is not None:
            await self._remember_stock_save(observed)

    def _stock_save(self, os_path: str, nb: object) -> _Save | None:
        # A browser may save the same room between consecutive tool calls.
        # A separate client's file upload is not a new edit baseline.
        if not _native_documents or self.authority is None:
            return None
        content = _source_content(nb, allow_empty=True)
        if content is None:
            return None
        target = Path(os_path)
        proof = self.authority.saving_room(target, content)
        if proof is None:
            return None
        try:
            state = _disk_state(target.lstat())
        except (OSError, RuntimeError, ValueError):
            return None
        return _Save(Path(self.root_dir), proof.current_path, state, content, proof=proof)

    @staticmethod
    async def _remember_stock_save(saved: _Save) -> None:
        # Check against the model passed to Jupyter before releasing the
        # loader lock. An incomplete observation cannot validate another edit.
        try:
            if (
                await asyncio.to_thread(saved.confirmed)
                and saved.confirmed_state is not None
                and saved.confirmed_snapshot is not None
            ):
                saved.published = (saved.confirmed_state, saved.confirmed_snapshot)
                saved.remember()
        except (OSError, RuntimeError, ValueError):
            return

    @override
    async def rename_file(self, old_path: str, new_path: str) -> None:
        """Observe successful stock file and folder moves before the next await."""
        await super().rename_file(old_path, new_path)
        if self.authority is not None:
            self.authority.renamed(old_path, new_path, indexed_path=_indexed_room_path)

    @override
    async def get(
        self,
        path: str,
        content: bool = True,
        type: str | None = None,
        format: str | None = None,
        require_hash: bool = False,
    ) -> dict[str, object]:
        """Revoke before a potential full notebook source read, never after."""
        relative = path.strip("/")
        _check_reload(content=content)
        authority = self.authority
        if authority is None:
            return await super().get(path, content, type, format, require_hash)
        if not content or not (type == "notebook" or relative.endswith(".ipynb")):
            raw = content and type != "directory"
            if raw:
                _ = authority.raw_read(relative)
            raw_token = _RAW_READ.set("file" if raw else None)
            # Metadata/hash paths cannot be mistaken for a source open even
            # inside a parent task's full content read.
            metadata_token = _CURRENT.set(None) if not content else None
            try:
                return await super().get(path, content, type, format, require_hash)
            finally:
                if metadata_token is not None:
                    _CURRENT.reset(metadata_token)
                _RAW_READ.reset(raw_token)
        ticket = authority.begin(relative, _CURRENT.get())
        token = _CURRENT.set(ticket)
        # A rejected/cap-exhausted full read still revokes by its actual open.
        raw_token = _RAW_READ.set("notebook")
        try:
            model = await super().get(path, content, type, format, require_hash)
            if ticket is not None:
                authority.completed(
                    ticket,
                    notebook=model.get("type") == "notebook" and model.get("content") is not None,
                )
                if ticket.eligible and (_native_documents or ticket.after_clean is not None):
                    _record_content(ticket, model.get("content"))
        except BaseException:
            if ticket is not None:
                ticket.revoke()
            raise
        else:
            return model
        finally:
            _CURRENT.reset(token)
            _RAW_READ.reset(raw_token)

    @override
    @contextmanager
    def open(self, os_path: str, *args: object, **kwargs: object) -> Generator[BinaryIO]:
        """Capture the descriptor actually used by stock notebook content reads."""
        with super().open(os_path, *args, **kwargs) as file:
            ticket, authority = _CURRENT.get(), self.authority
            if ticket is None or authority is None:
                if authority is not None and _RAW_READ.get():
                    authority.raw_opened(
                        file.fileno(),
                        untracked_notebook=_RAW_READ.get() == "notebook",
                        path=Path(os_path),
                    )
                yield file
                return
            authority.opened(ticket, Path(os_path), file.fileno())
            try:
                yield file
                if _native_documents and ticket.eligible and ticket.stamp is not None:
                    ticket.snapshot = _opened_snapshot(file.fileno(), ticket.stamp)
            finally:
                authority.closed(ticket, file.fileno())


class _Events(Protocol):
    def add_modifier(
        self, *, schema_id: str, modifier: Callable[..., dict[str, object]]
    ) -> None: ...
    def add_listener(self, *, schema_id: str, listener: Callable[..., object]) -> None: ...


class _App(Protocol):
    root_dir: str
    contents_manager: object
    extension_manager: ExtensionManager
    kernel_manager: object
    event_logger: _Events
    web_app: _WebApp


class _WebApp(Protocol):
    settings: dict[str, object]

    def add_handlers(self, host_pattern: str, host_handlers: list[tuple[str, object]]) -> None: ...


@dataclass(frozen=True, slots=True)
class _Owner:
    digest: str
    kernel_id: str
    generation: str
    host: str = ""
    host_digest: str = ""


@dataclass(frozen=True, slots=True)
class _Binding:
    owner: _Owner
    file_id: str
    room: DocumentRoom
    proof: RoomProof
    identity: PhysicalID


def _private_file(name: str, limit: int) -> bytes:
    if _state_directory is None:
        raise _UnavailableError
    path = _state_directory / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) & 0o077
            or not 0 < before.st_size <= limit
        ):
            raise _UnavailableError
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(limit + 1)
        after, current = os.fstat(fd), path.lstat()
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if len(data) != before.st_size or any(
            getattr(before, field) != getattr(after, field)
            or getattr(after, field) != getattr(current, field)
            for field in fields
        ):
            raise _UnavailableError
        if path.name == "document-owner" and not owner_lock_held(fd, data):
            raise _UnavailableError
        return data
    finally:
        os.close(fd)


def _host_record(host: str) -> bytes:
    if (
        _state_directory is None
        or len(host) != _HOST_LENGTH
        or any(c not in "0123456789abcdef" for c in host)
    ):
        raise _UnavailableError
    directory = "document-host-" + host
    stamp = (_state_directory / directory).lstat()
    if not stat.S_ISDIR(stamp.st_mode) or stamp.st_uid != os.getuid() or stamp.st_mode & 0o077:
        raise _UnavailableError
    return _private_file(directory + "/document-owner", _MAX_OWNER)


def _host_retired(owner: _Owner) -> bool:
    if not owner.host:
        return False
    try:
        return hashlib.sha256(_host_record(owner.host)).hexdigest() != owner.host_digest
    except (OSError, _UnavailableError, ValueError):
        return True


def _private_lease(pid: int) -> None:
    """Verify an exact live owner holds the actual private selected lease.

    Called only in the separate selected Jupyter server process. Never open
    this file in the controller process, never read SQLite contents or take
    another lock; the actual empty lock file is legitimate.
    """
    if _state_directory is None:
        raise _UnavailableError
    path = _state_directory / "controller-lock.sqlite"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) & 0o077
            or not lease_lock_held(fd, pid)
        ):
            raise _UnavailableError
        after, current = os.fstat(fd), path.lstat()
        fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_nlink")
        if not lease_lock_held(fd, pid) or any(
            getattr(before, field) != getattr(after, field)
            or getattr(after, field) != getattr(current, field)
            for field in fields
        ):
            raise _UnavailableError
    finally:
        os.close(fd)


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _UnavailableError
        result[key] = value
    return result


def _string(value: object, limit: int = 4096) -> str:
    if not isinstance(value, str) or not value or len(value) > limit or "\x00" in value:
        raise _UnavailableError
    return value


def _int(value: object, limit: int = 2**64 - 1) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= limit:
        raise _UnavailableError
    return value


def _bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise _UnavailableError
    return value


_MAX_DEPTH = 25


class _Budget:
    """Bound raw field copies before converting whole cell/array objects."""

    def __init__(self) -> None:
        self.nodes: int = _MAX_NODES
        self.chars: int = _MAX_CHARS

    def text(self, value: str) -> str:
        self.chars -= len(value)
        if self.chars < 0:
            raise _UnavailableError
        return value

    def copy(self, value: object, depth: int = 0) -> JsonValue:
        self.nodes -= 1
        if self.nodes < 0 or depth > _MAX_DEPTH:
            raise _UnavailableError
        if value is None or isinstance(value, (Text, str, bool, int, float)):
            return self._scalar(value=value)
        if isinstance(value, Map):
            return self._mapping(len(value), value.keys(), value.get, depth)
        if isinstance(value, dict):
            dictionary = cast("dict[object, object]", value)
            return self._mapping(len(dictionary), dictionary.keys(), dictionary.get, depth)
        if isinstance(value, Array):
            return self._sequence(len(value), value.__getitem__, depth)
        if isinstance(value, (list, tuple)):
            sequence = cast("list[object] | tuple[object, ...]", value)
            return self._sequence(len(sequence), sequence.__getitem__, depth)
        raise _UnavailableError

    def _scalar(self, *, value: object) -> JsonValue:
        if isinstance(value, Text):
            # pycrdt reports UTF-8 bytes. Bound a single allocation as
            # before, then charge code points just as for a JSON string.
            if len(value) > _MAX_CHARS or len(value) > 4 * self.chars:
                raise _UnavailableError
            return self.text(str(value))
        if isinstance(value, str):
            return self.text(value)
        if value is None or isinstance(value, (bool, int)):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise _UnavailableError
            return value
        raise _UnavailableError

    def _mapping(
        self,
        size: int,
        keys: Iterable[object],
        lookup: Callable[[str], object],
        depth: int,
    ) -> dict[str, JsonValue]:
        if size > self.nodes:
            raise _UnavailableError
        result: dict[str, JsonValue] = {}
        for key in keys:
            if not isinstance(key, str):
                raise _UnavailableError
            _ = self.text(key)
            result[key] = self.copy(lookup(key), depth + 1)
        return result

    def _sequence(self, size: int, lookup: Callable[[int], object], depth: int) -> list[JsonValue]:
        if size > self.nodes:
            raise _UnavailableError
        return [self.copy(lookup(index), depth + 1) for index in range(size)]


@dataclass(frozen=True)
class _Text:
    text: str
    type: ClassVar[str] = "text"

    def payload(self) -> dict[str, JsonValue]:
        return {"type": self.type, "text": self.text}


@dataclass(frozen=True)
class _Image:
    data: str
    type: ClassVar[str] = "image"

    def payload(self) -> dict[str, JsonValue]:
        return {"type": self.type, "mimeType": "image/png", "data": self.data}


def _lines(value: JsonValue, separator: str = "") -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(part, str) for part in value):
        return separator.join(cast("list[str]", value))
    raise _UnavailableError


def _json_numbers(value: JsonValue) -> JsonValue:
    # Yjs transports both integral and fractional notebook numbers as doubles.
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_numbers(item) for item in value]
    return value


def _display(kind: str, data: JsonValue, *, execution: bool) -> str | _Image:
    if not isinstance(data, dict):
        raise _UnavailableError
    if "image/png" in data:
        return _Image(_lines(data["image/png"]))
    for mime in ("text/markdown", "text/latex", "application/json", "text/plain"):
        if mime in data:
            value = data[mime]
            if mime == "application/json" and not isinstance(value, str):
                return json.dumps(
                    value if execution else _json_numbers(value),
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                )
            return _lines(value)
    if "text/html" in data:
        return "[HTML Output]"
    return f"[{kind} Data: keys={list(data)}]"


def _output(value: JsonValue, *, execution: bool = False) -> _Text | _Image | None:
    if not isinstance(value, dict):
        raise _UnavailableError
    kind = value.get("output_type")
    if kind == "stream":
        text = _lines(value.get("text"))
    elif kind == "error":
        text = _lines(value.get("traceback"), "\n")
    elif kind in ("execute_result", "display_data"):
        item = _display(kind, value.get("data"), execution=execution)
        if isinstance(item, _Image):
            return item
        text = item
    else:
        raise _UnavailableError
    clean = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return _Text(clean) if clean else None


@dataclass(frozen=True)
class _Cell:
    kind: str
    source: str
    count: int | None
    outputs: list[JsonValue]

    def heading(self, index: int) -> str:
        return (
            f"=====Cell {index} | type: {self.kind} | execution count: {self.count or 'N/A'}====="
        )

    def overview(self, index: int) -> str:
        first = self.source.partition("\n")[0]
        hidden = self.source.count("\n")
        suffix = f"...({hidden} lines hidden)" if hidden else ""
        return f"{index}\t{self.kind}\t{self.count or 'N/A'}\t{first}{suffix}"


def _cell(room: DocumentRoom, index: int, *, include_outputs: bool, budget: _Budget) -> _Cell:
    raw = room._document.ycells[index]
    if not isinstance(raw, Map):
        raise _UnavailableError
    kind = raw.get("cell_type")
    if not isinstance(kind, str) or kind not in {"code", "markdown", "raw"}:
        raise _UnavailableError
    source = _lines(budget.copy(raw.get("source"))).removesuffix("\n")
    count = raw.get("execution_count")
    if isinstance(count, float) and math.isfinite(count) and count.is_integer():
        count = int(count)
    if count is not None:
        count = _int(count)
    outputs = budget.copy(raw.get("outputs")) if kind == "code" and include_outputs else []
    if not isinstance(outputs, list):
        raise _UnavailableError
    return _Cell(kind, source, count, outputs)


def _notebook(
    room: DocumentRoom, name: str, response_format: str, start: int, limit: int
) -> list[_Text]:
    total = len(room._document.ycells)
    if start >= total:
        return [_Text(f"Start index {start} is out of range. Notebook has {total} cells.")]
    end = total if limit == 0 else min(start + limit, total)
    if end - start > _MAX_CELLS or response_format not in {"brief", "detailed"}:
        raise _UnavailableError
    body = _rows(room, start, end, brief=response_format == "brief")
    return [_Text(f"Notebook {name} has {total} cells.\n\n{body}")]


def _rows(room: DocumentRoom, start: int, end: int, *, brief: bool = True) -> str:
    budget = _Budget()
    lines = ["Index\tType\tCount\tFirst Line"] if brief else []
    for index in range(start, end):
        cell = _cell(room, index, include_outputs=False, budget=budget)
        if brief:
            lines.append(cell.overview(index))
        else:
            lines.extend((cell.heading(index) + "\n", cell.source, "\n\n"))
    return "\n".join(lines)


def _read_cell(room: DocumentRoom, index: int, *, include_outputs: bool) -> list[_Text | _Image]:
    total = len(room._document.ycells)
    if index >= total:
        return [_Text(f"Cell index {index} is out of range. Notebook has {total} cells.")]
    cell = _cell(room, index, include_outputs=include_outputs, budget=_Budget())
    result: list[_Text | _Image] = [_Text(cell.heading(index)), _Text(cell.source)]
    for value in cell.outputs:
        item = _output(value)
        if item is not None:
            result.append(item)
    return result


_MAX_REVISIONS = 64
_MAX_EDIT = 512 * 1024


class _ConflictError(RuntimeError):
    """A condition failed before the first write."""


class _Revision:
    """Watch one cell or the entire layout, including edits followed by undo."""

    @classmethod
    def capture(cls, handle: str, cells: Array, index: int | None) -> _Revision:
        return cls(handle, cells, index, _fingerprint(_inspect_cells(cells, index)))

    def __init__(self, handle: str, cells: Array, index: int | None, fingerprint: bytes) -> None:
        self.handle: str = handle
        self.index: int | None = index
        self.dirty: bool = False
        self.cells: Array = cells
        self.fingerprint: bytes = fingerprint
        self.output_only: bool = False
        self._subscription: object = cells.observe_deep(self._changed)

    def _changed(self, events: list[_CellEvent]) -> None:
        # Array events have an empty path. Never follow a stale numeric index.
        if self.index is None or any(not e.path or e.path[0] == self.index for e in events):
            self.dirty = True

    def close(self) -> None:
        self.cells.unobserve(self._subscription)

    def unchanged(self, cells: Array) -> bool:
        return (
            not self.dirty
            and self.cells is cells
            and self.fingerprint == _fingerprint(_inspect_cells(cells, self.index))
        )


def _source_text(value: object) -> str:
    if not isinstance(value, str) or len(value.encode()) > _MAX_EDIT:
        raise _ConflictError
    return value


def _index(value: object, count: int) -> int:
    return _int(value, count - 1)


def _target(cells: Array, index: int) -> Map:
    cell = cells[index]
    if not isinstance(cell, Map) or cell.get("execution_state") not in (None, "idle"):
        raise _ConflictError
    return cell


def _inspect_cells(cells: Array, index: int | None) -> list[JsonValue]:
    # One synchronous read transaction. No document facts survive across calls.
    with cells.doc.transaction():
        return _checked_snapshot(cells, index)


def _checked_snapshot(cells: Array, index: int | None) -> list[JsonValue]:
    if len(cells) > _MAX_CELLS:
        raise _ConflictError
    ids: set[str] = set()
    budget = _Budget()
    result: list[JsonValue] = []
    for i in range(len(cells)):
        cell = cells[i]
        if not isinstance(cell, Map):
            raise _ConflictError
        identity = _string(cell.get("id"), 64)
        if identity in ids:
            raise _ConflictError
        ids.add(identity)
        if index is not None and index != i:
            continue
        value = budget.copy(_target(cells, i))
        if not isinstance(value, dict) or not isinstance(value.get("source"), str):
            raise _ConflictError
        result.append(value)
    return result


def _fingerprint(snapshot: list[JsonValue]) -> bytes:
    raw = json.dumps(snapshot, sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).digest()


def _check_projection(
    room: DocumentRoom, index: int, fields: dict[str, object], *, insert: bool = False
) -> None:
    # Validate the complete proposed notebook, including fields that the
    # response omits. A Y transaction cannot roll back a size error.
    if _SAVING.get() is None:
        return

    def values(mapping: Map) -> dict[str, object]:
        keys = mapping.keys()
        return {key: mapping.get(key) for key in keys}

    document = room._document
    cells = document.ycells
    rows = [cells[i] for i in range(len(cells))]
    if insert:
        rows.insert(index, fields)
    else:
        rows[index] = {**values(_target(cells, index)), **fields}
    proposed = {**values(document._ymeta), "cells": rows}
    if _source_content(proposed, live=True, allow_empty=True) is None:
        raise _ConflictError


def _change_source(room: DocumentRoom, index: int, action: str, args: dict[str, object]) -> None:
    text = _target(room._document.ycells, index).get("source")
    if not isinstance(text, Text) or len(text) > _MAX_EDIT:
        raise _ConflictError
    current = str(text)
    if action == "overwrite_cell_source":
        updated = _source_text(args.get("cell_source"))
    else:
        old = _string(args.get("old_string"), _MAX_EDIT)
        new = _source_text(args.get("new_string"))
        count = current.count(old)
        if not count or (count != 1 and not _bool(args.get("replace_all", False))):
            raise _ConflictError
        if len(current) + count * (len(new) - len(old)) > _MAX_EDIT:
            raise _ConflictError
        updated = _source_text(current.replace(old, new))
    if current != updated:
        _check_projection(room, index, {"source": updated})
        with text.doc.transaction():
            text.clear()
            if updated:
                text.insert(0, updated)


_MAX_SAFE_INTEGER = 2**53 - 1


class _SourceBudget(_Budget):
    """Compare JSON numbers exactly in Yjs's representable numeric domain."""

    @override
    def _scalar(self, *, value: object) -> JsonValue:
        if type(value) is int:
            if abs(value) > _MAX_SAFE_INTEGER:
                raise _UnavailableError
            return float(value)
        return super()._scalar(value=value)


def _source_trust(cell: dict[str, JsonValue]) -> bool | None:
    # The pinned ContentsManager recomputes this boolean on every read.
    # A newly inserted code cell has no flag yet. Separate it only on the
    # private copy, recording presence and value per code cell. The fresh
    # read and reopened room must match every flag, including its position.
    metadata = cell.get("metadata")
    if not isinstance(metadata, dict) or "trusted" not in metadata:
        return None
    trusted = metadata["trusted"]
    if not isinstance(trusted, bool):
        raise _UnavailableError
    del metadata["trusted"]
    return trusted


def _validate_source_cells(cells: list[JsonValue], *, live: bool) -> tuple[bool | None, ...]:
    flags: list[bool | None] = []
    ids: set[str] = set()
    for cell in cells:
        if not isinstance(cell, dict) or not isinstance(cell.get("source"), str):
            raise _UnavailableError
        identity = _string(cell.get("id"), 64)
        if identity in ids:
            raise _UnavailableError
        ids.add(identity)
        if live and cell.get("cell_type") == "code":
            if cell.pop("execution_state", None) != "idle":
                raise _UnavailableError
        elif "execution_state" in cell:
            raise _UnavailableError
        if cell.get("cell_type") == "code":
            flags.append(_source_trust(cell))
    return tuple(flags)


def _record_content(ticket: SourceTicket, value: object) -> None:
    source = value
    if _native_documents and isinstance(value, dict):
        metadata: object = cast("dict[str, object]", value).get("metadata")
        # The RTC store compares the raw disk model before applying defaults.
        # Such a room must follow the full disk reload sequence on return.
        ticket.requires_disk_reload = isinstance(metadata, dict) and (
            "language_info" not in metadata or "kernelspec" not in metadata
        )
    ticket.disk_content = _source_content(
        source, initialize=ticket.requires_disk_reload, allow_empty=_native_documents
    )
    if _native_documents and ticket.needs_snapshot():
        ticket.compare_snapshot(ticket.snapshot)


def _source_content(
    value: object, *, live: bool = False, allow_empty: bool = False, initialize: bool = False
) -> SourceContent | None:
    # Preserve metadata, hidden results and cell order. Never deduplicate
    # cells or use the YNotebook repairing getter.
    try:
        book = _SourceBudget().copy(value)
        if not isinstance(book, dict):
            return None
        if initialize:
            # Exactly the two defaults inserted by the pinned YNotebook.set.
            # Only the private comparison copy is augmented, never the file.
            metadata = book.get("metadata")
            if not isinstance(metadata, dict):
                return None
            _ = metadata.setdefault("language_info", {"name": ""})
            _ = metadata.setdefault("kernelspec", {"name": "", "display_name": ""})
        cells = book.get("cells")
        if not isinstance(cells, list) or len(cells) > _MAX_CELLS or not (cells or allow_empty):
            return None
        flags = _validate_source_cells(cells, live=live)
        return SourceContent(_fingerprint([book]), flags)
    except (
        AttributeError,
        KeyError,
        IndexError,
        RuntimeError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        return None


def _reloaded_content(room: object, *, allow_empty: bool = False) -> SourceContent | None:
    if type(room) is not DocumentRoom:
        return None
    try:
        document = room._document
        return _room_content(document.ycells, document._ymeta, allow_empty=allow_empty)
    except (
        AttributeError,
        KeyError,
        IndexError,
        RuntimeError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        return None


def _room_content(cells: Array, metadata: Map, *, allow_empty: bool) -> SourceContent | None:
    with cells.doc.transaction():
        meta = _Budget().copy(metadata)
        if not isinstance(meta, dict) or "cells" in meta:
            return None
        return _source_content(
            {**meta, "cells": cells}, live=True, allow_empty=allow_empty or _native_documents
        )


async def _history_delta(room: DocumentRoom, required: bytes | None = None) -> bytes | None:
    # State vectors alone cannot detect an omitted deletion. Apply the
    # difference to a scratch replay and observe whether it changes anything.
    store = room.ystore
    if store is None:
        raise _HistoryError
    saved = Doc()
    await store.apply_updates(saved)
    delta = required if required is not None else room.ydoc.get_update(saved.get_state())
    changed = False

    def observe(_event: object) -> None:
        nonlocal changed
        changed = True

    subscription = saved.observe(observe)
    try:
        saved.apply_update(delta)
    finally:
        saved.unobserve(subscription)
    if changed:
        return delta
    if required is not None:
        return None
    content = _room_content(
        saved.get("cells", type=Array), saved.get("meta", type=Map), allow_empty=True
    )
    if content is None or content != _reloaded_content(room, allow_empty=True):
        raise _HistoryError
    return None


async def _verify_history(
    room: DocumentRoom, check: Callable[[], None], *, live: bool = False
) -> None:
    # The pinned SQLite store can return normally after rolling back a
    # failed insert. Confirm the committed result using an independent replay.
    store = room.ystore
    if store is None:
        raise _HistoryError
    pending = await _history_delta(room)
    if pending is not None:
        check()
        # Freeze the complete pre-write state. A later peer edit can still be
        # queued. Its own record is not evidence against this completed write.
        required = room.ydoc.get_update(Doc().get_state()) if live else None
        await store.write(pending)
        if await _history_delta(room, required) is not None:
            raise _HistoryError


def _check_output(value: JsonValue) -> None:
    # An overflow while integrating a nested map is not rolled back by
    # pycrdt. Validate before clearing any previously displayed outputs.
    if isinstance(value, dict):
        for child in value.values():
            _check_output(child)
    elif isinstance(value, list):
        for child in value:
            _check_output(child)
    elif isinstance(value, int) and abs(value) > _MAX_SAFE_INTEGER:
        raise _ConflictError


def _published_content(
    room: DocumentRoom, index: int, raw: object, path: str
) -> dict[str, JsonValue]:
    # Preserve kernel key order and the numeric representation of execution
    # responses after proving that the integrated Yjs values agree.
    submitted = _Budget().copy(raw)
    actual = _SourceBudget().copy(_target(room._document.ycells, index).get("outputs"))
    if not isinstance(submitted, list) or _fingerprint(
        [_SourceBudget().copy(submitted)]
    ) != _fingerprint([actual]):
        raise _UnavailableError
    blocks: list[JsonValue] = []
    for item in submitted:
        rendered = _output(item, execution=True)
        if rendered is not None:
            blocks.append(rendered.payload())
    return {"path": path, "content": blocks}


def _clear_or_publish(cell: Map, action: str, args: dict[str, object]) -> None:
    if cell.get("cell_type") != "code":
        raise _ConflictError
    values: list[Map] = []
    count: int | None = None
    if action == "publish":
        count = _int(args.get("execution_count"), _MAX_SAFE_INTEGER)
        raw = _Budget().copy(args.get("outputs"))
        _check_output(raw)
        if not isinstance(raw, list):
            raise _ConflictError
        for item in raw:
            if not isinstance(item, dict):
                raise _ConflictError
            output: dict[str, object] = dict(item)
            kind = output.get("output_type")
            if kind == "stream":
                output["text"] = Text(_source_text(output.get("text")))
            elif kind not in {"execute_result", "display_data", "error"}:
                raise _ConflictError
            values.append(Map(output))
    # Open JupyterLab clients hold the actual shared output array. Replacing
    # the map entry would detach their listeners until the document reopens.
    outputs = cell.get("outputs")
    if not isinstance(outputs, Array):
        raise _ConflictError
    with cell.doc.transaction():
        outputs.clear()
        if values:
            outputs.extend(values)
        cell["execution_count"] = count


def _delete_cells(cells: Array, args: dict[str, object]) -> dict[str, JsonValue]:
    supplied = args.get("cell_indices")
    if not isinstance(supplied, list):
        raise _ConflictError
    raw = cast("list[object]", supplied)
    if not raw or len(raw) > len(cells):
        raise _ConflictError
    indices = sorted({_index(i, len(cells)) for i in raw}, reverse=True)
    if len(indices) != len(raw):
        raise _ConflictError
    result: dict[str, JsonValue] = {"deleted": list(reversed(indices))}
    if _bool(args.get("include_source", True)):
        budget = _Budget()
        result["sources"] = [
            budget.copy(_target(cells, i).get("source")) for i in reversed(indices)
        ]
    with cells.doc.transaction():
        for index in indices:
            del cells[index]
    return result


def _change_structure(
    room: DocumentRoom, action: str, args: dict[str, object]
) -> dict[str, JsonValue]:
    doc = room._document
    cells = doc.ycells
    if action == "delete_cell":
        return _delete_cells(cells, args)
    if action == "move_cell":
        start = _index(args.get("source_index"), len(cells))
        end = _index(args.get("target_index"), len(cells))
        value = _Budget().copy(_target(cells, start))
        if not isinstance(value, dict):
            raise _ConflictError
        if start != end:
            moved = doc.create_ycell(value)
            with cells.doc.transaction():
                del cells[start]
                cells.insert(end, moved)
        return {"cell_id": value["id"], "cell_index": end}
    if action not in {"insert_cell", "insert_execute_code_cell"} or len(cells) >= _MAX_CELLS:
        raise _ConflictError
    where = args.get("cell_index")
    pos = len(cells) if where == -1 and type(where) is int else _int(where, len(cells))
    kind = "code" if action == "insert_execute_code_cell" else _string(args.get("cell_type"))
    if kind not in {"code", "markdown"}:
        raise _ConflictError
    data: dict[str, JsonValue] = {
        "id": secrets.token_hex(16),
        "cell_type": kind,
        "metadata": {},
        "source": _source_text(args.get("cell_source")),
    }
    if kind == "code":
        data.update(outputs=[], execution_count=None)
    proposed: dict[str, object] = dict(data)
    if kind == "code":
        proposed["execution_state"] = "idle"
    _check_projection(room, pos, proposed, insert=True)
    cells.insert(pos, doc.create_ycell(data))
    return {"cell_id": data["id"], "cell_index": pos}


def _snapshot_cells(
    cells: Array, index: int | None, args: dict[str, object]
) -> tuple[list[JsonValue], bytes]:
    # The proof covers the full contents, including suppressed outputs. Only
    # the caller's projection may enter the reply and operation journal.
    if index is None and (_int(args.get("start_index", 0)) or _int(args.get("limit", 0))):
        raise _ConflictError
    include = index is not None and _bool(args.get("include_outputs", True))
    brief = index is None and args.get("response_format", "brief") == "brief"
    snapshot = _inspect_cells(cells, index)
    fingerprint = _fingerprint(snapshot)
    for item in snapshot:
        if not isinstance(item, dict) or not isinstance(source := item.get("source"), str):
            raise _ConflictError
        if not include:
            _ = item.pop("outputs", None)
        if brief:
            item["source"] = source.partition("\n")[0]
    return snapshot, fingerprint


class _Revisions:
    """Bounded watches owned by existing verified room bindings."""

    def __init__(self) -> None:
        self._live: dict[str, _Revision] = {}

    def prune(self, bindings: dict[str, _Binding]) -> None:
        for token, rev in tuple(self._live.items()):
            if rev.dirty or rev.handle not in bindings:
                self._live.pop(token).close()

    def discard(self, token: JsonValue) -> None:
        if isinstance(token, str) and (rev := self._live.pop(token, None)) is not None:
            rev.close()

    def check_saved_revision(
        self, handle: str, cells: Array, response: dict[str, JsonValue]
    ) -> None:
        if "revision" not in response:
            return
        # Inserting an executable cell issues its output revision before the
        # save. A matching file cannot prove that this revision survived an
        # edit followed by undo, or eviction while awaiting the writer.
        token = _string(response["revision"], 32)
        rev = self._live.get(token)
        if (
            rev is None
            or rev.handle != handle
            or rev.index != response["cell_index"]
            or not rev.unchanged(cells)
        ):
            raise _ConflictError

    def _issue(
        self,
        handle: str,
        cells: Array,
        index: int | None,
        *,
        output: bool = False,
        fingerprint: bytes | None = None,
    ) -> str:
        if len(self._live) >= _MAX_REVISIONS:
            self._live.pop(next(iter(self._live))).close()
        token = secrets.token_hex(16)
        if fingerprint is None:
            fingerprint = _fingerprint(_inspect_cells(cells, index))
        rev = _Revision(handle, cells, index, fingerprint)
        rev.output_only = output
        self._live[token] = rev
        return token

    def _source(
        self,
        handle: str,
        room: DocumentRoom,
        index: int,
        action: str,
        args: dict[str, object],
    ) -> dict[str, JsonValue]:
        cells = room._document.ycells
        cell = _target(cells, index)
        identity = _string(cell.get("id"), 64)
        result: dict[str, JsonValue] = {"cell_id": identity, "cell_index": index}
        if action != "replace_code_revision_v1":
            _change_source(room, index, action, args)
            return result
        # Keep the source change and next guard in one room turn. An older
        # adapter rejects this unknown action before changing the source.
        if cell.get("cell_type") != "code":
            raise _ConflictError
        _change_source(room, index, "overwrite_cell_source", args)
        try:
            if str(cell.get("source")) != args["cell_source"]:
                raise _UnavailableError
            result["revision"] = self._issue(handle, cells, index)
        except _ConflictError:
            raise _UnavailableError from None  # The source may have changed already.
        return result

    def _claim(self, handle: str, cells: Array, action: str, args: dict[str, object]) -> _Revision:
        token = _string(args.get("expected_revision"), 32)
        rev = self._live.get(token)
        layout = action in {"insert_cell", "delete_cell", "move_cell", "insert_execute_code_cell"}
        if (
            rev is None
            or layout != (rev.index is None)
            or rev.handle != handle
            or rev.output_only != (action in {"publish", "publish_read_v1"})
            # Re-read full content and verify every ID at each write boundary.
            or not rev.unchanged(cells)
        ):
            raise _ConflictError
        self._live.pop(token).close()
        return rev

    def apply(
        self,
        room: DocumentRoom,
        handle: str,
        action: str,
        args: dict[str, object],
    ) -> dict[str, JsonValue]:
        """Check and apply synchronously on the room event loop, without an await."""
        cells = room._document.ycells
        if action == "peers":
            return {"shared": bool(room.clients)}
        if action in {"read_cell", "read_notebook"}:
            index = _index(args.get("cell_index"), len(cells)) if action == "read_cell" else None
            snapshot, digest = _snapshot_cells(cells, index, args)
            return {
                "cells": snapshot,
                "cell_index": index,
                "revision": self._issue(handle, cells, index, fingerprint=digest),
            }
        claim = self._claim(handle, cells, action, args)
        index = claim.index
        if index is None:
            result = _change_structure(room, action, args)
            if action != "insert_execute_code_cell":
                return result
            index = _index(result["cell_index"], len(cells))
        elif _index(args.get("cell_index"), len(cells)) != index:
            raise _ConflictError
        if action in {"edit_cell_source", "overwrite_cell_source", "replace_code_revision_v1"}:
            return self._source(handle, room, index, action, args)
        if action in {"publish", "publish_read_v1"}:
            _check_projection(
                room,
                index,
                {"outputs": args.get("outputs"), "execution_count": args.get("execution_count")},
            )
        return self._apply_cell(claim, index, action, args)

    def _apply_cell(
        self,
        claim: _Revision,
        index: int,
        action: str,
        args: dict[str, object],
    ) -> dict[str, JsonValue]:
        cells, handle = claim.cells, claim.handle
        cell = _target(cells, index)
        identity = _string(cell.get("id"), 64)
        if action == "publish_read_v1":
            _clear_or_publish(cell, "publish", args)
            return self._published_snapshot(handle, cells, index, identity)
        if action == "followup_guard_v1":
            if cell.get("cell_type") != "code":
                raise _ConflictError
            return {"cell_id": identity, "cell_index": index}
        if action in {"clear_cell_output", "publish"}:
            _clear_or_publish(cell, action, args)
        elif action in {"execute_cell", "insert_execute_code_cell"}:
            if cell.get("cell_type") != "code":
                raise _ConflictError
            source = _Budget().copy(cell.get("source"))
            # The claim just checked all IDs and the full contents in this same
            # synchronous turn. Inserting a new cell requires a new proof.
            digest = claim.fingerprint if action == "execute_cell" else None
            return {
                "cell_id": identity,
                "cell_index": index,
                "source": _source_text(source),
                "revision": self._issue(handle, cells, index, output=True, fingerprint=digest),
            }
        else:
            raise _ConflictError
        return {"cell_id": identity, "cell_index": index}

    def _published_snapshot(
        self, handle: str, cells: Array, index: int, identity: str
    ) -> dict[str, JsonValue]:
        # Read the actual document after committing, never the submitted payload.
        try:
            if _target(cells, index).get("id") != identity:
                raise _UnavailableError
            snapshot, digest = _snapshot_cells(cells, index, {"include_outputs": True})
        except _ConflictError:
            raise _UnavailableError from None
        return {
            "cell_id": identity,
            "cell_index": index,
            "cells": snapshot,
            "revision": self._issue(handle, cells, index, fingerprint=digest),
        }


class _Adapter:
    def __init__(self, app: _App) -> None:
        self.app: _App = app
        self.root: Path = Path(app.root_dir)
        self.authority: SourceAuthority = SourceAuthority(
            self.root, self._lookup, self._ready, self._affected, _reloaded_content
        )
        self.owner_digest: str | None = None
        self.bindings: dict[str, _Binding] = {}
        self.revisions: _Revisions = _Revisions()

    def _manager(self) -> ArbitraryFileIdManager:
        if not self.authority.mapping_available:
            raise _UnavailableError
        manager = self.app.web_app.settings.get("file_id_manager")
        if type(manager) is not ArbitraryFileIdManager:
            self.authority.mapping_unavailable()
            raise _UnavailableError
        return manager

    def _mapped_id(self, manager: ArbitraryFileIdManager, path: str) -> str | None:
        if not self.authority.mapping_available:
            raise _UnavailableError
        try:
            value = cast("object", manager.get_id(path))
        except (RuntimeError, OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
            self.authority.mapping_unavailable()
            raise _UnavailableError from None
        if value is None:
            return None
        # SQLite TEXT affinity does not guarantee a string: the real pinned
        # file-ID DB may return a corrupt BLOB or other value.
        if not isinstance(value, str) or not valid_file_id(value):
            self.authority.mapping_unavailable()
            raise _UnavailableError
        return value

    def _mapped_path(self, manager: ArbitraryFileIdManager, file_id: str) -> str | None:
        if not self.authority.mapping_available:
            raise _UnavailableError
        try:
            return _file_path(manager, file_id)
        except SourceMappingUnavailableError:
            self.authority.mapping_unavailable()
            raise _UnavailableError from None

    def _lookup(self, room_id: str) -> object | None:
        point = self.app.extension_manager.extension_points.get("jupyter_server_ydoc")
        if point is None or type(point.app) is not YDocExtension:
            return None
        return point.app.ywebsocket_server.rooms.get(room_id)

    @staticmethod
    def _ready(room: object) -> bool:
        return type(room) is DocumentRoom and room.ready

    def _affected(self, path: str, proofs: Mapping[str, RoomProof]) -> set[str]:
        try:
            manager = self._manager()
            affected: set[str] = set()
            for room_id, proof in proofs.items():
                room = self._lookup(room_id)
                if type(room) is not DocumentRoom or room is not proof.room:
                    affected.add(room_id)
                    continue
                if room._file._file_id_manager is not manager:
                    raise SourceMappingUnavailableError
                if room._document.path == path:
                    affected.add(room_id)
            # Pinned ArbitraryFileIdManager uses a UNIQUE SQL path. One
            # reverse lookup identifies the current mapped room even before
            # its cached document path reflects a rename. No per-room SQL,
            # different connection, timeout change or retry on stock GET.
            file_id = self._mapped_id(manager, path)
            if file_id is not None:
                affected.add("json:notebook:" + file_id)
        except (RuntimeError, OSError, ValueError, AttributeError, sqlite3.Error):
            raise SourceMappingUnavailableError from None
        return affected

    def _room(
        self, file_id: str, path: str, identity: PhysicalID, *, revoke_on_loss: bool = False
    ) -> tuple[DocumentRoom, RoomProof]:
        room_id = "json:notebook:" + file_id
        manager = self._manager()
        if (
            not valid_file_id(file_id)
            or self._mapped_id(manager, path) != file_id
            or self._mapped_path(manager, file_id) != path
        ):
            if revoke_on_loss:
                self.authority.invalidate(room_id)
            raise _UnavailableError
        if not matching_identity(self.root, path, identity):
            # Wrong identity supplied by a new bind is not evidence that an
            # already valid room changed. A bound read's prior identity is.
            if revoke_on_loss:
                self.authority.invalidate(room_id)
            raise _UnavailableError
        room = self._lookup(room_id)
        if type(room) is DocumentRoom and room._file._file_id_manager is not manager:
            self.authority.mapping_unavailable()
            raise _UnavailableError
        if (
            type(room) is not DocumentRoom
            or not room.ready
            or room.room_id != room_id
            or room.file_type != "notebook"
            or room.file_format != "json"
            or room._file.file_id != file_id
            or room._document.path != path
            or room._file.number_of_subscriptions != 1
            or room._update_lock.locked()
        ):
            raise _UnavailableError
        proof = self.authority.proof(room_id, room, path, identity)
        if proof is None:
            raise _UnavailableError
        return room, proof

    def owner(self, capability: str) -> _Owner:
        if not capability or len(capability) > _MAX_OWNER:
            raise _UnavailableError
        original = _private_file("document-owner", 128)
        pid, secret = owner_record(original)
        parent, separator, scope = capability.partition(".")
        if not secrets.compare_digest(secret, parent):
            raise _UnavailableError
        _private_lease(pid)
        host = host_digest = ""
        if separator:
            host, _, child = scope.partition(".")
            record = _host_record(host)
            child_pid, child_secret = owner_record(record)
            if child_pid != pid or not secrets.compare_digest(child_secret, child):
                raise _UnavailableError
            host_digest = hashlib.sha256(record).hexdigest()
        digest = hashlib.sha256(original).hexdigest()
        if digest != self.owner_digest:
            self.bindings.clear()
            self.revisions.prune(self.bindings)
            self.owner_digest = digest
        state = cast(
            "dict[str, object]",
            json.loads(_private_file("session.json", 32768), object_pairs_hook=_object),
        )
        if (
            state.get("document_profile") != _PROFILE
            or state.get("registry_version") != _REGISTRY_VERSION
            or state.get("project") != str(self.root)
            or state.get("state_dir") != str(_state_directory)
        ):
            raise _UnavailableError
        kernel, generation = (
            _string(state.get("kernel_id"), 64),
            _string(state.get("kernel_generation"), 128),
        )
        manager = self.app.kernel_manager
        if (
            not valid_file_id(kernel)
            or type(manager) is not AsyncMappingKernelManager
            or kernel not in manager
        ):
            raise _UnavailableError
        return _Owner(digest, kernel, generation, host, host_digest)

    def _purge_revoked(self) -> None:
        # A cleaned/replaced room must not be held alive by a stale handle.
        # The bounded room authority owns descriptor cleanup, not this map.
        for handle, binding in tuple(self.bindings.items()):
            if binding.proof.revoked or _host_retired(binding.owner):
                _ = self.bindings.pop(handle, None)

        self.revisions.prune(self.bindings)

    def _binding_target(self, body: dict[str, object], owner: _Owner) -> tuple[str, PhysicalID]:
        self._purge_revoked()
        if set(body) != {"op", "path", "device", "inode", "kernel_id", "generation"} or (
            len(self.bindings) >= _MAX_BINDINGS
            or body.get("kernel_id") != owner.kernel_id
            or body.get("generation") != owner.generation
        ):
            raise _UnavailableError
        path = _string(body.get("path"))
        identity = (_int(body.get("device")), _int(body.get("inode")))
        # A wrong supplied path/physical identity is not shared mapper loss.
        # Reject it before any optional lookup, and do not probe a fenced epoch.
        if not self.authority.mapping_available or not matching_identity(self.root, path, identity):
            raise _UnavailableError
        return path, identity

    def _bind(self, body: dict[str, object], owner: _Owner) -> dict[str, JsonValue]:
        path, identity = self._binding_target(body, owner)
        file_id = self._mapped_id(self._manager(), path)
        if file_id is None:
            raise _UnavailableError
        room, proof = self._room(file_id, path, identity)
        name = secrets.token_urlsafe(24)
        self.bindings[name] = _Binding(owner, file_id, room, proof, identity)
        return {"handle": name, "file_id": file_id, "path": path}

    def _selected(self, handle: str, owner: _Owner) -> tuple[DocumentRoom, str]:
        selected = self.bindings.get(handle)
        if selected is None or selected.owner != owner or not self.authority.mapping_available:
            raise _UnavailableError
        manager = self._manager()
        path = self._mapped_path(manager, selected.file_id)
        if path is None or self._mapped_id(manager, path) != selected.file_id:
            selected.proof.revoke()
            raise _UnavailableError
        room, proof = self._room(selected.file_id, path, selected.identity, revoke_on_loss=True)
        if room is not selected.room or proof is not selected.proof:
            raise _UnavailableError
        return room, path

    def edit(self, body: dict[str, object], owner: _Owner) -> dict[str, JsonValue]:
        if set(body) != {"op", "handle", "path", "args"} or not isinstance(body["args"], dict):
            raise _ConflictError
        self._purge_revoked()
        handle = _string(body["handle"], 64)
        room, path = self._selected(handle, owner)
        if path != body["path"]:
            raise _ConflictError
        return self.revisions.apply(
            room, handle, _string(body["op"], 64), cast("dict[str, object]", body["args"])
        )

    def request(self, body: dict[str, object], owner: _Owner) -> dict[str, JsonValue]:
        operation = body.get("op")
        if operation == "bind":
            return self._bind(body, owner)
        handle = _string(body.get("handle"), 64)
        if operation == "combined_capabilities_v1" and set(body) == {"op", "handle"}:
            # Read-only route. Never consume an edit revision to test a capability.
            _, path = self._selected(handle, owner)
            return {
                "handle": handle,
                "path": path,
                "file_id": self.bindings[handle].file_id,
                "commands": ["replace_code_revision_v1", "publish_read_v1", "followup_guard_v1"],
            }
        if operation == "inspect" and set(body) == {"op", "handle"}:
            _, path = self._selected(handle, owner)
            return {"path": path, "file_id": self.bindings[handle].file_id}
        if operation == "revoke" and set(body) == {"op", "handle"}:
            selected = self.bindings.get(handle)
            if selected is not None and selected.owner != owner:
                raise _UnavailableError
            _ = self.bindings.pop(handle, None)
            self.revisions.prune(self.bindings)
            return {"revoked": True}
        if operation == "read_notebook" and set(body) == {
            "op",
            "handle",
            "name",
            "response_format",
            "start_index",
            "limit",
        }:
            name = _string(body.get("name"))
            response_format = _string(body.get("response_format"), 16)
            start, limit = _int(body.get("start_index")), _int(body.get("limit"))
            if response_format not in {"brief", "detailed"}:
                raise _UnavailableError
            room, path = self._selected(handle, owner)
            content = _notebook(room, name, response_format, start, limit)
        elif operation == "read_cell" and set(body) == {
            "op",
            "handle",
            "cell_index",
            "include_outputs",
        }:
            cell_index = _int(body.get("cell_index"))
            include_outputs = _bool(body.get("include_outputs"))
            room, path = self._selected(handle, owner)
            content = _read_cell(room, cell_index, include_outputs=include_outputs)
        else:
            raise _UnavailableError
        again, current = self._selected(handle, owner)
        if again is not room or current != path:
            raise _UnavailableError
        return {
            "path": path,
            "content": [item.payload() for item in content],
        }

    def _restore_moved_path(self, room_id: object, path: object) -> None:
        # The YStore can restore an empty path over the loader's new name.
        # Only repair this transient state during a verified initialization,
        # before the update lock is released. Never replace a competing path.
        if not isinstance(room_id, str) or not isinstance(path, str):
            return
        room = self.authority.reopened_move(room_id, path)
        if type(room) is not DocumentRoom:
            return
        try:
            if (
                room._document.path is not None
                or not room._update_lock.locked()
                or self._lookup(room_id) is not room
            ):
                return
            loader = room._file
            manager = self._manager()
            if (
                loader._file_id_manager is manager
                and loader.number_of_subscriptions == 1
                and room.file_type == "notebook"
                and room.file_format == "json"
                and room.room_id == room_id == "json:notebook:" + loader.file_id
                and self._mapped_id(manager, path) == loader.file_id
                and self._mapped_path(manager, loader.file_id) == path
            ):
                room._document.path = path
        except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
            self.authority.invalidate(room_id)

    def event(self, schema_id: str, data: dict[str, object]) -> dict[str, object]:
        """Record room evidence synchronously without changing the event payload."""
        if schema_id == _EVENT_SCHEMA:
            self.authority.event(data)
            if data.get("action") == "initialize" and data.get("msg") == "Room initialized":
                self._restore_moved_path(data.get("room"), data.get("path"))
            self._purge_revoked()
        return data

    async def observe(self, schema_id: str, data: dict[str, object], logger: object) -> None:
        """Keep pinned event delivery enabled; invalidation is synchronous."""
        _ = schema_id, data, logger

    def close(self) -> None:
        self.bindings.clear()
        self.revisions.prune(self.bindings)
        self.authority.close()


class _EditInputError(ValueError):
    """A public argument error identified before issuing any edit."""


@dataclass
class _PlainEdit:
    """Perform a noncollaborative edit in one turn of the selected room."""

    room: DocumentRoom
    revisions: _Revisions
    handle: str
    action: str
    args: dict[str, object]

    def cell_index(self) -> int | None:
        if self.action in {"overwrite_cell_source", "edit_cell_source", "clear_cell_output"}:
            return _int(self.args.get("cell_index"))
        return None

    def watch(self) -> _Revision:
        # A peer may edit and leave while an earlier save owns the file.
        # Keep the original target until the ordinary edit can claim it.
        if self.room.clients:
            raise _ConflictError
        return _Revision.capture(self.handle, self.room._document.ycells, self.cell_index())

    def _issue(self, index: int | None) -> str:
        cells = self.room._document.ycells
        if self.room.clients or "expected_revision" in self.args or "for_edit" in self.args:
            raise _ConflictError
        return self.revisions._issue(self.handle, cells, index)

    def _apply(self, index: int | None) -> dict[str, JsonValue]:
        args = {**self.args, "expected_revision": self._issue(index)}
        return self.revisions.apply(self.room, self.handle, self.action, args)

    def run(self) -> dict[str, JsonValue]:
        if self.action == "delete_cell":
            return self._delete()
        if self.action == "move_cell":
            return self._move()
        if self.action in {"insert_cell", "insert_execute_code_cell"}:
            return self._insert()
        if self.action not in {
            "execute_cell",
            "clear_cell_output",
            "overwrite_cell_source",
            "edit_cell_source",
        }:
            raise _ConflictError
        return self._cell_edit(_int(self.args.get("cell_index")))

    def _cell_edit(self, index: int) -> dict[str, JsonValue]:
        if index >= len(self.room._document.ycells):
            if self.action == "execute_cell":
                total = len(self.room._document.ycells)
                message = f"Cell index {index} out of range (notebook has {total} cells)"
                raise _EditInputError(message)
            if self.action in {"overwrite_cell_source", "edit_cell_source"}:
                message = f"Cell index {index} out of range"
                raise _EditInputError(message)
            raise self._outside(index)
        if self.action == "execute_cell":
            if _target(self.room._document.ycells, index).get("cell_type") != "code":
                message = "Only a code cell can be executed."
                raise _EditInputError(message)
            return self._apply(index)
        if self.action == "clear_cell_output":
            return self._clear(index)
        return self._replace(index)

    def _outside(self, index: int) -> _EditInputError:
        total = len(self.room._document.ycells)
        message = f"Cell index {index} is out of range. Notebook has {total} cells."
        return _EditInputError(message)

    def _delete(self) -> dict[str, JsonValue]:
        raw = self.args.get("cell_indices")
        if not isinstance(raw, list) or not raw:
            raise _ConflictError
        cells = self.room._document.ycells
        indices = [_int(i) for i in cast("list[object]", raw)]
        if len(set(indices)) != len(indices):
            message = "Duplicate cell indices. No cells were deleted."
            raise _EditInputError(message)
        include = _bool(self.args.get("include_source", True))
        descriptions: list[str] = []
        budget = _Budget()
        for index in indices:
            if index >= len(cells):
                raise self._outside(index)
            cell = _target(cells, index)
            kind = _string(cell.get("cell_type"), 16)
            text = f"Cell {index} ({kind}) deleted successfully."
            if include:
                source = _lines(budget.copy(cell.get("source")))
                text += f"\ndeleted cell source:\n{source}\n\n---\n"
            descriptions.append(text)
        _ = self._apply(None)
        return {"text": "\n".join(descriptions)}

    def _move(self) -> dict[str, JsonValue]:
        source = _int(self.args.get("source_index"))
        target = _int(self.args.get("target_index"))
        cells = self.room._document.ycells
        total = len(cells)
        for label, pos in (("Source", source), ("Target", target)):
            if pos >= total:
                message = (
                    f"{label} index {pos} is out of range. "
                    f"Notebook has {total} cells (valid: 0-{total - 1})."
                )
                raise _EditInputError(message)
        kind = _string(_target(cells, source).get("cell_type"), 16)
        _ = self._apply(None)
        start = max(target - 3, 0)
        rows = _rows(self.room, start, min(start + 7, total))
        return {
            "text": (
                f"Cell moved successfully from index {source} to {target} ({kind}).\n"
                f"Notebook has {total} cells, showing surrounding cells:\n{rows}"
            )
        }

    def _insert(self) -> dict[str, JsonValue]:
        index = self.args.get("cell_index")
        total = len(self.room._document.ycells)
        if type(index) is not int or not -1 <= index <= total:
            message = (
                f"Index {index} is outside valid range [-1, {total}]. Use -1 to append at end."
            )
            raise _EditInputError(message)
        result = self._apply(None)
        if self.action == "insert_execute_code_cell":
            return result
        where = _int(result["cell_index"])
        kind = self.args.get("cell_type")
        total += 1
        start = max(0, min(where - 5, total - 10))
        rows = _rows(self.room, start, min(start + 10, total))
        return {
            "text": (
                f"Cell inserted successfully at index {where} ({kind})!\n"
                f"Notebook now has {total} cells, showing surrounding cells:\n{rows}"
            )
        }

    def _clear(self, index: int) -> dict[str, JsonValue]:
        cell = _target(self.room._document.ycells, index)
        if cell.get("cell_type") != "code":
            message = f"Cell {index} is not a code cell, cannot clear output."
            raise _EditInputError(message)
        outputs = cell.get("outputs")
        if not isinstance(outputs, Array):
            raise _ConflictError
        count = len(outputs)
        _ = self._apply(index)
        if count == 0:
            return {"text": f"Cell {index} had no output to clear."}
        return {"text": f"Cell {index} output cleared successfully ({count} output(s) removed)."}

    def _replace(self, index: int) -> dict[str, JsonValue]:
        cell = _target(self.room._document.ycells, index)
        before = _lines(_Budget().copy(cell.get("source")))
        verb = "overwritten"
        if self.action == "edit_cell_source":
            verb = "edited"
            count = before.count(_string(self.args.get("old_string"), _MAX_EDIT))
            if not count:
                message = "old_string not found in cell source"
                raise _EditInputError(message)
            if count > 1 and not _bool(self.args.get("replace_all", False)):
                message = (
                    f"old_string is not unique in cell source ({count} occurrences). "
                    "Use replace_all=True to replace all occurrences."
                )
                raise _EditInputError(message)
        _ = self._apply(index)
        after = _lines(_Budget().copy(cell.get("source")))
        return {"cell_index": index, "verb": verb, "before": before, "after": after}


class _NativeRooms:
    """Share the pinned RTC registry and lock with the JupyterLab room handler."""

    def __init__(self, adapter: _Adapter) -> None:
        self.adapter: _Adapter = adapter
        self._startup: asyncio.Task[None] | None = None
        self._managed: dict[str, _Binding] = {}

    def _extension(self) -> YDocExtension:
        point = self.adapter.app.extension_manager.extension_points.get("jupyter_server_ydoc")
        if point is None or type(point.app) is not YDocExtension:
            raise _UnavailableError
        return point.app

    async def _start(self, rtc: YDocExtension) -> None:
        server = rtc.ywebsocket_server
        if server.started.is_set():
            return
        if self._startup is None:
            self._startup = asyncio.create_task(server.start())
        ready = asyncio.create_task(server.started.wait())
        try:
            done, _ = await asyncio.wait(
                (self._startup, ready), timeout=5, return_when=asyncio.FIRST_COMPLETED
            )
            if self._startup in done:
                _ = self._startup.exception()
                raise _UnavailableError
            if not server.started.is_set():
                raise _UnavailableError
        finally:
            _ = ready.cancel()

    def _index(self, path: str) -> str:
        adapter = self.adapter
        manager = adapter._manager()
        indexed = adapter._mapped_id(manager, path)
        if indexed is None:
            indexed = manager.index(path)
        if (
            not isinstance(indexed, str)
            or not valid_file_id(indexed)
            or adapter._mapped_id(manager, path) != indexed
            or adapter._mapped_path(manager, indexed) != path
        ):
            raise _UnavailableError
        return indexed

    def _new_room(self, rtc: YDocExtension, file_id: str) -> DocumentRoom:
        if file_id in rtc.file_loaders:
            # No parallel notebook and text rooms for the same physical file.
            raise _UnavailableError
        store = rtc.ywebsocket_server.ystore_class(path=f".notebook:{file_id}.y", log=rtc.log)
        return DocumentRoom(
            "json:notebook:" + file_id,
            "json",
            "notebook",
            rtc.file_loaders[file_id],
            self.adapter.app.event_logger,
            store,
            rtc.log,
            exception_handler=exception_logger,
            save_delay=rtc.document_save_delay,
        )

    async def _retire(self, rtc: YDocExtension, room: DocumentRoom) -> None:
        server, file_id = rtc.ywebsocket_server, room._file.file_id
        if room.clients or any(item.room is room for item in self.adapter.bindings.values()):
            return
        if server.rooms.get(room.room_id) is room:
            await server.delete_room(room=room)
            if room.room_id not in server.rooms:
                # Match the RTC handler's authoritative post-deletion event.
                room._emit(LogLevel.INFO, "clean", "Room deleted.")
        else:
            await room.stop()
        if room.room_id not in server.rooms:
            _ = self._managed.pop(room.room_id, None)
            self.adapter.authority.invalidate(room.room_id)
            if room.ystore is not None and room.ystore.started.is_set():
                await room.ystore.stop()
        if (
            file_id in rtc.file_loaders
            and rtc.file_loaders[file_id] is room._file
            and not room._file.number_of_subscriptions
        ):
            await rtc.file_loaders.remove(file_id)

    def _idle(self, room: DocumentRoom) -> bool:
        task = room._saving_document
        return (
            not room.clients
            and not room._update_lock.locked()
            and (task is None or task.done())
            and not room._document.dirty
            and not any(item.room is room for item in self.adapter.bindings.values())
        )

    async def _collect(self, rtc: YDocExtension, binding: _Binding) -> bool:
        # A released handle is already revoked. A failed cleanup may keep
        # this room alive, but cannot invalidate unrelated active aliases.
        room = binding.room
        if rtc.ywebsocket_server.rooms.get(room.room_id) is not room:
            if self._managed.get(room.room_id) is binding:
                _ = self._managed.pop(room.room_id, None)
            return True
        try:
            if self._idle(room):
                await self._collect_idle(rtc, binding)
        except _HistoryError:
            return False
        except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error):
            pass
        return True

    async def _read_retirement(self, saved: _Save) -> SourceContent | None:
        # A saved edit may change both the notebook and the set of code
        # cells. Apply Jupyter's normal read-time marking on the event loop
        # to a private, descriptor-verified copy, never to the live room.
        book = await asyncio.to_thread(saved.confirmed_copy)
        if book is None or saved.expected is None:
            return None
        if not saved.expected.trusted:
            return saved.expected
        manager = self.adapter.app.contents_manager
        if type(manager) is not DocumentContentsManager:
            return None
        manager.mark_trusted_cells(book, saved.path)
        return _source_content(book, allow_empty=True)

    async def _collect_idle(self, rtc: YDocExtension, binding: _Binding) -> None:
        room = binding.room
        room_id = room.room_id
        # The pinned RTC room cancels its write tasks on deletion. Wait for
        # earlier YStore transactions before rechecking the live document,
        # so cancellation cannot strand the shared SQLite writer lock.
        async with rtc._room_locks[room_id]:
            if not self._idle(room) or self.adapter._lookup(room_id) is not room:
                return
            proof = binding.proof
            path = proof.current_path
            if self.adapter.authority.proof(room_id, room, path, binding.identity) is not proof:
                return
            content = _reloaded_content(room)
            if content is None:
                return

            def check() -> None:
                if (
                    not self._idle(room)
                    or self.adapter._lookup(room_id) is not room
                    or proof.revoked
                    or proof.current_path != path
                    or not matching_identity(self.adapter.root, path, binding.identity)
                    or _reloaded_content(room) != content
                ):
                    raise _UnavailableError

            try:
                # Revocation already succeeded. Allow a slow SQLite writer
                # to finish, but leave time inside the 12-second request to
                # report an unverified history without losing other handles.
                async with asyncio.timeout(8):
                    await _verify_history(room, check)
            except _UnavailableError:
                return
            except Exception as error:
                raise _HistoryError from error
            check()
            await self._finish_retirement(rtc, binding, content, check)

    async def _finish_retirement(
        self,
        rtc: YDocExtension,
        binding: _Binding,
        content: SourceContent,
        check: Callable[[], None],
    ) -> None:
        room, proof = binding.room, binding.proof
        store = room.ystore
        if store is None:
            raise _HistoryError
        path = proof.current_path
        target = self.adapter.root / path
        stamp = _disk_state(target.lstat())
        snapshot = None
        if not proof.moved and path == proof.path:
            snapshot = await asyncio.to_thread(_file_snapshot, self.adapter.root, path, stamp)
        checked = content
        if not _same_read(proof, stamp, snapshot, content):
            checked = await self._read_retirement(_Save(self.adapter.root, path, stamp, content))
            if checked is None or checked.persisted != content.persisted:
                return
        async with store.lock:
            check()
            if stamp != _disk_state(target.lstat()):
                return
            # Diverging flags still require a stock disk reapplication.
            if checked == content:
                proof.checked = (stamp, content)
            # Preserve both views. A cell inserted without a trust flag must
            # match a fresh stock read and still go through disk reapplication.
            if snapshot is not None:
                proof.retiring = RetirementRead(stamp, snapshot, content, checked)
            await self._retire(rtc, room)

    async def release(self, body: dict[str, object], owner: _Owner) -> dict[str, JsonValue]:
        binding = self.adapter.bindings.get(_string(body.get("handle"), 64))
        answer = self.adapter.request(body, owner)
        if binding is not None and not await self._collect(self._extension(), binding):
            return {"revoked": True, "history": "unverified"}
        return answer

    async def _bind(
        self, body: dict[str, object], owner: _Owner, capability: str, room: DocumentRoom
    ) -> dict[str, JsonValue]:
        def check() -> None:
            if self.adapter.owner(capability) != owner:
                raise _UnavailableError
            path, identity = self.adapter._binding_target(body, owner)
            if self.adapter._room(room._file.file_id, path, identity)[0] is not room:
                raise _UnavailableError

        if not any(item.room is room for item in self.adapter.bindings.values()):
            # RTC sets path and dirty before it subscribes to updates. When
            # the store already matched the file, it never wrote those first
            # clocks of this room. Later inserts can then be unresolvable even
            # though deletions and the saved notebook look correct.
            await _verify_history(room, check)
            check()
        result = self.adapter._bind(body, owner)
        binding = self.adapter.bindings[_string(result["handle"], 64)]
        self._managed[binding.room.room_id] = binding
        return result

    async def _initialize(
        self, rtc: YDocExtension, room: DocumentRoom, owner: _Owner, capability: str
    ) -> None:
        # Register before initialization, as in the browser. Both load and
        # ready events must prove the exact same object and descriptor.
        server = rtc.ywebsocket_server
        await server.start_room(room)
        if (
            self.adapter._lookup(room.room_id) is not None
            or self.adapter.owner(capability) != owner
        ):
            raise _UnavailableError
        server.add_room(room.room_id, room)
        await room.initialize()
        if (
            self.adapter.owner(capability) != owner
            or self.adapter._lookup(room.room_id) is not room
        ):
            raise _UnavailableError

    async def acquire(
        self, body: dict[str, object], owner: _Owner, capability: str
    ) -> dict[str, JsonValue]:
        adapter = self.adapter
        path, identity = adapter._binding_target(body, owner)
        rtc = self._extension()
        file_id = self._index(path)
        room_id = "json:notebook:" + file_id
        await self._start(rtc)
        # Owner rotation can retire a set of aliases without individual
        # release requests. Keep the target available for explicit selection.
        for previous, binding in tuple(self._managed.items()):
            if previous != room_id:
                _ = await self._collect(rtc, binding)
        async with rtc._room_locks[room_id]:
            if adapter.owner(capability) != owner:
                raise _UnavailableError
            _ = adapter._binding_target(body, owner)
            if adapter._mapped_path(adapter._manager(), file_id) != path:
                raise _UnavailableError
            existing = adapter._lookup(room_id)
            if existing is not None:
                room, _ = adapter._room(file_id, path, identity)
                result = await self._bind(body, owner, capability, room)
                if room.cleaner is not None:
                    _ = room.cleaner.cancel()
                return result

            room = self._new_room(rtc, file_id)
            try:
                await self._initialize(rtc, room, owner, capability)
                return await self._bind(body, owner, capability, room)
            except BaseException:
                await self._retire(rtc, room)
                raise

    def _plain_edit(self, body: dict[str, object], owner: _Owner) -> _PlainEdit:
        if set(body) != {"op", "handle", "path", "args"} or not isinstance(body["args"], dict):
            raise _ConflictError
        handle = _string(body["handle"], 64)
        room, path = self.adapter._selected(handle, owner)
        args = cast("dict[str, object]", body["args"])
        if (
            path != body["path"]
            or set(args) != {"action", "input"}
            or not isinstance(args["input"], dict)
        ):
            raise _ConflictError
        action = _string(args["action"], 64)
        return _PlainEdit(
            room, self.adapter.revisions, handle, action, cast("dict[str, object]", args["input"])
        )

    async def _save_cell(
        self,
        room: DocumentRoom,
        saving: _Save,
        pending: asyncio.Task[None],
        model: dict[str, object],
    ) -> None:
        # Supersede only the RTC timer that this edit just scheduled. Leave
        # subsequent peer edits on their own timer, including their dirty bit.
        _ = pending.cancel()
        publication = asyncio.create_task(room._file.maybe_save_content(model))
        try:
            result = await asyncio.shield(publication)
        except asyncio.CancelledError:
            # RTC cancelled the timer when the next change arrived. Finish
            # observing this single write without clearing the later edit.
            _ = await publication
            return
        if result is None:
            return
        async with room._update_lock:
            if (
                room._saving_document is asyncio.current_task()
                and _reloaded_content(room, allow_empty=True) == saving.expected
            ):
                room._document.hash = _string(result.get("hash"))
                room._document.dirty = False
                room._emit(LogLevel.INFO, "save", "Content saved.")

    async def _verify_save(
        self, room: DocumentRoom, saving: _Save, previous: asyncio.Task[None] | None
    ) -> bool:
        try:
            return await self._write_and_confirm(room, saving, previous)
        except Exception:  # noqa: BLE001 - keep the applied change and check its history
            return False

    async def _write_and_confirm(
        self, room: DocumentRoom, saving: _Save, previous: asyncio.Task[None] | None
    ) -> bool:
        # A client with autosave disabled must not be forced to persist its
        # unsaved changes. Only accelerate a save already requested by RTC.
        pending = room._saving_document
        if pending is not None and pending is not previous and not room._update_lock.locked():
            if saving.read_only:
                _ = pending.cancel()
                return False
            if saving.cell is None:
                task = room._save_to_disc()
            else:
                # Pin one complete model before RTC can observe another edit.
                # Keep the stock loader's lock, writable check and save hooks.
                model: dict[str, object] = {
                    "format": room.file_format,
                    "type": room.file_type,
                    "content": room._document.get(deduplicate=False),
                }
                task = asyncio.create_task(self._save_cell(room, saving, pending, model))
                room._saving_document = task
            if task is not None:
                await asyncio.shield(task)
        return await asyncio.to_thread(saving.confirmed)

    async def _begin_save(
        self, handle: str, owner: _Owner, capability: str, plain: _PlainEdit | None
    ) -> tuple[DocumentRoom, _Save, SourceContent]:
        room, path = self.adapter._selected(handle, owner)
        if plain is not None and plain.room is not room:
            raise _UnavailableError
        watch = plain.watch() if plain is not None else None

        # A previous RTC save can still be writing this file. Take the
        # baseline only after it finishes. Recheck the binding and claim
        # the revision in the same loop turn, before mutating any cell.
        def check() -> None:
            selected, current = self.adapter._selected(handle, owner)
            if selected is not room or current != path or self.adapter.owner(capability) != owner:
                raise _UnavailableError
            if watch is not None and not watch.unchanged(room._document.ycells):
                raise _ConflictError

        try:
            async with room._file._lock:
                check()
                initial_state = _disk_state((self.adapter.root / path).lstat())
                saving = await asyncio.to_thread(_Save.prepare, self.adapter.root, path)
                check()
                saving.check_prepared(initial_state, self.adapter.bindings[handle].proof)
        finally:
            if watch is not None:
                watch.close()
        initial = _reloaded_content(room, allow_empty=True)
        if initial is None:
            raise _ConflictError
        return room, saving, initial

    async def edit(
        self, body: dict[str, object], owner: _Owner, capability: str
    ) -> dict[str, JsonValue]:
        action = _string(body.get("op"), 64)
        if action in {"peers", "read_notebook", "read_cell", "execute_cell", "followup_guard_v1"}:
            return self.adapter.edit(body, owner)
        handle = _string(body.get("handle"), 64)
        plain = self._plain_edit(body, owner) if action == "ordinary" else None
        if plain is not None and plain.action == "execute_cell":
            return plain.run()
        room, saving, initial = await self._begin_save(handle, owner, capability, plain)
        saving.check_action(action)
        previous = room._saving_document
        scope = _SAVING.set(saving)
        try:
            response = plain.run() if plain is not None else self.adapter.edit(body, owner)
            saving.expected = _reloaded_content(room, allow_empty=True)
            # The byte and attribute comparison above also covers a change
            # in status time since load. A no-op schedules no new file write.
            saving.unchanged_read = (
                saving.expected == initial
                and room._saving_document is previous
                and _same_read(
                    self.adapter.bindings[handle].proof, saving.state, saving.original, initial
                )
            )
            if (
                action == "publish"
                and cast("dict[str, object]", body["args"]).get("presentation") is True
            ):
                index = _int(response["cell_index"])
                raw = cast("dict[str, object]", body["args"]).get("outputs")
                response["rendered"] = _published_content(room, index, raw, saving.path)
            try:
                if plain is not None:
                    # Ordinary output clears return text without an index.
                    saving.watch_cell(room, handle, plain.cell_index())
                elif action in {
                    "edit_cell_source",
                    "overwrite_cell_source",
                    "replace_code_revision_v1",
                    "clear_cell_output",
                    "publish",
                    "publish_read_v1",
                }:
                    saving.watch_cell(room, handle, _int(response["cell_index"]))
                stored = await self._verify_save(room, saving, previous)
                await self._check_saved_target(handle, room, owner, capability, saving)
                self.adapter.revisions.check_saved_revision(handle, room._document.ycells, response)
            except asyncio.CancelledError:
                # The caller cannot consume a revision that was never returned.
                self.adapter.revisions.discard(response.get("revision"))
                raise
            except Exception:  # noqa: BLE001 - retain an applied edit even if storage failed
                stored = False
            if not stored:
                self.adapter.revisions.discard(response.pop("revision", None))
                response["storage"] = "SAVE_UNVERIFIED"
            return response
        finally:
            _SAVING.reset(scope)
            if saving.cell is not None:
                saving.cell.close()

    async def _check_saved_target(
        self, handle: str, room: DocumentRoom, owner: _Owner, capability: str, saving: _Save
    ) -> None:
        def check() -> None:
            selected, path = self.adapter._selected(handle, owner)
            if (
                self.adapter.owner(capability) != owner
                or room is not selected
                or path != saving.path
            ):
                raise _UnavailableError

        # A live editor or an unsaved change can keep the room open indefinitely.
        # In those cases we cannot rely on idle retirement to repair a missing
        # update. Recheck the exact binding before adding any history.
        if room.clients or saving.confirmed_state is None:
            async with asyncio.timeout(8):
                if saving.confirmed_state is None:
                    check()
                    async with room._update_lock:
                        if saving.expected is not None and (
                            _reloaded_content(room, allow_empty=True) == saving.expected
                        ):
                            # Do not schedule a second file write on a failed save.
                            room._document.dirty = True
                await _verify_history(room, check, live=True)
        check()
        if not saving.matches(room):
            raise _UnavailableError

    def preview(self, body: dict[str, object], owner: _Owner) -> dict[str, JsonValue]:
        if set(body) != {"op", "handle"}:
            raise _UnavailableError
        handle = _string(body["handle"], 64)
        room, path = self.adapter._selected(handle, owner)
        total = len(room._document.ycells)
        return {
            "path": path,
            "file_id": self.adapter.bindings[handle].file_id,
            "total": total,
            "table": _rows(room, 0, min(total, 20)),
        }

    def awareness(self, schema_id: str, data: dict[str, object]) -> dict[str, object]:
        """Keep the bound live room after the last tab leaves."""
        if schema_id == _AWARENESS and data.get("action") == "leave":
            for item in self.adapter.bindings.values():
                room = item.room
                if room.room_id == data.get("roomid") and room.cleaner is not None:
                    _ = room.cleaner.cancel()
        return data


class _NativeHandler(APIHandler):
    """Explicit document acquisition is separate from read-only recovery."""

    auth_resource: ClassVar[str] = "contents"

    def _body(self) -> dict[str, object]:
        if len(self.request.body) > _MAX_EDIT:
            raise _UnavailableError
        supplied = cast("object", json.loads(self.request.body, object_pairs_hook=_object))
        if not isinstance(supplied, dict):
            raise _UnavailableError
        body = cast("dict[str, object]", supplied)
        if "args" not in body and len(self.request.body) > _MAX_REQUEST:
            raise _UnavailableError
        return body

    async def _run(self, rooms: _NativeRooms) -> dict[str, JsonValue]:
        capability = self.request.headers.get(_OWNER_HEADER, "")
        owner = rooms.adapter.owner(capability)
        body = self._body()
        response: dict[str, JsonValue]
        async with asyncio.timeout(12):
            if body == {"op": "capabilities"}:
                response = {
                    "documents": "native-v1",
                    "kernel_id": owner.kernel_id,
                    "generation": owner.generation,
                }
            elif body.get("op") == "open":
                response = await rooms.acquire(body, owner, capability)
            elif body.get("op") == "revoke":
                response = await rooms.release(body, owner)
            elif body.get("op") == "preview":
                response = rooms.preview(body, owner)
            elif "args" in body:
                response = await rooms.edit(body, owner, capability)
            else:
                raise _UnavailableError
        if rooms.adapter.owner(capability) != owner:
            raise _UnavailableError
        if len(json.dumps(response, ensure_ascii=False).encode()) > _MAX_RESPONSE:
            raise _UnavailableError
        return response

    @authenticated
    @authorized
    async def post(self) -> None:
        """Require the live owner on both sides of asynchronous operations."""
        rooms = self.settings.get("jupyter_live_native_rooms_v1")
        if not isinstance(rooms, _NativeRooms):
            raise HTTPError(409, "Document adapter unavailable")
        response: dict[str, JsonValue]
        try:
            response = await self._run(rooms)
        except _EditInputError as exc:
            response = {"error": str(exc)}
        except _ConflictError:
            response = {"conflict": True}
        except Exception:  # noqa: BLE001 - sanitize the selected runtime boundary
            # Jupyter failures can include user paths or notebook data.
            raise HTTPError(409, "Document continuity is unverified") from None
        self.finish(response)


class _Handler(APIHandler):
    auth_resource: ClassVar[str] = "contents"

    @authenticated
    @authorized
    def post(self) -> None:
        """Serve only the fixed authenticated owner-scoped adapter."""
        state = self.settings.get("jupyter_live_document_adapter_v1")
        if not isinstance(state, _Adapter):
            raise HTTPError(409, "Document adapter unavailable")
        try:
            capability = self.request.headers.get(_OWNER_HEADER, "")
            owner = state.owner(capability)
            editing = type(self) is _EditHandler
            if len(self.request.body) > (_MAX_EDIT if editing else _MAX_REQUEST):
                raise _UnavailableError
            supplied = cast("object", json.loads(self.request.body, object_pairs_hook=_object))
            if not isinstance(supplied, dict):
                raise _UnavailableError
            body = cast("dict[str, object]", supplied)
            response: dict[str, JsonValue] = (
                state.edit(body, owner) if editing else state.request(body, owner)
            )
            if state.owner(capability) != owner:
                raise _UnavailableError
            if len(json.dumps(response, ensure_ascii=False).encode()) > _MAX_RESPONSE:
                raise _UnavailableError
        except _ConflictError:
            response = {"conflict": True}
        except (
            RuntimeError,
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            sqlite3.Error,
        ):
            raise HTTPError(409, "Document continuity is unverified") from None
        self.finish(response)


class _EditHandler(_Handler):
    """Only this explicitly registered route accepts revision-checked writes."""


def _load_jupyter_server_extension(serverapp: _App) -> None:  # pyright: ignore[reportUnusedFunction]
    if type(serverapp.contents_manager) is not DocumentContentsManager:
        raise _UnavailableError
    # Prove this actual server can verify both original live process locks
    # before registering any optional route. Unsupported VFS/ABI leaves the
    # readiness probe red and the controller falls back before kernel create.
    initial_owner = _private_file("document-owner", _MAX_OWNER)
    pid, _ = owner_record(initial_owner)
    _private_lease(pid)
    adapter = _Adapter(serverapp)
    DocumentContentsManager.authority = adapter.authority
    serverapp.web_app.settings["jupyter_live_document_adapter_v1"] = adapter
    serverapp.event_logger.add_modifier(schema_id=_EVENT_SCHEMA, modifier=adapter.event)
    serverapp.event_logger.add_listener(schema_id=_EVENT_SCHEMA, listener=adapter.observe)
    base = _string(serverapp.web_app.settings.get("base_url"))
    if _native_documents:
        rooms = _NativeRooms(adapter)
        serverapp.web_app.settings["jupyter_live_native_rooms_v1"] = rooms
        serverapp.event_logger.add_modifier(schema_id=_AWARENESS, modifier=rooms.awareness)
        serverapp.event_logger.add_listener(schema_id=_AWARENESS, listener=adapter.observe)
        serverapp.web_app.add_handlers(
            ".*$", [(url_path_join(base, _ROUTE, "native"), _NativeHandler)]
        )
    serverapp.web_app.add_handlers(
        ".*$",
        [
            (url_path_join(base, _ROUTE), _Handler),
            (url_path_join(base, _ROUTE, "edits"), _EditHandler),
        ],
    )
    _ = atexit.register(adapter.close)


def _jupyter_server_extension_points() -> list[dict[str, str]]:  # pyright: ignore[reportUnusedFunction]
    return [{"module": "jupyter_live_document_runtime_v1"}]
