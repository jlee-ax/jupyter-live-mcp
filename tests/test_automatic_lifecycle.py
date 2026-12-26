# Copyright (c) 2026 jlee-ax
"""Automatic retirement and selected-receipt observation, no recovery tool calls."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import time
import uuid
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import anyio
import httpx2
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ServerNotification, ToolListChangedNotification
from pydantic import BaseModel, TypeAdapter

# diff-guard-ok: pytest top-level fixture imports; actual module collection verifies resolution.
from test_continuity_integration import (  # pyright: ignore[reportImplicitRelativeImport]
    child_alive,
    child_processes,
    params_for,
    stop_controller_daemon_if_idle,
    text,
    tracked_fixture,
    wait_idle,
)

# diff-guard-ok: reuse existing deterministic peer fixture and exact receipt parser.
from test_execution_receipts import (  # pyright: ignore[reportImplicitRelativeImport]
    GEN,
    TOKEN,
    fake_environment_matches,
    fake_generation,
    peer,
    record,
    selected,
)

# diff-guard-ok: pytest top-level fixture modules; reuse exact existing actual offline frontend.
from test_native_routes import (  # pyright: ignore[reportImplicitRelativeImport]
    # diff-guard-ok: test-only exact prior browser worker source, not product private API.
    _WORKER,  # pyright: ignore[reportPrivateUsage]
    launch_offline_browser,
)

from jupyter_live_mcp.backend import BackendConnection
from jupyter_live_mcp.controller import Controller
from jupyter_live_mcp.daemon_control import daemon_home, daemon_status, read_endpoint
from jupyter_live_mcp.document_profile import document_child_args
from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.execution_ledger import ExecutionLedger
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import KernelInfo, SessionInfo, SessionRuntimeError
from jupyter_live_mcp.saved_sessions import stop_saved_session
from jupyter_live_mcp.session_registry import SessionLease, write_session
from jupyter_live_mcp.tracked_execution import QueueClient

if TYPE_CHECKING:
    from pydantic import JsonValue

    from jupyter_live_mcp.environment_models import EnvironmentInfo

_TOY = """
import os, asyncio
from pathlib import Path
from mcp.server.fastmcp import FastMCP
server = FastMCP("isolated transport fixture")

@server.tool()
def pid() -> int:
    return os.getpid()

@server.tool()
async def pause(marker: str) -> str:
    Path(marker).write_text("entered")
    await asyncio.sleep(60)
    return "completed"

server.run()
"""


class HostNotificationRecorder:
    def __init__(self) -> None:
        self.count: int = 0
        self.changed: anyio.Event = anyio.Event()

    async def handle(self, message: object) -> None:
        if isinstance(message, ServerNotification) and isinstance(
            message.root, ToolListChangedNotification
        ):
            self.count += 1
            self.changed.set()

    async def wait_count(self, expected: int) -> None:
        with anyio.fail_after(10):
            while self.count < expected:
                await self.changed.wait()
                self.changed = anyio.Event()
        assert self.count == expected


async def public_tool_names(client: ClientSession) -> set[str]:
    return {x.name for x in (await client.list_tools()).tools}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def toy_generation(info: SessionInfo, token: str) -> str:
    assert token == TOKEN
    assert info.kernel_generation == GEN
    return GEN


def _toy_params(**_kwargs: object) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-I", "-c", _TOY],
        env={"PATH": os.environ["PATH"]},
    )


def _patch_toy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.tracked_execution.receipt_generation", toy_generation)
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _toy_params)


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-private receipt and isolated signal fixture")
@pytest.mark.parametrize("terminal_status", ["ok", "aborted"])
# diff-guard-ok: keep complete causal fixture, ownership, and no-replay assertions together.
async def test_backend_eof_observes_owned_receipt_without_repair(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal_status: Literal["ok", "aborted"]
) -> None:
    # Actual MCP 1.30 child transport and exact SQLite/queue client. Only
    # original Jupyter identity/queue peer is synthetic in this local test.
    _patch_toy(monkeypatch)
    if terminal_status == "aborted":
        # Inject only the actual upstream reply variant in this synthetic
        # peer; the real HTTP request still consumes exactly one terminal UID.
        # The observer must not upgrade an aborted kernel reply to success.
        # diff-guard-ok: test-only injection of the exact observed terminal reply shape.
        request = QueueClient._request  # pyright: ignore[reportPrivateUsage]

        async def aborted_reply(
            queue: QueueClient, method: Literal["POST", "GET"], path: str, body: JsonValue = None
        ) -> tuple[int, str | None, JsonValue]:
            status, location, value = await request(queue, method, path, body)
            if method == "GET" and status == 200:
                assert isinstance(value, dict)
                assert value.get("status") == "ok"
                return status, location, {**value, "status": "aborted", "outputs": "[]"}
            return status, location, value

        monkeypatch.setattr(QueueClient, "_request", aborted_reply)
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            controller = Controller(backend, runtime)
            _ = tasks.start_soon(controller.supervise_backend)
            try:
                await backend.start(info, TOKEN)
                pid_response = await backend.call("pid", {})
                pid = int(text(pid_response))
                op = str(uuid.uuid4())
                args: dict[str, JsonValue] = {"operation_id": op, "code": "auto fixture"}
                submitted = record(await controller.call("submit_tracked_code", args))
                assert submitted.uid is not None
                assert submitted.state == "SUBMITTED"
                fixture.progress[submitted.uid] = "running"
                # Signal ONLY the exact newly created toy child.
                os.kill(pid, signal.SIGKILL)
                with anyio.fail_after(10):
                    # diff-guard-ok: bounded observation of independent peer counters.
                    while fixture.gets < 1:  # noqa: ASYNC110
                        await anyio.sleep(0.05)
                assert backend.transport_lost
                assert not backend.tools
                with pytest.raises(SessionRuntimeError):
                    _ = SessionLease.acquire(Path(info.state_dir))
                read_args: dict[str, JsonValue] = {
                    "state_dir": info.state_dir,
                    "operation_id": op,
                }
                still = record(await controller.call("read_execution_receipt", read_args))
                assert still.state == "SUBMITTED"
                assert still.uid == submitted.uid
                state = await controller.call("session_info", {})
                assert state.structuredContent is not None
                assert state.structuredContent["backend_transport"] == "lost"
                _ = fixture.progress.pop(submitted.uid)
                # The read-only ledger shows terminal BEFORE the ordinary tool
                # reads it. No attach/reconcile/recover/start calls after death.
                with anyio.fail_after(10):
                    while True:
                        current = await run_sync(ExecutionLedger(Path(info.state_dir)).read, op)
                        if current.state == "OBSERVED":
                            break
                        assert current.state in {"SUBMITTED", "RECONCILING"}
                        await anyio.sleep(0.05)
                observed = record(await controller.call("read_execution_receipt", read_args))
                assert observed == current
                assert observed.uid == submitted.uid
                assert observed.receipt is not None
                assert observed.receipt.status == terminal_status
                if terminal_status == "aborted":
                    assert observed.receipt.outputs == []
                assert fixture.posts == 1
                assert fixture.effects["auto fixture"] == 1
                terminal_gets = fixture.gets
                await anyio.sleep(0.6)
                assert fixture.gets == terminal_gets
                assert runtime.info == info
            finally:
                with anyio.CancelScope(shield=True):
                    await backend.stop()
                tasks.cancel_scope.cancel()
        await runtime.detach()


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-private receipt and isolated signal fixture")
@pytest.mark.parametrize(
    ("scenario", "state", "gets"),
    [
        ("replacement-before", "SUBMITTED", 0),
        ("replacement-after", "UNKNOWN", 1),
        ("input", "NEEDS_INPUT", 1),
        ("lost-terminal", "UNKNOWN", 1),
        ("lost-ack", "UNKNOWN", 0),
        ("intentional-stop", "SUBMITTED", 0),
    ],
)
# diff-guard-ok: explicit full sequence for six adversarial states and effect assertions.
async def test_failed_backend_never_replays_unknown_or_answers_input(  # noqa: PLR0915
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: Literal[
        "replacement-before",
        "replacement-after",
        "input",
        "lost-terminal",
        "lost-ack",
        "intentional-stop",
    ],
    state: str,
    gets: int,
) -> None:
    """Real backend EOF, exact owned SQLite, adversarial synthetic receipts/identity."""
    _patch_toy(monkeypatch)
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info

        async def identity(_info: SessionInfo, _token: str) -> str:
            if scenario == "replacement-before" or (
                scenario == "replacement-after" and fixture.gets
            ):
                return "different-generation"
            return GEN

        monkeypatch.setattr("jupyter_live_mcp.tracked_execution.receipt_generation", identity)
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            controller = Controller(backend, runtime)
            _ = tasks.start_soon(controller.supervise_backend)
            try:
                await backend.start(info, TOKEN)
                pid = int(text(await backend.call("pid", {})))
                op = str(uuid.uuid4())
                code = {
                    "lost-terminal": "lost terminal source",
                    "lost-ack": "lost ack source",
                }.get(scenario, "ordinary fixture source")
                original = record(
                    await controller.call("submit_tracked_code", {"operation_id": op, "code": code})
                )
                if scenario == "input":
                    assert original.uid is not None
                    fixture.progress[original.uid] = "input"
                if scenario == "intentional-stop":
                    await backend.stop()
                    assert not backend.transport_lost
                else:
                    os.kill(pid, signal.SIGKILL)
                    with anyio.fail_after(10):
                        while True:
                            observed = await controller.call("session_info", {})
                            recovery = (observed.structuredContent or {}).get("receipt_recovery")
                            if recovery in {"no_submitted_receipts", "observation_unverified"}:
                                break
                            await anyio.sleep(0.05)
                    assert backend.transport_lost
                    with pytest.raises(SessionRuntimeError, match="no new execution"):
                        _ = await controller.call(
                            "submit_tracked_code", {"operation_id": str(uuid.uuid4()), "code": code}
                        )
                current = record(
                    await controller.call(
                        "read_execution_receipt", {"state_dir": info.state_dir, "operation_id": op}
                    )
                )
                assert current.state == state
                assert current.uid == original.uid
                if scenario == "replacement-after":
                    assert current.reason == "generation_unverified_after_observation"
                if scenario == "lost-terminal":
                    assert current.reason == "observation_interrupted"
                if scenario == "lost-ack":
                    assert current.reason == "submission_unconfirmed"
                assert fixture.gets == gets
                assert fixture.posts == 1
                assert fixture.effects[code] == 1
                # No idle/backend or uncertain-GET retry after terminal/exception.
                await anyio.sleep(0.6)
                assert fixture.gets == gets
                assert fixture.posts == 1
                assert runtime.info == info
            finally:
                with anyio.CancelScope(shield=True):
                    await backend.stop()
                tasks.cancel_scope.cancel()
        await runtime.detach()


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Isolated POSIX subprocess failure")
async def test_backend_epoch_fences_inflight_failure_and_stale_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Actual child death during accepted SDK request; no automatic re-admission."""
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _toy_params)
    with peer() as fixture:
        info, _ = selected(tmp_path / "state", fixture)
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            await backend.start(info, TOKEN)
            pid = int(text(await backend.call("pid", {})))
            marker = tmp_path / "started"
            done = anyio.Event()
            outcomes: list[str] = []

            async def inflight() -> None:
                try:
                    _ = await backend.call("pause", {"marker": str(marker)})
                    outcomes.append("unexpected_result")
                except RuntimeError as error:
                    outcomes.append(str(error))
                finally:
                    done.set()

            try:
                _ = tasks.start_soon(inflight)
                with anyio.fail_after(10):
                    # diff-guard-ok: bounded external toy-process start marker.
                    while not await anyio.Path(marker).exists():  # noqa: ASYNC110
                        await anyio.sleep(0.05)
                    os.kill(pid, signal.SIGKILL)
                    first_epoch = await backend.wait_loss(0)
                    with pytest.raises(RuntimeError, match="transport is unavailable"):
                        _ = await backend.call("pid", {})
                    await done.wait()
                    assert outcomes == [
                        "Notebook backend transport closed; the operation outcome may be unknown."
                    ]
                    await backend.stop()
                    assert not backend.tools
                await backend.start(info, TOKEN)
                # Inject a stale signal only in this unit fixture. The old epoch
                # was actually retired, and its callback is not current authority.
                # diff-guard-ok: inject stale old-epoch event only in isolated unit fixture.
                backend._signal_loss(first_epoch)  # pyright: ignore[reportPrivateUsage]
                assert not backend.transport_lost
                assert int(text(await backend.call("pid", {}))) > 0
                await backend.stop()
                with anyio.move_on_after(0.2) as expected_timeout:
                    _ = await backend.wait_loss(first_epoch)
                assert expected_timeout.cancel_called
            finally:
                with anyio.CancelScope(shield=True):
                    await backend.stop()


def _backend_children(parent_pid: int) -> list[int]:
    children = child_processes(parent_pid)
    matches: list[int] = []
    expected = [b"-I", b"-m", b"jupyter_mcp_server", b"start", b"--transport", b"stdio"]
    for child in children:
        try:
            argv = Path(f"/proc/{child}/cmdline").read_bytes().split(b"\x00")[1:-1]
        except FileNotFoundError:
            continue
        if argv == expected:
            matches.append(child)
            continue
        # Exact verified-byte observer CLI, not a generic Python child.
        if len(argv) == 8 and argv[0:2] == [b"-I", b"-c"]:
            source = Path(os.fsdecode(argv[3]))
            if source.name == "document_backend_observer.py" and argv == [
                os.fsencode(arg) for arg in document_child_args(source.parent)
            ]:
                matches.append(child)
    return matches


def _has_backend_child(parent_pid: int) -> bool:
    return bool(_backend_children(parent_pid))


def _backend_child(parent_pid: int) -> int:
    # Linux hosted fixture only. Match the exact immediate child command
    # launched by BackendConnection, not an arbitrary process or kernel.
    matches = _backend_children(parent_pid)
    assert len(matches) == 1
    return matches[0]


class _PriorPendingRequest(BaseModel):
    request_id: str
    kernel_id: str
    pending: Literal[True]
    request_status: Literal["queued", "running"]


class _PriorPendingSnapshot(BaseModel):
    kernel_id: str
    requests: list[_PriorPendingRequest]


async def _wait_prior_fixture_complete(
    info: SessionInfo, token: str, uid: str, effect: Path
) -> None:
    """Prove prior code completed without consuming the terminal queue receipt."""
    # A Jupyter REST idle snapshot alone is not a completion barrier: a
    # newly accepted UID may still be queued before the IOPub busy transition.
    # In pinned nbmodel 0.2.10 GET /execute lists only active, nonconsuming
    # requests; GET /requests/{uid} would consume a terminal result.
    with anyio.fail_after(20):
        async with create_client(info.url, token) as http:
            while True:
                active = await http.get(f"/api/kernels/{info.kernel_id}/execute")
                _ = active.raise_for_status()
                pending = _PriorPendingSnapshot.model_validate_json(active.content)
                assert pending.kernel_id == info.kernel_id
                assert all(request.kernel_id == info.kernel_id for request in pending.requests)
                model = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = model.raise_for_status()
                kernel = KernelInfo.model_validate_json(model.content)
                assert (kernel.id, kernel.name) == (info.kernel_id, info.kernel_name)
                if uid not in {request.request_id for request in pending.requests}:
                    # Read the effect AFTER observing that the acknowledged UID
                    # is no longer pending. A missing effect is an aborted or
                    # otherwise failed prior fixture, not permission to proceed.
                    assert await anyio.Path(effect).is_file(), (
                        "Prior UID disappeared before its durable execution effect."
                    )
                    assert await anyio.Path(effect).read_text(encoding="utf-8") == "prior-effect\n"
                    if kernel.execution_state == "idle":
                        return
                await anyio.sleep(0.05)


@pytest.mark.anyio
async def test_prior_fixture_barrier_rejects_idle_queue_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    effect = tmp_path / "prior-effect"
    with peer() as fixture:
        info, _ = selected(tmp_path / "state", fixture)
        uid = str(uuid.uuid4())
        paths: list[str] = []
        snapshots = 0

        def respond(request: httpx2.Request) -> httpx2.Response:
            nonlocal snapshots
            path = request.url.path
            paths.append(path)
            assert request.method == "GET"
            if path == f"/api/kernels/{info.kernel_id}/execute":
                snapshots += 1
                if snapshots == 2:
                    # The code has made its durable effect, but the queue has
                    # not yet published terminal evidence.
                    _ = effect.write_text("prior-effect\n", encoding="utf-8")
                requests = (
                    [
                        {
                            "request_id": uid,
                            "kernel_id": info.kernel_id,
                            "pending": True,
                            "request_status": "queued" if snapshots == 1 else "running",
                        }
                    ]
                    if snapshots < 3
                    else []
                )
                return httpx2.Response(
                    200, json={"kernel_id": info.kernel_id, "requests": requests}
                )
            assert path == f"/api/kernels/{info.kernel_id}"
            # First idle is premature; third snapshot is still busy after the
            # terminal queue transition. Only the fourth satisfies every gate.
            return httpx2.Response(
                200,
                json={
                    "id": info.kernel_id,
                    "name": info.kernel_name,
                    "execution_state": "busy" if snapshots == 3 else "idle",
                },
            )

        def mock_client(url: str, _token: str) -> httpx2.AsyncClient:
            return httpx2.AsyncClient(transport=httpx2.MockTransport(respond), base_url=url)

        monkeypatch.setattr("test_automatic_lifecycle.create_client", mock_client)
        await _wait_prior_fixture_complete(info, TOKEN, uid, effect)
        assert snapshots == 4
        assert paths == [f"{fixture.base}/execute", fixture.base] * 4
        assert effect.read_text(encoding="utf-8") == "prior-effect\n"


@pytest.mark.anyio
@pytest.mark.parametrize("effect_text", [None, "prior-effect\nprior-effect\n"])
async def test_prior_fixture_barrier_does_not_hide_missing_or_duplicate_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effect_text: str | None
) -> None:
    effect = tmp_path / "prior-effect"
    if effect_text is not None:
        _ = effect.write_text(effect_text, encoding="utf-8")
    with peer() as fixture:
        info, _ = selected(tmp_path / "state", fixture)
        paths: list[str] = []

        def respond(request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            paths.append(path)
            assert request.method == "GET"
            if path == f"{fixture.base}/execute":
                return httpx2.Response(200, json={"kernel_id": info.kernel_id, "requests": []})
            assert path == fixture.base
            return httpx2.Response(
                200,
                json={"id": info.kernel_id, "name": info.kernel_name, "execution_state": "idle"},
            )

        def mock_client(url: str, _token: str) -> httpx2.AsyncClient:
            return httpx2.AsyncClient(transport=httpx2.MockTransport(respond), base_url=url)

        monkeypatch.setattr("test_automatic_lifecycle.create_client", mock_client)
        with pytest.raises(AssertionError):
            await _wait_prior_fixture_complete(info, TOKEN, str(uuid.uuid4()), effect)
        assert paths == [f"{fixture.base}/execute", fixture.base]


@pytest.mark.anyio
@pytest.mark.integration
# diff-guard-ok: real end-to-end fault sequence and verifications, no manual repair calls.
async def test_real_backend_death_automatically_observes_current_receipt(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real host→controller→Jupyter, backend-only death; actual held arithmetic and UID."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    assert sys.platform == "linux", "Actual backend death gate executes on the hosted Linux runner."
    env = await run_sync(inspect_environment, Path(python))
    assert env.ready
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "project"
    await anyio.Path(project).mkdir()
    expected = await run_sync(
        lambda: hashlib.sha256(
            str(sum((index * index) % 1000003 for index in range(5000000))).encode()
        ).hexdigest()
    )
    work = await run_sync(tracked_fixture, project, expected)
    # Actual durable external side effect instead of inferring no replay solely from a reply.
    effect = project / "automatic-effect"
    source = "\n".join(
        (
            f"with open({str(effect)!r}, 'a', encoding='utf-8') as fixture:",
            "    fixture.write('effect\\n')",
            work.code,
        )
    )
    params = params_for(project, persistent=True)
    observer_project = tmp_path / "independent-relay"
    await anyio.Path(observer_project).mkdir()
    observer_params = params_for(observer_project, persistent=True)
    active_notices, observer_notices = HostNotificationRecorder(), HostNotificationRecorder()
    info: SessionInfo | None = None
    try:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(
                reader,
                writer,
                read_timeout_seconds=timedelta(seconds=120),
                message_handler=active_notices.handle,
            ) as session,
            stdio_client(observer_params) as (observer_reader, observer_writer),
            ClientSession(
                observer_reader,
                observer_writer,
                read_timeout_seconds=timedelta(seconds=120),
                message_handler=observer_notices.handle,
            ) as observer,
        ):
            _ = await session.initialize()
            _ = await observer.initialize()
            base_tools = await public_tool_names(session)
            assert await public_tool_names(observer) == base_tools
            assert "execute_code" not in base_tools
            started = await session.call_tool(
                "start_session", {"project": str(project), "python_path": env.python}
            )
            assert not started.isError, text(started)
            info = SessionInfo.model_validate_json(text(started))
            await active_notices.wait_count(1)
            selected_tools = await public_tool_names(session)
            assert selected_tools > base_tools
            assert "execute_code" in selected_tools
            assert observer_notices.count == 0
            assert (await run_sync(daemon_status))["active_clients"] == 2
            assert json.loads(text(await observer.call_tool("session_info", {}))) == {
                "status": "selection_required"
            }
            token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
            assert info.receipt_control_profile == "local-pinned-v1"
            parent, _ = read_endpoint(daemon_home())
            child = await run_sync(_backend_child, parent.pid)
            op = str(uuid.uuid4())
            submitted = record(
                await session.call_tool("submit_tracked_code", {"operation_id": op, "code": source})
            )
            assert submitted.uid is not None
            assert submitted.state == "SUBMITTED"
            async with create_client(info.url, token) as http:
                listed = await http.get("/api/kernels")
                _ = listed.raise_for_status()
                assert [
                    x.id for x in TypeAdapter(list[KernelInfo]).validate_json(listed.content)
                ] == [info.kernel_id]
                with anyio.fail_after(15):
                    # diff-guard-ok: bounded external kernel arithmetic synchronization marker.
                    while not await anyio.Path(work.waiting).exists():  # noqa: ASYNC110
                        await anyio.sleep(0.05)
                live = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = live.raise_for_status()
                assert KernelInfo.model_validate_json(live.content).execution_state == "busy"
                killed_at = time.perf_counter()
                # The exact controller-owned MCP subprocess, not daemon or kernel.
                os.kill(child, signal.SIGKILL)
                # Observe the actual unsolicited MCP notification before any
                # session-info or repair/receipt call, on the failed relay only.
                await active_notices.wait_count(2)
                assert await public_tool_names(session) == base_tools
                assert await public_tool_names(observer) == base_tools
                assert observer_notices.count == 0
                with anyio.fail_after(15):
                    while True:
                        status = await session.call_tool("session_info", {})
                        assert not status.isError
                        if (status.structuredContent or {}).get("receipt_recovery") == (
                            "observing_submitted_receipts"
                        ):
                            break
                        await anyio.sleep(0.05)
                assert not child_alive(child)
                assert not await anyio.Path(work.release).exists()
                live = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = live.raise_for_status()
                assert KernelInfo.model_validate_json(live.content).execution_state == "busy"
                with pytest.raises(SessionRuntimeError):
                    _ = SessionLease.acquire(Path(info.state_dir))
                # A normal read of a known receipt is not a repair operation.
                recovering = record(
                    await session.call_tool(
                        "read_execution_receipt",
                        {"state_dir": info.state_dir, "operation_id": op},
                    )
                )
                assert recovering.state == "SUBMITTED"
                assert recovering.uid == submitted.uid
                _ = await anyio.Path(work.release).write_text("go", encoding="utf-8")
                await wait_idle(info, token)
                with anyio.fail_after(20):
                    while True:
                        observed = await run_sync(ExecutionLedger(Path(info.state_dir)).read, op)
                        if observed.state == "OBSERVED":
                            break
                        assert observed.state in {"SUBMITTED", "RECONCILING"}
                        await anyio.sleep(0.05)
                saved = record(
                    await session.call_tool(
                        "read_execution_receipt",
                        {"state_dir": info.state_dir, "operation_id": op},
                    )
                )
                assert saved == observed
                assert saved.uid == submitted.uid
                assert saved.generation == info.kernel_generation
                assert saved.receipt is not None
                assert saved.receipt.status == "ok"
                assert saved.receipt.outputs is not None
                assert f"{expected} 1" in json.dumps(saved.receipt.outputs)
                # No implicit attach, create, restart, input, or resubmit. Same
                # daemon owner, original kernel list, and no replacement backend.
                after = await http.get("/api/kernels")
                _ = after.raise_for_status()
                assert [
                    x.id for x in TypeAdapter(list[KernelInfo]).validate_json(after.content)
                ] == [info.kernel_id]
                assert (await run_sync(lambda: read_endpoint(daemon_home())))[0].pid == parent.pid
                assert not await run_sync(_has_backend_child, parent.pid)
                assert (await anyio.Path(effect).read_text(encoding="utf-8")).splitlines() == [
                    "effect"
                ]
                assert active_notices.count == 2
                assert observer_notices.count == 0
                assert await public_tool_names(session) == base_tools
                assert await public_tool_names(observer) == base_tools
                assert json.loads(text(await observer.call_tool("session_info", {}))) == {
                    "status": "selection_required"
                }
                recovered_ms = (time.perf_counter() - killed_at) * 1000
                with capsys.disabled():
                    # diff-guard-ok: aggregate actual hosted fixture metrics without raw output.
                    print(  # noqa: T201
                        " ".join(
                            (
                                "JUPYTER_AUTOMATIC_BACKEND_LOSS",
                                "backend_deaths=1 original_uid=1 effects=1",
                                "replacement_backends=0",
                                "manual_repair_calls=0",
                                "host_notification=1 other_relay_notifications=0",
                                f"kill_to_verified_ms={recovered_ms:.3f}",
                            )
                        )
                    )
    finally:
        if not await anyio.Path(work.release).exists():
            _ = await anyio.Path(work.release).write_text("cleanup", encoding="utf-8")
        await stop_controller_daemon_if_idle()
        if info is not None:
            await stop_saved_session(Path(info.state_dir))


@pytest.mark.anyio
@pytest.mark.integration
# diff-guard-ok: preserve the full real browser/transport fault order and no-repair proof.
async def test_real_backend_loss_preserves_offline_browser_and_receipt(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Receipt observation after backend EOF cannot consume a disconnected frontend."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    assert sys.platform == "linux"
    env = await run_sync(inspect_environment, Path(python))
    assert env.ready
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "browser-project"
    fixture = project / "fixture"
    await anyio.Path(fixture).mkdir(parents=True)
    worker = project / "browser_worker.py"
    _ = await anyio.Path(worker).write_text(_WORKER, encoding="utf-8")
    params = params_for(project, persistent=True)
    info: SessionInfo | None = None
    try:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
        ):
            _ = await session.initialize()
            started = await session.call_tool(
                "start_session", {"project": str(project), "python_path": env.python}
            )
            assert not started.isError, text(started)
            info = SessionInfo.model_validate_json(text(started))
            token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
            assert info.receipt_control_profile == "local-pinned-v1"
            parent, _ = read_endpoint(daemon_home())
            child = await run_sync(_backend_child, parent.pid)
            op = str(uuid.uuid4())
            prior_effect = fixture / "prior-automatic-effect"
            prior_source = (
                "print('prior-automatic-receipt', flush=True)\n"
                f"with open({str(prior_effect)!r}, 'a', encoding='utf-8') as _effect:\n"
                "    _effect.write('prior-effect\\n')\n"
                "    _effect.flush()\n"
                "    __import__('os').fsync(_effect.fileno())\n"
            )
            original = record(
                await session.call_tool(
                    "submit_tracked_code",
                    {"operation_id": op, "code": prior_source},
                )
            )
            assert original.state == "SUBMITTED"
            assert original.uid is not None
            # Establish the actual prior execution and terminal queue
            # transition BEFORE starting the separately held frontend. The
            # controller must still collect the known UID itself after EOF.
            await _wait_prior_fixture_complete(info, token, original.uid, prior_effect)
            assert await run_sync(ExecutionLedger(Path(info.state_dir)).read, op) == original
            process = await run_sync(
                partial(launch_offline_browser, worker, info, token, fixture, hold_for_receipt=True)
            )
            try:
                with anyio.fail_after(30):
                    while not await anyio.Path(fixture / "offline-ready").is_file():
                        assert process.poll() is None, (
                            "Frontend fixture exited before offline marker."
                        )
                        await anyio.sleep(0.05)
                os.kill(child, signal.SIGKILL)
                started_at = time.perf_counter()
                with anyio.fail_after(20):
                    while True:
                        receipt = await run_sync(ExecutionLedger(Path(info.state_dir)).read, op)
                        if receipt.state == "OBSERVED":
                            break
                        assert receipt.state in {"SUBMITTED", "RECONCILING"}
                        await anyio.sleep(0.05)
                assert receipt.uid == original.uid
                assert receipt.generation == info.kernel_generation
                assert receipt.receipt is not None
                assert receipt.receipt.status == "ok"
                assert "prior-automatic-receipt" in json.dumps(receipt.receipt.outputs)
                assert (
                    await anyio.Path(prior_effect).read_text(encoding="utf-8") == "prior-effect\n"
                )
                assert not await run_sync(_has_backend_child, parent.pid)
                assert process.poll() is None, "Offline fixture ended before receipt was durable."
                receipt_ms = (time.perf_counter() - started_at) * 1000
                await anyio.Path(fixture / "reconnect-browser").touch()
                finished = await run_sync(lambda: process.wait(timeout=30))
                assert finished == 0, "Offline frontend fixture failed."
                assert process.stdout is not None
                result = cast(
                    "object", json.loads(cast("str", await run_sync(process.stdout.read)))
                )
                assert result == {
                    "same_frontend_recovered": True,
                    "late_output": True,
                    "shell": True,
                    "idle": True,
                    "effects": 1,
                }
                saved = record(
                    await session.call_tool(
                        "read_execution_receipt",
                        {"state_dir": info.state_dir, "operation_id": op},
                    )
                )
                assert saved == receipt
                assert (
                    await anyio.Path(prior_effect).read_text(encoding="utf-8") == "prior-effect\n"
                )
                with capsys.disabled():
                    # diff-guard-ok: aggregate actual proof, no bearer or prompt disclosure.
                    print(  # noqa: T201
                        "JUPYTER_AUTOMATIC_OFFLINE_BROWSER same_frontend=1 late_output=1",
                        "effects=1 prior_effects=1 prior_completed_before_browser=1",
                        "exact_uid=1 backend_replacements=0 manual_repair_calls=0",
                        f"kill_to_verified_ms={receipt_ms:.3f}",
                    )
            finally:
                await anyio.Path(fixture / "full-attach-browser.release").touch()
                if process.poll() is None:
                    process.kill()
                    _ = await run_sync(lambda: process.wait(timeout=5))
                if process.stdout is not None:
                    process.stdout.close()
                if process.stderr is not None:
                    process.stderr.close()
    finally:
        await stop_controller_daemon_if_idle()
        if info is not None:
            await stop_saved_session(Path(info.state_dir))


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-private receipt and isolated signal fixture")
# diff-guard-ok: preserve causal consumed-result, cancellation, lease, and durable-claim proof.
async def test_cancelled_consuming_observation_then_backend_eof(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Actual SDK EOF plus a consumed slow GET and canceled accepted owner call."""
    _patch_toy(monkeypatch)
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        ledger = ExecutionLedger(Path(info.state_dir))
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            controller = Controller(backend, runtime)
            _ = tasks.start_soon(controller.supervise_backend)
            try:
                await backend.start(info, TOKEN)
                pid = int(text(await backend.call("pid", {})))
                op = str(uuid.uuid4())
                rec = record(
                    await controller.call(
                        "submit_tracked_code",
                        {"operation_id": op, "code": "slow terminal source"},
                    )
                )
                assert rec.state == "SUBMITTED"
                assert rec.uid is not None
                entered, finished = anyio.Event(), anyio.Event()
                scope = anyio.CancelScope()

                async def reconcile_then_cancel() -> None:
                    try:
                        with scope:
                            entered.set()
                            _ = await controller.call("reconcile_execution", {"operation_id": op})
                    finally:
                        finished.set()

                _ = tasks.start_soon(reconcile_then_cancel)
                await entered.wait()
                with anyio.fail_after(5):
                    # Actual peer has consumed the result but has not completed its slow response.
                    # diff-guard-ok: bounded external queue-consumption observation.
                    while fixture.gets != 1 or rec.uid in fixture.queued:  # noqa: ASYNC110
                        await anyio.sleep(0.01)
                claimed = await run_sync(ledger.read, op)
                assert claimed.state == "RECONCILING"
                assert claimed.claim is not None
                assert claimed.uid == rec.uid
                os.kill(pid, signal.SIGKILL)
                with anyio.fail_after(5):
                    _ = await backend.wait_loss(0)
                    scope.cancel()
                    await finished.wait()
                    while True:
                        status = await controller.call("session_info", {})
                        if (status.structuredContent or {}).get("receipt_recovery") == (
                            "no_submitted_receipts"
                        ):
                            break
                        await anyio.sleep(0.01)
                # Direct durable read, not just the public response (which hides claim).
                current = await run_sync(ledger.read, op)
                assert current.state == "UNKNOWN"
                assert current.reason == "observation_interrupted"
                assert current.claim is None
                assert current.uid == rec.uid
                assert current.digest == rec.digest
                assert current.generation == rec.generation
                assert current.receipt is None
                assert not backend.tools
                assert backend.transport_lost
                assert runtime.info == info
                with pytest.raises(SessionRuntimeError):
                    _ = SessionLease.acquire(Path(info.state_dir))
                assert fixture.gets == 1
                assert fixture.posts == 1
                assert fixture.effects["slow terminal source"] == 1
                await anyio.sleep(0.6)
                assert fixture.gets == 1
                assert fixture.posts == 1
            finally:
                with anyio.CancelScope(shield=True):
                    await backend.stop()
                tasks.cancel_scope.cancel()
        await runtime.detach()


_RAW_TRANSPORT_TOY = r"""
import os,sys,json,time
from pathlib import Path
def reply(msg,result):
    print(json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":result}),flush=True)
def content(msg,value):
    reply(msg,{"content":[{"type":"text","text":value}]})
for line in sys.stdin:
    msg=json.loads(line)
    method=msg.get("method")
    if method=="initialize":
        reply(msg,{"protocolVersion":msg["params"]["protocolVersion"],
                   "capabilities":{"tools":{}},
                   "serverInfo":{"name":"writer-fault-fixture","version":"1"}})
    elif method=="tools/list":
        names=("pid","close_input","last_result","execute_code")
        reply(msg,{"tools":[{"name":name,"inputSchema":{"type":"object"}} for name in names]})
    elif method=="tools/call":
        name=msg["params"]["name"]
        if name=="pid":
            content(msg,str(os.getpid()))
        elif name=="close_input":
            content(msg,"input_closed")
            os.close(0)
            Path(msg["params"]["arguments"]["marker"]).write_text("closed")
            time.sleep(.6)
            content({"id":msg["id"]+1},"late_result")
            time.sleep(60)
            break
        elif name=="last_result":
            content(msg,"known_final_result")
            os.close(1)
            time.sleep(60)
            break
        else:
            content(msg,"unexpected_success")
"""


def _raw_toy_params(**_kwargs: object) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-I", "-c", _RAW_TRANSPORT_TOY],
        env={"PATH": os.environ["PATH"]},
    )


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-private isolated proc and receipt fixture")
async def test_writer_failure_releases_admitted_sdk_wait_without_kernel_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_toy(monkeypatch)
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _raw_toy_params)
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            controller = Controller(backend, runtime)
            _ = tasks.start_soon(controller.supervise_backend)
            try:
                await backend.start(info, TOKEN)
                pid = int(text(await backend.call("pid", {})))
                marker = tmp_path / "stdin-closed"
                assert text(await backend.call("close_input", {"marker": str(marker)})) == (
                    "input_closed"
                )
                with anyio.fail_after(5):
                    # diff-guard-ok: bounded external marker proves actual fd0 closed.
                    while not await anyio.Path(marker).exists():  # noqa: ASYNC110
                        await anyio.sleep(0.02)
                # Actual normal notebook call through the Controller admits once.
                # Its response waiter would formerly block up to SDK timeout.
                with anyio.fail_after(3):
                    with pytest.raises(RuntimeError, match="outcome may be unknown"):
                        _ = await controller.call("execute_code", {"code": "fixture only"})
                assert backend.transport_lost
                # The supervisor may still be draining the exact old stdio child.
                with anyio.fail_after(10):
                    while True:
                        status = await controller.call("session_info", {})
                        if (status.structuredContent or {}).get(
                            "receipt_recovery"
                        ) == "no_submitted_receipts":
                            break
                        await anyio.sleep(0.02)
                assert not child_alive(pid)
                assert not backend.tools
                # diff-guard-ok: test-only internal ownership/drain invariant after actual death.
                assert backend._active == 0  # pyright: ignore[reportPrivateUsage]
                # diff-guard-ok: test-only internal waiter registry must be empty.
                assert not backend._pending_waiters  # pyright: ignore[reportPrivateUsage]
                # diff-guard-ok: test-only drain event, not a production bypass.
                assert backend._drained.is_set()  # pyright: ignore[reportPrivateUsage]
                assert runtime.info == info
                with pytest.raises(SessionRuntimeError):
                    _ = SessionLease.acquire(Path(info.state_dir))
                # This ordinary call is now denied; any late local raw peer
                # response must not attach to the next tool call.
                with pytest.raises(RuntimeError, match="transport is unavailable"):
                    _ = await controller.call("execute_code", {"code": "second fixture"})
                assert fixture.posts == fixture.gets == 0
                _ = await controller.call("detach_session", {})
                lease = SessionLease.acquire(Path(info.state_dir))
                lease.close()
            finally:
                with anyio.CancelScope(shield=True):
                    await backend.stop()
                tasks.cancel_scope.cancel()
        await runtime.detach()


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Isolated POSIX subprocess failure fixture")
async def test_last_valid_response_is_not_discarded_by_observed_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _raw_toy_params)
    with peer() as fixture:
        info, _ = selected(tmp_path / "state", fixture)
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            await backend.start(info, TOKEN)
            pid = int(text(await backend.call("pid", {})))
            try:
                assert text(await backend.call("last_result", {})) == "known_final_result"
                with anyio.fail_after(3):
                    _ = await backend.wait_loss(0)
                    with pytest.raises(RuntimeError, match="transport is unavailable"):
                        _ = await backend.call("pid", {})
                await backend.stop()
                assert not child_alive(pid)
                assert not backend.tools
            finally:
                with anyio.CancelScope(shield=True):
                    await backend.stop()


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Isolated POSIX subprocess failure fixture")
async def test_all_accepted_waiters_drain_after_one_backend_death(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _toy_params)
    with peer() as fixture:
        info, _ = selected(tmp_path / "state", fixture)
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            await backend.start(info, TOKEN)
            pid = int(text(await backend.call("pid", {})))
            markers = [tmp_path / f"accepted-{i}" for i in range(4)]
            outcomes: list[str] = []

            async def accepted(marker: Path) -> None:
                try:
                    _ = await backend.call("pause", {"marker": str(marker)})
                    outcomes.append("unexpected result")
                except RuntimeError as error:
                    outcomes.append(str(error))

            try:
                async with anyio.create_task_group() as calls:
                    for marker in markers:
                        _ = calls.start_soon(accepted, marker)
                    with anyio.fail_after(6):
                        # diff-guard-ok: bounded external marker observation.
                        while not all([await anyio.Path(p).exists() for p in markers]):  # noqa: ASYNC110
                            await anyio.sleep(0.02)
                        os.kill(pid, signal.SIGKILL)
                        _ = await backend.wait_loss(0)
                        # diff-guard-ok: test only, assert all actual SDK waiters drained.
                        await backend._drained.wait()  # pyright: ignore[reportPrivateUsage]
                assert (
                    outcomes
                    == ["Notebook backend transport closed; the operation outcome may be unknown."]
                    * 4
                )
                # diff-guard-ok: test only exact empty waiter registry after simultaneous loss.
                assert not backend._pending_waiters  # pyright: ignore[reportPrivateUsage]
                await backend.stop()
                assert not child_alive(pid)
            finally:
                with anyio.CancelScope(shield=True):
                    await backend.stop()


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Isolated POSIX subprocess fixture")
async def test_healthy_caller_cancellation_does_not_mark_transport_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.backend.StdioServerParameters", _toy_params)
    with peer() as fixture:
        info, _ = selected(tmp_path / "state", fixture)
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            await backend.start(info, TOKEN)
            pid = int(text(await backend.call("pid", {})))
            marker = tmp_path / "accepted"
            scope = anyio.CancelScope()
            finished = anyio.Event()

            async def canceled() -> None:
                try:
                    with scope:
                        _ = await backend.call("pause", {"marker": str(marker)})
                finally:
                    finished.set()

            try:
                _ = tasks.start_soon(canceled)
                with anyio.fail_after(6):
                    # diff-guard-ok: bounded external toy marker for actual admitted request.
                    while not await anyio.Path(marker).exists():  # noqa: ASYNC110
                        await anyio.sleep(0.02)
                    scope.cancel()
                    await finished.wait()
                    assert not backend.transport_lost
                    assert int(text(await backend.call("pid", {}))) == pid
                # diff-guard-ok: test only caller cancellation drains local waiter registry.
                assert not backend._pending_waiters  # pyright: ignore[reportPrivateUsage]
            finally:
                with anyio.CancelScope(shield=True):
                    await backend.stop()
            assert not child_alive(pid)


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX-private saved owner and subprocess fixture")
# diff-guard-ok: causal explicit stop cancellation and new owner verification in one fixture.
async def test_cancelled_admitted_stop_cleans_old_owner_before_explicit_new_start(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_toy(monkeypatch)
    root = tmp_path / "state"
    with peer() as original, peer() as next_peer:
        info, env = selected(root, original)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info

        def inspect_fixture(_path: Path) -> EnvironmentInfo:
            return env

        monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", inspect_fixture)
        stopped: list[str] = []

        async def stop_fixture(
            path: Path, *, controlled: bool, expected_info: SessionInfo, expected_token: str
        ) -> None:
            # Exact real SessionManager.stop and lease are exercised; only the
            # original Jupyter provider's explicit shutdown is synthetic here.
            assert controlled
            assert path == Path(info.state_dir)
            assert expected_info == info
            assert expected_token == TOKEN
            stopped.append(str(path))

        monkeypatch.setattr("jupyter_live_mcp.runtime.stop_saved_session", stop_fixture)
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            controller = Controller(backend, runtime)
            _ = tasks.start_soon(controller.supervise_backend)
            await backend.start(info, TOKEN)
            old_pid = int(text(await backend.call("pid", {})))
            # diff-guard-ok: deterministic injection at actual Event.wait checkpoint.
            target = backend._drained  # pyright: ignore[reportPrivateUsage]
            event_class = type(target)
            before = event_class.wait
            reached, release, finished = anyio.Event(), anyio.Event(), anyio.Event()
            scope = anyio.CancelScope()

            async def interrupted_drain(event: anyio.Event) -> None:
                if event is target:
                    reached.set()
                    await release.wait()
                await before(event)

            async def stopping() -> None:
                try:
                    with scope:
                        _ = await controller.call("stop_session", {})
                finally:
                    finished.set()

            monkeypatch.setattr(event_class, "wait", interrupted_drain)
            try:
                _ = tasks.start_soon(stopping)
                with anyio.fail_after(5):
                    await reached.wait()
                    scope.cancel()
                    await anyio.sleep(0.05)
                    assert not finished.is_set()
                    assert runtime.info == info
                    with pytest.raises(SessionRuntimeError):
                        _ = SessionLease.acquire(Path(info.state_dir))
                    with pytest.raises(RuntimeError, match="transport is being retired"):
                        await backend.start(info, TOKEN)
                    release.set()
                    await finished.wait()
                monkeypatch.setattr(event_class, "wait", before)
                assert stopped == [info.state_dir]
                assert runtime.info is None
                assert not await anyio.Path(info.token_file).exists()
                assert not child_alive(old_pid)
                assert not backend.transport_lost
                stale = SessionLease.acquire(Path(info.state_dir))
                stale.close()
                # New runtime is deliberately explicitly selected only after
                # old ownership and actual toy backend have been drained.
                new_state = root / "session-next_fixture"
                new_state.mkdir(mode=0o700)
                new_token = new_state / "token"
                _ = new_token.write_text(TOKEN, encoding="utf-8")
                new_token.chmod(0o600)
                new_info = info.model_copy(
                    update={
                        "state_dir": str(new_state),
                        "token_file": str(new_token),
                        "kernel_id": next_peer.kernel,
                        "url": next_peer.url,
                    }
                )
                write_session(new_state, new_info)
                attached = await controller.call(
                    "attach_session",
                    {
                        "state_dir": str(new_state),
                        "project": new_info.project,
                        "python_path": new_info.python,
                    },
                )
                assert not attached.isError
                assert runtime.info == new_info
                assert int(text(await backend.call("pid", {}))) > 0
                assert len(stopped) == 1
                _ = await controller.call("detach_session", {})
            finally:
                release.set()
                monkeypatch.setattr(event_class, "wait", before)
                with anyio.CancelScope(shield=True):
                    await backend.stop()
                tasks.cancel_scope.cancel()
        await runtime.detach()


def _direct_controller_params(project: Path, marker: Path) -> StdioServerParameters:
    # Record the exact fixture controller PID then exec the unchanged production
    # stdio command. No process enumeration across unrelated applications.
    params = params_for(project)
    wrapper = (
        "import os, sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8'); "
        "os.execv(sys.executable,[sys.executable,*sys.argv[2:]])"
    )
    return params.model_copy(update={"args": ["-c", wrapper, str(marker), *params.args]})


def _verified_direct_controller(marker: Path, project: Path) -> int:
    pid = int(marker.read_text(encoding="utf-8"))
    assert pid > 1
    assert pid != os.getpid()
    # Exact child relationship, working directory and production command.
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    assert int(stat[1]) == os.getpid()
    assert Path(f"/proc/{pid}/cwd").resolve() == project.resolve()
    args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")[1:-1]
    assert args == [b"-m", b"jupyter_live_mcp", b"serve"]
    return pid


@pytest.mark.anyio
@pytest.mark.integration
# diff-guard-ok: actual direct host, selected Jupyter kernel, receipt and one owned child fault.
async def test_real_direct_host_notification_and_exact_known_receipt(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unsolicited cache invalidation on the ordinary direct host path, no replay."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    assert sys.platform == "linux", "Actual direct controller fault gate is Linux hosted."
    env = await run_sync(inspect_environment, Path(python))
    assert env.ready
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "direct-project"
    await anyio.Path(project).mkdir()
    marker, effect = project / "controller-pid", project / "direct-effect"
    waiting, release = project / "waiting", project / "release"
    code = "\n".join(
        (
            "from pathlib import Path",
            "import time, os",
            f"with open({str(effect)!r}, 'a', encoding='utf-8') as fixture:",
            "    fixture.write('effect\\n')",
            "    fixture.flush()",
            "    os.fsync(fixture.fileno())",
            f"Path({str(waiting)!r}).touch()",
            f"while not Path({str(release)!r}).exists(): time.sleep(0.05)",
            "print('direct-notification-receipt', flush=True)",
        )
    )
    notices = HostNotificationRecorder()
    params = _direct_controller_params(project, marker)
    info: SessionInfo | None = None
    try:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(
                reader,
                writer,
                read_timeout_seconds=timedelta(seconds=120),
                message_handler=notices.handle,
            ) as session,
        ):
            _ = await session.initialize()
            parent = await run_sync(_verified_direct_controller, marker, project)
            base_tools = await public_tool_names(session)
            assert "execute_code" not in base_tools
            started = await session.call_tool(
                "start_session", {"project": str(project), "python_path": env.python}
            )
            assert not started.isError, text(started)
            info = SessionInfo.model_validate_json(text(started))
            assert info.receipt_control_profile == "local-pinned-v1"
            await notices.wait_count(1)
            active_tools = await public_tool_names(session)
            assert active_tools > base_tools
            assert "execute_code" in active_tools
            token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
            child = await run_sync(_backend_child, parent)
            operation = str(uuid.uuid4())
            submitted = record(
                await session.call_tool(
                    "submit_tracked_code", {"operation_id": operation, "code": code}
                )
            )
            assert submitted.state == "SUBMITTED"
            assert submitted.uid is not None
            async with create_client(info.url, token) as http:
                with anyio.fail_after(15):
                    while not await anyio.Path(waiting).exists():  # noqa: ASYNC110
                        await anyio.sleep(0.05)
                live = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = live.raise_for_status()
                assert KernelInfo.model_validate_json(live.content).execution_state == "busy"
                killed_at = time.perf_counter()
                os.kill(child, signal.SIGKILL)
                await notices.wait_count(2)
                notice_ms = (time.perf_counter() - killed_at) * 1000
                assert await public_tool_names(session) == base_tools
                assert not await anyio.Path(release).exists()
                # No repair or execution request after the detected backend fault.
                _ = await anyio.Path(release).write_text("go", encoding="utf-8")
                await wait_idle(info, token)
                with anyio.fail_after(20):
                    while True:
                        current = await run_sync(
                            ExecutionLedger(Path(info.state_dir)).read, operation
                        )
                        if current.state == "OBSERVED":
                            break
                        assert current.state in {"SUBMITTED", "RECONCILING"}
                        await anyio.sleep(0.05)
                saved = record(
                    await session.call_tool(
                        "read_execution_receipt",
                        {"state_dir": info.state_dir, "operation_id": operation},
                    )
                )
                assert saved == current
                assert saved.uid == submitted.uid
                assert saved.generation == info.kernel_generation
                assert saved.receipt is not None
                assert saved.receipt.status == "ok"
                assert "direct-notification-receipt" in json.dumps(saved.receipt.outputs)
                listing = await http.get("/api/kernels")
                _ = listing.raise_for_status()
                assert [
                    x.id for x in TypeAdapter(list[KernelInfo]).validate_json(listing.content)
                ] == [info.kernel_id]
                assert not await run_sync(_has_backend_child, parent)
                assert not child_alive(child)
                assert child_alive(parent)
                with pytest.raises(SessionRuntimeError):
                    _ = SessionLease.acquire(Path(info.state_dir))
                assert await anyio.Path(effect).read_text(encoding="utf-8") == "effect\n"
                assert notices.count == 2
                assert await public_tool_names(session) == base_tools
                with capsys.disabled():
                    print(  # noqa: T201
                        "JUPYTER_HOST_NOTIFICATION mode=direct host_notification=1",
                        "original_uid=1 effects=1 replacement_backends=0 manual_repair_calls=0",
                        f"kill_to_notification_ms={notice_ms:.3f}",
                    )
    finally:
        if not await anyio.Path(release).exists():
            _ = await anyio.Path(release).write_text("cleanup", encoding="utf-8")
        if info is not None:
            await stop_saved_session(Path(info.state_dir))
