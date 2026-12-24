# Copyright (c) 2026 jlee-ax
"""Observe the native Jupyter kernel process generation without executing user code."""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlsplit

import httpx2
from anyio.to_thread import run_sync
from pydantic import ValidationError

from jupyter_live_mcp.environments import connection_working_dir
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.runtime_models import KernelInfo, SessionRuntimeError

if TYPE_CHECKING:
    from jupyter_live_mcp.runtime_models import SessionInfo

# Run with the explicitly selected interpreter, which already has Tornado through
# Jupyter Server. The authentication token crosses stdin, never argv or logs.
# Only a correlated shell kernel_info_reply may supply the process-generation ID.
_PROBE: Final = """
import asyncio
import datetime
import json
import re
import sys
import uuid
from urllib.parse import quote
from tornado.httpclient import HTTPRequest
from tornado.websocket import websocket_connect

async def probe(config):
    client_id = uuid.uuid4().hex
    request_id = uuid.uuid4().hex
    uri = config["url"].replace("http://", "ws://", 1).rstrip("/")
    uri += "/api/kernels/" + quote(config["kernel_id"], safe="")
    uri += "/channels?session_id=" + client_id
    request = HTTPRequest(
        uri,
        headers={"Authorization": "token " + config["token"]},
        follow_redirects=False,
        connect_timeout=5,
        request_timeout=8,
    )
    socket = await websocket_connect(request)
    try:
        await socket.write_message(json.dumps({
            "header": {
                "msg_id": request_id, "msg_type": "kernel_info_request",
                "session": client_id, "username": "jupyter-live",
                "date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "version": "5.3",
            },
            "parent_header": {}, "metadata": {}, "content": {},
            "channel": "shell", "buffers": [],
        }))
        while True:
            raw = await socket.read_message()
            if raw is None:
                raise RuntimeError("closed")
            if not isinstance(raw, str):
                continue
            message = json.loads(raw)
            parent, header = message.get("parent_header", {}), message.get("header", {})
            if (message.get("channel") == "shell"
                and header.get("msg_type") == "kernel_info_reply"
                and parent.get("msg_id") == request_id
                and parent.get("session") == client_id
                and message.get("content", {}).get("status", "ok") == "ok"):
                generation = header.get("session")
                if isinstance(generation, str) and re.fullmatch(
                    r"[A-Za-z0-9_-]{1,128}", generation
                ):
                    return generation
                raise RuntimeError("invalid generation")
    finally:
        socket.close()

async def main():
    generation = await asyncio.wait_for(probe(json.load(sys.stdin)), timeout=12)
    print(json.dumps(generation))

asyncio.run(main())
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


def native_generation_probe(info: SessionInfo, token: str) -> str:
    """Probe the selected Python runtime through a bounded authenticated channel."""
    _validate_endpoint(info)
    _validate_credential(token)
    cwd = connection_working_dir.get()
    env = None if cwd is None else {**os.environ, "PWD": str(cwd)}
    try:
        process = subprocess.run(  # noqa: S603 - explicitly selected Python, no shell.
            [info.python, "-I", "-c", _PROBE],
            input=json.dumps({"url": info.url, "kernel_id": info.kernel_id, "token": token}),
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
    message = "Could not verify the live kernel generation; no replacement was started."
    raise SessionRuntimeError(message)


async def kernel_generation(info: SessionInfo, token: str, *, starting: bool = False) -> str:
    """Verify the exact authenticated kernel model and a fresh native reply.

    Busy existing kernels are not interrupted or probed behind ongoing execution.
    A newly launched kernel may still be transitioning to idle.
    """
    _validate_endpoint(info)
    _validate_credential(token)
    try:
        async with create_client(info.url, token) as client:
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
    if not starting and kernel.execution_state != "idle":
        message = "Kernel is busy or not ready; wait before verifying its generation."
        raise SessionRuntimeError(message)
    return await run_sync(native_generation_probe, info, token, abandon_on_cancel=True)
