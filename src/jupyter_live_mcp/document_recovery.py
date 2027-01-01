# Copyright (c) 2026 jlee-ax
"""Controller-owned, exact previously selected live-document read continuity."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import secrets
from dataclasses import dataclass, field
from functools import cache
from http import HTTPStatus
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Final, Literal, cast
from urllib.parse import urlsplit

import anyio
import httpx2
from anyio.to_thread import run_sync
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError

from jupyter_live_mcp import native_documents
from jupyter_live_mcp.document_profile import (
    DOCUMENT_CHILD_TOOL,
    DOCUMENT_GROUP_TOOL,
    DOCUMENT_OWNER_HEADER,
    DOCUMENT_PROFILE,
    DOCUMENT_RESTORE_TOOL,
    DOCUMENT_ROUTE,
    DocumentOwner,
    native_documents_enabled,
    new_document_owner,
    revoke_document_owner,
)
from jupyter_live_mcp.document_provenance import (
    matching_identity,
    open_notebook_identity,
    physical_id,
    valid_file_id,
)
from jupyter_live_mcp.kernel_identity import KernelBusyError
from jupyter_live_mcp.runtime_models import KernelInfo, SessionInfo, SessionRuntimeError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from ssl import SSLContext

    from mcp.types import ContentBlock, Tool

    from jupyter_live_mcp.backend import BackendConnection
    from jupyter_live_mcp.runtime import SessionManager

_EDIT_REPLY: Final = TypeAdapter(dict[str, JsonValue])
_MAX_BINDINGS: Final = 32
_MAX_REPLY: Final = 4 * 1024 * 1024
_DOCUMENT_DEADLINE: Final = 2.0
_OPEN_DEADLINE: Final = 15.0
_MAX_REQUEST: Final = 16 * 1024
_MAX_EDIT: Final = 512 * 1024
_MAX_PORT: Final = 65535
_READ_TOOLS: Final = frozenset({"read_notebook", "read_cell"})


class ExecutionSnapshotError(SessionRuntimeError):
    """The revision-only document request failed before kernel dispatch."""


class _DocumentRefusedError(SessionRuntimeError):
    """The adapter refused; a bind may already have allocated an unseen handle."""


class _Message(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True)


class _ExecutionSource(_Message):
    cell_id: str = Field(min_length=1, max_length=64, pattern=r"^[^\x00]+$")
    cell_index: int = Field(ge=0)
    source: str
    revision: str = Field(pattern=r"^[a-f0-9]{32}$")


def _check_source_reply(value: object, args: JsonValue) -> None:
    """Check the complete revision-only reply before the kernel can run."""
    reply = _EDIT_REPLY.validate_python(value, strict=True)
    if len(reply) == 1 and reply.get("conflict") is True:
        return
    snapshot = _ExecutionSource.model_validate(reply)
    index = args.get("cell_index") if isinstance(args, dict) else None
    # Mirror the adapter's UTF-8 budget before the private handoff.
    if (
        type(index) is not int
        or index != snapshot.cell_index
        or len(snapshot.source.encode()) > _MAX_EDIT
    ):
        message = "Unconfirmed execution source."
        raise ValueError(message)


class _Selection(_Message):
    name: str
    exists: bool
    path: str | None
    current: str | None
    kernel_id: str | None


class _SelectionGroup(_Message):
    entries: list[_Selection] = Field(min_length=2, max_length=_MAX_BINDINGS)


class _BindReply(_Message):
    handle: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")
    file_id: str
    path: str


class _Preview(_Message):
    path: str
    file_id: str
    total: int = Field(ge=0)
    table: str


class _ReadReply(_Message):
    path: str
    content: list[TextContent | ImageContent]


class _NotebookRead(_Message):
    notebook_name: str
    response_format: Literal["brief", "detailed"] = "brief"
    start_index: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=0)


class _CellRead(_Message):
    cell_index: int = Field(ge=0)
    include_outputs: bool = True
    notebook_name: str | None = None


@dataclass(slots=True)
class PreparedDocument:
    """Hold original explicit source identity across the upstream selection."""

    name: str
    path: str
    descriptor: int | None
    info: SessionInfo
    epoch: int
    owner: str = field(repr=False)

    def close(self) -> None:
        """Release original identity exactly once."""
        if self.descriptor is not None:
            fd, self.descriptor = self.descriptor, None
            os.close(fd)


@dataclass(slots=True)
class _BoundDocument:
    prepared: PreparedDocument
    reply: _BindReply
    combined: bool = False


@dataclass(frozen=True, slots=True)
class PendingRead:
    """Controller-local evidence for a single, already admitted read."""

    name: str
    args: dict[str, JsonValue] = field(repr=False)
    alias: str
    binding: _BoundDocument = field(repr=False)
    sequence: int
    epoch: int


@dataclass(frozen=True, slots=True)
class ManagerChange:
    """Withheld existing proof during one ordinary manager-changing operation."""

    operation: str
    sequence: int
    info: SessionInfo
    epoch: int
    owner: str = field(repr=False)
    bindings: Mapping[str, _BoundDocument] = field(repr=False)
    prior_current: str | None


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            msg = "Duplicate document response key"
            raise ValueError(msg)
        result[key] = value
    return result


def _reject_constant(_value: str) -> object:
    msg = "Nonfinite document response number"
    raise ValueError(msg)


def _failed_observation(action: JsonValue, *, editing: bool) -> SessionRuntimeError:
    if not editing:
        msg = "Document continuity is unverified; no repair or execution was attempted."
        return SessionRuntimeError(msg)
    # This route only reads source and issues a revision. The separate
    # insert-and-run route may already have modified the document.
    if action == "execute_cell":
        msg = (
            "This call did not send code to the kernel. Earlier edits may remain. "
            "Read the current cell with for_edit=true before deciding what to run."
        )
        return ExecutionSnapshotError(msg)
    msg = "Edit outcome is UNKNOWN. Inspect the live notebook before continuing."
    return SessionRuntimeError(msg)


def _bounded_document_json(raw: bytes) -> object:
    return cast(
        "object",
        json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        ),
    )


@cache
def _document_ssl_context() -> SSLContext:
    # HTTPX constructs the TLS configuration even for fixed HTTP loopback.
    # Share only the unchanged defaults, never a client, cookie or connection.
    return httpx2.create_ssl_context(trust_env=False)


def _private_client(
    url: str, token: str, deadline: float = _DOCUMENT_DEADLINE
) -> httpx2.AsyncClient:
    """One bounded fixed local document operation; no inherited proxy or retry."""
    return httpx2.AsyncClient(
        transport=httpx2.AsyncHTTPTransport(
            retries=0, trust_env=False, verify=_document_ssl_context()
        ),
        base_url=url,
        headers={"Authorization": f"token {token}"},
        timeout=httpx2.Timeout(deadline),
        trust_env=False,
        follow_redirects=False,
    )


def _observe_dispatch(
    client: httpx2.AsyncClient, before_send: Callable[[], None] | None
) -> httpx2.AsyncClient:
    if before_send is not None:
        # This private, single-use client cannot retry or follow redirects.
        # The hook runs after the request and capability header are constructed.
        async def dispatch(_request: httpx2.Request) -> None:
            before_send()

        client.event_hooks["request"].append(dispatch)
    return client


def _fixed_loopback(url: str) -> bool:
    try:
        port = urlsplit(url).port
    except ValueError:
        return False
    return (
        port is not None
        and 0 < port <= _MAX_PORT
        and url in {f"http://127.0.0.1:{port}", f"http://127.0.0.1:{port}/"}
    )


class _DocumentResponseError(ValueError):
    """Malformed private document result."""


def _validate_image(block: dict[str, object]) -> None:
    data, mime = block.get("data"), block.get("mimeType")
    if not isinstance(data, str) or mime not in {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/svg+xml",
        "image/webp",
    }:
        message = "Invalid document image."
        raise _DocumentResponseError(message)
    try:
        decoded = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        message = "Invalid document image encoding."
        raise _DocumentResponseError(message) from None
    if base64.b64encode(decoded).decode("ascii") != data:
        message = "Noncanonical document image encoding."
        raise _DocumentResponseError(message)


def _validate_content_block(block: object) -> None:
    if not isinstance(block, dict):
        message = "Malformed document content block."
        raise _DocumentResponseError(message)
    fields = cast("dict[str, object]", block)
    optional = {"annotations", "meta"}
    if any(fields.get(key) is not None for key in optional):
        message = "Unexpected document metadata."
        raise _DocumentResponseError(message)
    required = {"type", "text"} if fields.get("type") == "text" else {"type", "data", "mimeType"}
    if fields.get("type") not in {"text", "image"} or set(fields) - optional != required:
        message = "Unexpected document content block."
        raise _DocumentResponseError(message)
    if fields.get("type") == "text":
        if not isinstance(fields.get("text"), str):
            message = "Invalid document text."
            raise _DocumentResponseError(message)
    else:
        _validate_image(fields)


def _read_content(raw: object) -> _ReadReply:
    if not isinstance(raw, dict):
        message = "Unexpected document response envelope."
        raise _DocumentResponseError(message)
    fields = cast("dict[str, object]", raw)
    if set(fields) != {"path", "content"}:
        message = "Unexpected document response envelope."
        raise _DocumentResponseError(message)
    blocks = fields.get("content")
    if not isinstance(blocks, list):
        message = "Unexpected document content."
        raise _DocumentResponseError(message)
    for block in cast("list[object]", blocks):
        _validate_content_block(block)
    return _ReadReply.model_validate(fields)


class DocumentRecovery:
    """Keep read continuity scoped to the existing serialized selected owner."""

    def __init__(
        self, runtime: SessionManager, backend: BackendConnection, *, shared: bool = False
    ) -> None:
        """Use the controller's lifetime and actual backend, never a new owner."""
        self._shared: bool = shared
        self.native: bool = native_documents_enabled()
        self._host: tuple[Path, DocumentOwner] | None = None
        self._runtime: SessionManager = runtime
        self._backend: BackendConnection = backend
        self._bound: dict[str, _BoundDocument] = {}
        # After a successful restart a client may still release its aliases.
        # Names alone never grant a path, binding, revision or read authority.
        self._inactive: set[str] = set()
        self._current: str | None = None
        self._schemas: list[Tool] = []
        self._restored: set[str] = set()
        self._manager_epoch: int = 0
        self._pending_manager: ManagerChange | None = None

    @property
    def available(self) -> bool:
        """Report only the presence of a candidate bound read, not live proof."""
        owner, info = self._runtime.document_owner, self._runtime.info
        return bool(
            owner
            and info
            and any(
                binding.prepared.owner == owner and binding.prepared.info == info
                for binding in self._bound.values()
            )
        )

    @property
    def current_available(self) -> bool:
        """Require an exact selected alias before implicit restored operations."""
        return self._current is not None and self._current in self._bound

    @property
    def combined_available(self) -> bool:
        """Only the verified active room may advertise combined edits."""
        binding = self._bound.get(self._current) if self._current is not None else None
        return bool(binding and binding.combined and self._current_owner(binding.prepared))

    async def confirm_combined(self, alias: str) -> None:
        """Negotiate on the read-only owner route, including on explicit reselection."""
        binding = self._bound.get(alias)
        if binding is None or self._current != alias:
            return
        binding.combined = False
        if not self._current_owner(binding.prepared):
            return
        handle = binding.reply.handle
        try:
            observed = await self._request({"op": "combined_capabilities_v1", "handle": handle})
        except (RuntimeError, ValueError, OSError, McpError):
            # Older adapters refuse this optional query. Preserve the normal selection.
            return
        binding.combined = (
            self._bound.get(alias) is binding
            and self._current == alias
            and self._current_owner(binding.prepared)
            and observed
            == {
                "handle": handle,
                "path": binding.prepared.path,
                "file_id": binding.reply.file_id,
                "commands": ["replace_code_revision_v1", "publish_read_v1", "followup_guard_v1"],
            }
        )

    @staticmethod
    def unambiguous(alias: str) -> bool:
        """Match the pinned manager and FastMCP optional argument semantics."""
        return bool(alias) and alias.strip() != "null" and not alias.lstrip().startswith(("[", "{"))

    async def confirmed_target(self, alias: str, path: str) -> bool:
        """Confirm a fresh explicit selection even without a retained browser room."""
        info = self._runtime.info
        if not self.unambiguous(alias) or info is None or not self._backend.document_observer_ready:
            return False
        try:
            actual = await self._selection(alias)
        except (RuntimeError, ValueError, OSError, McpError):
            return False
        return (
            actual.exists
            and actual.current == alias
            and actual.path == path
            and actual.kernel_id == info.kernel_id
            and self._backend.ready
        )

    async def _restore_identity(self, binding: _BoundDocument) -> None:
        expected = binding.prepared
        verified = await self._request({"op": "inspect", "handle": binding.reply.handle})
        fd = expected.descriptor
        if (
            fd is None
            or not self._current_owner(expected, retired=True)
            or verified != {"path": expected.path, "file_id": binding.reply.file_id}
            or not matching_identity(
                Path(expected.info.project), expected.path, physical_id(os.fstat(fd))
            )
        ):
            message = "The selected document changed during recovery."
            raise SessionRuntimeError(message)

    async def restore(self, staged: BackendConnection) -> None:
        """Stage verified aliases without executing code or opening a notebook by path."""
        if not self._bound:
            return
        # A manager call may have withdrawn the current alias while other
        # verified rooms survived. Those names can be checked individually.
        # Keep _current empty so the controller requires explicit selection.
        if not staged.document_observer_ready or (
            self._current is not None and not self.current_available
        ):
            message = "The original current notebook cannot be established."
            raise SessionRuntimeError(message)
        # Reestablish the current alias last, independently inspecting each
        # original open descriptor and live server binding on both sides.
        for alias in sorted(self._bound, key=lambda key: key == self._current):
            binding = self._bound[alias]
            await self._restore_identity(binding)
            if self.native:
                continue
            prepared = binding.prepared
            response = await staged.call(
                DOCUMENT_RESTORE_TOOL,
                {"name": alias, "path": prepared.path, "kernel_id": prepared.info.kernel_id},
            )
            selected = _Selection.model_validate(response.structuredContent)
            if (
                response.isError
                or selected.name != alias
                or not self._selection_matches(prepared, selected)
            ):
                message = "Could not confirm restored notebook identity."
                raise SessionRuntimeError(message)
        for binding in self._bound.values():
            await self._restore_identity(binding)

    async def recheck_restoration(self) -> None:
        """Reinspect every room after generation verification, before publishing any tool."""
        for binding in self._bound.values():
            await self._restore_identity(binding)
        self._check_paths(set(self._bound))

    def _check_paths(self, names: set[str]) -> None:
        for name in names:
            binding = self._bound.get(name)
            if binding is not None:
                prepared = binding.prepared
                fd = prepared.descriptor
                if (
                    fd is not None
                    and prepared.owner == self._runtime.document_owner
                    and prepared.info == self._runtime.info
                    and matching_identity(
                        Path(prepared.info.project), prepared.path, physical_id(os.fstat(fd))
                    )
                ):
                    continue
            message = "A restored notebook is no longer the original file."
            raise SessionRuntimeError(message)

    @property
    def restored_intact(self) -> bool:
        """Detect loss of previously restored authority even after clear()."""
        return bool(self._restored) and self._restored.issubset(self._bound)

    def confirm_reselection(self) -> bool:
        """Scope recovery to the proof established by a fresh explicit selection."""
        self._restored = set(self._bound)
        return self.restored_intact

    async def check_restored_paths(self) -> None:
        """Fence implicit use of a replaced document after a transport swap."""
        for name in self._restored:
            binding = self._bound.get(name)
            if binding is None:
                message = "Restored notebook selection was withdrawn."
                raise SessionRuntimeError(message)
            reply = await self._request({"op": "inspect", "handle": binding.reply.handle})
            if reply != {"path": binding.prepared.path, "file_id": binding.reply.file_id}:
                message = "The restored notebook room changed."
                raise SessionRuntimeError(message)
        self._check_paths(self._restored)

    def adopt(self, staged: BackendConnection) -> None:
        """Commit the new epoch synchronously with the controller's transport swap."""
        self._backend = staged
        self._restored = set(self._bound)
        for binding in self._bound.values():
            binding.prepared.epoch = staged.epoch
        self.remember_tools()

    def remember_tools(self) -> None:
        """Retain only exact authenticated ordinary read schemas, not mutations."""
        self._schemas = [tool for tool in self._backend.tools if tool.name in _READ_TOOLS]

    def recovery_tools(self) -> list[Tool]:
        """Advertise only potential exact read recovery after transport loss."""
        return (
            list(self._schemas)
            if self.available
            and any(self._current_owner(x.prepared, retired=True) for x in self._bound.values())
            else []
        )

    async def _editing_binding(self, alias: JsonValue, *, named: bool = False) -> _BoundDocument:
        name = self._current if alias is None else alias
        binding = self._bound.get(name) if isinstance(name, str) else None
        if not binding or (not named and self._current != name):
            message = "Select the open live notebook explicitly with use_notebook before editing."
            raise SessionRuntimeError(message)
        prepared = binding.prepared
        selected = await self._selection(prepared.name)
        if not self._selection_matches(prepared, selected, named=named) or not await self._healthy(
            prepared
        ):
            message = "The selected notebook changed. Select it again before editing."
            raise SessionRuntimeError(message)
        return binding

    async def edit_request(
        self,
        action: str,
        alias: JsonValue,
        args: dict[str, JsonValue],
        *,
        preflight: Callable[[], Awaitable[None]] | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> dict[str, JsonValue]:
        """Require the original live selection, including its private path and lease."""
        # Ordinary non-execution tools can explicitly address another open
        # alias. Snapshots, revisions and publication require the active one.
        named = (
            self.native
            and isinstance(alias, str)
            and (
                action == "peers"
                or (
                    action == "ordinary"
                    and args.get("action")
                    in (
                        "overwrite_cell_source",
                        "edit_cell_source",
                        "clear_cell_output",
                        "move_cell",
                        "insert_cell",
                        "delete_cell",
                    )
                )
            )
        )
        binding = await self._editing_binding(alias, named=named)
        prepared = binding.prepared
        # These two actions consume revisions, without changing the notebook.
        # A final kernel check must follow the read-only document reply.
        snapshot = preflight is not None and action in {"execute_cell", "followup_guard_v1"}
        if not snapshot:
            await (preflight or self._runtime.ensure_generation)()
        if not self._current_owner(prepared) or not self._backend.ready:
            message = "The active notebook connection changed."
            raise SessionRuntimeError(message)
        body: dict[str, JsonValue] = {
            "op": action,
            "handle": binding.reply.handle,
            "path": prepared.path,
            "args": args,
        }
        reply = (
            await self._request(body, editing=True)
            if before_send is None
            else await self._request(body, editing=True, before_send=before_send)
        )
        data = _EDIT_REPLY.validate_python(reply, strict=True)
        if (
            self.native
            and action == "ordinary"
            and args.get("action") in ("execute_cell", "insert_execute_code_cell")
            and not any(key in data for key in ("error", "conflict", "storage"))
        ):
            self._confirm_snapshot(data, args.get("input"))
            await self._runtime.ensure_generation()
            if not self._current_owner(prepared) or self._current != prepared.name:
                message = "Execution selection changed. Nothing was sent to the kernel."
                raise SessionRuntimeError(message)
            data["alias"] = prepared.name
        if snapshot and not data.get("conflict"):
            if preflight is None or not await self._healthy(prepared):
                message = "The session changed before the execution snapshot was confirmed."
                raise SessionRuntimeError(message)
            await preflight()
            if not self._current_owner(prepared) or not self._backend.ready:
                message = "The active notebook connection changed."
                raise SessionRuntimeError(message)
        if action in {"execute_cell", "insert_execute_code_cell", "followup_guard_v1"}:
            data["alias"] = prepared.name
        return data

    @staticmethod
    def _confirm_snapshot(data: dict[str, JsonValue], request: JsonValue) -> None:
        snapshot = _ExecutionSource.model_validate(data)
        if (
            not isinstance(request, dict)
            or request.get("cell_index") not in (-1, snapshot.cell_index)
            or request.get("cell_source", snapshot.source) != snapshot.source
            or len(snapshot.source.encode()) > _MAX_EDIT
        ):
            message = "Unconfirmed execution source. Nothing was sent to the kernel."
            raise SessionRuntimeError(message)

    @staticmethod
    def rendered_output(raw: JsonValue) -> CallToolResult:
        """Return only checked text and image blocks from the published cell."""
        return CallToolResult(content=[*_read_content(raw).content])

    def _capability(self, info: SessionInfo, parent: str) -> str:
        # A scoped request also needs a live child lock. Older adapters will
        # reject the combined value instead of silently issuing unscoped handles.
        if not self._shared:
            return parent
        if self._host is None:
            path = Path(info.state_dir) / ("document-host-" + secrets.token_hex(12))
            path.mkdir(mode=0o700)
            try:
                self._host = path, new_document_owner(path)
            except BaseException:
                path.rmdir()
                raise
        path, owner = self._host
        return ".".join((parent, path.name.removeprefix("document-host-"), owner.capability))

    async def _request(
        self,
        body: dict[str, JsonValue],
        *,
        editing: bool = False,
        before_send: Callable[[], None] | None = None,
    ) -> object:
        if not editing or body.get("op") != "execute_cell":
            return await self._document_reply(body, editing=editing, before_send=before_send)
        # Only this source request is read-only with respect to the notebook.
        # Its revision can be consumed, but kernel dispatch is still separate.
        try:
            reply = await self._document_reply(body, editing=True, before_send=before_send)
            _check_source_reply(reply, body.get("args"))
        except (SessionRuntimeError, ValueError):
            raise _failed_observation(body.get("op"), editing=True) from None
        return reply

    async def _document_reply(
        self,
        body: dict[str, JsonValue],
        *,
        editing: bool = False,
        before_send: Callable[[], None] | None = None,
    ) -> object:
        info, owner = self._runtime.info, self._runtime.document_owner
        if (
            info is None
            or info.document_profile != DOCUMENT_PROFILE
            or not owner
            or not _fixed_loopback(info.url)
            or len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
            > (_MAX_EDIT if editing else _MAX_REQUEST)
        ):
            msg = "Document continuity is not available for this runtime."
            raise SessionRuntimeError(msg)
        try:
            # Absolute elapsed budget over the whole streamed response, not just
            # per-read idle timeout. Closing the client is part of cleanup.
            native_route = self.native and (
                editing or body.get("op") in ("open", "preview", "revoke", "capabilities")
            )
            deadline = _OPEN_DEADLINE if native_route else _DOCUMENT_DEADLINE
            route = "/native" if native_route else "/edits" if editing else ""
            client_context = (
                _private_client(info.url, self._runtime.token, deadline)
                if native_route
                else _private_client(info.url, self._runtime.token)
            )
            with anyio.fail_after(deadline):
                async with (
                    _observe_dispatch(client_context, before_send) as client,
                    client.stream(
                        "POST",
                        DOCUMENT_ROUTE + route,
                        json=body,
                        headers={
                            DOCUMENT_OWNER_HEADER: self._capability(info, owner),
                            "Accept-Encoding": "identity",
                        },
                    ) as response,
                ):
                    if response.status_code == HTTPStatus.CONFLICT:
                        msg = "The original live document could not be verified."
                        raise _DocumentRefusedError(msg)
                    if response.status_code != HTTPStatus.OK:
                        msg = "Document continuity response was not verified."
                        raise SessionRuntimeError(msg)
                    if (
                        response.headers.get("content-type", "").split(";")[0].strip().lower()
                        != "application/json"
                    ):
                        msg = "Unexpected document response format."
                        raise SessionRuntimeError(msg)
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        msg = "Unexpected document response encoding."
                        raise SessionRuntimeError(msg)
                    data = bytearray()
                    async for part in response.aiter_bytes():
                        if len(data) + len(part) > _MAX_REPLY:
                            msg = "Document result exceeds the supported read budget."
                            raise SessionRuntimeError(msg)
                        data.extend(part)
                if info != self._runtime.info or owner != self._runtime.document_owner:
                    msg = "Document owner changed during observation."
                    raise SessionRuntimeError(msg)
                return _bounded_document_json(bytes(data))
        except (httpx2.HTTPError, ValueError, TimeoutError):
            raise _failed_observation(body.get("op"), editing=editing) from None

    async def _discard(self, binding: _BoundDocument, *, report_history: bool = False) -> bool:
        # An uncertain handle is fenced by owner rotation. Native revocation
        # can also wait for a clean room's last disk check and loader teardown.
        binding.prepared.close()
        owner = binding.prepared.owner
        if self._runtime.document_owner != owner:
            return False
        confirmed = False
        history_unverified = False
        try:
            with (
                anyio.CancelScope(shield=True),
                anyio.move_on_after(_OPEN_DEADLINE if self.native else _DOCUMENT_DEADLINE),
            ):
                response = await self._request({"op": "revoke", "handle": binding.reply.handle})
                history_unverified = self.native and response == {
                    "revoked": True,
                    "history": "unverified",
                }
                confirmed = history_unverified or response == {"revoked": True}
        except SessionRuntimeError:
            pass
        if not confirmed and self._runtime.document_owner == owner:
            self.clear(rotate=True)
        if report_history and history_unverified:
            message = "Notebook released, but its stored change history could not be verified."
            raise SessionRuntimeError(message)
        return confirmed and self._runtime.document_owner == owner

    async def drop(self, name: str) -> None:
        """Revoke named recovery before an uncertain explicit use/unuse."""
        self._current = None
        binding = self._bound.pop(name, None)
        if binding is not None:
            _ = await self._discard(binding)

    def clear(self, *, rotate: bool = False, expected_owner: str | None = None) -> None:
        """Revoke all local/remote authority before owner/generation transitions."""
        pending = self._pending_manager
        self._pending_manager = None
        self._manager_epoch += 1
        bindings = tuple(self._bound.values()) + (
            () if pending is None else tuple(pending.bindings.values())
        )
        self._bound.clear()
        self._inactive.clear()
        self._restored.clear()
        self._current = None
        self._schemas = []
        for binding in bindings:
            binding.prepared.close()
        # One local capability transition, not N fallible server round trips.
        if self._shared:
            if self._host is not None:
                path, owner = self._host
                self._host = None
                try:
                    revoke_document_owner(path, owner)
                    path.rmdir()
                except (OSError, SessionRuntimeError):
                    if owner.descriptor is not None:
                        # No proof of retirement. Do not admit another child.
                        self._host = path, owner
                        raise
                    logging.getLogger(__name__).warning(
                        "Host document lock released. Left unexpected directory contents intact."
                    )
        elif expected_owner is None or self._runtime.document_owner == expected_owner:
            self._runtime.revoke_document_capability(rotate=rotate)

    def suspend_manager(self, name: str, args: dict[str, JsonValue]) -> ManagerChange | None:
        """Withhold possible affected aliases before forwarding an ordinary manager operation."""
        if self._pending_manager is not None:
            # Controller calls are serialized. An unexpected duplicate
            # admission invalidates the old local proof, not a new authority.
            self.clear(rotate=True, expected_owner=self._pending_manager.owner)
            return None
        self._manager_epoch += 1
        info, owner = self._runtime.info, self._runtime.document_owner
        if info is None or not owner or not self._bound:
            return None
        previous = self._current
        raw = args.get("notebook_name")
        # These pinned tools execute the active notebook. An extra alias
        # cannot select a different target or protect the wrong binding.
        if (
            name in {"execute_cell", "insert_execute_code_cell"}
            and raw is not None
            and raw != previous
        ):
            message = "Select the requested notebook before executing its cells."
            raise SessionRuntimeError(message)
        target = raw if isinstance(raw, str) else previous
        # Unuse/restart can affect the shared selected generation; execute_code
        # may use/borrow a current/default manager entry. Fence all candidates.
        affected = (
            set(self._bound)
            if name in {"unuse_notebook", "restart_notebook", "execute_code"} or target is None
            else {target}
        )
        candidates = {alias: self._bound.pop(alias) for alias in affected if alias in self._bound}
        self._current = None
        change = ManagerChange(
            name,
            self._manager_epoch,
            info,
            self._backend.epoch,
            owner,
            MappingProxyType(candidates),
            previous,
        )
        self._pending_manager = change
        return change

    def _manager_current(self, change: ManagerChange) -> bool:
        return (
            change.sequence == self._manager_epoch
            and self._backend.document_observer_ready
            and self._backend.epoch == change.epoch
            and self._runtime.document_owner == change.owner
            and self._runtime.info == change.info
        )

    @staticmethod
    def _binding_matches(
        binding: _BoundDocument, actual: _Selection, change: ManagerChange
    ) -> bool:
        expected = binding.prepared
        fd = expected.descriptor
        return (
            fd is not None
            and expected.owner == change.owner
            and expected.info == change.info
            and expected.epoch == change.epoch
            and actual.exists
            and actual.path == expected.path
            and actual.kernel_id == change.info.kernel_id
            and matching_identity(
                Path(change.info.project), expected.path, physical_id(os.fstat(fd))
            )
        )

    async def _inspect_manager(
        self,
        change: ManagerChange,
        retained: dict[str, _BoundDocument],
        invalid: dict[str, _BoundDocument],
        observed_current: set[str | None],
    ) -> None:
        """Inspect independently affected current/alias evidence without creating a binding."""
        bindings = {**self._bound, **change.bindings}
        group = await self._selection_group(list(bindings)) if len(bindings) > 1 else None
        for alias, binding in bindings.items():
            actual = group[alias] if group is not None else await self._selection(alias)
            observed_current.add(actual.current)
            if self._binding_matches(binding, actual, change):
                if alias in change.bindings:
                    retained[alias] = binding
            elif alias in self._bound:
                invalid[alias] = binding
                _ = self._bound.pop(alias, None)

    async def settle_manager(self, change: ManagerChange | None, *, tool_error: bool) -> None:
        """Restore only preexisting exact aliases after a typed healthy postcondition."""
        if change is None or self._pending_manager is not change:
            return
        # Consume exactly this ticket before any await. Cancellation, optional
        # cleanup error or a duplicate completion cannot settle it twice.
        self._pending_manager = None
        retained: dict[str, _BoundDocument] = {}
        invalid: dict[str, _BoundDocument] = {}
        observed_current: set[str | None] = set()
        try:
            if tool_error or not self._manager_current(change):
                return
            if await self._runtime.tracked_context() != change.info or not self._manager_current(
                change
            ):
                return
            await self._runtime.ensure_generation()
            await self._inspect_manager(change, retained, invalid, observed_current)
            await self._runtime.ensure_generation()
            observed_info = await self._runtime.tracked_context()
            if observed_info != change.info or not self._manager_current(change):
                retained.clear()
                return
            self._bound.update(retained)
            if change.operation == "unuse_notebook":
                self._restored.intersection_update(self._bound)
            current = next(iter(observed_current)) if len(observed_current) == 1 else None
            # A manager can implicitly select a surviving alias. Execution
            # and teardown cannot grant that alias new implicit authority.
            if change.operation != "use_notebook" and current != change.prior_current:
                current = None
            self._current = current if current and current in self._bound else None
        except (RuntimeError, OSError, ValueError, McpError):
            retained.clear()
        finally:
            # All unverified withheld descriptors are disposed even on loss,
            # cancellation or ambiguous ordinary result. No replay/rebind.
            with anyio.CancelScope(shield=True):
                for alias, binding in {**change.bindings, **invalid}.items():
                    if self._bound.get(alias) is not binding:
                        _ = await self._discard(binding)

    async def _preview(self, binding: _BoundDocument) -> _Preview:
        prepared = binding.prepared
        result = _Preview.model_validate(
            await self._request({"op": "preview", "handle": binding.reply.handle})
        )
        await self._runtime.ensure_generation()
        fd = prepared.descriptor
        if (
            fd is None
            or result.path != prepared.path
            or result.file_id != binding.reply.file_id
            or not await self._healthy(prepared)
            or not self._reply_matches(prepared, binding.reply, physical_id(os.fstat(fd)))
        ):
            message = "The selected document changed during activation."
            raise SessionRuntimeError(message)
        return result

    async def _acquire(
        self, prepared: PreparedDocument, before_send: Callable[[], None]
    ) -> tuple[_BoundDocument, _Preview]:
        reply = None
        attempted = success = False
        try:
            fd = prepared.descriptor
            if fd is None or not await self._healthy(prepared):
                message = "The selected notebook owner changed."
                raise SessionRuntimeError(message)
            device, inode = physical_id(os.fstat(fd))
            await self._runtime.ensure_generation()
            attempted = True
            reply = _BindReply.model_validate(
                await self._request(
                    {
                        "op": "open",
                        "path": prepared.path,
                        "device": device,
                        "inode": inode,
                        "kernel_id": prepared.info.kernel_id,
                        "generation": prepared.info.kernel_generation,
                    },
                    before_send=before_send,
                )
            )
            binding = _BoundDocument(prepared, reply)
            preview = await self._preview(binding)
        except _DocumentRefusedError:
            # An explicit rejection of the open itself grants no handle.
            # Preserve every unrelated alias. Ambiguous transport loss still
            # fences the whole owner, and a failed preview revokes its handle.
            attempted = False
            raise
        else:
            success = True
            return binding, preview
        finally:
            if not success:
                await self._failed_selection(prepared, reply, bind_attempted=attempted)

    async def verify_native(self) -> None:
        """Confirm the live server mode before accepting a saved selection."""
        if not self.native:
            return
        info = self._runtime.info
        message = (
            "The selected server does not confirm native notebook support. No notebook was created."
        )
        if info is None or not self._backend.document_observer_ready or not info.kernel_generation:
            raise SessionRuntimeError(message)
        try:
            capabilities = await self._request({"op": "capabilities"})
        except SessionRuntimeError as exc:
            raise SessionRuntimeError(message) from exc
        if capabilities != {
            "documents": "native-v1",
            "kernel_id": info.kernel_id,
            "generation": info.kernel_generation,
        }:
            raise SessionRuntimeError(message)

    async def select_document(
        self, name: str, path: str, *, create: bool, before_send: Callable[[], None]
    ) -> tuple[CallToolResult, bool]:
        """Activate only a verified original handle, committing selection after the preview."""
        info, owner = self._runtime.info, self._runtime.document_owner
        if (
            not self.native
            or not self.unambiguous(name)
            or info is None
            or not owner
            or not self._backend.document_observer_ready
            or info.document_profile != DOCUMENT_PROFILE
        ):
            message = "A verified local notebook name and document runtime are required."
            raise SessionRuntimeError(message)
        binding = self._bound.get(name)
        previous = None
        if binding is not None:
            original = binding.prepared.path
            if original != path:
                message = f"The path '{path}' is not the correct path for notebook '{name}'. "
                return native_documents.text_result(
                    message + f"Do you mean connect to '{original}'?"
                ), False
            if create:
                message = "Notebook path already exists. Use connect instead of create."
                raise SessionRuntimeError(message)
            preview = await self._preview(binding)
            previous = self._current
        else:
            if len(self._bound) >= _MAX_BINDINGS:
                message = "Release an open notebook before connecting another one."
                raise SessionRuntimeError(message)
            before_send()
            open_file = native_documents.create_document if create else open_notebook_identity
            try:
                fd = await run_sync(open_file, Path(info.project), path)
            except FileNotFoundError:
                if create:
                    raise
                message = f"'{path}' not found in jupyter server, "
                return native_documents.text_result(
                    message + "please check the notebook already exists."
                ), False
            prepared = PreparedDocument(name, path, fd, info, self._backend.epoch, owner)
            binding, preview = await self._acquire(prepared, before_send)
        self._inactive.discard(name)
        self._bound[name] = binding
        self._current = name
        self._manager_epoch += 1
        self.remember_tools()
        return native_documents.activation(
            name, info.kernel_id, previous, preview.total, preview.table
        ), True

    async def release_document(self, name: str) -> CallToolResult:
        """Release just this host's handle and retain the other verified aliases."""
        binding = self._bound.pop(name, None)
        if binding is None:
            if name in self._inactive:
                self._inactive.remove(name)
                message = f"Notebook '{name}' unused successfully."
                if not self._inactive and not self._bound:
                    message += " No notebooks remaining."
                return native_documents.text_result(message)
            return native_documents.disconnected(name, list(self._bound))
        self._manager_epoch += 1
        self._restored.discard(name)
        current = self._current == name
        if current:
            self._current = None
        if not await self._discard(binding, report_history=True):
            message = "Notebook release was not confirmed. Select the notebooks again."
            raise SessionRuntimeError(message)
        message = f"Notebook '{name}' unused successfully."
        if current:
            next_name = next(iter(self._bound), None)
            if next_name is None:
                message += " No notebooks remaining."
            else:
                _ = await self._preview(self._bound[next_name])
                self._current = next_name
                message += f" Current notebook switched to '{next_name}'."
        return native_documents.text_result(message)

    async def restart_kernel(
        self, name: str, before_send: Callable[[], None]
    ) -> CallToolResult | None:
        """Restart the already verified kernel once for an existing native alias."""
        binding = self._bound.get(name)
        if binding is None:
            return native_documents.disconnected(name, list(self._bound))
        info = binding.prepared.info
        if not self.native or not _fixed_loopback(info.url) or not valid_file_id(info.kernel_id):
            message = "The selected local kernel could not be established."
            raise SessionRuntimeError(message)
        _ = await self._preview(binding)
        async with _private_client(info.url, self._runtime.token, 30) as client:
            await self._runtime.ensure_generation()
            if not self._current_owner(binding.prepared):
                message = "The selected kernel changed. Restart was not sent."
                raise SessionRuntimeError(message)
            aliases = set(self._bound)
            before_send()
            response = await client.post(f"/api/kernels/{info.kernel_id}/restart")
            _ = response.raise_for_status()
            observed = KernelInfo.model_validate_json(response.content)
            if observed.id != info.kernel_id or observed.name != info.kernel_name:
                message = "Restart outcome is unknown. Verify the selected kernel."
                raise SessionRuntimeError(message)
            self._inactive = aliases
        return None

    def list_documents(self) -> CallToolResult:
        """Report this controller's own aliases, never the child notebook manager."""
        paths = {name: binding.prepared.path for name, binding in self._bound.items()}
        self._check_paths(set(paths))
        info = self._runtime.info
        if info is None:
            message = "No selected runtime is available."
            raise SessionRuntimeError(message)
        return native_documents.inventory(paths, self._current, info.kernel_id)

    async def live_read(
        self, name: str, args: dict[str, JsonValue], *, pending: PendingRead | None = None
    ) -> CallToolResult:
        """Read an already open room without changing the active alias."""
        alias, request = self._read_request(name, args)
        if alias is None:
            return native_documents.tool_error(name, "quote_from_bytes() expected bytes")
        binding = self._bound.get(alias)
        if binding is None:
            if name == "read_cell":
                return native_documents.tool_error(name, f"Notebook '{alias}' is not connected.")
            return native_documents.disconnected(alias, list(self._bound))
        try:
            return await self._verified_read(name, request, binding, retired=False, pending=pending)
        except _DocumentRefusedError:
            await self._withdraw_refused_read(alias, binding)
            raise

    async def prepare(self, name: str, path: str) -> PreparedDocument | None:
        """Capture physical identity before an explicit healthy notebook use."""
        info, owner = self._runtime.info, self._runtime.document_owner
        if (
            # The pinned manager routes an empty current name to "default".
            # FastMCP parses null, arrays and objects differently for optional
            # read_cell names than the required string accepted by use_notebook.
            not self.unambiguous(name)
            or info is None
            or info.document_profile != DOCUMENT_PROFILE
            or not owner
            or not self._backend.document_observer_ready
            or len(self._bound) >= _MAX_BINDINGS
        ):
            return None
        try:
            with anyio.CancelScope(shield=True):
                fd = await run_sync(open_notebook_identity, Path(info.project), path)
                return PreparedDocument(name, path, fd, info, self._backend.epoch, owner)
        except (OSError, RuntimeError, ValueError):
            # An unsupported original selection still uses the original
            # explicit healthy route. It cannot acquire recovery authority.
            return None

    async def _selection_group(self, names: list[str]) -> dict[str, _Selection] | None:
        # Fall back only on a child that never advertised the batch operation.
        # A missing, malformed or partial answer cannot re-enable an alias.
        if not any(tool.name == DOCUMENT_GROUP_TOOL for tool in self._backend.tools):
            return None
        actual = await self._backend.call(DOCUMENT_GROUP_TOOL, {"names": [*names]})
        if actual.isError or actual.structuredContent is None:
            message = "The selected notebooks could not be independently established."
            raise SessionRuntimeError(message)
        entries = _SelectionGroup.model_validate(actual.structuredContent).entries
        if [item.name for item in entries] != names or len({item.current for item in entries}) != 1:
            message = "The selection group does not match the requested notebooks."
            raise SessionRuntimeError(message)
        return {item.name: item for item in entries}

    async def _selection(self, name: str) -> _Selection:
        if self.native:
            binding = self._bound.get(name)
            return _Selection(
                name=name,
                exists=binding is not None,
                current=self._current,
                path=binding.prepared.path if binding else None,
                kernel_id=binding.prepared.info.kernel_id if binding else None,
            )
        actual = await self._backend.call(DOCUMENT_CHILD_TOOL, {"name": name})
        if actual.isError or actual.structuredContent is None:
            message = "The selected notebook could not be independently established."
            raise SessionRuntimeError(message)
        selected = _Selection.model_validate(actual.structuredContent)
        if selected.name != name:
            message = "The selected notebook identity does not match."
            raise SessionRuntimeError(message)
        return selected

    def _current_owner(self, prepared: PreparedDocument, *, retired: bool = False) -> bool:
        return (
            prepared.owner == self._runtime.document_owner
            and prepared.info == self._runtime.info
            and (
                self._backend.retired_failed_epoch(prepared.epoch)
                if retired
                else self._backend.document_observer_ready and self._backend.epoch == prepared.epoch
            )
        )

    async def _healthy(self, prepared: PreparedDocument) -> bool:
        if not self._current_owner(prepared):
            return False
        observed = await self._runtime.tracked_context()
        return observed == prepared.info and self._current_owner(prepared)

    @staticmethod
    def _selection_matches(
        prepared: PreparedDocument, selected: _Selection, *, named: bool = False
    ) -> bool:
        return (
            selected.exists
            and selected.name == prepared.name
            and (named or selected.current == prepared.name)
            and selected.path == prepared.path
            and selected.kernel_id == prepared.info.kernel_id
            and prepared.info.kernel_generation is not None
        )

    @staticmethod
    def _reply_matches(
        prepared: PreparedDocument, reply: _BindReply, identity: tuple[int, int]
    ) -> bool:
        return (
            reply.path == prepared.path
            and valid_file_id(reply.file_id)
            and matching_identity(Path(prepared.info.project), reply.path, identity)
        )

    async def _failed_selection(
        self, prepared: PreparedDocument, reply: _BindReply | None, *, bind_attempted: bool
    ) -> None:
        prepared.close()
        with anyio.CancelScope(shield=True):
            if reply is not None:
                _ = await self._discard(_BoundDocument(prepared, reply))
            elif bind_attempted and prepared.owner == self._runtime.document_owner:
                # A canceled/lost response may hide an allocated handle.
                # Fence that owner's whole bounded scope before reuse.
                self.clear(rotate=True, expected_owner=prepared.owner)

    def _existing_explicit(self, prepared: PreparedDocument) -> bool:
        existing = self._bound.get(prepared.name)
        if existing is None:
            return False
        if not self._current_owner(existing.prepared):
            _ = self._bound.pop(prepared.name, None)
            existing.prepared.close()
            self._current = None
            return False
        if existing.prepared.path != prepared.path:
            self._current = None
        return True

    async def _prepared_selection(self, prepared: PreparedDocument) -> tuple[int, int] | None:
        if prepared.descriptor is None or not await self._healthy(prepared):
            return None
        selected = await self._selection(prepared.name)
        if not self._selection_matches(prepared, selected):
            return None
        identity = physical_id(os.fstat(prepared.descriptor))
        if not matching_identity(Path(prepared.info.project), prepared.path, identity):
            return None
        return identity if self._current_owner(prepared) else None

    async def selected(self, prepared: PreparedDocument | None, *, tool_error: bool) -> None:
        """Commit recovery only after actual original selection and room evidence."""
        if prepared is None:
            return
        reply: _BindReply | None = None
        success = False
        bind_attempted = False
        try:
            if tool_error or self._existing_explicit(prepared):
                return
            identity = await self._prepared_selection(prepared)
            if identity is None:
                return
            info = prepared.info
            bind_attempted = True
            reply = _BindReply.model_validate(
                await self._request(
                    {
                        "op": "bind",
                        "path": prepared.path,
                        "device": identity[0],
                        "inode": identity[1],
                        "kernel_id": info.kernel_id,
                        "generation": info.kernel_generation,
                    },
                )
            )
            if not self._reply_matches(prepared, reply, identity):
                return
            await self._runtime.ensure_generation()
            if not await self._healthy(prepared):
                return
            self._bound[prepared.name] = _BoundDocument(prepared, reply)
            self._current = prepared.name
            self.remember_tools()
            success = True
        except (RuntimeError, OSError, ValueError, McpError):
            # Preserve the ordinary explicit result; no optional binding claim.
            pass
        finally:
            if not success:
                await self._failed_selection(prepared, reply, bind_attempted=bind_attempted)

    def _read_request(
        self, name: str, args: dict[str, JsonValue]
    ) -> tuple[str | None, dict[str, JsonValue]]:
        try:
            if name == "read_notebook":
                notebook = _NotebookRead.model_validate(args)
                return notebook.notebook_name, {
                    "op": name,
                    "name": notebook.notebook_name,
                    "response_format": notebook.response_format,
                    "start_index": notebook.start_index,
                    "limit": notebook.limit,
                }
            cell = _CellRead.model_validate(args)
        except ValidationError:
            message = "Invalid document read arguments."
            raise SessionRuntimeError(message) from None
        return (cell.notebook_name if cell.notebook_name is not None else self._current), {
            "op": name,
            "cell_index": cell.cell_index,
            "include_outputs": cell.include_outputs,
        }

    async def _read_owner(
        self, binding: _BoundDocument, pending: PendingRead | None, *, retired: bool
    ) -> bool:
        # An already admitted native read is independent of the execution
        # child. If it exits mid-response, retire exactly that epoch before
        # accepting the one response. Never issue the document request twice.
        if pending is not None and self._backend.failed_epoch(pending.epoch):
            if not self.native or pending.binding is not binding:
                return False
            if not self._backend.retired_failed_epoch(pending.epoch):
                with anyio.fail_after(15):
                    await self._backend.stop()
                    await self._runtime.ensure_generation()
                    if await self._runtime.tracked_context() != binding.prepared.info:
                        return False
            return self._same_read(pending)
        return self._current_owner(binding.prepared, retired=retired)

    async def _verified_read(
        self,
        name: str,
        request: dict[str, JsonValue],
        binding: _BoundDocument,
        *,
        retired: bool = True,
        pending: PendingRead | None = None,
    ) -> CallToolResult:
        prepared = binding.prepared
        fd = prepared.descriptor
        observed = await self._runtime.tracked_context()
        if (
            fd is None
            or observed != prepared.info
            or not await self._read_owner(binding, pending, retired=retired)
        ):
            message = "The original document owner or runtime changed."
            raise SessionRuntimeError(message)
        identity = physical_id(os.fstat(fd))
        await self._runtime.ensure_generation()
        if not await self._read_owner(binding, pending, retired=retired):
            message = "The original document owner or runtime changed."
            raise SessionRuntimeError(message)
        request["handle"] = binding.reply.handle
        reply = _read_content(await self._request(request))
        if not matching_identity(Path(prepared.info.project), reply.path, identity):
            message = "Document physical provenance changed during the read."
            raise SessionRuntimeError(message)
        await self._runtime.ensure_generation()
        observed = await self._runtime.tracked_context()
        if (
            observed != prepared.info
            or not await self._read_owner(binding, pending, retired=retired)
            or not matching_identity(Path(prepared.info.project), reply.path, identity)
        ):
            message = "The original document binding changed during the read."
            raise SessionRuntimeError(message)
        return self._format_response(name, reply.content)

    async def _withdraw_refused_read(self, alias: str, binding: _BoundDocument) -> None:
        with anyio.CancelScope(shield=True):
            if self._runtime.document_owner == binding.prepared.owner:
                _ = self._bound.pop(alias, None)
                if self._current == alias:
                    self._current = None
                _ = await self._discard(binding)
            else:
                self.clear(rotate=True, expected_owner=binding.prepared.owner)

    def capture_read(self, name: str, args: dict[str, JsonValue]) -> PendingRead | None:
        """Capture a strict original target without restricting ordinary upstream reads."""
        if name not in _READ_TOOLS or not self.available:
            return None
        try:
            alias, _ = self._read_request(name, args)
        except SessionRuntimeError:
            return None
        binding = self._bound.get(alias) if alias is not None else None
        if alias is None or binding is None or not self._current_owner(binding.prepared):
            return None
        # Every field in the two strict read schemas is a scalar.
        return PendingRead(
            name, args.copy(), alias, binding, self._manager_epoch, self._backend.epoch
        )

    def _same_read(self, read: PendingRead) -> bool:
        alias, _ = self._read_request(read.name, read.args)
        return (
            self._backend.retired_failed_epoch(read.epoch)
            and self._manager_epoch == read.sequence
            and alias == read.alias
            and self._bound.get(read.alias) is read.binding
            and self._current_owner(read.binding.prepared, retired=True)
        )

    async def finish_read(self, read: PendingRead) -> CallToolResult:
        """Use only the pre-loss selection, rechecked on both sides of the one read."""
        if self._same_read(read):
            answer = await self.read(read.name, read.args)
            if self._same_read(read):
                return answer
        message = "The original notebook selection changed during the read. Select it again."
        raise SessionRuntimeError(message)

    async def read(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        """Recover only a previously proved ordinary read under the existing lease."""
        if name not in _READ_TOOLS:
            message = "No automatic mutation or notebook reconnect was attempted."
            raise SessionRuntimeError(message)
        alias, request = self._read_request(name, args)
        binding = None if alias is None else self._bound.get(alias)
        if binding is None or alias is None:
            message = "No verified original document selection is available for this read."
            raise SessionRuntimeError(message)
        prepared = binding.prepared
        if not self._backend.retired_failed_epoch(prepared.epoch):
            if self._backend.failed_epoch(prepared.epoch):
                message = "The original failed backend has not fully retired."
                raise SessionRuntimeError(message)
            self.clear(rotate=True, expected_owner=prepared.owner)
            message = "The original document transport epoch changed."
            raise SessionRuntimeError(message)
        try:
            return await self._verified_read(name, request, binding)
        except KernelBusyError:
            # No new work or repair; later idle proof can restore a valid read.
            raise
        except _DocumentRefusedError:
            await self._withdraw_refused_read(alias, binding)
            raise
        except (ValidationError, OSError, ValueError):
            self.clear(rotate=True, expected_owner=prepared.owner)
            message = "Invalid or unverified document recovery response."
            raise SessionRuntimeError(message) from None
        except BaseException:
            # Cancellation/unknown transport result: fence locally, never retry
            # or touch an authority transferred to a different owner.
            self.clear(rotate=True, expected_owner=prepared.owner)
            raise

    @staticmethod
    def _format_response(name: str, content: list[TextContent | ImageContent]) -> CallToolResult:
        if name == "read_notebook":
            if len(content) != 1 or not isinstance(content[0], TextContent):
                message = "Unexpected verified notebook read result."
                raise SessionRuntimeError(message)
            structured: dict[str, object] | None = {"result": content[0].text}
        else:
            # Pinned upstream read_cell explicitly disables structured output;
            # preserve its normal text/image block response, not a new schema.
            structured = None
        blocks: list[ContentBlock] = [*content]
        return CallToolResult(content=blocks, structuredContent=structured)
