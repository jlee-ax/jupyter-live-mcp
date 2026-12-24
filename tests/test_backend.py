# Copyright (c) 2026 jlee-ax
"""Verify the backend child cannot inherit another runtime or remote sandbox."""

import os
from pathlib import Path

import pytest

from jupyter_live_mcp.backend import _backend_environment  # pyright: ignore[reportPrivateUsage]
from jupyter_live_mcp.runtime_models import SessionInfo


def test_backend_child_is_pinned_to_selected_local_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inherited = {
        "RUNTIME_ID": "stale-kernel",
        "DOCUMENT_ID": "stale-document",
        "RUNTIME_URL": "https://example.invalid",
        "DOCUMENT_URL": "https://example.invalid",
        "RUNTIME_TOKEN": "not-the-selected-token",
        "DOCUMENT_TOKEN": "not-the-selected-token",
        "RUNTIME_CHANNELS_URL": "wss://example.invalid/channels",
        "RUNTIME_PROXY_TOKEN": "invented-proxy",
        "SANDBOX_VARIANT": "colab",
        "SANDBOX_ENVIRONMENT": "different",
        "SANDBOX_GPU": "fake",
        "PROVIDER": "datalayer",
        "RECONNECT_INTERVAL": "5",
        "http_proxy": "http://example.invalid:8888",
        "HTTPS_PROXY": "http://example.invalid:8889",
        "All_Proxy": "http://example.invalid:8890",
        "NO_PROXY": "example.invalid",
        "no_proxy": "different.invalid",
        "START_NEW_RUNTIME": "true",
        "PYTHONPATH": "/unrelated",
        "USER_FIXTURE_SETTING": "preserved",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    record = SessionInfo(
        project=str(tmp_path),
        python=str(tmp_path / "python"),
        prefix=str(tmp_path),
        url="http://127.0.0.1:12345",
        token_file=str(tmp_path / "token"),
        kernel_id="test-kernel",
        kernel_name="jupyter-live",
        state_dir=str(tmp_path),
    )
    token = "f" * 43
    env = _backend_environment(record, token)
    assert env["RUNTIME_URL"] == env["DOCUMENT_URL"] == env["JUPYTER_URL"] == record.url
    assert env["RUNTIME_TOKEN"] == env["DOCUMENT_TOKEN"] == env["JUPYTER_TOKEN"] == token
    assert env["PROVIDER"] == env["SANDBOX_VARIANT"] == "jupyter"
    assert env["START_NEW_RUNTIME"] == "false"
    assert env["RECONNECT_INTERVAL"] == "0"
    assert env["NO_PROXY"] == "127.0.0.1,localhost"
    assert not {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}.intersection(k.upper() for k in env)
    assert os.environ["http_proxy"] == inherited["http_proxy"]
    assert os.environ["NO_PROXY"] == inherited["NO_PROXY"]
    assert env["USER_FIXTURE_SETTING"] == "preserved"
    assert not {
        "RUNTIME_ID",
        "DOCUMENT_ID",
        "RUNTIME_CHANNELS_URL",
        "RUNTIME_PROXY_TOKEN",
        "SANDBOX_ENVIRONMENT",
        "SANDBOX_GPU",
        "PYTHONPATH",
    }.intersection(env)
