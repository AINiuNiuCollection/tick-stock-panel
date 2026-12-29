"""多分区 parquet 读端 schema 演化容错回归测试。

背景: 实时 flush 分区带 quote_ts 列、盘后批量分区不带, 直接
pl.read_parquet / pl.scan_parquet 多文件会抛 SchemaError。所有跨分区
读取必须走 app.parquet 的兼容扫描 helper。
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import polars as pl

from app.custom.czsc.adapters.kline.local_30m import Local30mKlineSource
from app.custom.czsc.adapters.kline.local_daily import LocalDailyKlineSource
from app.custom.czsc.adapters.kline.local_minute import LocalMinuteKlineSource
from app.custom.market.breadth import compute_breadth
from app.services import market_mainline, regime_builder
from app.services.ext_data import ExtConfig
from app.services.market_amv import run_amv_batch
from app.services.sector_monitor import SectorMonitorService
from app.tickflow.repository import DataStore, KlineRepository


def _write_enriched_partition(
    root,
    day: date,
    *,
    symbol: str = "600000.SH",
    close: float = 10.0,
    quote_ts: int | None = None,
    extra: dict | None = None,
) -> None:
    data = {
        "symbol": [symbol],
        "date": [day],
        "open": [close],
        "high": [close + 0.5],
        "low": [close - 0.5],
        "close": [close],
        "volume": [1000.0],
        "amount": [close * 1000.0],
        "raw_close": [close],
        "raw_high": [close + 0.5],
        "raw_low": [close - 0.5],
        "turnover_rate": [1.1],
        "consecutive_limit_ups": pl.Series([0], dtype=pl.UInt32),
        "consecutive_limit_downs": pl.Series([0], dtype=pl.UInt32),
    }
    if quote_ts is not None:
        data["quote_ts"] = [quote_ts]
    if extra:
        data.update(extra)
    part = root / f"date={day.isoformat()}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(data).write_parquet(part)


def test_local_daily_source_tolerates_mixed_enriched_partitions(tmp_path):
    root = tmp_path / "kline_daily_enriched"
    _write_enriched_partition(root, date(2026, 7, 8), close=10.0)
    _write_enriched_partition(
        root, date(2026, 7, 9), close=10.5, quote_ts=1783594800000, extra={"future_col": [1]}
    )
    src = LocalDailyKlineSource(root=root)
    df = src.fetch("600000.SH", "日线", date(2026, 7, 8), date(2026, 7, 9))
    assert df is not None
    assert df.height == 2
    assert df["close"].to_list() == [10.0, 10.5]


def test_breadth_tolerates_mixed_enriched_partitions(tmp_path):
    root = tmp_path / "kline_daily_enriched"
    base = date(2026, 1, 5)
    for i in range(22):
        day = base.fromordinal(base.toordinal() + i)
        rows = []
        for sym, close in (("000001.SZ", 100.0 * 1.01 ** i), ("000002.SZ", 50.0)):
            rows.append({
                "symbol": sym,
                "date": day,
                "open": close,
                "high": close + 0.5,
                "low": close - 0.5,
                "close": close,
                "volume": 1000.0,
                "amount": 10000.0,
            })
        df = pl.DataFrame(rows)
        if i == 21:
            df = df.with_columns(pl.lit(1783594800000, dtype=pl.Int64).alias("quote_ts"))
        part = root / f"date={day.isoformat()}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        df.write_parquet(part)
    out = compute_breadth(tmp_path)
    assert out.height == 3
    assert out["sample_count"].to_list() == [2, 2, 2]


def test_market_mainline_tolerates_mixed_enriched_partitions(tmp_path, monkeypatch):
    root = tmp_path / "kline_daily_enriched"
    d1, d2 = date(2024, 1, 2), date(2024, 1, 3)
    for day, quote_ts in ((d1, None), (d2, 1783594800000)):
        syms = [("S1.SH", 2), ("S2.SH", 1), ("S3.SH", 1)]
        data = {
            "symbol": [s for s, _ in syms],
            "date": [day] * len(syms),
            "consecutive_limit_ups": pl.Series([c for _, c in syms], dtype=pl.UInt32),
            "amount": [1e8] * len(syms),
        }
        if quote_ts is not None:
            data["quote_ts"] = [quote_ts] * len(syms)
        part = root / f"date={day.isoformat()}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(data).write_parquet(part)

    map_df = pl.DataFrame(
        {"_sym_up": ["S1.SH", "S2.SH", "S3.SH"], "concept": ["X", "X", "X"]},
        schema={"_sym_up": pl.Utf8, "concept": pl.Utf8},
    )
    monkeypatch.setattr(
        market_mainline,
        "_load_concept_map_df",
        lambda repo, kind="concept": (map_df, 1),
    )
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    out = market_mainline.compute_mainline_range(
        repo,
        tmp_path,
        d1,
        d2,
        kind="concept",
        filter_cfg={"min_members": 1, "max_members": 5000, "blacklist": []},
        exclude_st=False,
    )
    assert out.height == 2
    assert set(out["member"].to_list()) == {"X"}


def test_regime_compute_batch_tolerates_mixed_enriched_partitions(tmp_path):
    root = tmp_path / "kline_daily_enriched"
    d1, d2 = date(2026, 1, 2), date(2026, 1, 3)
    _write_enriched_partition(root, d1, close=10.0)
    _write_enriched_partition(root, d2, close=10.5, quote_ts=1783594800000)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    df = regime_builder._compute_batch(
        repo, root, None, None, batch_start=d1, batch_end=d2, warmup_days=0
    )
    assert df.height == 2
    assert df["date"].min() == d1
    assert df["date"].max() == d2


def test_amv_batch_tolerates_mixed_enriched_partitions(tmp_path):
    root = tmp_path / "kline_daily_enriched"
    d1, d2 = date(2026, 1, 2), date(2026, 1, 3)
    _write_enriched_partition(root, d1, close=10.0)
    _write_enriched_partition(root, d2, close=10.5, quote_ts=1783594800000)
    instruments = pl.DataFrame({"symbol": ["600000.SH"], "float_shares": [1e8]})

    class _Repo:
        store = SimpleNamespace(data_dir=tmp_path)

        def get_instruments(self):
            return instruments

        def get_enriched_range(self, *a, **k):
            raise RuntimeError("force slow path")

    df = run_amv_batch(_Repo(), d1, d2)
    assert df.height == 2
    assert df["date"].to_list() == [d1, d2]


def test_local_30m_source_tolerates_mixed_partitions(tmp_path):
    root = tmp_path / "kline_30m"
    rows = []
    for day in ("2026-11-27", "2026-11-30"):
        for hm, o in (("10:00", 5.8), ("15:00", 5.9)):
            rows.append({
                "symbol": "600018.SH",
                "dt": f"{day} {hm}:00",
                "open": o,
                "high": o + 0.1,
                "low": o - 0.1,
                "close": o + 0.05,
                "vol": 1000.0,
                "amount": 5850.0,
            })
    df = pl.DataFrame(rows).with_columns(pl.col("dt").str.to_datetime())
    for day in ("2026-11-27", "2026-11-30"):
        part = root / f"date={day}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        sub = df.filter(pl.col("dt").dt.date() == pl.lit(day).str.to_date())
        if day == "2026-11-30":
            sub = sub.with_columns(pl.lit(1783594800000, dtype=pl.Int64).alias("quote_ts"))
        sub.write_parquet(part)
    src = Local30mKlineSource(root=root)
    out = src.fetch("600018.SH", "30分钟", date(2026, 11, 20), date(2026, 12, 1))
    assert out is not None
    assert out.height == 4


def test_local_minute_source_tolerates_mixed_partitions(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    sym = "600018.SH"
    root = tmp_path / "kline_minute_czsc" / "15分钟"
    for day, hm, o, quote_ts in (
        ("2026-11-27", "10:00", 5.80, None),
        ("2026-11-28", "10:00", 5.90, 1783594800000),
    ):
        data = {
            "symbol": [sym],
            "dt": [datetime.fromisoformat(f"{day} {hm}:00")],
            "open": [o],
            "high": [o + 0.05],
            "low": [o - 0.05],
            "close": [o + 0.02],
            "vol": [1000.0],
            "amount": [o * 1000.0],
        }
        if quote_ts is not None:
            data["quote_ts"] = [quote_ts]
        part = root / f"date={day}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(data).write_parquet(part)
    out = LocalMinuteKlineSource().fetch(sym, "15分钟", date(2026, 11, 20), date(2026, 11, 28))
    assert out is not None
    assert out.height == 2


def test_repository_minute_reads_tolerate_mixed_partitions(tmp_path):
    root = tmp_path / "kline_minute"
    for day, quote_ts in (("2026-11-27", None), ("2026-11-28", 1783594800000)):
        data = {
            "symbol": ["600000.SH"],
            "datetime": [datetime.fromisoformat(f"{day} 10:00:00")],
            "open": [10.0],
            "high": [10.1],
            "low": [9.9],
            "close": [10.05],
            "volume": [1000.0],
            "amount": [10050.0],
        }
        if quote_ts is not None:
            data["quote_ts"] = [quote_ts]
        part = root / f"date={day}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(data).write_parquet(part)

    repo = KlineRepository(DataStore(tmp_path))
    single = repo.get_minute("600000.SH", date(2026, 11, 27), "stock")
    assert single.height == 1
    rng = repo.get_minute_range(["600000.SH"], date(2026, 11, 27), date(2026, 11, 28), "stock")
    assert rng.height == 2
    by_dates = repo.get_minute_by_dates(
        ["600000.SH"], [date(2026, 11, 27), date(2026, 11, 28)], "stock"
    )
    assert by_dates.height == 2


def test_overview_ext_rows_tolerate_mixed_partitions(tmp_path):
    from app.api.overview import _read_ext_rows as api_read_ext_rows
    from app.services.market_overview_builder import _read_ext_rows as builder_read_ext_rows

    base = tmp_path / "ext_data" / "ext_ts" / "timeseries"
    for day, extra in (("2026-01-02", None), ("2026-01-03", {"new_col": [1.0]})):
        data = {"symbol": ["600000.SH"], "行业": ["银行"]}
        if extra:
            data.update(extra)
        part = base / f"date={day}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(data).write_parquet(part)

    config = ExtConfig(
        id="ext_ts", label="测试", mode="timeseries", fields=[],
        symbol_map={}, code_map={},
    )
    for reader in (api_read_ext_rows, builder_read_ext_rows):
        rows = reader(tmp_path, config, "行业")
        assert rows == [{"行业": "银行", "symbol": "600000.SH"}]


def test_sector_monitor_ext_read_tolerates_mixed_files(tmp_path):
    base = tmp_path / "ext_data" / "ext_snap"
    base.mkdir(parents=True)
    pl.DataFrame({"symbol": ["600000.SH"], "行业": ["银行"]}).write_parquet(base / "a.parquet")
    pl.DataFrame(
        {"symbol": ["000001.SZ"], "行业": ["银行"], "new_col": [1.0]}
    ).write_parquet(base / "b.parquet")
    config = ExtConfig(
        id="ext_snap", label="测试", mode="snapshot", fields=[],
        symbol_map={}, code_map={},
    )
    service = SectorMonitorService(SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)))
    df = service._read_ext_dataframe(config)
    assert df.height == 2
    assert set(df["symbol"].to_list()) == {"600000.SH", "000001.SZ"}
