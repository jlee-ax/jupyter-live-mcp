# Copyright (c) 2026 jlee-ax
"""A saved computation is usable only for matching declared inputs and an intact result."""

from __future__ import annotations

import cmath
import importlib.util
import io
import json
import math
import struct
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from typing_extensions import override

from jupyter_live_mcp.analysis import Checkpoint, StaleResultError

if TYPE_CHECKING:
    from collections.abc import Callable, Sized
    from typing import Protocol

    class _ByteOrder(Protocol):
        byteorder: str

        def newbyteorder(self, code: str) -> _ByteOrder: ...

    class _Packed(Protocol):
        dtype: _ByteOrder

        def __getitem__(self, key: slice) -> _Packed: ...
        def view(self, dtype: object) -> _Packed: ...
        def setflags(self, *, align: bool) -> None: ...

    class _Labels(Protocol):
        def __setitem__(self, key: int, value: int) -> None: ...
        def tolist(self) -> list[int]: ...

    class _Mask(_Labels, Protocol):
        shape: tuple[int, ...]
        dtype: object

    class _Index(Protocol):
        def to_numpy(self) -> _Labels: ...
        def isna(self) -> _Mask: ...

    class _IndexMap(Protocol):
        values: object
        mapping: Sized

        def get_indexer(self, labels: object) -> _Labels: ...

    class _LookupIndex(Protocol):
        is_unique: bool
        is_monotonic_increasing: bool
        hasnans: bool

        def get_loc(self, key: object) -> object: ...
        def tolist(self) -> list[object]: ...

    class _NamedIndex(Protocol):
        name: object

        def rename(self, name: object) -> _NamedIndex: ...
        def tolist(self) -> list[object]: ...

    class _TimeValues(Protocol):
        freq: object
        freqstr: str | None

    class _Series(Protocol):
        name: object
        index: object
        array: _TimeValues

    class _TextBuffer(Protocol):
        def __setitem__(self, key: int, value: object) -> None: ...

    class _TextSeries(_Series, Protocol):
        def to_numpy(self) -> _TextBuffer: ...
        def tolist(self) -> list[object]: ...
        def reindex(self, labels: range) -> _TextSeries: ...

    class _Table(Protocol):
        index: object
        columns: object

        def __getitem__(self, name: str | float) -> _Series: ...
        def copy(self) -> _Table: ...

    class _TableConstructor(Protocol):
        def __call__(
            self, data: object, *, columns: list[str] | None = None, copy: bool = False
        ) -> _Table: ...


def test_retrieve_value_only_for_equal_named_inputs() -> None:
    baseline = Checkpoint({"revenue": 42}, orders=[1, 2, 3], days=30)
    assert baseline.read(days=30, orders=[1, 2, 3]) == {"revenue": 42}
    with pytest.raises(StaleResultError):
        _ = baseline.read(days=30, orders=[3, 2, 1])
    with pytest.raises(StaleResultError):
        _ = baseline.read(days=30)
    with pytest.raises(StaleResultError):
        _ = baseline.read(days=30, sales=[1, 2, 3])
    with pytest.raises(StaleResultError):
        _ = baseline.read(days=30, orders=[1, 2, 3], currency="USD")
    with pytest.raises(ValueError, match="input"):
        _ = Checkpoint(42)


def test_mutating_either_side_refuses_a_previous_answer() -> None:
    values = {"gross": [1, 2, 3]}
    prior = [6]
    baseline = Checkpoint(prior, rows=values)
    values["gross"][0] = 10
    with pytest.raises(StaleResultError, match="input"):
        _ = baseline.read(rows=values)
    values["gross"][0] = 1
    assert baseline.read(rows=values) == [6]
    prior.append(8)
    with pytest.raises(StaleResultError, match="result"):
        _ = baseline.read(rows=values)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (True, 1),
        (False, 0.0),
        (1, 1.0),
        (-0.0, 0.0),
        ("1", b"1"),
        (b"a", b"b"),
        (["a", "bc"], ["ab", "c"]),
        ([1, 2], (1, 2)),
        ([1, [2]], [[1], 2]),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        ({"a": None}, {"a": "None"}),
        ("é", "e\u0301"),
    ],
)
def test_data_comparisons_keep_types_order_and_boundaries(a: object, b: object) -> None:
    snap = Checkpoint(b"figure", value=a)
    with pytest.raises(StaleResultError):
        _ = snap.read(value=b)


def test_refuse_unknown_values_without_serialization_hooks() -> None:
    class Sensitive:
        @override
        def __repr__(self) -> str:
            pytest.fail("no stringification")

        @override
        def __reduce__(self) -> str:
            pytest.fail("no arbitrary serialization")

    with pytest.raises(TypeError, match="unsupported"):
        _ = Checkpoint("sum", x=Sensitive())
    snap = Checkpoint("sum", x=1)
    with pytest.raises(TypeError, match="unsupported"):
        _ = snap.read(x=Sensitive())
    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(TypeError):
        _ = Checkpoint(cyclic, x=1)


def test_distinct_counts_preserve_repeated_missing_values() -> None:
    first, second = float("nan"), float("nan")
    shared = [first, first, second]
    saved = Checkpoint(len(set(shared)), rows=shared)
    another = float("nan")
    assert saved.read(rows=[another, another, float("nan")]) == 2
    with pytest.raises(StaleResultError, match="input"):
        _ = saved.read(rows=[first, second, second])
    with pytest.raises(StaleResultError, match="input"):
        _ = saved.read(rows=[float("nan") for _ in shared])
    with pytest.raises(StaleResultError, match="input"):
        _ = saved.read(rows=[first] * len(shared))
    answer = Checkpoint(shared, generation=1)
    shared[1] = float("nan")
    with pytest.raises(StaleResultError, match="result"):
        _ = answer.read(generation=1)


@pytest.mark.parametrize("change_result", [False, True])
@pytest.mark.parametrize("shared", [False, True])
def test_missing_keys_shared_between_inputs_and_result(
    *, change_result: bool, shared: bool
) -> None:
    key = float("nan")
    rows = [key]
    result = [key if shared else float("nan")]
    saved = Checkpoint(result, rows=rows)
    expected = 1 if shared else 2
    assert len(set(rows + saved.read(rows=rows))) == expected
    changed, other = (result, rows) if change_result else (rows, result)
    previous = changed[0]
    changed[0] = float("nan") if shared else other[0]
    assert len(set(rows + result)) != expected
    with pytest.raises(StaleResultError):
        _ = saved.read(rows=rows)
    changed[0] = previous
    assert saved.read(rows=rows) is result


def test_saved_counts_must_still_match_the_input_key() -> None:
    rows = [float("nan")]
    counts = {key: rows.count(key) for key in rows}
    saved = Checkpoint(counts, rows=rows)
    assert saved.read(rows=rows)[rows[0]] == 1
    rows[0] = float("nan")
    assert counts.get(rows[0], 0) == 0
    assert {key: rows.count(key) for key in rows}[rows[0]] == 1
    with pytest.raises(StaleResultError):
        _ = saved.read(rows=rows)


def test_conventional_missing_key_is_distinct_after_reconstruction() -> None:
    def distinct(rows: list[float]) -> int:
        return len({*rows, math.nan})

    rows = [math.nan]
    saved = Checkpoint(distinct(rows), rows=rows)
    assert saved.read(rows=rows) == 1
    rows[0] = float("nan")
    assert distinct(rows) == 2
    with pytest.raises(StaleResultError, match="input"):
        _ = saved.read(rows=rows)


@pytest.mark.parametrize("source", ["json", "cmath"])
def test_missing_constants_survive_only_while_they_are_the_same_key(source: str) -> None:
    raw = "[NaN]"

    def parse() -> list[float]:
        return cast("list[float]", json.loads(raw)) if source == "json" else [cmath.nan]

    def distinct(items: list[float]) -> int:
        return len(set(items + parse()))

    values = parse()
    fresh = [float("nan")]
    assert distinct(values) == 1
    assert distinct(fresh) == 2
    for rows, other in ((values, fresh), (fresh, values)):
        saved = Checkpoint(distinct(rows), rows=rows, raw=raw)
        assert saved.read(rows=rows, raw=raw) == distinct(rows)
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(rows=other, raw=raw)
        answer = rows.copy()
        held = Checkpoint(answer, raw=raw)
        answer[0] = other[0]
        with pytest.raises(StaleResultError, match="result"):
            _ = held.read(raw=raw)
        answer[0] = rows[0]
        assert held.read(raw=raw) is answer


if importlib.util.find_spec("pandas") is not None:

    def _reload(value: object) -> object:
        # Only load the synthetic values written in this test.
        pandas = importlib.import_module("pandas")
        write = cast("Callable[[object, io.BytesIO], None]", pandas.to_pickle)
        read = cast("Callable[[io.BytesIO], object]", pandas.read_pickle)
        buffer = io.BytesIO()
        write(value, buffer)
        _ = buffer.seek(0)
        return read(buffer)

    @pytest.mark.parametrize("kind", ["array", "series", "frame"])
    @pytest.mark.parametrize("location", ["input", "result", "both"])
    def test_array_sharing_can_change_a_container_comparison(kind: str, location: str) -> None:
        def make() -> object:
            if kind == "array":
                array = cast("Callable[[object], object]", importlib.import_module("numpy").array)
                return array([math.nan])
            pandas = importlib.import_module("pandas")
            if kind == "series":
                return cast("Callable[[object], object]", pandas.Series)([1])
            return cast("Callable[[object], object]", pandas.DataFrame)({"v": [1]})

        first = make()
        other = make()
        rows = [first, first]
        assert rows.count(first) == 2
        changed = [first, other]
        if kind == "array":
            assert changed.count(first) == 1
        else:
            with pytest.raises(ValueError, match="ambiguous"):
                _ = changed.count(first)
        if location == "input":
            count = Checkpoint(rows.count(first), rows=rows)
            assert count.read(rows=[other, other]) == 2
            with pytest.raises(StaleResultError, match="input"):
                _ = count.read(rows=changed)
            distinct = Checkpoint(1, a=first, b=other)
            assert distinct.read(b=make(), a=make()) == 1
            with pytest.raises(StaleResultError, match="input"):
                _ = distinct.read(a=first, b=first)
        elif location == "result":
            held = Checkpoint(rows, generation=1)
            rows[1] = other
            with pytest.raises(StaleResultError, match="result"):
                _ = held.read(generation=1)
            rows[1] = first
            assert held.read(generation=1) is rows
        else:
            linked = Checkpoint([first], key=first)
            assert first in linked.read(key=first)
            with pytest.raises(StaleResultError, match="result"):
                _ = linked.read(key=other)
            separate = Checkpoint([first], key=other)
            with pytest.raises(StaleResultError, match="result"):
                _ = separate.read(key=first)

    @pytest.mark.parametrize("kind", ["array", "series", "frame"])
    @pytest.mark.parametrize("layout", ["direct", "packed", "bytes"])
    def test_alignment_can_change_a_reduction(kind: str, layout: str) -> None:
        # The same bytes can be reduced in different orders. Do not require
        # a particular rounding result from any one platform or NumPy build.
        numpy = importlib.import_module("numpy")
        array = cast("Callable[..., _Packed]", numpy.ndarray)
        reduce = cast("Callable[[str, object], float]", numpy.einsum)
        values = [1e16, 0.0, 1.0, 0.0, -1e16, 0.0, 1.0, 0.0]
        width = 12 if layout == "packed" else 8
        data = b"".join(struct.pack("=d", v).ljust(width, b"\0") for v in values)

        def load(offset: int) -> tuple[object, float]:
            buf = bytearray(offset) + data
            if layout == "bytes":
                column = array((len(data),), dtype="u1", buffer=buf, offset=offset)
                numbers = column.view("f8")[::2]
            else:
                column = array((8,), dtype="f8", buffer=buf, offset=offset, strides=(width,))
                numbers = column[::2]
                if layout == "direct":
                    column = numbers
            if kind == "array":
                return column, reduce("i->", numbers)
            pandas = importlib.import_module("pandas")
            if kind == "series":
                factory = cast("Callable[..., object]", pandas.Series)
            else:
                factory = cast("Callable[..., object]", pandas.DataFrame)
            table = factory(column, copy=False)
            return table, reduce("i->", numbers)

        initial, total = load(0)
        same, repeated = load(8)
        shifted, _ = load(1 if layout == "direct" else 4)
        saved = Checkpoint(total, data=initial)
        assert saved.read(data=same) == repeated
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(data=shifted)
        result = [initial]
        held = Checkpoint(result, generation=1)
        result[0] = shifted
        with pytest.raises(StaleResultError, match="result"):
            _ = held.read(generation=1)
        result[0] = same
        assert held.read(generation=1) is result

    def test_explicit_byte_order_is_part_of_an_array_schema() -> None:
        array = cast("Callable[..., _Packed]", importlib.import_module("numpy").array)
        values = array([1.0, 2.0], dtype="f8")
        native = "<" if sys.byteorder == "little" else ">"
        explicit = values.view(values.dtype.newbyteorder(native))
        assert values.dtype.byteorder == "="
        assert explicit.dtype.byteorder == native
        saved = Checkpoint(values.dtype.byteorder, data=values)
        assert saved.read(data=values) == "="
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(data=explicit)

    def test_alignment_eligibility_can_change_in_place() -> None:
        array = cast("Callable[..., _Packed]", importlib.import_module("numpy").array)
        values = array([1.0, 2.0])
        saved = Checkpoint(3.0, data=values)
        values.setflags(align=False)
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(data=values)
        values.setflags(align=True)
        assert saved.read(data=values) == 3.0

    def test_decoded_missing_key_after_reload() -> None:
        raw = "[NaN]"
        items = cast("list[float]", json.loads(raw))

        def distinct(values: list[float]) -> int:
            return len(set(values + cast("list[float]", json.loads(raw))))

        saved = Checkpoint(distinct(items), values=items, raw=raw)
        assert saved.read(values=items, raw=raw) == 1
        restored = cast("list[float]", _reload(items))
        assert distinct(restored) == 2
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(values=restored, raw=raw)

    @pytest.mark.parametrize("as_series", [False, True])
    @pytest.mark.parametrize("keys", [["A", "B"], [1, 2]])
    def test_shared_index_storage_can_disagree_with_lookup(
        keys: list[object], *, as_series: bool
    ) -> None:
        pandas = importlib.import_module("pandas")
        table = cast("_TableConstructor", pandas.DataFrame)
        index = cast("Callable[..., _LookupIndex]", pandas.Index)
        array = cast("Callable[..., _TextBuffer]", importlib.import_module("numpy").array)
        amounts = [100, 50]
        frame = table({"amount": amounts})
        rows = frame["amount"] if as_series else frame

        dtype = object if isinstance(keys[0], str) else None

        def lookup() -> int:
            key = cast("_LookupIndex", rows.index).get_loc(keys[0])
            assert type(key) is int
            return amounts[key]

        rows.index = index(keys, dtype=dtype)
        saved = Checkpoint(lookup(), data=rows)
        retained = Checkpoint(rows, generation=1)
        assert saved.read(data=rows) == amounts[0]
        values = array(keys[::-1], dtype=dtype)
        other = index(values, dtype=dtype, copy=False)
        rows.index = other
        assert lookup() == amounts[1]
        values[0], values[1] = keys
        if other.tolist() == keys and lookup() == amounts[1]:
            with pytest.raises(StaleResultError, match="input"):
                _ = saved.read(data=rows)
            with pytest.raises(StaleResultError, match="result"):
                _ = retained.read(generation=1)
            with pytest.raises(TypeError):
                _ = Checkpoint(lookup(), data=rows)
        rows.index = index(keys, dtype=dtype)
        assert lookup() == saved.read(data=rows) == amounts[0]
        assert retained.read(generation=1) is rows

    @pytest.mark.parametrize(
        ("initial", "current"),
        [
            ([2, 0, 2, 4, 3, 5], [2, 0, 2, 3, 4, 5]),
            ([4, 0, 2, 0, 3, 1], [2, 0, 2, 0, 3, 1]),
        ],
    )
    def test_non_unique_index_with_a_stale_key_or_position(
        initial: list[int], current: list[int]
    ) -> None:
        pandas = importlib.import_module("pandas")
        table = cast("_TableConstructor", pandas.DataFrame)
        index = cast("Callable[..., _LookupIndex]", pandas.Index)
        array = cast("Callable[..., _TextBuffer]", importlib.import_module("numpy").array)
        frame = table({"amount": current})
        valid = index(current)
        frame.index = valid
        assert not valid.is_unique
        saved = Checkpoint(sum(current), data=frame)
        values = array(initial)
        cached = index(values, copy=False)
        frame.index = cached
        assert not cached.is_unique
        assert cached.get_loc(4) == initial.index(4)
        for position, value in enumerate(current):
            values[position] = value
        if cached.tolist() == current:
            # For duplicate labels a scalar lookup may scan the rows and
            # succeed even when the vectorized lookup still has an old key.
            active = cast("_IndexMap", vars(cached)["_cache"]["_engine"])
            fresh = cast("_IndexMap", vars(valid)["_cache"]["_engine"])
            positions = active.get_indexer(fresh.values).tolist()
            expected = fresh.get_indexer(fresh.values).tolist()
            if positions != expected or len(active.mapping) != len(fresh.mapping):
                with pytest.raises(StaleResultError, match="input"):
                    _ = saved.read(data=frame)
                with pytest.raises(TypeError):
                    _ = Checkpoint(sum(current), data=frame)
        frame.index = index(current)
        assert saved.read(data=frame) == sum(current)

    @pytest.mark.parametrize("attribute", ["is_unique", "is_monotonic_increasing", "hasnans"])
    def test_index_properties_must_match_the_current_labels(attribute: str) -> None:
        pandas = importlib.import_module("pandas")
        table = cast("_TableConstructor", pandas.DataFrame)
        index = cast("Callable[..., _LookupIndex]", pandas.Index)
        array = cast("Callable[..., _TextBuffer]", importlib.import_module("numpy").array)
        first = {"is_unique": 2.0, "is_monotonic_increasing": 3.0, "hasnans": math.nan}
        labels = [1.0, 2.0]
        frame = table({"amount": [1, 2]})
        frame.index = index(labels)

        def observed(labels: object) -> bool:
            current = cast("_LookupIndex", labels)
            if attribute == "is_unique":
                return current.is_unique
            if attribute == "hasnans":
                return current.hasnans
            return current.is_monotonic_increasing

        previous = observed(frame.index)
        saved = Checkpoint(previous, data=frame)
        values = array([first[attribute], 2.0])
        other = index(values, copy=False)
        frame.index = other
        assert observed(other) != previous
        values[0] = labels[0]
        if other.tolist() == labels and observed(other) != previous:
            with pytest.raises(StaleResultError, match="input"):
                _ = saved.read(data=frame)
            with pytest.raises(TypeError):
                _ = Checkpoint(previous, data=frame)
        frame.index = index(labels)
        assert saved.read(data=frame) == observed(frame.index)

    # Exercise real named views when running in an analyst's kernel.
    # The controller itself deliberately has no pandas dependency.
    @pytest.mark.parametrize("as_series", [False, True])
    def test_range_index_must_match_its_visible_values(*, as_series: bool) -> None:
        table = cast("_TableConstructor", importlib.import_module("pandas").DataFrame)
        amounts = [1, 2, 3]
        frame = table({"x": amounts})
        rows = frame["x"] if as_series else frame
        index = cast("_Index", rows.index)

        def weighted_total() -> int:
            return sum(
                key * value for key, value in zip(index.to_numpy().tolist(), amounts, strict=True)
            )

        assert weighted_total() == 8
        as_input = Checkpoint(weighted_total(), rows=rows)
        as_answer = Checkpoint(rows, generation=1)
        labels = index.to_numpy()
        # Simply asking for a NumPy view must not invalidate an unchanged range.
        assert labels.tolist() == [0, 1, 2]
        assert as_input.read(rows=rows) == 8
        try:
            labels[0] = 10
        except ValueError:
            # Versions that expose only a read-only view leave the index intact.
            assert index.to_numpy().tolist() == [0, 1, 2]
        if index.to_numpy().tolist() == [0, 1, 2]:
            assert as_input.read(rows=rows) == 8
            assert as_answer.read(generation=1) is rows
            return
        assert index.to_numpy().tolist() == [10, 1, 2]
        assert weighted_total() == 18
        with pytest.raises(StaleResultError, match="input"):
            _ = as_input.read(rows=rows)
        with pytest.raises(StaleResultError, match="result"):
            _ = as_answer.read(generation=1)
        with pytest.raises(TypeError):
            _ = Checkpoint(weighted_total(), rows=rows)

    @pytest.mark.parametrize("axis", ["series", "rows", "columns", "named"])
    def test_range_mask_must_match_the_visible_selection(axis: str) -> None:
        pandas = importlib.import_module("pandas")
        table = cast("_TableConstructor", pandas.DataFrame)
        amounts = [10, 20, 30]
        frame = table([amounts]) if axis == "columns" else table({"x": amounts})
        rows = frame["x"] if axis == "series" else frame

        def labels() -> _Index:
            if axis == "columns":
                return cast("_Index", frame.columns)
            if axis == "named":
                return cast("_Index", frame["x"].index)
            return cast("_Index", rows.index)

        def total() -> int:
            missing = labels().isna().tolist()
            return sum(v for v, skip in zip(amounts, missing, strict=True) if not skip)

        assert total() == 60
        saved = Checkpoint(total(), rows=rows)
        held = Checkpoint(rows, generation=1)
        if axis == "named":
            # The named column can keep a separate, equivalent RangeIndex.
            frame["x"].index = cast("Callable[[int], object]", pandas.RangeIndex)(3)
        mask = labels().isna()
        assert saved.read(rows=rows) == total() == 60
        assert held.read(generation=1) is rows
        mask[1] = True
        assert total() == 40
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(rows=rows)
        with pytest.raises(StaleResultError, match="result"):
            _ = held.read(generation=1)
        with pytest.raises(TypeError):
            _ = Checkpoint(total(), rows=rows)
        with pytest.raises(TypeError):
            _ = Checkpoint(rows, generation=1)
        # The serialized range contains labels, not the mutated mask.
        assert saved.read(rows=_reload(rows)) == 60
        mask[1] = False
        assert saved.read(rows=rows) == total() == 60
        assert held.read(generation=1) is rows

    @pytest.mark.parametrize("ordinary", [False, True])
    @pytest.mark.parametrize("change", ["shape", "dtype"])
    def test_index_mask_requires_one_boolean_per_label(change: str, *, ordinary: bool) -> None:
        pandas = importlib.import_module("pandas")
        table = cast("_TableConstructor", pandas.DataFrame)
        frame = table({"x": [1, 2, 3]})
        if ordinary:
            frame.index = [5, 2, 9]
        saved = Checkpoint(6, rows=frame)
        mask = cast("_Index", frame.index).isna()
        assert saved.read(rows=frame) == 6
        shape, dtype = mask.shape, mask.dtype
        if change == "shape":
            mask.shape = (1, 3)
        else:
            # Zero bytes may compare equal to False but no longer select as booleans.
            mask.dtype = "uint8"
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(rows=frame)
        with pytest.raises(TypeError):
            _ = Checkpoint(6, rows=frame)
        mask.shape, mask.dtype = shape, dtype
        assert saved.read(rows=frame) == 6

    @pytest.mark.parametrize("as_series", [False, True])
    @pytest.mark.parametrize("factory", ["date_range", "timedelta_range"])
    def test_temporal_frequency_is_part_of_the_result(factory: str, *, as_series: bool) -> None:
        pandas = importlib.import_module("pandas")
        table = cast("_TableConstructor", pandas.DataFrame)
        make = cast("Callable[..., object]", getattr(pandas, factory))
        start = "2024-01-01" if factory == "date_range" else "1D"
        frame = table({"x": make(start, periods=3, freq="D")})
        column = frame["x"]
        rows = column if as_series else frame
        before = column.array.freqstr
        as_input = Checkpoint(before, rows=rows)
        as_answer = Checkpoint(rows, generation=1)
        assert as_input.read(rows=rows) == before
        column.array.freq = "D" if before is None else None
        assert column.array.freqstr != before
        if not as_series and frame["x"].array.freqstr == before:
            # Copy-on-write isolated this Series. The table still agrees.
            assert as_input.read(rows=frame) == before
            assert as_answer.read(generation=1) is frame
            return
        with pytest.raises(StaleResultError, match="input"):
            _ = as_input.read(rows=rows)
        with pytest.raises(StaleResultError, match="result"):
            _ = as_answer.read(generation=1)

    @pytest.mark.parametrize(
        "kind", ["BusinessDay", "BusinessHour", "CustomBusinessDay", "CustomBusinessHour"]
    )
    def test_business_frequency_preserves_the_actual_calendar(kind: str) -> None:
        pandas = importlib.import_module("pandas")
        offsets = importlib.import_module("pandas.tseries.offsets")
        constructor = cast("Callable[..., object]", getattr(offsets, kind))
        dates = cast("Callable[..., object]", pandas.date_range)
        series = cast("Callable[..., _Series]", pandas.Series)
        custom = kind.startswith("Custom")
        first = constructor(holidays=["2026-02-02"]) if custom else constructor()
        rows = series(dates("2026-01-05 10:00", periods=3, freq=first))
        rows.array.freq = first
        label = rows.array.freqstr
        saved = Checkpoint(label, rows=rows)
        answer = Checkpoint(rows, series=1)
        assert saved.read(rows=rows) == label
        assert answer.read(series=1) is rows
        # A future holiday can change forecasts while all observed dates
        # and the pandas frequency abbreviation still match.
        rows.array.freq = constructor(holidays=["2026-02-03"]) if custom else None
        if custom:
            assert rows.array.freqstr == label
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(rows=rows)
        with pytest.raises(StaleResultError, match="result"):
            _ = answer.read(series=1)
        rows.array.freq = first
        assert saved.read(rows=rows) == label

    @pytest.mark.parametrize("widths", [(18,), (17, 18, 19), (32,), (33,), (8, 28), (28, 8)])
    def test_order_ids_keep_their_boundaries_across_text_chunks(widths: tuple[int, ...]) -> None:
        series = cast("Callable[..., _TextSeries]", importlib.import_module("pandas").Series)
        # Uneven halves put the proposed split on either side of the actual boundary.
        if len(widths) == 2:
            rows = ["주" * widths[i // 2048] for i in range(4096)]
        else:
            rows = ["주" * widths[i % len(widths)] for i in range(4096)]
        cut = len(rows) * 65536 // sum(map(len, rows))
        # Put both possible separators across the estimated split. Moving
        # either boundary keeps the concatenated characters identical.
        rows[cut - 1] = "A" + rows[cut - 1][2:] + "\0"
        rows[cut] = "\x1f" + rows[cut][1:]
        saved = Checkpoint(len(set(rows)), orders=series(rows, dtype="object"))
        assert saved.read(orders=series(rows, dtype="object")) == len(set(rows))
        for i in (1, cut, len(rows) - 1):
            changed = rows.copy()
            changed[i - 1] += rows[i][:1]
            changed[i] = rows[i][1:]
            assert "".join(changed) == "".join(rows)
            with pytest.raises(StaleResultError, match="input"):
                _ = saved.read(orders=series(changed, dtype="object"))

    @pytest.mark.parametrize("as_series", [False, True])
    def test_missing_text_preserves_distinct_counts(*, as_series: bool) -> None:
        pandas = importlib.import_module("pandas")
        strings = cast("Callable[..., object]", pandas.StringDtype)
        series = cast("Callable[..., _TextSeries]", pandas.Series)
        table = cast("_TableConstructor", pandas.DataFrame)
        try:
            dtype = strings(storage="python", na_value=float("nan"))
        except TypeError:
            # Older pandas only supports the single pd.NA sentinel.
            dtype = strings(storage="python")
        city = series(["A", None, None], dtype=dtype)
        frame = table({"city": city})
        rows = city if as_series else frame
        column = city if as_series else cast("_TextSeries", frame["city"])
        count = len(set(column.tolist()))
        assert count == 2
        saved = Checkpoint(count, rows=rows)
        answer = Checkpoint(rows, version=1)
        assert saved.read(rows=rows) == count
        previous = column.tolist()[1]
        if type(previous) is not float:
            assert previous is column.tolist()[2]
            return
        values = column.to_numpy()
        try:
            values[1] = float("nan")
        except ValueError:
            # The caller cannot update a read-only view.
            assert len(set(column.tolist())) == count
        if len(set(column.tolist())) == count:
            assert saved.read(rows=rows) == count
            return
        assert len(set(column.tolist())) == 3
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(rows=rows)
        with pytest.raises(StaleResultError, match="result"):
            _ = answer.read(version=1)
        values[1] = previous
        assert saved.read(rows=rows) == count

    @pytest.mark.parametrize("as_series", [False, True])
    def test_missing_text_after_reload_and_reindex(*, as_series: bool) -> None:
        pandas = importlib.import_module("pandas")
        strings = cast("Callable[..., object]", pandas.StringDtype)
        series = cast("Callable[..., _TextSeries]", pandas.Series)
        table = cast("_TableConstructor", pandas.DataFrame)
        try:
            dtype = strings(storage="python", na_value=float("nan"))
        except TypeError:
            dtype = strings(storage="python")
        city = series(["A", None], dtype=dtype, name="city")
        rows = city if as_series else table({"city": city})

        def distinct(data: object) -> int:
            column = data if as_series else cast("_Table", data)["city"]
            return len(set(cast("_TextSeries", column).reindex(range(3)).tolist()))

        # Only round-trip the two rows just created here. Adding a row fills
        # it with the dtype's own missing value, which may differ after reload.
        count = distinct(rows)
        assert count == 2
        saved = Checkpoint(count, rows=rows)
        assert saved.read(rows=rows) == count
        loaded = _reload(rows)
        if type(city.tolist()[1]) is not float:
            assert distinct(loaded) == count == saved.read(rows=loaded)
            return
        assert distinct(loaded) == 3
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(rows=loaded)
        fresh = Checkpoint(distinct(loaded), rows=loaded)
        assert fresh.read(rows=loaded) == 3

    def test_missing_key_recreated_by_a_text_conversion() -> None:
        pandas = importlib.import_module("pandas")
        numpy = importlib.import_module("numpy")
        strings = cast("Callable[..., object]", pandas.StringDtype)
        series = cast("Callable[..., _TextSeries]", pandas.Series)
        key = cast("float", numpy.nan)
        try:
            dtype = strings(storage="python", na_value=float("nan"))
        except TypeError:
            dtype = None

        def distinct(data: list[object]) -> int:
            converted = [key] if dtype is None else series(data, dtype=dtype).tolist()
            return len(set(data + converted))

        rows: list[object] = ["A", key]
        loaded = cast("list[object]", _reload(rows))
        assert distinct(rows) == 2
        assert distinct(loaded) == 3
        for current, other in ((rows, loaded), (loaded, rows)):
            saved = Checkpoint(distinct(current), rows=current)
            assert saved.read(rows=current) == distinct(current)
            with pytest.raises(StaleResultError, match="input"):
                _ = saved.read(rows=other)

    @pytest.mark.parametrize("change", ["copy", "reload", "rename"])
    def test_missing_column_key_shared_with_a_saved_label(change: str) -> None:
        pandas = importlib.import_module("pandas")
        numpy = importlib.import_module("numpy")
        key = cast("float", numpy.nan)
        table = cast("Callable[..., _Table]", pandas.DataFrame)
        frame = table([[1, 2], [3, 4]], columns=[1.0, key])
        label = frame[key].name

        def distinct(data: _Table) -> int:
            return len({label, data[key].name})

        before = distinct(frame)
        saved = Checkpoint(before, rows=frame, key=key, label=label)
        assert saved.read(rows=frame, key=key, label=label) == before
        totals = Checkpoint({label: 6}, rows=frame, key=key)
        new = frame
        if change == "copy":
            new = frame.copy()
        elif change == "reload":
            new = cast("_Table", _reload(frame))
        else:
            number = cast("Callable[[str], object]", numpy.float64)
            new[key].name = number("nan")
        if before == 2:
            # Copy-on-write can already return a fresh name on every lookup.
            assert distinct(new) == saved.read(rows=new, key=key, label=label) == 2
            return
        assert before == 1
        assert distinct(new) == 2
        assert {label: 6}.get(new[key].name, 0) == 0
        with pytest.raises(StaleResultError):
            _ = saved.read(rows=new, key=key, label=label)
        with pytest.raises(StaleResultError):
            _ = totals.read(rows=new, key=key)
        fresh = Checkpoint({new[key].name: 6}, rows=new, key=key)
        assert fresh.read(rows=new, key=key)[new[key].name] == 6

    @pytest.mark.parametrize("axis", ["range", "index", "text"])
    def test_missing_keys_in_a_detached_column_index(axis: str) -> None:
        pandas = importlib.import_module("pandas")
        table = cast("_TableConstructor", pandas.DataFrame)
        index = cast("Callable[..., _NamedIndex]", pandas.Index)
        frame = table({"amt": [1, 2]})
        if axis == "text":
            strings = cast("Callable[..., object]", pandas.StringDtype)
            try:
                dtype = strings(storage="python", na_value=float("nan"))
            except TypeError:
                dtype = strings(storage="python")
            frame.index = _reload(index(["A", None], dtype=dtype))
        elif axis == "index":
            frame.index = index([10, 20], name=float("nan"))
        else:
            cast("_NamedIndex", frame.index).name = float("nan")

        def keys(labels: object) -> list[object]:
            values = cast("_NamedIndex", labels)
            return values.tolist() if axis == "text" else [values.name]

        def count() -> int:
            return len(set(keys(frame.index) + keys(frame["amt"].index)))

        before = count()
        saved = Checkpoint(before, rows=frame)
        result = Checkpoint(frame, generation=1)
        column = frame["amt"]
        labels = cast("_NamedIndex", frame.index)
        column.index = _reload(labels) if axis == "text" else labels.rename(float("nan"))
        if frame["amt"] is not column or (axis == "text" and type(keys(labels)[1]) is not float):
            # Copy-on-write leaves the table intact. Older text columns use pd.NA.
            assert count() == before == saved.read(rows=frame)
            assert result.read(generation=1) is frame
            return
        assert count() == before + 1
        with pytest.raises(StaleResultError, match="input"):
            _ = saved.read(rows=frame)
        with pytest.raises(StaleResultError, match="result"):
            _ = result.read(generation=1)
        with pytest.raises(TypeError, match="unsupported"):
            _ = Checkpoint(count(), rows=frame)
        column.index = frame.index
        assert saved.read(rows=frame) == before

    @pytest.mark.parametrize("label", ["name", "index"])
    @pytest.mark.parametrize("duplicates", [False, True])
    def test_detached_named_view_cannot_reuse_an_answer(label: str, *, duplicates: bool) -> None:
        pandas = importlib.import_module("pandas")
        table = cast("_TableConstructor", pandas.DataFrame)
        labels = ["a", "b", "c", "c" if duplicates else "d"]
        frame = table([[1, 10, 1, 0], [2, 100, 1, 0]], columns=labels, copy=False)
        as_input = Checkpoint(210, rows=frame)
        as_output = Checkpoint(frame, generation=1)
        column = frame["a"]
        if label == "index":
            column.index = [1, 0]
        else:
            column.name = "revised"
        if frame["a"] is not column:
            # Copy-on-write can leave the original table entirely intact.
            assert as_input.read(rows=frame) == 210
            assert as_output.read(generation=1) is frame
            return
        with pytest.raises(StaleResultError, match="input"):
            _ = as_input.read(rows=frame)
        with pytest.raises(StaleResultError, match="result"):
            _ = as_output.read(generation=1)
        with pytest.raises(TypeError):
            _ = Checkpoint(210, rows=frame)

    def test_column_partitions_can_change_the_order_of_a_row_sum() -> None:
        pandas = importlib.import_module("pandas")
        numpy = importlib.import_module("numpy")
        table = cast("_TableConstructor", pandas.DataFrame)
        labels = list("abcdefgh")
        values = [1e16, 1.0, -1e16, 1.0, 1.0, 1.0, 1.0, 1.0]
        array = cast("Callable[[list[list[float]]], object]", numpy.array)
        matrix = table(array([values, values]), columns=labels, copy=False)
        columns = table({key: matrix[key] for key in labels}, copy=False)
        saved = Checkpoint([4.0, 4.0], rows=matrix)
        assert saved.read(rows=matrix) == [4.0, 4.0]
        with pytest.raises(StaleResultError):
            _ = saved.read(rows=columns)


def test_no_kernel_module_path_unless_explicitly_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_runtime import environment  # noqa: PLC0415  # pyright: ignore[reportImplicitRelativeImport]

    from jupyter_live_mcp.runtime import SessionManager  # noqa: PLC0415

    for option in ("0", "1"):
        monkeypatch.setenv("JLM_EXPERIMENT_ANALYSIS", option)
        folder = tmp_path / option
        folder.mkdir()
        runtime = SessionManager(tmp_path)
        runtime._state = folder  # pyright: ignore[reportPrivateUsage]
        _ = runtime._prepare(tmp_path, environment("python"))  # pyright: ignore[reportPrivateUsage]
        kernel = folder / "data/kernels/jupyter-live/kernel.json"
        data = cast("dict[str, object]", json.loads(kernel.read_bytes()))
        if option == "0":
            assert "env" not in data
        else:
            module = folder / "analysis" / "jupyter_live_analysis.py"
            assert data["env"] == {"PYTHONPATH": str(module.parent)}
            assert [p.name for p in module.parent.iterdir()] == [module.name]
            source = Path(__file__).parents[1] / "src/jupyter_live_mcp/analysis.py"
            assert module.read_bytes() == source.read_bytes()
