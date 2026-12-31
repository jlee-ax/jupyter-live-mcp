# Copyright (c) 2026 jlee-ax
"""Native documents on a real YNotebook in the isolated Jupyter interpreter."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast
from uuid import uuid4

import anyio
import anyio.lowlevel
import pytest
from mcp.types import TextContent
from pydantic import BaseModel

from jupyter_live_mcp.document_profile import DOCUMENT_CHILD_TOOL
from jupyter_live_mcp.document_recovery import DocumentRecovery
from jupyter_live_mcp.native_documents import create_document
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.server import create_server, lifespan

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import JsonValue

    from jupyter_live_mcp.controller import Controller

_WORKER: Final = r"""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from jupyter_ydoc.ynotebook import YNotebook


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, Path(sys.argv[1]) / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


load("jupyter_live_document_provenance_v1", "document_provenance.py")
api = load("jupyter_live_document_runtime_v1", "document_server_runtime.py")
assert not {"mcp", "jupyter_mcp_server", "datalayer"}.intersection(sys.modules)
"""

_RENDER: Final = (
    _WORKER
    + r"""
png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
       "x8AAwMCAO+/aX8AAAAASUVORK5CYII=")
outputs = [
    dict(output_type="stream", name="stderr", text=["one\n", "two"]),
    dict(output_type="error", ename="Error", evalue="failure",
         traceback=["line 1", "\x1b[1;31mfailure\x1b[0m"]),
    dict(output_type="stream", name="stdout", text=""),
]
for bundle in [
    {"image/png": png, "text/markdown": "alternate"},
    {"text/markdown": ["hello\n", "world"], "text/plain": "alternate"},
    {"application/json": [1.0, {"value": "한글"}], "text/plain": "alternate"},
    {"text/latex": "x", "application/json": [2.0]},
    {"text/html": "<table></table>", "text/plain": "table"},
    {"text/html": "<table></table>"},
    {"application/custom": "private"},
]:
    outputs.append(dict(output_type="display_data", metadata={}, data=bundle))
doc = YNotebook()
doc.set(dict(nbformat=4, nbformat_minor=5, metadata={}, cells=[
    dict(cell_type="markdown", metadata={}, id="intro", source="x\t y\n\n"),
    dict(cell_type="code", metadata={}, id="sample", execution_count=7,
         source=["print('한글')\n", "second\n"], outputs=outputs),
]))
room = SimpleNamespace(_document=doc)
before = doc.ydoc.get_update()
brief, = api._notebook(room, "demo", "brief", 0, 0)
assert brief.text == (
    "Notebook demo has 2 cells.\n\nIndex\tType\tCount\tFirst Line\n"
    "0\tmarkdown\tN/A\tx\t y...(1 lines hidden)\n"
    "1\tcode\t7\tprint('한글')...(1 lines hidden)"
)
detail, = api._notebook(room, "demo", "detailed", 1, 1)
header = "=====Cell 1 | type: code | execution count: 7====="
assert detail.text == "Notebook demo has 2 cells.\n\n" + header + "\n\nprint('한글')\nsecond\n\n\n"
items = [block.payload() for block in api._read_cell(room, 1, include_outputs=True)]
assert items[4] == dict(type="image", mimeType="image/png", data=png)
assert [block["text"] for block in items if block["type"] == "text"] == [
    header, "print('한글')\nsecond", "one\ntwo", "line 1\nfailure", "hello\nworld",
    json.dumps([1, {"value": "한글"}], indent=2, ensure_ascii=False), "x", "table",
    "[HTML Output]", "[display_data Data: keys=['application/custom']]",
]
assert [x.payload() for x in api._read_cell(room, 1, include_outputs=False)] == items[:2]
assert doc.ydoc.get_update() == before
mixed = [dict(output_type="display_data", metadata={},
              data={"application/json": {"integer": 1, "float": 2.0}})]
doc.ycells[1]["outputs"] = mixed
shown = api._published_content(room, 1, mixed, "numbers.ipynb")
assert json.loads(shown["content"][0]["text"]) == {"integer": 1, "float": 2.0}
assert '"integer": 1,' in shown["content"][0]["text"]
assert '"float": 2.0' in shown["content"][0]["text"]
print("rendered")
"""
)

_SAVE: Final = (
    _WORKER
    + r"""
import asyncio
import os
from tempfile import TemporaryDirectory
from unittest.mock import patch
import nbformat

async def exercise(root):
    manager = api.DocumentContentsManager(root_dir=str(root))
    path = root / "book.ipynb"
    moved = root / "original.ipynb"
    marker = b"external editor replacement"
    before = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(1)")])
    after = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(2)")])
    original = nbformat.writes(before).encode()
    path.write_bytes(original)
    def request():
        return api._Save(root, path.name, api._disk_state(path.stat()), api._source_content(after))

    async def call():
        token = api._SAVING.set(request())
        try:
            await manager._save_notebook(str(path), after)
        finally:
            api._SAVING.reset(token)

    check = api._Save.check_write
    def exchange(self, name, book):
        check(self, name, book)
        path.rename(moved)
        path.write_bytes(marker)

    with patch.object(api._Save, "check_write", exchange):
        try:
            await call()
        except api._UnavailableError:
            pass
        else:
            raise AssertionError("replacement accepted")
    assert path.read_bytes() == marker and moved.read_bytes() == original
    path.unlink()
    moved.rename(path)
    identity = path.stat().st_ino
    write = os.pwrite
    def short_write(fd, data, offset):
        if os.fstat(fd).st_ino == identity and data != original:
            return write(fd, data[:20], offset)
        return write(fd, data, offset)

    with patch.object(os, "pwrite", short_write):
        try:
            await call()
        except OSError:
            pass
        else:
            raise AssertionError("partial write accepted")
    assert path.read_bytes() == original and path.stat().st_ino == identity
    backup = root / ".~book.ipynb"
    backup.write_bytes(marker)
    try:
        await call()
    except FileExistsError:
        pass
    else:
        raise AssertionError("existing recovery copy overwritten")
    assert backup.read_bytes() == marker and path.read_bytes() == original
    backup.unlink()
    await call()
    assert path.stat().st_ino == identity and request().confirmed()
    assert path.read_bytes() == (nbformat.writes(after).rstrip("\n") + "\n").encode()
    assert not backup.exists()

with TemporaryDirectory() as tmp:
    asyncio.run(exercise(Path(tmp).resolve()))
print("saved")
"""
)


_HISTORY: Final = r"""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from pycrdt import Doc
from jupyter_ydoc.ynotebook import YNotebook

def restore(updates):
    doc = Doc()
    model = YNotebook(doc)
    for update, in updates:
        doc.apply_update(update)
    return [model.get_cell(i) for i in range(len(model.ycells))]

with closing(sqlite3.connect(Path(sys.argv[2]).as_uri() + "?mode=ro", uri=True)) as db:
    assert db.execute("SELECT count(DISTINCT path) FROM yupdates").fetchone() == (1,)
    updates = db.execute("SELECT yupdate FROM yupdates ORDER BY timestamp, rowid").fetchall()
before = restore(updates[:int(sys.argv[3])])
after = restore(updates)
index = int(sys.argv[4])
if index:
    assert [c["id"] for c in before] == ["code-1", "code-2", "code-3"]
    assert [c["outputs"][0]["text"] for c in before] == ["1\n", "2\n", "3\n"]
else:
    assert len(before) == 1
assert after == before[:index] + before[index + 1:]
assert before[index]["id"] not in {c["id"] for c in after}
print("restored")
"""


def test_render_worker_compiles() -> None:
    _ = compile(_RENDER, "<native-document-render>", "exec")
    _ = compile(_SAVE, "<native-document-save>", "exec")
    _ = compile(_HISTORY, "<native-history-replay>", "exec")


@pytest.mark.integration
def test_native_notebook_rendering_preserves_live_content() -> None:
    _run_worker(_RENDER, "rendered")


@pytest.mark.integration
def test_native_save_rechecks_before_writing_and_preserves_replacements() -> None:
    _run_worker(_SAVE, "saved")


def _run_worker(source: str, expected: str, *args: str) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    code = Path(__file__).parents[1] / "src" / "jupyter_live_mcp"
    # diff-guard-ok: isolated selected interpreter checks only synthetic notebook fixtures.
    checked = subprocess.run(  # noqa: S603
        [python, "-I", "-c", source, str(code), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr[-3000:]
    assert checked.stdout.strip() == expected


def test_create_is_exclusive_and_keeps_the_original_file(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    target = root / "new.ipynb"

    def create(_: int) -> int | None:
        try:
            return create_document(root, target.name)
        except SessionRuntimeError as error:
            if "already exists" not in str(error):
                raise
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(create, range(4)))
    (fd,) = [item for item in results if item is not None]
    try:
        assert os.fstat(fd).st_ino == target.stat().st_ino
        assert target.stat().st_nlink == 1
        assert list(root.iterdir()) == [target]
        assert json.loads(target.read_bytes())["cells"][0]["source"] == ""
        marker = b"existing file"
        _ = target.write_bytes(marker)
        assert create(0) is None
        assert target.read_bytes() == marker
    finally:
        os.close(fd)


def test_create_rejects_an_aliased_parent(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "other").mkdir()
    (root / "shortcut").symlink_to(root / "other", target_is_directory=True)
    with pytest.raises(OSError, match=r"(?i)directory|links"):
        _ = create_document(root, "shortcut/new.ipynb")
    assert not (root / "other" / "new.ipynb").exists()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _named_edit(controller: Controller) -> None:
    opened = await controller.call(
        "use_notebook", {"notebook_name": "other", "notebook_path": "other.ipynb", "mode": "create"}
    )
    assert not opened.isError
    edited = await controller.call(
        "overwrite_cell_source",
        {"notebook_name": "first", "cell_index": 0, "cell_source": "print('first only')"},
    )
    assert not edited.isError
    current = await controller.call("read_cell", {"cell_index": 0})
    first = await controller.call("read_cell", {"notebook_name": "first", "cell_index": 0})
    assert not current.isError
    assert not first.isError
    assert "first only" in first.model_dump_json()
    assert "first only" not in current.model_dump_json()
    released = await controller.call("unuse_notebook", {"notebook_name": "other"})
    assert not released.isError


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_aliases_use_the_original_room_without_a_child_notebook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("JLM_EXPERIMENT_NATIVE_DOCUMENTS", "1")
    project = tmp_path / "project"
    await anyio.Path(project).mkdir()
    async with lifespan(create_server()) as controller:
        try:
            started = await controller.call(
                "start_session", {"project": str(project), "python_path": python}
            )
            assert not started.isError
            first = await controller.call(
                "use_notebook",
                {"notebook_name": "first", "notebook_path": "new.ipynb", "mode": "create"},
            )
            assert not first.isError
            await _named_edit(controller)
            await _uncertain_shared_release(controller, monkeypatch)
            invalid = anyio.Path(project / "invalid.ipynb")
            _ = await invalid.write_bytes(b"invalid fixture")
            with pytest.raises(SessionRuntimeError, match="could not be verified"):
                _ = await controller.call(
                    "use_notebook", {"notebook_name": "invalid", "notebook_path": invalid.name}
                )
            retained = await controller.call("read_cell", {"cell_index": 0})
            assert "first only" in retained.model_dump_json()
            second = await controller.call(
                "use_notebook", {"notebook_name": "second", "notebook_path": "new.ipynb"}
            )
            assert not second.isError
            for name in ("first", "second"):
                child = await controller.backend.call(DOCUMENT_CHILD_TOOL, {"name": name})
                assert child.structuredContent
                assert child.structuredContent["exists"] is False
            read = await controller.call("read_cell", {"notebook_name": "first", "cell_index": 0})
            assert not read.isError
            closed = await controller.call("unuse_notebook", {"notebook_name": "first"})
            assert closed.structuredContent == {"result": "Notebook 'first' unused successfully."}
            assert not (await controller.call("read_cell", {"cell_index": 0})).isError
            path = anyio.Path(project / "new.ipynb")
            _ = await path.rename(project / "original.ipynb")
            marker = b"independent replacement"
            _ = await path.write_bytes(marker)
            with pytest.raises(SessionRuntimeError, match="could not be verified"):
                _ = await controller.call("read_cell", {"cell_index": 0})
            assert await path.read_bytes() == marker
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


async def _uncertain_shared_release(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = controller.runtime.document_owner
    host = DocumentRecovery(controller.runtime, controller.backend, shared=True)
    original = DocumentRecovery._request  # pyright: ignore[reportPrivateUsage]

    async def discard_ack(self: DocumentRecovery, body: dict[str, JsonValue]) -> object:
        answer = await original(self, body)
        if body["op"] == "revoke":
            assert answer == {"revoked": True}
            message = "Test interrupted after revocation."
            raise SessionRuntimeError(message)
        return answer

    try:
        await host.verify_native()
        for name in ("primary", "another"):
            _, selected = await host.select_document(
                name, "new.ipynb", create=False, before_send=lambda: None
            )
            assert selected
        with monkeypatch.context() as patch:
            patch.setattr(DocumentRecovery, "_request", discard_ack)
            with pytest.raises(SessionRuntimeError, match="release was not confirmed"):
                _ = await host.release_document("primary")
        assert not host.available
        assert controller.runtime.document_owner == owner
        unaffected = await controller.call("read_cell", {"cell_index": 0})
        assert "first only" in unaffected.model_dump_json()
    finally:
        host.clear()


class _Stream(BaseModel):
    text: list[str] | str


class _WrittenCell(BaseModel):
    outputs: list[_Stream]


class _WrittenBook(BaseModel):
    cells: list[_WrittenCell]


async def _reject_duplicate(controller: Controller, path: anyio.Path) -> None:
    before = await path.read_bytes()
    args: dict[str, JsonValue] = {"notebook_name": "book", "response_format": "detailed"}
    cells = await controller.call("read_notebook", args)
    rejected = await controller.call("delete_cell", {"cell_indices": [0, 0]})
    assert rejected.isError
    assert "Duplicate cell indices" in rejected.model_dump_json()
    assert await controller.call("read_notebook", args) == cells
    assert await path.read_bytes() == before


async def _verify_storage_failure(controller: Controller, path: anyio.Path) -> None:
    # The stock YDoc room can finish its save task on read-only storage
    # without an exception and without changing any bytes on disk.
    before = await path.read_bytes()
    directory, file_mode = path.parent, (await path.stat()).st_mode
    directory_mode = (await directory.stat()).st_mode
    operation: dict[str, JsonValue] = {"cell_index": 0, "operation_id": str(uuid4())}
    try:
        await path.chmod(0o400)
        await directory.chmod(0o500)
        reply = await controller.call("execute_cell", operation)
        assert reply.isError
        assert reply.structuredContent
        assert reply.structuredContent["storage"] == "SAVE_UNVERIFIED"
        assert reply.structuredContent["executed"] is True
        assert await path.read_bytes() == before
        assert await controller.call("execute_cell", operation) == reply
        released = await controller.call("unuse_notebook", {"notebook_name": "book"})
        assert "unused successfully" in released.model_dump_json()
        selected = await controller.call(
            "use_notebook", {"notebook_name": "book", "notebook_path": "book.ipynb"}
        )
        assert not selected.isError
        shown = await controller.call("read_cell", {"cell_index": 0})
        assert isinstance(shown.content[-1], TextContent)
        assert shown.content[-1].text == "1\n"
    finally:
        await directory.chmod(directory_mode)
        await path.chmod(file_mode)
    assert await controller.call("execute_cell", operation) == reply
    count = await controller.call("execute_code", {"code": "print(total)"})
    assert isinstance(count.content[0], TextContent)
    assert count.content[0].text == "1\n"


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_edit_and_publication_verify_storage_without_execution_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("JLM_EXPERIMENT_NATIVE_DOCUMENTS", "1")
    project = anyio.Path(tmp_path / "project")
    await project.mkdir()
    path = project / "book.ipynb"
    async with lifespan(create_server()) as controller:
        try:
            started = await controller.call(
                "start_session", {"project": str(project), "python_path": python}
            )
            assert not started.isError
            opened = await controller.call(
                "use_notebook",
                {"notebook_name": "book", "notebook_path": path.name, "mode": "create"},
            )
            assert not opened.isError
            source = "total = globals().get('total', 0) + 1\nprint(total)"
            inserted = await controller.call(
                "insert_cell", {"cell_type": "code", "cell_source": source, "cell_index": 0}
            )
            assert not inserted.isError
            await _reject_duplicate(controller, path)
            await _verify_storage_failure(controller, path)
            edit = await controller.call(
                "overwrite_cell_source", {"cell_index": 1, "cell_source": "print('saved')"}
            )
            assert not edit.isError
            run = await controller.call("execute_cell", {"cell_index": 1})
            assert not run.isError
            assert run.content == [TextContent(type="text", text="saved\n")]
            saved = _WrittenBook.model_validate_json(await path.read_bytes(), strict=True)
            assert len(saved.cells) == 2
            assert "".join(saved.cells[0].outputs[0].text) == "1\n"
            assert "".join(saved.cells[1].outputs[0].text) == "saved\n"
            await _check_restart(controller)
            await _inflight_read(controller, monkeypatch)
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


async def _check_restart(controller: Controller) -> None:
    for index in range(31):
        opened = await controller.call(
            "use_notebook", {"notebook_name": f"other-{index}", "notebook_path": "book.ipynb"}
        )
        assert not opened.isError
    result = await controller.call("restart_notebook", {"notebook_name": "book"})
    assert not result.isError
    info = await controller.call("session_info", {})
    assert info.structuredContent
    assert info.structuredContent["notebook_rebind"] == "selection_required"
    fresh = await controller.call(
        "use_notebook", {"notebook_name": "fresh", "notebook_path": "book.ipynb"}
    )
    assert not fresh.isError
    released = await controller.call("unuse_notebook", {"notebook_name": "book"})
    assert released.structuredContent == {"result": "Notebook 'book' unused successfully."}
    selected = await controller.call(
        "use_notebook", {"notebook_name": "book", "notebook_path": "book.ipynb"}
    )
    assert not selected.isError
    status = await controller.call("session_info", {})
    assert (status.structuredContent or {}).get("notebook_rebind") != "selection_required"


async def _inflight_read(controller: Controller, monkeypatch: pytest.MonkeyPatch) -> None:
    # Pause after the actual authenticated document request and before its
    # reply can be accepted. The execution child does not carry this read.
    original = DocumentRecovery._document_reply  # pyright: ignore[reportPrivateUsage]
    count = 0
    backend = controller.backend
    epoch = backend.epoch

    async def interrupt(
        self: DocumentRecovery,
        body: dict[str, JsonValue],
        *,
        editing: bool = False,
        before_send: Callable[[], None] | None = None,
    ) -> object:
        nonlocal count
        result = await original(self, body, editing=editing, before_send=before_send)
        if body.get("op") == "read_cell":
            count += 1
            backend._signal_loss(epoch)  # pyright: ignore[reportPrivateUsage]
            await anyio.lowlevel.checkpoint()
        return result

    monkeypatch.setattr(DocumentRecovery, "_document_reply", interrupt)
    request: dict[str, JsonValue] = {"cell_index": 1, "operation_id": str(uuid4())}
    reply = await controller.call("read_cell", request)
    assert not reply.isError
    assert reply.content[-1] == TextContent(type="text", text="saved\n")
    assert backend.retired_failed_epoch(epoch)
    assert await controller.call("read_cell", request) == reply
    assert count == 1
    status = await controller.call("session_info", {})
    assert status.structuredContent
    assert status.structuredContent["in_flight_reads_recovered"] == 1


def _history_size(db: sqlite3.Connection) -> int:
    return cast("tuple[int]", db.execute("SELECT count(*) FROM yupdates").fetchone())[0]


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_release_finishes_an_outstanding_room_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _history_case(tmp_path, monkeypatch, empty=True)


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_history_preserves_outputs_before_reopening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _history_case(tmp_path, monkeypatch, empty=False)


def _populated_book() -> str:
    return json.dumps(
        {
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {
                "kernelspec": {"name": "python3", "display_name": "Python 3"},
                "language_info": {"name": "python"},
            },
            "cells": [
                {
                    "cell_type": "code",
                    "id": f"code-{i}",
                    "source": f"print({i})",
                    "execution_count": i,
                    "metadata": {"tags": [f"tag-{i}"]},
                    "outputs": [
                        {"output_type": "stream", "name": "stdout", "text": f"{i}\n"},
                        {
                            "output_type": "display_data",
                            "metadata": {},
                            "data": {"text/plain": str(i), "text/html": f"<b>{i}</b>"},
                        },
                    ],
                }
                for i in (1, 2, 3)
            ],
        }
    )


async def _history_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, empty: bool) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("JLM_EXPERIMENT_NATIVE_DOCUMENTS", "1")
    project = anyio.Path(tmp_path / "project")
    await project.mkdir()
    async with lifespan(create_server()) as controller:
        try:
            started = await controller.call(
                "start_session", {"project": str(project), "python_path": python}
            )
            assert not started.isError
            info = controller.runtime.info
            assert info is not None
            args: dict[str, JsonValue] = {"notebook_name": "book", "notebook_path": "book.ipynb"}
            if not empty:
                _ = await (project / "book.ipynb").write_text(_populated_book())
            first = await controller.call(
                "use_notebook", {**args, "mode": "create" if empty else "connect"}
            )
            assert not first.isError
            database = Path(info.state_dir) / ".jupyter_ystore.db"
            assert database.is_relative_to(tmp_path)
            assert database.is_file()
            with closing(sqlite3.connect(database, timeout=1)) as db:
                # Hold only the fixture's YStore writer. The notebook can
                # reach disk while the last RTC transaction is still queued.
                _ = db.execute("BEGIN IMMEDIATE")
                before = _history_size(db)
                assert before > 0
                index = 0 if empty else 1
                deleted = await controller.call("delete_cell", {"cell_indices": [index]})
                assert not deleted.isError

                async def release_writer() -> None:
                    await anyio.sleep(0.4)
                    db.rollback()

                async with anyio.create_task_group() as group:
                    _ = group.start_soon(release_writer)
                    released = await controller.call("unuse_notebook", {"notebook_name": "book"})
                    assert "unused successfully" in released.model_dump_json()
                _ = db.execute("BEGIN IMMEDIATE")
                assert _history_size(db) > before
                db.rollback()
            # Restoration must stand on its own before an RTC reopen can
            # reconcile a divergent YStore with the saved .ipynb.
            await anyio.to_thread.run_sync(
                _run_worker, _HISTORY, "restored", str(database), str(before), str(index)
            )
            reopened = await controller.call("use_notebook", args)
            assert not reopened.isError
            assert f"Notebook has {0 if empty else 2} cells." in reopened.model_dump_json()
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.parametrize("empty", [False, True])
async def test_native_headless_release_and_reopen_beyond_room_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, empty: bool
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("JLM_EXPERIMENT_NATIVE_DOCUMENTS", "1")
    project = anyio.Path(tmp_path / "project")
    await project.mkdir()
    async with lifespan(create_server()) as controller:
        try:
            started = await controller.call(
                "start_session", {"project": str(project), "python_path": python}
            )
            assert not started.isError
            for index in range(34):
                name = f"book-{index}"
                args: dict[str, JsonValue] = {
                    "notebook_name": name,
                    "notebook_path": f"{name}.ipynb",
                }
                first = await controller.call("use_notebook", {**args, "mode": "create"})
                assert not first.isError, name
                if empty:
                    deleted = await controller.call("delete_cell", {"cell_indices": [0]})
                    assert not deleted.isError
                elif index == 33:
                    changed = await controller.call(
                        "overwrite_cell_source", {"cell_index": 0, "cell_source": "print('last')"}
                    )
                    assert not changed.isError
                released = await controller.call("unuse_notebook", {"notebook_name": name})
                assert "unused successfully" in released.model_dump_json()
                if index in (0, 33):
                    path = project / f"{name}.ipynb"
                    before = await path.read_bytes()
                    reopened = await controller.call("use_notebook", args)
                    assert not reopened.isError, name
                    if empty:
                        assert "Notebook has 0 cells." in reopened.model_dump_json()
                    else:
                        read = await controller.call("read_cell", {"cell_index": 0})
                        assert not read.isError
                        if index == 33:
                            assert "print('last')" in read.model_dump_json()
                    again = await controller.call("unuse_notebook", {"notebook_name": name})
                    assert "unused successfully" in again.model_dump_json()
                    assert await path.read_bytes() == before
            if not empty:
                await _markdown_return(controller, project)
                await _repeated_code_return(controller)
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


async def _repeated_code_return(controller: Controller) -> None:
    args: dict[str, JsonValue] = {"notebook_name": "code", "notebook_path": "book-33.ipynb"}
    assert not (await controller.call("use_notebook", args)).isError
    for version in ("one", "two"):
        source = f"print('{version}')"
        edit = await controller.call(
            "overwrite_cell_source", {"cell_index": 0, "cell_source": source}
        )
        assert not edit.isError
        # Exercise both a recent disk save and an RTC store caught up with it.
        await anyio.sleep(0.6)
        released = await controller.call("unuse_notebook", {"notebook_name": "code"})
        assert not released.isError
        assert not (await controller.call("use_notebook", args)).isError
        live = await controller.call("read_cell", {"cell_index": 0})
        assert source in live.model_dump_json()


async def _markdown_return(controller: Controller, project: anyio.Path) -> None:
    path = project / "notes.ipynb"
    book: dict[str, JsonValue] = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {"name": "python3", "display_name": "Python 3"},
            "language_info": {"name": "python"},
        },
        "cells": [{"id": "notes", "metadata": {}, "cell_type": "markdown", "source": "begin"}],
    }
    _ = await path.write_text(json.dumps(book))
    args: dict[str, JsonValue] = {"notebook_name": "notes", "notebook_path": path.name}
    assert not (await controller.call("use_notebook", args)).isError
    edited = await controller.call("overwrite_cell_source", {"cell_index": 0, "cell_source": "end"})
    assert not edited.isError
    saved = await path.read_bytes()
    for _ in range(2):
        released = await controller.call("unuse_notebook", {"notebook_name": "notes"})
        assert not released.isError
        assert not (await controller.call("use_notebook", args)).isError
        text = await controller.call("read_cell", {"cell_index": 0})
        assert text.content[-1] == TextContent(type="text", text="end")
        assert saved == await path.read_bytes()


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_attach_refuses_a_legacy_server_before_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("JLM_EXPERIMENT_NATIVE_DOCUMENTS", raising=False)
    project = anyio.Path(tmp_path / "project")
    await project.mkdir()
    async with lifespan(create_server()) as legacy:
        started = await legacy.call(
            "start_session", {"project": str(project), "python_path": python}
        )
        assert not started.isError
        info = legacy.runtime.info
        assert info is not None
        request: dict[str, JsonValue] = {
            "state_dir": info.state_dir,
            "project": info.project,
            "python_path": info.python,
            "auto_reconnect": True,
        }
        try:
            assert not (await legacy.call("detach_session", {})).isError
            with monkeypatch.context() as options:
                options.setenv("JLM_EXPERIMENT_NATIVE_DOCUMENTS", "1")
                async with lifespan(create_server()) as native:
                    with pytest.raises(SessionRuntimeError, match="native notebook support"):
                        _ = await native.call("attach_session", request)
                    assert native.runtime.info is None
                    assert not await (project / "new.ipynb").exists()
        finally:
            if legacy.runtime.info is None:
                attached = await legacy.call("attach_session", request)
                assert not attached.isError
                assert legacy.runtime.info == info
            _ = await legacy.call("stop_session", {})
