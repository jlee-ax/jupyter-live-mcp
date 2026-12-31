# Copyright (c) 2026 jlee-ax
"""Notebook wire behavior before, during and after a real managed selection."""

from __future__ import annotations

import os
from datetime import timedelta
from typing import TYPE_CHECKING, Final, cast
from uuid import uuid4

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent, ServerNotification, Tool, ToolListChangedNotification
from test_continuity_integration import params_for, text  # pyright: ignore[reportImplicitRelativeImport]

from jupyter_live_mcp.backend import bind_document_tools
from jupyter_live_mcp.document_profile import (
    DOCUMENT_CHILD_TOOL,
    DOCUMENT_GROUP_TOOL,
    DOCUMENT_RESTORE_TOOL,
    DOCUMENT_SNAPSHOT_TOOL,
)
from jupyter_live_mcp.notebook_contract import (
    NOTEBOOK_TOOLS,
    READ_ONLY_NOTEBOOK_TOOLS,
    UNBOUND_TOOLS,
    notebook_tools,
)
from jupyter_live_mcp.runtime_models import SessionInfo
from jupyter_live_mcp.schema_checks import SchemaChecks
from jupyter_live_mcp.tool_journal import ToolRecord

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic import JsonValue


_RICH: Final = {"execute_code", "execute_cell", "insert_execute_code_cell", "read_cell"}
_OBSERVERS: Final = {
    DOCUMENT_CHILD_TOOL,
    DOCUMENT_GROUP_TOOL,
    DOCUMENT_RESTORE_TOOL,
    DOCUMENT_SNAPSHOT_TOOL,
}
_PNG: Final = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _counted(value: int, path: str) -> str:
    # An identical printed value cannot prove a duplicate was never dispatched.
    return (
        f"with open({path!r}, 'a', encoding='utf-8') as attempts:\n"
        f"    print({value}, file=attempts)\n"
        f"print({value})"
    )


def _calls(counter: str = "attempts.txt") -> dict[str, tuple[dict[str, JsonValue], str]]:
    # Each operation consumes its predecessor's real state. The restart is
    # intentionally last among the calls that require the original generation.
    return {
        "list_files": ({"path": ""}, "probe.ipynb"),
        "list_kernels": ({}, "ID\tName"),
        "list_notebooks": ({}, "probe.ipynb"),
        "use_notebook": (
            {"notebook_name": "probe", "notebook_path": "probe.ipynb", "mode": "connect"},
            "probe",
        ),
        "read_notebook": ({"notebook_name": "probe", "response_format": "detailed"}, "Cell 0"),
        "insert_cell": (
            {"cell_index": 0, "cell_type": "code", "cell_source": "print(20)"},
            "index 0",
        ),
        "overwrite_cell_source": (
            {"cell_index": 0, "cell_source": _counted(30, counter)},
            "print(30)",
        ),
        "edit_cell_source": (
            {
                "cell_index": 0,
                "old_string": "print(30",
                "new_string": "print(40",
                "replace_all": True,
            },
            "print(40)",
        ),
        "execute_cell": ({"cell_index": 0}, "40\n"),
        "read_cell": ({"cell_index": 0}, "print(40)\n40\n"),
        "insert_execute_code_cell": (
            {"cell_index": 1, "cell_source": _counted(42, counter)},
            "42\n",
        ),
        "clear_cell_output": ({"cell_index": 1}, "1 output"),
        "move_cell": ({"source_index": 1, "target_index": 0}, "1 to 0"),
        "delete_cell": ({"cell_indices": [0]}, "print(42)"),
        "execute_code": ({"code": _counted(43, counter)}, "43\n"),
        "restart_notebook": ({"notebook_name": "probe"}, "restarted"),
        "unuse_notebook": ({"notebook_name": "probe"}, "probe"),
    }


def _properties(tool: Tool) -> dict[str, dict[str, object]]:
    return cast("dict[str, dict[str, object]]", tool.inputSchema["properties"])


def test_public_tools_have_independent_inputs_and_result_kinds() -> None:
    tools = notebook_tools()
    calls = _calls()
    assert len(tools) == len(calls) == 17
    assert NOTEBOOK_TOOLS == calls.keys() == {tool.name for tool in tools}
    assert {
        "list_files",
        "list_kernels",
        "list_notebooks",
        "read_cell",
        "read_notebook",
    } == READ_ONLY_NOTEBOOK_TOOLS
    assert {
        "list_files",
        "list_kernels",
        "list_notebooks",
        "use_notebook",
        "execute_code",
    } == UNBOUND_TOOLS
    checks = SchemaChecks()
    for tool in tools:
        fields = _properties(tool)
        assert not fields.keys() & {"operation_id", "expected_revision", "for_edit"}
        assert tool.annotations
        assert (tool.annotations.readOnlyHint is True) == (tool.name in READ_ONLY_NOTEBOOK_TOOLS)
        assert (tool.annotations.destructiveHint is True) == (
            tool.name not in READ_ONLY_NOTEBOOK_TOOLS
        )
        assert checks.input_error(tool.inputSchema, calls[tool.name][0]) is None
        if tool.name in _RICH:
            assert tool.outputSchema is None
        else:
            assert checks.accepts(tool.outputSchema, {"result": "text"})
            assert not checks.accepts(tool.outputSchema, {})
            assert not checks.accepts(tool.outputSchema, {"result": False})


def test_argument_defaults_bounds_and_nullable_fields() -> None:
    checks = SchemaChecks()
    tools = {t.name: t for t in notebook_tools()}
    defaults = {
        name: {k: p["default"] for k, p in _properties(t).items() if "default" in p}
        for name, t in tools.items()
    }
    assert defaults == {
        "list_files": {"path": "", "max_depth": 1, "start_index": 0, "limit": 25, "pattern": ""},
        "list_kernels": {},
        "use_notebook": {"mode": "connect", "kernel_id": None},
        "list_notebooks": {},
        "restart_notebook": {},
        "unuse_notebook": {},
        "read_notebook": {"response_format": "brief", "start_index": 0, "limit": 20},
        "insert_cell": {"notebook_name": None},
        "overwrite_cell_source": {"notebook_name": None},
        "edit_cell_source": {"replace_all": False, "notebook_name": None},
        "execute_cell": {"timeout": 0, "stream": False, "progress_interval": 5},
        "insert_execute_code_cell": {"timeout": 0},
        "read_cell": {"include_outputs": True, "notebook_name": None},
        "delete_cell": {"include_source": True, "notebook_name": None},
        "clear_cell_output": {"notebook_name": None},
        "move_cell": {"notebook_name": None},
        "execute_code": {"timeout": 30, "kernel_id": None},
    }
    calls = _calls()
    for name, tool in tools.items():
        for key in _properties(tool).keys() - defaults[name].keys():
            missing = calls[name][0].copy()
            del missing[key]
            assert checks.input_error(tool.inputSchema, missing) == (
                f"Input validation error: '{key}' is a required property"
            )
    assert checks.accepts(tools["execute_code"].inputSchema, {"code": "1", "kernel_id": None})
    assert not checks.accepts(
        tools["use_notebook"].inputSchema, {**calls["use_notebook"][0], "kernel_id": None}
    )
    assert checks.accepts(tools["read_cell"].inputSchema, {"cell_index": 0, "notebook_name": None})
    assert not checks.accepts(tools["read_cell"].inputSchema, {"cell_index": -1})
    assert checks.accepts(
        tools["insert_cell"].inputSchema, {**calls["insert_cell"][0], "cell_index": -1}
    )
    assert not checks.accepts(
        tools["insert_cell"].inputSchema, {**calls["insert_cell"][0], "cell_index": -2}
    )
    assert not checks.accepts(tools["delete_cell"].inputSchema, {"cell_indices": []})
    assert not checks.accepts(tools["list_files"].inputSchema, {"max_depth": 4})


@pytest.mark.parametrize(
    ("name", "key", "options"),
    [
        ("use_notebook", "mode", ["connect", "create"]),
        ("read_notebook", "response_format", ["brief", "detailed"]),
        ("insert_cell", "cell_type", ["code", "markdown"]),
    ],
)
def test_enum_validation_precedes_type_when_both_fail(
    name: str, key: str, options: list[str]
) -> None:
    schema = next(t.inputSchema for t in notebook_tools() if t.name == name)
    args = _calls()[name][0]
    args[key] = None
    assert SchemaChecks().input_error(schema, args) == (
        f"Input validation error: None is not one of {options}"
    )


def test_document_transport_binds_only_known_operations_and_keeps_its_help() -> None:
    tools = notebook_tools()
    first = tools[0]
    first.description = "Runtime help"
    _properties(first)["limit"]["description"] = "Runtime page size"
    private = [Tool(name=name, inputSchema={"type": "object"}) for name in sorted(_OBSERVERS)]
    route = Tool(name="connect_to_jupyter", inputSchema={"type": "object"})
    bound = bind_document_tools([route, *tools, *private])
    assert bound == [*tools, *private]
    assert not _OBSERVERS & NOTEBOOK_TOOLS
    _properties(first)["limit"]["default"] = 1
    assert _properties(bound[0])["limit"]["default"] == 25
    assert notebook_tools()[0].description != "Runtime help"


def test_help_order_does_not_change_validation_or_block_a_connection() -> None:
    tools = notebook_tools()
    limit = _properties(tools[0])["limit"]
    limit["description"] = limit.pop("description")
    bound = bind_document_tools(tools)
    assert bound == tools
    assert list(_properties(bound[0])["limit"]) == [
        "default",
        "description",
        "minimum",
        "title",
        "type",
    ]


def test_ambiguous_or_incompatible_document_contract_fails_before_dispatch() -> None:
    tools = notebook_tools()
    with pytest.raises(RuntimeError, match="duplicate"):
        _ = bind_document_tools([*tools, tools[-1]])
    with pytest.raises(RuntimeError, match="missing"):
        _ = bind_document_tools(tools[1:])
    first = tools[0]
    _properties(first)["start_index"]["default"] = False
    with pytest.raises(RuntimeError, match="incompatible list_files"):
        _ = bind_document_tools(tools)
    tools = notebook_tools()
    select = next(t for t in tools if t.name == "use_notebook")
    fields = _properties(select)
    fields["mode"] = dict(reversed(fields["mode"].items()))
    with pytest.raises(RuntimeError, match="incompatible use_notebook"):
        _ = bind_document_tools(tools)
    tools = notebook_tools()
    tools[0].outputSchema = None
    with pytest.raises(RuntimeError, match="incompatible list_files"):
        _ = bind_document_tools(tools)
    tools = notebook_tools()
    _properties(tools[0])["operation_id"] = {"type": "string"}
    with pytest.raises(RuntimeError, match="incompatible list_files"):
        _ = bind_document_tools(tools)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _invalid_inputs(client: ClientSession, selected: dict[str, Tool]) -> None:
    for name, (args, _) in _calls().items():
        tool = selected[name]
        assert "operation_id" in _properties(tool)
        bad = args.copy()
        required = cast("list[str]", tool.inputSchema.get("required", []))
        if required:
            del bad[required[0]]
            expected = f"'{required[0]}' is a required property"
        elif name == "list_files":
            bad["max_depth"] = 4
            expected = "4 is greater than the maximum of 3"
        else:
            bad["operation_id"] = "not-a-uuid"
            expected = "'not-a-uuid' does not match"
        error = await client.call_tool(name, bad)
        assert error.isError
        assert error.structuredContent is None
        assert text(error).startswith(f"Input validation error: {expected}")
        for key, field in _properties(tool).items():
            if "enum" in field:
                wrong = await client.call_tool(name, {**args, key: None})
                assert wrong.isError
                assert text(wrong) == f"Input validation error: None is not one of {field['enum']}"


async def _notebook_replies(client: ClientSession, info: SessionInfo, counter: Path) -> None:
    for name, (args, expected) in _calls(str(counter)).items():
        operation = str(uuid4())
        args["operation_id"] = operation
        reply = await client.call_tool(name, args)
        assert not reply.isError, name
        assert expected in text(reply), name
        if name in _RICH:
            assert reply.structuredContent is None
        else:
            assert reply.structuredContent == {"result": text(reply)}
        repeated = await client.call_tool(name, args)
        if name == "restart_notebook":
            # The restart itself changes the generation. Only the read-only
            # receipt lookup can now return the historical result.
            assert repeated.isError
            assert "different arguments or provenance" in text(repeated)
        else:
            assert reply == repeated
        lookup: dict[str, JsonValue] = {
            "state_dir": info.state_dir,
            "operation_id": operation,
            "kind": "notebook",
        }
        receipt = await client.call_tool("read_execution_receipt", lookup)
        assert not receipt.isError
        saved = ToolRecord.model_validate_json(text(receipt))
        assert saved.operation_id == operation
        assert saved.tool == name
        assert saved.state == "RETURNED"
        assert saved.response == reply
        assert receipt == await client.call_tool("read_execution_receipt", lookup)


async def _image(client: ClientSession) -> None:
    code = (
        "from IPython.display import display, Image\n"
        "import base64\n"
        f"display(Image(data=base64.b64decode({_PNG!r}), format='png'))"
    )
    image = await client.call_tool("execute_code", {"code": code})
    assert not image.isError
    assert image.structuredContent is None
    assert image.content == [ImageContent(type="image", data=_PNG, mimeType="image/png")]


@pytest.mark.anyio
@pytest.mark.integration
async def test_real_notebook_contract_and_recorded_replies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = os.environ["JUPYTER_LIVE_TEST_PYTHON"]
    monkeypatch.setenv("JLM_EXPERIMENT_CELL_FUSION", "1")
    notices: list[str] = []

    async def changed(message: object) -> None:
        if isinstance(message, ServerNotification) and isinstance(
            message.root, ToolListChangedNotification
        ):
            notices.append(message.root.method)

    async with (
        stdio_client(params_for(tmp_path)) as streams,
        ClientSession(
            *streams, message_handler=changed, read_timeout_seconds=timedelta(seconds=120)
        ) as client,
    ):
        welcome = await client.initialize()
        assert welcome.capabilities.tools
        assert welcome.capabilities.tools.listChanged
        management = {t.name for t in (await client.list_tools()).tools}
        assert len(management) == 16
        assert not management & NOTEBOOK_TOOLS
        try:
            started = await client.call_tool(
                "start_session", {"project": str(tmp_path), "python_path": python}
            )
            assert not started.isError, text(started)
            info = SessionInfo.model_validate_json(text(started))
            connected = {t.name for t in (await client.list_tools()).tools}
            assert connected == management | NOTEBOOK_TOOLS
            opened = await client.call_tool(
                "use_notebook",
                {"notebook_name": "probe", "notebook_path": "probe.ipynb", "mode": "create"},
            )
            assert not opened.isError, text(opened)
            selected = {t.name: t for t in (await client.list_tools()).tools}
            assert selected.keys() == connected | {"replace_execute_read_cell"}
            assert not _OBSERVERS & selected.keys()
            await _invalid_inputs(client, selected)
            await _image(client)
            counter = tmp_path / "attempts.txt"
            await _notebook_replies(client, info, counter)
            counts = await anyio.Path(counter).read_text(encoding="utf-8")
            assert counts.splitlines() == ["40", "42", "43"]
            assert {t.name for t in (await client.list_tools()).tools} == connected
        finally:
            stopped = await client.call_tool("stop_session", {})
            assert not stopped.isError, text(stopped)
        assert {t.name for t in (await client.list_tools()).tools} == management
        assert notices == ["notifications/tools/list_changed"] * 4
