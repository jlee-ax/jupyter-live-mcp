# Copyright (c) 2026 jlee-ax
"""Actual physical source descriptors and process scope, independent of Jupyter."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import select
import subprocess
import sys
from typing import TYPE_CHECKING, cast

import pytest

from jupyter_live_mcp.document_profile import (
    new_document_owner,
    revoke_document_owner,
)
from jupyter_live_mcp.document_provenance import (
    MAX_ROOM_PROOFS,
    MAX_SOURCE_TASKS,
    SourceAuthority,
    SourceContent,
    SourceMappingUnavailableError,
    open_notebook_identity,
    owner_lock_format,
    physical_id,
)
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.session_registry import SessionLease

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from jupyter_live_mcp.document_provenance import RoomProof, SourceTicket

pytestmark = pytest.mark.skipif(
    owner_lock_format() is None, reason="Known POSIX 64-bit source profile"
)
ROOM = "json:notebook:fixture"
NOTEBOOK = "analysis.ipynb"


class _Room:
    ready: bool = False
    fingerprint: SourceContent | None = SourceContent(b"approved notebook")


class _Fixture:
    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.path: Path = root / NOTEBOOK
        _ = self.path.write_text("original", encoding="utf-8")
        self.room: _Room = _Room()
        self.alias: str = NOTEBOOK
        self.authority: SourceAuthority = SourceAuthority(
            root,
            lambda rid: self.room if rid == ROOM else None,
            lambda room: room is self.room and self.room.ready,
            lambda path, proofs: {ROOM} if ROOM in proofs and path == self.alias else set(),
            lambda room: self.room.fingerprint if room is self.room else None,
        )

    def ticket(self, inherited: SourceTicket | None = None, path: str = NOTEBOOK) -> SourceTicket:
        ticket = self.authority.begin(path, inherited)
        assert ticket is not None
        return ticket

    def read(self, ticket: SourceTicket, *, path: Path | None = None) -> None:
        location = path or self.path
        with location.open("rb") as stream:
            self.authority.opened(ticket, location, stream.fileno())
            assert stream.read()
            self.authority.closed(ticket, stream.fileno())
        self.authority.completed(ticket, notebook=True)

    def event(self, action: str, message: str) -> None:
        self.authority.event({"room": ROOM, "action": action, "path": NOTEBOOK, "msg": message})

    def load(self, ticket: SourceTicket, *, store: bool = False) -> None:
        self.read(ticket)
        self.event("load", "Content loaded from store." if store else "Content loaded from disk.")

    def ready(self) -> None:
        self.room.ready = True
        self.event("initialize", "Room initialized")

    def proof(self, identity: tuple[int, int] | None = None) -> RoomProof | None:
        return self.authority.proof(
            ROOM, self.room, self.alias, identity or physical_id((self.root / self.alias).stat())
        )


@pytest.fixture
def fixture(tmp_path: Path) -> _Fixture:
    return _Fixture(tmp_path.resolve())


def test_actual_descriptor_and_rename_observed_loss_is_irrevocable(fixture: _Fixture) -> None:
    async def exercise() -> None:
        async def load() -> None:
            fixture.load(fixture.ticket())
            fixture.ready()

        await asyncio.create_task(load())
        proof = fixture.proof()
        assert proof is not None
        original = physical_id(fixture.path.stat())
        _ = fixture.path.write_text("edited in original inode", encoding="utf-8")
        assert fixture.proof() is proof
        renamed = fixture.root / "renamed.ipynb"
        _ = fixture.path.rename(renamed)
        fixture.alias = renamed.name
        assert fixture.proof() is proof
        hidden = fixture.root / "held"
        _ = renamed.rename(hidden)
        _ = renamed.write_text("different object", encoding="utf-8")
        assert fixture.proof(original) is None
        renamed.unlink()
        _ = hidden.rename(renamed)
        assert fixture.proof(original) is None

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


@pytest.mark.parametrize("kind", ["nested", "sequential", "duplicate_load", "store", "double_open"])
def test_ambiguous_source_never_becomes_ready(fixture: _Fixture, kind: str) -> None:
    async def exercise() -> None:
        ticket = fixture.ticket()
        if kind == "nested":
            nested = fixture.ticket(ticket)
            fixture.load(nested)
        elif kind == "sequential":
            fixture.read(ticket)
            repeated = fixture.ticket()
            fixture.load(repeated)
        elif kind == "double_open":
            fixture.read(ticket)
            fixture.load(ticket)
        else:
            fixture.load(ticket, store=kind == "store")
            if kind == "duplicate_load":
                fixture.event("load", "Content loaded from disk.")
        fixture.ready()
        assert fixture.proof() is None

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


_STORE = "Content loaded from the store SQLiteYStore"
_DIVERGED = "The file is out-of-sync with the ystore."
_DISK = "Content loaded from disk."


async def _divergence(fixture: _Fixture) -> None:
    fixture.event("initialize", _DIVERGED)


async def _late_event(fixture: _Fixture, kind: str) -> None:
    if kind == "late_divergence":
        await _divergence(fixture)
    elif kind == "late_competitor":
        await asyncio.create_task(_divergence(fixture))
    elif kind == "late_missing_path":
        fixture.authority.event({"action": "initialize", "room": ROOM, "msg": "Room initialized"})


async def _reopen(fixture: _Fixture, kind: str) -> None:
    ticket = fixture.ticket()
    fixture.read(ticket)
    if kind != "no_digest":
        ticket.disk_content = SourceContent(b"approved notebook")
    fixture.event("load", _STORE)
    if kind == "duplicate":
        fixture.event("load", _STORE)
    if kind == "wrong_task":
        await asyncio.create_task(_divergence(fixture))
    if kind not in {"store_only", "missing_divergence"}:
        fixture.event("initialize", _DIVERGED)
    if kind == "swap_room":
        fixture.room = _Room()
    if kind not in {"store_only", "no_disk_event"}:
        fixture.event("load", _DISK)
    await _late_event(fixture, kind)
    fixture.room.fingerprint = SourceContent(
        b"changed source" if kind == "changed_document" else b"approved notebook"
    )
    if kind == "changed_file":
        _ = fixture.path.write_text("changed during load", encoding="utf-8")
    if kind == "mapping":
        fixture.authority.mapping_unavailable()
    fixture.ready()


@pytest.mark.parametrize(
    "kind",
    [
        "verified",
        "store_only",
        "missing_divergence",
        "no_disk_event",
        "wrong_task",
        "late_divergence",
        "late_competitor",
        "late_missing_path",
        "changed_document",
        "changed_file",
        "changed_away",
        "retired_unsaved",
        "retired_unavailable",
        "no_digest",
        "no_previous",
        "duplicate",
        "swap_room",
        "mapping",
        "revoked",
        "different_inode",
    ],
)
def test_reopen_requires_fresh_disk_resync_and_complete_match(fixture: _Fixture, kind: str) -> None:
    async def exercise() -> None:
        async def first() -> None:
            fixture.load(fixture.ticket())
            fixture.ready()

        if kind != "no_previous":
            await asyncio.create_task(first())
            assert fixture.proof() is not None
            if kind == "revoked":
                fixture.authority.invalidate(ROOM)
            if kind == "retired_unsaved":
                fixture.room.fingerprint = SourceContent(b"last edit is missing from disk")
            if kind == "retired_unavailable":
                fixture.room.fingerprint = None
            fixture.event("clean", "Room deleted.")
            fixture.event("clean", "Loader deleted.")
            assert fixture.proof() is None
        if kind == "different_inode":
            old = fixture.path.rename(fixture.root / "original")
            _ = fixture.path.write_bytes(old.read_bytes())
        if kind == "changed_away":
            _ = fixture.path.write_text("different while closed", encoding="utf-8")
        fixture.room = _Room()
        await asyncio.create_task(_reopen(fixture, kind))
        assert (fixture.proof() is not None) is (kind == "verified")

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


@pytest.mark.parametrize(
    "kind",
    [
        "saved",
        "unsaved",
        "unavailable",
        "revoked",
        "unknown_cleanup",
        "changed_on_load",
        "write_during_load",
    ],
)
def test_direct_disk_reopen_requires_the_last_live_content(fixture: _Fixture, kind: str) -> None:
    async def first() -> None:
        fixture.load(fixture.ticket())
        fixture.ready()

    async def reopen() -> None:
        ticket = fixture.ticket()
        fixture.read(ticket)
        ticket.disk_content = SourceContent(b"approved notebook")
        fixture.event("load", _DISK)
        if kind == "changed_on_load":
            fixture.room.fingerprint = SourceContent(b"different output")
        elif kind == "write_during_load":
            _ = fixture.path.write_text("late save", encoding="utf-8")
        fixture.ready()

    async def exercise() -> None:
        await asyncio.create_task(first())
        assert fixture.proof() is not None
        if kind == "unsaved":
            fixture.room.fingerprint = SourceContent(b"unsaved source or output")
        elif kind == "unavailable":
            fixture.room.fingerprint = None
        if kind == "revoked":
            fixture.authority.invalidate(ROOM)
        cleanup = "Loader deleted." if kind == "unknown_cleanup" else "Room deleted."
        fixture.event("clean", cleanup)
        fixture.room = _Room()
        await asyncio.create_task(reopen())
        assert (fixture.proof() is not None) is (kind == "saved")

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def _read_before_move(
    authority: SourceAuthority, path: Path, name: str | None = None
) -> tuple[int, int]:
    ticket = authority.begin(name or path.name, None)
    assert ticket is not None
    with path.open("rb") as stream:
        authority.opened(ticket, path, stream.fileno())
        info = os.fstat(stream.fileno())
        assert stream.read() == b"saved"
        authority.closed(ticket, stream.fileno())
    authority.completed(ticket, notebook=True)
    if ticket.after_clean is not None:
        ticket.disk_content = SourceContent(b"approved notebook")
    return info.st_dev, info.st_ino


def _open_for_move(
    authority: SourceAuthority, room: _Room, room_id: str, path: Path, kind: str | None
) -> bool:
    if kind == "linked_move":
        (path.parent / "alias").hardlink_to(path)
    identity = _read_before_move(authority, path)
    if kind == "linked_move":
        (path.parent / "alias").unlink()
    if kind == "changed_store":
        room.fingerprint = SourceContent(b"approved notebook", (True,))
    message = _STORE if kind in {"unproved_move", "resync", "changed_store", "unchanged"} else _DISK
    authority.event({"room": room_id, "action": "load", "path": path.name, "msg": message})
    if kind in {"resync", "changed_store"}:
        authority.event(
            {"room": room_id, "action": "initialize", "path": path.name, "msg": _DIVERGED}
        )
        if kind == "changed_store":
            room.fingerprint = SourceContent(b"approved notebook")
        authority.event({"room": room_id, "action": "load", "path": path.name, "msg": _DISK})
    if kind == "unfinished_move":
        return authority.proof(room_id, room, path.name, identity) is not None
    room.ready = True
    authority.event(
        {"room": room_id, "action": "initialize", "path": path.name, "msg": "Room initialized"}
    )
    return authority.proof(room_id, room, path.name, identity) is not None


def _next_path(root: Path, original: Path, kind: str) -> Path:
    other = root / "other.ipynb"
    if kind == "same_inode" or kind.endswith("_move"):
        _ = original.rename(other)
    else:
        _ = other.write_text("saved", encoding="utf-8")
    return original if kind in {"same_path", "evicted", "full_verified"} else other


@pytest.mark.parametrize(
    "kind",
    [
        "other",
        "same_path",
        "same_room",
        "same_inode",
        "unproved_move",
        "competing_move",
        "linked_move",
        "unfinished_move",
        "competing_other",
        "evicted",
        "full",
        "full_verified",
    ],
)
def test_retired_identities_cannot_bypass_reopen_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    root = tmp_path.resolve()
    original = root / NOTEBOOK
    _ = original.write_text("saved", encoding="utf-8")
    rooms: dict[str, _Room] = {}
    if kind in {"full", "full_verified"}:
        monkeypatch.setattr("jupyter_live_mcp.document_provenance._MAX_RETIRED_KEYS", 3)
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda room: isinstance(room, _Room) and room.ready,
        lambda _path, _proofs: set(),
        lambda room: room.fingerprint if isinstance(room, _Room) else None,
    )

    async def load(path: Path, room_id: str) -> bool:
        room = rooms[room_id] = _Room()
        return _open_for_move(authority, room, room_id, path, kind if path == original else None)

    def retire(room_id: str) -> None:
        authority.event({"room": room_id, "action": "clean", "msg": "Room deleted."})
        del rooms[room_id]

    async def first() -> bool:
        if kind.startswith("competing"):
            concurrent = authority.begin(original.name, None)
            assert concurrent is not None
            assert concurrent.eligible
        return await asyncio.create_task(load(original, ROOM))

    async def exercise() -> None:
        initial = await asyncio.create_task(first())
        assert initial is (not kind.endswith("_move") and kind != "competing_other")
        if kind != "full_verified":
            rooms[ROOM].fingerprint = SourceContent(b"missing from disk")
        retire(ROOM)
        if kind == "evicted":
            for index in range(MAX_ROOM_PROOFS):
                identity = f"json:notebook:trial{index}"
                filler = root / f"trial{index}.ipynb"
                _ = filler.write_text("saved", encoding="utf-8")
                assert await asyncio.create_task(load(filler, identity))
                retire(identity)
        path = _next_path(root, original, kind)
        name = ROOM if kind in {"same_room", "evicted", "full_verified"} else "json:notebook:next"
        granted = await asyncio.create_task(load(path, name))
        assert granted is (kind in {"other", "full_verified", "competing_other"})

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


def _move_while_open(
    authority: SourceAuthority, room: _Room, old: Path, new: Path, kind: str
) -> None:
    if kind == "separate":
        _ = new.write_bytes(old.read_bytes())
        assert not new.samefile(old)
    else:
        _ = old.rename(new)
    if kind == "replace":
        _ = old.write_bytes(new.read_bytes())
    if kind in {"bound", "moved_again"}:
        # Jupyter updates the path while the original room remains live.
        assert authority.proof(ROOM, room, new.name, physical_id(new.stat()))
    if kind in {"bound", "moved_again", "final_name", "peer"}:
        archive = new.rename(new.parent / "archive.ipynb")
        if kind == "moved_again":
            assert authority.proof(ROOM, room, archive.name, physical_id(archive.stat()))
        _ = new.write_bytes(archive.read_bytes())
        assert not archive.samefile(new)


@pytest.mark.parametrize(
    ("kind", "order"),
    [
        (kind, order)
        for kind in ("rename", "replace", "separate", "bound", "moved_again", "peer")
        for order in ("before", "first", "last")
    ]
    + [("final_name", "before")],
)
def test_overlapping_rooms_cannot_certify_an_older_file(
    tmp_path: Path, kind: str, order: str
) -> None:
    root = tmp_path.resolve()
    old, new = root / NOTEBOOK, root / "next.ipynb"
    _ = old.write_text("saved", encoding="utf-8")
    rooms: dict[str, _Room] = {}
    other = "json:notebook:next"
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda item: isinstance(item, _Room) and item.ready,
        lambda path, items: {
            name
            for name, item in items.items()
            if path == (new.name if kind == "peer" and name == ROOM else item.path)
        },
        lambda item: item.fingerprint if isinstance(item, _Room) else None,
    )

    async def activate(path: Path, name: str, mode: str | None = None) -> bool:
        room = rooms[name] = _Room()
        return _open_for_move(authority, room, name, path, mode)

    def retire(name: str) -> None:
        event = {"room": name, "action": "clean", "msg": "Room deleted."}
        if kind in {"peer", "final_name"} and name == ROOM:
            event["path"] = new.name
        authority.event(event)
        del rooms[name]

    async def exercise() -> None:
        assert await asyncio.create_task(activate(old, ROOM))
        rooms[ROOM].fingerprint = SourceContent(b"unsaved content in the first browser")
        _move_while_open(authority, rooms[ROOM], old, new, kind)
        if order == "before":
            retire(ROOM)
        path = old if kind == "replace" else new
        initial = await asyncio.create_task(activate(path, other))
        if order == "first":
            retire(ROOM)
        retire(other)
        if order == "last":
            retire(ROOM)
        again = await asyncio.create_task(activate(path, other, "resync"))
        assert initial is (kind == "separate")
        assert again is (kind == "separate")

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


async def _read_intermediate(authority: SourceAuthority, path: Path, kind: str) -> None:
    if kind == "revoked":
        authority.invalidate(ROOM)
    if kind == "raw":
        _ = authority.raw_read(path.name)
        return
    _ = _read_before_move(authority, path)


@pytest.mark.parametrize(
    "kind", ["read", "raw", "revoked", "no_read", "saved", "unsaved", "replaced"]
)
def test_renamed_room_checks_the_last_live_content(tmp_path: Path, kind: str) -> None:
    root = tmp_path.resolve()
    original = root / NOTEBOOK
    _ = original.write_text("saved", encoding="utf-8")
    middle, final = root / "middle.ipynb", root / "last.ipynb"
    rooms: dict[str, _Room] = {}
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda room: isinstance(room, _Room) and room.ready,
        lambda path, proofs: {ROOM} if path == middle.name and ROOM in proofs else set(),
        lambda room: room.fingerprint if isinstance(room, _Room) else None,
    )

    async def activate(path: Path, name: str, mode: str | None = None) -> bool:
        rooms[name] = _Room()
        return _open_for_move(authority, rooms[name], name, path, mode)

    def retire(path: Path, name: str) -> None:
        del rooms[name]
        for message in ("Room deleted.", "Loader deleted."):
            authority.event({"room": name, "action": "clean", "path": path.name, "msg": message})

    async def exercise() -> None:
        assert await asyncio.create_task(activate(original, ROOM))
        _ = original.rename(middle)
        if kind not in {"saved", "replaced"}:
            rooms[ROOM].fingerprint = SourceContent(b"live output not saved to disk")
        if kind in {"read", "raw", "revoked", "no_read"}:
            # A peer edits under B before another client binds to B. A
            # full read or just the move must survive retirement under C.
            if kind == "no_read":
                authority.renamed(original.name, middle.name)
            else:
                await asyncio.create_task(_read_intermediate(authority, middle, kind))
            _ = middle.rename(final)
            if kind == "no_read":
                authority.renamed(middle.name, final.name)
            retire(final, ROOM)
            _ = middle.write_bytes(final.read_bytes())
            assert not middle.samefile(final)
            name = "json:notebook:new"
        else:
            assert authority.proof(ROOM, rooms[ROOM], middle.name, physical_id(middle.stat()))
            if kind == "replaced":
                _ = middle.rename(final)
                _ = middle.write_bytes(final.read_bytes())
            retire(middle, ROOM)
            name = ROOM
        first = await asyncio.create_task(activate(middle, name))
        retire(middle, name)
        second = await asyncio.create_task(activate(middle, name, "changed_store"))
        retire(middle, name)
        third = await asyncio.create_task(activate(middle, name, "unchanged"))
        assert (first, second, third) == (kind == "saved",) * 3

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


def _move_refused(authority: SourceAuthority, original: Path, second: Path, kind: str) -> None:
    root = original.parent
    if kind == "spelling":
        _ = original.rename(second)
        authority.renamed("./" + original.name, "drafts/../" + second.name)
    elif kind in {"linked", "linked_other"}:
        shortcut = root / "shortcut"
        shortcut.symlink_to(".", target_is_directory=True)
        _ = original.rename(shortcut / second.name)
        authority.renamed(original.name, "shortcut/" + second.name)
        # The directory shortcut need not still exist at the next move.
        shortcut.unlink()
    elif kind == "folder":
        folder = root / "drafts"
        folder.mkdir()
        _ = original.rename(folder / second.name)
        authority.renamed(original.name, "drafts/" + second.name)
        _ = folder.rename(root / "notes")
        authority.renamed("./drafts/", "//notes//")
        _ = (root / "notes" / second.name).rename(second)
        authority.renamed("notes/" + second.name, second.name)
    else:
        _ = original.rename(second)
        authority.renamed(original.name, second.name)


@pytest.mark.parametrize(
    "kind",
    [
        "file",
        "folder",
        "spelling",
        "unrelated",
        "clean",
        "linked",
        "linked_other",
        "alias_first",
        "alias_retired",
    ],
)
def test_refused_room_move_tracks_only_live_paths(tmp_path: Path, kind: str) -> None:
    root = tmp_path.resolve()
    original, second = root / NOTEBOOK, root / "middle.ipynb"
    _ = original.write_text("saved", encoding="utf-8")
    rooms: dict[str, _Room] = {}
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda room: isinstance(room, _Room) and room.ready,
        lambda _path, _proofs: set(),
        lambda room: room.fingerprint if isinstance(room, _Room) else None,
    )

    async def activate(path: Path, name: str) -> bool:
        rooms[name] = _Room()
        return _open_for_move(authority, rooms[name], name, path, None)

    def retire(name: str) -> None:
        del rooms[ROOM]
        authority.event({"action": "clean", "msg": "Room deleted.", "room": ROOM, "path": name})

    async def exercise() -> None:
        if kind in {"alias_first", "alias_retired"}:
            # Stock Jupyter may open a directory shortcut before the first
            # verified read. The shortcut need not exist when the file moves.
            link = root / "via"
            link.symlink_to(".", target_is_directory=True)
            rooms[ROOM] = _Room()
            entry = "via/" + original.name
            authority.event({"room": ROOM, "action": "load", "path": entry, "msg": _DISK})
            link.unlink()
            if kind == "alias_retired":
                retire(entry)
        else:
            assert await asyncio.create_task(activate(original, ROOM))
            rooms[ROOM].fingerprint = SourceContent(b"unsaved")
            retire(original.name)
            assert not await asyncio.create_task(activate(original, ROOM))
        if kind == "clean":
            retire(original.name)
        _move_refused(authority, original, second, kind)
        final = second.rename(root / "final.ipynb")
        authority.renamed(second.name, final.name)
        target = root / "unrelated.ipynb" if kind in {"unrelated", "linked_other"} else second
        _ = target.write_bytes(final.read_bytes())
        assert not target.samefile(final)
        result = await asyncio.create_task(activate(target, "json:notebook:new"))
        assert result is (kind in {"clean", "unrelated", "linked_other", "alias_retired"})

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


def _open_nested(
    authority: SourceAuthority, room: _Room, name: str, path: Path, root: Path
) -> bool:
    relative = path.relative_to(root).as_posix()
    identity = _read_before_move(authority, path, relative)
    data = {"room": name, "path": relative}
    authority.event({**data, "action": "load", "msg": _DISK})
    room.ready = True
    authority.event({**data, "action": "initialize", "msg": "Room initialized"})
    return authority.proof(name, room, relative, identity) is not None


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("target", ["archive", "second", "third", "unrelated"])
def test_unindexed_parent_move_keeps_the_editors_child_path(
    tmp_path: Path, target: str, *, closed: bool
) -> None:
    root = tmp_path.resolve()
    original = root / "work" / "shortcut" / NOTEBOOK
    original.parent.mkdir(parents=True)
    _ = original.write_bytes(b"saved")
    rooms: dict[str, _Room] = {}
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda room: isinstance(room, _Room) and room.ready,
        lambda _path, _proofs: set(),
        lambda room: room.fingerprint if isinstance(room, _Room) else None,
    )

    async def activate(path: Path, name: str) -> bool:
        rooms[name] = _Room()
        return _open_nested(authority, rooms[name], name, path, root)

    async def exercise() -> None:
        assert await asyncio.create_task(activate(original, ROOM))
        # Jupyter only indexed the child folder and its notebook. Moving
        # the unindexed parent leaves the live loader at its old path.
        backup = (root / "work").rename(root / "backup")
        authority.renamed("work", "backup")
        original.parent.mkdir(parents=True)
        source = backup / "shortcut" / NOTEBOOK
        _ = original.write_bytes(source.read_bytes())
        assert not source.samefile(original)
        archive = original.parent.rename(root / "archive")
        authority.renamed(
            "work/shortcut", "archive", indexed_path=lambda _room: f"work/shortcut/{NOTEBOOK}"
        )
        rooms[ROOM].fingerprint = SourceContent(b"unsaved")
        current = archive
        for new_name in ("second", "third", "current"):
            previous = current.name
            current = current.rename(root / new_name)
            authority.renamed(previous, new_name)
        if closed:
            del rooms[ROOM]
            authority.event(
                {
                    "room": ROOM,
                    "path": f"current/{NOTEBOOK}",
                    "action": "clean",
                    "msg": "Room deleted.",
                }
            )
        copy = root / target / NOTEBOOK
        copy.parent.mkdir()
        _ = copy.write_bytes((current / NOTEBOOK).read_bytes())
        assert not copy.samefile(current / NOTEBOOK)
        result = await asyncio.create_task(activate(copy, "json:notebook:copy"))
        assert result is (target == "unrelated")

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize(
    "target", ["archive/work", "archive/backup/work", "next/work", "next/backup/work", "other"]
)
def test_common_parent_move_retains_both_child_paths(
    tmp_path: Path, target: str, *, closed: bool, restore: bool
) -> None:
    _exercise_parent_moves(tmp_path, target, closed=closed, restore=restore, external=False)


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("target", ["archive/work", "next/work", "stored/work", "other"])
def test_loader_moves_outside_the_original_files_parent(
    tmp_path: Path, target: str, *, closed: bool, restore: bool
) -> None:
    _exercise_parent_moves(tmp_path, target, closed=closed, restore=restore, external=True)


def _exercise_parent_moves(
    tmp_path: Path, target: str, *, closed: bool, restore: bool, external: bool
) -> None:
    root = tmp_path.resolve()
    first = root / "project" / "work" / NOTEBOOK
    first.parent.mkdir(parents=True)
    _ = first.write_bytes(b"saved")
    rooms: dict[str, _Room] = {}
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda room: isinstance(room, _Room) and room.ready,
        lambda _path, _proofs: set(),
        lambda room: room.fingerprint if isinstance(room, _Room) else None,
    )

    async def activate(path: Path, name: str) -> bool:
        rooms[name] = _Room()
        return _open_nested(authority, rooms[name], name, path, root)

    async def exercise() -> None:
        assert await asyncio.create_task(activate(first, ROOM))
        backup = (root if external else root / "project") / "backup"
        backup.mkdir()
        saved = first.parent.rename(backup / "work") / NOTEBOOK
        authority.renamed("project/work", saved.parent.relative_to(root).as_posix())
        if restore:
            first.parent.mkdir()
            _ = first.write_bytes(saved.read_bytes())
            assert not first.samefile(saved)
        else:
            # A missing loader parent must not disable unrelated documents.
            assert not first.parent.exists()
        rooms[ROOM].fingerprint = SourceContent(b"unsaved")

        def loader(_room: object) -> str:
            return f"{parent.name}/work/{NOTEBOOK}"

        # Only a shared ancestor moves both paths. When the original
        # moved outside the project, the loader alone follows these moves.
        parent = root / "project"
        for destination in ("archive", "next", "current"):
            moved = parent.rename(root / destination)
            authority.renamed(parent.name, destination, indexed_path=loader)
            parent = moved
        if external:
            for destination in ("stored", "latest"):
                moved = backup.rename(root / destination)
                authority.renamed(backup.name, destination, indexed_path=loader)
                backup = moved
        else:
            backup = parent / "backup"
        if closed:
            room = rooms.pop(ROOM)
            authority.event(
                {
                    "room": ROOM,
                    "path": loader(room),
                    "action": "clean",
                    "msg": "Room deleted.",
                }
            )
        copy = root / target / NOTEBOOK
        copy.parent.mkdir(parents=True)
        _ = copy.write_bytes((backup / "work" / NOTEBOOK).read_bytes())
        result = await asyncio.create_task(activate(copy, "json:notebook:copy"))
        assert result is (target == "other")

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


@pytest.mark.parametrize(
    ("prefix", "target", "allowed"),
    [
        ("directory", "other", True),
        ("directory", "data/notebooks/day", False),
        ("directory", "archive/work/notebooks/day", False),
        ("dangling", "other", False),
        ("file", "other", False),
    ],
)
def test_missing_loader_suffix_preserves_the_resolved_prefix(
    tmp_path: Path, prefix: str, target: str, *, allowed: bool
) -> None:
    root = tmp_path.resolve()
    project = root / "project"
    suffix = f"notebooks/day/{NOTEBOOK}"
    work = project / "work"
    first = work / suffix
    first.parent.mkdir(parents=True)
    _ = first.write_bytes(b"saved")
    rooms: dict[str, _Room] = {}
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda room: isinstance(room, _Room) and room.ready,
        lambda _path, _proofs: set(),
        lambda room: room.fingerprint if isinstance(room, _Room) else None,
    )

    async def activate(path: Path, name: str) -> bool:
        rooms[name] = _Room()
        return _open_nested(authority, rooms[name], name, path, root)

    async def exercise() -> None:
        assert await asyncio.create_task(activate(first, ROOM))
        _ = work.rename(project / "backup")
        authority.renamed("project/work", "project/backup")
        if prefix == "file":
            _ = work.write_bytes(b"not a directory")
        else:
            if prefix == "directory":
                (root / "data").mkdir()
            work.symlink_to("../data", target_is_directory=True)
        # A missing suffix is expected. A broken link or a file in place
        # of a directory still leaves the history incomplete.
        _ = project.rename(root / "archive")
        authority.renamed("project", "archive", indexed_path=lambda _: f"project/work/{suffix}")
        copy = root / target / NOTEBOOK
        copy.parent.mkdir(parents=True)
        _ = copy.write_bytes((root / "archive" / "backup" / suffix).read_bytes())
        result = await asyncio.create_task(activate(copy, "json:notebook:copy"))
        assert result is allowed

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


@pytest.mark.parametrize("failed", [False, True])
def test_loader_path_lookup_during_an_unrelated_move(fixture: _Fixture, *, failed: bool) -> None:
    seen: list[object] = []

    def indexed(room: object) -> None:
        seen.append(room)
        if failed:
            raise SourceMappingUnavailableError

    async def exercise() -> None:
        fixture.load(fixture.ticket())
        fixture.ready()
        before = fixture.proof()
        assert before is not None
        authority = fixture.authority
        authority.renamed("other", "second", indexed_path=indexed)
        authority.renamed("second", "third", indexed_path=indexed)
        if failed:
            # A failed database lookup invalidates the current evidence.
            # Further moves must leave the failing manager alone.
            assert seen == [fixture.room]
            assert not authority.mapping_available
            assert fixture.proof() is None
            assert before.revoked
            assert before.descriptor is None
        else:
            # An absent path is a normal manager result during cleanup.
            assert seen == [fixture.room, fixture.room]
            assert authority.mapping_available
            assert fixture.proof() is before

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def _move_shortcut_target(docs: Path, kind: str, move: Callable[[Path, Path], None]) -> None:
    # Moving only the real directory does not change the shortcut name
    # kept by the editor's file-ID manager.
    saved = docs.with_name("saved")
    move(docs, saved)
    if kind == "folder_roundtrip":
        move(saved, docs)
    else:
        replacement = docs.with_name("replacement")
        replacement.mkdir()
        _ = (replacement / NOTEBOOK).write_bytes((saved / NOTEBOOK).read_bytes())
        move(replacement, docs)
        assert not (saved / NOTEBOOK).samefile(docs / NOTEBOOK)


@pytest.mark.parametrize(
    "kind", ["folder", "folder_roundtrip", "folder_replaced", "file", "via_folder"]
)
@pytest.mark.parametrize("target", ["intermediate", "resolved", "unrelated"])
def test_reused_shortcut_after_two_moves(tmp_path: Path, kind: str, target: str) -> None:
    root = tmp_path.resolve()
    docs, shortcut = root / "docs", root / "shortcut"
    docs.mkdir()
    shortcut.symlink_to(docs, target_is_directory=True)
    _ = (docs / NOTEBOOK).write_bytes(b"saved")
    rooms: dict[str, _Room] = {}
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda room: isinstance(room, _Room) and room.ready,
        lambda _path, _proofs: set(),
        lambda room: room.fingerprint if isinstance(room, _Room) else None,
    )

    async def activate(path: Path, name: str) -> bool:
        rooms[name] = _Room()
        return _open_nested(authority, rooms[name], name, path, root)

    def move(old: Path, new: Path) -> None:
        _ = old.rename(new)
        authority.renamed(old.relative_to(root).as_posix(), new.relative_to(root).as_posix())

    async def exercise() -> None:
        if kind.startswith("folder"):
            assert not await asyncio.create_task(activate(shortcut / NOTEBOOK, ROOM))
            if kind != "folder":
                _move_shortcut_target(docs, kind, move)
            middle = root / "archive"
            move(shortcut, middle)
            move(middle, root / "current")
            resolved = docs / NOTEBOOK
            move(resolved, root / "final.ipynb")
            middle.mkdir()
            copied = middle / NOTEBOOK
        else:
            assert await asyncio.create_task(activate(docs / NOTEBOOK, ROOM))
            copied = shortcut / "middle.ipynb"
            resolved = docs / copied.name
            move(docs / NOTEBOOK, copied)
            if kind == "via_folder":
                move(shortcut, root / "archive")
                copied = root / "archive" / copied.name
            move(copied, root / "final.ipynb")
            move(copied.parent, root / "old-link")
            copied.parent.mkdir()
        rooms[ROOM].fingerprint = SourceContent(b"unsaved")
        copies = {"intermediate": copied, "resolved": resolved, "unrelated": root / "new.ipynb"}
        path = copies[target]
        final = root / "final.ipynb"
        _ = path.write_bytes(final.read_bytes())
        assert not path.samefile(final)
        result = await asyncio.create_task(activate(path, "json:notebook:copy"))
        assert result is (target == "unrelated")

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


@pytest.mark.parametrize("overflow", [False, True])
def test_refused_room_limit_keeps_unknown_returns_conservative(
    fixture: _Fixture, *, overflow: bool
) -> None:
    async def exercise() -> None:
        for index in range(MAX_ROOM_PROOFS + int(overflow)):
            fixture.authority.event(
                {
                    "room": f"json:notebook:other-{index}",
                    "action": "load",
                    "msg": _DISK,
                    "path": f"other-{index}.ipynb",
                }
            )
        fixture.load(fixture.ticket())
        fixture.ready()
        assert (fixture.proof() is None) is overflow

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def test_unavailable_system_spelling_cannot_silently_forget_a_move(
    fixture: _Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*, insensitive: bool) -> None:
        _ = insensitive
        raise OSError

    monkeypatch.setattr("jupyter_live_mcp.document_provenance._darwin_normalizer", unavailable)

    async def exercise() -> None:
        authority = fixture.authority
        authority.event(
            {"room": "json:notebook:other", "action": "load", "path": "draft.ipynb", "msg": _DISK}
        )
        authority.renamed("draft.ipynb", "\u0378.ipynb")
        authority.event(
            {
                "room": "json:notebook:other",
                "action": "clean",
                "msg": "Room deleted.",
                "path": "\u0378.ipynb",
            }
        )
        fixture.load(fixture.ticket())
        fixture.ready()
        assert (fixture.proof() is None) is (sys.platform == "darwin")

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def _mixed_directory(root: Path, parent: str, alias: str) -> tuple[str, Path]:
    first = root / parent
    try:
        first.mkdir()
    except OSError as exc:
        if sys.platform != "darwin" or exc.errno != errno.EILSEQ:
            raise
        first, alias = root / "\u00e9", "e\u0301"
        first.mkdir()
    if alias == "shortcut/notes":
        (root / "shortcut").symlink_to(".", target_is_directory=True)
    api_name = alias if (root / alias).exists() and (root / alias).samefile(first) else first.name
    original = first / "\u1c89.ipynb"
    try:
        _ = original.write_bytes(b"saved")
    except OSError as exc:
        if sys.platform != "darwin" or exc.errno != errno.EILSEQ:
            raise
        original = first / NOTEBOOK
        _ = original.write_bytes(b"saved")
    return api_name, original


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize(
    ("parent", "alias"),
    [("\u13f0", "\u13f0"), ("\U000105e4", "\U000105da\u0307"), ("notes", "shortcut/notes")],
)
def test_mixed_unicode_directory_move(
    tmp_path: Path, parent: str, alias: str, *, saved: bool
) -> None:
    # A new letter in the filename must not change how its parent is folded.
    root = tmp_path.resolve()
    api_name, original = _mixed_directory(root, parent, alias)
    rooms: dict[str, _Room] = {}
    authority = SourceAuthority(
        root,
        rooms.get,
        lambda room: isinstance(room, _Room) and room.ready,
        lambda _path, _proofs: set(),
        lambda room: room.fingerprint if isinstance(room, _Room) else None,
    )

    async def activate(path: Path, name: str) -> bool:
        rooms[name] = _Room()
        return _open_nested(authority, rooms[name], name, path, root)

    async def exercise() -> None:
        assert await asyncio.create_task(activate(original, ROOM))
        middle = (root / api_name).rename(root / "middle")
        authority.renamed(api_name, middle.name)
        if not saved:
            rooms[ROOM].fingerprint = SourceContent(b"unsaved output")
        final = middle.rename(root / "final")
        authority.renamed(middle.name, final.name)
        closed = final / original.name
        del rooms[ROOM]
        authority.event(
            {
                "room": ROOM,
                "action": "clean",
                "msg": "Room deleted.",
                "path": closed.relative_to(root).as_posix(),
            }
        )
        if saved:
            assert await asyncio.create_task(activate(closed, ROOM))
        else:
            middle.mkdir()
            copy = middle / original.name
            _ = copy.write_bytes(closed.read_bytes())
            assert not copy.samefile(closed)
            assert not await asyncio.create_task(activate(copy, "json:notebook:new"))

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


@pytest.mark.parametrize("kind", ["saved", "changed", "stale_path", "revoked"])
def test_directory_move_requires_the_current_name_and_the_saved_room(
    fixture: _Fixture, kind: str
) -> None:
    authority = fixture.authority

    async def load() -> None:
        fixture.load(fixture.ticket())
        fixture.ready()

    async def return_to(path: Path) -> None:
        ticket = fixture.ticket(path=fixture.alias)
        fixture.read(ticket, path=path)
        ticket.disk_content = SourceContent(b"approved notebook")
        data = {"room": ROOM, "path": fixture.alias}
        authority.event({**data, "action": "load", "msg": _DISK})
        fixture.room.ready = True
        authority.event({**data, "action": "initialize", "msg": "Room initialized"})

    async def exercise() -> None:
        await asyncio.create_task(load())
        assert fixture.proof()
        folder = fixture.root / "work"
        folder.mkdir()
        _ = fixture.path.rename(folder / NOTEBOOK)
        authority.renamed(NOTEBOOK, f"work/{NOTEBOOK}")
        directory = folder.rename(fixture.root / "renamed")
        authority.renamed("/work/", "/renamed/")
        authority.renamed("rename", "unrelated")
        fixture.alias = f"renamed/{NOTEBOOK}"
        if kind == "changed":
            fixture.room.fingerprint = SourceContent(b"only the output changed")
        if kind == "revoked":
            authority.invalidate(ROOM)
        closed = NOTEBOOK if kind == "stale_path" else fixture.alias
        authority.event({"action": "clean", "room": ROOM, "path": closed, "msg": "Room deleted."})
        fixture.room = _Room()
        await asyncio.create_task(return_to(directory / NOTEBOOK))
        assert (fixture.proof() is not None) is (kind == "saved")

    try:
        asyncio.run(exercise())
    finally:
        authority.close()


@pytest.mark.parametrize("notebook", [False, True])
def test_untracked_notebook_descriptor_can_only_veto_a_later_load(
    fixture: _Fixture, monkeypatch: pytest.MonkeyPatch, *, notebook: bool
) -> None:
    async def exercise() -> None:
        with monkeypatch.context() as limit:
            limit.setattr("jupyter_live_mcp.document_provenance.MAX_SOURCE_TASKS", 0)
            if notebook:
                assert fixture.authority.begin(fixture.path.name, None) is None
            with fixture.path.open("rb") as stream:
                fixture.authority.raw_opened(stream.fileno(), untracked_notebook=notebook)
                assert stream.read() == b"original"
        moved = fixture.path.rename(fixture.root / "moved.ipynb")
        fixture.alias = moved.name
        fixture.read(fixture.ticket(path=moved.name), path=moved)
        for action, msg in (("load", _DISK), ("initialize", "Room initialized")):
            fixture.room.ready = action == "initialize"
            fixture.authority.event(
                {"room": ROOM, "action": action, "path": moved.name, "msg": msg}
            )
        assert (fixture.proof() is not None) is not notebook

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


async def _attempt_return(fixture: _Fixture, mode: str) -> None:
    fixture.room = _Room()
    if mode not in {"unbound", "unproved_first", "aborted"}:
        ticket = fixture.ticket()
        fixture.read(ticket)
        if ticket.after_clean is not None:
            ticket.disk_content = SourceContent(b"approved notebook")
    if mode == "store_only":
        fixture.event("load", "Content loaded from the store SQLiteYStore")
    elif mode != "no_load":
        fixture.event("load", _DISK)
    if mode == "changed":
        fixture.room.fingerprint = SourceContent(b"initialization changed the content")
    if mode != "aborted":
        fixture.ready()


@pytest.mark.parametrize(
    "kind",
    [
        "verified",
        "last_unsaved",
        "unproved_first",
        "unbound",
        "aborted",
        "no_load",
        "store_only",
        "changed",
    ],
)
def test_failed_intermediate_room_consumes_prior_evidence(fixture: _Fixture, kind: str) -> None:
    def retire() -> None:
        fixture.event("clean", "Room deleted.")
        fixture.event("clean", "Loader deleted.")

    async def exercise() -> None:
        if kind != "unproved_first":
            await asyncio.create_task(_attempt_return(fixture, "verified"))
            assert fixture.proof() is not None
            retire()
        await asyncio.create_task(_attempt_return(fixture, kind))
        assert (fixture.proof() is not None) is (kind in {"verified", "last_unsaved"})
        if kind != "aborted":
            if kind != "verified":
                fixture.room.fingerprint = SourceContent(
                    b"private browser edit absent from the saved file"
                )
            retire()
        await asyncio.create_task(_attempt_return(fixture, "verified"))
        assert (fixture.proof() is not None) is (kind == "verified")

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


@pytest.mark.parametrize("fresh_matches", [True, False])
def test_server_may_recompute_trust_but_reopened_room_must_match(
    fixture: _Fixture, *, fresh_matches: bool
) -> None:
    async def open_room(content: SourceContent, current: SourceContent) -> None:
        ticket = fixture.ticket()
        fixture.read(ticket)
        ticket.disk_content = content
        fixture.event("load", _DISK)
        fixture.room.fingerprint = current
        fixture.ready()

    async def exercise() -> None:
        saved = SourceContent(b"same saved notebook", (False, False))
        fresh = SourceContent(saved.persisted, (True, True))
        await asyncio.create_task(open_room(saved, saved))
        assert fixture.proof() is not None
        fixture.event("clean", "Room deleted.")
        fixture.room = _Room()
        await asyncio.create_task(open_room(fresh, fresh if fresh_matches else saved))
        assert (fixture.proof() is not None) is fresh_matches

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


async def _repeated_source(fixture: _Fixture, kind: str) -> None:
    fixture.room = _Room()
    ticket = fixture.ticket()
    fixture.read(ticket)
    if kind != "no_digest":
        ticket.disk_content = SourceContent(b"approved notebook")
    if kind == "before":
        fixture.room.fingerprint = SourceContent(b"pre-initialization mismatch")
    fixture.event("load", _STORE)
    fixture.room.fingerprint = SourceContent(b"approved notebook")
    if kind == "after":
        fixture.room.fingerprint = SourceContent(b"different live output")
    if kind == "trust":
        fixture.room.fingerprint = SourceContent(b"approved notebook", (False,))
    if kind == "second_load":
        fixture.event("load", _STORE)
    if kind == "changed_on_open":
        _ = fixture.path.write_text("changed while opening", encoding="utf-8")
    if kind == "wrong_task":

        async def other_task() -> None:
            fixture.ready()

        await asyncio.create_task(other_task())
    else:
        fixture.ready()


@pytest.mark.parametrize(
    "kind",
    [
        "verified",
        "before",
        "after",
        "trust",
        "second_load",
        "changed_on_open",
        "no_digest",
        "late_save",
        "prior_changed",
        "wrong_task",
    ],
)
def test_unchanged_return_requires_a_previously_verified_full_read(
    fixture: _Fixture, kind: str
) -> None:
    async def exercise() -> None:
        await asyncio.create_task(_attempt_return(fixture, "verified"))
        assert fixture.proof() is not None
        fixture.event("clean", "Room deleted.")
        fixture.room = _Room()
        await asyncio.create_task(_reopen(fixture, "verified"))
        assert fixture.proof() is not None
        if kind == "late_save":
            _ = fixture.path.write_text("changed after the last proof", encoding="utf-8")
        if kind == "prior_changed":
            fixture.room.fingerprint = SourceContent(b"approved notebook", (True,))
        fixture.event("clean", "Room deleted.")
        fixture.event("clean", "Loader deleted.")
        await asyncio.create_task(_repeated_source(fixture, kind))
        assert (fixture.proof() is not None) is (kind == "verified")
        if kind == "verified":
            fixture.event("clean", "Room deleted.")
            await asyncio.create_task(_repeated_source(fixture, kind))
            assert fixture.proof() is not None

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def test_same_task_after_ready_cannot_replace_proof(fixture: _Fixture) -> None:
    async def exercise() -> None:
        fixture.load(fixture.ticket())
        fixture.ready()
        assert fixture.proof() is not None
        second = fixture.root / "unrelated.ipynb"
        _ = second.write_text("unrelated", encoding="utf-8")
        ticket = fixture.ticket(path=second.name)
        assert not ticket.eligible
        assert fixture.proof() is None

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


@pytest.mark.parametrize("copied", [False, True])
def test_same_file_competing_or_inherited_task_poison_both(
    fixture: _Fixture, *, copied: bool
) -> None:
    async def exercise() -> None:
        original = fixture.ticket()

        async def compete() -> None:
            challenger = fixture.ticket(original if copied else None)
            fixture.load(challenger)
            fixture.ready()
            assert not challenger.eligible

        await asyncio.create_task(compete())
        assert not original.eligible
        fixture.read(original)
        assert fixture.proof() is None

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def test_actual_initial_aba_cannot_substitute_source(fixture: _Fixture) -> None:
    async def exercise() -> None:
        fd = open_notebook_identity(fixture.root, NOTEBOOK)
        try:
            original = physical_id(os.fstat(fd))
            hidden = fixture.root / "original"
            _ = fixture.path.rename(hidden)
            _ = fixture.path.write_text("temporary replacement", encoding="utf-8")
            ticket = fixture.ticket()
            fixture.read(ticket)
            fixture.path.unlink()
            _ = hidden.rename(fixture.path)
            fixture.event("load", "Content loaded from disk.")
            fixture.ready()
            assert fixture.proof(original) is None
        finally:
            os.close(fd)

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def test_raw_alias_revoke_does_not_require_notebook_extension(fixture: _Fixture) -> None:
    async def exercise() -> None:
        async def load() -> None:
            fixture.load(fixture.ticket())
            fixture.ready()

        await asyncio.create_task(load())
        assert fixture.proof() is not None
        alias = fixture.root / "raw.txt"
        alias.symlink_to(fixture.path.name)
        _ = fixture.authority.raw_read(alias.name)
        assert fixture.proof() is None

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def test_raw_alias_competing_with_pending_source_poison_before_open(fixture: _Fixture) -> None:
    async def exercise() -> None:
        ticket = fixture.ticket()
        alias = fixture.root / "raw.txt"
        alias.symlink_to(fixture.path.name)
        _ = fixture.authority.raw_read(alias.name)
        assert not ticket.eligible
        fixture.load(ticket)
        fixture.ready()
        assert fixture.proof() is None

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def test_full_reload_revoked_before_any_read_or_apply_even_if_cancelled(fixture: _Fixture) -> None:
    async def exercise() -> None:
        async def load() -> None:
            fixture.load(fixture.ticket())
            fixture.ready()

        await asyncio.create_task(load())
        assert fixture.proof() is not None
        admitted = asyncio.Event()

        async def cancelled() -> None:
            _ = fixture.ticket()
            _ = admitted.set()
            _ = await asyncio.Event().wait()

        reloader = asyncio.create_task(cancelled())
        _ = await admitted.wait()
        assert fixture.proof() is None
        _ = reloader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reloader
        assert fixture.proof() is None

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def test_mapping_fault_fences_ready_pending_and_fresh_source_tasks(fixture: _Fixture) -> None:
    async def exercise() -> None:
        async def load() -> None:
            fixture.load(fixture.ticket())
            fixture.ready()

        await asyncio.create_task(load())
        assert fixture.proof() is not None
        assert fixture.authority.mapping_available
        pending_path = fixture.root / "pending.ipynb"
        _ = pending_path.write_text("fixture", encoding="utf-8")
        admitted = asyncio.Event()
        release = asyncio.Event()
        pending: list[SourceTicket] = []

        async def observe() -> None:
            ticket = fixture.ticket(path=pending_path.name)
            fixture.read(ticket, path=pending_path)
            pending.append(ticket)
            admitted.set()
            _ = await release.wait()

        task = asyncio.create_task(observe())
        _ = await admitted.wait()
        ticket = pending[0]
        descriptor = ticket.descriptor
        assert ticket.eligible
        assert descriptor is not None
        try:
            fixture.authority.mapping_unavailable()
            assert not fixture.authority.mapping_available
            assert fixture.proof() is None
            assert not ticket.eligible
            assert ticket.descriptor is None
            with pytest.raises(OSError, match="Bad file descriptor"):
                _ = os.fstat(descriptor)

            async def fresh(path: str) -> SourceTicket | None:
                return fixture.authority.begin(path, ticket)

            fresh_results = await asyncio.gather(fresh("one.ipynb"), fresh("two.ipynb"))
            assert fresh_results == [None, None]
            fixture.authority.mapping_unavailable()
            assert not fixture.authority.mapping_available
        finally:
            release.set()
            await task

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


def test_pending_tasks_are_bounded_and_cleanup_closes_actual_descriptors(fixture: _Fixture) -> None:
    async def exercise() -> None:
        release = asyncio.Event()
        observed: list[SourceTicket | None] = []

        async def get(path: str) -> None:
            ticket = fixture.authority.begin(path, None)
            observed.append(ticket)
            if ticket is not None:
                fixture.read(ticket, path=fixture.root / path)
            _ = await release.wait()

        for index in range(MAX_SOURCE_TASKS + 4):
            _ = (fixture.root / f"{index}.ipynb").write_text("fixture", encoding="utf-8")
        tasks = [asyncio.create_task(get(f"{i}.ipynb")) for i in range(MAX_SOURCE_TASKS + 4)]
        await asyncio.sleep(0)
        accepted = [ticket for ticket in observed if ticket is not None]
        assert len(accepted) == MAX_SOURCE_TASKS
        descriptors = [ticket.descriptor for ticket in accepted]
        assert all(fd is not None for fd in descriptors)
        _ = release.set()
        _ = await asyncio.gather(*tasks)
        await asyncio.sleep(0)
        assert not fixture.authority._registered  # pyright: ignore[reportPrivateUsage]
        for fd in descriptors:
            assert fd is not None
            with pytest.raises(OSError, match="Bad file descriptor"):
                _ = os.fstat(fd)

    try:
        asyncio.run(exercise())
    finally:
        fixture.authority.close()


_OWNER_PROBE = """
import json,os,sys
from pathlib import Path
from jupyter_live_mcp.document_provenance import owner_lock_held
path=Path(sys.argv[1]);fd=os.open(path, os.O_RDONLY|os.O_NOFOLLOW)
try:
    data=os.read(fd,129)
    print(json.dumps(owner_lock_held(fd,data)))
finally:os.close(fd)
"""
_OWNER_CHILD = """
import sys,os
from pathlib import Path
from jupyter_live_mcp.document_profile import new_document_owner
from jupyter_live_mcp.document_provenance import owner_lock_offset
from fcntl import lockf, LOCK_EX, LOCK_NB
path=Path(sys.argv[1]);mode=sys.argv[2]
if mode=='owner':
    owner=new_document_owner(path)
else:
    fd=os.open(path/'document-owner',os.O_RDWR|os.O_NOFOLLOW)
    secret=os.pread(fd,129,0).decode().partition(':')[2]
    if mode=='whole':lockf(fd,LOCK_EX|LOCK_NB)
    else:lockf(fd,LOCK_EX|LOCK_NB,1,owner_lock_offset(secret),os.SEEK_SET)
print('ready',flush=True)
sys.stdin.read()
"""


def _owner_probe(path: Path) -> bool:
    # diff-guard-ok: exact isolated read-only child lock probe, never expose the capability.
    value = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", _OWNER_PROBE, str(path)],
        capture_output=True,
        check=True,
        timeout=10,
    )
    return json.loads(value.stdout) is True


def test_owner_lock_crash_releases_and_unrelated_holders_cannot_substitute(tmp_path: Path) -> None:
    path = tmp_path / "document-owner"
    for mode in ("owner", "whole", "exact_foreign_pid"):
        # diff-guard-ok: test-only known child PID and private temporary path; no external process.
        with subprocess.Popen(  # noqa: S603
            [sys.executable, "-I", "-c", _OWNER_CHILD, str(tmp_path), mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as child:
            try:
                assert child.stdout is not None
                assert select.select([child.stdout], [], [], 10)[0]
                assert child.stdout.readline() == b"ready\n"
                assert _owner_probe(path) is (mode == "owner")
            finally:
                child.kill()
                _ = child.wait(timeout=10)
        assert path.exists()
        assert not _owner_probe(path)


def test_owner_rotation_changes_exact_inode_and_revoke_releases(tmp_path: Path) -> None:
    first = new_document_owner(tmp_path)
    original = (tmp_path / "document-owner").stat().st_ino
    try:
        assert _owner_probe(tmp_path / "document-owner")
        second = new_document_owner(tmp_path, prior=first)
        first.close()
        try:
            assert (tmp_path / "document-owner").stat().st_ino != original
            assert second.capability != first.capability
            assert _owner_probe(tmp_path / "document-owner")
        finally:
            revoke_document_owner(tmp_path, second)
        assert not (tmp_path / "document-owner").exists()
    finally:
        first.close()


def test_owner_path_replacement_never_unlinks_foreign_or_retains_our_lock(tmp_path: Path) -> None:
    owner = new_document_owner(tmp_path)
    path = tmp_path / "document-owner"
    moved = tmp_path / "former-owner"
    assert _owner_probe(path)
    _ = path.rename(moved)
    _ = path.write_text("unrelated replacement", encoding="utf-8")
    with pytest.raises(SessionRuntimeError, match="Managed document owner capability"):
        revoke_document_owner(tmp_path, owner)
    assert owner.descriptor is None
    assert path.read_text(encoding="utf-8") == "unrelated replacement"
    assert not _owner_probe(moved)


_LEASE_PROBE = """
import json,os,sys
from pathlib import Path
from jupyter_live_mcp.document_provenance import owner_lock_held,owner_record,lease_lock_held
root=Path(sys.argv[1]);owner=os.open(root/'document-owner',os.O_RDONLY|os.O_NOFOLLOW)
lease=os.open(root/'controller-lock.sqlite',os.O_RDONLY|os.O_NOFOLLOW)
try:
 data=os.read(owner,129);pid,_=owner_record(data)
 print(json.dumps({'owner':owner_lock_held(owner,data),'selected_lease':lease_lock_held(lease,pid),
                   'lease_file_size':os.fstat(lease).st_size}))
finally:
 os.close(owner);os.close(lease)
"""
_LEASE_COMPETITOR = """
import sys
from pathlib import Path
from jupyter_live_mcp.session_registry import SessionLease
held=SessionLease.acquire(Path(sys.argv[1]));held.close()
print('actual other lease acquired')
"""


def _lease_probe(state: Path) -> dict[str, object]:
    # diff-guard-ok: fixed subprocess read-only F_GETLK, no controller probe.
    observed = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", _LEASE_PROBE, str(state)],
        capture_output=True,
        check=True,
        timeout=10,
    )
    return cast("dict[str, object]", json.loads(observed.stdout))


def test_actual_sqlite_lease_loss_cannot_be_hidden_by_live_owner_record(tmp_path: Path) -> None:
    lease = SessionLease.acquire(tmp_path)
    owner = new_document_owner(tmp_path)
    try:
        before = _lease_probe(tmp_path)
        assert before["owner"] is True
        assert before["selected_lease"] is True
        assert before["lease_file_size"] == (tmp_path / "controller-lock.sqlite").stat().st_size
        # Actual POSIX same-process descriptor close breaks SQLite's record
        # lock without changing the distinct owner capability. Test only.
        fd = os.open(tmp_path / "controller-lock.sqlite", os.O_RDONLY | os.O_NOFOLLOW)
        os.close(fd)
        after = _lease_probe(tmp_path)
        assert after["owner"] is True
        assert after["selected_lease"] is False
        assert after["lease_file_size"] == before["lease_file_size"]
        # diff-guard-ok: actual isolated second lease ownership falsifier.
        competitor = subprocess.run(  # noqa: S603
            [sys.executable, "-I", "-c", _LEASE_COMPETITOR, str(tmp_path)],
            capture_output=True,
            check=True,
            timeout=10,
        )
        assert b"actual other lease acquired" in competitor.stdout
    finally:
        revoke_document_owner(tmp_path, owner)
        lease.close()


def test_stale_private_record_adoption_and_active_inode_open_is_refused(tmp_path: Path) -> None:
    first = new_document_owner(tmp_path)
    try:
        with pytest.raises(SessionRuntimeError, match="active document owner"):
            _ = new_document_owner(tmp_path)
        assert _owner_probe(tmp_path / "document-owner")
    finally:
        first.close()
    assert not _owner_probe(tmp_path / "document-owner")
    second = new_document_owner(tmp_path)
    try:
        assert second.capability != first.capability
        assert _owner_probe(tmp_path / "document-owner")
    finally:
        revoke_document_owner(tmp_path, second)
