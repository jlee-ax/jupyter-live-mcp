# Copyright (c) 2026 jlee-ax
"""Live cell revisions, with a separate publish step for execution outputs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Final, cast

from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ImageContent, TextContent, Tool

from jupyter_live_mcp.backend import reply_tool
from jupyter_live_mcp.document_profile import DOCUMENT_SNAPSHOT_TOOL
from jupyter_live_mcp.document_recovery import ExecutionSnapshotError
from jupyter_live_mcp.runtime_models import SessionRuntimeError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pydantic import JsonValue

    from jupyter_live_mcp.backend import BackendConnection
    from jupyter_live_mcp.document_recovery import DocumentRecovery
    from jupyter_live_mcp.runtime import SessionManager

_READS: Final = frozenset({"read_cell", "read_notebook"})
_EXEC: Final = frozenset({"execute_cell", "insert_execute_code_cell"})
_WRITES: Final = (
    frozenset(
        {
            "edit_cell_source",
            "overwrite_cell_source",
            "clear_cell_output",
            "insert_cell",
            "delete_cell",
            "move_cell",
        }
    )
    | _EXEC
)
_CELL: Final = frozenset(
    {"edit_cell_source", "overwrite_cell_source", "clear_cell_output", "execute_cell"}
)
_MAX_TIMEOUT: Final = 3600
_CONFLICT: Final = (
    "EDIT_CONFLICT: reread the current live selection with for_edit=true. No automatic retry."
)


@dataclass(frozen=True, slots=True)
class SnapshotGuard:
    """Check generation after selection and mark uncertainty at SDK dispatch."""

    preflight: Callable[[], Awaitable[None]]
    send: Callable[[dict[str, JsonValue]], None]


async def _call_snapshot(
    backend: BackendConnection,
    args: dict[str, JsonValue],
    data: dict[str, JsonValue],
    guard: SnapshotGuard | None,
) -> CallToolResult:
    scope = reply_tool.set(DOCUMENT_SNAPSHOT_TOOL if reply_tool.get() is not None else None)
    try:
        if guard is None:
            return await backend.call(DOCUMENT_SNAPSHOT_TOOL, args)
        return await backend.call(
            DOCUMENT_SNAPSHOT_TOOL, args, before_send=partial(guard.send, data)
        )
    finally:
        reply_tool.reset(scope)


def supports_revisions(backend: BackendConnection) -> bool:
    """Require both the verified managed child and the new private protocol."""
    return backend.document_observer_ready and any(
        t.name == DOCUMENT_SNAPSHOT_TOOL for t in backend.tools
    )


def revision_schema(tool: Tool) -> Tool:
    """Extend existing tools without advertising a new execution or recovery entry point."""
    if tool.name not in _READS | _WRITES:
        return tool
    schema = tool.inputSchema.copy()
    props = cast("dict[str, object]", schema.get("properties", {})).copy()
    if tool.name in _READS:
        props["for_edit"] = {
            "type": "boolean",
            "description": (
                "Read the selected live cell (read_cell) or whole layout (read_notebook) "
                "with a revision. Use an unpaginated layout for structural changes. "
                "For several cells, inspect the detailed layout and use cell_revisions[i] "
                "for cell i if present. Otherwise read the target cell. "
                "Enables revision checks for subsequent cell edits and execution on "
                "this connection. Use before working with JupyterLab."
            ),
        }
    else:
        reader = "read_cell" if tool.name in _CELL else "read_notebook"
        props["expected_revision"] = {
            "type": "string",
            "pattern": "^[a-f0-9]{32}$",
            "description": (
                f"Use the revision from {reader}(for_edit=true). "
                "On conflict reread and compare before editing."
            ),
        }
    schema["properties"] = props
    return tool.model_copy(update={"inputSchema": schema})


def _render_outputs(outputs: JsonValue, images: list[ImageContent]) -> list[JsonValue]:
    """Keep original MIME bundles in structured data and images out of the text."""
    rendered: list[JsonValue] = []
    if isinstance(outputs, list):
        for output in outputs:
            if not isinstance(output, dict) or not isinstance(bundle := output.get("data"), dict):
                rendered.append(output)
                continue
            for mime in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                value = bundle.get(mime)
                if isinstance(value, str):
                    images.append(ImageContent(type="image", data=value, mimeType=mime))
                    break
            rendered.append({"text": bundle.get("text/plain"), "formats": list(bundle)})
    return rendered


def _reply(data: dict[str, JsonValue], *, error: bool = False) -> CallToolResult:
    images: list[ImageContent] = []
    view = data.copy()
    execution = data.get("execution")
    if isinstance(execution, dict):
        view["execution"] = {
            **execution,
            "outputs": _render_outputs(execution.get("outputs"), images),
        }
    summary = json.dumps(view, ensure_ascii=False)
    # Upstream read_notebook and the six edit tools require a string result.
    # Avoid triplicating large cell outputs in replies with no such schema.
    if "execution" not in data and ("cells" not in data or data.get("cell_index") is None):
        data = {**data, "result": summary}
    return CallToolResult(
        content=[TextContent(type="text", text=summary), *images],
        structuredContent=data,
        isError=error,
    )


def _prepare_deletion(args: dict[str, JsonValue]) -> str | None:
    # Sequential deletion at the same position can remove an unrelated cell.
    # Validate the whole request before either backend can change the layout.
    indices = args.get("cell_indices")
    if not isinstance(indices, list) or not indices:
        return "Specify at least one cell index. No cells were deleted."
    positions: dict[int, None] = {}
    for value in indices:
        # The JSON integer schema accepts 1.0. Compare positions after
        # conversion, without rounding fractional indices or accepting bool.
        index = int(value) if isinstance(value, float) and value.is_integer() else value
        if type(index) is not int or index < 0:
            return "Cell indices must be non-negative integers. No cells were deleted."
        if index in positions:
            return "Duplicate cell indices. No cells were deleted."
        positions[index] = None
    args["cell_indices"] = list(positions)
    return None


def _execution_limit(name: str, args: dict[str, JsonValue]) -> int:
    value = args.get("timeout", 0)
    if name not in _EXEC:
        return 0
    if type(value) is not int or not 0 <= value <= _MAX_TIMEOUT or args.get("stream"):
        message = "Use non-streaming execution with a timeout of 0 to 3600 seconds."
        raise SessionRuntimeError(message)
    return value or 120


class Collaboration:
    """Remember collaboration across backend loss and reselection in this controller."""

    def __init__(self, documents: DocumentRecovery, runtime: SessionManager) -> None:
        """Use the controller's serialized connection and verified document authority."""
        self._docs: DocumentRecovery = documents
        self._runtime: SessionManager = runtime
        self.active: bool = False

    async def _guarded(
        self, backend: BackendConnection, name: str, args: dict[str, JsonValue]
    ) -> bool:
        if "expected_revision" in args or "for_edit" in args:
            return True
        if name not in _WRITES:
            return False
        if self.active:
            return True
        if not self._docs.available or not supports_revisions(backend):
            return False
        # Before an explicit snapshot, keep ordinary non-shared notebook calls.
        # Multiple writers in a proved room require an explicit source revision.
        alias = args.get("notebook_name")
        status = await self._docs.edit_request("peers", alias, {})
        if status == {"shared": False}:
            return False
        # A disconnected browser may still have unsaved edits in this room.
        # Never silently revert to blind writes after detecting a collaborator.
        self.active = True
        if name == "execute_cell":
            # An ordinary Run means run the current cell. Capture its contents
            # now so even this first execution cannot publish to a moved index.
            current = await self._docs.edit_request(
                "read_cell", alias, {"cell_index": args.get("cell_index")}
            )
            args["expected_revision"] = current.get("revision")
        return True

    async def dispatch(
        self,
        backend: BackendConnection,
        name: str,
        args: dict[str, JsonValue],
        *,
        guard: SnapshotGuard | None = None,
    ) -> CallToolResult | None:
        """Never forward a revision-aware request as a blind positional operation."""
        if name == "delete_cell" and (error := _prepare_deletion(args)):
            return CallToolResult(content=[TextContent(type="text", text=error)], isError=True)
        explicit = "expected_revision" in args or args.get("for_edit") is True
        if not await self._guarded(backend, name, args):
            return None
        if (
            not supports_revisions(backend)
            or name not in _READS | _WRITES
            or not any(t.name == name for t in backend.tools)
        ):
            message = "This tool does not support live revisions."
            raise SessionRuntimeError(message)
        self.active = self.active or explicit
        if name in _READS:
            if args.pop("for_edit", None) is not True or "expected_revision" in args:
                raise SessionRuntimeError(_CONFLICT)
        elif "for_edit" in args or "expected_revision" not in args:
            raise SessionRuntimeError(_CONFLICT)
        if name == "read_notebook" and (args.get("start_index") or args.get("limit")):
            message = "Layout revisions require an unpaginated read. Omit start_index and limit."
            raise SessionRuntimeError(message)
        return await self._checked_request(backend, name, args, guard=guard)

    async def _checked_request(
        self,
        backend: BackendConnection,
        name: str,
        args: dict[str, JsonValue],
        *,
        guard: SnapshotGuard | None,
    ) -> CallToolResult:
        """Obtain a checked snapshot before any kernel or output call."""
        alias = args.pop("notebook_name", None)
        seconds = _execution_limit(name, args)
        if guard is None:
            try:
                data = await self._docs.edit_request(name, alias, args)
            except ExecutionSnapshotError as exc:
                if name != "execute_cell":
                    raise
                return _reply(
                    {
                        "status": "EXECUTION_UNSENT",
                        "executed": False,
                        "publication": "UNSENT",
                        "message": exc.reason,
                    },
                    error=True,
                )
        else:
            data = await self._docs.edit_request(name, alias, args, preflight=guard.preflight)
        if data.get("conflict"):
            return _reply({"status": "EDIT_CONFLICT", "message": _CONFLICT}, error=True)
        if name not in _EXEC:
            return _reply(data)
        return await self._execute(backend, alias, data, seconds, guard=guard)

    async def guarded_followup(
        self,
        backend: BackendConnection,
        snapshot: dict[str, JsonValue],
        source: str,
        seconds: int,
        *,
        guard: SnapshotGuard,
    ) -> dict[str, JsonValue]:
        """Run explicitly requested code once on the same selected kernel after readback."""
        observed = await self._docs.edit_request(
            "followup_guard_v1",
            None,
            {
                "expected_revision": snapshot.get("revision"),
                "cell_index": snapshot.get("cell_index"),
            },
            preflight=guard.preflight,
        )
        info = self._runtime.info
        if (
            info is None
            or observed.get("conflict")
            or observed.get("cell_id") != snapshot.get("cell_id")
            or type(observed.get("cell_index")) is not int
            or observed.get("cell_index") != snapshot.get("cell_index")
            or not isinstance(observed.get("alias"), str)
        ):
            return {"status": "FOLLOWUP_UNSENT"}
        # This private observer only executes against the already selected client.
        # It cannot select, create, or reorder notebook-manager entries.
        answer = await _call_snapshot(
            backend,
            {
                "alias": observed["alias"],
                "kernel_id": info.kernel_id,
                "source": source,
                "seconds": seconds,
            },
            observed,
            guard,
        )
        result = answer.structuredContent
        if (
            answer.isError
            or not result
            or type(result.get("execution_count")) is not int
            or not isinstance(result.get("outputs"), list)
            or result.get("status") not in ("ok", "error")
        ):
            return {"status": "FOLLOWUP_UNKNOWN"}
        return {
            "status": "OK" if result["status"] == "ok" else "FOLLOWUP_ERROR",
            "execution": result,
        }

    async def _execute(
        self,
        backend: BackendConnection,
        alias: JsonValue,
        data: dict[str, JsonValue],
        seconds: int,
        *,
        guard: SnapshotGuard | None = None,
    ) -> CallToolResult:
        info = self._runtime.info
        if info is None or not isinstance(data.get("source"), str):
            raise SessionRuntimeError(_CONFLICT)
        if guard is not None and not isinstance(data.get("alias"), str):
            raise SessionRuntimeError(_CONFLICT)
        answer = await _call_snapshot(
            backend,
            {
                "alias": data["alias"],
                "kernel_id": info.kernel_id,
                "source": data["source"],
                "seconds": seconds,
            },
            data,
            guard,
        )
        output = answer.structuredContent
        if answer.isError or output is None:
            message = "Execution outcome is UNKNOWN. Check the kernel before continuing."
            raise SessionRuntimeError(message)
        state = "OUTPUT_UNVERIFIED"
        observed: dict[str, JsonValue] = {}
        try:
            published = await self._docs.edit_request(
                "publish_read_v1" if guard is not None else "publish",
                alias,
                {
                    "expected_revision": data["revision"],
                    "cell_index": data["cell_index"],
                    "execution_count": output.get("execution_count"),
                    "outputs": output.get("outputs"),
                },
            )
            if published.get("conflict"):
                state = "OUTPUT_CONFLICT"
            elif published.get("cell_id") == data["cell_id"]:
                state = "OUTPUT_APPLIED"
                if guard is not None:
                    observed["readback"] = published
        except (OSError, RuntimeError, ValueError, McpError):
            # An executed result remains valuable even if its target disappeared.
            pass
        result: dict[str, JsonValue] = {
            **observed,
            "publication": state,
            "cell_id": data["cell_id"],
            "execution": output,
            "executed": True,
        }
        error = state != "OUTPUT_APPLIED"
        if guard is not None:
            # Only the enclosing combined call renders this private intermediate.
            return CallToolResult(content=[], structuredContent=result, isError=error)
        return _reply(result, error=error)
