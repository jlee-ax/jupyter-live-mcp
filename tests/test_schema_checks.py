# Copyright (c) 2026 jlee-ax
"""Exercise repeated, changed, invalid and explicitly referenced schemas."""

import anyio
import pytest
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import CallToolResult
from pydantic import BaseModel, JsonValue
from referencing.exceptions import Unresolvable

from jupyter_live_mcp.backend import _BackendSession  # pyright: ignore[reportPrivateUsage]
from jupyter_live_mcp.schema_checks import SchemaChecks


def test_schema_cache_rechecks_values_and_detects_nested_changes() -> None:
    checks = SchemaChecks()
    field = {"type": "integer"}
    schema = {"type": "object", "properties": {"value": field}, "required": ["value"]}
    assert checks.input_error(schema, {"value": 1}) is None
    assert checks.input_error(schema, {"value": 2}) is None
    assert checks.input_error(schema, {"value": True}) == (
        "Input validation error: True is not of type 'integer'"
    )
    field["type"] = "boolean"
    assert checks.input_error(schema, {"value": 1}) == (
        "Input validation error: 1 is not of type 'boolean'"
    )
    assert checks.input_error(schema, {"value": False}) is None
    assert (
        checks.input_error(schema, {}) == "Input validation error: 'value' is a required property"
    )


def test_schema_cache_bounds_and_complex_fallback() -> None:
    checks = SchemaChecks()
    indirect = {"$defs": {"n": {"type": "number"}}, "$ref": "#/$defs/n"}
    assert not checks.accepts(indirect, 1)
    assert checks.input_error(indirect, 1) is None
    assert checks.input_error(indirect, "1") is not None
    assert not checks.accepts({"description": "x" * 20000}, {})
    assert not checks.accepts({"type": "nonsense"}, {})
    assert not checks._checked  # pyright: ignore[reportPrivateUsage]
    for i in range(100):
        assert checks.accepts({"const": i}, i)
    assert len(checks._checked) == 48  # pyright: ignore[reportPrivateUsage]
    assert not checks.accepts({"const": 0}, 1)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_prepared_output_rejects_missing_changed_invalid_and_unresolved_content() -> None:
    send, receive = anyio.create_memory_object_stream[SessionMessage | Exception]()
    writer, reader = anyio.create_memory_object_stream[SessionMessage]()
    async with send, receive, writer, reader:
        session = _BackendSession(receive, writer)
        schemas = session._tool_output_schemas  # pyright: ignore[reportPrivateUsage]
        check = session._validate_tool_result  # pyright: ignore[reportPrivateUsage]
        result = CallToolResult(content=[], structuredContent={"value": 1})
        schemas["read"] = {"properties": {"value": {"type": "integer"}}}
        await check("read", result)
        await check("read", result)
        with pytest.raises(RuntimeError, match="did not return structured content"):
            await check("read", CallToolResult(content=[]))
        schemas["read"] = {"properties": {"value": {"type": "string"}}}
        with pytest.raises(RuntimeError, match="Invalid structured content"):
            await check("read", result)
        schemas["read"] = {"type": "nonsense"}
        with pytest.raises(RuntimeError, match="Invalid schema"):
            await check("read", result)
        schemas["read"] = {"$ref": "#/$defs/missing"}
        # MCP 1.29 propagates a missing pointer. 1.30 wraps it as an invalid schema.
        # Require the installed SDK's exact exception class and text in either case.
        standard = ClientSession._validate_tool_result  # pyright: ignore[reportPrivateUsage]
        with pytest.raises((RuntimeError, Unresolvable)) as stock:
            await standard(session, "read", result)
        with pytest.raises(type(stock.value)) as prepared:
            await check("read", result)
        assert type(prepared.value) is type(stock.value)
        assert str(prepared.value) == str(stock.value)


def test_terminal_patterns_are_checked_once_and_keep_strict_matching() -> None:
    checks = SchemaChecks()
    identifier = {"type": "string", "pattern": "^[a-f0-9]{8}$"}
    assert checks.accepts(identifier, "01ab23cd")
    assert not checks.accepts(identifier, "01ab23cdX")
    assert checks.input_error(identifier, "01ab23cdX") is not None
    assert not checks.accepts({"anyOf": [identifier, {"$ref": "#"}]}, "01ab23cd")
    assert not checks.accepts({"const": "한" * 6000}, "한" * 6000)
    assert checks.accepts({"const": "\U0001f680"}, "\U0001f680")
    assert not checks.accepts({"const": "\ud83d\ude80"}, "\U0001f680")


def test_private_snapshot_preparation_checks_every_reply_and_only_exact_schema() -> None:

    class SnapshotResult(BaseModel):
        """Kernel reply kept separate from applying outputs to a shared document."""

        execution_count: int
        outputs: list[dict[str, JsonValue]]
        status: str

    schema = SnapshotResult.model_json_schema()
    valid = {"execution_count": 1, "outputs": [{"text": "ok"}], "status": "ok"}
    private = SchemaChecks(private=True)
    assert not SchemaChecks().accepts(schema, valid)
    assert private.accepts(schema, valid)
    assert not private.accepts(schema, {**valid, "execution_count": True})
    assert not private.accepts(schema, {**valid, "outputs": [False]})
    assert private.accepts(schema, valid)
    assert not private.accepts({**schema, "title": "Other"}, valid)
    schema["$defs"] = {"JsonValue": {"type": "integer"}}
    assert not private.accepts(schema, valid)
    assert not private.accepts({"$ref": "#/$defs/JsonValue"}, valid)
