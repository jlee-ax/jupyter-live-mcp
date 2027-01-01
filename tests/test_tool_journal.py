# Copyright (c) 2026 jlee-ax
"""Check actual SQLite persistence under the selected lease, including races."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import TYPE_CHECKING, cast

import anyio
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import (
    CallToolResult,
    JSONRPCMessage,
    JSONRPCRequest,
    JSONRPCResponse,
    TextContent,
    Tool,
)
from test_continuity_integration import text  # pyright: ignore[reportImplicitRelativeImport]
from test_execution_receipts import (  # pyright: ignore[reportImplicitRelativeImport]
    TOKEN,
    fake_generation,
    peer,
    selected,
)

from jupyter_live_mcp import execution_ledger
from jupyter_live_mcp.backend import (
    BackendConnection,
    ExecutionDrain,
    _BackendSession,  # pyright: ignore[reportPrivateUsage]
)
from jupyter_live_mcp.controller import NOTEBOOK_TOOLS, Controller
from jupyter_live_mcp.document_profile import DOCUMENT_CHILD_TOOL, DOCUMENT_SNAPSHOT_TOOL
from jupyter_live_mcp.document_recovery import DocumentRecovery, ExecutionSnapshotError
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
    from collections.abc import AsyncGenerator, Callable

    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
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
@pytest.mark.parametrize("failure", ["loss", "refused", "wrong_type", "partial"])
async def test_lost_execution_snapshot_is_retained_without_redispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A retained pre-execution error is a reply, even after the controller detaches."""
    trace: list[str] = []

    def ready(_backend: BackendConnection) -> bool:
        return True

    async def snapshot(
        _docs: DocumentRecovery, action: str, alias: JsonValue, args: dict[str, JsonValue]
    ) -> None:
        trace.append(action)
        assert alias is None
        assert args == {"cell_index": 0, "expected_revision": "a" * 32}
        if failure == "loss":
            message = "No code sent."
            raise ExecutionSnapshotError(message)
        _ = await _docs._request(  # pyright: ignore[reportPrivateUsage]
            {"op": action, "args": args}, editing=True
        )
        pytest.fail("an unconfirmed source cannot reach execution")

    async def response(
        _docs: DocumentRecovery, body: dict[str, JsonValue], **_kwargs: object
    ) -> object:
        assert body["op"] == "execute_cell"
        if failure == "refused":
            message = "The original live document could not be verified."
            raise SessionRuntimeError(message)
        if failure == "wrong_type":
            return []
        return {"source": "never_run()"}

    async def unexpected(name: str, _args: dict[str, JsonValue]) -> None:
        trace.append(name)
        pytest.fail("no code or output should be sent")

    async with _controller(tmp_path, monkeypatch) as (controller, info):
        monkeypatch.setattr(BackendConnection, "document_observer_ready", property(ready))
        monkeypatch.setattr(DocumentRecovery, "edit_request", snapshot)
        monkeypatch.setattr(DocumentRecovery, "_document_reply", response)
        monkeypatch.setattr(controller.backend, "call", unexpected)
        controller.backend.tools = [
            Tool(name=name, inputSchema={"type": "object"})
            for name in ("execute_cell", "_jupyter_live_execute_snapshot_v1")
        ]
        op = str(uuid.uuid4())
        request: dict[str, JsonValue] = {
            "cell_index": 0,
            "expected_revision": "a" * 32,
            "operation_id": op,
        }
        reply = await controller.call("execute_cell", request)
        assert reply.isError
        assert reply.structuredContent
        assert reply.structuredContent["status"] == "EXECUTION_UNSENT"
        assert reply.structuredContent["executed"] is False
        assert await controller.call("execute_cell", request) == reply
        _ = await controller.runtime.detach()
        receipt = await controller.call(
            "read_execution_receipt",
            {"kind": "notebook", "state_dir": info.state_dir, "operation_id": op},
        )
        record = await run_sync(ToolJournal(Path(info.state_dir)).read, op)
        assert record.state == "ERROR"
        assert record.response == reply
        # Compare every public JSON field directly. The 1.29 SDK treats a
        # decoded "meta": null as an extra field instead of the "_meta" alias.
        assert json.loads(text(receipt)) == record.model_dump(mode="json")
        assert trace == ["execute_cell"]


async def _answer_request(
    outgoing: MemoryObjectReceiveStream[SessionMessage],
    incoming: MemoryObjectSendStream[SessionMessage | Exception],
    reply: CallToolResult,
    on_delivery: Callable[[str], None],
) -> None:
    request = (await outgoing.receive()).message.root
    assert isinstance(request, JSONRPCRequest)
    assert request.method == "tools/call"
    assert request.params
    assert not request.params["arguments"]
    name = cast("object", request.params["name"])
    assert isinstance(name, str)
    on_delivery(name)
    response = JSONRPCResponse(
        jsonrpc="2.0", id=request.id, result=reply.model_dump(mode="json", exclude_none=True)
    )
    await incoming.send(SessionMessage(JSONRPCMessage(response)))


@pytest.mark.anyio
@pytest.mark.parametrize("ending", ["disconnect", "cancel", "before_send", "read"])
async def test_disconnect_finishes_only_the_recorded_kernel_call_already_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    drain = ExecutionDrain()
    calls: list[str] = []
    tool = "read_cell" if ending == "read" else "execute_cell"
    op = str(uuid.uuid4())
    args: dict[str, JsonValue] = {"operation_id": op}
    answer = _reply("original answer")

    def admitted(name: str) -> None:
        calls.append(name)
        if ending != "cancel":
            drain.disconnect()
        outer.cancel()

    async with _controller(tmp_path, monkeypatch) as (controller, info):
        backend = controller.backend
        monkeypatch.setattr(controller, "_notebook", backend.call)
        backend.tools = [Tool(name=tool, inputSchema={"type": "object"})]
        incoming, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
        writer, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
        async with incoming, outgoing, _BackendSession(reader, writer) as session:
            monkeypatch.setattr(session, "_tool_output_schemas", {tool: None})
            monkeypatch.setattr(backend, "_session", session)
            async with anyio.create_task_group() as peers:
                if ending != "before_send":
                    _ = peers.start_soon(_answer_request, outgoing, incoming, answer, admitted)
                with anyio.CancelScope() as outer, drain.observe():
                    if ending == "before_send":
                        drain.disconnect()
                        with pytest.raises(RuntimeError, match="before execution"):
                            _ = await controller.call(tool, args)
                    else:
                        assert await controller.call(tool, args) == answer
                        with pytest.raises(RuntimeError, match="before execution"):
                            _ = await backend.call(tool, {})
            receipt = await run_sync(ToolJournal(Path(info.state_dir)).read, op)
            assert calls == ([] if ending == "before_send" else [tool])
            if ending == "disconnect":
                assert receipt.state == "RETURNED"
                assert receipt.response == answer
                assert await controller.call(tool, args) == answer
                assert calls == [tool]
            else:
                assert receipt.state == "UNKNOWN"
                assert receipt.response is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tool",
    ["execute_cell", "insert_execute_code_cell", "execute_code", DOCUMENT_SNAPSHOT_TOOL],
)
async def test_disconnect_while_stdio_is_blocked_never_delivers_the_waiting_request(
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
) -> None:
    drain = ExecutionDrain()
    started, finished = anyio.Event(), anyio.Event()
    incoming, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    writer, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    errors: list[str] = []
    quiet: anyio.CancelScope | None = None

    async def attempt() -> None:
        with drain.observe():
            started.set()
            try:
                _ = await backend.call(tool, {})
            except RuntimeError as exc:
                errors.append(str(exc))
            finally:
                finished.set()

    async with incoming, outgoing, _BackendSession(reader, writer) as session:
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend.tools = [Tool(name=tool, inputSchema={"type": "object"})]
            monkeypatch.setattr(backend, "_session", session)
            _ = tasks.start_soon(attempt)
            await started.wait()
            await anyio.wait_all_tasks_blocked()
            assert not finished.is_set()
            drain.disconnect()
            with anyio.move_on_after(0.1) as quiet:
                await _answer_request(outgoing, incoming, _reply("late", error=True), errors.append)
            tasks.cancel_scope.cancel()
        assert quiet is not None
        assert quiet.cancel_called, "request reached stdio after host EOF"
        assert finished.is_set()
        assert len(errors) == 1
        assert "before execution" in errors[0]


@pytest.mark.anyio
async def test_stdio_releases_one_waiting_request_if_the_host_is_still_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drain = ExecutionDrain()
    started = anyio.Event()
    incoming, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    writer, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    delivered: list[str] = []
    answer = _reply("first and only result")

    async def attempt() -> None:
        with drain.observe():
            started.set()
            assert await backend.call("execute_cell", {}) == answer

    async with incoming, outgoing, _BackendSession(reader, writer) as session:
        monkeypatch.setattr(session, "_tool_output_schemas", {"execute_cell": None})
        with anyio.fail_after(3):
            async with anyio.create_task_group() as tasks:
                backend = BackendConnection(tasks)
                backend.tools = [Tool(name="execute_cell", inputSchema={"type": "object"})]
                monkeypatch.setattr(backend, "_session", session)
                _ = tasks.start_soon(attempt)
                await started.wait()
                await anyio.wait_all_tasks_blocked()
                await _answer_request(outgoing, incoming, answer, delivered.append)
        assert delivered == ["execute_cell"]
        assert not outgoing.statistics().tasks_waiting_send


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


def test_first_create_full_never_publishes_an_empty_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = sqlite3.connect
    calls: list[str] = []

    def limited(database: str, **options: object) -> sqlite3.Connection:
        connection = real(database, uri=True, isolation_level=None)
        assert options.get("uri") is True
        assert connection.execute("PRAGMA max_page_count=2").fetchone() == (2,)
        calls.append(database)
        return connection

    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        journal = ToolJournal(Path(info.state_dir))
        intent = _intent(str(uuid.uuid4()), "execute_cell", {}, info)
        with monkeypatch.context() as patch:
            patch.setattr("jupyter_live_mcp.execution_ledger.sqlite3.connect", limited)
            with pytest.raises(SessionRuntimeError, match="unavailable or damaged"):
                _ = journal.claim(intent)
        assert len(calls) == 1
        assert not journal.path.exists()
        assert not journal.path.with_suffix(".initialized").exists()
        assert not list(journal.path.parent.glob(".receipt-init-*"))
        assert journal.claim(intent) is None
        journal.finish(intent, _reply("exactly once"), TOKEN)
        prior = journal.claim(intent)
        assert prior is not None
        assert prior.state == "RETURNED"


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm", ".initialized"])
def test_refuse_new_journal_over_prior_storage_evidence(tmp_path: Path, suffix: str) -> None:
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        journal = ToolJournal(Path(info.state_dir))
        path = journal.path
        old = (
            path.with_suffix(suffix)
            if suffix.startswith(".")
            else path.with_name(path.name + suffix)
        )
        _ = old.write_bytes(b"prior")
        old.chmod(0o600)
        with pytest.raises(SessionRuntimeError, match=r"missing|prior|[Uu]nexpected"):
            _ = journal.claim(_intent(str(uuid.uuid4()), "read_cell", {}, info))
        assert old.read_bytes() == b"prior"
        assert not path.exists()


@pytest.mark.parametrize("error", ["ENOSPC", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EINVAL", "EEXIST"])
def test_initial_publication_error_never_overwrites_or_rearms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: str,
) -> None:
    reason = {
        "ENOSPC": errno.ENOSPC,
        "ENOTSUP": errno.ENOTSUP,
        "EOPNOTSUPP": errno.EOPNOTSUPP,
        "ENOSYS": errno.ENOSYS,
        "EINVAL": errno.EINVAL,
        "EEXIST": errno.EEXIST,
    }[error]
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        journal = ToolJournal(Path(info.state_dir))
        intent = _intent(str(uuid.uuid4()), "read_cell", {}, info)

        def blocked(_source: Path, dest: Path) -> None:
            assert dest == journal.path
            if reason == errno.EEXIST:
                _ = dest.write_bytes(b"prior")
            raise OSError(reason, "simulated publication failure")

        with monkeypatch.context() as patch:
            patch.setattr("jupyter_live_mcp.execution_ledger._move_exclusive", blocked)
            if error in {"ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EINVAL"}:
                assert journal.claim(intent) is None
            else:
                with pytest.raises(SessionRuntimeError, match="unavailable"):
                    _ = journal.claim(intent)
        if reason == errno.EEXIST:
            assert journal.path.read_bytes() == b"prior"
            return
        if reason == errno.ENOSPC:
            assert not journal.path.with_suffix(".initialized").exists()
            assert not journal.path.exists()
            assert journal.claim(intent) is None
        assert journal.path.with_suffix(".initialized").exists()
        journal.finish(intent, _reply("one"), TOKEN)
        assert journal.claim(intent) is not None
        assert not list(journal.path.parent.glob(".receipt-init-*"))
        journal.path.unlink()
        with pytest.raises(SessionRuntimeError, match="missing"):
            _ = journal.claim(intent)


_STOP_AFTER_PUBLICATION = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from jupyter_live_mcp import execution_ledger as ledger
from jupyter_live_mcp.tool_journal import ToolJournal

store = ToolJournal(Path(sys.argv[2]))
publish = ledger._publish_exclusive

def interrupted(source, destination):
    publish(source, destination)
    assert destination == store.path and destination.stat().st_size
    os._exit(73)

ledger._publish_exclusive = interrupted
with store._connection(writable=True):
    raise AssertionError("missed interruption")
"""


def test_crash_after_publication_preserves_single_unclaimed_journal(tmp_path: Path) -> None:
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        state = Path(info.state_dir)
        journal = ToolJournal(state)
        child = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-IB",
                "-c",
                _STOP_AFTER_PUBLICATION,
                str(Path(execution_ledger.__file__).parents[1]),
                str(state),
            ],
            check=False,
            timeout=30,
        )
        assert child.returncode == 73
        before = journal.path.stat()
        assert before.st_nlink == 1
        assert not journal.path.with_suffix(".initialized").exists()
        intent = _intent(str(uuid.uuid4()), "read_cell", {}, info)
        assert journal.claim(intent) is None
        assert os.path.samestat(before, journal.path.stat())
        journal.finish(intent, _reply("published once"), TOKEN)
        assert ToolJournal(state).claim(intent) is not None


@pytest.mark.parametrize(
    "fallback",
    [
        pytest.param(None, id="native"),
        pytest.param(errno.ENOSYS, id="ENOSYS"),
        pytest.param(errno.ENOTSUP, id="ENOTSUP"),
    ],
)
def test_publication_never_replaces_an_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: int | None
) -> None:
    link = os.link
    linked: list[Path] = []

    def attempt(source: Path, destination: Path) -> None:
        linked.append(destination)
        link(source, destination)

    def unsupported(_source: Path, _destination: Path) -> None:
        assert fallback is not None
        raise OSError(fallback, "exclusive rename unavailable")

    monkeypatch.setattr(os, "link", attempt)
    if fallback is not None:
        monkeypatch.setattr("jupyter_live_mcp.execution_ledger._move_exclusive", unsupported)
    incoming, original = tmp_path / "candidate", tmp_path / "existing"
    _ = incoming.write_bytes(b"empty schema")
    _ = original.write_bytes(b"previous receipts")
    before = original.stat()
    with pytest.raises(FileExistsError):
        execution_ledger._publish_exclusive(incoming, original)  # pyright: ignore[reportPrivateUsage]
    assert os.path.samestat(before, original.stat())
    assert original.stat().st_nlink == before.st_nlink == 1
    assert original.read_bytes() == b"previous receipts"
    # The link fallback consumes the candidate before trying the final name.
    # The existing journal and the absence of a pending link are invariant.
    assert not list(tmp_path.glob(".existing.install-*"))
    if fallback is not None:
        assert linked
    if linked:
        assert len(linked) == 2
        assert linked[-1] == original
        assert not incoming.exists()
    else:
        assert incoming.read_bytes() == b"empty schema"


def test_failed_fallback_link_never_installs_a_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    incoming, path = tmp_path / "candidate", tmp_path / "new"
    original = os.link

    def unsupported(_source: Path, _destination: Path) -> None:
        raise OSError(errno.ENOSYS, "no exclusive rename")

    def limited(source: Path, target: Path) -> None:
        if target == path:
            raise OSError(errno.ENOSPC, "no space for final link")
        original(source, target)

    monkeypatch.setattr("jupyter_live_mcp.execution_ledger._move_exclusive", unsupported)
    with monkeypatch.context() as patch:
        _ = incoming.write_bytes(b"published once")
        patch.setattr(os, "link", limited)
        with pytest.raises(OSError, match="no space for final link"):
            execution_ledger._publish_exclusive(incoming, path)  # pyright: ignore[reportPrivateUsage]
    assert not path.exists()
    _ = incoming.write_bytes(b"published once")
    execution_ledger._publish_exclusive(incoming, path)  # pyright: ignore[reportPrivateUsage]
    assert path.read_bytes() == b"published once"
    _ = incoming.write_bytes(b"wrong")
    with pytest.raises(FileExistsError):
        execution_ledger._publish_exclusive(incoming, path)  # pyright: ignore[reportPrivateUsage]
    assert path.read_bytes() == b"published once"


_STOP_DURING_LINK = """
import errno, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from jupyter_live_mcp import execution_ledger as ledger
from jupyter_live_mcp.tool_journal import ToolJournal

store = ToolJournal(Path(sys.argv[2]))
link = os.link

def unsupported(*args):
    raise OSError(errno.ENOTSUP, "exclusive rename unsupported")

def interrupted(src, dst):
    if dst == store.path and sys.argv[3] == "before":
        os._exit(73)
    link(src, dst)
    if dst == store.path:
        assert dst.stat().st_size > 0 and dst.stat().st_nlink == 2
        os._exit(74)

ledger._move_exclusive = unsupported
os.link = interrupted
with store._connection(writable=True):
    raise AssertionError("missed publication")
"""


@pytest.mark.parametrize("point", ["before", "after"])
def test_fallback_death_only_leaves_an_unclaimed_schema(tmp_path: Path, point: str) -> None:
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        state = Path(info.state_dir)
        journal = ToolJournal(state)
        attempt = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-IB",
                "-c",
                _STOP_DURING_LINK,
                str(Path(execution_ledger.__file__).parents[1]),
                str(state),
                point,
            ],
            check=False,
            timeout=20,
        )
        assert attempt.returncode == (73 if point == "before" else 74)
        assert journal.path.exists() is (point == "after")
        assert not journal.path.with_suffix(".initialized").exists()
        previous = journal.path.stat() if point == "after" else None
        intent = _intent(str(uuid.uuid4()), "read_cell", {}, info)
        assert journal.claim(intent) is None
        if previous is not None:
            assert previous.st_nlink == 2
            assert os.path.samestat(previous, journal.path.stat())
        assert journal.path.stat().st_nlink == 1
        journal.finish(intent, _reply("published once"), TOKEN)
        assert journal.claim(intent) is not None


def test_existing_empty_sqlite_is_not_a_new_receipt_store(tmp_path: Path) -> None:
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        journal = ToolJournal(Path(info.state_dir))
        with closing(sqlite3.connect(journal.path)) as db:
            _ = db.execute("VACUUM")
        journal.path.chmod(0o600)
        before = journal.path.read_bytes()
        assert before
        with pytest.raises(SessionRuntimeError, match="unsupported schema"):
            _ = journal.claim(_intent(str(uuid.uuid4()), "read_cell", {}, info))
        assert journal.path.read_bytes() == before
        assert not journal.path.with_suffix(".initialized").exists()


@pytest.mark.parametrize("blocker", ["claimed", "marker", "sidecar", "foreign", "extra"])
def test_crash_recovery_does_not_unlink_an_unproven_store(tmp_path: Path, blocker: str) -> None:
    journal = ToolJournal(tmp_path)
    path = journal.path
    journal._create_store()  # pyright: ignore[reportPrivateUsage]
    if blocker == "claimed":
        with closing(sqlite3.connect(path)) as db:
            _ = db.execute("INSERT INTO op VALUES ('a','read_cell','digest','RUNNING',0,NULL,NULL)")
            db.commit()
    if blocker == "marker":
        path.with_suffix(".initialized").touch(mode=0o600)
    if blocker == "sidecar":
        path.with_name(path.name + "-journal").touch(mode=0o600)
    pending = execution_ledger._install_link(path, path.stat())  # pyright: ignore[reportPrivateUsage]
    if blocker in {"foreign", "extra"}:
        (tmp_path / "extra").hardlink_to(path)
    if blocker == "foreign":
        _ = pending.write_text("other", encoding="utf-8")
        pending.chmod(0o600)
    else:
        pending.hardlink_to(path)
    before = {f.name: f.read_bytes() for f in tmp_path.iterdir()}
    with pytest.raises(SessionRuntimeError, match="private regular"):
        _ = journal._verify_files(writable=True)  # pyright: ignore[reportPrivateUsage]
    assert before == {f.name: f.read_bytes() for f in tmp_path.iterdir()}


def test_existing_linked_journal_is_never_adopted_or_repaired(tmp_path: Path) -> None:
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        journal = ToolJournal(Path(info.state_dir))
        op = str(uuid.uuid4())
        intent = _intent(op, "read_cell", {}, info)
        assert journal.claim(intent) is None
        journal.finish(intent, _reply("retained"), TOKEN)
        prior = journal.path.read_bytes()
        alias = journal.path.with_suffix(".copy")
        alias.hardlink_to(journal.path)
        with pytest.raises(SessionRuntimeError, match="private regular"):
            _ = journal.claim(intent)
        with pytest.raises(SessionRuntimeError, match="private regular"):
            _ = journal.read(op)
        assert alias.samefile(journal.path)
        assert alias.read_bytes() == prior
        alias.unlink()
        assert journal.read(op).state == "RETURNED"


def test_marker_failure_preserves_unclaimed_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = os.open
    with peer() as fixture:
        info, _ = selected(tmp_path / "root", fixture)
        journal = ToolJournal(Path(info.state_dir))
        marker = journal.path.with_suffix(".initialized")
        intent = _intent(str(uuid.uuid4()), "read_cell", {}, info)

        def full(
            path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
        ) -> int:
            if path == marker:
                raise OSError(errno.ENOSPC, "no space for marker")
            return real(path, flags, mode, dir_fd=dir_fd)

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", full)
            with pytest.raises(SessionRuntimeError, match="unavailable"):
                _ = journal.claim(intent)
        assert not marker.exists()
        initial = journal.path.stat()
        assert not journal.summaries()
        assert journal.claim(intent) is None
        assert marker.is_file()
        assert os.path.samestat(initial, journal.path.stat())
        assert journal.claim(intent) is not None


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
