# Copyright (c) 2026 jlee-ax
"""Real Jupyter TCP/native-kernel and MCP process continuity experiment."""

from __future__ import annotations

import itertools
import json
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
READ_CODE: Final = (
    "print(globals().get('continuity_state'), globals().get('continuity_work_count'))"
)
_NATIVE_READ: Final = """
import json
import sys
import time
from jupyter_client import BlockingKernelClient
try:
    import resource
except ImportError:
    resource = None

client = BlockingKernelClient(connection_file=sys.argv[1])
client.load_connection_file()
client.start_channels()
try:
    client.wait_for_ready(timeout=12)
    code = sys.argv[2]
    request_id = client.execute(code, silent=False, store_history=False, allow_stdin=False)
    end = time.monotonic() + 10
    while True:
        reply = client.get_shell_msg(timeout=max(0.01, end-time.monotonic()))
        if reply.get("parent_header", {}).get("msg_id") == request_id:
            break
        if time.monotonic() > end:
            raise TimeoutError("native control did not receive its reply")
    if reply["content"]["status"] != "ok":
        raise RuntimeError("native control did not complete")
    generation = reply["header"]["session"]
    printed = []
    while True:
        msg = client.get_iopub_msg(timeout=max(0.01, end-time.monotonic()))
        if msg.get("parent_header", {}).get("msg_id") == request_id:
            assert msg["header"]["session"] == generation
            if msg["msg_type"] == "stream":
                printed.append(msg["content"]["text"])
            if msg["msg_type"] == "status" and msg["content"]["execution_state"] == "idle":
                break
        if time.monotonic() > end:
            raise TimeoutError("native control did not receive its idle")
finally:
    client.stop_channels()
print(json.dumps({"generation": generation, "printed": "".join(printed).strip(),
                  "cpu_ms": time.process_time_ns()/1e6,
                  "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                  if resource is not None and sys.platform == "linux" else None}))
"""
# Same read operation over the authenticated Jupyter Server WebSocket. Neither
# direct control claims the MCP controller's registry/provenance guarantees.
_WS_READ: Final = """
import asyncio, datetime, json, re, sys, time, uuid
from urllib.parse import urlsplit
from tornado.httpclient import HTTPRequest
from tornado.websocket import websocket_connect
try:
    import resource
except ImportError:
    resource = None

async def read(config):
    url, kernel, token = config["url"], config["kernel"], config["token"]
    port = urlsplit(url).port
    assert port and url == f"http://127.0.0.1:{port}"
    assert str(uuid.UUID(kernel)) == kernel and re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    client_id, request_id = uuid.uuid4().hex, uuid.uuid4().hex
    request = HTTPRequest(url.replace("http://", "ws://", 1) + "/api/kernels/" + kernel
                          + "/channels?session_id=" + client_id,
                          headers={"Authorization": "token " + token},
                          follow_redirects=False, connect_timeout=5, request_timeout=8)
    socket = await websocket_connect(request)
    try:
        await socket.write_message(json.dumps({
            "channel": "shell", "header": {"msg_id": request_id, "session": client_id,
                "msg_type": "execute_request", "username": "continuity-control",
                "date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "version": "5.3"}, "parent_header": {}, "metadata": {}, "buffers": [],
            "content": {"code": config["code"], "silent": False, "store_history": False,
                        "user_expressions": {}, "allow_stdin": False, "stop_on_error": True}}))
        generation = None
        shell = idle = False
        printed = []
        while not (shell and idle):
            raw = await socket.read_message()
            if raw is None:
                raise RuntimeError("closed before read evidence")
            if not isinstance(raw, str):
                continue
            msg = json.loads(raw)
            header, parent = msg.get("header", {}), msg.get("parent_header", {})
            body = msg.get("content", {})
            if parent.get("msg_id") != request_id or parent.get("session") != client_id:
                continue
            actual = header.get("session")
            assert isinstance(actual, str) and (generation is None or generation == actual)
            generation = actual
            if msg.get("channel") == "shell" and header.get("msg_type") == "execute_reply":
                assert body.get("status") == "ok"
                shell = True
            if msg.get("channel") == "iopub" and header.get("msg_type") == "stream":
                printed.append(body["text"])
            if msg.get("channel") == "iopub" and header.get("msg_type") == "status":
                idle = idle or body.get("execution_state") == "idle"
        return {"generation": generation, "printed": "".join(printed).strip()}
    finally:
        socket.close()
result = asyncio.run(asyncio.wait_for(read(json.load(sys.stdin)), timeout=15))
result["cpu_ms"] = time.process_time_ns()/1e6
result["peak_rss_kib"] = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                          if resource is not None and sys.platform == "linux" else None)
print(json.dumps(result))
"""
# Test-only wrappers measure the real implementation without modifying arguments,
# return values or exception handling. No request data, token or environment is
# recorded. Snapshot is written after detach, while the MCP process is alive.
_PROFILE_WRAPPER: Final = """
import contextvars, functools, json, sys, time
from pathlib import Path
try:
    import resource
except ImportError:
    resource = None
started = time.perf_counter_ns()
from jupyter_live_mcp.cli import app
from jupyter_live_mcp import backend, controller, kernel_identity, runtime
trace_path = Path(sys.argv[1])
sys.argv = [sys.argv[0], "serve"]
spans = [{"phase": "startup", "name": "imports", "wall_ms": (time.perf_counter_ns()-started)/1e6}]
phase = contextvars.ContextVar("phase", default="lifecycle")

def wrap_sync(owner, name, label):
    original = getattr(owner, name)
    @functools.wraps(original)
    def wrapped(*args, **kwargs):
        start = time.perf_counter_ns()
        try:
            return original(*args, **kwargs)
        finally:
            spans.append({"phase": phase.get(), "name": label,
                          "wall_ms": (time.perf_counter_ns()-start)/1e6})
    setattr(owner, name, wrapped)

def wrap_async(owner, name, label):
    original = getattr(owner, name)
    @functools.wraps(original)
    async def wrapped(*args, **kwargs):
        start = time.perf_counter_ns()
        try:
            return await original(*args, **kwargs)
        finally:
            spans.append({"phase": phase.get(), "name": label,
                          "wall_ms": (time.perf_counter_ns()-start)/1e6})
    setattr(owner, name, wrapped)

wrap_sync(controller, "inspect_environment", "inspect_environment")
wrap_sync(kernel_identity, "native_generation_probe", "native_ws_probe")
wrap_async(runtime, "kernel_generation", "kernel_generation")
wrap_async(runtime.SessionManager, "attach", "registry_attach")
wrap_async(backend.BackendConnection, "start", "backend_start")
wrap_async(backend.BackendConnection, "call", "backend_call")
wrap_async(backend.BackendConnection, "stop", "backend_stop")
original_call = controller.Controller.call
@functools.wraps(original_call)
async def profiled_call(self, name, args):
    ctx = phase.set(name)
    start = time.perf_counter_ns()
    try:
        return await original_call(self, name, args)
    finally:
        spans.append({"phase": name, "name": "controller_call",
                      "wall_ms": (time.perf_counter_ns()-start)/1e6})
        phase.reset(ctx)
        if name == "detach_session":
            own = resource.getrusage(resource.RUSAGE_SELF) if resource is not None else None
            children = (resource.getrusage(resource.RUSAGE_CHILDREN)
                        if resource is not None else None)
            snapshot = {"spans": spans, "self_cpu_ms": time.process_time_ns()/1e6,
                        "reaped_children_cpu_ms": ((children.ru_utime + children.ru_stime)*1000
                                                  if children is not None else None),
                        "self_peak_rss_kib": (own.ru_maxrss
                            if own is not None and sys.platform == "linux" else None),
                        "reaped_child_max_rss_kib": (children.ru_maxrss
                            if children is not None and sys.platform == "linux" else None)}
            trace_path.write_text(json.dumps(snapshot), encoding="utf-8")
controller.Controller.call = profiled_call
app()
"""


class NativeObservation(BaseModel):
    generation: str
    printed: str
    cpu_ms: float
    peak_rss_kib: int | None


class ProfileSpan(BaseModel):
    phase: str
    name: str
    wall_ms: float


class ProfileSnapshot(BaseModel):
    spans: list[ProfileSpan]
    self_cpu_ms: float
    reaped_children_cpu_ms: float | None
    self_peak_rss_kib: int | None
    reaped_child_max_rss_kib: int | None


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def text(response: CallToolResult) -> str:
    return "\n".join(item.text for item in response.content if isinstance(item, TextContent))


def native_read(info: SessionInfo) -> NativeObservation:
    """Direct native Jupyter control: read state from the existing fixture kernel."""
    connection = Path(info.state_dir) / "runtime" / f"kernel-{info.kernel_id}.json"
    process = subprocess.run(  # noqa: S603
        [info.python, "-I", "-c", _NATIVE_READ, str(connection), READ_CODE],
        capture_output=True,
        text=True,
        check=True,
        timeout=25,
    )
    return NativeObservation.model_validate_json(process.stdout)


def native_ws_read(info: SessionInfo, token: str) -> NativeObservation:
    """Direct same-server authenticated WebSocket control of the same print."""
    process = subprocess.run(  # noqa: S603
        [info.python, "-I", "-c", _WS_READ],
        input=json.dumps(
            {"url": info.url, "kernel": info.kernel_id, "token": token, "code": READ_CODE}
        ),
        capture_output=True,
        text=True,
        check=True,
        timeout=25,
    )
    return NativeObservation.model_validate_json(process.stdout)


def elapsed_ms(since: int) -> float:
    return (time.perf_counter_ns() - since) / 1e6


def profile_params(params: StdioServerParameters, path: Path) -> StdioServerParameters:
    """Use the same serve entrypoint with temporary test-only span observers."""
    return params.model_copy(update={"args": ["-c", _PROFILE_WRAPPER, str(path)]})


@pytest.mark.anyio
async def test_profile_wrapper_uses_normal_mcp_entrypoint_without_request_data(
    tmp_path: Path,
) -> None:
    trace = tmp_path / "trace.json"
    params = profile_params(params_for(tmp_path), trace)
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        status = await session.call_tool("session_info", {})
        assert "selection_required" in text(status)
        detached = await session.call_tool("detach_session", {})
        assert not detached.isError, text(detached)
    snapshot = ProfileSnapshot.model_validate_json(trace.read_text())
    assert [(span.phase, span.name) for span in snapshot.spans] == [
        ("startup", "imports"),
        ("session_info", "controller_call"),
        ("detach_session", "backend_stop"),
        ("detach_session", "controller_call"),
    ]
    assert all(span.wall_ms >= 0 for span in snapshot.spans)
    assert str(tmp_path) not in trace.read_text()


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
) -> dict[str, float]:
    times: dict[str, float] = {}
    total_start = start = time.perf_counter_ns()
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        times["stdio_open"] = elapsed_ms(start)
        start = time.perf_counter_ns()
        _ = await session.initialize()
        times["initialize"] = elapsed_ms(start)
        start = time.perf_counter_ns()
        status = await session.call_tool("session_info", {})
        times["session_info"] = elapsed_ms(start)
        assert "selection_required" in text(status)
        start = time.perf_counter_ns()
        records = await session.call_tool("list_preserved_sessions", {})
        times["list"] = elapsed_ms(start)
        listed = TypeAdapter(list[SessionInfo]).validate_json(text(records))
        assert info in listed
        start = time.perf_counter_ns()
        attached = await session.call_tool(
            "attach_session",
            {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
        )
        times["attach"] = elapsed_ms(start)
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
        start = time.perf_counter_ns()
        observed = await session.call_tool("execute_code", {"code": READ_CODE})
        times["read"] = elapsed_ms(start)
        assert not observed.isError, text(observed)
        assert f"{SENTINEL} 1" in text(observed)
        start = time.perf_counter_ns()
        detached = await session.call_tool("detach_session", {})
        times["detach"] = elapsed_ms(start)
        assert not detached.isError, text(detached)
        start = time.perf_counter_ns()
    times["context_close"] = elapsed_ms(start)
    times["total"] = elapsed_ms(total_start)
    return times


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


def span_cost(snapshot: ProfileSnapshot, phase: str, name: str, count: int) -> float:
    spans = [span.wall_ms for span in snapshot.spans if span.phase == phase and span.name == name]
    assert len(spans) == count, (phase, name, spans)
    assert all(span >= 0 for span in spans)
    return sum(spans)


def profile_components(snapshot: ProfileSnapshot, times: dict[str, float]) -> dict[str, float]:
    """Nonoverlapping critical-path estimates; nested spans are not double counted."""
    env = span_cost(snapshot, "attach_session", "inspect_environment", 1)
    registry = span_cost(snapshot, "attach_session", "registry_attach", 1)
    gen = span_cost(snapshot, "attach_session", "kernel_generation", 2)
    probe = span_cost(snapshot, "attach_session", "native_ws_probe", 2)
    backend_start = span_cost(snapshot, "attach_session", "backend_start", 1)
    attach_generations = [
        span.wall_ms
        for span in snapshot.spans
        if span.phase == "attach_session" and span.name == "kernel_generation"
    ]
    assert registry >= attach_generations[0]
    assert gen >= probe
    lease_registry = registry - attach_generations[0]
    read_gen = span_cost(snapshot, "execute_code", "kernel_generation", 1)
    read_probe = span_cost(snapshot, "execute_code", "native_ws_probe", 1)
    backend_read = span_cost(snapshot, "execute_code", "backend_call", 1)
    backend_stop = span_cost(snapshot, "detach_session", "backend_stop", 1)
    assert read_gen >= read_probe
    components = {
        "attach_inspect": env,
        "attach_registry_excluding_generation": lease_registry,
        "attach_rest_and_scheduling": gen - probe,
        "attach_native_ws_probes": probe,
        "attach_backend_start": backend_start,
        "read_rest_and_scheduling": read_gen - read_probe,
        "read_native_ws_probe": read_probe,
        "read_backend_call": backend_read,
        "detach_backend_stop": backend_stop,
    }
    components["attach_residual"] = times["attach"] - sum(
        value for key, value in components.items() if key.startswith("attach_")
    )
    components["read_residual"] = times["read"] - read_gen - backend_read
    components["detach_residual"] = times["detach"] - backend_stop
    assert all(value >= -5 for value in components.values()), components
    components.update(
        {
            key: times[key]
            for key in ("stdio_open", "initialize", "session_info", "list", "context_close")
        }
    )
    components["external_residual"] = times["total"] - sum(components.values())
    assert components["external_residual"] >= -5
    components["mcp_total"] = times["total"]
    # Imports are nested in process startup and initialize; not part of the sum.
    components["mcp_imports_ms_nested"] = span_cost(snapshot, "startup", "imports", 1)
    components["mcp_self_cpu_ms"] = snapshot.self_cpu_ms
    if snapshot.reaped_children_cpu_ms is not None:
        components["mcp_reaped_children_cpu_ms"] = snapshot.reaped_children_cpu_ms
    if snapshot.self_peak_rss_kib is not None:
        components["mcp_self_peak_rss_kib"] = float(snapshot.self_peak_rss_kib)
    if snapshot.reaped_child_max_rss_kib is not None:
        components["mcp_reaped_child_max_rss_kib"] = float(snapshot.reaped_child_max_rss_kib)
    return components


async def measure_live_session(
    params: StdioServerParameters, info: SessionInfo, token: str, cohort_index: int
) -> list[dict[str, float]]:
    """Matched operation and balanced three-arm order; each MCP process is new."""
    await wait_idle(info, token)
    _ = await attach_and_read(params, info, read_notebook=True)
    await wait_idle(info, token)
    assert (await run_sync(native_read, info)).printed == f"{SENTINEL} 1"
    await wait_idle(info, token)
    assert (await run_sync(native_ws_read, info, token)).printed == f"{SENTINEL} 1"
    observations: list[dict[str, float]] = []
    orderings = list(itertools.permutations(("zmq", "ws", "mcp")))
    for index in range(TRIALS_PER_SESSION):
        row: dict[str, float] = {}
        modes = orderings[(cohort_index * TRIALS_PER_SESSION + index) % len(orderings)]
        for mode in modes:
            await wait_idle(info, token)
            if mode == "mcp":
                path = Path(info.state_dir) / f"fixture-profile-{index}.json"
                times = await attach_and_read(profile_params(params, path), info)
                snapshot = ProfileSnapshot.model_validate_json(await anyio.Path(path).read_text())
                row.update(profile_components(snapshot, times))
            else:
                start = time.perf_counter_ns()
                native = (
                    await run_sync(native_read, info)
                    if mode == "zmq"
                    else await run_sync(native_ws_read, info, token)
                )
                row[f"{mode}_total"] = elapsed_ms(start)
                assert native.generation == info.kernel_generation
                assert native.printed == f"{SENTINEL} 1"
                row[f"{mode}_cpu_ms"] = native.cpu_ms
                if native.peak_rss_kib is not None:
                    row[f"{mode}_peak_rss_kib"] = float(native.peak_rss_kib)
        await observed_kernel_only(info, token)
        observations.append(row)
    return observations


async def verify_replaced_kernel(
    params: StdioServerParameters, info: SessionInfo, token: str
) -> None:
    """Actual same-resource restart loses old memory; no silent substitution."""
    async with create_client(info.url, token) as http:
        restarted = await http.post(f"/api/kernels/{info.kernel_id}/restart")
        _ = restarted.raise_for_status()
    after = await run_sync(native_read, info)
    assert after.generation != info.kernel_generation
    assert after.printed == "None None"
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
    observations: list[dict[str, float]] = []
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
            observations.extend(await measure_live_session(params, info, token, index))
            await verify_replaced_kernel(params, info, token)
        finally:
            await stop_saved_session(Path(info.state_dir))
    assert len(observations) == TRIALS
    assert len(generations) == SESSIONS
    keys = set(observations[0])
    assert all(set(row) == keys for row in observations)
    with capsys.disabled():
        print(  # noqa: T201 - bounded aggregate benchmark, no credentials or code.
            " ".join(
                (
                    "JUPYTER_CONTINUITY_PROFILE",
                    f"independent_kernels={SESSIONS} matched_triplets={TRIALS}",
                    f"preserved_generation={TRIALS} fixture_reexecutions=0",
                    f"competing_denied={SESSIONS} replaced_denied={SESSIONS}",
                    f"fresh_start_and_fixture_ms_p50={statistics.median(cold_times) * 1000:.3f}",
                )
            )
        )
        for key in sorted(keys):
            values = [row[key] for row in observations]
            p95, p99 = statistics.quantiles(values, n=100, method="inclusive")[94::4]
            print(  # noqa: T201
                " ".join(
                    (
                        f"JUPYTER_PROFILE_METRIC {key} n={len(values)}",
                        f"p50={statistics.median(values):.3f} p95={p95:.3f} p99={p99:.3f}",
                    )
                )
            )
