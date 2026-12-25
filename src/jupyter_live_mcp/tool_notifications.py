# Copyright (c) 2026 jlee-ax
"""Bound one MCP tool-inventory invalidation sender to its controller lifespan."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Final, cast

import anyio
from mcp.types import ListToolsResult

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.types import Tool
    from pydantic import JsonValue

_NOTIFICATION_TIMEOUT: Final = 0.5
_LOG = logging.getLogger(__name__)


class ToolChangeNotifier:
    """Coalesce actual visible transitions without blocking kernel ownership or recovery."""

    def __init__(self) -> None:
        """No host session exists until the first initialized request."""
        self._send: Callable[[], Awaitable[None]] | None = None
        self._tools: Callable[[], list[Tool]] | None = None
        self._last: tuple[str, ...] | None = None
        self._unknown_list: bool = False
        self._changed: anyio.Event = anyio.Event()
        self._scheduled: int = 0
        self._settled: int = 0
        self._settlement: anyio.Event = anyio.Event()
        self._closed: bool = False

    @property
    def watermark(self) -> int:
        """Capture already scheduled transitions without evaluating the surface again."""
        return self._scheduled

    async def drain_through(self, watermark: int) -> None:
        """Wait for this recorded watermark, never initiate or retry a send."""
        # A newer unrelated autonomous transition may legitimately occur
        # later. The single worker bounds each actual cancellable send.
        while self._settled < watermark:
            await self._settlement.wait()

    @staticmethod
    def _canonical(value: JsonValue) -> str:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )

    @staticmethod
    def _snapshot(tools: list[Tool]) -> tuple[str, ...]:
        # Include all advertised schemas and annotations, not only names.
        return tuple(
            ToolChangeNotifier._canonical(
                cast("JsonValue", tool.model_dump(mode="json", by_alias=True, exclude_none=True))
            )
            for tool in tools
        )

    @staticmethod
    def _result_snapshot(tools: list[Tool]) -> tuple[str, ...]:
        # Independently fingerprint the actual SDK list response format if
        # the per-tool observation failed, without evaluating discovery again.
        value = cast(
            "dict[str, JsonValue]",
            json.loads(
                ListToolsResult(tools=tools).model_dump_json(by_alias=True, exclude_none=True)
            ),
        )
        items = value.get("tools")
        if not isinstance(items, list):
            message = "Invalid encoded tool inventory."
            raise TypeError(message)
        return tuple(ToolChangeNotifier._canonical(item) for item in items)

    def _capture(self, tools: list[Tool], *, from_list: bool) -> tuple[str, ...] | None:
        try:
            return self._snapshot(tools)
        except Exception:  # noqa: BLE001 - use independent result representation
            try:
                return self._result_snapshot(tools)
            except Exception:  # noqa: BLE001 - ancillary inventory cannot reject the host
                if from_list:
                    # A real evaluated list exists, but its fingerprint is
                    # unknown. The next proven snapshot must invalidate it
                    # conservatively once, even if the older fingerprint agrees.
                    self._unknown_list = True
                return None

    def bind(
        self,
        send: Callable[[], Awaitable[None]],
        tools: Callable[[], list[Tool]],
        *,
        inventory: list[Tool] | None = None,
    ) -> None:
        """Bind one host; any actual evaluated inventory is also an observation."""
        first = self._send is None
        if first:
            self._send = send
            self._tools = tools
        elif send != self._send or tools != self._tools:
            message = "Tool notification context changed within one connection."
            raise RuntimeError(message)
        if first or inventory is not None:
            try:
                # The actual evaluated list is reused, with no second discovery.
                evaluated = inventory if inventory is not None else tools()
            except Exception:  # noqa: BLE001 - ancillary discovery must not cancel the owner
                current = None
            else:
                current = self._capture(evaluated, from_list=inventory is not None)
            if current is None:
                _LOG.warning(
                    "Initial tool inventory could not be evaluated."
                    if first
                    else "Listed tool inventory could not be evaluated."
                )
            else:
                self._record(current)

    def observe(self) -> None:
        """Invalidate a proved changed or previously unverified evaluated inventory."""
        tools = self._tools
        if self._closed or tools is None:
            return
        try:
            evaluated = tools()
        except Exception:  # noqa: BLE001 - notification proof must not cancel the owner
            current = None
        else:
            current = self._capture(evaluated, from_list=False)
        if current is None:
            _LOG.warning("Tool inventory change could not be evaluated.")
            return
        self._record(current)

    def _record(self, current: tuple[str, ...]) -> None:
        # An initial known snapshot is silent unless a previously evaluated
        # list could not be fingerprinted by either path. That single generic
        # invalidation makes no exact assertion about what changed.
        changed = self._unknown_list or (self._last is not None and current != self._last)
        self._last = current
        self._unknown_list = False
        if changed and not self._closed:
            self._scheduled += 1
            self._changed.set()

    def _settle(self, watermark: int) -> None:
        if watermark > self._settled:
            self._settled = watermark
            previous = self._settlement
            self._settlement = anyio.Event()
            previous.set()

    async def run(self) -> None:
        """One bounded sender; settle only its captured, possibly coalesced work."""
        try:
            while True:
                await self._changed.wait()
                # No await between capture and replacing the event: a new
                # transition during a send stays queued in the new generation.
                watermark = self._scheduled
                self._changed = anyio.Event()
                try:
                    await self._deliver()
                finally:
                    self._settle(self._scheduled if self._closed else watermark)
        finally:
            # The sender is terminal. Wake any waiters without reviving work,
            # including a pending generation that was never sent.
            self._closed = True
            self._settle(self._scheduled)

    async def _deliver(self) -> None:
        send = self._send
        if self._closed or send is None:
            return
        try:
            with anyio.move_on_after(_NOTIFICATION_TIMEOUT) as deadline:
                # A notification carries no stale epoch/state; the host reads
                # the current inventory. A timeout never retries this event.
                await send()
            if deadline.cancel_called:
                _LOG.warning("Tool inventory notification delivery timed out.")
        except (anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.EndOfStream):
            self._closed = True
        except Exception:  # noqa: BLE001 - ancillary host callback isolation
            # A closed, malformed or otherwise failed host delivery never
            # cancels the selected owner. Cancellation itself still propagates.
            # The current event is not retried; only a new proved change
            # or unverified evaluated inventory can schedule another.
            _LOG.warning("Tool inventory notification delivery failed.")
