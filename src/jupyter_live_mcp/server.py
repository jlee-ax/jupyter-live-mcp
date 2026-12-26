# Copyright (c) 2026 jlee-ax
"""Expose management tools immediately and notebook tools after selection."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import anyio
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool
from pydantic import JsonValue, ValidationError

from jupyter_live_mcp import __version__
from jupyter_live_mcp.backend import BackendConnection
from jupyter_live_mcp.controller import Controller
from jupyter_live_mcp.runtime import SessionManager

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


@asynccontextmanager
async def lifespan(_server: Server[Controller, None]) -> AsyncGenerator[Controller]:
    """Keep the controller and backend transport inside one async lifespan."""
    runtime = SessionManager()
    try:
        async with anyio.create_task_group() as tasks:
            backend = BackendConnection(tasks)
            controller = Controller(backend, runtime)
            _ = tasks.start_soon(controller.supervise_backend)
            _ = tasks.start_soon(controller.tool_changes.run)
            try:
                yield controller
            finally:
                # Closing the MCP transport preserves the shared Jupyter process and kernel.
                with anyio.CancelScope(shield=True):
                    await backend.stop()
                    await controller.close_documents()
                # Drain the lifecycle observer (including any bounded native
                # worker) before releasing cooperative runtime ownership.
                tasks.cancel_scope.cancel()
    finally:
        # Release cooperative ownership only after the backend's task group has exited.
        with anyio.CancelScope(shield=True):
            await runtime.detach()


def create_server() -> Server[Controller, None]:
    """Keep the SDK validation cache and request handlers connection-local."""
    server = Server[Controller, None](
        "jupyter-live-mcp",
        version=__version__,
        lifespan=lifespan,
        instructions=(
            "Before starting Jupyter, discover environments and ask the user which Python to use. "
            "Only start or attach after explicit selection of project and Python. To resume, "
            "list preserved sessions, then attach the explicitly selected verified session. "
            "Never replace a session after a failed attach. Creation and package installation "
            "require the user's request. Never stop or restart a kernel unless asked. "
            "After startup, list tools again. After exact backend retirement only verified "
            "ordinary reads may remain; do not create a replacement or retry execution. "
            "Use MCP for all notebook edits and read cells before "
            "and after changing them. Default to code cells. Never reveal authentication tokens."
        ),
    )

    # The pinned SDK's old-style list wrapper synchronously replaces its
    # validation cache after the handler returns. Keep evaluations for this
    # connection ordered through return, including any async notice settlement.
    # This is not the controller ownership lock or a shared daemon lock.
    inventory_lock = anyio.Lock()

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        """Return one ordered evaluated inventory and record its actual visible surface."""
        context = server.request_context
        controller = context.lifespan_context
        async with inventory_lock:
            before = controller.tool_changes.watermark
            tools = controller.tools()
            controller.tool_changes.bind(
                context.session.send_tool_list_changed, controller.tools, inventory=tools
            )
            scheduled = controller.tool_changes.watermark
            if scheduled > before:
                # This exact evaluation (including an SDK cache fill) produced
                # a new invalidation. Settle it before returning the list, not
                # after a host may have closed. An unchanged list does not wait
                # on a separate pending autonomous event.
                await controller.tool_changes.drain_through(scheduled)
            return tools

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, JsonValue]) -> CallToolResult:
        """Return bounded operation errors through MCP without raw process output."""
        context = server.request_context
        controller = context.lifespan_context
        controller.tool_changes.bind(context.session.send_tool_list_changed, controller.tools)
        try:
            return await controller.call(name, arguments)
        except (RuntimeError, OSError, TimeoutError, ValidationError) as error:
            return CallToolResult(
                content=[TextContent(type="text", text=str(error))],
                isError=True,
            )

    return server


async def serve() -> None:
    """Serve the environment-selection controller over standard input/output."""
    server = create_server()
    async with stdio_server() as (reader, writer):
        await server.run(
            reader,
            writer,
            server.create_initialization_options(
                notification_options=NotificationOptions(tools_changed=True),
            ),
        )
