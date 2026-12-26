# Copyright (c) 2026 jlee-ax
"""Collaboration dispatch boundaries that do not require Jupyter in the host."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from mcp.types import CallToolResult, ImageContent, Tool

from jupyter_live_mcp.backend import reply_tool
from jupyter_live_mcp.collaboration import Collaboration, revision_schema
from jupyter_live_mcp.runtime_models import SessionRuntimeError

if TYPE_CHECKING:
    from pydantic import JsonValue

    from jupyter_live_mcp.backend import BackendConnection
    from jupyter_live_mcp.document_recovery import DocumentRecovery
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
            "source": "once()",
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
