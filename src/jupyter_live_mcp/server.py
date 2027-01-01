# Copyright (c) 2026 jlee-ax
"""Serve live notebook capabilities to dynamic and first-list-only clients."""

from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from io import TextIOWrapper
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
from anyio.to_thread import run_sync
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import JsonValue, ValidationError
from typing_extensions import override

from jupyter_live_mcp import __version__
from jupyter_live_mcp.backend import BackendConnection, ExecutionDrain
from jupyter_live_mcp.controller import NOTEBOOK_TOOLS, Controller, result
from jupyter_live_mcp.environments import connection_working_dir
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.schema_checks import SchemaChecks
from jupyter_live_mcp.shared_sessions import QueuedJournal, Session, SessionPool, Submission
from jupyter_live_mcp.tool_models import (
    AttachInput,
    EmptyInput,
    StartInput,
    TrackedOperationInput,
    TrackedSubmitInput,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from anyio.abc import TaskGroup, TaskStatus


_SELECT: Final = {"start_session", "attach_session"}
_RELEASE: Final = {"detach_session", "stop_session"}
_OPERATIONS: Final = NOTEBOOK_TOOLS | {"submit_tracked_code", "reconcile_execution"}
_DETACHED: Final = {
    "install_dependencies": "Install dependencies before starting a session.",
    "reconcile_saved_execution": "Detach the current session before observing saved receipts.",
}
_CHANGED: Final = "The shared selection changed. No operation was sent."
_EXCLUSIVE: Final = "Other hosts are attached. Detach them before stopping or restarting."


@dataclass(eq=False)
class Attachment:
    """All implicit notebook selection and transport recovery belongs to one host."""

    session: Session
    worker: Controller
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    done: anyio.Event = field(default_factory=anyio.Event)
    pending: set[anyio.Event] = field(default_factory=set)

    async def watch(self, *, task_status: TaskStatus[None]) -> None:
        """Finish the observer before another selection can use this host's sender."""
        try:
            with self.scope:
                task_status.started()
                await self.worker.supervise_backend()
        finally:
            self.done.set()

    async def execute(self, submission: Submission, *, task_status: TaskStatus[None]) -> None:
        """Own a FIFO slot before acknowledging it. EOF drains accepted slots in order."""
        settled = anyio.Event()
        self.pending.add(settled)
        task_status.started()
        try:
            async with self.session.turn:
                await self.worker.execute_queued(submission)
        except Exception:  # noqa: BLE001 - isolate execution failure from the host nursery
            logging.getLogger(__name__).warning("Queued execution failed. Check its receipt.")
        finally:
            # A connection can be cancelled while waiting to acquire its turn.
            # Only WAITING can transition to PAUSED. Never revive cancelled or sent work.
            with anyio.CancelScope(shield=True):
                try:
                    await run_sync(submission.journal.pause, submission.intent.operation_id)
                except (SessionRuntimeError, OSError):
                    logging.getLogger(__name__).warning(
                        "Queue storage unavailable. Check the last committed state."
                    )
                finally:
                    self.pending.discard(settled)
                    settled.set()

    async def drain(self) -> None:
        """Keep the lease through task cleanup, without holding the turn it may still need."""
        for settled in tuple(self.pending):
            await settled.wait()

    async def close(self) -> None:
        """Drain this worker while the caller still owns its position in the session."""
        self.scope.cancel()
        await self.done.wait()
        await self.worker.release_shared()


class RelayController(Controller):
    """A private SDK controller that can explicitly join a shared physical session."""

    def __init__(
        self,
        backend: BackendConnection,
        runtime: SessionManager,
        pool: SessionPool,
        tasks: TaskGroup,
    ) -> None:
        """Keep the default exclusive controller and opt-in shared selection disjoint."""
        super().__init__(backend, runtime)
        self._pool: SessionPool = pool
        self._tasks: TaskGroup = tasks
        self._cwd: Path = connection_working_dir.get() or Path.cwd()
        self._transition: anyio.Lock = anyio.Lock()
        self._member: Attachment | None = None

    @override
    def tools(self) -> list[Tool]:
        """Advertise only this connection's current backend and notebook capabilities."""
        if self._member is None:
            return super().tools()
        tools = self._member.worker.tools()
        tools.append(
            Tool(
                name="cancel_queued_execution",
                description="Cancel only unsent work. Check the returned state.",
                inputSchema=TrackedOperationInput.model_json_schema(),
                annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=False),
            )
        )
        if self._member.worker.can_queue():
            tools.append(
                Tool(
                    name="queue_execution",
                    description=(
                        "Queue kernel code with a fresh UUID. Retains bounded output privately. "
                        "Use read_execution_receipt with kind=queued. Resume PAUSED with matching "
                        "source and ID. Never resubmit an uncertain result as a new operation."
                    ),
                    inputSchema=TrackedSubmitInput.model_json_schema(),
                    annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True),
                )
            )
        return tools

    @override
    async def call(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        """Order lifecycle changes with this host's operations and preserve receipt access."""
        member = self._member
        if name in {"queue_execution", "cancel_queued_execution"}:
            async with self._transition:
                if member is None or member is not self._member:
                    raise SessionRuntimeError(_CHANGED)
                return await self._queue(member, name, args)
        if name in _SELECT | _RELEASE | _DETACHED.keys():
            async with self._transition:
                if member is not self._member:
                    raise SessionRuntimeError(_CHANGED)
                if name in _DETACHED:
                    if member is not None:
                        raise SessionRuntimeError(_DETACHED[name])
                    return await super().call(name, args)
                return await self._lifecycle(name, args)
        if member is None and name in _OPERATIONS and self._transition.locked():
            raise SessionRuntimeError(_CHANGED)
        if member is None or name not in _OPERATIONS | {"session_info"}:
            return await super().call(name, args)
        return await self._selected(member, name, args)

    async def _queue(
        self, member: Attachment, name: str, args: dict[str, JsonValue]
    ) -> CallToolResult:
        # Keep the short durable admission separate from potentially long kernel turns.
        session = member.session
        backend = member.worker.backend
        before = backend.epoch, session.runtime.info
        async with session.admission:
            info = await session.runtime.tracked_context()
            if backend is not member.worker.backend or before != (backend.epoch, info):
                raise SessionRuntimeError(_CHANGED)
            try:
                if name == "cancel_queued_execution":
                    op = TrackedOperationInput.model_validate(args).operation_id
                    return result(await run_sync(QueuedJournal(Path(info.state_dir)).cancel, op))
                if not member.worker.can_queue():
                    message = "Kernel execution is unavailable. No work was queued."
                    raise SessionRuntimeError(message)
                request = TrackedSubmitInput.model_validate(args)
                submission = Submission.prepare(request, info, member.worker.backend)
            except (ValidationError, ValueError):
                message = "Invalid queued execution arguments."
                raise SessionRuntimeError(message) from None
            with anyio.CancelScope(shield=True):
                record, fresh = await run_sync(submission.journal.enqueue, submission.intent)
                if fresh:
                    try:
                        await self._tasks.start(member.execute, submission)
                    except BaseException:
                        await run_sync(submission.journal.pause, request.operation_id)
                        raise
                return result(record)
            raise SessionRuntimeError(_CHANGED)

    async def _selected(
        self, member: Attachment, name: str, args: dict[str, JsonValue]
    ) -> CallToolResult:
        session, worker = member.session, member.worker
        before = worker.backend, worker.backend.epoch, session.runtime.info
        # Wait out a short queue admission. A real transition invalidates
        # the saved attachment; do not hold either lock over a kernel call.
        async with self._transition, session.admission:
            if self._member is not member:
                raise SessionRuntimeError(_CHANGED)
        async with session.turn:
            if self._member is not member or before != (
                worker.backend,
                worker.backend.epoch,
                session.runtime.info,
            ):
                raise SessionRuntimeError(_CHANGED)
            if name == "restart_notebook" and session.clients != 1:
                raise SessionRuntimeError(_EXCLUSIVE)
            if name != "session_info":
                _ = await session.runtime.tracked_context()
            answer = await worker.call(name, args)
            if name == "session_info":
                answer.structuredContent = {
                    **(answer.structuredContent or {}),
                    "shared": True,
                    "attached_hosts": session.clients,
                }
            return answer

    async def _lifecycle(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        member = self._member
        if member is None and not (name in _SELECT and args.get("shared") is True):
            return await super().call(name, args)
        try:
            if member is None:
                return await self._connect(name, args)
            if name in _SELECT:
                message = "Detach this shared host before selecting another session."
                raise SessionRuntimeError(message)
            _ = EmptyInput.model_validate(args)
            return await self._leave(member, stop=name == "stop_session", disconnected=False)
        finally:
            self.tool_changes.observe()
            await self.tool_changes.drain_through(self.tool_changes.watermark)

    async def _connect(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        if self.runtime.info is not None:
            raise SessionRuntimeError(_CHANGED)
        model = AttachInput if name == "attach_session" else StartInput
        request = model.model_validate({"project": str(self._cwd), **args})
        session = self._pool.select(request, self.runtime, self._cwd)
        async with session.turn:
            if isinstance(request, AttachInput) and not self._pool.contains(
                session, request.state_dir, self._cwd, self.runtime
            ):
                raise SessionRuntimeError(_CHANGED)
            worker = Controller(
                BackendConnection(self._tasks), session.runtime, owner_lock=session.owner
            )
            member = Attachment(session, worker)
            existing = session.runtime.info is not None
            try:
                info = await worker.open_shared(request)
                if not existing and isinstance(request, AttachInput):
                    await run_sync(QueuedJournal(Path(info.state_dir)).recover)
                await self._tasks.start(member.watch)
            except BaseException:
                with anyio.CancelScope(shield=True):
                    member.scope.cancel()
                    await worker.release_shared()
                    if not existing:
                        await self._pool.release(session, disconnected=False)
                raise
            self._pool.publish(info.state_dir, session)
            worker.tool_changes = self.tool_changes
            self._member = member
            return result(info)

    async def _leave(self, member: Attachment, *, stop: bool, disconnected: bool) -> CallToolResult:
        session = member.session
        await member.drain()
        async with session.turn:
            if stop and session.clients != 1:
                raise SessionRuntimeError(_EXCLUSIVE)
            with anyio.CancelScope(shield=True):
                if stop:
                    _ = await member.worker.call("stop_session", {})
                await member.close()
                self._member = None
                session.clients -= 1
                await self._pool.release(session, disconnected=disconnected)
        return result({"status": "stopped" if stop else "detached"})

    @override
    async def shutdown(self) -> None:
        """Disconnect one host without stopping another host, service or kernel."""
        async with self._transition:
            if self._member is not None:
                _ = await self._leave(self._member, stop=False, disconnected=True)
            await super().shutdown()


@asynccontextmanager
async def lifespan(
    _server: Server[Controller, None],
    *,
    sessions: SessionPool | None = None,
    fixed_tools: bool = False,
) -> AsyncGenerator[Controller]:
    """Keep the controller and backend transport inside one async lifespan."""
    runtime = SessionManager()
    try:
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            if sessions is not None:
                controller = RelayController(backend, runtime, sessions, tasks)
            elif fixed_tools:
                controller = Controller(backend, runtime, fixed_tools=True)
            else:
                controller = Controller(backend, runtime)
            _ = tasks.start_soon(controller.supervise_backend)
            _ = tasks.start_soon(controller.tool_changes.run)
            try:
                yield controller
            finally:
                # Closing the MCP transport preserves the shared Jupyter process and kernel.
                with anyio.CancelScope(shield=True):
                    await controller.shutdown()
                # Drain the lifecycle observer (including any bounded native
                # worker) before releasing cooperative runtime ownership.
                tasks.cancel_scope.cancel()
    finally:
        # Release cooperative ownership only after the backend's task group has exited.
        with anyio.CancelScope(shield=True):
            await runtime.detach()


_FIXED_HINT = (
    "If a start_session reply is lost, check session_info first. If unselected, check "
    "list_preserved_sessions. Do not retry startup automatically or guess the session. "
    "The tool list is fixed. After selecting a session or notebook, check session_info for "
    "active_notebook_tools and cell_revisions. When supported, read with for_edit=true "
    "before an edit or cell run. Use read_cell for an existing cell and the full read_notebook "
    "layout for insert, delete or move. Pass the fresh revision as expected_revision. "
    "Verify saved changes before a requested stop. If saving is uncertain, keep the session "
    "open. For supported calls with user-approved "
    "recording, retain state_dir and a fresh operation_id before dispatch. On reply loss, "
    "use read_execution_receipt with the original ID and kind=notebook. Never guess from "
    "the latest entry or tool name, ask the user for an ID, or replay the operation. "
    "If you cannot match the request, report the uncertainty."
)


def create_server(
    sessions: SessionPool | None = None,
    *,
    fixed_tools: bool = False,
    drain: ExecutionDrain | None = None,
) -> Server[Controller, None]:
    """Keep the SDK validation cache and request handlers connection-local."""
    if fixed_tools and sessions is not None:
        message = "Fixed tools require a direct connection."
        raise ValueError(message)
    inventory_hint = _FIXED_HINT if fixed_tools else "After startup, list tools again."
    server = Server[Controller, None](
        "jupyter-live-mcp",
        version=__version__,
        lifespan=partial(lifespan, sessions=sessions, fixed_tools=fixed_tools),
        instructions=(
            "If the user has not chosen Python, discover environments and ask which to use. "
            "Only start or attach after explicit selection of project and Python. To resume, "
            "list preserved sessions, then attach the explicitly selected verified session. "
            "Never replace a session after a failed attach. Creation and package installation "
            "require the user's request. Never stop or restart a kernel unless asked. "
            f"{inventory_hint} After exact backend retirement only verified "
            "ordinary reads may remain; do not create a replacement or retry execution. "
            "Use MCP for all notebook edits and read cells before "
            "and after changing them. Default to code cells. Never reveal authentication tokens."
        ),
    )

    # The pinned SDK's old-style list wrapper synchronously replaces its
    # validation cache after the handler returns. Keep evaluations for this
    # connection ordered through return, including any async notice settlement.
    # This is not the controller ownership lock or a shared daemon lock.
    inventory_lock = anyio.Lock()
    checks = SchemaChecks()
    listed: dict[str, Tool] = {}

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        """Return one ordered evaluated inventory and record its actual visible surface."""
        context = server.request_context
        controller = context.lifespan_context
        if fixed_tools:
            return list(controller.fixed_catalog.values())
        async with inventory_lock:
            before = controller.tool_changes.watermark
            tools = controller.tools()
            controller.tool_changes.bind(
                context.session.send_tool_list_changed, controller.tools, inventory=tools
            )
            scheduled = controller.tool_changes.watermark
            if scheduled > before:
                # This exact evaluation (including an SDK cache fill) produced
                # a new invalidation. Settle it before returning the list, not
                # after a host may have closed. An unchanged list does not wait
                # on a separate pending autonomous event.
                await controller.tool_changes.drain_through(scheduled)
            # The SDK refreshes its list cache on this same return, including
            # implicit cache fills. No yield between these two publications.
            listed.clear()
            listed.update((tool.name, tool) for tool in tools)
            return tools

    # Perform jsonschema validation once here with the current advertised schema.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, JsonValue]) -> CallToolResult:
        """Return bounded operation errors through MCP without raw process output."""
        context = server.request_context
        controller = context.lifespan_context
        if not fixed_tools:
            controller.tool_changes.bind(context.session.send_tool_list_changed, controller.tools)
        try:
            tool = controller.resolve_fixed_tool(name) if fixed_tools else listed.get(name)
            if tool is not None and (message := checks.input_error(tool.inputSchema, arguments)):
                return CallToolResult(
                    content=[TextContent(type="text", text=message)], isError=True
                )
            if (
                drain is not None
                and "operation_id" in arguments
                and name
                in {
                    "execute_cell",
                    "execute_code",
                    "insert_execute_code_cell",
                    "replace_execute_read_cell",
                }
            ):
                with drain.observe():
                    return await controller.call(name, arguments)
            return await controller.call(name, arguments)
        except (RuntimeError, OSError, TimeoutError, ValidationError) as error:
            return CallToolResult(
                content=[TextContent(type="text", text=str(error))],
                isError=True,
            )

    return server


class _HostInput(anyio.AsyncFile[str]):
    """Observe the end of the host pipe before the SDK cancels outstanding calls."""

    def __init__(self, drain: ExecutionDrain) -> None:
        super().__init__(TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace"))
        self._drain: ExecutionDrain = drain

    @override
    async def __aiter__(self) -> AsyncGenerator[str]:
        try:
            async for line in super().__aiter__():
                yield line
        except ConnectionResetError:
            pass
        self._drain.disconnect()


async def serve(*, fixed_tools: bool = False) -> None:
    """Serve the environment-selection controller over standard input/output."""
    drain = ExecutionDrain() if fixed_tools else None
    server = create_server(fixed_tools=fixed_tools, drain=drain)
    source = _HostInput(drain) if drain is not None else None
    async with stdio_server(stdin=source) as (reader, writer):
        await server.run(
            reader,
            writer,
            server.create_initialization_options(
                notification_options=NotificationOptions(tools_changed=not fixed_tools),
            ),
        )
