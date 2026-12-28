# Copyright (c) 2026 jlee-ax
"""Prepare small local MCP schemas once per connection, never cache message values."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final, Protocol, cast

from referencing import Registry

if TYPE_CHECKING:
    # jsonschema ships no inline types. Only this small public API is needed.
    class _Validator(Protocol):
        def is_valid(self, instance: object, /) -> bool: ...

    class _Factory(Protocol):
        def check_schema(self, schema: object, /) -> None: ...
        def __call__(self, schema: object, /, *, registry: Registry[object]) -> _Validator: ...

    class _ValidationError(Exception):
        @property
        def message(self) -> str: ...

    class _SchemaError(Exception): ...

    def _factory(_schema: object, /) -> _Factory: ...
    def _validate(_instance: object, _schema: object, /) -> None: ...

else:
    from jsonschema import SchemaError as _SchemaError
    from jsonschema import ValidationError as _ValidationError
    from jsonschema import validate as _validate
    from jsonschema.validators import validator_for as _factory


_LIMIT: Final = 48
_MAX_SCHEMA: Final = 16_384


# One pinned private output has a local reference to an empty JsonValue
# definition. Match the entire immutable schema; never enable arbitrary references.
_PRIVATE_SNAPSHOT: Final = (
    '{"$defs": {"JsonValue": {}}, "description": "Kernel reply kept separate from '
    'applying outputs to a shared document.", "properties": {"execution_count": '
    '{"title": "Execution Count", "type": "integer"}, "outputs": {"items": '
    '{"additionalProperties": {"$ref": "#/$defs/JsonValue"}, "type": "object"}, "title": '
    '"Outputs", "type": "array"}, "status": {"title": "Status", "type": "string"}}, '
    '"required": ["execution_count", "outputs", "status"], "title": "SnapshotResult", '
    '"type": "object"}'
)


class SchemaChecks:
    """Bounded by count and schema size; no external references or shared state."""

    def __init__(self, *, private: bool = False) -> None:
        """Scope preparation to one server or selected backend session."""
        self._private: bool = private
        self._checked: dict[str, tuple[object, _Validator]] = {}

    def accepts(self, schema: object, value: object) -> bool:
        """Recognize a successful full validation, otherwise defer to the stock validator."""
        try:
            # Only a dollar at the start of a quoted token can introduce a
            # schema keyword. A terminal regex anchor in a UUID is ordinary data.
            raw = json.dumps(schema, allow_nan=False, ensure_ascii=False)
            if (
                len(raw) > _MAX_SCHEMA
                or (
                    '"$' in raw
                    and not (
                        self._private
                        and json.dumps(schema, sort_keys=True, allow_nan=False) == _PRIVATE_SNAPSHOT
                    )
                )
                or len(raw.encode()) > _MAX_SCHEMA
            ):
                return False
            entry = self._checked.get(raw)
            if entry is None:
                # Snapshot the complete schema, including nested properties and order.
                # Never hold a mutable SDK tool or a caller's argument dictionary.
                shape = cast("object", json.loads(raw))
                if shape != schema:
                    return False
                factory = _factory(shape)
                factory.check_schema(shape)
                checker = factory(shape, registry=Registry())
                if len(self._checked) >= _LIMIT:
                    del self._checked[next(iter(self._checked))]
                self._checked[raw] = (shape, checker)
            else:
                shape, checker = entry
                if shape != schema:
                    return False
            return checker.is_valid(value)
        except (TypeError, ValueError, RecursionError, _SchemaError):
            return False

    def input_error(self, schema: object, arguments: object) -> str | None:
        """Retain the SDK's exact validation and error selection for all other cases."""
        if not self.accepts(schema, arguments):
            try:
                _validate(arguments, schema)
            except _ValidationError as error:
                return f"Input validation error: {error.message}"
        return None
