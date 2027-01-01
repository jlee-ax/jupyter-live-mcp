# Copyright (c) 2026 jlee-ax
"""Keep the selected environment's MCP connection in one owning async task."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast
from uuid import uuid4
from weakref import WeakValueDictionary

import anyio
from anyio.abc import ObjectSendStream
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from mcp.types import CONNECTION_CLOSED, CallToolResult, JSONRPCError, JSONRPCRequest
from pydantic import ValidationError
from typing_extensions import override

from jupyter_live_mcp.document_profile import (
    DOCUMENT_CHILD_TOOL,
    DOCUMENT_GROUP_TOOL,
    DOCUMENT_RESTORE_TOOL,
    DOCUMENT_SNAPSHOT_TOOL,
    document_child_args,
    matches_document_source,
)
from jupyter_live_mcp.execution_ledger import MAX_OUTPUT_BYTES, canonical
from jupyter_live_mcp.notebook_contract import notebook_tools
from jupyter_live_mcp.schema_checks import SchemaChecks

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator

    from anyio.abc import TaskGroup, TaskStatus
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
    from mcp.types import ErrorData, Tool
    from pydantic import JsonValue

    from jupyter_live_mcp.runtime_models import BackendTarget, SessionInfo

    _Streams = tuple[
        MemoryObjectReceiveStream[SessionMessage | Exception],
        MemoryObjectSendStream[SessionMessage],
    ]


LOSS_DRAIN_GRACE: Final = 0.25
_REPLY_TIMEOUT: Final = 120
_OBSERVER_TOOLS: Final = frozenset(
    {DOCUMENT_CHILD_TOOL, DOCUMENT_GROUP_TOOL, DOCUMENT_RESTORE_TOOL, DOCUMENT_SNAPSHOT_TOOL}
)


def _backend_environment(info: SessionInfo | BackendTarget, token: str) -> dict[str, str]:
    """Isolate the selected local runtime from inherited backend routing options."""
    # Datalayer treats a nonempty inherited RUNTIME_ID or DOCUMENT_ID as
    # permission for eager startup/enrollment even with START_NEW_RUNTIME=false.
    # Its missing-ID client may try to create another kernel. Do not inherit
    # provider, remote sandbox, proxy or automatic-reconnect controls. This is
    # only the child backend environment, not the user's global/kernel env.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(
            ("PYTHON", "JUPYTER_", "CONDA_", "VIRTUAL_ENV", "RUNTIME_", "DOCUMENT_", "SANDBOX_")
        )
        and key.upper()
        not in {
            "PROVIDER",
            "RECONNECT_INTERVAL",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
        }
    }
    env.update(
        {
            "PATH": os.pathsep.join([str(Path(info.python).parent), env.get("PATH", "")]),
            "JUPYTER_URL": info.url,
            "JUPYTER_TOKEN": token,
            "RUNTIME_URL": info.url,
            "RUNTIME_TOKEN": token,
            "DOCUMENT_URL": info.url,
            "DOCUMENT_TOKEN": token,
            "START_NEW_RUNTIME": "false",
            "JUPYTERLAB": "true",
            "OPEN_NOTEBOOK_IN_UI": "false",
            "ALLOW_IMG_OUTPUT": "true",
            "PROVIDER": "jupyter",
            "SANDBOX_VARIANT": "jupyter",
            "RECONNECT_INTERVAL": "0",
            # requests-based upstream clients otherwise honor inherited
            # transport proxies, potentially forwarding the local bearer token.
            "NO_PROXY": "127.0.0.1,localhost",
        }
    )
    return env


def _parameters(
    info: SessionInfo | BackendTarget, token: str, *, managed: bool, prepared: bool = False
) -> StdioServerParameters:
    return StdioServerParameters(
        command=info.python,
        args=(
            (
                document_child_args(Path(info.state_dir), prepared=True)
                if prepared
                else document_child_args(Path(info.state_dir))
            )
            if managed
            else ["-I", "-m", "jupyter_mcp_server", "start", "--transport", "stdio"]
        ),
        env=_backend_environment(info, token),
        cwd=info.project,
    )


@asynccontextmanager
async def _private_stdio(params: StdioServerParameters) -> AsyncGenerator[_Streams, None]:
    # Backend logs may contain credentials; keep them outside protocol output.
    with await run_sync(lambda: Path(os.devnull).open("w", encoding="utf-8")) as errors:
        async with stdio_client(params, errlog=errors) as streams:
            yield streams


class _Preload:
    """Keep one stdio context on its owning task. It receives no protocol input yet."""

    def __init__(self, params: StdioServerParameters) -> None:
        self.params: StdioServerParameters = params
        self._paths: tuple[os.stat_result, os.stat_result] = self._identity()
        self.streams: _Streams | None = None
        self._release: anyio.Event = anyio.Event()
        self._closed: anyio.Event = anyio.Event()

    def _identity(self) -> tuple[os.stat_result, os.stat_result]:
        return Path(self.params.command).stat(), Path(self.params.cwd or ".").stat()

    def matches(self, params: StdioServerParameters) -> bool:
        try:
            interpreter, project = self._identity()
            previous, root = self._paths
            return (
                self.params == params
                and os.path.samestat(interpreter, previous)
                and interpreter.st_ctime_ns == previous.st_ctime_ns
                and os.path.samestat(project, root)
            )
        except OSError:
            return False

    async def hold(self, *, task_status: TaskStatus[None]) -> None:
        try:
            async with _private_stdio(self.params) as self.streams:
                task_status.started()
                await self._release.wait()
        except Exception:
            # A failed startup can fall back before any input is sent. An
            # activated child closes the receive stream on loss as usual.
            if self.streams is None:
                raise
        finally:
            self.streams = None
            self._closed.set()

    async def close(self) -> None:
        with anyio.CancelScope(shield=True):
            self._release.set()
            await self._closed.wait()


class BackendTransportLostError(RuntimeError):
    """A proven transport loss interrupted this admitted SDK call without a reply."""


class ExecutionNotSentError(RuntimeError):
    """The host disconnected before this request reached the stdio writer."""


# Only public, opted-in calls use the private child channel. Nested manager
# checks and the interpreter probe during restart are separate requests.
reply_tool: ContextVar[str | None] = ContextVar("reply_tool", default=None)
_execution_hook: ContextVar[Callable[[Callable[[], None]], Awaitable[None]] | None] = ContextVar(
    "execution_hook", default=None
)


class ExecutionDrain:
    """Allow one dispatched, recorded execution to return after its fixed relay disconnects."""

    def __init__(self) -> None:
        """Track dispatch for this connection only."""
        self._closed: bool = False
        self._active: anyio.CancelScope | None = None

    @contextmanager
    def observe(self) -> Generator[None]:
        """Remain cancellable until the transport ends during an actual kernel call."""
        with anyio.fail_after(None) as scope:

            async def dispatch(handoff: Callable[[], None]) -> None:
                # Match AnyIO's initial cancellation point. A blocking send would
                # enqueue code that could still be picked up after host EOF.
                await anyio.lowlevel.checkpoint()
                with anyio.fail_after(_REPLY_TIMEOUT):
                    while not self._closed:
                        try:
                            handoff()
                        except anyio.WouldBlock:
                            await anyio.sleep(0.005)
                        else:
                            # No suspension between checking EOF, handing the
                            # request to the stdio writer and enabling recovery.
                            self._active = scope
                            return
                message = "The host disconnected before execution. No new code was sent."
                raise ExecutionNotSentError(message)

            key = _execution_hook.set(dispatch)
            try:
                yield
            finally:
                _execution_hook.reset(key)
                if self._active is scope:
                    self._active = None

    def disconnect(self) -> None:
        """Do not keep queued requests or start a follow-up after EOF."""
        if self._closed:
            return
        self._closed = True
        if self._active is not None:
            self._active.deadline = anyio.current_time() + _REPLY_TIMEOUT
            self._active.shield = True


class _FinalReply:
    """Keep a single bounded, per-request final answer until the SDK waiter settles."""

    def __init__(self, name: str) -> None:
        self.nonce: str = uuid4().hex
        self._prefix: str = f"{self.nonce}:{name}:"
        self._received: bool = False
        self._payload: str | None = None

    async def receive(self, progress: float, total: float | None, message: str | None) -> None:
        # ClientSession already scoped this callback to the request's progress token.
        if message is None or not message.startswith(self._prefix):
            return
        duplicate, self._received = self._received, True
        self._payload = None
        if (
            not duplicate
            and progress == total == 1
            and len(message) <= MAX_OUTPUT_BYTES + len(self._prefix)
        ):
            payload = message[len(self._prefix) :]
            if len(payload.encode()) <= MAX_OUTPUT_BYTES:
                self._payload = payload

    async def recover(self, session: ClientSession, name: str) -> CallToolResult | None:
        if self._payload is None:
            return None
        try:
            result = CallToolResult.model_validate_json(self._payload, strict=True)
            if not result.isError:
                # Same pinned SDK validation as call_tool, never a schema
                # refresh or any new request on a retired transport.
                if name not in session._tool_output_schemas:  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
                    return None
                await session._validate_tool_result(name, result)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        except (ValidationError, RuntimeError, RecursionError):
            return None
        return result


@dataclass(frozen=True, slots=True)
class _StdioCall:
    """One negotiated call. Only this adapter sends MCP progress metadata."""

    session: ClientSession
    name: str
    reply: _FinalReply | None

    async def send(self, arguments: dict[str, JsonValue]) -> CallToolResult:
        """Send once, with a private reply copy only for opted-in requests."""
        if self.reply is None:
            return await self.session.call_tool(self.name, arguments)
        return await self.session.call_tool(
            self.name,
            arguments,
            progress_callback=self.reply.receive,
            meta={"jupyter-live/final-v1": self.reply.nonce},
        )

    async def recover(self) -> CallToolResult | None:
        """Inspect the received copy without contacting the retired transport."""
        if self.reply is None:
            return None
        return await self.reply.recover(self.session, self.name)


def _preserve_help(local: Tool, remote: Tool) -> None:
    """Keep the installed runtime's help while the original transport is in use."""
    local.description = remote.description
    for schema, peer in (
        (local.inputSchema, remote.inputSchema),
        (local.outputSchema, remote.outputSchema),
    ):
        if schema is None or peer is None:
            continue
        fields = cast("dict[str, dict[str, object]]", schema["properties"])
        properties = cast("object", peer.get("properties"))
        if not isinstance(properties, dict):
            continue
        for key, field in fields.items():
            other = cast("dict[str, object]", properties).get(key)
            if isinstance(other, dict):
                description = cast("dict[str, object]", other).get("description")
                if isinstance(description, str):
                    field["description"] = description


def _validation_order(tool: Tool) -> tuple[tuple[str, ...], ...]:
    # The shape has already matched our flat argument schemas. Field order and
    # the order of tests within each field select the first error. Help does not.
    def checks(schema: dict[str, object]) -> tuple[str, ...]:
        return tuple(key for key in schema if key not in {"title", "description", "default"})

    fields = cast("dict[str, dict[str, object]]", tool.inputSchema["properties"])
    return (checks(tool.inputSchema), tuple(fields), *(checks(v) for v in fields.values()))


def bind_document_tools(advertised: list[Tool]) -> list[Tool]:
    """Bind a pinned document transport without publishing its routing controls."""
    available = {tool.name: tool for tool in notebook_tools()}
    bound: list[Tool] = []
    seen: set[str] = set()
    for peer in advertised:
        local = available.get(peer.name)
        if local is None and peer.name not in _OBSERVER_TOOLS:
            continue
        if peer.name in seen:
            message = "Notebook backend advertised a duplicate operation."
            raise RuntimeError(message)
        seen.add(peer.name)
        if local is None:
            bound.append(peer)
            continue
        _preserve_help(local, peer)
        # Compare typed values (including False versus 0) and error precedence.
        same_shape = canonical(local.model_dump()) == canonical(peer.model_dump())
        if not same_shape or _validation_order(local) != _validation_order(peer):
            message = f"The selected runtime has an incompatible {local.name} contract."
            raise RuntimeError(message)
        bound.append(local)
    if not seen.issuperset(available):
        message = "The selected document runtime is missing required notebook tools."
        raise RuntimeError(message)
    return bound


class _ExecutionWriter(ObjectSendStream[SessionMessage]):
    """Keep backpressured execution requests on the cancellable side of stdio."""

    def __init__(self, writer: MemoryObjectSendStream[SessionMessage]) -> None:
        self._writer: MemoryObjectSendStream[SessionMessage] = writer

    @override
    async def send(self, item: SessionMessage) -> None:
        dispatch = _execution_hook.get()
        request = item.message.root
        if (
            dispatch is not None
            and isinstance(request, JSONRPCRequest)
            and request.method == "tools/call"
            and request.params
            and request.params.get("name")
            in (DOCUMENT_SNAPSHOT_TOOL, "execute_cell", "insert_execute_code_cell", "execute_code")
        ):
            await dispatch(lambda: self._writer.send_nowait(item))
            return
        await self._writer.send(item)

    @override
    async def aclose(self) -> None:
        await self._writer.aclose()


class _BackendSession(ClientSession):
    """Keep SDK schema refresh, errors and validation of complex outputs unchanged."""

    private: bool = False

    def __init__(
        self,
        reader: MemoryObjectReceiveStream[SessionMessage | Exception],
        writer: MemoryObjectSendStream[SessionMessage],
        read_timeout_seconds: timedelta | None = None,
    ) -> None:
        # The SDK annotates the concrete memory stream but only needs its
        # asynchronous send and context manager protocol.
        guarded = cast(
            "MemoryObjectSendStream[SessionMessage]", cast("object", _ExecutionWriter(writer))
        )
        super().__init__(reader, guarded, read_timeout_seconds=read_timeout_seconds)

    @cached_property
    def _checks(self) -> SchemaChecks:
        return SchemaChecks(private=self.private)

    @override
    async def _validate_tool_result(self, name: str, result: CallToolResult) -> None:
        schema = self._tool_output_schemas.get(name)
        if (
            schema is not None
            and result.structuredContent is not None
            and self._checks.accepts(schema, result.structuredContent)
        ):
            return
        await super()._validate_tool_result(name, result)


class BackendConnection:
    """Mutable connection state; its transport remains owned by the lifespan task."""

    def __init__(self, tasks: TaskGroup) -> None:
        """Use the server lifespan's task group for transport ownership."""
        self._tasks: TaskGroup = tasks
        self.prepare_private_results: bool = False
        self._session: ClientSession | None = None
        self._preloaded: _Preload | None = None
        self._stop: anyio.Event = anyio.Event()
        self._closed: anyio.Event = anyio.Event()
        self.tools: list[Tool] = []
        self._epoch: int = 0
        self._lost_epoch: int = 0
        self._changed: anyio.Event = anyio.Event()
        self._closing: bool = False
        self._active: int = 0
        self._peer_errors: WeakValueDictionary[int, ErrorData] = WeakValueDictionary()
        self._pending_waiters: dict[anyio.CancelScope, int] = {}
        self._drained: anyio.Event = anyio.Event()
        self._drained.set()
        self._document_observer: bool = False
        self.recovered_replies: int = 0

    @property
    def epoch(self) -> int:
        """Return the exact nested transport epoch."""
        return self._epoch

    def retired_failed_epoch(self, epoch: int) -> bool:
        """Accept private fallback only after the exact failed child is drained and closed."""
        return (
            self.failed_epoch(epoch)
            and self._closing
            and not self._active
            and not self._pending_waiters
            and self._drained.is_set()
            and self._closed.is_set()
            and self._session is None
        )

    def successor(self) -> BackendConnection:
        """Stage an isolated transport without disturbing the retired read route."""
        if not self.retired_failed_epoch(self.epoch):
            message = "The previous transport has not fully retired."
            raise RuntimeError(message)
        staged = BackendConnection(self._tasks)
        staged.prepare_private_results = self.prepare_private_results
        staged._epoch = self.epoch
        staged._closed.set()
        return staged

    @property
    def transport_lost(self) -> bool:
        """A failed current epoch must not admit backend work."""
        return self._epoch != 0 and self._epoch == self._lost_epoch

    @property
    def ready(self) -> bool:
        """Expose a tool surface only for the initialized, nonclosing live epoch."""
        return self._session is not None and not self.transport_lost and not self._closing

    def failed_epoch(self, epoch: int) -> bool:
        """Only the same failed epoch is eligible for lifecycle retirement."""
        return self.transport_lost and self._epoch == epoch

    def _signal_loss(self, epoch: int) -> None:
        if epoch == self._epoch and not self._closing and self._lost_epoch != epoch:
            self._lost_epoch = epoch
            old = self._changed
            self._changed = anyio.Event()
            old.set()
            if self._pending_waiters:
                _ = self._tasks.start_soon(self._drain_failed_waiters, epoch)

    async def _drain_failed_waiters(self, epoch: int) -> None:
        """Only a proven transport loss may cancel the remaining local SDK waits."""
        # Normal calls have no timer or background task. Give the actual SDK
        # receive loop a short chance to deliver an already accepted response.
        with anyio.move_on_after(LOSS_DRAIN_GRACE):
            await self._drained.wait()
        if self.failed_epoch(epoch):
            for waiter, admitted_epoch in tuple(self._pending_waiters.items()):
                if admitted_epoch == epoch:
                    # Pinned MCP send_request cancellation only retires its local
                    # response waiter. It sends no cancellation/interrupt message.
                    waiter.cancel()

    async def wait_loss(self, after: int) -> int:
        """No idle polling: observe a monotonic transport-failure event."""
        while self._lost_epoch <= after:
            await self._changed.wait()
        return self._lost_epoch

    async def _relay_receives(
        self,
        reader: MemoryObjectReceiveStream[SessionMessage | Exception],
        writer: MemoryObjectSendStream[SessionMessage | Exception],
        epoch: int,
    ) -> None:
        # Observe actual transport EOF before the SDK consumes its close event.
        # Zero-buffer relay keeps message order and backpressure.
        async with reader, writer:
            try:
                async for message in reader:
                    if isinstance(message, SessionMessage) and isinstance(
                        message.message.root, JSONRPCError
                    ):
                        # The SDK passes this exact ErrorData to McpError. Its
                        # locally synthesized EOF has no wire object, even
                        # when every field of a real peer error is identical.
                        error = message.message.root.error
                        if error.code == CONNECTION_CLOSED:
                            self._peer_errors[id(error)] = error
                    await writer.send(message)
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                pass
            finally:
                self._signal_loss(epoch)

    def select_document_observer(self, info: SessionInfo, *, enabled: bool) -> None:
        """Choose the optional exact bundled observer before first child startup."""
        if self._session is not None:
            return
        self._document_observer = enabled and matches_document_source(
            Path(info.state_dir), "document_backend_observer.py", 64 * 1024
        )

    @property
    def document_observer_ready(self) -> bool:
        """Use only the actual selected child's typed private observer."""
        return (
            self._document_observer
            and self.ready
            and any(tool.name == DOCUMENT_CHILD_TOOL for tool in self.tools)
        )

    async def preload(self, target: BackendTarget, token: str) -> None:
        """Overlap isolated SDK imports with a new server launch, without a selection."""
        await self.discard_preload()
        try:
            pending = _Preload(
                _parameters(target, token, managed=True, prepared=self.prepare_private_results)
            )
            # Do not let caller cancellation separate ownership from registration.
            with anyio.CancelScope(shield=True):
                await self._tasks.start(pending.hold)
                self._preloaded = pending
        except (OSError, RuntimeError, ValueError, ExceptionGroup):
            # No request was sent. A normal, verified launch is still possible.
            return

    async def discard_preload(self) -> None:
        """Reap an unused child, including on failed or cancelled startup."""
        pending, self._preloaded = self._preloaded, None
        if pending is not None:
            await pending.close()

    @asynccontextmanager
    async def _stdio(self, params: StdioServerParameters) -> AsyncGenerator[_Streams, None]:
        pending, self._preloaded = self._preloaded, None
        if pending is not None:
            try:
                # Includes the interpreter, project, URL, credential, command,
                # managed source digest and the complete sanitized environment.
                if pending.matches(params) and pending.streams is not None:
                    yield pending.streams
                    return
            finally:
                await pending.close()
        async with _private_stdio(params) as streams:
            yield streams

    async def start(self, info: SessionInfo, token: str) -> None:
        """Start the backend with the selected interpreter and private credentials."""
        if self._session is not None:
            if self.transport_lost or self._closing:
                message = (
                    "The backend transport is being retired; its operations were not replayed."
                )
                raise RuntimeError(message)
            return
        if self._active or self._pending_waiters or (self._epoch and not self._closed.is_set()):
            message = "The previous backend has not finished closing."
            raise RuntimeError(message)
        params = _parameters(
            info, token, managed=self._document_observer, prepared=self.prepare_private_results
        )
        self._epoch += 1
        self._closing = False
        self._stop = anyio.Event()
        self._closed = anyio.Event()
        try:
            await self._tasks.start(self._run, params, self._epoch)
        except BaseException:
            # A retired task group can refuse to launch _run altogether.
            # In that case no owner exists to signal stop() in its finally.
            if self._session is None:
                self._closed.set()
            raise

    async def _run(
        self,
        params: StdioServerParameters,
        epoch: int,
        *,
        task_status: TaskStatus[None],
    ) -> None:
        started = False
        try:
            async with (
                self._stdio(params) as (reader, writer),
                anyio.create_task_group() as relay,
            ):
                forward, observed = anyio.create_memory_object_stream[SessionMessage | Exception](0)
                _ = relay.start_soon(self._relay_receives, reader, forward, epoch)
                try:
                    async with _BackendSession(
                        observed, writer, read_timeout_seconds=timedelta(seconds=_REPLY_TIMEOUT)
                    ) as session:
                        session.private = self.prepare_private_results and self._document_observer
                        _ = await session.initialize()
                        # Only the verified document profile pins this contract.
                        # Older sessions still negotiate their original SDK schemas.
                        advertised = (await session.list_tools()).tools
                        self.tools = (
                            bind_document_tools(advertised)
                            if self._document_observer
                            else advertised
                        )
                        if self.transport_lost:
                            message = "Backend transport closed during initialization."
                            raise RuntimeError(message)
                        self._session = session
                        started = True
                        task_status.started()
                        await self._stop.wait()
                finally:
                    relay.cancel_scope.cancel()
        except Exception:
            # A formerly initialized transport failing must not cancel the
            # controller and its durable receipt observer. The original exception
            # may contain transport credentials; expose only the bounded loss state.
            if not started:
                raise
            self._signal_loss(epoch)
        finally:
            self._session = None
            self.tools = []
            self._closed.set()

    def _admit(self, name: str) -> _StdioCall:
        session = self._session
        if self.transport_lost or self._closing:
            message = "Notebook backend transport is unavailable; no operation was replayed."
            raise RuntimeError(message)
        if session is None:
            message = "Select an environment and call start_session first."
            raise RuntimeError(message)
        if not any(tool.name == name for tool in self.tools):
            message = "The active notebook backend does not advertise this operation."
            raise RuntimeError(message)
        capture = reply_tool.get() == name and self.document_observer_ready
        return _StdioCall(session, name, _FinalReply(name) if capture else None)

    async def call(
        self,
        name: str,
        arguments: dict[str, JsonValue],
        *,
        before_send: Callable[[], None] | None = None,
    ) -> CallToolResult:
        """Forward one tool call only within the current healthy transport epoch."""
        request = self._admit(name)
        epoch = self._epoch
        if not self._active:
            self._drained = anyio.Event()
        self._active += 1
        try:
            with anyio.CancelScope() as waiter:
                self._pending_waiters[waiter] = epoch
                try:
                    if before_send is not None:
                        before_send()
                    return await request.send(arguments)
                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                    self._signal_loss(epoch)
                except McpError as error:
                    # Real JSON-RPC errors always take precedence over a copy.
                    if (
                        error.error.code != CONNECTION_CLOSED
                        or self._peer_errors.get(id(error.error)) is error.error
                        or not self.failed_epoch(epoch)
                    ):
                        raise
                finally:
                    _ = self._pending_waiters.pop(waiter)
            # Only an interrupted local waiter reaches here. External
            # cancellation must still win, even if a copy already arrived.
            await anyio.lowlevel.checkpoint_if_cancelled()
            if self.failed_epoch(epoch) and not self._closing:
                recovered = await request.recover()
                if recovered is not None:
                    self.recovered_replies += 1
                    return recovered
            message = "Notebook backend transport closed; the operation outcome may be unknown."
            raise BackendTransportLostError(message)
        finally:
            self._active -= 1
            if not self._active:
                self._drained.set()

    async def stop(self) -> None:
        """Retire backend transport after active calls settle, without stopping Jupyter."""
        await self.discard_preload()
        if self._epoch:
            self._closing = True
            await self._drained.wait()
            self._stop.set()
            await self._closed.wait()
