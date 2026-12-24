# Copyright (c) 2026 jlee-ax
"""Private opt-in controller discovery, version handshake and transparent stdio relay."""

from __future__ import annotations

import hashlib
import hmac
import importlib.metadata
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal

from platformdirs import user_state_path
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.session_registry import SessionLease, private_state_root

if TYPE_CHECKING:
    from collections.abc import Generator

Mode = Literal["relay", "status", "stop"]
Code = Literal["OK", "BUSY", "VERSION_MISMATCH", "ENVIRONMENT_MISMATCH", "STOPPING"]
Epoch = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Version = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
START_TIMEOUT = 45.0
AUTH_TIMEOUT = 5.0
AUTH_LIMIT = 16384
MAX_CWD = 4096
_SHELL_BOOKKEEPING = frozenset({"PWD", "OLDPWD", "SHLVL", "_"})


class DaemonError(RuntimeError):
    """An actionable daemon error that never reflects private handshake data."""


class Endpoint(BaseModel):
    """A private, immutable descriptor of one current daemon instance."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True, frozen=True)
    protocol: Literal[1] = 1
    port: Annotated[int, Field(ge=1, le=65535)]
    pid: Annotated[int, Field(gt=0)]
    epoch: Epoch
    version: Version


class ClientChallenge(BaseModel):
    """Fresh nonce; never send a credential to an unverified loopback listener."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True, frozen=True)
    protocol: Literal[1] = 1
    epoch: Epoch
    nonce: Epoch


class ServerChallenge(BaseModel):
    """Authenticate this endpoint before the relay sends project or MCP data."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True, frozen=True)
    protocol: Literal[1] = 1
    epoch: Epoch
    version: Version
    nonce: Epoch
    proof: Version = Field(repr=False)


class Hello(BaseModel):
    """Authenticate before any MCP bytes cross the private connection."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True, frozen=True)
    protocol: Literal[1] = 1
    epoch: Epoch
    version: Version
    proof: Version = Field(repr=False)
    mode: Mode
    cwd: Annotated[str, Field(max_length=MAX_CWD)] | None = None
    environment: Version | None = Field(default=None, repr=False)


class HelloReply(BaseModel):
    """Return bounded connection status, not any user or credential data."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", strict=True, frozen=True)
    ok: bool
    code: Code
    epoch: Epoch
    version: Version
    active: Annotated[int, Field(ge=0)]


def _proof(token: str, *parts: object) -> str:
    encoded = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(token.encode("ascii"), encoded, hashlib.sha256).hexdigest()


def server_challenge(endpoint: Endpoint, token: str, request: ClientChallenge) -> ServerChallenge:
    """Produce a fresh endpoint-bound server proof for this connection only."""
    nonce = secrets.token_hex(16)
    return ServerChallenge(
        epoch=endpoint.epoch,
        version=endpoint.version,
        nonce=nonce,
        proof=_proof(
            token, "controller-server-v1", request.nonce, endpoint.epoch, endpoint.version, nonce
        ),
    )


def authentic_server(
    endpoint: Endpoint, token: str, request: ClientChallenge, challenge: ServerChallenge
) -> bool:
    """Reject an impostor, mismatched endpoint or replayed server proof."""
    expected = _proof(
        token,
        "controller-server-v1",
        request.nonce,
        endpoint.epoch,
        endpoint.version,
        challenge.nonce,
    )
    return (
        challenge.epoch == endpoint.epoch
        and challenge.version == endpoint.version
        and hmac.compare_digest(challenge.proof, expected)
    )


def client_proof(
    token: str, request: ClientChallenge, challenge: ServerChallenge, hello: Hello
) -> str:
    """Bind a relay or admin request to both fresh connection nonces."""
    return _proof(
        token,
        "controller-client-v1",
        request.nonce,
        challenge.nonce,
        hello.model_dump(mode="json", exclude={"proof"}),
    )


@lru_cache(maxsize=1)
def compatibility_version() -> str:
    """Detect source and core runtime differences even on an unversioned checkout."""
    digest = hashlib.sha256()
    digest.update(sys.version.encode())
    package = Path(__file__).resolve().parent
    for path in sorted(package.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    for name in ("mcp", "anyio", "pydantic", "httpx2", "typer", "packaging", "platformdirs"):
        digest.update(name.encode())
        digest.update(importlib.metadata.version(name).encode())
    return digest.hexdigest()


def environment_identity() -> str:
    """Bind relay reuse to the same tool interpreter and inherited tool environment."""
    # Shell bookkeeping differs after cd, but tool lookup, user configuration,
    # Python selection and credentials must not silently inherit another client.
    environment = {key: value for key, value in os.environ.items() if key not in _SHELL_BOOKKEEPING}
    encoded = json.dumps([sys.executable, sys.prefix, sorted(environment.items())])
    return hashlib.sha256(encoded.encode()).hexdigest()


def daemon_home(state_root: Path | None = None) -> Path:
    """Allocate only owner-private POSIX daemon state, separate from session tokens."""
    if os.name != "posix":
        message = (
            "Persistent controller mode requires verified POSIX private state. Use direct serve."
        )
        raise DaemonError(message)
    root = state_root or user_state_path("jupyter-live-mcp")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = private_state_root(root)
    home = root / "controller-daemon"
    home.mkdir(mode=0o700, exist_ok=True)
    home = private_state_root(home)
    for name in ("startup", "owner"):
        child = home / name
        child.mkdir(mode=0o700, exist_ok=True)
        _ = private_state_root(child)
    return home


def _private_read(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        message = "Persistent controller metadata is not a private regular file."
        raise DaemonError(message)
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        message = "Persistent controller metadata has invalid size."
        raise DaemonError(message)
    return data


def _atomic_private_write(path: Path, data: bytes) -> None:
    name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".daemon-", delete=False
        ) as stream:
            name = stream.name
            _ = stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _ = Path(name).replace(path)
        name = None
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


def read_endpoint(home: Path) -> tuple[Endpoint, str]:
    """Validate a descriptor and its separate owner-only capability file."""
    try:
        endpoint = Endpoint.model_validate_json(_private_read(home / "endpoint.json", AUTH_LIMIT))
        token = _private_read(home / "token", 43).decode("ascii")
    except (ValidationError, UnicodeError):
        message = "Persistent controller metadata is invalid."
        raise DaemonError(message) from None
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None:
        message = "Persistent controller credential is invalid."
        raise DaemonError(message)
    return endpoint, token


def publish_endpoint(home: Path, endpoint: Endpoint, token: str) -> None:
    """Publish a new descriptor only while the daemon owns its lifetime lock."""
    _atomic_private_write(home / "token", token.encode("ascii"))
    _atomic_private_write(home / "endpoint.json", endpoint.model_dump_json().encode())


def clear_endpoint(home: Path, epoch: str) -> None:
    """Remove only this daemon's metadata; never touch any Jupyter session."""
    try:
        endpoint, _token = read_endpoint(home)
        if endpoint.epoch == epoch:
            (home / "endpoint.json").unlink(missing_ok=True)
            (home / "token").unlink(missing_ok=True)
    except (OSError, DaemonError):
        pass


def owner_busy(home: Path) -> bool:
    """Treat an unavailable owner lock as live or unknown, never as replaceable."""
    try:
        lease = SessionLease.acquire(home / "owner")
    except SessionRuntimeError:
        return True
    lease.close()
    return False


@contextmanager
def _startup_gate(home: Path) -> Generator[None]:
    deadline = time.monotonic() + START_TIMEOUT
    while True:
        try:
            lease = SessionLease.acquire(home / "startup")
            break
        except SessionRuntimeError:
            if time.monotonic() >= deadline:
                message = "Persistent controller startup is busy or unavailable."
                raise DaemonError(message) from None
            time.sleep(0.1)
    try:
        yield
    finally:
        lease.close()


def _read_line(conn: socket.socket) -> bytes:
    output = bytearray()
    deadline = time.monotonic() + AUTH_TIMEOUT
    while len(output) < AUTH_LIMIT:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        conn.settimeout(remaining)
        chunk = conn.recv(1)
        if chunk == b"\n":
            return bytes(output)
        if not chunk:
            break
        output.extend(chunk)
    message = "Persistent controller did not provide a valid handshake."
    raise DaemonError(message)


def connect_daemon(endpoint: Endpoint, token: str, mode: Mode) -> tuple[socket.socket, HelloReply]:
    """Connect only to canonical loopback, never silently accept incompatible code."""
    version = compatibility_version()
    if mode == "relay" and endpoint.version != version:
        message = "Controller version changed. Stop the idle daemon explicitly before reconnecting."
        raise DaemonError(message)
    hello = Hello(
        epoch=endpoint.epoch,
        version=version,
        proof="0" * 64,
        mode=mode,
        cwd=str(Path.cwd().resolve(strict=True)) if mode == "relay" else None,
        environment=environment_identity() if mode == "relay" else None,
    )
    conn = socket.create_connection(("127.0.0.1", endpoint.port), timeout=AUTH_TIMEOUT)
    success = False
    try:
        request = ClientChallenge(epoch=endpoint.epoch, nonce=secrets.token_hex(16))
        conn.sendall(request.model_dump_json().encode() + b"\n")
        try:
            challenge = ServerChallenge.model_validate_json(_read_line(conn))
            if not authentic_server(endpoint, token, request, challenge):
                message = "Persistent controller endpoint authentication failed."
                raise DaemonError(message)
            hello = hello.model_copy(
                update={"proof": client_proof(token, request, challenge, hello)}
            )
            conn.sendall(hello.model_dump_json().encode() + b"\n")
            reply = HelloReply.model_validate_json(_read_line(conn))
        except ValidationError:
            message = "Persistent controller handshake is invalid."
            raise DaemonError(message) from None
        if reply.epoch != endpoint.epoch or reply.version != endpoint.version:
            message = "Persistent controller identity has changed."
            raise DaemonError(message)
        if not reply.ok or reply.code != "OK":
            messages = {
                "BUSY": "Persistent controller still has connected clients; it was not stopped.",
                "VERSION_MISMATCH": "Persistent controller version differs; reconnect was refused.",
                "ENVIRONMENT_MISMATCH": (
                    "Tool environment differs. Stop the idle daemon or use direct serve."
                ),
                "STOPPING": "Persistent controller is stopping. Retry after it exits.",
                "OK": "Persistent controller rejected the request.",
            }
            raise DaemonError(messages[reply.code])
        conn.settimeout(None)
        success = True
        return conn, reply
    finally:
        if not success:
            conn.close()


def _launch(home: Path, epoch: str) -> subprocess.Popen[bytes]:
    # Use the already selected tool-package source, never arbitrary PYTHONPATH
    # from the analysis project. -I still uses this interpreter's installed dependencies.
    package_parent = str(Path(__file__).resolve().parent.parent)
    script = " ".join(
        (
            f"import sys; sys.path.insert(0, {package_parent!r});",
            "from jupyter_live_mcp.local_daemon import main; main()",
        )
    )
    return subprocess.Popen(  # noqa: S603 - own tool interpreter and package, no shell.
        [sys.executable, "-I", "-c", script, epoch],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=home,
        env={key: value for key, value in os.environ.items() if key not in _SHELL_BOOKKEEPING},
        start_new_session=True,
    )


def _start_and_connect(home: Path) -> socket.socket:
    epoch = uuid.uuid4().hex
    child = _launch(home, epoch)
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline and child.poll() is None:
        try:
            endpoint, token = read_endpoint(home)
        except (FileNotFoundError, DaemonError):
            pass
        else:
            if endpoint.epoch == epoch and owner_busy(home):
                conn, _reply = connect_daemon(endpoint, token, "relay")
                return conn
        time.sleep(0.1)
    # Never terminate a potentially live daemon on an ambiguous startup timeout.
    message = "Persistent controller startup could not be confirmed. No runtime was replaced."
    raise DaemonError(message)


def open_persistent_controller() -> socket.socket:
    """Serialize daemon startup; refuse live incompatible or unverifiable instances."""
    home = daemon_home()
    with _startup_gate(home):
        if not owner_busy(home):
            return _start_and_connect(home)
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            try:
                endpoint, token = read_endpoint(home)
            except FileNotFoundError:
                if not owner_busy(home):
                    return _start_and_connect(home)
                time.sleep(0.1)
                continue
            conn, _reply = connect_daemon(endpoint, token, "relay")
            return conn
        message = "Persistent controller owns its lock but did not publish valid state."
        raise DaemonError(message)


def serve_persistent() -> None:
    """Relay raw stdio bytes; never interpret or retry MCP requests here."""
    with open_persistent_controller() as conn:

        def pump_input() -> None:
            try:
                while chunk := os.read(0, 65536):
                    conn.sendall(chunk)
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    conn.shutdown(socket.SHUT_WR)

        threading.Thread(target=pump_input, daemon=True).start()
        try:
            while chunk := conn.recv(65536):
                view = memoryview(chunk)
                while view:
                    view = view[os.write(1, view) :]
        except OSError:
            pass


def daemon_status(*, stop: bool = False) -> dict[str, bool | int | str]:
    """Observe or explicitly stop an idle daemon without stopping Jupyter."""
    home = daemon_home()
    with _startup_gate(home):
        if not owner_busy(home):
            return {"running": False}
        endpoint, token = read_endpoint(home)
        conn, reply = connect_daemon(endpoint, token, "stop" if stop else "status")
        conn.close()
        if stop:
            deadline = time.monotonic() + AUTH_TIMEOUT
            while owner_busy(home) and time.monotonic() < deadline:
                time.sleep(0.05)
            if owner_busy(home):
                message = "Idle daemon shutdown was requested but could not be confirmed."
                raise DaemonError(message)
            return {"running": False, "stopped": True}
        return {"running": True, "active_clients": reply.active, "version": reply.version}
