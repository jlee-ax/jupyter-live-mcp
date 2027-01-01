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
import atexit
import hashlib
import json
import math
import os
import secrets
import sqlite3
import stat
import weakref
from collections import OrderedDict
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol, cast

from mcp.types import ImageContent, TextContent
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
        Cell,
        DocumentRoom,
        ExtensionManager,
        HTTPError,
        Map,
        Text,
        YDocExtension,
        _CellEvent,
        authenticated,
        authorized,
        format_TSV,
        read_saved_notebook,
        url_path_join,
    )
    from jupyter_live_mcp.document_provenance import (
        PhysicalID,
        RoomProof,
        SourceAuthority,
        SourceContent,
        SourceMappingUnavailableError,
        SourceTicket,
        canonical_notebook_path,
        lease_lock_held,
        matching_identity,
        open_notebook_identity,
        owner_lock_held,
        owner_record,
        physical_id,
        valid_file_id,
    )

else:
    from jupyter_live_document_provenance_v1 import (
        SourceAuthority,
        SourceContent,
        SourceMappingUnavailableError,
        canonical_notebook_path,
        lease_lock_held,
        matching_identity,
        open_notebook_identity,
        owner_lock_held,
        owner_record,
        physical_id,
        valid_file_id,
    )
    from jupyter_mcp_server.models import Cell
    from jupyter_mcp_server.utils import format_TSV
    from jupyter_server.auth import authorized
    from jupyter_server.base.handlers import APIHandler
    from jupyter_server.services.contents.largefilemanager import AsyncLargeFileManager
    from jupyter_server.services.kernels.kernelmanager import AsyncMappingKernelManager
    from jupyter_server.utils import url_path_join
    from jupyter_server_fileid.manager import ArbitraryFileIdManager
    from jupyter_server_ydoc.app import YDocExtension
    from jupyter_server_ydoc.rooms import DocumentRoom
    from nbformat.v4.nbjson import reads as read_saved_notebook
    from pycrdt import Array, Map, Text
    from tornado.web import HTTPError, authenticated

_CURRENT: ContextVar[SourceTicket | None] = ContextVar("live_doc_source", default=None)
_RAW_READ: ContextVar[Literal["file", "notebook"] | None] = ContextVar(
    "live_doc_raw_read", default=None
)
_state_directory: Path | None = None
_PROFILE = "local-document-v1"
_ROUTE = "/_jupyter-live/document-v1"
_OWNER_HEADER = "X-Jupyter-Live-Document-Owner"
_EVENT_SCHEMA = "https://schema.jupyter.org/jupyter_collaboration/session/v1"
_MAX_BINDINGS = 32
# Retain small save records separately from the 32 live room proofs. A
# controller can cycle through many files during one server's lifetime.
_MAX_CLOSED_CHECKS = 4096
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


def configure(state: str) -> None:
    """Set only the trusted private state directory selected by the launcher."""
    global _state_directory  # noqa: PLW0603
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


class DocumentContentsManager(AsyncLargeFileManager):
    """Observe actual stock reads; preserve stock upload/repair/save behavior."""

    authority: ClassVar[SourceAuthority | None] = None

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
                if ticket.eligible and ticket.after_clean is not None:
                    ticket.disk_content = _source_content(model.get("content"))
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
            if len(value) > self.chars:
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


def _cell(room: DocumentRoom, index: int, *, include_outputs: bool, budget: _Budget) -> Cell:
    raw = room._document.ycells[index]
    if not isinstance(raw, Map):
        raise _UnavailableError
    kind = raw.get("cell_type")
    if not isinstance(kind, str) or kind not in {"code", "markdown", "raw"}:
        raise _UnavailableError
    source = budget.copy(raw.get("source"))
    if isinstance(source, list):
        if not all(isinstance(item, str) for item in source):
            raise _UnavailableError
    elif not isinstance(source, str):
        raise _UnavailableError
    count = raw.get("execution_count")
    if isinstance(count, float) and math.isfinite(count) and count.is_integer():
        count = int(count)
    if count is not None:
        count = _int(count)
    outputs = budget.copy(raw.get("outputs")) if kind == "code" and include_outputs else []
    if not isinstance(outputs, list):
        raise _UnavailableError
    return Cell(cell_type=kind, source=source, execution_count=count, outputs=outputs)


def _heading(index: int, cell: Cell) -> str:
    count = cell.execution_count or "N/A"
    return f"=====Cell {index} | type: {cell.cell_type} | execution count: {count}====="


def _notebook(
    room: DocumentRoom, name: str, response_format: str, start: int, limit: int
) -> list[TextContent | ImageContent]:
    cells = room._document.ycells
    total = len(cells)
    if start >= total:
        return [
            TextContent(
                type="text",
                text=f"Start index {start} is out of range. Notebook has {total} cells.",
            )
        ]
    end = total if limit == 0 else min(start + limit, total)
    if end - start > _MAX_CELLS or response_format not in {"brief", "detailed"}:
        raise _UnavailableError
    budget = _Budget()
    if response_format == "brief":
        rows: list[list[str]] = []
        for index in range(start, end):
            cell = _cell(room, index, include_outputs=False, budget=budget)
            count = cell.execution_count or "N/A"
            rows.append([str(index), cell.cell_type, str(count), cell.get_overview()])
        body = format_TSV(["Index", "Type", "Count", "First Line"], rows)
    else:
        lines: list[str] = []
        for index in range(start, end):
            cell = _cell(room, index, include_outputs=False, budget=budget)
            lines.extend((_heading(index, cell) + "\n", cell.get_source("readable"), "\n\n"))
        body = "\n".join(lines)
    return [TextContent(type="text", text=f"Notebook {name} has {total} cells.\n\n{body}")]


def _read_cell(
    room: DocumentRoom, index: int, *, include_outputs: bool
) -> list[TextContent | ImageContent]:
    total = len(room._document.ycells)
    if index >= total:
        return [
            TextContent(
                type="text", text=f"Cell index {index} is out of range. Notebook has {total} cells."
            )
        ]
    cell = _cell(room, index, include_outputs=include_outputs, budget=_Budget())
    result: list[TextContent | ImageContent] = [
        TextContent(type="text", text=_heading(index, cell)),
        TextContent(type="text", text=cell.get_source("readable")),
    ]
    if cell.cell_type == "code" and include_outputs:
        result.extend(
            TextContent(type="text", text=output) if isinstance(output, str) else output
            for output in cell.get_outputs("readable")
        )
    return result


_MAX_REVISIONS = 64
_MAX_LAYOUT_WATCHES = _MAX_REVISIONS // 4
_MAX_EDIT = 512 * 1024


class _ConflictError(RuntimeError):
    """A condition failed before the first write."""


class _Revision:
    """Watch one cell or the entire layout, including edits followed by undo."""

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


def _change_source(cell: Map, action: str, args: dict[str, object]) -> None:
    text = cell.get("source")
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
        with text.doc.transaction():
            text.clear()
            if updated:
                text.insert(0, updated)


_MAX_SAFE_INTEGER = 2**53 - 1
_NBFORMAT_MAJOR = 4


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


def _saved_projection(book: dict[str, JsonValue], cells: list[JsonValue], live: Array) -> None:
    # Mirror the pinned YNotebook defaults for absent metadata only.
    metadata = book.get("metadata")
    if isinstance(metadata, dict):
        _ = metadata.setdefault("language_info", {"name": ""})
        _ = metadata.setdefault("kernelspec", {"name": "", "display_name": ""})
    # YNotebook generates IDs in memory for nbformat 4.0-4.4, and omits
    # them when saving. Only align the private comparison copy. The live
    # document must still have unique IDs and all persisted fields must match.
    if book.get("nbformat") != _NBFORMAT_MAJOR or book.get("nbformat_minor") not in (0, 1, 2, 3, 4):
        return
    if len(cells) != len(live):
        raise _UnavailableError
    for index, cell in enumerate(cells):
        if isinstance(cell, dict) and "id" not in cell:
            cell["id"] = _string(_target(live, index).get("id"), 64)


def _source_content(
    value: object,
    *,
    live: bool = False,
    allow_empty: bool = False,
    saved_against: Array | None = None,
) -> SourceContent | None:
    # Preserve metadata, hidden results and cell order. Never deduplicate
    # cells or use the YNotebook repairing getter.
    try:
        book = _SourceBudget().copy(value)
        if not isinstance(book, dict):
            return None
        cells = book.get("cells")
        if (
            not isinstance(cells, list)
            or len(cells) > _MAX_CELLS
            or (not cells and not allow_empty)
        ):
            return None
        if saved_against is not None:
            _saved_projection(book, cells, saved_against)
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
        with document.ycells.doc.transaction():
            meta = _Budget().copy(document._ymeta)
            if not isinstance(meta, dict) or "cells" in meta:
                return None
            return _source_content(
                {**meta, "cells": document.ycells}, live=True, allow_empty=allow_empty
            )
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
    cells.insert(pos, doc.create_ycell(data))
    return {"cell_id": data["id"], "cell_index": pos}


def _snapshot_cells(
    cells: Array, index: int | None, args: dict[str, object]
) -> tuple[list[JsonValue], bytes, tuple[bytes, ...]]:
    # The proof covers the full contents, including suppressed outputs. Only
    # the caller's projection may enter the reply and operation journal.
    if index is None and (_int(args.get("start_index", 0)) or _int(args.get("limit", 0))):
        raise _ConflictError
    include = index is not None and _bool(args.get("include_outputs", True))
    brief = index is None and args.get("response_format", "brief") == "brief"
    snapshot = _inspect_cells(cells, index)
    fingerprint = _fingerprint(snapshot)
    # Compute exactly the same proof as read_cell, before projecting away
    # outputs. Never authorize edits from the abbreviated first-line view.
    digests = (
        tuple(_fingerprint([item]) for item in snapshot)
        if index is None
        and args.get("response_format") == "detailed"
        and len(snapshot) <= _MAX_LAYOUT_WATCHES
        else ()
    )
    for item in snapshot:
        if not isinstance(item, dict) or not isinstance(source := item.get("source"), str):
            raise _ConflictError
        if not include:
            _ = item.pop("outputs", None)
        if brief:
            item["source"] = source.partition("\n")[0]
    return snapshot, fingerprint, digests


class _Revisions:
    """Bounded watches owned by existing verified room bindings."""

    def __init__(self) -> None:
        self._live: OrderedDict[str, _Revision] = OrderedDict()

    def prune(self, bindings: dict[str, _Binding]) -> None:
        for token, rev in tuple(self._live.items()):
            if rev.dirty or rev.handle not in bindings:
                self._live.pop(token).close()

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

    def _read(
        self, handle: str, cells: Array, index: int | None, args: dict[str, object]
    ) -> dict[str, JsonValue]:
        snapshot, digest, digests = _snapshot_cells(cells, index, args)
        result: dict[str, JsonValue] = {
            "cells": snapshot,
            "cell_index": index,
            "revision": self._issue(handle, cells, index, fingerprint=digest),
        }
        if digests and len(self._live) + len(digests) <= _MAX_REVISIONS:
            tokens: list[JsonValue] = []
            for i, value in enumerate(digests):
                token = self._issue(handle, cells, i, fingerprint=value)
                # Extra watches use spare slots only. Evict them before any
                # explicitly requested cell, layout or publication proof.
                self._live.move_to_end(token, last=False)
                tokens.append(token)
            result["cell_revisions"] = tokens
        return result

    def _source(
        self,
        handle: str,
        cells: Array,
        index: int,
        action: str,
        args: dict[str, object],
    ) -> dict[str, JsonValue]:
        cell = _target(cells, index)
        identity = _string(cell.get("id"), 64)
        result: dict[str, JsonValue] = {"cell_id": identity, "cell_index": index}
        if action != "replace_code_revision_v1":
            _change_source(cell, action, args)
            return result
        # Keep the source change and next guard in one room turn. An older
        # adapter rejects this unknown action before changing the source.
        if cell.get("cell_type") != "code":
            raise _ConflictError
        _change_source(cell, "overwrite_cell_source", args)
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
            or rev.dirty
            or rev.handle != handle
            or rev.cells is not cells
            or rev.output_only != (action in {"publish", "publish_read_v1"})
            # Re-read full content and verify every ID at each write boundary.
            or rev.fingerprint != _fingerprint(_inspect_cells(cells, rev.index))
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
            return self._read(handle, cells, index, args)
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
            return self._source(handle, cells, index, action, args)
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
            snapshot, digest, _ = _snapshot_cells(cells, index, {"include_outputs": True})
        except _ConflictError:
            raise _UnavailableError from None
        return {
            "cell_id": identity,
            "cell_index": index,
            "cells": snapshot,
            "revision": self._issue(handle, cells, index, fingerprint=digest),
        }


def _saved_bytes(fd: int) -> bytes:
    before = os.fstat(fd)
    if not 0 < before.st_size <= _MAX_RESPONSE:
        raise _UnavailableError
    raw = os.pread(fd, before.st_size, 0)
    after = os.fstat(fd)
    if (
        len(raw) != before.st_size
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or before.st_ctime_ns != after.st_ctime_ns
    ):
        raise _UnavailableError
    return raw


def _verified_save(room: DocumentRoom, fd: int | None) -> bytes | None:
    # A quiet room can have unpublished edits even when its dirty flag is
    # false (all editors disabled autosave). Compare without triggering I/O
    # through ContentsManager, repairing the document or initiating a save.
    if fd is None or room._document.dirty:
        return None
    raw = _saved_bytes(fd)
    disk = _source_content(
        read_saved_notebook(raw, object_pairs_hook=_object),
        allow_empty=True,
        saved_against=room._document.ycells,
    )
    live = _reloaded_content(room, allow_empty=True)
    if disk is None or live is None or disk.persisted != live.persisted:
        return None
    return hashlib.sha256(raw).digest()


@dataclass(frozen=True, slots=True)
class _ClosedSave:
    """A shutdown check only. No room, descriptor or permission to read or edit cells."""

    owner: _Owner
    room_id: str
    path: str
    identity: PhysicalID
    digest: bytes

    def confirmed(self, root: Path, owner: _Owner) -> bool:
        if self.owner != owner or not matching_identity(root, self.path, self.identity):
            return False
        fd = open_notebook_identity(root, self.path)
        try:
            return (
                physical_id(os.fstat(fd)) == self.identity
                and hashlib.sha256(_saved_bytes(fd)).digest() == self.digest
                and matching_identity(root, self.path, self.identity)
            )
        finally:
            os.close(fd)


class _Adapter:
    def __init__(self, app: _App) -> None:
        self.app: _App = app
        self.root: Path = Path(app.root_dir)
        self.authority: SourceAuthority = SourceAuthority(
            self.root, self._lookup, self._ready, self._affected, _reloaded_content
        )
        self.owner_digest: str | None = None
        self.bindings: dict[str, _Binding] = {}
        self.closed_saves: dict[str, _ClosedSave] = {}
        self._closed_checks: dict[PhysicalID, _ClosedSave] = {}
        self._reopened: dict[str, tuple[PhysicalID, weakref.ReferenceType[DocumentRoom]]] = {}
        self._released: dict[str, _Binding] = {}
        self._lost_save: bool = False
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
            self._retire_owner()
            self.closed_saves.clear()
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

    def _retire_owner(self) -> None:
        # Revoke every edit and read handle even if its disk check fails.
        previous, self.bindings = self.bindings, {}
        self.revisions.prune(self.bindings)
        for binding in previous.values():
            self._track_release(binding)

    def _track_release(self, binding: _Binding) -> None:
        if binding.owner.host:
            return
        # A peer can keep editing this room after we give up the handle.
        # Only a verified room close ends the need to check it at shutdown.
        key = binding.room.room_id
        if binding.proof.revoked or (
            key not in self._released and len(self._released) >= _MAX_BINDINGS
        ):
            self._lost_save = True
        else:
            self._released[key] = binding

    def _purge_revoked(self) -> None:
        # A cleaned/replaced room must not be held alive by a stale handle.
        # The bounded room authority owns descriptor cleanup, not this map.
        for handle, binding in tuple(self.bindings.items()):
            if binding.proof.revoked or _host_retired(binding.owner):
                if not binding.owner.host and handle not in self.closed_saves:
                    # Closing the editor can revoke its last descriptor before
                    # the controller detaches. A new owner must still see loss.
                    self._lost_save = True
                _ = self.bindings.pop(handle, None)

        for key, binding in tuple(self._released.items()):
            if binding.proof.revoked:
                self._lost_save = True
                del self._released[key]
        self.revisions.prune(self.bindings)

    def _bind(self, body: dict[str, object], owner: _Owner) -> dict[str, JsonValue]:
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
        file_id = self._mapped_id(self._manager(), path)
        if file_id is None:
            raise _UnavailableError
        room, proof = self._room(file_id, path, identity)
        name = secrets.token_urlsafe(24)
        self.bindings[name] = _Binding(owner, file_id, room, proof, identity)
        # This live binding takes over the shutdown check for the same room.
        # A retired owner must not overwrite its save record when the room closes.
        previous = self._released.get(room.room_id)
        if (
            not owner.host
            and previous is not None
            and previous.room is room
            and previous.proof is proof
        ):
            del self._released[room.room_id]
        return {"handle": name, "file_id": file_id, "path": path}

    def _selected(self, handle: str, owner: _Owner) -> tuple[DocumentRoom, str]:
        selected = self.bindings.get(handle)
        if selected is None or selected.owner != owner:
            raise _UnavailableError
        return self._current_room(selected)

    def _current_room(self, selected: _Binding) -> tuple[DocumentRoom, str]:
        if not self.authority.mapping_available or selected.proof.revoked:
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

    def _live_save(self, binding: _Binding) -> str:
        room = binding.room
        task = room._saving_document
        if room._update_lock.locked() or (task is not None and not task.done()):
            return "pending"
        _, path = self._current_room(binding)
        if _verified_save(room, binding.proof.descriptor) is None or not matching_identity(
            self.root, path, binding.identity
        ):
            return "unverified"
        return "saved"

    def _session_save_status(self, handles: object, owner: _Owner) -> str:
        # No alias, paths or notebook content from the previous owner are
        # exposed. An exclusive session can only wait for its pending writes.
        if owner.host or not isinstance(handles, list):
            raise _UnavailableError
        if self._lost_save:
            return "unverified"
        for saved in self._closed_checks.values():
            status = self._reopened_status(saved)
            if status is not None and status != "saved":
                return status
        for binding in tuple(self._released.values()):
            status = self._live_save(binding)
            if status != "saved":
                return status
        return self._save_status(cast("list[object]", handles), owner) if handles else "saved"

    def _editor_save(self, saved: _ClosedSave, room: DocumentRoom) -> _ClosedSave | None:
        # A fresh editor might not have a proven edit history. Only compare
        # its complete persisted content with this exact physical file.
        manager = self._manager()
        fid = room._file.file_id
        if (
            room._file._file_id_manager is not manager
            or saved.room_id != room.room_id
            or saved.room_id != "json:notebook:" + fid
            or (path := self._mapped_path(manager, fid)) is None
            or self._mapped_id(manager, path) != fid
            or room._document.path != path
            or room._update_lock.locked()
        ):
            return None
        fd = open_notebook_identity(self.root, path)
        try:
            if physical_id(os.fstat(fd)) != saved.identity:
                return None
            digest = _verified_save(room, fd)
            if digest is None or not matching_identity(self.root, path, saved.identity):
                return None
            return replace(saved, path=path, digest=digest)
        finally:
            os.close(fd)

    def _reopened_status(self, saved: _ClosedSave) -> str | None:
        room = self._lookup(saved.room_id)
        reference = self._reopened.get(saved.room_id)
        if reference is None:
            return None if room is None else "pending"
        identity, live = reference
        if (
            identity != saved.identity
            or type(room) is not DocumentRoom
            or room is not live()
            or not room.ready
        ):
            return "unverified"
        task = room._saving_document
        if room._update_lock.locked() or (task is not None and not task.done()):
            return "pending"
        if room._file.number_of_subscriptions != 1 or self._editor_save(saved, room) is None:
            return "unverified"
        return "saved"

    def _closed_status(self, handle: str, owner: _Owner) -> str:
        saved = self.closed_saves.get(handle)
        if saved is None or saved.owner != owner:
            return "unverified"
        if not owner.host:
            # A closed alias keeps its historical name. Follow the same physical
            # file for save verification only, never for selection or editing.
            recent = self._closed_checks.get(saved.identity)
            if recent is None or recent.owner != owner:
                return "unverified"
            saved = recent
        status = self._reopened_status(saved)
        if status is not None:
            return status
        return "saved" if saved.confirmed(self.root, owner) else "unverified"

    def _save_status(self, handles: object, owner: _Owner) -> str:
        if not isinstance(handles, list):
            raise _UnavailableError
        requested = cast("list[object]", handles)
        if not 0 < len(requested) <= _MAX_BINDINGS:
            raise _UnavailableError
        for value in requested:
            handle = _string(value, 64)
            binding = self.bindings.get(handle)
            if binding is None:
                status = self._closed_status(handle, owner)
            elif binding.owner != owner:
                raise _UnavailableError
            else:
                status = self._live_save(binding)
            if status != "saved":
                return status
        return "saved"

    def request(self, body: dict[str, object], owner: _Owner) -> dict[str, JsonValue]:
        operation = body.get("op")
        if operation in ("save_status_v1", "save_session_v1") and set(body) == {"op", "handles"}:
            check = (
                self._save_status if operation == "save_status_v1" else self._session_save_status
            )
            return {"status": check(body["handles"], owner)}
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
            if handle in self.closed_saves and self.closed_saves[handle].owner == owner:
                del self.closed_saves[handle]
            _ = self.bindings.pop(handle, None)
            self.revisions.prune(self.bindings)
            if selected is not None:
                self._track_release(selected)
            return {"revoked": True}
        return self._read_document(body, owner, handle)

    def _read_document(
        self, body: dict[str, object], owner: _Owner, handle: str
    ) -> dict[str, JsonValue]:
        operation = body.get("op")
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
            "content": [cast("JsonValue", item.model_dump(mode="json")) for item in content],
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

    def _watch_reopened(self, room_id: object, path: object) -> None:
        """Find the same physical file even if Jupyter has reindexed it."""
        if not self._closed_checks or not isinstance(room_id, str) or not isinstance(path, str):
            return
        try:
            identity = physical_id(canonical_notebook_path(self.root, path).lstat())
        except (OSError, RuntimeError, ValueError):
            for key, prior in tuple(self._closed_checks.items()):
                if prior.path == path or prior.room_id == room_id:
                    del self._closed_checks[key]
                    self._lost_save = True
            return
        saved = self._closed_checks.get(identity)
        if saved is None:
            return
        self._observe_editor(saved, room_id, path)

    def _observe_editor(self, saved: _ClosedSave, room_id: str, path: str) -> None:
        """Watch one replacement editor for shutdown only, without issuing a handle."""
        room = self._lookup(room_id)
        if (
            type(room) is DocumentRoom
            and room_id not in self._reopened
            and saved.room_id not in self._reopened
            and len(self._reopened) < _MAX_BINDINGS
        ):
            self._closed_checks[saved.identity] = replace(saved, room_id=room_id, path=path)
            self._reopened[room_id] = saved.identity, weakref.ref(room)
            return
        del self._closed_checks[saved.identity]
        self._lost_save = True

    def _finish_reopened(self, data: dict[str, object]) -> None:
        key = data.get("room")
        if not isinstance(key, str) or key not in self._reopened:
            return
        identity, reference = self._reopened.pop(key)
        room = reference()
        saved = self._closed_checks.pop(identity, None)
        if saved is not None and room is not None and self._lookup(key) is None:
            with suppress(AttributeError, RuntimeError, ValueError, OSError, TypeError, KeyError):
                checked = self._editor_save(saved, room)
                if checked is not None and checked.path == data.get("path"):
                    self._closed_checks[identity] = checked
                    return
        self._lost_save = True

    def _record_save(self, handle: str, binding: _Binding, digest: bytes) -> None:
        key, path = binding.room.room_id, binding.proof.current_path
        saved = _ClosedSave(binding.owner, key, path, binding.identity, digest)
        if not binding.owner.host:
            if (
                binding.identity not in self._closed_checks
                and len(self._closed_checks) >= _MAX_CLOSED_CHECKS
            ):
                self._lost_save = True
            else:
                self._closed_checks[binding.identity] = saved
        if self._released.get(handle) is binding:
            del self._released[handle]
        else:
            if len(self.closed_saves) >= _MAX_BINDINGS:
                del self.closed_saves[next(iter(self.closed_saves))]
            self.closed_saves[handle] = saved

    def _remember_closed(self, data: dict[str, object]) -> None:
        # Stock cleanup has removed the room from the provider. Compare
        # the last live contents before the source authority revokes the FD.
        for handle, binding in (*self.bindings.items(), *self._released.items()):
            room = binding.room
            path = binding.proof.current_path
            if (
                room.room_id != data.get("room")
                or path != data.get("path")
                or binding.proof.revoked
                or room._update_lock.locked()
                or self._lookup(room.room_id) is not None
                or not matching_identity(self.root, path, binding.identity)
            ):
                continue
            digest = _verified_save(room, binding.proof.descriptor)
            if digest is not None:
                self._record_save(handle, binding, digest)

    def event(self, schema_id: str, data: dict[str, object]) -> dict[str, object]:
        """Record room evidence synchronously without changing the event payload."""
        if schema_id == _EVENT_SCHEMA:
            if data.get("action") == "clean" and data.get("msg") == "Room deleted.":
                # Failure to prove a save must never delay revocation.
                with suppress(
                    AttributeError, RuntimeError, ValueError, OSError, TypeError, KeyError
                ):
                    self._finish_reopened(data)
                    self._remember_closed(data)
            self.authority.event(data)
            if data.get("action") == "initialize" and data.get("msg") == "Room initialized":
                self._restore_moved_path(data.get("room"), data.get("path"))
                self._watch_reopened(data.get("room"), data.get("path"))
            self._purge_revoked()
        return data

    async def observe(self, schema_id: str, data: dict[str, object], logger: object) -> None:
        """Keep pinned event delivery enabled; invalidation is synchronous."""
        _ = schema_id, data, logger

    def close(self) -> None:
        self.bindings.clear()
        self.closed_saves.clear()
        self._closed_checks.clear()
        self._reopened.clear()
        self._released.clear()
        self.revisions.prune(self.bindings)
        self.authority.close()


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
            if not editing and body.get("op") == "bind":
                self.set_header("X-Jupyter-Live-Saves", "1")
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
