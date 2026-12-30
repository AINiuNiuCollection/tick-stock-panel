# -*- coding: utf-8 -*-
"""沪深300 股债利差 (equity_bond_spread) 测试 — 解析 / 对齐计算 / payload / 刷新落盘。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.custom.market import equity_bond_spread as ebs


# ---------------------------------------------------------------------------
# 解析函数
# ---------------------------------------------------------------------------


class TestParsers:
    def test_parse_pe_payload_filters_and_sorts(self):
        payload = {
            "code": "200",
            "data": [
                {"tradeDate": "20261225", "peg": 13.05},
                {"tradeDate": "20261224", "peg": 13.1},
                {"tradeDate": "20261223", "peg": 0},      # 非正 PE 跳过
                {"tradeDate": "20261222", "peg": None},   # 空值跳过
                {"tradeDate": "bad", "peg": 12.0},        # 日期非法跳过
                {"tradeDate": "20261224", "peg": 13.2},   # 重复日期保留后者
            ],
        }
        df = ebs.parse_pe_payload(payload)
        assert df.columns == ["date", "pe_ttm"]
        assert df["date"].to_list() == [date(2026, 12, 24), date(2026, 12, 25)]
        assert df["pe_ttm"].to_list() == [13.2, 13.05]

    def test_parse_pe_payload_empty(self):
        df = ebs.parse_pe_payload({"data": []})
        assert df.is_empty()
        assert df.columns == ["date", "pe_ttm"]

    def test_parse_yield_payload(self):
        payload = {
            "result": {
                "data": [
                    {"SOLAR_DATE": "2026-12-25 00:00:00", "EMM00166466": 1.5497},
                    {"SOLAR_DATE": "2026-12-24 00:00:00", "EMM00166466": None},
                    {"SOLAR_DATE": "2026-12-23 00:00:00", "EMM00166466": 1.60},
                ]
            }
        }
        df = ebs.parse_yield_payload(payload)
        assert df["date"].to_list() == [date(2026, 12, 23), date(2026, 12, 25)]
        assert df["cn10y"].to_list() == [1.60, 1.5497]

    def test_parse_perf_payload(self):
        payload = {
            "code": "200",
            "data": [
                {"tradeDate": "20261225", "close": 3902.84},
                {"tradeDate": "20261224", "close": 3929.5},
                {"tradeDate": "20261223", "close": 0},      # 非正收盘跳过
                {"tradeDate": "20261222", "close": None},   # 空值跳过
                {"tradeDate": "bad", "close": 1.0},         # 日期非法跳过
                {"tradeDate": "20261224", "close": 3930.0}, # 重复日期保留后者
            ],
        }
        df = ebs.parse_perf_payload(payload)
        assert df.columns == ["date", "hs300_close"]
        assert df["date"].to_list() == [date(2026, 12, 24), date(2026, 12, 25)]
        assert df["hs300_close"].to_list() == [3930.0, 3902.84]
        assert ebs.parse_perf_payload({"data": []}).is_empty()

    def test_parse_valuation_snapshot(self):
        payload = {
            "data": {
                "tradeDate": "20261225",
                "indexValuations": [
                    {"indexName": "上证指数", "peg": 14.36, "dp": 2.52},
                    {"indexName": "沪深300", "peg": 13.05, "dp": 2.95},
                ],
            }
        }
        snap = ebs.parse_valuation_snapshot(payload)
        assert snap == {"date": date(2026, 12, 25), "pe_ttm": 13.05, "dp": 2.95}
        assert ebs.parse_valuation_snapshot({"data": {"tradeDate": "20261225", "indexValuations": []}}) is None
        assert ebs.parse_valuation_snapshot({}) is None


# ---------------------------------------------------------------------------
# 对齐与计算
# ---------------------------------------------------------------------------


def _frame(dates: list[date], col: str, values: list[float | None]) -> pl.DataFrame:
    return pl.DataFrame({"date": dates, col: values}, schema={"date": pl.Date, col: pl.Float64})


class TestBuildSpreadFrame:
    def test_holiday_fill_dropped_and_spread_formula(self):
        d1, d2, d3 = date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 8)
        # csindex 在节假日 10-01/10-02 重复填充 PE; 国债/本地交易日历只有 10-08
        pe = _frame([d1, d2, d3], "pe_ttm", [13.0, 13.0, 10.0])
        y = _frame([d3], "cn10y", [2.0])
        df = ebs.build_spread_frame(pe, y, trading_calendar=[d3])
        assert df["date"].to_list() == [d3]
        row = df.row(0, named=True)
        assert row["earnings_yield"] == 10.0  # 100 / 10
        assert row["erp_pe"] == 8.0          # 10.0 - 2.0

    def test_yield_forward_fill_within_gap_and_drop_after(self):
        base = date(2026, 1, 5)
        dates = [base + timedelta(days=i) for i in range(7)]
        # 国债仅首日有值; 前 3 个缺失日可前值填充, 第 4 个起不可用
        pe = _frame(dates, "pe_ttm", [10.0] * len(dates))
        y = _frame([dates[0]], "cn10y", [2.0])
        df = ebs.build_spread_frame(pe, y, trading_calendar=dates)
        # 交易日历 = (PE∩yield)={d0} ∪ calendar=d0..d6; d0 有值; d1..d3 填充; d4.. 超 3 日丢弃
        assert df["date"].to_list() == dates[:4]
        assert df["cn10y"].to_list() == [2.0, 2.0, 2.0, 2.0]

    def test_dp_only_on_available_dates(self):
        d1, d2 = date(2026, 12, 24), date(2026, 12, 25)
        pe = _frame([d1, d2], "pe_ttm", [10.0, 10.0])
        y = _frame([d1, d2], "cn10y", [2.0, 2.0])
        dp = _frame([d2], "dp", [3.0])
        df = ebs.build_spread_frame(pe, y, dp, trading_calendar=[d1, d2])
        rows = df.to_dicts()
        assert rows[0]["dp"] is None and rows[0]["erp_dp"] is None
        assert rows[1]["dp"] == 3.0 and rows[1]["erp_dp"] == 1.0

    def test_empty_inputs(self):
        empty_pe = pl.DataFrame(schema={"date": pl.Date, "pe_ttm": pl.Float64})
        empty_y = pl.DataFrame(schema={"date": pl.Date, "cn10y": pl.Float64})
        df = ebs.build_spread_frame(empty_pe, empty_y)
        assert df.is_empty()
        assert df.columns == list(ebs._SPREAD_SCHEMA)

    def test_close_aligned_by_date(self):
        d1, d2 = date(2026, 1, 5), date(2026, 1, 6)
        pe = _frame([d1, d2], "pe_ttm", [10.0, 10.0])
        y = _frame([d1, d2], "cn10y", [2.0, 2.0])
        close = _frame([d2], "hs300_close", [3902.84])
        df = ebs.build_spread_frame(pe, y, trading_calendar=[d1, d2], close_df=close)
        assert df["hs300_close"].to_list() == [None, 3902.84]


class TestBollinger:
    def test_first_window_minus_one_null_and_sample_std(self):
        vals = [float(i) for i in range(25)]
        b = ebs._bollinger(vals, window=20, k=2.0)
        assert b["window"] == 20 and b["k"] == 2.0
        assert b["mid"][:19] == [None] * 19
        assert b["mid"][19] == 9.5  # 0..19 均值
        # 0..19 样本标准差 = sqrt(35)
        assert b["upper"][19] == round(9.5 + 2 * (35 ** 0.5), 3)
        assert b["lower"][19] == round(9.5 - 2 * (35 ** 0.5), 3)
        assert b["mid"][24] == 14.5

    def test_null_in_window_gives_none(self):
        vals = [1.0] * 25
        vals[0] = None
        b = ebs._bollinger(vals, window=20)
        assert b["mid"][19] is None  # 窗口 0..19 含 None
        assert b["mid"][20] == 1.0   # 窗口 1..20 无 None
        vals2 = [1.0] * 25
        vals2[5] = None
        b2 = ebs._bollinger(vals2, window=20)
        assert b2["mid"][24] is None  # 窗口 5..24 含 None


class TestMovingAverages:
    def test_windows_20_60_250(self):
        vals = [float(i) for i in range(260)]
        ma = ebs._moving_averages(vals)
        assert set(ma) == {"20", "60", "250"}
        assert ma["20"][:19] == [None] * 19
        assert ma["20"][19] == 9.5    # 0..19 均值
        assert ma["60"][58] is None and ma["60"][59] == 29.5  # 0..59 均值
        assert ma["250"][248] is None and ma["250"][249] == 124.5  # 0..249 均值
        assert ma["250"][259] == 134.5  # 10..259 均值

    def test_null_in_window_gives_none(self):
        vals = [1.0] * 25
        vals[0] = None
        ma = ebs._moving_averages(vals, windows=(20,))
        assert ma["20"][19] is None  # 窗口 0..19 含 None
        assert ma["20"][20] == 1.0   # 窗口 1..20 无 None


# ---------------------------------------------------------------------------
# API payload
# ---------------------------------------------------------------------------


def _spread_df(n: int = 12, with_dp: bool = True) -> pl.DataFrame:
    """构造跨 ~12 年的合成序列 (每年 1 个点, 便于验证 5y/10y/all 窗口样本数)。"""
    start = date(2015, 1, 1)
    rows = []
    for i in range(n):
        d = start.replace(year=2015 + i)
        pe = 10.0 + i * 0.1
        ey = 100.0 / pe
        cn5y = 1.8 + i * 0.05
        cn10y = 2.0 + i * 0.05
        cn30y = 2.4 + i * 0.05
        dp = (3.0 if i == n - 1 else None) if with_dp else None
        rows.append(
            {
                "date": d,
                "pe_ttm": round(pe, 4),
                "earnings_yield": round(ey, 4),
                "cn5y": round(cn5y, 4),
                "cn10y": round(cn10y, 4),
                "cn30y": round(cn30y, 4),
                "erp_pe": round(ey - cn10y, 4),
                "erp_pe_5y": round(ey - cn5y, 4),
                "erp_pe_30y": round(ey - cn30y, 4),
                "dp": dp,
                "erp_dp": round(dp - cn10y, 4) if dp is not None else None,
                "hs300_close": round(3000.0 + i * 10.0, 2),
            }
        )
    return pl.DataFrame(rows, schema=ebs._SPREAD_SCHEMA)


class TestBuildSpreadPayload:
    def test_current_and_windows(self):
        df = _spread_df()
        out = ebs.build_spread_payload(df, {"fetched_at": "2026-12-28T17:05:00"})
        assert out["as_of"] == "2026-01-01"
        cur = out["current"]
        assert cur["pe_ttm"] == 11.1
        assert cur["cn10y_pct"] == 2.55
        assert cur["dp_pct"] == 3.0
        assert cur["erp_dp_pp"] == 0.45
        # 5y 窗口: 2021..2026 共 6 个点 (含 2026); 10y 窗口: 2016..2026 共 11 个点; all 12 个
        assert out["stats"]["erp_pe"]["5y"]["n"] == 6
        assert out["stats"]["erp_pe"]["10y"]["n"] == 11
        assert out["stats"]["erp_pe"]["all"]["n"] == 12
        # 末值为窗口内最小值 (erp_pe 随 i 递减) → 严格小于占比分位 = 0.0
        assert out["stats"]["erp_pe"]["all"]["percentile"] == 0.0
        # 序列长度与覆盖范围
        assert len(out["series"]["dates"]) == 12
        assert out["coverage"]["rows"] == 12
        assert out["coverage"]["dp_start"] == "2026-01-01"
        assert out["coverage"]["dp_rows"] == 1
        assert cur["hs300_close"] == 3110.0
        assert cur["hs300_date"] == "2026-01-01"
        assert out["coverage"]["hs300_rows"] == 12
        assert out["series"]["hs300_close"][0] == 3000.0
        assert out["note"].startswith("股息率历史无公开接口")
        assert out["fetched_at"] == "2026-12-28T17:05:00"

    def test_boll_series_and_current(self):
        df = _spread_df(n=25)
        out = ebs.build_spread_payload(df)
        b = out["series"]["boll"]
        assert b["window"] == 20 and b["k"] == 2.0
        assert len(b["mid"]) == 25
        assert all(v is None for v in b["mid"][:19])
        assert b["mid"][19] is not None and b["upper"][19] > b["mid"][19] > b["lower"][19]
        cur = out["current"]["boll"]
        assert cur is not None
        assert cur["mid"] == b["mid"][-1]
        assert cur["upper"] == b["upper"][-1]
        assert cur["lower"] == b["lower"][-1]
        assert cur["pct_b"] is not None

    def test_short_series_has_no_boll(self):
        out = ebs.build_spread_payload(_spread_df(n=12))
        assert all(v is None for v in out["series"]["boll"]["mid"])
        assert out["current"]["boll"] is None

    def test_ma_series_in_payload(self):
        out = ebs.build_spread_payload(_spread_df(n=25))
        ma = out["series"]["ma"]
        assert set(ma) == {"20", "60", "250"}
        assert len(ma["20"]) == 25
        assert all(v is None for v in ma["20"][:19])
        assert ma["20"][19] is not None
        assert all(v is None for v in ma["60"])
        assert all(v is None for v in ma["250"])

    def test_missing_hs300_column_is_backward_compatible(self):
        df = _spread_df(n=25).drop("hs300_close")
        out = ebs.build_spread_payload(df)
        assert out["current"]["hs300_close"] is None
        assert out["current"]["hs300_date"] is None
        assert out["coverage"]["hs300_rows"] == 0
        assert all(v is None for v in out["series"]["hs300_close"])
        assert out["current"]["boll"] is not None  # 布林带不受收盘列缺失影响

    def test_dp_insufficient_samples_gives_none_stats(self):
        df = _spread_df(with_dp=True)
        out = ebs.build_spread_payload(df)
        # 仅 1 个 DP 样本: 各窗口 n=1, 分位 None
        for key in ("5y", "10y", "all"):
            s = out["stats"]["erp_dp"][key]
            assert s is not None and s["n"] == 1 and s["percentile"] is None

    def test_no_dp_at_all(self):
        df = _spread_df(with_dp=False)
        out = ebs.build_spread_payload(df)
        assert out["current"]["dp_pct"] is None
        assert out["current"]["erp_dp_pp"] is None
        assert out["stats"]["erp_dp"]["all"] is None
        assert out["coverage"]["dp_start"] is None
        assert out["note"] is None

    def test_dp_lagging_last_row_uses_latest_dp_with_date(self):
        # dp 快照滞后于 PE/国债最后一日 → current 仍取最近可用 dp, 并带 dp_date
        base = _spread_df(with_dp=False)
        dp_date = base["date"][-2]
        df = base.with_columns(
            pl.when(pl.col("date") == dp_date).then(3.0).otherwise(None).alias("dp"),
            pl.when(pl.col("date") == dp_date).then(0.45).otherwise(None).alias("erp_dp"),
        )
        out = ebs.build_spread_payload(df)
        assert out["current"]["dp_pct"] == 3.0
        assert out["current"]["erp_dp_pp"] == 0.45
        assert out["current"]["dp_date"] == dp_date.isoformat()

    def test_dp_starts_at_first_date_no_note(self):
        df = _spread_df(with_dp=False).with_columns(
            pl.lit(3.0).alias("dp"),
            (pl.col("cn10y") * 0 + 0.5).alias("erp_dp"),
        )
        out = ebs.build_spread_payload(df)
        assert out["coverage"]["dp_start"] == out["coverage"]["start"]
        assert out["note"] is None


# ---------------------------------------------------------------------------
# 刷新编排 (monkeypatch 掉网络抓取)
# ---------------------------------------------------------------------------


class TestRefresh:
    def _patch_fetchers(self, monkeypatch, pe, y, snap, close=None):
        monkeypatch.setattr(
            ebs,
            "fetch_betalpha_csi300_pe_history",
            lambda client=None, start_date=None: pe,
        )
        monkeypatch.setattr(ebs, "fetch_csi300_pe_history", lambda client=None: pe)
        monkeypatch.setattr(ebs, "fetch_cn_yields", lambda client=None: y)
        monkeypatch.setattr(ebs, "fetch_csi300_valuation_snapshot", lambda client=None: snap)
        monkeypatch.setattr(
            ebs,
            "fetch_csi300_close_history",
            lambda client=None: close
            if close is not None
            else pl.DataFrame(schema={"date": pl.Date, "hs300_close": pl.Float64}),
        )

    def test_refresh_writes_parquet_and_accumulates_dp(self, tmp_path: Path, monkeypatch):
        d1, d2 = date(2026, 12, 24), date(2026, 12, 25)
        pe = _frame([d1, d2], "pe_ttm", [10.0, 11.0])
        y = _frame([d1, d2], "cn10y", [2.0, 2.5])
        close = _frame([d1, d2], "hs300_close", [3929.5, 3902.84])
        snap1 = {"date": d2, "pe_ttm": 11.0, "dp": 3.0}
        self._patch_fetchers(monkeypatch, pe, y, snap1, close)

        res = ebs.refresh_equity_bond_spread(tmp_path)
        assert res["as_of"] == "2026-12-25"
        assert res["rows"] == 2
        assert res["dp_start"] == "2026-12-25"
        assert res["errors"] == []

        df = ebs.load_equity_bond_spread(tmp_path)
        assert df is not None and df.height == 2
        assert df["dp"].to_list() == [None, 3.0]
        assert df["hs300_close"].to_list() == [3929.5, 3902.84]
        fp = ebs.load_fingerprint(tmp_path)
        assert fp["as_of"] == "2026-12-25"
        assert fp["dp_start"] == "2026-12-25"
        assert fp["hs300_last"] == "2026-12-25"
        assert ebs.spread_path(tmp_path).is_file()

        # 第二次刷新: 新交易日 d3 有新快照, 旧 dp 必须保留
        d3 = date(2026, 12, 26)
        pe2 = _frame([d1, d2, d3], "pe_ttm", [10.0, 11.0, 12.0])
        y2 = _frame([d1, d2, d3], "cn10y", [2.0, 2.5, 2.6])
        close2 = _frame([d1, d2, d3], "hs300_close", [3929.5, 3902.84, 3940.0])
        snap2 = {"date": d3, "pe_ttm": 12.0, "dp": 3.2}
        self._patch_fetchers(monkeypatch, pe2, y2, snap2, close2)
        res2 = ebs.refresh_equity_bond_spread(tmp_path)
        assert res2["dp_start"] == "2026-12-25"
        assert res2["dp_last"] == "2026-12-26"
        df2 = ebs.load_equity_bond_spread(tmp_path)
        assert df2["dp"].to_list() == [None, 3.0, 3.2]
        assert df2["hs300_close"].to_list() == [3929.5, 3902.84, 3940.0]

    def test_single_source_failure_reuses_old_column(self, tmp_path: Path, monkeypatch):
        d1 = date(2026, 12, 24)
        pe = _frame([d1], "pe_ttm", [10.0])
        y = _frame([d1], "cn10y", [2.0])
        close = _frame([d1], "hs300_close", [3929.5])
        self._patch_fetchers(monkeypatch, pe, y, {"date": d1, "pe_ttm": 10.0, "dp": 3.0}, close)
        ebs.refresh_equity_bond_spread(tmp_path)

        def boom(client=None, start_date=None):
            raise RuntimeError("PE 源不可用")

        monkeypatch.setattr(ebs, "fetch_betalpha_csi300_pe_history", boom)
        monkeypatch.setattr(ebs, "fetch_cn_yields", lambda client=None: y)
        monkeypatch.setattr(ebs, "fetch_csi300_valuation_snapshot", lambda client=None: None)
        monkeypatch.setattr(ebs, "fetch_csi300_close_history", boom)
        res = ebs.refresh_equity_bond_spread(tmp_path)
        assert any(e.startswith("pe:") for e in res["errors"])
        assert any(e.startswith("hs300:") for e in res["errors"])
        df = ebs.load_equity_bond_spread(tmp_path)
        assert df is not None and df.height == 1
        assert df["pe_ttm"].to_list() == [10.0]  # 沿用旧列
        assert df["dp"].to_list() == [3.0]       # 旧 DP 也保留
        assert df["hs300_close"].to_list() == [3929.5]  # 旧收盘也保留

    def test_all_sources_fail_without_existing_raises(self, tmp_path: Path, monkeypatch):
        def boom(client=None, start_date=None):
            raise RuntimeError("源不可用")

        monkeypatch.setattr(ebs, "fetch_betalpha_csi300_pe_history", boom)
        monkeypatch.setattr(ebs, "fetch_csi300_pe_history", boom)
        monkeypatch.setattr(ebs, "fetch_cn_yields", boom)
        monkeypatch.setattr(ebs, "fetch_csi300_valuation_snapshot", boom)
        monkeypatch.setattr(ebs, "fetch_csi300_close_history", boom)
        with pytest.raises(RuntimeError):
            ebs.refresh_equity_bond_spread(tmp_path)
        assert not ebs.spread_path(tmp_path).exists()

    def test_all_sources_fail_keeps_existing_file(self, tmp_path: Path, monkeypatch):
        d1 = date(2026, 12, 24)
        pe = _frame([d1], "pe_ttm", [10.0])
        y = _frame([d1], "cn10y", [2.0])
        close = _frame([d1], "hs300_close", [3929.5])
        self._patch_fetchers(monkeypatch, pe, y, {"date": d1, "pe_ttm": 10.0, "dp": 3.0}, close)
        ebs.refresh_equity_bond_spread(tmp_path)
        before = ebs.spread_path(tmp_path).read_bytes()

        # 国债与 PE 都失败 → 沿用旧列仍可落盘 (等价旧内容), 文件不丢
        def boom(client=None, start_date=None):
            raise RuntimeError("源不可用")

        monkeypatch.setattr(ebs, "fetch_betalpha_csi300_pe_history", boom)
        monkeypatch.setattr(ebs, "fetch_cn_yields", boom)
        monkeypatch.setattr(ebs, "fetch_csi300_valuation_snapshot", boom)
        monkeypatch.setattr(ebs, "fetch_csi300_close_history", boom)
        res = ebs.refresh_equity_bond_spread(tmp_path)
        assert len(res["errors"]) == 4
        assert ebs.spread_path(tmp_path).is_file()
        assert ebs.spread_path(tmp_path).read_bytes() == before

    def test_busy_lock_raises(self, tmp_path: Path, monkeypatch):
        assert ebs._refresh_lock.acquire(blocking=False)
        try:
            with pytest.raises(ebs.SpreadRefreshBusyError):
                ebs.refresh_equity_bond_spread(tmp_path)
        finally:
            ebs._refresh_lock.release()


# ---------------------------------------------------------------------------
# 多期限数据源 & Betalpha 解析
# ---------------------------------------------------------------------------


class TestMultiTenorSources:
    def test_parse_yield_payload_all_tenors(self):
        payload = {
            "result": {
                "data": [
                    {
                        "SOLAR_DATE": "2005-04-08 00:00:00",
                        "EMM00166462": 3.372,
                        "EMM00166466": 4.0903,
                        "EMM00166469": 4.6801,
                    },
                    {
                        "SOLAR_DATE": "2005-04-11 00:00:00",
                        "EMM00166462": None,
                        "EMM00166466": 4.0,
                        "EMM00166469": None,
                    },
                ]
            }
        }
        df = ebs.parse_yield_payload(payload)
        assert df.columns == ["date", "cn5y", "cn10y", "cn30y"]
        rows = df.to_dicts()
        assert rows[0]["cn5y"] == 3.372 and rows[0]["cn30y"] == 4.6801
        assert rows[1]["cn5y"] is None and rows[1]["cn10y"] == 4.0

    def test_parse_betalpha_pe_payload(self):
        payload = {
            "success": True,
            "data": {
                "points": [
                    {"date": "2026-12-25", "value": 13.16},
                    {"date": "2026-12-24", "value": 13.17},
                    {"date": "2026-12-23", "value": 0},
                    {"date": "2026-12-22", "value": None},
                    {"date": "bad", "value": 12.0},
                    {"date": "2026-12-24", "value": 13.2},
                ],
                "next_cursor": "abc",
            },
        }
        df, cursor = ebs.parse_betalpha_pe_payload(payload)
        assert cursor == "abc"
        assert df.columns == ["date", "pe_ttm"]
        assert df["date"].to_list() == [date(2026, 12, 24), date(2026, 12, 25)]
        assert df["pe_ttm"].to_list() == [13.2, 13.16]

    def test_parse_betalpha_pe_payload_failure_envelope(self):
        with pytest.raises(RuntimeError, match="Betalpha 返回失败"):
            ebs.parse_betalpha_pe_payload({"success": False, "message": "invalid key"})

    def test_parse_betalpha_pe_payload_empty(self):
        df, cursor = ebs.parse_betalpha_pe_payload(
            {"success": True, "data": {"points": []}}
        )
        assert df.is_empty() and df.columns == ["date", "pe_ttm"] and cursor is None

    def test_build_frame_all_tenors(self):
        d1 = date(2005, 4, 8)
        pe = _frame([d1], "pe_ttm", [10.0])
        y = pl.DataFrame(
            [{"date": d1, "cn5y": 3.0, "cn10y": 4.0, "cn30y": 5.0}],
            schema={
                "date": pl.Date,
                "cn5y": pl.Float64,
                "cn10y": pl.Float64,
                "cn30y": pl.Float64,
            },
        )
        df = ebs.build_spread_frame(pe, y)
        row = df.row(0, named=True)
        assert row["earnings_yield"] == 10.0
        assert row["erp_pe"] == 6.0
        assert row["erp_pe_5y"] == 7.0
        assert row["erp_pe_30y"] == 5.0
        assert row["cn5y"] == 3.0 and row["cn30y"] == 5.0


# ---------------------------------------------------------------------------
# 信号检测 / 合并 / 反转统计
# ---------------------------------------------------------------------------


class TestSignalDetection:
    def test_fixed_up_cross_and_pullback_rearm(self):
        vals = [5.8, 6.1, 6.2, 5.4, 5.6, 6.05, 6.2]
        sig = ebs._detect_cross_signals(vals, None, 6.0, "up", 0.5)
        assert [i for i, v in enumerate(sig) if v] == [1, 5]

    def test_no_rearm_when_pullback_not_exceeded(self):
        vals = [5.8, 6.1, 5.6, 6.2, 6.3, 5.8, 6.1]
        sig = ebs._detect_cross_signals(vals, None, 6.0, "up", 0.5)
        assert [i for i, v in enumerate(sig) if v] == [1]

    def test_lower_band_down_cross_and_rearm(self):
        line = [1.0] * 6
        vals = [2.0, 0.9, 0.8, 1.6, 1.7, 0.9]
        sig = ebs._detect_cross_signals(vals, line, 0.0, "down", 0.5)
        assert [i for i, v in enumerate(sig) if v] == [1, 5]

    def test_upper_band_up_cross_uses_line(self):
        line = [5.0] * 6
        vals = [4.9, 5.1, 5.2, 4.4, 4.6, 5.05]
        sig = ebs._detect_cross_signals(vals, line, 0.0, "up", 0.5)
        assert [i for i, v in enumerate(sig) if v] == [1, 5]

    def test_band_lines_none_until_window_full(self):
        vals = [float(i) for i in range(25)]
        mean, upper, lower = ebs._band_lines(vals, 20, 2.0, 2.0)
        assert mean[:19] == [None] * 19
        assert upper[18] is None and lower[18] is None
        assert mean[19] == 9.5 and upper[19] > mean[19] > lower[19]

    def test_merge_same_day_and_source_filter(self):
        maps = {
            "fixed_up": [False, True, False, False],
            "upper_band_up": [False, True, False, True],
            "lower_band_down": [False, False, True, False],
        }
        all_sig = ebs._merge_signals(maps, "all")
        assert [s["index"] for s in all_sig] == [1, 2, 3]
        assert all_sig[0]["types"] == ["fixed_up", "upper_band_up"]
        assert ebs._merge_signals(maps, "fixed") == [
            {"index": 1, "types": ["fixed_up"]}
        ]
        band = ebs._merge_signals(maps, "band")
        assert [s["index"] for s in band] == [1, 2, 3]
        assert band[0]["types"] == ["upper_band_up"]


class TestSignalOutcomes:
    @staticmethod
    def _dates(n: int) -> list[date]:
        start = date(2024, 1, 1)
        return [start + timedelta(days=i) for i in range(n)]

    def test_reversal_drawdown_bottom(self):
        dates = self._dates(6)
        erp = [6.0, 6.2, 6.5, 6.4, 6.1, 5.9]
        close = [100.0, 90.0, 80.0, 85.0, 100.0, 110.0]
        out = ebs._signal_outcomes(
            dates, erp, close, [{"index": 0, "types": ["fixed_up"]}], 20.0
        )[0]
        assert out["days_to_peak"] == 2
        assert out["peak_date"] == dates[2].isoformat()
        assert out["reversed"] is True
        assert out["bottom_date"] == dates[2].isoformat()
        assert out["reversal_date"] == dates[4].isoformat()
        assert out["drawdown_pct"] == -20.0

    def test_not_reversed_and_zero_day_peak(self):
        dates = self._dates(4)
        erp = [6.5, 6.2, 6.0, 5.4]
        close = [100.0, 95.0, 90.0, 92.0]
        out = ebs._signal_outcomes(
            dates, erp, close, [{"index": 0, "types": ["fixed_up"]}], 20.0
        )[0]
        assert out["days_to_peak"] == 0
        assert out["reversed"] is False
        assert out["reversal_date"] is None
        assert out["bottom_date"] == dates[2].isoformat()
        assert out["drawdown_pct"] == -10.0

    def test_peak_window_not_truncated_by_next_signal(self):
        dates = self._dates(6)
        erp = [6.0, 6.1, 6.5, 6.2, 6.8, 6.0]
        close = [100.0] * 6
        sigs = [
            {"index": 0, "types": ["fixed_up"]},
            {"index": 3, "types": ["fixed_up"]},
        ]
        out = ebs._signal_outcomes(dates, erp, close, sigs, 20.0)
        # 未反转: 见顶窗口取至数据末日, 不被下一个信号日截断
        assert out[0]["days_to_peak"] == 4
        assert out[0]["peak_date"] == dates[4].isoformat()
        assert out[1]["days_to_peak"] == 1


class TestBuildAnalysisPayload:
    @staticmethod
    def _analysis_df(n: int = 700) -> pl.DataFrame:
        start = date(2020, 1, 1)
        rows = []
        for i in range(n):
            d = start + timedelta(days=i)
            if i < 150:
                erp = 4.8 + 0.05 * (i % 2)
            elif i < 160:
                erp = 6.2
            elif i < 170:
                erp = 8.0
            else:
                erp = 4.8 + 0.05 * (i % 2)
            pe = 10.0
            ey = 100.0 / pe
            cn10y = ey - erp
            if i < 150:
                close = 3000.0
            elif i < 180:
                close = 3000.0 - (i - 150) * (500.0 / 30.0)
            elif i < 250:
                close = 2500.0 + (i - 180) * (600.0 / 70.0)
            else:
                close = 3100.0
            rows.append(
                {
                    "date": d,
                    "pe_ttm": pe,
                    "earnings_yield": ey,
                    "cn5y": round(cn10y - 1.0, 4),
                    "cn10y": round(cn10y, 4),
                    "cn30y": round(cn10y + 1.0, 4),
                    "erp_pe": round(erp, 4),
                    "erp_pe_5y": round(erp + 1.0, 4),
                    "erp_pe_30y": round(erp - 1.0, 4),
                    "dp": None,
                    "erp_dp": None,
                    "hs300_close": round(close, 2),
                }
            )
        return pl.DataFrame(rows, schema=ebs._SPREAD_SCHEMA)

    def test_fixed_source_signals_and_stats(self):
        df = self._analysis_df()
        out = ebs.build_analysis_payload(
            df, tenor="10y", mean_years=0.04, source="fixed"
        )
        assert out["params"]["window_days"] == 10
        assert out["signal_counts"]["fixed_up"] == 1
        assert out["signal_counts"]["merged"] == 1
        assert out["stats"]["signal_count"] == 1
        assert out["stats"]["reversed_count"] == 1
        assert out["stats"]["distinct_bottoms"] == 1
        assert out["stats"]["days_to_peak"] == {"median": 10.0, "min": 10, "max": 10}
        assert out["stats"]["post_signal_drawdown"] == {
            "median": -16.7,
            "deepest": -16.7,
        }
        sig = out["series"]["signals"][0]
        assert sig["date"] == "2020-05-30"
        assert sig["types"] == ["fixed_up"]
        assert sig["peak_date"] == "2020-06-09"
        assert sig["reversed"] is True
        assert sig["bottom_date"] == "2020-06-29"
        assert out["current"]["erp"] == 4.85
        assert out["current"]["percentile"] == round(340 / 699, 4)
        assert len(out["series"]["dates"]) == 700
        assert len(out["series"]["erp"]) == 700

    def test_all_source_merges_and_band_signals(self):
        df = self._analysis_df()
        out = ebs.build_analysis_payload(df, mean_years=0.04, source="all")
        counts = out["signal_counts"]
        assert counts["fixed_up"] == 1
        assert counts["upper_band_up"] >= 1
        assert counts["lower_band_down"] >= 1
        assert counts["merged"] == len(out["series"]["signals"])
        first = out["series"]["signals"][0]
        assert "fixed_up" in first["types"]
        assert out["stats"]["signal_count"] == counts["merged"]
        assert out["stats"]["distinct_bottoms"] == 1

    def test_tenor_switches_yield_leg(self):
        df = self._analysis_df()
        out10 = ebs.build_analysis_payload(df, tenor="10y", mean_years=0.04)
        out5 = ebs.build_analysis_payload(df, tenor="5y", mean_years=0.04)
        out30 = ebs.build_analysis_payload(df, tenor="30y", mean_years=0.04)
        assert out10["current"]["erp"] == 4.85
        assert out5["current"]["erp"] == 5.85
        assert out30["current"]["erp"] == 3.85
        assert out10["params"]["tenor_label"] == "10年国债"
        assert out5["params"]["tenor_label"] == "5年国债"
        assert out30["params"]["tenor_label"] == "30年国债"

    def test_old_parquet_without_new_columns(self):
        df = self._analysis_df().drop(["cn5y", "cn30y", "erp_pe_5y", "erp_pe_30y"])
        out10 = ebs.build_analysis_payload(df, tenor="10y", mean_years=0.04)
        assert out10["current"]["erp"] == 4.85
        out5 = ebs.build_analysis_payload(df, tenor="5y", mean_years=0.04)
        assert out5["current"]["erp"] is None
        assert out5["stats"]["signal_count"] == 0

    def test_invalid_params_raise(self):
        df = self._analysis_df()
        with pytest.raises(ValueError):
            ebs.build_analysis_payload(df, tenor="1y")
        with pytest.raises(ValueError):
            ebs.build_analysis_payload(df, source="other")


class TestAnalysisApi:
    @staticmethod
    def _client():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api import market as market_api

        app = FastAPI()
        app.include_router(market_api.router)
        return TestClient(app)

    def test_analysis_endpoint_returns_payload(self, monkeypatch):
        from app.api import market as market_api

        df = TestBuildAnalysisPayload._analysis_df()
        monkeypatch.setattr(market_api, "load_equity_bond_spread", lambda *a, **k: df)
        res = self._client().get(
            "/api/market/equity_bond_spread/analysis",
            params={"tenor": "5y", "mean_years": 0.5, "source": "fixed"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["params"]["tenor"] == "5y"
        assert body["params"]["tenor_label"] == "5年国债"
        assert body["current"]["erp"] == 5.85
        assert body["signal_counts"]["fixed_up"] == 1
        assert body["stats"]["signal_count"] == 1

    def test_analysis_endpoint_rejects_invalid_params(self, monkeypatch):
        from app.api import market as market_api

        df = TestBuildAnalysisPayload._analysis_df()
        monkeypatch.setattr(market_api, "load_equity_bond_spread", lambda *a, **k: df)
        client = self._client()
        assert client.get(
            "/api/market/equity_bond_spread/analysis", params={"tenor": "7y"}
        ).status_code == 422
        assert client.get(
            "/api/market/equity_bond_spread/analysis", params={"mean_years": 0.1}
        ).status_code == 422
        assert client.get(
            "/api/market/equity_bond_spread/analysis", params={"source": "other"}
        ).status_code == 422

    def test_analysis_endpoint_404_without_data(self, monkeypatch):
        from app.api import market as market_api

        monkeypatch.setattr(market_api, "load_equity_bond_spread", lambda *a, **k: None)
        res = self._client().get("/api/market/equity_bond_spread/analysis")
        assert res.status_code == 404


class TestBetalphaKeySettings:
    def test_resolve_key_prefers_secrets_over_env(self, monkeypatch):
        monkeypatch.setenv("BETALPHA_API_KEY", "env-key")
        monkeypatch.setattr(
            ebs.secrets_store, "load", lambda: {"betalpha_api_key": "ui-key"}
        )
        assert ebs.resolve_betalpha_key() == "ui-key"
        monkeypatch.setattr(ebs.secrets_store, "load", lambda: {})
        assert ebs.resolve_betalpha_key() == "env-key"
        monkeypatch.delenv("BETALPHA_API_KEY")
        assert ebs.resolve_betalpha_key() == ""

    def test_probe_betalpha_key_success(self, monkeypatch):
        captured: dict = {}

        def fake_post(client, url, payload, headers=None):
            captured["headers"] = headers
            captured["payload"] = payload
            return {
                "success": True,
                "data": {"points": [{"date": "2005-04-08", "value": 12.5}]},
            }

        monkeypatch.setattr(ebs, "_post_json", fake_post)
        ok, msg = ebs.probe_betalpha_key("bm_test")
        assert ok is True
        assert "连接成功" in msg
        assert captured["headers"] == {"X-API-Key": "bm_test"}
        assert captured["payload"]["indicator_code"] == ebs._BETALPHA_PE_CODE

    def test_probe_betalpha_key_failures(self, monkeypatch):
        assert ebs.probe_betalpha_key("  ") == (False, "API Key 为空")

        def fake_401(*a, **k):
            raise RuntimeError("请求失败 (url): Client error '401 Unauthorized'")

        monkeypatch.setattr(ebs, "_post_json", fake_401)
        ok, msg = ebs.probe_betalpha_key("bad")
        assert ok is False
        assert "401" in msg

        monkeypatch.setattr(
            ebs, "_post_json", lambda *a, **k: {"success": True, "data": {"points": []}}
        )
        ok, msg = ebs.probe_betalpha_key("empty")
        assert ok is False
        assert "无有效数据点" in msg


class TestBetalphaKeyApi:
    @staticmethod
    def _client():
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api import settings as settings_api

        app = FastAPI()
        app.include_router(settings_api.router)
        return TestClient(app)

    def test_get_status_env_source(self, monkeypatch):
        from app.api import settings as settings_api

        monkeypatch.setattr(settings_api.secrets_store, "load", lambda: {})
        monkeypatch.setattr(ebs, "resolve_betalpha_key", lambda: "env-key-1234")
        res = self._client().get("/api/settings/betalpha-key")
        assert res.status_code == 200
        body = res.json()
        assert body["configured"] is True
        assert body["source"] == "env"
        assert body["api_key_masked"].startswith("env-")

    def test_save_probes_then_saves(self, monkeypatch):
        from app.api import settings as settings_api

        saved: dict = {}
        monkeypatch.setattr(
            settings_api.secrets_store,
            "save",
            lambda updates: (saved.update(updates) or saved),
        )
        monkeypatch.setattr(ebs, "probe_betalpha_key", lambda key: (True, "连接成功"))
        res = self._client().post(
            "/api/settings/betalpha-key", json={"api_key": " bm_abc123456 "}
        )
        assert res.status_code == 200
        assert res.json()["ok"] is True
        assert saved == {"betalpha_api_key": "bm_abc123456"}

    def test_save_invalid_key_not_persisted(self, monkeypatch):
        from app.api import settings as settings_api

        calls: list = []
        monkeypatch.setattr(
            settings_api.secrets_store, "save", lambda updates: calls.append(updates)
        )
        monkeypatch.setattr(
            ebs, "probe_betalpha_key", lambda key: (False, "API Key 无效或已过期 (401)")
        )
        res = self._client().post(
            "/api/settings/betalpha-key", json={"api_key": "bad"}
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is False
        assert "401" in body["error"]
        assert calls == []

    def test_clear_key(self, monkeypatch):
        from app.api import settings as settings_api

        cleared: list = []
        monkeypatch.setattr(
            settings_api.secrets_store,
            "clear",
            lambda *keys: (cleared.append(keys) or {}),
        )
        monkeypatch.setattr(ebs, "resolve_betalpha_key", lambda: "")
        res = self._client().delete("/api/settings/betalpha-key")
        assert res.status_code == 200
        assert res.json()["configured"] is False
        assert cleared == [("betalpha_api_key",)]
