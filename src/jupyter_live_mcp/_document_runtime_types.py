# Copyright (c) 2026 jlee-ax
"""Static declarations for the verified optional runtime; no runtime implementation."""

# These declarations are intentionally never executed or used as substitutes
# for actual runtime classes. They allow strict controller type checking without
# installing the optional selected Jupyter packages in the tool environment.

# ruff: noqa: A002, D, ARG001, ARG002, FBT001, FBT002
# pyright: reportUninitializedInstanceVariable=false, reportUnusedParameter=false, reportMissingSuperCall=false
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable, Iterator, Mapping
    from contextlib import AbstractAsyncContextManager
    from contextlib import AbstractContextManager as ContextManager
    from typing import BinaryIO, Protocol, TypeVar

    from pydantic import JsonValue

    # Optional selected-runtime APIs are typed explicitly; those packages are
    # deliberately not required in the separate controller environment.
    class AsyncLargeFileManager:
        root_dir: str

        def mark_trusted_cells(self, nb: object, path: str = "") -> None: ...

        async def _save_notebook(
            self,
            os_path: str,
            nb: object,
            capture_validation_error: dict[str, object] | None = None,
        ) -> None: ...

        async def rename_file(self, old_path: str, new_path: str) -> None:
            raise NotImplementedError

        async def get(
            self,
            path: str,
            content: bool = True,  # noqa: FBT001, FBT002
            type: str | None = None,
            format: str | None = None,
            require_hash: bool = False,  # noqa: FBT001, FBT002
        ) -> dict[str, object]:
            raise NotImplementedError

        def open(self, os_path: str, *args: object, **kwargs: object) -> ContextManager[BinaryIO]:
            raise NotImplementedError

    class _CellEvent(Protocol):
        path: list[int | str]

    class _Doc(Protocol):
        def transaction(self) -> ContextManager[object]: ...

    _T = TypeVar("_T")

    class Doc:
        def get(self, key: str, *, type: type[_T]) -> _T:
            raise NotImplementedError

        def observe(self, callback: Callable[[object], None]) -> object:
            raise NotImplementedError

        def unobserve(self, subscription: object) -> None: ...
        def apply_update(self, update: bytes) -> None: ...

        def get_state(self) -> bytes:
            raise NotImplementedError

        def get_update(self, state: bytes) -> bytes:
            raise NotImplementedError

    class Array:
        doc: _Doc

        def clear(self) -> None: ...
        def extend(self, values: list[Map]) -> None: ...
        def observe_deep(self, callback: Callable[[list[_CellEvent]], None]) -> object: ...
        def unobserve(self, subscription: object) -> None: ...
        def __delitem__(self, index: int) -> None: ...
        def insert(self, index: int, cell: Map) -> None: ...

        def __len__(self) -> int:
            raise NotImplementedError

        def __getitem__(self, index: int) -> object:
            raise NotImplementedError

    class Map:
        doc: _Doc

        def __init__(self, values: dict[str, object]) -> None: ...
        def __setitem__(self, key: str, value: object) -> None: ...

        def __len__(self) -> int:
            raise NotImplementedError

        def keys(self) -> Iterator[str]:
            raise NotImplementedError

        def get(self, key: str) -> object:
            raise NotImplementedError

    class Text:
        doc: _Doc

        def __init__(self, value: str) -> None: ...
        def clear(self) -> None: ...
        def insert(self, index: int, value: str) -> None: ...

        def __len__(self) -> int:
            raise NotImplementedError

    class _YDocument(Protocol):
        _ymeta: Map
        dirty: bool
        hash: str | None
        path: str | None
        ycells: Array

        def get(self, *, deduplicate: bool) -> dict[str, object]: ...
        def create_ycell(self, value: dict[str, JsonValue]) -> Map: ...

    class _FileLoader(Protocol):
        _file_id_manager: object
        _lock: asyncio.Lock
        file_id: str
        path: str
        number_of_subscriptions: int

        async def maybe_save_content(
            self, model: dict[str, object]
        ) -> dict[str, object] | None: ...

    class _RoomStore(Protocol):
        lock: AbstractAsyncContextManager[object]
        started: asyncio.Event

        async def apply_updates(self, ydoc: Doc) -> None: ...
        async def write(self, data: bytes) -> None: ...
        async def stop(self) -> None: ...

    class DocumentRoom:
        def __init__(  # noqa: PLR0913, PLR0917 - pinned RTC constructor
            self,
            room_id: str,
            file_format: str,
            file_type: str,
            file: _FileLoader,
            event_logger: object,
            ystore: object,
            log: object,
            *,
            exception_handler: object,
            save_delay: float | None,
        ) -> None: ...
        async def initialize(self) -> None: ...
        async def stop(self) -> None: ...
        def _emit(self, level: object, action: str, msg: str) -> None: ...

        cleaner: asyncio.Task[None] | None
        ydoc: Doc
        ystore: _RoomStore | None
        _saving_document: asyncio.Task[None] | None

        def _save_to_disc(self) -> asyncio.Task[None] | None: ...

        clients: set[object]
        room_id: str
        file_format: str
        file_type: str
        ready: bool
        _file: _FileLoader
        _document: _YDocument
        _update_lock: asyncio.Lock

    class ArbitraryFileIdManager:
        def index(self, path: str) -> str | None: ...

        def get_id(self, path: str) -> str | None:
            raise NotImplementedError

        def get_path(self, file_id: str) -> str | None:
            raise NotImplementedError

    class LogLevel:
        INFO: object

    class _WebSocketServer(Protocol):
        rooms: Mapping[str, object]
        started: asyncio.Event

        async def start(self) -> None: ...
        async def start_room(self, room: DocumentRoom) -> None: ...
        async def delete_room(self, *, room: DocumentRoom) -> None: ...
        def add_room(self, path: str, room: DocumentRoom) -> None: ...
        def ystore_class(self, *, path: str, log: object) -> object: ...

    def exception_logger(exception: Exception, log: object) -> bool:
        raise NotImplementedError

    def from_dict(data: dict[str, object]) -> object:
        raise NotImplementedError

    def writes(nb: object, *, capture_validation_error: dict[str, object] | None) -> str:
        raise NotImplementedError

    def rejoin_lines(book: object) -> None:
        raise NotImplementedError

    class _FileLoaders(Protocol):
        def __contains__(self, file_id: str) -> bool: ...
        def __getitem__(self, file_id: str) -> _FileLoader: ...
        async def remove(self, file_id: str) -> None: ...

    class YDocExtension:
        ywebsocket_server: _WebSocketServer
        log: object
        _room_locks: dict[str, asyncio.Lock]
        file_loaders: _FileLoaders
        document_save_delay: float | None

    class _ExtensionPoint(Protocol):
        app: object

    class ExtensionManager(Protocol):
        extension_points: Mapping[str, _ExtensionPoint]

    class AsyncMappingKernelManager:
        def __contains__(self, kernel_id: str) -> bool:
            raise NotImplementedError

    class _Headers(Protocol):
        def get(self, key: str, default: str = "") -> str:
            raise NotImplementedError

    class _Request(Protocol):
        headers: _Headers
        body: bytes

    class APIHandler:
        request: _Request
        settings: dict[str, object]

        def get_json_body(self) -> object:
            raise NotImplementedError

        def finish(self, data: dict[str, JsonValue]) -> None:
            raise NotImplementedError

    class HTTPError(Exception):
        def __init__(self, status_code: int, log_message: str) -> None:
            raise NotImplementedError

    _F = TypeVar("_F", bound=Callable[..., object])

    def authenticated(fn: _F) -> _F:
        raise NotImplementedError

    def authorized(fn: _F) -> _F:
        raise NotImplementedError

    def url_path_join(*paths: str) -> str:
        raise NotImplementedError
