# Copyright (c) 2026 jlee-ax
"""Verify kernel generation only with authenticated identity and bounded proof."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import httpx2
import pytest
from anyio.to_thread import run_sync
from pydantic import ValidationError

from jupyter_live_mcp.environments import connection_working_dir, inspect_environment
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.kernel_identity import (
    _PROBE,  # pyright: ignore[reportPrivateUsage]
    GenerationObserver,
    kernel_generation,
    native_generation_probe,
)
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
        assert marker not in str(options["input"])
        assert json.loads(str(options["input"])) == {
            "state_dir": record.state_dir,
            "kernel_id": record.kernel_id,
        }
        raise subprocess.CalledProcessError(1, command, stderr=marker)

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(SessionRuntimeError) as error:
        _ = native_generation_probe(record, marker)
    assert marker not in str(error.value)


_VALIDATE_WORKER = """
import json, sys
scope = {"__name__": "fixture"}
exec(sys.argv[1], scope)
try:
    port, key = scope["read_connection"](json.load(sys.stdin))
except (OSError, ValueError, KeyError, TypeError):
    print("REJECTED")
else:
    assert port == 50101 and key == b"fixture-signing-key"
    print("VALIDATED")
"""

_WINDOWS_FILE_WORKER = """
import os, stat, sys, types
scope = {"__name__": "fixture"}
exec(sys.argv[1], scope)
# On Windows the path API may expose creation time as ctime while the
# handle reports metadata changes. Each view must remain stable on its own.
base = dict(st_mode=stat.S_IFREG | 0o600, st_size=3, st_ino=5, st_dev=9,
            st_mtime_ns=30, st_ctime_ns=20, st_birthtime_ns=10)
path = dict(base, st_ctime_ns=10)
def check(handle_after, path_before, path_after, accept=False):
    fstats = iter([base, handle_after])
    paths = iter([path_before, path_after])
    scope["os"] = types.SimpleNamespace(
        name="nt", dup=os.dup, fdopen=os.fdopen,
        fstat=lambda fd: types.SimpleNamespace(**next(fstats)))
    with open(sys.argv[2], "rb") as stream:
        try:
            value = scope["read_fd"](stream.fileno(), lambda: types.SimpleNamespace(**next(paths)))
        except ValueError:
            assert not accept
        else:
            assert accept and value == b"abc"
check(base, path, path, True)
for field in ("st_ctime_ns", "st_mtime_ns", "st_birthtime_ns", "st_ino", "st_dev", "st_size"):
    check(dict(base, **{field: 44}), path, path)
    check(base, path, dict(path, **{field: 44}))
    if field != "st_ctime_ns":
        other = dict(path, **{field: 44})
        check(base, other, other)
"""


def test_windows_connection_snapshots_use_matching_clock_fields(tmp_path: Path) -> None:
    """Compare like clock domains and still detect changed files and timestamps."""
    sample = tmp_path / "sample"
    _ = sample.write_bytes(b"abc")
    _ = subprocess.run(  # noqa: S603 - fixed worker and synthetic metadata.
        [sys.executable, "-I", "-c", _WINDOWS_FILE_WORKER, _PROBE, str(sample)],
        check=True,
        timeout=5,
    )


_REPLY_WORKER = """
import sys
scope = {"__name__": "fixture"}
exec(sys.argv[1], scope)
request = {"header": {"msg_id": "request", "session": "frontend"}}
reply = {"header": {"msg_type": "kernel_info_reply", "session": "actual-generation"},
         "parent_header": dict(request["header"]), "content": {"status": "ok"}}
observe = scope["reply_generation"]
assert observe(reply, request) == "actual-generation"
assert observe({**reply, "parent_header": {"msg_id":"foreign","session":"frontend"}},
               request) is None
assert observe({**reply, "parent_header": {"msg_id":"request","session":"foreign"}},
               request) is None
for wrong in (
    {**reply, "header": {"msg_type":"execute_reply","session":"actual-generation"}},
    {**reply, "content":{"status":"error"}},
    {**reply, "header":{"msg_type":"kernel_info_reply","session":"invalid/path"}},
):
    try:
        observe(wrong, request)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid correlation accepted")
print("CORRELATION_VALIDATED")
"""


def alter_fixture_paths(
    root: Path, runtime: Path, path: Path, kernel_id: str, damage: str
) -> tuple[Path, str]:
    if damage == "file_mode":
        path.chmod(0o644)
    elif damage == "state_mode":
        root.chmod(0o755)
    elif damage == "runtime_mode":
        runtime.chmod(0o755)
    elif damage == "file_symlink":
        target = path.with_name("other.json")
        _ = path.rename(target)
        path.symlink_to(target)
    elif damage == "runtime_symlink":
        target = runtime.with_name("other")
        _ = runtime.rename(target)
        runtime.symlink_to(target, target_is_directory=True)
    elif damage == "state_symlink":
        target = root.with_name("alias")
        target.symlink_to(root, target_is_directory=True)
        root = target
    elif damage == "fifo":
        path.unlink()
        os.mkfifo(path, mode=0o600)
    elif damage == "wrong_kernel":
        kernel_id = "../other"
    return root, kernel_id


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes and no-follow regression")
@pytest.mark.parametrize(
    "damage",
    [
        "valid",
        "remote_ip",
        "ipc",
        "wrong_scheme",
        "empty_key",
        "bad_key",
        "repeated_port",
        "bool_port",
        "privileged_port",
        "file_mode",
        "state_mode",
        "runtime_mode",
        "file_symlink",
        "runtime_symlink",
        "state_symlink",
        "fifo",
        "wrong_kernel",
        "duplicate",
        "oversized",
        "malformed",
    ],
)
def test_native_connection_file_is_exact_private_loopback_path(tmp_path: Path, damage: str) -> None:
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    runtime = root / "runtime"
    runtime.mkdir(mode=0o700)
    kernel_id = str(uuid.uuid4())
    path = runtime / f"kernel-{kernel_id}.json"
    values: dict[str, str | int | bool] = {
        "ip": "127.0.0.1",
        "transport": "tcp",
        "signature_scheme": "hmac-sha256",
        "key": "fixture-signing-key",
        "shell_port": 50101,
        "iopub_port": 50102,
        "stdin_port": 50103,
        "control_port": 50104,
        "hb_port": 50105,
    }
    replacement: dict[str, dict[str, str | int | bool]] = {
        "remote_ip": {"ip": "192.0.2.1"},
        "ipc": {"transport": "ipc"},
        "wrong_scheme": {"signature_scheme": "hmac-md5"},
        "empty_key": {"key": ""},
        "bad_key": {"key": "bad\nkey"},
        "repeated_port": {"hb_port": 50101},
        "bool_port": {"hb_port": True},
        "privileged_port": {"shell_port": 22},
    }
    values.update(replacement.get(damage, {}))
    content = json.dumps(values)
    if damage == "duplicate":
        content = content[:-1] + ', "ip": "127.0.0.1"}'
    elif damage == "oversized":
        content = " " * 17000
    elif damage == "malformed":
        content = "{"
    _ = path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    root, kernel_id = alter_fixture_paths(root, runtime, path, kernel_id, damage)

    proc = subprocess.run(  # noqa: S603 - fixed source, invented test configuration.
        [sys.executable, "-I", "-c", _VALIDATE_WORKER, _PROBE],
        input=json.dumps({"state_dir": str(root), "kernel_id": kernel_id}),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ("VALIDATED" if damage == "valid" else "REJECTED")
    assert "fixture-signing-key" not in proc.stdout + proc.stderr


def test_native_reply_rejects_foreign_uncorrelated_or_invalid_generation() -> None:
    proc = subprocess.run(  # noqa: S603 - fixed synthetic reply fixture.
        [sys.executable, "-I", "-c", _REPLY_WORKER, _PROBE],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "CORRELATION_VALIDATED"


def _worker(owner: SessionManager | GenerationObserver) -> subprocess.Popen[bytes] | None:
    # Only the lifecycle tests observe the child process, never its private channel.
    if isinstance(owner, SessionManager):
        owner = owner._observer  # pyright: ignore[reportPrivateUsage]
    return owner._process  # pyright: ignore[reportPrivateUsage]


@pytest.mark.anyio
@pytest.mark.integration
async def test_real_native_generation_observes_same_id_kernel_restart(tmp_path: Path) -> None:
    """Real Jupyter server and signed direct native identity, including restart."""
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
        assert await manager.generation(starting=True) == first
        worker = _worker(manager)
        if os.name == "posix":
            assert worker is not None
            assert worker.poll() is None
            # Exercise repeated socket teardown on the same isolated I/O thread.
            for _ in range(12):
                assert await manager.generation(starting=True) == first
                assert _worker(manager) is worker
        # Authenticated Jupyter restart retains the resource ID but replaces the process.
        async with create_client(record.url, manager.token) as http:
            restarted = await http.post(f"/api/kernels/{record.kernel_id}/restart")
            _ = restarted.raise_for_status()
        new = await kernel_generation(record, manager.token, starting=True)
        assert new != first
        assert await manager.generation(starting=True) == new
        assert _worker(manager) is worker
        if worker is not None:
            # A warm interpreter must still reopen the private file for each
            # exchange. Never return a remembered generation after its removal.
            connection = Path(record.state_dir) / "runtime" / f"kernel-{record.kernel_id}.json"
            hidden = connection.rename(connection.with_suffix(".away"))
            try:
                with pytest.raises(SessionRuntimeError, match="Could not verify"):
                    _ = await manager.generation(starting=True)
                assert worker.poll() is not None
            finally:
                _ = hidden.rename(connection)
            assert await manager.generation(starting=True) == new
        # A rejected HTTP credential never opens the native socket or key file.
        with pytest.raises(SessionRuntimeError, match="authentication"):
            _ = await kernel_generation(record, "z" * 43, starting=True)
    finally:
        await manager.stop()
        assert _worker(manager) is None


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


_FIXTURE_PROBE = """
import json, os, sys, time
assert sys.flags.isolated and sys.argv[1:] == ["--leased"]
for i, line in enumerate(sys.stdin, 1):
    ticket, config = json.loads(line)
    assert set(config) == {"kernel_id", "state_dir"}
    assert os.environ["PWD"] == os.getcwd()
    print(ticket + ":" + str(i), flush=True)
"""


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="private POSIX worker")
async def test_worker_uses_fresh_requests_and_retires_on_project_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await run_sync(tmp_path.resolve)
    other = project / "other"
    other.mkdir()
    record = info(project).model_copy(update={"python": sys.executable})
    observer = GenerationObserver()
    monkeypatch.setattr("jupyter_live_mcp.kernel_identity._PROBE", _FIXTURE_PROBE)
    cwd = connection_working_dir.set(project)
    try:
        assert await run_sync(observer.observe, record) == "1"
        first = _worker(observer)
        assert first is not None
        assert await run_sync(observer.observe, record) == "2"
        assert _worker(observer) is first
        _ = connection_working_dir.set(other)
        assert await run_sync(observer.observe, record) == "1"
        assert first.poll() is not None
        last = _worker(observer)
        assert last is not None
        assert last is not first
    finally:
        connection_working_dir.reset(cwd)
        await observer.aclose()
    assert last.poll() is not None
    await observer.aclose()


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "posix", reason="private POSIX worker")
@pytest.mark.parametrize(
    "reply",
    [
        "print('bad:older', flush=True)",
        "print(ticket + ':' + 'x' * 129, flush=True)",
        "break",
        "time.sleep(5)",
    ],
)
async def test_worker_discards_failed_channel_without_replaying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    record = info(tmp_path).model_copy(update={"python": sys.executable})
    observer = GenerationObserver()
    script = _FIXTURE_PROBE.partition("    assert os.environ")[0] + "    " + reply + "\n"
    monkeypatch.setattr("jupyter_live_mcp.kernel_identity._PROBE", script)
    monkeypatch.setattr("jupyter_live_mcp.kernel_identity._PROBE_TIMEOUT", 1)
    with pytest.raises(SessionRuntimeError, match="Could not verify"):
        _ = await run_sync(observer.observe, record)
    assert _worker(observer) is None


@pytest.mark.anyio
async def test_status_checks_reuse_only_the_authenticated_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = info(tmp_path)
    clients: list[httpx2.AsyncClient] = []
    requests: list[str] = []
    observer = GenerationObserver()

    def factory(url: str, token: str) -> httpx2.AsyncClient:
        def reply(request: httpx2.Request) -> httpx2.Response:
            assert "Cookie" not in request.headers
            assert request.url.path == f"/api/kernels/{record.kernel_id}"
            assert request.headers["Authorization"] == "token " + token
            requests.append(str(request.url))
            if len(requests) == 2:
                return httpx2.Response(403)
            return httpx2.Response(
                200,
                json={
                    "id": record.kernel_id,
                    "name": record.kernel_name,
                    "execution_state": "busy",
                },
                headers={"Set-Cookie": "fixture=never-reuse; Path=/"},
            )

        client = httpx2.AsyncClient(
            base_url=url,
            transport=httpx2.MockTransport(reply),
            headers={"Authorization": "token " + token},
        )
        clients.append(client)
        return client

    monkeypatch.setattr("jupyter_live_mcp.kernel_identity.create_client", factory)
    try:
        with pytest.raises(SessionRuntimeError, match="busy"):
            _ = await kernel_generation(record, "a" * 43, observer=observer)
        with pytest.raises(SessionRuntimeError, match="authentication"):
            _ = await kernel_generation(record, "a" * 43, observer=observer)
        assert len(clients) == 1
        with pytest.raises(SessionRuntimeError, match="busy"):
            _ = await kernel_generation(record, "b" * 43, observer=observer)
        assert clients[0].is_closed
        other = record.model_copy(update={"url": "http://127.0.0.1:23157"})
        with pytest.raises(SessionRuntimeError, match="busy"):
            _ = await kernel_generation(other, "b" * 43, observer=observer)
        assert clients[1].is_closed
        assert len(clients) == 3
        assert len(requests) == 4
        assert requests[-1].startswith(other.url)
        assert _worker(observer) is None
    finally:
        await observer.aclose()
    assert all(client.is_closed for client in clients)
