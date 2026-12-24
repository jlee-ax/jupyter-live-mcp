# Copyright (c) 2026 jlee-ax
"""Compare actual pinned local Jupyter routes; no new product transport or dependency."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
import uuid
from datetime import timedelta
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

import anyio
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.execution_ledger import ExecutionRecord
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.kernel_identity import _PROBE  # pyright: ignore[reportPrivateUsage]
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import KernelInfo, SessionInfo
from jupyter_live_mcp.saved_sessions import stop_saved_session

if TYPE_CHECKING:
    from mcp.types import CallToolResult

# Only the explicitly selected analysis interpreter has the locked Jupyter
# dependencies. The quality job executes the stdlib-only self-test.
_WORKER: Final = r"""import asyncio
import datetime
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import resource
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from http.client import HTTPConnection
from urllib.parse import urlsplit


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def resources(pid):
    import psutil

    process = psutil.Process(pid)
    times = process.cpu_times()
    return {
        "rss_kib": process.memory_info().rss / 1024,
        "cpu_ms": (times.user + times.system) * 1000,
    }


def server_resources(c):
    import psutil

    server = psutil.Process(c["server_pid"])
    children = server.children(recursive=True)
    # A fresh fixture has one managed kernel. The process tree is owned by
    # the just-started server, not the user's other jobs.
    kernel_children = [p for p in children if "ipykernel_launcher" in p.cmdline()]
    assert len(kernel_children) == 1
    return {
        "server": resources(server.pid),
        "kernel": resources(kernel_children[0].pid),
        "benchmark_client": resources(os.getpid()),
    }


def elapsed(start):
    return (time.perf_counter_ns() - start) / 1e6


def validate_endpoint(c):
    parsed = urlsplit(c["url"])
    assert c["url"] == f"http://127.0.0.1:{parsed.port}" and parsed.port
    assert str(uuid.UUID(c["kernel"])) == c["kernel"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", c["token"])
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,128}", c["generation"])
    assert isinstance(c["environment"], str) and len(c["environment"]) == 64


def validate_connection(c):
    # Read only the exact fixture kernel's private connection file. Refuse
    # symlinks, public modes, untrusted owners, nonlocal addresses and ports.
    state = Path(c["state"])
    runtime = state / "runtime"
    assert state == state.resolve(strict=True) and runtime == runtime.resolve(strict=True)
    for parent in (state, runtime):
        info = parent.stat()
        assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
        assert not stat.S_IMODE(info.st_mode) & 0o077
    path = runtime / f"kernel-{c['kernel']}.json"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        assert stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
        assert not stat.S_IMODE(info.st_mode) & 0o077 and info.st_size <= 8192
        raw = os.read(fd, 8193)
        assert len(raw) <= 8192
        assert path.lstat().st_ino == info.st_ino and path.lstat().st_dev == info.st_dev
    finally:
        os.close(fd)
    value = json.loads(raw)
    assert value["ip"] == "127.0.0.1" and value["transport"] == "tcp"
    assert value["signature_scheme"] == "hmac-sha256"
    assert isinstance(value["key"], str) and 0 < len(value["key"]) <= 1024
    ports = [
        value[k] for k in ("shell_port", "iopub_port", "stdin_port", "control_port", "hb_port")
    ]
    assert len(set(ports)) == 5 and all(type(p) is int and 1024 <= p <= 65535 for p in ports)
    # Pass parsed validated values, not a second opening of the path.
    return value


def now_header(kind, request, frontend):
    return {
        "msg_id": request,
        "session": frontend,
        "msg_type": kind,
        "username": "jupyter-route-fixture",
        "date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "version": "5.3",
    }


def message(kind, request, frontend, content):
    return {
        "header": now_header(kind, request, frontend),
        "parent_header": {},
        "metadata": {},
        "content": content,
        "channel": "shell",
        "buffers": [],
    }


def execute_content(code):
    return {
        "code": code,
        "silent": False,
        "store_history": True,
        "allow_stdin": False,
        "user_expressions": {},
        "stop_on_error": True,
    }


def matched(msg, request, frontend, generation):
    parent = msg.get("parent_header", {})
    if parent.get("msg_id") != request or parent.get("session") != frontend:
        return False
    assert msg["header"]["session"] == generation, "matched wrong generation"
    return True


def consume(msg, record, *, websocket=False):
    kind, value = msg["header"]["msg_type"], msg["content"]
    if websocket:
        if kind == "execute_reply":
            assert msg.get("channel") == "shell"
        elif kind in ("stream", "status", "error"):
            assert msg.get("channel") == "iopub"
        elif kind == "input_request":
            assert msg.get("channel") == "stdin"
    if kind == "stream":
        assert value["name"] == "stdout"
        record["text"] += value["text"]
    elif kind == "execute_reply":
        assert value["status"] == "ok"
        record["shell"] = True
    elif kind == "status" and value["execution_state"] == "idle":
        record["idle"] = True
    elif kind in ("error", "input_request"):
        raise AssertionError("unexpected execution error/input")


class ZMQ:
    def __init__(self, c):
        from jupyter_client import BlockingKernelClient

        self.c = c
        data = validate_connection(c)
        self.client = BlockingKernelClient()
        self.client.load_connection_info(data)
        self.client.start_channels()
        try:
            self.client.wait_for_ready(timeout=12)
            self.frontend = self.client.session.session
            self.probe()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.client.stop_channels()

    def probe(self):
        request = self.client.kernel_info()
        end = time.monotonic() + 12
        while time.monotonic() < end:
            msg = self.client.get_shell_msg(timeout=max(0.01, end - time.monotonic()))
            p = msg.get("parent_header", {})
            if p.get("msg_id") == request and p.get("session") == self.frontend:
                assert msg["header"]["msg_type"] == "kernel_info_reply"
                assert msg["content"].get("status", "ok") == "ok"
                actual = msg["header"]["session"]
                assert actual == self.c["generation"], "kernel generation changed"
                return actual
        raise TimeoutError("kernel_info")

    def control_probe(self):
        request = self.client.session.msg("kernel_info_request")
        self.client.control_channel.send(request)
        end = time.monotonic() + 3
        while time.monotonic() < end:
            msg = self.client.get_control_msg(timeout=max(0.01, end - time.monotonic()))
            if matched(msg, request["header"]["msg_id"], self.frontend, self.c["generation"]):
                assert msg["header"]["msg_type"] == "kernel_info_reply"
                assert msg["content"].get("status", "ok") == "ok"
                return self.c["generation"]
        raise TimeoutError("busy control generation")

    def execute(self, code):
        request = self.client.execute(code, silent=False, store_history=True, allow_stdin=False)
        record = {"text": "", "shell": False, "idle": False}
        end = time.monotonic() + 12
        while not record["shell"] and time.monotonic() < end:
            msg = self.client.get_shell_msg(timeout=max(0.01, end - time.monotonic()))
            if matched(msg, request, self.frontend, self.c["generation"]):
                consume(msg, record)
        while not record["idle"] and time.monotonic() < end:
            msg = self.client.get_iopub_msg(timeout=max(0.01, end - time.monotonic()))
            if matched(msg, request, self.frontend, self.c["generation"]):
                consume(msg, record)
        assert record["shell"] and record["idle"]
        return record["text"]


class WS:
    def __init__(self, c, frontend=None):
        self.c = c
        self.frontend = frontend or uuid.uuid4().hex
        self.socket = None

    async def open(self):
        from tornado.httpclient import HTTPRequest
        from tornado.websocket import websocket_connect

        uri = self.c["url"].replace("http://", "ws://", 1)
        uri += f"/api/kernels/{self.c['kernel']}/channels?session_id={self.frontend}"
        self.socket = await websocket_connect(
            HTTPRequest(
                uri,
                headers={"Authorization": "token " + self.c["token"]},
                follow_redirects=False,
                connect_timeout=5,
                request_timeout=10,
            )
        )

    def close(self):
        if self.socket:
            self.socket.close()
            self.socket = None

    async def probe(self):
        request = uuid.uuid4().hex
        await self.socket.write_message(
            canonical(message("kernel_info_request", request, self.frontend, {}))
        )
        deadline = asyncio.get_running_loop().time() + 12
        while asyncio.get_running_loop().time() < deadline:
            raw = await asyncio.wait_for(
                self.socket.read_message(), deadline - asyncio.get_running_loop().time()
            )
            assert raw is not None
            if not isinstance(raw, str):
                continue
            msg = json.loads(raw)
            if matched(msg, request, self.frontend, self.c["generation"]):
                if msg["header"]["msg_type"] == "kernel_info_reply":
                    assert msg.get("channel") == "shell"
                    assert msg["content"].get("status", "ok") == "ok"
                    return
        raise TimeoutError("WS kernel_info")

    async def send(self, code, request):
        await self.socket.write_message(
            canonical(message("execute_request", request, self.frontend, execute_content(code)))
        )

    async def observe(self, request, record, *, until=None, timeout=12):
        deadline = asyncio.get_running_loop().time() + timeout
        while not (record["shell"] and record["idle"]):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            try:
                raw = await asyncio.wait_for(self.socket.read_message(), remaining)
            except TimeoutError:
                return False
            assert raw is not None, "socket closed"
            if not isinstance(raw, str):
                continue
            msg = json.loads(raw)
            if matched(msg, request, self.frontend, self.c["generation"]):
                consume(msg, record, websocket=True)
                if until and until in record["text"]:
                    return True
        return True

    async def execute(self, code):
        request = uuid.uuid4().hex
        await self.send(code, request)
        record = {"text": "", "shell": False, "idle": False}
        assert await self.observe(request, record)
        assert record["shell"] and record["idle"]
        return record["text"]


class HTTP:
    def __init__(self, c):
        from tornado.httpclient import AsyncHTTPClient

        self.c = c
        self.client = AsyncHTTPClient(force_instance=True)
        self.base = f"/api/kernels/{c['kernel']}"

    def close(self):
        self.client.close()

    async def request(self, path, method="GET", body=None):
        from tornado.httpclient import HTTPRequest

        assert path.startswith(self.base) and not path.startswith("//")
        headers = {"Authorization": "token " + self.c["token"]}
        if body is not None:
            headers["Content-Type"] = "application/json"
        # Tornado's simple HTTP client does not retry these submissions.
        return await self.client.fetch(
            HTTPRequest(
                self.c["url"] + path,
                method=method,
                headers=headers,
                body=canonical(body) if body is not None else None,
                follow_redirects=False,
                connect_timeout=5,
                request_timeout=10,
            ),
            raise_error=False,
        )

    async def model(self):
        response = await self.request(self.base)
        assert response.code == 200
        value = json.loads(response.body)
        assert value["id"] == self.c["kernel"] and value["name"] == "jupyter-live"
        return value

    async def wait_model(self, *, connections=None, idle=False, timeout=12):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = await self.model()
            if (connections is None or value["connections"] == connections) and (
                not idle or value["execution_state"] == "idle"
            ):
                return
            await asyncio.sleep(0.02)
        raise TimeoutError("server model did not reach expectation")

    async def submit(self, code):
        # Strict native local route: never a remote server URL or external token.
        response = await self.request(self.base + "/execute", "POST", {"code": code})
        assert response.code == 202
        value = json.loads(response.body)
        uid = value["request_id"]
        assert str(uuid.UUID(uid)) == uid and value["kernel_id"] == self.c["kernel"]
        expected = self.base + "/requests/" + uid
        assert response.headers["Location"] == expected == value["request_url"]
        return uid

    async def poll(self, uid):
        assert str(uuid.UUID(uid)) == uid
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            response = await self.request(self.base + "/requests/" + uid)
            if response.code == 202:
                await asyncio.sleep(0.01)
                continue
            assert response.code == 200, "no success receipt"
            value = json.loads(response.body)
            assert value["kernel_id"] == self.c["kernel"] and value["request_id"] == uid
            assert value["status"] == "ok" and value["pending"] is False
            assert value["request_status"] == "complete"
            outputs = value["outputs"]
            if isinstance(outputs, str):
                outputs = json.loads(outputs)
            assert all(o["output_type"] == "stream" and o["name"] == "stdout" for o in outputs)
            return "".join("".join(o["text"]) for o in outputs)
        raise TimeoutError("local queue result")

    async def absent(self, uid):
        response = await self.request(self.base + "/requests/" + uid)
        assert response.code == 404

    async def empty_active(self):
        response = await self.request(self.base + "/execute")
        assert response.code == 200
        return not json.loads(response.body)["requests"]


def effect_code(root, label, held=False):
    # Unique private test fixture. An fsynced line is independently counted
    # even if the controller process dies or the execution result is lost.
    assert re.fullmatch(r"[a-z0-9-]+", label)
    effect, release, done = [
        str(root / (label + suffix)) for suffix in (".effect", ".release", ".done")
    ]
    return (
        "from pathlib import Path\nimport os, time\n"
        f"with open({effect!r}, 'a', encoding='utf-8') as _f:\n"
        "    _f.write('1\\n'); _f.flush(); os.fsync(_f.fileno())\n"
        f"print('early:{label}', flush=True)\n"
        + (
            f"_deadline = time.monotonic() + 8\n"
            f"while not Path({release!r}).is_file() and time.monotonic() < _deadline:\n"
            "    time.sleep(.02)\n"
            f"assert Path({release!r}).is_file(), 'fixture barrier timeout'\n"
            if held
            else "time.sleep(.05)\n"
        )
        + f"print('late:{label}', flush=True)\n"
        f"Path({done!r}).touch()\n"
    )


def expected(label):
    return f"early:{label}\nlate:{label}\n"


def effect_count(root, label):
    path = root / (label + ".effect")
    return len(path.read_text().splitlines()) if path.exists() else 0


async def wait_file(path, timeout=12):
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert path.is_file(), "fixture marker absent"


async def release_and_wait(http, root, label):
    (root / (label + ".release")).touch()
    await wait_file(root / (label + ".done"))
    await http.wait_model(idle=True)


async def offline_control(c, http, zmq, root, mode):
    label = "offline-" + mode
    a = WS(c)
    b = None
    request = uuid.uuid4().hex
    try:
        await a.open()
        await a.probe()
        if mode == "second-frontend":
            b = WS(c)
            await b.open()
            await b.probe()
        await http.wait_model(connections=2 if b else 1, idle=True)
        await a.send(effect_code(root, label, held=True), request)
        early = {"text": "", "shell": False, "idle": False}
        assert await a.observe(request, early, until=f"early:{label}\n")
        assert early["text"] == f"early:{label}\n" and not early["idle"]
        a.close()
        await http.wait_model(connections=1 if b else 0)
        await release_and_wait(http, root, label)
        probe_ms = None
        if mode == "current-product-probe":
            started = time.perf_counter_ns()
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-I", "-c", c["product_probe"]],
                input=canonical({"state_dir": c["state"], "kernel_id": c["kernel"]}),
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            assert json.loads(result.stdout) == c["generation"]
            probe_ms = elapsed(started)
            await http.wait_model(connections=0, idle=True)
        elif mode == "direct-zmq-probe":
            assert zmq.probe() == c["generation"]
            await http.wait_model(connections=0, idle=True)
        # Recover the exact earlier browser frontend ID, not a new identity.
        await a.open()
        late = {"text": "", "shell": False, "idle": False}
        await a.observe(request, late, timeout=3)
        preserved = late["text"] == f"late:{label}\n" and late["shell"] and late["idle"]
        if mode in ("same-session-control", "current-product-probe", "direct-zmq-probe"):
            assert preserved, "generation observer discarded browser buffered output"
        assert effect_count(root, label) == 1
        return {
            "mode": mode,
            "late_output": late["text"] == f"late:{label}\n",
            "shell": late["shell"],
            "idle": late["idle"],
            "preserved": preserved,
            "effects": 1,
            "product_probe_ms": probe_ms,
        }
    finally:
        a.close()
        if b:
            b.close()
        # Ensure held fixture cannot leak work if a test raises.
        (root / (label + ".release")).touch()
        await http.wait_model(connections=0, idle=True)


async def offline_attach_worker(c):
    validate_endpoint(c)
    root = Path(c["fixture"])
    label = "full-attach-browser"
    http = HTTP(c)
    a = WS(c)
    request = uuid.uuid4().hex
    try:
        await a.open()
        await a.probe()
        await http.wait_model(connections=1, idle=True)
        await a.send(effect_code(root, label, held=True), request)
        early = {"text": "", "shell": False, "idle": False}
        assert await a.observe(request, early, until=f"early:{label}\n")
        assert early["text"] == f"early:{label}\n" and not early["idle"]
        a.close()
        await http.wait_model(connections=0)
        if c.get("hold_for_receipt"):
            before = await http.model()
            assert before["execution_state"] == "busy" and before["connections"] == 0
            # Parent executes the real saved-UID tool while this *other*
            # browser frontend is offline and still processing its code.
            (root / "offline-ready").touch()
            await wait_file(root / "reconnect-browser", timeout=45)
            after = await http.model()
            assert after["execution_state"] == "busy" and after["connections"] == 0
            await release_and_wait(http, root, label)
        else:
            await release_and_wait(http, root, label)
            # Existing full attach/detach selected-generation regression.
            (root / "offline-ready").touch()
            await wait_file(root / "reconnect-browser", timeout=45)
        await http.wait_model(connections=0, idle=True)
        await a.open()
        late = {"text": "", "shell": False, "idle": False}
        assert await a.observe(request, late, timeout=5)
        assert late == {"text": f"late:{label}\n", "shell": True, "idle": True}
        assert effect_count(root, label) == 1
        return {
            "same_frontend_recovered": True,
            "late_output": True,
            "shell": True,
            "idle": True,
            "effects": 1,
        }
    finally:
        a.close()
        (root / (label + ".release")).touch()
        http.close()


async def busy_control_observation(c, http, z, root):
    # Research only. Product still intentionally refuses busy attach.
    label = "busy-control-observation"
    a = WS(c)
    request = uuid.uuid4().hex
    try:
        await a.open()
        await a.probe()
        await http.wait_model(connections=1, idle=True)
        await a.send(effect_code(root, label, held=True), request)
        record = {"text": "", "shell": False, "idle": False}
        assert await a.observe(request, record, until=f"early:{label}\n")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            before = await http.model()
            if before["execution_state"] == "busy":
                break
            await asyncio.sleep(0.02)
        assert before["execution_state"] == "busy" and before["connections"] == 1
        started = time.perf_counter_ns()
        assert z.control_probe() == c["generation"]
        proof_ms = elapsed(started)
        after = await http.model()
        assert after["execution_state"] == "busy" and after["connections"] == 1
        assert not (root / (label + ".done")).exists()
        (root / (label + ".release")).touch()
        assert await a.observe(request, record)
        assert record["shell"] and record["idle"] and record["text"] == expected(label)
        assert effect_count(root, label) == 1
        return {
            "same_generation": True,
            "actual_control_probe_ms": proof_ms,
            "before_server_state": "busy",
            "after_server_state": "busy",
            "before_connections": 1,
            "after_connections": 1,
            "browser_correlated_output_preserved": True,
            "effects": 1,
        }
    finally:
        a.close()
        (root / (label + ".release")).touch()
        await http.wait_model(connections=0, idle=True)


def db_open(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=5)
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA synchronous=EXTRA")
    return db


def create_journal(path):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with db_open(path) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 3
        db.execute(
            "CREATE TABLE operation (id TEXT PRIMARY KEY, digest TEXT NOT NULL,"
            " state TEXT NOT NULL, frontend TEXT, request TEXT, uid TEXT, receipt TEXT)"
        )


def digest(c):
    value = {k: c[k] for k in ("label", "route", "kernel", "generation", "environment", "code")}
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def snapshot(db, c):
    row = db.execute(
        "SELECT digest,state,frontend,request,uid,receipt FROM operation WHERE id=?", (c["label"],)
    ).fetchone()
    if row is None:
        return None
    return dict(zip(("digest", "state", "frontend", "request", "uid", "receipt"), row))


def admit(db, c):
    db.execute("BEGIN IMMEDIATE")
    old = snapshot(db, c)
    if old:
        db.execute("ROLLBACK")
        return old["state"] if old["digest"] == digest(c) else "CONFLICT"
    db.execute(
        "INSERT INTO operation(id,digest,state) VALUES(?,?,'ADMITTED')", (c["label"], digest(c))
    )
    db.execute("COMMIT")
    return "ADMITTED"


def update(db, c, from_state, assignments, values):
    db.execute("BEGIN IMMEDIATE")
    try:
        assert (
            db.execute(
                "UPDATE operation SET " + assignments + " WHERE id=? AND digest=? AND state=?",
                (*values, c["label"], digest(c), from_state),
            ).rowcount
            == 1
        )
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def claim_dispatch(db, c, frontend, request):
    db.execute("BEGIN IMMEDIATE")
    try:
        updated = db.execute(
            "UPDATE operation SET state='DISPATCHING',frontend=?,request=? "
            "WHERE id=? AND digest=? AND state='ADMITTED'",
            (frontend, request, c["label"], digest(c)),
        ).rowcount
        db.execute("COMMIT")
        assert updated in (0, 1)
        return updated == 1
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def receipt(c, correlation, text, *, generation_evidence):
    return canonical(
        {
            "operation": c["label"],
            "digest": digest(c),
            "source_sha256": hashlib.sha256(c["code"].encode()).hexdigest(),
            "kernel": c["kernel"],
            "generation": c["generation"],
            "environment": c["environment"],
            "route": c["route"],
            "correlation": correlation,
            "text": text,
            "generation_evidence": generation_evidence,
            "fixture_expected_outputs_observed": text == expected(c["label"]),
            "arbitrary_output_completeness_proven": False,
        }
    )


def observe_receipt(db, c, correlation, text, evidence):
    assert text == expected(c["label"])
    update(
        db,
        c,
        "DISPATCHING",
        "state='OBSERVED',receipt=?",
        (receipt(c, correlation, text, generation_evidence=evidence),),
    )


async def barrier(c, name):
    if c["fault"] == name:
        print("BARRIER " + name, flush=True)
        await asyncio.sleep(60)
        raise TimeoutError("fixture parent did not kill worker")


async def fault_worker(c):
    validate_endpoint(c)
    with db_open(c["journal"]) as db:
        state = admit(db, c)
        if state != "ADMITTED":
            row = snapshot(db, c)
            print(
                canonical(
                    {"state": state, "receipt": row["receipt"] if state == "OBSERVED" else None}
                ),
                flush=True,
            )
            return
        await barrier(c, "after-admission")
        z = ZMQ(c)
        http = HTTP(c)
        w = WS(c)
        try:
            request = uuid.uuid4().hex
            # Claim durably before sending. Four concurrent process contenders
            # can all reach ADMITTED, but only one may atomically claim.
            if c.get("race"):
                print("RACE_READY", flush=True)
                await wait_file(Path(c["race"]))
            claimed = claim_dispatch(db, c, w.frontend, request)
            if not claimed:
                row = snapshot(db, c)
                result = {"state": row["state"], "receipt": row["receipt"]}
                if c.get("race"):
                    result["dispatch_claimed"] = False
                print(canonical(result), flush=True)
                return
            await barrier(c, "after-claim")
            if c["route"] == "ws":
                await w.open()
                await w.probe()
                await http.wait_model(connections=1, idle=True)
                await w.send(c["code"], request)
                record = {"text": "", "shell": False, "idle": False}
                if c["fault"] == "after-early":
                    assert await w.observe(request, record, until=f"early:{c['label']}\n")
                    assert record["text"] == f"early:{c['label']}\n"
                    await barrier(c, "after-early")
                assert await w.observe(request, record)
                assert record["shell"] and record["idle"]
                text, corr, evidence = record["text"], request, "correlated-native-generation"
            else:
                if c["fault"] == "lost-post-ack":
                    # Real HTTP submission bytes; intentionally never read the
                    # response. The parent confirms a durable fixture effect.
                    u = urlsplit(c["url"])
                    conn = HTTPConnection(u.hostname, u.port, timeout=5)
                    try:
                        conn.request(
                            "POST",
                            http.base + "/execute",
                            body=canonical({"code": c["code"]}),
                            headers={
                                "Authorization": "token " + c["token"],
                                "Content-Type": "application/json",
                            },
                        )
                        await barrier(c, "lost-post-ack")
                    finally:
                        conn.close()
                corr = await http.submit(c["code"])
                update(db, c, "DISPATCHING", "uid=?", (corr,))
                await barrier(c, "after-uid")
                text = await http.poll(corr)
                evidence = "exact-uid-with-pre-post-native-generation"
            assert z.probe() == c["generation"]
            await barrier(c, "after-observe")
            observe_receipt(db, c, corr, text, evidence)
            await barrier(c, "after-commit")
            result = {"state": "OBSERVED", "receipt": snapshot(db, c)["receipt"]}
            if c.get("race"):
                result["dispatch_claimed"] = True
            print(canonical(result), flush=True)
        finally:
            w.close()
            z.close()
            http.close()


def launch(c):
    proc = subprocess.Popen(
        [sys.executable, "-I", __file__, "--fault-worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        proc.stdin.write(canonical(c))
        proc.stdin.close()
    except BaseException:
        proc.kill()
        proc.wait(timeout=5)
        raise
    return proc


def line(proc, timeout=20):
    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    assert ready, "no worker observation"
    value = proc.stdout.readline().strip()
    if not value:
        # Only the worker's explicitly redacted failure diagnostic is allowed.
        safe = proc.stderr.readline().strip()
        assert re.fullmatch(r"ROUTE_FIXTURE_FAILURE:[A-Za-z0-9_:,]+", safe)
        raise AssertionError(safe)
    return value


def reap(proc):
    if proc.poll() is None:
        proc.kill()
        assert proc.wait(timeout=5) == -signal.SIGKILL
    proc.stdout.close()
    proc.stderr.close()


async def rerun(c):
    proc = launch({**c, "fault": "none"})
    try:
        value = json.loads(await asyncio.to_thread(line, proc))
        assert await asyncio.to_thread(proc.wait, 10) == 0
        return value
    finally:
        reap(proc)


async def fault_case(config, http, zmq, root, route, stage):
    label = "fault-" + route + "-" + stage
    held = stage in ("after-early", "lost-post-ack", "after-uid")
    c = {
        **config,
        "label": label,
        "route": route,
        "fault": stage,
        "code": effect_code(root, label, held),
        "journal": str(root / (label + ".sqlite")),
    }
    create_journal(c["journal"])
    proc = launch(c)
    try:
        assert await asyncio.to_thread(line, proc) == "BARRIER " + stage
        if held:
            await wait_file(root / (label + ".effect"))
        assert proc.poll() is None
        proc.kill()
        assert proc.wait(timeout=5) == -signal.SIGKILL
    finally:
        reap(proc)
    with db_open(c["journal"]) as db:
        row = snapshot(db, c)
        before = row["state"]
        expected_at_kill = (
            "ADMITTED"
            if stage == "after-admission"
            else "OBSERVED"
            if stage == "after-commit"
            else "DISPATCHING"
        )
        assert before == expected_at_kill
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        await http.wait_model(connections=0)
        if held:
            await release_and_wait(http, root, label)
        else:
            await http.wait_model(idle=True)
        evidence = {
            "route": route,
            "boundary": stage,
            "state_at_kill": before,
            "effects_before_retry": effect_count(root, label),
        }
        assert evidence["effects_before_retry"] == (
            0 if stage in ("after-admission", "after-claim") else 1
        )
        if route == "queue" and stage == "after-commit":
            await http.absent(row["uid"])
            evidence["upstream_second_get"] = 404
        if stage == "after-uid":
            # Old worker is dead, UID and generation are exact. The upstream
            # consuming GET can now be durably recorded without resubmission.
            assert zmq.probe() == c["generation"]
            value = await http.poll(row["uid"])
            assert zmq.probe() == c["generation"]
            observe_receipt(db, c, row["uid"], value, "exact-uid-with-pre-post-native-generation")
            await http.absent(row["uid"])
            evidence["upstream_second_get"] = 404
        elif stage == "after-early":
            # Recover the original WS frontend and request FIRST. Even if
            # shell+idle+late arrive, already delivered but unjournaled early
            # output is missing. We deliberately do not assert full receipt.
            w = WS(c, frontend=row["frontend"])
            record = {"text": "", "shell": False, "idle": False}
            try:
                await w.open()
                await w.observe(row["request"], record, timeout=3)
                assert record["text"] != expected(label)
                evidence["recovered_shell"] = record["shell"]
                evidence["recovered_idle"] = record["idle"]
                evidence["recovered_late"] = f"late:{label}\n" in record["text"]
                evidence["complete_output_proven"] = False
            finally:
                w.close()
            update(db, c, "DISPATCHING", "state='UNKNOWN'", ())
        elif before == "DISPATCHING":
            if route == "queue" and stage == "after-observe":
                await http.absent(row["uid"])
                evidence["upstream_second_get"] = 404
            if stage == "lost-post-ack":
                assert row["uid"] is None
                deadline = time.monotonic() + 5
                while not await http.empty_active() and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                assert await http.empty_active()
                evidence["active_list_empty"] = True
            update(db, c, "DISPATCHING", "state='UNKNOWN'", ())
        # No replay after uncertainty; only ADMITTED can be explicitly retried.
        await http.wait_model(connections=0, idle=True)
        result = await rerun(c)
        wanted = (
            "OBSERVED" if stage in ("after-admission", "after-uid", "after-commit") else "UNKNOWN"
        )
        assert result["state"] == wanted
        final = snapshot(db, c)
        assert final["state"] == wanted and result["receipt"] == final["receipt"]
        repeated = await rerun(c)
        assert result == repeated
        conflict = await rerun({**c, "code": c["code"] + "\n# conflicting revision"})
        assert conflict == {"state": "CONFLICT", "receipt": None}
        assert snapshot(db, c) == final
        count = effect_count(root, label)
        assert count == (0 if stage == "after-claim" else 1)
        evidence.update(
            {
                "state_after_retry": wanted,
                "effects_after_retry": count,
                "repeated_receipt_equal": True,
                "conflict_denied": True,
            }
        )
        return evidence


async def concurrent_claim(config, http, root):
    label = "concurrent-one-operation"
    gate = root / "race-release"
    c = {
        **config,
        "label": label,
        "route": "ws",
        "fault": "none",
        "code": effect_code(root, label),
        "journal": str(root / (label + ".sqlite")),
        "race": str(gate),
    }
    create_journal(c["journal"])
    children = []
    try:
        # All four are alive and have verified the same native generation
        # before releasing the explicit contention barrier.
        for _ in range(4):
            children.append(launch(c))
        lines = await asyncio.gather(*(asyncio.to_thread(line, child) for child in children))
        assert lines == ["RACE_READY"] * 4
        assert all(child.poll() is None for child in children)
        assert effect_count(root, label) == 0
        conflict = await rerun({**c, "code": c["code"] + "\n# another source"})
        assert conflict == {"state": "CONFLICT", "receipt": None}
        assert effect_count(root, label) == 0
        gate.touch()
        results = [
            json.loads(value)
            for value in await asyncio.gather(
                *(asyncio.to_thread(line, child) for child in children)
            )
        ]
        assert all(
            code == 0
            for code in await asyncio.gather(
                *(asyncio.to_thread(child.wait, 10) for child in children)
            )
        )
        assert sum(r["dispatch_claimed"] is True for r in results) == 1
        assert all(r["state"] in ("DISPATCHING", "OBSERVED") for r in results)
        with db_open(c["journal"]) as db:
            row = snapshot(db, c)
            assert row["state"] == "OBSERVED"
            assert all(r["receipt"] in (None, row["receipt"]) for r in results)
        assert effect_count(root, label) == 1
        same = await rerun(c)
        assert same == {"state": "OBSERVED", "receipt": row["receipt"]}
        return {
            "simultaneous_verified_contenders": 4,
            "dispatch_claims": 1,
            "effects": 1,
            "conflicting_digest_denied": True,
            "immutable_receipt": True,
        }
    finally:
        gate.touch()
        for child in children:
            reap(child)
        await http.wait_model(connections=0, idle=True)


async def benchmark(c, http, z, root, index):
    routes = ("zmq", "ws", "queue")
    first_order = list(itertools.permutations(routes))[2 * index]
    w = WS(c)
    opened_at = time.perf_counter_ns()
    await w.open()
    await w.probe()
    open_ms = elapsed(opened_at)
    await http.wait_model(connections=1, idle=True)
    first, rows = {}, []
    try:
        for number, order in [(-1, first_order), *enumerate(itertools.permutations(routes))]:
            row = {}
            for mode in order:
                label = f"bench-{number + 1}-{mode}"
                code = effect_code(root, label)
                await http.wait_model(idle=True)
                before = server_resources(c)
                started, cpu = time.perf_counter_ns(), time.process_time_ns()
                assert z.probe() == c["generation"]
                t0 = time.perf_counter_ns()
                if mode == "zmq":
                    got = z.execute(code)
                elif mode == "ws":
                    got = await w.execute(code)
                else:
                    uid = await http.submit(code)
                    got = await http.poll(uid)
                operation_ms = elapsed(t0)
                assert z.probe() == c["generation"]
                assert got == expected(label) and effect_count(root, label) == 1
                wall = elapsed(started)
                client_cpu = (time.process_time_ns() - cpu) / 1e6
                after = server_resources(c)
                row[mode] = {
                    "end_to_end_ms": wall,
                    "operation_ms": operation_ms,
                    "client_cpu_ms": client_cpu,
                    "server_cpu_delta_ms": after["server"]["cpu_ms"] - before["server"]["cpu_ms"],
                    "kernel_cpu_delta_ms": after["kernel"]["cpu_ms"] - before["kernel"]["cpu_ms"],
                    "server_rss_kib": after["server"]["rss_kib"],
                    "kernel_rss_kib": after["kernel"]["rss_kib"],
                    "benchmark_client_rss_kib": after["benchmark_client"]["rss_kib"],
                }
            if number < 0:
                first = row
            else:
                rows.append(row)
    finally:
        w.close()
        await http.wait_model(connections=0, idle=True)
    return {
        "first": first,
        "warm": rows,
        "ws_open_ms": open_ms,
        "serial_ops_per_second": {
            mode: len(rows) * 1000 / sum(r[mode]["end_to_end_ms"] for r in rows) for mode in routes
        },
    }


async def suite(c):
    validate_endpoint(c)
    root = Path(c["fixture"])
    assert root.is_dir()
    http = HTTP(c)
    t0, cpu = time.perf_counter_ns(), time.process_time_ns()
    z = ZMQ(c)
    result = {
        "zmq_initial_ready_ms": elapsed(t0),
        "zmq_initial_cpu_ms": (time.process_time_ns() - cpu) / 1e6,
    }
    try:
        assert await http.model()
        # Browser isolation comes BEFORE benchmark warm WS and local queue.
        # Each independent kernel contributes one control / each intervention.
        result["offline"] = [
            await offline_control(c, http, z, root, mode)
            for mode in (
                "same-session-control",
                "current-product-probe",
                "direct-zmq-probe",
                "second-frontend",
            )
        ]
        result["busy_control_observation"] = await busy_control_observation(c, http, z, root)
        result["benchmark"] = await benchmark(c, http, z, root, c["cohort"])
        # Distribute real child SIGKILL cases across the three fixture kernels.
        matrix = (
            (("ws", "after-admission"), ("ws", "after-claim"), ("ws", "after-early")),
            (("ws", "after-observe"), ("ws", "after-commit"), ("queue", "lost-post-ack")),
            (("queue", "after-uid"), ("queue", "after-observe"), ("queue", "after-commit")),
        )
        result["faults"] = [
            await fault_case(c, http, z, root, route, stage) for route, stage in matrix[c["cohort"]]
        ]
        assert z.probe() == c["generation"]
        if c["cohort"] == 0:
            result["concurrent_claim"] = await concurrent_claim(c, http, root)
        if c["cohort"] == 2:
            # Deliberately restart the disposable fixture in the exact gap
            # between a successful old-generation probe and a simulated
            # stale dispatch. This counterfactual bypasses the product's normal
            # validation solely to expose the TOCTOU limit; it must not accept
            # a result from the replacement or retry the harmless marker code.
            import queue
            import zmq as zmq_module

            before_metadata = validate_connection(c)
            assert z.probe() == c["generation"]
            restarted = await http.request(http.base + "/restart", "POST", {})
            assert restarted.code == 200
            await http.wait_model(idle=True)
            after_metadata = validate_connection(c)
            same_connection = before_metadata == after_metadata
            label = "deliberate-replacement-race"
            try:
                _ = z.execute(effect_code(root, label))
            except AssertionError as e:
                assert str(e) == "matched wrong generation"
                observation = "wrong-generation-reply-rejected"
            except (queue.Empty, TimeoutError, zmq_module.ZMQError):
                observation = "no-valid-reply-observed"
            else:
                raise AssertionError("stale generation accepted replacement execution")
            finally:
                z.close()
            await http.wait_model(idle=True)
            effects = effect_count(root, label)
            assert effects in (0, 1)
            if effects:
                await wait_file(root / (label + ".done"))
            result["deliberate_generation_race"] = {
                "exact_rest_id_preserved": True,
                "connection_metadata_unchanged": same_connection,
                "stale_route_receipt_rejected": True,
                "controlled_fixture_effects": effects,
                "observation": observation,
                "automatic_replays": 0,
                "counterfactual_not_product_dispatch": True,
            }
            try:
                wrong = ZMQ(c)
            except AssertionError as e:
                assert str(e) == "kernel generation changed"
                result["same_id_replacement_denied"] = True
            else:
                wrong.close()
                raise AssertionError("same REST ID accepted a replacement kernel")
        result["client_self_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        result["client_self_total_cpu_ms"] = time.process_time_ns() / 1e6
        return result
    finally:
        z.close()
        http.close()


def selftest():
    with tempfile.TemporaryDirectory() as label:
        root = Path(label).resolve()
        state, runtime = root / "state", root / "state" / "runtime"
        state.mkdir(mode=0o700)
        runtime.mkdir(mode=0o700)
        c = {
            "url": "http://127.0.0.1:17893",
            "kernel": str(uuid.uuid4()),
            "token": "A" * 43,
            "generation": "fixture-generation",
            "environment": "a" * 64,
            "state": str(state),
            "label": "fixture",
            "route": "ws",
            "code": "fixed",
        }
        validate_endpoint(c)
        path = runtime / f"kernel-{c['kernel']}.json"
        good = {
            "ip": "127.0.0.1",
            "transport": "tcp",
            "signature_scheme": "hmac-sha256",
            "key": "invented-test-key",
            **dict(
                zip(
                    ("shell_port", "iopub_port", "stdin_port", "control_port", "hb_port"),
                    range(50001, 50006),
                )
            ),
        }
        path.write_text(canonical(good))
        path.chmod(0o600)
        assert validate_connection(c) == good

        def refused(op):
            try:
                op()
            except (AssertionError, OSError, ValueError):
                return
            raise AssertionError("unsafe fixture accepted")

        for patch in (
            {"ip": "192.0.2.1"},
            {"transport": "ipc"},
            {"key": ""},
            {"signature_scheme": "hmac-md5"},
            {"hb_port": 50001},
            {"hb_port": True},
        ):
            path.write_text(canonical({**good, **patch}))
            refused(lambda: validate_connection(c))
        path.write_text(canonical(good))
        path.chmod(0o644)
        refused(lambda: validate_connection(c))
        path.chmod(0o600)
        other = runtime / "other.json"
        path.rename(other)
        path.symlink_to(other)
        refused(lambda: validate_connection(c))
        path.unlink()
        other.rename(path)
        refused(lambda: validate_endpoint({**c, "url": "http://192.0.2.1:17893"}))
        refused(lambda: validate_endpoint({**c, "token": "bad"}))
        bad = {"parent_header": {"msg_id": "r", "session": "s"}, "header": {"session": "other"}}
        refused(lambda: matched(bad, "r", "s", c["generation"]))
        assert not matched(bad, "different", "s", c["generation"])
        c["journal"] = str(root / "journal.sqlite")
        create_journal(c["journal"])
        with db_open(c["journal"]) as db:
            assert admit(db, c) == "ADMITTED"
            assert admit(db, {**c, "code": "other"}) == "CONFLICT"
            assert claim_dispatch(db, c, "s", "r")
            assert not claim_dispatch(db, c, "s", "second")
            refused(lambda: update(db, c, "ADMITTED", "state='DISPATCHING'", ()))
            update(db, c, "DISPATCHING", "state='UNKNOWN'", ())
            assert admit(db, c) == "UNKNOWN"
            assert snapshot(db, c)["receipt"] is None
            refused(lambda: observe_receipt(db, c, "r", expected("fixture"), "test"))
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # Exercise actual fixture source without a Jupyter kernel, using an
        # invented temporary path and no network. It must write exactly once.
        source = effect_code(root, "selftest")
        output = subprocess.run(
            [sys.executable, "-I", "-c", source],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert output.stdout == expected("selftest") and effect_count(root, "selftest") == 1
        assert (root / "selftest.done").exists()
    print("ROUTE_FIXTURE_SELFTEST_OK")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--selftest"]:
            selftest()
        elif sys.argv[1:] == ["--offline-attach-worker"]:
            print(
                canonical(
                    asyncio.run(
                        asyncio.wait_for(offline_attach_worker(json.load(sys.stdin)), timeout=65)
                    )
                )
            )
        elif sys.argv[1:] == ["--fault-worker"]:
            asyncio.run(asyncio.wait_for(fault_worker(json.load(sys.stdin)), timeout=50))
        else:
            print(
                canonical(asyncio.run(asyncio.wait_for(suite(json.load(sys.stdin)), timeout=170)))
            )
    except BaseException as e:
        # Do not expose connection key, token, fixture source or traceback.
        frames = [
            f"{frame.name}:{frame.lineno}"
            for frame in traceback.extract_tb(e.__traceback__)
            if Path(frame.filename).name == Path(__file__).name
        ]
        print(
            "ROUTE_FIXTURE_FAILURE:" + type(e).__name__ + ":" + ",".join(frames),
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1) from None
"""


@pytest.mark.skipif(os.name != "posix", reason="Private POSIX fixture connection-file checks")
def test_native_route_experiment_fixture_contract(tmp_path: Path) -> None:
    """Execute validation, journal transitions and fixture side effect without kernel deps."""
    worker = tmp_path / "worker.py"
    _ = worker.write_text(_WORKER, encoding="utf-8")
    process = subprocess.run(  # noqa: S603 - fixed local fixture, no shell.
        [sys.executable, "-I", str(worker), "--selftest"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    assert process.stdout.strip() == "ROUTE_FIXTURE_SELFTEST_OK"


def run_worker(worker: Path, info: SessionInfo, token: str, context: tuple[Path, int, int]) -> str:
    fixture, cohort, server_pid = context
    assert info.kernel_generation is not None
    assert info.environment_fingerprint is not None
    config = {
        "url": info.url,
        "kernel": info.kernel_id,
        "generation": info.kernel_generation,
        "environment": info.environment_fingerprint,
        "state": info.state_dir,
        "token": token,
        "fixture": str(fixture),
        "cohort": cohort,
        "server_pid": server_pid,
        "product_probe": _PROBE,
    }
    start = time.perf_counter_ns()
    process = subprocess.run(  # noqa: S603 - selected interpreter and fixed fixture only.
        [info.python, "-I", str(worker)],
        input=json.dumps(config),
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert process.returncode == 0, process.stderr
    total_ms = (time.perf_counter_ns() - start) / 1e6
    return f"worker_total_ms={total_ms:.3f} {process.stdout}"


@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="POSIX process interruption fixture")
def test_real_native_local_queue_routes_and_interruption(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Three actual isolated kernels, 18 matched triplets and nine child SIGKILL boundaries."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    worker = tmp_path / "worker.py"
    _ = worker.write_text(_WORKER, encoding="utf-8")

    async def scenario() -> None:
        selected = await run_sync(inspect_environment, Path(python))
        assert selected.ready
        generations: set[str] = set()
        for cohort in range(3):
            fixture = tmp_path / f"fixture-{cohort}"
            fixture.mkdir(mode=0o700)
            project = fixture / "project"
            project.mkdir()
            manager = SessionManager(fixture / "state")
            try:
                start = time.perf_counter_ns()
                _ = await manager.start(project, selected)
                generation = await manager.generation(starting=True)
                info = manager.record_verified(generation, selected)
                assert generation not in generations
                generations.add(generation)
                startup_ms = (time.perf_counter_ns() - start) / 1e6
                assert manager._process is not None  # pyright: ignore[reportPrivateUsage]
                output = await run_sync(
                    run_worker,
                    worker,
                    info,
                    manager.token,
                    (fixture, cohort, manager._process.pid),  # pyright: ignore[reportPrivateUsage]
                )
                # Worker emits only aggregate numeric/Boolean fixture observations.
                with capsys.disabled():
                    print(  # noqa: T201 - bounded metrics only.
                        f"JUPYTER_REAL_ROUTE_COHORT {cohort} startup_ms={startup_ms:.3f} "
                        + output.strip()
                    )
            finally:
                await manager.stop()
        assert len(generations) == 3

    try:
        anyio.run(scenario)
    except Exception as exc:  # noqa: BLE001 - failed test without captured credentials.
        frames = [
            f"{frame.name}:{frame.lineno}"
            for frame in traceback.extract_tb(exc.__traceback__)
            if Path(frame.filename).name in {"test_native_routes.py", "kernel_identity.py"}
        ]
        reason = type(exc).__name__
        if isinstance(exc, AssertionError):
            raw = str(exc)
            if raw.startswith("ROUTE_FIXTURE_FAILURE:"):
                reason = raw.splitlines()[0]
        pytest.fail(reason + " at " + ",".join(frames), pytrace=False)


def tool_text(response: CallToolResult) -> str:
    return "\n".join(item.text for item in response.content if isinstance(item, TextContent))


async def start_detached_fixture(
    params: StdioServerParameters, project: Path, selected: str
) -> SessionInfo:
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=90)) as session,
    ):
        _ = await session.initialize()
        result = await session.call_tool(
            "start_session", {"project": str(project), "python_path": selected}
        )
        assert not result.isError, "actual fixture start was refused"
        try:
            info = SessionInfo.model_validate_json(tool_text(result))
            detached = await session.call_tool("detach_session", {})
            assert not detached.isError
        except BaseException:
            with anyio.CancelScope(shield=True):
                _ = await session.call_tool("stop_session", {})
            raise
        return info


async def actual_attach_detach(params: StdioServerParameters, info: SessionInfo) -> None:
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=90)) as session,
    ):
        _ = await session.initialize()
        attached = await session.call_tool(
            "attach_session",
            {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
        )
        assert not attached.isError, "verified attach was refused"
        assert SessionInfo.model_validate_json(tool_text(attached)) == info
        detached = await session.call_tool("detach_session", {})
        assert not detached.isError


def launch_offline_browser(
    worker: Path, info: SessionInfo, token: str, fixture: Path, *, hold_for_receipt: bool = False
) -> subprocess.Popen[str]:
    assert info.kernel_generation is not None
    assert info.environment_fingerprint is not None
    config = {
        "url": info.url,
        "kernel": info.kernel_id,
        "generation": info.kernel_generation,
        "environment": info.environment_fingerprint,
        "token": token,
        "state": info.state_dir,
        "fixture": str(fixture),
        "hold_for_receipt": hold_for_receipt,
    }
    process = subprocess.Popen(  # noqa: S603 - selected interpreter, fixed fixture.
        [info.python, "-I", str(worker), "--offline-attach-worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdin is not None
    try:
        _ = process.stdin.write(json.dumps(config))
        process.stdin.close()
    except BaseException:
        process.kill()
        _ = process.wait(timeout=5)
        raise
    return process


async def observe_full_attach(
    params: StdioServerParameters,
    info: SessionInfo,
    worker: Path,
    fixture: Path,
    *,
    inherited_runtime: bool,
) -> float:
    process: subprocess.Popen[str] | None = None
    try:
        token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
        process = await run_sync(launch_offline_browser, worker, info, token, fixture)
        with anyio.fail_after(30):
            while not (fixture / "offline-ready").is_file():
                assert process.poll() is None, "browser fixture failed before offline marker"
                await anyio.sleep(0.02)
        started = time.perf_counter_ns()
        assert params.env is not None
        actual = (
            params.model_copy(update={"env": {**params.env, "RUNTIME_ID": info.kernel_id}})
            if inherited_runtime
            else params
        )
        await actual_attach_detach(actual, info)
        attach_ms = (time.perf_counter_ns() - started) / 1e6
        (fixture / "reconnect-browser").touch()
        finished = await run_sync(lambda: process.wait(timeout=30))
        assert process.stdout is not None
        assert process.stderr is not None
        diagnostics = cast("str", process.stderr.read())
        assert finished == 0, diagnostics
        result = cast("object", json.loads(cast("str", process.stdout.read())))
        assert result == {
            "same_frontend_recovered": True,
            "late_output": True,
            "shell": True,
            "idle": True,
            "effects": 1,
        }
        # The worker's observation is verified before the elapsed value is used.
        return attach_ms
    finally:
        (fixture / "reconnect-browser").touch()
        if process is not None:
            if process.poll() is None:
                process.kill()
                _ = await run_sync(lambda: process.wait(timeout=5))
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
        await stop_saved_session(Path(info.state_dir))


@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="POSIX private local fixture")
@pytest.mark.parametrize("inherited_runtime", [False, True])
def test_real_full_controller_attach_preserves_offline_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    inherited_runtime: bool,
) -> None:
    """Real full start/attach/detach, same offline frontend's output is retained."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    project = tmp_path / "project"
    project.mkdir()
    fixture = tmp_path / "browser"
    fixture.mkdir(mode=0o700)
    worker = tmp_path / "worker.py"
    _ = worker.write_text(_WORKER, encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    # Always begin with a clean selected runtime. The second attach case
    # deliberately presents an inherited identity matching this fixture;
    # a local-only backend must not use it to eagerly open a new frontend.
    _ = env.pop("RUNTIME_ID", None)
    _ = env.pop("DOCUMENT_ID", None)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "jupyter_live_mcp", "serve"],
        cwd=str(project),
        env=env,
    )

    async def scenario() -> None:
        selected = await run_sync(inspect_environment, Path(python))
        assert selected.ready
        info = await start_detached_fixture(params, project, selected.python)
        attach_ms = await observe_full_attach(
            params, info, worker, fixture, inherited_runtime=inherited_runtime
        )
        prefix = f"JUPYTER_FULL_ATTACH_BROWSER inherited_runtime={inherited_runtime}"
        with capsys.disabled():
            print(  # noqa: T201 - bounded proof only.
                prefix, f"attach_detach_ms={attach_ms:.3f}", "recovered=1 effects=1"
            )

    try:
        anyio.run(scenario)
    except Exception as exc:  # noqa: BLE001 - actual test failure, no captured credentials.
        frames = [
            f"{frame.name}:{frame.lineno}"
            for frame in traceback.extract_tb(exc.__traceback__)
            if Path(frame.filename).name == "test_native_routes.py"
        ]
        reason = type(exc).__name__
        if isinstance(exc, AssertionError) and str(exc).startswith("ROUTE_FIXTURE_FAILURE:"):
            reason = str(exc).splitlines()[0]
        pytest.fail(reason + " at " + ",".join(frames), pytrace=False)


async def _submit_detached_receipt(
    params: StdioServerParameters, info: SessionInfo, code: str
) -> ExecutionRecord:
    op = str(uuid.uuid4())
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=90)) as session,
    ):
        _ = await session.initialize()
        attached = await session.call_tool(
            "attach_session",
            {"state_dir": info.state_dir, "project": info.project, "python_path": info.python},
        )
        assert not attached.isError, tool_text(attached)
        response = await session.call_tool(
            "submit_tracked_code", {"operation_id": op, "code": code}
        )
        assert not response.isError, tool_text(response)
        pending = ExecutionRecord.model_validate_json(tool_text(response))
        assert pending.state == "SUBMITTED"
        assert pending.uid is not None
        detached = await session.call_tool("detach_session", {})
        assert not detached.isError, tool_text(detached)
        return pending


async def _saved_observe(
    session: ClientSession, info: SessionInfo, pending: ExecutionRecord
) -> ExecutionRecord:
    response = await session.call_tool(
        "reconcile_saved_execution",
        {
            "state_dir": info.state_dir,
            "project": info.project,
            "python_path": info.python,
            "operation_id": pending.id,
        },
    )
    assert not response.isError, tool_text(response)
    observed = ExecutionRecord.model_validate_json(tool_text(response))
    assert observed.uid == pending.uid
    assert observed.generation == info.kernel_generation
    state = await session.call_tool("session_info", {})
    assert not state.isError, tool_text(state)
    assert json.loads(tool_text(state)) == {"status": "selection_required"}
    available = await session.list_tools()
    assert "execute_code" not in {tool.name for tool in available.tools}
    return observed


async def _wait_saved_kernel(info: SessionInfo, token: str, state: str) -> None:
    with anyio.fail_after(15):
        async with create_client(info.url, token) as http:
            while True:
                model = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = model.raise_for_status()
                parsed = KernelInfo.model_validate_json(model.content)
                assert parsed.id == info.kernel_id
                if parsed.execution_state == state:
                    return
                await anyio.sleep(0.05)


def _assert_receipt_output(observed: ExecutionRecord, expected: str) -> None:
    assert observed.state == "OBSERVED"
    assert observed.receipt is not None
    assert observed.receipt.status == "ok"
    assert observed.receipt.outputs is not None
    assert any(
        isinstance(value, str) and value.strip() == expected
        for item in observed.receipt.outputs
        if item.get("output_type") == "stream"
        for value in [item.get("text")]
    )


async def _actual_busy_input_receipt(
    params: StdioServerParameters, info: SessionInfo, token: str
) -> None:
    prompt = "private synthetic input prompt"
    pending = await _submit_detached_receipt(
        params,
        info,
        f"""fixture_input = input({prompt!r})
print('input-fixture-ok' if fixture_input == 'fixture-response' else 'fixture-wrong')""",
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=90)) as session,
    ):
        _ = await session.initialize()
        with anyio.fail_after(25):
            while True:
                observed = await _saved_observe(session, info, pending)
                if observed.state == "NEEDS_INPUT":
                    break
                assert observed.state == "SUBMITTED"
                await anyio.sleep(0.1)
        assert observed.receipt is None
        assert prompt not in observed.model_dump_json()
        await _wait_saved_kernel(info, token, "busy")
        # Test-only independent explicit input reply, not provided by the MCP observation tool.
        async with create_client(info.url, token) as http:
            reply = await http.post(
                f"/api/kernels/{info.kernel_id}/input", json={"input": "fixture-response"}
            )
            assert reply.status_code == HTTPStatus.CREATED
        await _wait_saved_kernel(info, token, "idle")
        with anyio.fail_after(15):
            while True:
                terminal = await _saved_observe(session, info, pending)
                if terminal.state == "OBSERVED":
                    break
                assert terminal.state in {"SUBMITTED", "NEEDS_INPUT"}
                await anyio.sleep(0.05)
        _assert_receipt_output(terminal, "input-fixture-ok")


async def _busy_offline_browser_receipt(
    params: StdioServerParameters, info: SessionInfo, worker: Path, fixture: Path, token: str
) -> float:
    pending = await _submit_detached_receipt(params, info, "print('prior-receipt-ok')")
    await _wait_saved_kernel(info, token, "idle")
    process = await run_sync(
        partial(launch_offline_browser, worker, info, token, fixture, hold_for_receipt=True)
    )
    try:
        with anyio.fail_after(30):
            # diff-guard-ok: synchronize actual detached frontend with bounded filesystem fixture.
            while not await anyio.Path(fixture / "offline-ready").is_file():
                assert process.poll() is None, "browser fixture failed before busy marker"
                await anyio.sleep(0.02)
        started = time.perf_counter_ns()
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=90)) as session,
        ):
            _ = await session.initialize()
            observed = await _saved_observe(session, info, pending)
            _assert_receipt_output(observed, "prior-receipt-ok")
        observation_ms = (time.perf_counter_ns() - started) / 1e6
        await anyio.Path(fixture / "reconnect-browser").touch()
        finished = await run_sync(lambda: process.wait(timeout=30))
        assert process.stdout is not None
        assert process.stderr is not None
        diagnostics = cast("str", await run_sync(process.stderr.read))
        assert finished == 0, diagnostics
        result = cast("object", json.loads(cast("str", await run_sync(process.stdout.read))))
        assert result == {
            "same_frontend_recovered": True,
            "late_output": True,
            "shell": True,
            "idle": True,
            "effects": 1,
        }
        return observation_ms
    finally:
        await anyio.Path(fixture / "full-attach-browser.release").touch()
        if process.poll() is None:
            process.kill()
            _ = await run_sync(lambda: process.wait(timeout=5))
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()


async def _saved_replacement_denied(
    params: StdioServerParameters, info: SessionInfo, token: str
) -> None:
    pending = await _submit_detached_receipt(params, info, "print('old-generation-result')")
    await _wait_saved_kernel(info, token, "idle")
    async with create_client(info.url, token) as http:
        changed = await http.post(f"/api/kernels/{info.kernel_id}/restart", json={})
        _ = changed.raise_for_status()
        assert KernelInfo.model_validate_json(changed.content).id == info.kernel_id
    await _wait_saved_kernel(info, token, "idle")
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=90)) as session,
    ):
        _ = await session.initialize()
        stale = await session.call_tool(
            "reconcile_saved_execution",
            {
                "state_dir": info.state_dir,
                "project": info.project,
                "python_path": info.python,
                "operation_id": pending.id,
            },
        )
        assert stale.isError
        assert "generation changed" in tool_text(stale)
        local = await session.call_tool(
            "read_execution_receipt", {"state_dir": info.state_dir, "operation_id": pending.id}
        )
        assert not local.isError, tool_text(local)
        assert ExecutionRecord.model_validate_json(tool_text(local)) == pending


@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="POSIX private receipt and browser fixture")
def test_real_saved_receipt_input_offline_browser_and_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Actual busy input and another offline browser, exact old-generation rejection."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    project, fixture = tmp_path / "project", tmp_path / "browser"
    project.mkdir()
    fixture.mkdir(mode=0o700)
    worker = tmp_path / "worker.py"
    _ = worker.write_text(_WORKER, encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    _ = env.pop("RUNTIME_ID", None)
    _ = env.pop("DOCUMENT_ID", None)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "jupyter_live_mcp", "serve"],
        cwd=str(project),
        env=env,
    )

    async def scenario() -> None:
        selected = await run_sync(inspect_environment, Path(python))
        assert selected.ready
        info = await start_detached_fixture(params, project, selected.python)
        try:
            assert info.receipt_control_profile == "local-pinned-v1"
            token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
            await _actual_busy_input_receipt(params, info, token)
            observation_ms = await _busy_offline_browser_receipt(
                params, info, worker, fixture, token
            )
            await _saved_replacement_denied(params, info, token)
        finally:
            await stop_saved_session(Path(info.state_dir))
        with capsys.disabled():
            # diff-guard-ok: aggregate actual fixture outcomes, no prompt or sensitive output.
            print(  # noqa: T201 - bounded proof only.
                "JUPYTER_BUSY_RECEIPT_BROWSER_INPUT input_observed=1 explicit_fixture_reply=1",
                "offline_browser_recovered=1 effects=1 same_id_replacement_denied=1",
                "no_backend_attachment=1 saved_receipt_ms=" + f"{observation_ms:.3f}",
            )

    try:
        anyio.run(scenario)
    # diff-guard-ok: preserve real failure while never exposing a fixture bearer or connection key.
    except Exception as exc:  # noqa: BLE001 - sanitize actual fixture failures as existing test.
        frames = [
            f"{frame.name}:{frame.lineno}"
            for frame in traceback.extract_tb(exc.__traceback__)
            if Path(frame.filename).name == "test_native_routes.py"
        ]
        pytest.fail(type(exc).__name__ + " at " + ",".join(frames), pytrace=False)
