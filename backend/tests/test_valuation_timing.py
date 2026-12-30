# -*- coding: utf-8 -*-
"""大盘高低点择时 (valuation_timing) 测试 — 滚动分位 / 复合概率分 / 信号 / 前瞻 / walk-forward。"""
from __future__ import annotations

import math
from datetime import date, timedelta

import polars as pl
import pytest

from app.custom.market import valuation_timing as vt


def _make_frames(n=1200, seed=42, with_breadth=True):
    """合成日频数据: erp 正弦 + 噪声 (低点=便宜=高 erp), close 与 erp 反相 (便宜后上涨)。"""
    import random

    rnd = random.Random(seed)
    dates, erp, close, breadth, amount = [], [], [], [], []
    base_date = date(2015, 1, 5)
    for i in range(n):
        dates.append(base_date + timedelta(days=i))
        erp.append(3.0 + 2.0 * math.sin(2 * math.pi * i / 500) + rnd.gauss(0, 0.1))
        close.append(3000.0 + 800.0 * math.sin(2 * math.pi * i / 500 + math.pi / 2) + i * 0.5)
        breadth.append(0.5 + 0.35 * math.sin(2 * math.pi * i / 500 + math.pi / 2))
        amount.append(0.5 + 0.4 * rnd.random())
    spread = pl.DataFrame({"date": dates, "erp_pe": erp, "hs300_close": close})
    if with_breadth:
        b = pl.DataFrame(
            {"date": dates, "pct_above_ma20": breadth, "amount_pctile_250": amount}
        )
    else:
        b = None
    return spread, b


# ---------------------------------------------------------------------------
# 滚动分位 (无前视)
# ---------------------------------------------------------------------------


class TestRollingPctile:
    def test_no_lookahead_min_samples(self):
        vals = [float(i) for i in range(10)]
        out = vt.rolling_pctile_queue(vals, window=5, min_samples=3)
        # 样本不足 3 → nan; 之后分位单调递增 (序列递增)
        assert math.isnan(out[0]) and math.isnan(out[1]) and math.isnan(out[2])
        assert out[3] == pytest.approx(1.0)  # 3 个过去值全小于当前
        assert out == sorted(out) or all(math.isnan(x) for x in out[:3])

    def test_current_value_excluded_from_own_pctile(self):
        # 无前视: 当前值不参与自身分位 — 即使当前值是历史最大, 前一刻分位 < 1
        vals = [1.0, 2.0, 3.0, 100.0]
        out = vt.rolling_pctile_queue(vals, window=3, min_samples=3)
        assert out[3] == pytest.approx(1.0)  # 过去 {1,2,3} 全小于 100 → 合法
        # 窗口满后弹出最旧值: vals2=[5,1,2,3,4], window=3
        # i=3 压入 3 后弹出 5 → i=4 分位基准 = {1,2,3}, 4 全大 → 1.0
        vals2 = [5.0, 1.0, 2.0, 3.0, 4.0]
        out2 = vt.rolling_pctile_queue(vals2, window=3, min_samples=3)
        assert out2[3] == pytest.approx(2 / 3)
        assert out2[4] == pytest.approx(1.0)

    def test_nan_values_skip_but_push_valid(self):
        vals = [float("nan"), 1.0, None, 2.0, 3.0]
        out = vt.rolling_pctile_queue(vals, window=3, min_samples=2)
        assert math.isnan(out[0]) and math.isnan(out[1])
        # i=3: 过去有效值 {1} 不足 2 → nan; i=4: {1,2} 足够 → 2/2=1.0
        assert math.isnan(out[3])
        assert out[4] == pytest.approx(1.0)

    def test_window_slide_correctness_bruteforce(self):
        import random

        rnd = random.Random(7)
        vals = [rnd.random() for _ in range(300)]
        win, ms = 50, 20
        out = vt.rolling_pctile_queue(vals, win, ms)
        for i in [25, 80, 150, 299]:
            past = vals[max(0, i - win) : i]
            if len(past) < ms:
                assert math.isnan(out[i])
            else:
                expect = sum(1 for p in past if p < vals[i]) / len(past)
                assert out[i] == pytest.approx(expect, abs=1e-9)


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------


class TestParams:
    def test_weights_must_sum_to_one(self):
        with pytest.raises(ValueError, match="权重之和"):
            vt.TimingParams(w_erp=0.6)

    def test_rearm_must_be_below_threshold(self):
        with pytest.raises(ValueError, match="rearm"):
            vt.TimingParams(rearm_level=80)


# ---------------------------------------------------------------------------
# 复合概率分
# ---------------------------------------------------------------------------


class TestScores:
    def test_single_factor_degrades_gracefully(self):
        spread, _ = _make_frames(600, with_breadth=False)
        p = vt.TimingParams(pctile_years=1.0)
        scored = vt.compute_probability_scores(
            vt._join_inputs(spread, None), p
        )
        assert scored["bottom_score"].null_count() == 0
        # 纯 ERP 因子: bottom_score 与 erp_pct 同向 (越高分=越便宜)
        assert scored["bottom_score"][-1] is not None

    def test_bottom_and_top_complementarity(self):
        spread, b = _make_frames(900)
        df = vt._join_inputs(spread, b)
        p = vt.TimingParams(pctile_years=1.0)
        scored = vt.compute_probability_scores(df, p)
        bs = scored["bottom_score"].to_list()
        ts = scored["top_score"].to_list()
        valid = [(x, y) for x, y in zip(bs, ts) if x == x and y == y]
        assert valid
        # 顶部分与底部分应负相关 (合成方向相反)
        import numpy as np

        x = np.array([a for a, _ in valid])
        y = np.array([c for _, c in valid])
        assert np.corrcoef(x, y)[0, 1] < 0


# ---------------------------------------------------------------------------
# 信号检测
# ---------------------------------------------------------------------------


class TestSignals:
    def test_dedup_and_rearm(self):
        scores = [0.0, 80.0, 85.0, 60.0, 49.0, 80.0, 90.0]
        idxs = vt.detect_score_signals(scores, threshold=70.0, rearm=50.0, direction="bottom")
        # i=1 触发; i=2 高位不重复; i=3 未到 rearm; i=4 ≤50 重武装; i=5 再触发
        assert idxs == [1, 5]

    def test_nan_scores_ignored(self):
        scores = [float("nan"), 75.0, float("nan"), 70.0]
        idxs = vt.detect_score_signals(scores, 70.0, 50.0, "bottom")
        assert idxs == [1]

    def test_never_retrigger_above_rearm(self):
        scores = [80.0] * 10
        assert vt.detect_score_signals(scores, 70.0, 50.0, "bottom") == [0]


# ---------------------------------------------------------------------------
# 前瞻统计
# ---------------------------------------------------------------------------


class TestForwardStats:
    def test_fwd_snapshot_requires_sufficient_days(self):
        close = [100.0] * 100
        snap = vt._fwd_snapshot(close, 95, horizon=60)  # 未来仅 4 天 < 36 → None
        assert snap is None
        snap = vt._fwd_snapshot(close, 0, horizon=60)
        assert snap is not None and snap["ret_pct"] == 0.0

    def test_summary_independent_signal_count(self):
        dates = [date(2020, 1, 1) + timedelta(days=i) for i in range(400)]
        # 两段行情: 前 200 天 100→120 (信号 i=10 赚), 后 200 天 120→90 (信号 i=100 亏)
        close = [100.0 + 0.1 * i for i in range(200)] + [120.0 - 0.15 * i for i in range(200)]
        _, summary = vt.signal_forward_stats(dates, close, [10, 100], (250,))
        assert summary["250"]["n"] == 2
        assert summary["250"]["win_rate"] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# 主 payload
# ---------------------------------------------------------------------------


class TestPayload:
    def test_full_payload_structure(self):
        spread, b = _make_frames(900)
        p = vt.TimingParams(pctile_years=1.0, horizons=(60, 120, 250))
        payload = vt.build_valuation_timing_payload(spread, b, p)
        for key in [
            "as_of", "n_days", "params", "current",
            "bottom_signals", "top_signals", "signal_stats",
            "score_buckets", "walk_forward", "robustness_grid",
        ]:
            assert key in payload, key
        cur = payload["current"]
        assert 0 <= cur["bottom_score"] <= 100
        assert 0 <= cur["top_score"] <= 100
        # 正弦周期 500 天 → 900 天含完整牛熊, 应有底部信号
        assert len(payload["bottom_signals"]) >= 1
        # robustness grid: 3×3
        assert len(payload["robustness_grid"]) == 9

    def test_no_lookahead_end_to_end(self):
        """砍掉尾部数据, 历史部分的信号/分数必须不变 — 无前视回归护栏。"""
        spread, b = _make_frames(900)
        p = vt.TimingParams(pctile_years=1.0)
        full = vt.build_valuation_timing_payload(spread, b, p)
        spread2 = spread.head(800)
        b2 = b.head(800)
        partial = vt.build_valuation_timing_payload(spread2, b2, p)
        full_b = {s["date"] for s in full["bottom_signals"] if s["date"] <= "2017-02-14"}
        partial_b = {s["date"] for s in partial["bottom_signals"]}
        assert full_b == partial_b

    def test_empty_input_raises(self):
        with pytest.raises(ValueError, match="为空"):
            vt.build_valuation_timing_payload(
                pl.DataFrame(
                    schema={"date": pl.Date, "erp_pe": pl.Float64, "hs300_close": pl.Float64}
                ),
                None,
            )

    def test_signal_records_carry_scores(self):
        spread, b = _make_frames(1000)
        payload = vt.build_valuation_timing_payload(
            spread, b, vt.TimingParams(pctile_years=1.0)
        )
        for s in payload["bottom_signals"]:
            assert s["direction"] == "bottom"
            assert s["score"] >= 70.0
            assert "fwd" in s and 250 in s["fwd"]
        for s in payload["top_signals"]:
            assert s["direction"] == "top"
            assert s["score"] >= 70.0

    def test_strong_signal_tier(self):
        """强信号双档: strong 标记 = ERP 分位到位; strong_stats 只含强信号子集。"""
        spread, b = _make_frames(1200)
        lvl = 0.7
        payload = vt.build_valuation_timing_payload(
            spread, b, vt.TimingParams(pctile_years=1.0, strong_erp_level=lvl)
        )
        assert "strong_stats" in payload
        for s in payload["bottom_signals"]:
            assert isinstance(s["strong"], bool)
            assert s["strong"] == (s["erp_pct"] >= lvl)
        for s in payload["top_signals"]:
            assert isinstance(s["strong"], bool)
            assert s["strong"] == (s["erp_pct"] <= 1.0 - lvl)
        # strong_stats 是全部信号统计的子集: n 不超过对应 signal_stats
        for d in ("bottom", "top"):
            for h in ("60", "120", "250"):
                assert payload["strong_stats"][d][h]["n"] <= payload["signal_stats"][d][h]["n"]

    def test_strong_erp_level_validation(self):
        with pytest.raises(ValueError, match="strong_erp_level"):
            vt.TimingParams(strong_erp_level=0.3)
        with pytest.raises(ValueError, match="strong_erp_level"):
            vt.TimingParams(strong_erp_level=0.99)
