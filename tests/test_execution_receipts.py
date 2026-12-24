# Copyright (c) 2026 jlee-ax
"""Test the actual tracked contract with real SQLite, loopback and session ownership."""

from __future__ import annotations

import json
import os
import select
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast, final

import anyio
import pytest
from anyio.to_thread import run_sync
from mcp.types import CallToolResult, TextContent
from typing_extensions import override

from jupyter_live_mcp.backend import BackendConnection
from jupyter_live_mcp.controller import Controller, management_tools
from jupyter_live_mcp.environment_models import EnvironmentInfo
from jupyter_live_mcp.execution_ledger import (
    ExecutionIntent,
    ExecutionLedger,
    ExecutionRecord,
    TerminalReceipt,
)
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError
from jupyter_live_mcp.session_registry import SessionLease, write_session
from jupyter_live_mcp.tracked_execution import QueueClient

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

        def do_GET(self) -> None:
            assert self.headers.get("Authorization") == f"token {TOKEN}"
            fixture.gets += 1
            uid = self.path.rsplit("/", 1)[-1]
            code = fixture.queued.pop(uid, None)
            if code is None:
                self.reply(HTTPStatus.NOT_FOUND, {})
                return
            context: dict[str, JsonValue] = {
                "request_id": uid,
                "kernel_id": fixture.kernel,
                "request_url": f"{fixture.base}/requests/{uid}",
                "cell_id": None,
                "document_path": None,
                "pending": False,
                "request_status": "complete",
            }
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


async def fake_generation(info: SessionInfo, token: str, *, starting: bool = False) -> str:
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
    for name in ("submit_tracked_code", "reconcile_execution", "recover_receipt_storage"):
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

    async def generation(info: SessionInfo, token: str, *, starting: bool = False) -> str:
        _ = await fake_generation(info, token, starting=starting)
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
