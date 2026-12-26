# Copyright (c) 2026 jlee-ax
"""Check actual SQLite persistence under the selected lease, including races."""

from __future__ import annotations

import os
import sqlite3
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from anyio.to_thread import run_sync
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

    from pydantic import JsonValue

    from jupyter_live_mcp.runtime_models import SessionInfo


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
