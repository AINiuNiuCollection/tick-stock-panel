# -*- coding: utf-8 -*-
"""历史规律统计引擎测试 — 形态探测 / 事件聚类 / 条件分布 vs 无条件基准。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.custom.market.pattern_stats import (
    PATTERN_DEFS,
    _cluster_event_indices,
    compute_pattern_stats,
    describe_patterns,
)


def _dates(n: int, start: date = date(2024, 1, 1)) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _df(closes: list[float], amounts: list[float] | None = None) -> pl.DataFrame:
    n = len(closes)
    if amounts is None:
        amounts = [10.0] * n
    return pl.DataFrame({"date": _dates(n), "close": closes, "amount": amounts})


class TestRegistry:
    def test_describe_patterns_covers_all_defs(self):
        reg = describe_patterns()
        assert [r["id"] for r in reg] == list(PATTERN_DEFS)
        assert all("label" in r and "params" in r for r in reg)

    def test_unknown_pattern_rejected(self):
        with pytest.raises(ValueError):
            compute_pattern_stats(_df([1.0, 2.0]), "no_such_pattern")

    def test_empty_df_rejected(self):
        with pytest.raises(ValueError):
            compute_pattern_stats(_df([], []).clear(), "crash_day")


class TestDetection:
    def test_down_streak_single_event_active(self):
        closes = [10.0, 10.2, 10.1, 10.0, 9.9, 9.8, 9.7]
        res = compute_pattern_stats(_df(closes), "down_streak")
        assert len(res["events"]) == 1
        assert res["events"][0]["date"] == res["series"]["dates"][6]
        assert res["current"]["active"] is True
        assert res["current"]["trading_days_since_last_event"] == 0

    def test_crash_day_without_volume_requirement(self):
        closes = [100.0] * 10
        closes[8] = 96.0  # -4%
        res = compute_pattern_stats(_df(closes), "crash_day", {"crash_pct": 3.0})
        assert [e["date"] for e in res["events"]] == [res["series"]["dates"][8]]

    def test_crash_day_volume_spike_gate(self):
        closes = [100.0] * 12
        closes[8] = 96.0
        # 常量成交额 → 当日量分位 0.0 → 放量条件不满足, 无事件
        res = compute_pattern_stats(
            _df(closes), "crash_day", {"require_volume_spike": True}
        )
        assert res["events"] == []
        assert res["current"]["active"] is False
        # 急跌前两日放巨量 → 分位 1.0 → 触发
        amounts = [10.0] * 12
        amounts[7] = 100.0
        amounts[8] = 100.0
        res2 = compute_pattern_stats(
            _df(closes, amounts), "crash_day", {"require_volume_spike": True}
        )
        assert len(res2["events"]) == 1

    def test_new_high_monotonic_rise_single_event(self):
        closes = [float(100 + i) for i in range(40)]
        res = compute_pattern_stats(_df(closes), "new_high_20d")
        # 单调上升 → 每日触发但 gap=5 聚成单一事件, 事件日=首次触发
        assert len(res["events"]) == 1
        assert res["events"][0]["date"] == res["series"]["dates"][20]
        assert res["stats"]["5"]["n"] == 1
        assert res["stats"]["5"]["mean"] == round((125 / 120 - 1) * 100, 2)
        # 尾部不足 T+20/60 → 事件收益为 null 且不计入分布
        assert res["events"][0]["20"] is None
        assert res["stats"]["20"]["n"] == 0

    def test_new_low_monotonic_fall_negative_mean(self):
        closes = [float(100 - i) for i in range(40)]
        res = compute_pattern_stats(_df(closes), "new_low_20d")
        assert res["stats"]["5"]["n"] == 1
        assert res["stats"]["5"]["mean"] < 0

    def test_extreme_low_volume_tail_shrink(self):
        closes = [100.0] * 60
        amounts = [100.0] * 55 + [1.0] * 5
        res = compute_pattern_stats(_df(closes, amounts), "extreme_low_volume")
        assert res["events"], "尾部缩量应触发事件"
        assert res["current"]["active"] is True

    def test_prolonged_weakness_below_ma20(self):
        closes = [100.0] * 30 + [100.0 - 0.5 * i for i in range(1, 31)]
        res = compute_pattern_stats(_df(closes), "prolonged_weakness")
        assert res["events"], "持续跌破 MA20 应触发事件"
        # 全序列均在 MA20 上方时不触发
        res2 = compute_pattern_stats(_df([100.0] * 40), "prolonged_weakness")
        assert res2["events"] == []


class TestClustering:
    def test_gap_merges_and_splits(self):
        flags = [True, False, False, True] + [False] * 16 + [True]
        assert _cluster_event_indices(flags, 5) == [0, 20]
        assert _cluster_event_indices(flags, 2) == [0, 3, 20]

    def test_cluster_gap_param_reduces_events(self):
        # 构造两段连续下跌, 间隔 8 个交易日
        closes = (
            [10.0, 10.2, 10.1, 10.0, 9.9, 9.8, 9.7]  # 第一段 (idx6 触发)
            + [9.7] * 8  # 间隔
            + [9.7, 9.6, 9.5, 9.4, 9.3, 9.2, 9.1]  # 第二段
        )
        res_gap5 = compute_pattern_stats(_df(closes), "down_streak", cluster_gap=5)
        res_gap20 = compute_pattern_stats(_df(closes), "down_streak", cluster_gap=20)
        assert len(res_gap5["events"]) == 2
        assert len(res_gap20["events"]) == 1


class TestBaseline:
    def test_baseline_keys_and_sample_size(self):
        closes = [100.0 + (i % 7) for i in range(80)]
        res = compute_pattern_stats(_df(closes), "new_high_20d")
        assert set(res["baseline"]) == {"5", "20", "60"}
        # 无条件基准覆盖全样本 (除尾部窗口不足)
        assert res["baseline"]["5"]["n"] == 75
        assert res["baseline"]["60"]["n"] == 20
        # 条件事件数必不超过基准样本数
        assert res["stats"]["5"]["n"] <= res["baseline"]["5"]["n"]
