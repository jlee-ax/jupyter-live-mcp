# Copyright (c) 2026 jlee-ax
"""Exact per-host SDK tool-list invalidation, independent of receipt observation."""

from __future__ import annotations

import os
import signal
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, cast

import anyio
import httpx2
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import NotificationOptions
from mcp.server.session import ServerSession
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from mcp.types import (
    CallToolResult,
    CancelledNotification,
    CancelledNotificationParams,
    ClientNotification,
    JSONRPCRequest,
    TextContent,
    Tool,
)

# diff-guard-ok: actual shared host-recorder test helper, no runtime imports.
from test_automatic_lifecycle import (  # pyright: ignore[reportImplicitRelativeImport]
    HostNotificationRecorder,
    public_tool_names,
)

# diff-guard-ok: pytest collects this exact existing fixture module.
from test_continuity_integration import text  # pyright: ignore[reportImplicitRelativeImport]
from test_execution_receipts import (  # pyright: ignore[reportImplicitRelativeImport]
    GEN,
    TOKEN,
    fake_environment_matches,
    fake_generation,
    peer,
    record,
    selected,
)
from typing_extensions import override

from jupyter_live_mcp.controller import Controller, management_tools
from jupyter_live_mcp.execution_ledger import ExecutionLedger
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.server import create_server
from jupyter_live_mcp.session_registry import SessionLease
from jupyter_live_mcp.tool_notifications import ToolChangeNotifier

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from pydantic import JsonValue

    from jupyter_live_mcp.backend import BackendConnection
    from jupyter_live_mcp.environment_models import EnvironmentInfo
    from jupyter_live_mcp.runtime_models import SessionInfo

_TOY = r"""
import os
from pathlib import Path
from mcp.server.fastmcp import FastMCP
server = FastMCP("isolated notification transport fixture")

@server.tool()
def list_notebooks(value: PARAMETER_TYPE) -> int:
    with Path("notification-tool-invocations").open("a", encoding="utf-8") as fixture:
        fixture.write(repr(value) + "\n")
    return os.getpid()

server.run()
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@asynccontextmanager
async def host(recorder: HostNotificationRecorder) -> AsyncGenerator[ClientSession]:
    """Use the actual per-connection production factory and distinct SDK sessions."""
    server = create_server()
    send, incoming = anyio.create_memory_object_stream[SessionMessage](8)
    outgoing, receive = anyio.create_memory_object_stream[SessionMessage](8)
    options = server.create_initialization_options(
        notification_options=NotificationOptions(tools_changed=True),
    )
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(server.run, incoming, outgoing, options)
        try:
            async with ClientSession(
                receive,
                send,
                read_timeout_seconds=timedelta(seconds=10),
                message_handler=recorder.handle,
            ) as client:
                initialized = await client.initialize()
                assert initialized.capabilities.tools is not None
                assert initialized.capabilities.tools.listChanged is True
                yield client
        finally:
            await send.aclose()
            tasks.cancel_scope.cancel()


def _toy_params(**kwargs: object) -> StdioServerParameters:
    # Two actual toy child transports intentionally expose differing schemas.
    # No claim is made about different real Datalayer package schemas.
    cwd = kwargs.get("cwd")
    assert isinstance(cwd, str)
    name = Path(cwd).name
    assert name in {"owner-a", "owner-b"}
    parameter_type = "str" if name == "owner-a" else "int"
    return StdioServerParameters(
        command=sys.executable,
        args=["-I", "-c", _TOY.replace("PARAMETER_TYPE", parameter_type)],
        cwd=cwd,
        env={"PATH": os.environ["PATH"]},
    )


def value_schema_type(tool: Tool) -> object:
    properties = cast("object", tool.inputSchema.get("properties"))
    assert isinstance(properties, dict)
    value = cast("dict[str, object]", properties).get("value")
    assert isinstance(value, dict)
    return cast("dict[str, object]", value).get("type")


async def _receipt_generation(info: SessionInfo, token: str) -> str:
    assert token == TOKEN
    assert info.kernel_generation == GEN
    return GEN


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-private receipt and exact toy child signal")
# diff-guard-ok: preserve exact independent SDK, owner, held lock and autonomous receipt order.
async def test_two_actual_sdk_hosts_notify_only_failed_controller_before_drain(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real MCP sessions and backend EOF, exact SQLite receipts, synthetic queue peers."""
    root_a, root_b = tmp_path / "owner-a", tmp_path / "owner-b"
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution.receipt_generation", _receipt_generation
    )
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _toy_params)
    with peer() as fixture_a, peer() as fixture_b:
        info_a, env_a = selected(root_a, fixture_a)
        info_b, env_b = selected(root_b, fixture_b)
        assert env_a == env_b

        def selected_environment(_path: Path) -> EnvironmentInfo:
            return env_a

        monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", selected_environment)
        roots = iter((root_a, root_b))
        monkeypatch.setattr(
            "jupyter_live_mcp.server.SessionManager", lambda: SessionManager(next(roots))
        )
        controllers: list[Controller] = []

        def capture(backend: BackendConnection, runtime: SessionManager) -> Controller:
            controller = Controller(backend, runtime)
            controllers.append(controller)
            return controller

        monkeypatch.setattr("jupyter_live_mcp.server.Controller", capture)
        rec_a, rec_b = HostNotificationRecorder(), HostNotificationRecorder()
        base = {tool.name for tool in management_tools()}
        async with host(rec_a) as a, host(rec_b) as b:
            assert await public_tool_names(a) == base
            assert await public_tool_names(b) == base
            for client, info, events in ((a, info_a, rec_a), (b, info_b, rec_b)):
                attached = await client.call_tool(
                    "attach_session",
                    {
                        "state_dir": info.state_dir,
                        "project": info.project,
                        "python_path": info.python,
                    },
                )
                assert not attached.isError, text(attached)
                await events.wait_count(1)
                assert await public_tool_names(client) == base | {"list_notebooks"}
            assert len(controllers) == 2
            ca, cb = controllers
            a_schema = next(
                tool for tool in (await a.list_tools()).tools if tool.name == "list_notebooks"
            )
            b_schema = next(
                tool for tool in (await b.list_tools()).tools if tool.name == "list_notebooks"
            )
            assert value_schema_type(a_schema) == "string"
            assert value_schema_type(b_schema) == "integer"

            # B's latest list must not poison A's schema validation. Prove the
            # opposite invalid argument is rejected before either actual toy.
            a_valid = await a.call_tool("list_notebooks", {"value": "alpha"})
            b_valid = await b.call_tool("list_notebooks", {"value": 7})
            assert not a_valid.isError, text(a_valid)
            assert not b_valid.isError, text(b_valid)
            pid_a, pid_b = int(text(a_valid)), int(text(b_valid))
            assert pid_a != pid_b
            assert (await a.call_tool("list_notebooks", {"value": 7})).isError
            assert (await b.call_tool("list_notebooks", {"value": "alpha"})).isError
            a_invocations = anyio.Path(root_a / "notification-tool-invocations")
            b_invocations = anyio.Path(root_b / "notification-tool-invocations")
            assert (await a_invocations.read_text(encoding="utf-8")).splitlines() == ["'alpha'"]
            assert (await b_invocations.read_text(encoding="utf-8")).splitlines() == ["7"]
            op = str(uuid.uuid4())
            submitted = record(
                await a.call_tool(
                    "submit_tracked_code", {"operation_id": op, "code": "notification fixture"}
                )
            )
            assert submitted.state == "SUBMITTED"
            assert submitted.uid is not None
            fixture_a.progress[submitted.uid] = "running"

            # This is the actual controller lock used for lifecycle/receipt work.
            # Keep it held across the real EOF: the notifier and fresh discovery
            # must not wait for retirement or for any host repair/status call.
            # diff-guard-ok: test actual controller lock; not a production bypass.
            async with ca._lock:  # pyright: ignore[reportPrivateUsage]
                os.kill(pid_a, signal.SIGKILL)
                await rec_a.wait_count(2)
                assert ca.backend.transport_lost
                assert "list_notebooks" in {tool.name for tool in ca.backend.tools}
                assert await public_tool_names(a) == base
                assert await public_tool_names(b) == base | {"list_notebooks"}
                assert int(text(await b.call_tool("list_notebooks", {"value": 8}))) == pid_b
                assert rec_b.count == 1
                assert not cb.backend.transport_lost
                assert fixture_a.gets == 0
            denied = await a.call_tool("list_notebooks", {"value": "stale"})
            assert denied.isError
            with anyio.fail_after(10):
                while fixture_a.gets < 1:  # noqa: ASYNC110
                    await anyio.sleep(0.05)
            _ = fixture_a.progress.pop(submitted.uid)
            with anyio.fail_after(10):
                while True:
                    observed = await run_sync(ExecutionLedger(Path(info_a.state_dir)).read, op)
                    if observed.state == "OBSERVED":
                        break
                    assert observed.state in {"SUBMITTED", "RECONCILING"}
                    await anyio.sleep(0.05)
            saved = record(
                await a.call_tool(
                    "read_execution_receipt", {"state_dir": info_a.state_dir, "operation_id": op}
                )
            )
            assert saved == observed
            assert saved.uid == submitted.uid
            assert saved.receipt is not None
            assert saved.receipt.status == "ok"
            assert fixture_a.posts == 1
            assert fixture_a.effects["notification fixture"] == 1
            assert fixture_b.posts == fixture_b.gets == 0
            assert ca.runtime.info == info_a
            assert cb.runtime.info == info_b
            assert not ca.backend.ready
            assert cb.backend.ready
            assert rec_a.count == 2
            assert rec_b.count == 1
            assert await public_tool_names(a) == base
            assert await public_tool_names(b) == base | {"list_notebooks"}

            # Independently requested lifecycle operations still invalidate
            # actual surface changes, not repetitions of the same state.
            detached = await b.call_tool("detach_session", {})
            assert not detached.isError
            await rec_b.wait_count(2)
            assert await public_tool_names(b) == base
            repeated = await b.call_tool("detach_session", {})
            assert not repeated.isError
            assert await public_tool_names(b) == base
            rec_b.changed = anyio.Event()
            with anyio.move_on_after(0.25):
                await rec_b.changed.wait()
            assert rec_b.count == 2
            assert rec_a.count == 2
            attached = await b.call_tool(
                "attach_session",
                {
                    "state_dir": info_b.state_dir,
                    "project": info_b.project,
                    "python_path": info_b.python,
                },
            )
            assert not attached.isError
            await rec_b.wait_count(3)
            assert await public_tool_names(b) == base | {"list_notebooks"}
            assert int(text(await b.call_tool("list_notebooks", {"value": 9}))) != pid_b
            assert cb.runtime.info == info_b
            assert rec_a.count == 2
            assert (await a_invocations.read_text(encoding="utf-8")).splitlines() == ["'alpha'"]
            assert (await b_invocations.read_text(encoding="utf-8")).splitlines() == ["7", "8", "9"]
        for info in (info_a, info_b):
            lease = SessionLease.acquire(Path(info.state_dir))
            lease.close()


@pytest.mark.anyio
async def test_tool_invalidation_deduplicates_and_bounds_host_backpressure() -> None:
    changes = ToolChangeNotifier()
    surface = [Tool(name="one", inputSchema={"type": "object"})]
    attempts = 0
    began, timed_out, second = anyio.Event(), anyio.Event(), anyio.Event()

    def tools() -> list[Tool]:
        return surface

    async def send() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            began.set()
            try:
                await anyio.sleep_forever()
            finally:
                timed_out.set()
        else:
            second.set()

    async def foreign() -> None:
        raise AssertionError

    changes.bind(send, tools)
    with pytest.raises(RuntimeError, match="context changed"):
        changes.bind(foreign, tools)
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(changes.run)
        changes.observe()  # no actual visible change
        surface.append(Tool(name="two", inputSchema={"type": "object"}))
        changes.observe()
        with anyio.fail_after(1):
            await began.wait()
        # This transition is coalesced while the first host send is blocked.
        # The caller can continue independently, and the sender still times out.
        _ = surface.pop()
        changes.observe()
        changes.observe()
        with anyio.fail_after(2):
            await timed_out.wait()
            await second.wait()
        assert attempts == 2
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_closed_host_does_not_retry_or_switch_session() -> None:
    changes = ToolChangeNotifier()
    surface = [Tool(name="one", inputSchema={"type": "object"})]
    calls = 0
    reached = anyio.Event()

    async def send() -> None:
        nonlocal calls
        calls += 1
        reached.set()
        raise anyio.BrokenResourceError

    def tools() -> list[Tool]:
        return surface

    changes.bind(send, tools)
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(changes.run)
        surface.clear()
        changes.observe()
        with anyio.fail_after(1):
            await reached.wait()
            await changes.drain_through(changes.watermark)
        # An actual invalidation must not revive a known closed host.
        surface.append(Tool(name="next", inputSchema={"type": "object"}))
        changes.observe()
        await anyio.lowlevel.checkpoint()
        assert calls == 1
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_notification_callback_or_snapshot_failure_never_cancels_owner(
    caplog: pytest.LogCaptureFixture,
) -> None:
    changes = ToolChangeNotifier()
    surface = [Tool(name="one", inputSchema={"type": "object"})]
    failed_snapshot = False
    deliveries = 0
    first, second = anyio.Event(), anyio.Event()

    def tools() -> list[Tool]:
        if failed_snapshot:
            message = "unavailable synthetic discovery metadata"
            raise ValueError(message)
        return surface

    async def send() -> None:
        nonlocal deliveries
        deliveries += 1
        if deliveries == 1:
            first.set()
            message = "unexpected synthetic host callback failure"
            raise ValueError(message)
        second.set()

    changes.bind(send, tools)
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(changes.run)
        failed_snapshot = True
        surface.clear()
        changes.observe()  # no verified transition; owner must continue
        failed_snapshot = False
        changes.observe()
        with anyio.fail_after(1):
            await first.wait()
            await changes.drain_through(changes.watermark)
        changes.observe()  # same surface cannot retry the failed message
        surface.append(Tool(name="two", inputSchema={"type": "object"}))
        changes.observe()
        with anyio.fail_after(1):
            await second.wait()
        assert deliveries == 2
        assert "Tool inventory change could not be evaluated." in caplog.text
        assert "Tool inventory notification delivery failed." in caplog.text
        assert "synthetic" not in caplog.text
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_initial_snapshot_failure_does_not_reject_host_or_fake_change(
    caplog: pytest.LogCaptureFixture,
) -> None:
    changes = ToolChangeNotifier()
    surface = [Tool(name="one", inputSchema={"type": "object"})]
    unavailable = True
    deliveries = 0
    delivered = anyio.Event()

    def tools() -> list[Tool]:
        if unavailable:
            message = "synthetic initial snapshot unavailable"
            raise ValueError(message)
        return surface

    async def send() -> None:
        nonlocal deliveries
        deliveries += 1
        delivered.set()

    # Binding is ancillary, so an unprovable snapshot must not reject a
    # management operation. A later valid baseline must not fake a transition.
    changes.bind(send, tools)
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(changes.run)
        unavailable = False
        changes.observe()
        await anyio.lowlevel.checkpoint()
        assert deliveries == 0
        surface.clear()
        changes.observe()
        with anyio.fail_after(1):
            await delivered.wait()
        assert deliveries == 1
        assert "Initial tool inventory could not be evaluated." in caplog.text
        assert "synthetic" not in caplog.text
        tasks.cancel_scope.cancel()


async def _expect_no_new_notification(recorder: HostNotificationRecorder, count: int) -> None:
    recorder.changed = anyio.Event()
    with anyio.move_on_after(0.15):
        await recorder.changed.wait()
    assert recorder.count == count


@pytest.mark.anyio
@pytest.mark.parametrize("via_cache_fill", [False, True])
async def test_actual_host_list_baseline_and_internal_sdk_cache_fill(  # noqa: PLR0915
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    *,
    via_cache_fill: bool,
) -> None:
    """A returned list proves the baseline; an internal cache fill cannot hide a change."""
    surface_extra = False
    discovery_fails = False
    discovery_calls = 0
    controllers: list[Controller] = []
    original_snapshot = ToolChangeNotifier._snapshot  # pyright: ignore[reportPrivateUsage]
    original_result = ToolChangeNotifier._result_snapshot  # pyright: ignore[reportPrivateUsage]
    fail_next = True
    fallback_calls = 0

    class SurfaceController(Controller):
        @override
        def tools(self) -> list[Tool]:
            nonlocal discovery_calls
            discovery_calls += 1
            if discovery_fails:
                message = "synthetic bad discovery"
                raise ValueError(message)
            tools = super().tools()
            if surface_extra:
                tools.append(Tool(name="list_notebooks", inputSchema={"type": "object"}))
            return tools

    def capture(backend: BackendConnection, runtime: SessionManager) -> Controller:
        controller = SurfaceController(backend, runtime)
        controllers.append(controller)
        return controller

    def snapshot(tools: list[Tool]) -> tuple[str, ...]:
        nonlocal fail_next
        if fail_next:
            fail_next = False
            message = "synthetic ancillary serialization"
            raise ValueError(message)
        return original_snapshot(tools)

    def result_snapshot(tools: list[Tool]) -> tuple[str, ...]:
        nonlocal fallback_calls
        fallback_calls += 1
        return original_result(tools)

    monkeypatch.setattr("jupyter_live_mcp.server.Controller", capture)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: SessionManager(tmp_path))
    # diff-guard-ok: actual SDK/production list path with ancillary snapshot faults.
    monkeypatch.setattr(ToolChangeNotifier, "_snapshot", staticmethod(snapshot))
    monkeypatch.setattr(ToolChangeNotifier, "_result_snapshot", staticmethod(result_snapshot))
    recorder = HostNotificationRecorder()
    base = {tool.name for tool in management_tools()}
    async with host(recorder) as client:
        # Exactly one list reaches the host despite the failed primary
        # fingerprint. The independent SDK result captures that same baseline.
        assert await public_tool_names(client) == base
        assert discovery_calls == fallback_calls == 1
        await _expect_no_new_notification(recorder, 0)

        # No second list is necessary. A cache miss evaluates the changed
        # surface through the same official handler; it cannot swallow the event.
        surface_extra = True
        if via_cache_fill:
            rejected = await client.call_tool("list_notebooks", {})
            assert rejected.isError
        else:
            controllers[0].tool_changes.observe()
        assert discovery_calls == 2
        await recorder.wait_count(1)
        controllers[0].tool_changes.observe()
        await _expect_no_new_notification(recorder, 1)
        assert await public_tool_names(client) == base | {"list_notebooks"}

        # Known B, failed optional observation, then a genuine returned A
        # with its primary fingerprint failing again. The exact fallback
        # records A, and a later return to B must not be suppressed.
        surface_extra = False
        discovery_fails = True
        controllers[0].tool_changes.observe()
        discovery_fails = False
        fail_next = True
        assert await public_tool_names(client) == base
        assert fallback_calls == 2
        await recorder.wait_count(2)
        controllers[0].tool_changes.observe()
        await _expect_no_new_notification(recorder, 2)
        surface_extra = True
        controllers[0].tool_changes.observe()
        await recorder.wait_count(3)

        # A fallback of the same actual surface is not a false transition.
        fail_next = True
        assert await public_tool_names(client) == base | {"list_notebooks"}
        assert fallback_calls == 3
        await _expect_no_new_notification(recorder, 3)
        assert "synthetic" not in caplog.text


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-private actual toy backend and registry")
@pytest.mark.parametrize("final_verified", [False, True])
# diff-guard-ok: keep exact real SDK, owned saved session, provisional barrier and release together.
async def test_actual_host_attach_never_advertises_or_admits_provisional_backend(  # noqa: C901,PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, final_verified: bool
) -> None:
    """Only a completed attach exposes the notebook toolkit; failed attach has no fake event."""
    entered, release, notebook_received = anyio.Event(), anyio.Event(), anyio.Event()
    root = tmp_path / "owner-a"
    controllers: list[Controller] = []
    attached: list[CallToolResult] = []
    notebook: list[CallToolResult] = []

    class CrossingController(Controller):
        @override
        async def call(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
            if name == "list_notebooks":
                notebook_received.set()
            return await super().call(name, args)

    def capture(backend: BackendConnection, runtime: SessionManager) -> Controller:
        controller = CrossingController(backend, runtime)
        controllers.append(controller)
        return controller

    async def final_check(runtime: SessionManager) -> None:
        assert runtime.info is not None
        entered.set()
        await release.wait()
        if not final_verified:
            message = "synthetic final generation mismatch"
            raise SessionRuntimeError(message)

    async def failed_repeat(_runtime: SessionManager) -> None:
        message = "synthetic repeated verification failure"
        raise SessionRuntimeError(message)

    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _toy_params)
    monkeypatch.setattr("jupyter_live_mcp.runtime.SessionManager.ensure_generation", final_check)
    monkeypatch.setattr("jupyter_live_mcp.server.Controller", capture)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: SessionManager(root))
    with peer() as fixture:
        info, env = selected(root, fixture)

        def selected_environment(_path: Path) -> EnvironmentInfo:
            return env

        monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", selected_environment)
        recorder = HostNotificationRecorder()
        base = {tool.name for tool in management_tools()}
        marker = anyio.Path(root / "notification-tool-invocations")
        async with host(recorder) as client:
            assert await public_tool_names(client) == base

            async def attach() -> None:
                attached.append(
                    await client.call_tool(
                        "attach_session",
                        {
                            "state_dir": info.state_dir,
                            "project": info.project,
                            "python_path": info.python,
                        },
                    )
                )

            async def pending_notebook() -> None:
                notebook.append(
                    await client.call_tool("list_notebooks", {"value": "after-final-check"})
                )

            async with anyio.create_task_group() as tasks:
                _ = tasks.start_soon(attach)
                try:
                    with anyio.fail_after(10):
                        await entered.wait()
                    controller = controllers[0]
                    assert controller.backend.ready
                    assert controller.runtime.info == info
                    assert "list_notebooks" in {tool.name for tool in controller.backend.tools}
                    # The actual ready toy backend and saved record are
                    # provisional until the final generation fence returns.
                    assert await public_tool_names(client) == base
                    await _expect_no_new_notification(recorder, 0)
                    # An actual concurrent host call reaches Controller.call,
                    # but the lock prevents operation admission before the fence.
                    _ = tasks.start_soon(pending_notebook)
                    with anyio.fail_after(10):
                        await notebook_received.wait()
                    assert not notebook
                    assert not await marker.exists()
                finally:
                    release.set()
            assert len(attached) == len(notebook) == 1
            controller = controllers[0]
            assert fixture.posts == fixture.gets == 0
            if not final_verified:
                assert attached[0].isError
                assert notebook[0].isError
                assert not await marker.exists()
                assert not controller.backend.ready
                assert controller.runtime.info is None
                assert await public_tool_names(client) == base
                await _expect_no_new_notification(recorder, 0)
            else:
                assert not attached[0].isError, text(attached[0])
                assert not notebook[0].isError, text(notebook[0])
                await recorder.wait_count(1)
                assert await public_tool_names(client) == base | {"list_notebooks"}
                assert (await marker.read_text(encoding="utf-8")).splitlines() == [
                    "'after-final-check'"
                ]
                # Failed idempotent verification does not silently revoke a
                # previously confirmed, existing selected owner or start another.
                monkeypatch.setattr(
                    "jupyter_live_mcp.runtime.SessionManager.ensure_generation", failed_repeat
                )
                repeated = await client.call_tool(
                    "start_session", {"project": info.project, "python_path": info.python}
                )
                assert repeated.isError
                assert controller.runtime.info == info
                assert controller.backend.ready
                assert await public_tool_names(client) == base | {"list_notebooks"}
                await _expect_no_new_notification(recorder, 1)
                detached = await client.call_tool("detach_session", {})
                assert not detached.isError, text(detached)
                await recorder.wait_count(2)
                assert await public_tool_names(client) == base
            assert await anyio.Path(info.token_file).exists()
            SessionLease.acquire(Path(info.state_dir)).close()


def test_sdk_list_fingerprint_matches_structural_tool_fields() -> None:
    """The actual result and per-tool representations have one canonical meaning."""
    # diff-guard-ok: exact actual SDK Tool objects, public JSON schema and metadata.
    tools = [
        *management_tools(),
        Tool(
            name="fixture",
            title="한글",
            description="canonical structure",
            inputSchema={
                "properties": {"amount": {"minimum": 0, "type": "integer"}},
                "type": "object",
            },
            outputSchema={"type": "object", "additionalProperties": True},
        ),
    ]
    primary = ToolChangeNotifier._snapshot  # pyright: ignore[reportPrivateUsage]
    fallback = ToolChangeNotifier._result_snapshot  # pyright: ignore[reportPrivateUsage]
    assert primary(tools) == fallback(tools)
    # Field ordering inside an otherwise identical schema is not a change.
    last = tools[-1].model_copy(
        update={
            "inputSchema": {
                "type": "object",
                "properties": {
                    "amount": {
                        "type": "integer",
                        "minimum": 0,
                    }
                },
            }
        }
    )
    equivalent = [*tools[:-1], last]
    assert primary(equivalent) == fallback(equivalent) == primary(tools)
    assert primary(tools[:-1]) != fallback(tools)


@pytest.mark.anyio
async def test_actual_host_unknown_list_invalidates_conservatively_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """Both fingerprints unavailable for a returned list require one generic invalidation."""
    unavailable = True
    surface_extra = False
    controllers: list[Controller] = []
    primary = ToolChangeNotifier._snapshot  # pyright: ignore[reportPrivateUsage]
    fallback = ToolChangeNotifier._result_snapshot  # pyright: ignore[reportPrivateUsage]

    class SurfaceController(Controller):
        @override
        def tools(self) -> list[Tool]:
            tools = super().tools()
            if surface_extra:
                tools.append(Tool(name="list_notebooks", inputSchema={"type": "object"}))
            return tools

    def capture(backend: BackendConnection, runtime: SessionManager) -> Controller:
        controller = SurfaceController(backend, runtime)
        controllers.append(controller)
        return controller

    def primary_snapshot(tools: list[Tool]) -> tuple[str, ...]:
        if unavailable:
            message = "synthetic primary fingerprint failure"
            raise ValueError(message)
        return primary(tools)

    def result_snapshot(tools: list[Tool]) -> tuple[str, ...]:
        if unavailable:
            message = "synthetic result fingerprint failure"
            raise ValueError(message)
        return fallback(tools)

    monkeypatch.setattr("jupyter_live_mcp.server.Controller", capture)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: SessionManager(tmp_path))
    # diff-guard-ok: the actual host receives its list; only both notification fingerprints fail.
    monkeypatch.setattr(ToolChangeNotifier, "_snapshot", staticmethod(primary_snapshot))
    monkeypatch.setattr(ToolChangeNotifier, "_result_snapshot", staticmethod(result_snapshot))
    recorder = HostNotificationRecorder()
    base = {tool.name for tool in management_tools()}
    async with host(recorder) as client:
        assert await public_tool_names(client) == base
        await _expect_no_new_notification(recorder, 0)
        unavailable = False
        controllers[0].tool_changes.observe()
        await recorder.wait_count(1)
        controllers[0].tool_changes.observe()
        await _expect_no_new_notification(recorder, 1)

        # The older proven A must not erase an actually returned but
        # unverified B when the next valid server inventory is A again.
        unavailable = True
        surface_extra = True
        assert await public_tool_names(client) == base | {"list_notebooks"}
        await _expect_no_new_notification(recorder, 1)
        unavailable = False
        surface_extra = False
        controllers[0].tool_changes.observe()
        await recorder.wait_count(2)
        controllers[0].tool_changes.observe()
        assert await public_tool_names(client) == base
        await _expect_no_new_notification(recorder, 2)
        assert "Initial tool inventory could not be evaluated." in caplog.text
        assert "Listed tool inventory could not be evaluated." in caplog.text
        assert "synthetic" not in caplog.text


@pytest.mark.anyio
async def test_unknown_ancillary_snapshot_before_any_list_stays_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An attempted ancillary fingerprint alone is not a prior evaluated host list."""
    changes = ToolChangeNotifier()
    surface = [Tool(name="one", inputSchema={"type": "object"})]
    unavailable = True
    deliveries = 0
    delivered = anyio.Event()
    primary = ToolChangeNotifier._snapshot  # pyright: ignore[reportPrivateUsage]
    fallback = ToolChangeNotifier._result_snapshot  # pyright: ignore[reportPrivateUsage]

    def primary_snapshot(tools: list[Tool]) -> tuple[str, ...]:
        if unavailable:
            message = "synthetic observation failure"
            raise ValueError(message)
        return primary(tools)

    def result_snapshot(tools: list[Tool]) -> tuple[str, ...]:
        if unavailable:
            message = "synthetic result failure"
            raise ValueError(message)
        return fallback(tools)

    def tools() -> list[Tool]:
        return surface

    async def send() -> None:
        nonlocal deliveries
        deliveries += 1
        delivered.set()

    # The first bind is not an actual list handler; there is no earlier
    # evaluated list whose fingerprint must conservatively be invalidated.
    monkeypatch.setattr(ToolChangeNotifier, "_snapshot", staticmethod(primary_snapshot))
    monkeypatch.setattr(ToolChangeNotifier, "_result_snapshot", staticmethod(result_snapshot))
    changes.bind(send, tools)
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(changes.run)
        unavailable = False
        changes.observe()
        with anyio.move_on_after(0.15):
            await delivered.wait()
        assert deliveries == 0
        surface.append(Tool(name="two", inputSchema={"type": "object"}))
        changes.observe()
        with anyio.fail_after(1):
            await delivered.wait()
        assert deliveries == 1
        tasks.cancel_scope.cancel()


# A real pinned SDK stdio process running the production outer server. Only
# the controller's operation effects are synthetic; no Jupyter is launched.
_STDIO_ORDER_FIXTURE = r"""
import sys
import anyio
import httpx2
from mcp.types import CallToolResult, TextContent, Tool
from mcp.server.session import ServerSession
from jupyter_live_mcp.controller import Controller, management_tools
from jupyter_live_mcp.server import serve

delay = float(sys.argv[1])
fault = sys.argv[2]
original_send = ServerSession.send_tool_list_changed

async def delayed_send(self):
    if delay:
        await anyio.sleep(delay)
    await original_send(self)

ServerSession.send_tool_list_changed = delayed_send

def surface(self):
    tools = management_tools(self._working_dir)
    if getattr(self, "_fixture_visible", False):
        tools.append(Tool(name="list_notebooks", inputSchema={"type": "object"}))
    return tools

async def dispatch(self, name, args):
    if name in {"start_session", "attach_session"}:
        self._fixture_visible = True
    elif name in {"detach_session", "stop_session"}:
        self._fixture_visible = False
    else:
        raise RuntimeError("unexpected fixture operation")
    if name == fault:
        raise RuntimeError("changed fixture operation failed")
    return CallToolResult(content=[TextContent(type="text", text="fixture")])

Controller.tools = surface
Controller._dispatch = dispatch
anyio.run(serve)
"""


@pytest.mark.anyio
@pytest.mark.parametrize("delay", [0.0, 0.04])
@pytest.mark.parametrize(
    ("select", "finish", "fault"),
    [
        ("start_session", "detach_session", ""),
        ("attach_session", "stop_session", ""),
        ("start_session", "detach_session", "start_session"),
        ("attach_session", "stop_session", "attach_session"),
        ("start_session", "detach_session", "detach_session"),
        ("attach_session", "stop_session", "stop_session"),
    ],
)
async def test_real_sdk_stdio_explicit_response_settles_notification_before_close(
    tmp_path: Path, delay: float, select: str, finish: str, fault: str
) -> None:
    """Actual SDK immediate-close regression, natural and controlled send scheduling."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-B", "-c", _STDIO_ORDER_FIXTURE, str(delay), fault],
        env={"PATH": os.environ["PATH"], "XDG_STATE_HOME": str(tmp_path)},
        cwd=str(tmp_path),
    )
    recorder = HostNotificationRecorder()
    base = {tool.name for tool in management_tools()}
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(
            reader,
            writer,
            read_timeout_seconds=timedelta(seconds=10),
            message_handler=recorder.handle,
        ) as client:
            initialized = await client.initialize()
            assert initialized.capabilities.tools is not None
            assert initialized.capabilities.tools.listChanged is True
            assert await public_tool_names(client) == base
            args = {
                "project": str(tmp_path),
                "python_path": sys.executable,
            }
            if select == "attach_session":
                args["state_dir"] = str(tmp_path)
            selected_result = await client.call_tool(select, args)
            assert bool(selected_result.isError) == (fault == select), text(selected_result)
            assert recorder.count == 1
            assert await public_tool_names(client) == base | {"list_notebooks"}
            finished = await client.call_tool(finish, {})
            assert bool(finished.isError) == (fault == finish), text(finished)
            # No extra list/notification wait before client close. The actual
            # pinned stdio consumer would raise BrokenResourceError on a
            # notification delivered late to its now closed receive stream.
            assert recorder.count == 2
        # Deterministically expose any late stdout write before closing the
        # outer transport, not a fake wait to make the assertion pass.
        await anyio.sleep(0.12)
    assert recorder.count == 2


@pytest.mark.anyio
async def test_drain_through_settles_only_captured_coalesced_watermark() -> None:
    changes = ToolChangeNotifier()
    surface = [Tool(name="one", inputSchema={"type": "object"})]
    began = [anyio.Event(), anyio.Event()]
    release = [anyio.Event(), anyio.Event()]
    settled = [anyio.Event(), anyio.Event()]
    sends = 0

    def tools() -> list[Tool]:
        return surface

    async def send() -> None:
        nonlocal sends
        index = sends
        sends += 1
        began[index].set()
        await release[index].wait()

    async def drain_more(target: int, done: anyio.Event) -> None:
        await changes.drain_through(target)
        done.set()

    changes.bind(send, tools)
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(changes.run)
        surface.append(Tool(name="two", inputSchema={"type": "object"}))
        changes.observe()
        first = changes.watermark
        with anyio.fail_after(1):
            await began[0].wait()
        _ = tasks.start_soon(drain_more, first, settled[0])
        surface.append(Tool(name="three", inputSchema={"type": "object"}))
        changes.observe()
        surface.append(Tool(name="four", inputSchema={"type": "object"}))
        changes.observe()
        second = changes.watermark
        assert second == first + 2
        _ = tasks.start_soon(drain_more, second, settled[1])
        await anyio.lowlevel.checkpoint()
        assert not any(item.is_set() for item in settled)
        release[0].set()
        with anyio.fail_after(1):
            await settled[0].wait()
            await began[1].wait()
        assert not settled[1].is_set()
        release[1].set()
        with anyio.fail_after(1):
            await settled[1].wait()
        assert sends == 2
        changes.observe()
        assert changes.watermark == second
        await changes.drain_through(second)
        await anyio.lowlevel.checkpoint()
        assert sends == 2
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_drain_waits_for_actual_terminal_timeout_without_late_retry() -> None:
    changes = ToolChangeNotifier()
    surface = [Tool(name="one", inputSchema={"type": "object"})]
    began, terminated = anyio.Event(), anyio.Event()
    sends = 0

    def tools() -> list[Tool]:
        return surface

    async def send() -> None:
        nonlocal sends
        sends += 1
        began.set()
        try:
            await anyio.sleep_forever()
        finally:
            terminated.set()

    changes.bind(send, tools)
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(changes.run)
        surface.clear()
        changes.observe()
        with anyio.fail_after(1):
            await began.wait()
        assert not terminated.is_set()
        with anyio.fail_after(2):
            await changes.drain_through(changes.watermark)
        assert terminated.is_set()
        changes.observe()
        await changes.drain_through(changes.watermark)
        await anyio.lowlevel.checkpoint()
        assert sends == 1
        tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_cancelled_drain_does_not_cancel_sender_and_shutdown_settles_newer_work() -> None:
    changes = ToolChangeNotifier()
    surface = [Tool(name="one", inputSchema={"type": "object"})]
    began, terminated, waiter_entered, waiter_finished = (
        anyio.Event(),
        anyio.Event(),
        anyio.Event(),
        anyio.Event(),
    )
    sender_scope, waiter_scope = anyio.CancelScope(), anyio.CancelScope()
    sends = 0

    def tools() -> list[Tool]:
        return surface

    async def send() -> None:
        nonlocal sends
        sends += 1
        began.set()
        try:
            await anyio.sleep_forever()
        finally:
            terminated.set()

    async def worker() -> None:
        with sender_scope:
            await changes.run()

    async def waiter() -> None:
        with waiter_scope:
            waiter_entered.set()
            await changes.drain_through(changes.watermark)
        waiter_finished.set()

    changes.bind(send, tools)
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(worker)
        surface.clear()
        changes.observe()
        with anyio.fail_after(1):
            await began.wait()
        _ = tasks.start_soon(waiter)
        with anyio.fail_after(1):
            await waiter_entered.wait()
        waiter_scope.cancel()
        with anyio.fail_after(1):
            await waiter_finished.wait()
        assert not terminated.is_set()
        surface.append(Tool(name="newer", inputSchema={"type": "object"}))
        changes.observe()
        newer = changes.watermark
        sender_scope.cancel()
        with anyio.fail_after(1):
            await changes.drain_through(newer)
        assert terminated.is_set()
        assert sends == 1
        surface.append(Tool(name="after-closed", inputSchema={"type": "object"}))
        changes.observe()
        assert changes.watermark == newer
        await changes.drain_through(newer)


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-private real toy child and receipt ledger")
# diff-guard-ok: real owner, killed backend, UID, blocked SDK sender and safe detach.
async def test_blocked_autonomous_notice_does_not_hold_owner_or_receipt_recovery(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Known receipt recovery progresses while an actual host send is backpressured."""
    root = tmp_path / "owner-a"
    controllers: list[Controller] = []
    blocked, release = anyio.Event(), anyio.Event()
    sends = 0
    original_send = ServerSession.send_tool_list_changed

    async def blocked_send(session: ServerSession) -> None:
        nonlocal sends
        sends += 1
        if sends == 2:
            blocked.set()
            await release.wait()
        await original_send(session)

    def capture(backend: BackendConnection, runtime: SessionManager) -> Controller:
        controller = Controller(backend, runtime)
        controllers.append(controller)
        return controller

    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution.receipt_generation", _receipt_generation
    )
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _toy_params)
    monkeypatch.setattr("jupyter_live_mcp.server.Controller", capture)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: SessionManager(root))
    monkeypatch.setattr(ServerSession, "send_tool_list_changed", blocked_send)
    # Controlled observation window for proving lock/receipt independence,
    # not a production deadline change. Other regressions use the actual 0.5s.
    monkeypatch.setattr("jupyter_live_mcp.tool_notifications._NOTIFICATION_TIMEOUT", 4.0)
    with peer() as fixture:
        info, env = selected(root, fixture)

        def selected_environment(_path: Path) -> EnvironmentInfo:
            return env

        monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", selected_environment)
        recorder = HostNotificationRecorder()
        base = {tool.name for tool in management_tools()}
        async with host(recorder) as client:
            assert await public_tool_names(client) == base
            attached = await client.call_tool(
                "attach_session",
                {
                    "state_dir": info.state_dir,
                    "project": info.project,
                    "python_path": info.python,
                },
            )
            assert not attached.isError, text(attached)
            assert recorder.count == 1
            pid = int(text(await client.call_tool("list_notebooks", {"value": "pid"})))
            op = str(uuid.uuid4())
            submitted = record(
                await client.call_tool(
                    "submit_tracked_code", {"operation_id": op, "code": "blocked-notice fixture"}
                )
            )
            assert submitted.uid is not None
            assert submitted.state == "SUBMITTED"
            fixture.progress[submitted.uid] = "running"
            controller = controllers[0]
            os.kill(pid, signal.SIGKILL)
            try:
                with anyio.fail_after(2):
                    await blocked.wait()
                assert controller.backend.transport_lost
                assert recorder.count == 1
                assert not release.is_set()
                _ = fixture.progress.pop(submitted.uid)
                # No manual host poll or repair; the real owned SQLite receipt
                # worker must finish while the notification callback is held.
                with anyio.fail_after(2.5):
                    while True:
                        observed = await run_sync(ExecutionLedger(Path(info.state_dir)).read, op)
                        if observed.state == "OBSERVED":
                            break
                        assert observed.state in {"SUBMITTED", "RECONCILING"}
                        await anyio.sleep(0.05)
                assert observed.uid == submitted.uid
                assert observed.receipt is not None
                assert observed.receipt.status == "ok"
                assert fixture.posts == 1
                assert fixture.gets == 1
                assert fixture.effects["blocked-notice fixture"] == 1
                assert recorder.count == 1
                assert not release.is_set()

                # Detach does not change the already hidden surface. It still
                # captures the prior outstanding watermark, releases ownership,
                # and waits for settlement outside the controller lock.
                detached: list[CallToolResult] = []

                async def detach() -> None:
                    detached.append(await client.call_tool("detach_session", {}))

                async with anyio.create_task_group() as tasks:
                    _ = tasks.start_soon(detach)
                    try:
                        with anyio.fail_after(1):
                            while controller.runtime.info is not None:  # noqa: ASYNC110
                                await anyio.sleep(0.02)
                        assert not detached
                        with anyio.fail_after(1):
                            status = await client.call_tool("session_info", {})
                        assert not status.isError
                        assert "selection_required" in text(status)
                        assert not detached
                        assert recorder.count == 1
                        assert sends == 2
                    finally:
                        release.set()
                assert len(detached) == 1
                assert not detached[0].isError, text(detached[0])
                assert recorder.count == 2
                assert await public_tool_names(client) == base
                await _expect_no_new_notification(recorder, 2)
                SessionLease.acquire(Path(info.state_dir)).close()
            finally:
                release.set()


@pytest.mark.anyio
# diff-guard-ok: actual SDK request ID from the transport, real cancellation and independent sender.
async def test_actual_sdk_cancelled_explicit_request_keeps_sender_and_lock_usable(  # noqa: C901,PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SDK cancellation emits its own error; it must not cancel the independent sender."""
    blocked, release, finished = anyio.Event(), anyio.Event(), anyio.Event()
    sends = 0
    errors: list[str] = []
    request_ids: list[int | str] = []
    original_send = ServerSession.send_tool_list_changed

    class CancelController(Controller):
        visible: bool = False

        @override
        def tools(self) -> list[Tool]:
            tools = super().tools()
            if self.visible:
                tools.append(Tool(name="list_notebooks", inputSchema={"type": "object"}))
            return tools

        @override
        async def _dispatch(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
            if name == "start_session":
                self.visible = True
            elif name == "detach_session":
                self.visible = False
            return CallToolResult(content=[TextContent(type="text", text="fixture")])

    async def blocked_send(session: ServerSession) -> None:
        nonlocal sends
        sends += 1
        if sends == 1:
            blocked.set()
            await release.wait()
        await original_send(session)

    monkeypatch.setattr("jupyter_live_mcp.server.Controller", CancelController)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: SessionManager(tmp_path))
    monkeypatch.setattr(ServerSession, "send_tool_list_changed", blocked_send)
    # Controlled schedule: actual SDK cancellation must occur while the
    # independent sender waits, not after the separate production timeout.
    monkeypatch.setattr("jupyter_live_mcp.tool_notifications._NOTIFICATION_TIMEOUT", 4.0)
    server = create_server()
    send, route = anyio.create_memory_object_stream[SessionMessage](8)
    forward, incoming = anyio.create_memory_object_stream[SessionMessage](8)
    outgoing, receive = anyio.create_memory_object_stream[SessionMessage](8)
    recorder = HostNotificationRecorder()
    options = server.create_initialization_options(
        notification_options=NotificationOptions(tools_changed=True),
    )

    async def relay_requests() -> None:
        async with route, forward:
            async for message in route:
                actual = message.message.root
                if isinstance(actual, JSONRPCRequest) and actual.method == "tools/call":
                    params = cast("dict[str, object]", actual.params or {})
                    if params.get("name") == "start_session":
                        request_ids.append(actual.id)
                await forward.send(message)

    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(relay_requests)
        _ = tasks.start_soon(server.run, incoming, outgoing, options)
        try:
            async with ClientSession(
                receive,
                send,
                read_timeout_seconds=timedelta(seconds=10),
                message_handler=recorder.handle,
            ) as client:
                _ = await client.initialize()
                base = {tool.name for tool in management_tools()}
                assert await public_tool_names(client) == base

                async def start() -> None:
                    try:
                        unexpected = await client.call_tool(
                            "start_session",
                            {"project": str(tmp_path), "python_path": sys.executable},
                        )
                        pytest.fail(f"Expected SDK cancellation, got {unexpected.isError}")
                    except McpError as error:
                        errors.append(error.error.message)
                    finally:
                        finished.set()

                _ = tasks.start_soon(start)
                with anyio.fail_after(1):
                    await blocked.wait()
                assert len(request_ids) == 1
                assert not finished.is_set()
                await client.send_notification(
                    ClientNotification(
                        root=CancelledNotification(
                            params=CancelledNotificationParams(requestId=request_ids[0])
                        )
                    )
                )
                with anyio.fail_after(1):
                    await finished.wait()
                assert errors == ["Request cancelled"]
                assert recorder.count == 0
                assert sends == 1
                assert not release.is_set()
                with anyio.fail_after(1):
                    status = await client.call_tool("session_info", {})
                assert not status.isError
                # The original explicit side effect completed; cancellation of
                # its reply wait is not a replay, rollback, or worker cancellation.
                release.set()
                await recorder.wait_count(1)
                assert await public_tool_names(client) == base | {"list_notebooks"}
                detached = await client.call_tool("detach_session", {})
                assert not detached.isError
                assert recorder.count == 2
                assert await public_tool_names(client) == base
                await _expect_no_new_notification(recorder, 2)
        finally:
            release.set()
            await send.aclose()
            tasks.cancel_scope.cancel()


# Real pinned stdio, real production list handler. The controlled failure is
# only its ancillary fingerprint of the first genuinely evaluated inventory.
_STDIO_LIST_ORDER_FIXTURE = r"""
import sys
import anyio
import httpx2
from mcp.server.session import ServerSession
from jupyter_live_mcp.server import serve
from jupyter_live_mcp.tool_notifications import ToolChangeNotifier

delay = float(sys.argv[1])
proof_fail = sys.argv[2] == "unknown"
original_snapshot = ToolChangeNotifier._snapshot
original_fallback = ToolChangeNotifier._result_snapshot
original_send = ServerSession.send_tool_list_changed

def snapshot(tools):
    if proof_fail:
        raise ValueError("fixture primary fingerprint unavailable")
    return original_snapshot(tools)

def fallback(tools):
    global proof_fail
    if proof_fail:
        proof_fail = False
        raise ValueError("fixture fallback fingerprint unavailable")
    return original_fallback(tools)

async def delayed_send(self):
    if delay:
        await anyio.sleep(delay)
    await original_send(self)

ToolChangeNotifier._snapshot = staticmethod(snapshot)
ToolChangeNotifier._result_snapshot = staticmethod(fallback)
ServerSession.send_tool_list_changed = delayed_send
anyio.run(serve)
"""


@pytest.mark.anyio
@pytest.mark.parametrize("delay", [0.0, 0.04])
@pytest.mark.parametrize("fingerprint", ["unknown", "known"])
@pytest.mark.parametrize("trigger", ["list", "cache_miss", "cache_hit"])
async def test_real_sdk_stdio_new_list_invalidation_settles_before_response(
    tmp_path: Path, delay: float, fingerprint: str, trigger: str
) -> None:
    """Actual list and SDK internal list-fill paths cannot leave their own late notice."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-B", "-c", _STDIO_LIST_ORDER_FIXTURE, str(delay), fingerprint],
        env={"PATH": os.environ["PATH"], "XDG_STATE_HOME": str(tmp_path)},
        cwd=str(tmp_path),
    )
    recorder = HostNotificationRecorder()
    base = {tool.name for tool in management_tools()}
    expected = int(fingerprint == "unknown" and trigger != "cache_hit")
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(
            reader,
            writer,
            read_timeout_seconds=timedelta(seconds=10),
            message_handler=recorder.handle,
        ) as client:
            _ = await client.initialize()
            # This genuinely returned list either establishes a fingerprint,
            # or leaves one unknown. Neither establishes a changed event yet.
            assert await public_tool_names(client) == base
            assert recorder.count == 0
            if trigger == "list":
                assert await public_tool_names(client) == base
            elif trigger == "cache_miss":
                # The real SDK validation cache invokes our list handler on
                # this absent notebook tool, and the unselected call is denied.
                rejected = await client.call_tool("list_notebooks", {})
                assert rejected.isError
            else:
                ordinary = await client.call_tool("session_info", {})
                assert not ordinary.isError
                assert "selection_required" in text(ordinary)
            # No explicit refresh or event await: the returned result itself
            # must already have settled any invalidation it just scheduled.
            assert recorder.count == expected
        await anyio.sleep(0.12)
    assert recorder.count == expected


@pytest.mark.anyio
# diff-guard-ok: actual SDK cache-fill/list, pending send and new evaluated generation.
async def test_same_list_and_cache_hits_do_not_wait_unrelated_pending_notice(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a new generation from the evaluation waits, not all outstanding work."""
    surface_extra = False
    watching = False
    controllers: list[Controller] = []
    blocked, release, evaluated = anyio.Event(), anyio.Event(), anyio.Event()
    sends = 0
    original_send = ServerSession.send_tool_list_changed

    class SurfaceController(Controller):
        @override
        def tools(self) -> list[Tool]:
            tools = super().tools()
            if surface_extra:
                tools.append(Tool(name="list_notebooks", inputSchema={"type": "object"}))
            if watching:
                evaluated.set()
            return tools

    def capture(backend: BackendConnection, runtime: SessionManager) -> Controller:
        controller = SurfaceController(backend, runtime)
        controllers.append(controller)
        return controller

    async def blocked_send(session: ServerSession) -> None:
        nonlocal sends
        sends += 1
        if sends == 1:
            blocked.set()
            await release.wait()
        await original_send(session)

    monkeypatch.setattr("jupyter_live_mcp.server.Controller", capture)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: SessionManager(tmp_path))
    monkeypatch.setattr(ServerSession, "send_tool_list_changed", blocked_send)
    # Controlled schedule only; other tests assert the real 0.5s sender cap.
    monkeypatch.setattr("jupyter_live_mcp.tool_notifications._NOTIFICATION_TIMEOUT", 4.0)
    recorder = HostNotificationRecorder()
    base = {tool.name for tool in management_tools()}
    async with host(recorder) as client:
        assert await public_tool_names(client) == base
        controller = controllers[0]
        surface_extra = True
        controller.tool_changes.observe()
        try:
            with anyio.fail_after(1):
                await blocked.wait()
            # The prior actual transition is already recorded and its send
            # is independently blocked. Neither discovering that same state
            # nor a normal cache hit creates a new generation to await.
            with anyio.fail_after(1):
                rejected = await client.call_tool("list_notebooks", {})
                assert rejected.isError
                assert await public_tool_names(client) == base | {"list_notebooks"}
                ordinary = await client.call_tool("session_info", {})
                assert not ordinary.isError
            assert sends == 1
            assert recorder.count == 0
            assert not release.is_set()

            # A real different inventory now evaluated by list_tools does
            # schedule a second generation. The response must await its
            # settlement even while the first independent send is active.
            surface_extra = False
            watching = True
            result: list[set[str]] = []

            async def refresh() -> None:
                result.append(await public_tool_names(client))

            async with anyio.create_task_group() as tasks:
                _ = tasks.start_soon(refresh)
                try:
                    with anyio.fail_after(1):
                        await evaluated.wait()
                    assert not result
                    assert sends == 1
                    assert recorder.count == 0
                finally:
                    release.set()
            assert result == [base]
            assert recorder.count == 2
            assert sends == 2
            await _expect_no_new_notification(recorder, 2)
        finally:
            release.set()


@asynccontextmanager
async def _tracked_host(
    recorder: HostNotificationRecorder, requests: list[tuple[int | str, str, str | None]]
) -> AsyncGenerator[ClientSession]:
    """Actual SDK host and server, observing request IDs at the test transport."""
    server = create_server()
    send, route = anyio.create_memory_object_stream[SessionMessage](8)
    forward, incoming = anyio.create_memory_object_stream[SessionMessage](8)
    outgoing, receive = anyio.create_memory_object_stream[SessionMessage](8)
    options = server.create_initialization_options(
        notification_options=NotificationOptions(tools_changed=True),
    )

    async def relay() -> None:
        async with route, forward:
            async for message in route:
                actual = message.message.root
                if isinstance(actual, JSONRPCRequest):
                    params = cast("dict[str, object]", actual.params or {})
                    name = params.get("name")
                    requests.append(
                        (actual.id, actual.method, name if isinstance(name, str) else None)
                    )
                await forward.send(message)

    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(relay)
        _ = tasks.start_soon(server.run, incoming, outgoing, options)
        try:
            async with ClientSession(
                receive,
                send,
                read_timeout_seconds=timedelta(seconds=10),
                message_handler=recorder.handle,
            ) as client:
                _ = await client.initialize()
                yield client
        finally:
            await send.aclose()
            tasks.cancel_scope.cancel()


async def _request_after(
    requests: list[tuple[int | str, str, str | None]],
    start: int,
    method: str,
    name: str | None,
) -> int | str:
    with anyio.fail_after(1):
        # diff-guard-ok: bounded observation of actual intercepted SDK request identity.
        while True:
            for request_id, actual_method, actual_name in requests[start:]:
                if actual_method == method and actual_name == name:
                    return request_id
            await anyio.sleep(0.01)


def _schema_tool(name: str, kind: str) -> Tool:
    return Tool(
        name=name,
        inputSchema={
            "type": "object",
            "properties": {"value": {"type": kind}},
            "required": ["value"],
        },
    )


async def _listed_schema(client: ClientSession) -> object:
    return value_schema_type(
        next(tool for tool in (await client.list_tools()).tools if tool.name == "list_notebooks")
    )


@pytest.mark.anyio
@pytest.mark.parametrize("newer_path", ["direct", "cache_fill"])
# diff-guard-ok: actual A/B SDK cache overlap, hot call, second connection, exact effects.
async def test_same_connection_list_evaluations_cannot_roll_back_newer_validation_cache(  # noqa: C901,PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newer_path: str
) -> None:
    """A delayed older actual list cannot commit its schema after a newer list/cache fill."""
    kind = "integer"
    controllers: list[Controller] = []
    evaluations = [0, 0]
    effects: list[tuple[int, str, JsonValue]] = []
    requests: list[tuple[int | str, str, str | None]] = []
    blocked, release = anyio.Event(), anyio.Event()
    older_results: list[object] = []
    newer_results: list[object] = []
    sends = 0
    original_send = ServerSession.send_tool_list_changed

    class SchemaController(Controller):
        connection: int = -1

        @override
        def tools(self) -> list[Tool]:
            evaluations[self.connection] += 1
            tools = [*super().tools(), _schema_tool("list_notebooks", kind)]
            if kind == "number":
                tools.append(_schema_tool("list_files", kind))
            return tools

        @override
        async def _dispatch(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
            if name not in {"list_notebooks", "list_files"}:
                message = "Unexpected synthetic schema fixture operation."
                raise RuntimeError(message)
            effects.append((self.connection, name, args["value"]))
            return CallToolResult(content=[TextContent(type="text", text="fixture")])

    def capture(backend: BackendConnection, runtime: SessionManager) -> Controller:
        controller = SchemaController(backend, runtime)
        controller.connection = len(controllers)
        controllers.append(controller)
        return controller

    async def delayed_send(session: ServerSession) -> None:
        nonlocal sends
        sends += 1
        if sends == 1:
            blocked.set()
            await release.wait()
        await original_send(session)

    monkeypatch.setattr("jupyter_live_mcp.server.Controller", capture)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: SessionManager(tmp_path))
    monkeypatch.setattr(ServerSession, "send_tool_list_changed", delayed_send)
    # Controlled overlap window, not production send bound.
    monkeypatch.setattr("jupyter_live_mcp.tool_notifications._NOTIFICATION_TIMEOUT", 4.0)
    rec_a, rec_b = HostNotificationRecorder(), HostNotificationRecorder()
    async with _tracked_host(rec_a, requests) as a, host(rec_b) as b:
        assert await _listed_schema(a) == "integer"
        assert await _listed_schema(b) == "integer"
        kind = "string"

        async def older() -> None:
            older_results.append(await _listed_schema(a))

        async def newer() -> None:
            if newer_path == "direct":
                newer_results.append(await _listed_schema(a))
            else:
                result = await a.call_tool("list_files", {"value": 1.25})
                assert not result.isError, text(result)
                newer_results.append("number")

        async with anyio.create_task_group() as tasks:
            _ = tasks.start_soon(older)
            try:
                with anyio.fail_after(1):
                    await blocked.wait()
                assert not older_results
                # A genuinely observed newer surface, independent of the
                # still-waiting older list handler on connection A.
                kind = "number"
                controllers[0].tool_changes.observe()
                count_before = evaluations[0]
                request_start = len(requests)
                _ = tasks.start_soon(newer)
                if newer_path == "direct":
                    _ = await _request_after(requests, request_start, "tools/list", None)
                else:
                    _ = await _request_after(requests, request_start, "tools/call", "list_files")
                # The ordinary cache hit on A and another connection's full
                # list are independent of A's older pending list serialization.
                with anyio.fail_after(1):
                    hot = await a.call_tool("list_notebooks", {"value": 7})
                    assert not hot.isError, text(hot)
                    assert await _listed_schema(b) == "number"
                assert effects == [(0, "list_notebooks", 7)]
                assert evaluations[0] == count_before
                assert not older_results
                assert not newer_results
                assert rec_b.count == 1
                assert rec_a.count == 0
            finally:
                release.set()
        assert older_results == ["string"]
        assert newer_results == ["number"]
        await rec_a.wait_count(2)
        assert rec_b.count == 1
        if newer_path == "direct":
            current = await a.call_tool("list_notebooks", {"value": 1.25})
            assert not current.isError, text(current)
        later = await a.call_tool("list_notebooks", {"value": 2.5})
        assert not later.isError, text(later)
        assert (await a.call_tool("list_notebooks", {"value": "stale-string"})).isError
        expected_mid = "list_notebooks" if newer_path == "direct" else "list_files"
        assert effects == [
            (0, "list_notebooks", 7),
            (0, expected_mid, 1.25),
            (0, "list_notebooks", 2.5),
        ]
        assert sends == 3
        await _expect_no_new_notification(rec_a, 2)


@pytest.mark.anyio
# diff-guard-ok: actual SDK CancelledNotification releases older pending list without stale cache.
async def test_cancelled_older_list_does_not_hold_or_roll_back_newer_sdk_cache(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kind = "integer"
    controllers: list[Controller] = []
    effects: list[JsonValue] = []
    requests: list[tuple[int | str, str, str | None]] = []
    blocked, release, cancelled = anyio.Event(), anyio.Event(), anyio.Event()
    errors: list[str] = []
    sends = 0
    original_send = ServerSession.send_tool_list_changed

    class SchemaController(Controller):
        @override
        def tools(self) -> list[Tool]:
            return [*super().tools(), _schema_tool("list_notebooks", kind)]

        @override
        async def _dispatch(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
            assert name == "list_notebooks"
            effects.append(args["value"])
            return CallToolResult(content=[TextContent(type="text", text="fixture")])

    def capture(backend: BackendConnection, runtime: SessionManager) -> Controller:
        controller = SchemaController(backend, runtime)
        controllers.append(controller)
        return controller

    async def delayed_send(session: ServerSession) -> None:
        nonlocal sends
        sends += 1
        if sends == 1:
            blocked.set()
            await release.wait()
        await original_send(session)

    monkeypatch.setattr("jupyter_live_mcp.server.Controller", capture)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: SessionManager(tmp_path))
    monkeypatch.setattr(ServerSession, "send_tool_list_changed", delayed_send)
    monkeypatch.setattr("jupyter_live_mcp.tool_notifications._NOTIFICATION_TIMEOUT", 4.0)
    recorder = HostNotificationRecorder()
    async with _tracked_host(recorder, requests) as client:
        assert await _listed_schema(client) == "integer"
        request_start = len(requests)
        kind = "string"

        async def older() -> None:
            try:
                _ = await client.list_tools()
                pytest.fail("Expected the older SDK list request to be cancelled.")
            except McpError as error:
                errors.append(error.error.message)
            finally:
                cancelled.set()

        async with anyio.create_task_group() as tasks:
            _ = tasks.start_soon(older)
            try:
                with anyio.fail_after(1):
                    await blocked.wait()
                request_id = await _request_after(requests, request_start, "tools/list", None)
                kind = "number"
                controllers[0].tool_changes.observe()
                await client.send_notification(
                    ClientNotification(
                        root=CancelledNotification(
                            params=CancelledNotificationParams(requestId=request_id)
                        )
                    )
                )
                with anyio.fail_after(1):
                    await cancelled.wait()
                assert errors == ["Request cancelled"]
                assert not release.is_set()
                # Same already-observed B need not wait on the independent
                # older sender. The cancelled A cannot later update the cache.
                with anyio.fail_after(1):
                    assert await _listed_schema(client) == "number"
                    current = await client.call_tool("list_notebooks", {"value": 2.5})
                assert not current.isError, text(current)
                assert effects == [2.5]
                assert sends == 1
                assert recorder.count == 0
            finally:
                release.set()
        await recorder.wait_count(2)
        later = await client.call_tool("list_notebooks", {"value": 3.5})
        assert not later.isError, text(later)
        assert (await client.call_tool("list_notebooks", {"value": "stale-string"})).isError
        assert effects == [2.5, 3.5]
        assert sends == 2
        await _expect_no_new_notification(recorder, 2)


class _ActivationFixture:
    def __init__(self, fault: str) -> None:
        self.fault: str = fault
        self.controllers: list[Controller] = []
        self.methods: list[str] = []
        self.probes: int = 0

    def capture(self, backend: BackendConnection, manager: SessionManager) -> Controller:
        controller = Controller(backend, manager)
        self.controllers.append(controller)
        return controller

    def params(self, **kwargs: object) -> StdioServerParameters:
        child = _toy_params(**kwargs)
        if self.fault != "absent":
            child.args[-1] = child.args[-1].replace(
                "def list_notebooks(value: str) -> int:",
                """def use_notebook(
    notebook_name: str, notebook_path: str, mode: str, kernel_id: str | None = None
) -> str:
    return mode

@server.tool()
def list_notebooks(value: str) -> int:""",
            )
        return child

    def lose(self) -> None:
        backend = self.controllers[0].backend
        # Inject the same asynchronous loss signal seen by the real EOF relay.
        backend._signal_loss(backend._epoch)  # pyright: ignore[reportPrivateUsage]

    async def generation(self) -> None:
        self.probes += 1
        if self.fault == "reactivate" and self.probes == 2:
            message = "Fixture generation changed during provisional activation."
            raise SessionRuntimeError(message)
        if self.fault == "generation":
            self.lose()

    async def check_failed_reactivation(self, session: ClientSession, info: SessionInfo) -> None:
        launch: dict[str, JsonValue] = {"project": info.project, "python_path": info.python}
        failed = await session.call_tool("start_session", launch)
        assert failed.isError
        assert "generation changed" in text(failed)
        assert self.probes == 2
        assert not self.controllers[0].backend.ready
        assert self.controllers[0].runtime.info == info
        for refresh in (False, True):
            if refresh:
                assert "list_notebooks" not in await public_tool_names(session)
            assert (await session.call_tool("list_notebooks", {"value": "stale"})).isError
        assert not await anyio.Path(info.project, "notification-tool-invocations").exists()
        assert not (await session.call_tool("start_session", launch)).isError
        assert "list_notebooks" in await public_tool_names(session)
        assert not (await session.call_tool("list_notebooks", {"value": "verified"})).isError

    async def fail_stop(self) -> None:
        message = "Fixture shutdown failed with the original session retained."
        raise SessionRuntimeError(message)

    def contents(self, request: httpx2.Request) -> httpx2.Response:
        self.methods.append(request.method)
        assert request.url.path == "/api/contents/check.ipynb"
        if request.method == "GET":
            if self.fault == "get":
                self.lose()
            return httpx2.Response(404)
        assert request.method == "PUT"
        return httpx2.Response(201)

    def client(self, url: str, token: str) -> httpx2.AsyncClient:
        assert token == TOKEN
        return httpx2.AsyncClient(base_url=url, transport=httpx2.MockTransport(self.contents))


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Uses the private POSIX attach fixture")
@pytest.mark.parametrize("fault", ["stop", "absent", "generation", "get", "healthy", "reactivate"])
async def test_creation_requires_current_advertised_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Neither cached nor refreshed MCP calls may create on a retired backend."""
    root = tmp_path / "owner-a"
    runtime = SessionManager(root)
    activation = _ActivationFixture(fault)
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.server.SessionManager", lambda: runtime)
    monkeypatch.setattr("jupyter_live_mcp.server.Controller", activation.capture)
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", activation.params)
    monkeypatch.setattr("jupyter_live_mcp.notebooks.create_client", activation.client)
    with peer() as fixture:
        info, env = selected(root, fixture)

        def inspect(_path: Path) -> EnvironmentInfo:
            return env

        monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", inspect)
        async with host(HostNotificationRecorder()) as session:
            attached = await session.call_tool(
                "attach_session",
                {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
            )
            assert not attached.isError, text(attached)
            assert ("use_notebook" in await public_tool_names(session)) == (fault != "absent")
            monkeypatch.setattr(runtime, "ensure_generation", activation.generation)
            if fault in {"stop", "reactivate"}:
                monkeypatch.setattr(runtime, "stop", activation.fail_stop)
                assert (await session.call_tool("stop_session", {})).isError
                assert runtime.info == info
                if fault == "reactivate":
                    await activation.check_failed_reactivation(session, info)
                    return
            args: dict[str, JsonValue] = {
                "notebook_name": "check",
                "notebook_path": "check.ipynb",
                "mode": "create",
            }
            reply = await session.call_tool("use_notebook", args)
            if fault == "healthy":
                assert not reply.isError, text(reply)
                assert text(reply) == "connect"
                assert activation.methods == ["GET", "PUT"]
            else:
                assert reply.isError
                assert "use_notebook" not in await public_tool_names(session)
                assert (await session.call_tool("use_notebook", args)).isError
                assert activation.methods == (["GET"] if fault == "get" else [])
