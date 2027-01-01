# Copyright (c) 2026 jlee-ax
"""Actual managed profile and internal owner-only read boundary, before C1 consumer."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, cast

import anyio
import httpx2
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession
from mcp.client.stdio import stdio_client
from pydantic import TypeAdapter

# diff-guard-ok: existing actual MCP/Jupyter runtime fixture, not a simulated server.
from test_continuity_integration import (  # pyright: ignore[reportImplicitRelativeImport]
    params_for,
    text,
    wait_idle,
)

# diff-guard-ok: actual managed SQLite lease with synthetic saved peer/generation fixture.
from test_execution_receipts import (  # pyright: ignore[reportImplicitRelativeImport]
    fake_generation,
    peer,
    selected,
)
from typing_extensions import override

from jupyter_live_mcp._cell_completion import (
    CellStream,
    _new_outputs,  # pyright: ignore[reportPrivateUsage]
    admit_cell_request,
    collect_cell_output,
    wait_for_cell,
)
from jupyter_live_mcp.document_profile import (
    DOCUMENT_OWNER_FILE,
    DOCUMENT_OWNER_HEADER,
    DOCUMENT_PROFILE,
    DOCUMENT_ROUTE,
    new_document_owner,
    revoke_document_owner,
)
from jupyter_live_mcp.document_provenance import owner_record, physical_id
from jupyter_live_mcp.environment_models import EnvironmentInfo
from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import KernelInfo, SessionInfo
from jupyter_live_mcp.saved_sessions import stop_saved_session
from jupyter_live_mcp.session_registry import SessionLease, write_session

if TYPE_CHECKING:
    from pydantic import JsonValue


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _notebook(path: Path, code: str) -> None:
    _ = path.write_text(
        json.dumps(
            {
                "cells": [
                    {
                        "cell_type": "code",
                        "id": "profile-cell",
                        "metadata": {},
                        "source": code,
                        "outputs": [],
                        "execution_count": None,
                    }
                ],
                "metadata": {},
                "nbformat": 4,
                "nbformat_minor": 5,
            }
        ),
        encoding="utf-8",
    )


def _bind_body(info: SessionInfo, project: Path, name: str) -> dict[str, JsonValue]:
    device, inode = physical_id((project / name).stat())
    return {
        "op": "bind",
        "path": name,
        "device": device,
        "inode": inode,
        "kernel_id": info.kernel_id,
        "generation": info.kernel_generation,
    }


@pytest.mark.anyio
@pytest.mark.integration
# diff-guard-ok: actual existing selected kernel/room and exact private owner capability boundaries.
async def test_real_managed_document_profile_proves_private_existing_room_and_owner(  # noqa: PLR0915
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    assert sys.platform == "linux"
    env = await run_sync(inspect_environment, Path(python))
    assert env.ready
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = tmp_path / "project"
    await anyio.Path(project).mkdir()
    await run_sync(_notebook, project / "profile.ipynb", 'print("c1-private-real-output")')
    await run_sync(_notebook, project / "unopened.ipynb", 'print("unopened")')
    info: SessionInfo | None = None
    try:
        async with (
            stdio_client(params_for(project)) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
        ):
            _ = await session.initialize()
            started = await session.call_tool(
                "start_session", {"project": str(project), "python_path": env.python}
            )
            assert not started.isError, text(started)
            info = SessionInfo.model_validate_json(text(started))
            assert info.document_profile == DOCUMENT_PROFILE
            assert info.kernel_generation
            token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
            # Read only this disposable fixture's private credentials in a
            # different process from the owner; never print either secret.
            owner_path = Path(info.state_dir) / DOCUMENT_OWNER_FILE
            owner_pid, owner = owner_record(await anyio.Path(owner_path).read_bytes())
            assert owner_pid != os.getpid()
            headers = {DOCUMENT_OWNER_HEADER: owner}
            ordinary = await session.call_tool(
                "use_notebook", {"notebook_name": "profile", "notebook_path": "profile.ipynb"}
            )
            assert not ordinary.isError
            assert "Successfully activate notebook 'profile'" in text(ordinary)
            result = await session.call_tool(
                "execute_cell", {"notebook_name": "profile", "cell_index": 0}
            )
            assert not result.isError, text(result)
            await wait_idle(info, token)
            healthy = await session.call_tool(
                "read_cell", {"notebook_name": "profile", "cell_index": 0}
            )
            assert not healthy.isError
            assert "c1-private-real-output" in text(healthy)
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert "_jupyter_live_document_selection_v1" not in tools
            async with create_client(info.url, token) as http:
                before = await http.get("/api/kernels")
                _ = before.raise_for_status()
                assert [
                    x.id for x in TypeAdapter(list[KernelInfo]).validate_json(before.content)
                ] == [info.kernel_id]
                body = await run_sync(_bind_body, info, project, "profile.ipynb")
                unopened = await run_sync(_bind_body, info, project, "unopened.ipynb")
                # No capability, unrelated capability, different generation,
                # different native kernel and unproved physical source/room.
                wrong_inode = body["inode"]
                assert isinstance(wrong_inode, int)
                denied: list[tuple[dict[str, JsonValue], dict[str, str]]] = [
                    (body, {}),
                    (body, {DOCUMENT_OWNER_HEADER: "A" * 43}),
                    ({**body, "generation": "unverified"}, headers),
                    ({**body, "kernel_id": str(uuid.uuid4())}, headers),
                    ({**body, "inode": wrong_inode + 1}, headers),
                    (unopened, headers),
                ]
                for packet, authorization in denied:
                    failure = await http.post(DOCUMENT_ROUTE, json=packet, headers=authorization)
                    assert failure.status_code == 409
                traversal = await http.post(
                    DOCUMENT_ROUTE, json={**body, "path": "../profile.ipynb"}, headers=headers
                )
                assert traversal.status_code == 409
                foreign_state = tmp_path / "foreign-owner"
                await anyio.Path(foreign_state).mkdir(mode=0o700)
                foreign = new_document_owner(foreign_state)
                try:
                    rejected = await http.post(
                        DOCUMENT_ROUTE,
                        json=body,
                        headers={DOCUMENT_OWNER_HEADER: foreign.capability},
                    )
                    assert rejected.status_code == 409
                finally:
                    revoke_document_owner(foreign_state, foreign)
                async with create_client(
                    info.url, "unrelated-fixture-credential"
                ) as unauthenticated:
                    rejected = await unauthenticated.post(
                        DOCUMENT_ROUTE, json=body, headers=headers
                    )
                    assert rejected.status_code == 403
                bound = await http.post(DOCUMENT_ROUTE, json=body, headers=headers)
                _ = bound.raise_for_status()
                proof = cast("dict[str, str]", bound.json())
                assert proof["path"] == "profile.ipynb"
                assert len(proof["handle"]) == 32
                request = {
                    "op": "read_cell",
                    "handle": proof["handle"],
                    "cell_index": 0,
                    "include_outputs": True,
                }
                # Actual HTTP parser must reject malformed metadata requests
                # without consuming the valid existing handle.
                invalid = (
                    f'{{"op":"read_cell","op":"revoke","handle":"{proof["handle"]}"}}'.encode(),
                    b" " * 20_000
                    + json.dumps({"op": "revoke", "handle": proof["handle"]}).encode(),
                )
                for raw in invalid:
                    rejected = await http.post(
                        DOCUMENT_ROUTE,
                        content=raw,
                        headers={**headers, "Content-Type": "application/json"},
                    )
                    assert rejected.status_code == 409
                read = await http.post(DOCUMENT_ROUTE, json=request, headers=headers)
                _ = read.raise_for_status()
                content = cast("dict[str, JsonValue]", read.json())["content"]
                assert isinstance(content, list)
                assert any(
                    isinstance(item, dict) and item.get("text") == "c1-private-real-output\n"
                    for item in content
                )
                # No public API consumer is required for this isolated adapter
                # proof. The old ordinary MCP route remains unchanged.
                after = await http.get("/api/kernels")
                _ = after.raise_for_status()
                assert [
                    x.id for x in TypeAdapter(list[KernelInfo]).validate_json(after.content)
                ] == [info.kernel_id]
                detached = await session.call_tool("detach_session", {})
                assert not detached.isError
                assert not await anyio.Path(owner_path).exists()
                stale = await http.post(DOCUMENT_ROUTE, json=request, headers=headers)
                assert stale.status_code == 409
                still_live = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = still_live.raise_for_status()
                assert KernelInfo.model_validate_json(still_live.content).id == info.kernel_id
                with capsys.disabled():
                    # diff-guard-ok: aggregate evidence only, no capability/content disclosure.
                    print(  # noqa: T201
                        "JUPYTER_PRIVATE_DOCUMENT_PROFILE",
                        "exact_owner=1",
                        "denied_cases=11",
                        "existing_room_read=1",
                        "stale_owner_rejected=1",
                        "new_kernels=0",
                    )
    finally:
        if info is not None:
            await stop_saved_session(Path(info.state_dir))


def _supported(_python: str) -> bool:
    return True


def _unsupported(_python: str) -> bool:
    return False


def _probe_timeout(_python: str) -> bool:
    message = "fixture optional metadata timeout"
    raise TimeoutError(message)


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["stop", "detach", "rotate"])
async def test_optional_owner_replacement_never_strands_actual_selected_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, action: str
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        state = Path(info.state_dir)
        write_session(state, info)
        runtime = SessionManager(root)
        assert await runtime.attach(state, root, env) == info
        old = runtime._document_owner  # pyright: ignore[reportPrivateUsage]
        assert old is not None
        calls: list[str] = []

        async def inert_stop(*_args: object, **_kwargs: object) -> None:
            calls.append("explicit stop")

        monkeypatch.setattr("jupyter_live_mcp.runtime.stop_saved_session", inert_stop)
        owner_path = state / DOCUMENT_OWNER_FILE
        _ = await anyio.Path(owner_path).rename(state / "former-owner")
        _ = await anyio.Path(owner_path).write_text("unrelated replacement", encoding="utf-8")
        foreign_inode = (await anyio.Path(owner_path).stat()).st_ino
        try:
            if action == "stop":
                await runtime.stop()
                assert calls == ["explicit stop"]
                assert not await anyio.Path(info.token_file).exists()
            elif action == "detach":
                await runtime.detach()
                assert not calls
                assert await anyio.Path(info.token_file).exists()
            else:
                runtime.revoke_document_capability(rotate=True)
                assert runtime.info == info
                assert not runtime.document_owner
                assert not calls
                await runtime.detach()
            assert old.descriptor is None
            assert runtime.info is None
            assert not runtime.document_owner
            assert (
                await anyio.Path(owner_path).read_text(encoding="utf-8") == "unrelated replacement"
            )
            assert (await anyio.Path(owner_path).stat()).st_ino == foreign_inode
            assert "original capability released, C1 disabled" in caplog.text
            acquired = SessionLease.acquire(state)
            acquired.close()
        finally:
            if runtime.info is not None:
                await runtime.detach()


@pytest.mark.anyio
@pytest.mark.parametrize("cause", ["probe_false", "probe_timeout", "foreign_record"])
async def test_optional_profile_attach_failure_retains_ordinary_verified_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    probe = {
        "probe_false": _unsupported,
        "probe_timeout": _probe_timeout,
        "foreign_record": _supported,
    }[cause]
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", probe)
    root = tmp_path / "state"
    with peer() as fixture:
        original, env = selected(root, fixture)
        info = original.model_copy(update={"document_profile": DOCUMENT_PROFILE})
        state = Path(info.state_dir)
        write_session(state, info)
        owner = state / DOCUMENT_OWNER_FILE
        _ = await anyio.Path(owner).write_text("unrelated fixture", encoding="utf-8")
        inode = (await anyio.Path(owner).stat()).st_ino
        runtime = SessionManager(root)
        try:
            assert await runtime.attach(state, root, env) == info
            assert not runtime.document_owner
            assert await runtime.tracked_context() == info
            with pytest.raises(RuntimeError, match="already controlled"):
                _ = SessionLease.acquire(state)
        finally:
            await runtime.detach()
        assert runtime.info is None
        assert await anyio.Path(owner).read_text(encoding="utf-8") == "unrelated fixture"
        assert (await anyio.Path(owner).stat()).st_ino == inode
        other = SessionLease.acquire(state)
        other.close()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["staging_failure", "missing_route", "ready_route"])
# diff-guard-ok: keep first-kernel causal sequence and optional fallback verification together.
async def test_optional_private_profile_setup_falls_back_before_first_kernel_only(  # noqa: PLR0915, C901
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.receipt_control_supported", _supported)
    monkeypatch.setattr("jupyter_live_mcp.runtime.document_profile_supported", _supported)
    project = tmp_path / "project"
    await anyio.Path(project).mkdir()
    runtime = SessionManager(tmp_path / "state")
    env = EnvironmentInfo(
        python=sys.executable,
        prefix=sys.prefix,
        version="3.12",
        name="fixture",
        missing_packages=(),
        ready=True,
    )
    kernel = str(uuid.uuid4())
    timeline: list[str] = []

    def activate(_env: EnvironmentInfo, _port: int) -> None:
        state = runtime._state  # pyright: ignore[reportPrivateUsage]
        assert state is not None
        config = (state / "config/jupyter_config.py").read_text(encoding="utf-8")
        managed = "jupyter_live_document_runtime_v1" in config
        assert ("c.YDocExtension.document_save_delay = 0.5" in config) is managed
        assert ("if 'document_save_delay' not in c.YDocExtension" in config) is managed
        timeline.append(
            "launch-profile" if "jupyter_live_document_runtime_v1" in config else "launch-legacy"
        )

    async def ready(_url: str) -> bool:
        return True

    async def terminate() -> None:
        timeline.append("terminate-before-kernel")

    def respond(request: httpx2.Request) -> httpx2.Response:
        p = request.url.path
        if p == DOCUMENT_ROUTE:
            timeline.append("private-ready-probe")
            assert request.method == "POST"
            assert DOCUMENT_OWNER_HEADER not in request.headers
            if case == "ready_route":
                return httpx2.Response(
                    409, json={"message": "Document continuity is unverified", "reason": None}
                )
            return httpx2.Response(404, json={"message": "not found"})
        if p == "/api/kernels":
            timeline.append("kernel-create")
            assert request.method == "POST"
        else:
            assert p == f"/api/kernels/{kernel}"
            assert request.method == "GET"
            timeline.append("kernel-verify")
        return httpx2.Response(
            200, json={"id": kernel, "name": "jupyter-live", "execution_state": "idle"}
        )

    def client(url: str, _token: str) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(base_url=url, transport=httpx2.MockTransport(respond))

    def stage_failure(_state: Path) -> None:
        message = "fixture optional staging failure"
        raise OSError(message)

    monkeypatch.setattr(runtime, "_launch", activate)
    monkeypatch.setattr(runtime, "_ready", ready)
    monkeypatch.setattr(runtime, "_terminate", terminate)
    monkeypatch.setattr("jupyter_live_mcp.runtime.create_client", client)
    if case == "staging_failure":
        monkeypatch.setattr("jupyter_live_mcp.runtime.install_document_sources", stage_failure)
    try:
        info = await runtime.start(project, env)
        owner = Path(info.state_dir) / DOCUMENT_OWNER_FILE
        if case == "staging_failure":
            assert timeline == ["launch-legacy", "kernel-create", "kernel-verify"]
        elif case == "missing_route":
            assert timeline == [
                "launch-profile",
                "private-ready-probe",
                "terminate-before-kernel",
                "launch-legacy",
                "kernel-create",
                "kernel-verify",
            ]
        else:
            assert timeline == [
                "launch-profile",
                "private-ready-probe",
                "kernel-create",
                "kernel-verify",
            ]
        assert (info.document_profile == DOCUMENT_PROFILE) is (case == "ready_route")
        assert owner.exists() is (case == "ready_route")
    finally:
        await runtime.stop()


class _CellJob:
    def __init__(self) -> None:
        self.started: asyncio.Event = asyncio.Event()
        self.executing: Event = Event()
        self.finish: Event = Event()
        self.job: asyncio.Task[object] | None = None
        self.runs: int = 0

    def execute_cell(self, index: int, kernel: object, /) -> object:
        assert kernel is self
        admit_cell_request()
        self.runs += 1
        self.executing.set()
        if not self.finish.wait(timeout=5):
            pytest.fail("Fixture worker was not released.")
        if index == 1:
            msg = "fixture cell failed"
            raise ValueError(msg)
        return "ok"

    def track(self, kernel: object, job: asyncio.Task[object]) -> None:
        assert kernel is self
        assert self.job is None
        self.job = job
        self.started.set()


@pytest.mark.anyio
@pytest.mark.parametrize("cancel", [False, True])
async def test_cell_wait_retains_one_running_job_after_cancellation_or_timeout(
    *,
    cancel: bool,
) -> None:
    cell = _CellJob()
    waiter = asyncio.create_task(wait_for_cell(cell, 0, cell, 5 if cancel else 1, track=cell.track))
    try:
        with anyio.fail_after(2):
            _ = await cell.started.wait()
            assert await run_sync(cell.executing.wait, 1)
            if cancel:
                _ = waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
            else:
                with pytest.raises(TimeoutError):
                    await waiter
            job = cell.job
            assert job is not None
            assert not job.done()
    finally:
        cell.finish.set()
    assert await job == "ok"
    assert cell.runs == 1


@pytest.mark.anyio
async def test_cell_wait_preserves_result_and_thread_failure() -> None:
    cell = _CellJob()
    cell.finish.set()
    await wait_for_cell(cell, 0, cell, track=cell.track)
    assert cell.job is not None
    assert cell.job.result() == "ok"
    assert cell.runs == 1

    other = _CellJob()
    other.finish.set()
    with pytest.raises(ValueError, match="fixture cell failed"):
        await wait_for_cell(other, 1, other, track=other.track)
    assert other.runs == 1
    refused = _CellJob()
    with pytest.raises(RuntimeError, match="expired before execution"):
        await wait_for_cell(refused, 0, refused, -1, track=refused.track)
    assert refused.job is None


class _StreamingJob(_CellJob):
    def __init__(self) -> None:
        super().__init__()
        self.interrupts: int = 0

    def __getitem__(self, index: int) -> dict[str, object]:
        return {"id": "original", "execution_state": "running", "outputs": ["stale"]}

    @override
    def execute_cell(self, index: int, kernel: object, /) -> dict[str, object]:
        _ = super().execute_cell(index, kernel)
        return {"outputs": ["correct", b"fixture-image"]}

    def interrupt(self) -> None:
        self.interrupts += 1
        self.finish.set()


@pytest.mark.anyio
async def test_stream_reports_only_the_current_execution_on_rerun() -> None:
    cell = _StreamingJob()
    cell.finish.set()
    stream = CellStream(cell.track, lambda value: value)
    events = await stream.run(cell, 0, cell, 3, 1)
    assert "stale" not in str(events)
    assert events[-2:] == ["correct", b"fixture-image"]
    assert "COMPLETED" in str(events)
    assert cell.runs == 1
    assert cell.interrupts == 0


@pytest.mark.anyio
async def test_stream_expiry_interrupts_once_and_keeps_the_worker_tracked() -> None:
    cell = _StreamingJob()
    # Test expiry during execution. The queued case below must never send an interrupt.
    waiter = asyncio.create_task(CellStream(cell.track, str).run(cell, 0, cell, 1, 1))
    try:
        with anyio.fail_after(2):
            _ = await cell.started.wait()
            assert await run_sync(cell.executing.wait, 1)
            events = await waiter
            assert "[Sent interrupt signal to kernel]" in events
            assert "TIMEOUT" in str(events)
            assert "COMPLETED" not in str(events)
            assert cell.interrupts == 1
    finally:
        cell.finish.set()
        assert cell.job is not None
        _ = await cell.job
    assert cell.runs == 1


def test_stream_matches_notebook_display_slots_without_transient_kernel_metadata() -> None:
    png = {"image/png": "fixture"}
    shown = {"output_type": "display_data", "metadata": {}, "data": png}
    raw = {**shown, "transient": {"display_id": "slot"}}
    changed = {**raw, "data": {"text/plain": "updated"}}
    assert _new_outputs([shown], [raw]) == []
    assert _new_outputs([shown], [{**shown, "transient": None}]) == []
    assert _new_outputs([shown], [raw, raw]) == [raw]
    assert _new_outputs([shown], [changed]) == [changed]
    assert _new_outputs([shown], [{**raw, "metadata": {"width": 2}}])


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_expired_cell_still_in_executor_queue_never_starts(*, stream: bool, cancel: bool) -> None:
    async def exercise(pool: ThreadPoolExecutor) -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(pool)
        occupied = asyncio.Event()
        release = Event()

        def hold_worker() -> None:
            _ = loop.call_soon_threadsafe(occupied.set)
            assert release.wait(timeout=5)

        blocker = loop.run_in_executor(pool, hold_worker)
        _ = await occupied.wait()
        cell = _StreamingJob()
        cell.finish.set()
        seconds = 2 if cancel else 0.05

        async def execute() -> None:
            if stream:
                events = await CellStream(cell.track, str).run(cell, 0, cell, seconds, 1)
                assert "expired before execution" in str(events)
            else:
                await wait_for_cell(cell, 0, cell, seconds, track=cell.track)

        waiter = asyncio.create_task(execute())
        try:
            _ = await cell.started.wait()
            await asyncio.sleep(0)
            if cancel:
                _ = waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
            elif stream:
                await waiter
            else:
                with pytest.raises(RuntimeError, match="expired before execution"):
                    await waiter
        finally:
            release.set()
            await blocker
        # A sentinel behind the original job proves that the queue actually drained.
        await loop.run_in_executor(pool, lambda: None)
        assert cell.runs == 0
        assert cell.interrupts == 0
        assert cell.job is not None
        assert cell.job.done()

    with ThreadPoolExecutor(max_workers=1) as pool:
        asyncio.run(exercise(pool))


@pytest.mark.anyio
@pytest.mark.parametrize("reading", [True, False])
@pytest.mark.parametrize("complete", [True, False])
async def test_failed_stream_sample_cannot_disable_timeout_or_final(
    *, reading: bool, complete: bool
) -> None:
    class Unreadable:
        def __deepcopy__(self, memo: object) -> object:
            if complete:
                cell.finish.set()
            message = "unavailable sample"
            raise RuntimeError(message)

    class LiveCell(_StreamingJob):
        @override
        def execute_cell(self, index: int, kernel: object, /) -> dict[str, object]:
            sample = Unreadable() if reading else "sample"
            _ = collect_cell_output(lambda _outputs, _message: {0}, [sample], {})
            return super().execute_cell(index, kernel)

    def unavailable(value: object) -> object:
        if value != "sample":
            return value
        if complete:
            cell.finish.set()
        message = "unavailable rendering"
        raise ValueError(message)

    cell = LiveCell()
    try:
        events = await CellStream(cell.track, unavailable).run(
            cell, 0, cell, 3 if complete else 1.25, 1
        )
        if complete:
            assert "COMPLETED" in str(events)
            assert "correct" in events
            assert cell.interrupts == 0
        else:
            assert "TIMEOUT" in str(events)
            assert cell.interrupts == 1
        assert "unavailable" not in str(events)
    finally:
        cell.finish.set()
        assert cell.job is not None
        _ = await cell.job
    assert cell.runs == 1


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
async def test_withdraw_during_kernel_client_lock_wait(*, stream: bool, cancel: bool) -> None:
    waiting = Event()
    release = Event()

    class Blocked(_StreamingJob):
        @override
        def execute_cell(self, index: int, kernel: object, /) -> dict[str, object]:
            waiting.set()
            assert release.wait(timeout=5)
            return super().execute_cell(index, kernel)

    cell = Blocked()
    cell.finish.set()

    async def execute() -> None:
        seconds = 4 if cancel else 1
        if stream:
            events = await CellStream(cell.track, str).run(cell, 0, cell, seconds, 1)
            assert "expired before execution" in str(events)
            assert "stale" not in str(events)
        else:
            await wait_for_cell(cell, 0, cell, seconds, track=cell.track)

    waiter = asyncio.create_task(execute())
    try:
        assert await run_sync(waiting.wait, 2)
        if cancel:
            _ = waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        elif stream:
            await waiter
        else:
            with pytest.raises(RuntimeError, match="expired before execution"):
                await waiter
        assert cell.job is not None
        assert not cell.job.done()
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="expired before execution"):
        _ = await cell.job
    assert cell.runs == 0
    assert cell.interrupts == 0


@pytest.mark.anyio
async def test_rejected_tracker_cannot_start_a_second_worker() -> None:
    def busy(_kernel: object, _job: asyncio.Task[object]) -> None:
        message = "still running"
        raise RuntimeError(message)

    cell = _StreamingJob()
    cell.finish.set()
    with pytest.raises(RuntimeError, match="still running"):
        await wait_for_cell(cell, 0, cell, track=busy)
    await asyncio.sleep(0)
    assert cell.runs == 0


@pytest.mark.anyio
async def test_failed_final_stream_rendering_keeps_prior_output_and_error() -> None:
    def render(value: object) -> str:
        if isinstance(value, bytes):
            message = "unreadable image"
            raise TypeError(message)
        return str(value)

    cell = _StreamingJob()
    cell.finish.set()
    events = await CellStream(cell.track, render).run(cell, 0, cell, 3, 1)
    assert events[-2:] == ["correct", "[ERROR: unreadable image]"]
    assert cell.runs == 1
    assert cell.interrupts == 0


@pytest.mark.parametrize(("flag", "number"), [(True, 1), (False, 0)])
def test_stream_detects_nested_boolean_and_numeric_display_changes(
    *, flag: bool, number: int
) -> None:
    def output(value: object) -> dict[str, object]:
        return {"data": {"application/json": [{"chosen": value}]}}

    prior, updated = output(flag), output(number)
    assert _new_outputs([prior], [updated])[0] is updated
    assert _new_outputs([updated], [prior])[0] is prior
    assert _new_outputs([updated], [output(float(number))]) == []


@pytest.mark.anyio
async def test_pending_execution_cannot_report_another_cells_progress() -> None:
    class Pending(_StreamingJob):
        @override
        def execute_cell(self, index: int, kernel: object, /) -> dict[str, object]:
            assert self.finish.wait(timeout=5)
            return super().execute_cell(index, kernel)

    cell = Pending()
    try:
        events = await CellStream(cell.track, str).run(cell, 0, cell, 2, 1)
        assert "expired before execution" in str(events)
        assert "stale" not in str(events)
        assert "1 outputs so far" not in str(events)
    finally:
        cell.finish.set()
        assert cell.job is not None
        with pytest.raises(RuntimeError, match="expired before execution"):
            _ = await cell.job
    assert cell.runs == cell.interrupts == 0
