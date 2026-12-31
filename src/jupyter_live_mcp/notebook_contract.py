# Copyright (c) 2026 jlee-ax
"""Notebook operations shared by the public MCP host and the selected runtime."""

from __future__ import annotations

from copy import deepcopy
from typing import Final

from mcp.types import Tool, ToolAnnotations

UNBOUND_TOOLS: Final = frozenset(
    {"list_files", "list_kernels", "list_notebooks", "use_notebook", "execute_code"}
)
READ_ONLY_NOTEBOOK_TOOLS: Final = frozenset(
    {"list_files", "list_kernels", "list_notebooks", "read_notebook", "read_cell"}
)


def _field(kind: str, description: str, **constraints: object) -> dict[str, object]:
    return {"type": kind, "description": description, **constraints}


def _optional(description: str) -> dict[str, object]:
    return {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "default": None,
        "description": description,
    }


def _tool(
    name: str,
    description: str,
    result: str | None,
    **fields: dict[str, object],
) -> Tool:
    # Omission and an explicit null are different on this wire. A field
    # without a default is required, even when an empty value is allowed.
    # Keep the pinned order of both fields and validation keywords. The
    # SDK reports the first failing constraint, e.g. enum before type.
    properties: dict[str, object] = {}
    for key, original in fields.items():
        field = deepcopy(original)
        field["title"] = key.replace("_", " ").title()
        properties[key] = dict(sorted(field.items()))
    schema: dict[str, object] = {"properties": properties}
    required = [key for key, field in fields.items() if "default" not in field]
    if required:
        schema["required"] = required
    schema.update(title=f"{name}Arguments", type="object")
    output = None
    if result is not None:
        output = {
            "properties": {"result": {"description": result, "title": "Result", "type": "string"}},
            "required": ["result"],
            "title": f"{name}Output",
            "type": "object",
        }
    title = (
        "Insert and Execute Code Cell"
        if name == "insert_execute_code_cell"
        else name.replace("_", " ").title()
    )
    return Tool(
        name=name,
        description=description,
        inputSchema=schema,
        outputSchema=output,
        annotations=(
            ToolAnnotations(title=title, readOnlyHint=True)
            if name in READ_ONLY_NOTEBOOK_TOOLS
            else ToolAnnotations(title=title, destructiveHint=True)
        ),
    )


def notebook_tools() -> list[Tool]:
    """Build fresh base schemas before host-specific receipts and revision guards."""
    alias = _field("string", "Notebook alias in this connection.")
    target = _optional("A connected alias. Omit to use the active notebook.")
    start = _field("integer", "Zero-based first item to return.", default=0, minimum=0)
    index = _field("integer", "Zero-based cell position.", minimum=0)
    position = _field("integer", "Insert before this index, or append with -1.", minimum=-1)
    source = _field("string", "Complete cell source.")
    timeout = _field("integer", "Seconds to wait. Zero uses the default.", default=0)
    return [
        _tool(
            "list_files",
            "List project entries relative to the Jupyter root.",
            "Page of paths, entry types, sizes and modification times.",
            path=_field("string", "Directory relative to the project root.", default=""),
            max_depth=_field("integer", "Directory depth.", default=1, minimum=0, maximum=3),
            start_index=start,
            limit=_field("integer", "Page size. Zero returns all matches.", default=25, minimum=0),
            pattern=_field("string", "Optional glob for matching paths.", default=""),
        ),
        _tool(
            "list_kernels",
            "Inspect the kernels available in this session.",
            "Kernel identifiers and current activity.",
        ),
        _tool(
            "use_notebook",
            "Connect to or create a notebook and make its alias active.",
            "Selection status and notebook information.",
            notebook_name=alias,
            notebook_path=_field("string", "Notebook path relative to the project root."),
            mode=_field("string", "Open or create.", default="connect", enum=["connect", "create"]),
            # The original API permits omission here but rejects an explicit null.
            kernel_id=_field("string", "Existing kernel to select.", default=None),
        ),
        _tool(
            "list_notebooks",
            "List connected notebooks and the current selection.",
            "Aliases, paths, kernels and activity.",
        ),
        _tool(
            "restart_notebook",
            "Restart the named notebook's kernel. In-memory state will be lost.",
            "Kernel restart status.",
            notebook_name=alias,
        ),
        _tool(
            "unuse_notebook",
            "Release a connected notebook alias.",
            "Release status and remaining selection.",
            notebook_name=alias,
        ),
        _tool(
            "read_notebook",
            "Read a page of cells from a connected notebook.",
            "Notebook cells in the requested format.",
            notebook_name=alias,
            response_format=_field(
                "string", "Level of detail.", default="brief", enum=["brief", "detailed"]
            ),
            start_index=start,
            limit=_field(
                "integer", "Cell count. Zero returns all remaining cells.", default=20, minimum=0
            ),
        ),
        _tool(
            "insert_cell",
            "Insert a new cell without executing it.",
            "Insertion status and cell count.",
            cell_index=position,
            cell_type=_field("string", "Kind of cell to insert.", enum=["code", "markdown"]),
            cell_source=source,
            notebook_name=target,
        ),
        _tool(
            "overwrite_cell_source",
            "Replace the entire source of an existing cell.",
            "Replacement status and source change.",
            cell_index=index,
            cell_source=source,
            notebook_name=target,
        ),
        _tool(
            "edit_cell_source",
            "Replace matching text within a cell.",
            "Edit status and source change.",
            cell_index=index,
            old_string=_field("string", "Exact source text to match."),
            new_string=_field("string", "Text to insert in its place."),
            replace_all=_field("boolean", "Replace every occurrence.", default=False),
            notebook_name=target,
        ),
        _tool(
            "execute_cell",
            "Execute a code cell in the active notebook and return its outputs.",
            None,
            cell_index=index,
            timeout=timeout,
            stream=_field("boolean", "Request progress while the cell runs.", default=False),
            progress_interval=_field("integer", "Seconds between progress updates.", default=5),
        ),
        _tool(
            "insert_execute_code_cell",
            "Insert and execute a code cell in the active notebook.",
            None,
            cell_index=position,
            cell_source=source,
            timeout=timeout,
        ),
        _tool(
            "read_cell",
            "Return one cell's source and optionally its saved outputs.",
            None,
            cell_index=index,
            include_outputs=_field("boolean", "Include code cell outputs.", default=True),
            notebook_name=target,
        ),
        _tool(
            "delete_cell",
            "Delete the specified cells from a notebook.",
            "Removal status and any requested source.",
            cell_indices=_field(
                "array", "Zero-based cell positions.", items={"type": "integer"}, minItems=1
            ),
            include_source=_field("boolean", "Return deleted source.", default=True),
            notebook_name=target,
        ),
        _tool(
            "clear_cell_output",
            "Clear the outputs of one code cell.",
            "Number of outputs removed.",
            cell_index=index,
            notebook_name=target,
        ),
        _tool(
            "move_cell",
            "Move an existing cell within its notebook.",
            "Move status and updated position.",
            source_index=index,
            target_index=index,
            notebook_name=target,
        ),
        _tool(
            "execute_code",
            "Run a snippet in the selected kernel without adding a notebook cell.",
            None,
            code=_field("string", "Source to run once."),
            timeout=_field("integer", "Seconds to wait. Zero uses the default.", default=30),
            kernel_id=_optional("Existing kernel ID. Omit for the active kernel."),
        ),
    ]


NOTEBOOK_TOOLS: Final = frozenset(tool.name for tool in notebook_tools())
