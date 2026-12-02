# -*- coding: utf-8 -*-
"""market.py 纯函数视图测试 — 轮动三栏视图 + 情绪序列 payload。"""
from __future__ import annotations

from datetime import date

import polars as pl

from app.api.market import _rotation_view, _sentiment_payload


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
