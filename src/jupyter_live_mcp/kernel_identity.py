# Copyright (c) 2026 jlee-ax
"""Observe the native Jupyter kernel process generation without executing user code."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlsplit

import httpx2
from anyio.to_thread import run_sync
from pydantic import ValidationError

from jupyter_live_mcp.environments import connection_working_dir
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.runtime_models import KernelInfo, SessionRuntimeError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from jupyter_live_mcp.runtime_models import SessionInfo

# Busy control probes publish status frames. Only the tested local stack,
# launched with the pinned manager and untracked policy, is admitted. The
# list is the Jupyter Server 2.21.3 MappingKernelManager default; preserve
# its other defaults while explicitly preventing kernel_info status from
# overwriting the server's busy state.
RECEIPT_CONTROL_PROFILE: Final = "local-pinned-v1"
_RECEIPT_CONTROL_VERSIONS: Final = {
    "ipykernel": "7.4.0",
    "jupyter-server": "2.21.3",
    "jupyter-client": "8.10.0",
    "jupyter-server-nbmodel": "0.2.10",
}
_RECEIPT_UNTRACKED: Final = (
    "comm_info_request",
    "comm_info_reply",
    "kernel_info_request",
    "kernel_info_reply",
    "shutdown_request",
    "shutdown_reply",
    "interrupt_request",
    "interrupt_reply",
    "debug_request",
    "debug_reply",
    "stream",
    "display_data",
    "update_display_data",
    "execute_input",
    "execute_result",
    "error",
    "status",
    "clear_output",
    "debug_event",
    "input_request",
    "input_reply",
)
RECEIPT_CONTROL_ARGS: Final = (
    "--ServerApp.kernel_manager_class=jupyter_server.services.kernels.kernelmanager.AsyncMappingKernelManager",
    *(f"--MappingKernelManager.untracked_message_types={name}" for name in _RECEIPT_UNTRACKED),
)

_RECEIPT_CONTROL_VERSION_PROBE: Final = """
from importlib.metadata import version
import json, sys
print(json.dumps({p:version(p) for p in sys.argv[1:]}))
"""


def receipt_control_supported(python: str) -> bool:
    """Check the selected installed stack, without installation or executing notebook code."""
    cwd = connection_working_dir.get()
    env = None if cwd is None else {**os.environ, "PWD": str(cwd)}
    try:
        # diff-guard-ok: verified selected interpreter, fixed read-only package metadata probe.
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell.
            [
                python,
                "-I",
                "-c",
                _RECEIPT_CONTROL_VERSION_PROBE,
                *_RECEIPT_CONTROL_VERSIONS,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            cwd=cwd,
            env=env,
        )
        return cast("object", json.loads(result.stdout)) == _RECEIPT_CONTROL_VERSIONS
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


# This selected-interpreter probe uses Jupyter's existing private kernel
# connection file, not a new server WebSocket frontend. A fresh WS frontend
# can discard the offline output buffer of another JupyterLab client.
# The worker returns only the generation from a signed, correlated
# kernel_info_reply. The server token and native HMAC key never cross argv,
# worker stdout or the controller's error message.
_PROBE: Final = """
import json
import os
import re
import stat
import sys
import time
import uuid
from pathlib import Path

LIMIT = 16384

def private(info, directory):
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    reparse = getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    )
    if not kind or reparse:
        raise ValueError("invalid native connection path")
    if os.name == "posix" and (
        info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ValueError("nonprivate native connection path")

def read_fd(fd, current):
    before = os.fstat(fd)
    private(before, False)
    if not 0 < before.st_size <= LIMIT:
        raise ValueError("invalid native connection size")
    shared = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
    fields = (*shared, "st_ctime_ns")
    initial = None
    if os.name == "nt" and hasattr(before, "st_birthtime_ns"):
        # Windows Python 3.12 can expose creation time as path ctime and
        # metadata-change time as handle ctime. Compare each with its own
        # earlier snapshot and use the explicit birth time across views.
        initial = current()
        private(initial, False)
        fields = (*fields, "st_birthtime_ns")
        shared = (*shared, "st_birthtime_ns")
    else:
        shared = fields
    with os.fdopen(os.dup(fd), "rb") as stream:
        data = stream.read(LIMIT + 1)
    after, path = os.fstat(fd), current()
    private(path, False)

    def changed(left, right, names):
        return any(getattr(left, name) != getattr(right, name) for name in names)

    if (len(data) != before.st_size or changed(before, after, fields)
            or changed(after, path, shared)
            or (initial is not None and changed(initial, path, fields))):
        raise ValueError("native connection changed while reading")
    return data

def unique_object(items):
    obj = {}
    for key, value in items:
        if key in obj:
            raise ValueError("duplicate native connection field")
        obj[key] = value
    return obj

def read_connection(config):
    kernel = config["kernel_id"]
    if str(uuid.UUID(kernel)) != kernel:
        raise ValueError("invalid kernel id")
    state = Path(config["state_dir"])
    runtime = state / "runtime"
    if not state.is_absolute() or state.resolve(strict=True) != state:
        raise ValueError("noncanonical state")
    name = "kernel-" + kernel + ".json"
    if os.name == "posix":
        # Directory descriptors and no-follow prevent final-component and
        # runtime-directory symlink redirection. The state directory itself
        # was admitted by the controller's private session registry.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        state_fd = os.open(state, flags)
        try:
            private(os.fstat(state_fd), True)
            runtime_fd = os.open("runtime", flags, dir_fd=state_fd)
            try:
                private(os.fstat(runtime_fd), True)
                fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=runtime_fd,
                )
                try:
                    data = read_fd(fd, lambda: os.stat(
                        name, dir_fd=runtime_fd, follow_symlinks=False
                    ))
                finally:
                    os.close(fd)
            finally:
                os.close(runtime_fd)
        finally:
            os.close(state_fd)
    else:
        # Windows does not implement POSIX chmod or directory fd traversal.
        # Jupyter writes its connection file with its own user-restricted
        # DACL. Do not follow reparse points, and confirm the opened file
        # identity before and after reading. This does not inspect the DACL.
        for path in (state, runtime):
            private(path.lstat(), True)
            if path.resolve(strict=True) != path:
                raise ValueError("noncanonical runtime")
        path = runtime / name
        private(path.lstat(), False)
        if path.resolve(strict=True) != path:
            raise ValueError("noncanonical native connection")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            data = read_fd(fd, path.lstat)
        finally:
            os.close(fd)
    value = json.loads(data, object_pairs_hook=unique_object)
    if (value.get("transport") != "tcp" or value.get("ip") != "127.0.0.1"
            or value.get("signature_scheme") != "hmac-sha256"):
        raise ValueError("untrusted native transport")
    key = value.get("key")
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,1024}", key):
        raise ValueError("invalid native signing key")
    ports = [value.get(field) for field in (
        "shell_port", "iopub_port", "stdin_port", "control_port", "hb_port"
    )]
    if (any(type(port) is not int or not 1024 <= port <= 65535 for port in ports)
            or len(set(ports)) != 5):
        raise ValueError("invalid native ports")
    channel = config.get("channel", "shell")
    if channel not in ("shell", "control"):
        raise ValueError("invalid native observation channel")
    return value[channel + "_port"], key.encode("ascii")

def reply_generation(message, request):
    parent, header = message.get("parent_header", {}), message.get("header", {})
    if (parent.get("msg_id") != request["header"]["msg_id"]
            or parent.get("session") != request["header"]["session"]):
        return None
    if (header.get("msg_type") != "kernel_info_reply"
            or message.get("content", {}).get("status", "ok") != "ok"):
        raise ValueError("invalid native generation reply")
    generation = header.get("session")
    if not isinstance(generation, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", generation):
        raise ValueError("invalid native generation")
    return generation

def probe(config, context):
    # These packages are part of the selected Jupyter analysis environment,
    # not new dependencies of the tool environment.
    from jupyter_client.session import Session
    import zmq

    port, key = read_connection(config)
    session = Session(key=key, signature_scheme="hmac-sha256")
    sock = context.socket(zmq.DEALER)
    try:
        sock.setsockopt(zmq.IDENTITY, session.bsession)
        sock.setsockopt(zmq.LINGER, 0)
        sock.setsockopt(zmq.IMMEDIATE, 1)
        sock.setsockopt(zmq.SNDTIMEO, 4000)
        sock.setsockopt(zmq.RCVHWM, 16)
        sock.setsockopt(zmq.SNDHWM, 4)
        sock.setsockopt(zmq.MAXMSGSIZE, 1024 * 1024)
        sock.connect("tcp://127.0.0.1:" + str(port))
        request = session.msg("kernel_info_request")
        session.send(sock, request)
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if not sock.poll(max(1, int((end - time.monotonic()) * 1000)), zmq.POLLIN):
                break
            # Session.recv verifies HMAC and rejects invalid/repeated signatures.
            _, message = session.recv(sock)
            if message is None:
                continue
            generation = reply_generation(message, request)
            if generation is not None:
                return generation
        raise TimeoutError("native generation unavailable")
    finally:
        sock.close(linger=0)

if __name__ == "__main__":
    import zmq

    # Reuse only this isolated process's I/O thread. Each observation still
    # has its own connection file read, Session, DEALER socket and request.
    context = zmq.Context()
    try:
        if sys.argv[1:] == ["--leased"]:
            # The parent owns both ends of the lifetime of this private channel.
            # Each turn reads a new file and creates a new signed native exchange.
            for line in sys.stdin.buffer:
                ticket, request = json.loads(line)
                generation = probe(request, context)
                sys.stdout.buffer.write((ticket + ":" + generation + "\\n").encode("ascii"))
                sys.stdout.buffer.flush()
        else:
            print(json.dumps(probe(json.load(sys.stdin), context)))
    finally:
        context.term()
"""


def _validate_endpoint(info: SessionInfo) -> None:
    """Never send a credential outside a canonical authenticated loopback kernel route."""
    message = "Saved Jupyter loopback endpoint or kernel identifier is invalid."
    try:
        identity = str(uuid.UUID(info.kernel_id))
        port = urlsplit(info.url).port
    except ValueError:
        raise SessionRuntimeError(message) from None
    if (
        identity != info.kernel_id
        or not port
        or info.url
        not in {
            f"http://127.0.0.1:{port}",
            f"http://127.0.0.1:{port}/",
        }
    ):
        raise SessionRuntimeError(message)


def _validate_credential(token: str) -> None:
    """Reject malformed private tokens before HTTP header construction."""
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None:
        message = "Saved Jupyter authentication token is invalid."
        raise SessionRuntimeError(message)


_PROBE_TIMEOUT: Final = 15
_REPLY_LIMIT: Final = 32 + 1 + 128 + 1
_PROBE_FAILURE: Final = "Could not verify the live kernel generation; no replacement was started."


class GenerationObserver:
    """Reuse the status connection and selected Python, never a native proof.

    SessionManager serializes each complete REST + native observation with lease
    teardown. The worker has no public listener and cannot submit notebook code.
    A closed parent channel also terminates an idle worker after a host crash.
    """

    def __init__(self) -> None:
        """Allocate no process until the first authenticated kernel check."""
        self._client: httpx2.AsyncClient | None = None
        self._binding: tuple[str, str, str] | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._channel: socket.socket | None = None
        self._identity: tuple[str, int, int, int, int, Path, int, int] | None = None

    @asynccontextmanager
    async def status_client(
        self, info: SessionInfo, token: str
    ) -> AsyncGenerator[httpx2.AsyncClient, None]:
        """Reuse only this kernel's loopback connection, not cookies or responses."""
        binding = (info.url, info.kernel_id, token)
        if self._binding != binding:
            await self._close_client()
        if self._client is None:
            self._client = create_client(info.url, token)
            self._binding = binding
        client = self._client
        try:
            yield client
        finally:
            # An earlier successful login must not authorize a later request.
            client.cookies.clear()

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        self._binding = None
        if client is not None:
            await client.aclose()

    def _connect(self, python: str) -> socket.socket:
        cwd = connection_working_dir.get()
        folder = cwd if cwd is not None else Path.cwd()
        binary, directory = Path(python).stat(), folder.stat()
        identity = (
            python,
            binary.st_dev,
            binary.st_ino,
            binary.st_mtime_ns,
            binary.st_ctime_ns,
            folder,
            directory.st_dev,
            directory.st_ino,
        )
        if (
            self._identity == identity
            and self._process is not None
            and self._process.poll() is None
            and self._channel is not None
        ):
            return self._channel
        self._close()
        local, child = socket.socketpair()
        try:
            with child:
                # diff-guard-ok: fixed isolated probe, private IPC, no shell or token in argv.
                self._process = subprocess.Popen(  # noqa: S603
                    [python, "-I", "-c", _PROBE, "--leased"],
                    stdin=child.fileno(),
                    stdout=child.fileno(),
                    stderr=subprocess.DEVNULL,
                    cwd=cwd,
                    env=None if cwd is None else {**os.environ, "PWD": str(cwd)},
                )
        except BaseException:
            local.close()
            raise
        self._channel = local
        self._identity = identity
        return local

    def observe(self, info: SessionInfo) -> str:
        """Run only after the fresh authenticated model and idle check passed."""
        try:
            channel = self._connect(info.python)
            ticket = uuid.uuid4().hex
            request = {"state_dir": info.state_dir, "kernel_id": info.kernel_id}
            deadline = time.monotonic() + _PROBE_TIMEOUT
            channel.settimeout(_PROBE_TIMEOUT)
            channel.sendall(json.dumps([ticket, request]).encode("ascii") + b"\n")
            data = bytearray()
            # Count the correlation id, colon, bounded generation and newline.
            while len(data) < _REPLY_LIMIT and b"\n" not in data:
                channel.settimeout(max(0.0, deadline - time.monotonic()))
                chunk = channel.recv(_REPLY_LIMIT - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            # Correlate by exact equality. A per-request regex would compile a
            # new pattern for every UUID and evict unrelated cached patterns.
            received, _, generation = data.decode("ascii").partition(":")
            if received == ticket and re.fullmatch(r"[A-Za-z0-9_-]{1,128}\n", generation):
                return generation[:-1]
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        self._close()
        raise SessionRuntimeError(_PROBE_FAILURE)

    def _close(self) -> None:
        channel, process = self._channel, self._process
        self._channel = self._process = self._identity = None
        if channel is not None:
            channel.close()
        if process is not None:
            try:
                _ = process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                process.kill()
                _ = process.wait(timeout=5)

    async def aclose(self) -> None:
        """Reap the private child before releasing cooperative ownership."""
        try:
            await self._close_client()
        finally:
            if self._process is not None:
                await run_sync(self._close)


def native_generation_probe(info: SessionInfo, token: str, *, control: bool = False) -> str:
    """Observe a signed native reply without connecting a browser frontend."""
    _validate_endpoint(info)
    _validate_credential(token)
    cwd = connection_working_dir.get()
    env = None if cwd is None else {**os.environ, "PWD": str(cwd)}
    request = {"state_dir": info.state_dir, "kernel_id": info.kernel_id}
    if control:
        request["channel"] = "control"
    try:
        process = subprocess.run(  # noqa: S603 - explicitly selected Python, no shell.
            [info.python, "-I", "-c", _PROBE],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
            cwd=cwd,
            env=env,
        )
        generation = cast("object", json.loads(process.stdout))
        if isinstance(generation, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", generation):
            return generation
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    raise SessionRuntimeError(_PROBE_FAILURE)


async def _kernel_model(
    info: SessionInfo, token: str, observer: GenerationObserver | None = None
) -> KernelInfo:
    """Read the exact authenticated, unchanged kernel model."""
    _validate_endpoint(info)
    _validate_credential(token)
    try:
        async with (
            create_client(info.url, token)
            if observer is None
            else observer.status_client(info, token)
        ) as client:
            response = await client.get(f"/api/kernels/{info.kernel_id}")
            if response.status_code == HTTPStatus.NOT_FOUND:
                message = "Saved kernel no longer exists; its memory cannot be reattached."
                raise SessionRuntimeError(message)
            if response.status_code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                message = "Saved Jupyter session authentication failed."
                raise SessionRuntimeError(message)
            _ = response.raise_for_status()
            kernel = KernelInfo.model_validate_json(response.content)
    except (httpx2.HTTPError, ValidationError):
        message = "Could not determine the saved kernel's live status."
        raise SessionRuntimeError(message) from None
    if kernel.id != info.kernel_id or kernel.name != info.kernel_name:
        message = "Saved Jupyter kernel identity does not match the current runtime."
        raise SessionRuntimeError(message)
    return kernel


class KernelBusyError(SessionRuntimeError):
    """An observed busy selected kernel cannot yet establish idle generation."""


async def kernel_generation(
    info: SessionInfo,
    token: str,
    *,
    starting: bool = False,
    observer: GenerationObserver | None = None,
) -> str:
    """Verify the exact authenticated kernel model and a fresh native shell reply.

    Busy existing kernels are not interrupted or probed behind ongoing execution.
    A newly launched kernel may still be transitioning to idle.
    """
    kernel = await _kernel_model(info, token, observer)
    if not starting and kernel.execution_state != "idle":
        message = "Kernel is busy or not ready; wait before verifying its generation."
        if kernel.execution_state == "busy":
            raise KernelBusyError(message)
        raise SessionRuntimeError(message)
    if observer is not None and os.name == "posix":
        return await run_sync(observer.observe, info)
    return await run_sync(native_generation_probe, info, token)


async def receipt_generation(info: SessionInfo, token: str) -> str:
    """Use the native control channel only for explicit receipt observation.

    This does not authorize a busy notebook attachment or a new execution.
    Do not abandon the bounded probe on cancellation: the transient lease
    must remain owned until its private socket has closed.
    """
    kernel = await _kernel_model(info, token)
    if kernel.execution_state not in {"idle", "busy"}:
        message = "Kernel is not ready for receipt observation."
        raise SessionRuntimeError(message)
    if info.receipt_control_profile == RECEIPT_CONTROL_PROFILE:
        if not await run_sync(receipt_control_supported, info.python):
            message = "The saved busy receipt observation stack no longer matches."
            raise SessionRuntimeError(message)
        return await run_sync(partial(native_generation_probe, info, token, control=True))
    if kernel.execution_state != "idle":
        message = "Busy receipt observation requires a supported managed runtime; wait for idle."
        raise SessionRuntimeError(message)
    # Older or incompatible sessions retain safe standalone *idle* observation.
    return await run_sync(native_generation_probe, info, token)
