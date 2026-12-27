# Copyright (c) 2026 jlee-ax
"""Physical session ownership and independent persistent MCP connections."""

from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client
from mcp.types import Tool
from pydantic import TypeAdapter
from test_continuity_integration import (  # pyright: ignore[reportImplicitRelativeImport]
    params_for,
    stop_controller_daemon_if_idle,
    text,
)
from test_execution_receipts import (  # pyright: ignore[reportImplicitRelativeImport]
    fake_generation,
    peer,
    selected,
)

from jupyter_live_mcp.backend import BackendConnection
from jupyter_live_mcp.controller import Controller, result
from jupyter_live_mcp.document_profile import DOCUMENT_PROFILE
from jupyter_live_mcp.document_recovery import DocumentRecovery, _Selection  # pyright: ignore[reportPrivateUsage]
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError
from jupyter_live_mcp.saved_sessions import stop_saved_session
from jupyter_live_mcp.server import RelayController, create_server, lifespan
from jupyter_live_mcp.session_registry import SessionLease, write_session
from jupyter_live_mcp.shared_sessions import QueuedJournal, QueuedOperation, SessionPool, Submission
from jupyter_live_mcp.tool_models import TrackedSubmitInput

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from mcp.types import CallToolResult
    from pydantic import JsonValue

    from jupyter_live_mcp.environment_models import EnvironmentInfo


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@asynccontextmanager
async def relay(project: Path) -> AsyncGenerator[ClientSession]:
    async with (
        stdio_client(params_for(project, persistent=True)) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=90)) as client,
    ):
        _ = await client.initialize()
        yield client


async def checked(client: ClientSession, name: str, **args: JsonValue) -> str:
    response = await client.call_tool(name, args)
    assert not response.isError, text(response)
    return text(response)


async def queued_result(host: ClientSession, info: SessionInfo, operation: str) -> str:
    with anyio.fail_after(45):
        while True:
            receipt = await checked(
                host,
                "read_execution_receipt",
                state_dir=info.state_dir,
                operation_id=operation,
                kind="queued",
            )
            state = QueuedOperation.model_validate_json(receipt).state
            if state not in {"WAITING", "RUNNING"}:
                assert state == "RETURNED", state
                return receipt
            await anyio.sleep(0.1)


async def live_queue(
    project: Path, one: ClientSession, two: ClientSession, info: SessionInfo
) -> None:
    """Hold one real kernel, make progress in another and cancel a queued middle slot."""
    side = project / "independent"
    await anyio.Path(side).mkdir()
    wait, release = project / "waiting", project / "go"
    op, dropped, last = (str(uuid.uuid4()) for _ in range(3))
    code = f"""from pathlib import Path
import time
order = ['first']
Path({str(wait)!r}).touch()
for i in range(600):
    if Path({str(release)!r}).exists():
        break
    time.sleep(0.05)
print('first-result')
"""
    final_code = "order.append('last'); print('sequence', '-'.join(order))"
    async with relay(project) as separate:
        second = SessionInfo.model_validate_json(
            await checked(
                separate, "start_session", project=str(side), python_path=info.python, shared=True
            )
        )
        try:
            assert second.kernel_id != info.kernel_id
            first = await checked(one, "queue_execution", operation_id=op, code=code)
            assert QueuedOperation.model_validate_json(first).state == "WAITING"
            with anyio.fail_after(15):
                while not await anyio.Path(wait).exists():  # noqa: ASYNC110 - another process
                    await anyio.sleep(0.05)
            _ = await checked(
                two, "queue_execution", operation_id=dropped, code="order.append('bad')"
            )
            _ = await checked(one, "queue_execution", operation_id=last, code=final_code)
            assert "CANCELLED" in await checked(
                one, "cancel_queued_execution", operation_id=dropped
            )
            assert "RUNNING" in await checked(two, "cancel_queued_execution", operation_id=op)
            assert "CANCELLED" in await checked(
                two, "queue_execution", operation_id=dropped, code="order.append('bad')"
            )
            _ = await checked(
                separate, "queue_execution", operation_id=op, code="print('independent-result')"
            )
            assert "independent-result" in await queued_result(separate, second, op)
            state = await checked(
                two, "list_execution_receipts", state_dir=info.state_dir, kind="queued"
            )
            assert [
                item.state for item in TypeAdapter(list[QueuedOperation]).validate_json(state)
            ] == ["RUNNING", "CANCELLED", "WAITING"]
            await anyio.Path(release).touch()
            assert "sequence first-last" in await queued_result(two, info, last)
            assert "first-result" in await queued_result(one, info, op)
            assert "sequence first-last" in await checked(
                two, "queue_execution", operation_id=last, code=final_code
            )
            assert "first-last-last" not in await checked(
                one, "execute_code", code="print('-'.join(order))"
            )
        finally:
            await anyio.Path(release).touch()
            _ = await checked(separate, "stop_session")


async def two_hosts(project: Path, owner: ClientSession, info: SessionInfo) -> str:
    selection: dict[str, JsonValue] = {
        "state_dir": info.state_dir,
        "python_path": info.python,
        "project": info.project,
    }
    operation = str(uuid.uuid4())
    source = "shared_count = globals().get('shared_count', 0) + 1; print('effect', shared_count)"
    async with relay(project) as other:
        assert "selection_required" in await checked(other, "session_info")
        assert (await other.call_tool("attach_session", selection)).isError
        selection["shared"] = True
        assert (
            await other.call_tool("attach_session", {**selection, "project": str(project.parent)})
        ).isError
        assert (
            SessionInfo.model_validate_json(await checked(other, "attach_session", **selection))
            == info
        )
        status = await owner.call_tool("session_info", {})
        assert status.structuredContent == {"shared": True, "attached_hosts": 2}
        assert (await owner.call_tool("stop_session", {})).isError
        assert (await owner.call_tool("restart_notebook", {"notebook_name": "private"})).isError
        _ = await checked(
            owner,
            "use_notebook",
            notebook_name="private",
            notebook_path="alpha.ipynb",
            mode="create",
        )
        assert "private" not in await checked(other, "list_notebooks")
        _ = await checked(
            other,
            "use_notebook",
            notebook_name="private",
            notebook_path="beta.ipynb",
            mode="create",
        )
        assert "alpha.ipynb" not in await checked(other, "list_notebooks")
        _ = await checked(other, "read_notebook", notebook_name="private", for_edit=True)
        _ = await checked(owner, "read_notebook", notebook_name="private", for_edit=True)
        assert "beta.ipynb" not in await checked(owner, "list_notebooks")
        await live_queue(project, owner, other, info)
        answer = await checked(other, "execute_code", code=source, operation_id=operation)
        assert "effect 1" in answer
        assert answer == await checked(owner, "execute_code", code=source, operation_id=operation)
    assert "alpha.ipynb" in await checked(owner, "list_notebooks")
    _ = await checked(owner, "read_notebook", notebook_name="private", for_edit=True)
    assert "effect 1" in await checked(owner, "execute_code", code="print('effect', shared_count)")
    return operation


@pytest.mark.anyio
@pytest.mark.integration
async def test_shared_runtime_across_relays_and_service_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "project"
    await anyio.Path(project).mkdir()
    info: SessionInfo | None = None
    try:
        async with relay(project) as owner:
            started = await checked(
                owner, "start_session", project=str(project), python_path=python, shared=True
            )
            info = SessionInfo.model_validate_json(started)
            op = await two_hosts(project, owner, info)
        await stop_controller_daemon_if_idle()
        async with relay(project) as fresh:
            receipt = await checked(
                fresh,
                "read_execution_receipt",
                state_dir=info.state_dir,
                operation_id=op,
                kind="notebook",
            )
            assert "RETURNED" in receipt
            assert "effect 1" in receipt
            attached = await checked(
                fresh,
                "attach_session",
                project=info.project,
                python_path=info.python,
                state_dir=info.state_dir,
                shared=True,
            )
            assert SessionInfo.model_validate_json(attached) == info
            assert "effect 1" in await checked(
                fresh, "execute_code", code="print('effect', shared_count)"
            )
            _ = await checked(fresh, "stop_session")
    finally:
        await stop_controller_daemon_if_idle()
        if info and await anyio.Path(info.token_file).exists():
            await stop_saved_session(Path(info.state_dir))


@pytest.mark.anyio
async def test_direct_host_never_silently_downgrades_shared_mode(tmp_path: Path) -> None:
    async with anyio.create_task_group() as tasks:
        plain = Controller(BackendConnection(tasks), SessionManager(tmp_path))
        with pytest.raises(SessionRuntimeError, match="persistent"):
            _ = await plain.call("start_session", {"python_path": "unused", "shared": True})
        assert plain.runtime.info is None


@asynccontextmanager
async def pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[tuple[RelayController, RelayController, SessionPool, SessionInfo]]:
    root = tmp_path / "root"
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    with peer() as fixture:
        info, env = selected(root, fixture)

        def inspect(_: Path) -> EnvironmentInfo:
            return env

        async def ready(worker: Controller, selected_info: SessionInfo) -> None:
            assert selected_info == info
            worker.backend.tools = [Tool(name="execute_code", inputSchema={"type": "object"})]

        monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", inspect)

        def state_root(_: str) -> Path:
            return root

        monkeypatch.setattr("jupyter_live_mcp.runtime.user_state_path", state_root)
        monkeypatch.setattr(Controller, "_start_backend", ready)
        pool = SessionPool()
        async with anyio.create_task_group() as tasks:
            one, two = (
                RelayController(BackendConnection(tasks), SessionManager(root), pool, tasks)
                for _ in range(2)
            )
            try:
                yield one, two, pool, info
            finally:
                await one.shutdown()
                await two.shutdown()
                await pool.expire(0)


def attach_info(info: SessionInfo) -> dict[str, JsonValue]:
    return {
        "state_dir": info.state_dir,
        "project": info.project,
        "python_path": info.python,
        "shared": True,
    }


@pytest.mark.anyio
async def test_pool_last_detach_releases_and_eof_preserves_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with pair(tmp_path, monkeypatch) as (one, two, pool, info):
        args = attach_info(info)
        _ = await one.call("attach_session", args)
        await one.shutdown()
        with pytest.raises(SessionRuntimeError, match="already controlled"):
            SessionLease.acquire(Path(info.state_dir)).close()
        _ = await two.call("attach_session", args)
        await pool.expire(0)
        assert (await two.call("session_info", {})).structuredContent == {
            "attached_hosts": 1,
            "shared": True,
        }
        _ = await two.call("detach_session", {})
        SessionLease.acquire(Path(info.state_dir)).close()
        assert "selection_required" in text(await two.call("session_info", {}))


@pytest.mark.anyio
async def test_host_join_checks_live_generation_and_single_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with pair(tmp_path, monkeypatch) as (one, two, pool, info):
        args = attach_info(info)
        _ = await one.call("attach_session", args)

        async def new_generation(_: SessionManager) -> str:
            return "different"

        with monkeypatch.context() as change:
            change.setattr(SessionManager, "generation", new_generation)
            with pytest.raises(SessionRuntimeError, match="generation"):
                _ = await two.call("attach_session", args)
            assert "selection_required" in text(await two.call("session_info", {}))
            with pytest.raises(SessionRuntimeError, match="generation"):
                _ = await one.call("read_cell", {"cell_index": 0})
        with pytest.raises(SessionRuntimeError, match="explicitly"):
            _ = await one.call("read_cell", {"cell_index": 0})
        _ = await two.call("attach_session", args)
        with pytest.raises(SessionRuntimeError, match="Other hosts"):
            _ = await two.call("stop_session", {})
        _ = await one.call("detach_session", {})
        with pytest.raises(SessionRuntimeError, match="already controlled"):
            SessionLease.acquire(Path(info.state_dir)).close()
        await two.shutdown()
        await pool.expire(0)
        SessionLease.acquire(Path(info.state_dir)).close()


@pytest.mark.anyio
async def test_active_install_rejected_and_failed_join_preserves_idle_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with pair(tmp_path, monkeypatch) as (one, two, _, info):
        args = attach_info(info)
        _ = await one.call("attach_session", args)
        with pytest.raises(SessionRuntimeError, match="before starting"):
            _ = await one.call("install_dependencies", {"python_path": "unused"})
        await one.shutdown()
        with pytest.raises(SessionRuntimeError, match="provenance"):
            _ = await two.call("attach_session", {**args, "project": str(tmp_path)})
        with pytest.raises(SessionRuntimeError, match="already controlled"):
            SessionLease.acquire(Path(info.state_dir)).close()
        _ = await two.call("attach_session", args)


@pytest.mark.anyio
@pytest.mark.parametrize("lost", ["revoke", "bind"])
async def test_lost_confirmation_only_retires_one_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    root = tmp_path / "state"
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)

    def supported(_python: str) -> bool:
        return True

    def ready(_backend: BackendConnection) -> bool:
        return True

    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", supported)
    monkeypatch.setattr(BackendConnection, "document_observer_ready", property(ready))
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        state = Path(info.state_dir)
        write_session(state, info)
        runtime = SessionManager(root)
        _ = await anyio.Path(root / "live.ipynb").write_text("fixture")
        assert await runtime.attach(state, root, env) == info
        parent = runtime.document_owner
        async with anyio.create_task_group() as tasks:
            sibling, leaving = (
                DocumentRecovery(runtime, BackendConnection(tasks), shared=True) for _ in range(2)
            )

            async def selection(name: str) -> _Selection:
                return _Selection(
                    name=name,
                    exists=True,
                    path="live.ipynb",
                    current=name,
                    kernel_id=info.kernel_id,
                )

            async def accepted(_body: dict[str, JsonValue]) -> object:
                return {"handle": "A" * 32, "file_id": str(uuid.uuid4()), "path": "live.ipynb"}

            async def uncertain(body: dict[str, JsonValue]) -> object:
                if body["op"] == lost:
                    message = "lost confirmation"
                    raise SessionRuntimeError(message)
                return await accepted(body)

            try:
                for doc in (sibling, leaving):
                    monkeypatch.setattr(doc, "_selection", selection)
                    monkeypatch.setattr(doc, "_request", accepted if doc is sibling else uncertain)
                    _ = doc._capability(info, parent)  # pyright: ignore[reportPrivateUsage]
                    prepared = await doc.prepare("live", "live.ipynb")
                    assert prepared is not None
                    await doc.selected(prepared, tool_error=False)
                    if doc is sibling or lost == "revoke":
                        assert doc.available
                await leaving.drop("live")
                assert not leaving.available
                assert sibling.available
                assert runtime.document_owner == parent
                assert len([p async for p in anyio.Path(state).glob("document-host-*")]) == 1
            finally:
                sibling.clear()
                leaving.clear()
                await runtime.detach()
            assert not [p async for p in anyio.Path(state).glob("document-host-*")]


@pytest.mark.anyio
async def test_connection_cleanup_preserves_unrelated_files_and_retires_membership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with pair(tmp_path, monkeypatch) as (one, two, pool, info):
        _ = await one.call("attach_session", attach_info(info))
        _ = await two.call("attach_session", attach_info(info))
        member = one._member  # pyright: ignore[reportPrivateUsage]
        assert member is not None
        doc = member.worker._documents  # pyright: ignore[reportPrivateUsage]
        _ = doc._capability(info, "fixture")  # pyright: ignore[reportPrivateUsage]
        directories = [p async for p in anyio.Path(info.state_dir).glob("document-host-*")]
        assert len(directories) == 1
        unrelated = directories[0] / "foreign"
        _ = await unrelated.write_text("keep")
        await one.shutdown()
        assert await unrelated.read_text() == "keep"
        assert not await (directories[0] / "document-owner").exists()
        assert (await two.call("session_info", {})).structuredContent == {
            "shared": True,
            "attached_hosts": 1,
        }
        await two.shutdown()
        await pool.expire(0)
        SessionLease.acquire(Path(info.state_dir)).close()


def queue_args(code: str) -> dict[str, JsonValue]:
    return {"operation_id": str(uuid.uuid4()), "code": code}


async def operation_state(
    relay_host: RelayController, info: SessionInfo, args: dict[str, JsonValue]
) -> QueuedOperation:
    request: dict[str, JsonValue] = {
        "operation_id": args["operation_id"],
        "state_dir": info.state_dir,
        "kind": "queued",
    }
    return QueuedOperation.model_validate_json(
        text(await relay_host.call("read_execution_receipt", request))
    )


def ready_backend(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def ready(_backend: BackendConnection) -> bool:
        return True

    async def send(
        _backend: BackendConnection, name: str, arguments: dict[str, JsonValue]
    ) -> CallToolResult:
        assert name == "execute_code"
        code = str(arguments["code"])
        calls.append(code)
        if code == "lost reply":
            message = "No reply."
            raise SessionRuntimeError(message)
        return result({"observed": len(calls)})

    monkeypatch.setattr(BackendConnection, "ready", property(ready))
    monkeypatch.setattr(BackendConnection, "call", send)
    return calls


@pytest.mark.anyio
async def test_queue_owner_recovery_requires_original_code_and_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = ready_backend(monkeypatch)
    async with pair(tmp_path, monkeypatch) as (one, two, _, info):
        args = attach_info(info)
        _ = await one.call("attach_session", args)
        lost, oldest, newest = (
            queue_args(code) for code in ("sent", "resume-first", "resume-last")
        )

        def checkpoint() -> None:
            jobs = [
                Submission.prepare(TrackedSubmitInput.model_validate(item), info, one.backend)
                for item in (lost, oldest, newest)
            ]
            store = jobs[0].journal
            for job in jobs:
                assert store.enqueue(job.intent)[1]
            assert store.begin(jobs[0].intent)
            assert not store.begin(jobs[0].intent)
            assert b"resume-first" not in store.path.read_bytes()

        await anyio.to_thread.run_sync(checkpoint)
        _ = await one.call("detach_session", {})
        _ = await two.call("attach_session", args)
        assert (await operation_state(two, info, lost)).state == "UNKNOWN"
        assert (await operation_state(two, info, oldest)).state == "PAUSED"
        assert "UNKNOWN" in text(await two.call("queue_execution", lost))
        with pytest.raises(SessionRuntimeError, match="earliest"):
            _ = await two.call("queue_execution", newest)
        with pytest.raises(SessionRuntimeError, match="different source"):
            _ = await two.call("queue_execution", {**oldest, "code": "different"})
        assert not calls
        _ = await two.call("queue_execution", oldest)
        _ = await two.call("queue_execution", newest)
        await two.shutdown()
        assert calls == ["resume-first", "resume-last"]
        assert (await operation_state(one, info, newest)).state == "RETURNED"
        _ = await one.call("attach_session", args)
        assert "observed" in text(await one.call("queue_execution", oldest))
        assert calls == ["resume-first", "resume-last"]


@pytest.mark.anyio
async def test_queue_pending_cancel_fairness_and_unconfirmed_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = ready_backend(monkeypatch)
    async with pair(tmp_path, monkeypatch) as (one, two, _, info):
        _ = await one.call("attach_session", attach_info(info))
        _ = await two.call("attach_session", attach_info(info))
        member = one._member  # pyright: ignore[reportPrivateUsage]
        assert member is not None
        uncertain = queue_args("lost reply")
        cancelled = queue_args("cancel me")
        requests = [queue_args(f"slot-{i}") for i in range(12)]
        async with member.session.turn:
            _ = await one.call("queue_execution", uncertain)
            _ = await two.call("queue_execution", cancelled)
            for i, args in enumerate(requests):
                _ = await (two if i % 3 == 1 else one).call("queue_execution", args)
            _ = await two.call("queue_execution", requests[0])
            assert (await operation_state(two, info, requests[0])).state == "WAITING"
            _ = await one.call(
                "cancel_queued_execution", {"operation_id": cancelled["operation_id"]}
            )
            assert (await operation_state(two, info, cancelled)).state == "CANCELLED"
            assert not calls
        _ = await two.call("session_info", {})
        assert calls == ["lost reply", *[str(r["code"]) for r in requests]]
        assert "UNKNOWN" in text(await two.call("queue_execution", uncertain))
        assert "CANCELLED" in text(await one.call("queue_execution", cancelled))
        assert (await operation_state(two, info, requests[-1])).sequence == len(requests) + 2
        assert calls.count("lost reply") == 1


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["claim", "finish", "generation"])
async def test_queue_storage_and_identity_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    calls = ready_backend(monkeypatch)
    async with pair(tmp_path, monkeypatch) as (one, two, _, info):
        _ = await one.call("attach_session", attach_info(info))
        request = queue_args("only-once")

        def fail(*_args: object) -> bool:
            message = "Storage unavailable"
            raise SessionRuntimeError(message)

        async def changed(_runtime: SessionManager) -> str:
            return "changed"

        with monkeypatch.context() as change:
            if fault == "generation":
                change.setattr(SessionManager, "generation", changed)
            else:
                change.setattr(QueuedJournal, "begin" if fault == "claim" else "finish", fail)
            _ = await one.call("queue_execution", request)
            _ = await one.call("detach_session", {})
        _ = await two.call("attach_session", attach_info(info))
        state = (await operation_state(two, info, request)).state
        if fault == "finish":
            assert state == "UNKNOWN"
            assert calls == ["only-once"]
        else:
            assert state == "PAUSED"
            assert not calls
        _ = await two.call("queue_execution", request)
        await two.shutdown()
        assert calls == ["only-once"]


@pytest.mark.anyio
async def test_disconnect_during_queue_wait_can_resume_on_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = ready_backend(monkeypatch)
    async with pair(tmp_path, monkeypatch) as (one, _, pool, info):
        _ = await one.call("attach_session", attach_info(info))
        member = one._member  # pyright: ignore[reportPrivateUsage]
        assert member is not None
        args = queue_args("resume")
        queued, closed = anyio.Event(), anyio.Event()
        cancel = anyio.CancelScope()
        opened, proceed = anyio.Event(), anyio.Event()

        async def disconnect() -> None:
            with cancel:
                async with lifespan(create_server(pool), sessions=pool) as client:
                    _ = await client.call("attach_session", attach_info(info))
                    opened.set()
                    await proceed.wait()
                    _ = await client.call("queue_execution", args)
                    queued.set()
                    await anyio.sleep_forever()
            closed.set()

        async with anyio.create_task_group() as tasks:
            _ = tasks.start_soon(disconnect)
            with anyio.fail_after(10):
                await opened.wait()
                async with member.session.turn:
                    proceed.set()
                    await queued.wait()
                    assert (await operation_state(one, info, args)).state == "WAITING"
                    cancel.cancel()
                await closed.wait()
        assert not calls
        assert (await operation_state(one, info, args)).state == "PAUSED"
        _ = await one.call("queue_execution", args)
        _ = await one.call("queue_execution", queue_args("next"))
        _ = await one.call("session_info", {})
        assert calls == ["resume", "next"]


@pytest.mark.anyio
async def test_same_host_direct_call_waits_for_admission_without_false_reselection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = ready_backend(monkeypatch)
    async with pair(tmp_path, monkeypatch) as (one, _, _, info):
        _ = await one.call("attach_session", attach_info(info))
        async with anyio.create_task_group() as tasks:
            _ = tasks.start_soon(one.call, "queue_execution", queue_args("queued"))
            direct: dict[str, JsonValue] = {"code": "direct"}
            _ = tasks.start_soon(one.call, "execute_code", direct)
        assert calls == ["queued", "direct"]


@pytest.mark.anyio
async def test_shared_selection_blocks_standalone_receipt_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with pair(tmp_path, monkeypatch) as (one, _, _, info):
        _ = await one.call("attach_session", attach_info(info))
        saved: dict[str, JsonValue] = {
            "operation_id": str(uuid.uuid4()),
            "project": info.project,
            "python_path": info.python,
            "state_dir": str(tmp_path / "unselected"),
        }
        with pytest.raises(SessionRuntimeError, match="Detach the current session"):
            _ = await one.call("reconcile_saved_execution", saved)
        assert text(await one.call("session_info", {})) == info.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("lost", [True, False])
async def test_stale_queue_inventory_cannot_reserve_a_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, lost: bool
) -> None:
    calls = ready_backend(monkeypatch)
    async with pair(tmp_path, monkeypatch) as (one, two, _, info):
        _ = await one.call("attach_session", attach_info(info))
        _ = await two.call("attach_session", attach_info(info))
        member = one._member  # pyright: ignore[reportPrivateUsage]
        assert member is not None
        assert "queue_execution" in {t.name for t in one.tools()}
        backend = member.worker.backend
        if lost:

            def available(b: BackendConnection) -> bool:
                return b is not backend

            monkeypatch.setattr(BackendConnection, "ready", property(available))
        else:
            backend.tools = []
        names = {t.name for t in one.tools()}
        assert "queue_execution" not in names
        assert "cancel_queued_execution" in names
        with pytest.raises(SessionRuntimeError, match="unavailable"):
            _ = await one.call("queue_execution", queue_args("stale"))
        first = queue_args("live")
        _ = await two.call("queue_execution", first)
        _ = await two.call("session_info", {})
        assert (await operation_state(one, info, first)).sequence == 1
        assert calls == ["live"]
