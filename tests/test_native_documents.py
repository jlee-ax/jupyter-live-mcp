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


def binding(room, path):
    prepared = api._Save.prepare(path.parent, path.name)
    stamp, snapshot = prepared.state, prepared.original
    content = api._reloaded_content(room, allow_empty=True)
    assert snapshot is not None and content is not None
    proof = SimpleNamespace(checked=(stamp, content), baseline=(stamp, snapshot), revoked=False)
    return SimpleNamespace(room=room, proof=proof)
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

async def check_first_read(root, external):
    from jupyter_server_ydoc.loaders import FileLoader

    path = root / "initial.ipynb"
    room_id = "json:notebook:first"
    manager = api.DocumentContentsManager(root_dir=str(root))
    loader = FileLoader("first", SimpleNamespace(get_path=lambda _: path.name), manager)
    room = api.DocumentRoom("first", "json", "notebook", loader,
                            SimpleNamespace(emit=lambda *a, **kw: None), None, None, save_delay=60)
    original = nbformat.writes(nbformat.v4.new_notebook(
        cells=[nbformat.v4.new_code_cell("peer")])).encode()
    changed = original.replace(b"peer", b"kept")
    assert original != changed and len(original) == len(changed)
    path.write_bytes(original)
    authority = api.SourceAuthority(root, {room_id: room}.get, lambda r: r.ready,
                                    lambda *_: set(), api._reloaded_content)
    manager.authority = authority
    def event(action, message):
        authority.event(dict(room=room_id, path=path.name, action=action, msg=message))
    def completed(ticket, *, notebook):
        api.SourceAuthority.completed(ticket, notebook=notebook)
        import time
        time.sleep(0.02)
        before = path.stat()
        if external:
            path.write_bytes(changed)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert before.st_ctime_ns != path.stat().st_ctime_ns
    async def load():
        with patch.object(authority, "completed", completed):
            model = await loader.load_content("json", "notebook")
        event("load", "Content loaded from disk.")
        room._document.set(model["content"])
        room.ready = True
        event("initialize", "Room initialized")
        return authority.proof(room_id, room, path.name, api.physical_id(path.stat()))
    try:
        with patch.object(api, "_native_documents", True):
            proof = await asyncio.create_task(load())
            assert proof and proof.baseline is not None
            current = api._Save.prepare(root, path.name)
            try:
                current.check_baseline(proof)
            except api._ConflictError:
                assert external
            else:
                assert not external
            assert room._document.get_cell(0)["source"] == "peer"
            assert path.read_bytes() == (changed if external else original)
    finally:
        authority.close()
        await loader.clean()

async def check_rollback(root):
    # A failed write can still advance mtime. The next real RTC poll must
    # not reload the recovered bytes over the unsaved cell or a peer edit.
    from jupyter_server_ydoc.loaders import FileLoader

    path = root / "notify.ipynb"
    output = nbformat.v4.new_output("stream", name="stdout", text="original\n")
    manager = api.DocumentContentsManager(root_dir=str(root))
    loader = FileLoader("book", SimpleNamespace(get_path=lambda _: path.name), manager)
    room = api.DocumentRoom("room", "json", "notebook", loader,
                            SimpleNamespace(emit=lambda *a, **kw: None), None, None, save_delay=60)
    doc = room._document
    doc.set(nbformat.v4.new_notebook(cells=[
        nbformat.v4.new_code_cell("peer"),
        nbformat.v4.new_code_cell("result", execution_count=1, outputs=[output]),
    ]))
    original = nbformat.writes(nbformat.from_dict(doc.get())).encode()
    path.write_bytes(original)
    stamp = path.stat()
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns - 2_000_000_000))
    await loader.maybe_notify()
    state = api._disk_state(path.stat())
    api._clear_or_publish(doc.ycells[1], "clear_cell_output", {})
    doc.dirty = True
    saved = api._Save(root, path.name, state, api._reloaded_content(room, allow_empty=True))
    write = api._write_bytes
    calls = []
    def fail_target(fd, data):
        write(fd, data)
        calls.append(data)
        if len(calls) == 2:
            raise OSError("simulated write failure")
    with patch.object(api, "_write_bytes", fail_target):
        try:
            saved.publish(nbformat.from_dict(doc.get()), None)
        except OSError:
            pass
        else:
            raise AssertionError("failed write reported as successful")
    assert len(calls) == 3 and calls[0] == calls[2] == original != calls[1]
    assert path.read_bytes() == original and not saved.confirmed()
    doc.ycells[0]["source"].insert(0, "unsaved ")
    await loader.maybe_notify()
    assert doc.dirty and doc.get_cell(0)["source"] == "unsaved peer"
    assert doc.get_cell(1)["outputs"] == []
    assert path.read_bytes() == original
    await loader.clean()
    other = nbformat.writes(nbformat.v4.new_notebook()).encode()
    replaced = []
    def competing(fd, data):
        write(fd, data)
        if os.fstat(fd).st_ino == state[1] and data != original:
            path.write_bytes(other)
            replaced.append(True)
            raise OSError("concurrent update")
    current = api._reloaded_content(room, allow_empty=True)
    with patch.object(api, "_write_bytes", competing):
        try:
            operation = api._Save(root, path.name, api._disk_state(path.stat()), current)
            operation.publish(nbformat.from_dict(doc.get()), None)
        except (OSError, api._UnavailableError):
            pass
    assert replaced == [True]
    assert path.read_bytes() == other and (root / ".~notify.ipynb").read_bytes() == original

async def return_case(root, kind):
    path = root / (kind + ".ipynb")
    raw = b'{"cells": [], "metadata": {}}'
    path.write_bytes(raw)
    room_id = "json:notebook:closed"
    room = object()
    ready = False
    saved = api.SourceContent(b"same logical notebook", (True,))
    authority = api.SourceAuthority(
        root, lambda key: room if key == room_id else None,
        lambda active: active is room and ready,
        lambda *_: set(), lambda _: saved,
    )

    def emit(action, msg):
        authority.event(dict(room=room_id, path=path.name, action=action, msg=msg))

    async def load(first):
        nonlocal ready
        ticket = authority.begin(path.name, None)
        assert ticket.eligible
        with path.open("rb") as source:
            authority.opened(ticket, path, source.fileno())
            assert source.read()
            authority.closed(ticket, source.fileno())
        authority.completed(ticket, notebook=True)
        ticket.disk_content = saved
        if kind.startswith("closed-") and kind != "closed-missing":
            ticket.snapshot = api._file_snapshot(root, path.name, ticket.stamp)
            if kind == "closed-mismatch":
                ticket.snapshot = (*ticket.snapshot[:4], b"different")
        if not first and kind == "trust":
            ticket.disk_content = api.SourceContent(saved.persisted, (False,))
        if ticket.needs_snapshot():
            snapshot = api._file_snapshot(root, path.name, ticket.stamp)
            if kind in ("tracked", "tracking-removed", "other-flag"):
                flags = {"tracked": 64, "tracking-removed": 0, "other-flag": 1}[kind]
                snapshot = (*snapshot[:3], flags, snapshot[4])
            ticket.compare_snapshot(None if kind == "missing" else snapshot)
        if not first and kind == "late":
            path.write_bytes(raw + b" ")
        if not first and kind in ("store", "unmarked", "missing_resync"):
            emit("load", "Content loaded from the store SQLiteYStore")
            if kind == "unmarked":
                emit("initialize", "The file is out-of-sync with the ystore.")
                emit("load", "Content loaded from disk.")
        else:
            emit("load", "Content loaded from disk.")
        ready = True
        emit("initialize", "Room initialized")
        return authority.proof(room_id, room, path.name, api.physical_id(path.stat()))

    try:
        original = await asyncio.create_task(load(True))
        assert original is not None and original.checked is not None
        stamp = original.checked[0]
        reloaded = saved
        if kind in ("unmarked", "missing_resync"):
            saved = api.SourceContent(reloaded.persisted, (None,))
        if kind not in ("unverified", "closed-unverified"):
            snapshot = api._file_snapshot(root, path.name, stamp)
            assert snapshot is not None
            if kind in ("tracked", "tracking-removed", "other-flag"):
                snapshot = (*snapshot[:3], 64 if kind == "tracking-removed" else 0, snapshot[4])
            original.retiring = api.RetirementRead(stamp, snapshot, saved, reloaded)
        original.moved = kind == "moved"
        emit("clean", "Room deleted.")
        saved = reloaded
        assert original.descriptor is None
        retired = authority._cleaned[path.name]
        released = kind in ("unverified", "closed-unverified", "moved")
        assert (retired.descriptor is None) == released
        if kind.startswith("closed-"):
            authority._release_oldest()
            assert retired.descriptor is None and path.name not in authority._cleaned
            if kind == "closed-alias":
                authority._consume("json:notebook:other", "elsewhere.ipynb", stamp[:2])
            if kind == "closed-status":
                await asyncio.sleep(0.02)
                os.utime(path, ns=(path.stat().st_atime_ns, stamp[3]))
                assert path.stat().st_ctime_ns != stamp[4]
            room = object()
            ready = False
            opened = await asyncio.create_task(load(False))
            assert (opened is not None) == (kind == "closed-clean"), kind
            return
        if kind == "mapping":
            authority.mapping_unavailable()
        elif kind == "close":
            authority.close()
        elif kind == "alias":
            authority._consume("json:notebook:other", "elsewhere.ipynb", stamp[:2])
        else:
            room = object()
            ready = False
            await asyncio.sleep(0.02)
            if kind == "replaced":
                path.unlink()
                path.write_bytes(raw)
            elif kind == "reformatted":
                changed = raw.replace(b": []", b":[] ")
                assert changed != raw and json.loads(changed) == json.loads(raw)
                path.write_bytes(changed)
            elif kind == "mode":
                path.chmod(path.stat().st_mode & ~0o200)
            os.utime(path, ns=(path.stat().st_atime_ns, stamp[3]))
            assert path.stat().st_ctime_ns != stamp[4]
            opened = await asyncio.create_task(load(False))
            expected = kind in ("disk", "store", "unmarked") or (
                kind == "tracked" and sys.platform == "darwin"
            )
            assert (opened is not None) == expected, kind
        assert retired.descriptor is None
    finally:
        authority.close()

async def exercise(root):
    manager = api.DocumentContentsManager(root_dir=str(root))
    path = root / "book.ipynb"
    moved = root / "original.ipynb"
    marker = b"external editor replacement"
    before = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(1)")])
    after = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(2)")])
    original = nbformat.writes(before).encode()
    path.write_bytes(original)
    # The in-memory model initializes exactly two missing metadata fields.
    # This comparison is valid only for an unchanged, previously checked read.
    initialized = api._source_content(before, initialize=True)
    unchanged = api._Save(root, path.name, api._disk_state(path.stat()), initialized)
    assert not unchanged.confirmed()
    unchanged.unchanged_read = True
    assert unchanged.confirmed() and path.read_bytes() == original
    unchanged.original = api._file_snapshot(root, path.name, unchanged.state)
    assert unchanged.original is not None
    await asyncio.sleep(0.02)
    os.utime(path, ns=(path.stat().st_atime_ns, unchanged.state[3]))
    assert path.stat().st_ctime_ns != unchanged.state[4]
    assert unchanged.confirmed() and path.read_bytes() == original
    path.write_bytes(original + b"\n")
    assert not unchanged.confirmed()
    path.write_bytes(original)
    different = api._Save(root, path.name, api._disk_state(path.stat()),
                          api._source_content(after, initialize=True), unchanged_read=True)
    assert not different.confirmed()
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
    await check_rollback(root)
    for external in (False, True):
        await check_first_read(root, external)
    # The file was already read-only at load. Only restoring owner writes
    # on the identical original may admit the next explicit edit.
    resume = root / "resume.ipynb"
    resume.write_bytes(original)
    resume.chmod(0o400)
    first = api._Save.prepare(root, resume.name)
    proof = SimpleNamespace(baseline=(first.state, first.original))
    first.check_baseline(proof)
    assert first.read_only
    first.check_action("publish")
    resume.chmod(0o600)
    fresh = api._Save.prepare(root, resume.name)
    fresh.check_baseline(proof)
    fresh.check_action("overwrite_cell_source")
    assert not fresh.read_only
    amended = original.replace(b"print(1)", b"print(3)")
    assert amended != original and len(amended) == len(original)
    resume.write_bytes(amended)
    os.utime(resume, ns=(resume.stat().st_atime_ns, first.state[3]))
    try:
        api._Save.prepare(root, resume.name).check_baseline(proof)
    except api._ConflictError:
        pass
    else:
        raise AssertionError("restoring owner writes admitted an external edit")
    for kind in ("disk", "store", "missing", "unverified", "mode", "trust", "late",
                 "replaced", "reformatted", "mapping", "close", "alias", "moved",
                 "unmarked", "missing_resync", "tracked", "tracking-removed", "other-flag",
                 "closed-clean", "closed-unverified", "closed-status", "closed-mismatch",
                 "closed-missing", "closed-alias"):
        await return_case(root, kind)

with TemporaryDirectory() as tmp:
    asyncio.run(exercise(Path(tmp).resolve()))
print("saved")
"""
)


_SAVE_PEER: Final = (
    _WORKER
    + r"""
import asyncio
from tempfile import TemporaryDirectory
import nbformat

storage_mismatches = []

async def exercise(root, change, action, ordinary=False):
    path = root / "shared.ipynb"
    publishing = action in ("publish", "publish_read_v1")
    source = "original" if publishing or action == "clear_cell_output" else "edit"
    old = nbformat.v4.new_output("stream", name="stdout", text="old\n")
    new = nbformat.v4.new_output("stream", name="stdout", text="new\n")
    expected = [] if action == "clear_cell_output" else [new if publishing else old]
    started, changed = asyncio.Event(), asyncio.Event()
    writes = []
    async def save(model):
        if ordinary and change.startswith("live-"):
            # The unguarded path rejects an existing peer before editing.
            room.clients.add(object())
        if change == "live-write-error":
            raise OSError("simulated file rollback")
        if change == "no-write":
            return None
        if change.startswith("slow-"):
            started.set()
            await changed.wait()
        saving = api._SAVING.get()
        book = nbformat.from_dict(model["content"])
        if saving is None:
            nbformat.write(book, path)
            return {"hash": "later"}
        saving.check_write(str(path), book)
        saving.publish(book, None)
        writes.append(book.cells[0].source)
        return {"hash": "committed"}
    file_lock = asyncio.Lock()
    async def save_one(model):
        async with file_lock:
            return await save(model)
    loader = SimpleNamespace(path=path.name, observe=lambda *a: None,
                             maybe_save_content=save_one, _lock=file_lock)
    room = api.DocumentRoom("room", "json", "notebook", loader,
                            SimpleNamespace(emit=lambda *a, **kw: None), None, None, save_delay=60)
    if change == "disabled":
        room.awareness.set_local_state({"autosave": False})
    doc = room._document
    doc.set(nbformat.v4.new_notebook(cells=[
        nbformat.v4.new_code_cell("original", outputs=[old], execution_count=1),
        nbformat.v4.new_code_cell("peer"),
    ]))
    doc.dirty = True
    path.write_text(nbformat.writes(nbformat.from_dict(doc.get())))
    if change.startswith("live-"):
        # A browser keeps the room open. No idle release will flush this edit.
        if not ordinary:
            room.clients.add(object())
        doc.dirty = False
        records = [room.ydoc.get_update()]
        async def replay(book):
            for entry in records:
                book.apply_update(entry)
        async def record(delta):
            if change != "live-rollback":
                records.append(delta)
            if change == "live-undo":
                text = doc.ycells[0]["source"]
                text.insert(0, "x")
                del text[0]
            if change == "live-peer":
                doc.ycells[1]["source"].insert(0, "x")
        room.ystore = SimpleNamespace(apply_updates=replay, write=record)
    async def peer():
        await started.wait()
        doc.ycells[1 if change == "slow-peer" else 0]["source"].insert(0, "x")
        # Let the real RTC timer supersede the earlier request.
        await asyncio.sleep(0)
        changed.set()
    if change.startswith("slow-"):
        other = asyncio.create_task(peer())
    revisions = api._Revisions()
    def edit(body, owner):
        return revisions.apply(room, body["handle"], body["op"], body["args"])
    owner = object()
    def selected(handle, caller):
        if room._update_lock.locked():
            raise api._UnavailableError
        return room, path.name
    controller = api._NativeRooms(SimpleNamespace(
        root=root, _selected=selected, bindings={"book": binding(room, path)},
        owner=lambda capability: owner, edit=edit, revisions=revisions,
    ))
    verify = controller._verify_save
    observations = []
    async def interleave(current, saving, previous):
        stored = await verify(current, saving, previous)
        observations.append(stored)
        if change.startswith(("slow-", "prior-", "live-")):
            return stored
        if change == "layout-undo":
            doc.append_cell(nbformat.v4.new_code_cell("temporary"))
            del doc.ycells[-1]
        elif change == "disk-rewrite":
            path.write_text("external change")
        else:
            text = doc.ycells[0 if change.startswith("target") else 1]["source"]
            text.insert(0, "x")
            if change == "target-undo":
                del text[0]
        return stored
    controller._verify_save = interleave
    args = dict(cell_index=0)
    if not ordinary:
        args["expected_revision"] = revisions._issue("book", doc.ycells, 0, output=publishing)
    if publishing:
        args.update(outputs=[new], execution_count=2)
    elif action == "edit_cell_source":
        args.update(old_string="original", new_string="edit")
    elif action != "clear_cell_output":
        args.update(cell_source="edit")
    async def finish_prior():
        try:
            await asyncio.sleep(0)
            path.write_text(earlier + "\n")
            controller.adapter.bindings["book"].proof.baseline = binding(room, path).proof.baseline
            if change == "prior-undo":
                text = doc.ycells[0]["source"]
                text.insert(0, "z")
                del text[0]
        finally:
            file_lock.release()
    if change.startswith("prior-"):
        earlier = path.read_text()
        await file_lock.acquire()
        previous_save = asyncio.create_task(finish_prior())
    body = dict(handle="book", op=action, args=args)
    if ordinary:
        body.update(op="ordinary", path=path.name, args=dict(action=action, input=args))
    try:
        result = await controller.edit(body, owner, "local")
    except api._ConflictError:
        assert change == "prior-undo"
        await previous_save
        assert not writes and path.read_text() == earlier + "\n"
        assert doc.get_cell(0)["outputs"] == [old]
        assert str(doc.ycells[0]["source"]) == "original"
        return
    assert change != "prior-undo"
    if change.startswith("live-"):
        assert writes == ([] if change == "live-write-error" else [source])
        assert (result.get("storage") == "SAVE_UNVERIFIED") == (
            change not in ("live-gap", "live-peer")
        ), (action, change)
        if change == "live-peer":
            assert str(doc.ycells[1]["source"]) == "xpeer"
        if change in ("live-gap", "live-write-error"):
            assert await api._history_delta(room) is None, (action, change)
            assert len(records) == 2
        if change == "live-write-error":
            assert doc.dirty and not room._update_lock.locked()
        if change == "live-rollback":
            assert len(records) == 1
        return
    if change == "prior-save":
        await previous_save
    if change.startswith("slow-"):
        await asyncio.wait_for(other, 2)
        assert doc.dirty and not room._saving_document.done()
    if change == "slow-target":
        assert writes == [] and str(doc.ycells[0]["source"]) == "x" + source
    else:
        recorded = change not in ("no-write", "disabled")
        assert observations == [recorded], (action, change, observations)
    if change == "disabled":
        assert doc.dirty and not writes and room._saving_document is None
        assert nbformat.read(path, as_version=4).cells[0].source == "original"
    if not ordinary:
        assert result["cell_id"] == doc.ycells[0]["id"]
    elif action == "clear_cell_output":
        assert result["text"].startswith("Cell 0 output cleared")
    else:
        assert result["cell_index"] == 0
    if change in ("peer", "slow-peer", "prior-save"):
        if "storage" in result:
            storage_mismatches.append((action, ordinary, change, "falsely unverified"))
        assert writes == [source]
        cell = nbformat.read(path, as_version=4).cells[0]
        assert cell.source == source and cell.outputs == expected
        if action == "publish_read_v1":
            assert result["cells"][0]["outputs"] == expected
        assert str(doc.ycells[1]["source"]) == ("peer" if change == "prior-save" else "xpeer")
    elif result.get("storage") != "SAVE_UNVERIFIED":
        storage_mismatches.append((action, ordinary, change, "missed change"))
    if change.startswith("slow-"):
        # The peer's later normal save must include its edit as well.
        await room._save_to_disc()
        assert not doc.dirty and doc.hash == "later"
        final = nbformat.read(path, as_version=4).cells
        assert final[0].outputs == expected
        assert [c.source for c in final] == (
            [source, "xpeer"] if change == "slow-peer" else ["x" + source, "peer"]
        )

with TemporaryDirectory() as tmp:
    for action in ("clear_cell_output", "publish", "publish_read_v1", "edit_cell_source",
                   "overwrite_cell_source", "replace_code_revision_v1"):
        for change in ("peer", "target", "target-undo", "layout-undo", "no-write", "disk-rewrite",
                       "slow-peer", "slow-target", "disabled", "prior-save", "prior-undo",
                       "live-gap", "live-write-error", "live-peer", "live-rollback", "live-undo"):
            asyncio.run(exercise(Path(tmp).resolve(), change, action))
            if action in ("overwrite_cell_source", "edit_cell_source", "clear_cell_output"):
                asyncio.run(exercise(Path(tmp).resolve(), change, action, ordinary=True))
assert not storage_mismatches, storage_mismatches
print("interleaved")
"""
)


_SAVE_INSERT: Final = (
    _WORKER
    + r"""
import asyncio
import os
import time
from tempfile import TemporaryDirectory
from unittest.mock import patch
import nbformat

async def exercise(root, ordinary, change):
    path = root / "insert.ipynb"
    lock = asyncio.Lock()
    writes = []
    changes = []
    def touch(stage):
        if change not in ("status-" + stage, "different-" + stage):
            return
        stamp = path.stat()
        raw = path.read_bytes()
        if change.startswith("different-"):
            assert raw.count(b"peer") == 1
            path.write_bytes(raw.replace(b"peer", b"kept"))
        time.sleep(0.02)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        before, after = api._disk_state(stamp), api._disk_state(path.stat())
        assert before[:4] == after[:4] and before[4] != after[4]
        changes.append(stage)
    write = api._write_bytes
    def after_backup(fd, raw):
        write(fd, raw)
        if os.fstat(fd).st_ino != path.stat().st_ino:
            touch("backup")
    async def save(model):
        async with lock:
            book = nbformat.from_dict(model["content"])
            saving = api._SAVING.get()
            touch("check")
            saving.check_write(str(path), book)
            touch("publish")
            with patch.object(api, "_write_bytes", after_backup):
                saving.publish(book, None)
            writes.append([cell.id for cell in book.cells])
            return {"hash": "stored"}
    loader = SimpleNamespace(path=path.name, observe=lambda *a: None,
                             maybe_save_content=save, _lock=lock)
    room = api.DocumentRoom("room", "json", "notebook", loader,
                            SimpleNamespace(emit=lambda *a, **kw: None), None, None, save_delay=60)
    doc = room._document
    doc.set(nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("peer")]))
    path.write_text(nbformat.writes(nbformat.from_dict(doc.get())))
    owner = object()
    revisions = api._Revisions()
    def edit(body, caller):
        return revisions.apply(room, body["handle"], body["op"], body["args"])
    rooms = api._NativeRooms(SimpleNamespace(
        root=root, _selected=lambda h, caller: (room, path.name),
        bindings={"book": binding(room, path)},
        owner=lambda c: owner, edit=edit, revisions=revisions,
    ))
    verify = rooms._verify_save
    checks = []
    pending = asyncio.Event()
    async def interleave(current, saving, previous):
        if change == "cancel-before":
            pending.set()
            await asyncio.Future()
        stored = await verify(current, saving, previous)
        checks.append(stored)
        touch("confirmed")
        if change == "cancel-after":
            pending.set()
            await asyncio.Future()
        if change in ("target-undo", "peer-undo", "target"):
            text = doc.ycells[0 if change == "peer-undo" else 1]["source"]
            text.insert(0, "x")
            if change.endswith("-undo"):
                del text[0]
        elif change == "layout-undo":
            doc.append_cell(nbformat.v4.new_code_cell("temporary"))
            del doc.ycells[-1]
        elif change == "evicted":
            for _ in range(api._MAX_REVISIONS):
                revisions.apply(room, "book", "read_cell", {"cell_index": 0})
        elif change == "disk-rewrite":
            path.write_text(path.read_text() + "\n")
        return stored
    rooms._verify_save = interleave
    action = "insert_execute_code_cell"
    args = dict(cell_index=-1, cell_source="2 + 2")
    if ordinary:
        body = dict(op="ordinary", args=dict(action=action, input=args))
    else:
        args["expected_revision"] = revisions._issue("book", doc.ycells, None)
        body = dict(op=action, args=args)
    request = rooms.edit(dict(body, handle="book", path=path.name), owner, "local")
    if change in ("different-prior", "different-waiting"):
        original = path.read_bytes()
        async with lock:
            if change == "different-prior":
                touch("prior")
            task = asyncio.create_task(request)
            await asyncio.sleep(0)
            assert not task.done()
            if change == "different-waiting":
                touch("waiting")
        try:
            await task
        except api._ConflictError:
            pass
        else:
            raise AssertionError("unseen external edit accepted")
        assert changes and path.read_bytes() == original.replace(b"peer", b"kept")
        assert not lock.locked() and not writes and not checks and len(doc.ycells) == 1
        return
    if change.startswith("prepare-"):
        original = path.read_bytes()
        external = original.replace(b"peer", b"kept")
        assert external != original
        if change == "prepare-read":
            read = os.pread
            touched = []
            def interleave_read(fd, count, offset):
                if not touched and os.path.samestat(os.fstat(fd), path.stat()):
                    stamp = path.stat()
                    time.sleep(0.02)
                    path.write_bytes(external)
                    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                    touched.append(True)
                return read(fd, count, offset)
            with patch.object(os, "pread", interleave_read):
                try:
                    await request
                except api._UnavailableError:
                    pass
                else:
                    raise AssertionError("changed first read accepted")
            assert touched == [True] and path.read_bytes() == external
            assert not lock.locked() and not writes and not checks and len(doc.ycells) == 1
            return
        run = asyncio.to_thread
        async def change_file(function, *args, **kwargs):
            assert function == api._Save.prepare
            if change == "prepare-cancel":
                pending.set()
                await asyncio.Future()
            if change == "prepare-after":
                saved = await run(function, *args, **kwargs)
            stamp = path.stat()
            await asyncio.sleep(0.02)
            path.write_bytes(external)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            if change == "prepare-before":
                return await run(function, *args, **kwargs)
            return saved
        with patch.object(asyncio, "to_thread", change_file):
            task = asyncio.create_task(request)
            if change == "prepare-cancel":
                await asyncio.wait_for(pending.wait(), 2)
                assert task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                assert change == "prepare-cancel" and path.read_bytes() == original
            except api._UnavailableError:
                assert change != "prepare-cancel" and path.read_bytes() == external
            else:
                raise AssertionError("edit applied after a change during save preparation")
        assert not lock.locked() and not writes and not checks and len(doc.ycells) == 1
        assert not any(item.output_only for item in revisions._live.values())
        return
    if change.startswith("cancel-"):
        task = asyncio.create_task(request)
        await asyncio.wait_for(pending.wait(), 2)
        assert any(item.output_only for item in revisions._live.values())
        keep = revisions._issue("book", doc.ycells, 0)
        assert task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("cancellation swallowed")
        assert list(revisions._live) == [keep], (ordinary, change, "unreturned revision")
        assert revisions._live[keep].unchanged(doc.ycells)
        assert checks == ([True] if change == "cancel-after" else [])
        return
    if change in ("status-prepare", "status-read"):
        run, read = asyncio.to_thread, os.pread
        async def prepare(function, *args, **kwargs):
            if function == api._Save.prepare:
                touch("prepare")
            return await run(function, *args, **kwargs)
        def first_read(fd, count, offset):
            if not changes and os.path.samestat(os.fstat(fd), path.stat()):
                touch("read")
            return read(fd, count, offset)
        with patch.object(asyncio, "to_thread", prepare), patch.object(os, "pread", first_read):
            reply = await request
    else:
        reply = await request
    notebook = nbformat.read(path, as_version=4)
    if change.startswith(("different-", "status-")):
        assert changes == [change.split("-")[1]]
    if change.startswith("different-"):
        saved = change == "different-confirmed"
        assert checks == [saved] and len(writes) == int(saved), (ordinary, change, checks)
        assert len(notebook.cells) == 1 + int(saved)
        assert notebook.cells[0].source == "kept"
        assert len(doc.ycells) == 2 and doc.get_cell(1)["source"] == "2 + 2"
        assert "revision" not in reply and not any(r.output_only for r in revisions._live.values())
        return reply.get("storage")
    assert checks == [True] and writes == [[cell.id for cell in notebook.cells]], (ordinary, change)
    assert len(notebook.cells) == 2 and notebook.cells[1].source == "2 + 2"
    assert reply["cell_id"] == notebook.cells[1].id and reply["cell_index"] == 1
    allowed = change in ("unchanged", "peer-undo") or change.startswith("status-")
    revision = revisions._live.get(reply.get("revision"))
    current = bool(revision and revision.output_only and revision.unchanged(doc.ycells))
    assert current == allowed, (change, current)
    if allowed:
        claim = revisions._claim(
            "book", doc.ycells, "publish", {"expected_revision": reply["revision"]}
        )
        assert claim is revision
    else:
        assert "revision" not in reply
    assert not any(item.output_only for item in revisions._live.values())
    return reply.get("storage")

mismatches = []
with TemporaryDirectory() as tmp:
    for ordinary in (False, True):
        for change in ("unchanged", "peer-undo", "target-undo", "layout-undo", "evicted", "target",
                       "disk-rewrite", "status-prepare", "status-read",
                       "status-check", "status-publish", "status-backup",
                       "status-confirmed", "different-check", "different-publish",
                       "different-backup", "different-confirmed"):
            storage = asyncio.run(exercise(Path(tmp).resolve(), ordinary, change))
            allowed = change in ("unchanged", "peer-undo") or change.startswith("status-")
            wanted = None if allowed else "SAVE_UNVERIFIED"
            if storage != wanted:
                mismatches.append((ordinary, change, storage))
        for change in ("different-prior", "different-waiting",
                       "cancel-before", "cancel-after", "prepare-before",
                       "prepare-after", "prepare-read", "prepare-cancel"):
            asyncio.run(exercise(Path(tmp).resolve(), ordinary, change))
assert not mismatches, mismatches
print("insertion verified")
"""
)


_WAIT: Final = (
    _WORKER
    + r"""
import asyncio
from tempfile import TemporaryDirectory
import nbformat

async def exercise(root, action, args, change):
    path = root / "pending.ipynb"
    doc = YNotebook()
    output = nbformat.v4.new_output("stream", name="stdout", text="keep\n")
    doc.set(nbformat.v4.new_notebook(cells=[
        nbformat.v4.new_code_cell("original"),
        nbformat.v4.new_code_cell("original", outputs=[output], execution_count=1),
        nbformat.v4.new_code_cell("third"),
    ]))
    path.write_text(nbformat.writes(nbformat.from_dict(doc.get())))
    room = object.__new__(api.DocumentRoom)
    room._document, room.clients, room._saving_document = doc, set(), None
    room._file = SimpleNamespace(_lock=asyncio.Lock())
    owner = object()
    rooms = api._NativeRooms(SimpleNamespace(
        root=root, _selected=lambda handle, caller: (room, path.name),
        bindings={"book": binding(room, path)},
        owner=lambda capability: owner, revisions=api._Revisions(),
    ))
    if change == "capacity":
        doc.ycells[2]["source"].insert(0, "a" * 460000)
        path.write_text(nbformat.writes(nbformat.from_dict(doc.get())))
        rooms.adapter.bindings["book"] = binding(room, path)
        original = path.read_bytes()
        before = room._document.get(deduplicate=False)
        request = dict(handle="book", op="ordinary", path=path.name,
                       args=dict(action=action, input=args))
        try:
            await rooms.edit(request, owner, "local")
        except api._ConflictError:
            pass
        else:
            raise AssertionError("cumulative notebook limit bypassed")
        assert doc.get(deduplicate=False) == before and path.read_bytes() == original
        assert not room._file._lock.locked() and room._saving_document is None
        assert api._reloaded_content(room) is not None
        # The aggregate budget counts characters. A Y text reports bytes
        # even when this same source fits as a JSON string.
        korean = "한" * 153400
        doc.append_cell(nbformat.v4.new_code_cell(korean))
        assert len(doc.ycells[3]["source"]) == len(korean.encode())
        assert api._reloaded_content(room) is not None
        assert api._rows(room, 0, 4).endswith(korean)
        return
    await room._file._lock.acquire()
    remote = object()
    if change == "present":
        room.clients.add(remote)
    async def earlier_write():
        try:
            room.clients.add(remote)
            if change == "delete":
                del doc.ycells[0]
            elif change == "undo":
                text = doc.ycells[0]["source"]
                text.insert(0, "x")
                del text[0]
            elif change == "unrelated":
                doc.ycells[2]["source"].insert(0, "x")
            if change != "stays":
                room.clients.discard(remote)
            return doc.get(deduplicate=False)
        finally:
            room._file._lock.release()
    prior = asyncio.create_task(earlier_write())
    conflict = False
    try:
        await rooms.edit({
            "handle": "book", "op": "ordinary", "path": path.name,
            "args": {"action": action, "input": args},
        }, owner, "local")
    except api._ConflictError:
        conflict = True
    previous = await prior
    if change in ("delete", "undo", "present", "stays"):
        assert doc.get(deduplicate=False) == previous, (action, change, "wrong target")
        assert conflict, (action, change)
    else:
        assert not conflict
        assert str(doc.ycells[0]["source"]) == "edited"
        assert doc.get(deduplicate=False)["cells"][1] == previous["cells"][1]
        assert str(doc.ycells[2]["source"]) == ("xthird" if change == "unrelated" else "third")

with TemporaryDirectory() as tmp:
    text = "b" * 460000
    for action, args in [
        ("overwrite_cell_source", dict(cell_index=1, cell_source=text)),
        ("edit_cell_source", dict(cell_index=1, old_string="original", new_string=text)),
        ("insert_cell", dict(cell_index=1, cell_source=text, cell_type="code")),
        ("insert_execute_code_cell", dict(cell_index=-1, cell_source=text)),
    ]:
        asyncio.run(exercise(Path(tmp).resolve(), action, args, "capacity"))
    for action, args in [
        ("overwrite_cell_source", dict(cell_index=0, cell_source="edited")),
        ("edit_cell_source", dict(cell_index=0, old_string="original", new_string="edited")),
        ("clear_cell_output", dict(cell_index=0)),
        ("move_cell", dict(source_index=0, target_index=1)),
        ("delete_cell", dict(cell_indices=[0])),
        ("insert_cell", dict(cell_index=0, cell_source="edited", cell_type="code")),
        ("insert_execute_code_cell", dict(cell_index=0, cell_source="edited")),
    ]:
        for change in ("delete", "undo", "present", "stays"):
            asyncio.run(exercise(Path(tmp).resolve(), action, args, change))
        if action in ("overwrite_cell_source", "edit_cell_source"):
            for change in ("unchanged", "unrelated"):
                asyncio.run(exercise(Path(tmp).resolve(), action, args, change))
print("waited")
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
expected = before[:index] + before[index + 1:]
if sys.argv[5:] == ["moved"]:
    assert [c["id"] for c in expected] == ["code-1", "code-3"]
    expected.reverse()
assert after == expected, [c["id"] for c in after]
assert before[index]["id"] not in {c["id"] for c in after}
print("restored")
"""


def test_render_worker_compiles() -> None:
    _ = compile(_RENDER, "<native-document-render>", "exec")
    _ = compile(_SAVE, "<native-document-save>", "exec")
    _ = compile(_SAVE_PEER, "<native-document-peer-save>", "exec")
    _ = compile(_SAVE_INSERT, "<native-document-insert-save>", "exec")
    _ = compile(_WAIT, "<native-document-queued-edit>", "exec")
    _ = compile(_HISTORY, "<native-history-replay>", "exec")


@pytest.mark.integration
def test_native_notebook_rendering_preserves_live_content() -> None:
    _run_worker(_RENDER, "rendered")


@pytest.mark.integration
def test_native_save_rechecks_before_writing_and_preserves_replacements() -> None:
    _run_worker(_SAVE, "saved")


@pytest.mark.integration
def test_native_saved_edit_only_accepts_unrelated_later_changes() -> None:
    _run_worker(_SAVE_PEER, "interleaved")


@pytest.mark.integration
def test_native_insert_only_returns_a_current_execution_revision() -> None:
    _run_worker(_SAVE_INSERT, "insertion verified")


@pytest.mark.integration
def test_native_ordinary_edit_keeps_its_target_while_waiting_for_a_save() -> None:
    _run_worker(_WAIT, "waited")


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


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_same_index_move_keeps_the_original_file_and_claims_the_revision(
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
            before = await path.read_bytes()
            prior = await path.stat()
            unchanged = prior.st_mtime_ns
            await anyio.sleep(0.02)
            os.utime(path, ns=(prior.st_atime_ns, unchanged))
            assert (await path.stat()).st_ctime_ns != prior.st_ctime_ns
            args: dict[str, JsonValue] = {"source_index": 0, "target_index": 0}
            ordinary = await controller.call("move_cell", args.copy())
            assert not ordinary.isError, ordinary.model_dump_json()
            assert "moved successfully from index 0 to 0" in ordinary.model_dump_json()
            decimal = await controller.call("move_cell", {"source_index": 0.0, "target_index": 0.0})
            assert decimal == ordinary
            actual = await controller.call("read_cell", {"cell_index": 0.0})
            assert not actual.isError
            assert actual == await controller.call("read_cell", {"cell_index": 0})
            same = await controller.call(
                "overwrite_cell_source", {"cell_index": 0, "cell_source": ""}
            )
            assert not same.isError, same.model_dump_json()
            assert "no changes detected" in same.model_dump_json()
            read = await controller.call(
                "read_notebook", {"notebook_name": "book", "for_edit": True}
            )
            assert read.structuredContent
            args["expected_revision"] = read.structuredContent["revision"]
            checked = await controller.call("move_cell", args.copy())
            assert not checked.isError, checked.model_dump_json()
            assert checked.structuredContent
            assert checked.structuredContent["cell_index"] == 0
            stale = await controller.call("move_cell", args.copy())
            assert stale.isError
            assert "EDIT_CONFLICT" in stale.model_dump_json()
            assert await path.read_bytes() == before
            assert (await path.stat()).st_mtime_ns == unchanged
            await _external_edit_before_call(controller, path)
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


async def _external_edit_before_call(controller: Controller, path: anyio.Path) -> None:
    await _reject_read_only_replacement(controller, path)
    for source in ("first", "prior"):
        current = await controller.call("read_cell", {"cell_index": 0, "for_edit": True})
        assert current.structuredContent
        result = await controller.call(
            "overwrite_cell_source",
            {
                "cell_index": 0,
                "cell_source": source,
                "expected_revision": current.structuredContent["revision"],
            },
        )
        assert not result.isError
    layout = await controller.call("read_notebook", {"notebook_name": "book", "for_edit": True})
    assert layout.structuredContent
    before = await path.read_bytes()
    stamp = await path.stat()
    peer = before.replace(b"prior", b"other")
    assert peer != before
    _ = await path.write_bytes(peer)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert os.path.samestat(stamp, await path.stat())
    declined = await controller.call(
        "insert_cell",
        {
            "cell_index": -1,
            "cell_type": "code",
            "cell_source": "new",
            "expected_revision": layout.structuredContent["revision"],
        },
    )
    assert declined.isError
    assert "EDIT_CONFLICT" in declined.model_dump_json()
    assert "SAVE_UNVERIFIED" not in declined.model_dump_json()
    assert await path.read_bytes() == peer
    visible = await controller.call("read_notebook", {"notebook_name": "book"})
    assert not visible.isError
    assert "has 1 cells" in visible.model_dump_json()


async def _reject_duplicate(controller: Controller, path: anyio.Path) -> None:
    before = await path.read_bytes()
    args: dict[str, JsonValue] = {"notebook_name": "book", "response_format": "detailed"}
    cells = await controller.call("read_notebook", args)
    rejected = await controller.call("delete_cell", {"cell_indices": [0, 0]})
    assert rejected.isError
    assert "Duplicate cell indices" in rejected.model_dump_json()
    assert await controller.call("read_notebook", args) == cells
    assert await path.read_bytes() == before


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.parametrize("native", [False, True])
async def test_invalid_deletions_leave_every_cell_and_output_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, native: bool
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("JLM_EXPERIMENT_NATIVE_DOCUMENTS", "1" if native else "0")
    project = anyio.Path(tmp_path / "project")
    await project.mkdir()
    path = project / "book.ipynb"
    _ = await path.write_text(_populated_book())
    async with lifespan(create_server()) as controller:
        try:
            started = await controller.call(
                "start_session", {"project": str(project), "python_path": python}
            )
            assert not started.isError
            opened = await controller.call(
                "use_notebook", {"notebook_name": "book", "notebook_path": path.name}
            )
            assert not opened.isError
            await _reject_duplicate(controller, path)
            await _check_deletions(controller, path)
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


async def _check_deletions(controller: Controller, path: anyio.Path) -> None:
    before = await path.read_bytes()
    cells = [await controller.call("read_cell", {"cell_index": i}) for i in range(3)]
    assert all(not cell.isError for cell in cells)
    invalid: list[list[JsonValue]] = [[1, 0, 1], [0, 0.0], [-1], [0.25], [True], [0, 30]]
    for indices in invalid:
        args: dict[str, JsonValue] = {
            "cell_indices": indices,
            "notebook_name": "book",
            "operation_id": str(uuid4()),
        }
        rejected = await controller.call("delete_cell", args.copy())
        assert rejected.isError, (indices, rejected.model_dump_json())
        assert await controller.call("delete_cell", args.copy()) == rejected
        assert await path.read_bytes() == before
        assert [await controller.call("read_cell", {"cell_index": i}) for i in range(3)] == cells
    # JSON Schema permits an integer-valued number such as 2.0.
    allowed: dict[str, JsonValue] = {"cell_indices": [2.0, 0], "operation_id": str(uuid4())}
    done = await controller.call("delete_cell", allowed.copy())
    assert not done.isError, done.model_dump_json()
    assert await controller.call("delete_cell", allowed.copy()) == done
    remaining = await controller.call("read_notebook", {"notebook_name": "book"})
    assert "print(2)" in remaining.model_dump_json()
    assert "print(1)" not in remaining.model_dump_json()
    assert "print(3)" not in remaining.model_dump_json()


async def _reject_read_only_replacement(controller: Controller, path: anyio.Path) -> None:
    args: dict[str, JsonValue] = {"cell_index": 0, "for_edit": True}
    current = await controller.call("read_cell", args.copy())
    assert current.structuredContent
    before = await path.read_bytes()
    mode = (await path.stat()).st_mode
    try:
        await path.chmod(0o400)
        changed = await controller.call(
            "overwrite_cell_source",
            {
                "cell_index": 0,
                "cell_source": "print('unsaved')",
                "expected_revision": current.structuredContent["revision"],
            },
        )
        assert changed.isError
        assert "EDIT_CONFLICT" in changed.model_dump_json()
        observed = await controller.call("read_cell", args.copy())
        assert observed.structuredContent
        assert observed.structuredContent["cell_index"] == current.structuredContent["cell_index"]
        assert observed.structuredContent["cells"] == current.structuredContent["cells"]
        assert await path.read_bytes() == before
    finally:
        await path.chmod(mode)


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
        # A rejected deletion must not surface in the next successful save.
        deleted = await controller.call("delete_cell", {"cell_indices": [0]})
        assert deleted.isError
        assert "SAVE_UNVERIFIED" not in deleted.model_dump_json()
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


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_release_recovers_a_rolled_back_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exceed the pinned store's five-second writer timeout. A transaction
    # can finish without committing its deletion.
    await _history_case(tmp_path, monkeypatch, empty=True, hold=5.8)


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_reopen_requires_recorded_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _history_case(tmp_path, monkeypatch, empty=False, blocked_reopen=True)


@pytest.mark.anyio
@pytest.mark.integration
async def test_native_release_keeps_other_notebook_when_history_is_busy(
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
    async with lifespan(create_server()) as controller:
        try:
            started = await controller.call(
                "start_session", {"project": str(project), "python_path": python}
            )
            assert not started.isError
            info = controller.runtime.info
            assert info is not None
            for name in ("sibling", "target"):
                path = f"{name}.ipynb"
                _ = await (project / path).write_text(_populated_book())
                opened = await controller.call(
                    "use_notebook",
                    {"notebook_name": name, "notebook_path": path, "mode": "connect"},
                )
                assert not opened.isError
            database = Path(info.state_dir) / ".jupyter_ystore.db"
            assert database.is_relative_to(tmp_path)
            assert database.is_file()
            with closing(sqlite3.connect(database, timeout=1)) as db:
                _ = db.execute("BEGIN IMMEDIATE")
                deleted = await controller.call(
                    "delete_cell", {"notebook_name": "target", "cell_indices": [1]}
                )
                assert not deleted.isError
                with pytest.raises(SessionRuntimeError, match="stored change history"):
                    _ = await controller.call("unuse_notebook", {"notebook_name": "target"})
                db.rollback()
            sibling = await controller.call(
                "read_cell", {"notebook_name": "sibling", "cell_index": 1}
            )
            assert not sibling.isError
            assert "print(2)" in sibling.model_dump_json()
            assert await (project / "sibling.ipynb").read_text() == _populated_book()
            target = await (project / "target.ipynb").read_text()
            assert "code-2" not in target
            assert "code-1" in target
            assert "code-3" in target
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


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


async def _history_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    empty: bool,
    hold: float = 0.4,
    blocked_reopen: bool = False,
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

                async with anyio.create_task_group() as group:
                    _ = group.start_soon(_release_writer, db, hold)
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
            if blocked_reopen:
                await _blocked_open(controller, database, project / "book.ipynb", args)
            reopened = await controller.call("use_notebook", args)
            assert not reopened.isError
            assert f"Notebook has {0 if empty else 2} cells." in reopened.model_dump_json()
            if not empty:
                await _move_in_reopened_book(controller, database, before)
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


async def _release_writer(db: sqlite3.Connection, hold: float) -> None:
    await anyio.sleep(hold)
    db.rollback()


async def _blocked_open(
    controller: Controller, database: Path, path: anyio.Path, args: dict[str, JsonValue]
) -> None:
    original = await path.read_bytes()
    with closing(sqlite3.connect(database, timeout=1)) as db:
        _ = db.execute("BEGIN IMMEDIATE")
        with pytest.raises(
            SessionRuntimeError, match="original live document could not be verified"
        ):
            _ = await controller.call("use_notebook", args)
        db.rollback()
    assert await path.read_bytes() == original


async def _move_in_reopened_book(controller: Controller, database: Path, before: int) -> None:
    # A deletion alone can be replayed even if the new room's first local
    # updates are missing. A move must also restore the inserted cell.
    moved = await controller.call("move_cell", {"source_index": 1, "target_index": 0})
    assert not moved.isError
    released = await controller.call("unuse_notebook", {"notebook_name": "book"})
    assert "unused successfully" in released.model_dump_json()
    await anyio.to_thread.run_sync(
        _run_worker, _HISTORY, "restored", str(database), str(before), "1", "moved"
    )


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
                else:
                    # A no-op on a new notebook must still let the room
                    # retire after an incidental status-time change.
                    await _untouched_move(controller, project / f"{name}.ipynb")
                released = await controller.call("unuse_notebook", {"notebook_name": name})
                assert "unused successfully" in released.model_dump_json()
                if index in (0, 33):
                    await _check_return(controller, project, index, empty=empty)
            # These files were last closed before the 32 most recent
            # returns. Opening either must not need a retained descriptor.
            for index in (0, 1):
                await _check_return(controller, project, index, empty=empty)
            if not empty:
                await _markdown_return(controller, project)
                await _repeated_code_return(controller)
                await _return_after_metadata_change(controller, project / "book-33.ipynb")
        finally:
            if controller.runtime.info is not None:
                _ = await controller.call("stop_session", {})


async def _untouched_move(controller: Controller, path: anyio.Path) -> None:
    before = await path.read_bytes()
    stamp = await path.stat()
    await anyio.sleep(0.02)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert (await path.stat()).st_ctime_ns != stamp.st_ctime_ns
    moved = await controller.call("move_cell", {"source_index": 0, "target_index": 0})
    assert not moved.isError
    assert await path.read_bytes() == before


async def _check_return(
    controller: Controller, project: anyio.Path, index: int, *, empty: bool
) -> None:
    name = f"book-{index}"
    path = project / f"{name}.ipynb"
    before = await path.read_bytes()
    reopened = await controller.call(
        "use_notebook", {"notebook_name": name, "notebook_path": path.name}
    )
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


async def _return_after_metadata_change(controller: Controller, path: anyio.Path) -> None:
    before = await controller.call("read_cell", {"cell_index": 0, "for_edit": True})
    assert before.structuredContent
    original = await _refresh_closed_file(controller, path)
    assert (
        "print('two')" in (await controller.call("read_cell", {"cell_index": 0})).model_dump_json()
    )
    rejected = await controller.call(
        "overwrite_cell_source",
        {
            "cell_index": 0,
            "cell_source": "old",
            "expected_revision": before.structuredContent["revision"],
        },
    )
    assert rejected.isError
    assert "EDIT_CONFLICT" in rejected.model_dump_json()
    assert await path.read_bytes() == original
    current = await controller.call("read_cell", {"cell_index": 0, "for_edit": True})
    assert current.structuredContent
    assert current.structuredContent["revision"] != before.structuredContent["revision"]
    written = await controller.call(
        "overwrite_cell_source",
        {
            "cell_index": 0,
            "cell_source": "print('three')",
            "expected_revision": current.structuredContent["revision"],
        },
    )
    assert not written.isError
    assert "print('three')" in await path.read_text()
    # A newly inserted code cell first acquires its Jupyter trust mark on
    # disk read. Require the actual disk initialization for this return.
    layout = await controller.call("read_notebook", {"notebook_name": "code", "for_edit": True})
    assert layout.structuredContent
    added = await controller.call(
        "insert_cell",
        {
            "cell_index": 0,
            "cell_type": "code",
            "cell_source": "print('new')",
            "expected_revision": layout.structuredContent["revision"],
        },
    )
    assert not added.isError
    _ = await _refresh_closed_file(controller, path)
    for index, label in enumerate(("new", "three")):
        cell = await controller.call("read_cell", {"cell_index": index})
        assert f"print('{label}')" in cell.model_dump_json()


async def _refresh_closed_file(controller: Controller, path: anyio.Path) -> bytes:
    args: dict[str, JsonValue] = {"notebook_name": "code", "notebook_path": path.name}
    released = await controller.call("unuse_notebook", {"notebook_name": "code"})
    assert "unused successfully" in released.model_dump_json()
    original = await path.read_bytes()
    old = await path.stat()
    # An unchanged timestamp can share a filesystem tick with the save.
    await anyio.sleep(0.02)
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    fresh = await path.stat()
    assert os.path.samestat(old, fresh)
    assert old.st_mtime_ns == fresh.st_mtime_ns
    assert fresh.st_ctime_ns != old.st_ctime_ns
    assert not (await controller.call("use_notebook", args)).isError
    assert await path.read_bytes() == original
    return original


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
