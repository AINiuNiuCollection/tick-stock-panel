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
        {"AAA": [_point("B1", "2024-01-02", ["macd_area", "dif"])]},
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
        {"AAA": [_point("B1", "2024-01-02", ["macd_area", "dif"])]},
        nest=_UnavailableNest(),
    )
    monkeypatch.setattr(module, "_ANALYZER", analyzer)

    frame = materialize_czsc_signals(
        _panel(),
        {"czsc_freq": "日线", "bs_b1_sub_confirm": True, "min_divergence_hits": 0},
        {"signal_czsc_b1"},
    )

    assert _row(frame, "AAA", date(2024, 1, 2))["signal_czsc_b1"] is True


def test_confirm_dt_survives_real_schema_conversion(monkeypatch):
    """真实转换链回归: 域 BsPoint --asdict--> BsPointItem(pydantic) 不丢 confirm_dt。

    历史: BsPointItem 未声明 confirm_dt 字段, service 层
    BsPointItem(**asdict(bp)) 把它静默丢弃 -> 物化层回退 dt (分型中心日),
    "分型确认日防前视"防线整体失效 (实测提前 1 天入场)。本测试钉住
    schema->物化整条链, 防止 SimpleNamespace 替身测试掩盖真实链路断裂。
    """
    from dataclasses import asdict

    from app.custom.czsc.domain.models import BsPoint
    from app.custom.czsc.schemas import BsPointItem

    domain_bp = BsPoint(
        dt="2025-04-03",
        type="B2",
        direction="买",
        price=10.5,
        bi_direction="Direction.Down",
        zs_index=0,
        macd_area_prev=1.0,
        macd_area_cur=0.5,
        dif_peak_prev=-1.0,
        dif_peak_cur=-0.6,
        dea_peak_prev=None,
        dea_peak_cur=None,
        divergence_type="盘整背驰:macd_area",
        divergence_pass=["macd_area"],
        macd_area_mode="split",
        definition_mode="practical",
        confirm_dt="2025-04-08",
    )
    item = BsPointItem(**asdict(domain_bp))
    assert item.confirm_dt == "2025-04-08"

    # 端到端: 物化层用真实 schema 对象时, 信号须落在确认日而非分型中心日
    analyzer = _FakeAnalyzer({"AAA": [item]}, nest=_FakeNest(confirmed=False))
    import app.backtest.czsc_signals as module

    monkeypatch.setattr(module, "_ANALYZER", analyzer)
    panel = pl.DataFrame({
        "symbol": ["AAA"] * 6,
        "date": [
            date(2025, 4, 3), date(2025, 4, 4), date(2025, 4, 7),
            date(2025, 4, 8), date(2025, 4, 9), date(2025, 4, 10),
        ],
    })
    frame = materialize_czsc_signals(
        panel,
        {"czsc_freq": "日线", "min_divergence_hits": 0},
        {"signal_czsc_b2"},
    )
    assert _row(frame, "AAA", date(2025, 4, 3))["signal_czsc_b2"] is False
    assert _row(frame, "AAA", date(2025, 4, 8))["signal_czsc_b2"] is True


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


def test_analysis_start_decoupled_from_capture_window(monkeypatch):
    """分析窗口与捕捉区间解耦 (2026-11-30): 捕捉面板起点 2024 年, 但分析请求的
    start 须为空 (service.with_defaults 补 2015 固定锚), 不随捕捉起点漂移。

    历史: 物化层曾把 panel 起点当分析起点传入, 中枢分解随用户区间选择翻转,
    产生实盘不可得的窗口形状幻影信号 (002027 B1@2022-10-31 根因)。
    """
    base = _FakeAnalyzer({"AAA": [_point("B2", "2024-01-04")]})
    requests = []

    def _spy_analyze(request):
        requests.append(request)
        return {"bs_points": base.points.get(request.symbol, [])}

    base.analyze = _spy_analyze
    monkeypatch.setattr(module, "_ANALYZER", base)

    materialize_czsc_signals(
        _panel(),
        {"czsc_freq": "日线", "min_divergence_hits": 0},
        {"signal_czsc_b2"},
        symbols=["AAA"],
    )

    assert len(requests) == 1
    # start 留空 -> with_defaults 补 DAILY_ANALYSIS_ANCHOR (2015-01-01) 固定锚
    assert requests[0].start is None
    # end 仍锚到捕捉区间末日 (panel 每票最大日期)
    assert requests[0].end == date(2024, 1, 5)


def test_signal_before_capture_start_not_mapped_onto_first_day(monkeypatch):
    """防误映射: 确认日早于捕捉区间首日的信号不得被 bisect 误挂到区间第一天。

    历史: 解耦分析窗口后会产出捕捉区间之前的历史信号; _map_signal_date 的
    bisect_left 会把 2024-01-04 的信号挂到 2024-06-03 (区间第一天),
    凭空制造一个信号日 (幻觉入场)。
    """
    analyzer = _FakeAnalyzer({"AAA": [_point("B2", "2024-01-04")]})
    monkeypatch.setattr(module, "_ANALYZER", analyzer)

    panel = pl.DataFrame(
        {
            "symbol": ["AAA"] * 3,
            "date": [date(2024, 6, 3), date(2024, 6, 4), date(2024, 6, 5)],
            "close": [10.0] * 3,
        }
    )
    frame = materialize_czsc_signals(
        panel,
        {"czsc_freq": "日线", "min_divergence_hits": 0},
        {"signal_czsc_b2"},
    )

    assert not frame["signal_czsc_b2"].any()
