# Copyright (c) 2026 jlee-ax
"""Real Jupyter TCP/native-kernel and MCP process continuity experiment."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import TextContent
from pydantic import BaseModel, TypeAdapter

from jupyter_live_mcp.daemon_control import daemon_home, daemon_status, owner_busy, read_endpoint
from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.execution_ledger import ExecutionRecord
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
wrap_sync(kernel_identity, "native_generation_probe", "native_generation_probe")
# Count actual native replies on the one-shot and lease-scoped paths alike.
wrap_sync(kernel_identity.GenerationObserver, "observe", "native_generation_probe")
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


def params_for(project: Path, *, persistent: bool = False) -> StdioServerParameters:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    args = ["-m", "jupyter_live_mcp", "serve"]
    if persistent:
        args.append("--persistent")
    return StdioServerParameters(
        command=sys.executable,
        args=args,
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
    probe = span_cost(snapshot, "attach_session", "native_generation_probe", 2)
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
    read_probe = span_cost(snapshot, "execute_code", "native_generation_probe", 1)
    backend_read = span_cost(snapshot, "execute_code", "backend_call", 1)
    backend_stop = span_cost(snapshot, "detach_session", "backend_stop", 1)
    assert read_gen >= read_probe
    components = {
        "attach_inspect": env,
        "attach_registry_excluding_generation": lease_registry,
        "attach_rest_and_scheduling": gen - probe,
        "attach_native_generation_probes": probe,
        "attach_backend_start": backend_start,
        "read_rest_and_scheduling": read_gen - read_probe,
        "read_native_generation_probe": read_probe,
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


async def stop_controller_daemon_if_idle() -> None:
    """Confirm per-connection cleanup before the explicit fixture daemon stop."""
    with anyio.fail_after(15):
        while (await run_sync(daemon_status)).get("active_clients", 0):  # noqa: ASYNC110
            await anyio.sleep(0.1)
    _ = await run_sync(lambda: daemon_status(stop=True))


def _linux_child_snapshot(parent: Path) -> dict[int, int]:
    # Linux lists direct children per task. When a worker exits its children
    # can move to the thread group leader without any new process starting.
    tasks = list((parent / "task").iterdir())
    assert parent / "task" / parent.name in tasks
    children = {int(pid) for task in tasks for pid in (task / "children").read_bytes().split()}
    identities: dict[int, int] = {}
    for child in children:
        stat = (parent.parent / str(child) / "stat").read_bytes()
        # The command in field 2 may contain spaces and closing parentheses.
        fields = stat.rsplit(b")", 1)[1].split()
        assert int(fields[1]) == int(parent.name)  # ppid, field 4
        identities[child] = int(fields[19])  # starttime in clock ticks, field 22
    return identities


def _linux_child_identities(parent: Path) -> dict[int, int]:
    previous = None
    # A task can exit between enumeration and the read of its children.
    # Never accept a partial scan, or poll for a particular expected result.
    for _ in range(6):
        try:
            current = _linux_child_snapshot(parent)
        except (FileNotFoundError, ProcessLookupError):
            previous = None
            continue
        if current == previous:
            return current
        previous = current
    msg = f"Unstable direct children of fixture process {parent.name}"
    raise AssertionError(msg)


def test_linux_worker_child_keeps_identity_on_reparenting(tmp_path: Path) -> None:
    parent = tmp_path / "10"
    leader, worker = (parent / "task" / tid / "children" for tid in ("10", "11"))
    for path in (leader, worker):
        path.parent.mkdir(parents=True)
    _ = leader.write_text("20 21 ")
    _ = worker.write_text("22 ")
    for pid in (20, 21, 22, 23):
        child = tmp_path / str(pid)
        child.mkdir()
        _ = (child / "stat").write_text(f"{pid} (child ) name) S 10 " + "0 " * 17 + str(pid + 100))
    before = _linux_child_identities(parent)
    assert before == {20: 120, 21: 121, 22: 122}
    worker.unlink()
    worker.parent.rmdir()
    _ = leader.write_text("20 22 ")
    expected = {20: 120, 22: 122}
    assert _linux_child_identities(parent) == expected
    _ = leader.write_text("20 22 23 ")
    assert _linux_child_identities(parent) == {**expected, 23: 123}
    _ = leader.write_text("20 22 ")
    _ = (tmp_path / "22/stat").write_text("22 (replacement) S 10 " + "0 " * 17 + "999")
    assert _linux_child_identities(parent) == {20: 120, 22: 999}


def test_linux_child_snapshot_rejects_incomplete_scans(tmp_path: Path) -> None:
    parent = tmp_path / "10"
    leader = parent / "task/10/children"
    leader.parent.mkdir(parents=True)
    _ = leader.write_text("20 ")
    with pytest.raises(AssertionError, match="Unstable direct children"):
        _ = _linux_child_identities(parent)


def child_identities(pid: int) -> dict[int, int]:
    """Read direct child PIDs and birth ticks of the isolated fixture controller."""
    if sys.platform != "linux":
        return {}
    return _linux_child_identities(Path(f"/proc/{pid}"))


def child_processes(pid: int) -> list[int]:
    return sorted(child_identities(pid))


def child_alive(pid: int) -> bool:
    """A reaped or exited zombie fixture child is not a live backend."""
    try:
        data = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return data.rsplit(")", 1)[1].split()[0] != "Z"


def daemon_resources(pid: int) -> tuple[int, int, float]:
    """Report actual Linux daemon-only memory and accumulated CPU, not child costs."""
    status = Path(f"/proc/{pid}/status").read_text()
    rss = int(next(line.split()[1] for line in status.splitlines() if line.startswith("VmRSS:")))
    peak = int(next(line.split()[1] for line in status.splitlines() if line.startswith("VmHWM:")))
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    cpu = (int(fields[11]) + int(fields[12])) * 1000 / os.sysconf("SC_CLK_TCK")
    return rss, peak, cpu


async def current_daemon_resources() -> tuple[int, int, float] | None:
    if sys.platform != "linux":
        return None
    current, _ = read_endpoint(daemon_home())
    resources = await run_sync(daemon_resources, current.pid)
    assert resources[0] > 0
    assert resources[1] > 0
    return resources


async def kill_attached_controller_daemon(
    params: StdioServerParameters, info: SessionInfo, token: str
) -> None:
    """Actual active relay loss must preserve the exact existing Jupyter kernel."""
    home = daemon_home()
    previous, _ = read_endpoint(home)
    killed = False
    children: list[int] = []
    try:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
        ):
            _ = await session.initialize()
            attached = await session.call_tool(
                "attach_session",
                {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
            )
            assert not attached.isError, text(attached)
            assert SessionInfo.model_validate_json(text(attached)) == info
            current, _ = read_endpoint(home)
            assert current == previous
            children = await run_sync(child_processes, previous.pid)
            if sys.platform == "linux":
                assert children, "Expected the actual selected backend child."
            os.kill(previous.pid, signal.SIGKILL)
            killed = True
    except (McpError, ExceptionGroup):
        if not killed:
            raise
    assert killed
    with anyio.fail_after(15):
        while owner_busy(home) or any(child_alive(pid) for pid in children):  # noqa: ASYNC110
            await anyio.sleep(0.1)
    await wait_idle(info, token)
    observed = await run_sync(native_read, info)
    assert observed.generation == info.kernel_generation
    assert observed.printed == f"{SENTINEL} 1"
    _ = await attach_and_read(params, info)
    current, _ = read_endpoint(home)
    assert current.epoch != previous.epoch
    await observed_kernel_only(info, token)


async def measure_first_persistent_pair(
    direct: StdioServerParameters, persistent: StdioServerParameters, info: SessionInfo, token: str
) -> tuple[float, float]:
    """One actual first-start pair, separately from the repeated warm distribution."""
    assert not (await run_sync(daemon_status))["running"]
    await wait_idle(info, token)
    cold_direct = await attach_and_read(direct, info)
    await wait_idle(info, token)
    cold_relay = await attach_and_read(persistent, info)
    return cold_direct["total"], cold_relay["total"]


async def measure_persistent_reconnect(
    direct: StdioServerParameters, persistent: StdioServerParameters, info: SessionInfo, token: str
) -> tuple[list[float], list[float]]:
    """Compare the same full MCP operations, with backend lifecycle unchanged."""
    await wait_idle(info, token)
    _ = await attach_and_read(persistent, info, read_notebook=True)
    first, _ = read_endpoint(daemon_home())
    direct_times: list[float] = []
    relay_times: list[float] = []
    for index in range(TRIALS_PER_SESSION):
        modes = ("direct", "persistent") if index % 2 == 0 else ("persistent", "direct")
        for mode in modes:
            await wait_idle(info, token)
            times = await attach_and_read(direct if mode == "direct" else persistent, info)
            (direct_times if mode == "direct" else relay_times).append(times["total"])
        await wait_idle(info, token)
        observed = await run_sync(native_read, info)
        assert observed.generation == info.kernel_generation
        assert observed.printed == f"{SENTINEL} 1"
        await observed_kernel_only(info, token)
        assert read_endpoint(daemon_home())[0] == first
    return direct_times, relay_times


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="Optional private POSIX daemon mode")
async def test_real_opt_in_persistent_controller_same_kernel_reconnect_and_death(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Actual full reconnect comparison and separately verified active daemon death."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Set JUPYTER_LIVE_TEST_PYTHON to run real persistent controller verification.")
    selected = await run_sync(inspect_environment, Path(python))
    assert selected.ready
    assert selected.fingerprint is not None
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert await run_sync(lambda: daemon_home().is_relative_to(tmp_path.resolve()))
    direct_times: list[float] = []
    relay_times: list[float] = []
    generations: set[str | None] = set()
    cold_pair: tuple[float, float] | None = None
    resources: tuple[int, int, float] | None = None
    try:
        for index in range(SESSIONS):
            project = tmp_path / f"persistent-project-{index}"
            project.mkdir()
            direct = params_for(project)
            persistent = params_for(project, persistent=True)
            info = await create_work_session(direct, project, selected.python)
            try:
                token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
                assert info.kernel_generation not in generations
                generations.add(info.kernel_generation)
                if index == 0:
                    cold_pair = await measure_first_persistent_pair(direct, persistent, info, token)
                left, right = await measure_persistent_reconnect(direct, persistent, info, token)
                direct_times.extend(left)
                relay_times.extend(right)
                # Separately exercise process loss, outside the performance observations.
                if index == SESSIONS - 1:
                    resources = await current_daemon_resources()
                    await kill_attached_controller_daemon(persistent, info, token)
            finally:
                await stop_saved_session(Path(info.state_dir))
    finally:
        await stop_controller_daemon_if_idle()
    assert len(direct_times) == len(relay_times) == TRIALS
    assert len(generations) == SESSIONS
    assert cold_pair is not None
    direct_p95 = statistics.quantiles(direct_times, n=20, method="inclusive")[-1]
    relay_p95 = statistics.quantiles(relay_times, n=20, method="inclusive")[-1]
    delta = statistics.median(
        left - right for left, right in zip(direct_times, relay_times, strict=True)
    )
    with capsys.disabled():
        print(  # noqa: T201 - bounded aggregate performance evidence only.
            " ".join(
                (
                    "JUPYTER_PERSISTENT_CONTROLLER_BENCHMARK",
                    f"independent_kernels={SESSIONS} pairs={TRIALS} preserved_generation={TRIALS}",
                    "fixture_reexecutions=0 active_daemon_death_recovery=1 concurrent_denied=3",
                    f"first_direct_ms={cold_pair[0]:.3f}",
                    f"first_persistent_ms={cold_pair[1]:.3f}",
                    f"direct_ms_p50={statistics.median(direct_times):.3f}",
                    f"direct_ms_p95={direct_p95:.3f}",
                    f"persistent_ms_p50={statistics.median(relay_times):.3f}",
                    f"persistent_ms_p95={relay_p95:.3f}",
                    f"paired_delta_ms_p50={delta:.3f}",
                    f"daemon_rss_kib={resources[0]}" if resources else "daemon_rss_kib=unmeasured",
                    f"daemon_peak_kib={resources[1]}"
                    if resources
                    else "daemon_peak_kib=unmeasured",
                    f"daemon_self_cpu_ms={resources[2]:.3f}"
                    if resources
                    else "daemon_self_cpu_ms=unmeasured",
                )
            )
        )


_TRACKED_WORK: Final = """
import time as _tracked_time
import hashlib as _tracked_hash
from pathlib import Path as _TrackedPath
tracked_work_count = globals().get('tracked_work_count', 0) + 1
_tracked_start = _tracked_time.perf_counter()
tracked_value = sum((index * index) % 1000003 for index in range(2500000))
tracked_compute_ms = 1000 * (_tracked_time.perf_counter() - _tracked_start)
# Deterministic barrier between two actual arithmetic phases. The test releases
# only after proving that the controller died and the kernel remains busy.
# Publish only after close. A concurrent observer must never see an empty marker.
_tracked_waiting = _TrackedPath(__WAIT_PATH__)
_tracked_staging = _tracked_waiting.with_suffix('.pending')
_ = _tracked_staging.write_text('waiting', encoding='utf-8')
_ = _tracked_staging.replace(_tracked_waiting)
_tracked_timeout = _tracked_time.monotonic() + 45
while not _TrackedPath(__RELEASE_PATH__).exists():
    if _tracked_time.monotonic() > _tracked_timeout:
        raise RuntimeError('controlled fixture release timed out')
    _tracked_time.sleep(0.02)
_tracked_start = _tracked_time.perf_counter()
tracked_value += sum((index * index) % 1000003 for index in range(2500000, 5000000))
tracked_compute_ms += 1000 * (_tracked_time.perf_counter() - _tracked_start)
tracked_digest = _tracked_hash.sha256(str(tracked_value).encode()).hexdigest()
print(tracked_digest, tracked_work_count)
"""


class TrackedFixture(BaseModel):
    code: str
    waiting: Path
    release: Path
    expected: str


def tracked_fixture(project: Path, expected: str) -> TrackedFixture:
    waiting, release = project / "tracked-waiting", project / "tracked-release"
    assert not waiting.exists()
    assert not release.exists()
    code = _TRACKED_WORK.replace("__WAIT_PATH__", repr(str(waiting))).replace(
        "__RELEASE_PATH__", repr(str(release))
    )
    return TrackedFixture(code=code, waiting=waiting, release=release, expected=expected)


async def _wait_busy(info: SessionInfo, token: str) -> None:
    with anyio.fail_after(10):
        async with create_client(info.url, token) as http:
            while True:
                response = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = response.raise_for_status()
                if KernelInfo.model_validate_json(response.content).execution_state == "busy":
                    return
                await anyio.sleep(0.05)


async def _actual_tracked_death(
    params: StdioServerParameters,
    info: SessionInfo,
    token: str,
    operation_id: str,
    work: TrackedFixture,
) -> tuple[ExecutionRecord, float, float]:
    """Actual controller death while the selected kernel is processing the tracked snippet."""
    home = daemon_home()
    killed = False
    children: list[int] = []
    submitted: ExecutionRecord | None = None
    kill_time = 0.0
    try:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
        ):
            _ = await session.initialize()
            attached = await session.call_tool(
                "attach_session",
                {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
            )
            assert not attached.isError, text(attached)
            response = await session.call_tool(
                "submit_tracked_code", {"operation_id": operation_id, "code": work.code}
            )
            assert not response.isError, text(response)
            submitted = ExecutionRecord.model_validate_json(text(response))
            assert submitted.state == "SUBMITTED"
            assert submitted.uid is not None
            current, _ = read_endpoint(home)
            children = await run_sync(child_processes, current.pid)
            if sys.platform == "linux":
                assert children
            with anyio.fail_after(15):
                # diff-guard-ok: cross-process filesystem barrier, bounded by fail_after.
                while not await anyio.Path(work.waiting).exists():  # noqa: ASYNC110
                    await anyio.sleep(0.05)
            assert await anyio.Path(work.waiting).read_text(encoding="utf-8") == "waiting"
            assert not await anyio.Path(work.release).exists()
            await _wait_busy(info, token)
            kill_time = time.perf_counter()
            os.kill(current.pid, signal.SIGKILL)
            killed = True
    except (McpError, ExceptionGroup):
        if not killed:
            raise
    assert killed
    assert submitted is not None
    with anyio.fail_after(15):
        # diff-guard-ok: observe external process and OS-lock quiescence, bounded timeout.
        while owner_busy(home) or any(child_alive(pid) for pid in children):  # noqa: ASYNC110
            await anyio.sleep(0.1)
    # No automatic release or second workload. The kernel must still be busy
    # despite the old owner's actual lock/child termination.
    assert not await anyio.Path(work.release).exists()
    await _wait_busy(info, token)
    _ = await anyio.Path(work.release).write_text("release", encoding="utf-8")
    return submitted, kill_time, time.perf_counter()


async def _recover_tracked(
    params: StdioServerParameters,
    info: SessionInfo,
    operation_id: str,
    pending: ExecutionRecord,
    work: TrackedFixture,
) -> tuple[ExecutionRecord, float, float]:
    """Reconnect the same verified generation and consume exactly the persisted UID."""
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        read = await session.call_tool(
            "read_execution_receipt", {"state_dir": info.state_dir, "operation_id": operation_id}
        )
        assert not read.isError, text(read)
        assert ExecutionRecord.model_validate_json(text(read)) == pending
        attached = await session.call_tool(
            "attach_session",
            {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
        )
        assert not attached.isError, text(attached)
        assert SessionInfo.model_validate_json(text(attached)) == info
        recovered = await session.call_tool("reconcile_execution", {"operation_id": operation_id})
        assert not recovered.isError, text(recovered)
        receipt = ExecutionRecord.model_validate_json(text(recovered))
        recovered_at = time.perf_counter()
        assert receipt.state == "OBSERVED"
        assert receipt.uid == pending.uid
        assert receipt.generation == info.kernel_generation
        repeated = await session.call_tool(
            "submit_tracked_code", {"operation_id": operation_id, "code": work.code}
        )
        assert not repeated.isError, text(repeated)
        assert ExecutionRecord.model_validate_json(text(repeated)) == receipt
        duplicate = await session.call_tool("reconcile_execution", {"operation_id": operation_id})
        assert not duplicate.isError, text(duplicate)
        assert ExecutionRecord.model_validate_json(text(duplicate)) == receipt
        wrong = await session.call_tool(
            "submit_tracked_code",
            {"operation_id": operation_id, "code": "print('conflicting source')"},
        )
        assert wrong.isError
        check = await session.call_tool(
            "execute_code",
            {
                "kernel_id": info.kernel_id,
                "code": "print(tracked_digest, tracked_work_count, tracked_compute_ms)",
            },
        )
        assert not check.isError, text(check)
        assert receipt.receipt is not None
        assert receipt.receipt.status == "ok"
        assert receipt.receipt.outputs is not None
        lines = [
            item.get("text")
            for item in receipt.receipt.outputs
            if item.get("output_type") == "stream"
        ]
        assert any(isinstance(line, str) and line.strip() == f"{work.expected} 1" for line in lines)
        compute = re.search(rf"{work.expected} 1 ([0-9.]+)", text(check))
        assert compute is not None
        compute_ms = float(compute.group(1))
        assert compute_ms > 0
        detached = await session.call_tool("detach_session", {})
        assert not detached.isError
        return receipt, recovered_at, compute_ms


async def _assert_receipt_after_stop(
    params: StdioServerParameters, info: SessionInfo, op: str, receipt: ExecutionRecord
) -> None:
    assert not await anyio.Path(info.token_file).exists()
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        read = await session.call_tool(
            "read_execution_receipt", {"state_dir": info.state_dir, "operation_id": op}
        )
        assert not read.isError, text(read)
        assert ExecutionRecord.model_validate_json(text(read)) == receipt


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="Optional private POSIX daemon mode")
async def test_real_tracked_receipts_after_actual_controller_death(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real selected Jupyter kernel, three independent workloads, zero automatic replay."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Set JUPYTER_LIVE_TEST_PYTHON to exercise tracked receipt recovery.")
    selected = await run_sync(inspect_environment, Path(python))
    assert selected.ready
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert await run_sync(lambda: daemon_home().is_relative_to(tmp_path.resolve()))
    recovered_times: list[float] = []
    compute_times: list[float] = []
    release_times: list[float] = []
    expected = await run_sync(
        lambda: hashlib.sha256(
            str(sum((index * index) % 1000003 for index in range(5000000))).encode()
        ).hexdigest()
    )
    generations: set[str | None] = set()
    try:
        for index in range(3):
            project = tmp_path / f"tracked-project-{index}"
            project.mkdir()
            direct, persistent = params_for(project), params_for(project, persistent=True)
            info = await create_work_session(direct, project, selected.python)
            op = str(uuid.uuid4())
            work = await run_sync(tracked_fixture, project, expected)
            try:
                token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
                assert info.kernel_generation not in generations
                generations.add(info.kernel_generation)
                pending, killed_at, release_at = await _actual_tracked_death(
                    persistent, info, token, op, work
                )
                release_times.append((release_at - killed_at) * 1000)
                await wait_idle(info, token)
                receipt, recovered_at, compute_ms = await _recover_tracked(
                    persistent, info, op, pending, work
                )
                recovered_times.append((recovered_at - killed_at) * 1000)
                compute_times.append(compute_ms)
                assert pending.uid is not None
                async with create_client(info.url, token) as http:
                    consumed = await http.get(
                        f"/api/kernels/{info.kernel_id}/requests/{pending.uid}"
                    )
                    assert consumed.status_code == 404
            finally:
                if not await anyio.Path(work.release).exists():
                    _ = await anyio.Path(work.release).write_text("cleanup", encoding="utf-8")
                await stop_saved_session(Path(info.state_dir))
            await _assert_receipt_after_stop(direct, info, op, receipt)
    finally:
        await stop_controller_daemon_if_idle()
    assert len(recovered_times) == len(generations) == 3
    with capsys.disabled():
        # diff-guard-ok: hosted test reports aggregate timings only, without source or credentials.
        print(  # noqa: T201 - bounded aggregate real kernel evidence only.
            " ".join(
                (
                    "JUPYTER_TRACKED_RECOVERY independent_kernels=3 actual_controller_deaths=3",
                    "exact_known_uid_receipts=3 source_conflicts_denied=3 user_fixture_effects=3",
                    "duplicate_replays=0 receipts_after_stop=3 workload_iterations=5000000",
                    "busy_proven_after_controller_death=3 deterministic_release_barrier=3",
                    "kill_to_verified_receipt_ms="
                    + ",".join(f"{item:.3f}" for item in recovered_times),
                    "kill_to_release_ms=" + ",".join(f"{item:.3f}" for item in release_times),
                    "actual_compute_ms=" + ",".join(f"{item:.3f}" for item in compute_times),
                )
            )
        )
