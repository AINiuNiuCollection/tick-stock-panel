# -*- coding: utf-8 -*-
"""跨指数温度计测试 — 一次分区扫描多指数 + 涨跌幅/均线偏离/量能分位口径。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.custom.market.thermometer import (
    _symbol_stats,
    compute_thermometer,
    load_multi_index_daily,
)


def _business_days(start: date, n: int) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _write_partitions(root: Path, rows: pl.DataFrame) -> None:
    """按 date 写 hive 分区 (与生产 kline_index_daily 同布局)。"""
    for (d,), part in rows.partition_by("date", maintain_order=True, as_dict=True).items():
        pdir = root / f"date={d.isoformat()}"
        pdir.mkdir(parents=True, exist_ok=True)
        part.drop("date").write_parquet(pdir / "part.parquet")


def _make_rows(symbol: str, dates: list[date], closes: list[float], amount: float = 1e11):
    return pl.DataFrame(
        {
            "symbol": [symbol] * len(dates),
            "date": dates,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1e6] * len(dates),
            "amount": [amount] * len(dates),
        }
    )


def _fixture_root(tmp_path: Path) -> tuple[Path, list[date], list[float]]:
    """两只指数 2023-06 → 2024-06 (跨年, 可测 ytd), AAA 单调 +0.1%/日。"""
    dates = _business_days(date(2023, 6, 1), 280)
    closes = [round(100.0 * (1.001 ** i), 4) for i in range(len(dates))]
    rows = pl.concat(
        [
            _make_rows("AAA.SZ", dates, closes),
            _make_rows("BBB.SZ", dates, [50.0] * len(dates)),
        ]
    )
    root = tmp_path / "kline_index_daily"
    _write_partitions(root, rows)
    return tmp_path, dates, closes


class TestLoadMultiIndexDaily:
    def test_reads_only_requested_symbols(self, tmp_path):
        root, dates, closes = _fixture_root(tmp_path)
        df = load_multi_index_daily(root, ["AAA.SZ"], date(2023, 1, 1))
        assert df["symbol"].unique().to_list() == ["AAA.SZ"]
        assert df.height == len(dates)
        assert df["close"].to_list()[0] == closes[0]

    def test_partition_date_filter(self, tmp_path):
        root, dates, _ = _fixture_root(tmp_path)
        df = load_multi_index_daily(root, ["AAA.SZ"], dates[100])
        assert df.height == len(dates) - 100

    def test_missing_root_returns_empty(self, tmp_path):
        assert load_multi_index_daily(tmp_path, ["AAA.SZ"], date(2023, 1, 1)).is_empty()


class TestComputeThermometer:
    def test_basic_row_values(self, tmp_path):
        root, dates, closes = _fixture_root(tmp_path)
        res = compute_thermometer(
            root, symbols=[("AAA.SZ", "指数A"), ("BBB.SZ", "指数B")], lookback_days=10000
        )
        assert res["as_of"] == dates[-1].isoformat()
        row = next(r for r in res["rows"] if r["symbol"] == "AAA.SZ")
        assert row["name"] == "指数A"
        assert row["close"] == round(closes[-1], 2)
        # pct_1d: +0.1%/日
        assert row["pct_1d"] == round((closes[-1] / closes[-2] - 1) * 100, 2)
        assert abs(row["pct_1d"] - 0.1) < 0.01
        # ma20 偏离: 手工同口径复算
        ma20 = sum(closes[-20:]) / 20
        assert row["ma20_dev"] == round((closes[-1] - ma20) / ma20 * 100, 2)
        # 常量成交额 → 分位 0.0 (无样本严格小于) → 极端缩量档
        assert row["amt_pctile_250"] == 0.0
        assert row["amt_level"] == "extreme_low"

    def test_ytd_crosses_year_boundary(self, tmp_path):
        root, dates, closes = _fixture_root(tmp_path)
        res = compute_thermometer(
            root, symbols=[("AAA.SZ", "指数A")], lookback_days=10000
        )
        row = res["rows"][0]
        last_year = dates[-1].year
        prev_year_close = next(
            c for d, c in zip(reversed(dates), reversed(closes)) if d.year < last_year
        )
        assert row["pct_ytd"] == round((closes[-1] / prev_year_close - 1) * 100, 2)

    def test_flat_series_zero_vol_and_devs(self, tmp_path):
        root, _, _ = _fixture_root(tmp_path)
        res = compute_thermometer(
            root, symbols=[("BBB.SZ", "指数B")], lookback_days=10000
        )
        row = res["rows"][0]
        assert row["pct_1d"] == 0.0
        assert row["ma20_dev"] == 0.0
        assert row["ma250_dev"] == 0.0
        assert row["vol_20d_ann"] == 0.0

    def test_symbol_without_data_is_all_null(self, tmp_path):
        root, _, _ = _fixture_root(tmp_path)
        res = compute_thermometer(
            root,
            symbols=[("AAA.SZ", "指数A"), ("NOPE.SH", "缺数据")],
            lookback_days=10000,
        )
        row = next(r for r in res["rows"] if r["symbol"] == "NOPE.SH")
        assert row["close"] is None
        assert row["pct_ytd"] is None
        assert row["date"] is None
        # 不阻断其余指数
        assert res["rows"][0]["close"] is not None

    def test_short_window_partial_stats(self, tmp_path):
        root, dates, _ = _fixture_root(tmp_path)
        # 只取最后 10 个交易日 → 数据不足 MA20, 但最新价与 1 日涨跌仍在
        df = load_multi_index_daily(root, ["AAA.SZ"], dates[-10])
        assert df.height == 10
        row = _symbol_stats(
            "AAA.SZ",
            "指数A",
            df["date"].to_list(),
            [float(c) for c in df["close"].to_list()],
            [float(a) for a in df["amount"].to_list()],
        )
        assert row["close"] is not None
        assert row["pct_1d"] is not None
        assert row["ma20_dev"] is None
