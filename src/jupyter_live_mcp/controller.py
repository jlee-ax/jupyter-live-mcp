# Copyright (c) 2026 jlee-ax
"""Enforce environment selection before forwarding notebook operations."""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

import anyio
import httpx2
from anyio.to_thread import run_sync
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import BaseModel, JsonValue, ValidationError

from jupyter_live_mcp import native_documents, notebook_contract
from jupyter_live_mcp._cell_completion import same_json_value
from jupyter_live_mcp.backend import BackendConnection, BackendTransportLostError, reply_tool
from jupyter_live_mcp.collaboration import (
    Collaboration,
    SnapshotGuard,
    revision_schema,
    supports_revisions,
)
from jupyter_live_mcp.document_profile import DOCUMENT_PROFILE
from jupyter_live_mcp.document_recovery import DocumentRecovery
from jupyter_live_mcp.environments import (
    connection_working_dir,
    create_environment,
    discover_environments,
    inspect_environment,
    install_dependencies,
)
from jupyter_live_mcp.execution_ledger import MAX_OUTPUT_BYTES, ExecutionLedger
from jupyter_live_mcp.kernel_identity import KernelBusyError
from jupyter_live_mcp.notebooks import create_notebook
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.schema_checks import SchemaChecks
from jupyter_live_mcp.session_registry import SessionLease
from jupyter_live_mcp.shared_sessions import QueuedJournal, Submission
from jupyter_live_mcp.tool_journal import ToolJournal, recorded_call, with_operation_id
from jupyter_live_mcp.tool_models import (
    AttachInput,
    CreateInput,
    EmptyInput,
    NotebookInput,
    ProjectInput,
    PythonInput,
    ReceiptListing,
    ReceiptLookup,
    StartInput,
    TrackedListInput,
    TrackedOperationInput,
    TrackedSavedInput,
    TrackedSubmitInput,
)
from jupyter_live_mcp.tool_notifications import ToolChangeNotifier
from jupyter_live_mcp.tracked_execution import TrackedExecutions

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Sequence

    from jupyter_live_mcp.document_recovery import PendingRead
    from jupyter_live_mcp.runtime import SessionManager
    from jupyter_live_mcp.runtime_models import SessionInfo

NOTEBOOK_TOOLS: Final = notebook_contract.NOTEBOOK_TOOLS
UNBOUND_TOOLS: Final = notebook_contract.UNBOUND_TOOLS
READ_ONLY_NOTEBOOK_TOOLS: Final = notebook_contract.READ_ONLY_NOTEBOOK_TOOLS

_FUSION: Final = "replace_execute_read_cell"
_PARTS: Final = frozenset({"overwrite_cell_source", "execute_cell", "read_cell"})
_MANAGER_TOOLS: Final = frozenset(
    {"unuse_notebook", "execute_cell", "insert_execute_code_cell", "execute_code"}
)


def _fusion_tool() -> Tool:
    return with_operation_id(
        Tool(
            name=_FUSION,
            description=(
                "Experimental. After read_cell(for_edit=true), replace, execute once, and "
                "read back that current code cell. Partial changes are possible. Inspect status, "
                "publication, execution and readback. Optional followup_code runs once as a "
                "separate kernel command only after successful publication and readback. The "
                "timeout applies to each execution. For large or compact outputs, "
                "readback.cells[0].outputs_from_execution means its outputs equal "
                "execution.outputs. If exceeds_receipt_limit is true, "
                "retain this response locally. Never retry an uncertain result."
            ),
            inputSchema={
                "type": "object",
                "additionalProperties": False,
                "required": ["cell_index", "cell_source", "expected_revision"],
                "properties": {
                    "cell_index": {"type": "integer", "minimum": 0},
                    "cell_source": {"type": "string"},
                    "followup_code": {"type": "string", "minLength": 1, "maxLength": 16384},
                    "compact_outputs": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "After verified success, keep identical outputs once. Resolve "
                            "readback.cells[0].outputs_from_execution from execution.outputs."
                        ),
                    },
                    "expected_revision": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                    "timeout": {"type": "integer", "minimum": 0, "maximum": 3600, "default": 0},
                },
            },
            annotations=ToolAnnotations(
                readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
            ),
        )
    )


def _share_readback(data: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Omit only a verified duplicate. Preserve the original kernel payload and source."""
    readback = data.get("readback")
    execution = data.get("execution")
    if not isinstance(readback, dict) or not isinstance(execution, dict):
        return data
    cells = readback.get("cells")
    if not isinstance(cells, list) or len(cells) != 1 or not isinstance(cells[0], dict):
        return data
    cell = cells[0]
    output = execution.get("outputs")
    if (
        not isinstance(output, list)
        or data.get("publication") != "OUTPUT_APPLIED"
        or cell.get("id") != data.get("cell_id")
        or type(execution.get("execution_count")) is not int
        or not same_json_value(cell.get("execution_count"), execution["execution_count"])
        or not same_json_value(cell.get("outputs"), output, signed_zero=True)
    ):
        return data
    observed = cell.copy()
    del observed["outputs"]
    observed["outputs_from_execution"] = True
    return {**data, "readback": {**readback, "cells": [observed]}}


def _fusion_result(data: dict[str, JsonValue], status: str) -> CallToolResult:
    data["status"] = status

    def pack(value: dict[str, JsonValue]) -> CallToolResult:
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
            structuredContent=value,
            isError=status != "OK",
        )

    reply = pack(data)
    # Only this new tool may use the optional reference. Never change an
    # existing notebook tool, the journal format, or the receipt byte limit.
    first = reply.content[0]
    if (
        isinstance(first, TextContent)
        and len(first.text) > MAX_OUTPUT_BYTES // 12
        and len(reply.model_dump_json(by_alias=True, exclude_none=True).encode()) > MAX_OUTPUT_BYTES
    ):
        compact = _share_readback(data)
        reply = pack(compact)
        if len(reply.model_dump_json(by_alias=True, exclude_none=True).encode()) > MAX_OUTPUT_BYTES:
            reply = pack({**compact, "exceeds_receipt_limit": True})
    return reply


def _execution_status(result: CallToolResult, data: dict[str, JsonValue]) -> str | None:
    answer: dict[str, JsonValue] = result.structuredContent or {}
    if result.isError and answer.get("status") == "EDIT_CONFLICT":
        data.update(executed=False, publication="UNSENT")
        return "EXECUTION_CONFLICT"
    execution = answer.get("execution")
    if answer.get("executed") is not True or not isinstance(execution, dict):
        return "EXECUTION_UNKNOWN"
    data.update(executed=True, execution=execution, publication=answer.get("publication"))
    if answer.get("storage") == "SAVE_UNVERIFIED":
        data["storage"] = "SAVE_UNVERIFIED"
        return "OUTPUT_UNVERIFIED"
    if result.isError or answer.get("publication") != "OUTPUT_APPLIED":
        return (
            "OUTPUT_CONFLICT"
            if answer.get("publication") == "OUTPUT_CONFLICT"
            else "OUTPUT_UNVERIFIED"
        )
    if answer.get("cell_id") != data["cell_id"]:
        return "OUTPUT_UNVERIFIED"
    return None


def _verify_readback(
    snapshot: dict[str, JsonValue],
    data: dict[str, JsonValue],
    edit: dict[str, JsonValue],
    *,
    current: bool,
) -> str:
    data["readback"] = snapshot
    cells = snapshot.get("cells")
    execution = data["execution"]
    if (
        not isinstance(execution, dict)
        or type(snapshot.get("cell_index")) is not int
        or snapshot.get("cell_index") != edit["cell_index"]
        or not isinstance(cells, list)
        or len(cells) != 1
        or not isinstance(cells[0], dict)
    ):
        return "READBACK_UNKNOWN"
    cell = cells[0]
    if (
        not current
        or cell.get("id") != data["cell_id"]
        or cell.get("source") != edit["cell_source"]
        or cell.get("cell_type") != "code"
        or not isinstance(execution.get("outputs"), list)
        or type(execution.get("execution_count")) is not int
        or not same_json_value(cell.get("execution_count"), execution["execution_count"])
        or not same_json_value(cell.get("outputs"), execution["outputs"])
    ):
        return "READBACK_MISMATCH"
    return "OK" if execution.get("status") == "ok" else "KERNEL_ERROR"


def _pending_result() -> dict[str, JsonValue]:
    return {"edit": "UNSENT", "executed": False, "publication": "UNSENT", "readback": None}


@dataclass(slots=True, repr=False)
class _CombinedCall:
    """Hold the arguments and last known outcome of one serialized request."""

    edit: dict[str, JsonValue]
    run: dict[str, JsonValue]
    run_schema: object
    current: Callable[[], bool]
    generation: Callable[[str], Awaitable[None]]
    recover: bool
    failure: str = "UNSENT"
    data: dict[str, JsonValue] = field(default_factory=_pending_result)

    async def ready(self, step: Literal["edit", "execute", "followup"]) -> None:
        """Verify selection and generation. Local dispatch can still be refused."""
        if not self.current():
            message = "Selection changed before dispatch."
            raise SessionRuntimeError(message)
        command = "overwrite_cell_source" if step == "edit" else "execute_cell"
        await self.generation(command)
        if not self.current():
            message = "Selection changed during validation."
            raise SessionRuntimeError(message)

    def guard(self, step: Literal["execute", "followup"]) -> SnapshotGuard:
        return SnapshotGuard(partial(self.ready, step), partial(self.sending, step))

    def sending(
        self,
        step: Literal["edit", "execute", "followup"],
        snapshot: dict[str, JsonValue] | None = None,
    ) -> None:
        """Only a request handed to HTTP or the SDK may have an unknown outcome."""
        if not self.current():
            message = "Selection changed at dispatch."
            raise SessionRuntimeError(message)
        if step == "edit":
            self.failure = "EDIT_UNKNOWN"
            self.data["edit"] = "UNKNOWN"
        elif step == "execute":
            if (
                not snapshot
                or snapshot.get("cell_id") != self.data["cell_id"]
                or type(snapshot.get("cell_index")) is not int
                or snapshot.get("cell_index") != self.edit["cell_index"]
                or snapshot.get("source") != self.edit["cell_source"]
                or not isinstance(revision := snapshot.get("revision"), str)
                or not re.fullmatch("[a-f0-9]{32}", revision)
            ):
                message = "The execution snapshot did not match the authorized edit."
                raise SessionRuntimeError(message)
            self.failure = "EXECUTION_UNKNOWN"
            self.data.update(executed=None, publication="UNKNOWN")
        else:
            self.failure = "FOLLOWUP_UNKNOWN"
            self.data["followup"] = {"status": self.failure}


MAX_RECONNECTIONS: Final = 3
MAX_OBSERVATION_FAILURES: Final = 3
RECONNECT_DELAYS: Final = (0.0, 0.5, 2.0, 5.0, 10.0)


def result(value: BaseModel | Sequence[BaseModel] | dict[str, JsonValue]) -> CallToolResult:
    """Serialize typed management results without credentials."""
    if isinstance(value, BaseModel):
        data = value.model_dump_json()
    elif isinstance(value, dict):
        data = json.dumps(value)
    else:
        data = "[" + ",".join(item.model_dump_json() for item in value) + "]"
    return CallToolResult(content=[TextContent(type="text", text=data)])


def management_tools(working_dir: Path | None = None) -> list[Tool]:
    """Publish only selection and lifecycle actions before Jupyter starts."""
    definitions = [
        (
            "discover_environments",
            "Find Python environments; then ask the user to select one.",
            ProjectInput,
            True,
        ),
        (
            "inspect_environment",
            "Check the user's selected Python and required packages.",
            PythonInput,
            True,
        ),
        (
            "create_environment",
            "Create a venv only when the user requests a new environment.",
            CreateInput,
            False,
        ),
        (
            "install_dependencies",
            "Install required Jupyter packages only after user authorization.",
            PythonInput,
            False,
        ),
        (
            "start_session",
            "Start Jupyter using the Python explicitly selected by the user.",
            StartInput,
            False,
        ),
        (
            "session_info",
            "Read the selected environment and nonsecret browser session details.",
            EmptyInput,
            True,
        ),
        (
            "list_preserved_sessions",
            "List readable saved sessions; this is not a liveness check.",
            EmptyInput,
            True,
        ),
        (
            "attach_session",
            "Select a saved state_dir, project and Python; reuse only its verified generation.",
            AttachInput,
            False,
        ),
        (
            "detach_session",
            "Release this controller without stopping Jupyter or its kernel.",
            EmptyInput,
            False,
        ),
        ("stop_session", "Stop this session only on explicit user request.", EmptyInput, False),
        (
            "recover_receipt_storage",
            (
                "Explicitly recover a detached local receipt database after an interrupted write; "
                "requires exclusive ownership, no server, token or code execution."
            ),
            TrackedListInput,
            False,
        ),
        (
            "submit_tracked_code",
            (
                "Opt in to tracked snippet execution in the selected idle verified kernel. "
                "Use a stable caller-generated UUID; never reuse it for different source. "
                "Outputs may be retained privately. This submits once, not a synchronous result."
            ),
            TrackedSubmitInput,
            False,
        ),
        (
            "read_execution_receipt",
            (
                "Read a private result in a managed session directory. Set kind=notebook for "
                "an operation_id supplied to a notebook tool. This is historical evidence, "
                "never a check of current data. Use kind=queued for queue_execution."
            ),
            ReceiptLookup,
            True,
        ),
        (
            "list_execution_receipts",
            "List local receipt summaries. Use kind=queued for queued code.",
            ReceiptListing,
            True,
        ),
        (
            "reconcile_execution",
            (
                "Reconcile one known queue request in the selected verified idle session. "
                "Never reruns code; UNKNOWN may include side effects."
            ),
            TrackedOperationInput,
            False,
        ),
        (
            "reconcile_saved_execution",
            (
                "Observe one persisted queue UID in an explicitly selected saved session, "
                "while idle or, in a supported managed runtime, even while busy, "
                "with a temporary exclusive lease. No notebook backend, "
                "new execution, restart or input reply. Terminal result may be consumed."
            ),
            TrackedSavedInput,
            False,
        ),
    ]
    tools: list[Tool] = []
    for name, description, model, readonly in definitions:
        schema = model.model_json_schema()
        if name in {"discover_environments", "start_session", "attach_session"}:
            schema["properties"]["project"]["default"] = str(working_dir or Path.cwd())
        tools.append(
            Tool(
                name=name,
                description=description,
                inputSchema=schema,
                annotations=ToolAnnotations(readOnlyHint=readonly, openWorldHint=False),
            )
        )
    return tools


class Controller:
    """Own selection and backend state; serialize lifecycle changes and tool calls."""

    def __init__(
        self,
        backend: BackendConnection,
        runtime: SessionManager,
        *,
        owner_lock: anyio.Lock | None = None,
    ) -> None:
        """Bind the backend and owned runtime to a serialized controller."""
        self.backend: BackendConnection = backend
        self.runtime: SessionManager = runtime
        self._fusion_checks: SchemaChecks | None = (
            SchemaChecks()
            if os.getenv("JLM_EXPERIMENT_CELL_FUSION") == "1" and type(self) is Controller
            else None
        )
        self._tracked: TrackedExecutions = TrackedExecutions(runtime)
        self._shared: bool = owner_lock is not None
        if (
            not self._shared
            and self._fusion_checks is not None
            and type(backend) is BackendConnection
        ):
            backend.prepare_private_results = True
        self._documents: DocumentRecovery = DocumentRecovery(runtime, backend, shared=self._shared)
        self._collaboration: Collaboration = Collaboration(
            self._documents, runtime, native=self._documents.native
        )
        self._lock: anyio.Lock = owner_lock or anyio.Lock()
        self._working_dir: Path = connection_working_dir.get() or Path.cwd()
        self._journal_warning: str | None = None
        self._receipt_recovery: str | None = None
        self._receipt_recovery_epoch: int | None = None
        # Runtime.attach obtains an owned saved record before the backend's
        # final generation verification. Discovery must not advertise a
        # merely provisional notebook surface during that await.
        self._selection_confirmed: bool = False
        self._automatic: bool = False
        self._restart_proof: tuple[int, SessionInfo, str] | None = None
        self._closing: bool = False
        self._restoration: str = "disabled"
        self._unbound: bool = False
        self._restored_authority: bool = False
        self._inflight_reads: int = 0
        self._recovered_replies: int = 0
        self._reconnections: int = 0
        self._consecutive_losses: int = 0
        self.tool_changes: ToolChangeNotifier = ToolChangeNotifier()

    async def supervise_backend(self) -> None:
        """Retire failed transports and observe known receipts without a manual repair tool."""
        last = 0
        while True:
            epoch = await self.backend.wait_loss(last)
            last = epoch
            # Failure is already fenced. Advertise the actual surface change
            # independently of the operation/drain lock and receipt observer.
            if self.backend.failed_epoch(epoch):
                self.tool_changes.observe()
            async with self._lock:
                if not self.backend.failed_epoch(epoch):
                    continue
                self._receipt_recovery_epoch = epoch
                self._receipt_recovery = "retiring"
                if self._automatic and self._selection_confirmed:
                    self._restoration = "pending"
                await self.backend.stop()
                # A failed epoch is not eligible for document reads until
                # every admitted backend waiter and child have retired.
                self.tool_changes.observe()
                info = self.runtime.info
                if info is None:
                    self._receipt_recovery = None
                    continue
            # Only poll while known submitted operations remain, never while idle.
            await self._recover_receipts(epoch, info)
            if self._automatic:
                await self._recover_transport(epoch, info)

    async def _recover_receipts(self, epoch: int, info: SessionInfo) -> None:
        # Re-read the ledger on each pass. A consuming GET is preceded by a
        # durable RECONCILING claim, which can only settle as UNKNOWN on loss.
        delay = 0.5
        failures = 0
        while not self._closing:
            pending = await self._observe_failed_epoch(epoch, info)
            if pending is False:
                return
            failures = failures + 1 if pending is None else 0
            if failures >= MAX_OBSERVATION_FAILURES:
                return
            with anyio.move_on_after(delay):
                _ = await self.backend.wait_loss(epoch)
            delay = min(15.0, delay * 2)

    async def _recover_transport(self, epoch: int, info: SessionInfo) -> None:
        """Bound recovery per loss and per lease. Release ownership between probes."""
        for index, delay in enumerate(RECONNECT_DELAYS, start=1):
            if delay:
                await anyio.sleep(delay)
            async with self._lock:
                if (
                    self._closing
                    or not self._automatic
                    or not self._selection_confirmed
                    or self.runtime.info != info
                    or not self.backend.retired_failed_epoch(epoch)
                ):
                    return
                self._restoration = "verifying"
                try:
                    with anyio.fail_after(35):
                        await self._stage_transport(info)
                except KernelBusyError:
                    self._restoration = (
                        "idle_wait_exhausted"
                        if index == len(RECONNECT_DELAYS)
                        else "waiting_for_idle"
                    )
                    continue
                except Exception:  # noqa: BLE001 - never expose child exceptions or cancel owner
                    self._restoration = "unverified"
                finally:
                    self.tool_changes.observe()
                return

    async def _check_reconnect_generation(self, restarted: str | None) -> None:
        if restarted is None:
            await self.runtime.ensure_generation()
        elif await self.runtime.generation() != restarted:
            message = "Restarted kernel changed before handoff."
            raise SessionRuntimeError(message)

    async def _stage_transport(self, info: SessionInfo) -> None:
        """Adopt only a fresh transport after both sides of the handoff verify."""
        if (
            self._consecutive_losses >= MAX_RECONNECTIONS
            or await self.runtime.tracked_context() != info
        ):
            message = "Session recovery limit or identity mismatch."
            raise SessionRuntimeError(message)
        proof = self._restart_proof
        restarted = proof[2] if proof and proof[:2] == (self.backend.epoch, info) else None
        await self._check_reconnect_generation(restarted)
        env = await run_sync(inspect_environment, Path(info.python))
        if not env.ready or env.fingerprint != info.environment_fingerprint:
            message = "Selected Python environment provenance changed."
            raise SessionRuntimeError(message)
        staged = self.backend.successor()
        try:
            staged.select_document_observer(
                info,
                enabled=bool(
                    self.runtime.document_owner and info.document_profile == DOCUMENT_PROFILE
                ),
            )
            await staged.start(info, self.runtime.token)
            await self._documents.restore(staged)
            if restarted is not None:
                # Consume before sending the one interpreter probe, even on
                # busy, cancellation or a second transport failure.
                self._restart_proof = None
                await self._check_reconnect_generation(restarted)
                await self._verify_kernel(staged)
            await self._check_reconnect_generation(restarted)
            if (
                await self.runtime.tracked_context() != info
                or self._closing
                or not staged.document_observer_ready
                or not any(tool.name in NOTEBOOK_TOOLS for tool in staged.tools)
            ):
                message = "The selected runtime changed during transport recovery."
                raise SessionRuntimeError(message)
            await self._documents.recheck_restoration()
            if self._closing or not staged.document_observer_ready or self.runtime.info != info:
                message = "The staged backend closed during handoff."
                raise SessionRuntimeError(message)
            if restarted is not None:
                _ = self.runtime.record_verified(restarted, env)
            self._documents.adopt(staged)
            # Only explicit reselection can lift an existing fence. A new
            # worker may report a surviving, previously non-current alias.
            self._unbound = self._unbound or not self._documents.current_available
            self._restored_authority = not self._unbound
            self.backend = staged
            self._reconnections += 1
            self._consecutive_losses += 1
            self._restoration = "selection_required" if self._unbound else "restored"
        finally:
            if self.backend is not staged:
                with anyio.CancelScope(shield=True):
                    await staged.stop()

    def _set_reconnect(self, request: StartInput) -> None:
        if request.auto_reconnect and not self.backend.document_observer_ready:
            message = "Automatic reconnection requires the verified document adapter."
            raise SessionRuntimeError(message)
        self._automatic = request.auto_reconnect
        self._restoration = "armed" if self._automatic else "disabled"

    def _confirm(self, request: StartInput) -> None:
        self._set_reconnect(request)
        self._collaboration.active = False
        self._restart_proof = None
        self._receipt_recovery = None
        self._receipt_recovery_epoch = None
        self._selection_confirmed = True
        self._inflight_reads = 0
        self._recovered_replies = 0
        self._reconnections = 0
        self._consecutive_losses = 0
        self._unbound = False
        self._restored_authority = False

    def _withdraw_lost_selection(self) -> bool:
        # A failed verification, restart or optional cleanup may revoke every
        # document. An empty proof set must not silently permit implicit writes.
        if not self._restored_authority or self._documents.restored_intact:
            return False
        self._restored_authority = False
        self._unbound = True
        self._restoration = "selection_required"
        return True

    def _observing(self, epoch: int, info: SessionInfo) -> bool:
        return not self._closing and self.backend.failed_epoch(epoch) and self.runtime.info == info

    async def _observe_failed_epoch(self, epoch: int, info: SessionInfo) -> bool | None:
        """Process one bounded pass; release the controller lock between operations."""
        try:
            async with self._lock:
                if not self._observing(epoch, info):
                    return False
                pending = await self._tracked.recoverable()
            keep = False
            for operation in pending:
                async with self._lock:
                    if not self._observing(epoch, info):
                        return False
                    record = await self._tracked.reconcile_owned_pending(operation)
                    keep = keep or record.state == "SUBMITTED"
                    if keep:
                        self._receipt_recovery = "observing_submitted_receipts"
            async with self._lock:
                if not self._observing(epoch, info):
                    return False
                if not keep:
                    self._receipt_recovery = "no_submitted_receipts"
                return keep
        except (SessionRuntimeError, OSError, TimeoutError, ValidationError):
            async with self._lock:
                # Preserve exact ledger state and selected owner. No replay/create.
                if self._observing(epoch, info):
                    self._receipt_recovery = "observation_unverified"
                    return None
            return False

    def _notebook_ready(self) -> bool:
        info = self.runtime.info
        return (
            self._selection_confirmed
            and self.backend.ready
            and info is not None
            and info.kernel_generation is not None
            and info.environment_fingerprint is not None
        )

    def can_queue(self) -> bool:
        """Use the current host inventory for both discovery and admission."""
        return (
            self._shared
            and self._notebook_ready()
            and any(tool.name == "execute_code" for tool in self.backend.tools)
        )

    def _require_activation(self) -> None:
        # Creation contacts Contents before our normal backend dispatch fence.
        if not self._notebook_ready() or not any(
            tool.name == "use_notebook" for tool in self.backend.tools
        ):
            message = "Notebook activation is unavailable. No notebook was created."
            raise SessionRuntimeError(message)

    def _fusion_available(self) -> bool:
        return (
            self._fusion_checks is not None
            and not self._shared
            and not self._closing
            and self._notebook_ready()
            and not self._unbound
            and not self.backend.transport_lost
            and self._documents.current_available
            and self._documents.available
            and self._documents.combined_available
            and supports_revisions(self.backend)
            and {tool.name for tool in self.backend.tools} >= _PARTS
        )

    def tools(self) -> list[Tool]:
        """Expose notebook operations only after a confirmed selection and live backend."""
        tools = management_tools(self._working_dir)
        if self._notebook_ready():
            allowed = UNBOUND_TOOLS if self._unbound else NOTEBOOK_TOOLS
            supported = supports_revisions(self.backend)
            for tool in self.backend.tools:
                if tool.name in allowed:
                    public = with_operation_id(tool)
                    tools.append(revision_schema(public) if supported else public)
            if self._fusion_available():
                tools.append(_fusion_tool())
        elif (
            self._selection_confirmed
            and self.runtime.info is not None
            and self.backend.transport_lost
        ):
            tools.extend(with_operation_id(tool) for tool in self._documents.recovery_tools())
        return tools

    async def call(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        """Serialize shared operations and settle any inventory-changing result."""
        if name in {"read_execution_receipt", "list_execution_receipts"} and args.get("kind") in (
            "notebook",
            "queued",
        ):
            # This read-only snapshot must remain available while a kernel is busy.
            return await self._execution(name, args)
        explicit = name in {"start_session", "attach_session", "detach_session", "stop_session"}
        admission = self.backend, self.backend.epoch, self.runtime.info
        settle = explicit
        watermark = 0
        try:
            async with self._lock:
                unbound = self._unbound
                combined = self._fusion_available()
                before = self.tool_changes.watermark
                try:
                    if name in NOTEBOOK_TOOLS | {
                        _FUSION,
                        "submit_tracked_code",
                        "reconcile_execution",
                    } and (admission != (self.backend, self.backend.epoch, self.runtime.info)):
                        message = "Transport changed while queued. No operation was sent."
                        raise SessionRuntimeError(message)
                    return await self._dispatch(name, args)
                finally:
                    if (
                        self._withdraw_lost_selection()
                        or unbound != self._unbound
                        or combined != self._fusion_available()
                        # tools/list may have seen the binding withheld during dispatch.
                        # Reconcile the last published list even if both endpoints agree.
                        or (combined and name in _MANAGER_TOOLS)
                        or explicit
                        or (
                            name in {"read_notebook", "read_cell", _FUSION}
                            and self.backend.transport_lost
                        )
                        or name in {"use_notebook", "restart_notebook"}
                    ):
                        self.tool_changes.observe()
                        watermark = self.tool_changes.watermark
                        settle = explicit or watermark > before
        finally:
            if settle:
                # No owner-lock hold while the exact recorded watermark drains.
                await self.tool_changes.drain_through(watermark)

    def _path(self, value: str, *, expand_user: bool = False) -> Path:
        path = Path(value)
        if expand_user:
            path = path.expanduser()
        return self._working_dir / path

    async def _dispatch(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        if name in {"discover_environments", "start_session", "attach_session"}:
            args = {"project": str(self._working_dir), **args}
        if name in {
            "discover_environments",
            "inspect_environment",
            "create_environment",
            "install_dependencies",
        }:
            return await self._environment(name, args)
        if name in {"start_session", "attach_session"} and args.get("shared") is True:
            message = "Shared sessions require serve --persistent and a detached host."
            raise SessionRuntimeError(message)
        match name:
            case "start_session":
                return await self._start(StartInput.model_validate(args))
            case "list_preserved_sessions" | "attach_session" | "detach_session":
                return await self._continuity(name, args)
            case "session_info":
                _ = EmptyInput.model_validate(args)
                return self._session_info()
            case "stop_session":
                _ = EmptyInput.model_validate(args)
                # This explicit request already owns the controller lock.
                # Once admitted, caller cancellation must not strand a closing
                # backend or release the cooperative owner before cleanup.
                with anyio.CancelScope(shield=True):
                    self._selection_confirmed = False
                    try:
                        self._documents.clear()
                    finally:
                        await self.backend.stop()
                        await self.runtime.stop()
                return result({"status": "stopped"})
            case _:
                operation = (
                    self._execution
                    if name
                    in {
                        "submit_tracked_code",
                        "read_execution_receipt",
                        "list_execution_receipts",
                        "reconcile_execution",
                        "reconcile_saved_execution",
                        "recover_receipt_storage",
                    }
                    else self._admit_notebook
                )
                return await operation(name, args)

    def _session_info(self) -> CallToolResult:
        info = self.runtime.info
        response = result(info if info is not None else {"status": "selection_required"})
        if info is not None and self.backend.transport_lost:
            current = self._receipt_recovery_epoch
            recovery = (
                self._receipt_recovery
                if current is not None and self.backend.failed_epoch(current)
                else None
            )
            response.structuredContent = {
                "backend_transport": "lost",
                "receipt_recovery": recovery or "pending",
                "notebook_rebind": "not_automatic",
                "document_read_continuity": (
                    "bound_pending_verification"
                    if self._selection_confirmed and self._documents.recovery_tools()
                    else "retiring"
                    if self._selection_confirmed and self._documents.available
                    else "unavailable"
                ),
            }
        if info is not None and self._automatic:
            response.structuredContent = {
                **(response.structuredContent or {}),
                "backend_transport": "ready" if self._notebook_ready() else "lost",
                "notebook_rebind": self._restoration,
                "transport_reconnections": self._reconnections,
            }
            if self._receipt_recovery == "observation_unverified":
                response.structuredContent["receipt_recovery"] = self._receipt_recovery
        if info is not None and (
            self._restoration == "restart_unverified"
            or (self._documents.native and self._restoration == "selection_required")
        ):
            response.structuredContent = {
                **(response.structuredContent or {}),
                "notebook_rebind": self._restoration,
            }
        if info is not None and self._inflight_reads:
            response.structuredContent = {
                **(response.structuredContent or {}),
                "in_flight_reads_recovered": self._inflight_reads,
            }
        if info is not None and self._recovered_replies:
            response.structuredContent = {
                **(response.structuredContent or {}),
                "in_flight_replies_recovered": self._recovered_replies,
            }
        if info is not None and self._journal_warning:
            response.structuredContent = {
                **(response.structuredContent or {}),
                "notebook_journal": self._journal_warning,
            }
        return response

    def _forwarded_args(self, args: dict[str, JsonValue]) -> dict[str, JsonValue]:
        # JSON Schema treats integral numbers such as 1.0 as integers.
        # Keep the caller's exact request for the journal. Only normalize
        # the copy used for the live selection and the dispatched operation.
        forwarded = args.copy()
        if self._documents.native:
            for field in (
                "cell_index",
                "source_index",
                "target_index",
                "start_index",
                "limit",
                "timeout",
                "progress_interval",
            ):
                value = forwarded.get(field)
                if isinstance(value, float) and value.is_integer():
                    forwarded[field] = int(value)
        return forwarded

    async def _admit_notebook(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        # Capture before any journal or generation await. Both can outlive
        # the original backend even when it was healthy at admission.
        if name in {"read_cell", "read_notebook"} and args.get("for_edit") is False:
            args = args.copy()
            del args["for_edit"]
        read = None
        if (
            name in {"read_cell", "read_notebook"}
            and "for_edit" not in args
            and "expected_revision" not in args
            and self._selection_confirmed
            and not self._unbound
        ):
            args = args.copy()
            forwarded = self._forwarded_args(args)
            _ = forwarded.pop("operation_id", None)
            read = self._documents.capture_read(name, forwarded)
        dispatch = partial(
            self._live_call, read=read, recover=self._automatic or "operation_id" in args
        )
        if name == _FUSION:
            checks = self._fusion_checks
            if checks is None or not self._fusion_available():
                message = "Select a verified direct live notebook. No request was sent."
                raise SessionRuntimeError(message)
            if (
                checks.input_error(_fusion_tool().inputSchema, args)
                or type(args["cell_index"]) is not int
                or type(args.get("timeout", 0)) is not int
            ):
                message = "Invalid combined request. No operation was sent."
                raise SessionRuntimeError(message)
            dispatch = partial(self._fusion, recover=self._automatic or "operation_id" in args)
        if name in NOTEBOOK_TOOLS | {_FUSION} and "operation_id" in args:
            if self._journal_warning:
                info = await self.runtime.tracked_context()
                await self._recover_journal(info)
                if self._journal_warning:
                    message = "The notebook journal is unavailable. No operation was sent."
                    raise SessionRuntimeError(message)
            return await recorded_call(self.runtime, dispatch, name, args, self._write_failed)
        return await dispatch(name, args)

    def _fusion_inputs(
        self, args: dict[str, JsonValue], checks: SchemaChecks, *, recover: bool
    ) -> _CombinedCall:
        admission = self.backend, self.backend.epoch, self.runtime.info, self.runtime.document_owner

        def current() -> bool:
            return self._fusion_available() and admission == (
                self.backend,
                self.backend.epoch,
                self.runtime.info,
                self.runtime.document_owner,
            )

        index, source = args["cell_index"], args["cell_source"]
        edit = {
            "cell_index": index,
            "cell_source": source,
            "expected_revision": args["expected_revision"],
        }
        run = {
            "cell_index": index,
            "stream": False,
            "timeout": args.get("timeout", 0),
            "expected_revision": args["expected_revision"],
        }
        read = {"cell_index": index, "for_edit": True, "include_outputs": True}
        schemas = {
            tool.name: revision_schema(with_operation_id(tool)).inputSchema
            for tool in self.backend.tools
            if tool.name in _PARTS
        }
        for target, payload in (
            ("overwrite_cell_source", edit),
            ("execute_cell", run),
            ("read_cell", read),
        ):
            if checks.input_error(schemas[target], payload):
                message = "Component validation failed. No operation was sent."
                raise SessionRuntimeError(message)
        return _CombinedCall(
            edit, run, schemas["execute_cell"], current, self._combined_generation, recover
        )

    async def _combined_generation(self, name: str) -> None:
        """Fence replacement during the awaited inspection of restored paths."""
        await self._ensure_notebook_generation(name)
        if self._reconnections:
            # Recovered bindings require real room inspection. Do not carry
            # the generation observed before that wait across a kernel send.
            await self._check_generation()

    @contextmanager
    def _combined_reply(self, call: _CombinedCall) -> Generator[None]:
        scope = reply_tool.set("execute_cell" if call.recover else None)
        before = self.backend.recovered_replies
        try:
            yield
        finally:
            reply_tool.reset(scope)
        if self.backend.recovered_replies > before:
            self._recovered_replies += 1

    async def _combined_edit(self, call: _CombinedCall, checks: SchemaChecks) -> str | None:
        self._collaboration.active = True
        if not call.current():
            return call.failure
        changed = await self._documents.edit_request(
            "replace_code_revision_v1",
            None,
            call.edit,
            preflight=partial(call.ready, "edit"),
            before_send=partial(call.sending, "edit"),
        )
        if changed.get("conflict"):
            call.data["edit"] = "REJECTED"
            return "EDIT_CONFLICT"
        if (
            type(changed.get("cell_index")) is not int
            or changed.get("cell_index") != call.edit["cell_index"]
            or not isinstance(changed.get("cell_id"), str)
        ):
            return call.failure
        call.data.update(edit="APPLIED", cell_id=changed["cell_id"])
        call.failure = "EXECUTION_UNSENT"
        if changed.get("storage") == "SAVE_UNVERIFIED":
            call.data["storage"] = "SAVE_UNVERIFIED"
            return call.failure
        call.run["expected_revision"] = changed.get("revision")
        if not call.current() or checks.input_error(call.run_schema, call.run):
            return call.failure
        return None

    async def _combined_execute(self, call: _CombinedCall) -> str:
        # A peer can intervene after editing. Check the new revision and wait
        # for the immutable snapshot before the last kernel generation probe.
        if not call.current():
            return call.failure
        with self._combined_reply(call):
            result = await self._collaboration.dispatch(
                self.backend,
                "execute_cell",
                call.run,
                guard=call.guard("execute"),
            )
        if result is None:
            return call.failure
        if (problem := _execution_status(result, call.data)) is not None:
            return problem
        call.failure = "READBACK_UNKNOWN"
        answer: dict[str, JsonValue] = result.structuredContent or {}
        snapshot = answer.get("readback")
        if not isinstance(snapshot, dict):
            return call.failure
        return _verify_readback(snapshot, call.data, call.edit, current=call.current())

    async def _combined_followup(self, call: _CombinedCall, source: str) -> str:
        snapshot = call.data["readback"]
        if not isinstance(snapshot, dict):
            return "READBACK_UNKNOWN"
        # The guard consumes this revision. Do not offer a spent token for editing.
        call.data["readback"] = {k: v for k, v in snapshot.items() if k != "revision"}
        call.failure = "FOLLOWUP_UNSENT"
        call.data["followup"] = {"status": call.failure}
        timeout = call.run.get("timeout")
        seconds = timeout if isinstance(timeout, int) and timeout else 120
        with self._combined_reply(call):
            follow = await self._collaboration.guarded_followup(
                self.backend, snapshot, source, seconds, guard=call.guard("followup")
            )
        call.data["followup"] = follow
        return str(follow["status"])

    async def _fusion(
        self, name: str, args: dict[str, JsonValue], *, recover: bool
    ) -> CallToolResult:
        # Already inside call's owner lock. A single journal claim covers every step.
        checks = self._fusion_checks
        if checks is None or not self._fusion_available() or name != _FUSION:
            message = "No combined operation was sent."
            raise SessionRuntimeError(message)
        call = self._fusion_inputs(args, checks, recover=recover)
        try:
            status = await self._combined_edit(call, checks)
            if status is None:
                status = await self._combined_execute(call)
            followup = args.get("followup_code")
            if status == "OK" and isinstance(followup, str):
                status = await self._combined_followup(call, followup)
            if status == "OK" and args.get("compact_outputs") is True:
                return _fusion_result(_share_readback(call.data), status)
            return _fusion_result(call.data, status)
        except (OSError, RuntimeError, ValueError, McpError, httpx2.HTTPError):
            # The next stage is never attempted if its predecessor's outcome is uncertain.
            return _fusion_result(call.data, call.failure)

    def _write_failed(self) -> None:
        self._journal_warning = "write_unverified"

    async def _recover_journal(self, info: SessionInfo) -> None:
        # Only under the selected lease and controller lock, with no dispatch
        # in flight. An abandoned claim is fenced even when its result was lost.
        try:
            await run_sync(ToolJournal(Path(info.state_dir)).recover)
        except (SessionRuntimeError, OSError, ValidationError):
            self._journal_warning = "unavailable"
        else:
            self._journal_warning = None

    async def _live_call(
        self, name: str, args: dict[str, JsonValue], *, read: PendingRead | None, recover: bool
    ) -> CallToolResult:
        # A saved reply must remain readable. Reject new negative deadlines
        # here, before even the insert half of a compound execution can run.
        if name in {"execute_cell", "insert_execute_code_cell", "execute_code"}:
            timeout = args.get("timeout")
            if isinstance(timeout, int | float) and timeout < 0:
                message = "Use a non-negative timeout in seconds. Zero selects the default."
                return CallToolResult(
                    content=[TextContent(type="text", text=message)], isError=True
                )
        backend = self.backend
        before = backend.recovered_replies
        scope = reply_tool.set(name if recover else None)
        try:
            answer = (
                await self._notebook(name, args) if read is None else await self._read_live(read)
            )
        except BackendTransportLostError:
            if not recover:
                raise  # Preserve the ordinary transport error for ordinary calls.
            message = "Notebook operation outcome is UNKNOWN. No operation was replayed."
            raise SessionRuntimeError(message) from None
        finally:
            reply_tool.reset(scope)
        if backend.recovered_replies > before:
            self._recovered_replies += 1
        if not answer.isError and self.backend.ready:
            self._consecutive_losses = 0
        return answer

    async def _execution(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        """Keep tracked ledger writes inside the serialized controller and real lease."""
        try:
            match name:
                case "submit_tracked_code":
                    if self.backend.transport_lost:
                        message = "The notebook backend was lost; no new execution was submitted."
                        raise SessionRuntimeError(message)
                    request = TrackedSubmitInput.model_validate(args)
                    return result(await self._tracked.submit(request.operation_id, request.code))
                case "reconcile_execution":
                    operation = TrackedOperationInput.model_validate(args)
                    return result(await self._tracked.reconcile(operation.operation_id))
                case "reconcile_saved_execution":
                    saved = TrackedSavedInput.model_validate(args)
                    return result(
                        await self._tracked.reconcile_saved(
                            saved.operation_id,
                            self._path(saved.state_dir, expand_user=True),
                            self._path(saved.project),
                            self._path(saved.python_path, expand_user=True),
                        )
                    )
                case "recover_receipt_storage":
                    recovery = TrackedListInput.model_validate(args)
                    state = self.runtime.receipt_state(
                        self._path(recovery.state_dir, expand_user=True)
                    )
                    ledger = ExecutionLedger(state)
                    if not await anyio.Path(ledger.path).exists():
                        message = "No stored receipt database exists for this session."
                        raise SessionRuntimeError(message)
                    lease = SessionLease.acquire(state)
                    try:
                        count = await run_sync(ledger.recover_storage)
                    finally:
                        lease.close()
                    return result({"status": "storage_recovered", "operations": count})
                case _:
                    return await self._read_receipts(name, args)
        except ValidationError:
            # Input may include notebook code or sensitive local path; never echo validation values.
            message = "Invalid tracked execution arguments."
            raise SessionRuntimeError(message) from None

    async def _read_receipts(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        request = (
            ReceiptLookup.model_validate(args)
            if name == "read_execution_receipt"
            else ReceiptListing.model_validate(args)
        )
        state = self.runtime.receipt_state(self._path(request.state_dir, expand_user=True))
        if request.kind == "queued":
            queue = QueuedJournal(state)
            if isinstance(request, ReceiptLookup):
                return result(await run_sync(queue.lookup, request.operation_id))
            return result(await run_sync(queue.ordered))
        if request.kind == "notebook":
            journal = ToolJournal(state)
            if isinstance(request, ReceiptLookup):
                return result(await run_sync(journal.read, request.operation_id))
            return result(await run_sync(journal.summaries))
        ledger = ExecutionLedger(state)
        if isinstance(request, ReceiptLookup):
            return result(await run_sync(ledger.read, request.operation_id))
        return result(await run_sync(ledger.list))

    async def _continuity(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        if name == "attach_session":
            return await self._attach(AttachInput.model_validate(args))
        _ = EmptyInput.model_validate(args)
        if name == "list_preserved_sessions":
            return result(await run_sync(self.runtime.preserved))
        with anyio.CancelScope(shield=True):
            self._selection_confirmed = False
            try:
                self._documents.clear()
            finally:
                await self.backend.stop()
                await self.runtime.detach()
        return result({"status": "detached"})

    async def _environment(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        match name:
            case "discover_environments":
                request = ProjectInput.model_validate(args)
                environments = await run_sync(
                    discover_environments,
                    self._path(request.project),
                )
                return result(list(environments))
            case "inspect_environment":
                request = PythonInput.model_validate(args)
                return result(
                    await run_sync(
                        inspect_environment,
                        self._path(request.python_path, expand_user=True),
                    )
                )
            case "create_environment":
                request = CreateInput.model_validate(args)
                return result(
                    await run_sync(
                        create_environment,
                        self._path(request.base_python, expand_user=True),
                        self._path(request.target_path, expand_user=True),
                    )
                )
            case "install_dependencies":
                request = PythonInput.model_validate(args)
                if self.runtime.info is not None:
                    message = "Install dependencies before starting a session."
                    raise RuntimeError(message)
                return result(
                    await run_sync(
                        install_dependencies,
                        self._path(request.python_path, expand_user=True),
                    )
                )
            case _:
                message = "Unknown environment operation."
                raise RuntimeError(message)

    async def _start(self, request: StartInput) -> CallToolResult:
        try:
            return await self._start_selected(request)
        finally:
            await self.backend.discard_preload()

    async def _start_selected(self, request: StartInput) -> CallToolResult:
        environment = await run_sync(
            inspect_environment, self._path(request.python_path, expand_user=True)
        )
        already_owned = self.runtime.info is not None
        if not already_owned:
            self._selection_confirmed = False
        info = await self.runtime.start(
            self._path(request.project), environment, preload=self.backend.preload
        )
        if already_owned:
            if self.backend.transport_lost:
                message = "The notebook backend was lost; no replacement connection was started."
                raise RuntimeError(message)
            if environment.fingerprint != info.environment_fingerprint:
                message = "Selected Python environment provenance changed."
                raise RuntimeError(message)
            # A repeated request is not a new launch. Never destroy the existing
            # server, kernel or credential when verification/connection fails.
            await self._check_generation()
            try:
                await self._start_backend(info)
                await self._check_generation()
                await self._documents.verify_native()
                if "auto_reconnect" in request.model_fields_set:
                    self._set_reconnect(request)
                if self._restoration == "restart_unverified":
                    self._restoration = "selection_required" if self._automatic else "disabled"
                self._selection_confirmed = True
            finally:
                # A failed shutdown can leave a lease without a backend. Never
                # admit a provisional transport after a failed/cancelled retry.
                if not self._selection_confirmed:
                    with anyio.CancelScope(shield=True):
                        await self.backend.stop()
            return result(info)
        success = False
        try:
            generation = await self.runtime.generation(starting=True)
            await self._start_backend(info)
            await self._verify_kernel()
            if await self.runtime.generation(starting=True) != generation:
                message = "Kernel generation changed during environment verification."
                raise RuntimeError(message)
            info = self.runtime.record_verified(generation, environment)
            await self._documents.verify_native()
            self._journal_warning = None
            self._confirm(request)
            success = True
        finally:
            if not success:
                with anyio.CancelScope(shield=True):
                    try:
                        await self.backend.stop()
                    finally:
                        await self.runtime.stop()
        return result(info)

    async def _attach(self, request: AttachInput) -> CallToolResult:
        environment = await run_sync(
            inspect_environment, self._path(request.python_path, expand_user=True)
        )
        if self.runtime.info is None:
            self._selection_confirmed = False
        info = await self.runtime.attach(
            self._path(request.state_dir, expand_user=True),
            self._path(request.project),
            environment,
        )
        success = False
        try:
            await self._start_backend(info)
            await self.runtime.ensure_generation()
            await self._documents.verify_native()
            if os.name == "posix":
                await self._recover_journal(info)
            self._confirm(request)
            success = True
        finally:
            if not success:
                with anyio.CancelScope(shield=True):
                    # If the backend cannot close, keep the lease until the
                    # lifespan exits; another controller must not overlap it.
                    await self.backend.stop()
                    await self.runtime.detach()
        return result(info)

    async def open_shared(self, request: StartInput) -> SessionInfo:
        """Bind a fresh host worker; only the initial owner may recover interrupted claims."""
        async with self._lock:
            if isinstance(request, AttachInput):
                if self.runtime.info is None:
                    _ = await self._attach(request)
                else:
                    await self._join_owner(request)
            else:
                _ = await self._start(request)
            info = self.runtime.info
            if info is None:
                message = "Shared session activation did not complete."
                raise SessionRuntimeError(message)
            # Multiple independently selected writers must never fall back to blind edits.
            self._collaboration.active = True
            return info

    async def _join_owner(self, request: AttachInput) -> None:
        info = await self.runtime.tracked_context()
        state = self.runtime.receipt_state(self._path(request.state_dir, expand_user=True))
        project = await run_sync(lambda: self._path(request.project).resolve(strict=True))
        env = await run_sync(inspect_environment, self._path(request.python_path, expand_user=True))
        if (
            str(state) != info.state_dir
            or str(project) != info.project
            or not env.ready
            or env.python != info.python
            or env.fingerprint != info.environment_fingerprint
            or not await run_sync(lambda: Path(env.prefix).resolve() == Path(info.prefix).resolve())
        ):
            message = "Shared project or Python environment provenance does not match."
            raise SessionRuntimeError(message)
        await self.runtime.ensure_generation()
        await self._start_backend(info)
        await self.runtime.ensure_generation()
        await self._documents.verify_native()
        if await self.runtime.tracked_context() != info:
            message = "Session identity changed during attachment."
            raise SessionRuntimeError(message)
        self._confirm(request)

    async def execute_queued(self, job: Submission) -> None:
        """Dispatch only the originally admitted, still verified shared kernel request."""
        async with self._lock:
            try:
                if (
                    self._closing
                    or self.backend is not job.backend
                    or self.backend.epoch != job.epoch
                    or not self.can_queue()
                    or await self.runtime.tracked_context() != job.info
                ):
                    return
                await self._ensure_notebook_generation("execute_code")
                if not await run_sync(job.journal.begin, job.intent):
                    return
                response = None
                try:
                    if await self.runtime.tracked_context() == job.info:
                        response = await self._live_call(
                            "execute_code", {"code": job.request.code}, read=None, recover=True
                        )
                finally:
                    with anyio.CancelScope(shield=True):
                        await run_sync(job.journal.finish, job.intent, response, self.runtime.token)
            finally:
                self.tool_changes.observe()

    async def release_shared(self) -> None:
        """Drain one logical attachment without revoking a sibling's live documents."""
        self._closing = True
        async with self._lock:
            self._selection_confirmed = False
            try:
                await self.backend.stop()
            finally:
                self._documents.clear()

    async def _start_backend(self, info: SessionInfo) -> None:
        self.backend.select_document_observer(
            info,
            enabled=bool(self.runtime.document_owner and info.document_profile == DOCUMENT_PROFILE),
        )
        await self.backend.start(info, self.runtime.token)

    async def _verify_kernel(self, staged: BackendConnection | None = None) -> None:
        info = self.runtime.info
        if info is None:
            message = "No selected runtime is available."
            raise RuntimeError(message)
        code = f"""assert __import__('os').path.samefile(
    __import__('sys').executable, {info.python!r})
assert __import__('os').path.realpath(__import__('sys').prefix) == (
    __import__('os').path.realpath({info.prefix!r}))
print('JUPYTER_LIVE_KERNEL_VERIFIED')
"""
        target = self.backend if staged is None else staged
        identity = await target.call(
            "execute_code",
            {
                "code": code,
                "kernel_id": info.kernel_id,
            },
        )
        identity_text = "\n".join(
            item.text for item in identity.content if isinstance(item, TextContent)
        )
        if identity.isError or "JUPYTER_LIVE_KERNEL_VERIFIED" not in identity_text:
            message = "Kernel identity verification failed."
            raise RuntimeError(message)

    async def _ensure_notebook_generation(self, name: str) -> None:
        _ = self._withdraw_lost_selection()
        if self._restoration == "restart_unverified" or (
            self._automatic and not self._notebook_ready()
        ):
            message = "The selected backend is not verified."
            raise SessionRuntimeError(message)
        if self._unbound and name not in UNBOUND_TOOLS:
            message = "Select a notebook explicitly after transport recovery."
            raise SessionRuntimeError(message)
        if name in READ_ONLY_NOTEBOOK_TOOLS and not (self._reconnections or self._shared):
            return
        await self._check_generation(
            check_paths=bool(self._reconnections and name not in UNBOUND_TOOLS)
        )

    def _invalidate_selection(self) -> None:
        if self._reconnections or self._shared:
            # An explicitly confirmed manager selection need not have a live
            # document room. A restart still invalidates its implicit target.
            self._unbound = True
            self._restored_authority = False
            self._restoration = "selection_required"
        self._documents.clear(rotate=True)

    async def _check_generation(self, *, check_paths: bool = False) -> None:
        try:
            await self.runtime.ensure_generation()
            if check_paths:
                await self._documents.check_restored_paths()
        except KernelBusyError:
            raise
        except (RuntimeError, OSError, ValueError):
            self._invalidate_selection()
            raise

    @staticmethod
    def _bind_kernel(forwarded: dict[str, JsonValue], expected: str) -> None:
        requested = forwarded.get("kernel_id")
        if requested is not None and requested != expected:
            message = "The requested kernel differs from the selected environment's kernel."
            raise RuntimeError(message)
        forwarded["kernel_id"] = expected

    async def _read_retired(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        if name not in {"read_notebook", "read_cell"}:
            message = "Notebook backend transport is unavailable; no operation was replayed."
            raise RuntimeError(message)
        if self._unbound and args.get("notebook_name") is None:
            message = "Select a notebook explicitly after transport recovery."
            raise SessionRuntimeError(message)
        if not self._selection_confirmed or self._closing:
            message = "No confirmed session for document recovery."
            raise SessionRuntimeError(message)
        return await self._documents.read(name, args)

    async def _read_live(self, read: PendingRead) -> CallToolResult:
        backend = self.backend
        if not backend.failed_epoch(read.epoch):
            await self._ensure_notebook_generation(read.name)
        if self._documents.native and not backend.failed_epoch(read.epoch):
            answer = await self._documents.live_read(read.name, read.args, pending=read)
            if backend.failed_epoch(read.epoch):
                if not backend.retired_failed_epoch(read.epoch) or not self._can_finish_read(
                    backend
                ):
                    message = "The selected session changed during the original read."
                    raise SessionRuntimeError(message)
                self._inflight_reads += 1
            return answer
        if not backend.failed_epoch(read.epoch):
            try:
                return await backend.call(read.name, read.args.copy())
            except BackendTransportLostError:
                if not backend.failed_epoch(read.epoch):
                    raise
        # The SDK waiter has exited and released its drain count. Retire the
        # child here: waiting for the supervisor would deadlock on our lock.
        with anyio.fail_after(15):
            await backend.stop()
            await anyio.lowlevel.checkpoint_if_cancelled()
            if self._can_finish_read(backend):
                answer = await self._documents.finish_read(read)
                await anyio.lowlevel.checkpoint_if_cancelled()
                if self._can_finish_read(backend):
                    self._inflight_reads += 1
                    return answer
        message = "The selected session changed during the original read."
        raise SessionRuntimeError(message)

    def _can_finish_read(self, backend: BackendConnection) -> bool:
        return self.backend is backend and self._selection_confirmed and not self._closing

    async def _notebook(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        info = self.runtime.info
        if info is None or name not in NOTEBOOK_TOOLS:
            message = "Select an environment and call start_session before notebook operations."
            raise RuntimeError(message)
        if self.backend.transport_lost:
            if "for_edit" in args or "expected_revision" in args:
                message = "A live verified connection is required for collaborative edits."
                raise SessionRuntimeError(message)
            return await self._read_retired(name, self._forwarded_args(args))
        if name == "use_notebook":
            self._require_activation()
        await self._ensure_notebook_generation(name)
        forwarded = self._forwarded_args(args)
        result = await self._collaboration.dispatch(self.backend, name, forwarded)
        if result is not None:
            return result
        if name in {"use_notebook", "execute_code"}:
            self._bind_kernel(forwarded, info.kernel_id)
        if self._documents.native:
            return await self._native_notebook(name, forwarded)
        return await self._legacy_notebook(name, forwarded)

    async def _legacy_notebook(self, name: str, forwarded: dict[str, JsonValue]) -> CallToolResult:
        if name == "use_notebook":
            self._require_activation()
            return await self._use_notebook(forwarded)
        if name == "restart_notebook":
            return await self._restart(forwarded)
        if name in _MANAGER_TOOLS:
            return await self._forward_manager(name, forwarded)
        return await self.backend.call(name, forwarded)

    async def _native_notebook(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        documents = self._documents
        if name == "use_notebook":
            request = NotebookInput.model_validate(args)
            response, selected = await documents.select_document(
                request.notebook_name,
                request.notebook_path,
                create=request.mode == "create",
                before_send=self._require_activation,
            )
            if selected and self._unbound:
                await self._confirm_activation(request)
            elif selected and self._restoration == "selection_required":
                self._restoration = "restored"
            if selected and self._fusion_checks is not None and not self._shared:
                await documents.confirm_combined(request.notebook_name)
            return response
        if name == "list_notebooks":
            await self._check_generation()
            return documents.list_documents()
        if name == "restart_notebook" and isinstance(alias := args.get("notebook_name"), str):
            return await self._native_restart(alias)
        if name == "unuse_notebook" and isinstance(alias := args.get("notebook_name"), str):
            return await documents.release_document(alias)
        if name in {"read_notebook", "read_cell"}:
            return await documents.live_read(name, args)
        if name in {"execute_code", "list_kernels", "list_files"}:
            return await self.backend.call(name, args)
        message = "The native notebook operation is unavailable. No action was sent."
        raise SessionRuntimeError(message)

    async def _native_restart(self, alias: str) -> CallToolResult:
        sent = False
        original = self.runtime.info

        def sending() -> None:
            nonlocal sent
            self._invalidate_selection()
            self._restart_proof = None
            sent = True

        try:
            rejected = await self._documents.restart_kernel(alias, sending)
            if rejected is not None:
                return rejected
            await self._after_restart()
            if self.runtime.info is None or self.runtime.info == original:
                message = "The new kernel generation could not be verified after restart."
                raise SessionRuntimeError(message)
            self._restoration = "selection_required"
            sent = False
        finally:
            if sent:
                self._selection_confirmed = False
                self._unbound = True
                self._restoration = "restart_unverified"
        message = f"Notebook '{alias}' kernel restarted successfully. "
        return native_documents.text_result(
            message + "Memory state and imported packages have been cleared."
        )

    @staticmethod
    def _restart_confirmed(alias: JsonValue, result: CallToolResult) -> bool:
        # The pinned tool reports missing notebooks and failed restarts as
        # ordinary strings with isError=false. Only its exact positive result
        # for this alias can authorize verification of a different generation.
        if result.isError or not isinstance(alias, str) or not alias:
            return False
        expected = (
            f"Notebook '{alias}' kernel restarted successfully. "
            "Memory state and imported packages have been cleared."
        )
        return (
            len(result.content) == 1
            and isinstance(result.content[0], TextContent)
            and result.content[0].text == expected
            and result.structuredContent in (None, {"result": expected})
        )

    async def _restart(self, forwarded: dict[str, JsonValue]) -> CallToolResult:
        self._invalidate_selection()
        self._restart_proof = None
        response = await self.backend.call("restart_notebook", forwarded)
        if self._restart_confirmed(forwarded.get("notebook_name"), response):
            try:
                await self._after_restart()
            except (RuntimeError, OSError, ValueError, McpError, httpx2.HTTPError):
                # Preserve the completed public command independently of the
                # interpreter probe. Never offer an unverified new generation.
                self._restart_proof = None
                self._selection_confirmed = False
                self._unbound = True
                self._restoration = "restart_unverified"
        return response

    async def _forward_manager(self, name: str, forwarded: dict[str, JsonValue]) -> CallToolResult:
        change = self._documents.suspend_manager(name, forwarded)
        response = None
        try:
            response = await self.backend.call(name, forwarded)
            return response
        finally:
            await self._documents.settle_manager(
                change, tool_error=response is None or bool(response.isError)
            )

    async def _create_once(self, path: str) -> None:
        submitting = False

        def before_put() -> None:
            nonlocal submitting
            self._require_activation()
            submitting = True

        try:
            await create_notebook(self.runtime, path, before_put)
        except (httpx2.TransportError, OSError):
            if not submitting:
                raise
            message = "Notebook creation outcome is UNKNOWN. Check the path before continuing."
            raise SessionRuntimeError(message) from None

    async def _use_notebook(self, forwarded: dict[str, JsonValue]) -> CallToolResult:
        request = NotebookInput.model_validate(forwarded)
        if self._reconnections and not self._documents.unambiguous(request.notebook_name):
            message = "Select an unambiguous notebook name after recovery."
            raise SessionRuntimeError(message)
        change = self._documents.suspend_manager("use_notebook", forwarded)
        prepared = None
        response = None
        try:
            if request.mode == "create":
                await self._create_once(request.notebook_path)
                forwarded["mode"] = "connect"
            prepared = await self._documents.prepare(request.notebook_name, request.notebook_path)
            try:
                response = await self.backend.call("use_notebook", forwarded)
            except RuntimeError:
                if request.mode != "create" or not self.backend.transport_lost:
                    raise
                message = (
                    "Notebook creation returned successfully. Activation outcome is UNKNOWN. "
                    "Check the file and selection before continuing."
                )
                raise SessionRuntimeError(message) from None
            await self._documents.settle_manager(change, tool_error=bool(response.isError))
            change = None
            await self._documents.selected(prepared, tool_error=bool(response.isError))
            prepared = None
            if self._unbound and not response.isError:
                await self._confirm_activation(request)
            if self._fusion_checks is not None and not self._shared and not response.isError:
                await self._documents.confirm_combined(request.notebook_name)
            return response
        finally:
            if prepared is not None:
                prepared.close()
            if change is not None:
                await self._documents.settle_manager(change, tool_error=True)

    async def _confirm_activation(self, request: NotebookInput) -> None:
        # This optional observation governs the *next* implicit operation.
        # It cannot invalidate a reply that the public tool already returned.
        if await self._documents.confirmed_target(request.notebook_name, request.notebook_path):
            self._unbound = False
            self._restored_authority = self._documents.confirm_reselection()
            self._restoration = "restored"
        else:
            await self._documents.drop(request.notebook_name)

    async def shutdown(self) -> None:
        """Reject staged transports as soon as the host begins shutdown."""
        self._closing = True
        await self.backend.stop()
        await self.close_documents()

    async def close_documents(self) -> None:
        """Release private candidate descriptors before runtime owner teardown."""
        async with self._lock:
            self._documents.clear()

    async def _after_restart(self) -> None:
        """Record a new generation only after an explicit restart is verified."""
        info = self.runtime.info
        if info is None:
            message = "No selected runtime is available."
            raise RuntimeError(message)
        generation = await self.runtime.generation(starting=True)
        if generation == info.kernel_generation:
            return
        if await self.runtime.tracked_context() != info:
            message = "The session changed during restart verification."
            raise SessionRuntimeError(message)
        if self.backend.transport_lost:
            if self._automatic and not self._closing:
                self._restart_proof = (self.backend.epoch, info, generation)
            return
        environment = await run_sync(inspect_environment, Path(info.python))
        if environment.fingerprint != info.environment_fingerprint:
            message = "Python environment provenance changed during kernel restart."
            raise RuntimeError(message)
        await self._verify_kernel()
        if await self.runtime.generation(starting=True) != generation:
            message = "Kernel generation changed during restart verification."
            raise RuntimeError(message)
        _ = self.runtime.record_verified(generation, environment)
