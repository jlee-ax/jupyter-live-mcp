# Copyright (c) 2026 jlee-ax
"""Own a Jupyter process launched with the user's explicitly selected Python."""

from __future__ import annotations

import importlib.resources
import json
import logging
import os
import secrets
import subprocess
import tempfile
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import anyio
import httpx2
from anyio.abc import SocketAttribute
from anyio.to_thread import run_sync
from platformdirs import user_state_path

from jupyter_live_mcp.document_profile import (
    DOCUMENT_PROFILE,
    DOCUMENT_ROUTE,
    DocumentOwner,
    document_profile_supported,
    document_server_config,
    install_document_sources,
    new_document_owner,
    revoke_document_owner,
)
from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.kernel_identity import (
    RECEIPT_CONTROL_ARGS,
    RECEIPT_CONTROL_PROFILE,
    GenerationObserver,
    kernel_generation,
    receipt_control_supported,
)
from jupyter_live_mcp.runtime_models import (
    REGISTRY_VERSION,
    BackendTarget,
    KernelInfo,
    SessionInfo,
    SessionRuntimeError,
)
from jupyter_live_mcp.saved_sessions import load_saved_session, saved_sessions, stop_saved_session
from jupyter_live_mcp.session_registry import (
    SessionLease,
    managed_state,
    private_state_root,
    write_session,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from jupyter_live_mcp.environment_models import EnvironmentInfo


_LOG = logging.getLogger(__name__)
_DOCUMENT_READY_TIMEOUT = 5.0
_DOCUMENT_READY_LIMIT = 512
# The pinned Jupyter client waits for 200 ms without IOPub traffic when
# establishing its first queue connection. Each kernel_info_request itself
# causes traffic. Give that drain a chance, even under tight status polling.
_QUEUE_DRAIN_SECONDS = 0.25


class SessionManager:
    """Mutable owner of one process; disconnecting deliberately preserves it."""

    def __init__(self, state_root: Path | None = None) -> None:
        """Allocate controller state without starting a server."""
        self._root: Path = state_root or user_state_path("jupyter-live-mcp")
        self._info: SessionInfo | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._token: str = ""
        self._observer: GenerationObserver = GenerationObserver()
        self._queue_started: str | None = None
        self._probe_after: float = 0.0
        self._state: Path | None = None
        self._lock: anyio.Lock = anyio.Lock()
        self._lease: SessionLease | None = None
        self._attached: bool = False
        self._receipt_control_profile: Literal["local-pinned-v1"] | None = None
        self._document_profile: Literal["local-document-v1"] | None = None
        self._document_owner: DocumentOwner | None = None

    @property
    def info(self) -> SessionInfo | None:
        """Return nonsecret identity, if startup has completed."""
        return self._info

    @property
    def token(self) -> str:
        """Return the credential for internal MCP transport only."""
        return self._token

    @property
    def document_owner(self) -> str:
        """Return only this selected lease's private adapter capability."""
        return self._document_owner.capability if self._document_owner is not None else ""

    async def start(
        self,
        project: Path,
        environment: EnvironmentInfo,
        *,
        preload: Callable[[BackendTarget, str], Awaitable[None]] | None = None,
    ) -> SessionInfo:
        """Start on explicit selection, or reuse the same owned live session."""
        async with self._lock:
            project = await run_sync(lambda: project.resolve(strict=True))
            if not project.is_dir() or not environment.ready:
                reason = "Select an existing project and a ready Python environment."
                raise SessionRuntimeError(reason)
            if self._info is not None:
                if self._info.project != str(project) or self._info.python != environment.python:
                    reason = "Stop the active session explicitly before changing selection."
                    raise SessionRuntimeError(reason)
                if not self._attached and (
                    self._process is None or self._process.poll() is not None
                ):
                    reason = "The owned Jupyter process exited. Stop it before restarting."
                    raise SessionRuntimeError(reason)
                return self._info
            self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._root = private_state_root(self._root)
            self._state = Path(tempfile.mkdtemp(prefix="session-", dir=self._root))
            self._token = secrets.token_urlsafe(32)
            success = False
            try:
                self._lease = SessionLease.acquire(self._state)
                self._receipt_control_profile = (
                    RECEIPT_CONTROL_PROFILE
                    if await run_sync(receipt_control_supported, environment.python)
                    else None
                )
                self._document_profile = (
                    DOCUMENT_PROFILE
                    if self._receipt_control_profile
                    and await self._document_supported(environment.python)
                    else None
                )
                legacy_config = self._prepare(project, environment)
                url = await self._start_server(environment, legacy_config, project, preload)
                async with create_client(url, self._token) as client:
                    response = await client.post("/api/kernels", json={"name": "jupyter-live"})
                    _ = response.raise_for_status()
                    kernel = KernelInfo.model_validate_json(response.content)
                    response = await client.get(f"/api/kernels/{kernel.id}")
                    _ = response.raise_for_status()
                    inspected = KernelInfo.model_validate_json(response.content)
                    if inspected.name != "jupyter-live" or inspected.id != kernel.id:
                        reason = "Jupyter did not activate the selected kernelspec."
                        raise SessionRuntimeError(reason)
                self._info = SessionInfo(
                    project=str(project),
                    python=environment.python,
                    prefix=environment.prefix,
                    url=url,
                    token_file=str(self._state / "token"),
                    kernel_id=kernel.id,
                    kernel_name=kernel.name,
                    state_dir=str(self._state),
                    registry_version=REGISTRY_VERSION,
                    receipt_control_profile=self._receipt_control_profile,
                    document_profile=self._document_profile,
                )
                write_session(self._state, self._info)
                success = True
                return self._info
            finally:
                if not success:
                    with anyio.CancelScope(shield=True):
                        await self._terminate()
                        await self._clear()

    @staticmethod
    async def _document_supported(python: str) -> bool:
        try:
            return await run_sync(document_profile_supported, python)
        except (OSError, ValueError, SessionRuntimeError):
            return False

    async def _document_ready(self, url: str) -> bool:
        if self._document_profile != DOCUMENT_PROFILE:
            return True
        try:
            with anyio.fail_after(_DOCUMENT_READY_TIMEOUT):
                async with create_client(url, self._token) as client:
                    # Probe only the fixed private route's exact denial. No
                    # owner header, selected kernel, binding or mutation.
                    response = await client.post(DOCUMENT_ROUTE, json={})
            return (
                response.status_code == HTTPStatus.CONFLICT
                and response.headers.get("content-type", "").partition(";")[0] == "application/json"
                and len(response.content) <= _DOCUMENT_READY_LIMIT
                and cast("object", response.json())
                == {"message": "Document continuity is unverified", "reason": None}
            )
        except (httpx2.HTTPError, ValueError, TimeoutError):
            return False

    async def _start_server(
        self,
        environment: EnvironmentInfo,
        legacy_config: str,
        project: Path,
        preload: Callable[[BackendTarget, str], Awaitable[None]] | None,
    ) -> str:
        """Only retry failed startup before creating any selected kernel."""
        for _attempt in range(3):
            async with await anyio.create_tcp_listener(
                local_host="127.0.0.1", local_port=0
            ) as reservation:
                port = reservation.extra(SocketAttribute.local_port)  # noqa: S610
            self._launch(environment, port)
            url = f"http://127.0.0.1:{port}"
            if preload and self._document_profile == DOCUMENT_PROFILE and self._state:
                target = BackendTarget(
                    project=str(project),
                    python=environment.python,
                    state_dir=str(self._state),
                    url=url,
                )
                await preload(target, self._token)
            if await self._ready(url) and await self._document_ready(url):
                return url
            await self._terminate()
            if self._document_profile == DOCUMENT_PROFILE:
                # The optional extension did not prove readiness. Fall back
                # before any kernel was requested, under the original lease.
                self._disable_document_profile()
                self._write_config(legacy_config)
        reason = "Jupyter exited during startup after three attempts."
        raise SessionRuntimeError(reason)

    def preserved(self) -> list[SessionInfo]:
        """List readable saved records; this is not a health check."""
        return saved_sessions(self._root)

    def receipt_state(self, state_dir: Path) -> Path:
        """Select a private managed receipt directory, even after explicit shutdown."""
        return managed_state(self._root, state_dir, require_token=False)

    async def tracked_context(self) -> SessionInfo:
        """Authorize tracked mutation only inside this controller's actual lease."""
        if self._info is None or self._state is None or self._lease is None or not self._token:
            message = (
                "Start or attach the verified session before tracked execution or reconciliation."
            )
            raise SessionRuntimeError(message)
        state = managed_state(self._root, self._state)
        info, token = await run_sync(load_saved_session, state)
        if info != self._info or token != self._token or info.registry_version != REGISTRY_VERSION:
            message = (
                "The selected session identity or credential changed; no tracked request was sent."
            )
            raise SessionRuntimeError(message)
        return info

    def queue_pending(self, info: SessionInfo, *, submitted: bool = False) -> None:
        """Pace probes on first dispatch and while a polled request is still pending."""
        if self._info != info or (submitted and self._queue_started == info.kernel_generation):
            return
        self._queue_started = info.kernel_generation
        self._probe_after = anyio.current_time() + _QUEUE_DRAIN_SECONDS

    async def wait_for_queue(self) -> None:
        """Delay only a conflicting native probe. Never reuse its identity or idle check."""
        if self._probe_after > anyio.current_time():
            await anyio.sleep_until(self._probe_after)

    async def generation(self, *, starting: bool = False) -> str:
        """Obtain an authenticated native generation without running notebook code."""
        async with self._lock:
            if self._info is None:
                message = "No selected runtime is available."
                raise SessionRuntimeError(message)
            await self.wait_for_queue()
            return await kernel_generation(
                self._info, self._token, starting=starting, observer=self._observer
            )

    def record_verified(self, generation: str, environment: EnvironmentInfo) -> SessionInfo:
        """Publish v2 only after the new kernel's interpreter and generation are verified."""
        if self._info is None or self._state is None or environment.fingerprint is None:
            message = "Could not establish the selected environment fingerprint."
            raise SessionRuntimeError(message)
        info = self._info.model_copy(
            update={
                "registry_version": REGISTRY_VERSION,
                "kernel_generation": generation,
                "environment_fingerprint": environment.fingerprint,
            }
        )
        write_session(self._state, info)
        self._info = info
        return info

    async def ensure_generation(self) -> None:
        """Reject mutation when a known kernel generation was lost or replaced."""
        if self._info is None or self._info.kernel_generation is None:
            message = "The runtime has not been verified for tracked continuity."
            raise SessionRuntimeError(message)
        if await self.generation() != self._info.kernel_generation:
            message = "Kernel generation changed; previous in-memory research state is lost."
            raise SessionRuntimeError(message)

    async def attach(
        self, state_dir: Path, project: Path, environment: EnvironmentInfo
    ) -> SessionInfo:
        """Explicitly adopt only an authenticated, previously verified live generation."""
        async with self._lock:
            if self._info is not None:
                message = "Detach or stop the current session before attaching another."
                raise SessionRuntimeError(message)
            state = managed_state(self._root, state_dir)
            lease = SessionLease.acquire(state)
            keep = False
            try:
                info, token = await self._selected_saved(state, project, environment)
                # The cooperative lease already guards this first observation.
                # Reuse its interpreter, never a previous generation or reply.
                observed = await kernel_generation(info, token, observer=self._observer)
                if observed != info.kernel_generation:
                    message = "Saved kernel generation changed; its previous memory is unavailable."
                    raise SessionRuntimeError(message)
                self._state = state
                self._info = info
                self._token = token
                self._lease = lease
                self._attached = True
                self._document_profile = info.document_profile
                if self._document_profile == DOCUMENT_PROFILE:
                    # Invalidate any previous controller immediately under
                    # the new exclusive lease, even if the profile changed.
                    if not await self._document_supported(info.python):
                        self._disable_document_profile()
                    else:
                        try:
                            self._document_owner = new_document_owner(state)
                        except (OSError, ValueError, SessionRuntimeError):
                            # The verified ordinary attachment is independent
                            # from this optional live document capability.
                            self._disable_document_profile()
                keep = True
                return info
            finally:
                if not keep:
                    if self._lease is lease:
                        await self._release()
                    else:
                        # A failed first probe has no adopted state to release.
                        with anyio.CancelScope(shield=True):
                            try:
                                await self._observer.aclose()
                            finally:
                                lease.close()

    async def _selected_saved(
        self, state: Path, project: Path, environment: EnvironmentInfo
    ) -> tuple[SessionInfo, str]:
        """Validate exact saved selection while its cooperative lease is owned."""
        info, token = await run_sync(load_saved_session, state)
        if (
            info.registry_version != REGISTRY_VERSION
            or info.kernel_generation is None
            or info.environment_fingerprint is None
        ):
            message = "Legacy or incomplete session; its original generation was not verified."
            raise SessionRuntimeError(message)
        matching = await run_sync(
            lambda: (
                str(project.resolve(strict=True)) == info.project
                and Path(environment.prefix).resolve() == Path(info.prefix).resolve()
            )
        )
        if (
            not environment.ready
            or not matching
            or environment.python != info.python
            or environment.fingerprint != info.environment_fingerprint
        ):
            message = "Saved project or Python environment provenance does not match."
            raise SessionRuntimeError(message)
        return info, token

    @asynccontextmanager
    async def receipt_context(
        self, state_dir: Path, project: Path, python: Path
    ) -> AsyncGenerator[tuple[SessionInfo, str]]:
        """Lease one saved session without adopting it, starting a backend or changing selection."""
        async with self._lock:
            if self._info is not None:
                message = "Detach the current session before standalone receipt observation."
                raise SessionRuntimeError(message)
            state = managed_state(self._root, state_dir)
            lease = SessionLease.acquire(state)
            try:
                # Before invoking an interpreter, bind the explicit selection to the
                # exact saved runtime. Do not run a mismatched caller-supplied path.
                saved, credential = await run_sync(load_saved_session, state)
                selected = await run_sync(
                    lambda: (
                        str(project.resolve(strict=True)) == saved.project
                        and str(python.expanduser().absolute()) == saved.python
                    )
                )
                if (
                    not selected
                    or saved.registry_version != REGISTRY_VERSION
                    or saved.kernel_generation is None
                    or saved.environment_fingerprint is None
                ):
                    message = "Saved project or Python environment provenance does not match."
                    raise SessionRuntimeError(message)
                environment = await run_sync(inspect_environment, Path(saved.python))
                current, token = await self._selected_saved(state, project, environment)
                if (current, token) != (saved, credential):
                    message = "Saved session metadata changed during receipt selection."
                    raise SessionRuntimeError(message)
                yield current, token
            finally:
                lease.close()

    async def detach(self) -> None:
        """Release controller ownership without deleting credentials or stopping Jupyter."""
        async with self._lock:
            await self._release()

    def _disable_document_profile(self) -> None:
        self.revoke_document_capability()
        self._document_profile = None

    def revoke_document_capability(self, *, rotate: bool = False) -> None:
        """Invalidate optional authority without stranding ordinary lifecycle."""
        if self._state is None or self._document_owner is None:
            return
        original = self._document_owner
        if rotate:
            try:
                replacement = new_document_owner(self._state, prior=original)
            except (OSError, ValueError, SessionRuntimeError):
                # Never replace an unrelated path. Disable C1 if the exact
                # prior owner could not be rotated.
                self._document_profile = None
            else:
                self._document_owner = replacement
                original.close()
                return
        try:
            revoke_document_owner(self._state, original)
        except (OSError, SessionRuntimeError):
            if original.descriptor is not None:
                # Unexpected descriptor-close failure is not a proven fence.
                raise
            _LOG.warning("Document owner path changed; original capability released, C1 disabled.")
            self._document_profile = None
        finally:
            if original.descriptor is None:
                self._document_owner = None

    async def _release(self) -> None:
        with anyio.CancelScope(shield=True):
            try:
                await self._observer.aclose()
            finally:
                self._release_state()

    def _release_state(self) -> None:
        # The exact record lock closes even if its path was replaced. Do not
        # strand the selected lease because an optional adapter file changed.
        try:
            self.revoke_document_capability()
        finally:
            if self._lease is not None:
                self._lease.close()
            self._lease = None
            self._queue_started = None
            self._probe_after = 0.0
            self._token = ""
            self._document_profile = None
            self._info = None
            self._state = None
            self._process = None
            self._attached = False
            self._receipt_control_profile = None

    def _prepare(self, project: Path, environment: EnvironmentInfo) -> str:
        state = self._state
        if state is None:
            reason = "Session state has not been allocated."
            raise SessionRuntimeError(reason)
        with open(state / "token", "x", encoding="utf-8", opener=_private_opener) as token_file:
            _ = token_file.write(self._token)
        kernels = state / "data" / "kernels" / "jupyter-live"
        kernels.mkdir(parents=True, mode=0o700)
        _ = (kernels / "kernel.json").write_text(
            json.dumps(
                {
                    "argv": [
                        environment.python,
                        "-m",
                        "ipykernel_launcher",
                        "-f",
                        "{connection_file}",
                    ],
                    **_analysis_kernel_config(state),
                    "display_name": f"Python ({environment.name})",
                    "language": "python",
                }
            ),
            encoding="utf-8",
        )
        (state / "runtime").mkdir(mode=0o700)
        (state / "config").mkdir(mode=0o700)
        # Read authentication from a private file; never include it in argv or logs.
        config = (
            "from pathlib import Path\n"
            f"c.IdentityProvider.token = Path({str(state / 'token')!r}).read_text()\n"
            "c.ServerApp.ip = '127.0.0.1'\n"
            "c.ServerApp.open_browser = False\n"
            "c.ServerApp.port_retries = 0\n"
            "c.ServerApp.allow_remote_access = False\n"
            "c.ServerApp.use_redirect_file = False\n"
            "c.ServerApp.jpserver_extensions = {'jupyterlab': True, "
            "'jupyter_server_ydoc': True, 'jupyter_server_nbmodel': True, "
            "'jupyter_server_fileid': True, 'jupyter_mcp_server': False}\n"
            f"c.ServerApp.root_dir = {str(project)!r}\n"
            "c.KernelSpecManager.ensure_native_kernel = False\n"
            f"c.KernelSpecManager.kernel_dirs = {[str(state / 'data' / 'kernels')]!r}\n"
            "c.KernelSpecManager.allowed_kernelspecs = {'jupyter-live'}\n"
            "c.MappingKernelManager.default_kernel_name = 'jupyter-live'\n"
        )
        legacy_config = config
        if self._document_profile == DOCUMENT_PROFILE:
            try:
                self._document_owner = new_document_owner(state)
                install_document_sources(state)
                extension = document_server_config(state)
            except (OSError, ValueError, SessionRuntimeError):
                self._disable_document_profile()
            else:
                config += extension
        self._write_config(config)
        return legacy_config

    def _write_config(self, config: str) -> None:
        if self._state is None:
            message = "Session state has not been allocated."
            raise SessionRuntimeError(message)
        _ = (self._state / "config" / "jupyter_config.py").write_text(config, encoding="utf-8")

    def _launch(self, environment: EnvironmentInfo, port: int) -> None:
        state = self._state
        if state is None:
            reason = "Session state has not been allocated."
            raise SessionRuntimeError(reason)
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("JUPYTER_", "IPYTHON", "PYTHON"))
            and key not in {"CONDA_PREFIX", "CONDA_DEFAULT_ENV", "VIRTUAL_ENV"}
        }
        env.update(
            {
                "JUPYTER_CONFIG_DIR": str(state / "config"),
                "JUPYTER_DATA_DIR": str(state / "data"),
                "JUPYTER_RUNTIME_DIR": str(state / "runtime"),
                "IPYTHONDIR": str(state / "ipython"),
                "PATH": str(Path(environment.python).parent) + os.pathsep + env.get("PATH", ""),
            }
        )
        # Popen ownership outlives MCP disconnect; only explicit stop terminates it.
        self._process = subprocess.Popen(  # noqa: S603
            [
                environment.python,
                "-I",
                "-m",
                "jupyterlab",
                "--collaborative",
                f"--config={state / 'config' / 'jupyter_config.py'}",
                f"--ServerApp.port={port}",
                *(RECEIPT_CONTROL_ARGS if self._receipt_control_profile else ()),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=state,
            start_new_session=True,
        )

    async def _ready(self, url: str) -> bool:
        with anyio.fail_after(45):
            async with create_client(url, self._token, polling=True) as client:
                while self._process is not None and self._process.poll() is None:
                    try:
                        response = await client.get("/api/status")
                    except httpx2.TransportError:
                        await anyio.sleep(0.1)
                        continue
                    if response.status_code == HTTPStatus.OK:
                        return True
                    await anyio.sleep(0.1)
        return False

    async def _terminate(self) -> None:
        process = self._process
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    _ = await run_sync(lambda: process.wait(timeout=10))
                except subprocess.TimeoutExpired:
                    process.kill()
                    _ = await run_sync(lambda: process.wait(timeout=5))
            self._process = None

    async def _clear(self) -> None:
        try:
            if self._state is not None:
                (self._state / "token").unlink(missing_ok=True)
        finally:
            await self._release()

    async def stop(self) -> None:
        """Stop the explicitly selected owned or adopted runtime."""
        async with self._lock:
            with anyio.CancelScope(shield=True):
                try:
                    self.revoke_document_capability()
                finally:
                    # Optional C1 cleanup must not prevent an explicit
                    # legitimate runtime stop. Kernel/lease cleanup remains
                    # contingent on the existing verified stop operation.
                    if self._attached and self._state is not None:
                        await stop_saved_session(
                            self._state,
                            controlled=True,
                            expected_info=self._info,
                            expected_token=self._token,
                        )
                    else:
                        await self._terminate()
                    await self._clear()


def _analysis_kernel_config(state: Path) -> dict[str, dict[str, str]]:
    """Offer one import in opted-in new kernels without installing or executing it."""
    if os.environ.get("JLM_EXPERIMENT_ANALYSIS") != "1":
        return {}
    folder = state / "analysis"
    # Jupyter expands environment placeholders. Admit only one literal, absolute path.
    if not folder.is_absolute() or any(c in str(folder) for c in (os.pathsep, "$")):
        message = "The selected state path cannot host the optional analysis module."
        raise SessionRuntimeError(message)
    folder.mkdir(mode=0o700)
    module = importlib.resources.files("jupyter_live_mcp").joinpath("analysis.py")
    with open(folder / "jupyter_live_analysis.py", "xb", opener=_private_opener) as stream:
        _ = stream.write(module.read_bytes())
    return {"env": {"PYTHONPATH": str(folder)}}


def _private_opener(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
