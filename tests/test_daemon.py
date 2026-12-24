# Copyright (c) 2026 jlee-ax
"""Private controller daemon transport, startup and independent SDK connection tests."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import signal
import socket
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from jupyter_live_mcp.daemon_control import (
    ClientChallenge,
    DaemonError,
    Endpoint,
    Hello,
    HelloReply,
    ServerChallenge,
    authentic_server,
    clear_endpoint,
    client_proof,
    compatibility_version,
    connect_daemon,
    daemon_home,
    daemon_status,
    environment_identity,
    owner_busy,
    publish_endpoint,
    read_endpoint,
    server_challenge,
)
from jupyter_live_mcp.environments import connection_working_dir
from jupyter_live_mcp.kernel_identity import native_generation_probe
from jupyter_live_mcp.local_daemon import Daemon
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError
from jupyter_live_mcp.session_registry import SessionLease

if TYPE_CHECKING:
    from mcp.types import CallToolResult

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Optional private POSIX controller mode")
FIXTURE_EPOCH = "a" * 32
FIXTURE_TOKEN = "b" * 43


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def descriptor() -> Endpoint:
    return Endpoint(port=12345, pid=123, epoch=FIXTURE_EPOCH, version=compatibility_version())


def test_private_descriptor_and_epoch_cleanup(tmp_path: Path) -> None:
    home = daemon_home(tmp_path / "state")
    endpoint = descriptor()
    publish_endpoint(home, endpoint, FIXTURE_TOKEN)
    assert read_endpoint(home) == (endpoint, FIXTURE_TOKEN)
    assert (home / "token").stat().st_mode & 0o077 == 0
    assert (home / "endpoint.json").stat().st_mode & 0o077 == 0
    # A stale daemon can never remove a newer controller's endpoint.
    clear_endpoint(home, "c" * 32)
    assert read_endpoint(home) == (endpoint, FIXTURE_TOKEN)
    session = home.parent / "session-fixture"
    session.mkdir()
    _ = (session / "token").write_text("fixture-session-marker")
    clear_endpoint(home, endpoint.epoch)
    assert not (home / "endpoint.json").exists()
    assert not (home / "token").exists()
    assert (session / "token").read_text() == "fixture-session-marker"


def test_insecure_and_symlinked_daemon_state_refused(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    target = tmp_path / "other"
    target.mkdir(mode=0o700)
    (root / "controller-daemon").symlink_to(target, target_is_directory=True)
    with pytest.raises(SessionRuntimeError):
        _ = daemon_home(root)
    assert not list(target.iterdir())
    (root / "controller-daemon").unlink()
    home = daemon_home(root)
    publish_endpoint(home, descriptor(), FIXTURE_TOKEN)
    (home / "token").chmod(0o644)
    with pytest.raises(DaemonError, match="private regular file"):
        _ = read_endpoint(home)
    (home / "token").unlink()
    marker = target / "private-fixture"
    _ = marker.write_text(FIXTURE_TOKEN)
    marker.chmod(0o600)
    (home / "token").symlink_to(marker)
    with pytest.raises(DaemonError, match="private regular file"):
        _ = read_endpoint(home)
    assert marker.read_text() == FIXTURE_TOKEN


def test_invalid_credential_not_exposed(tmp_path: Path) -> None:
    home = daemon_home(tmp_path / "state")
    publish_endpoint(home, descriptor(), "invalid-fixture-credential")
    with pytest.raises(DaemonError) as caught:
        _ = read_endpoint(home)
    assert "invalid-fixture-credential" not in str(caught.value)


def test_owner_lock_failure_is_not_available(tmp_path: Path) -> None:
    home = daemon_home(tmp_path / "state")
    assert not owner_busy(home)
    lease = SessionLease.acquire(home / "owner")
    try:
        assert owner_busy(home)
    finally:
        lease.close()
    assert not owner_busy(home)


@pytest.mark.anyio
async def test_native_probe_subprocess_inherits_only_its_relay_project(tmp_path: Path) -> None:
    """Actual isolated fixture subprocess validates cwd, PWD and worker context propagation."""
    project = tmp_path / "project"
    project.mkdir()
    wrapper = project / "probe-fixture"
    script = (
        f'#!/bin/sh\n[ "$(pwd)" = {shlex.quote(str(project))} ] || exit 19\n'
        f'[ "$PWD" = {shlex.quote(str(project))} ] || exit 20\n'
        "printf '\"fixture-generation\"\\n'\n"
    )
    _ = wrapper.write_text(script)
    wrapper.chmod(0o700)
    info = SessionInfo(
        project=str(project),
        python=str(wrapper),
        prefix=sys.prefix,
        url="http://127.0.0.1:12345",
        kernel_id=str(uuid.uuid4()),
        kernel_name="jupyter-live",
        token_file=str(project / "unused-fixture-token"),
        state_dir=str(project),
    )
    context = connection_working_dir.set(project)
    try:
        # This is a cwd fixture; hosted Jupyter tests verify real generation correlation.
        assert await run_sync(native_generation_probe, info, FIXTURE_TOKEN) == "fixture-generation"
    finally:
        connection_working_dir.reset(context)


def _params(project: Path, *, persistent: bool) -> StdioServerParameters:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    args = ["-m", "jupyter_live_mcp", "serve"]
    if persistent:
        args.append("--persistent")
    return StdioServerParameters(command=sys.executable, args=args, cwd=str(project), env=env)


def _text(response: CallToolResult) -> str:
    return "\n".join(str(item.model_dump(mode="json")) for item in response.content)


async def _initial_snapshot(client: ClientSession) -> tuple[list[str], str, str]:
    _ = await client.initialize()
    tools = (await client.list_tools()).tools
    status = await client.call_tool("session_info", {})
    blocked = await client.call_tool("execute_code", {"code": "print(1)"})
    assert not status.isError
    assert "selection_required" in _text(status)
    assert blocked.isError
    return sorted(tool.model_dump_json() for tool in tools), _text(status), _text(blocked)


async def _snapshot(client: ClientSession, project: Path) -> tuple[list[str], str, str, str, str]:
    initial = await _initial_snapshot(client)
    discovery = await client.call_tool("discover_environments", {})
    relative = await client.call_tool("inspect_environment", {"python_path": ".venv/bin/python"})
    assert not discovery.isError
    assert not relative.isError
    assert str(project / ".venv/bin/python") in _text(discovery)
    assert str(project / ".venv/bin/python") in _text(relative)
    return (
        *initial,
        _text(discovery),
        _text(relative),
    )


async def _wait_idle_owner() -> None:
    with anyio.fail_after(15):
        while (await run_sync(daemon_status)).get("active_clients", 0):  # noqa: ASYNC110 - external daemon.
            await anyio.sleep(0.1)


def _bad_hello(
    endpoint: Endpoint,
    token: str,
    *,
    version: str | None = None,
    cwd: str | None = "",
    environment: str | None = None,
) -> bytes:
    hello = Hello(
        epoch=endpoint.epoch,
        version=version or endpoint.version,
        proof="0" * 64,
        mode="relay",
        cwd=str(Path.cwd()) if cwd == "" else cwd,
        environment=environment or environment_identity(),
    )
    with socket.create_connection(("127.0.0.1", endpoint.port), timeout=5) as connection:
        request = ClientChallenge(epoch=endpoint.epoch, nonce=secrets.token_hex(16))
        connection.sendall(request.model_dump_json().encode() + b"\n")
        with connection.makefile("rb") as stream:
            challenge = ServerChallenge.model_validate_json(stream.readline(1024))
            hello = hello.model_copy(
                update={"proof": client_proof(token, request, challenge, hello)}
            )
            payload = hello.model_dump(mode="json")
            if cwd is None:
                del payload["cwd"]
            connection.sendall(json.dumps(payload).encode() + b"\n")
            return stream.readline(1024)


def test_actual_fake_listener_receives_no_credential_or_project_metadata() -> None:
    """A loopback port reused by a different process cannot impersonate a daemon."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(8)
        endpoint = descriptor().model_copy(update={"port": listener.getsockname()[1]})

        def impersonator() -> tuple[bytes, bytes]:
            conn = listener.accept()[0]
            with conn, conn.makefile("rb") as stream:
                conn.settimeout(8)
                initial = stream.readline(1024)
                request = ClientChallenge.model_validate_json(initial)
                # An attacker can echo public endpoint fields but has no private token.
                fake = server_challenge(endpoint, "z" * 43, request)
                conn.sendall(fake.model_dump_json().encode() + b"\n")
                return initial, stream.read(1)

        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(impersonator)
            with pytest.raises(DaemonError, match="endpoint authentication failed"):
                _ = connect_daemon(endpoint, FIXTURE_TOKEN, "relay")
            initial, remaining = future.result(timeout=10)
    assert FIXTURE_TOKEN.encode() not in initial
    assert b"cwd" not in initial
    assert b"environment" not in initial
    assert remaining == b""


def test_challenge_replay_is_not_a_valid_server_or_client_proof() -> None:
    endpoint = descriptor()
    first = ClientChallenge(epoch=endpoint.epoch, nonce="c" * 32)
    second = first.model_copy(update={"nonce": "d" * 32})
    challenge = server_challenge(endpoint, FIXTURE_TOKEN, first)
    assert authentic_server(endpoint, FIXTURE_TOKEN, first, challenge)
    assert not authentic_server(endpoint, FIXTURE_TOKEN, second, challenge)
    hello = Hello(epoch=endpoint.epoch, version=endpoint.version, proof="0" * 64, mode="stop")
    proof = client_proof(FIXTURE_TOKEN, first, challenge, hello)
    assert proof != client_proof(FIXTURE_TOKEN, second, challenge, hello)
    assert proof != client_proof(
        FIXTURE_TOKEN, first, challenge, hello.model_copy(update={"mode": "status"})
    )


def _actual_replay_status(endpoint: Endpoint, token: str) -> None:
    request = ClientChallenge(epoch=endpoint.epoch, nonce=secrets.token_hex(16))
    hello = Hello(epoch=endpoint.epoch, version=endpoint.version, proof="0" * 64, mode="status")
    with socket.create_connection(("127.0.0.1", endpoint.port), timeout=5) as conn:
        conn.sendall(request.model_dump_json().encode() + b"\n")
        with conn.makefile("rb") as stream:
            first = ServerChallenge.model_validate_json(stream.readline(1024))
            assert authentic_server(endpoint, token, request, first)
            hello = hello.model_copy(update={"proof": client_proof(token, request, first, hello)})
            conn.sendall(hello.model_dump_json().encode() + b"\n")
            assert HelloReply.model_validate_json(stream.readline(1024)).ok
    with socket.create_connection(("127.0.0.1", endpoint.port), timeout=5) as conn:
        conn.sendall(request.model_dump_json().encode() + b"\n")
        with conn.makefile("rb") as stream:
            second = ServerChallenge.model_validate_json(stream.readline(1024))
            assert first.nonce != second.nonce
            conn.sendall(hello.model_dump_json().encode() + b"\n")
            assert stream.readline(1024) == b""


@pytest.mark.anyio
async def test_idle_monitor_never_expires_an_active_connection() -> None:
    daemon = Daemon(descriptor(), FIXTURE_TOKEN, idle_seconds=0.03)
    daemon.active = 1
    async with anyio.create_task_group() as tasks:
        _ = tasks.start_soon(daemon.idle_monitor)
        await anyio.sleep(0.09)
        assert daemon.accepting
        assert not daemon.shutdown.is_set()
        async with daemon.lock:
            daemon.active = 0
            daemon.last_idle = anyio.current_time()
        with anyio.fail_after(2):
            await daemon.shutdown.wait()
        assert not daemon.accepting


async def _assert_busy_auth_guards(endpoint: Endpoint, token: str) -> None:
    assert (await run_sync(daemon_status))["active_clients"] == 2
    with pytest.raises(DaemonError, match="connected clients"):
        _ = await run_sync(lambda: daemon_status(stop=True))
    assert await run_sync(_bad_hello, endpoint, "z" * 43) == b""
    response = await run_sync(lambda: _bad_hello(endpoint, token, version="0" * 64))
    reply = HelloReply.model_validate_json(response)
    assert not reply.ok
    assert reply.code == "VERSION_MISMATCH"
    response = await run_sync(lambda: _bad_hello(endpoint, token, environment="0" * 64))
    reply = HelloReply.model_validate_json(response)
    assert not reply.ok
    assert reply.code == "ENVIRONMENT_MISMATCH"
    assert await run_sync(lambda: _bad_hello(endpoint, token, cwd="relative")) == b""
    assert await run_sync(lambda: _bad_hello(endpoint, token, cwd=None)) == b""
    await run_sync(_actual_replay_status, endpoint, token)
    assert (await run_sync(daemon_status))["active_clients"] == 2


@pytest.mark.anyio
async def test_actual_persistent_connections_auth_isolation_and_explicit_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    home = daemon_home()
    assert home.is_relative_to(await run_sync(tmp_path.resolve))
    projects = [tmp_path / "client-a", tmp_path / "client-b"]
    for project in projects:
        binary = project / ".venv/bin/python"
        binary.parent.mkdir(parents=True)
        # The actual probe runs the selected fixture via its per-client path.
        # A wrapper also tests subprocess cwd and rejects cross-client invocation.
        script = (
            f'#!/bin/sh\n[ "$(pwd)" = {shlex.quote(str(project))} ] || exit 19\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n'
        )
        _ = binary.write_text(script)
        binary.chmod(0o700)
    endpoint: Endpoint | None = None
    try:
        baseline: dict[Path, tuple[list[str], str, str, str, str]] = {}
        for project in projects:
            async with (
                stdio_client(_params(project, persistent=False)) as (reader, writer),
                ClientSession(
                    reader, writer, read_timeout_seconds=timedelta(seconds=120)
                ) as client,
            ):
                baseline[project] = await _snapshot(client, project)

        observed: dict[Path, tuple[list[str], str, str, str, str]] = {}
        epochs: list[str] = []
        ready = anyio.Event()
        both = anyio.Event()

        async def session(project: Path) -> None:
            async with (
                stdio_client(_params(project, persistent=True)) as (reader, writer),
                ClientSession(
                    reader, writer, read_timeout_seconds=timedelta(seconds=120)
                ) as client,
            ):
                observed[project] = await _snapshot(client, project)
                current, _ = read_endpoint(home)
                epochs.append(current.epoch)
                if len(observed) == 2:
                    both.set()
                await ready.wait()

        async with anyio.create_task_group() as tasks:
            for project in projects:
                _ = tasks.start_soon(session, project)
            with anyio.fail_after(120):
                await both.wait()
            assert observed == baseline
            assert len(set(epochs)) == 1  # One actual daemon startup despite concurrent relays.
            endpoint, token = read_endpoint(home)
            await _assert_busy_auth_guards(endpoint, token)
            ready.set()
        await _wait_idle_owner()
        assert (await run_sync(daemon_status))["active_clients"] == 0
        assert read_endpoint(home)[0] == endpoint
        assert await run_sync(lambda: daemon_status(stop=True)) == {
            "running": False,
            "stopped": True,
        }
        assert not owner_busy(home)
        assert not (home / "token").exists()
    finally:
        # Only this test's private XDG state can be acted on; never kill an arbitrary daemon.
        if owner_busy(home):
            with anyio.CancelScope(shield=True):
                await _wait_idle_owner()
                _ = await run_sync(lambda: daemon_status(stop=True))


@pytest.mark.anyio
async def test_actual_daemon_death_restarts_only_private_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    home = daemon_home()
    assert home.is_relative_to(await run_sync(tmp_path.resolve))
    params = _params(tmp_path, persistent=True)
    try:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as client,
        ):
            _ = await _initial_snapshot(client)
        await _wait_idle_owner()
        previous, _ = read_endpoint(home)
        assert owner_busy(home)
        # Exact PID was published by the live daemon in this private temporary test root.
        os.kill(previous.pid, signal.SIGKILL)
        with anyio.fail_after(15):
            while owner_busy(home):  # noqa: ASYNC110 - external process lease.
                await anyio.sleep(0.1)
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as client,
        ):
            _ = await _initial_snapshot(client)
            current, _ = read_endpoint(home)
            assert current.epoch != previous.epoch
        await _wait_idle_owner()
        assert await run_sync(lambda: daemon_status(stop=True)) == {
            "running": False,
            "stopped": True,
        }
    finally:
        if owner_busy(home):
            with anyio.CancelScope(shield=True):
                await _wait_idle_owner()
                _ = await run_sync(lambda: daemon_status(stop=True))
