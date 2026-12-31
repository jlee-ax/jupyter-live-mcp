# Copyright (c) 2026 jlee-ax
"""At-most-once local admission and optional result retention for notebook tools."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal, cast

import anyio
from anyio.to_thread import run_sync
from mcp.types import CallToolResult, Tool
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from jupyter_live_mcp.execution_ledger import (
    MAX_CODE_BYTES,
    MAX_OPERATIONS,
    MAX_OUTPUT_BYTES,
    PrivateReceiptStore,
    canonical,
    canonical_id,
)
from jupyter_live_mcp.runtime_models import SessionRuntimeError

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Awaitable, Callable

    from jupyter_live_mcp.runtime import SessionManager
    from jupyter_live_mcp.runtime_models import SessionInfo


def with_operation_id(tool: Tool) -> Tool:
    """Extend the public schema only. Keep the child tool and arguments intact."""
    if os.name != "posix":
        return tool
    schema = tool.inputSchema.copy()
    props = cast("dict[str, object]", schema.get("properties", {}))
    if "operation_id" in props:
        message = "The child tool already defines the reserved operation identifier."
        raise SessionRuntimeError(message)
    schema["properties"] = {
        **props,
        "operation_id": {
            "type": "string",
            "pattern": "^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$",
            "description": (
                "Optional unique UUID. Save this call and its bounded result privately. "
                "Recover only that original response, even if notebook data changed. "
                "Use a fresh ID for a new request. Never retry an uncertain operation."
            ),
        },
    }
    return tool.model_copy(update={"inputSchema": schema})


class ToolSummary(BaseModel):
    """Last committed evidence. Even an error may have side effects."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)
    operation_id: str
    tool: str
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    state: Literal["RUNNING", "RETURNED", "ERROR", "UNKNOWN"]
    output_omitted: bool


class ToolRecord(ToolSummary):
    """One receipt, including the bounded original MCP response if retained."""

    response: CallToolResult | None


def _intent(op: str, name: str, args: dict[str, JsonValue], info: SessionInfo) -> ToolSummary:
    try:
        data = canonical([name, args])
    except (ValueError, RecursionError):
        message = "Invalid notebook operation arguments."
        raise SessionRuntimeError(message) from None
    if len(data) > MAX_CODE_BYTES or not info.kernel_generation or not info.environment_fingerprint:
        message = "Oversized operation or unverified session."
        raise SessionRuntimeError(message)
    identity = canonical(
        ["notebook-v1", op, info.model_dump(mode="json"), hashlib.sha256(data).hexdigest()]
    )
    return ToolSummary(
        operation_id=canonical_id(op),
        tool=name,
        request_sha256=hashlib.sha256(identity).hexdigest(),
        state="RUNNING",
        output_omitted=False,
    )


class ToolJournal(PrivateReceiptStore):
    """Separate schema and capacity. A tool result is never a queue UID."""

    filename: ClassVar[str] = "notebook-operations.sqlite"
    ddl: ClassVar[str] = (
        "CREATE TABLE op (id TEXT PRIMARY KEY,tool TEXT NOT NULL,digest TEXT NOT NULL,"
        "state TEXT NOT NULL CHECK(state IN ('RUNNING','RETURNED','ERROR','UNKNOWN')),"
        "omitted INTEGER NOT NULL CHECK(omitted IN (0,1)),response BLOB,output_digest TEXT)"
    )
    indexes: ClassVar[int] = 1

    @staticmethod
    def _summary(row: tuple[str, str, str, str, int]) -> ToolSummary:
        return ToolSummary.model_validate(
            {
                "operation_id": canonical_id(row[0]),
                "tool": row[1],
                "request_sha256": row[2],
                "state": row[3],
                "output_omitted": bool(row[4]),
            }
        )

    @classmethod
    def _read(cls, db: sqlite3.Connection, op: str) -> ToolRecord:
        row = cast(
            "tuple[str,str,str,str,int,bytes | None,str | None] | None",
            db.execute(
                "SELECT id,tool,digest,state,omitted,response,output_digest FROM op WHERE id=?",
                (canonical_id(op),),
            ).fetchone(),
        )
        if row is None:
            message = "No such notebook operation in this session."
            raise SessionRuntimeError(message)
        summary = cls._summary(row[:5])
        data, digest = row[5:]
        response = None
        terminal = summary.state in {"RETURNED", "ERROR"}
        if data is not None:
            if (
                type(cast("object", data)) is not bytes
                or len(data) > MAX_OUTPUT_BYTES
                or hashlib.sha256(data).hexdigest() != digest
            ):
                message = "Stored notebook output is damaged."
                raise SessionRuntimeError(message)
            response = CallToolResult.model_validate_json(data)
        if (
            (data is None) != (digest is None)
            or (response is not None) != (terminal and not summary.output_omitted)
            or (response is not None and bool(response.isError) != (summary.state == "ERROR"))
        ):
            message = "Inconsistent notebook operation evidence."
            raise SessionRuntimeError(message)
        return ToolRecord.model_validate({**summary.model_dump(), "response": response})

    def read(self, op: str) -> ToolRecord:
        """Read without acquiring ownership, making requests or consuming output."""
        with self._connection(writable=False) as db:
            return self._read(db, op)

    def summaries(self) -> list[ToolSummary]:
        """List bounded state without loading any output."""
        if not self.path.exists():
            return []
        with self._connection(writable=False) as db:
            rows = cast(
                "list[tuple[str,str,str,str,int]]",
                db.execute(
                    "SELECT id,tool,digest,state,omitted FROM op ORDER BY rowid DESC LIMIT ?",
                    (MAX_OPERATIONS,),
                ).fetchall(),
            )
            return [self._summary(row) for row in rows]

    def recover(self) -> None:
        """Only a fresh exclusive owner can settle an interrupted prior controller."""
        if not self.path.exists():
            return
        with self._connection(writable=True) as db, self._transaction(db):
            _ = db.execute("UPDATE op SET state='UNKNOWN' WHERE state='RUNNING'")

    def claim(self, intent: ToolSummary) -> ToolRecord | None:
        """Commit a single claim or return the original evidence, never reclaim it."""
        with self._connection(writable=True) as db, self._transaction(db):
            op = intent.operation_id
            if db.execute("SELECT 1 FROM op WHERE id=?", (op,)).fetchone() is not None:
                prior = self._read(db, op)
                if prior.request_sha256 != intent.request_sha256 or prior.tool != intent.tool:
                    message = "Operation ID already used with different arguments or provenance."
                    raise SessionRuntimeError(message)
                return prior
            count = cast("tuple[int]", db.execute("SELECT count(*) FROM op").fetchone())[0]
            if count >= MAX_OPERATIONS:
                message = "Notebook operation storage is full. No new request was sent."
                raise SessionRuntimeError(message)
            _ = db.execute(
                "INSERT INTO op (id,tool,digest,state,omitted) VALUES(?,?,?,'RUNNING',0)",
                (op, intent.tool, intent.request_sha256),
            )
            return None

    def finish(self, intent: ToolSummary, response: CallToolResult | None, token: str) -> None:
        """Store one confirmed response, or fence any unresolved outcome."""
        state = "UNKNOWN"
        data = None
        if response is not None:
            state = "ERROR" if response.isError else "RETURNED"
            try:
                encoded = response.model_dump_json(by_alias=True, exclude_none=True).encode()
                if len(encoded) <= MAX_OUTPUT_BYTES and token and token.encode() not in encoded:
                    data = encoded
            except (ValueError, RecursionError):
                data = None
        digest = hashlib.sha256(data).hexdigest() if data is not None else None
        with self._connection(writable=True) as db, self._transaction(db):
            updated = db.execute(
                (
                    "UPDATE op SET state=?,omitted=?,response=?,output_digest=? "
                    "WHERE id=? AND digest=? AND state='RUNNING'"
                ),
                (
                    state,
                    int(response is not None and data is None),
                    data,
                    digest,
                    intent.operation_id,
                    intent.request_sha256,
                ),
            )
            if updated.rowcount != 1:
                message = "Operation claim changed. No call was replayed."
                raise SessionRuntimeError(message)


async def recorded_call(
    runtime: SessionManager,
    dispatch: Callable[[str, dict[str, JsonValue]], Awaitable[CallToolResult]],
    name: str,
    args: dict[str, JsonValue],
    report_write_failure: Callable[[], None],
) -> CallToolResult:
    """Run once inside the controller lock and current exclusive session lease."""
    forwarded = args.copy()
    op = forwarded.pop("operation_id")
    if not isinstance(op, str):
        message = "Use a canonical operation UUID."
        raise SessionRuntimeError(message)
    info = await runtime.tracked_context()
    intent = _intent(op, name, forwarded, info)
    journal = ToolJournal(Path(info.state_dir))
    prior = await run_sync(journal.claim, intent)
    if prior is not None:
        if prior.response is None:
            message = f"Operation state is {prior.state}. No result retained. Nothing was replayed."
            raise SessionRuntimeError(message)
        return prior.response
    response = None
    try:
        if await runtime.tracked_context() != info:
            message = "Session changed before dispatch."
            raise SessionRuntimeError(message)
        response = await dispatch(name, forwarded)
        return response
    finally:
        with anyio.CancelScope(shield=True):
            try:
                await run_sync(journal.finish, intent, response, runtime.token)
            except (OSError, SessionRuntimeError, ValidationError):
                # Preserve the actual return, exception or cancellation. The
                # claim is never removed, even if COMMIT succeeded then raised.
                report_write_failure()
