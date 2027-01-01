# Copyright (c) 2026 jlee-ax
"""Static declarations for the verified optional runtime; no runtime implementation."""

# These declarations are intentionally never executed or used as substitutes
# for actual runtime classes. They allow strict controller type checking without
# installing the optional selected Jupyter packages in the tool environment.

# ruff: noqa: A002, N802, D, ARG001, ARG002, FBT001, FBT002
# pyright: reportUninitializedInstanceVariable=false, reportUnusedParameter=false, reportMissingSuperCall=false
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from contextlib import AbstractContextManager as ContextManager
    from typing import BinaryIO, Protocol, TypeVar

    from mcp.types import ImageContent
    from pydantic import JsonValue

    # Optional selected-runtime APIs are typed explicitly; those packages are
    # deliberately not required in the separate controller environment.
    class AsyncLargeFileManager:
        root_dir: str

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

    class _Lock(Protocol):
        def locked(self) -> bool:
            raise NotImplementedError

    class _CellEvent(Protocol):
        path: list[int | str]

    class _Doc(Protocol):
        def transaction(self) -> ContextManager[object]: ...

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
        dirty: bool | None
        path: str | None
        ycells: Array

        def create_ycell(self, value: dict[str, JsonValue]) -> Map: ...

    class _FileLoader(Protocol):
        _file_id_manager: object
        file_id: str
        path: str
        number_of_subscriptions: int

    class DocumentRoom:
        clients: set[object]
        room_id: str
        file_format: str
        file_type: str
        ready: bool
        _file: _FileLoader
        _document: _YDocument
        _update_lock: _Lock
        _saving_document: _SaveTask | None

    class _SaveTask(Protocol):
        def done(self) -> bool: ...

    def read_saved_notebook(content: bytes, **kwargs: object) -> object:
        raise NotImplementedError

    class ArbitraryFileIdManager:
        def get_id(self, path: str) -> str | None:
            raise NotImplementedError

        def get_path(self, file_id: str) -> str | None:
            raise NotImplementedError

    class _WebSocketServer(Protocol):
        rooms: Mapping[str, object]

    class YDocExtension:
        ywebsocket_server: _WebSocketServer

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

        def set_header(self, name: str, value: str) -> None: ...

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

    class Cell:
        cell_type: str
        execution_count: int | None

        def __init__(
            self,
            *,
            cell_type: str,
            source: JsonValue,
            execution_count: int | None,
            outputs: JsonValue,
        ) -> None:
            raise NotImplementedError

        def get_source(self, response_format: str) -> str:
            raise NotImplementedError

        def get_overview(self) -> str:
            raise NotImplementedError

        def get_outputs(self, response_format: str) -> list[str | ImageContent]:
            raise NotImplementedError

    def format_TSV(headers: list[str], rows: list[list[str]]) -> str:
        raise NotImplementedError
