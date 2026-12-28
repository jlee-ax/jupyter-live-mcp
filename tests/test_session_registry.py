# Copyright (c) 2026 jlee-ax
"""Explicit attachment never destroys or silently replaces an existing session."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from mcp.types import CallToolResult, TextContent
from typing_extensions import override

from jupyter_live_mcp.backend import BackendConnection
from jupyter_live_mcp.controller import Controller
from jupyter_live_mcp.environment_models import EnvironmentInfo
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError
from jupyter_live_mcp.saved_sessions import stop_saved_session
from jupyter_live_mcp.session_registry import SessionLease, write_session

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import JsonValue

GENERATION = "fixture-native-generation"
TOKEN = "a" * 43
FINGERPRINT = "b" * 64


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def fixture_session(root: Path) -> tuple[Path, EnvironmentInfo, SessionInfo]:
    root.mkdir(mode=0o700)
    project = root / "project"
    project.mkdir()
    state = root / "session-fixture"
    state.mkdir(mode=0o700)
    token = state / "token"
    _ = token.write_text(TOKEN, encoding="utf-8")
    token.chmod(0o600)
    env = EnvironmentInfo(
        python=sys.executable,
        prefix=sys.prefix,
        version="3.12",
        name="fixture",
        missing_packages=(),
        ready=True,
        fingerprint=FINGERPRINT,
    )
    info = SessionInfo(
        project=str(project),
        python=env.python,
        prefix=env.prefix,
        kernel_id=str(uuid.uuid4()),
        kernel_name="jupyter-live",
        url="http://127.0.0.1:12345",
        state_dir=str(state),
        token_file=str(token),
        registry_version=2,
        kernel_generation=GENERATION,
        environment_fingerprint=FINGERPRINT,
    )
    write_session(state, info)
    return state, env, info


async def generation(
    info: SessionInfo, token: str, *, starting: bool = False, observer: object = None
) -> str:
    _ = observer
    assert token == TOKEN
    assert info.kernel_name == "jupyter-live"
    assert not starting
    return GENERATION


@pytest.mark.anyio
async def test_verified_attach_exclusive_and_detach_preserves_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state"
    state, env, info = fixture_session(root)
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", generation)
    first, second = SessionManager(root), SessionManager(root)
    assert await first.attach(state, Path(info.project), env) == info
    with pytest.raises(SessionRuntimeError, match="already controlled"):
        _ = await second.attach(state, Path(info.project), env)
    with pytest.raises(SessionRuntimeError, match="already controlled"):
        await stop_saved_session(state, state_root=root)
    await first.detach()
    assert first.info is None
    assert first.token == ""
    assert (state / "token").read_text() == TOKEN
    assert SessionInfo.model_validate_json((state / "session.json").read_text()) == info
    assert await second.attach(state, Path(info.project), env) == info
    await second.detach()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "damage",
    ["legacy", "generation", "fingerprint", "project", "python", "prefix", "token", "outside"],
)
async def test_attachment_rejects_wrong_identity_without_destroying_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    root = tmp_path / "state"
    state, env, info = fixture_session(root)
    project = Path(info.project)
    selected = state
    expected_calls = 0
    if damage == "legacy":
        write_session(state, info.model_copy(update={"registry_version": 1}))
    elif damage == "generation":
        write_session(state, info.model_copy(update={"kernel_generation": "different"}))
        expected_calls = 1
    elif damage == "fingerprint":
        env = env.model_copy(update={"fingerprint": "d" * 64})
    elif damage == "project":
        project = tmp_path
    elif damage == "python":
        env = env.model_copy(update={"python": str(tmp_path / "other-python")})
    elif damage == "prefix":
        env = env.model_copy(update={"prefix": str(tmp_path / "other-prefix")})
    elif damage == "token":
        _ = (state / "token").write_text("invalid")
    elif damage == "outside":
        selected = tmp_path
    calls: list[str] = []

    async def observed(
        record: SessionInfo, token: str, *, starting: bool = False, observer: object = None
    ) -> str:
        calls.append(record.kernel_id)
        return await generation(record, token, starting=starting, observer=observer)

    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", observed)
    before = (state / "session.json").read_bytes()
    prior_token = (state / "token").read_bytes()
    manager = SessionManager(root)
    with pytest.raises(SessionRuntimeError):
        _ = await manager.attach(selected, project, env)
    assert len(calls) == expected_calls
    assert manager.info is None
    assert manager.token == ""
    assert (state / "session.json").read_bytes() == before
    assert (state / "token").read_bytes() == prior_token
    # A failed adoption must release its provisional lease.
    SessionLease.acquire(state).close()


@pytest.mark.anyio
async def test_bad_generation_after_attachment_never_removes_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state"
    state, env, info = fixture_session(root)
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", generation)
    manager = SessionManager(root)
    _ = await manager.attach(state, Path(info.project), env)

    async def changed(
        record: SessionInfo, token: str, *, starting: bool = False, observer: object = None
    ) -> str:
        _ = record, token, starting, observer
        return "new-generation"

    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", changed)
    with pytest.raises(SessionRuntimeError, match="generation changed"):
        await manager.ensure_generation()
    assert manager.info == info
    assert (state / "token").read_text() == TOKEN
    await manager.detach()


class FailingBackend(BackendConnection):
    @override
    async def start(self, info: SessionInfo, token: str) -> None:
        message = "synthetic backend connection failure"
        raise RuntimeError(message)


class WorkingBackend(BackendConnection):
    @override
    async def start(self, info: SessionInfo, token: str) -> None:
        assert token == TOKEN

    @override
    async def call(
        self,
        name: str,
        arguments: dict[str, JsonValue],
        *,
        before_send: Callable[[], None] | None = None,
    ) -> CallToolResult:
        if before_send is not None:
            before_send()
        return CallToolResult(content=[TextContent(type="text", text="fixture response")])


@pytest.mark.anyio
async def test_failed_backend_attach_releases_only_its_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state"
    state, env, info = fixture_session(root)
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", generation)

    def selected(_: Path) -> EnvironmentInfo:
        return env

    monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", selected)
    async with anyio.create_task_group() as tasks:
        runtime = SessionManager(root)
        controller = Controller(FailingBackend(tasks), runtime)
        with pytest.raises(RuntimeError, match="synthetic backend"):
            _ = await controller.call(
                "attach_session",
                {"state_dir": str(state), "project": info.project, "python_path": info.python},
            )
        assert runtime.info is None
        assert runtime.token == ""
        assert (state / "token").read_text() == TOKEN
        assert SessionInfo.model_validate_json((state / "session.json").read_text()) == info
        SessionLease.acquire(state).close()


@pytest.mark.anyio
async def test_repeated_start_verification_failure_preserves_attached_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state"
    state, env, info = fixture_session(root)
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", generation)

    def selected(_: Path) -> EnvironmentInfo:
        return env

    monkeypatch.setattr("jupyter_live_mcp.controller.inspect_environment", selected)
    async with anyio.create_task_group() as tasks:
        runtime = SessionManager(root)
        _ = await runtime.attach(state, Path(info.project), env)
        controller = Controller(FailingBackend(tasks), runtime)
        with pytest.raises(RuntimeError, match="synthetic backend"):
            _ = await controller.call(
                "start_session", {"project": info.project, "python_path": info.python}
            )
        # No runtime.stop() on an existing generation.
        assert runtime.info == info
        assert runtime.token == TOKEN
        assert (state / "token").read_text() == TOKEN
        await runtime.detach()


@pytest.mark.anyio
async def test_mutation_is_denied_after_same_id_generation_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state"
    state, env, info = fixture_session(root)
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", generation)
    async with anyio.create_task_group() as tasks:
        runtime = SessionManager(root)
        _ = await runtime.attach(state, Path(info.project), env)
        controller = Controller(WorkingBackend(tasks), runtime)

        async def changed(
            record: SessionInfo, token: str, *, starting: bool = False, observer: object = None
        ) -> str:
            _ = record, token, starting, observer
            return "new-generation"

        monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", changed)
        with pytest.raises(SessionRuntimeError, match="generation changed"):
            _ = await controller.call("execute_code", {"code": "print(1)"})
        # Read-only navigation remains available, but cannot certify the old memory.
        response = await controller.call("list_notebooks", {})
        assert not response.isError
        await runtime.detach()


def test_controller_lease_is_process_local_and_released_on_exit(tmp_path: Path) -> None:
    root = tmp_path / "state"
    state, _, _ = fixture_session(root)
    # Another real process competes with the held SQLite exclusive transaction.
    code = (
        "from pathlib import Path; import sys; "
        "from jupyter_live_mcp.session_registry import SessionLease; "
        "SessionLease.acquire(Path(sys.argv[1])).close()"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    lease = SessionLease.acquire(state)
    try:
        denied = subprocess.run(  # noqa: S603
            [sys.executable, "-c", code, str(state)],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert denied.returncode != 0
        assert "already controlled" in denied.stderr
    finally:
        lease.close()
    accepted = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, str(state)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert accepted.returncode == 0


def test_controller_lease_releases_after_abrupt_process_death(tmp_path: Path) -> None:
    """The operating system releases a real SQLite lease when a controller dies."""
    root = tmp_path / "state"
    state, _, _ = fixture_session(root)
    ready = state / "fixture-holder-ready"
    code = (
        "from pathlib import Path; import sys,time; "
        "from jupyter_live_mcp.session_registry import SessionLease; "
        "lease=SessionLease.acquire(Path(sys.argv[1])); "
        "Path(sys.argv[2]).touch(); time.sleep(120)"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", code, str(state), str(ready)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as holder:
        try:
            end = time.monotonic() + 10
            while not ready.exists():
                assert holder.poll() is None
                assert time.monotonic() < end
                time.sleep(0.05)
            with pytest.raises(SessionRuntimeError, match="already controlled"):
                _ = SessionLease.acquire(state)
        finally:
            holder.kill()
            _ = holder.wait(timeout=10)
    SessionLease.acquire(state).close()
    assert (state / "token").read_text() == TOKEN


@pytest.mark.anyio
async def test_incomplete_v2_session_cannot_bypass_startup_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "state"
    state, _, info = fixture_session(root)
    write_session(
        state,
        info.model_copy(
            update={
                "kernel_generation": None,
                "environment_fingerprint": None,
            }
        ),
    )

    def no_network(url: str, token: str) -> None:
        _ = url, token
        pytest.fail("Standalone shutdown must not run while new session is being verified")

    monkeypatch.setattr("jupyter_live_mcp.saved_sessions.create_client", no_network)
    lease = SessionLease.acquire(state)
    try:
        with pytest.raises(SessionRuntimeError, match="already controlled"):
            await stop_saved_session(state, state_root=root)
    finally:
        lease.close()
    assert (state / "token").read_text() == TOKEN


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="POSIX mode and ownership semantics")
async def test_attach_refuses_insecure_state_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "state"
    state, env, info = fixture_session(root)
    root.chmod(0o777)
    try:
        manager = SessionManager(root)
        monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", generation)
        with pytest.raises(SessionRuntimeError):
            _ = await manager.attach(state, Path(info.project), env)
        assert manager.info is None
        assert (state / "token").read_text() == TOKEN
    finally:
        root.chmod(0o700)


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["different", "cancel", "none"])
async def test_attachment_observer_is_owned_and_reaped_before_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = tmp_path / "state"
    state, env, info = fixture_session(root)
    manager = SessionManager(root)
    selected = manager._observer  # pyright: ignore[reportPrivateUsage]
    events: list[str] = []

    async def cleanup() -> None:
        await anyio.lowlevel.checkpoint()
        with pytest.raises(SessionRuntimeError, match="already controlled"):
            _ = SessionLease.acquire(state)
        events.append("close")

    async def observe(
        item: SessionInfo, token: str, *, starting: bool = False, observer: object = None
    ) -> str:
        assert observer is selected
        events.append("probe")
        if failure == "cancel":
            scope.cancel()
            await anyio.lowlevel.checkpoint()
        if failure == "different":
            return "replaced"
        return await generation(item, token, starting=starting, observer=observer)

    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", observe)
    monkeypatch.setattr(selected, "aclose", cleanup)
    with anyio.CancelScope() as scope:
        if failure == "different":
            with pytest.raises(SessionRuntimeError, match="generation changed"):
                _ = await manager.attach(state, Path(info.project), env)
        else:
            _ = await manager.attach(state, Path(info.project), env)
            await manager.ensure_generation()
            await manager.detach()
    assert scope.cancelled_caught == (failure == "cancel")
    assert events == (["probe", "probe", "close"] if failure == "none" else ["probe", "close"])
    assert manager.info is None
    SessionLease.acquire(state).close()
