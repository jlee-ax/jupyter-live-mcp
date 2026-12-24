# Copyright (c) 2026 jlee-ax
"""Read and explicitly stop preserved sessions using authenticated loopback requests."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

import anyio
import httpx2
from anyio.to_thread import run_sync
from platformdirs import user_state_path
from pydantic import ValidationError

from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError

LOGGER = logging.getLogger(__name__)


def saved_sessions() -> list[SessionInfo]:
    """List readable preserved-session metadata without reading tokens.

    Warn about damaged records without hiding other usable sessions or removing
    files that may belong to a still-running Jupyter process.
    """
    root = user_state_path("jupyter-live-mcp")
    sessions: list[SessionInfo] = []
    for path in sorted(root.glob("session-*/session.json")):
        try:
            if not (path.parent / "token").is_file():
                continue
            info = SessionInfo.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValidationError):
            # Do not log validation details: malformed metadata can contain secrets.
            LOGGER.warning("Skipping inaccessible or invalid saved session: %s", path.parent)
            continue
        sessions.append(info)
    return sessions


def _load(state_dir: Path) -> tuple[SessionInfo, str]:
    try:
        state = state_dir.resolve(strict=True)
        info = SessionInfo.model_validate_json((state / "session.json").read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError):
        # Parser/decoder errors may embed the raw metadata, including secrets.
        message = "Saved session metadata is missing, unreadable or invalid."
        raise SessionRuntimeError(message) from None
    try:
        port = urlsplit(info.url).port
    except ValueError:
        port = None
    # Runtime always saves the exact loopback host and allocated numeric port.
    # Compare the original URL as well: urlsplit can discard control characters.
    if (
        port is None
        or port == 0
        or info.url
        not in {
            f"http://127.0.0.1:{port}",
            f"http://127.0.0.1:{port}/",
        }
    ):
        message = "Saved session address must be an unauthenticated loopback URL."
        raise SessionRuntimeError(message)
    try:
        matching_paths = (
            Path(info.state_dir).resolve() == state
            and Path(info.token_file).resolve() == state / "token"
        )
    except (OSError, RuntimeError, ValueError):
        matching_paths = False
    if not matching_paths:
        message = "Saved session paths do not match the selected state directory."
        raise SessionRuntimeError(message)
    try:
        token = (state / "token").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        message = "Saved session token is missing or unreadable."
        raise SessionRuntimeError(message) from None
    # SessionManager has always generated secrets.token_urlsafe(32). Reject
    # damaged readable tokens before HTTP header construction can expose them.
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token) is None:
        message = "Saved session token is invalid."
        raise SessionRuntimeError(message)
    return info, token


async def stop_saved_session(state_dir: Path) -> None:
    """Stop an explicitly chosen saved session without terminating unrelated processes."""
    info, token = await run_sync(_load, state_dir)
    try:
        async with create_client(info.url, token) as client:
            response = await client.post("/api/shutdown")
            _ = response.raise_for_status()
            with anyio.fail_after(15):
                while True:
                    try:
                        _ = await client.get("/api/status")
                    except httpx2.ConnectError:
                        break
                    except (httpx2.ReadError, httpx2.RemoteProtocolError):
                        await anyio.sleep(0.1)
                        continue
                    await anyio.sleep(0.1)
    except (httpx2.HTTPError, TimeoutError):
        # An error may follow an accepted shutdown request. Do not claim
        # success or delete the credential until the shutdown is confirmed.
        message = "Could not confirm saved session shutdown; its token was retained."
        raise SessionRuntimeError(message) from None
    try:
        await run_sync(lambda: (state_dir / "token").unlink(missing_ok=True))
    except OSError:
        message = "Saved session stopped, but its token could not be removed."
        raise SessionRuntimeError(message) from None
