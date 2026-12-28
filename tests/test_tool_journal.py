# Copyright (c) 2026 jlee-ax
"""Check actual SQLite persistence under the selected lease, including races."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import CallToolResult, TextContent, Tool
from test_continuity_integration import text  # pyright: ignore[reportImplicitRelativeImport]
from test_execution_receipts import (  # pyright: ignore[reportImplicitRelativeImport]
    TOKEN,
    fake_generation,
    peer,
    selected,
)

from jupyter_live_mcp.backend import BackendConnection
from jupyter_live_mcp.controller import NOTEBOOK_TOOLS, Controller
from jupyter_live_mcp.document_profile import DOCUMENT_CHILD_TOOL
from jupyter_live_mcp.execution_ledger import MAX_OUTPUT_BYTES
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.tool_journal import (
    ToolJournal,
    ToolRecord,
    _intent,  # pyright: ignore[reportPrivateUsage]
    with_operation_id,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from mcp.shared.session import ProgressFnT
    from pydantic import JsonValue

    from jupyter_live_mcp.environment_models import EnvironmentInfo
    from jupyter_live_mcp.runtime_models import SessionInfo
    from jupyter_live_mcp.tool_journal import ToolSummary


pytestmark = pytest.mark.skipif(os.name != "posix", reason="Private POSIX receipt store")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@asynccontextmanager
async def _controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[tuple[Controller, SessionInfo], None]:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    root = tmp_path / "root"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            try:
                yield Controller(BackendConnection(tasks), runtime), info
            finally:
                await runtime.detach()


def _reply(value: str, *, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=value)], isError=error)


@pytest.mark.anyio
async def test_all_notebook_tools_recover_exact_results_without_redispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def dispatch(name: str, args: dict[str, JsonValue]) -> CallToolResult:
        assert args == {"arg": "unretained-argument"}
        calls.append(name)
        return _reply(name, error=name == "restart_notebook")

    async with _controller(tmp_path, monkeypatch) as (controller, info):
        monkeypatch.setattr(controller, "_notebook", dispatch)
        database = ToolJournal(Path(info.state_dir))
        for name in sorted(NOTEBOOK_TOOLS):
            original = Tool(name=name, inputSchema={"type": "object", "properties": {}})
            assert "operation_id" in str(with_operation_id(original).inputSchema)
            assert "operation_id" not in str(original.inputSchema)
            op = str(uuid.uuid4())
            args: dict[str, JsonValue] = {"operation_id": op, "arg": "unretained-argument"}
            reply = await controller.call(name, args)
            assert await controller.call(name, args) == reply
            saved = await run_sync(database.read, op)
            assert saved.response == reply
            assert saved.state == ("ERROR" if reply.isError else "RETURNED")
            with pytest.raises(SessionRuntimeError, match="different arguments"):
                _ = await controller.call(name, {**args, "arg": "changed"})
        assert calls == sorted(NOTEBOOK_TOOLS)
        assert b"unretained-argument" not in await anyio.Path(database.path).read_bytes()
        assert (await anyio.Path(database.path).stat()).st_mode & 0o777 == 0o600
        _ = await controller.runtime.detach()
        options: dict[str, JsonValue] = {"kind": "notebook", "state_dir": info.state_dir}
        summary = await controller.call("list_execution_receipts", options)
        assert "response" not in text(summary)
        assert len(await run_sync(database.summaries)) == len(NOTEBOOK_TOOLS)
        first = (await run_sync(database.summaries))[0]
        stored = await controller.call(
            "read_execution_receipt", {**options, "operation_id": first.operation_id}
        )
        assert ToolRecord.model_validate_json(text(stored)).tool == first.tool


@pytest.mark.anyio
async def test_concurrent_duplicates_observe_running_and_share_one_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arrived, release = anyio.Event(), anyio.Event()
    effects: list[str] = []
    answers: list[CallToolResult] = []
    op = str(uuid.uuid4())

    async def blocked(name: str, _args: dict[str, JsonValue]) -> CallToolResult:
        effects.append(name)
        arrived.set()
        await release.wait()
        return _reply("finished")

    async with _controller(tmp_path, monkeypatch) as (controller, info):
        monkeypatch.setattr(controller, "_notebook", blocked)

        async def run() -> None:
            answers.append(await controller.call("execute_cell", {"operation_id": op}))

        async with anyio.create_task_group() as tasks:
            for _ in range(8):
                _ = tasks.start_soon(run)
            await arrived.wait()
            with anyio.fail_after(3):
                observed = await controller.call(
                    "read_execution_receipt",
                    {"kind": "notebook", "state_dir": info.state_dir, "operation_id": op},
                )
                assert ToolRecord.model_validate_json(text(observed)).state == "RUNNING"
            assert effects == ["execute_cell"]
            release.set()
        assert answers == [_reply("finished")] * 8
        assert effects == ["execute_cell"]


@pytest.mark.anyio
async def test_lost_response_and_cancellation_never_become_replayable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = anyio.Event()
    calls: list[str] = []

    async def uncertain(name: str, _args: dict[str, JsonValue]) -> CallToolResult:
        calls.append(name)
        entered.set()
        if name == "execute_cell":
            await anyio.sleep_forever()
        message = "lost"
        raise RuntimeError(message)

    async with _controller(tmp_path, monkeypatch) as (controller, info):
        monkeypatch.setattr(controller, "_notebook", uncertain)
        journal = ToolJournal(Path(info.state_dir))
        for name in ("execute_cell", "insert_cell"):
            op = str(uuid.uuid4())
            args: dict[str, JsonValue] = {"operation_id": op}
            if name == "execute_cell":
                async with anyio.create_task_group() as tasks:
                    _ = tasks.start_soon(controller.call, name, args)
                    await entered.wait()
                    tasks.cancel_scope.cancel()
            else:
                with pytest.raises(RuntimeError, match="lost"):
                    _ = await controller.call(name, args)
            assert (await run_sync(journal.read, op)).state == "UNKNOWN"
            with pytest.raises(SessionRuntimeError, match="UNKNOWN"):
                _ = await controller.call(name, args)
        assert calls == ["execute_cell", "insert_cell"]


def test_interrupted_owner_retention_and_storage_integrity(tmp_path: Path) -> None:
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        state = Path(info.state_dir)
        journal = ToolJournal(state)
        intent = _intent(str(uuid.uuid4()), "move_cell", {}, info)
        assert journal.claim(intent) is None
        reopened = ToolJournal(state)
        reopened.recover()
        assert reopened.read(intent.operation_id).state == "UNKNOWN"
        assert reopened.claim(intent) is not None
        with pytest.raises(SessionRuntimeError, match="claim changed"):
            journal.finish(intent, _reply("late reply"), TOKEN)
        for sensitive in (TOKEN, "x" * (MAX_OUTPUT_BYTES + 1)):
            private = _intent(str(uuid.uuid4()), "read_cell", {}, info)
            assert journal.claim(private) is None
            journal.finish(private, _reply(sensitive), TOKEN)
            prior = reopened.read(private.operation_id)
            assert prior.output_omitted
            assert prior.response is None
            assert prior.state == "RETURNED"
        assert TOKEN.encode() not in journal.path.read_bytes()
        valid = _intent(str(uuid.uuid4()), "list_files", {}, info)
        assert journal.claim(valid) is None
        journal.finish(valid, _reply("original"), TOKEN)
        with closing(sqlite3.connect(journal.path)) as db:
            _ = db.execute("UPDATE op SET response=? WHERE id=?", (b"tampered", valid.operation_id))
            db.commit()
        with pytest.raises(SessionRuntimeError, match="damaged"):
            _ = reopened.read(valid.operation_id)
        journal.path.chmod(0o644)
        with pytest.raises(SessionRuntimeError):
            _ = reopened.read(valid.operation_id)


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["epoch", "generation"])
async def test_waiting_execution_cannot_follow_a_new_owner_or_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    async with _controller(tmp_path, monkeypatch) as (controller, info):
        started = anyio.Event()
        sent: list[str] = []

        async def dispatch(name: str, _args: dict[str, JsonValue]) -> CallToolResult:
            sent.append(name)
            return _reply("wrong owner")

        async def queued() -> None:
            started.set()
            with pytest.raises(SessionRuntimeError, match="changed while queued"):
                _ = await controller.call("execute_code", {"operation_id": str(uuid.uuid4())})

        monkeypatch.setattr(controller, "_notebook", dispatch)
        async with (
            anyio.create_task_group() as tasks,
            controller._lock,  # pyright: ignore[reportPrivateUsage]
        ):
            _ = tasks.start_soon(queued)
            await started.wait()
            if change == "epoch":
                controller.backend._epoch += 1  # pyright: ignore[reportPrivateUsage]
            else:
                controller.runtime._info = info.model_copy(  # pyright: ignore[reportPrivateUsage]
                    update={"kernel_generation": "different"}
                )
        assert not sent
        assert not await anyio.Path(ToolJournal(Path(info.state_dir)).path).exists()


def test_zero_length_database_does_not_rearm_a_claim(tmp_path: Path) -> None:
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        journal = ToolJournal(Path(info.state_dir))
        intent = _intent(str(uuid.uuid4()), "execute_cell", {}, info)
        assert journal.claim(intent) is None
        journal.finish(intent, _reply("original"), TOKEN)
        _ = journal.path.write_bytes(b"")
        with pytest.raises(SessionRuntimeError, match="empty"):
            _ = journal.claim(intent)
        assert journal.path.stat().st_size == 0


@pytest.mark.anyio
async def test_optional_journal_recovery_failure_preserves_ordinary_attach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    calls: list[str] = []
    root = tmp_path / "root"
    with peer() as fixture:
        info, env = selected(root, fixture)

        def inspect(_path: Path) -> EnvironmentInfo:
            return env

        runtime = SessionManager(root)
        journal = ToolJournal(Path(info.state_dir))
        op = str(uuid.uuid4())
        intent = _intent(op, "execute_code", {}, info)
        assert journal.claim(intent) is None
        journal.finish(intent, _reply("stored"), TOKEN)
        monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", inspect)

        async def start(_info: SessionInfo) -> None:
            assert _info == info

        def unavailable(_journal: ToolJournal) -> None:
            message = "private storage failure"
            raise OSError(message)

        async def dispatch(name: str, _args: dict[str, JsonValue]) -> CallToolResult:
            calls.append(name)
            return _reply("live")

        async with anyio.create_task_group() as tasks:
            controller = Controller(BackendConnection(tasks), runtime)
            monkeypatch.setattr(controller, "_start_backend", start)
            monkeypatch.setattr(controller, "_notebook", dispatch)
            try:
                with monkeypatch.context() as outage:
                    outage.setattr(ToolJournal, "recover", unavailable)
                    _ = await controller.call(
                        "attach_session",
                        {
                            "state_dir": info.state_dir,
                            "project": info.project,
                            "python_path": info.python,
                        },
                    )
                    assert runtime.info == info
                    assert await controller.call("list_files", {}) == _reply("live")
                    status = await controller.call("session_info", {})
                    assert (status.structuredContent or {}).get("notebook_journal") == "unavailable"
                    with pytest.raises(SessionRuntimeError, match="journal"):
                        _ = await controller.call(
                            "insert_cell", {"operation_id": str(uuid.uuid4())}
                        )
                assert await controller.call("execute_code", {"operation_id": op}) == _reply(
                    "stored"
                )
                assert calls == ["list_files"]
                assert (await controller.call("session_info", {})).structuredContent is None
            finally:
                await runtime.detach()


async def _finish_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, *, committed: bool
) -> None:

    original = ToolJournal.finish
    op = str(uuid.uuid4())
    args: dict[str, JsonValue] = {"operation_id": op}
    calls: list[str] = []
    answer = _reply("actual reply", error=outcome == "error_reply")

    def fail(
        store: ToolJournal, intent: ToolSummary, response: CallToolResult | None, token: str
    ) -> None:
        if committed:
            original(store, intent, response, token)
        message = "private storage failure"
        raise OSError(message)

    async def dispatch(name: str, _args: dict[str, JsonValue]) -> CallToolResult:
        calls.append(name)
        if outcome == "exception":
            message = "dispatch failed"
            raise RuntimeError(message)
        if outcome == "cancel":
            raise asyncio.CancelledError
        return answer

    async with _controller(tmp_path, monkeypatch) as (controller, info):
        monkeypatch.setattr(controller, "_notebook", dispatch)
        monkeypatch.setattr(ToolJournal, "finish", fail)
        if outcome == "exception":
            with pytest.raises(RuntimeError, match="dispatch failed"):
                _ = await controller.call("execute_cell", args)
        elif outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                _ = await controller.call("execute_cell", args)
        else:
            assert await controller.call("execute_cell", args) is answer
        status = await controller.call("session_info", {})
        assert (status.structuredContent or {}).get("notebook_journal") == "write_unverified"
        if committed:
            assert await controller.call("execute_cell", args) == answer
        else:
            with pytest.raises(SessionRuntimeError, match="UNKNOWN"):
                _ = await controller.call("execute_cell", args)
            assert ToolJournal(Path(info.state_dir)).read(op).state == "UNKNOWN"
        assert calls == ["execute_cell"]


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["before_commit", "after_commit"])
async def test_notebook_reply_survives_terminal_persistence_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    await _finish_failure(tmp_path, monkeypatch, "success", committed=fault == "after_commit")


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["error_reply", "exception", "cancel"])
async def test_terminal_persistence_failure_preserves_original_dispatch_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    await _finish_failure(tmp_path, monkeypatch, outcome, committed=False)


@pytest.mark.anyio
@pytest.mark.parametrize("tool", sorted(NOTEBOOK_TOOLS))
async def test_each_tool_reconciles_only_its_own_final_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """Exercise the controller, waiter and real journal with a scripted child."""
    async with _controller(tmp_path, monkeypatch) as (controller, info):
        backend = controller.backend
        journal = ToolJournal(Path(info.state_dir))
        monkeypatch.setattr(controller, "_notebook", backend.call)
        backend.tools = [
            Tool(name=name, inputSchema={"type": "object"}) for name in (tool, DOCUMENT_CHILD_TOOL)
        ]
        monkeypatch.setattr(backend, "_document_observer", True)
        for epoch, fault in enumerate(
            ("lost", "cancel", "confirmed", "storage", "before_dispatch"), start=1
        ):
            monkeypatch.setattr(backend, "_epoch", epoch)
            await _interrupt_one(controller, journal, tool, fault, monkeypatch)


async def _interrupt_one(
    controller: Controller,
    journal: ToolJournal,
    tool: str,
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = controller.backend
    op = str(uuid.uuid4())
    args: dict[str, JsonValue] = {"operation_id": op}
    calls: list[str] = []
    answer = _reply(f"{tool}-{fault}", error=tool == "delete_cell")

    async def send(
        name: str,
        arguments: dict[str, JsonValue],
        *,
        progress_callback: ProgressFnT,
        meta: dict[str, str],
    ) -> CallToolResult:
        assert name == tool
        assert not arguments
        calls.append(name)
        if fault != "lost":
            nonce = meta["jupyter-live/final-v1"]
            payload = answer.model_dump_json(by_alias=True, exclude_none=True)
            await progress_callback(1, 1, f"{nonce}:{name}:{payload}")
        if fault == "cancel":
            raise asyncio.CancelledError
        raise anyio.BrokenResourceError

    def unavailable(*_args: object) -> None:
        message = "storage offline"
        raise OSError(message)

    incoming, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    writer, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    async with incoming, outgoing, ClientSession(reader, writer) as session:
        monkeypatch.setattr(session, "call_tool", send)
        monkeypatch.setattr(session, "_tool_output_schemas", {tool: None})
        monkeypatch.setattr(backend, "_session", session)
        with monkeypatch.context() as store:
            if fault == "before_dispatch":
                store.setattr(ToolJournal, "claim", unavailable)
                with pytest.raises(OSError, match="offline"):
                    _ = await controller.call(tool, args)
                assert not calls
                return
            if fault == "storage":
                store.setattr(ToolJournal, "finish", unavailable)
            if fault == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    _ = await controller.call(tool, args)
            elif fault == "lost":
                with pytest.raises(SessionRuntimeError, match="UNKNOWN"):
                    _ = await controller.call(tool, args)
            else:
                assert await controller.call(tool, args) == answer
        if fault == "confirmed":
            assert (await run_sync(journal.read, op)).response == answer
            assert await controller.call(tool, args) == answer
        else:
            with pytest.raises(SessionRuntimeError, match="UNKNOWN"):
                _ = await controller.call(tool, args)
            assert (await run_sync(journal.read, op)).state == "UNKNOWN"
        assert calls == [tool]


def _restart_success(alias: str) -> str:
    return (
        f"Notebook '{alias}' kernel restarted successfully. "
        "Memory state and imported packages have been cleared."
    )


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["use_notebook", "restart_notebook"])
async def test_public_reply_and_receipt_survive_an_unverified_postcondition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    answer = _reply(_restart_success("analysis") if tool == "restart_notebook" else "selected")
    op = str(uuid.uuid4())
    args: dict[str, JsonValue] = {"notebook_name": "analysis", "operation_id": op}
    if tool == "use_notebook":
        args["notebook_path"] = "analysis.ipynb"
    calls: list[str] = []

    async def send(name: str, _args: dict[str, JsonValue]) -> CallToolResult:
        if name == DOCUMENT_CHILD_TOOL:
            return _reply("selection unavailable", error=True)
        calls.append(name)
        return answer

    async def observe() -> None:
        message = "post-restart observation failed"
        raise OSError(message)

    def ready(_backend: BackendConnection) -> bool:
        return True

    async with _controller(tmp_path, monkeypatch) as (controller, info):
        monkeypatch.setattr(controller, "_unbound", tool == "use_notebook")
        monkeypatch.setattr(controller, "_selection_confirmed", True)
        monkeypatch.setattr(controller, "_reconnections", 1)
        monkeypatch.setattr(BackendConnection, "ready", property(ready))
        monkeypatch.setattr(BackendConnection, "document_observer_ready", property(ready))
        monkeypatch.setattr(controller.backend, "call", send)
        monkeypatch.setattr(controller, "_after_restart", observe)
        controller.backend.tools = [
            Tool(name=name, inputSchema={"type": "object"}) for name in (tool, "insert_cell")
        ]
        assert await controller.call(tool, args) == answer
        assert await controller.call(tool, args) == answer
        assert ToolJournal(Path(info.state_dir)).read(op).response == answer
        assert "insert_cell" not in {item.name for item in controller.tools()}
        with pytest.raises(SessionRuntimeError):
            _ = await controller.call("insert_cell", {})
        assert controller.runtime.info == info
        assert calls == [tool]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["failed", "missing", "wrong_alias", "acknowledged"])
async def test_only_the_exact_positive_restart_acknowledgement_can_change_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    messages = {
        "failed": (
            "Failed to restart notebook 'analysis'. The kernel may not support restart operation."
        ),
        "missing": "Notebook 'analysis' is not connected. All currently connected notebooks: []",
        "wrong_alias": _restart_success("other"),
        "acknowledged": _restart_success("analysis"),
    }
    probes: list[str] = []
    answer = _reply(messages[kind])

    async def send(name: str, _args: dict[str, JsonValue]) -> CallToolResult:
        assert name == "restart_notebook"
        return answer

    async def verify() -> None:
        probes.append("generation")

    async with _controller(tmp_path, monkeypatch) as (controller, _):
        monkeypatch.setattr(controller.backend, "call", send)
        monkeypatch.setattr(controller, "_after_restart", verify)
        result = await controller.call("restart_notebook", {"notebook_name": "analysis"})
        assert result == answer
        assert probes == (["generation"] if kind == "acknowledged" else [])


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["execute_cell", "insert_execute_code_cell", "execute_code"])
async def test_negative_timeout_never_dispatches_but_keeps_receipt_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    sent: list[dict[str, JsonValue]] = []

    async def dispatch(_name: str, args: dict[str, JsonValue]) -> CallToolResult:
        sent.append(args)
        return _reply("executed")

    async with _controller(tmp_path, monkeypatch) as (controller, info):
        monkeypatch.setattr(controller, "_notebook", dispatch)
        journal = ToolJournal(Path(info.state_dir))
        prior = str(uuid.uuid4())
        invalid: dict[str, JsonValue] = {"timeout": -1}
        intent = _intent(prior, name, invalid, info)
        assert await run_sync(journal.claim, intent) is None
        original = _reply("historical reply")
        await run_sync(journal.finish, intent, original, controller.runtime.token)
        assert await controller.call(name, {**invalid, "operation_id": prior}) == original
        assert (await controller.call(name, {"timeout": -1.0})).isError
        op = str(uuid.uuid4())
        args: dict[str, JsonValue] = {**invalid, "operation_id": op}
        reply = await controller.call(name, args)
        assert reply.isError
        assert "timeout" in text(reply)
        assert await controller.call(name, args) == reply
        saved = await run_sync(journal.read, op)
        assert saved.state == "ERROR"
        assert saved.response == reply
        assert not sent
        valid: list[dict[str, JsonValue]] = [{}, {"timeout": 0}, {"timeout": 1}]
        for request in valid:
            assert not (await controller.call(name, request)).isError
        assert sent == valid
