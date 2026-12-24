# Copyright (c) 2026 jlee-ax
"""Verify kernel generation only with authenticated identity and bounded proof."""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import httpx2
import pytest
from anyio.to_thread import run_sync
from pydantic import ValidationError

from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.kernel_identity import kernel_generation, native_generation_probe
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionInfo, SessionRuntimeError


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def info(tmp_path: Path) -> SessionInfo:
    return SessionInfo(
        project=str(tmp_path),
        python="/selected/python",
        prefix="/selected",
        url="http://127.0.0.1:12345",
        token_file=str(tmp_path / "token"),
        state_dir=str(tmp_path),
        kernel_id=str(uuid.uuid4()),
        kernel_name="jupyter-live",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        (404, "idle", False, "no longer exists"),
        (403, "idle", False, "authentication failed"),
        (500, "idle", False, "determine"),
        (200, "busy", False, "busy"),
        (200, "idle", True, "identity does not match"),
    ],
)
async def test_native_probe_not_started_if_rest_identity_unverified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[int, str, bool, str],
) -> None:
    status, state, wrong_id, reason = case
    record = info(tmp_path)

    def client(url: str, token: str) -> httpx2.AsyncClient:
        assert token == "a" * 43

        def respond(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == f"/api/kernels/{record.kernel_id}"
            return httpx2.Response(
                status,
                json={
                    "id": "wrong" if wrong_id else record.kernel_id,
                    "name": record.kernel_name,
                    "execution_state": state,
                },
            )

        return httpx2.AsyncClient(base_url=url, transport=httpx2.MockTransport(respond))

    def probe(record: SessionInfo, token: str) -> str:
        _ = record, token
        pytest.fail("Must not start a native probe on unverified REST identity")

    monkeypatch.setattr("jupyter_live_mcp.kernel_identity.create_client", client)
    monkeypatch.setattr("jupyter_live_mcp.kernel_identity.native_generation_probe", probe)
    with pytest.raises(SessionRuntimeError, match=reason):
        _ = await kernel_generation(record, "a" * 43)


def test_native_probe_never_includes_token_in_argv_or_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = info(tmp_path)
    marker = "q" * 43

    def failed(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert all(marker not in item for item in command)
        assert marker in str(options["input"])
        raise subprocess.CalledProcessError(1, command, stderr=marker)

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(SessionRuntimeError) as error:
        _ = native_generation_probe(record, marker)
    assert marker not in str(error.value)


@pytest.mark.anyio
@pytest.mark.integration
async def test_real_native_generation_observes_same_id_kernel_restart(tmp_path: Path) -> None:
    """Real Jupyter server and native WebSocket identity, before exposing attachment."""
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Set JUPYTER_LIVE_TEST_PYTHON to run real Jupyter kernel verification.")
    selected = await run_sync(inspect_environment, Path(python))
    assert selected.ready
    assert selected.fingerprint is not None
    manager = SessionManager(tmp_path / "state")
    project = tmp_path / "project"
    project.mkdir()
    try:
        record = await manager.start(project, selected)
        first = await kernel_generation(record, manager.token, starting=True)
        second = await kernel_generation(record, manager.token, starting=True)
        assert second == first
        # Authenticated Jupyter restart retains the resource ID but replaces the process.
        async with create_client(record.url, manager.token) as http:
            restarted = await http.post(f"/api/kernels/{record.kernel_id}/restart")
            _ = restarted.raise_for_status()
        new = await kernel_generation(record, manager.token, starting=True)
        assert new != first
        # A rejected credential never opens the native WebSocket probe.
        with pytest.raises(SessionRuntimeError, match="authentication"):
            _ = await kernel_generation(record, "z" * 43, starting=True)
    finally:
        await manager.stop()


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["remote", "redirect", "kernel_path", "token"])
async def test_native_identity_never_sends_untrusted_endpoint_or_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    record = info(tmp_path)
    token = "a" * 43
    if damage == "remote":
        record = record.model_copy(update={"url": "https://example.invalid:12345"})
    elif damage == "redirect":
        record = record.model_copy(update={"url": "http://127.0.0.1:12345/other"})
    elif damage == "kernel_path":
        record = record.model_copy(update={"kernel_id": "../other"})
    else:
        token = "a" * 42 + "\n"

    def no_network(url: str, token: str) -> httpx2.AsyncClient:
        _ = url, token
        pytest.fail("Must reject before constructing a network client")

    monkeypatch.setattr("jupyter_live_mcp.kernel_identity.create_client", no_network)
    with pytest.raises(SessionRuntimeError) as error:
        _ = await kernel_generation(record, token)
    assert token not in str(error.value)


def test_legacy_record_compatibility_and_validated_future_identity(tmp_path: Path) -> None:
    original = info(tmp_path)
    legacy = original.model_dump(
        exclude={"registry_version", "kernel_generation", "environment_fingerprint"}
    )
    assert SessionInfo.model_validate(legacy) == original
    verified = SessionInfo.model_validate(
        {
            **legacy,
            "registry_version": 2,
            "kernel_generation": "kernel-generation-A",
            "environment_fingerprint": "f" * 64,
        }
    )
    assert verified.registry_version == 2
    assert verified.kernel_generation == "kernel-generation-A"
    assert SessionInfo.model_validate_json(verified.model_dump_json()) == verified
    for field, value in (("kernel_generation", "a\nline"), ("environment_fingerprint", "invalid")):
        with pytest.raises(ValidationError):
            _ = SessionInfo.model_validate({**verified.model_dump(), field: value})
