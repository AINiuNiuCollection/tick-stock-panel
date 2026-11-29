from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from app.backtest import czsc_signals as module
from app.backtest.czsc_signals import materialize_czsc_signals
from app.custom.czsc.domain.interval_nest import NestResult


class _FakeNest:
    def __init__(self, *, confirmed: bool = True, sub_div_end: date | None = None):
        self.confirmed = confirmed
        self.sub_div_end = sub_div_end
        self.calls: list[tuple[str, str, str, str]] = []

    def verify(self, symbol: str, freq: str, edt, direction: str) -> NestResult:
        self.calls.append((symbol, freq, str(edt), direction))
        return NestResult(
            self.confirmed,
            "30分钟",
            sub_div_end=(
                datetime.combine(self.sub_div_end, datetime.min.time())
                if self.sub_div_end is not None
                else None
            ),
            source_unavailable=False,
        )


class _FakeAnalyzer:
    def __init__(self, points: dict[str, list], nest: _FakeNest | None = None):
        self.points = points
        self.nest_verifier = nest or _FakeNest()
        self.symbols: list[str] = []

    def analyze(self, request) -> dict:
        self.symbols.append(request.symbol)
        return {"bs_points": self.points.get(request.symbol, [])}


def _point(signal_type: str, dt: str, passes: list[str] | None = None):
    return SimpleNamespace(
        type=signal_type,
        dt=dt,
        divergence_pass=list(passes or []),
    )


def _panel() -> pl.DataFrame:
    dates = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]
    return pl.DataFrame(
        {
            "symbol": ["AAA"] * 4 + ["BBB"] * 4,
            "date": dates + dates,
            "close": [10.0] * 8,
        }
    )


@pytest.fixture
def fake_analyzer(monkeypatch):
    analyzer = _FakeAnalyzer(
        {
            "AAA": [
                _point("B1", "2024-01-01", ["macd_area", "dif"]),
                _point("B2", "2024-01-04"),
                _point("S1", "2024-01-05", ["macd_area", "dif"]),
                _point("B3", "2024-01-02", ["macd_area"]),
            ],
        },
        nest=_FakeNest(confirmed=True, sub_div_end=date(2024, 1, 3)),
    )
    monkeypatch.setattr(module, "_ANALYZER", analyzer)
    return analyzer


def _row(frame: pl.DataFrame, symbol: str, day: date) -> dict:
    return frame.filter(
        (pl.col("symbol") == symbol) & (pl.col("date") == day)
    ).row(0, named=True)


def test_materialize_uses_confirmation_date_and_hit_filter(fake_analyzer):
    frame = materialize_czsc_signals(
        _panel(),
        {"czsc_freq": "日线", "bs_b1_sub_confirm": True, "min_divergence_hits": 2},
        {
            "signal_czsc_b1",
            "signal_czsc_b2",
            "signal_czsc_b3",
            "signal_czsc_s1",
        },
    )

    assert _row(frame, "AAA", date(2024, 1, 3))["signal_czsc_b1"] is True
    assert _row(frame, "AAA", date(2024, 1, 2))["signal_czsc_b1"] is False
    assert _row(frame, "AAA", date(2024, 1, 4))["signal_czsc_b2"] is True
    assert _row(frame, "AAA", date(2024, 1, 5))["signal_czsc_s1"] is True
    assert not frame["signal_czsc_b3"].any()
    assert not frame.filter(pl.col("symbol") == "BBB")[
        ["signal_czsc_b1", "signal_czsc_b2", "signal_czsc_s1"]
    ].to_numpy().any()
    assert fake_analyzer.nest_verifier.calls == [
        ("AAA", "日线", "2024-01-01", "down")
    ]


def test_confirm_delay_shifts_signal_forward(monkeypatch):
    """signal_confirm_delay=1: 在确认日基础上再等1根K线。"""
    analyzer = _FakeAnalyzer(
        {"AAA": [_point("B2", "2024-01-02", ["macd_area", "dif"])]},
        nest=_FakeNest(confirmed=False),
    )
    monkeypatch.setattr(module, "_ANALYZER", analyzer)
    frame = materialize_czsc_signals(
        _panel(),
        {"czsc_freq": "日线", "min_divergence_hits": 2, "signal_confirm_delay": 1},
        {"signal_czsc_b2"},
    )
    # 无 confirm_dt 时回退 dt(01-02)→映射面板 01-02→再延迟1根到 01-03
    assert _row(frame, "AAA", date(2024, 1, 2))["signal_czsc_b2"] is False
    assert _row(frame, "AAA", date(2024, 1, 3))["signal_czsc_b2"] is True


def test_confirm_dt_is_used_as_signal_date(monkeypatch):
    """分型确认日(confirm_dt=04-08)晚于中心日(dt=04-03)时, 信号落在确认日。

    语义: 04-03 出现B2买点, 04-08 收盘才确认该分型成立, 04-09(T+1)开盘入场。
    """
    point = _point("B2", "2025-04-03", ["macd_area", "dif"])
    point.confirm_dt = "2025-04-08"
    analyzer = _FakeAnalyzer({"AAA": [point]}, nest=_FakeNest(confirmed=False))
    monkeypatch.setattr(module, "_ANALYZER", analyzer)

    panel = pl.DataFrame({
        "symbol": ["AAA"] * 6,
        "date": [
            date(2025, 4, 3), date(2025, 4, 4), date(2025, 4, 7),
            date(2025, 4, 8), date(2025, 4, 9), date(2025, 4, 10),
        ],
    })
    frame = materialize_czsc_signals(
        panel, {"czsc_freq": "日线", "min_divergence_hits": 2},
        {"signal_czsc_b2"},
    )
    assert _row(frame, "AAA", date(2025, 4, 3))["signal_czsc_b2"] is False
    assert _row(frame, "AAA", date(2025, 4, 8))["signal_czsc_b2"] is True
    # 04-09 是 T+1 成交日, 信号本身落在 04-08 (撮合层负责右移到次日开盘)


def test_weekly_uses_point_date_without_sublevel(monkeypatch):
    analyzer = _FakeAnalyzer(
        {"AAA": [_point("B1", "2024-01-01", ["macd_area", "dif"])]},
        nest=_FakeNest(confirmed=False),
    )
    monkeypatch.setattr(module, "_ANALYZER", analyzer)

    frame = materialize_czsc_signals(
        _panel(),
        {"czsc_freq": "周线", "bs_b1_sub_confirm": True, "min_divergence_hits": 0},
        {"signal_czsc_b1"},
    )

    assert _row(frame, "AAA", date(2024, 1, 2))["signal_czsc_b1"] is True
    assert analyzer.nest_verifier.calls == []


def test_unconfirmed_daily_b1_is_dropped(monkeypatch):
    analyzer = _FakeAnalyzer(
        {"AAA": [_point("B1", "2024-01-01", ["macd_area", "dif"])]},
        nest=_FakeNest(confirmed=False),
    )
    monkeypatch.setattr(module, "_ANALYZER", analyzer)

    frame = materialize_czsc_signals(
        _panel(),
        {"czsc_freq": "日线", "bs_b1_sub_confirm": True, "min_divergence_hits": 0},
        {"signal_czsc_b1"},
    )

    assert not frame["signal_czsc_b1"].any()


def test_source_unavailable_daily_b1_falls_back_to_point_date(monkeypatch):
    class _UnavailableNest(_FakeNest):
        def verify(self, symbol: str, freq: str, edt, direction: str) -> NestResult:
            return NestResult(False, "30分钟", source_unavailable=True)

    analyzer = _FakeAnalyzer(
        {"AAA": [_point("B1", "2024-01-01", ["macd_area", "dif"])]},
        nest=_UnavailableNest(),
    )
    monkeypatch.setattr(module, "_ANALYZER", analyzer)

    frame = materialize_czsc_signals(
        _panel(),
        {"czsc_freq": "日线", "bs_b1_sub_confirm": True, "min_divergence_hits": 0},
        {"signal_czsc_b1"},
    )

    assert _row(frame, "AAA", date(2024, 1, 2))["signal_czsc_b1"] is True


def test_symbols_scope_limits_analysis(monkeypatch):
    analyzer = _FakeAnalyzer(
        {"AAA": [_point("B2", "2024-01-04")], "BBB": [_point("B2", "2024-01-04")]}
    )
    monkeypatch.setattr(module, "_ANALYZER", analyzer)

    frame = materialize_czsc_signals(
        _panel(),
        {"czsc_freq": "日线", "min_divergence_hits": 0},
        {"signal_czsc_b2"},
        symbols=["AAA"],
    )

    assert analyzer.symbols == ["AAA"]
    assert _row(frame, "AAA", date(2024, 1, 4))["signal_czsc_b2"] is True
    assert not frame.filter(pl.col("symbol") == "BBB")["signal_czsc_b2"].any()
