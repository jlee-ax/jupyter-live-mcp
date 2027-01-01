# Copyright (c) 2026 jlee-ax
"""The saved-session stop command must never expose malformed metadata."""

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import NoReturn, cast

import httpx2
import pytest
from typer.testing import CliRunner

from jupyter_live_mcp import __version__
from jupyter_live_mcp.cli import app
from jupyter_live_mcp.runtime_models import SessionInfo

METADATA_MARKER = "synthetic-secret-like-marker-123"
TOKEN_MARKER = "synthetic-token-file-marker-456000000000000"  # noqa: S105 - inert test fixture.
INVALID_METADATA = "Saved session metadata is missing, unreadable or invalid."
INVALID_ADDRESS = "Saved session address must be an unauthenticated loopback URL."
INVALID_PATHS = "Saved session paths do not match the selected state directory."


def test_plugin_targets_the_installed_release() -> None:
    config = Path(__file__).parents[1] / ".mcp.json"
    expected = {
        "command": "jupyter-live-mcp",
        "args": ["serve", "--fixed-tools", "--require-version", __version__],
    }
    assert json.loads(config.read_text(encoding="utf-8")) == {
        "mcpServers": {"jupyterLive": expected}
    }
    outcome = CliRunner().invoke(app, ["version"])
    assert outcome.exit_code == 0
    assert outcome.stdout.strip() == __version__


def test_refuse_incompatible_plugin_before_serving() -> None:
    result = CliRunner().invoke(app, ["serve", "--require-version", "0.0.0"])
    assert result.exit_code == 2
    assert "version mismatch" in result.output
    assert __version__ in result.output


def test_fixed_tools_require_direct_transport() -> None:
    result = CliRunner().invoke(app, ["serve", "--persistent", "--fixed-tools"])
    assert result.exit_code == 2
    assert "direct connection" in result.output


@pytest.mark.skipif(os.name != "posix", reason="Direct POSIX relay only")
def test_direct_relay_does_not_load_daemon_management(tmp_path: Path) -> None:
    # Exercise the real entry point, including the worker's exit on EOF.
    source = Path(__file__).parents[1] / "src" / "jupyter_live_mcp"
    package = tmp_path / source.name
    _ = shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__"))
    program = (
        f"import sys; sys.path.insert(0, {str(tmp_path)!r}); "
        "from jupyter_live_mcp.cli import app; "
        "app(args=['serve', '--fixed-tools'], standalone_mode=False); "
        "print('jupyter_live_mcp.daemon_control' in sys.modules)"
    )
    result = subprocess.run(  # noqa: S603 - current interpreter and local package
        [sys.executable, "-IB", "-c", program],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        text=True,
        timeout=30,
    )
    assert result.stdout.strip() == "False"
    assert not list(package.rglob("*.pyc"))


def _write_session(state: Path) -> SessionInfo:
    info = SessionInfo(
        project=str(state),
        python=sys.executable,
        prefix=sys.prefix,
        url="http://127.0.0.1:8888",
        token_file=str(state / "token"),
        kernel_id="fixture",
        kernel_name="jupyter-live",
        state_dir=str(state),
    )
    _ = (state / "token").write_text(TOKEN_MARKER, encoding="utf-8")
    _ = (state / "session.json").write_text(info.model_dump_json(), encoding="utf-8")
    return info


def _damage(state: Path, info: SessionInfo, damage: str) -> None:
    metadata = state / "session.json"
    if damage == "malformed-json":
        _ = metadata.write_text('{"token":"' + METADATA_MARKER, encoding="utf-8")
    elif damage == "wrong-type":
        record = info.model_dump()
        record["url"] = {"credential": METADATA_MARKER}
        _ = metadata.write_text(json.dumps(record), encoding="utf-8")
    elif damage == "invalid-encoding":
        _ = metadata.write_bytes(b"\xff" + METADATA_MARKER.encode())
    elif damage == "directory":
        metadata.unlink()
        metadata.mkdir()
    elif damage == "missing":
        metadata.unlink()
    elif damage == "invalid-port":
        _ = metadata.write_text(
            info.model_copy(
                update={"url": "http://127.0.0.1:" + METADATA_MARKER}
            ).model_dump_json(),
            encoding="utf-8",
        )
    elif damage == "malformed-address":
        _ = metadata.write_text(
            info.model_copy(update={"url": "http://[" + METADATA_MARKER}).model_dump_json(),
            encoding="utf-8",
        )
    elif damage in {"missing-port", "zero-port", "control-address"}:
        urls = {
            "missing-port": "http://127.0.0.1",
            "zero-port": "http://127.0.0.1:0",
            "control-address": "http://127.0.0.1:88\n88",
        }
        _ = metadata.write_text(
            info.model_copy(update={"url": urls[damage]}).model_dump_json(),
            encoding="utf-8",
        )
    elif damage == "malformed-path":
        _ = metadata.write_text(
            info.model_copy(update={"state_dir": "bad\0" + METADATA_MARKER}).model_dump_json(),
            encoding="utf-8",
        )
    else:
        assert damage == "wrong-path"
        _ = metadata.write_text(
            info.model_copy(update={"token_file": str(state / "other-token")}).model_dump_json(),
            encoding="utf-8",
        )


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        ("malformed-json", INVALID_METADATA),
        ("wrong-type", INVALID_METADATA),
        ("invalid-encoding", INVALID_METADATA),
        ("directory", INVALID_METADATA),
        ("missing", INVALID_METADATA),
        ("invalid-port", INVALID_ADDRESS),
        ("malformed-address", INVALID_ADDRESS),
        ("missing-port", INVALID_ADDRESS),
        ("zero-port", INVALID_ADDRESS),
        ("control-address", INVALID_ADDRESS),
        ("wrong-path", INVALID_PATHS),
        ("malformed-path", INVALID_PATHS),
    ],
)
def test_stop_reports_only_safe_reason_before_token_read_or_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, expected: str
) -> None:
    state = tmp_path.resolve()
    info = _write_session(state)
    _damage(state, info, damage)
    token = state / "token"
    original_read = Path.read_text
    original_metadata = state / "session.json"
    metadata_bytes = original_metadata.read_bytes() if original_metadata.is_file() else None
    metadata_exists = original_metadata.exists()
    calls: list[str] = []

    def guarded_read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if path == token:
            calls.append("token")
            pytest.fail("Invalid metadata must never read the token file")
        return original_read(path, encoding=encoding, errors=errors)

    def no_network(*_args: object, **_kwargs: object) -> NoReturn:
        calls.append("client")
        pytest.fail("Invalid metadata must never construct a network client")

    monkeypatch.setattr(Path, "read_text", guarded_read)
    monkeypatch.setattr("jupyter_live_mcp.saved_sessions.create_client", no_network)
    result = CliRunner().invoke(app, ["stop", "--state-dir", str(state)])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == expected + "\n"
    assert not calls
    assert token.read_bytes() == TOKEN_MARKER.encode()
    assert original_metadata.exists() == metadata_exists
    if metadata_bytes is not None:
        assert original_metadata.read_bytes() == metadata_bytes
    assert METADATA_MARKER not in result.output
    assert TOKEN_MARKER not in result.output


@pytest.mark.parametrize(
    ("damage", "expected"),
    [
        ("missing", "Saved session token is missing or unreadable."),
        ("invalid-encoding", "Saved session token is missing or unreadable."),
        ("nonascii", "Saved session token is invalid."),
        ("linebreak", "Saved session token is invalid."),
        ("embedded-control", "Saved session token is invalid."),
        ("wrong-length", "Saved session token is invalid."),
        ("empty", "Saved session token is invalid."),
    ],
)
def test_stop_reports_safe_token_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, expected: str
) -> None:
    state = tmp_path.resolve()
    info = _write_session(state)
    token = state / "token"
    if damage == "missing":
        token.unlink()
    else:
        corrupt = {
            "invalid-encoding": b"\xff" + TOKEN_MARKER.encode(),
            "nonascii": (TOKEN_MARKER + "é").encode(),
            "linebreak": (TOKEN_MARKER + "\r\n").encode(),
            "embedded-control": (TOKEN_MARKER[:10] + "\x00" + TOKEN_MARKER[11:]).encode(),
            "wrong-length": TOKEN_MARKER[:-1].encode(),
            "empty": b"",
        }
        _ = token.write_bytes(corrupt[damage])
    token_bytes = token.read_bytes() if token.exists() else None

    def no_network(*_args: object, **_kwargs: object) -> NoReturn:
        pytest.fail("Unreadable token must never construct a network client")

    monkeypatch.setattr("jupyter_live_mcp.saved_sessions.create_client", no_network)
    result = CliRunner().invoke(app, ["stop", "--state-dir", str(state)])
    assert result.exit_code == 1
    assert result.stderr == expected + "\n"
    assert result.stdout == ""
    assert TOKEN_MARKER not in result.output
    assert (state / "session.json").read_text(encoding="utf-8") == info.model_dump_json()
    if token_bytes is None:
        assert not token.exists()
    else:
        assert token.read_bytes() == token_bytes


@pytest.mark.parametrize("damage", ["wrong-type", "nonascii-token"])
def test_stop_real_cli_redacts_validation_input(tmp_path: Path, damage: str) -> None:
    state = tmp_path.resolve()
    info = _write_session(state)
    if damage == "wrong-type":
        _damage(state, info, damage)
        expected = INVALID_METADATA
    else:
        _ = (state / "token").write_text(TOKEN_MARKER + "é", encoding="utf-8")
        expected = "Saved session token is invalid."
    token_bytes = (state / "token").read_bytes()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
    result = subprocess.run(  # noqa: S603 - exact local test interpreter; no shell.
        [sys.executable, "-m", "jupyter_live_mcp", "stop", "--state-dir", str(state)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=20,
    )
    assert result.returncode == 1
    assert result.stderr == expected + "\n"
    assert result.stdout == ""
    assert METADATA_MARKER not in result.stderr
    assert TOKEN_MARKER not in result.stderr
    assert (state / "token").read_bytes() == token_bytes


@pytest.mark.parametrize("trailing_slash", [False, True])
@pytest.mark.parametrize("delayed", [False, True])
def test_stop_valid_session_preserves_authenticated_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, trailing_slash: bool, delayed: bool
) -> None:
    state = tmp_path.resolve()
    info = _write_session(state)
    if trailing_slash:
        info = info.model_copy(update={"url": info.url + "/"})
        _ = (state / "session.json").write_text(info.model_dump_json(), encoding="utf-8")
    requests: list[tuple[str, str]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Authorization"] == "token " + TOKEN_MARKER
        assert request.headers["Connection"].lower() == "close"
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx2.Response(200, request=request)
        if delayed and len(requests) == 2:
            raise httpx2.ConnectTimeout(TOKEN_MARKER, request=request)
        message = "fixture shutdown"
        raise httpx2.ConnectError(message, request=request)

    def fake_client(url: str, token: str, *, polling: bool) -> httpx2.AsyncClient:
        assert polling
        assert url == info.url
        assert token == TOKEN_MARKER
        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(handle),
            base_url=url,
            headers={"Authorization": f"token {token}"},
        )

    monkeypatch.setattr("jupyter_live_mcp.saved_sessions.create_client", fake_client)
    result = CliRunner().invoke(app, ["stop", "--state-dir", str(state)])
    assert result.exit_code == 0, result.exception
    assert result.stdout == "Session stopped.\n"
    assert result.stderr == ""
    assert requests == [("POST", "/api/shutdown")] + [("GET", "/api/status")] * (
        2 if delayed else 1
    )
    assert not (state / "token").exists()
    assert (state / "session.json").read_text(encoding="utf-8") == info.model_dump_json()


def _fail_status_check(failure: str, request: httpx2.Request, count: int) -> NoReturn:
    if failure == "status-timeout":
        raise httpx2.ReadTimeout(TOKEN_MARKER, request=request)
    if failure == "delayed-deadline" and count == 2:
        raise httpx2.ConnectTimeout(TOKEN_MARKER, request=request)
    if failure in {"deadline", "delayed-deadline"}:
        raise TimeoutError(TOKEN_MARKER)
    raise httpx2.ConnectError(TOKEN_MARKER, request=request)


@pytest.mark.parametrize(
    "failure", ["connect", "forbidden", "status-timeout", "deadline", "delayed-deadline", "cleanup"]
)
def test_stop_network_and_cleanup_failures_are_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    state = tmp_path.resolve()
    info = _write_session(state)
    token_file = state / "token"
    requests: list[tuple[str, str]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Authorization"] == "token " + TOKEN_MARKER
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            if failure == "connect":
                raise httpx2.ConnectError(TOKEN_MARKER, request=request)
            if failure == "forbidden":
                return httpx2.Response(401, content=METADATA_MARKER, request=request)
            return httpx2.Response(200, request=request)
        _fail_status_check(failure, request, len(requests))

    def fake_client(url: str, token: str, *, polling: bool) -> httpx2.AsyncClient:
        assert polling
        assert url == info.url
        assert token == TOKEN_MARKER
        return httpx2.AsyncClient(
            transport=httpx2.MockTransport(handle),
            base_url=url,
            headers={"Authorization": f"token {token}"},
        )

    original_unlink = Path.unlink

    def guarded_unlink(path: Path, *, missing_ok: bool = False) -> None:
        if failure == "cleanup" and path == token_file:
            raise PermissionError(TOKEN_MARKER)
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr("jupyter_live_mcp.saved_sessions.create_client", fake_client)
    monkeypatch.setattr(Path, "unlink", guarded_unlink)
    result = CliRunner().invoke(app, ["stop", "--state-dir", str(state)])
    assert result.exit_code == 1
    assert result.stdout == ""
    expected = (
        "Saved session stopped, but its token could not be removed."
        if failure == "cleanup"
        else "Could not confirm saved session shutdown; its token was retained."
    )
    assert result.stderr == expected + "\n"
    assert TOKEN_MARKER not in result.output
    assert METADATA_MARKER not in result.output
    assert requests == [("POST", "/api/shutdown")] + (
        []
        if failure in {"connect", "forbidden"}
        else [("GET", "/api/status")] * (2 if failure == "delayed-deadline" else 1)
    )
    assert token_file.read_bytes() == TOKEN_MARKER.encode()
    assert (state / "session.json").read_text(encoding="utf-8") == info.model_dump_json()


def test_stop_real_cli_redacts_unreachable_session(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    info = _write_session(state)
    # Reserve a disposable loopback port but do not listen or run any server.
    # The exact port cannot belong to an existing user session.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
        reserved.bind(("127.0.0.1", 0))
        _, port = cast("tuple[str, int]", reserved.getsockname())
        info = info.model_copy(update={"url": f"http://127.0.0.1:{port}"})
        _ = (state / "session.json").write_text(info.model_dump_json(), encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
        result = subprocess.run(  # noqa: S603 - exact local test interpreter; no shell.
            [sys.executable, "-m", "jupyter_live_mcp", "stop", "--state-dir", str(state)],
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=20,
        )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "Could not confirm saved session shutdown; its token was retained.\n"
    assert TOKEN_MARKER not in result.stderr
    assert (state / "token").read_bytes() == TOKEN_MARKER.encode()
    assert (state / "session.json").read_text(encoding="utf-8") == info.model_dump_json()
