# Copyright (c) 2026 jlee-ax
"""Keep valid preserved sessions discoverable when another record is damaged."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from typer.testing import CliRunner

from jupyter_live_mcp.cli import app
from jupyter_live_mcp.runtime_models import SessionInfo

if TYPE_CHECKING:
    import pytest


def _session(root: Path, name: str) -> tuple[Path, SessionInfo]:
    state = root / name
    state.mkdir()
    _ = (state / "token").write_text("private-token-marker", encoding="utf-8")
    info = SessionInfo(
        project=str(root),
        python=sys.executable,
        prefix=sys.prefix,
        url="http://127.0.0.1:8888",
        kernel_id=name,
        kernel_name="jupyter-live",
        token_file=str(state / "token"),
        state_dir=str(state),
    )
    _ = (state / "session.json").write_text(info.model_dump_json(), encoding="utf-8")
    return state, info


def test_sessions_cli_lists_valid_records_despite_damaged_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "state"
    root.mkdir()

    def state_path(_: str) -> Path:
        return root

    monkeypatch.setattr("jupyter_live_mcp.saved_sessions.user_state_path", state_path)
    _, first = _session(root, "session-first")
    broken, _ = _session(root, "session-broken-json")
    bad_encoding, _ = _session(root, "session-bad-encoding")
    unreadable, _ = _session(root, "session-unreadable")
    stopped, _ = _session(root, "session-stopped")
    _, last = _session(root, "session-last")
    _ = (broken / "session.json").write_text('{"token":"private-token-marker"', encoding="utf-8")
    _ = (bad_encoding / "session.json").write_bytes(b"\xff")
    (unreadable / "session.json").unlink()
    (unreadable / "session.json").mkdir()
    (stopped / "token").unlink()

    result = CliRunner().invoke(app, ["sessions"])

    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout) == [first.model_dump(), last.model_dump()]
    for state in (broken, bad_encoding, unreadable):
        assert str(state) in caplog.text
        assert (state / "token").exists()
    assert "private-token-marker" not in result.stdout
    assert "private-token-marker" not in caplog.text


def test_sessions_cli_isolates_inaccessible_token_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "state"
    root.mkdir()
    _, good = _session(root, "session-good")
    inaccessible, _ = _session(root, "session-inaccessible")

    def state_path(_: str) -> Path:
        return root

    monkeypatch.setattr("jupyter_live_mcp.saved_sessions.user_state_path", state_path)
    original_is_file = Path.is_file

    def check_marker(path: Path) -> bool:
        if path == inaccessible / "token":
            message = "Token marker is inaccessible"
            raise PermissionError(message)
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", check_marker)
    result = CliRunner().invoke(app, ["sessions"])

    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout) == [good.model_dump()]
    assert str(inaccessible) in caplog.text
    assert "private-token-marker" not in caplog.text
    assert (inaccessible / "token").exists()
