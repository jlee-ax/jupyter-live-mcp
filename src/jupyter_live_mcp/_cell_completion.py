# Copyright (c) 2026 jlee-ax
"""Completion-driven cell execution for the pinned Jupyter MCP child."""

from __future__ import annotations

import asyncio
import math
import time
from contextvars import ContextVar
from copy import deepcopy
from threading import Lock
from typing import TYPE_CHECKING, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Callable


class _Notebook(Protocol):
    def execute_cell(self, index: int, kernel: object, /) -> object: ...


def _observe_failure(task: asyncio.Task[object]) -> None:
    """Retrieve late exceptions from a thread that outlived its caller."""
    if not task.cancelled():
        _ = task.exception()


class _DispatchTimeoutError(RuntimeError):
    """The cell was never dispatched, so an unrelated kernel must not be interrupted."""

    def __init__(self) -> None:
        super().__init__("[TIMEOUT ERROR: Cell expired before execution began]")


class _Progress:
    """Sample only this call's output hook, never another writer's document state."""

    def __init__(self) -> None:
        self.lock: Lock = Lock()
        self.outputs: list[object] = []

    def snapshot(self) -> list[object] | None:
        # The pinned hook mutates existing slots for update_display_data.
        # Never wait on the worker when processing a deadline.
        if not self.lock.acquire(blocking=False):
            return None
        try:
            return deepcopy(self.outputs)
        finally:
            self.lock.release()


_active: ContextVar[_CellRun | None] = ContextVar("managed_cell", default=None)


def admit_cell_request() -> None:
    """Admit a request only after the pinned client obtains the interactive lock."""
    run = _active.get()
    if run is not None:
        run.dispatch()


def collect_cell_output(
    hook: Callable[[list[object], object], set[int]], outputs: list[object], message: object
) -> set[int]:
    """Run the pinned notebook hook once, preserving its exact return value."""
    run = _active.get()
    if run is None or run.progress is None:
        return hook(outputs, message)
    with run.progress.lock:
        changed = hook(outputs, message)
        run.progress.outputs = outputs
        return changed


class _CellRun:
    """Separate thread admission, kernel dispatch and worker completion."""

    def __init__(self, seconds: float, progress: _Progress | None = None) -> None:
        self._lock: Lock = Lock()
        self._entered: bool = False
        self._dispatched: bool = False
        self._withdrawn: bool = False
        self._deadline: float = time.monotonic() + seconds
        self.progress: _Progress | None = progress

    def launch(
        self,
        notebook: _Notebook,
        index: int,
        kernel: object,
        track: Callable[[object, asyncio.Task[object]], None],
    ) -> asyncio.Task[object]:
        def execute() -> object:
            with self._lock:
                self._check_admission()
                self._entered = True
            token = _active.set(self)
            try:
                return notebook.execute_cell(index, kernel)
            finally:
                _active.reset(token)

        # Even with eager tasks, the tracker must accept the job before any worker runs.
        ready = asyncio.Event()

        async def tracked() -> object:
            _ = await ready.wait()
            return await asyncio.to_thread(execute)

        job = asyncio.create_task(tracked())
        job.add_done_callback(_observe_failure)
        try:
            track(kernel, job)
        except BaseException:
            _ = job.cancel()
            raise
        ready.set()
        return job

    def _check_admission(self) -> None:
        if self._withdrawn or time.monotonic() >= self._deadline:
            raise _DispatchTimeoutError

    def dispatch(self) -> None:
        with self._lock:
            self._check_admission()
            if self._dispatched:
                message = "A managed cell cannot dispatch twice."
                raise RuntimeError(message)
            self._dispatched = True

    def withdraw(self, job: asyncio.Task[object]) -> bool:
        with self._lock:
            if self._dispatched:
                return False
            self._withdrawn = True
            entered = self._entered
        # A worker may still own notebook state while waiting for the kernel
        # client. Keep it tracked until it actually returns, even if unsent.
        if not entered:
            _ = job.cancel()
        return True


async def wait_for_cell(
    notebook: _Notebook,
    cell_index: int,
    kernel: object,
    timeout_seconds: float = 300,
    *,
    track: Callable[[object, asyncio.Task[object]], None],
) -> None:
    """Wake on completion without cancelling an executing thread or retrying it.

    The original tool still opens and drains the document connection, runs its
    hooks, reads final outputs, and handles timeouts (including interrupt).
    A cancelled asyncio wrapper cannot stop a running kernel. Keep the original
    busy tracker bound to the actual job even if the waiter goes away.
    """
    if timeout_seconds <= 0:
        raise _DispatchTimeoutError
    run = _CellRun(timeout_seconds)
    job = run.launch(notebook, cell_index, kernel, track)
    try:
        _, pending = await asyncio.wait({job}, timeout=timeout_seconds)
        if pending:
            if run.withdraw(job):
                raise _DispatchTimeoutError
            raise TimeoutError
        _ = job.result()
    finally:
        _ = run.withdraw(job)


class _Kernel(Protocol):
    def interrupt(self) -> None: ...


def _outputs(record: object) -> list[object]:
    if isinstance(record, dict):
        value = cast("dict[str, object]", record).get("outputs")
        if isinstance(value, list):
            return cast("list[object]", value)
    return []


def _timed_out(kernel: _Kernel, elapsed: float, events: list[object]) -> list[object]:
    events.append(f"[TIMEOUT at {elapsed:.1f}s: Cancelling execution]")
    try:
        kernel.interrupt()
    except Exception:  # noqa: BLE001 - failed interrupts do not imply a stopped cell
        return events
    events.append("[Sent interrupt signal to kernel]")
    return events


class CellStream:
    """Collect progress and the current execution's terminal response."""

    def __init__(
        self,
        track: Callable[[object, asyncio.Task[object]], None],
        extract: Callable[[object], object],
    ) -> None:
        """Keep all sampling state local to this single execution."""
        self._track: Callable[[object, asyncio.Task[object]], None] = track
        self._extract: Callable[[object], object] = extract
        self._events: list[object] = ["[PROGRESS: 0.0s elapsed, 0 outputs so far]"]
        self._previous: list[object] = []

    def _finish(self, job: asyncio.Task[object], elapsed: float) -> list[object]:
        try:
            outputs = _outputs(job.result())
            self._events.append(f"[COMPLETED in {elapsed:.1f}s]")
            for value in _new_outputs(self._previous, outputs):
                item = self._extract(value)
                if not isinstance(item, str) or item.strip():
                    self._events.append(item)
        except _DispatchTimeoutError as exc:
            self._events.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - retain prior results and the after-execute hook
            self._events.append(f"[ERROR: {exc}]")
        return self._events

    def _sample(self, progress: _Progress, elapsed: float) -> None:
        try:
            outputs = progress.snapshot()
            if outputs is None:
                return
            sample: list[object] = []
            for value in _new_outputs(self._previous, outputs):
                item = self._extract(value)
                if isinstance(item, str):
                    sample.append(f"[{elapsed:.1f}s] {item}")
                else:
                    sample.extend((f"[{elapsed:.1f}s]", item))
        except Exception:  # noqa: BLE001 - progress must not disable the timeout or final reply
            return
        self._events.extend(sample)
        self._previous = outputs

    async def run(
        self,
        notebook: _Notebook,
        index: int,
        kernel: _Kernel,
        seconds: float,
        interval: int,
    ) -> list[object]:
        """Retain progress for long cells and wake immediately on the final reply."""
        if interval <= 0 or seconds <= 0:
            message = "Streaming requires a positive timeout and progress interval."
            raise ValueError(message)
        observed = _Progress()
        clock = asyncio.get_running_loop().time
        start = clock()
        run = _CellRun(seconds, observed)
        job = run.launch(notebook, index, kernel, self._track)
        try:
            progress = interval
            while True:
                remaining = seconds - (clock() - start)
                done, _ = await asyncio.wait({job}, timeout=min(1.0, max(0.0, remaining)))
                elapsed = clock() - start
                if done:
                    return self._finish(job, elapsed)
                if elapsed >= seconds:
                    if run.withdraw(job):
                        self._events.append(str(_DispatchTimeoutError()))
                        return self._events
                    return _timed_out(kernel, elapsed, self._events)
                self._sample(observed, elapsed)
                if elapsed >= progress:
                    self._events.append(
                        f"[PROGRESS: {elapsed:.1f}s elapsed, {len(self._previous)} outputs so far]"
                    )
                    progress += interval
        finally:
            _ = run.withdraw(job)


def _display_slot(output: object) -> object:
    # nbmodel removes the protocol-only transient display id when it saves
    # a slot. Ignore that field, while retaining data, metadata and position.
    if not isinstance(output, dict):
        return output
    fields = cast("dict[str, object]", output)
    if "transient" not in fields:
        return fields
    return {key: value for key, value in fields.items() if key != "transient"}


def same_json_value(left: object, right: object, *, signed_zero: bool = False) -> bool:
    """Compare finite JSON trees, keeping CRDT numbers distinct from booleans."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if (isinstance(left, float) and not math.isfinite(left)) or (
        isinstance(right, float) and not math.isfinite(right)
    ):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        a, b = cast("dict[str, object]", left), cast("dict[str, object]", right)
        return a.keys() == b.keys() and all(
            same_json_value(v, b[k], signed_zero=signed_zero) for k, v in a.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        x, y = cast("list[object]", left), cast("list[object]", right)
        return len(x) == len(y) and all(
            same_json_value(v, y[i], signed_zero=signed_zero) for i, v in enumerate(x)
        )
    if (
        signed_zero
        and isinstance(left, int | float)
        and isinstance(right, int | float)
        and left == right == 0
    ):
        return math.copysign(1, left) == math.copysign(1, right)
    return left == right


def _new_outputs(previous: list[object], current: list[object]) -> list[object]:
    # A stream or update_display_data may update a slot without appending one.
    return [
        v
        for i, v in enumerate(current)
        if i >= len(previous) or not same_json_value(_display_slot(previous[i]), _display_slot(v))
    ]
