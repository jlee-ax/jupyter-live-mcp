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
from jupyter_live_mcp.runtime_models import REGISTRY_VERSION, SessionInfo, SessionRuntimeError
from jupyter_live_mcp.session_registry import SessionLease, managed_state

LOGGER = logging.getLogger(__name__)


def saved_sessions(state_root: Path | None = None) -> list[SessionInfo]:
    """List readable preserved-session metadata without reading tokens.

    Warn about damaged records without hiding other usable sessions or removing
    files that may belong to a still-running Jupyter process.
    """
    root = state_root or user_state_path("jupyter-live-mcp")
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


def load_saved_session(state_dir: Path, *, v2_root: Path | None = None) -> tuple[SessionInfo, str]:
    """Read and validate saved loopback identity and its private credential."""
    try:
        state = state_dir.resolve(strict=True)
        info = SessionInfo.model_validate_json((state / "session.json").read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError):
        # Parser/decoder errors may embed the raw metadata, including secrets.
        message = "Saved session metadata is missing, unreadable or invalid."
        raise SessionRuntimeError(message) from None
    if v2_root is not None and (
        info.registry_version == REGISTRY_VERSION or (state / "controller-lock.sqlite").exists()
    ):
        state = managed_state(v2_root, state)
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


async def stop_saved_session(
    state_dir: Path,
    *,
    controlled: bool = False,
    state_root: Path | None = None,
    expected_info: SessionInfo | None = None,
    expected_token: str | None = None,
) -> None:
    """Stop a saved session; never compete with a live v2 controller."""
    root = None if controlled else state_root or user_state_path("jupyter-live-mcp")
    info, token = await run_sync(lambda: load_saved_session(state_dir, v2_root=root))
    lease: SessionLease | None = None
    if not controlled and (
        info.registry_version == REGISTRY_VERSION or (state_dir / "controller-lock.sqlite").exists()
    ):
        state = managed_state(state_root or user_state_path("jupyter-live-mcp"), state_dir)
        lease = SessionLease.acquire(state)
    try:
        if lease is not None:
            # Re-read after obtaining the cooperative lock; a concurrent owner
            # may have modified the record between the first read and acquisition.
            current, credential = await run_sync(
                lambda: load_saved_session(state_dir, v2_root=root)
            )
            if current != info or credential != token:
                message = "Saved session changed while acquiring its controller lock."
                raise SessionRuntimeError(message)
        if expected_info is not None and (info != expected_info or token != expected_token):
            message = "Attached session record or credential changed; shutdown was not sent."
            raise SessionRuntimeError(message)
        await _shutdown_saved(state_dir, info, token)
    finally:
        if lease is not None:
            lease.close()


async def _shutdown_saved(state_dir: Path, info: SessionInfo, token: str) -> None:
    try:
        async with create_client(info.url, token, polling=True) as client:
            # The server may stop accepting requests while a keep-alive
            # socket is still open. Confirm closure with a fresh connection.
            close = {"Connection": "close"}
            response = await client.post("/api/shutdown", headers=close)
            _ = response.raise_for_status()
            # A closed loopback port on Windows can take more than a
            # second to report refusal. A timeout never proves shutdown.
            status_timeout = httpx2.Timeout(15, connect=5)
            with anyio.fail_after(15):
                while True:
                    try:
                        _ = await client.get("/api/status", headers=close, timeout=status_timeout)
                    except httpx2.ConnectError:
                        break
                    except (httpx2.ReadError, httpx2.RemoteProtocolError, httpx2.ConnectTimeout):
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
