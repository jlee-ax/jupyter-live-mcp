# Copyright (c) 2026 jlee-ax
"""Preloaded opt-in MCP transport; every connection retains its current lifecycle."""

from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
import sys
from pathlib import Path

import anyio
from anyio.abc import SocketAttribute
from anyio.streams.buffered import BufferedByteReceiveStream
from mcp.server.lowlevel import NotificationOptions
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage
from pydantic import ValidationError

from jupyter_live_mcp.daemon_control import (
    AUTH_LIMIT,
    AUTH_TIMEOUT,
    ClientChallenge,
    Code,
    Endpoint,
    Hello,
    HelloReply,
    clear_endpoint,
    client_proof,
    compatibility_version,
    daemon_home,
    environment_identity,
    publish_endpoint,
    server_challenge,
)
from jupyter_live_mcp.environments import connection_working_dir
from jupyter_live_mcp.server import create_server
from jupyter_live_mcp.session_registry import SessionLease
from jupyter_live_mcp.shared_sessions import SessionPool

IDLE_SECONDS = 900.0
MAX_FRAME = 64 * 1024 * 1024
MAX_CLIENTS = 16
ARG_COUNT = 2
LOGGER = logging.getLogger(__name__)


class Daemon:
    """Coordinate only transport lifetime; do not retain per-client Jupyter control."""

    def __init__(
        self, endpoint: Endpoint, token: str, *, idle_seconds: float = IDLE_SECONDS
    ) -> None:
        """Bind a private endpoint and initialize independent connection accounting."""
        self.endpoint: Endpoint = endpoint
        self.token: str = token
        self.idle_seconds: float = idle_seconds
        self.active: int = 0
        self.last_idle: float = anyio.current_time()
        self.accepting: bool = True
        self.lock: anyio.Lock = anyio.Lock()
        self.shutdown: anyio.Event = anyio.Event()
        self.sessions: SessionPool = SessionPool()
        self.capacity: anyio.Semaphore = anyio.Semaphore(MAX_CLIENTS)

    def reply(self, *, ok: bool, code: Code) -> HelloReply:
        """Return bounded state/version information, never authentication data."""
        return HelloReply(
            ok=ok,
            code=code,
            epoch=self.endpoint.epoch,
            version=self.endpoint.version,
            active=self.active,
        )

    async def idle_monitor(self) -> None:
        """Never shut down a daemon while an authenticated connection is active."""
        while True:
            await anyio.sleep(min(1.0, self.idle_seconds))
            await self.sessions.expire(self.idle_seconds)
            async with self.lock:
                if self.active == 0 and anyio.current_time() - self.last_idle >= self.idle_seconds:
                    self.accepting = False
                    self.shutdown.set()
                    return

    async def handle(self, stream: anyio.abc.SocketStream) -> None:
        """Keep an untrusted transport failure isolated to its own connection."""
        async with stream:
            try:
                self.capacity.acquire_nowait()
            except anyio.WouldBlock:
                return
            try:
                await self._handle(stream)
            except Exception as error:  # noqa: BLE001 - isolate one malformed/aborted client.
                LOGGER.warning("Persistent controller connection closed: %s", type(error).__name__)
            finally:
                self.capacity.release()

    async def _authenticate(
        self, stream: anyio.abc.SocketStream, buffered: BufferedByteReceiveStream
    ) -> Hello | None:
        try:
            with anyio.fail_after(AUTH_TIMEOUT):
                request = ClientChallenge.model_validate_json(
                    await buffered.receive_until(b"\n", AUTH_LIMIT)
                )
                if request.epoch != self.endpoint.epoch:
                    return None
                challenge = server_challenge(self.endpoint, self.token, request)
                await stream.send(challenge.model_dump_json().encode() + b"\n")
                hello = Hello.model_validate_json(await buffered.receive_until(b"\n", AUTH_LIMIT))
        except (
            TimeoutError,
            ValidationError,
            anyio.EndOfStream,
            anyio.IncompleteRead,
            anyio.DelimiterNotFound,
        ):
            return None
        if hello.epoch != self.endpoint.epoch or not hmac.compare_digest(
            hello.proof, client_proof(self.token, request, challenge, hello)
        ):
            return None
        if not await anyio.to_thread.run_sync(self._valid_context, hello):
            return None
        return hello

    @staticmethod
    def _valid_context(hello: Hello) -> bool:
        if hello.mode != "relay":
            return hello.cwd is None and hello.environment is None
        if hello.cwd is None or hello.environment is None:
            return False
        try:
            cwd = Path(hello.cwd)
            return cwd.is_absolute() and str(cwd.resolve(strict=True)) == hello.cwd and cwd.is_dir()
        except (OSError, ValueError, RuntimeError):
            return False

    async def _admit(self, hello: Hello) -> tuple[HelloReply, bool, bool]:
        async with self.lock:
            if not self.accepting:
                return self.reply(ok=False, code="STOPPING"), False, False
            if hello.mode == "stop":
                if self.active:
                    return self.reply(ok=False, code="BUSY"), False, False
                self.accepting = False
                return self.reply(ok=True, code="OK"), False, True
            if hello.mode == "status":
                return self.reply(ok=True, code="OK"), False, False
            if (
                hello.version != self.endpoint.version
                or hello.environment != environment_identity()
            ):
                code: Code = (
                    "VERSION_MISMATCH"
                    if hello.version != self.endpoint.version
                    else "ENVIRONMENT_MISMATCH"
                )
                return self.reply(ok=False, code=code), False, False
            self.active += 1
            return self.reply(ok=True, code="OK"), True, False

    async def _handle(self, stream: anyio.abc.SocketStream) -> None:
        buffered = BufferedByteReceiveStream(stream)
        hello = await self._authenticate(stream, buffered)
        if hello is None:
            return
        reply, active, stop = await self._admit(hello)
        try:
            with anyio.fail_after(AUTH_TIMEOUT):
                await stream.send(reply.model_dump_json().encode() + b"\n")
            if active and hello.cwd is not None:
                context = connection_working_dir.set(Path(hello.cwd))
                try:
                    await self._serve_connection(stream, buffered)
                finally:
                    connection_working_dir.reset(context)
        finally:
            if stop:
                self.shutdown.set()
            if active:
                with anyio.CancelScope(shield=True):
                    async with self.lock:
                        self.active -= 1
                        if self.active == 0:
                            self.last_idle = anyio.current_time()

    async def _serve_connection(
        self, stream: anyio.abc.SocketStream, buffered: BufferedByteReceiveStream
    ) -> None:
        """Adapt one authenticated relay to its own official SDK server."""
        server = create_server(self.sessions)
        incoming_send, incoming = anyio.create_memory_object_stream[SessionMessage | Exception](0)
        outgoing, outgoing_receive = anyio.create_memory_object_stream[SessionMessage](0)

        async def reader() -> None:
            async with incoming_send:
                try:
                    while True:
                        line = await buffered.receive_until(b"\n", MAX_FRAME)
                        try:
                            message = SessionMessage(JSONRPCMessage.model_validate_json(line))
                        except ValidationError:
                            await incoming_send.send(ValueError("Invalid MCP frame."))
                            continue
                        await incoming_send.send(message)
                except (
                    anyio.EndOfStream,
                    anyio.IncompleteRead,
                    anyio.DelimiterNotFound,
                    anyio.ClosedResourceError,
                ):
                    pass

        async def writer() -> None:
            async with outgoing_receive:
                async for message in outgoing_receive:
                    data = message.message.model_dump_json(
                        by_alias=True, exclude_none=True
                    ).encode()
                    if len(data) > MAX_FRAME:
                        message_text = "MCP frame exceeds the persistent transport limit."
                        raise RuntimeError(message_text)
                    await stream.send(data + b"\n")

        async with anyio.create_task_group() as tasks:
            _ = tasks.start_soon(reader)
            _ = tasks.start_soon(writer)
            try:
                await server.run(
                    incoming,
                    outgoing,
                    server.create_initialization_options(
                        notification_options=NotificationOptions(tools_changed=True)
                    ),
                )
            finally:
                tasks.cancel_scope.cancel()


async def run_daemon(epoch: str) -> None:
    """Own exactly one daemon instance until explicit idle shutdown or OS exit."""
    if re.fullmatch(r"[a-f0-9]{32}", epoch) is None:
        message = "Invalid persistent controller epoch."
        raise RuntimeError(message)
    home = daemon_home()
    lease = SessionLease.acquire(home / "owner")
    try:
        listener = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=0)
        async with listener:
            port = listener.listeners[0].extra(SocketAttribute.local_port)  # noqa: S610 - AnyIO socket metadata.
            endpoint = Endpoint(
                port=port, pid=os.getpid(), epoch=epoch, version=compatibility_version()
            )
            token = secrets.token_urlsafe(32)
            daemon = Daemon(endpoint, token)
            publish_endpoint(home, endpoint, token)
            try:
                async with anyio.create_task_group() as tasks:
                    _ = tasks.start_soon(listener.serve, daemon.handle)
                    _ = tasks.start_soon(daemon.idle_monitor)
                    await daemon.shutdown.wait()
                    tasks.cancel_scope.cancel()
            finally:
                with anyio.CancelScope(shield=True):
                    await daemon.sessions.expire(0)
    finally:
        try:
            clear_endpoint(home, epoch)
        finally:
            lease.close()


def main() -> None:
    """Run the internal daemon without exposing credentials on stdout."""
    if len(sys.argv) != ARG_COUNT:
        raise SystemExit(2)
    anyio.run(run_daemon, sys.argv[1])
