# Copyright (c) 2026 jlee-ax
from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from anyio import fail_after, run_process
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from jupyter_live_mcp import __version__
from jupyter_live_mcp.environment_models import EnvironmentInfo
from jupyter_live_mcp.environments import inspect_environment, install_dependencies

if TYPE_CHECKING:
    from mcp.types import CallToolResult


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _parameters(project: Path) -> StdioServerParameters:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "jupyter_live_mcp", "serve"],
        cwd=str(project),
        env=env,
    )


def _text(response: CallToolResult) -> str:
    return "\n".join(item.text for item in response.content if isinstance(item, TextContent))


@pytest.mark.anyio
@pytest.mark.parametrize("combined", [False, True])
async def test_initial_catalog_does_not_grant_notebook_access(
    tmp_path: Path, *, combined: bool
) -> None:
    params = _parameters(tmp_path)
    params.args.extend(["--fixed-tools", "--require-version", __version__])
    assert params.env is not None
    params.env["JLM_EXPERIMENT_CELL_FUSION"] = "1" if combined else "0"
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        hello = await session.initialize()
        assert hello.capabilities.tools is not None
        assert not hello.capabilities.tools.listChanged
        assert hello.instructions is not None
        assert all(
            name in hello.instructions
            for name in (
                "start_session reply is lost, check session_info first",
                "list_preserved_sessions",
                "Do not retry startup automatically",
                "active_notebook_tools",
                "cell_revisions",
                "for_edit=true",
                "read_cell",
                "read_notebook",
                "expected_revision",
                "Verify saved changes",
                "operation_id",
                "state_dir",
                "read_execution_receipt",
                "kind=notebook",
            )
        )
        tools = (await session.list_tools()).tools
        names = {tool.name for tool in tools}
        assert len(tools) == len(names)
        assert {"start_session", "session_info", "list_preserved_sessions"} <= names
        assert {"use_notebook", "execute_cell", "read_cell"} <= names
        assert ("replace_execute_read_cell" in names) == (combined and os.name == "posix")
        inactive = await session.call_tool("session_info", {})
        assert not inactive.isError
        assert inactive.structuredContent is not None
        assert inactive.structuredContent == json.loads(_text(inactive))
        assert inactive.structuredContent["active_notebook_tools"] == []
        assert inactive.structuredContent["cell_revisions"] is False
        assert json.loads(_text(inactive)) == {
            "status": "selection_required",
            "active_notebook_tools": [],
            "cell_revisions": False,
        }
        response = await session.call_tool(
            "use_notebook",
            {"notebook_name": "test", "notebook_path": "new.ipynb", "mode": "create"},
        )
        assert response.isError
        assert "No operation was sent" in _text(response)
        assert not (tmp_path / "new.ipynb").exists()
        assert (await session.list_tools()).tools == tools


@pytest.mark.anyio
async def test_notebook_operations_require_environment_selection(tmp_path: Path) -> None:
    # Given a newly connected controller with no environment selection.
    async with (
        stdio_client(_parameters(tmp_path)) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        _ = await session.initialize()
        # When the client attempts to execute notebook code before selecting Python.
        blocked = await session.call_tool("execute_code", {"code": "print(1)"})
        # Then the controller blocks execution and advertises only management tools.
        assert blocked.isError
        assert "start_session" in _text(blocked)
        tools = (await session.list_tools()).tools
        assert "discover_environments" in {tool.name for tool in tools}
        assert "execute_code" not in {tool.name for tool in tools}
        # A detached controller cannot claim that a preserved server stopped.
        stopped = await session.call_tool("stop_session", {})
        assert stopped.isError
        assert "No session is selected" in _text(stopped)
        assert "attach_session" in _text(stopped)


@pytest.mark.anyio
async def test_inspect_reports_stale_python_path_and_keeps_session_usable(tmp_path: Path) -> None:
    missing = tmp_path / ".venv" / "missing-python"
    async with (
        stdio_client(_parameters(tmp_path)) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        _ = await session.initialize()
        failed = await session.call_tool("inspect_environment", {"python_path": str(missing)})
        assert failed.isError
        assert str(missing) in _text(failed)
        assert "Executable not found. Check the path or select a different Python." in _text(failed)
        valid = await session.call_tool("inspect_environment", {"python_path": sys.executable})
        assert not valid.isError, _text(valid)


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="Uses a POSIX executable wrapper")
async def test_create_environment_failure_reports_target_and_allows_new_target(
    tmp_path: Path,
) -> None:
    selected = tmp_path / "failing-python"
    target = tmp_path / "requested-environment"
    retry = tmp_path / "new-environment"
    # The wrapper uses the real Python for inspection, but simulates a failing
    # venv command that has already written data.
    _ = selected.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                'if [ "$2" = "-m" ] && [ "$3" = "venv" ]; then',
                '  printf partial > "$4/partial.txt"',
                "  exit 17",
                "fi",
                f'exec {shlex.quote(sys.executable)} "$@"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    selected.chmod(0o700)
    async with (
        stdio_client(_parameters(tmp_path)) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        failed = await session.call_tool(
            "create_environment",
            {"base_python": str(selected), "target_path": str(target)},
        )
        assert failed.isError
        message = _text(failed)
        assert str(target) in message
        assert "Virtual environment creation failed" in message
        assert "CalledProcessError" in message
        assert "Choose a new unused target path to retry" in message
        assert (target / "partial.txt").read_text(encoding="utf-8") == "partial"

        # The same live MCP connection can safely retry with a fresh path.
        recovered = await session.call_tool(
            "create_environment",
            {"base_python": sys.executable, "target_path": str(retry)},
        )
        assert not recovered.isError, _text(recovered)
        info = EnvironmentInfo.model_validate_json(_text(recovered))
        assert await run_sync(Path(info.prefix).resolve) == await run_sync(retry.resolve)
        assert (target / "partial.txt").read_text(encoding="utf-8") == "partial"


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.parametrize("environment_name", ["teaching-env", "research-env"])
async def test_selected_environment_executes_notebook_cells(
    tmp_path: Path,
    environment_name: str,
) -> None:
    # Given a real venv whose name differs from the legacy fixed name.
    prefix = tmp_path / environment_name
    requirements = os.environ.get("JUPYTER_LIVE_TEST_REQUIREMENTS")
    # A nested virtualenv inherits the base interpreter's site-packages,
    # not its parent virtualenv's. CI prepares both selected environments
    # independently with the same locked dependencies.
    venv_option = "--without-pip" if requirements else "--system-site-packages"
    with fail_after(120):
        _ = await run_process(
            [sys.executable, "-m", "venv", venv_option, str(prefix)],
            check=True,
        )
    python = prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if requirements:
        uv = shutil.which("uv")
        assert uv is not None, "The locked integration fixture requires uv."
        with fail_after(120):
            _ = await run_process(
                [
                    uv,
                    "pip",
                    "install",
                    "--python",
                    str(python),
                    "--require-hashes",
                    "--strict",
                    "-r",
                    requirements,
                ],
                check=True,
            )
            _ = await run_process([uv, "pip", "check", "--python", str(python)], check=True)
    inspected = await run_sync(inspect_environment, python)
    if requirements:
        assert inspected.ready, inspected.missing_packages
    elif not inspected.ready:
        _ = await run_sync(install_dependencies, python)
    async with (
        stdio_client(_parameters(tmp_path)) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        started = await session.call_tool(
            "start_session",
            {
                "project": str(tmp_path),
                "python_path": str(python),
            },
        )
        assert not started.isError, _text(started)
        try:
            tools = (await session.list_tools()).tools
            assert "execute_cell" in {tool.name for tool in tools}
            files = await session.call_tool("list_files", {"path": ""})
            assert not files.isError, _text(files)
            _ = await session.call_tool("list_notebooks", {})
            created = await session.call_tool(
                "use_notebook",
                {
                    "notebook_name": "qa",
                    "notebook_path": "qa.ipynb",
                    "mode": "create",
                },
            )
            assert not created.isError, _text(created)
            _ = await session.call_tool("read_notebook", {"notebook_name": "qa"})
            inserted = await session.call_tool(
                "insert_cell",
                {
                    "notebook_name": "qa",
                    "cell_index": 0,
                    "cell_type": "code",
                    "cell_source": """# 선택한 가상환경에서 실행되는지 확인합니다.
import sys
print(sys.prefix)
print(6 * 7)""",
                },
            )
            assert not inserted.isError, _text(inserted)
            _ = await session.call_tool("read_cell", {"notebook_name": "qa", "cell_index": 0})
            # When a cell executes through the published MCP tool surface.
            executed = await session.call_tool(
                "execute_cell",
                {
                    "notebook_name": "qa",
                    "cell_index": 0,
                },
            )
            # Then the output proves the selected venv and computed result.
            assert not executed.isError, _text(executed)
            output = await session.call_tool(
                "read_cell",
                {
                    "notebook_name": "qa",
                    "cell_index": 0,
                },
            )
            assert str(prefix) in _text(output)
            assert "42" in _text(output)
            assert "token=" not in _text(started)
        finally:
            stopped = await session.call_tool("stop_session", {})
            assert not stopped.isError, _text(stopped)
