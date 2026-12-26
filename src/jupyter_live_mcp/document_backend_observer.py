# Copyright (c) 2026 jlee-ax
"""Private typed selection observation inside the exact pinned upstream child.

This is loaded in the selected interpreter, not imported by the MCP controller.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

import anyio
from mcp.types import CallToolRequest, CallToolResult, ServerResult, ToolAnnotations
from pydantic import BaseModel

if TYPE_CHECKING:
    # The pinned runtime dependencies are intentionally not installed in the
    # separate controller's package. Type the exact inspected boundary here.
    class JupyterKernelClient:
        """Exact cached identity interface of the pinned underlying class."""

        def __init__(self, *, server_url: str, token: str, kernel_id: str) -> None:
            """Connect to a specified kernel."""

        def start(self) -> None:
            """Open channels."""

        @property
        def has_kernel(self) -> bool:
            """Read cached kernel membership."""
            ...

        @property
        def id(self) -> str | None:
            """Return only cached identity."""

        def execute(self, code: str, *, timeout: float) -> dict[str, JsonValue]:
            """Run the immutable snapshot and return raw nbformat outputs."""
            _ = code, timeout
            raise NotImplementedError

    class _Manager(Protocol):
        def add_notebook(
            self, name: str, kernel: JupyterKernelClient, *, server_url: str, token: str, path: str
        ) -> None: ...
        def set_current_notebook(self, name: str) -> bool: ...
        def __contains__(self, name: str) -> bool: ...
        def get_current_notebook(self) -> str | None: ...
        def get_notebook_path(self, name: str) -> str | None: ...
        def get_kernel(self, name: str) -> object: ...

    from collections.abc import Callable

    from mcp.server import FastMCP
    from pydantic import JsonValue

    notebook_manager: _Manager
    mcp: FastMCP
    serve: Callable[[], None]

else:
    from functools import partial

    from jupyter_kernel_client import JupyterKernelClient
    from jupyter_mcp_server import server as upstream
    from jupyter_mcp_server.cli.cli import serve
    from jupyter_mcp_server.server import mcp, notebook_manager
    from pydantic import JsonValue


class SelectionEvidence(BaseModel):
    """Actual named selection state, without network or kernel operations."""

    name: str
    exists: bool
    path: str | None
    current: str | None
    kernel_id: str | None


def selection(name: str) -> SelectionEvidence:
    """Read only the actual pinned cached kernel identity and notebook pointer."""
    manager = notebook_manager
    exists = name in manager
    kernel = manager.get_kernel(name) if exists else None
    kernel_id = kernel.id if type(kernel) is JupyterKernelClient else None
    try:
        if kernel_id is not None and str(UUID(kernel_id)) != kernel_id:
            kernel_id = None
    except ValueError:
        kernel_id = None
    return SelectionEvidence(
        name=name,
        exists=exists,
        path=manager.get_notebook_path(name) if exists else None,
        current=manager.get_current_notebook(),
        kernel_id=kernel_id,
    )


def restore(name: str, path: str, kernel_id: str) -> SelectionEvidence:
    """Restore a fresh child manager using an existing kernel and room."""
    if not name or not path or name in notebook_manager or str(UUID(kernel_id)) != kernel_id:
        message = "Invalid restoration target."
        raise ValueError(message)
    url, token = os.environ["JUPYTER_URL"], os.environ["JUPYTER_TOKEN"]
    kernel = JupyterKernelClient(server_url=url, token=token, kernel_id=kernel_id)
    # In the pinned client has_kernel and id are cached. start() opens
    # channels only when the manager already holds the requested model.
    if not kernel.has_kernel or kernel.id != kernel_id:
        message = "Original kernel unavailable."
        raise RuntimeError(message)
    kernel.start()
    notebook_manager.add_notebook(name, kernel, server_url=url, token=token, path=path)
    _ = notebook_manager.set_current_notebook(name)
    return selection(name)


class SnapshotResult(BaseModel):
    """Kernel reply kept separate from applying outputs to a shared document."""

    execution_count: int
    outputs: list[dict[str, JsonValue]]
    status: str


async def execute_snapshot(alias: str, kernel_id: str, source: str, seconds: int) -> SnapshotResult:
    """Execute exactly the checked source, without any index-based notebook writes."""
    kernel = notebook_manager.get_kernel(alias)
    if (
        type(kernel) is not JupyterKernelClient
        or kernel.id != kernel_id
        or notebook_manager.get_current_notebook() != alias
    ):
        message = "The selected kernel changed."
        raise RuntimeError(message)

    def run() -> SnapshotResult:
        return SnapshotResult.model_validate(kernel.execute(source, timeout=seconds), strict=True)

    return await anyio.to_thread.run_sync(run)


def _install_final_replies() -> None:
    """Copy a completed tool answer over the private, request-scoped SDK channel."""
    server = mcp._mcp_server  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    original = server.request_handlers[CallToolRequest]

    async def call(request: CallToolRequest) -> ServerResult:
        result = await original(request)
        meta = request.params.meta
        if (
            meta is None
            or meta.progressToken is None
            or not isinstance(result.root, CallToolResult)
        ):
            return result
        nonce: object = (meta.model_extra or {}).get("jupyter-live/final-v1")
        if not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce):
            return result
        try:
            payload = result.root.model_dump_json(by_alias=True, exclude_none=True)
            token = os.environ.get("JUPYTER_TOKEN")
            if token and token not in payload and len(payload.encode()) <= 256 * 1024:
                # This worker talks only to the controller. No additional
                # files, client progress events or changes to the public result.
                with anyio.move_on_after(1):
                    await server.request_context.session.send_progress_notification(
                        meta.progressToken, 1, 1, f"{nonce}:{request.params.name}:{payload}"
                    )
        except Exception:  # noqa: BLE001 - optional copy must not replace a real tool answer
            return result
        return result

    server.request_handlers[CallToolRequest] = call


def main() -> None:
    """Run the pinned upstream CLI with the private typed observer."""
    # The pinned server normally retries after a websocket closes, even
    # after a mutation has taken effect. Limit this private worker to one
    # attempt. Never edit the user's installed package or retry an effect.
    if not TYPE_CHECKING:
        upstream.safe_notebook_operation = partial(upstream.safe_notebook_operation, max_retries=1)
    # Not exposed by the outer controller's public tool filter.
    _ = mcp.tool(
        name="_jupyter_live_document_selection_v1",
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )(selection)
    _ = mcp.tool(name="_jupyter_live_restore_selection_v1")(restore)
    _ = mcp.tool(name="_jupyter_live_execute_snapshot_v1")(execute_snapshot)
    _install_final_replies()
    serve()


if __name__ == "__main__":
    main()
