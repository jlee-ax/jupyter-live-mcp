# Copyright (c) 2026 jlee-ax
"""Actual selected Jupyter source-chain regressions; no real kernel required."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Final

import pytest

# Exact actual stock source path and room classes run in the selected pinned
# analysis interpreter, not a simulated ContentsManager or CRDT.
_CHAIN: Final = r'''"""Actual pinned source-chain, deterministic scheduling, no kernel."""

import asyncio, errno, os, pathlib, json, logging, sqlite3, time, unicodedata
from jupyter_server_fileid.manager import ArbitraryFileIdManager
from jupyter_server.services.contents.largefilemanager import AsyncLargeFileManager
from jupyter_server_ydoc.rooms import DocumentRoom
from jupyter_server_ydoc.loaders import FileLoader
from jupyter_server_ydoc.utils import JUPYTER_COLLABORATION_EVENTS_URI
from jupyter_events import EventLogger
import jupyter_server_ydoc
import importlib.util, sys, inspect, types
from contextlib import contextmanager

source = pathlib.Path(sys.argv[1])


def load(n, p):
    spec = importlib.util.spec_from_file_location(n, p)
    m = importlib.util.module_from_spec(spec)
    sys.modules[n] = m
    spec.loader.exec_module(m)
    return m


prov = load("jupyter_live_document_provenance_v1", source / "document_provenance.py")
product = load("jupyter_live_document_runtime_v1", source / "document_server_runtime.py")
ProvenanceContents = product.DocumentContentsManager
identity = prov.physical_id


def verify(cm, room, f, fd):
    return cm.authority.proof(room.room_id, room, f.path, identity(os.fstat(fd))) is not None


root = pathlib.Path(sys.argv[2])
root.mkdir()


class Mapping:
    def get_path(self, fid):
        return "doc.ipynb"

    def get_id(self, p):
        return "fixture-id" if p == "doc.ipynb" else None


def nb(*cells):
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "id": i,
                "cell_type": "code",
                "source": s,
                "execution_count": None,
                "metadata": {},
                "outputs": [],
            }
            for i, s in cells
        ],
    }


def write(path, data):
    path.write_text(json.dumps(data))


def same(fd, path):
    return identity(os.fstat(fd)) == identity(path.stat())


class GatedContents(ProvenanceContents):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.capture = asyncio.Event()
        self.release = asyncio.Event()
        self.gate_task = None
        self.gate = False
        self.switch_alias = None

    @contextmanager
    def open(self, os_path, *args, **kwargs):
        if self.switch_alias and pathlib.Path(os_path).name == "alias.ipynb":
            alias, target = self.switch_alias
            self.switch_alias = None
            alias.unlink()
            alias.symlink_to(target)
        with super().open(os_path, *args, **kwargs) as opened:
            yield opened

    async def get(self, path, content=True, type=None, format=None, require_hash=False):
        model = await super().get(
            path, content=content, type=type, format=format, require_hash=require_hash
        )
        if (
            self.gate
            and content
            and type == "notebook"
            and (self.gate_task is None or self.gate_task is asyncio.current_task())
        ):
            self.capture.set()
            await self.release.wait()
        return model


def construct(r):
    events = []
    l = EventLogger()
    l.register_event_schema(
        pathlib.Path(jupyter_server_ydoc.__file__).parent / "events" / "session.yaml"
    )
    cm = GatedContents(root_dir=str(r))
    f = FileLoader("fixture-id", Mapping(), cm, poll_interval=None)
    room = DocumentRoom(
        "json:notebook:fixture-id",
        "json",
        "notebook",
        f,
        l,
        None,
        logging.getLogger("fixture"),
        save_delay=None,
    )
    cm.authority = prov.SourceAuthority(
        r,
        lambda key: room if key == room.room_id else None,
        lambda r: r.ready,
        lambda path, proofs: {room.room_id} if room.room_id in proofs and path == f.path else set(),
    )

    def observe(schema_id, data):
        events.append(data.get("action"))
        cm.authority.event(data)
        return data

    async def listen(schema_id, data, logger):
        pass

    l.add_modifier(schema_id=JUPYTER_COLLABORATION_EVENTS_URI, modifier=observe)
    l.add_listener(schema_id=JUPYTER_COLLABORATION_EVENTS_URI, listener=listen)
    return cm, f, room, events


async def actual_mapping(root_dir, notebooks, *, reopen=False):
    """Actual pinned file-ID manager, stock loader, room and source adapter."""
    root_dir.mkdir()
    manager = ArbitraryFileIdManager(root_dir=str(root_dir), db_path=str(root_dir / "fid.sqlite"))
    cm = ProvenanceContents(root_dir=str(root_dir))
    rooms = {}
    seen = []
    events = EventLogger()
    events.register_event_schema(
        pathlib.Path(jupyter_server_ydoc.__file__).parent / "events" / "session.yaml"
    )
    app = types.SimpleNamespace(
        root_dir=str(root_dir), web_app=types.SimpleNamespace(settings={"file_id_manager": manager})
    )
    adapter = product._Adapter(app)
    adapter.authority.close()
    adapter._lookup = rooms.get
    adapter.authority = prov.SourceAuthority(
        root_dir, adapter._lookup, adapter._ready, adapter._affected,
        product._reloaded_content if reopen else None
    )
    cm.authority = adapter.authority

    def event(schema_id, data):
        seen.append(data.get("action"))
        return adapter.event(schema_id, data)

    events.add_modifier(schema_id=JUPYTER_COLLABORATION_EVENTS_URI, modifier=event)
    events.add_listener(schema_id=JUPYTER_COLLABORATION_EVENTS_URI, listener=adapter.observe)
    for path, notebook in notebooks.items():
        write(root_dir / path, notebook)
        fid = manager.index(path)
        rid = "json:notebook:" + fid
        loader = FileLoader(fid, manager, cm, poll_interval=None)
        room = DocumentRoom(rid, "json", "notebook", loader, events, None,
                            logging.getLogger("mapping-fixture"), save_delay=None)
        rooms[rid] = room
        await asyncio.create_task(room.initialize())
        await asyncio.sleep(0)
        proof = adapter.authority._rooms[rid]
        assert proof.ready and not proof.revoked
    return app, manager, cm, adapter, rooms, seen, events


async def shutdown_check():
    r = root / "shutdown"
    name = "selected.ipynb"
    other = "other.ipynb"
    _, manager, _, adapter, rooms, _, _ = await actual_mapping(
        r, {name: nb(("first", "a"), ("second", "b")), other: nb(("keep", "c"))}
    )
    owner = product._Owner("fixture", "fixture", "fixture")
    for room in rooms.values():
        proof = adapter.authority._rooms[room.room_id]
        adapter.bindings[proof.path] = product._Binding(
            owner, room._file.file_id, room, proof, proof.identity
        )
    query = {"op": "save_status_v1", "handles": [other, name]}
    def status():
        return adapter.request(query, owner)["status"]
    try:
        original = (r / name).read_bytes()
        unrelated = (r / other).read_bytes()
        current = adapter.bindings[name].room
        assert status() == "saved"
        # Autosave is off. A status request must not save or discard a pending edit.
        del current._document.ycells[0]
        assert status() == "pending"
        await current._saving_document
        assert status() == "unverified"
        assert (r / name).read_bytes() == original
        assert len(current._document.ycells) == 1
        await current._save_to_disc()
        assert status() == "saved"
        assert [cell["id"] for cell in json.loads((r / name).read_bytes())["cells"]] == ["second"]
        # Replacing the saved content at the same path invalidates the previous success.
        write(r / name, nb(("second", "z")))
        assert status() == "unverified"
        assert current._document.get_cell(0)["source"] == "b"
        assert (r / other).read_bytes() == unrelated
        return {"shutdown_observed_without_writes": True}
    finally:
        manager.con.close()
        adapter.close()


async def layout_reads():
    book = nb(("first", "a\nb"), ("second", "c"), ("third", "d"), ("last", "e"))
    book["cells"][2]["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "old"}]
    large = nb(*[(f"row{i}", str(i)) for i in range(17)])
    _, manager, _, adapter, rooms, _, _ = await actual_mapping(
        root / "multi-read", {"batch.ipynb": book, "large.ipynb": large}
    )
    by_name = {room._document.path: room for room in rooms.values()}
    room = by_name["batch.ipynb"]
    watch = adapter.revisions
    cells = room._document.ycells

    def read(form="detailed"):
        return watch.apply(room, "primary", "read_notebook", {"response_format": form})

    def replace(index, token, value, owner="primary"):
        return watch.apply(room, owner, "overwrite_cell_source", {
            "cell_index": index, "expected_revision": token, "cell_source": value
        })

    def refused(index, token, owner="primary"):
        try:
            replace(index, token, "forbidden", owner)
        except product._ConflictError:
            return
        raise AssertionError("stale, foreign or incorrectly scoped edit was accepted")

    try:
        assert "cell_revisions" not in read("brief")
        bigger = watch.apply(
            by_name["large.ipynb"], "large", "read_notebook", {"response_format": "detailed"}
        )
        assert len(bigger["cells"]) == 17 and "cell_revisions" not in bigger
        view = read()
        assert [c["source"] for c in view["cells"]] == ["a\nb", "c", "d", "e"]
        assert all("outputs" not in c for c in view["cells"])
        tokens = view["cell_revisions"]
        assert len(set([view["revision"], *tokens])) == 5
        refused(1, view["revision"])
        refused(0, tokens[0], owner="other")
        assert replace(0, tokens[0], "updated")["cell_id"] == "first"
        refused(0, tokens[0])
        # A peer changes and undoes a different cell. The hidden output on
        # the third cell changes independently. Neither proof remains valid.
        text = cells[1].get("source")
        text.insert(0, "x")
        del text[0]
        assert str(text) == "c"
        del cells[2].get("outputs")[0]
        refused(1, tokens[1])
        refused(2, tokens[2])
        assert replace(3, tokens[3], "checked")["cell_id"] == "last"
        moved = read()["cell_revisions"]
        del cells[0]
        refused(1, moved[1])
        assert [str(cell.get("source")) for cell in cells] == ["c", "d", "checked"]
        # Additional convenience watches may never evict a requested proof.
        ordinary = watch.apply(room, "primary", "read_cell", {"cell_index": 0})["revision"]
        for _ in range(product._MAX_REVISIONS // 2):
            _ = read()
        assert len(watch._live) <= product._MAX_REVISIONS
        assert replace(0, ordinary, "retained")["cell_id"] == "second"
        return "independent watches"
    finally:
        manager.con.close()
        adapter.close()


async def disabled_autosave(kind):
    r = root / ("no-autosave-" + kind)
    name = "sales.ipynb"
    book = nb(("first", "1"), ("second", "2"))
    if kind == "legacy":
        book["nbformat_minor"] = 4
        for cell in book["cells"]:
            del cell["id"]
    _, manager, _, adapter, rooms, _, _ = await actual_mapping(r, {name: book}, reopen=True)
    owner = product._Owner("fixture", "fixture", "fixture")
    room, = rooms.values()
    proof = adapter.authority._rooms[room.room_id]
    handle = "h" * 32
    adapter.bindings[handle] = product._Binding(
        owner, room._file.file_id, room, proof, proof.identity
    )
    def status(actor=owner):
        try:
            return adapter.request({"op": "save_status_v1", "handles": [handle]}, actor)["status"]
        except product._UnavailableError:
            return "unavailable"
    try:
        original = (r / name).read_bytes()
        room.awareness.set_local_state_field("autosave", False)
        assert status() == "saved"
        if kind == "late":
            # An editor may stay connected across controller changes, even
            # when the file was fully saved at the instant of handoff.
            adapter._retire_owner()
            later = product._Owner("new", "fixture", "fixture")
            query = {"op": "save_session_v1", "handles": []}
            assert adapter.request(query, later)["status"] == "saved"
        del room._document.ycells[0]
        await asyncio.sleep(0)
        assert not room._document.dirty and room._saving_document is None
        if kind == "late":
            assert handle not in adapter.bindings
            assert adapter.request(query, later)["status"] == "unverified"
            assert (r / name).read_bytes() == original
            await room._save_to_disc()
            assert adapter.request(query, later)["status"] == "saved"
            # A second edit after a successful poll must be visible too.
            del room._document.ycells[0]
            assert adapter.request(query, later)["status"] == "unverified"
            await room._save_to_disc()
            assert adapter.request(query, later)["status"] == "saved"
            del rooms[room.room_id]
            await room.stop()
            adapter.event(JUPYTER_COLLABORATION_EVENTS_URI, {
                "room": room.room_id, "action": "clean", "path": name, "msg": "Room deleted."
            })
            assert not adapter._released and proof.revoked
            assert adapter.request(query, later)["status"] == "saved"
            return kind
        assert status() == "unverified"
        assert (r / name).read_bytes() == original
        if kind in ("rotated", "released"):
            next_owner = owner
            if kind == "rotated":
                adapter._retire_owner()
                next_owner = product._Owner("new", "fixture", "fixture")
            else:
                adapter.request({"op": "revoke", "handle": handle}, owner)
            assert handle not in adapter.bindings
            query = {"op": "save_session_v1", "handles": []}
            assert adapter.request(query, next_owner)["status"] == "unverified"
            try:
                adapter.request(query, product._Owner("new", "fixture", "fixture", "shared"))
            except product._UnavailableError:
                pass
            else:
                raise AssertionError("shared client observed another host")
            assert (r / name).read_bytes() == original
            await room._save_to_disc()
            assert adapter.request(query, next_owner)["status"] == "saved"
            assert [c["id"] for c in json.loads((r / name).read_bytes())["cells"]] == ["second"]
            assert status(next_owner) != "saved" and handle not in adapter.bindings
            return kind
        if kind != "unsaved":
            await room._save_to_disc()
            saved = (r / name).read_bytes()
            expected = json.loads(saved)
            assert len(expected["cells"]) == 1
            assert ("id" not in expected["cells"][0]) == (kind == "legacy")
            assert status() == "saved"
            changed = json.loads(saved)
            changed["cells"][0]["source" if kind == "legacy" else "id"] = "different"
            write(r / name, changed)
            assert status() == "unverified"
            (r / name).write_bytes(saved)
            assert status() == "saved"
        del rooms[room.room_id]
        await room.stop()
        adapter.event(JUPYTER_COLLABORATION_EVENTS_URI, {
            "room": room.room_id, "action": "clean", "path": name, "msg": "Room deleted."
        })
        assert proof.revoked and handle not in adapter.bindings
        assert status(product._Owner("other", "fixture", "fixture")) != "saved"
        assert (status() == "saved") == (kind != "unsaved")
        assert handle not in adapter.bindings
        write(r / name, nb(("later", "3")))
        assert status() != "saved"
        return kind
    finally:
        manager.con.close()
        adapter.close()


async def closed_save_trial(kind):
    """A closed room can leave an outstanding save, or be replaced by a live one."""
    r = root / ("closed-save-" + kind)
    path = "sales.ipynb"
    _, manager, cm, adapter, rooms, _, events = await actual_mapping(
        r, {path: nb(("income", "100"), ("note", "200"))}, reopen=True
    )
    room, = rooms.values()
    room_id = room.room_id
    proof = adapter.authority._rooms[room_id]
    owner = product._Owner("first", "fixture", "fixture")
    later = product._Owner("later", "fixture", "fixture")
    fid = room._file.file_id
    handle = "t" * 32
    adapter.bindings[handle] = product._Binding(owner, fid, room, proof, proof.identity)
    def status():
        guard = {"op": "save_status_v1", "handles": [handle]}
        aggregate = {"op": "save_session_v1", "handles": []}
        try:
            if kind in ("retired", "lost"):
                return adapter.request(aggregate, later)["status"]
            if kind == "released":
                return adapter.request(aggregate, owner)["status"]
            result = adapter.request(guard, owner)["status"]
            if kind.startswith("rename"):
                session = adapter.request({**aggregate, "handles": [handle]}, owner)
                assert session["status"] == result
            return result
        except product._UnavailableError:
            return "unavailable"

    async def close(live):
        del rooms[room_id]
        await live.stop()
        adapter.event(JUPYTER_COLLABORATION_EVENTS_URI, {
            "room": room_id, "action": "clean", "path": path, "msg": "Room deleted."
        })
        assert handle not in adapter.bindings

    def rotate():
        adapter._retire_owner()
        adapter.closed_saves.clear()

    async def rename_to(new_path, live=None):
        nonlocal path
        await cm.update({"path": new_path}, path)
        manager.move(path, new_path)
        path = new_path
        if live is not None:
            await live._file.maybe_notify()
            assert live._document.path == path

    try:
        original = (r / path).read_bytes()
        room.awareness.set_local_state_field("autosave", False)
        if kind in ("reselected", "reselected_dirty"):
            rotate()
            binding = adapter.request(private_bind_body(path, proof.identity, later), later)
            active = binding["handle"]
            assert active != handle and handle not in adapter.bindings
            cell = room._document.get_cell(0)
            cell["source"] = "146"
            room._document.set_cell(0, cell)
            await asyncio.sleep(0)
            if kind == "reselected":
                await room._save_to_disc()
            raw = (r / path).read_bytes()
            assert (raw == original) == (kind == "reselected_dirty")
            await close(room)
            assert proof.revoked and active not in adapter.bindings
            assert (r / path).read_bytes() == raw
            return [
                adapter.request({"op": op, "handles": [active]}, later)["status"]
                for op in ("save_status_v1", "save_session_v1")
            ] + [status()]
        if kind == "lost":
            del room._document.ycells[0]
            await asyncio.sleep(0)
        if kind == "released":
            adapter.request({"op": "revoke", "handle": handle}, owner)
        await close(room)
        assert proof.revoked and (r / path).read_bytes() == original
        if kind in ("lost", "retired"):
            rotate()
        if kind == "lost":
            return [status()]
        checks = [status()]
        if kind == "rename_closed":
            await rename_to("renamed.ipynb")
            (r / "sales.ipynb").write_bytes(original)
            assert not (r / path).samefile(r / "sales.ipynb")
        if kind in ("reindexed", "reindexed_output"):
            manager.delete(path)
            old = fid
            fid = manager.index(path)
            room_id = "json:notebook:" + fid
            assert old != fid and (r / path).read_bytes() == original
        loader = FileLoader(fid, manager, cm, poll_interval=None)
        live = DocumentRoom(room_id, "json", "notebook", loader, events, None,
                            logging.getLogger("reopened"), save_delay=None)
        rooms[room_id] = live
        await asyncio.create_task(live.initialize())
        live.awareness.set_local_state_field("autosave", False)
        await asyncio.sleep(0)
        if kind == "rename_live":
            await rename_to("interim.ipynb", live)
            await rename_to("final.ipynb", live)
            # Even an identical copy at the current path is not the saved file.
            (r / path).rename(r / "parked.ipynb")
            (r / path).write_bytes(original)
            assert not (r / path).samefile(r / "parked.ipynb")
            assert status() == "unverified"
            (r / "parked.ipynb").replace(r / path)
        checks.append(status())
        cell = live._document.get_cell(0)
        if kind in ("output", "reindexed_output"):
            cell["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "146\n"}]
            cell["execution_count"] = 7
        else:
            cell["source"] = "146"
        live._document.set_cell(0, cell)
        await asyncio.sleep(0)
        checks.append(status())
        assert live._document.get_cell(0)["source"] == cell["source"]
        assert (r / path).read_bytes() == original and handle not in adapter.bindings
        # The old handle must not authorize edits to this replacement room.
        try:
            adapter._selected(handle, owner)
        except product._UnavailableError:
            pass
        else:
            raise AssertionError("save observation restored edit rights")
        if kind == "closed_again":
            await close(live)
            checks.append(status())
            rotate()
            aggregate = {"op": "save_session_v1", "handles": []}
            checks.append(adapter.request(aggregate, later)["status"])
            assert (r / path).read_bytes() == original
            return checks
        await live._save_to_disc()
        checks.append(status())
        saved = (r / path).read_bytes()
        assert saved != original
        await close(live)
        checks.append(status())
        assert (r / path).read_bytes() == saved
        if kind == "rename_closed":
            assert (r / "sales.ipynb").read_bytes() == original
        return checks
    finally:
        manager.con.close()
        adapter.close()


async def closed_save_results():
    actual = {k: await closed_save_trial(k) for k in
              ("lost", "reopened", "output", "retired", "released", "closed_again",
               "reindexed", "reindexed_output", "rename_closed", "rename_live")}
    assert actual["lost"] == ["unverified"], actual
    assert actual["closed_again"] == ["saved", "saved"] + ["unverified"] * 3, actual
    assert await closed_save_trial("reselected") == ["saved", "saved", "unverified"]
    assert await closed_save_trial("reselected_dirty") == ["unverified"] * 3
    assert all(v == ["saved", "saved", "unverified", "saved", "saved"]
               for k, v in actual.items() if k not in ("lost", "closed_again")), actual
    return True


async def fileid_unavailable(kind):
    r = root / ("fileid-" + kind)
    app, manager, cm, adapter, rooms, seen, events = await actual_mapping(
        r, {f"room-{i}.ipynb": nb(("cell", f"ORIGINAL {i}")) for i in range(3)}
    )
    proofs = list(adapter.authority._rooms.values())
    write(r / "unrelated.ipynb", nb(("other", "UNRELATED")))
    write(r / "unrelated-two.ipynb", nb(("other-two", "SECOND")))
    stock = AsyncLargeFileManager(root_dir=str(r))
    calls = []
    original_get_id = manager.get_id

    def observed_get_id(path):
        calls.append(path)
        return original_get_id(path)

    manager.get_id = observed_get_id  # Exact pinned method, call-count instrumentation only.
    pending_ready = asyncio.Event()
    release = asyncio.Event()

    async def pending_source():
        ticket = adapter.authority.begin("pending.ipynb", None)
        assert ticket is not None and ticket.eligible
        pending_ready.set()
        await release.wait()

    async def pair(contents):
        return await asyncio.gather(
            contents.get("unrelated.ipynb", content=True, type="notebook"),
            contents.get("unrelated-two.ipynb", content=True, type="notebook"),
        )

    pending = None
    locker = swapped = None
    try:
        # Unrelated disk read is safe and requires only one reverse query even
        # with several active rooms; stock metadata/hash routes need none.
        baseline = await stock.get("unrelated.ipynb", content=True, type="notebook")
        start_stock = time.monotonic()
        stock_pair = [model["content"] for model in await pair(stock)]
        stock_elapsed = time.monotonic() - start_stock
        observed = await cm.get("unrelated.ipynb", content=True, type="notebook")
        assert observed["content"] == baseline["content"]
        assert calls == ["unrelated.ipynb"] and all(not proof.revoked for proof in proofs)
        calls.clear()
        await cm.get("room-0.ipynb", content=False, type="notebook", require_hash=True)
        assert calls == [] and all(not proof.revoked for proof in proofs)
        pending = asyncio.create_task(pending_source())
        await pending_ready.wait()
        ticket = adapter.authority._pending[pending]
        calls.clear()
        busy_timeout = manager.con.execute("PRAGMA busy_timeout").fetchone()[0]
        if kind in {"closed", "private_closed"}:
            manager.con.close()
            if kind == "private_closed":
                first = next(iter(rooms.values()))
                proof = proofs[0]
                owner = product._Owner("fixture", "fixture", "fixture")
                adapter.bindings["private-first"] = product._Binding(
                    owner, first._file.file_id, first, proof, proof.identity
                )
                try:
                    adapter._selected("private-first", owner)
                except product._UnavailableError:
                    pass
                else:
                    raise AssertionError("Closed private map admitted")
                assert not adapter.authority.mapping_available
                assert all(p.revoked for p in proofs) and not ticket.eligible
        elif kind == "busy":
            # Pinned manager's actual default DELETE journal and busy timeout;
            # no production connection or timeout setting is altered.
            locker = sqlite3.connect(manager.db_path)
            locker.execute("BEGIN EXCLUSIVE")
        else:
            # Distinct pinned manager with the same exact mapping values:
            # matching file ID/path alone is not the loader's own manager.
            swapped = ArbitraryFileIdManager(root_dir=str(r), db_path=manager.db_path)
            app.web_app.settings["file_id_manager"] = swapped
            first = next(iter(rooms.values()))
            proof = proofs[0]
            owner = product._Owner("fixture", "fixture", "fixture")
            adapter.bindings["swap"] = product._Binding(
                owner, first._file.file_id, first, proof, proof.identity
            )
            try:
                adapter._selected("swap", owner)
            except product._UnavailableError:
                pass
            else:
                raise AssertionError("Other manager with identical mapping admitted")
            assert all(p.revoked for p in proofs) and not ticket.eligible
            assert not adapter.authority.mapping_available
            app.web_app.settings["file_id_manager"] = manager
            try:
                adapter._selected("swap", owner)
            except product._UnavailableError:
                pass
            else:
                raise AssertionError("Restored manager resurrected revoked proof")
            calls.clear()
            app.web_app.settings["file_id_manager"] = swapped
        started = time.monotonic()
        actual = [model["content"] for model in await pair(cm)]
        elapsed = time.monotonic() - started
        assert actual == stock_pair
        assert not adapter.authority.mapping_available
        assert all(proof.revoked for proof in proofs)
        assert not ticket.eligible and pending in adapter.authority._poison
        expected_queries = 1 if kind in {"busy", "closed"} else 0
        assert len(calls) == expected_queries
        # Distinct fresh HTTP-style tasks, not reuse of the same poisoned
        # asyncio task. Locked stock DB must not be queried again after fault.
        after_pairs = []
        for _ in range(3):
            started = time.monotonic()
            again = [model["content"] for model in await pair(cm)]
            after_pairs.append(time.monotonic() - started)
            assert again == stock_pair and len(calls) == expected_queries
            assert not adapter.authority.mapping_available
            assert not any(t.eligible for t in adapter.authority._pending.values())
        if locker is not None:
            locker.rollback()
            # A healthy recovered DB and ordinary new RTC room still work,
            # but cannot resurrect optional provenance in this server epoch.
            write(r / "new.ipynb", nb(("fresh", "FRESH")))
            new_id = manager.index("new.ipynb")
            new_rid = "json:notebook:" + new_id
            loader = FileLoader(new_id, manager, cm, poll_interval=None)
            new_room = DocumentRoom(
                new_rid, "json", "notebook", loader, events, None,
                logging.getLogger("mapping-fixture"), save_delay=None
            )
            rooms[new_rid] = new_room
            await asyncio.create_task(new_room.initialize())
            await asyncio.sleep(0)
            assert new_room.ready and new_rid not in adapter.authority._rooms
            assert new_room._document.get(deduplicate=False)["cells"][0]["source"] == "FRESH"
            assert not adapter.authority.mapping_available
            assert len(calls) == expected_queries
        # Private read retains its strict mapping checks and fixed HTTP error.
        first = next(iter(rooms.values()))
        proof = proofs[0]
        owner = product._Owner("fixture", "fixture", "fixture")
        adapter.owner = lambda capability: owner
        adapter.bindings["fixture"] = product._Binding(
            owner, first._file.file_id, first, proof, proof.identity
        )
        handler = inspect.unwrap(product._Handler.post)
        response = []
        dummy = types.SimpleNamespace(
            settings={"jupyter_live_document_adapter_v1": adapter},
            request=types.SimpleNamespace(
                headers={product._OWNER_HEADER: "fixture"},
                body=b'{"op":"read_cell","handle":"fixture","cell_index":0,"include_outputs":true}',
            ),
            finish=response.append,
        )
        try:
            handler(dummy)
        except product.HTTPError as error:
            assert error.status_code == 409
            assert str(error.log_message) == "Document continuity is unverified"
        else:
            raise AssertionError("Unverified mapping admitted private read")
        assert not response and len(calls) == expected_queries
        return {"kind": kind, "stock_source_exact": True, "all_three_proofs_revoked": True,
                "pending_poisoned": True, "one_reverse_lookup_max": True,
                "fresh_task_pairs_no_sql_retry": True, "epoch_remains_fenced": True,
                "private_fixed_409": True, "stock_busy_timeout_ms": busy_timeout,
                "failed_map_read_elapsed_s": elapsed, "stock_pair_elapsed_s": stock_elapsed,
                "postfault_three_pairs_elapsed_s": after_pairs}
    finally:
        release.set()
        if pending is not None:
            await pending
        if locker is not None:
            locker.close()
        if swapped is not None:
            swapped.con.close()
        manager.con.close()
        adapter.close()


def private_call(adapter, owner, body):
    """Actual private handler, isolated exact synthetic owner at admission."""
    adapter.owner = lambda capability: owner
    result, headers = [], {}
    handler = inspect.unwrap(product._Handler.post)
    dummy = types.SimpleNamespace(
        settings={"jupyter_live_document_adapter_v1": adapter},
        request=types.SimpleNamespace(
            headers={product._OWNER_HEADER: "fixture"}, body=json.dumps(body).encode()
        ),
        set_header=headers.__setitem__,
        finish=result.append,
    )
    try:
        handler(dummy)
    except product.HTTPError as error:
        assert error.status_code == 409
        assert str(error.log_message) == "Document continuity is unverified"
        assert not result
        return 409, None
    assert len(result) == 1
    if body.get("op") == "bind":
        assert headers["X-Jupyter-Live-Saves"] == "1"
    return 200, result[0]


def observe_mapper(manager):
    """Record exact stock call counts without replacing mapper behavior."""
    calls = []
    original_id, original_path = manager.get_id, manager.get_path

    def get_id(path):
        calls.append(("id", path))
        return original_id(path)

    def get_path(file_id):
        calls.append(("path", file_id))
        return original_path(file_id)

    manager.get_id, manager.get_path = get_id, get_path
    return calls


def private_bind_body(path, physical, owner):
    return {"op": "bind", "path": path, "device": physical[0], "inode": physical[1],
            "kernel_id": owner.kernel_id, "generation": owner.generation}


async def private_bind_fault(kind):
    r = root / ("private-bind-" + kind)
    app, manager, cm, adapter, rooms, seen, events = await actual_mapping(
        r, {"bound.ipynb": nb(("a", "BOUND"))}
    )
    rid, room = next(iter(rooms.items()))
    proof = adapter.authority._rooms[rid]
    owner = product._Owner("fixture", "fixture", "fixture")
    bind = private_bind_body("bound.ipynb", proof.identity, owner)
    write(r / "unindexed.ipynb", nb(("b", "UNRELATED")))
    calls = observe_mapper(manager)
    locker = None
    try:
        status, bound = private_call(adapter, owner, bind)
        assert status == 200 and bound["path"] == "bound.ipynb"
        handle = bound["handle"]
        # Malformed requests are rejected before ANY live mapping, not after
        # a valid-handle lookup. A healthy unindexed path is a normal no-match.
        bad_requests = [
            {"op": "invalid", "handle": handle},
            {"op": "read_cell", "handle": handle, "cell_index": "bad", "include_outputs": True},
            {"op": "read_cell", "handle": handle, "cell_index": 0, "include_outputs": 1},
            {"op": "read_cell", "handle": handle, "cell_index": -1, "include_outputs": True},
            {"op": "read_cell", "handle": handle, "cell_index": 0},
            {"op": "read_cell", "handle": handle, "cell_index": 0,
             "include_outputs": True, "extra": True},
            {"op": "read_notebook", "handle": handle, "name": "bound",
             "response_format": "unknown", "start_index": 0, "limit": 1},
            {**bind, "inode": proof.identity[1] + 1},
            {**bind, "path": "../bound.ipynb"},
            {**bind, "kernel_id": "wrong"},
        ]
        for payload in bad_requests:
            calls.clear()
            assert private_call(adapter, owner, payload) == (409, None)
            assert calls == [] and adapter.authority.mapping_available and not proof.revoked
        calls.clear()
        unindexed = private_bind_body(
            "unindexed.ipynb", identity((r / "unindexed.ipynb").stat()), owner
        )
        assert private_call(adapter, owner, unindexed) == (409, None)
        assert calls == [("id", "unindexed.ipynb")]
        assert adapter.authority.mapping_available and not proof.revoked
        status, out_of_range = private_call(adapter, owner, {
            "op": "read_cell", "handle": handle, "cell_index": 99, "include_outputs": True
        })
        assert status == 200 and "out of range" in out_of_range["content"][0]["text"]
        calls.clear()
        if kind == "closed":
            manager.con.close()
        else:
            locker = sqlite3.connect(manager.db_path)
            locker.execute("BEGIN EXCLUSIVE")
        # Invalid requests must not contend for even an actually locked DB.
        for payload in bad_requests:
            assert private_call(adapter, owner, payload) == (409, None)
        assert calls == [] and adapter.authority.mapping_available and not proof.revoked
        started = time.monotonic()
        assert private_call(adapter, owner, bind) == (409, None)
        first_elapsed = time.monotonic() - started
        assert calls == [("id", "bound.ipynb")]
        assert not adapter.authority.mapping_available and proof.revoked
        assert len(adapter.bindings) <= 1
        later = []
        for _ in range(3):
            started = time.monotonic()
            assert private_call(adapter, owner, bind) == (409, None)
            later.append(time.monotonic() - started)
        assert calls == [("id", "bound.ipynb")]
        actual = await cm.get("unindexed.ipynb", content=True, type="notebook")
        assert actual["content"]["cells"][0]["source"] == "UNRELATED"
        assert calls == [("id", "bound.ipynb")]
        if locker is not None:
            locker.rollback()
            assert private_call(adapter, owner, bind) == (409, None)
            assert calls == [("id", "bound.ipynb")]
        return {"kind": kind, "private_bind_first_fences": True,
                "invalid_inputs_zero_map_queries": True, "healthy_unmapped_nonpoisoning": True,
                "semantic_range_response": True, "postfence_bind_zero_map_queries": True,
                "first_fault_s": first_elapsed, "postfault_three_binds_s": later}
    finally:
        if locker is not None:
            locker.close()
        manager.con.close()
        adapter.close()


async def malformed_mapper(kind):
    r = root / ("malformed-map-" + kind)
    app, manager, cm, adapter, rooms, seen, events = await actual_mapping(
        r, {"bound.ipynb": nb(("a", "BOUND"))}
    )
    rid, room = next(iter(rooms.items()))
    proof = adapter.authority._rooms[rid]
    owner = product._Owner("fixture", "fixture", "fixture")
    write(r / "unrelated.ipynb", nb(("b", "UNRELATED")))
    status, bound = private_call(
        adapter, owner, private_bind_body("bound.ipynb", proof.identity, owner)
    )
    assert status == 200
    calls = observe_mapper(manager)
    try:
        # Actual pinned SQLite schema permits BLOB despite TEXT affinity.
        if kind == "id_blob":
            manager.con.execute(
                "INSERT INTO Files (id,path) VALUES (?,?)",
                (sqlite3.Binary(b"not-a-uuid"), manager._normalize_path("unrelated.ipynb")),
            )
            manager.con.commit()
            assert manager.con.execute(
                "SELECT typeof(id) FROM Files WHERE path=?",
                (manager._normalize_path("unrelated.ipynb"),)
            ).fetchone()[0] == "blob"
            baseline = await AsyncLargeFileManager(root_dir=str(r)).get(
                "unrelated.ipynb", content=True, type="notebook"
            )
            observed = await cm.get("unrelated.ipynb", content=True, type="notebook")
            assert observed["content"] == baseline["content"]
            assert calls == [("id", "unrelated.ipynb")]
        else:
            fid = room._file.file_id
            manager.con.execute(
                "UPDATE Files SET path=? WHERE id=?",
                (sqlite3.Binary(manager._normalize_path("bound.ipynb").encode()), fid)
            )
            manager.con.commit()
            assert manager.con.execute(
                "SELECT typeof(path) FROM Files WHERE id=?", (fid,)
            ).fetchone()[0] == "blob"
            assert private_call(adapter, owner, {
                "op": "read_cell", "handle": bound["handle"],
                "cell_index": 0, "include_outputs": True
            }) == (409, None)
            assert calls == [("path", fid)]
        assert not adapter.authority.mapping_available and proof.revoked
        before = list(calls)
        assert private_call(
            adapter, owner, private_bind_body("bound.ipynb", proof.identity, owner)
        ) == (409, None)
        result = await cm.get("unrelated.ipynb", content=True, type="notebook")
        assert result["content"]["cells"][0]["source"] == "UNRELATED"
        assert calls == before
        return {"kind": kind, "malformed_sqlite_scalar_fenced": True,
                "stock_source_exact": True, "no_postfault_map_query": True}
    finally:
        manager.con.close()
        adapter.close()


async def moved_reopen(kind):
    """A restored Y document can lose its transient path when its name changed."""
    r = root / ("reopen-" + kind)
    book = nb(("a", "SAVED"))
    book["metadata"] = {
        "language_info": {"name": "python"},
        "kernelspec": {"display_name": "Python", "name": "python3"},
    }
    _, manager, cm, adapter, rooms, _, events = await actual_mapping(
        r, {"first.ipynb": book}, reopen=True
    )
    rid, old = next(iter(rooms.items()))
    fid = old._file.file_id
    path = r / "middle.ipynb"
    try:
        await cm.update({"path": path.name}, "first.ipynb")
        manager.move("first.ipynb", path.name)
        await old._file.maybe_notify()
        before = path.read_bytes()
        if kind in ("output", "intermediate"):
            cell = old._document.get_cell(0)
            cell["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "NEW"}]
            old._document.set_cell(0, cell)
        if kind == "intermediate":
            await asyncio.create_task(cm.get(path.name, content=True, type="notebook"))
            await cm.update({"path": "last.ipynb"}, path.name)
            manager.move(path.name, "last.ipynb")
            await old._file.maybe_notify()
            path.write_bytes(before)
            assert not path.samefile(r / "last.ipynb")
        del rooms[rid]
        await old.stop()
        adapter.event(JUPYTER_COLLABORATION_EVENTS_URI, {
            "room": rid, "action": "clean", "path": old._file.path, "msg": "Room deleted."
        })
        new_id = manager.index(path.name)
        assert (new_id != fid) == (kind == "intermediate")
        new_rid = "json:notebook:" + new_id
        loader = FileLoader(new_id, manager, cm, poll_interval=None)
        room = DocumentRoom(new_rid, "json", "notebook", loader, events, None,
                            logging.getLogger("reopen"), save_delay=None)
        rooms[new_rid] = room
        # Reproduce the state observed at initialization after real editor
        # eviction. Keep a competing, nonempty path as a negative control.
        if kind != "intermediate":
            room._document.ystate["path"] = "other.ipynb" if kind == "other" else None
        await asyncio.create_task(room.initialize())
        expected = {"other": "other.ipynb", "output": None}.get(kind, path.name)
        assert room._document.path == expected
        assert path.read_bytes() == before and room._document.get_cell(0)["source"] == "SAVED"
        assert room._document.get_cell(0)["outputs"] == []
        try:
            adapter._room(new_id, path.name, identity(path.stat()))
        except product._UnavailableError:
            assert kind != "saved"
        else:
            assert kind == "saved"
        await room.stop()
        return {"kind": kind, "rename_checked": True}
    finally:
        adapter.close()
        manager.con.close()


async def refused_moves(kind, spelling):
    """A browser can continue editing a room even when the first return was refused."""
    r = root / ("refused-" + kind + "-" + spelling)
    linked_start = spelling in {"linked_start", "linked_both"}
    first_book = nb(("a", "SAVED"))
    _, manager, cm, adapter, rooms, _, events = await actual_mapping(
        r, {} if linked_start else {"first.ipynb": first_book}, reopen=True
    )
    owner = product._Owner("fixture", "fixture", "fixture")
    first, last = r / "first.ipynb", r / "last.ipynb"
    if linked_start:
        (r / "docs").mkdir()
        (r / "shortcut").symlink_to("docs", target_is_directory=True)
        first = r / "shortcut" / first.name
        write(first, first_book)
    # The volume can implement newer Unicode rules than this interpreter.
    names = {
        "case": ("middle", "MIDDLE"),
        "unicode": ("매출", unicodedata.normalize("NFD", "매출")),
        "order": ("\u1fb4", "\u03b1\u0345\u0301"),
        "new_letters": ("\u1c89", "\u1c8a"),
        "mixed_age": ("\ua7cb", "\u0264"),
        "mixed_script": ("\ua7cb\u13f0", "\u0264\u13f0"),
        "leading_mark": ("\ufeff\ua7cb", "\ufeff\u0264"),
        "distinct_mark": ("\ufeff\u1c89", "\u1c89"),
        "todhri": ("\U000105c9", "\U000105d2\u0307"),
        "distinct": ("middle", "other"),
    }
    before, after = names.get(spelling, ("middle", "middle"))
    # Some older Mac volumes cannot represent the newest letters at all.
    # Run the same moves with older letters there. Other I/O errors must fail.
    if sys.platform == "darwin" and before.startswith(("\u1c89", "\ua7cb", "\ufeff", "\U000105c9")):
        try:
            for candidate in (before, after):
                probe = r / (candidate + ".probe")
                probe.touch(exist_ok=False)
                probe.unlink()
        except OSError as exc:
            if exc.errno != errno.EILSEQ:
                raise
            before = before.replace("\u1c89", "K").replace("\ua7cb", "K")
            after = after.replace("\u1c8a", "k").replace("\u0264", "k").replace("\u1c89", "K")
            if spelling == "todhri":
                before, after = "\u00e9", "e\u0301"
            print("Earlier Unicode volume:", spelling, file=sys.stderr)
    middle = r / (before + ".ipynb")
    mapped = "./" + middle.name if spelling == "dot" else middle.name
    if spelling == "folder_alias":
        # A notebook moved via a linked directory is still the same notebook.
        (r / "shortcut").symlink_to(".", target_is_directory=True)
        mapped = "shortcut/" + middle.name

    elif spelling == "linked_both":
        middle = r / "docs" / middle.name
        mapped = "shortcut/" + middle.name

    async def retire(room):
        del rooms[room.room_id]
        await room.stop()
        adapter.event(JUPYTER_COLLABORATION_EVENTS_URI, {
            "room": room.room_id, "action": "clean", "path": room._file.path,
            "msg": "Room deleted."
        })

    async def load(path):
        fid = manager.index(path.relative_to(r).as_posix())
        loader = FileLoader(fid, manager, cm, poll_interval=None)
        rid = "json:notebook:" + fid
        room = DocumentRoom(rid, "json", "notebook", loader, events, None,
                            logging.getLogger("refused"), save_delay=None)
        rooms[rid] = room
        await asyncio.create_task(room.initialize())
        return room

    def check_copy(path, *, same=True):
        request = private_bind_body(path.relative_to(r).as_posix(), identity(path.stat()), owner)
        status, _ = private_call(adapter, owner, request)
        assert status == (409 if same else 200), (kind, spelling, path.name, same, status)

    try:
        if linked_start:
            # The browser can still edit a room the controller never accepted.
            live = await load(first)
        else:
            old = next(iter(rooms.values()))
            cell = old._document.get_cell(0)
            cell["source"] = "UNSAVED"
            old._document.set_cell(0, cell)
            if kind == "source_firstload":
                live = old
            else:
                await retire(old)
                live = await load(first)
                assert live.room_id == old.room_id
                check_copy(first)
        origin = first.relative_to(r).as_posix()
        await cm.update({"path": mapped}, origin)
        manager.move(origin, mapped)
        await live._file.maybe_notify()
        assert live._document.path == (middle.name if spelling == "dot" else mapped)
        cell = live._document.get_cell(0)
        if kind.startswith("source"):
            cell["source"] = "NEW"
        else:
            cell["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "NEW"}]
        live._document.set_cell(0, cell)
        if kind == "output_read":
            name = middle.relative_to(r).as_posix()
            await asyncio.create_task(cm.get(name, content=True, type="notebook"))
        await cm.update({"path": last.name}, mapped)
        manager.move(mapped, last.name)
        await live._file.maybe_notify()
        middle.write_bytes(last.read_bytes())
        assert not middle.samefile(last)
        if kind.endswith("closed"):
            await retire(live)
        alias = middle.parent / (after + ".ipynb")
        # Ask the volume, not the OS name. On a sensitive filesystem a
        # genuinely different file must remain usable.
        if not alias.exists():
            alias.write_bytes(last.read_bytes())
        same = alias.samefile(middle)
        copy = await load(alias)
        assert copy.room_id != live.room_id
        assert copy._document.get_cell(0)["source"] == "SAVED"
        assert copy._document.get_cell(0)["outputs"] == []
        check_copy(alias, same=same)
        assert "NEW" not in last.read_text()
        if live.room_id in rooms:
            assert "NEW" in str(live._document.get_cell(0))
        return {"kind": kind, "spelling": spelling, "copy_checked": True, "same_file": same}
    finally:
        for room in list(rooms.values()):
            await room.stop()
        adapter.close()
        manager.con.close()


async def mapped_rename_aba():
    r = root / "mapped-rename-aba"
    app, manager, cm, adapter, rooms, seen, events = await actual_mapping(
        r, {"doc.ipynb": nb(("a", "ORIGINAL A"), ("b", "ORIGINAL B"))}
    )
    rid, room = next(iter(rooms.items()))
    proof = adapter.authority._rooms[rid]
    fid = room._file.file_id
    original, moved = r / "doc.ipynb", r / "moved.ipynb"
    try:
        seen.clear()
        original.rename(moved)
        manager.move("doc.ipynb", "moved.ipynb")
        moved.rename(original)
        write(moved, nb(("a", "WRONG A"), ("b", 123)))
        future = time.time() + 2
        os.utime(moved, (future, future))
        assert manager.get_id("moved.ipynb") == fid
        assert room._document.path == "doc.ipynb"
        assert prov.matching_identity(r, "doc.ipynb", proof.identity)
        assert not prov.matching_identity(r, "moved.ipynb", proof.identity)
        try:
            await room._maybe_save_document(None, save_now=True)
        except TypeError:
            pass
        else:
            raise AssertionError("Pinned malformed external reload did not fail")
        assert room.ready and not room._update_lock.locked()
        assert "overwrite" not in seen
        assert room._document.get(deduplicate=False)["cells"][0]["source"] == "WRONG A"
        moved.unlink()
        manager.move("moved.ipynb", "doc.ipynb")
        assert room._file.path == "doc.ipynb"
        assert prov.matching_identity(r, "doc.ipynb", proof.identity)
        assert proof.revoked
        assert adapter.authority.proof(rid, room, "doc.ipynb", proof.identity) is None
        return {"mapped_rename_aba_revoked": True, "partial_reload_without_event": True}
    finally:
        adapter.close()
        manager.con.close()


async def initial(aba):
    r = root / ("initial-aba" if aba else "initial-ordinary")
    r.mkdir()
    p = r / "doc.ipynb"
    old = r / "original.ipynb"
    write(p, nb(("cell-a", "ORIGINAL")))
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    cm, f, room, events = construct(r)
    try:
        if aba:
            p.rename(old)
            write(p, nb(("cell-a", "REPLACEMENT")))
            assert not same(fd, p)
            cm.gate = True
            t = asyncio.create_task(room.initialize())
            cm.gate_task = t
            await asyncio.wait_for(cm.capture.wait(), 10)
            # Actual source read complete from replacement. Restore physical original;
            # another independent, later contents read must NOT substitute provenance.
            p.unlink()
            old.rename(p)
            assert same(fd, p)
            unrelated = await cm.get("doc.ipynb", content=True, type="notebook", format="json")
            assert unrelated["content"]["cells"][0]["source"] == "ORIGINAL"
            cm.release.set()
            await asyncio.wait_for(t, 10)
        else:
            await room.initialize()
        actual = room._document.get(deduplicate=False)["cells"][0]["source"]
        assert room.ready and same(fd, p) and f.path == "doc.ipynb"
        proof = cm.authority._rooms.get(room.room_id)
        proved = verify(cm, room, f, fd)
        assert proved is (not aba)
        assert actual == ("REPLACEMENT" if aba else "ORIGINAL")
        return {
            "source": actual,
            "disk_source": json.loads(p.read_text())["cells"][0]["source"],
            "original_fd_current": same(fd, p),
            "same_task_actual_descriptor_matches_original": None
            if proof is None or proof.descriptor is None
            else identity(os.fstat(proof.descriptor)) == identity(os.fstat(fd)),
            "binding_accepts": proved,
            "later_other_task_read_cannot_substitute": aba,
            "events": events,
            "ready": room.ready,
        }
    finally:
        cm.authority.close()
        os.close(fd)


async def partial_external(cancel=False):
    r = root / ("partial-external-cancel" if cancel else "partial-external")
    r.mkdir()
    p = r / "doc.ipynb"
    old = r / "original.ipynb"
    write(p, nb(("cell-a", "ORIGINAL A"), ("cell-b", "ORIGINAL B")))
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    cm, f, room, events = construct(r)
    try:
        await room.initialize()
        assert verify(cm, room, f, fd)
        events.clear()
        p.rename(old)
        write(p, nb(("cell-a", "REPLACEMENT A"), ("bad-cell", 123)))
        future = time.time() + 2
        os.utime(p, (future, future))
        cm.gate = True
        t = asyncio.create_task(room._maybe_save_document(None, save_now=True))
        cm.gate_task = t
        await asyncio.wait_for(cm.capture.wait(), 10)
        # Revocation already committed before stock read or any source apply.
        assert cm.authority._rooms[room.room_id].revoked and not verify(cm, room, f, fd)
        p.unlink()
        old.rename(p)
        assert same(fd, p)
        if cancel:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            assert not verify(cm, room, f, fd)
            assert "overwrite" not in events and not room._update_lock.locked()
            assert [x["source"] for x in room._document.get(deduplicate=False)["cells"]] == [
                "ORIGINAL A",
                "ORIGINAL B",
            ]
            return {"cancel_denied_before_apply": True}
        cm.release.set()
        err = None
        try:
            await asyncio.wait_for(t, 10)
        except BaseException as e:
            err = type(e).__name__
        actual = room._document.get(deduplicate=False)["cells"]
        assert [x["source"] for x in actual] == ["REPLACEMENT A", ""]
        assert err == "TypeError" and "overwrite" not in events and not room._update_lock.locked()
        assert not verify(cm, room, f, fd)
        return {
            "partial_actual_sources": [x["source"] for x in actual],
            "fd_restored": same(fd, p),
            "preapply_revoked": True,
            "no_overwrite_event": "overwrite" not in events,
            "exception": err,
            "ready": room.ready,
            "lock_released": not room._update_lock.locked(),
            "binding_denies_after_exception": True,
        }
    finally:
        cm.authority.close()
        os.close(fd)


async def ordinary_disk_read(raw=False):
    r = root / ("raw-alias" if raw else "ordinary-disk")
    r.mkdir()
    p = r / "doc.ipynb"
    write(p, nb(("cell-a", "ORIGINAL")))
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    cm, f, room, events = construct(r)
    try:
        await room.initialize()
        assert verify(cm, room, f, fd)
        # Content False/require_hash is the normal RTC autosave metadata/hash path.
        await cm.get("doc.ipynb", content=False, type="notebook", format="json", require_hash=True)
        assert verify(cm, room, f, fd)
        # Unknown-origin same-path full content read conservatively revokes.
        if raw:
            alias = r / "alias.txt"
            alias.symlink_to("doc.ipynb")
            await cm.get("alias.txt", content=True, type="file", format="text")
        else:
            await cm.get("doc.ipynb", content=True, type="notebook", format="json")
        assert not verify(cm, room, f, fd)
        return {
            "metadata_and_hash_nonrevoking": True,
            "unknown_same_file_disk_full_read_revokes": True,
            "ordinary_rtc_data_unchanged": room._document.get(deduplicate=False)["cells"][0][
                "source"
            ]
            == "ORIGINAL",
        }
    finally:
        cm.authority.close()
        os.close(fd)


async def raw_read_and_chunk():
    r = root / "raw-read"
    r.mkdir()
    p = r / "doc.ipynb"
    write(p, nb(("cell-a", "ORIGINAL")))
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    cm, f, room, events = construct(r)
    try:
        await room.initialize()
        assert verify(cm, room, f, fd)
        # Real CRDT duplicate IDs and actual retained image output, without a
        # whole-document as_dict/get call that would deduplicate/mutate.
        png = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
            "x8AAwMCAO+/aX8AAAAASUVORK5CYII="
        )
        duplicate = nb(("cell-a", "DUPLICATE"))["cells"][0]
        duplicate["outputs"] = [
            {"output_type": "display_data", "data": {"image/png": png}, "metadata": {}}
        ]
        room._document.append_cell(duplicate)
        before = room.ydoc.get_update()
        result = product._notebook(room, "fixture", "detailed", 0, 20)
        cell = product._read_cell(room, 1, include_outputs=True)
        assert "ORIGINAL" in result[0].text and "DUPLICATE" in result[0].text
        assert cell[-1].type == "image" and cell[-1].data == png
        assert room.ydoc.get_update() == before
        assert [raw.get("id") for raw in room._document.ycells] == ["cell-a", "cell-a"]
        oversized = nb(("huge", "x" * 900001))["cells"][0]
        room._document.append_cell(oversized)
        try:
            product._read_cell(room, 2, include_outputs=False)
        except product._UnavailableError:
            pass
        else:
            raise AssertionError("Over-budget raw source was accepted")
        for chunk, text in ((1, "alpha"), (-1, "beta")):
            await cm.save(
                {"type": "file", "format": "text", "content": text, "chunk": chunk}, "chunk.txt"
            )
        assert (r / "chunk.txt").read_text() == "alphabeta"
        return {
            "duplicate_raw_read_no_mutation": True,
            "image_exact": True,
            "oversize_refused": True,
            "chunk_upload_exact": True,
        }
    finally:
        cm.authority.close()
        os.close(fd)


async def alias_case(kind):
    r = root / ("actual-alias-" + kind)
    r.mkdir()
    original = r / "doc.ipynb"
    other = r / "other.ipynb"
    alias = r / "alias.ipynb"
    write(original, nb(("cell-a", "ORIGINAL")))
    write(other, nb(("other", "UNRELATED")))
    fd = os.open(original, os.O_RDONLY | os.O_NOFOLLOW)
    cm, f, room, events = construct(r)
    tasks = []
    release = asyncio.Event()

    async def fill(index, ready):
        ticket = cm.authority.begin(f"pending-{index}.ipynb", None)
        assert ticket is not None
        ready.set()
        await release.wait()

    try:
        await asyncio.create_task(room.initialize())
        await asyncio.sleep(0)
        assert verify(cm, room, f, fd)
        if kind.startswith("cap"):
            for index in range(prov.MAX_SOURCE_TASKS):
                ready = asyncio.Event()
                tasks.append(asyncio.create_task(fill(index, ready)))
                await ready.wait()
            assert len(cm.authority._registered) == prov.MAX_SOURCE_TASKS
        await cm.get("doc.ipynb", content=False, type="notebook", format="json", require_hash=True)
        assert verify(cm, room, f, fd)
        await cm.get("other.ipynb", content=True, type="notebook", format="json")
        assert verify(cm, room, f, fd)
        if kind == "hardlink":
            os.link(original, alias)
        elif kind == "cap_switch":
            alias.symlink_to(other)
            # The pre-await alias points at unrelated data; only the actual
            # stock opened descriptor establishes the original identity.
            cm.switch_alias = (alias, original)
        else:
            alias.symlink_to(original)
        actual = await cm.get("alias.ipynb", content=True, type="notebook", format="json")
        assert actual["content"]["cells"][0]["source"] == "ORIGINAL"
        alias.unlink()
        assert not verify(cm, room, f, fd)
        return {
            "case": kind,
            "actual_alias_read": True,
            "proof_revoked": True,
            "unrelated_and_hash_preserved": True,
        }
    finally:
        release.set()
        await asyncio.gather(*tasks)
        cm.authority.close()
        os.close(fd)


def exact_handler_parser():
    # Actual unwrapped private handler, synthetic owner/metadata sink only.
    class Adapter(product._Adapter):
        def __init__(self):
            self.calls = []

        def owner(self, s):
            return "fixture-owner"

        def request(self, b, o):
            self.calls.append(b)
            return {"revoked": True}

    adapter = Adapter()
    handler = inspect.unwrap(product._Handler.post)
    for raw in (
        b'{"op":"unexpected","op":"revoke","handle":"fixture"}',
        b" " * 20000 + b'{"op":"revoke","handle":"fixture"}',
    ):
        dummy = types.SimpleNamespace(
            settings={"jupyter_live_document_adapter_v1": adapter},
            request=types.SimpleNamespace(headers={product._OWNER_HEADER: "fixture"}, body=raw),
            finish=lambda result: None,
        )
        try:
            handler(dummy)
        except product.HTTPError as error:
            assert error.status_code == 409
        else:
            raise AssertionError("malformed private request admitted")
        assert not adapter.calls
    dummy = types.SimpleNamespace(
        settings={"jupyter_live_document_adapter_v1": adapter},
        request=types.SimpleNamespace(
            headers={product._OWNER_HEADER: "fixture"}, body=b'{"op":"revoke","handle":"fixture"}'
        ),
        finish=lambda result: None,
    )
    handler(dummy)
    assert adapter.calls == [{"op": "revoke", "handle": "fixture"}]
    return {
        "duplicate_and_oversize_refused_before_metadata": True,
        "valid_request_reaches_once": True,
    }


async def main():
    result = {
        "layout_reads": await layout_reads(),
        "pending_saves": await shutdown_check(),
        "autosave_off": [await disabled_autosave(k) for k in ("unsaved", "current", "legacy")],
        "save_after_release": [await disabled_autosave(k) for k in ("rotated", "released", "late")],
        "closed_save_checks": await closed_save_results(),
        "ordinary_init": await initial(False),
        "initial_aba": await initial(True),
        "partial_external": await partial_external(),
        "cancel_external": await partial_external(cancel=True),
        "raw_alias": await ordinary_disk_read(raw=True),
        "ordinary_disk_boundary": await ordinary_disk_read(),
        "actual_alias_cases": [
            await alias_case(k) for k in ("hardlink", "cap_symlink", "cap_switch")
        ],
        "fileid_unavailable": [
            await fileid_unavailable(k) for k in ("closed", "busy", "swapped", "private_closed")
        ],
        "private_bind_faults": [await private_bind_fault(k) for k in ("closed", "busy")],
        "malformed_mapper": [await malformed_mapper(k) for k in ("id_blob", "path_blob")],
        "mapped_rename_aba": await mapped_rename_aba(),
        "refused_moves": [
            await refused_moves(k, spelling)
            for spelling in ("exact", "dot", "case", "unicode", "order", "new_letters",
                             "mixed_age", "mixed_script", "leading_mark", "distinct_mark",
                             "todhri", "folder_alias", "linked_start", "linked_both", "distinct")
            for k in ("source_open", "output_open", "source_closed", "output_closed",
                      "output_read", "source_firstload")
            if k != "source_firstload" or spelling not in {"linked_start", "linked_both"}
        ],
        "moved_reopen": [
            await moved_reopen(k) for k in ("saved", "other", "output", "intermediate")
        ],
        "private_parser": exact_handler_parser(),
        "raw_and_chunk": await raw_read_and_chunk(),
    }
    print(json.dumps(result))


asyncio.run(main())
'''


def test_source_chain_worker_compiles() -> None:
    _ = compile(_CHAIN, "<selected-source-chain>", "exec")


@pytest.mark.integration
def test_actual_pinned_document_source_chain_and_stock_compatibility(tmp_path: Path) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    code = Path(__file__).parents[1] / "src" / "jupyter_live_mcp"
    # diff-guard-ok: exact selected interpreter and fixed synthetic test worker.
    checked = subprocess.run(  # noqa: S603
        [python, "-I", "-c", _CHAIN, str(code), str(tmp_path / "source-fixtures")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr[-3000:]
    assert '"layout_reads": "independent watches"' in checked.stdout
    assert '"shutdown_observed_without_writes": true' in checked.stdout
    assert '"autosave_off": ["unsaved", "current", "legacy"]' in checked.stdout
    assert '"save_after_release": ["rotated", "released", "late"]' in checked.stdout
    assert '"closed_save_checks": true' in checked.stdout
    assert checked.stdout.count('"copy_checked": true') == 88
    assert '"image_exact": true' in checked.stdout
    assert '"cancel_denied_before_apply": true' in checked.stdout
    assert '"chunk_upload_exact": true' in checked.stdout
    assert '"binding_denies_after_exception": true' in checked.stdout
    assert '"case": "cap_switch"' in checked.stdout
    assert '"duplicate_and_oversize_refused_before_metadata": true' in checked.stdout
    assert checked.stdout.count('"all_three_proofs_revoked": true') == 4
    assert checked.stdout.count('"one_reverse_lookup_max": true') == 4
    assert checked.stdout.count('"fresh_task_pairs_no_sql_retry": true') == 4
    assert checked.stdout.count('"epoch_remains_fenced": true') == 4
    assert '"mapped_rename_aba_revoked": true' in checked.stdout
    assert checked.stdout.count('"rename_checked": true') == 4
    assert checked.stdout.count('"private_bind_first_fences": true') == 2
    assert checked.stdout.count('"invalid_inputs_zero_map_queries": true') == 2
    assert checked.stdout.count('"postfence_bind_zero_map_queries": true') == 2
    assert checked.stdout.count('"malformed_sqlite_scalar_fenced": true') == 2
