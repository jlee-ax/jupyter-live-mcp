# Copyright (c) 2026 jlee-ax
"""Controller C1 evidence boundaries with real selected lease and synthetic peer."""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import anyio
import httpx2
import pytest
from anyio.abc import SocketAttribute, SocketStream
from mcp import ClientSession
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from mcp.types import (
    CONNECTION_CLOSED,
    CallToolRequestParams,
    CallToolResult,
    ErrorData,
    JSONRPCError,
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
    TextContent,
    Tool,
)

# diff-guard-ok: existing synthetic selected runtime and authenticated queue fixture.
from test_execution_receipts import (  # pyright: ignore[reportImplicitRelativeImport]
    GEN,
    TOKEN,
    fake_environment_matches,
    fake_generation,
    peer,
    record,
    selected,
)

from jupyter_live_mcp.backend import BackendConnection, BackendTransportLostError, reply_tool
from jupyter_live_mcp.controller import Controller
from jupyter_live_mcp.document_profile import DOCUMENT_GROUP_TOOL, DOCUMENT_PROFILE
from jupyter_live_mcp.document_provenance import owner_lock_format
from jupyter_live_mcp.document_recovery import (
    DocumentRecovery,
    ManagerChange,
    _bounded_document_json,  # pyright: ignore[reportPrivateUsage]
    _DocumentRefusedError,  # pyright: ignore[reportPrivateUsage]
    _fixed_loopback,  # pyright: ignore[reportPrivateUsage]
    _read_content,  # pyright: ignore[reportPrivateUsage]
    _Selection,  # pyright: ignore[reportPrivateUsage]
)
from jupyter_live_mcp.execution_ledger import MAX_OUTPUT_BYTES, ExecutionLedger
from jupyter_live_mcp.kernel_identity import KernelBusyError
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError
from jupyter_live_mcp.session_registry import write_session

if TYPE_CHECKING:
    from pydantic import JsonValue

    from jupyter_live_mcp.environment_models import EnvironmentInfo

pytestmark = pytest.mark.skipif(owner_lock_format() is None, reason="Known POSIX owner record lock")
PATH = "analysis.ipynb"
ALIAS = "analysis"
HANDLE = "A" * 32


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _supported(_python: str) -> bool:
    return True


@pytest.fixture(autouse=True)
def _synthetic_typed_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """These unit fixtures supply the typed child result explicitly."""

    def fixture_ready(backend: BackendConnection) -> bool:
        return backend.epoch > 0 and not backend.transport_lost

    monkeypatch.setattr(BackendConnection, "document_observer_ready", property(fixture_ready))


def _retire(backend: BackendConnection) -> None:
    backend._lost_epoch = backend.epoch  # pyright: ignore[reportPrivateUsage]
    backend._closing = True  # pyright: ignore[reportPrivateUsage]
    backend._closed.set()  # pyright: ignore[reportPrivateUsage]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault", ["none", "epoch", "owner", "registry", "replacement", "pre_epoch"]
)
# diff-guard-ok: exact selected lease/FD and synthetic metadata/transport boundary.
async def test_document_read_rejects_late_result_and_preflight_epoch_mismatch(  # noqa: PLR0915, C901
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        write_session(Path(info.state_dir), info)
        path = root / PATH
        _ = await anyio.Path(path).write_text("original fixture", encoding="utf-8")
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
            backend.tools = [Tool(name="read_cell", inputSchema={"type": "object"})]
            doc = DocumentRecovery(runtime, backend)
            calls: list[str] = []
            transferred_owner: list[str] = []

            async def toy_selection(name: str) -> _Selection:
                return _Selection(
                    name=name, exists=True, path=PATH, current=ALIAS, kernel_id=info.kernel_id
                )

            async def toy_adapter(body: dict[str, JsonValue]) -> object:
                op = body["op"]
                assert isinstance(op, str)
                calls.append(op)
                if op == "bind":
                    return {"handle": HANDLE, "file_id": str(uuid.uuid4()), "path": PATH}
                assert op == "read_cell"
                if fault == "epoch":
                    backend._epoch = 2  # pyright: ignore[reportPrivateUsage]
                    backend._lost_epoch = 2  # pyright: ignore[reportPrivateUsage]
                elif fault == "owner":
                    runtime.revoke_document_capability(rotate=True)
                    transferred_owner.append(runtime.document_owner)
                elif fault == "registry":
                    write_session(
                        Path(info.state_dir),
                        info.model_copy(update={"kernel_generation": "another"}),
                    )
                elif fault == "replacement":
                    _ = await anyio.Path(path).rename(root / "original-held")
                    _ = await anyio.Path(path).write_text("replacement", encoding="utf-8")
                return {"path": PATH, "content": [{"type": "text", "text": "actual fixture value"}]}

            monkeypatch.setattr(doc, "_selection", toy_selection)
            monkeypatch.setattr(doc, "_request", toy_adapter)
            try:
                prepared = await doc.prepare(ALIAS, PATH)
                assert prepared is not None
                fd = prepared.descriptor
                assert fd is not None
                await doc.selected(prepared, tool_error=False)
                assert doc.available
                _retire(backend)
                if fault == "pre_epoch":
                    backend._epoch = 2  # pyright: ignore[reportPrivateUsage]
                    backend._lost_epoch = 2  # pyright: ignore[reportPrivateUsage]
                if fault == "none":
                    result = await doc.read("read_cell", {"cell_index": 0})
                    assert result.structuredContent is None
                    assert result.content[0].type == "text"
                else:
                    with pytest.raises(SessionRuntimeError, match=r"changed|provenance"):
                        _ = await doc.read("read_cell", {"cell_index": 0})
                assert calls == (["bind"] if fault == "pre_epoch" else ["bind", "read_cell"])
                if fault == "owner":
                    assert transferred_owner == [runtime.document_owner]
                # No new backend, submitted work, repair or new selection.
                doc.clear()
                assert prepared.descriptor is None
            finally:
                doc.clear()
                await runtime.detach()


@pytest.mark.anyio
@pytest.mark.parametrize("definite", [False, True])
async def test_unknown_or_conflict_binding_response_fences_exact_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, definite: bool
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        write_session(Path(info.state_dir), info)
        _ = await anyio.Path(root / PATH).write_text("fixture", encoding="utf-8")
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
            doc = DocumentRecovery(runtime, backend)
            old_owner = runtime.document_owner

            async def toy_selection(name: str) -> _Selection:
                return _Selection(
                    name=name, exists=True, path=PATH, current=ALIAS, kernel_id=info.kernel_id
                )

            async def toy_adapter(body: dict[str, JsonValue]) -> object:
                assert body["op"] == "bind"
                if definite:
                    message = "Fixture response may follow hidden allocation"
                    raise _DocumentRefusedError(message)
                message = "Lost metadata response after possible allocation"
                raise TimeoutError(message)

            monkeypatch.setattr(doc, "_selection", toy_selection)
            monkeypatch.setattr(doc, "_request", toy_adapter)
            try:
                prepared = await doc.prepare(ALIAS, PATH)
                assert prepared is not None
                fd = prepared.descriptor
                assert fd is not None
                await doc.selected(prepared, tool_error=False)
                assert not doc.available
                assert runtime.document_owner != old_owner
                assert runtime.document_owner
                assert prepared.descriptor is None
                # The closed integer may already be reused by the newly
                # rotated owner file. It must not still retain the notebook.
                try:
                    remaining = os.fstat(fd)
                except OSError:
                    pass
                else:
                    actual = (root / PATH).stat()
                    assert (remaining.st_dev, remaining.st_ino) != (actual.st_dev, actual.st_ino)
                with pytest.raises(SessionRuntimeError, match="No verified"):
                    _ = await doc.read("read_cell", {"cell_index": 0})
            finally:
                doc.clear()
                await runtime.detach()


@pytest.mark.anyio
async def test_group_observer_requires_the_exact_complete_ordered_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An advertised group must never widen authority via a per-name retry."""
    names = [f"book-{i}" for i in range(32)]
    rows = [
        _Selection(
            name=name, exists=True, path=f"{name}.ipynb", current=names[-1], kernel_id=GEN
        ).model_dump()
        for name in names
    ]
    async with anyio.create_task_group() as tasks:
        backend = BackendConnection(tasks)
        doc = DocumentRecovery(SessionManager(tmp_path), backend)
        observe = doc._selection_group  # pyright: ignore[reportPrivateUsage]
        replies: list[CallToolResult] = []
        sent: list[str] = []

        async def reply(name: str, args: dict[str, JsonValue]) -> CallToolResult:
            assert name == DOCUMENT_GROUP_TOOL
            assert args == {"names": names}
            sent.append(name)
            return replies.pop()

        monkeypatch.setattr(backend, "call", reply)
        assert await observe(names) is None
        assert not sent
        backend.tools = [Tool(name=DOCUMENT_GROUP_TOOL, inputSchema={"type": "object"})]
        replies.append(CallToolResult(content=[], structuredContent={"entries": rows}))
        verified = await observe(names)
        assert verified
        assert list(verified) == names
        assert [item.model_dump() for item in verified.values()] == rows
        invalid = [
            CallToolResult(content=[], isError=True, structuredContent={"entries": rows}),
            CallToolResult(content=[]),
            CallToolResult(content=[], structuredContent={"entries": rows, "extra": True}),
            *[
                CallToolResult(content=[], structuredContent={"entries": bad})
                for bad in (
                    rows[:-1],
                    [*rows, rows[0]],
                    rows[::-1],
                    [rows[1], *rows[1:]],
                    [{**rows[0], "name": "unknown"}, *rows[1:]],
                    [{**rows[0], "current": None}, *rows[1:]],
                    [{**rows[0], "exists": 1}, *rows[1:]],
                    [{**rows[0], "extra": 1}, *rows[1:]],
                )
            ],
        ]
        for result in invalid:
            replies.append(result)
            with pytest.raises((SessionRuntimeError, ValueError)):
                _ = await observe(names)
        assert not replies
        assert len(sent) == len(invalid) + 1


@pytest.mark.anyio
@pytest.mark.parametrize("loss", [False, True])
@pytest.mark.parametrize("group", [False, True])
async def test_manager_mutation_withholds_stale_alias_even_when_original_generation_survives(  # noqa: PLR0915, C901
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, loss: bool, group: bool
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    clone = "clone.ipynb"
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        write_session(Path(info.state_dir), info)
        for path in (PATH, clone):
            _ = await anyio.Path(root / path).write_text("fixture", encoding="utf-8")
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
            backend.tools = [
                Tool(name=name, inputSchema={"type": "object"})
                for name in ("read_cell", "use_notebook", "execute_cell")
            ]
            batch_proofs: list[list[str]] = []
            if group:
                backend.tools.append(Tool(name=DOCUMENT_GROUP_TOOL, inputSchema={"type": "object"}))
            monkeypatch.setattr(
                BackendConnection, "ready", BackendConnection.document_observer_ready
            )
            controller = Controller(backend, runtime)
            controller._selection_confirmed = True  # pyright: ignore[reportPrivateUsage]
            doc = controller._documents  # pyright: ignore[reportPrivateUsage]
            kernels = {ALIAS: info.kernel_id, "clone": info.kernel_id}
            current = ALIAS
            handles = iter(["B" * 32, "A" * 32])
            calls: list[dict[str, JsonValue]] = []

            async def toy_selection(name: str) -> _Selection:
                return _Selection(
                    name=name,
                    exists=True,
                    path=PATH if name == ALIAS else clone,
                    current=current,
                    kernel_id=kernels[name],
                )

            async def toy_adapter(body: dict[str, JsonValue]) -> object:
                calls.append(body)
                if body["op"] == "bind":
                    return {
                        "handle": next(handles),
                        "file_id": str(uuid.uuid4()),
                        "path": body["path"],
                    }
                if body["op"] == "revoke":
                    return {"revoked": True}
                assert body["handle"] == "B" * 32
                return {"path": clone, "content": [{"type": "text", "text": "clone"}]}

            ordinary_calls: list[str] = []
            tickets: list[ManagerChange] = []
            suspend = doc.suspend_manager

            def capture(name: str, args: dict[str, JsonValue]) -> ManagerChange | None:
                change = suspend(name, args)
                if change is not None and name == "execute_cell":
                    tickets.append(change)
                return change

            monkeypatch.setattr(doc, "suspend_manager", capture)

            async def toy_backend(name: str, args: dict[str, JsonValue]) -> CallToolResult:
                nonlocal current
                if name == DOCUMENT_GROUP_TOOL:
                    assert group
                    names = args["names"]
                    assert isinstance(names, list)
                    assert names == ["clone", ALIAS]
                    batch_proofs.append([str(alias) for alias in names])
                    return CallToolResult(
                        content=[],
                        structuredContent={
                            "entries": [
                                (await toy_selection(str(alias))).model_dump() for alias in names
                            ]
                        },
                    )
                ordinary_calls.append(name)
                if name == "use_notebook":
                    current = str(args["notebook_name"])
                    assert args["kernel_id"] == info.kernel_id
                    return CallToolResult(
                        content=[TextContent(type="text", text="fixture selected")]
                    )
                assert name == "execute_cell"
                assert ALIAS not in doc._bound  # pyright: ignore[reportPrivateUsage]
                # Actual pinned manager may replace this alias while the
                # independently selected native generation still survives.
                kernels[ALIAS] = str(uuid.uuid4())
                current = ALIAS
                await runtime.ensure_generation()
                if loss:
                    _retire(backend)
                    message = "Fixture ordinary effect is unverified after transport loss."
                    raise RuntimeError(message)
                return CallToolResult(content=[TextContent(type="text", text="fixture executed")])

            monkeypatch.setattr(backend, "call", toy_backend)
            monkeypatch.setattr(doc, "_selection", toy_selection)
            monkeypatch.setattr(doc, "_request", toy_adapter)
            try:
                for alias, path in (("clone", clone), (ALIAS, PATH)):
                    answer = await controller.call(
                        "use_notebook", {"notebook_name": alias, "notebook_path": path}
                    )
                    assert not answer.isError
                assert doc.available
                assert len(doc._bound) == 2  # pyright: ignore[reportPrivateUsage]
                for operation in ("execute_cell", "insert_execute_code_cell"):
                    with pytest.raises(SessionRuntimeError, match="Select the requested"):
                        _ = await controller.call(
                            operation, {"notebook_name": "clone", "cell_index": 0}
                        )
                if loss:
                    with pytest.raises(RuntimeError, match="unverified"):
                        _ = await controller.call(
                            "execute_cell", {"notebook_name": ALIAS, "cell_index": 0}
                        )
                else:
                    answer = await controller.call(
                        "execute_cell", {"notebook_name": ALIAS, "cell_index": 0}
                    )
                    assert not answer.isError
                    _retire(backend)
                assert ALIAS not in doc._bound  # pyright: ignore[reportPrivateUsage]
                before = len(calls)
                with pytest.raises(SessionRuntimeError, match="No verified"):
                    _ = await controller.call(
                        "read_cell", {"notebook_name": ALIAS, "cell_index": 0}
                    )
                assert len(calls) == before
                result = await controller.call(
                    "read_cell", {"notebook_name": "clone", "cell_index": 0}
                )
                assert result.content[0].type == "text"
                assert len([x for x in calls if x["op"] == "bind"]) == 2
                assert ordinary_calls == ["use_notebook", "use_notebook", "execute_cell"]
                assert batch_proofs == ([["clone", ALIAS]] if group and not loss else [])
                assert len(tickets) == 1
                assert tickets[0].operation == "execute_cell"
                prior_count = len(calls)
                await doc.settle_manager(tickets[0], tool_error=False)
                assert len(calls) == prior_count
                assert ALIAS not in doc._bound  # pyright: ignore[reportPrivateUsage]
                # Clearing the exact epoch consumes pending authority and
                # releases withheld descriptors; stale completion cannot revive.
                pending = suspend("execute_code", {})
                assert pending is not None
                doc.clear(rotate=True)
                assert all(x.prepared.descriptor is None for x in pending.bindings.values())
                await doc.settle_manager(pending, tool_error=False)
                assert not doc.available
                assert len(calls) == prior_count
            finally:
                doc.clear()
                await runtime.detach()


@pytest.mark.anyio
async def test_failed_epoch_must_retire_and_busy_refusal_preserves_exact_candidate(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        write_session(Path(info.state_dir), info)
        _ = await anyio.Path(root / PATH).write_text("fixture", encoding="utf-8")
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
            backend.tools = [Tool(name="read_cell", inputSchema={"type": "object"})]
            doc = DocumentRecovery(runtime, backend)
            calls: list[str] = []
            busy = False
            original_generation = runtime.ensure_generation

            async def generation() -> None:
                if busy:
                    msg = "Kernel is busy"
                    raise KernelBusyError(msg)
                await original_generation()

            async def selection(name: str) -> _Selection:
                return _Selection(
                    name=name, exists=True, path=PATH, current=ALIAS, kernel_id=info.kernel_id
                )

            async def request(body: dict[str, JsonValue]) -> object:
                name = str(body["op"])
                calls.append(name)
                if name == "bind":
                    return {"handle": HANDLE, "file_id": str(uuid.uuid4()), "path": PATH}
                return {"path": PATH, "content": [{"type": "text", "text": "actual"}]}

            monkeypatch.setattr(doc, "_selection", selection)
            monkeypatch.setattr(doc, "_request", request)
            monkeypatch.setattr(runtime, "ensure_generation", generation)
            try:
                prepared = await doc.prepare(ALIAS, PATH)
                assert prepared is not None
                await doc.selected(prepared, tool_error=False)
                backend._lost_epoch = 1  # pyright: ignore[reportPrivateUsage]
                assert doc.available
                assert not doc.recovery_tools()
                with pytest.raises(SessionRuntimeError, match="not fully retired"):
                    _ = await doc.read("read_cell", {"cell_index": 0})
                assert doc.available
                assert calls == ["bind"]
                _retire(backend)
                assert len(doc.recovery_tools()) == 1
                busy = True
                with pytest.raises(KernelBusyError):
                    _ = await doc.read("read_cell", {"cell_index": 0})
                assert doc.available
                assert calls == ["bind"]
                busy = False
                answer = await doc.read("read_cell", {"cell_index": 0})
                assert answer.content[0].type == "text"
                assert calls == ["bind", "read_cell"]
            finally:
                doc.clear()
                await runtime.detach()


def test_strict_private_document_response_shape_and_fixed_loopback() -> None:
    assert _fixed_loopback("http://127.0.0.1:12345")
    for value in [
        "http://127.0.0.1:12345/elsewhere",
        "http://127.0.0.1:12345?x",
        "https://127.0.0.1:12345",
        "http://localhost:12345",
        "http://fake@127.0.0.1:12345",
        "http://127.0.0.1:12345#x",
    ]:
        assert not _fixed_loopback(value)
    for malformed in [b'{"x":1,"x":2}', b'{"x":{"y":1,"y":2}}', b'{"x":NaN}', b'{"x":"\xff"}']:
        with pytest.raises(ValueError, match=r"Duplicate|Nonfinite|decode"):
            _ = _bounded_document_json(malformed)
    assert (
        _read_content(
            {
                "path": PATH,
                "content": [{"type": "text", "text": "fixture", "meta": None, "annotations": None}],
            }
        ).path
        == PATH
    )
    for content in [
        {"type": "text", "text": "ok", "extra": 1},
        {"type": "text", "text": 1},
        {"type": "image", "data": "not base64", "mimeType": "image/png"},
    ]:
        with pytest.raises(ValueError, match=r"Unexpected|Invalid|Malformed"):
            _ = _read_content({"path": PATH, "content": [content]})


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["ok", "slow", "redirect", "duplicate", "oversize", "wrong_type"])
async def test_actual_private_http_absolute_elapsed_and_no_follow_or_retry(  # noqa: PLR0915
    monkeypatch: pytest.MonkeyPatch, mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real loopback HTTP fixture, no Jupyter, no actual account or credentials."""
    # Only the controlled trickle uses a deliberately compressed timeout.
    # Normal success uses the production bound, including cold client setup.
    monkeypatch.setattr(
        "jupyter_live_mcp.document_recovery._DOCUMENT_DEADLINE", 0.2 if mode == "slow" else 2.0
    )
    monkeypatch.setattr("jupyter_live_mcp.document_recovery._MAX_REPLY", 128)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    calls: list[bytes] = []
    async with await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0) as listener:
        host, port = listener.extra(SocketAttribute.local_address)  # noqa: S610
        assert host == "127.0.0.1"
        info = SessionInfo(
            project="/fixture",
            python="/fixture/python",
            prefix="/fixture",
            url=f"http://127.0.0.1:{port}",
            token_file="/fixture/token",  # noqa: S106 -- inert fixture path
            kernel_id="fixture",
            kernel_name="fixture",
            state_dir="/fixture/state",
            document_profile=DOCUMENT_PROFILE,
        )
        runtime = cast(
            "SessionManager",
            cast("object", SimpleNamespace(info=info, document_owner="fixture-owner", token=TOKEN)),
        )

        async def serve(stream: SocketStream) -> None:
            async with stream:
                received = b""
                try:
                    while b"\r\n\r\n" not in received:
                        received += await stream.receive()
                    headers, body = received.split(b"\r\n\r\n", 1)
                    calls.append(headers.split(b"\r\n", 1)[0])
                    length_line = next(
                        line
                        for line in headers.split(b"\r\n")
                        if line.lower().startswith(b"content-length:")
                    )
                    length = int(length_line.split(b":", 1)[1])
                    assert 0 < length < 1024
                    # Read the complete request before closing the socket, so
                    # a normal response cannot race unread POST bytes and RST.
                    while len(body) < length:
                        body += await stream.receive()
                    assert len(body) == length
                    if mode == "slow":
                        header = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        header += b"Transfer-Encoding: chunked\r\n\r\n"
                        await stream.send(header)
                        for _ in range(8):
                            await stream.send(b"1\r\nx\r\n")
                            await anyio.sleep(0.08)
                        await stream.send(b"0\r\n\r\n")
                        return
                    if mode == "redirect":
                        header = b"HTTP/1.1 302 Found\r\nLocation: /unexpected\r\n"
                        header += b"Content-Length: 0\r\n\r\n"
                        await stream.send(header)
                        return
                    payload = {
                        "ok": b'{"revoked":true}',
                        "duplicate": b'{"revoked":false,"revoked":true}',
                        "oversize": b"x" * 129,
                        "wrong_type": b'{"revoked":true}',
                    }[mode]
                    content_type = "text/html" if mode == "wrong_type" else "application/json"
                    headers = (
                        f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\n"
                        f"Content-Length: {len(payload)}\r\n\r\n"
                    ).encode()
                    await stream.send(headers + payload)
                except (anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.EndOfStream):
                    return

        async with anyio.create_task_group() as tasks:
            _ = tasks.start_soon(listener.serve, serve)
            doc = DocumentRecovery(runtime, BackendConnection(tasks))
            start = time.perf_counter()
            if mode == "ok":
                assert await doc._request({"op": "revoke", "handle": HANDLE}) == {"revoked": True}  # pyright: ignore[reportPrivateUsage]
            else:
                with pytest.raises(SessionRuntimeError, match=r"Document|Unexpected"):
                    _ = await doc._request({"op": "revoke", "handle": HANDLE})  # pyright: ignore[reportPrivateUsage]
            elapsed = time.perf_counter() - start
            assert elapsed < (1.5 if mode == "slow" else 3.0)
            if mode == "slow":
                assert elapsed >= 0.1
            assert calls == [b"POST /_jupyter-live/document-v1 HTTP/1.1"]
            with capsys.disabled():
                print(  # noqa: T201
                    f"C1B_LOCAL_HTTP mode={mode}",
                    f"elapsed_ms={elapsed * 1000:.2f}",
                    f"requests={len(calls)}",
                )
            tasks.cancel_scope.cancel()


@pytest.mark.anyio
async def test_ambiguous_selection_never_recovers_or_targets_wrong_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        write_session(Path(info.state_dir), info)
        for name in (PATH, "empty.ipynb"):
            _ = await anyio.Path(root / name).write_text("fixture", encoding="utf-8")
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
            doc = DocumentRecovery(runtime, backend)
            current = "default"

            async def selection(name: str) -> _Selection:
                assert name == "default"
                return _Selection(
                    name=name, exists=True, path=PATH, current=current, kernel_id=info.kernel_id
                )

            async def adapter(body: dict[str, JsonValue]) -> object:
                assert body["op"] == "bind"
                return {"path": PATH, "file_id": str(uuid.uuid4()), "handle": HANDLE}

            monkeypatch.setattr(doc, "_selection", selection)
            monkeypatch.setattr(doc, "_request", adapter)
            try:
                await doc.selected(await doc.prepare("default", PATH), tool_error=False)
                assert doc.available
                change = doc.suspend_manager("use_notebook", {"notebook_name": ""})
                for alias in ("", "null", "  null ", "[]", "  {}"):
                    assert await doc.prepare(alias, "empty.ipynb") is None
                current = ""
                await doc.settle_manager(change, tool_error=False)
                assert doc.available
                assert doc._current is None  # pyright: ignore[reportPrivateUsage]
                current = "default"
                # The worker chose the only surviving alias. A kernel-only
                # operation cannot silently select it for the next user edit.
                await doc.settle_manager(doc.suspend_manager("execute_code", {}), tool_error=False)
                assert not doc.current_available
                assert doc.available
                execution = doc.suspend_manager("execute_cell", {"cell_index": 0})
                assert execution is not None
                assert set(execution.bindings) == {"default"}
                _retire(backend)
                assert not doc.available
                with pytest.raises(SessionRuntimeError, match="No verified"):
                    _ = await doc.read("read_cell", {"cell_index": 0})
            finally:
                doc.clear()
                await runtime.detach()


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["generation", "restart", "repeated_start", "unretained"])
async def test_restored_selection_is_withdrawn_when_proof_is_lost(  # noqa: PLR0915, C901
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    monkeypatch.setattr(BackendConnection, "ready", BackendConnection.document_observer_ready)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        write_session(Path(info.state_dir), info)
        path = anyio.Path(root / PATH)
        _ = await path.write_text("original", encoding="utf-8")

        def inspect(_path: Path) -> EnvironmentInfo:
            return env

        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 2  # pyright: ignore[reportPrivateUsage]
            backend.tools = [Tool(name="insert_cell", inputSchema={"type": "object"})]
            controller = Controller(backend, runtime)
            controller._selection_confirmed = True  # pyright: ignore[reportPrivateUsage]
            controller._reconnections = 1  # pyright: ignore[reportPrivateUsage]
            doc = controller._documents  # pyright: ignore[reportPrivateUsage]
            file_id = str(uuid.uuid4())
            sent: list[str] = []

            async def selection(name: str) -> _Selection:
                return _Selection(
                    name=name, exists=True, path=PATH, current=ALIAS, kernel_id=info.kernel_id
                )

            async def adapter(body: dict[str, JsonValue]) -> object:
                assert body["op"] in {"bind", "inspect"}
                value = {"file_id": file_id, "path": PATH}
                if body["op"] == "bind":
                    value["handle"] = HANDLE
                return value

            async def fail() -> None:
                message = "Transient fixture failure."
                raise SessionRuntimeError(message)

            async def send(name: str, _args: dict[str, JsonValue]) -> CallToolResult:
                sent.append(name)
                await fail()
                return CallToolResult(content=[])

            monkeypatch.setattr(doc, "_selection", selection)
            monkeypatch.setattr(doc, "_request", adapter)
            monkeypatch.setattr(backend, "call", send)
            try:
                await doc.selected(await doc.prepare(ALIAS, PATH), tool_error=False)
                doc.adopt(backend)
                assert doc.restored_intact
                controller._restored_authority = True  # pyright: ignore[reportPrivateUsage]
                assert "insert_cell" in {tool.name for tool in controller.tools()}
                if failure == "unretained":
                    doc.clear(rotate=True)
                    controller._restored_authority = False  # pyright: ignore[reportPrivateUsage]
                changes: list[set[str]] = []

                async def send_change() -> None:
                    changes.append({tool.name for tool in controller.tools()})

                controller.tool_changes.bind(send_change, controller.tools)
                _ = tasks.start_soon(controller.tool_changes.run)
                with monkeypatch.context() as transient:
                    if failure != "restart":
                        transient.setattr(runtime, "ensure_generation", fail)
                    operation = "restart_notebook" if failure == "restart" else "read_cell"
                    args: dict[str, JsonValue] = {}
                    if failure == "repeated_start":
                        transient.setattr(
                            "jupyter_live_mcp.controller.inspect_environment", inspect
                        )
                        operation = "start_session"
                        args = {"project": info.project, "python_path": info.python}
                    with pytest.raises(SessionRuntimeError, match="Transient fixture"):
                        _ = await controller.call(operation, args)
                _ = await path.rename(root / "previous")
                _ = await path.write_text("replacement", encoding="utf-8")
                assert "insert_cell" not in {tool.name for tool in controller.tools()}
                with pytest.raises(SessionRuntimeError, match="Select a notebook explicitly"):
                    _ = await controller.call("insert_cell", {})
                assert sent == (["restart_notebook"] if failure == "restart" else [])
                assert changes == [{tool.name for tool in controller.tools()}]
            finally:
                doc.clear()
                await runtime.detach()
                tasks.cancel_scope.cancel()


def _creation_client(
    url: str, backend: BackendConnection, calls: list[str], fault: str
) -> httpx2.AsyncClient:
    def request(req: httpx2.Request) -> httpx2.Response:
        calls.append(req.method)
        if fault == "get" or req.method == "PUT":
            _retire(backend)
        if req.method == "PUT":
            if fault == "put":
                message = "lost PUT reply"
                raise httpx2.ReadError(message)
            return httpx2.Response(201)
        return httpx2.Response(404)

    return httpx2.AsyncClient(base_url=url, transport=httpx2.MockTransport(request))


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["absent", "generation", "get", "put", "after_put"])
# diff-guard-ok: the same selected lease spans creation, failure and recovery checks.
async def test_creation_activation_loss_preserves_exact_document_fence(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    monkeypatch.setattr(BackendConnection, "ready", BackendConnection.document_observer_ready)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        write_session(Path(info.state_dir), info)
        _ = await anyio.Path(root / PATH).write_text("original", encoding="utf-8")
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
            backend.tools = [Tool(name="read_cell", inputSchema={"type": "object"})]
            if fault != "absent":
                backend.tools.append(Tool(name="use_notebook", inputSchema={"type": "object"}))
            controller = Controller(backend, runtime)
            controller._selection_confirmed = True  # pyright: ignore[reportPrivateUsage]
            doc = controller._documents  # pyright: ignore[reportPrivateUsage]
            calls: list[str] = []

            async def selection(name: str) -> _Selection:
                return _Selection(
                    name=name, exists=True, path=PATH, current=ALIAS, kernel_id=info.kernel_id
                )

            async def adapter(body: dict[str, JsonValue]) -> object:
                if body["op"] == "bind":
                    return {"path": PATH, "file_id": str(uuid.uuid4()), "handle": HANDLE}
                calls.append(str(body["op"]))
                return {"path": PATH, "content": [{"type": "text", "text": "original"}]}

            async def verify() -> None:
                if fault == "generation":
                    _retire(backend)

            def client(_url: str, _token: str) -> httpx2.AsyncClient:
                return _creation_client(info.url, backend, calls, fault)

            monkeypatch.setattr(doc, "_selection", selection)
            monkeypatch.setattr(doc, "_request", adapter)
            monkeypatch.setattr("jupyter_live_mcp.notebooks.create_client", client)
            try:
                await doc.selected(await doc.prepare(ALIAS, PATH), tool_error=False)
                assert doc.current_available
                with monkeypatch.context() as loss:
                    loss.setattr(runtime, "ensure_generation", verify)
                    pattern = "UNKNOWN" if fault in {"put", "after_put"} else "activation"
                    with pytest.raises(SessionRuntimeError, match=pattern):
                        _ = await controller.call(
                            "use_notebook",
                            {
                                "notebook_name": "new",
                                "notebook_path": "new.ipynb",
                                "mode": "create",
                            },
                        )
                _retire(backend)
                expected = {"get": ["GET"], "put": ["GET", "PUT"], "after_put": ["GET", "PUT"]}
                assert calls == expected.get(fault, [])
                args: dict[str, JsonValue] = {"cell_index": 0, "notebook_name": ALIAS}
                with pytest.raises(SessionRuntimeError):
                    _ = await controller.call("read_cell", {**args, "notebook_name": "new"})
                assert not (await controller.call("read_cell", args)).isError
                controller._selection_confirmed = False  # pyright: ignore[reportPrivateUsage]
                assert "read_cell" not in {tool.name for tool in controller.tools()}
                with pytest.raises(SessionRuntimeError):
                    _ = await controller.call("read_cell", args)
                assert calls.count("read_cell") == 1
                state = await controller.call("session_info", {})
                assert (state.structuredContent or {}).get(
                    "document_read_continuity"
                ) == "unavailable"
            finally:
                doc.clear()
                await runtime.detach()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault", ["busy_exhaustion", "receipt_transient", "receipt_persistent", "retry_cancelled"]
)
# diff-guard-ok: retain the real ledger and verify observer state on the same controller.
async def test_auto_reconnect_status_and_receipt_continuity(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    monkeypatch.setattr(BackendConnection, "ready", BackendConnection.document_observer_ready)
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
            controller = Controller(backend, runtime)
            controller._selection_confirmed = True  # pyright: ignore[reportPrivateUsage]
            controller._automatic = True  # pyright: ignore[reportPrivateUsage]
            attempts: list[str] = []
            probes: list[str] = []
            attempted, restored = anyio.Event(), anyio.Event()

            async def stage(current: SessionInfo) -> None:
                probes.append(current.kernel_id)
                if fault == "busy_exhaustion":
                    message = "selected kernel busy"
                    raise KernelBusyError(message)
                controller.backend = backend.successor()
                controller.backend._epoch = 2  # pyright: ignore[reportPrivateUsage]
                restored.set()

            async def probe(current: SessionInfo, _token: str) -> str:
                attempts.append(current.kernel_id)
                attempted.set()
                if len(attempts) == 1 or fault == "receipt_persistent":
                    message = "Transient failure before receipt GET."
                    raise SessionRuntimeError(message)
                return GEN

            async def skip_delay(_seconds: float) -> None:
                return

            monkeypatch.setattr("jupyter_live_mcp.tracked_execution.receipt_generation", probe)
            monkeypatch.setattr(controller, "_stage_transport", stage)
            try:
                if fault == "busy_exhaustion":
                    _retire(backend)
                    monkeypatch.setattr(anyio, "sleep", skip_delay)
                    await controller._recover_transport(1, info)  # pyright: ignore[reportPrivateUsage]
                    detail = (await controller.call("session_info", {})).structuredContent or {}
                    assert probes == [info.kernel_id] * 5
                    assert detail["notebook_rebind"] == "idle_wait_exhausted"
                    return
                op = str(uuid.uuid4())
                submitted = record(
                    await controller.call(
                        "submit_tracked_code", {"operation_id": op, "code": "check"}
                    )
                )
                assert submitted.uid
                _retire(backend)
                _ = tasks.start_soon(controller.supervise_backend)
                with anyio.fail_after(6):
                    await attempted.wait()
                    if fault == "retry_cancelled":
                        _ = await controller.call("detach_session", {})
                        await anyio.sleep(0.65)
                        assert len(attempts) == 1
                        assert not probes
                    else:
                        await restored.wait()
                saved = await anyio.to_thread.run_sync(
                    ExecutionLedger(Path(info.state_dir)).read, op
                )
                detail = (await controller.call("session_info", {})).structuredContent or {}
                assert saved.uid == submitted.uid
                assert fixture.posts == 1
                if fault == "receipt_transient":
                    assert saved.state == "OBSERVED"
                    assert fixture.gets == 1
                else:
                    assert saved.state == "SUBMITTED"
                    assert fixture.gets == 0
                    if fault == "receipt_persistent":
                        assert len(attempts) == 3
                        assert detail["receipt_recovery"] == "observation_unverified"
            finally:
                await runtime.detach()
                tasks.cancel_scope.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault",
    [
        "during_verification",
        "lost",
        "reply",
        "tool_error",
        "other_error",
        "cancel",
        "selection",
        "generation",
        "closing",
        "mutation",
    ],
)
@pytest.mark.parametrize("large", [False, True])
# diff-guard-ok: one owned session and real transport bookkeeping across the loss boundary.
async def test_inflight_read_requires_missing_reply_and_exact_selection(  # noqa: C901, PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, *, large: bool
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        write_session(Path(info.state_dir), info)
        # File size cannot change which live reply or error takes precedence over EOF.
        data = b" " * (1024 * 1024) if large else b"same file"
        _ = await anyio.Path(root / PATH).write_bytes(data)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
            name = "insert_cell" if fault == "mutation" else "read_cell"
            backend.tools = [Tool(name=name, inputSchema={"type": "object"})]
            controller = Controller(backend, runtime)
            controller._selection_confirmed = True  # pyright: ignore[reportPrivateUsage]
            doc = controller._documents  # pyright: ignore[reportPrivateUsage]
            requests: list[str] = []
            reads: list[dict[str, JsonValue]] = []
            reply = CallToolResult(
                content=[TextContent(type="text", text="reply")], isError=fault == "tool_error"
            )

            async def selection(alias: str) -> _Selection:
                return _Selection(
                    name=alias, exists=True, path=PATH, current=ALIAS, kernel_id=info.kernel_id
                )

            async def adapter(body: dict[str, JsonValue]) -> object:
                if body["op"] == "bind":
                    return {"path": PATH, "file_id": str(uuid.uuid4()), "handle": HANDLE}
                if body["op"] == "read_cell":
                    reads.append(body)
                    assert backend.retired_failed_epoch(1)
                return {"path": PATH, "content": [{"type": "text", "text": "recovered"}]}

            async def mismatch() -> None:
                message = "generation changed"
                raise SessionRuntimeError(message)

            async def invoke(tool: str, args: dict[str, JsonValue]) -> CallToolResult:
                requests.append(tool)
                assert args == {"cell_index": 2, "include_outputs": False}
                if fault == "other_error":
                    message = "ordinary SDK error"
                    raise RuntimeError(message)
                if fault == "selection":
                    _ = doc.suspend_manager("use_notebook", {"notebook_name": "new"})
                if fault == "generation":
                    monkeypatch.setattr(runtime, "ensure_generation", mismatch)
                if fault == "closing":
                    controller._closing = True  # pyright: ignore[reportPrivateUsage]
                backend._session = None  # pyright: ignore[reportPrivateUsage]
                _retire(backend)
                if fault in {"reply", "tool_error"}:
                    return reply
                if fault == "cancel":
                    raise anyio.get_cancelled_exc_class()
                raise anyio.BrokenResourceError

            monkeypatch.setattr(doc, "_selection", selection)
            monkeypatch.setattr(doc, "_request", adapter)
            monkeypatch.setattr(backend, "_session", SimpleNamespace(call_tool=invoke))
            try:
                await doc.selected(await doc.prepare(ALIAS, PATH), tool_error=False)
                assert doc.current_available
                args: dict[str, JsonValue] = {"cell_index": 2, "include_outputs": False}
                if fault == "during_verification":

                    async def retire_during_check(_name: str) -> None:
                        backend._session = None  # pyright: ignore[reportPrivateUsage]
                        _retire(backend)

                    monkeypatch.setattr(
                        controller, "_ensure_notebook_generation", retire_during_check
                    )
                if fault in {"reply", "tool_error"}:
                    assert await controller.call(name, args) is reply
                elif fault in {"lost", "during_verification"}:
                    result = await controller.call(name, args)
                    assert result.content == [TextContent(type="text", text="recovered")]
                    assert reads == [
                        {
                            "op": "read_cell",
                            "cell_index": 2,
                            "include_outputs": False,
                            "handle": HANDLE,
                        }
                    ]
                elif fault == "cancel":
                    with pytest.raises(anyio.get_cancelled_exc_class()):
                        _ = await controller.call(name, args)
                else:
                    with pytest.raises(RuntimeError):
                        _ = await controller.call(name, args)
                if fault not in {"lost", "during_verification"}:
                    assert not reads
                assert requests == ([] if fault == "during_verification" else [name])
            finally:
                doc.clear()
                await runtime.detach()


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["read_cell", "read_notebook"])
async def test_wire_error_identical_to_sdk_eof_is_still_a_reply(tool: str) -> None:
    # Deliberately indistinguishable by code, message and data.
    error = ErrorData(code=CONNECTION_CLOSED, message="Connection closed")
    downstream, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    forward, observed = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    writer, upstream = anyio.create_memory_object_stream[SessionMessage](0)

    async def reply() -> None:
        async with downstream, upstream:
            request = (await upstream.receive()).message.root
            assert isinstance(request, JSONRPCRequest)
            rpc = JSONRPCError(jsonrpc="2.0", id=request.id, error=error)
            await downstream.send(SessionMessage(JSONRPCMessage(rpc)))

    async with anyio.create_task_group() as tasks:
        backend = BackendConnection(tasks)
        backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
        backend.tools = [Tool(name=tool, inputSchema={"type": "object"})]
        _ = tasks.start_soon(backend._relay_receives, reader, forward, 1)  # pyright: ignore[reportPrivateUsage]
        _ = tasks.start_soon(reply)
        async with ClientSession(observed, writer) as session:
            backend._session = session  # pyright: ignore[reportPrivateUsage]
            with anyio.fail_after(3):
                with pytest.raises(McpError) as caught:
                    _ = await backend.call(tool, {})
                assert caught.value.error is error
                assert await backend.wait_loss(0) == 1


def _final_copy(
    request: JSONRPCRequest, tool: str, copy: CallToolResult, fault: str
) -> JSONRPCNotification:
    meta = CallToolRequestParams.model_validate(request.params).meta
    assert meta is not None
    assert meta.progressToken == request.id
    nonce: object = (meta.model_extra or {}).get("jupyter-live/final-v1")
    assert isinstance(nonce, str)
    # Match the managed observer's actual wire encoding, including _meta aliases.
    payload = copy.model_dump_json(by_alias=True, exclude_none=True)
    body = {"invalid": "{}", "oversized": " " * MAX_OUTPUT_BYTES + payload}
    prefix = "other" if fault == "wrong" else nonce
    data = f"{prefix}:{tool}:{body.get(fault, payload)}"
    return JSONRPCNotification(
        jsonrpc="2.0",
        method="notifications/progress",
        params={"progressToken": request.id, "message": data, "progress": 1, "total": 1},
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fault", ["confirmed", "wrong", "duplicate", "invalid", "oversized", "peer", "primary"]
)
async def test_private_result_is_only_used_for_a_proven_interrupted_request(fault: str) -> None:
    downstream, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    forward, observed = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    writer, upstream = anyio.create_memory_object_stream[SessionMessage](0)
    tool = "insert_cell"
    copy = CallToolResult.model_validate(
        {
            "_meta": {"fixture": "reply"},
            "content": [{"type": "text", "text": "committed", "_meta": {"fixture": "item"}}],
        },
        strict=True,
    )
    primary = CallToolResult(content=[], isError=True)
    error = ErrorData(code=CONNECTION_CLOSED, message="Connection closed")

    async def reply() -> None:
        async with downstream, upstream:
            request = (await upstream.receive()).message.root
            assert isinstance(request, JSONRPCRequest)
            notification = _final_copy(request, tool, copy, fault)
            for _ in range(2 if fault == "duplicate" else 1):
                await downstream.send(SessionMessage(JSONRPCMessage(notification)))
            if fault == "peer":
                fail = JSONRPCError(jsonrpc="2.0", id=request.id, error=error)
                await downstream.send(SessionMessage(JSONRPCMessage(fail)))
            if fault == "primary":
                result = JSONRPCResponse(
                    jsonrpc="2.0",
                    id=request.id,
                    result=primary.model_dump(by_alias=True, exclude_none=True),
                )
                await downstream.send(SessionMessage(JSONRPCMessage(result)))

    async with anyio.create_task_group() as tasks:
        backend = BackendConnection(tasks)
        backend._epoch = 1  # pyright: ignore[reportPrivateUsage]
        backend.tools = [Tool(name=tool, inputSchema={"type": "object"})]
        _ = tasks.start_soon(backend._relay_receives, reader, forward, 1)  # pyright: ignore[reportPrivateUsage]
        _ = tasks.start_soon(reply)
        async with ClientSession(observed, writer) as session:
            backend._session = session  # pyright: ignore[reportPrivateUsage]
            session._tool_output_schemas[tool] = None  # pyright: ignore[reportPrivateUsage]
            scope = reply_tool.set(tool)
            try:
                with anyio.fail_after(3):
                    if fault == "peer":
                        with pytest.raises(McpError) as caught:
                            _ = await backend.call(tool, {})
                        assert caught.value.error is error
                    elif fault in {"confirmed", "primary"}:
                        expected = copy if fault == "confirmed" else primary
                        assert await backend.call(tool, {}) == expected
                    else:
                        with pytest.raises(BackendTransportLostError):
                            _ = await backend.call(tool, {})
                    assert await backend.wait_loss(0) == 1
                    assert backend.recovered_replies == int(fault == "confirmed")
            finally:
                reply_tool.reset(scope)
