# Copyright (c) 2026 jlee-ax
"""Collaboration dispatch boundaries that do not require Jupyter in the host."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import httpx2
import pytest
from mcp.types import CallToolResult, ImageContent, TextContent, Tool

from jupyter_live_mcp.backend import reply_tool
from jupyter_live_mcp.collaboration import Collaboration, revision_schema
from jupyter_live_mcp.document_profile import DOCUMENT_PROFILE
from jupyter_live_mcp.document_recovery import DocumentRecovery
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError

if TYPE_CHECKING:
    from pydantic import JsonValue

    from jupyter_live_mcp.backend import BackendConnection
    from jupyter_live_mcp.runtime import SessionManager


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _Fixture:
    def __init__(self) -> None:
        self.shared: bool = True
        self.available: bool = True
        self.document_observer_ready: bool = True
        self.publication: str = "same"
        self.calls: list[str] = []
        self.expected_source: str = "once()"
        self.tools: list[Tool] = [
            Tool(name=name, inputSchema={"type": "object", "properties": {}})
            for name in (
                "read_cell",
                "read_notebook",
                "overwrite_cell_source",
                "execute_cell",
                "_jupyter_live_execute_snapshot_v1",
            )
        ]
        runtime = SimpleNamespace(info=SimpleNamespace(kernel_id="verified"))
        self.guard: Collaboration = Collaboration(
            cast("DocumentRecovery", cast("object", self)),
            cast("SessionManager", cast("object", runtime)),
        )

    async def dispatch(self, name: str, **args: JsonValue) -> CallToolResult | None:
        return await self.guard.dispatch(
            cast("BackendConnection", cast("object", self)), name, args
        )

    async def edit_request(
        self, action: str, alias: JsonValue, args: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        assert alias is None
        self.calls.append(action)
        if action == "peers":
            return {"shared": self.shared}
        if action == "read_cell":
            return {"revision": "a" * 32, "cell_index": 0, "cells": []}
        if action == "execute_cell":
            assert args["expected_revision"] == "a" * 32
            return {
                "alias": "analysis",
                "source": "once()",
                "cell_id": "original",
                "cell_index": 0,
                "revision": "b" * 32,
            }
        assert action == "publish"
        assert args["expected_revision"] == "b" * 32
        if self.publication == "unreachable":
            raise TimeoutError
        if self.publication == "changed":
            return {"conflict": True}
        return {"cell_id": "original"}

    async def call(self, name: str, args: dict[str, JsonValue]) -> CallToolResult:
        assert name == "_jupyter_live_execute_snapshot_v1"
        assert args == {
            "source": self.expected_source,
            "alias": "analysis",
            "kernel_id": "verified",
            "seconds": 120,
        }
        assert reply_tool.get() == name
        self.calls.append("kernel")
        if self.publication == "no_reply":
            return CallToolResult(isError=True, content=[])
        return CallToolResult(
            content=[],
            structuredContent={
                "execution_count": 8,
                "outputs": [{"output_type": "display_data", "data": {"image/png": "AQID"}}],
                "status": "ok",
            },
        )


def test_advertise_only_the_matching_revision_inputs() -> None:
    cell, layout, edit, run, private = _Fixture().tools
    assert revision_schema(private) is private
    for read in (cell, layout):
        assert "for_edit" in revision_schema(read).inputSchema["properties"]
    for write in (edit, run):
        assert "expected_revision" in revision_schema(write).inputSchema["properties"]
    assert all(not tool.inputSchema["properties"] for tool in (cell, layout, edit, run))


@pytest.mark.anyio
async def test_shared_refusal_survives_peer_departure_and_selection_loss() -> None:
    client = _Fixture()
    for _ in range(3):
        with pytest.raises(SessionRuntimeError, match="EDIT_CONFLICT"):
            _ = await client.dispatch("overwrite_cell_source", cell_index=0, cell_source="stale")
        if client.shared:
            client.shared = False
        else:
            client.available = False
    assert client.calls == ["peers"]


@pytest.mark.anyio
async def test_ordinary_unshared_dispatch_and_unsupported_revisions() -> None:
    client = _Fixture()
    client.shared = False
    assert await client.dispatch("execute_cell", cell_index=0) is None
    assert client.calls == ["peers"]
    client.document_observer_ready = False
    with pytest.raises(SessionRuntimeError, match="does not support"):
        _ = await client.dispatch("execute_cell", cell_index=0, expected_revision="a" * 32)
    assert client.calls == ["peers"]


@pytest.mark.anyio
async def test_reject_ambiguous_deletions_before_forwarding_any_position() -> None:
    client = _Fixture()
    client.shared = False
    invalid: list[list[JsonValue]] = [[0, 0], [2, 0, 2.0], [-1], [True], [1.5], []]
    for positions in invalid:
        for extra in ({}, {"expected_revision": "a" * 32}):
            answer = await client.dispatch("delete_cell", cell_indices=positions, **extra)
            assert answer is not None
            assert answer.isError
            assert "No cells were deleted" in answer.model_dump_json()
    assert not client.calls

    valid: list[JsonValue] = [2.0, 0]
    args: dict[str, JsonValue] = {"cell_indices": valid}
    backend = cast("BackendConnection", cast("object", client))
    assert await client.guard.dispatch(backend, "delete_cell", args) is None
    assert args["cell_indices"] == [2, 0]
    assert all(type(index) is int for index in cast("list[JsonValue]", args["cell_indices"]))
    assert type(valid[0]) is float
    assert client.calls == ["peers"]


@pytest.mark.anyio
async def test_guarded_inputs_fail_before_snapshot_or_execution() -> None:
    client = _Fixture()
    with pytest.raises(SessionRuntimeError, match="unpaginated"):
        _ = await client.dispatch("read_notebook", for_edit=True, limit=1)
    with pytest.raises(SessionRuntimeError, match="EDIT_CONFLICT"):
        _ = await client.dispatch("read_cell", for_edit="true")
    with pytest.raises(SessionRuntimeError, match="non-streaming"):
        _ = await client.dispatch("execute_cell", stream=True, expected_revision="a" * 32)
    assert not client.calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("publication", "status"),
    [
        ("same", "OUTPUT_APPLIED"),
        ("changed", "OUTPUT_CONFLICT"),
        ("unreachable", "OUTPUT_UNVERIFIED"),
    ],
)
async def test_publication_never_replays_the_kernel_and_retains_images(
    publication: str, status: str
) -> None:
    client = _Fixture()
    client.publication = publication
    scope = reply_tool.set("execute_cell")
    try:
        answer = await client.dispatch("execute_cell", cell_index=0)
        assert reply_tool.get() == "execute_cell"
    finally:
        reply_tool.reset(scope)
    assert client.calls == ["peers", "read_cell", "execute_cell", "kernel", "publish"]
    assert answer is not None
    assert answer.structuredContent is not None
    assert answer.structuredContent["publication"] == status
    assert answer.structuredContent["executed"] is True
    assert answer.isError == (publication != "same")
    assert any(isinstance(x, ImageContent) and x.data == "AQID" for x in answer.content)


@pytest.mark.anyio
async def test_unknown_execution_never_publishes_or_falls_back() -> None:
    client = _Fixture()
    client.publication = "no_reply"
    scope = reply_tool.set("execute_cell")
    try:
        with pytest.raises(SessionRuntimeError, match="UNKNOWN"):
            _ = await client.dispatch("execute_cell", cell_index=0, expected_revision="a" * 32)
    finally:
        reply_tool.reset(scope)
    assert client.calls == ["execute_cell", "kernel"]


def _snapshot_fixture(mode: str) -> httpx2.Response:
    reply: dict[str, JsonValue] = {
        "source": "once()",
        "revision": "b" * 32,
        "cell_id": "original",
        "cell_index": 0,
    }
    if mode in {"oversize", "limit"}:
        reply["source"] = "é" * (256 * 1024) + ("!" if mode == "oversize" else "")
    elif mode == "surrogate":
        reply["source"] = "\ud800"
        return httpx2.Response(
            200, content=json.dumps(reply).encode(), headers={"content-type": "application/json"}
        )
    elif mode == "missing":
        del reply["cell_id"]
    elif mode == "index":
        reply["cell_index"] = 1
    elif mode == "revision":
        reply["revision"] = "incomplete"
    elif mode == "mixed":
        reply["conflict"] = True
    return httpx2.Response(200, json=reply)


def _document_response(mode: str, request: httpx2.Request) -> httpx2.Response:
    if mode in {"refused", "unavailable"}:
        status = 409 if mode == "refused" else 503
        return httpx2.Response(status, text="private detail")
    if mode == "type":
        return httpx2.Response(200, text="private detail")
    if mode == "encoding":
        return httpx2.Response(200, json={}, headers={"content-encoding": "other"})
    if mode in {"array", "conflict"}:
        return httpx2.Response(200, json=[] if mode == "array" else {"conflict": True})
    if mode == "malformed":
        return httpx2.Response(200, headers={"content-type": "application/json"}, content=b"{")
    if mode == "http":
        detail = "private detail"
        raise httpx2.ReadError(detail, request=request)
    if mode == "timeout":
        detail = "private detail"
        raise TimeoutError(detail)
    return _snapshot_fixture(mode)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("action", "mode"),
    [
        ("execute_cell", "timeout"),
        ("execute_cell", "malformed"),
        ("execute_cell", "http"),
        ("execute_cell", "refused"),
        ("execute_cell", "unavailable"),
        ("execute_cell", "type"),
        ("execute_cell", "encoding"),
        ("execute_cell", "array"),
        ("execute_cell", "missing"),
        ("execute_cell", "index"),
        ("execute_cell", "revision"),
        ("execute_cell", "mixed"),
        ("execute_cell", "oversize"),
        ("execute_cell", "surrogate"),
        ("execute_cell", "limit"),
        ("execute_cell", "conflict"),
        ("execute_cell", "complete"),
        ("overwrite_cell_source", "timeout"),
        ("insert_execute_code_cell", "timeout"),
    ],
)
async def test_only_snapshot_loss_confirms_this_call_sent_no_code(
    monkeypatch: pytest.MonkeyPatch, action: str, mode: str
) -> None:
    """Run the real document error mapping before the private kernel handoff."""
    info = SessionInfo(
        project=".",
        python="python",
        prefix=".",
        url="http://127.0.0.1:1",
        state_dir=".",
        token_file="",
        kernel_id="k",
        kernel_name="python",
        document_profile=DOCUMENT_PROFILE,
    )
    runtime = SimpleNamespace(info=info, document_owner="owner", token=action)
    sent: list[str] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        payload = cast("dict[str, JsonValue]", json.loads(request.content))
        assert isinstance(payload["op"], str)
        sent.append(payload["op"])
        return _document_response(mode, request)

    def transport(url: str, _token: str) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(base_url=url, transport=httpx2.MockTransport(respond))

    monkeypatch.setattr("jupyter_live_mcp.document_recovery._private_client", transport)
    fixture = _Fixture()
    fixture.tools.append(Tool(name="insert_execute_code_cell", inputSchema={"type": "object"}))
    docs = DocumentRecovery(
        cast("SessionManager", cast("object", runtime)),
        cast("BackendConnection", cast("object", fixture)),
    )

    async def snapshot(
        name: str, _alias: JsonValue, args: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        if name == "publish":
            return await _Fixture.edit_request(fixture, name, _alias, args)
        fixture.calls.append(name)
        reply = await docs._request(  # pyright: ignore[reportPrivateUsage]
            {"op": name, "args": args}, editing=True
        )
        assert isinstance(reply, dict)
        return {**cast("dict[str, JsonValue]", reply), "alias": "analysis"}

    monkeypatch.setattr(fixture, "edit_request", snapshot)
    if mode == "limit":
        fixture.expected_source = "é" * (256 * 1024)
    if action == "execute_cell":
        scope = reply_tool.set("execute_cell")
        try:
            result = await fixture.dispatch(action, cell_index=0, expected_revision="a" * 32)
        finally:
            reply_tool.reset(scope)
        assert result is not None
        if mode in {"complete", "limit"}:
            assert not result.isError
            assert sent == [action]
            assert fixture.calls == [action, "kernel", "publish"]
            return
        assert result.isError
        assert isinstance(result.content[0], TextContent)
        body = cast("dict[str, JsonValue]", json.loads(result.content[0].text))
        if mode == "conflict":
            assert body["status"] == "EDIT_CONFLICT"
            assert sent == fixture.calls == [action]
            return
        assert body["status"] == "EXECUTION_UNSENT"
        assert body["executed"] is False
        assert body["publication"] == "UNSENT"
        assert result.structuredContent == {**body, "result": result.content[0].text}
        assert "private detail" not in result.model_dump_json()
    else:
        with pytest.raises(SessionRuntimeError, match="Edit outcome is UNKNOWN"):
            _ = await fixture.dispatch(action, cell_index=0, expected_revision="a" * 32)
    assert sent == fixture.calls == [action]
