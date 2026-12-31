# Copyright (c) 2026 jlee-ax
"""Explicit, in-memory checkpoints for a notebook's declared data dependencies.

This file can be imported on its own in a separately managed Jupyter kernel.
No implicit code execution, disk cache, pickle, or pandas dependency for the controller.
"""

from __future__ import annotations

import cmath
import hashlib
import json
import math
import struct
import sys
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from itertools import chain, islice
from typing import TYPE_CHECKING, Final, Generic, TypeVar, cast, final

if TYPE_CHECKING:
    from collections.abc import Iterator, Sized
    from types import ModuleType
    from typing import Protocol, TypeAlias

    _ReferenceGroups: TypeAlias = dict[int, tuple[object, int]]

    class _DType(Protocol):
        byteorder: str
        kind: str
        str: str
        itemsize: int
        num: int
        metadata: object

    class _Scalar(Protocol):
        dtype: _DType

        def tobytes(self) -> bytes: ...

    class _ArrayFlags(Protocol):
        aligned: bool
        c_contiguous: bool
        f_contiguous: bool
        writeable: bool

    class _Array(Protocol):
        dtype: _DType
        shape: tuple[int, ...]
        strides: tuple[int, ...]
        flags: _ArrayFlags
        __array_interface__: dict[str, object]

        def any(self) -> bool: ...
        def copy(self, *, order: str) -> _Array: ...
        def __getitem__(self, item: slice | int) -> _Array: ...
        def transpose(self) -> _Array: ...
        def view(self, dtype: str) -> memoryview: ...

        def tobytes(self, *, order: str) -> bytes: ...
        def tolist(self) -> list[object]: ...

    class _Numpy(ModuleType):
        def arange(self, _start: int, _stop: int, _step: int, _dtype: str, /) -> _Array: ...
        def array_equal(self, _left: _Array, _right: _Array, /) -> bool: ...
        def asarray(self, _array: object, /) -> _Array: ...
        def isnan(self, _value: object, /) -> bool: ...
        def isnat(self, _value: object, /) -> bool: ...

    class _Lookup(Protocol):
        values: _Array
        mapping: Sized
        is_mapping_populated: bool
        is_monotonic_increasing: bool
        is_monotonic_decreasing: bool
        is_unique: bool

        def get_indexer(self, values: _Array) -> _Array: ...

    class _Axis(Protocol):
        array: object
        name: object
        dtype: object
        start: int
        step: int
        stop: int

        def get_loc(self, key: object) -> object: ...
        def copy(self, *, deep: bool) -> _Axis: ...
        def isna(self) -> _Array: ...
        def __len__(self) -> int: ...
        def __getitem__(self, position: int) -> object: ...

        def to_numpy(self, *, na_value: object = ...) -> _Array: ...

    class _BusinessCalendar(Protocol):
        weekmask: _Array
        holidays: _Array

    class _Offset(Protocol):
        n: int
        normalize: bool
        kwds: dict[str, object]

    class _Labels(Protocol):
        allows_duplicate_labels: bool

    class _StringDtype(Protocol):
        storage: str
        na_value: object

        def construct_array_type(self) -> type[object]: ...

    class _Placement(Protocol):
        as_array: _Array

    class _Block(Protocol):
        mgr_locs: _Placement
        values: object

    class _Manager(Protocol):
        blocks: tuple[_Block, ...]

        def iget_values(self, position: int) -> object: ...

    class _Position(Protocol):
        def __getitem__(self, item: tuple[slice, int]) -> _Frame: ...

    class _Frame(Protocol):
        iloc: _Position
        array: object
        index: _Axis
        flags: _Labels
        columns: _Axis
        name: object
        attrs: dict[object, object]
        dtype: object

        def items(self) -> list[tuple[object, _Frame]]: ...
        def to_numpy(self, *, na_value: object = ...) -> _Array: ...


_Result = TypeVar("_Result")
# The default JSON decoder shares a single NaN across separate documents.
_JSON_NAN: Final = cast("float", json.loads("NaN"))
_MAX_DEPTH: Final = 32
_CHUNK: Final = 1024 * 1024
_MAX_WORKERS: Final = 4
_TEXT_ROWS: Final = 4096
_TEXT_PROBE: Final = 128
_TEXT_CHARS: Final = 65536
_NUMERIC_SCALARS: Final = (
    "bool_",
    "int8",
    "int16",
    "int32",
    "int64",
    "uint8",
    "uint16",
    "uint32",
    "uint64",
    "longlong",
    "ulonglong",
    "float16",
    "float32",
    "float64",
    "complex64",
    "complex128",
    "datetime64",
    "timedelta64",
)
_UNSUPPORTED: Final = "Cannot verify unsupported data. Recompute from explicit inputs."


class StaleResultError(ValueError):
    """The supplied inputs or the retained result have changed."""


class _InconsistentTableError(TypeError):
    """A pandas view disagrees with the table or its declared labels."""


def _digest_block(view: memoryview | _Array) -> bytes:
    if not isinstance(view, memoryview):
        view = memoryview(view.copy(order="C").view("uint8"))
    return hashlib.sha256(view).digest()


def _rows(array: _Array, total: int) -> Iterator[_Array]:
    """Visit a nonempty strided view in blocks of complete rows, without copying it."""
    # Slice very wide views by column. The original shape and strides
    # fix the traversal order even when we reverse the axes here.
    row = total // array.shape[0]
    if row > _CHUNK:
        array = array.transpose()
        row = total // array.shape[0]
    if row > _CHUNK:
        # An integer index drops a dimension. A plane of this size cannot be a scalar.
        for index in range(array.shape[0]):
            yield from _rows(array[index], row)
        return
    count = _CHUNK // row
    for start in range(0, array.shape[0], count):
        yield array[start : start + count]


@final
class _Fingerprint:
    """Encode value types, sizes, order, boundaries and shared references."""

    def __init__(self, groups: _ReferenceGroups | None = None) -> None:
        self._hash = hashlib.sha256()
        self._blocks: list[Iterator[memoryview | _Array]] = []
        self._references: _ReferenceGroups = {} if groups is None else groups
        self._pandas = sys.modules.get("pandas")
        self._numpy = sys.modules.get("numpy")

    def _put(self, tag: bytes, raw: bytes | memoryview = b"") -> None:
        self._hash.update(tag)
        size = raw.nbytes if isinstance(raw, memoryview) else len(raw)
        self._hash.update(size.to_bytes(8))
        self._hash.update(raw)

    def _missing_scalar(self, value: object) -> None:
        # Containers compare an identical object before calling equality.
        # Two occurrences of one NaN count once in a set, unlike two NaNs
        # with the same bits. Encode the group number, never the address.
        # A conversion inside the calculation can introduce a standard
        # sentinel even when it appears only once in the declared inputs.
        if value is math.nan:  # noqa: PLW0177 - identity determines dictionary key lookup
            self._put(b"r", b"math")
            return
        if value is cmath.nan:
            self._put(b"r", b"cmath")
            return
        if value is _JSON_NAN:
            self._put(b"r", b"json")
            return
        if value is getattr(self._numpy, "nan", None):
            self._put(b"r", b"numpy")
            return
        self._reference(value)

    def _reference(self, value: object) -> None:
        # List membership and counting can skip elementwise equality for the
        # same object. Number explicit arrays and tables, never internal views.
        _, group = self._references.setdefault(id(value), (value, len(self._references)))
        self._put(b"r", group.to_bytes(8))

    def _contiguous(self, data: memoryview) -> None:
        if data.nbytes < _CHUNK:
            self._put(b"D", data)
            return
        # Keep the length and the position in the typed tree. Append exactly
        # ceil(length / _CHUNK) fixed-size digests in that same traversal order.
        view = data.cast("B")
        self._put(b"P", len(view).to_bytes(8))
        self._blocks.append(view[i : i + _CHUNK] for i in range(0, len(view), _CHUNK))

    def _large_text(self, strings: list[str]) -> None:
        # An upper bound on the number of characters per join prevents
        # temporary allocations proportional to an entire repeated column.
        self._put(b"H", len(strings).to_bytes(8))
        start = size = 0
        for index, item in enumerate(strings):
            width = len(item)
            if size + width <= _TEXT_CHARS:
                size += width
                continue
            if start < index:
                self._join(strings[start:index])
            if width <= _TEXT_CHARS:
                start, size = index, width
                continue
            self._put(b"h", width.to_bytes(8))
            for offset in range(0, width, _TEXT_CHARS):
                block = item[offset : offset + _TEXT_CHARS]
                self._put(b"j", block.encode("utf-8", "surrogatepass"))
            start, size = index + 1, 0
        if start < len(strings):
            self._join(strings[start:])

    def _text(self, values: list[object], missing: object) -> None:
        """Encode one nonempty block, preserving every string boundary and null."""
        for value in values:
            if type(value) is str:
                continue
            # values is a private tolist() copy. Distinguish missing from empty.
            mask = bytearray(len(values))
            previous_nan: float | None = None
            for index, item in enumerate(values):
                if type(item) is str:
                    continue
                if item is not missing and not (
                    type(missing) is float and type(item) is float and math.isnan(item)
                ):
                    raise TypeError(_UNSUPPORTED)
                mask[index] = 1
                if type(item) is float and item is not previous_nan:
                    # Python-backed strings can contain shared or distinct
                    # NaNs. Mark each change of group across missing entries.
                    # A repeated sentinel needs just one encoding per block.
                    self.add(item)
                    previous_nan = item
                    mask[index] = 2
                values[index] = ""
            self._put(b"X", bytes(mask))
            break
        strings = cast("list[str]", values)
        # Repeated short categories are common. A small probe only chooses
        # how to bound the join. Check every value and encode every row.
        if len(strings) >= 2 * _TEXT_PROBE:
            probe = strings[:: len(strings) // _TEXT_PROBE]
            limit = _TEXT_CHARS // len(strings)
            if (
                max(map(len, probe)) <= limit
                and len(set(probe)) <= len(probe) // 2
                and max(map(len, set(strings))) <= limit
            ):
                self._join(strings)
                return
        total = sum(map(len, strings))
        if total <= _TEXT_CHARS:
            self._join(strings)
        else:
            self._bounded_text(strings, total)

    def _bounded_text(self, strings: list[str], total: int) -> None:
        # A block of similar-sized identifiers often needs only one split.
        # Estimate its position, then prove the original greedy cut exactly:
        # the prefix fits, its next row does not, and the entire suffix fits.
        if total <= 2 * _TEXT_CHARS:
            cut = len(strings) * _TEXT_CHARS // total
            size = sum(map(len, islice(strings, cut)))
            if total - size <= _TEXT_CHARS and size <= _TEXT_CHARS < size + len(strings[cut]):
                self._put(b"H", len(strings).to_bytes(8))
                self._join(strings[:cut])
                self._join(strings[cut:])
                return
        self._large_text(strings)

    def _join(self, strings: list[str]) -> None:
        # Exactly one separator per boundary. NUL can occur in imported text,
        # so also try the unit separator before falling back to typed JSON.
        for separator, tag in (("\0", b"J"), ("\x1f", b"Y")):
            body = separator.join(strings)
            if body.count(separator) == len(strings) - 1:
                self._put(tag, body.encode("utf-8", "surrogatepass"))
                return
        body = json.dumps(strings, ensure_ascii=False, separators=(",", ":"))
        self._put(b"U", body.encode("utf-8", "surrogatepass"))

    def _array(self, array: _Array, *, missing: object = None) -> None:
        if type(array) is not getattr(self._numpy, "ndarray", None):
            raise TypeError(_UNSUPPORTED)
        dtype = array.dtype
        if dtype.metadata is not None:
            raise TypeError(_UNSUPPORTED)
        self._put(b"A", dtype.str.encode("ascii"))
        # Even equal-valued arrays can reduce in a different floating point order.
        # Slicing a packed field or viewing bytes as float64 can change
        # the reduction order. Preserve the alignment of every such view
        # without recording a memory address. Eight bytes covers the
        # native alignment of the supported real and complex components.
        start, _ = cast("tuple[int, bool]", array.__array_interface__["data"])
        alignment = array.flags.aligned, start % 8
        layout = (
            dtype.num,
            dtype.byteorder,
            array.shape,
            array.strides,
            array.flags.writeable,
            alignment,
        )
        self._put(b"S", json.dumps(layout).encode())
        if dtype.kind == "O":
            # Only scalar strings and the declared sentinel in a text column.
            # Never hash object storage addresses, repr(), or a sample of rows.
            if len(array.shape) != 1:
                raise TypeError(_UNSUPPORTED)
            for start in range(0, array.shape[0], _TEXT_ROWS):
                self._text(array[start : start + _TEXT_ROWS].tolist(), missing)
        elif dtype.kind in "biufcmM" and dtype.itemsize <= (16 if dtype.kind == "c" else 8):
            if array.shape and (array.flags.c_contiguous or array.flags.f_contiguous):
                # An axis reversal of a Fortran-contiguous array is a C-contiguous
                # view. The layout above keeps order, shape and strides distinct.
                packed = array if array.flags.c_contiguous else array.transpose()
                self._contiguous(memoryview(packed.view("uint8")))
            elif (total := math.prod(array.shape) * dtype.itemsize) >= _CHUNK:
                # Shape and item size determine the number and order of row blocks.
                self._put(b"W", total.to_bytes(8))
                self._blocks.append(_rows(array, total))
            else:
                self._put(b"D", array.tobytes(order="C"))
        else:
            raise TypeError(_UNSUPPORTED)

    def _offset_field(self, key: str, value: object) -> object:
        # Business offsets use native duration, clock and calendar objects.
        # Keep their settings even when no observed row falls on a holiday.
        if key == "offset" and type(value) is timedelta:
            return value.days, value.seconds, value.microseconds
        if key in {"start", "end"} and type(value) is tuple:
            hours = cast("tuple[object, ...]", value)
            if any(type(hour) is not time or hour.tzinfo is not None for hour in hours):
                raise TypeError(_UNSUPPORTED)
            return tuple((t.isoformat(), t.fold) for t in cast("tuple[time, ...]", hours))
        if key == "calendar" and type(value) is getattr(self._numpy, "busdaycalendar", None):
            calendar = cast("_BusinessCalendar", value)
            return calendar.weekmask, calendar.holidays
        return value

    def _frequency(self, array: object) -> bytes:
        # NumPy preserves timestamps and durations, but drops pandas frequency.
        # The display string alone need not distinguish calendar parameters.
        offset = cast("object", getattr(array, "freq", None))
        if offset is None:
            return b""
        kind = type(offset).__name__
        if type(offset) is not getattr(getattr(self._pandas, "offsets", None), kind, None):
            raise _InconsistentTableError(_UNSUPPORTED)
        rule = cast("_Offset", offset)
        fields = {k: self._offset_field(k, v) for k, v in rule.kwds.items()}
        return _signature((kind, rule.n, rule.normalize, fields))

    def _column(self, axis: _Axis | _Frame) -> None:
        # Conversion of categorical or timezone-aware data may drop metadata.
        dtype = axis.dtype
        if type(dtype) is getattr(self._pandas, "StringDtype", None):
            textual = cast("_StringDtype", dtype)
            column = axis.array
            if (
                self._numpy is None
                or textual.storage != "python"
                or type(column) is not textual.construct_array_type()
            ):
                raise TypeError(_UNSUPPORTED)
            self._put(b"T", textual.storage.encode("ascii"))
            sentinel = textual.na_value
            if sentinel is getattr(self._pandas, "NA", None):
                self._put(b"n")
            elif type(sentinel) is float and math.isnan(sentinel):
                self._put(b"p")
                # Reindex fills new rows with this object. After a reload
                # an existing NaN may no longer be the same missing key.
                self.add(sentinel)
            else:
                raise TypeError(_UNSUPPORTED)
            # Substituting None up front can copy the whole column and hide its
            # actual strides. Read the native view and replace only in each block.
            values = cast("_Numpy", self._numpy).asarray(column)
            if values.dtype.kind != "O":
                raise TypeError(_UNSUPPORTED)
            self._array(values, missing=sentinel)
            return
        if not isinstance(dtype, getattr(self._numpy, "dtype", ())):
            raise TypeError(_UNSUPPORTED)
        # A third-party extension can report a native dtype but transform values.
        kind = cast("_DType", dtype).kind
        implementation = {"M": "DatetimeArray", "m": "TimedeltaArray"}.get(
            kind, "NumpyExtensionArray"
        )
        column = axis.array
        if type(column) is not getattr(getattr(self._pandas, "arrays", None), implementation, None):
            raise TypeError(_UNSUPPORTED)
        if kind in {"M", "m"}:
            self._put(b"t", self._frequency(column))
        values = axis.to_numpy()
        if type(dtype) is not type(values.dtype) or dtype != values.dtype:
            raise TypeError(_UNSUPPORTED)
        self._array(values)

    def _index_mask(self, value: object, axis: _Axis) -> _Array:
        mask = cast("_Array", value)
        if (
            type(mask) is not getattr(self._numpy, "ndarray", None)
            or mask.dtype.kind != "b"
            or mask.shape != (len(axis),)
        ):
            raise _InconsistentTableError(_UNSUPPORTED)
        return mask

    def _check_range(self, axis: _Axis) -> None:
        # Keep a lazy RangeIndex lazy. Once pandas has materialized its labels,
        # a writable NumPy view can disagree with start/stop/step. Check every
        # label in bounded chunks without retaining another index.
        cache = cast("dict[str, object] | None", vars(axis).get("_cache"))
        if cache is None:
            raise TypeError(_UNSUPPORTED)
        # isna() can expose a writable, cached mask even when the labels
        # are still lazy. Every label in a RangeIndex is nonmissing.
        if "_isnan" in cache and self._index_mask(cache["_isnan"], axis).any():
            raise _InconsistentTableError(_UNSUPPORTED)
        if "_data" not in cache:
            return
        values = cast("_Array", cache["_data"])
        expected = range(axis.start, axis.stop, axis.step)
        if (
            type(values) is not getattr(self._numpy, "ndarray", None)
            or values.shape != (len(expected),)
            or values.dtype != axis.dtype
        ):
            raise _InconsistentTableError(_UNSUPPORTED)
        numpy = cast("_Numpy", self._numpy)
        count = _CHUNK // values.dtype.itemsize
        for start in range(0, len(expected), count):
            part = expected[start : start + count]
            labels = numpy.arange(part.start, part.stop, part.step, "int64")
            if not numpy.array_equal(values[start : start + count], labels):
                raise _InconsistentTableError(_UNSUPPORTED)

    def _check_lookup(self, current: _Lookup, fresh: _Lookup) -> None:
        # A lookup can cache sortedness even without building a mapping.
        if (
            current is fresh
            or type(current) is not type(fresh)
            or current.is_monotonic_increasing != fresh.is_monotonic_increasing
            or current.is_monotonic_decreasing != fresh.is_monotonic_decreasing
        ):
            raise _InconsistentTableError(_UNSUPPORTED)
        if not current.is_mapping_populated:
            return
        # Check the positions of every visible label. With duplicates, also
        # count keys so that obsolete labels cannot survive in the old map.
        numpy = cast("_Numpy", self._numpy)
        labels = fresh.values
        positions = fresh.get_indexer(labels)
        if (
            not numpy.array_equal(current.get_indexer(labels), positions)
            or len(current.mapping) != len(fresh.mapping)
            or current.is_unique != fresh.is_unique
        ):
            raise _InconsistentTableError(_UNSUPPORTED)

    def _check_index(self, axis: _Axis) -> None:
        # Index construction may share storage with the caller. A later write
        # through that array can leave .loc and isna() out of sync with labels.
        cache = cast("dict[str, object] | None", vars(axis).get("_cache"))
        if cache is None:
            raise TypeError(_UNSUPPORTED)
        properties = ("hasnans", "inferred_type", "is_unique")
        if not any(k in cache for k in (*properties, "_isnan", "_engine")):
            return
        try:
            fresh = axis.copy(deep=True)
            if any(cache[k] != getattr(fresh, k) for k in properties if k in cache):
                raise _InconsistentTableError(_UNSUPPORTED)
            if "_isnan" in cache and not cast("_Numpy", self._numpy).array_equal(
                self._index_mask(cache["_isnan"], axis), fresh.isna()
            ):
                raise _InconsistentTableError(_UNSUPPORTED)
            if "_engine" in cache:
                self._check_lookup(
                    cast("_Lookup", cache["_engine"]),
                    cast("_Lookup", getattr(fresh, "_engine", None)),
                )
        except (AttributeError, KeyError, ValueError) as exc:
            raise _InconsistentTableError(_UNSUPPORTED) from exc

    def _axis(self, axis: _Axis, depth: int) -> None:
        if type(axis) is getattr(self._pandas, "RangeIndex", None):
            self._check_range(axis)
            self._put(b"R")
            self.add((axis.start, axis.stop, axis.step), depth + 1)
        elif type(axis) is getattr(self._pandas, "Index", None):
            self._put(b"I")
            self._column(axis)
        else:
            raise TypeError(_UNSUPPORTED)
        self.add(axis.name, depth + 1)
        if type(axis) is getattr(self._pandas, "Index", None):
            self._check_index(axis)

    def _check_labels(self, current: _Frame, selected: _Frame, label: object) -> None:
        if (
            type(selected) is not getattr(self._pandas, "Series", None)
            or selected.attrs
            or current.flags.allows_duplicate_labels != selected.flags.allows_duplicate_labels
            or (label is not selected.name and _signature(label) != _signature(selected.name))
        ):
            raise _InconsistentTableError(_UNSUPPORTED)
        if current.index is not selected.index:
            if (
                type(current.index) is getattr(self._pandas, "RangeIndex", None)
                and type(selected.index) is type(current.index)
                and current.index.name is selected.index.name
                and (current.index.start, current.index.stop, current.index.step)
                == (selected.index.start, selected.index.stop, selected.index.step)
            ):
                self._check_range(selected.index)
                return
            # Distinct axis objects are common with copy-on-write. Compare
            # their complete labels, including type, name, range and layout.
            # The table and its named column must also agree on missing
            # keys. Numbering the two axes separately hides detached NaNs.
            groups: _ReferenceGroups = {}
            left, right = _Fingerprint(groups), _Fingerprint(groups)
            left._axis(current.index, 0)
            right._axis(selected.index, 0)
            if left.digest() != right.digest():
                raise _InconsistentTableError(_UNSUPPORTED)

    def _same_view(self, frame: _Frame, position: int, selected: _Frame) -> None:
        self._check_labels(frame, selected, frame.columns[position])
        raw = cast("_Manager", vars(frame)["_mgr"]).iget_values(position)
        if type(raw) is getattr(self._numpy, "ndarray", None):
            view = selected.array
            if type(view) is not getattr(
                getattr(self._pandas, "arrays", None), "NumpyExtensionArray", None
            ):
                raise _InconsistentTableError(_UNSUPPORTED)
            left, right = cast("_Array", raw), cast("_Numpy", self._numpy).asarray(view)
        else:
            current = frame.iloc[:, position]
            if (
                type(selected.array) is not type(current.array)
                or type(selected.dtype) is not type(current.dtype)
                or selected.dtype != current.dtype
                or self._frequency(selected.array) != self._frequency(current.array)
            ):
                raise _InconsistentTableError(_UNSUPPORTED)
            numpy = cast("_Numpy", self._numpy)
            left, right = numpy.asarray(current.array), numpy.asarray(selected.array)
        # Compare live views while both are retained. No address, object
        # metadata or sampled row enters the reusable fingerprint.
        if (
            left.shape != right.shape
            or left.dtype != right.dtype
            or left.dtype.num != right.dtype.num
            or left.dtype.byteorder != right.dtype.byteorder
            or right.dtype.metadata is not None
            or left.strides != right.strides
            or left.flags.aligned != right.flags.aligned
            or left.__array_interface__["data"] != right.__array_interface__["data"]
        ):
            raise _InconsistentTableError(_UNSUPPORTED)

    def _missing_label(self, value: object) -> bool:
        if type(value) is float:
            return math.isnan(value)
        if type(value) in (str, int, bool, bytes) or value is None:
            return False
        if any(type(value) is getattr(self._numpy, name, None) for name in _NUMERIC_SCALARS):
            return self._missing_number(cast("_Scalar", value))
        return False

    def _cached_columns(self, frame: _Frame) -> None:
        # pandas 2 can retain a named Series after an in-place edit detaches
        # it. items() misses extra lookup keys such as a Python float for
        # a float32 label, and can itself add one new NaN key on every read.
        # Compare all existing named views to positions without making more.
        cache = cast("dict[object, _Frame]", vars(frame).get("_item_cache", {}))
        for label, column in cache.items():
            try:
                position = frame.columns.get_loc(label)
            except (KeyError, TypeError, ValueError) as exc:
                raise _InconsistentTableError(_UNSUPPORTED) from exc
            if type(position) is not int:
                raise _InconsistentTableError(_UNSUPPORTED)
            self._same_view(frame, position, column)
            # A cached Series can keep a boxed NaN as its name. A copy
            # can change which key a saved dictionary or another input
            # shares with that name, even with identical numeric labels.
            if self._missing_label(column.name) or self._missing_label(label):
                self._put(b"k", position.to_bytes(8))
                self.add((label, column.name))

    def _columns(self, frame: _Frame) -> None:
        # Identical column strides can give different row sums depending
        # on whether pandas reduces one matrix or separate columns. Verify
        # the physical blocks in place, never a materialized table copy.
        try:
            blocks = cast("_Manager", vars(frame)["_mgr"]).blocks
            for block in blocks:
                columns = cast("list[int]", block.mgr_locs.as_array.tolist())
                self._put(b"g", json.dumps(columns, separators=(",", ":")).encode("ascii"))
                if type(block.values) is getattr(self._numpy, "ndarray", None):
                    values = cast("_Array", block.values)
                    if len(columns) == 1:
                        self._array(values[0])
                    elif values.dtype.kind == "O":
                        for row in range(len(columns)):
                            self._array(values[row])
                    else:
                        self._array(values)
                else:
                    # Extension types need the native dtype and missing
                    # marker checks. Use only positional Series here.
                    for position in columns:
                        self._column(frame.iloc[:, position])
            self._cached_columns(frame)
        except (AttributeError, KeyError) as exc:
            raise TypeError(_UNSUPPORTED) from exc

    def _missing_number(self, scalar: _Scalar) -> bool:
        numpy = cast("_Numpy", self._numpy)
        return (scalar.dtype.kind in "fc" and numpy.isnan(scalar)) or (
            scalar.dtype.kind in "mM" and numpy.isnat(scalar)
        )

    def _numeric_scalar(self, value: object) -> None:
        scalar = cast("_Scalar", value)
        self._put(b"Q", type(value).__name__.encode("ascii"))
        self._put(b"K", scalar.dtype.str.encode("ascii"))
        self._put(b"D", scalar.tobytes())
        if self._missing_number(scalar):
            self._missing_scalar(value)

    def _table(self, value: object, depth: int) -> None:
        if type(value) is getattr(self._numpy, "ndarray", None):
            self._reference(value)
            self._array(cast("_Array", value))
            return
        if self._numpy is not None and any(
            type(value) is getattr(self._numpy, name, None) for name in _NUMERIC_SCALARS
        ):
            self._numeric_scalar(value)
            return
        table = type(value) is getattr(self._pandas, "DataFrame", None)
        if not table and type(value) is not getattr(self._pandas, "Series", None):
            raise TypeError(_UNSUPPORTED)
        self._reference(value)
        frame = cast("_Frame", value)
        # Getting a column from a DataFrame can copy arbitrary values in attrs.
        if frame.attrs:
            raise TypeError(_UNSUPPORTED)
        self._put(b"L", bytes([frame.flags.allows_duplicate_labels]))
        if table:
            self._put(b"F")
            self._axis(frame.index, depth)
            self._axis(frame.columns, depth)
            self._columns(frame)
        else:
            self._put(b"V")
            self._axis(frame.index, depth)
            self.add(frame.name, depth + 1)
            self._column(frame)

    def add(self, value: object, depth: int = 0) -> None:
        if depth > _MAX_DEPTH:
            raise TypeError(_UNSUPPORTED)
        if value is None:
            self._put(b"N")
        elif type(value) is bool:
            self._put(b"B", bytes([value]))
        elif type(value) is int:
            self._put(b"i", str(value).encode())
        elif type(value) is float:
            self._put(b"f", struct.pack(">d", value))
            if math.isnan(value):
                self._missing_scalar(value)
        elif type(value) is bytes:
            self._put(b"b", value)
        elif type(value) is str:
            self._put(b"s", value.encode("utf-8", "surrogatepass"))
        else:
            self._container(value, depth)

    def _container(self, value: object, depth: int) -> None:
        if type(value) is tuple or type(value) is list:
            seq = cast("list[object] | tuple[object, ...]", value)
            self._put(b"t" if type(seq) is tuple else b"l", len(seq).to_bytes(8))
            for item in seq:
                self.add(item, depth + 1)
        elif type(value) is dict:
            pairs = cast("dict[object, object]", value)
            self._put(b"d", len(pairs).to_bytes(8))
            for key, item in pairs.items():
                self.add(key, depth + 1)
                self.add(item, depth + 1)
        else:
            self._table(value, depth)

    def digest(self) -> bytes:
        blocks = chain.from_iterable(self._blocks)
        head = tuple(islice(blocks, _MAX_WORKERS * 2))
        if len(head) <= 1:
            for block in head:
                self._hash.update(_digest_block(block))
        else:
            # Keep up to two blocks per worker in flight. Drain in input order,
            # even when copies finish out of order. Never queue an entire array.
            with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
                pending = deque(pool.submit(_digest_block, block) for block in head)
                for block in blocks:
                    self._hash.update(pending.popleft().result())
                    pending.append(pool.submit(_digest_block, block))
                for future in pending:
                    self._hash.update(future.result())
        return self._hash.digest()


def _signature(value: object, groups: _ReferenceGroups | None = None) -> bytes:
    fingerprint = _Fingerprint(groups)
    fingerprint.add(value)
    return fingerprint.digest()


def _matches(value: object, expected: bytes, groups: _ReferenceGroups) -> bool:
    try:
        return _signature(value, groups) == expected
    except _InconsistentTableError:
        return False


@final
class Checkpoint(Generic[_Result]):
    """Keep one answer and verify all declared inputs before returning it.

    Capture immediately after calculation. Pass every input and parameter,
    including a definition version if it can change. This cannot infer external
    state or detect a concurrent write. Read and capture on a quiescent kernel.
    """

    __slots__ = ("_answer", "_inputs", "_result")

    def __init__(self, result: _Result, /, **inputs: object) -> None:
        """Hold the result by reference, retaining only a digest of the inputs."""
        if not inputs:
            message = "Declare at least one input to the computation."
            raise ValueError(message)
        # The result may share an array, table or missing key with an input.
        # Number them together, retaining no input objects between calls.
        groups: _ReferenceGroups = {}
        self._inputs: bytes = _signature(sorted(inputs.items()), groups)
        self._answer: bytes = _signature(result, groups)
        self._result: _Result = result

    def read(self, /, **inputs: object) -> _Result:
        """Return the verified result or raise. Never run or replay a calculation."""
        groups: _ReferenceGroups = {}
        if not _matches(sorted(inputs.items()), self._inputs, groups):
            message = "Analysis inputs changed. Recompute before reusing this result."
            raise StaleResultError(message)
        if not _matches(self._result, self._answer, groups):
            message = "The saved result changed. Recompute it from the original inputs."
            raise StaleResultError(message)
        return self._result
