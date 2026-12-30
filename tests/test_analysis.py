# Copyright (c) 2026 jlee-ax
"""A saved computation is usable only for matching declared inputs and an intact result."""

from __future__ import annotations

import importlib.util
import io
import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from typing_extensions import override

from jupyter_live_mcp.analysis import Checkpoint, StaleResultError

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Protocol

    class _Labels(Protocol):
        def __setitem__(self, key: int, value: int) -> None: ...
        def tolist(self) -> list[int]: ...

    class _Index(Protocol):
        def to_numpy(self) -> _Labels: ...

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
