# Copyright (c) 2026 jlee-ax
"""Test the actual tracked contract with real SQLite, loopback and session ownership."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast, final

import anyio
import httpx2
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel

# diff-guard-ok: pytest prepends this non-package test directory; actual collection verified.
from test_continuity_integration import (  # pyright: ignore[reportImplicitRelativeImport]
    TrackedFixture,
    child_alive,
    child_processes,
    create_work_session,
    current_daemon_resources,
    params_for,
    stop_controller_daemon_if_idle,
    text,
    tracked_fixture,
    wait_idle,
)
from typing_extensions import override

from jupyter_live_mcp.backend import BackendConnection
from jupyter_live_mcp.controller import Controller, management_tools
from jupyter_live_mcp.daemon_control import daemon_home, owner_busy, read_endpoint
from jupyter_live_mcp.environment_models import EnvironmentInfo
from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.execution_ledger import (
    ExecutionIntent,
    ExecutionLedger,
    ExecutionRecord,
    TerminalReceipt,
)
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.kernel_identity import (
    _PROBE,  # pyright: ignore[reportPrivateUsage]
    RECEIPT_CONTROL_ARGS,
    RECEIPT_CONTROL_PROFILE,
    kernel_generation,
    native_generation_probe,
    receipt_control_supported,
    receipt_generation,
)
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import KernelInfo, SessionInfo, SessionRuntimeError
from jupyter_live_mcp.saved_sessions import stop_saved_session
from jupyter_live_mcp.session_registry import SessionLease, write_session
from jupyter_live_mcp.tracked_execution import (
    QueueClient,
    _environment_matches,  # pyright: ignore[reportPrivateUsage]
)

if TYPE_CHECKING:
    from collections.abc import Generator

    from pydantic import JsonValue

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="Tracked receipt storage requires POSIX-private state"
)
TOKEN = "Y" * 43
GEN = "fixture-kernel-generation"
ENV = "f" * 64


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Peer:
    def __init__(self) -> None:
        self.kernel: str = str(uuid.uuid4())
        self.url: str = ""
        self.effects: dict[str, int] = {}
        self.queued: dict[str, str] = {}
        self.progress: dict[str, str] = {}
        self.posts: int = 0
        self.gets: int = 0

    @property
    def base(self) -> str:
        return f"/api/kernels/{self.kernel}"


@contextmanager
# diff-guard-ok: independent malformed-response branches in this test-only loopback fixture.
def peer() -> Generator[Peer]:  # noqa: C901 - explicit adversarial response fixture cases.
    fixture = Peer()

    @final
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status: HTTPStatus, value: JsonValue, location: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            _ = self.wfile.write(json.dumps(value).encode("utf-8"))

        def do_POST(self) -> None:
            assert self.headers.get("Authorization") == f"token {TOKEN}"
            assert self.path == fixture.base + "/execute"
            value = cast(
                "dict[str, str]", json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            )
            assert set(value) == {"code"}
            code = value["code"]
            fixture.posts += 1
            fixture.effects[code] = fixture.effects.get(code, 0) + 1
            uid = str(uuid.uuid4())
            fixture.queued[uid] = code
            if code == "lost ack source":
                self.close_connection = True
                return
            location = f"{fixture.base}/requests/{uid}"
            self.reply(
                HTTPStatus.ACCEPTED,
                {
                    "request_id": uid,
                    "kernel_id": fixture.kernel,
                    "request_url": location,
                    "cell_id": None,
                    "document_path": None,
                    "pending": True,
                    "request_status": "queued",
                    "outputs": "[]",
                },
                location + ("wrong" if code == "wrong uid source" else ""),
            )

        def terminal(self, uid: str) -> tuple[str, dict[str, JsonValue]] | None:
            code = fixture.queued.get(uid)
            if code is None:
                self.reply(HTTPStatus.NOT_FOUND, {})
                return None
            context: dict[str, JsonValue] = {
                "request_id": uid,
                "kernel_id": fixture.kernel,
                "request_url": f"{fixture.base}/requests/{uid}",
                "cell_id": None,
                "document_path": None,
                "pending": False,
                "request_status": "complete",
            }
            progress = fixture.progress.get(uid)
            if progress == "running":
                self.reply(
                    HTTPStatus.ACCEPTED,
                    {**context, "pending": True, "request_status": "running", "outputs": "[]"},
                )
                return None
            if progress == "input":
                self.reply(
                    HTTPStatus.MULTIPLE_CHOICES,
                    {
                        **context,
                        "pending": True,
                        "request_status": "input",
                        "input_request": {"prompt": "private fixture prompt", "password": True},
                        "parent_header": {"msg_id": "fixture"},
                    },
                    fixture.base + "/input",
                )
                return None
            _ = fixture.queued.pop(uid)
            return code, context

        def do_GET(self) -> None:
            assert self.headers.get("Authorization") == f"token {TOKEN}"
            fixture.gets += 1
            uid = self.path.rsplit("/", 1)[-1]
            answer = self.terminal(uid)
            if answer is None:
                return
            code, context = answer
            if code == "lost terminal source":
                self.close_connection = True
                return
            if code == "slow terminal source":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                try:
                    for byte in json.dumps({**context, "status": "ok", "outputs": "[]"}).encode():
                        _ = self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.03)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if code == "error source":
                self.reply(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {**context, "error": "unretained diagnostic fixture"},
                )
                return
            if code == "missing outputs source":
                self.reply(HTTPStatus.OK, {**context, "status": "ok"})
                return
            if code == "inconsistent status source":
                self.reply(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {**context, "status": "ok", "outputs": "[]"}
                )
                return
            if code == "wrong terminal uid source":
                context["request_id"] = str(uuid.uuid4())
            self.reply(
                HTTPStatus.OK,
                {
                    **context,
                    "status": "ok",
                    "outputs": json.dumps(
                        [
                            {
                                "output_type": "stream",
                                "name": "stdout",
                                "text": "bounded fixture output",
                            },
                        ]
                    ),
                },
            )

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fixture.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fixture
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()


def selected(root: Path, fixture: Peer) -> tuple[SessionInfo, EnvironmentInfo]:
    root.mkdir(mode=0o700)
    state = root / "session-fixture"
    state.mkdir(mode=0o700)
    token = state / "token"
    _ = token.write_text(TOKEN, encoding="utf-8")
    token.chmod(0o600)
    info = SessionInfo(
        project=str(root),
        python=sys.executable,
        prefix=sys.prefix,
        url=fixture.url,
        token_file=str(token),
        kernel_id=fixture.kernel,
        kernel_name="jupyter-live",
        state_dir=str(state),
        registry_version=2,
        kernel_generation=GEN,
        environment_fingerprint=ENV,
    )
    write_session(state, info)
    env = EnvironmentInfo(
        python=info.python,
        prefix=info.prefix,
        version="3.12",
        name="fixture",
        missing_packages=(),
        ready=True,
        fingerprint=ENV,
    )
    return info, env


async def fake_generation(
    info: SessionInfo, token: str, *, starting: bool = False, observer: object = None
) -> str:
    _ = observer
    assert info.kernel_generation == GEN
    assert token == TOKEN
    assert not starting
    return GEN


def fake_environment_matches(info: SessionInfo) -> None:
    assert info.environment_fingerprint == ENV


def record(response: object) -> ExecutionRecord:
    assert isinstance(response, CallToolResult)
    assert not response.isError
    first = response.content[0]
    assert isinstance(first, TextContent)
    return ExecutionRecord.model_validate_json(first.text)


@pytest.mark.anyio
async def test_actual_controller_receipt_lifecycle_duplicate_and_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        async with anyio.create_task_group() as tasks:
            controller = Controller(BackendConnection(tasks), runtime)
            op = str(uuid.uuid4())
            with pytest.raises(SessionRuntimeError, match="Start or attach"):
                _ = await controller.call(
                    "submit_tracked_code", {"operation_id": op, "code": "private fixture source"}
                )
            assert await runtime.attach(Path(info.state_dir), root, env) == info
            args: dict[str, JsonValue] = {"operation_id": op, "code": "private fixture source"}
            first = record(await controller.call("submit_tracked_code", args))
            assert first.state == "SUBMITTED"
            assert first.uid is not None

            async def duplicate() -> None:
                assert record(await controller.call("submit_tracked_code", args)) == first

            async with anyio.create_task_group() as contenders:
                for _ in range(4):
                    _ = contenders.start_soon(duplicate)
            assert fixture.posts == 1
            with pytest.raises(SessionRuntimeError, match="different source"):
                _ = await controller.call(
                    "submit_tracked_code", {"operation_id": op, "code": "changed source"}
                )
            await runtime.detach()
            assert (
                record(
                    await controller.call(
                        "read_execution_receipt", {"state_dir": info.state_dir, "operation_id": op}
                    )
                )
                == first
            )
            assert fixture.gets == 0
            with pytest.raises(SessionRuntimeError, match="Start or attach"):
                _ = await controller.call("reconcile_execution", {"operation_id": op})
            assert await runtime.attach(Path(info.state_dir), root, env) == info
            observed = record(await controller.call("reconcile_execution", {"operation_id": op}))
            assert observed.state == "OBSERVED"
            assert observed.receipt is not None
            assert observed.receipt.status == "ok"
            assert observed.receipt.outputs is not None
            assert observed.receipt.outputs[0]["text"] == "bounded fixture output"
            assert (
                record(await controller.call("reconcile_execution", {"operation_id": op}))
                == observed
            )
            assert fixture.posts == fixture.gets == 1
            await runtime.detach()
            await anyio.Path(info.token_file).unlink()
            assert (
                record(
                    await controller.call(
                        "read_execution_receipt", {"state_dir": info.state_dir, "operation_id": op}
                    )
                )
                == observed
            )
            ledger = Path(info.state_dir) / "tracked-executions.sqlite"
            assert b"private fixture source" not in ledger.read_bytes()
            assert TOKEN.encode() not in ledger.read_bytes()
            summary = await controller.call(
                "list_execution_receipts", {"state_dir": info.state_dir}
            )
            assert "bounded fixture output" not in str(summary.content)
            assert "OBSERVED" in str(summary.content)
            assert fixture.posts == fixture.gets == 1


async def _deny_saved_selection(
    controller: Controller,
    runtime: SessionManager,
    state: Path,
    args: dict[str, JsonValue],
    wrong: Path,
) -> None:
    """Do not admit own/competing leases or mismatched paths."""
    with pytest.raises(SessionRuntimeError, match="Detach"):
        _ = await controller.call("reconcile_saved_execution", args)
    await runtime.detach()
    lease = SessionLease.acquire(state)
    try:
        with pytest.raises(SessionRuntimeError, match="already controlled"):
            _ = await controller.call("reconcile_saved_execution", args)
    finally:
        lease.close()
    await anyio.Path(wrong).mkdir()
    with pytest.raises(SessionRuntimeError, match="provenance"):
        _ = await controller.call("reconcile_saved_execution", {**args, "project": str(wrong)})
    with pytest.raises(SessionRuntimeError, match="provenance"):
        _ = await controller.call(
            "reconcile_saved_execution", {**args, "python_path": "/unselected/python"}
        )


async def _observe_saved_progress_and_terminal(
    controller: Controller, fixture: Peer, info: SessionInfo, uid: str, args: dict[str, JsonValue]
) -> None:
    state = Path(info.state_dir)
    for progress, expected in (("running", "SUBMITTED"), ("input", "NEEDS_INPUT")):
        fixture.progress[uid] = progress
        observed = record(await controller.call("reconcile_saved_execution", args))
        assert observed.state == expected
        assert observed.uid == uid
        assert observed.receipt is None
        assert uid in fixture.queued
        assert controller.runtime.info is None
        assert not controller.backend.tools
        lease = SessionLease.acquire(state)
        lease.close()
    del fixture.progress[uid]
    final = record(await controller.call("reconcile_saved_execution", args))
    assert final.state == "OBSERVED"
    assert final.uid == uid
    assert final.receipt is not None
    assert final.receipt.outputs is not None
    assert final.receipt.outputs[0]["text"] == "bounded fixture output"
    assert record(await controller.call("reconcile_saved_execution", args)) == final
    assert fixture.posts == 1
    assert fixture.gets == 3
    assert controller.runtime.info is None
    assert not controller.backend.tools
    assert (state / "token").read_text(encoding="utf-8") == TOKEN
    assert b"private fixture prompt" not in (state / "tracked-executions.sqlite").read_bytes()
    lease = SessionLease.acquire(state)
    lease.close()


@pytest.mark.anyio
async def test_saved_receipt_observer_exact_uid_and_exclusive_transient_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        state = Path(info.state_dir)
        runtime = SessionManager(root)
        inspections: list[Path] = []
        probes: list[str] = []
        replacement = False

        def inspect(python: Path) -> EnvironmentInfo:
            inspections.append(python)
            assert python == Path(info.python)
            return env

        async def observe(saved: SessionInfo, token: str) -> str:
            assert saved == info
            assert token == TOKEN
            # The observer must own the real OS-backed lease at each probe.
            with pytest.raises(SessionRuntimeError, match="already controlled"):
                _ = SessionLease.acquire(state)
            probes.append(saved.kernel_id)
            return "replacement" if replacement else GEN

        monkeypatch.setattr("jupyter_live_mcp.runtime.inspect_environment", inspect)
        monkeypatch.setattr("jupyter_live_mcp.tracked_execution.receipt_generation", observe)
        assert await runtime.attach(state, root, env) == info
        async with anyio.create_task_group() as tasks:
            controller = Controller(BackendConnection(tasks), runtime)
            op = str(uuid.uuid4())
            args: dict[str, JsonValue] = {
                "operation_id": op,
                "state_dir": info.state_dir,
                "project": info.project,
                "python_path": info.python,
            }
            submitted = record(
                await controller.call(
                    "submit_tracked_code", {"operation_id": op, "code": "busy fixture source"}
                )
            )
            uid = submitted.uid
            assert uid is not None
            await _deny_saved_selection(
                controller, runtime, state, args, tmp_path / "other-project"
            )
            assert not inspections
            assert not probes
            assert fixture.gets == 0
            replacement = True
            with pytest.raises(SessionRuntimeError, match="generation changed"):
                _ = await controller.call("reconcile_saved_execution", args)
            assert fixture.gets == 0
            replacement = False
            await _observe_saved_progress_and_terminal(controller, fixture, info, uid, args)
            assert probes == [info.kernel_id] * 7


@pytest.mark.anyio
@pytest.mark.parametrize("progress", ["running", "input", None])
async def test_saved_observer_rejects_replaced_generation_after_any_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, progress: str | None
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)

        def inspect(python: Path) -> EnvironmentInfo:
            assert python == Path(info.python)
            return env

        monkeypatch.setattr("jupyter_live_mcp.runtime.inspect_environment", inspect)
        probes = 0

        async def observe(saved: SessionInfo, token: str) -> str:
            nonlocal probes
            assert saved == info
            assert token == TOKEN
            probes += 1
            return GEN if probes == 1 else "replacement"

        monkeypatch.setattr("jupyter_live_mcp.tracked_execution.receipt_generation", observe)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        async with anyio.create_task_group() as tasks:
            controller = Controller(BackendConnection(tasks), runtime)
            op = str(uuid.uuid4())
            sent = record(
                await controller.call(
                    "submit_tracked_code", {"operation_id": op, "code": "one fixture source"}
                )
            )
            assert sent.uid is not None
            if progress is not None:
                fixture.progress[sent.uid] = progress
            await runtime.detach()
            args: dict[str, JsonValue] = {
                "operation_id": op,
                "state_dir": info.state_dir,
                "project": info.project,
                "python_path": info.python,
            }
            unknown = record(await controller.call("reconcile_saved_execution", args))
            assert unknown.state == "UNKNOWN"
            assert unknown.receipt is None
            assert unknown.reason == "generation_unverified_after_observation"
            assert unknown.uid == sent.uid
            assert record(await controller.call("reconcile_saved_execution", args)) == unknown
            assert fixture.posts == fixture.gets == 1
            assert probes == 2
            assert runtime.info is None
            assert not controller.backend.tools
            lease = SessionLease.acquire(Path(info.state_dir))
            lease.close()


@pytest.mark.anyio
async def test_ambiguity_and_inconsistent_replies_never_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        try:
            async with anyio.create_task_group() as tasks:
                controller = Controller(BackendConnection(tasks), runtime)
                for code in (
                    "lost ack source",
                    "wrong uid source",
                    "lost terminal source",
                    "missing outputs source",
                    "inconsistent status source",
                    "wrong terminal uid source",
                    "error source",
                ):
                    op = str(uuid.uuid4())
                    args: dict[str, JsonValue] = {"operation_id": op, "code": code}
                    sent = record(await controller.call("submit_tracked_code", args))
                    if code in {"lost ack source", "wrong uid source"}:
                        assert sent.state == "UNKNOWN"
                        assert sent.uid is None
                    else:
                        assert sent.state == "SUBMITTED"
                        assert sent.uid is not None
                    final = record(
                        await controller.call("reconcile_execution", {"operation_id": op})
                    )
                    if code == "error source":
                        assert final.state == "OBSERVED"
                        assert final.receipt is not None
                        assert final.receipt.kind == "upstream_error"
                        assert final.receipt.outputs is None
                        assert final.receipt.output_sha256 is None
                    else:
                        assert final.state == "UNKNOWN"
                        assert final.receipt is None
                    assert record(await controller.call("submit_tracked_code", args)) == final
                    assert fixture.effects[code] == 1
                assert fixture.posts == 7
                assert (
                    b"unretained diagnostic fixture"
                    not in (Path(info.state_dir) / "tracked-executions.sqlite").read_bytes()
                )
        finally:
            await runtime.detach()


def test_fail_closed_schema_and_private_file(tmp_path: Path) -> None:
    root = tmp_path / "state"
    fixture = Peer()
    info, _ = selected(root, fixture)
    state = Path(info.state_dir)
    ledger = ExecutionLedger(state)
    descriptor = os.open(ledger.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    with sqlite3.connect(ledger.path) as connection:
        _ = connection.execute("CREATE TABLE other (x)")
    intent = ExecutionIntent.create(str(uuid.uuid4()), "fixture", info, "a" * 64)
    with pytest.raises(SessionRuntimeError, match="unsupported schema"):
        _ = ledger.claim_dispatch(intent)
    ledger.path.unlink()
    nonce = ledger.claim_dispatch(intent)
    assert nonce
    assert ledger.recover_dispatch(intent.id).state == "UNKNOWN"
    assert ledger.claim_dispatch(intent) is None
    copied = tmp_path / "other.sqlite"
    _ = ledger.path.rename(copied)
    ledger.path.symlink_to(copied)
    with pytest.raises(SessionRuntimeError, match="private regular"):
        _ = ledger.read(intent.id)


def test_bounded_output_and_tool_permissions() -> None:
    receipt = TerminalReceipt.build("ok", [{"output_type": "stream", "text": "x" * 300000}])
    assert receipt.storage_truncated
    assert receipt.outputs is None
    assert receipt.output_sha256 is not None
    tools = {tool.name: tool for tool in management_tools()}
    for name in ("read_execution_receipt", "list_execution_receipts"):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.readOnlyHint is True
    for name in (
        "submit_tracked_code",
        "reconcile_execution",
        "reconcile_saved_execution",
        "recover_receipt_storage",
    ):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.readOnlyHint is False


@pytest.mark.anyio
async def test_live_receipt_postprobe_mismatch_and_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
    )
    replacement = False

    async def generation(
        info: SessionInfo, token: str, *, starting: bool = False, observer: object = None
    ) -> str:
        _ = await fake_generation(info, token, starting=starting, observer=observer)
        return "replacement" if replacement else GEN

    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", generation)
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info
        try:
            async with anyio.create_task_group() as tasks:
                controller = Controller(BackendConnection(tasks), runtime)
                op = str(uuid.uuid4())
                submitted = record(
                    await controller.call(
                        "submit_tracked_code", {"operation_id": op, "code": "slow terminal source"}
                    )
                )
                assert submitted.state == "SUBMITTED"
                monkeypatch.setattr("jupyter_live_mcp.tracked_execution.REQUEST_DEADLINE", 0.4)
                start = time.monotonic()
                unknown = record(await controller.call("reconcile_execution", {"operation_id": op}))
                # gstack-timing-ok: cumulative deadline against a live trickle, with wide headroom.
                assert time.monotonic() - start < 2.5
                assert unknown.state == "UNKNOWN"
                assert unknown.reason == "observation_interrupted"
                assert fixture.effects["slow terminal source"] == 1
                monkeypatch.setattr("jupyter_live_mcp.tracked_execution.REQUEST_DEADLINE", 5.0)
                ended = record(await controller.call("reconcile_execution", {"operation_id": op}))
                assert ended.reason == "uid_absent_or_consumed"
                start_gets = fixture.gets
                assert (
                    record(await controller.call("reconcile_execution", {"operation_id": op}))
                    == ended
                )
                assert fixture.gets == start_gets
                second = str(uuid.uuid4())
                _ = record(
                    await controller.call(
                        "submit_tracked_code",
                        {"operation_id": second, "code": "replacement source"},
                    )
                )
                original = QueueClient.observe

                async def changed(
                    client: QueueClient, uid: str
                ) -> tuple[
                    Literal["SUBMITTED", "NEEDS_INPUT", "UNKNOWN", "OBSERVED"],
                    TerminalReceipt | None,
                    str | None,
                ]:
                    nonlocal replacement
                    result = await original(client, uid)
                    replacement = True
                    return result

                monkeypatch.setattr(QueueClient, "observe", changed)
                row = record(await controller.call("reconcile_execution", {"operation_id": second}))
                assert row.state == "UNKNOWN"
                assert row.reason == "generation_unverified_after_observation"
                assert row.receipt is None
                assert fixture.effects["replacement source"] == 1
                assert (
                    record(
                        await controller.call(
                            "submit_tracked_code",
                            {"operation_id": second, "code": "replacement source"},
                        )
                    )
                    == row
                )
                assert fixture.posts == 2
        finally:
            await runtime.detach()


@pytest.mark.anyio
async def test_capacity_and_unverified_environment_block_before_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", fake_generation)
    root = tmp_path / "state"
    with peer() as fixture:
        info, env = selected(root, fixture)
        runtime = SessionManager(root)
        assert await runtime.attach(Path(info.state_dir), root, env) == info

        def reject(_info: SessionInfo) -> None:
            message = "unverified environment fixture"
            raise SessionRuntimeError(message)

        monkeypatch.setattr("jupyter_live_mcp.tracked_execution._environment_matches", reject)
        try:
            async with anyio.create_task_group() as tasks:
                controller = Controller(BackendConnection(tasks), runtime)
                blocked = str(uuid.uuid4())
                with pytest.raises(SessionRuntimeError, match="unverified environment"):
                    _ = await controller.call(
                        "submit_tracked_code", {"operation_id": blocked, "code": "fixture"}
                    )
                assert fixture.posts == 0
                assert not (Path(info.state_dir) / "tracked-executions.sqlite").exists()
                monkeypatch.setattr(
                    "jupyter_live_mcp.tracked_execution._environment_matches",
                    fake_environment_matches,
                )
                monkeypatch.setattr("jupyter_live_mcp.execution_ledger.MAX_OPERATIONS", 1)
                initial = record(
                    await controller.call(
                        "submit_tracked_code", {"operation_id": blocked, "code": "fixture"}
                    )
                )
                assert initial.state == "SUBMITTED"
                with pytest.raises(SessionRuntimeError, match="capacity reached"):
                    _ = await controller.call(
                        "submit_tracked_code",
                        {"operation_id": str(uuid.uuid4()), "code": "second fixture"},
                    )
                assert fixture.posts == 1
        finally:
            await runtime.detach()


_PROCESS_CLAIM = """
import json, sys, time
from pathlib import Path
from jupyter_live_mcp.execution_ledger import ExecutionIntent, ExecutionLedger
from jupyter_live_mcp.runtime_models import SessionInfo
from jupyter_live_mcp.session_registry import SessionLease
config = json.load(sys.stdin)
info = SessionInfo.model_validate(config['info'])
root = Path(info.state_dir)
lease = SessionLease.acquire(root)
ledger = ExecutionLedger(root)
intent = ExecutionIntent.create(config['op'], 'fixture', info, 'a' * 64)
assert ledger.claim_dispatch(intent) is not None
print('DURABLE', flush=True)
time.sleep(30)
lease.close()
"""


@pytest.mark.skipif(os.name != "posix", reason="Actual process-death fixture uses SIGKILL")
def test_actual_product_ledger_and_lease_after_process_death(tmp_path: Path) -> None:
    fixture = Peer()
    root = tmp_path / "state"
    info, _ = selected(root, fixture)
    state = Path(info.state_dir)
    op = str(uuid.uuid4())
    # diff-guard-ok: fixed test-child source and test interpreter; no externally supplied argv.
    process: subprocess.Popen[str] = subprocess.Popen(  # noqa: S603 - fixed fixture source.
        [sys.executable, "-c", _PROCESS_CLAIM],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        _ = process.stdin.write(json.dumps({"info": info.model_dump(mode="json"), "op": op}))
        process.stdin.close()
        ready, _, _ = select.select([process.stdout], [], [], 10)
        assert ready
        assert cast("str", process.stdout.readline()).strip() == "DURABLE"
        with pytest.raises(SessionRuntimeError, match="already controlled"):
            SessionLease.acquire(state).close()
        ledger = ExecutionLedger(state)
        assert ledger.read(op).state == "DISPATCHING"
        process.kill()
        assert process.wait(timeout=5) == -signal.SIGKILL
        next_owner = SessionLease.acquire(state)
        try:
            row = ledger.recover_dispatch(op)
            assert row.state == "UNKNOWN"
            assert row.uid is None
            same = ExecutionIntent.create(op, "fixture", info, "a" * 64)
            assert ledger.claim_dispatch(same) is None
            assert ledger.read(op) == row
        finally:
            next_owner.close()
    finally:
        if process.poll() is None:
            process.kill()
            _ = process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()


def test_real_commit_busy_and_corrupt_receipt_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = Peer()
    info, _ = selected(tmp_path / "state", fixture)
    ledger = ExecutionLedger(Path(info.state_dir))
    first = ExecutionIntent.create(str(uuid.uuid4()), "fixture", info, "a" * 64)
    nonce = ledger.claim_dispatch(first)
    assert nonce
    uid = str(uuid.uuid4())
    _ = ledger.bind_uid(first.id, nonce, uid)
    observe_nonce = ledger.claim_observation(
        first.id, first.kernel, first.generation, first.environment, first.scope
    )
    assert observe_nonce
    final = ledger.finish_observation(
        first.id,
        observe_nonce,
        "OBSERVED",
        receipt=TerminalReceipt.build("ok", [{"output_type": "stream", "text": "fixture"}]),
    )
    second = ExecutionIntent.create(str(uuid.uuid4()), "second fixture", info, "a" * 64)
    original = sqlite3.connect
    blocker = original(ledger.path, isolation_level=None)
    _ = blocker.execute("BEGIN")
    _ = blocker.execute("SELECT * FROM op").fetchall()

    def brief_connect(database: str | Path, **kwargs: object) -> sqlite3.Connection:
        uri = bool(kwargs.get("uri", False))
        return original(database, isolation_level=None, timeout=0.025, uri=uri)

    monkeypatch.setattr("jupyter_live_mcp.execution_ledger.sqlite3.connect", brief_connect)
    try:
        with pytest.raises(SessionRuntimeError, match="unavailable or damaged"):
            _ = ledger.claim_dispatch(second)
    finally:
        blocker.close()
    assert ledger.existing(second) is None
    assert ledger.read(first.id) == final
    connection = original(ledger.path)
    try:
        # A logically corrupt terminal record must not be treated as valid evidence.
        _ = connection.execute("UPDATE op SET terminal_status='error' WHERE id=?", (first.id,))
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SessionRuntimeError, match="disagree"):
        _ = ledger.read(first.id)


_HOT_JOURNAL_CHILD = """
import json, sqlite3, sys, time
from pathlib import Path
from jupyter_live_mcp.session_registry import SessionLease
config = json.load(sys.stdin)
path = Path(config['path'])
lease = SessionLease.acquire(path.parent)
connection = sqlite3.connect(path, isolation_level=None)
connection.execute('PRAGMA journal_mode=DELETE')
connection.execute('PRAGMA synchronous=EXTRA')
connection.execute('PRAGMA cache_size=1')
connection.execute('PRAGMA cache_spill=ON')
connection.execute('BEGIN IMMEDIATE')
connection.execute('UPDATE op SET receipt=? WHERE id=?', ('x' * 245000, config['id']))
# Dirty pages spill before COMMIT, making an actual rollback journal hot.
print('WRITING', flush=True)
time.sleep(30)
connection.execute('ROLLBACK')
connection.close()
lease.close()
"""


def start_hot_journal_child(path: Path, op: str) -> subprocess.Popen[str]:
    # diff-guard-ok: isolated fixed rollback-journal fault fixture; no shell or external argv.
    process: subprocess.Popen[str] = subprocess.Popen(  # noqa: S603 - exact local fixture source.
        [sys.executable, "-c", _HOT_JOURNAL_CHILD],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        _ = process.stdin.write(json.dumps({"path": str(path), "id": op}))
        process.stdin.close()
        ready, _, _ = select.select([process.stdout], [], [], 10)
        assert ready
        assert cast("str", process.stdout.readline()).strip() == "WRITING"
    except BaseException:
        process.kill()
        _ = process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()
        raise
    return process


@pytest.mark.anyio
async def test_actual_hot_rollback_journal_recovery_without_token(tmp_path: Path) -> None:
    info, _ = selected(tmp_path / "state", Peer())
    state = Path(info.state_dir)
    ledger = ExecutionLedger(state)
    op = str(uuid.uuid4())
    intent = ExecutionIntent.create(op, "fixture", info, "a" * 64)
    nonce = ledger.claim_dispatch(intent)
    assert nonce
    _ = ledger.bind_uid(op, nonce, str(uuid.uuid4()))
    claim = ledger.claim_observation(
        op, intent.kernel, intent.generation, intent.environment, intent.scope
    )
    assert claim
    # Enough committed data to force actual dirty-page spill during the interrupted write.
    original = ledger.finish_observation(
        op,
        claim,
        "OBSERVED",
        receipt=TerminalReceipt.build("ok", [{"output_type": "stream", "text": "a" * 200000}]),
    )
    process = await run_sync(start_hot_journal_child, ledger.path, op)
    try:
        journal = ledger.path.with_name(ledger.path.name + "-journal")
        assert journal.stat().st_size > 512
        # This is a real synchronized rollback journal, not just a synthetic sidecar.
        assert journal.read_bytes()[:8] == bytes.fromhex("d9d505f920a163d7")
        runtime = SessionManager(state.parent)
        async with anyio.create_task_group() as tasks:
            controller = Controller(BackendConnection(tasks), runtime)
            args: dict[str, JsonValue] = {"state_dir": str(state)}
            with pytest.raises(SessionRuntimeError, match="already controlled"):
                _ = await controller.call("recover_receipt_storage", args)
            process.kill()
            assert process.wait(timeout=5) == -signal.SIGKILL
            await anyio.Path(info.token_file).unlink()
            with pytest.raises(SessionRuntimeError, match="unavailable or damaged"):
                _ = await controller.call(
                    "read_execution_receipt", {"state_dir": str(state), "operation_id": op}
                )
            recovered = await controller.call("recover_receipt_storage", args)
            assert not recovered.isError
            assert "storage_recovered" in str(recovered.content)
            assert not await anyio.Path(journal).exists()
            actual = record(
                await controller.call(
                    "read_execution_receipt", {"state_dir": str(state), "operation_id": op}
                )
            )
            assert actual == original
    finally:
        if process.poll() is None:
            process.kill()
            _ = process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        (200, "idle", False, True, True, True),
        (200, "busy", False, True, True, True),
        (200, "idle", False, False, False, False),
        (200, "busy", False, False, False, None),
        (200, "busy", False, True, False, None),
        (200, "starting", False, True, True, None),
        (200, "dead", False, True, True, None),
        (200, "busy", True, True, True, None),
        (403, "busy", False, True, True, None),
        (404, "busy", False, True, True, None),
    ],
)
async def test_receipt_probe_is_capability_bound_and_requires_exact_rest_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[int, str, bool, bool, bool, bool | None],
) -> None:
    status, state, wrong, capable, matching, channel = case
    record, _ = selected(tmp_path / "native-state", Peer())
    record = record.model_copy(
        update={
            "url": "http://127.0.0.1:12345",
            "receipt_control_profile": RECEIPT_CONTROL_PROFILE if capable else None,
        }
    )
    used: list[bool] = []

    def client(url: str, token: str) -> httpx2.AsyncClient:
        assert token == "a" * 43

        def respond(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == f"/api/kernels/{record.kernel_id}"
            return httpx2.Response(
                status,
                json={
                    "id": "wrong" if wrong else record.kernel_id,
                    "name": record.kernel_name,
                    "execution_state": state,
                },
            )

        return httpx2.AsyncClient(base_url=url, transport=httpx2.MockTransport(respond))

    def probe(saved: SessionInfo, token: str, *, control: bool = False) -> str:
        assert saved == record
        assert token == "a" * 43
        used.append(control)
        return "same-generation"

    def supported(python: str) -> bool:
        assert python == record.python
        return matching

    monkeypatch.setattr("jupyter_live_mcp.kernel_identity.create_client", client)
    monkeypatch.setattr("jupyter_live_mcp.kernel_identity.native_generation_probe", probe)
    monkeypatch.setattr("jupyter_live_mcp.kernel_identity.receipt_control_supported", supported)
    if channel is not None:
        assert await receipt_generation(record, "a" * 43) == "same-generation"
        assert used == [channel]
        if state == "busy":
            with pytest.raises(SessionRuntimeError, match="busy"):
                _ = await kernel_generation(record, "a" * 43)
            assert used == [channel]
    else:
        with pytest.raises(SessionRuntimeError):
            _ = await receipt_generation(record, "a" * 43)
        assert not used


@pytest.mark.parametrize(
    ("channel", "expected"), [("shell", 50101), ("control", 50104), ("stdin", None)]
)
def test_native_receipt_worker_selects_only_private_shell_or_control(
    tmp_path: Path, channel: str, expected: int | None
) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    runtime = state / "runtime"
    runtime.mkdir(mode=0o700)
    kernel = str(uuid.uuid4())
    path = runtime / f"kernel-{kernel}.json"
    _ = path.write_text(
        json.dumps(
            {
                "ip": "127.0.0.1",
                "transport": "tcp",
                "signature_scheme": "hmac-sha256",
                "key": "fixed-invented-test-key",
                "shell_port": 50101,
                "iopub_port": 50102,
                "stdin_port": 50103,
                "control_port": 50104,
                "hb_port": 50105,
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    worker = """
import json, sys
scope = {"__name__":"fixture"}
exec(sys.argv[1], scope)
try:
    port, key = scope["read_connection"](json.load(sys.stdin))
except ValueError:
    print("REJECTED")
else:
    assert key == b"fixed-invented-test-key"
    print(port)
"""
    # diff-guard-ok: fixed local worker, selected Python, invented private fixture only.
    result = subprocess.run(  # noqa: S603 - local fixed worker and invented connection file.
        [sys.executable, "-I", "-c", worker, _PROBE],
        input=json.dumps({"state_dir": str(state), "kernel_id": kernel, "channel": channel}),
        text=True,
        check=True,
        capture_output=True,
        timeout=5,
    )
    assert result.stdout.strip() == (str(expected) if expected is not None else "REJECTED")
    assert "fixed-invented-test-key" not in result.stdout + result.stderr


@pytest.mark.parametrize("wrong", [False, True])
def test_receipt_control_stack_versions_and_tracking_policy(
    monkeypatch: pytest.MonkeyPatch, *, wrong: bool
) -> None:
    expected = {
        "ipykernel": "7.4.0",
        "jupyter-server": "2.21.3",
        "jupyter-client": "8.10.0",
        "jupyter-server-nbmodel": "0.2.10",
    }

    def version_probe(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert argv[:3] == [sys.executable, "-I", "-c"]
        assert set(argv[4:]) == set(expected)
        assert options["stdin"] == subprocess.DEVNULL
        versions = {**expected, "jupyter-server": "unsupported"} if wrong else expected
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(versions), stderr="")

    monkeypatch.setattr(subprocess, "run", version_probe)
    assert receipt_control_supported(sys.executable) is not wrong
    assert RECEIPT_CONTROL_ARGS[0].endswith("AsyncMappingKernelManager")
    assert (
        "--MappingKernelManager.untracked_message_types=kernel_info_request" in RECEIPT_CONTROL_ARGS
    )
    assert (
        "--MappingKernelManager.untracked_message_types=execute_request" not in RECEIPT_CONTROL_ARGS
    )


def test_receipt_control_probe_does_not_pass_token_or_key_to_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, _ = selected(tmp_path / "native-state", Peer())
    record = record.model_copy(update={"url": "http://127.0.0.1:12345"})

    def failed(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert all(TOKEN not in item for item in argv)
        assert TOKEN not in str(options["input"])
        assert json.loads(str(options["input"])) == {
            "state_dir": record.state_dir,
            "kernel_id": record.kernel_id,
            "channel": "control",
        }
        raise subprocess.CalledProcessError(1, argv, stderr=TOKEN)

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(SessionRuntimeError) as error:
        _ = native_generation_probe(record, TOKEN, control=True)
    assert TOKEN not in str(error.value)


async def _wait_busy(info: SessionInfo, token: str) -> None:
    with anyio.fail_after(10):
        async with create_client(info.url, token) as http:
            while True:
                response = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = response.raise_for_status()
                if KernelInfo.model_validate_json(response.content).execution_state == "busy":
                    return
                await anyio.sleep(0.05)


async def _actual_held_tracked_death(
    params: StdioServerParameters, info: SessionInfo, token: str, op: str, work: TrackedFixture
) -> tuple[ExecutionRecord, float, float]:
    """Kill the real owner during the same deterministic workload as the baseline fixture."""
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
                "submit_tracked_code", {"operation_id": op, "code": work.code}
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
                # diff-guard-ok: deterministic cross-process file barrier under bounded timeout.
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
        # diff-guard-ok: bounded actual owner and child quiescence barrier.
        while owner_busy(home) or any(child_alive(pid) for pid in children):  # noqa: ASYNC110
            await anyio.sleep(0.1)
    assert not await anyio.Path(work.release).exists()
    await _wait_busy(info, token)
    return submitted, kill_time, time.perf_counter()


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


@dataclass(frozen=True)
class BusyReceiptTrial:
    info: SessionInfo
    token: str = field(repr=False)
    op: str
    submitted: ExecutionRecord
    work: TrackedFixture
    expected_count: int
    killed_at: float
    lease_ready_at: float

    def attachment(self) -> dict[str, JsonValue]:
        return {
            "state_dir": self.info.state_dir,
            "project": self.info.project,
            "python_path": self.info.python,
        }

    def saved(self) -> dict[str, JsonValue]:
        return {**self.attachment(), "operation_id": self.op}


class BusyReceiptMeasure(BaseModel):
    route: Literal["full", "receipt-only"]
    busy_result: Literal["busy-denied", "SUBMITTED"]
    kill_to_busy_ms: float
    lease_ready_to_busy_ms: float
    release_to_idle_ms: float
    actual_compute_ms: float
    terminal_observations: int
    idle_to_verified_receipt_ms: float
    kill_to_verified_receipt_ms: float
    daemon_rss_kib: int | None
    daemon_self_cpu_ms: float | None
    direct_live_children_delta: int | None


async def _active_daemon_children() -> int | None:
    if sys.platform != "linux":
        return None
    current, _ = read_endpoint(daemon_home())
    return await run_sync(lambda: sum(child_alive(pid) for pid in child_processes(current.pid)))


async def _assert_unselected(session: ClientSession) -> None:
    response = await session.call_tool("session_info", {})
    assert not response.isError, text(response)
    assert json.loads(text(response)) == {"status": "selection_required"}
    published = await session.list_tools()
    assert "execute_code" not in {tool.name for tool in published.tools}


async def _busy_receipt_result(
    session: ClientSession, trial: BusyReceiptTrial, *, fast: bool
) -> Literal["busy-denied", "SUBMITTED"]:
    if fast:
        response = await session.call_tool("reconcile_saved_execution", trial.saved())
        assert not response.isError, text(response)
        observed = ExecutionRecord.model_validate_json(text(response))
        assert observed.state == "SUBMITTED"
        assert observed.uid == trial.submitted.uid
        assert observed.generation == trial.info.kernel_generation
    else:
        response = await session.call_tool("attach_session", trial.attachment())
        assert response.isError
        assert "busy" in text(response).lower()
    await _assert_unselected(session)
    assert not await anyio.Path(trial.work.release).exists()
    async with create_client(trial.info.url, trial.token) as http:
        live = await http.get(f"/api/kernels/{trial.info.kernel_id}")
        _ = live.raise_for_status()
        assert KernelInfo.model_validate_json(live.content).execution_state == "busy"
    return "SUBMITTED" if fast else "busy-denied"


async def _terminal_busy_receipt(
    session: ClientSession, trial: BusyReceiptTrial, *, fast: bool
) -> tuple[ExecutionRecord, int, float]:
    if not fast:
        attached = await session.call_tool("attach_session", trial.attachment())
        assert not attached.isError, text(attached)
        assert SessionInfo.model_validate_json(text(attached)) == trial.info
    attempts = 0
    # Server idle and queue result publication are distinct events. Apply the
    # same explicit, bounded polling cadence to both routes, never resubmit.
    with anyio.fail_after(15):
        while True:
            response = (
                await session.call_tool("reconcile_saved_execution", trial.saved())
                if fast
                else await session.call_tool("reconcile_execution", {"operation_id": trial.op})
            )
            attempts += 1
            assert not response.isError, text(response)
            receipt = ExecutionRecord.model_validate_json(text(response))
            if receipt.state == "OBSERVED":
                break
            assert receipt.state == "SUBMITTED"
            await anyio.sleep(0.05)
    assert receipt.state == "OBSERVED"
    assert receipt.uid == trial.submitted.uid
    assert receipt.generation == trial.info.kernel_generation
    assert receipt.receipt is not None
    assert receipt.receipt.status == "ok"
    assert receipt.receipt.outputs is not None
    expected = f"{trial.work.expected} {trial.expected_count}"
    lines = "".join(
        value
        for item in receipt.receipt.outputs
        if item.get("output_type") == "stream"
        for value in [item.get("text")]
        if isinstance(value, str)
    ).splitlines()
    assert expected in lines
    compute = [re.fullmatch(r"fixture_compute_ms ([0-9.]+)", line) for line in lines]
    values = [float(match.group(1)) for match in compute if match is not None]
    assert len(values) == 1
    assert values[0] > 0
    return receipt, attempts, values[0]


async def _measure_saved_receipt_route(
    params: StdioServerParameters, trial: BusyReceiptTrial, *, fast: bool
) -> tuple[BusyReceiptMeasure, ExecutionRecord]:
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
    ):
        _ = await session.initialize()
        before = await current_daemon_resources()
        initial_children = await _active_daemon_children()
        busy_result = await _busy_receipt_result(session, trial, fast=fast)
        busy_at = time.perf_counter()
        _ = await anyio.Path(trial.work.release).write_text("release", encoding="utf-8")
        released_at = time.perf_counter()
        await wait_idle(trial.info, trial.token)
        idle_at = time.perf_counter()
        receipt, attempts, compute_ms = await _terminal_busy_receipt(session, trial, fast=fast)
        observed_at = time.perf_counter()
        after = await current_daemon_resources()
        final_children = await _active_daemon_children()
        delta = (
            final_children - initial_children
            if final_children is not None and initial_children is not None
            else None
        )
        if fast:
            await _assert_unselected(session)
            if delta is not None:
                assert delta == 0
            repeated = await session.call_tool("reconcile_saved_execution", trial.saved())
            assert not repeated.isError, text(repeated)
            assert ExecutionRecord.model_validate_json(text(repeated)) == receipt
        else:
            if delta is not None:
                assert delta > 0
            repeated = await session.call_tool("reconcile_execution", {"operation_id": trial.op})
            assert not repeated.isError, text(repeated)
            assert ExecutionRecord.model_validate_json(text(repeated)) == receipt
            detached = await session.call_tool("detach_session", {})
            assert not detached.isError
        assert receipt.uid is not None
        async with create_client(trial.info.url, trial.token) as http:
            consumed = await http.get(f"/api/kernels/{trial.info.kernel_id}/requests/{receipt.uid}")
            assert consumed.status_code == 404
        return BusyReceiptMeasure(
            route="receipt-only" if fast else "full",
            busy_result=busy_result,
            kill_to_busy_ms=(busy_at - trial.killed_at) * 1000,
            lease_ready_to_busy_ms=(busy_at - trial.lease_ready_at) * 1000,
            release_to_idle_ms=(idle_at - released_at) * 1000,
            actual_compute_ms=compute_ms,
            terminal_observations=attempts,
            idle_to_verified_receipt_ms=(observed_at - idle_at) * 1000,
            kill_to_verified_receipt_ms=(observed_at - trial.killed_at) * 1000,
            daemon_rss_kib=after[0] if after else None,
            daemon_self_cpu_ms=after[2] - before[2] if after and before else None,
            direct_live_children_delta=delta,
        ), receipt


async def _busy_receipt_cohort(
    project: Path, selected_python: str, expected: str
) -> tuple[str, list[BusyReceiptMeasure]]:
    direct, persistent = params_for(project), params_for(project, persistent=True)
    info = await create_work_session(direct, project, selected_python)
    assert info.kernel_generation is not None
    measurements: list[BusyReceiptMeasure] = []
    last: tuple[str, ExecutionRecord] | None = None
    try:
        assert info.receipt_control_profile == RECEIPT_CONTROL_PROFILE
        token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
        # Two balanced pairs per independent kernel: AB then BA, same fixture workload.
        for ordinal, fast in enumerate((False, True, True, False), 1):
            fixture_dir = project / f"comparison-{ordinal}"
            await anyio.Path(fixture_dir).mkdir()
            work = await run_sync(tracked_fixture, fixture_dir, expected)
            work = work.model_copy(
                update={"code": work.code + "\nprint('fixture_compute_ms', tracked_compute_ms)\n"}
            )
            op = str(uuid.uuid4())
            try:
                submitted, killed_at, ready_at = await _actual_held_tracked_death(
                    persistent, info, token, op, work
                )
                trial = BusyReceiptTrial(
                    info, token, op, submitted, work, ordinal, killed_at, ready_at
                )
                measurement, observed = await _measure_saved_receipt_route(
                    persistent, trial, fast=fast
                )
                measurements.append(measurement)
                last = op, observed
            finally:
                if not await anyio.Path(work.release).exists():
                    _ = await anyio.Path(work.release).write_text("cleanup", encoding="utf-8")
    finally:
        await stop_saved_session(Path(info.state_dir))
    assert last is not None
    await _assert_receipt_after_stop(direct, info, last[0], last[1])
    return info.kernel_generation, measurements


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="Optional POSIX-private saved receipt observation")
async def test_real_busy_saved_receipt_route_matched_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Six balanced matched pairs, real controller death, exact UID and one fixture effect."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    selected = await run_sync(inspect_environment, Path(python))
    assert selected.ready
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    expected = await run_sync(
        lambda: hashlib.sha256(
            str(sum((index * index) % 1000003 for index in range(5000000))).encode()
        ).hexdigest()
    )
    results: list[list[BusyReceiptMeasure]] = []
    generations: set[str] = set()
    try:
        for cohort in range(3):
            project = tmp_path / f"busy-receipt-{cohort}"
            await anyio.Path(project).mkdir()
            generation, rows = await _busy_receipt_cohort(project, selected.python, expected)
            assert generation not in generations
            generations.add(generation)
            assert len(rows) == 4
            results.append(rows)
    finally:
        await stop_controller_daemon_if_idle()
    assert len(generations) == 3
    with capsys.disabled():
        for index, rows in enumerate(results):
            # diff-guard-ok: aggregate synthetic timings only, no source, credentials or outputs.
            print(  # noqa: T201 - bounded real fixture evidence.
                f"JUPYTER_BUSY_RECEIPT_COHORT {index} "
                + json.dumps([row.model_dump() for row in rows])
            )


def test_tracked_provenance_uses_one_fresh_probe_and_exact_queue_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with peer() as fixture:
        info, _ = selected(tmp_path / "state", fixture)
    calls: list[list[str]] = []
    packages: dict[str, str | None] = {
        "jupyterlab": "4.7.0",
        "jupyter-collaboration": "4.4.0",
        "ipykernel": "7.0.0",
        "jupyter-mcp-server": "1.1.4",
        "code-sandboxes": "0.17.0",
        "jupyter-server-nbmodel": "0.2.10",
    }
    fingerprint = ENV

    def metadata(command: list[str], timeout: int) -> str:
        assert timeout == 10
        calls.append(command)
        assert command[0:3] == [info.python, "-I", "-c"]
        assert command[4] == "1"
        assert set(command[5:]) == set(packages)
        return json.dumps(
            {
                "version": "3.12",
                "prefix": info.prefix,
                "fingerprint": fingerprint,
                "packages": packages,
            }
        )

    monkeypatch.setattr("jupyter_live_mcp.environments._run", metadata)
    _environment_matches(info)
    for unsupported in ("0.2.10.0", "0.2.11", None):
        packages["jupyter-server-nbmodel"] = unsupported
        with pytest.raises(SessionRuntimeError, match="jupyter-server-nbmodel"):
            _environment_matches(info)
    packages["jupyter-server-nbmodel"] = "0.2.10"
    fingerprint = "0" * 64 if ENV != "0" * 64 else "1" * 64
    with pytest.raises(SessionRuntimeError, match="original verified Python"):
        _environment_matches(info)
    assert len(calls) == 5


@pytest.mark.anyio
async def test_first_tracked_request_allows_iopub_drain_without_reusing_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "state"
    runtime = SessionManager(root)
    with peer() as fixture:
        info, env = selected(root, fixture)
        checks: list[float] = []

        async def generation(
            selected: SessionInfo, token: str, *, starting: bool = False, observer: object = None
        ) -> str:
            checks.append(anyio.current_time())
            return await fake_generation(selected, token, starting=starting, observer=observer)

        monkeypatch.setattr("jupyter_live_mcp.runtime.kernel_generation", generation)
        monkeypatch.setattr(
            "jupyter_live_mcp.tracked_execution._environment_matches", fake_environment_matches
        )
        async with anyio.create_task_group() as tasks:
            controller = Controller(BackendConnection(tasks), runtime)
            assert await runtime.attach(Path(info.state_dir), root, env) == info
            op = str(uuid.uuid4())
            before = anyio.current_time()
            response = await controller.call(
                "submit_tracked_code", {"operation_id": op, "code": "one request"}
            )
            assert record(response).state == "SUBMITTED"
            count = len(checks)
            await runtime.ensure_generation()
            assert len(checks) == count + 1
            assert checks[-1] - before >= 0.2
            assert checks[-1] - checks[-2] >= 0.2
            # A new request on the initialized queue must not restart the timer.
            deadline = runtime._probe_after  # pyright: ignore[reportPrivateUsage]
            runtime.queue_pending(info, submitted=True)
            assert runtime._probe_after == deadline  # pyright: ignore[reportPrivateUsage]
            runtime.queue_pending(info)
            assert runtime._probe_after > deadline  # pyright: ignore[reportPrivateUsage]
            await runtime.detach()
            assert runtime._probe_after == 0  # pyright: ignore[reportPrivateUsage]
            assert fixture.posts == 1
