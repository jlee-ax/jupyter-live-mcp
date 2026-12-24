# Copyright (c) 2026 jlee-ax
"""Real Jupyter TCP/native-kernel and MCP process continuity experiment."""

from __future__ import annotations

import os
import statistics
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent
from pydantic import BaseModel, TypeAdapter

from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.runtime_models import KernelInfo, SessionInfo
from jupyter_live_mcp.saved_sessions import stop_saved_session

if TYPE_CHECKING:
    from mcp.types import CallToolResult

SESSIONS: Final = 3
TRIALS_PER_SESSION: Final = 10
TRIALS: Final = SESSIONS * TRIALS_PER_SESSION
SENTINEL: Final = "jupyter-live-continuity-fixture"
_NATIVE_READ: Final = """
import json
import sys
import time
from jupyter_client import BlockingKernelClient

client = BlockingKernelClient(connection_file=sys.argv[1])
client.load_connection_file()
client.start_channels()
try:
    client.wait_for_ready(timeout=12)
    request_id = client.execute(
        "None", silent=True, store_history=False, allow_stdin=False,
        user_expressions={"value": "globals().get('continuity_state')",
                          "work": "globals().get('continuity_work_count')"},
    )
    end = time.monotonic() + 10
    while True:
        reply = client.get_shell_msg(timeout=max(0.01, end-time.monotonic()))
        if reply.get("parent_header", {}).get("msg_id") == request_id:
            break
        if time.monotonic() > end:
            raise TimeoutError("native control did not receive its reply")
    if reply["content"]["status"] != "ok":
        raise RuntimeError("native control did not complete")
    expressions = reply["content"]["user_expressions"]
    print(json.dumps({"generation": reply["header"]["session"],
                      "value": expressions["value"]["data"]["text/plain"],
                      "work": expressions["work"]["data"]["text/plain"]}))
finally:
    client.stop_channels()
"""


class NativeObservation(BaseModel):
    generation: str
    value: str
    work: str


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def text(response: CallToolResult) -> str:
    return "\n".join(item.text for item in response.content if isinstance(item, TextContent))


def native_read(info: SessionInfo) -> NativeObservation:
    """Direct native Jupyter control: read state from the existing fixture kernel."""
    connection = Path(info.state_dir) / "runtime" / f"kernel-{info.kernel_id}.json"
    process = subprocess.run(  # noqa: S603
        [info.python, "-I", "-c", _NATIVE_READ, str(connection)],
        capture_output=True,
        text=True,
        check=True,
        timeout=25,
    )
    return NativeObservation.model_validate_json(process.stdout)


async def wait_idle(info: SessionInfo, token: str) -> None:
    """Allow the Jupyter server's IOPub-based execution state to settle."""
    with anyio.fail_after(15):
        async with create_client(info.url, token) as http:
            while True:
                response = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = response.raise_for_status()
                if KernelInfo.model_validate_json(response.content).execution_state == "idle":
                    return
                await anyio.sleep(0.1)


def params_for(project: Path) -> StdioServerParameters:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "jupyter_live_mcp", "serve"],
        cwd=str(project),
        env=env,
    )


async def create_work_session(
    params: StdioServerParameters, project: Path, selected_python: str
) -> SessionInfo:
    """Launch and genuinely execute an MCP-managed notebook cell once."""
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        try:
            started = await session.call_tool(
                "start_session", {"project": str(project), "python_path": selected_python}
            )
            assert not started.isError, text(started)
            info = SessionInfo.model_validate_json(text(started))
            assert info.registry_version == 2
            assert info.kernel_generation is not None
            assert info.environment_fingerprint is not None
            created = await session.call_tool(
                "use_notebook",
                {
                    "notebook_name": "continuity",
                    "notebook_path": "continuity.ipynb",
                    "mode": "create",
                },
            )
            assert not created.isError, text(created)
            inserted = await session.call_tool(
                "insert_cell",
                {
                    "notebook_name": "continuity",
                    "cell_type": "code",
                    "cell_index": 0,
                    "cell_source": (
                        "import time\ntime.sleep(1)\n"
                        "continuity_work_count = globals().get('continuity_work_count', 0) + 1\n"
                        f"continuity_state = {SENTINEL!r}\nprint(continuity_state)"
                    ),
                },
            )
            assert not inserted.isError, text(inserted)
            executed = await session.call_tool(
                "execute_cell", {"notebook_name": "continuity", "cell_index": 0}
            )
            assert not executed.isError, text(executed)
            read = await session.call_tool(
                "read_cell", {"notebook_name": "continuity", "cell_index": 0}
            )
            assert SENTINEL in text(read)
        except BaseException:
            with anyio.CancelScope(shield=True):
                _ = await session.call_tool("stop_session", {})
            raise
    # Leaving the stdio context must preserve the original kernel and metadata.
    return info


async def attach_and_read(
    params: StdioServerParameters,
    info: SessionInfo,
    *,
    read_notebook: bool = False,
) -> None:
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        status = await session.call_tool("session_info", {})
        assert "selection_required" in text(status)
        records = await session.call_tool("list_preserved_sessions", {})
        listed = TypeAdapter(list[SessionInfo]).validate_json(text(records))
        assert info in listed
        attached = await session.call_tool(
            "attach_session",
            {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
        )
        assert not attached.isError, text(attached)
        assert SessionInfo.model_validate_json(text(attached)) == info
        if read_notebook:
            connected = await session.call_tool(
                "use_notebook",
                {
                    "notebook_name": "continuity",
                    "notebook_path": "continuity.ipynb",
                    "mode": "connect",
                },
            )
            assert not connected.isError, text(connected)
            read = await session.call_tool(
                "read_cell", {"notebook_name": "continuity", "cell_index": 0}
            )
            assert SENTINEL in text(read)
            await reject_concurrent_attach(params, info)
        observed = await session.call_tool(
            "execute_code", {"code": "print(continuity_state, continuity_work_count)"}
        )
        assert not observed.isError, text(observed)
        assert f"{SENTINEL} 1" in text(observed)
        detached = await session.call_tool("detach_session", {})
        assert not detached.isError, text(detached)


async def reject_concurrent_attach(params: StdioServerParameters, info: SessionInfo) -> None:
    """A separate real MCP process must not acquire an already held session lease."""
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        rejected = await session.call_tool(
            "attach_session",
            {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
        )
        assert rejected.isError
        assert "already controlled" in text(rejected)


async def reject_replaced_kernel(params: StdioServerParameters, info: SessionInfo) -> None:
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        rejected = await session.call_tool(
            "attach_session",
            {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
        )
        assert rejected.isError
        assert "generation changed" in text(rejected)


async def observed_kernel_only(info: SessionInfo, token: str) -> None:
    async with create_client(info.url, token) as http:
        kernels = await http.get("/api/kernels")
        _ = kernels.raise_for_status()
        models = TypeAdapter(list[KernelInfo]).validate_json(kernels.content)
        assert [model.id for model in models] == [info.kernel_id]


async def measure_live_session(
    params: StdioServerParameters, info: SessionInfo, token: str
) -> tuple[list[float], list[float]]:
    """Repeat matched observations; notebook recovery and lease test are untimed."""
    await wait_idle(info, token)
    await attach_and_read(params, info, read_notebook=True)
    native_times: list[float] = []
    app_times: list[float] = []
    for index in range(TRIALS_PER_SESSION):
        # Balance ordering within each pair on the same real kernel.
        modes = ("native", "mcp") if index % 2 == 0 else ("mcp", "native")
        for mode in modes:
            await wait_idle(info, token)
            start = time.perf_counter()
            if mode == "native":
                native = await run_sync(native_read, info)
                assert native.generation == info.kernel_generation
                assert native.value == repr(SENTINEL)
                assert native.work == "1"
                native_times.append(time.perf_counter() - start)
            else:
                await attach_and_read(params, info)
                app_times.append(time.perf_counter() - start)
        await observed_kernel_only(info, token)
    return native_times, app_times


async def verify_replaced_kernel(
    params: StdioServerParameters, info: SessionInfo, token: str
) -> None:
    """Actual same-resource restart loses old memory; no silent substitution."""
    async with create_client(info.url, token) as http:
        restarted = await http.post(f"/api/kernels/{info.kernel_id}/restart")
        _ = restarted.raise_for_status()
    after = await run_sync(native_read, info)
    assert after.generation != info.kernel_generation
    assert after.value == repr(None)
    await wait_idle(info, token)
    await reject_replaced_kernel(params, info)
    assert await anyio.Path(info.token_file).read_text(encoding="utf-8") == token
    async with create_client(info.url, token) as http:
        alive = await http.get("/api/status")
        assert alive.status_code == 200
    await observed_kernel_only(info, token)


@pytest.mark.anyio
@pytest.mark.integration
async def test_real_verified_attach_after_controller_exit_and_native_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Thirty pairs across three distinct actual kernels, not thirty independent sessions."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Set JUPYTER_LIVE_TEST_PYTHON to run real Jupyter continuity verification.")
    selected = await run_sync(inspect_environment, Path(python))
    assert selected.ready
    assert selected.fingerprint is not None
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    native_times: list[float] = []
    app_times: list[float] = []
    cold_times: list[float] = []
    generations: set[str | None] = set()
    for index in range(SESSIONS):
        project = tmp_path / f"project-{index}"
        project.mkdir()
        params = params_for(project)
        started = time.perf_counter()
        info = await create_work_session(params, project, selected.python)
        try:
            cold_times.append(time.perf_counter() - started)
            token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
            assert info.kernel_generation is not None
            assert info.kernel_generation not in generations
            generations.add(info.kernel_generation)
            native, app = await measure_live_session(params, info, token)
            native_times.extend(native)
            app_times.extend(app)
            await verify_replaced_kernel(params, info, token)
        finally:
            await stop_saved_session(Path(info.state_dir))
    assert len(native_times) == len(app_times) == TRIALS
    assert len(generations) == SESSIONS
    native_p95 = statistics.quantiles(native_times, n=20, method="inclusive")[-1] * 1000
    mcp_p95 = statistics.quantiles(app_times, n=20, method="inclusive")[-1] * 1000
    with capsys.disabled():
        print(  # noqa: T201 - bounded aggregate benchmark, no credentials or code.
            " ".join(
                (
                    "JUPYTER_CONTINUITY_BENCHMARK",
                    f"independent_kernels={SESSIONS} pairs={TRIALS}",
                    f"preserved_generation={TRIALS} fixture_reexecutions=0",
                    f"competing_controllers_denied={SESSIONS} replaced_kernels_denied={SESSIONS}",
                    f"native_ms_p50={statistics.median(native_times) * 1000:.3f}",
                    f"native_ms_p95={native_p95:.3f}",
                    f"mcp_ms_p50={statistics.median(app_times) * 1000:.3f}",
                    f"mcp_ms_p95={mcp_p95:.3f}",
                    f"fresh_start_and_fixture_ms_p50={statistics.median(cold_times) * 1000:.3f}",
                )
            )
        )
