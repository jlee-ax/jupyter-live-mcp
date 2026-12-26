# Copyright (c) 2026 jlee-ax
"""Enforce environment selection before forwarding notebook operations."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
from anyio.to_thread import run_sync
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import BaseModel, JsonValue, ValidationError

from jupyter_live_mcp.document_profile import DOCUMENT_PROFILE
from jupyter_live_mcp.document_recovery import DocumentRecovery
from jupyter_live_mcp.environments import (
    connection_working_dir,
    create_environment,
    discover_environments,
    inspect_environment,
    install_dependencies,
)
from jupyter_live_mcp.execution_ledger import ExecutionLedger
from jupyter_live_mcp.kernel_identity import KernelBusyError
from jupyter_live_mcp.notebooks import create_notebook
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.session_registry import SessionLease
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
    from collections.abc import Sequence

    from jupyter_live_mcp.backend import BackendConnection
    from jupyter_live_mcp.runtime import SessionManager
    from jupyter_live_mcp.runtime_models import SessionInfo

NOTEBOOK_TOOLS: Final = frozenset(
    {
        "list_files",
        "list_kernels",
        "list_notebooks",
        "use_notebook",
        "unuse_notebook",
        "read_notebook",
        "insert_cell",
        "overwrite_cell_source",
        "edit_cell_source",
        "execute_cell",
        "insert_execute_code_cell",
        "read_cell",
        "delete_cell",
        "clear_cell_output",
        "move_cell",
        "execute_code",
        "restart_notebook",
    }
)


MAX_RECONNECTIONS: Final = 3
UNBOUND_TOOLS: Final = frozenset(
    {"list_files", "list_kernels", "list_notebooks", "use_notebook", "execute_code"}
)
READ_ONLY_NOTEBOOK_TOOLS: Final = frozenset(
    {"list_files", "list_kernels", "list_notebooks", "read_notebook", "read_cell"}
)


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
                "an operation_id supplied to a notebook tool. State is last durable evidence."
            ),
            ReceiptLookup,
            True,
        ),
        (
            "list_execution_receipts",
            "List local receipt summaries. Set kind=notebook for notebook operations.",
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

    def __init__(self, backend: BackendConnection, runtime: SessionManager) -> None:
        """Bind the backend and owned runtime to a serialized controller."""
        self.backend: BackendConnection = backend
        self.runtime: SessionManager = runtime
        self._tracked: TrackedExecutions = TrackedExecutions(runtime)
        self._documents: DocumentRecovery = DocumentRecovery(runtime, backend)
        self._lock: anyio.Lock = anyio.Lock()
        self._working_dir: Path = connection_working_dir.get() or Path.cwd()
        self._receipt_recovery: str | None = None
        self._receipt_recovery_epoch: int | None = None
        # Runtime.attach obtains an owned saved record before the backend's
        # final generation verification. Discovery must not advertise a
        # merely provisional notebook surface during that await.
        self._selection_confirmed: bool = False
        self._automatic: bool = False
        self._closing: bool = False
        self._restoration: str = "disabled"
        self._unbound: bool = False
        self._restored_authority: bool = False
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
                await self.backend.stop()
                # A failed epoch is not eligible for document reads until
                # every admitted backend waiter and child have retired.
                self.tool_changes.observe()
                info = self.runtime.info
                if info is None:
                    self._receipt_recovery = None
                    continue
            # Only poll while known submitted operations remain, never while idle.
            delay = 0.5
            while await self._observe_failed_epoch(epoch, info):
                # A new failed epoch should wake this backoff immediately.
                with anyio.move_on_after(delay):
                    _ = await self.backend.wait_loss(epoch)
                delay = min(15.0, delay * 2)

            if self._automatic:
                await self._recover_transport(epoch, info)

    async def _recover_transport(self, epoch: int, info: SessionInfo) -> None:
        """Bound recovery per loss and per lease. Release ownership between probes."""
        for delay in (0.0, 0.5, 2.0, 5.0, 10.0):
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
                    self._restoration = "waiting_for_idle"
                    continue
                except Exception:  # noqa: BLE001 - never expose child exceptions or cancel owner
                    self._restoration = "unverified"
                finally:
                    self.tool_changes.observe()
                return

    async def _stage_transport(self, info: SessionInfo) -> None:
        """Adopt only a fresh transport after both sides of the handoff verify."""
        if (
            self._consecutive_losses >= MAX_RECONNECTIONS
            or await self.runtime.tracked_context() != info
        ):
            message = "Session recovery limit or identity mismatch."
            raise SessionRuntimeError(message)
        await self.runtime.ensure_generation()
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
            await self.runtime.ensure_generation()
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
            self._documents.adopt(staged)
            self._unbound = not self._documents.current_available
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
        self._selection_confirmed = True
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

    async def _observe_failed_epoch(self, epoch: int, info: SessionInfo) -> bool:
        """Process one bounded pass; release the controller lock between operations."""
        try:
            async with self._lock:
                if not self.backend.failed_epoch(epoch) or self.runtime.info != info:
                    return False
                pending = await self._tracked.recoverable()
            keep = False
            for operation in pending:
                async with self._lock:
                    if not self.backend.failed_epoch(epoch) or self.runtime.info != info:
                        return False
                    record = await self._tracked.reconcile_owned_pending(operation)
                    keep = keep or record.state == "SUBMITTED"
                    if keep:
                        self._receipt_recovery = "observing_submitted_receipts"
            async with self._lock:
                if not self.backend.failed_epoch(epoch) or self.runtime.info != info:
                    return False
                if not keep:
                    self._receipt_recovery = "no_submitted_receipts"
                return keep
        except (SessionRuntimeError, OSError, TimeoutError, ValidationError):
            async with self._lock:
                # Preserve exact ledger state and selected owner. No replay/create.
                if self.backend.failed_epoch(epoch) and self.runtime.info == info:
                    self._receipt_recovery = "observation_unverified"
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

    def _require_activation(self) -> None:
        # Creation contacts Contents before our normal backend dispatch fence.
        if not self._notebook_ready() or not any(
            tool.name == "use_notebook" for tool in self.backend.tools
        ):
            message = "Notebook activation is unavailable. No notebook was created."
            raise SessionRuntimeError(message)

    def tools(self) -> list[Tool]:
        """Expose notebook operations only after a confirmed selection and live backend."""
        tools = management_tools(self._working_dir)
        if self._notebook_ready():
            allowed = UNBOUND_TOOLS if self._unbound else NOTEBOOK_TOOLS
            tools.extend(
                with_operation_id(tool) for tool in self.backend.tools if tool.name in allowed
            )
        elif (
            self._selection_confirmed
            and self.runtime.info is not None
            and self.backend.transport_lost
        ):
            tools.extend(with_operation_id(tool) for tool in self._documents.recovery_tools())
        return tools

    async def call(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        """Serialize shared operations and settle any inventory-changing result."""
        if (
            name in {"read_execution_receipt", "list_execution_receipts"}
            and args.get("kind") == "notebook"
        ):
            # This read-only snapshot must remain available while a kernel is busy.
            return await self._execution(name, args)
        explicit = name in {"start_session", "attach_session", "detach_session", "stop_session"}
        admission = self.backend, self.backend.epoch, self.runtime.info
        settle = explicit
        watermark = 0
        try:
            async with self._lock:
                degraded_read = (
                    name in {"read_notebook", "read_cell"} and self.backend.transport_lost
                )
                before = self.tool_changes.watermark
                try:
                    if name in NOTEBOOK_TOOLS | {"submit_tracked_code", "reconcile_execution"} and (
                        admission != (self.backend, self.backend.epoch, self.runtime.info)
                    ):
                        message = "Transport changed while queued. No operation was sent."
                        raise SessionRuntimeError(message)
                    return await self._dispatch(name, args)
                finally:
                    if (
                        self._withdraw_lost_selection()
                        or explicit
                        or degraded_read
                        or name == "use_notebook"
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
        match name:
            case "start_session":
                return await self._start(StartInput.model_validate(args))
            case "list_preserved_sessions" | "attach_session" | "detach_session":
                return await self._continuity(name, args)
            case "session_info":
                _ = EmptyInput.model_validate(args)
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
                            if self._documents.recovery_tools()
                            else "retiring"
                            if self._documents.available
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
                return response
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

    async def _admit_notebook(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        if name in NOTEBOOK_TOOLS and "operation_id" in args:
            return await recorded_call(self.runtime, self._live_call, name, args)
        return await self._live_call(name, args)

    async def _live_call(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        answer = await self._notebook(name, args)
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
        environment = await run_sync(
            inspect_environment, self._path(request.python_path, expand_user=True)
        )
        already_owned = self.runtime.info is not None
        if not already_owned:
            self._selection_confirmed = False
        info = await self.runtime.start(self._path(request.project), environment)
        if already_owned:
            if self.backend.transport_lost:
                message = "The notebook backend was lost; no replacement connection was started."
                raise RuntimeError(message)
            if environment.fingerprint != info.environment_fingerprint:
                message = "Selected Python environment provenance changed."
                raise RuntimeError(message)
            # A repeated request is not a new launch. Never destroy the existing
            # server, kernel or credential when verification/connection fails.
            await self.runtime.ensure_generation()
            try:
                await self._start_backend(info)
                await self.runtime.ensure_generation()
                if "auto_reconnect" in request.model_fields_set:
                    self._set_reconnect(request)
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
            if os.name == "posix":
                await run_sync(ToolJournal(Path(info.state_dir)).recover)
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

    async def _start_backend(self, info: SessionInfo) -> None:
        self.backend.select_document_observer(
            info,
            enabled=bool(self.runtime.document_owner and info.document_profile == DOCUMENT_PROFILE),
        )
        await self.backend.start(info, self.runtime.token)

    async def _verify_kernel(self) -> None:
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
        identity = await self.backend.call(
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
        if self._automatic and not self._notebook_ready():
            message = "The selected backend is not verified."
            raise SessionRuntimeError(message)
        if self._unbound and name not in UNBOUND_TOOLS:
            message = "Select a notebook explicitly after transport recovery."
            raise SessionRuntimeError(message)
        if name in READ_ONLY_NOTEBOOK_TOOLS and not self._reconnections:
            return
        try:
            await self.runtime.ensure_generation()
            if self._reconnections and name not in UNBOUND_TOOLS:
                await self._documents.check_restored_paths()
        except KernelBusyError:
            raise
        except SessionRuntimeError:
            if self._documents.available:
                self._documents.clear(rotate=True)
            raise

    @staticmethod
    def _bind_kernel(forwarded: dict[str, JsonValue], expected: str) -> None:
        requested = forwarded.get("kernel_id")
        if requested is not None and requested != expected:
            message = "The requested kernel differs from the selected environment's kernel."
            raise RuntimeError(message)
        forwarded["kernel_id"] = expected

    async def _notebook(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        info = self.runtime.info
        if info is None or name not in NOTEBOOK_TOOLS:
            message = "Select an environment and call start_session before notebook operations."
            raise RuntimeError(message)
        if self.backend.transport_lost:
            if name in {"read_notebook", "read_cell"}:
                return await self._documents.read(name, args)
            message = "Notebook backend transport is unavailable; no operation was replayed."
            raise RuntimeError(message)
        if name == "use_notebook":
            self._require_activation()
        await self._ensure_notebook_generation(name)
        forwarded = args.copy()
        if name in {"use_notebook", "execute_code"}:
            self._bind_kernel(forwarded, info.kernel_id)
        if name == "use_notebook":
            self._require_activation()
            return await self._use_notebook(forwarded)
        if name == "restart_notebook":
            self._documents.clear(rotate=True)
            response = await self.backend.call(name, forwarded)
            if not response.isError:
                await self._after_restart()
            return response
        if name in {"unuse_notebook", "execute_cell", "insert_execute_code_cell", "execute_code"}:
            return await self._forward_manager(name, forwarded)
        return await self.backend.call(name, forwarded)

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
                await create_notebook(self.runtime, request.notebook_path, self._require_activation)
                forwarded["mode"] = "connect"
            prepared = await self._documents.prepare(request.notebook_name, request.notebook_path)
            response = await self.backend.call("use_notebook", forwarded)
            await self._documents.settle_manager(change, tool_error=bool(response.isError))
            change = None
            await self._documents.selected(prepared, tool_error=bool(response.isError))
            prepared = None
            if (
                self._unbound
                and not response.isError
                and await self._documents.confirmed_target(
                    request.notebook_name, request.notebook_path
                )
            ):
                self._unbound = False
                self._restored_authority = self._documents.confirm_reselection()
                self._restoration = "restored"
            return response
        finally:
            if prepared is not None:
                prepared.close()
            if change is not None:
                await self._documents.settle_manager(change, tool_error=True)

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
        environment = await run_sync(inspect_environment, Path(info.python))
        if environment.fingerprint != info.environment_fingerprint:
            message = "Python environment provenance changed during kernel restart."
            raise RuntimeError(message)
        await self._verify_kernel()
        if await self.runtime.generation(starting=True) != generation:
            message = "Kernel generation changed during restart verification."
            raise RuntimeError(message)
        _ = self.runtime.record_verified(generation, environment)
