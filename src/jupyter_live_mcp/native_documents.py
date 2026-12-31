# Copyright (c) 2026 jlee-ax
"""Local document creation and public notebook responses for the native controller."""

from __future__ import annotations

import json
import os
import secrets
from difflib import unified_diff
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from mcp.types import CallToolResult, TextContent

from jupyter_live_mcp.document_provenance import matching_identity, physical_id
from jupyter_live_mcp.runtime_models import SessionRuntimeError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue


def text_result(text: str) -> CallToolResult:
    """Preserve both negotiated representations of a text result."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)], structuredContent={"result": text}
    )


def tool_error(tool: str, message: str) -> CallToolResult:
    """Report a notebook error without a result object."""
    return CallToolResult(
        content=[TextContent(type="text", text=f"Error executing tool {tool}: {message}")],
        isError=True,
    )


def disconnected(name: str, aliases: list[str]) -> CallToolResult:
    """Keep named selection failures distinct from a transport failure."""
    return text_result(
        f"Notebook '{name}' is not connected. All currently connected notebooks: {sorted(aliases)}"
    )


def edit_result(action: str, response: dict[str, JsonValue]) -> CallToolResult:
    """Render the actual before and after sources of a confirmed change."""
    if isinstance(error := response.get("error"), str):
        return tool_error(action, error)
    if isinstance(text := response.get("text"), str):
        return text_result(text)
    before, after = response.get("before"), response.get("after")
    verb, index = response.get("verb"), response.get("cell_index")
    if (
        not isinstance(before, str)
        or not isinstance(after, str)
        or verb not in ("edited", "overwritten")
        or type(index) is not int
    ):
        message = "Document change could not be confirmed. Read the live cell before continuing."
        raise SessionRuntimeError(message)
    summary = f"Cell {index} {verb} successfully"
    changes = "\n".join(unified_diff(before.splitlines(), after.splitlines(), lineterm=""))
    if not changes:
        return text_result(summary + " - no changes detected")
    return text_result(f"{summary}!\n\n```diff\n{changes}\n```")


def inventory(paths: Mapping[str, str], current: str | None, kernel: str) -> CallToolResult:
    """List only this host's notebook aliases on its verified running kernel."""
    if not paths:
        return text_result(
            "No managed notebooks. Use the use_notebook tool to manage notebooks first."
        )
    rows = ["Name\tPath\tKernel_ID\tKernel_Status\tActivate"]
    for name, path in sorted(paths.items()):
        active = "✓" if current == name else ""
        rows.append(f"{name}\t{path}\t{kernel}\talive\t{active}")
    return text_result("\n".join(rows))


def activation(
    name: str, kernel: str, previous: str | None, total: int, table: str
) -> CallToolResult:
    """Build a summary from the verified live preview without parsing a tool reply."""
    if previous is None:
        status = (
            f"[INFO] Connected to kernel '{kernel}'.\n"
            f"[INFO] Successfully activate notebook '{name}'."
        )
    elif previous == name:
        return text_result(f"Notebook '{name}' is already activated now. DO NOT REACTIVATE AGAIN.")
    else:
        status = f"[INFO] Reactivating notebook '{name}' and deactivating '{previous}'."
    return text_result(
        f"{status}\n\nNotebook has {total} cells.\nShowing first {min(20, total)} cells:\n\n{table}"
    )


def _create_at(directory: int, name: str) -> int:
    # Publish a complete file in one no-replace operation. A concurrent creator
    # wins without either truncation or a partially written destination.
    temporary = f".live-{secrets.token_hex(16)}.tmp"
    fd = os.open(
        temporary, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    try:
        try:
            cell: dict[str, JsonValue] = {
                "cell_type": "code",
                "id": secrets.token_hex(8),
                "source": "",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
            }
            book: dict[str, JsonValue] = {
                "cells": [cell],
                "metadata": {},
                "nbformat": 4,
                "nbformat_minor": 5,
            }
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
                json.dump(book, stream, indent=1)
                stream.flush()
                os.fsync(fd)
            os.link(
                temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False
            )
        finally:
            os.unlink(temporary, dir_fd=directory)
    except BaseException:
        os.close(fd)
        raise
    return fd


def create_document(root: Path, relative: str) -> int:
    """Create a local notebook exactly once and keep the original descriptor."""
    path = PurePosixPath(relative)
    if (
        path.is_absolute()
        or path.suffix != ".ipynb"
        or str(path) != relative
        or "\\" in relative
        or "\x00" in relative
        or any(part.startswith(".") for part in path.parts)
        or root.resolve(strict=True) != root
    ):
        message = "New notebook must be a relative .ipynb path within the selected project."
        raise SessionRuntimeError(message)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, flags)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = _create_at(parent, path.name)
    except FileExistsError:
        message = "Notebook path already exists. Use connect instead of create."
        raise SessionRuntimeError(message) from None
    finally:
        os.close(parent)
    try:
        if matching_identity(root, relative, physical_id(os.fstat(fd))):
            return fd
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    message = "Notebook created, but its identity changed before activation. Check the path."
    raise SessionRuntimeError(message)
