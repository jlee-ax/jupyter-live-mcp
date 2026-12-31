# Copyright (c) 2026 jlee-ax
"""Install only the exact trusted document adapter into private managed state."""

from __future__ import annotations

import errno
import hashlib
import importlib.resources
import json
import os
import secrets
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

from jupyter_live_mcp.document_provenance import (
    lock_owner,
    owner_lock_conflicts,
    owner_lock_format,
    owner_record,
)
from jupyter_live_mcp.runtime_models import SessionRuntimeError

DOCUMENT_PROFILE: Final = "local-document-v1"
DOCUMENT_OWNER_FILE: Final = "document-owner"
DOCUMENT_SERVER_MODULE: Final = "jupyter_live_document_runtime_v1"
DOCUMENT_PROVENANCE_MODULE: Final = "jupyter_live_document_provenance_v1"
DOCUMENT_ROUTE: Final = "/_jupyter-live/document-v1"
DOCUMENT_OWNER_HEADER: Final = "X-Jupyter-Live-Document-Owner"
DOCUMENT_CHILD_TOOL: Final = "_jupyter_live_document_selection_v1"
DOCUMENT_GROUP_TOOL: Final = "_jupyter_live_document_selections_v1"
DOCUMENT_RESTORE_TOOL: Final = "_jupyter_live_restore_selection_v1"
DOCUMENT_SNAPSHOT_TOOL: Final = "_jupyter_live_execute_snapshot_v1"
_MAX_OWNER_BYTES: Final = 128

_VERSIONS: Final = {
    "jupyter-server": "2.21.3",
    "jupyter-client": "8.10.0",
    "ipykernel": "7.4.0",
    "jupyter-server-nbmodel": "0.2.10",
    "jupyterlab": "4.7.0",
    "jupyter-server-ydoc": "2.4.2",
    "jupyter-server-fileid": "0.10.0",
    "jupyter-ydoc": "3.5.0",
    "pycrdt": "0.13.1",
    "jupyter-events": "0.12.1",
    "jupyter-mcp-server": "1.1.4",
    "jupyter-kernel-client": "1.2.1",
    "jupyter-nbmodel-client": "1.5.1",
    "code-sandboxes": "0.17.0",
    "mcp": "1.30.0",
}
_VERSION_PROBE: Final = """
import json, sys
from importlib.metadata import version
print(json.dumps({p:version(p) for p in sys.argv[1:]}))
"""
_SOURCES: Final = (
    "document_provenance.py",
    "document_server_runtime.py",
    "document_backend_observer.py",
)
# Read and hash the same bytes that are executed in the selected interpreter.
# No user path imports, sys.path modification, or global installation.
_VERIFIED_LOAD: Final = """
import hashlib, sys, types
from pathlib import Path
def load_document_module(name, path, digest):
    source = Path(path).read_bytes()
    if hashlib.sha256(source).hexdigest() != digest:
        raise RuntimeError("Managed document adapter source differs")
    module = types.ModuleType(name)
    module.__file__ = path
    sys.modules[name] = module
    exec(compile(source, path, "exec"), module.__dict__)
    return module
"""
_MODEL_EXPORT: Final = """
from threading import local

# The pinned model takes its lock before exporting. Group only the reads of
# one integrated cell. YNotebook.get can repair duplicate IDs between cells,
# and each repair must keep its own transaction and notification.
_export = local()
class ManagedNotebook(model.YNotebook):
    def get(self, deduplicate=True):
        previous = getattr(_export, "document", None)
        _export.document = self
        try:
            return super().get(deduplicate=deduplicate)
        finally:
            _export.document = previous

    def _cell_to_py(self, ycell, meta=None):
        if (meta is not None and getattr(_export, "document", None) is self
                and type(ycell) is model.pycrdt.Map):
            with ycell.doc.transaction():
                return super()._cell_to_py(ycell, meta)
        return super()._cell_to_py(ycell, meta)

# Replace only the factory used when this isolated client creates a model.
model.YNotebook = ManagedNotebook
"""
_CHILD_BOOTSTRAP: Final = (
    _VERIFIED_LOAD
    + """
# Only import the SDK while the selected server is starting. A real
# initialize request after verification opens the gate. Never consume it.
import mcp
if not sys.stdin.buffer.peek(1):
    raise SystemExit(0)
path, digest = sys.argv[1:3]
sys.argv = [path, *sys.argv[3:]]
observer = load_document_module("jupyter_live_managed_observer", path, digest)
from functools import partial, wraps
from jupyter_kernel_client.wsclient import KernelWebSocketClient
from jupyter_mcp_server.tools import execute_cell_tool as cells
from jupyter_mcp_server.utils import is_kernel_busy
from jupyter_nbmodel_client import model
"""
    + _MODEL_EXPORT
    + """

# Installed once in this pinned child. Only the current cell worker has
# an active gate. Other clients and execute_code keep their original path.
send = KernelWebSocketClient.execute
@wraps(send)
def checked_send(*args, **kwargs):
    admit_cell_request()
    return send(*args, **kwargs)

def track_cell(kernel, job):
    if is_kernel_busy(kernel):
        raise RuntimeError("A previous cell is still running on this kernel.")
    cells.track_pending_execution(kernel, job)

KernelWebSocketClient.execute = checked_send
model.output_hook = partial(collect_cell_output, model.output_hook)
cells.execute_cell_with_forced_sync = partial(wait_for_cell, track=track_cell)

class ManagedCell(cells.ExecuteCellTool):
    async def execute(self, *args, **options):
        if (args or not options.get("stream")
                or options.get("mode") != cells.ServerMode.MCP_SERVER):
            try:
                return await super().execute(*args, **options)
            except _DispatchTimeoutError as exc:
                return [str(exc)]
        kernel = options["ensure_kernel_alive_fn"]()
        await cells.wait_for_kernel_idle(kernel, max_wait_seconds=30)
        manager = options["notebook_manager"]
        alias = manager.get_current_notebook() or "default"
        kernel_id = manager.get_kernel_id(alias) or ""
        index = options["cell_index"]
        async with manager.get_current_connection() as notebook:
            if not 0 <= index < len(notebook):
                raise ValueError(
                    f"Cell index {index} out of range (notebook has {len(notebook)} cells)"
                )
            hooks = cells.HookRegistry.get_instance()
            event = dict(code=str(notebook[index].get("source", "")), kernel_id=kernel_id)
            context = await hooks.fire(cells.HookEvent.BEFORE_EXECUTE, metadata={}, **event)
            monitor = CellStream(track_cell, cells.extract_output)
            try:
                outputs = await monitor.run(
                    notebook, index, kernel,
                    options["timeout_seconds"], options["progress_interval"]
                )
            except Exception as exc:
                await hooks.fire(cells.HookEvent.AFTER_EXECUTE, metadata={}, outputs=[],
                                 error=exc, context=context, **event)
                raise
            await hooks.fire(cells.HookEvent.AFTER_EXECUTE, metadata={}, outputs=outputs,
                             error=None, context=context, **event)
            return outputs

observer.upstream.ExecuteCellTool = ManagedCell

# Read all withheld aliases in a single event-loop turn. This private operation
# calls the original typed observer without creating a client, moving the
# pointer or touching an open notebook. Saved observer bytes remain unchanged.
class SelectionGroup(observer.BaseModel):
    entries: list[dict[str, str | bool | None]]

@observer.mcp.tool(name="_jupyter_live_document_selections_v1",
                   annotations=observer.ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def selection_group(names: list[str]) -> SelectionGroup:
    if not 1 < len(names) <= 32 or len(set(names)) != len(names):
        raise ValueError("Invalid selection count")
    return SelectionGroup(entries=[observer.selection(name).model_dump() for name in names])
"""
)
_CHILD_VALIDATION: Final = """
# This process serves exactly one managed backend on the pinned MCP SDK.
# Leave the SDK handlers, tool discovery, request dispatch and result handling
# intact. Only this module binding is local to our private Python child.
import jsonschema as _stock
from mcp.server.lowlevel import server as _lowlevel

class _PreparedValidation:
    def __init__(self):
        self.checks = _checked.SchemaChecks(private=True)

    def __getattr__(self, name):
        return getattr(_stock, name)

    def validate(self, *args, **kwargs):
        if (not args and kwargs.keys() == {"instance", "schema"}
                and isinstance(kwargs["schema"], dict)
                and kwargs["schema"].get("title") in (
                    "SelectionEvidence", "SelectionGroup", "SnapshotResult")):
            try:
                if self.checks.accepts(kwargs["schema"], kwargs["instance"]):
                    return None
            except Exception:
                pass  # Preserve the original result or exception on unsupported schemas.
        return _stock.validate(*args, **kwargs)

if getattr(_lowlevel, "jsonschema", None) is _stock:
    _lowlevel.jsonschema = _PreparedValidation()
observer.main()
"""


def document_profile_supported(python: str) -> bool:
    """Check the exact installed local stack without importing Jupyter on attach."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or owner_lock_format() is None:
        return False
    try:
        # diff-guard-ok: fixed read-only metadata probe in the selected interpreter.
        process = subprocess.run(  # noqa: S603
            [python, "-I", "-c", _VERSION_PROBE, *_VERSIONS],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return cast("object", json.loads(process.stdout)) == _VERSIONS
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _source(name: str) -> bytes:
    if name not in _SOURCES:
        message = "Unknown managed document source."
        raise SessionRuntimeError(message)
    return importlib.resources.files("jupyter_live_mcp").joinpath(name).read_bytes()


def source_digest(name: str) -> str:
    """Digest of an exact bundled managed adapter source."""
    return hashlib.sha256(_source(name)).hexdigest()


def install_document_sources(state: Path) -> None:
    """Copy fixed trusted sources into the private managed runtime only."""
    for name in _SOURCES:
        source = _source(name)
        fd = os.open(state / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            _ = stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())


def native_documents_enabled() -> bool:
    """Opt in explicitly while the execution backend is being migrated."""
    return os.environ.get("JLM_EXPERIMENT_NATIVE_DOCUMENTS") == "1"


def document_server_config(state: Path) -> str:
    """Load only the verified bundled adapter bytes in the selected server."""
    provenance = str(state / "document_provenance.py")
    adapter = str(state / "document_server_runtime.py")
    # The source bytes are independently verified before executing the fixed
    # module. Keep Jupyter's real default AsyncLargeFileManager semantics.
    return "".join(
        (
            _VERIFIED_LOAD,
            "from jupyter_server.serverapp import ServerApp\n",
            "from jupyter_server.services.contents.largefilemanager import AsyncLargeFileManager\n",
            "assert ServerApp().contents_manager_class is AsyncLargeFileManager\n",
            f"load_document_module({DOCUMENT_PROVENANCE_MODULE!r}, {provenance!r}, ",
            f"{source_digest('document_provenance.py')!r})\n",
            f"_live_document = load_document_module({DOCUMENT_SERVER_MODULE!r}, {adapter!r}, ",
            f"{source_digest('document_server_runtime.py')!r})\n",
            f"_live_document.configure({str(state)!r}, native={native_documents_enabled()!r})\n",
            "c.ServerApp.contents_manager_class = _live_document.DocumentContentsManager\n",
            f"c.ServerApp.jpserver_extensions[{DOCUMENT_SERVER_MODULE!r}] = True\n",
        )
    )


# Only the experimental host uses this transitional execution connection.
# Leave the installed observer byte-identical for pre-upgrade sessions.
_NATIVE_SNAPSHOT: Final = """
import os, re
from uuid import UUID
import anyio

_channel = None
def _connect(kernel_id, generation):
    global _channel
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", generation) or str(UUID(kernel_id)) != kernel_id:
        raise ValueError("Invalid kernel identity.")
    if _channel is not None:
        selected, epoch, client = _channel
        if (selected, epoch) == (kernel_id, generation):
            return client
        _channel = None
        client.stop(shutdown_kernel=False)
    client = observer.JupyterKernelClient(server_url=os.environ["JUPYTER_URL"],
                                          token=os.environ["JUPYTER_TOKEN"], kernel_id=kernel_id)
    if not client.has_kernel or client.id != kernel_id:
        raise RuntimeError("Original kernel unavailable.")
    client.start()
    _channel = (kernel_id, generation, client)
    return client

async def _native_snapshot(alias: str, kernel_id: str, source: str, seconds: int,
                           generation: str) -> observer.SnapshotResult:
    def run():
        kernel = _connect(kernel_id, generation)
        if not alias or kernel.id != kernel_id:
            raise RuntimeError("The selected kernel changed.")
        return observer.SnapshotResult.model_validate(kernel.execute(source, timeout=seconds),
                                                       strict=True)
    return await anyio.to_thread.run_sync(run)

observer.execute_snapshot = _native_snapshot
"""


def document_child_args(state: Path, *, prepared: bool = False) -> list[str]:
    """Start the same pinned upstream CLI with one private typed observer."""
    package = importlib.resources.files("jupyter_live_mcp")
    completion = package.joinpath("_cell_completion.py").read_text(encoding="utf-8")
    entry = "observer.main()\n"
    if prepared:
        # Only fixed package source, with its own namespace. Keep the saved
        # observer and the ordinary child command unchanged.
        checks = package.joinpath("schema_checks.py").read_text(encoding="utf-8")
        entry = (
            f'_checked = types.ModuleType("_checked")\nexec({checks!r}, _checked.__dict__)\n'
            + _CHILD_VALIDATION
        )
    return [
        "-I",
        "-c",
        completion
        + "\n"
        + _CHILD_BOOTSTRAP
        + (_NATIVE_SNAPSHOT if native_documents_enabled() else "")
        + entry,
        str(state / "document_backend_observer.py"),
        source_digest("document_backend_observer.py"),
        "start",
        "--transport",
        "stdio",
    ]


_OwnerStamp = tuple[int, int, int, int, int]
_ACTIVE_OWNER_INODES: set[tuple[int, int]] = set()


def _owner_stamp(details: os.stat_result) -> _OwnerStamp:
    if (
        not stat.S_ISREG(details.st_mode)
        or details.st_uid != os.getuid()
        or details.st_nlink != 1
        or stat.S_IMODE(details.st_mode) & 0o077
        or not 0 < details.st_size <= _MAX_OWNER_BYTES
    ):
        message = "Managed document owner capability is not private exact state."
        raise SessionRuntimeError(message)
    return (
        details.st_dev,
        details.st_ino,
        details.st_size,
        details.st_mtime_ns,
        details.st_ctime_ns,
    )


def _current_stamp(path: Path) -> _OwnerStamp | None:
    try:
        return _owner_stamp(path.lstat())
    except FileNotFoundError:
        return None


@dataclass(slots=True)
class DocumentOwner:
    """One capability inode exclusively locked by the live selected owner."""

    capability: str = field(repr=False)
    descriptor: int | None = field(repr=False)
    stamp: _OwnerStamp = field(repr=False)

    def close(self) -> None:
        """Release only this owner's exact process-bound descriptor."""
        if self.descriptor is not None:
            try:
                os.close(self.descriptor)
            except OSError as error:
                if error.errno != errno.EBADF:
                    raise
            self.descriptor = None
            _ACTIVE_OWNER_INODES.discard(self.stamp[:2])


def _owned_path(path: Path, owner: DocumentOwner) -> _OwnerStamp:
    fd = owner.descriptor
    if (
        fd is None
        or _owner_stamp(os.fstat(fd)) != owner.stamp
        or _current_stamp(path) != owner.stamp
    ):
        message = "Managed document owner capability could not be revoked."
        raise SessionRuntimeError(message)
    return owner.stamp


def _stale_path(path: Path) -> _OwnerStamp | None:
    before = _current_stamp(path)
    if before is None:
        return None
    if before[:2] in _ACTIVE_OWNER_INODES:
        # Opening/closing any descriptor to our live inode releases process
        # record locks. Rotation must explicitly carry its existing owner.
        message = "An active document owner requires exact rotation."
        raise SessionRuntimeError(message)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        actual = _owner_stamp(os.fstat(fd))
        data = os.read(fd, _MAX_OWNER_BYTES + 1)
        _ = owner_record(data)
        if (
            actual != before
            or _owner_stamp(os.fstat(fd)) != before
            or _current_stamp(path) != before
            or len(data) != before[2]
            or owner_lock_conflicts(fd)
        ):
            message = "Managed document owner is not an exact released record."
            raise SessionRuntimeError(message)
        return before
    finally:
        os.close(fd)


def new_document_owner(state: Path, *, prior: DocumentOwner | None = None) -> DocumentOwner:
    """Install an exact new locked capability under the selected lease.

    Rotate only the recorded owned inode; a new attachment may replace an
    exact private, released previous record, never a foreign replacement.
    """
    path = state / DOCUMENT_OWNER_FILE
    expected = _stale_path(path) if prior is None else _owned_path(path, prior)
    owner = secrets.token_urlsafe(32)
    name: str | None = None
    fd: int | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=state, prefix=".document-owner-", mode="w", encoding="ascii", delete=False
        ) as stream:
            name = stream.name
            _ = stream.write(f"{os.getpid()}:{owner}")
            stream.flush()
            os.fsync(stream.fileno())
            fd = os.dup(stream.fileno())
        # POSIX locks are process-owned; acquire only after the temporary
        # stream closes and retain the one non-inherited descriptor.
        lock_owner(fd, owner)
        current = _current_stamp(path) if prior is None else _owned_path(path, prior)
        if current != expected:
            message = "Managed document owner path changed; no replacement was installed."
            raise SessionRuntimeError(message)
        _ = Path(name).replace(path)
        name = None
        stamp = _owner_stamp(os.fstat(fd))
        if _current_stamp(path) != stamp:
            message = "Managed document owner path changed during installation."
            raise SessionRuntimeError(message)
        result = DocumentOwner(owner, fd, stamp)
        _ACTIVE_OWNER_INODES.add(stamp[:2])
        fd = None
        return result
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)
        if fd is not None:
            os.close(fd)


def revoke_document_owner(state: Path, owner: DocumentOwner) -> None:
    """Revoke the original process lock without unlinking a foreign inode."""
    path = state / DOCUMENT_OWNER_FILE
    try:
        if _current_stamp(path) is not None:
            _ = _owned_path(path, owner)
            path.unlink()
    finally:
        owner.close()
