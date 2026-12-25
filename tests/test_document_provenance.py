# Copyright (c) 2026 jlee-ax
"""Actual physical source descriptors and process scope, independent of Jupyter."""

from __future__ import annotations

import asyncio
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
    MAX_SOURCE_TASKS,
    SourceAuthority,
    open_notebook_identity,
    owner_lock_format,
    physical_id,
)
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.session_registry import SessionLease

if TYPE_CHECKING:
    from pathlib import Path

    from jupyter_live_mcp.document_provenance import SourceTicket

pytestmark = pytest.mark.skipif(
    owner_lock_format() is None, reason="Known POSIX 64-bit source profile"
)
ROOM = "json:notebook:fixture"
NOTEBOOK = "analysis.ipynb"


class _Room:
    ready: bool = False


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

    def proof(self, identity: tuple[int, int] | None = None) -> object | None:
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
