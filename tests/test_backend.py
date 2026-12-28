# Copyright (c) 2026 jlee-ax
"""Verify the backend child cannot inherit another runtime or remote sandbox."""

import os
import sys
from pathlib import Path

import anyio
import pytest

from jupyter_live_mcp.backend import (
    BackendConnection,
    _backend_environment,  # pyright: ignore[reportPrivateUsage]
    _parameters,  # pyright: ignore[reportPrivateUsage]
)
from jupyter_live_mcp.document_profile import (
    _MODEL_EXPORT,  # pyright: ignore[reportPrivateUsage]
    document_child_args,
)
from jupyter_live_mcp.runtime_models import BackendTarget, SessionInfo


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


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_preload_waits_for_initialization_before_loading_the_observer(tmp_path: Path) -> None:
    # Without an initialize request, even the managed source must never be opened.
    # The nonexistent observer would fail the child if the gate ever ran past EOF.
    command = [sys.executable, *document_child_args(tmp_path)]
    child = await anyio.run_process(command, input=b"", check=False)
    assert child.returncode == 0
    assert not child.stdout
    assert not [entry async for entry in anyio.Path(tmp_path).iterdir()]


_MODEL_FIXTURE = """
from contextlib import contextmanager
from types import SimpleNamespace

class Cell:
    def __init__(self):
        self.doc = self
        self.depth = 0

    @contextmanager
    def transaction(self):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

cell = Cell()
class Document:
    def _cell_to_py(self, ycell, meta=None):
        if self.fail:
            raise ValueError("invalid cell")
        return ycell.depth

    def get(self, deduplicate=True):
        # Upstream can repair a duplicate ID immediately after each conversion.
        return (self._cell_to_py(cell, {}), cell.depth, self.other._cell_to_py(cell, {}),
                self._cell_to_py(cell), deduplicate)

model = SimpleNamespace(YNotebook=Document, pycrdt=SimpleNamespace(Map=Cell))
"""


@pytest.mark.anyio
async def test_managed_export_ends_each_cell_read_before_repairs(tmp_path: Path) -> None:
    assert _MODEL_EXPORT in document_child_args(tmp_path)[2]
    checks = """
doc = model.YNotebook()
doc.other = model.YNotebook()
doc.fail = doc.other.fail = False
assert doc.get(deduplicate=False) == (1, 0, 0, 0, False)
assert doc.get() == (1, 0, 0, 0, True)
assert doc._cell_to_py(cell, {}) == 0
assert Document._cell_to_py is not model.YNotebook._cell_to_py
doc.fail = True
try:
    doc.get()
except ValueError as error:
    assert str(error) == "invalid cell"
else:
    raise AssertionError("lost conversion failure")
doc.fail = False
assert cell.depth == 0 and doc._cell_to_py(cell, {}) == 0
assert doc.get() == (1, 0, 0, 0, True)
"""
    child = await anyio.run_process(
        [sys.executable, "-I", "-c", _MODEL_FIXTURE + _MODEL_EXPORT + checks], check=False
    )
    assert child.returncode == 0, child.stderr


@pytest.mark.integration
@pytest.mark.anyio
async def test_real_export_keeps_duplicate_repairs_separate() -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    fixture = """
import json
import warnings
from jupyter_nbmodel_client import model

def observe():
    client = model.NotebookModel()
    doc = client._doc
    doc.source = dict(nbformat=4, nbformat_minor=5, metadata={}, cells=[
        dict(cell_type="code", id=str(i), source=str(i), execution_count=i,
             metadata={"nested": [True, 1, 1.25]}, outputs=[]) for i in range(6)])
    for i in range(3):
        doc.ycells[i + 3]["id"] = str(i)
    # The final cell is an exact duplicate, so it must not create a write.
    doc.append_cell(doc.get_cell(0))
    changes = []
    handle = doc.ydoc.observe(lambda event: changes.append(len(event.update)))
    try:
        assert len(doc.get(deduplicate=False)["cells"]) == 7 and not changes
        with warnings.catch_warnings(record=True) as issues:
            warnings.simplefilter("always")
            result = client.as_dict()
        assert len(issues) == 3
        assert client.as_dict() == result
        assert len(changes) == 3 and all(changes)
        assert len({c["id"] for c in result["cells"]}) == len(result["cells"]) == 6
        for c in result["cells"][3:6]:
            c.pop("id")  # Fresh IDs are randomly generated.
        return json.dumps(result, sort_keys=True, allow_nan=False)
    finally:
        doc.ydoc.unobserve(handle)

expected = observe()
"""
    child = await anyio.run_process(
        [python, "-I", "-c", fixture + _MODEL_EXPORT + "\nassert observe() == expected"],
        check=False,
    )
    assert child.returncode == 0, child.stderr


@pytest.mark.anyio
async def test_preloaded_transport_is_bound_to_the_original_launch(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    target = BackendTarget(
        python=sys.executable,
        url="http://127.0.0.1:1",
        project=str(project),
        state_dir=str(tmp_path),
    )
    params = _parameters(target, "first", managed=True)
    async with anyio.create_task_group() as tasks:
        backend = BackendConnection(tasks)
        await backend.preload(target, "first")
        original = backend._preloaded  # pyright: ignore[reportPrivateUsage]
        assert original
        assert original.streams
        assert original.matches(params)
        assert not backend.ready
        assert not backend.tools
        assert not original.matches(_parameters(target, "second", managed=True))
        assert not original.matches(_parameters(target, "first", managed=False))
        changed = target.model_copy(update={"url": "http://127.0.0.1:2"})
        assert not original.matches(_parameters(changed, "first", managed=True))
        if os.name == "nt":
            # Windows keeps a live child's working directory open.
            await original.close()
        _ = project.rename(tmp_path / "previous")
        project.mkdir()
        assert not original.matches(params)
        async with backend._stdio(params) as active:  # pyright: ignore[reportPrivateUsage]
            assert original.streams is None
            assert not active[0].statistics().current_buffer_used
        await backend.stop()


@pytest.mark.anyio
async def test_preload_handoff_and_cancellation_close_the_owning_task(tmp_path: Path) -> None:
    target = BackendTarget(
        python=sys.executable,
        url="http://127.0.0.1:1",
        project=str(tmp_path),
        state_dir=str(tmp_path),
    )
    params = _parameters(target, "first", managed=True)
    async with anyio.create_task_group() as tasks:
        backend = BackendConnection(tasks)
        await backend.preload(target, "first")
        pending = backend._preloaded  # pyright: ignore[reportPrivateUsage]
        assert pending
        assert pending.streams
        with anyio.CancelScope() as cancelled:
            async with backend._stdio(params) as active:  # pyright: ignore[reportPrivateUsage]
                assert active is pending.streams
                cancelled.cancel()
                await anyio.sleep_forever()
        assert cancelled.cancelled_caught
        assert pending.streams is None
        await backend.preload(target, "second")
        unused = backend._preloaded  # pyright: ignore[reportPrivateUsage]
        assert unused
        assert unused.streams
        with anyio.CancelScope() as cancelled:
            cancelled.cancel()
            await backend.stop()
        assert unused.streams is None
        assert not backend.ready


@pytest.mark.anyio
async def test_backend_start_failure_before_task_ownership_never_strands_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = SessionInfo(
        python=sys.executable,
        project=str(tmp_path),
        prefix=sys.prefix,
        url="http://127.0.0.1:1",
        token_file=str(tmp_path / "token"),
        kernel_id="fixture",
        kernel_name="jupyter-live",
        state_dir=str(tmp_path),
    )

    def missing(_state: Path) -> list[str]:
        raise FileNotFoundError

    tasks = anyio.create_task_group()
    backend = BackendConnection(tasks)
    async with tasks:
        backend._document_observer = True  # pyright: ignore[reportPrivateUsage]
        with monkeypatch.context() as fault:
            fault.setattr("jupyter_live_mcp.backend.document_child_args", missing)
            with pytest.raises(FileNotFoundError):
                await backend.start(info, "fixture")
        with anyio.fail_after(1):
            await backend.stop()
        assert backend.epoch == 0
    # A retired lifespan can reject task creation before _run enters its finally block.
    with pytest.raises(RuntimeError):
        await backend.start(info, "fixture")
    with anyio.fail_after(1):
        await backend.stop()
    assert not backend.ready
