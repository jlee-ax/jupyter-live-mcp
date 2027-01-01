# Copyright (c) 2026 jlee-ax
"""Check guarded edit, publication and follow-up dispatch without installing Jupyter."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

import anyio
import httpx2
import pytest
from mcp.shared.message import SessionMessage
from mcp.types import (
    CallToolResult,
    JSONRPCMessage,
    JSONRPCRequest,
    JSONRPCResponse,
    TextContent,
    Tool,
)
from test_automatic_lifecycle import (  # pyright: ignore[reportImplicitRelativeImport]
    HostNotificationRecorder,
    public_tool_names,
)
from test_tool_notifications import host  # pyright: ignore[reportImplicitRelativeImport]

from jupyter_live_mcp._cell_completion import same_json_value
from jupyter_live_mcp.backend import (
    BackendConnection,
    ExecutionDrain,
    _BackendSession,  # pyright: ignore[reportPrivateUsage]
    reply_tool,
)
from jupyter_live_mcp.controller import (
    Controller,
    _share_readback,  # pyright: ignore[reportPrivateUsage]
)
from jupyter_live_mcp.document_profile import (
    DOCUMENT_CHILD_TOOL,
    DOCUMENT_PROFILE,
    install_document_sources,
)
from jupyter_live_mcp.document_recovery import (
    PreparedDocument,
    _BindReply,  # pyright: ignore[reportPrivateUsage]
    _BoundDocument,  # pyright: ignore[reportPrivateUsage]
)
from jupyter_live_mcp.execution_ledger import MAX_OUTPUT_BYTES
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError
from jupyter_live_mcp.tool_models import AttachInput

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from pathlib import Path

    from pydantic import JsonValue

    from jupyter_live_mcp.runtime import SessionManager


_TOOL = "replace_execute_read_cell"
_FLAG = "JLM_EXPERIMENT_CELL_FUSION"
_SNAPSHOT = "_jupyter_live_execute_snapshot_v1"
_REPLACE = "replace_code_revision_v1"
_PUBLISH = "publish_read_v1"
_GUARD = "followup_guard_v1"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _Peer:
    """Supply only the selected session and the two private transport boundaries."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        state: Path | None = None,
        fixed_tools: bool = False,
        url: str = "http://127.0.0.1",
    ) -> None:
        self.trace: list[str] = []
        self.fault: str = ""
        self.size: int = 2
        self.ready: bool = True
        self.document_observer_ready: bool = True
        self.transport_lost: bool = False
        self.recovered_replies: int = 0
        self.document_owner: str = "owner"
        self.token: str = uuid.uuid4().hex
        self.epoch: int = 1
        self.info: SessionInfo = SessionInfo(
            project=".",
            prefix=".",
            python="python",
            state_dir=str(state) if state else ".",
            token_file="",
            url=url,
            kernel_id="k",
            kernel_name="python",
            document_profile=DOCUMENT_PROFILE,
            kernel_generation="g",
            environment_fingerprint="a" * 64,
        )
        self.tools: list[Tool] = [
            Tool(name=name, inputSchema={"type": "object"})
            for name in ("overwrite_cell_source", "execute_cell", "read_cell", _SNAPSHOT)
        ]
        self.ctrl: Controller = Controller(
            cast("BackendConnection", cast("object", self)),
            cast("SessionManager", cast("object", self)),
            fixed_tools=fixed_tools,
        )
        self.ctrl._selection_confirmed = True  # pyright: ignore[reportPrivateUsage]
        docs = self.ctrl._documents  # pyright: ignore[reportPrivateUsage]
        prepared = PreparedDocument(
            "nb", "n.ipynb", None, self.info, self.epoch, self.document_owner
        )
        self.room: _BindReply = _BindReply(handle="x" * 32, file_id="room", path=prepared.path)
        docs._bound["nb"] = _BoundDocument(prepared, self.room)  # pyright: ignore[reportPrivateUsage]
        docs._current = "nb"  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(docs, "_request", self.request)
        self.connect: Callable[[str], Awaitable[None]] = docs.confirm_combined

    def listed(self) -> bool:
        return any(t.name == _TOOL for t in self.ctrl.tools())

    def receipt_state(self, path: Path) -> Path:
        assert str(path) == self.info.state_dir
        return path

    async def tracked_context(self) -> SessionInfo:
        return self.info

    def revoke_document_capability(self, *, rotate: bool = False) -> None:
        assert rotate
        self.document_owner = "revoked"

    async def ensure_generation(self) -> None:
        if self.trace[-1:] == ["restart"]:
            message = "The kernel was replaced during path verification."
            raise SessionRuntimeError(message)
        self.trace.append("generation")
        if self.fault == "epoch" and self.trace[-2:-1] == [_GUARD]:
            self.epoch += 1

    def _send(self, stage: str, before_send: Callable[[], None] | None) -> None:
        if self.fault == f"refuse-{stage}":
            raise TimeoutError
        if before_send is not None:
            before_send()
        self.trace.append(stage)
        if self.fault == f"lose-{stage}":
            raise TimeoutError

    async def call(
        self,
        name: str,
        args: dict[str, JsonValue],
        *,
        before_send: Callable[[], None] | None = None,
    ) -> CallToolResult:
        if name == DOCUMENT_CHILD_TOOL:
            assert args == {"name": "nb"}
            return CallToolResult(
                content=[],
                structuredContent={
                    "name": "nb",
                    "current": "nb",
                    "exists": True,
                    "path": self.room.path,
                    "kernel_id": "k",
                },
            )
        assert name == _SNAPSHOT
        assert args["alias"] == "nb"
        assert args["kernel_id"] == "k"
        assert args["seconds"] == 30
        source = args["source"]
        assert isinstance(source, str)
        assert source in ("main()", "check()")
        self._send(source, before_send)
        return CallToolResult(
            content=[],
            structuredContent={
                "status": "error" if self.fault == "kernel" else "ok",
                "outputs": [{"value": 1, "text": "x" * self.size}],
                "execution_count": 1 if source == "main()" else 2,
            },
        )

    async def request(
        self,
        body: dict[str, JsonValue],
        *,
        editing: bool = False,
        before_send: Callable[[], None] | None = None,
    ) -> dict[str, JsonValue]:
        assert body["handle"] == self.room.handle
        if not editing:
            assert body["op"] == "combined_capabilities_v1"
            if self.fault == "old":
                raise OSError
            return {**self.room.model_dump(), "commands": [_REPLACE, _PUBLISH, _GUARD]}
        op, args = body["op"], body["args"]
        assert isinstance(op, str)
        assert isinstance(args, dict)
        self._send(op, before_send)
        assert args["cell_index"] == 0
        assert (
            args["expected_revision"]
            == {_REPLACE: "a", "execute_cell": "b", _PUBLISH: "c", _GUARD: "d"}[op] * 32
        )
        if op == self.fault:
            return {"conflict": True}
        target: dict[str, JsonValue] = {"cell_id": "original", "cell_index": 0}
        if op == _REPLACE:
            assert args["cell_source"] == "main()"
            return {**target, "revision": "b" * 32}
        if op == "execute_cell":
            if self.fault == "owner":
                self.document_owner = "other"
            return {**target, "source": "main()", "revision": "c" * 32}
        if op == _GUARD:
            return target
        assert op == _PUBLISH
        assert args["execution_count"] == 1
        assert args["outputs"] == [{"value": 1, "text": "x" * self.size}]
        return {
            **target,
            "revision": "d" * 32,
            "cells": [
                {
                    "id": "original",
                    "cell_type": "code",
                    "source": "main()",
                    "execution_count": 1,
                    "outputs": [
                        {"text": "x" * self.size, "value": True if self.fault == "boolean" else 1.0}
                    ],
                }
            ],
        }

    async def run(
        self, *, follow: bool = True, compact: bool | None = None
    ) -> dict[str, JsonValue]:
        args: dict[str, JsonValue] = {
            "cell_index": 0,
            "cell_source": "main()",
            "expected_revision": "a" * 32,
            "timeout": 30,
        }
        if follow:
            args["followup_code"] = "check()"
        if compact is not None:
            args["compact_outputs"] = compact
        reply = await self.ctrl.call(_TOOL, args)
        data: dict[str, JsonValue] = reply.structuredContent or {}
        assert isinstance(reply.content[0], TextContent)
        assert json.loads(reply.content[0].text) == data
        assert reply.isError == (data["status"] != "OK")
        assert reply_tool.get() is None
        return data


@pytest.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> _Peer:
    monkeypatch.setenv(_FLAG, "1")
    client = _Peer(monkeypatch)
    assert not client.listed()
    await client.connect("nb")
    assert client.listed()
    return client


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["", "execute_cell", _PUBLISH, "cancel"])
async def test_one_combined_client_never_replays_or_carries_cookies(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    peer = _Peer(monkeypatch, url="http://127.0.0.1:1")
    await peer.connect("nb")
    docs = peer.ctrl._documents  # pyright: ignore[reportPrivateUsage]
    monkeypatch.delattr(docs, "_request")
    clients: list[httpx2.AsyncClient] = []
    seen: list[str] = []

    async def observe(request: httpx2.Request) -> httpx2.Response:
        body = cast("dict[str, JsonValue]", json.loads(request.content))
        stage = body["op"]
        assert isinstance(stage, str)
        seen.append(stage)
        assert "Cookie" not in request.headers
        if seen.count(_REPLACE) == 1:
            if fault == "cancel" and stage == "execute_cell":
                scope.cancel()
                await anyio.sleep_forever()
            if fault == stage:
                raise httpx2.ReadError(stage, request=request)
        result = await peer.request(body, editing=True)
        return httpx2.Response(200, json=result, headers={"Set-Cookie": "example=1; Path=/"})

    def transport(url: str, token: str) -> httpx2.AsyncClient:
        assert token == peer.token
        client = httpx2.AsyncClient(base_url=url, transport=httpx2.MockTransport(observe))
        clients.append(client)
        return client

    monkeypatch.setattr("jupyter_live_mcp.document_recovery._private_client", transport)
    with anyio.CancelScope() as scope:
        first = await peer.run(follow=False)
        assert (
            first["status"]
            == {
                "": "OK",
                "execute_cell": "EXECUTION_UNSENT",
                _PUBLISH: "OUTPUT_UNVERIFIED",
            }[fault]
        )
    assert scope.cancel_called == (fault == "cancel")
    expected = [_REPLACE, "execute_cell"]
    if fault in {"", _PUBLISH}:
        expected.append(_PUBLISH)
    assert seen == expected
    assert peer.trace.count("main()") == int(_PUBLISH in expected)
    assert len(clients) == 1
    assert clients[0].is_closed
    assert (await peer.run())["status"] == "OK"
    assert seen == [*expected, _REPLACE, "execute_cell", _PUBLISH, _GUARD]
    assert len(clients) == 2
    assert clients[1].is_closed
    assert not any(c.cookies or c.event_hooks["request"] for c in clients)


@pytest.mark.anyio
@pytest.mark.parametrize("changed", ["token", "document_owner", "info"])
async def test_combined_document_connection_rejects_a_different_binding(
    monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    peer = _Peer(monkeypatch, url="http://127.0.0.1:1")
    docs = peer.ctrl._documents  # pyright: ignore[reportPrivateUsage]
    sent: list[str] = []

    def observe(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.method)
        return httpx2.Response(200, json={})

    def transport(url: str, _token: str) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(base_url=url, transport=httpx2.MockTransport(observe))

    monkeypatch.setattr("jupyter_live_mcp.document_recovery._private_client", transport)
    request = docs._document_reply  # pyright: ignore[reportPrivateUsage]
    async with docs.combined_requests():
        assert await request({"op": _REPLACE}, editing=True) == {}
        if changed == "info":
            peer.info = peer.info.model_copy(update={"kernel_id": "replacement"})
        else:
            monkeypatch.setattr(peer, changed, "different")
        with pytest.raises(SessionRuntimeError, match="selected session changed"):
            _ = await request({"op": _PUBLISH}, editing=True)
    assert sent == ["POST"]


@pytest.mark.anyio
async def test_default_refuses_combined_tool_even_if_adapter_supports_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    client = _Peer(monkeypatch)
    await client.connect("nb")
    assert not client.listed()
    with pytest.raises(SessionRuntimeError, match="No request was sent"):
        _ = await client.run()
    assert not client.trace


@pytest.mark.anyio
async def test_reselection_with_old_adapter_withdraws_combined_tool(peer: _Peer) -> None:
    peer.fault = "old"
    await peer.connect("nb")
    assert not peer.listed()
    assert "read_cell" in {t.name for t in peer.ctrl.tools()}
    with pytest.raises(SessionRuntimeError, match="No request was sent"):
        _ = await peer.run()
    assert not peer.trace


@pytest.mark.anyio
async def test_release_checks_only_its_target_before_removing_the_selection(
    peer: _Peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = peer.ctrl._documents  # pyright: ignore[reportPrivateUsage]
    extra = PreparedDocument("other", "b.ipynb", None, peer.info, peer.epoch, peer.document_owner)
    reply = _BindReply(handle="y" * 32, file_id="second", path=extra.path)
    docs._bound["other"] = _BoundDocument(extra, reply)  # pyright: ignore[reportPrivateUsage]
    requests: list[dict[str, JsonValue]] = []

    async def probe(body: dict[str, JsonValue]) -> object:
        requests.append(body)
        return {"status": "unverified"}

    monkeypatch.setattr(docs, "_save_check", True)
    monkeypatch.setattr(docs, "_request", probe)
    peer.tools.append(Tool(name="unuse_notebook", inputSchema={"type": "object"}))
    with pytest.raises(SessionRuntimeError, match="still open"):
        _ = await peer.ctrl.call("unuse_notebook", {"notebook_name": "other"})
    assert requests == [{"op": "save_status_v1", "handles": [reply.handle]}]
    assert docs.current_available
    assert set(docs._bound) == {"nb", "other"}  # pyright: ignore[reportPrivateUsage]


@pytest.mark.anyio
async def test_stop_keeps_live_selection_until_automatic_save_is_confirmed(
    peer: _Peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = peer.ctrl._documents  # pyright: ignore[reportPrivateUsage]
    calls: list[str] = []
    observations = iter(["pending", "unverified", "pending", "saved"])

    async def probe(body: dict[str, JsonValue]) -> object:
        assert body == {"op": "save_status_v1", "handles": [peer.room.handle]}
        status = next(observations)
        calls.append(status)
        return {"status": status}

    async def stop() -> None:
        calls.append("stop")

    def clear() -> None:
        calls.append("clear")

    monkeypatch.setattr(docs, "_save_check", True)
    monkeypatch.setattr(docs, "_request", probe)
    monkeypatch.setattr(docs, "clear", clear)
    monkeypatch.setattr(peer, "stop", stop, raising=False)
    with pytest.raises(SessionRuntimeError, match="still open"):
        _ = await peer.ctrl.call("stop_session", {})
    assert calls == ["pending", "unverified"]
    assert docs.current_available
    assert peer.ctrl._selection_confirmed  # pyright: ignore[reportPrivateUsage]
    response = await peer.ctrl.call("stop_session", {})
    assert not response.isError
    assert calls == ["pending", "unverified", "pending", "saved", "clear", "stop", "stop"]


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["missing_restart", "lost_binding"])
async def test_losing_edit_authority_does_not_forget_an_unverified_save(
    peer: _Peer, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    docs = peer.ctrl._documents  # pyright: ignore[reportPrivateUsage]
    stopped: list[str] = []
    checks: list[str] = []

    async def probe(body: dict[str, JsonValue]) -> dict[str, JsonValue]:
        checks.append(str(body["op"]))
        return {"status": "unverified"}

    async def stop() -> None:
        stopped.append("stop")

    def release(*, rotate: bool = False) -> None:
        peer.document_owner = "replacement" if rotate else ""

    async def restart(name: str, args: dict[str, JsonValue]) -> CallToolResult:
        assert name == "restart_notebook"
        assert args == {"notebook_name": "missing"}
        return CallToolResult(content=[TextContent(type="text", text="Notebook not connected.")])

    monkeypatch.setattr(docs, "_save_check", True)
    monkeypatch.setattr(docs, "_request", probe)
    monkeypatch.setattr(peer, "stop", stop, raising=False)
    with pytest.raises(SessionRuntimeError, match="still open"):
        _ = await peer.ctrl.call("stop_session", {})
    monkeypatch.setattr(peer, "revoke_document_capability", release)
    if failure == "missing_restart":
        monkeypatch.setattr(peer, "call", restart)
        _ = await peer.ctrl._restart(  # pyright: ignore[reportPrivateUsage]
            {"notebook_name": "missing"}
        )
    else:
        other = PreparedDocument("other", "o.ipynb", None, peer.info, peer.epoch, "owner")
        await docs._failed_selection(  # pyright: ignore[reportPrivateUsage]
            other, None, bind_attempted=True
        )
    assert not docs.current_available
    with pytest.raises(SessionRuntimeError, match="still open"):
        _ = await peer.ctrl.call("stop_session", {})
    assert not stopped
    assert checks == ["save_status_v1", "save_session_v1"]


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Managed document profile")
@pytest.mark.parametrize("reselected", [False, True])
async def test_reattaching_checks_earlier_writes_before_stopping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, reselected: bool
) -> None:
    install_document_sources(tmp_path)
    client = _Peer(monkeypatch, state=tmp_path, fixed_tools=True)
    docs = client.ctrl._documents  # pyright: ignore[reportPrivateUsage]
    if not reselected:
        docs._bound.clear()  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(docs, "_current", None)
    observed: list[dict[str, JsonValue]] = []

    async def probe(body: dict[str, JsonValue]) -> dict[str, JsonValue]:
        observed.append(body)
        return {"status": "unverified"}

    monkeypatch.setattr(docs, "_request", probe)
    client.ctrl._confirm(  # pyright: ignore[reportPrivateUsage]
        AttachInput(state_dir=str(tmp_path), project=".", python_path=client.info.python)
    )
    if reselected:
        monkeypatch.setattr(docs, "_save_check", True)
    with pytest.raises(SessionRuntimeError, match="still open"):
        await docs.confirm_saves()
    assert observed == [
        {"op": "save_session_v1", "handles": [client.room.handle] if reselected else []}
    ]


@pytest.mark.anyio
async def test_fixed_host_supports_combined_edits_only_after_verified_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    client = _Peer(monkeypatch, fixed_tools=True)
    assert (_TOOL in client.ctrl.fixed_catalog) == (os.name == "posix")
    with pytest.raises(SessionRuntimeError, match="No operation was sent"):
        _ = client.ctrl.resolve_fixed_tool(_TOOL)
    await client.connect("nb")
    if os.name == "posix":
        assert client.ctrl.resolve_fixed_tool(_TOOL).name == _TOOL
    monkeypatch.setenv(_FLAG, "0")
    disabled = _Peer(monkeypatch, fixed_tools=True)
    await disabled.connect("nb")
    assert _TOOL not in disabled.ctrl.fixed_catalog
    assert not disabled.listed()


@pytest.mark.anyio
async def test_fixed_catalog_rechecks_support_after_selection_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    client = _Peer(monkeypatch, fixed_tools=True)
    catalog = client.ctrl.fixed_catalog
    assert _SNAPSHOT not in catalog
    with pytest.raises(SessionRuntimeError, match="No operation was sent"):
        _ = client.ctrl.resolve_fixed_tool(_SNAPSHOT)
    with pytest.raises(SessionRuntimeError, match="No operation was sent"):
        _ = client.ctrl.resolve_fixed_tool(_TOOL)
    await client.connect("nb")
    if os.name == "posix":
        assert client.ctrl.resolve_fixed_tool(_TOOL).name == _TOOL
    client.fault = "old"
    await client.connect("nb")
    assert client.ctrl.fixed_catalog is catalog
    with pytest.raises(SessionRuntimeError, match="No operation was sent"):
        _ = client.ctrl.resolve_fixed_tool(_TOOL)
    client.document_observer_ready = False
    current = client.ctrl.resolve_fixed_tool("read_cell")
    assert "for_edit" not in current.inputSchema["properties"]
    monkeypatch.setattr(client.ctrl, "_journal_warning", "write_unverified")
    state = await client.ctrl.call("session_info", {})
    assert state.structuredContent is not None
    assert isinstance(state.content[0], TextContent)
    assert json.loads(state.content[0].text) == state.structuredContent
    assert state.structuredContent["notebook_journal"] == "write_unverified"
    assert state.structuredContent["kernel_id"] == client.info.kernel_id
    assert state.structuredContent["state_dir"] == client.info.state_dir
    assert state.structuredContent["cell_revisions"] is False
    assert state.structuredContent["active_notebook_tools"] == [
        "overwrite_cell_source",
        "execute_cell",
        "read_cell",
    ]
    client.ready = False
    with pytest.raises(SessionRuntimeError, match="No operation was sent"):
        _ = client.ctrl.resolve_fixed_tool("execute_cell")
    assert client.ctrl.resolve_fixed_tool("read_execution_receipt").name == "read_execution_receipt"
    assert not client.trace


@pytest.mark.anyio
async def test_followup_only_after_verified_readback_consumes_its_revision(peer: _Peer) -> None:
    data = await peer.run()
    assert data["status"] == "OK"
    assert data["publication"] == "OUTPUT_APPLIED"
    assert peer.trace == [
        "generation",
        _REPLACE,
        "execute_cell",
        "generation",
        "main()",
        "generation",
        _PUBLISH,
        _GUARD,
        "generation",
        "check()",
    ]
    assert isinstance(data["readback"], dict)
    assert "revision" not in data["readback"]
    assert isinstance(data["followup"], dict)
    assert data["followup"]["status"] == "OK"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fault", "status", "sent"),
    [
        (_REPLACE, "EDIT_CONFLICT", False),
        ("execute_cell", "EXECUTION_CONFLICT", False),
        ("owner", "EXECUTION_UNSENT", False),
        (_PUBLISH, "OUTPUT_CONFLICT", True),
        ("kernel", "KERNEL_ERROR", True),
        (_GUARD, "FOLLOWUP_UNSENT", True),
        ("epoch", "FOLLOWUP_UNSENT", True),
    ],
)
async def test_partial_failures_never_run_the_followup(
    peer: _Peer, fault: str, status: str, *, sent: bool
) -> None:
    peer.fault = fault
    data = await peer.run()
    assert data["status"] == status
    assert data["executed"] is sent
    assert peer.trace.count("main()") == int(sent)
    assert "check()" not in peer.trace


@pytest.mark.anyio
@pytest.mark.parametrize("size", [96_000, 320_000])
async def test_duplicate_output_is_compacted_without_losing_the_revision(
    peer: _Peer, size: int
) -> None:
    peer.size = size
    data = await peer.run(follow=False)
    assert data["status"] == "OK"
    assert _GUARD not in peer.trace
    assert data.get("exceeds_receipt_limit", False) == (size > MAX_OUTPUT_BYTES)
    execution, read = data["execution"], data["readback"]
    assert isinstance(execution, dict)
    assert execution["outputs"] == [{"value": 1, "text": "x" * size}]
    assert isinstance(read, dict)
    assert read["revision"] == "d" * 32
    assert read["cells"] == [
        {
            "id": "original",
            "source": "main()",
            "cell_type": "code",
            "execution_count": 1,
            "outputs_from_execution": True,
        }
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stage", "unsent", "unknown"),
    [
        (_REPLACE, "UNSENT", "EDIT_UNKNOWN"),
        ("main()", "EXECUTION_UNSENT", "EXECUTION_UNKNOWN"),
        ("check()", "FOLLOWUP_UNSENT", "FOLLOWUP_UNKNOWN"),
    ],
)
async def test_dispatch_boundary_distinguishes_refusal_from_lost_reply(
    peer: _Peer, stage: str, unsent: str, unknown: str
) -> None:
    peer.fault = f"refuse-{stage}"
    assert (await peer.run())["status"] == unsent
    assert stage not in peer.trace
    peer.trace.clear()
    peer.fault = f"lose-{stage}"
    assert (await peer.run())["status"] == unknown
    assert peer.trace[-1] == stage
    assert peer.trace.count(stage) == 1


async def _disconnect_during_call(
    client: _Peer, monkeypatch: pytest.MonkeyPatch, request: dict[str, JsonValue], ending: str
) -> CallToolResult:
    drain = ExecutionDrain()
    incoming, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    writer, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    original_call = client.call

    async def answer() -> None:
        async for message in outgoing:
            rpc = message.message.root
            assert isinstance(rpc, JSONRPCRequest)
            assert rpc.method == "tools/call"
            assert rpc.params
            assert rpc.params["name"] == _SNAPSHOT
            arguments = cast("dict[str, JsonValue]", rpc.params["arguments"])
            reply = await original_call(_SNAPSHOT, arguments)
            if arguments["source"] == ending:
                drain.disconnect()
                if ending == "check()":
                    # The writer accepted the follow-up but no reply arrived.
                    await incoming.aclose()
                    return
            response = JSONRPCResponse(
                jsonrpc="2.0", id=rpc.id, result=reply.model_dump(mode="json", exclude_none=True)
            )
            await incoming.send(SessionMessage(JSONRPCMessage(response)))

    async def forward(
        name: str,
        args: dict[str, JsonValue],
        *,
        before_send: Callable[[], None] | None = None,
    ) -> CallToolResult:
        send = backend.call if name == _SNAPSHOT else original_call
        return await send(name, args, before_send=before_send)

    result: CallToolResult | None = None
    async with incoming, outgoing, _BackendSession(reader, writer) as session:
        monkeypatch.setattr(session, "_tool_output_schemas", {_SNAPSHOT: None})
        with anyio.fail_after(5):
            async with anyio.create_task_group() as tasks:
                backend = BackendConnection(tasks)
                backend.tools = client.tools
                monkeypatch.setattr(backend, "_session", session)
                monkeypatch.setattr(client, "call", forward)
                _ = tasks.start_soon(answer)
                with drain.observe():
                    if ending == "before":
                        drain.disconnect()
                    result = await client.ctrl.call(_TOOL, request)
                tasks.cancel_scope.cancel()
    assert result is not None
    return result


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Notebook journal requires private POSIX state")
@pytest.mark.parametrize(
    ("ending", "status", "delivered"),
    [
        ("before", "EXECUTION_UNSENT", []),
        ("main()", "FOLLOWUP_UNSENT", ["main()"]),
        ("check()", "FOLLOWUP_UNKNOWN", ["main()", "check()"]),
    ],
)
async def test_disconnect_receipt_tracks_only_snapshots_handed_to_stdio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str, status: str, delivered: list[str]
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    client = _Peer(monkeypatch, state=tmp_path, fixed_tools=True)
    await client.connect("nb")
    operation = str(uuid.uuid4())
    request: dict[str, JsonValue] = {
        "cell_index": 0,
        "cell_source": "main()",
        "expected_revision": "a" * 32,
        "timeout": 30,
        "followup_code": "check()",
        "operation_id": operation,
    }
    reply = await _disconnect_during_call(client, monkeypatch, request, ending)
    trace = list(client.trace)
    assert [item for item in trace if item in ("main()", "check()")] == delivered
    data = reply.structuredContent or {}
    assert data["status"] == status
    assert data["edit"] == "APPLIED"
    assert data["executed"] is bool(delivered)
    assert data["publication"] == ("OUTPUT_APPLIED" if delivered else "UNSENT")
    if delivered:
        assert data["followup"] == {"status": status}
        assert data["execution"]["outputs"] == [{"value": 1, "text": "xx"}]
    assert (await client.ctrl.call(_TOOL, request)).structuredContent == data
    historical = await client.ctrl.call(
        "read_execution_receipt",
        {"kind": "notebook", "state_dir": client.info.state_dir, "operation_id": operation},
    )
    assert not historical.isError
    assert isinstance(historical.content[0], TextContent)
    record = cast("dict[str, JsonValue]", json.loads(historical.content[0].text))
    restored = record["response"]
    assert isinstance(restored, dict)
    assert restored["structuredContent"] == data
    assert client.trace == trace


@pytest.mark.anyio
async def test_large_numeric_and_boolean_outputs_must_not_share_a_reference(peer: _Peer) -> None:
    peer.size = 96_000
    peer.fault = "boolean"
    data = await peer.run()
    assert data["status"] == "READBACK_MISMATCH"
    assert data["exceeds_receipt_limit"] is True
    assert "check()" not in peer.trace
    read = data["readback"]
    assert isinstance(read, dict)
    cells = read["cells"]
    assert isinstance(cells, list)
    assert isinstance(cells[0], dict)
    assert "outputs_from_execution" not in cells[0]
    outputs = cells[0]["outputs"]
    assert isinstance(outputs, list)
    assert isinstance(outputs[0], dict)
    assert outputs[0]["value"] is True


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Notebook journal requires private POSIX state")
async def test_compact_followup_receipt_recovers_the_same_answer_without_repeating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_FLAG, "1")
    client = _Peer(monkeypatch, state=tmp_path)
    await client.connect("nb")
    assert client.listed()
    client.size = 30_000
    operation = str(uuid.uuid4())
    request: dict[str, JsonValue] = {
        "cell_index": 0,
        "cell_source": "main()",
        "expected_revision": "a" * 32,
        "timeout": 30,
        "followup_code": "check()",
        "compact_outputs": True,
        "operation_id": operation,
    }
    original = await client.ctrl.call(_TOOL, request)
    data: dict[str, JsonValue] = original.structuredContent or {}
    assert not original.isError
    assert data
    assert data["status"] == "OK"
    read, after = data["readback"], data["followup"]
    assert isinstance(after, dict)
    assert after["status"] == "OK"
    assert isinstance(read, dict)
    assert "revision" not in read
    cells = read["cells"]
    assert isinstance(cells, list)
    assert len(cells) == 1
    assert isinstance(cells[0], dict)
    assert cells[0]["outputs_from_execution"] is True
    assert "outputs" not in cells[0]
    execution = data["execution"]
    assert isinstance(execution, dict)
    assert execution["outputs"] == [{"value": 1, "text": "x" * client.size}]
    trace = list(client.trace)
    assert trace.count("main()") == trace.count("check()") == 1
    replay = await client.ctrl.call(_TOOL, request)
    assert replay.structuredContent == data
    assert replay.content == original.content
    historical = await client.ctrl.call(
        "read_execution_receipt",
        {"kind": "notebook", "state_dir": client.info.state_dir, "operation_id": operation},
    )
    assert not historical.isError
    assert isinstance(historical.content[0], TextContent)
    record = cast("dict[str, JsonValue]", json.loads(historical.content[0].text))
    assert record["operation_id"] == operation
    assert record["state"] == "RETURNED"
    assert record["tool"] == _TOOL
    assert record["output_omitted"] is False
    restored = record["response"]
    assert isinstance(restored, dict)
    assert restored["structuredContent"] == data
    assert client.trace == trace


@pytest.mark.anyio
@pytest.mark.parametrize("flag", [None, False, True])
async def test_early_reference_only_by_request(peer: _Peer, *, flag: bool | None) -> None:
    peer.size = 30_000
    data = await peer.run(follow=False, compact=flag)
    assert data["status"] == "OK"
    assert peer.trace.count("main()") == 1
    assert data["execution"] == {
        "status": "ok",
        "execution_count": 1,
        "outputs": [{"value": 1, "text": "x" * peer.size}],
    }
    read = data["readback"]
    assert isinstance(read, dict)
    cells = read["cells"]
    assert isinstance(cells, list)
    assert isinstance(cells[0], dict)
    assert read["revision"] == "d" * 32
    if flag:
        assert cells[0]["outputs_from_execution"] is True
        assert "outputs" not in cells[0]
    else:
        assert cells[0]["outputs"] == [{"value": 1.0, "text": "x" * peer.size}]
        assert "outputs_from_execution" not in cells[0]


@pytest.mark.anyio
async def test_compact_never_hides_mismatch_or_failure(peer: _Peer) -> None:
    peer.fault = "boolean"
    data = await peer.run(compact=True)
    assert data["status"] == "READBACK_MISMATCH"
    assert "outputs_from_execution" not in json.dumps(data)
    assert "check()" not in peer.trace


@pytest.mark.anyio
async def test_bad_compaction_choice_is_rejected_before_edit(peer: _Peer) -> None:
    with pytest.raises(SessionRuntimeError, match="Invalid combined request"):
        _ = await peer.ctrl.call(
            _TOOL,
            {
                "cell_index": 0,
                "cell_source": "main()",
                "expected_revision": "a" * 32,
                "compact_outputs": 1,
            },
        )
    assert not peer.trace


def test_signed_zero_in_readback_is_never_silently_replaced() -> None:
    data: dict[str, JsonValue] = {
        "publication": "OUTPUT_APPLIED",
        "cell_id": "one",
        "execution": {"execution_count": 2, "outputs": [{"data": [0]}]},
        "readback": {
            "cells": [{"id": "one", "execution_count": 2.0, "outputs": [{"data": [-0.0]}]}]
        },
    }
    assert _share_readback(data) is data


def test_crdt_numeric_readback_preserves_json_value_types() -> None:
    result = {"execution_count": 1, "data": {"application/json": [42, 1.5, True]}}
    assert same_json_value(
        result, {"data": {"application/json": [42.0, 1.5, True]}, "execution_count": 1.0}
    )
    assert not same_json_value(
        result, {"data": {"application/json": [42.0, 1.5, 1]}, "execution_count": 1.0}
    )
    assert not same_json_value(2**53 + 1, float(2**53 + 1))
    assert not same_json_value([float("inf")], [float("inf")])
    assert not same_json_value({"n": 0}, {"n": False})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stage", "expected", "forbidden"),
    [("execute_cell", "EXECUTION_UNSENT", "main()"), (_GUARD, "FOLLOWUP_UNSENT", "check()")],
)
async def test_generation_is_checked_after_restored_path_inspection(
    peer: _Peer, monkeypatch: pytest.MonkeyPatch, stage: str, expected: str, forbidden: str
) -> None:
    async def inspect() -> None:
        if peer.trace[-2:] == [stage, "generation"]:
            peer.trace.append("restart")

    peer.ctrl._reconnections = 1  # pyright: ignore[reportPrivateUsage]
    docs = peer.ctrl._documents  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(docs, "check_restored_paths", inspect)
    data = await peer.run()
    assert data["status"] == expected
    assert "restart" in peer.trace
    assert peer.document_owner == "revoked"
    assert not peer.listed()
    assert forbidden not in peer.trace


def _inventory_document(
    peer: _Peer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> PreparedDocument:
    docs = peer.ctrl._documents  # pyright: ignore[reportPrivateUsage]
    selected = docs._bound["nb"]  # pyright: ignore[reportPrivateUsage]
    prepared = selected.prepared
    if os.name != "posix":
        # The SDK test models a managed POSIX peer. Only the physical descriptor
        # check is unavailable here. Keep the real owner and generation checks.
        def same_binding(candidate: object, _selection: object, _change: object) -> bool:
            return candidate is selected

        monkeypatch.setattr(docs, "_binding_matches", same_binding)
    else:
        root = tmp_path.resolve()
        peer.info = peer.info.model_copy(update={"project": str(root)})
        prepared.info = peer.info
        prepared.descriptor = os.open(
            root / prepared.path, os.O_RDONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
    return prepared


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        pytest.param((False, True, 0), id="unchanged"),
        pytest.param((True, True, 2), id="withheld-and-restored"),
        pytest.param((True, False, 1), id="withheld-and-lost"),
        pytest.param((False, False, 1), id="lost-without-refresh"),
    ],
)
async def test_combined_inventory_restored_after_overlapping_execution(
    peer: _Peer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: tuple[bool, bool, int],
) -> None:
    refresh, retained, notices = case
    peer.tools.append(Tool(name="execute_code", inputSchema={"type": "object"}))
    entered, release = anyio.Event(), anyio.Event()
    original = peer.call

    async def invoke(
        name: str,
        args: dict[str, JsonValue],
        *,
        before_send: Callable[[], None] | None = None,
    ) -> CallToolResult:
        if name != "execute_code":
            return await original(name, args, before_send=before_send)
        entered.set()
        await release.wait()
        if not retained:
            peer.document_owner = "changed"
        return CallToolResult(content=[])

    @asynccontextmanager
    async def connected(
        _server: object, *, sessions: object, fixed_tools: bool
    ) -> AsyncGenerator[Controller]:
        assert sessions is None
        assert not fixed_tools
        async with anyio.create_task_group() as tasks:
            _ = tasks.start_soon(peer.ctrl.tool_changes.run)
            try:
                yield peer.ctrl
            finally:
                tasks.cancel_scope.cancel()

    monkeypatch.setattr(peer, "call", invoke)
    monkeypatch.setattr("jupyter_live_mcp.server.lifespan", connected)
    recorder = HostNotificationRecorder()
    prepared = _inventory_document(peer, tmp_path, monkeypatch)
    try:
        async with host(recorder) as client:
            assert _TOOL in await public_tool_names(client)

            async def execute() -> None:
                response = await client.call_tool("execute_code", {"code": "pass"})
                assert not response.isError

            async with anyio.create_task_group() as tasks:
                _ = tasks.start_soon(execute)
                with anyio.fail_after(5):
                    await entered.wait()
                if refresh:
                    assert _TOOL not in await public_tool_names(client)
                    await recorder.wait_count(1)
                release.set()
            # Synchronize on a non-discovery response. A manual list would mask a lost notice.
            _ = await client.send_ping()
            assert peer.listed() is retained
            assert recorder.count == notices
            assert (_TOOL in await public_tool_names(client)) is retained
    finally:
        prepared.close()
