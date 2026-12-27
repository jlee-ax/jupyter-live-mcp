# Copyright (c) 2026 jlee-ax
"""Daemon-owned verified Jupyter sessions with connection-local notebook workers."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Final, Literal, cast

import anyio
from mcp.types import CallToolResult  # noqa: TC002 - Pydantic resolves this model at runtime
from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import override

from jupyter_live_mcp.execution_ledger import (
    MAX_CODE_BYTES,
    MAX_OPERATIONS,
    canonical,
    canonical_id,
)
from jupyter_live_mcp.runtime import SessionManager
from jupyter_live_mcp.runtime_models import SessionRuntimeError
from jupyter_live_mcp.tool_journal import ToolJournal, ToolSummary
from jupyter_live_mcp.tool_models import AttachInput, StartInput, TrackedSubmitInput

if TYPE_CHECKING:
    import sqlite3

    from jupyter_live_mcp.backend import BackendConnection
    from jupyter_live_mcp.runtime_models import SessionInfo

_MAX_WARM: Final = 16


@dataclass(eq=False)
class Session:
    """One lease and generation, with separate admission and backend retirement locks."""

    runtime: SessionManager = field(default_factory=SessionManager)
    admission: anyio.Lock = field(default_factory=anyio.Lock)
    turn: anyio.Lock = field(default_factory=anyio.Lock)
    owner: anyio.Lock = field(default_factory=anyio.Lock)
    clients: int = 0
    idle: float = 0.0


class SessionPool:
    """Registry local to the authenticated daemon loop. Never serialize unrelated sessions."""

    def __init__(self) -> None:
        """Keep the saved state directory as the sole lookup key."""
        self._sessions: dict[str, Session] = {}

    def select(self, request: StartInput, state: SessionManager, cwd: Path) -> Session:
        """Find a possible owner. Membership still requires live verification under the lock."""
        if not isinstance(request, AttachInput):
            return Session()
        path = state.receipt_state(cwd / Path(request.state_dir).expanduser())
        return self._sessions.setdefault(str(path), Session())

    def contains(self, session: Session, path: str, cwd: Path, state: SessionManager) -> bool:
        """Detect a previous owner retiring while another client was waiting."""
        candidate = state.receipt_state(cwd / Path(path).expanduser())
        return self._sessions.get(str(candidate)) is session

    def publish(self, path: str, session: Session) -> None:
        """Publish a fully verified owner before exposing any host tools."""
        self._sessions[path] = session
        session.clients += 1

    async def release(self, session: Session, *, disconnected: bool) -> None:
        """Keep an idle lease briefly across EOF. Explicit final detach releases it immediately."""
        if session.clients:
            return
        if disconnected and session.runtime.info and len(self._sessions) <= _MAX_WARM:
            session.idle = anyio.current_time()
            return
        self._sessions = {p: s for p, s in self._sessions.items() if s is not session}
        await session.runtime.detach()

    async def expire(self, seconds: float) -> None:
        """Return idle leases without stopping any independently preserved Jupyter server."""
        for session in tuple(self._sessions.values()):
            if session.clients:
                continue
            try:
                session.turn.acquire_nowait()
            except anyio.WouldBlock:
                continue
            try:
                if not session.clients and anyio.current_time() - session.idle >= seconds:
                    await self.release(session, disconnected=False)
            finally:
                session.turn.release()


class QueuedOperation(BaseModel):
    """Private durable order and last confirmed disposition, never the submitted source."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)
    operation_id: str
    sequence: int = Field(gt=0)
    state: Literal["WAITING", "PAUSED", "CANCELLED", "RUNNING", "RETURNED", "ERROR", "UNKNOWN"]
    output_omitted: bool
    response: CallToolResult | None = None


class QueuedJournal(ToolJournal):
    """Separate namespace, same private storage and bounded response contract as notebook calls."""

    filename: ClassVar[str] = "queued-executions.sqlite"
    ddl: ClassVar[str] = (
        "CREATE TABLE op (id TEXT PRIMARY KEY,tool TEXT NOT NULL,digest TEXT NOT NULL,"
        "state TEXT NOT NULL CHECK(state IN "
        "('WAITING','PAUSED','CANCELLED','RUNNING','RETURNED','ERROR','UNKNOWN')),"
        "omitted INTEGER NOT NULL CHECK(omitted IN (0,1)),response BLOB,output_digest TEXT)"
    )

    @staticmethod
    def _entry(row: tuple[str, int, str, int]) -> QueuedOperation:
        return QueuedOperation.model_validate(
            {
                "operation_id": canonical_id(row[0]),
                "sequence": row[1],
                "state": row[2],
                "output_omitted": bool(row[3]),
            }
        )

    @classmethod
    def _item(cls, db: sqlite3.Connection, op: str) -> QueuedOperation:
        row = cast(
            "tuple[str, int, str, int] | None",
            db.execute(
                "SELECT id,rowid,state,omitted FROM op WHERE id=?", (canonical_id(op),)
            ).fetchone(),
        )
        if row is None:
            message = "No such queued execution in this session."
            raise SessionRuntimeError(message)
        item = cls._entry(row)
        if item.state in {"WAITING", "PAUSED", "CANCELLED"}:
            return item
        record = cls._read(db, op)
        return item.model_copy(update={"response": record.response})

    def lookup(self, op: str) -> QueuedOperation:
        """Return the committed response without contacting a running kernel."""
        with self._connection(writable=False) as db:
            # State and response must refer to one snapshot even during completion.
            _ = db.execute("BEGIN")
            return self._item(db, op)

    def ordered(self) -> list[QueuedOperation]:
        """List requests in their original durable order, without outputs."""
        if not self.path.exists():
            return []
        with self._connection(writable=False) as db:
            rows = cast(
                "list[tuple[str,int,str,int]]",
                db.execute(
                    "SELECT id,rowid,state,omitted FROM op ORDER BY rowid LIMIT ?",
                    (MAX_OPERATIONS,),
                ).fetchall(),
            )
            return [self._entry(row) for row in rows]

    @override
    def recover(self) -> None:
        """Only a newly leased owner may mark prior dispatches unknown and waiters paused."""
        if not self.path.exists():
            return
        with self._connection(writable=True) as db, self._transaction(db):
            _ = db.execute("UPDATE op SET state='UNKNOWN' WHERE state='RUNNING'")
            _ = db.execute("UPDATE op SET state='PAUSED' WHERE state='WAITING'")

    def enqueue(self, intent: ToolSummary) -> tuple[QueuedOperation, bool]:
        """Resume only an exact unsent request. Never reset sent, completed or cancelled IDs."""
        op = intent.operation_id
        with self._connection(writable=True) as db, self._transaction(db):
            row = cast(
                "tuple[str,str,int] | None",
                db.execute("SELECT digest,state,rowid FROM op WHERE id=?", (op,)).fetchone(),
            )
            if row is not None:
                if row[0] != intent.request_sha256:
                    message = "Queue ID already used with different source or session provenance."
                    raise SessionRuntimeError(message)
                if row[1] != "PAUSED":
                    return self._item(db, op), False
            elif (
                cast("tuple[int]", db.execute("SELECT count(*) FROM op").fetchone())[0]
                >= MAX_OPERATIONS
            ):
                message = "Queued execution storage is full. No new request was sent."
                raise SessionRuntimeError(message)
            if (
                db.execute(
                    "SELECT 1 FROM op WHERE state='PAUSED' AND rowid < ? LIMIT 1",
                    (row[2] if row is not None else MAX_OPERATIONS + 1,),
                ).fetchone()
                is not None
            ):
                message = "Resume or cancel the earliest paused request first."
                raise SessionRuntimeError(message)
            if row is None:
                _ = db.execute(
                    "INSERT INTO op (id,tool,digest,state,omitted) VALUES(?,?,?,'WAITING',0)",
                    (op, intent.tool, intent.request_sha256),
                )
            else:
                _ = db.execute("UPDATE op SET state='WAITING' WHERE id=?", (op,))
            return self._item(db, op), True

    def cancel(self, op: str) -> QueuedOperation:
        """Cancel only known unsent work. Never interrupt a running kernel."""
        with self._connection(writable=True) as db, self._transaction(db):
            _ = db.execute(
                "UPDATE op SET state='CANCELLED' WHERE id=? AND state IN ('WAITING','PAUSED')",
                (canonical_id(op),),
            )
            return self._item(db, op)

    def pause(self, op: str) -> None:
        """Allow the exact same input to resume an unclaimed waiter."""
        with self._connection(writable=True) as db, self._transaction(db):
            _ = db.execute("UPDATE op SET state='PAUSED' WHERE id=? AND state='WAITING'", (op,))

    def begin(self, intent: ToolSummary) -> bool:
        """Commit the one-way dispatch boundary before contacting the backend."""
        with self._connection(writable=True) as db, self._transaction(db):
            return (
                db.execute(
                    """UPDATE op SET state='RUNNING' WHERE id=? AND digest=? AND state='WAITING'
                    AND NOT EXISTS (SELECT 1 FROM op earlier WHERE earlier.rowid < op.rowid
                    AND earlier.state IN ('WAITING','PAUSED'))""",
                    (intent.operation_id, intent.request_sha256),
                ).rowcount
                == 1
            )


@dataclass(frozen=True, repr=False)
class Submission:
    """Keep source in RAM only, bound to one host transport and one verified session."""

    request: TrackedSubmitInput
    intent: ToolSummary
    journal: QueuedJournal
    info: SessionInfo
    backend: BackendConnection
    epoch: int

    @classmethod
    def prepare(
        cls, request: TrackedSubmitInput, info: SessionInfo, backend: BackendConnection
    ) -> Submission:
        """Use the notebook request bound and full session provenance in a distinct namespace."""
        data = canonical(["queue-v1", request.code])
        if (
            len(data) > MAX_CODE_BYTES
            or not info.kernel_generation
            or not info.environment_fingerprint
        ):
            message = "Oversized queued request or unverified session."
            raise SessionRuntimeError(message)
        digest = hashlib.sha256(
            canonical(
                [
                    request.operation_id,
                    info.model_dump(mode="json"),
                    hashlib.sha256(data).hexdigest(),
                ]
            )
        ).hexdigest()
        intent = ToolSummary(
            operation_id=canonical_id(request.operation_id),
            tool="execute_code",
            request_sha256=digest,
            state="RUNNING",
            output_omitted=False,
        )
        return cls(
            request, intent, QueuedJournal(Path(info.state_dir)), info, backend, backend.epoch
        )
