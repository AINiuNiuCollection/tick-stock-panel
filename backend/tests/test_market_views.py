# -*- coding: utf-8 -*-
"""market.py 纯函数视图测试 — 轮动三栏视图 + 情绪序列 payload + 关键价位 + 风格比价。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from app.api.market import _levels_payload, _rotation_view, _sentiment_payload, _style_ratio


def _fake_rotation_res() -> dict:
    """6 个交易日矩阵 (dates 最新在前): A 全窗口霸榜 / E 最新新晋 / F 仅过去上榜。"""
    dates = [f"2026-11-{27 - i:02d}" for i in range(6)]  # 27,26,...,22
    cols = {
        dates[0]: [["E", 0.50], ["A", 0.40], ["B", 0.30]],
        dates[1]: [["A", 0.40], ["B", 0.30]],
        dates[2]: [["A", 0.40], ["B", 0.30]],
        dates[3]: [["A", 0.40], ["B", 0.30]],
        dates[4]: [["A", 0.40], ["B", 0.30]],
        dates[5]: [["F", 0.60], ["A", 0.20]],
    }
    return {"dates": dates, "columns": cols, "concept_count": 3}


class TestRotationView:
    def test_empty_matrix_unavailable(self):
        res = _rotation_view({})
        assert res["available"] is False
        assert res["persistent"] == [] and res["rising"] == [] and res["fading"] == []

    def test_three_buckets(self):
        res = _rotation_view(_fake_rotation_res(), top_n=10, drop_threshold=30)
        assert res["available"] is True
        assert res["as_of"] == "2026-11-27"
        assert res["past_ref"] == "2026-11-22"
        members = lambda rows: [r["member"] for r in rows]  # noqa: E731
        # A 全窗口在榜 → 持续强势
        assert "A" in members(res["persistent"])
        # E 仅最新出现 → 过去排名缺失 → 新晋
        assert "E" in members(res["rising"])
        # F 过去 Top-N 但最新消失 → 退潮
        assert members(res["fading"]) == ["F"]
        # 行字段口径: 涨幅小数 → 百分比
        row_e = next(r for r in res["rising"] if r["member"] == "E")
        assert row_e["pct"] == 50.0
        assert row_e["rank_now"] == 1
        assert row_e["rank_past"] is None

    def test_no_fading_when_past_leaders_still_on_top(self):
        res = _fake_rotation_res()
        res["columns"]["2026-11-27"] = [["F", 0.60], ["A", 0.40]]
        out = _rotation_view(res)
        assert out["fading"] == []


def _sent_df(n: int = 5) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [date(2026, 11, 20 + i) for i in range(n)],
            "phase": ["unknown_phase"] * n,
            "score": [0.5] * n,
            "limit_up": [50 + i for i in range(n)],
            # 非白名单列必须被剔除
            "secret_col": list(range(n)),
        }
    )


class TestSentimentPayload:
    def test_empty_df_gives_recompute_hint(self):
        for df in (None, pl.DataFrame(schema={"date": pl.Date})):
            res = _sentiment_payload(df)
            assert res["available"] is False
            assert res["rows"] == []
            assert "recompute" in res["hint"]

    def test_payload_shape_and_whitelist(self):
        res = _sentiment_payload(_sent_df())
        assert res["available"] is True
        assert res["as_of"] == "2026-11-24"
        assert len(res["rows"]) == 5
        assert res["current"] == res["rows"][-1]
        # 白名单外列被剔除; phase 映射兜底为原值
        assert "secret_col" not in res["rows"][0]
        assert res["rows"][0]["phase_label"] == "unknown_phase"
        assert all(isinstance(r["date"], str) for r in res["rows"])

    def test_limit_takes_latest_tail(self):
        res = _sentiment_payload(_sent_df(5), limit=3)
        assert len(res["rows"]) == 3
        assert res["as_of"] == "2026-11-24"
        assert res["rows"][0]["limit_up"] == 52


def _kline_df(n: int, base: float = 100.0) -> pl.DataFrame:
    """n 根递增 K 线: close = base+i, high = close+1, low = close-1。"""
    return pl.DataFrame(
        {
            "date": [date(2026, 1, 1) + timedelta(days=i) for i in range(n)],
            "close": [base + i for i in range(n)],
            "high": [base + i + 1 for i in range(n)],
            "low": [base + i - 1 for i in range(n)],
        }
    )


class TestLevelsPayload:
    def test_empty_df_returns_none(self):
        assert _levels_payload(pl.DataFrame(schema={"date": pl.Date, "close": pl.Float64, "high": pl.Float64, "low": pl.Float64})) is None

    def test_rows_and_distances(self):
        # 60 根: 只有 MA20/MA60, 无 MA250 (数据不足不出行, 不用短均值冒充)
        res = _levels_payload(_kline_df(60, base=100.0))
        labels = [r["label"] for r in res["rows"]]
        assert "MA20" in labels and "MA60" in labels and "MA250" not in labels
        latest = 159.0
        assert res["close"] == latest
        ma20 = next(r for r in res["rows"] if r["label"] == "MA20")
        assert ma20["value"] == 149.5  # (140..159)/20
        assert ma20["dist_pct"] == round((latest - 149.5) / 149.5 * 100, 2)
        # 250日最高 = 最后一根 high = 160; 最低 = 第一根 low = 99
        hi = next(r for r in res["rows"] if r["label"] == "250日最高")
        lo = next(r for r in res["rows"] if r["label"] == "250日最低")
        assert hi["value"] == 160.0 and hi["dist_pct"] < 0
        assert lo["value"] == 99.0 and lo["dist_pct"] > 0
        # 全部 60 根都在 2026 年 → 年内最高/最低与 250 日相同
        yhi = next(r for r in res["rows"] if r["label"] == "年内最高")
        assert yhi["value"] == 160.0

    def test_ytd_scoped_to_latest_year(self):
        # 跨年数据: 2025 末高点必须不进 "年内" 行 (年线口径以最后一根 K 线年份为准)
        df = pl.DataFrame(
            {
                "date": [date(2025, 6, 1), date(2025, 12, 1), date(2026, 2, 1), date(2026, 3, 1)],
                "close": [200.0, 150.0, 150.0, 160.0],
                "high": [300.0, 160.0, 155.0, 165.0],
                "low": [140.0, 140.0, 145.0, 155.0],
            }
        )
        res = _levels_payload(df)
        yhi = next(r for r in res["rows"] if r["label"] == "年内最高")
        assert yhi["value"] == 165.0  # 不含 2025 的 300
        hi250 = next(r for r in res["rows"] if r["label"] == "250日最高")
        assert hi250["value"] == 300.0


def _pair_dfs() -> tuple[pl.DataFrame, pl.DataFrame]:
    small = pl.DataFrame(
        {
            "date": [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)],
            "close": [100.0, 110.0, 120.0],
        }
    )
    large = pl.DataFrame(
        {
            "date": [date(2026, 1, 4), date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)],
            "close": [50.0, 100.0, 100.0, 110.0],
        }
    )
    return small, large


class TestStyleRatio:
    def test_empty_inputs_unavailable(self):
        empty = pl.DataFrame(schema={"date": pl.Date, "close": pl.Float64})
        assert _style_ratio(empty, _pair_dfs()[1], 250)["available"] is False
        assert _style_ratio(_pair_dfs()[0], empty, 250)["available"] is False

    def test_inner_join_rebase_and_math(self):
        res = _style_ratio(*_pair_dfs(), window=250)
        assert res["available"] is True
        assert res["n"] == 3  # 01-04 只有大盘有 → inner join 剔除
        assert res["dates"][0] == "2026-01-05"
        # 比价 1.0 → 1.1 → 1.0909..., rebased 100
        assert res["ratio"][0] == 100.0
        assert res["ratio"][1] == 110.0
        assert res["small"][0] == 100.0 and res["large"][0] == 100.0
        assert res["last_ratio"] == res["ratio"][-1]
        assert res["ratio_chg_pct"] == round((120.0 / 110.0 - 1) * 100, 2)

    def test_window_truncates_tail(self):
        res = _style_ratio(*_pair_dfs(), window=2)
        assert res["n"] == 2
        assert res["dates"] == ["2026-01-06", "2026-01-07"]
        # 截断后以 01-06 为基期 → 首 ratio 恒 100
        assert res["ratio"][0] == 100.0
