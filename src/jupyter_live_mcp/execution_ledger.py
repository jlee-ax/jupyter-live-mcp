# Copyright (c) 2026 jlee-ax
"""Private, bounded execution receipts. A claim is durable before any POST."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import stat
import sys
import tempfile
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from jupyter_live_mcp.runtime_models import SessionRuntimeError

if TYPE_CHECKING:
    from collections.abc import Generator

    from jupyter_live_mcp.runtime_models import SessionInfo

MAX_CODE_BYTES: Final = 256 * 1024
MAX_OUTPUT_BYTES: Final = 256 * 1024
MAX_OPERATIONS: Final = 256
MAX_DB_BYTES: Final = 96 * 1024 * 1024
LEDGER_NAME: Final = "tracked-executions.sqlite"
_SCHEMA: Final = (
    "CREATE TABLE op (id TEXT PRIMARY KEY,digest TEXT NOT NULL,source_sha TEXT NOT NULL,"
    "kernel TEXT NOT NULL,generation TEXT NOT NULL,environment TEXT NOT NULL,scope TEXT NOT NULL,"
    "state TEXT NOT NULL CHECK(state IN ('DISPATCHING','SUBMITTED',"
    "'RECONCILING','NEEDS_INPUT','OBSERVED','UNKNOWN')),claim TEXT,uid TEXT UNIQUE,"
    "reason TEXT,receipt TEXT,terminal_status TEXT)"
)
_COLUMNS: Final = (
    "id",
    "digest",
    "source_sha",
    "kernel",
    "generation",
    "environment",
    "scope",
    "state",
    "claim",
    "uid",
    "reason",
    "receipt",
    "terminal_status",
)
State = Literal["DISPATCHING", "SUBMITTED", "RECONCILING", "NEEDS_INPUT", "OBSERVED", "UNKNOWN"]
TerminalStatus = Literal["ok", "error", "aborted"]


def canonical(value: object) -> bytes:
    """Stable strict UTF-8 JSON for hashes and bounded output storage."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def canonical_id(value: str) -> str:
    """Reject noncanonical and ambiguous operation/request identifiers."""
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except (ValueError, AttributeError):
        pass
    message = "Use a canonical UUID for the execution identifier."
    raise SessionRuntimeError(message)


class ExecutionIntent(BaseModel):
    """An immutable local request identity; never stores full source code."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_sha: str = Field(pattern=r"^[a-f0-9]{64}$")
    kernel: str = Field(pattern=r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")
    generation: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    environment: str = Field(pattern=r"^[a-f0-9]{64}$")
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")

    @classmethod
    def create(cls, op: str, code: str, info: SessionInfo, scope: str) -> ExecutionIntent:
        """Hash the exact source bytes and selected kernel/environment identity."""
        try:
            raw = code.encode("utf-8")
        except UnicodeError:
            message = "Tracked source is not valid UTF-8."
            raise SessionRuntimeError(message) from None
        if not 0 < len(raw) <= MAX_CODE_BYTES:
            message = "Tracked source is empty or exceeds the supported byte limit."
            raise SessionRuntimeError(message)
        source = hashlib.sha256(raw).hexdigest()
        kernel, generation, environment = (
            info.kernel_id,
            info.kernel_generation,
            info.environment_fingerprint,
        )
        if generation is None or environment is None:
            message = "The selected runtime has no verified execution provenance."
            raise SessionRuntimeError(message)
        identity: dict[str, JsonValue] = {
            "mode": "tracked-snippet-v1",
            "id": canonical_id(op),
            "source_sha": source,
            "kernel": canonical_id(kernel),
            "generation": generation,
            "environment": environment,
            "scope": scope,
        }
        return cls(
            id=op,
            digest=hashlib.sha256(canonical(identity)).hexdigest(),
            source_sha=source,
            kernel=kernel,
            generation=generation,
            environment=environment,
            scope=scope,
        )


class TerminalReceipt(BaseModel):
    """Observed upstream terminal evidence, not an exactly-once guarantee."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid", strict=True)
    status: TerminalStatus
    kind: Literal["kernel_reply", "upstream_error"]
    output_bytes: int | None = Field(ge=0, le=2 * 1024 * 1024)
    output_sha256: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    outputs: list[dict[str, JsonValue]] | None
    storage_truncated: bool
    arbitrary_output_completeness_proven: Literal[False] = False

    @model_validator(mode="after")
    def coherent(self) -> TerminalReceipt:
        """Check retained output metadata without claiming arbitrary output completeness."""
        if self.kind == "upstream_error":
            if (
                self.status != "error"
                or self.outputs is not None
                or self.output_bytes is not None
                or self.output_sha256 is not None
                or self.storage_truncated
            ):
                message = "Inconsistent upstream error receipt."
                raise ValueError(message)
            return self
        if self.output_bytes is None or self.output_sha256 is None:
            message = "Missing output identity."
            raise ValueError(message)
        if self.storage_truncated:
            if self.output_bytes <= MAX_OUTPUT_BYTES or self.outputs is not None:
                message = "Inconsistent truncated receipt."
                raise ValueError(message)
        else:
            if self.outputs is None:
                message = "Missing retained output."
                raise ValueError(message)
            raw = canonical(self.outputs)
            if (
                len(raw) != self.output_bytes
                or len(raw) > MAX_OUTPUT_BYTES
                or hashlib.sha256(raw).hexdigest() != self.output_sha256
            ):
                message = "Retained output identity differs."
                raise ValueError(message)
        return self

    @classmethod
    def build(
        cls, status: TerminalStatus, outputs: list[dict[str, JsonValue]] | None
    ) -> TerminalReceipt:
        """Bound local output retention; absent upstream output stays absent."""
        try:
            raw = None if outputs is None else canonical(outputs)
        except (ValueError, UnicodeError, RecursionError):
            message = "Terminal execution output is not valid bounded JSON."
            raise SessionRuntimeError(message) from None
        if raw is None:
            if status != "error":
                message = "Terminal execution evidence is incomplete."
                raise SessionRuntimeError(message)
            return cls(
                status=status,
                kind="upstream_error",
                output_bytes=None,
                output_sha256=None,
                outputs=None,
                storage_truncated=False,
            )
        truncated = len(raw) > MAX_OUTPUT_BYTES
        return cls(
            status=status,
            kind="kernel_reply",
            output_bytes=len(raw),
            output_sha256=hashlib.sha256(raw).hexdigest(),
            outputs=None if truncated else outputs,
            storage_truncated=truncated,
        )


class ExecutionRecord(ExecutionIntent):
    """An operation state with immutable terminal evidence when available."""

    state: State
    claim: str | None = Field(default=None, exclude=True)
    uid: str | None = Field(default=None, pattern=r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")
    reason: str | None = Field(default=None, max_length=64)
    receipt: TerminalReceipt | None = None
    terminal_status: TerminalStatus | None = None


class ExecutionSummary(ExecutionIntent):
    """Bound list result; does not include retained output bodies or claims."""

    state: State
    uid: str | None = None
    reason: str | None = None
    terminal_status: TerminalStatus | None = None


def _private_regular(path: Path, *, links: int = 1) -> os.stat_result:
    details = path.lstat()
    if (
        not stat.S_ISREG(details.st_mode)
        or details.st_size > MAX_DB_BYTES
        or details.st_nlink != links
        or getattr(details, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        or (
            os.name == "posix"
            and (details.st_uid != os.getuid() or stat.S_IMODE(details.st_mode) & 0o077)
        )
    ):
        message = "Tracked receipt storage is not private regular managed state."
        raise SessionRuntimeError(message)
    return details


def _move_exclusive(source: Path, destination: Path) -> None:
    """Move the complete schema without replacing a file or creating a second link."""
    # A hard link followed by unlink leaves both names after process death.
    # The next owner must never have to accept a multi-link receipt file.
    try:
        import ctypes  # noqa: PLC0415

        libc = ctypes.CDLL(None, use_errno=True)
        src, dst = os.fsencode(source), os.fsencode(destination)
        if sys.platform == "darwin":
            rename = libc.renamex_np
            rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
            rename.restype = ctypes.c_int
            status = cast("int", rename(src, dst, 0x00000004))  # RENAME_EXCL
        elif sys.platform == "linux":
            rename = libc.renameat2
            pair = (ctypes.c_int, ctypes.c_char_p)
            rename.argtypes = (*pair, *pair, ctypes.c_uint)
            rename.restype = ctypes.c_int
            status = cast("int", rename(-100, src, -100, dst, 1))  # AT_FDCWD, RENAME_NOREPLACE
        else:
            raise OSError(errno.ENOSYS, "Exclusive rename unavailable.")
    except (AttributeError, ImportError) as exc:
        raise OSError(errno.ENOSYS, "Exclusive rename unavailable.") from exc
    if status != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


_INSTALL_LINKS: Final = 2
_NEW_FILE: Final = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)


def _install_link(path: Path, info: os.stat_result) -> Path:
    # Reserve this exact name for the unclaimed, complete schema. A crash
    # before the final link may leave a staging inode, never a partial DB.
    return path.with_name(f".{path.name}.install-{info.st_dev:x}-{info.st_ino:x}")


def _publish_exclusive(source: Path, destination: Path) -> None:
    """Publish a verified empty schema without taking over any existing file."""
    try:
        _move_exclusive(source, destination)
    except OSError as exc:
        if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL}:
            raise
        # Never open the final path for copying. Both links are exclusive.
        # When the final name appears it already has the entire schema.
        pending = _install_link(destination, source.lstat())
        os.link(source, pending)
        try:
            source.unlink()
            os.link(pending, destination)
        finally:
            pending.unlink()


class PrivateReceiptStore:
    """Only instantiated for a directory validated under the managed session root.

    All writable operations additionally run under the owning controller's
    cooperative SessionLease. SQLite uses a separate local rollback journal.
    Same-owner adversarial processes and power loss are not fenced by this API.
    """

    filename: ClassVar[str]
    ddl: ClassVar[str]
    indexes: ClassVar[int]

    def __init__(self, state: Path) -> None:
        """Bind only a previously validated private managed directory."""
        if os.name != "posix":
            message = (
                "Tracked receipts currently require POSIX-private state; "
                "ordinary notebook execution is unchanged."
            )
            raise SessionRuntimeError(message)
        self.path: Path = state / self.filename

    def _create_store(self) -> None:
        # A failed CREATE must not turn a never-used journal into a permanently
        # ambiguous empty file. Prepare only the empty schema, with no request
        # or output data. Existing stores (even empty ones) are never repaired.
        marker = self.path.with_suffix(".initialized")
        if os.path.lexists(marker):
            message = "A previously initialized receipt store is missing."
            raise SessionRuntimeError(message)
        if any(
            os.path.lexists(self.path.with_name(self.path.name + suffix))
            for suffix in ("-wal", "-shm", "-journal")
        ):
            message = "A missing receipt store has prior journal files."
            raise SessionRuntimeError(message)
        with tempfile.TemporaryDirectory(prefix=".receipt-init-", dir=self.path.parent) as folder:
            ready = Path(folder) / self.path.name
            os.close(os.open(ready, _NEW_FILE, 0o600))
            with closing(
                sqlite3.connect(
                    ready.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=5
                )
            ) as db:
                self._configure(db, writable=True, initialize=True)
                self._schema(db, initialize=False)
            if not _private_regular(ready).st_size:
                message = "The new receipt schema is unavailable."
                raise SessionRuntimeError(message)
            _publish_exclusive(ready, self.path)

    def _finish_link(self, details: os.stat_result) -> None:
        # The owner may have stopped between linking the new DB and removing
        # its private staging name. No claim can precede .initialized.
        pending = _install_link(self.path, details)
        if (
            not os.path.lexists(pending)
            or os.path.lexists(self.path.with_suffix(".initialized"))
            or any(
                os.path.lexists(self.path.with_name(self.path.name + suffix))
                for suffix in ("-wal", "-shm", "-journal")
            )
        ):
            return
        original = _private_regular(self.path, links=_INSTALL_LINKS)
        if not os.path.samestat(original, _private_regular(pending, links=_INSTALL_LINKS)):
            return
        # Check the pristine schema without creating sidecars or running
        # recovery on an unknown file. Never unlink the final pathname.
        with closing(
            sqlite3.connect(pending.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5)
        ) as db:
            _ = db.execute("PRAGMA trusted_schema=OFF")
            self._schema(db, initialize=False)
            if db.execute("SELECT 1 FROM op LIMIT 1").fetchone() is not None:
                return
        if os.path.samestat(
            original, _private_regular(pending, links=_INSTALL_LINKS)
        ) and os.path.samestat(original, _private_regular(self.path, links=_INSTALL_LINKS)):
            pending.unlink()

    def _verify_files(self, *, writable: bool) -> os.stat_result:
        if writable and not os.path.lexists(self.path):
            self._create_store()
        try:
            before = _private_regular(self.path)
        except SessionRuntimeError:
            if not writable or (current := self.path.lstat()).st_nlink != _INSTALL_LINKS:
                raise
            self._finish_link(current)
            before = _private_regular(self.path)
        if not before.st_size:
            message = "Existing receipt storage is empty. No new request was sent."
            raise SessionRuntimeError(message)
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                _ = _private_regular(self.path.with_name(self.path.name + suffix))
            except FileNotFoundError:
                continue
            if suffix != "-journal":
                message = "Unexpected receipt database journal mode."
                raise SessionRuntimeError(message)
        return before

    def _mark_initialized(self) -> None:
        # No claim can be written without this fence. If space runs out
        # creating the marker, the next explicit attempt keeps the same DB.
        # Never mark an unknown or malformed existing schema as ours.
        marker = self.path.with_suffix(".initialized")
        try:
            _ = _private_regular(marker)
        except FileNotFoundError:
            os.close(os.open(marker, _NEW_FILE, 0o600))
            _ = _private_regular(marker)

    def _configure(
        self, connection: sqlite3.Connection, *, writable: bool, initialize: bool = False
    ) -> None:
        _ = connection.execute("PRAGMA trusted_schema=OFF")
        if not initialize:
            self._schema(connection, initialize=False)
        if writable:
            _ = connection.execute("PRAGMA synchronous=EXTRA")
            mode = cast(
                "tuple[object]", connection.execute("PRAGMA journal_mode=DELETE").fetchone()
            )[0]
            durability = cast("tuple[object]", connection.execute("PRAGMA synchronous").fetchone())[
                0
            ]
            if (mode, durability) != ("delete", 3):
                message = "Unsupported receipt database durability mode."
                raise SessionRuntimeError(message)
            if initialize:
                with self._transaction(connection):
                    self._schema(connection, initialize=True)
        else:
            _ = connection.execute("PRAGMA query_only=ON")

    @contextmanager
    def _connection(self, *, writable: bool) -> Generator[sqlite3.Connection]:
        """Open exact private database and fail closed for unknown schema or sidecars."""
        connection: sqlite3.Connection | None = None
        try:
            before = self._verify_files(writable=writable)
            mode = "rw" if writable else "ro"
            connection = sqlite3.connect(
                self.path.as_uri() + "?mode=" + mode, uri=True, isolation_level=None, timeout=5
            )
            self._configure(connection, writable=writable)
            after = _private_regular(self.path)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                message = "Receipt storage identity changed."
                raise SessionRuntimeError(message)
            if writable:
                self._mark_initialized()
            yield connection
        except (OSError, sqlite3.Error, ValidationError, ValueError):
            # No SQL or parser details, code, credentials or notebook outputs in error strings.
            message = "Tracked receipt storage is unavailable or damaged; no execution was retried."
            raise SessionRuntimeError(message) from None
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    @contextmanager
    def _transaction(connection: sqlite3.Connection) -> Generator[None]:
        """Return a claim only after confirmed COMMIT; close on uncertain failure."""
        _ = connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if connection.in_transaction:
                _ = connection.execute("ROLLBACK")
            raise
        else:
            _ = connection.execute(
                "COMMIT"
            )  # The enclosing context closes the connection on error.

    @classmethod
    def _schema(cls, connection: sqlite3.Connection, *, initialize: bool) -> None:
        version = cast("tuple[object]", connection.execute("PRAGMA user_version").fetchone())[0]
        rows = cast(
            "list[tuple[object,object,object]]",
            connection.execute("SELECT type,name,sql FROM sqlite_schema").fetchall(),
        )
        if version == 0 and initialize and not rows:
            _ = connection.execute(cls.ddl)
            _ = connection.execute("PRAGMA user_version=1")
            return
        expected = {
            ("table", "op", cls.ddl),
            *(("index", f"sqlite_autoindex_op_{i + 1}", None) for i in range(cls.indexes)),
        }
        if version != 1 or set(rows) != expected:
            message = "Receipt database has an unsupported schema."
            raise SessionRuntimeError(message)


class ExecutionLedger(PrivateReceiptStore):
    """Persist explicit tracked snippets and their actual queue UIDs."""

    filename: ClassVar[str] = LEDGER_NAME
    ddl: ClassVar[str] = _SCHEMA
    indexes: ClassVar[int] = 2

    @staticmethod
    def _record(connection: sqlite3.Connection, op: str) -> ExecutionRecord | None:
        row = cast(
            "tuple[object, ...] | None",
            connection.execute(
                (
                    "SELECT id,digest,source_sha,kernel,generation,environment,scope,"
                    "state,claim,uid,reason,receipt,terminal_status FROM op WHERE id=?"
                ),
                (op,),
            ).fetchone(),
        )
        if row is None:
            return None
        data = dict(zip(_COLUMNS, row, strict=True))
        encoded = data["receipt"]
        if encoded is not None:
            if not isinstance(encoded, str):
                message = "Receipt database has an invalid terminal record."
                raise SessionRuntimeError(message)
            data["receipt"] = TerminalReceipt.model_validate_json(encoded)
        record = ExecutionRecord.model_validate(data)
        if (record.state == "OBSERVED") != (
            record.receipt is not None
        ) or record.terminal_status != (record.receipt.status if record.receipt else None):
            message = "Stored receipt state and terminal evidence disagree."
            raise SessionRuntimeError(message)
        if (
            (record.state in {"DISPATCHING", "RECONCILING"}) != (record.claim is not None)
            or (
                record.state in {"SUBMITTED", "NEEDS_INPUT", "RECONCILING", "OBSERVED"}
                and record.uid is None
            )
            or (record.state == "DISPATCHING" and record.uid is not None)
        ):
            message = "Stored receipt claim or UID is inconsistent."
            raise SessionRuntimeError(message)
        expected: dict[str, JsonValue] = {
            "mode": "tracked-snippet-v1",
            "id": record.id,
            "source_sha": record.source_sha,
            "kernel": record.kernel,
            "generation": record.generation,
            "environment": record.environment,
            "scope": record.scope,
        }
        if hashlib.sha256(canonical(expected)).hexdigest() != record.digest:
            message = "Stored execution request identity differs."
            raise SessionRuntimeError(message)
        return record

    @staticmethod
    def _require(connection: sqlite3.Connection, op: str) -> ExecutionRecord:
        row = ExecutionLedger._record(connection, op)
        if row is None:
            message = "Tracked execution identifier was not found in this session."
            raise SessionRuntimeError(message)
        return row

    def read(self, op: str) -> ExecutionRecord:
        """Read private stored state without a lease, credential or network."""
        with self._connection(writable=False) as connection:
            return self._require(connection, canonical_id(op))

    def read_owned(self, op: str) -> ExecutionRecord:
        """Allow rollback-journal recovery only under the verified current session lease."""
        try:
            _ = self.path.lstat()
        except FileNotFoundError:
            message = "Tracked execution identifier was not found in this session."
            raise SessionRuntimeError(message) from None
        with self._connection(writable=True) as connection:
            return self._require(connection, canonical_id(op))

    def recover_storage(self) -> int:
        """Explicitly recover an existing local rollback journal under a held lease.

        No operation is dispatched or reclassified. Only SQLite's own recovery of
        previously committed state is permitted; there is no token or network.
        """
        try:
            _ = self.path.lstat()
        except FileNotFoundError:
            message = "No stored receipt database exists for this session."
            raise SessionRuntimeError(message) from None
        with self._connection(writable=True) as connection:
            return cast("tuple[int]", connection.execute("SELECT count(*) FROM op").fetchone())[0]

    def list(self) -> list[ExecutionSummary]:
        """List bounded receipt identities and states, without output data."""
        try:
            _ = self.path.lstat()
        except FileNotFoundError:
            return []
        with self._connection(writable=False) as connection:
            columns = (
                "id",
                "digest",
                "source_sha",
                "kernel",
                "generation",
                "environment",
                "scope",
                "state",
                "uid",
                "reason",
                "terminal_status",
            )
            rows = cast(
                "list[tuple[object, ...]]",
                connection.execute(
                    (
                        "SELECT id,digest,source_sha,kernel,generation,environment,scope,state,uid,"
                        "reason,terminal_status FROM op ORDER BY rowid DESC LIMIT ?"
                    ),
                    (MAX_OPERATIONS,),
                ).fetchall(),
            )
            return [
                ExecutionSummary.model_validate(dict(zip(columns, row, strict=True)))
                for row in rows
            ]

    def existing(self, intent: ExecutionIntent) -> ExecutionRecord | None:
        """Check a prior immutable identity; a missing ledger has no operation."""
        try:
            _ = self.path.lstat()
        except FileNotFoundError:
            return None
        with self._connection(writable=True) as connection:
            row = self._record(connection, intent.id)
            if row is not None and row.digest != intent.digest:
                message = (
                    "The execution identifier already belongs to different source or provenance."
                )
                raise SessionRuntimeError(message)
            return row

    def claim_dispatch(self, intent: ExecutionIntent) -> str | None:
        """Atomically admit and claim before POST, never reclaim a prior dispatch."""
        nonce = str(uuid.uuid4())
        with self._connection(writable=True) as connection, self._transaction(connection):
            row = self._record(connection, intent.id)
            if row is not None:
                if row.digest != intent.digest:
                    message = "The execution identifier belongs to different source or provenance."
                    raise SessionRuntimeError(message)
                return None
            count = cast("tuple[int]", connection.execute("SELECT count(*) FROM op").fetchone())[0]
            if count >= MAX_OPERATIONS:
                message = "Tracked receipt capacity reached; no new execution was sent."
                raise SessionRuntimeError(message)
            _ = connection.execute(
                (
                    "INSERT INTO op (id,digest,source_sha,kernel,generation,environment,scope,"
                    "state,claim) "
                    "VALUES(?,?,?,?,?,?,?,'DISPATCHING',?)"
                ),
                (
                    intent.id,
                    intent.digest,
                    intent.source_sha,
                    intent.kernel,
                    intent.generation,
                    intent.environment,
                    intent.scope,
                    nonce,
                ),
            )
            return nonce

    def bind_uid(self, op: str, nonce: str, uid: str) -> ExecutionRecord:
        """Publish an exact known UID only after confirmed durable storage."""
        with self._connection(writable=True) as connection, self._transaction(connection):
            changed = connection.execute(
                (
                    "UPDATE op SET state='SUBMITTED',uid=?,claim=NULL WHERE id=? "
                    "AND state='DISPATCHING' AND claim=? AND uid IS NULL"
                ),
                (canonical_id(uid), op, nonce),
            )
            if changed.rowcount != 1:
                message = "Tracked dispatch claim changed; no execution was retried."
                raise SessionRuntimeError(message)
            return self._require(connection, op)

    def recover_dispatch(self, op: str) -> ExecutionRecord:
        """Only the serialized current session owner may settle an old dispatch.

        No new network request. A lost UID is irrecoverably ambiguous.
        """
        with self._connection(writable=True) as connection, self._transaction(connection):
            _ = connection.execute(
                (
                    "UPDATE op SET state='UNKNOWN',reason='submission_unconfirmed',claim=NULL "
                    "WHERE id=? AND state='DISPATCHING'"
                ),
                (op,),
            )
            return self._require(connection, op)

    def claim_observation(
        self, op: str, kernel: str, generation: str, env: str, scope: str
    ) -> str | None:
        """Only the serialized current lease holder may inspect a known UID.

        It can reclaim an old RECONCILING claim after the prior local operation
        has ended; the upstream GET may already have consumed the result.
        """
        with self._connection(writable=True) as connection, self._transaction(connection):
            row = self._require(connection, op)
            if (row.kernel, row.generation, row.environment, row.scope) != (
                kernel,
                generation,
                env,
                scope,
            ):
                message = "Tracked execution belongs to another kernel generation or environment."
                raise SessionRuntimeError(message)
            if row.uid is None or row.state == "OBSERVED":
                return None
            eligible = row.state in {"SUBMITTED", "NEEDS_INPUT", "RECONCILING"} or (
                row.state == "UNKNOWN" and row.reason == "observation_interrupted"
            )
            if not eligible:
                return None
            nonce = str(uuid.uuid4())
            _ = connection.execute(
                "UPDATE op SET state='RECONCILING',claim=?,reason=NULL WHERE id=?", (nonce, op)
            )
            return nonce

    def finish_observation(
        self,
        op: str,
        nonce: str,
        state: Literal["SUBMITTED", "NEEDS_INPUT", "UNKNOWN", "OBSERVED"],
        *,
        reason: str | None = None,
        receipt: TerminalReceipt | None = None,
    ) -> ExecutionRecord:
        """Finish only the current claim, preserving immutable terminal evidence."""
        if (state == "OBSERVED") != (receipt is not None):
            message = "Invalid execution observation transition."
            raise SessionRuntimeError(message)
        with self._connection(writable=True) as connection, self._transaction(connection):
            changed = connection.execute(
                (
                    "UPDATE op SET state=?,reason=?,receipt=?,terminal_status=?,claim=NULL "
                    "WHERE id=? AND state='RECONCILING' AND claim=? AND uid IS NOT NULL"
                ),
                (
                    state,
                    reason,
                    receipt.model_dump_json() if receipt else None,
                    receipt.status if receipt else None,
                    op,
                    nonce,
                ),
            )
            if changed.rowcount != 1:
                message = "Tracked observation claim changed; no execution was retried."
                raise SessionRuntimeError(message)
            return self._require(connection, op)
