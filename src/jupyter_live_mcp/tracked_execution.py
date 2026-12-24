# Copyright (c) 2026 jlee-ax
"""Explicit durable snippets through the selected local nbmodel queue, no replay."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, cast
from urllib.parse import urlsplit

import anyio
import httpx2
from anyio.to_thread import run_sync
from pydantic import JsonValue, TypeAdapter, ValidationError

from jupyter_live_mcp.environments import connection_working_dir, inspect_environment
from jupyter_live_mcp.execution_ledger import (
    ExecutionIntent,
    ExecutionLedger,
    ExecutionRecord,
    TerminalReceipt,
    TerminalStatus,
    canonical,
    canonical_id,
)
from jupyter_live_mcp.kernel_identity import receipt_generation
from jupyter_live_mcp.runtime_models import SessionRuntimeError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from jupyter_live_mcp.runtime import SessionManager
    from jupyter_live_mcp.runtime_models import SessionInfo

SUPPORTED_NBMODEL: Final = "0.2.10"
MAX_RESPONSE: Final = 2 * 1024 * 1024
REQUEST_DEADLINE: Final = 10.0
_JSON: Final[TypeAdapter[JsonValue]] = TypeAdapter(JsonValue)
_OUTPUTS: Final = TypeAdapter(list[dict[str, JsonValue]])


def _invalid() -> SessionRuntimeError:
    return SessionRuntimeError("The tracked queue response could not be verified.")


def _unique_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in items:
        if key in fields:
            raise _invalid()
        fields[key] = value
    return fields


def _reject_nonfinite(_: str) -> object:
    raise _invalid()


def _json(data: bytes | str) -> JsonValue:
    try:
        value = cast(
            "object",
            json.loads(data, object_pairs_hook=_unique_fields, parse_constant=_reject_nonfinite),
        )
        return _JSON.validate_python(value, strict=True)
    except (ValueError, ValidationError, RecursionError):
        raise _invalid() from None


def _outputs(value: JsonValue) -> list[dict[str, JsonValue]]:
    try:
        return _OUTPUTS.validate_python(
            _json(value) if isinstance(value, str) else value, strict=True
        )
    except ValidationError:
        raise _invalid() from None


def _environment_matches(info: SessionInfo) -> None:
    """Strict supported queue version and original environment metadata, no upgrades."""
    selected = inspect_environment(Path(info.python))
    if (
        not selected.ready
        or selected.fingerprint != info.environment_fingerprint
        or selected.python != info.python
        or Path(selected.prefix).resolve() != Path(info.prefix).resolve()
    ):
        message = "Tracked execution requires the original verified Python environment."
        raise SessionRuntimeError(message)
    cwd = connection_working_dir.get()
    env = None if cwd is None else {**os.environ, "PWD": str(cwd)}
    try:
        # diff-guard-ok: verified selected interpreter, fixed argv and no shell; version probe only.
        answer = subprocess.run(  # noqa: S603 - explicitly selected Python and constant source.
            [
                info.python,
                "-I",
                "-c",
                "from importlib.metadata import version; print(version('jupyter-server-nbmodel'))",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            cwd=cwd,
            env=env,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        answer = ""
    if answer != SUPPORTED_NBMODEL:
        message = (
            f"Tracked execution requires verified jupyter-server-nbmodel {SUPPORTED_NBMODEL}; "
            "ordinary notebook operations are unchanged."
        )
        raise SessionRuntimeError(message)


def _scope(info: SessionInfo) -> str:
    return hashlib.sha256(
        canonical(
            {
                "state_dir": info.state_dir,
                "project": info.project,
                "python": info.python,
                "prefix": info.prefix,
                "endpoint": info.url,
            }
        )
    ).hexdigest()


class QueueClient:
    """No retries, no redirects, no proxy, bounded complete response and total deadline."""

    def __init__(self, info: SessionInfo, token: str) -> None:
        """Bind only the runtime's exact authenticated loopback URI and kernel."""
        try:
            port = urlsplit(info.url).port
            kernel = canonical_id(info.kernel_id)
        except (ValueError, SessionRuntimeError):
            raise _invalid() from None
        if (
            not port
            or info.url not in {f"http://127.0.0.1:{port}", f"http://127.0.0.1:{port}/"}
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
        ):
            raise _invalid()
        self.info: SessionInfo = info
        self._token: str = token
        self._base: str = f"/api/kernels/{kernel}"

    async def _request(
        self, method: Literal["POST", "GET"], path: str, body: JsonValue = None
    ) -> tuple[int, str | None, JsonValue]:
        transport = httpx2.AsyncHTTPTransport(retries=0, trust_env=False)
        client = httpx2.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            base_url=self.info.url,
            headers={
                "Authorization": f"token {self._token}",
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",
            },
        )
        try:
            with anyio.fail_after(REQUEST_DEADLINE):
                request = client.build_request(
                    method, path, content=None if body is None else canonical(body)
                )
                response = await client.send(request, stream=True)
                try:
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise _invalid()
                    buffer = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(buffer) + len(chunk) > MAX_RESPONSE:
                            raise _invalid()
                        buffer.extend(chunk)
                    return (
                        response.status_code,
                        response.headers.get("Location"),
                        _json(bytes(buffer)),
                    )
                finally:
                    with anyio.CancelScope(shield=True):
                        await response.aclose()
        finally:
            # Release the transport before the serialized controller can release its lease.
            # The upstream server may still execute an already accepted request.
            with anyio.CancelScope(shield=True):
                await client.aclose()

    def _context(self, value: JsonValue, uid: str) -> dict[str, JsonValue]:
        if (
            not isinstance(value, dict)
            or value.get("request_id") != uid
            or value.get("kernel_id") != self.info.kernel_id
            or value.get("request_url") != f"{self._base}/requests/{uid}"
            or value.get("cell_id", "invalid") is not None
            or value.get("document_path", "invalid") is not None
        ):
            raise _invalid()
        return value

    async def submit(self, code: str) -> str:
        """Metadata-less snippet POST; accept exact known UID only."""
        status, location, value = await self._request(
            "POST", f"{self._base}/execute", {"code": code}
        )
        if (
            status != HTTPStatus.ACCEPTED
            or not isinstance(value, dict)
            or not isinstance(value.get("request_id"), str)
        ):
            raise _invalid()
        uid = canonical_id(cast("str", value["request_id"]))
        context = self._context(value, uid)
        if (
            location != f"{self._base}/requests/{uid}"
            or context.get("pending") is not True
            or context.get("request_status") != "queued"
            or _outputs(context.get("outputs")) != []
        ):
            raise _invalid()
        return uid

    def _validate_input(self, context: dict[str, JsonValue], location: str | None) -> None:
        inp = context.get("input_request")
        if (
            context.get("pending") is not True
            or context.get("request_status") != "input"
            or location != f"{self._base}/input"
            or not isinstance(inp, dict)
            or not isinstance(inp.get("prompt"), str)
            or not isinstance(inp.get("password"), bool)
            or not isinstance(context.get("parent_header"), dict)
        ):
            raise _invalid()

    async def observe(
        self, uid: str
    ) -> tuple[
        Literal["SUBMITTED", "NEEDS_INPUT", "UNKNOWN", "OBSERVED"],
        TerminalReceipt | None,
        str | None,
    ]:
        """One consuming GET to the exact persisted UID; no automatic retries."""
        status, location, value = await self._request(
            "GET", f"{self._base}/requests/{canonical_id(uid)}"
        )
        if status == HTTPStatus.NOT_FOUND:
            return "UNKNOWN", None, "uid_absent_or_consumed"
        if status == HTTPStatus.ACCEPTED and value == {}:
            return "SUBMITTED", None, None
        context = self._context(value, uid)
        if status == HTTPStatus.ACCEPTED:
            if context.get("pending") is not True or context.get("request_status") not in (
                "queued",
                "running",
            ):
                raise _invalid()
            _ = _outputs(context.get("outputs"))
            return "SUBMITTED", None, None
        if status == HTTPStatus.MULTIPLE_CHOICES:
            self._validate_input(context, location)
            return "NEEDS_INPUT", None, None
        if context.get("pending") is not False or context.get("request_status") != "complete":
            raise _invalid()
        if status == HTTPStatus.INTERNAL_SERVER_ERROR:
            if (
                not isinstance(context.get("error"), str)
                or "status" in context
                or "outputs" in context
            ):
                raise _invalid()
            return "OBSERVED", TerminalReceipt.build("error", None), None
        if (
            status == HTTPStatus.OK
            and "error" not in context
            and context.get("status") in ("ok", "error", "aborted")
        ):
            return (
                "OBSERVED",
                TerminalReceipt.build(
                    cast("TerminalStatus", context["status"]), _outputs(context.get("outputs"))
                ),
                None,
            )
        raise _invalid()


class TrackedExecutions:
    """The Controller lock and actual SessionManager lease serialize mutation.

    Do not expose the ledger, queue endpoint, credential, claim or generation
    as caller-controlled mutation parameters. Pure receipt reads are separate.
    """

    def __init__(self, runtime: SessionManager) -> None:
        """Bind to the existing controlled runtime, not caller connection parameters."""
        self.runtime: SessionManager = runtime

    async def submit(self, op: str, code: str) -> ExecutionRecord:
        """Submit exactly one request after a confirmed durable claim."""
        info = await self.runtime.tracked_context()
        if info.kernel_generation is None or info.environment_fingerprint is None:
            raise _invalid()
        intent = ExecutionIntent.create(
            op,
            code,
            info,
            _scope(info),
        )
        ledger = ExecutionLedger(Path(info.state_dir))
        old = await run_sync(ledger.existing, intent)
        if old is not None:
            if old.state == "DISPATCHING":
                return await run_sync(ledger.recover_dispatch, op)
            return old
        await run_sync(_environment_matches, info)
        await self.runtime.ensure_generation()
        queue = QueueClient(info, self.runtime.token)
        nonce = await run_sync(ledger.claim_dispatch, intent)
        if nonce is None:
            return await run_sync(ledger.read, op)
        try:
            uid = await queue.submit(code)
        except (httpx2.HTTPError, TimeoutError, SessionRuntimeError):
            return await run_sync(ledger.recover_dispatch, op)
        # Never send another POST if this durable write fails or the controller dies.
        return await run_sync(ledger.bind_uid, op, nonce, uid)

    async def reconcile(self, op: str) -> ExecutionRecord:
        """Reconcile a known UID only after current exact provenance/idle verification."""
        info = await self.runtime.tracked_context()
        return await self._reconcile(info, self.runtime.token, op, self.runtime.ensure_generation)

    async def reconcile_saved(
        self, op: str, state_dir: Path, project: Path, python: Path
    ) -> ExecutionRecord:
        """Observe only a saved exact UID, including a busy kernel, without backend attachment."""
        async with self.runtime.receipt_context(state_dir, project, python) as (info, token):
            return await self._observe_receipt(info, token, op)

    async def recoverable(self) -> list[str]:
        """Find exact current-scope submitted UIDs and old claims under the lease."""
        info = await self.runtime.tracked_context()
        ledger = ExecutionLedger(Path(info.state_dir))
        if not await anyio.Path(ledger.path).exists():
            return []
        # Rollback recovery is permitted under the selected cooperative lease.
        # Never remove/repair malformed or corrupt receipt storage.
        _ = await run_sync(ledger.recover_storage)
        rows = await run_sync(ledger.list)
        scope = _scope(info)
        return [
            row.id
            for row in rows
            if (row.kernel, row.generation, row.environment, row.scope)
            == (info.kernel_id, info.kernel_generation, info.environment_fingerprint, scope)
            and (
                row.state == "DISPATCHING"
                or (row.state in {"SUBMITTED", "RECONCILING"} and row.uid is not None)
            )
        ]

    async def reconcile_owned_pending(self, op: str) -> ExecutionRecord:
        """Observe the already selected runtime under the same lease; never POST or attach."""
        info = await self.runtime.tracked_context()
        ledger = ExecutionLedger(Path(info.state_dir))
        current = await run_sync(ledger.read_owned, op)
        if (current.kernel, current.generation, current.environment, current.scope) != (
            info.kernel_id,
            info.kernel_generation,
            info.environment_fingerprint,
            _scope(info),
        ):
            message = "Tracked execution belongs to another kernel generation or environment."
            raise SessionRuntimeError(message)
        # The caller owns the same session lease and serialized controller lock;
        # any previous local observer has drained. A RECONCILING claim may have
        # consumed its terminal GET before cancellation, so settle its exact
        # nonce without another GET. The durable outcome is explicitly unknown.
        if current.state == "RECONCILING":
            if current.claim is None or current.uid is None:
                raise _invalid()
            nonce = canonical_id(current.claim)
            return await run_sync(
                lambda: ledger.finish_observation(
                    op, nonce, "UNKNOWN", reason="observation_interrupted"
                )
            )
        # Other prior uncertain observations and input requests are not
        # background retry opportunities. Deliberate user action remains separate.
        if current.state not in {"DISPATCHING", "SUBMITTED"}:
            return current
        return await self._observe_receipt(info, self.runtime.token, op)

    async def _observe_receipt(self, info: SessionInfo, token: str, op: str) -> ExecutionRecord:
        async def verify() -> None:
            if await receipt_generation(info, token) != info.kernel_generation:
                message = "Saved kernel generation changed; its previous memory is unavailable."
                raise SessionRuntimeError(message)

        return await self._reconcile(info, token, op, verify, verify_progress=True)

    async def _reconcile(
        self,
        info: SessionInfo,
        token: str,
        op: str,
        verify: Callable[[], Awaitable[None]],
        *,
        verify_progress: bool = False,
    ) -> ExecutionRecord:
        ledger = ExecutionLedger(Path(info.state_dir))
        row = await run_sync(ledger.read_owned, op)
        if (row.kernel, row.generation, row.environment, row.scope) != (
            info.kernel_id,
            info.kernel_generation,
            info.environment_fingerprint,
            _scope(info),
        ):
            message = "Tracked execution belongs to another kernel generation or environment."
            raise SessionRuntimeError(message)
        if row.state == "DISPATCHING":
            return await run_sync(ledger.recover_dispatch, op)
        if (
            row.uid is None
            or row.state == "OBSERVED"
            or (row.state == "UNKNOWN" and row.reason != "observation_interrupted")
        ):
            return row
        await run_sync(_environment_matches, info)
        await verify()
        nonce = await run_sync(
            ledger.claim_observation, op, row.kernel, row.generation, row.environment, row.scope
        )
        if nonce is None:
            return await run_sync(ledger.read, op)
        try:
            state, receipt, reason = await QueueClient(info, token).observe(row.uid)
        except (httpx2.HTTPError, TimeoutError):
            state, receipt, reason = "UNKNOWN", None, "observation_interrupted"
        except (SessionRuntimeError, ValidationError):
            state, receipt, reason = "UNKNOWN", None, "invalid_observation"
        if state == "OBSERVED" or (verify_progress and state in {"SUBMITTED", "NEEDS_INPUT"}):
            try:
                await verify()
            except SessionRuntimeError:
                state, receipt, reason = "UNKNOWN", None, "generation_unverified_after_observation"
        return await run_sync(
            lambda: ledger.finish_observation(op, nonce, state, reason=reason, receipt=receipt)
        )
