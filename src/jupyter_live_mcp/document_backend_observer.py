# Copyright (c) 2026 jlee-ax
"""Private typed selection observation inside the exact pinned upstream child.

This is loaded in the selected interpreter, not imported by the MCP controller.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from mcp.types import ToolAnnotations
from pydantic import BaseModel

if TYPE_CHECKING:
    # The pinned runtime dependencies are intentionally not installed in the
    # separate controller's package. Type the exact inspected boundary here.
    class JupyterKernelClient:
        """Exact cached identity interface of the pinned underlying class."""

        @property
        def id(self) -> str | None:
            """Return only cached identity."""

    class _Manager(Protocol):
        def __contains__(self, name: str) -> bool: ...
        def get_current_notebook(self) -> str | None: ...
        def get_notebook_path(self, name: str) -> str | None: ...
        def get_kernel(self, name: str) -> object: ...

    from collections.abc import Callable

    from mcp.server import FastMCP

    notebook_manager: _Manager
    mcp: FastMCP
    serve: Callable[[], None]

else:
    from jupyter_kernel_client import JupyterKernelClient
    from jupyter_mcp_server.cli.cli import serve
    from jupyter_mcp_server.server import mcp, notebook_manager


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


def main() -> None:
    """Run the pinned upstream CLI with the private typed observer."""
    # Not exposed by the outer controller's public tool filter.
    _ = mcp.tool(
        name="_jupyter_live_document_selection_v1",
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )(selection)
    serve()


if __name__ == "__main__":
    main()
