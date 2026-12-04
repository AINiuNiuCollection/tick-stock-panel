# -*- coding: utf-8 -*-
"""local_30m 源 + sync_chanlun_30m 同步脚本测试。

矩阵 (docs/chanlun_csv_source_design_2026-12-02.md §10):
    S1-S6 同步层: 股票/指数/ETF 过滤、上游缺失静默退出、幂等、
                  上游缩水历史保留、上游修正覆盖、冗余列剥离;
    R1-R8 运行时: 命中契约 (零换算/排序)、freq 门、symbol 门、
                  新鲜度门、空分区、链集成、日线回归、快照探测兼容。
"""
from __future__ import annotations

import sys

from datetime import date, time
from pathlib import Path

import polars as pl
import pytest

from app.custom.czsc.adapters.kline.local_30m import (
    Local30mKlineSource,
    parse_stock_symbol,
)

# ---------- 测试数据构造 ----------

# 模拟 chanlun 股票 30m CSV (w 文件无 up_count/down_count — 刻意省略,
# 验证 S6 冗余列剥离对两种头部均成立)
_CSV_HEAD = "open,close,high,low,vol,amount,year,month,day,hour,minute,datetime,date\n"


def _bar_line(hm: str, o: float, c: float, vol: float, amount: float) -> str:
    h, m = hm.split(":")
    return (
        f"{o},{c},{max(o, c) + 0.01},{min(o, c) - 0.01},{vol},{amount},"
        f"2026,11,30,{h},{m},2026-11-30 {hm},2026-11-30\n"
    )


def _make_upstream_csv(
    up_dir: Path,
    name: str,
    bars: list[tuple[str, float, float, float, float]],
    day: str = "2026-11-30",
) -> Path:
    """写一个上游 30m CSV; bars = [(HH:MM, open, close, vol, amount)]。"""
    lines = [_CSV_HEAD]
    for hm, o, c, vol, amount in bars:
        h, m = hm.split(":")
        y, mo, d = day.split("-")
        lines.append(
            f"{o},{c},{max(o, c) + 0.01},{min(o, c) - 0.01},{vol},{amount},"
            f"{y},{mo},{d},{h},{m},{day} {hm},{day}\n"
        )
    path = up_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")
    return path


def _upstream_dir(tmp_path, monkeypatch) -> Path:
    from app.config import settings

    up = tmp_path / "chanlun_klines"
    up.mkdir()
    monkeypatch.setattr(settings, "chanlun_klines_dir", up)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    return up


def _run_sync() -> int:
    sys.modules.pop("sync_chanlun_30m", None)
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sync_chanlun_30m",
        Path(__file__).parent.parent / "scripts" / "sync_chanlun_30m.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.main()


def _read_partition(root: Path, day: str) -> pl.DataFrame:
    return pl.read_parquet(root / f"date={day}" / "part.parquet")


_STOCK_BARS = [
    ("10:00", 5.80, 5.85, 100_000.0, 585_000.0),
    ("10:30", 5.85, 5.90, 120_000.0, 706_200.0),
    ("15:00", 5.90, 5.95, 80_000.0, 475_200.0),
]


class TestParseStockSymbol:
    def test_project_and_chanlun_formats(self):
        assert parse_stock_symbol("600018.SH") == ("600018", "SH")
        assert parse_stock_symbol("SH_600018") == ("600018", "SH")
        assert parse_stock_symbol("SZ_000001") == ("000001", "SZ")  # 平安银行

    def test_rejects_index_etf_bse_suffixless(self):
        assert parse_stock_symbol("SH_000001") is None  # 上证指数: 00 ∉ SH 族
        assert parse_stock_symbol("510050.SH") is None  # ETF
        assert parse_stock_symbol("830001.BJ") is None  # 北交所
        assert parse_stock_symbol("600809") is None  # 无后缀不推断
        assert parse_stock_symbol("") is None


class TestSync:
    def test_s1_stock_synced_index_etf_filtered(self, tmp_path, monkeypatch):
        up = _upstream_dir(tmp_path, monkeypatch)
        _make_upstream_csv(up, "SH_600018_30m.csv", _STOCK_BARS)
        _make_upstream_csv(up, "SH_000001_30m.csv", _STOCK_BARS)  # 上证指数
        _make_upstream_csv(up, "SH_510050_30m.csv", _STOCK_BARS)  # ETF
        assert _run_sync() == 0

        df = _read_partition(tmp_path / "data" / "kline_30m", "2026-11-30")
        assert df["symbol"].unique().to_list() == ["600018.SH"]
        assert df.height == 3

    def test_s2_upstream_missing_exits_zero(self, tmp_path, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "chanlun_klines_dir", None)
        assert _run_sync() == 0
        monkeypatch.setattr(settings, "chanlun_klines_dir", tmp_path / "nope")
        assert _run_sync() == 0

    def test_s3_s4_idempotent_and_shrink_retains_history(
        self, tmp_path, monkeypatch
    ):
        up = _upstream_dir(tmp_path, monkeypatch)
        _make_upstream_csv(up, "SH_600018_30m.csv", _STOCK_BARS)
        assert _run_sync() == 0
        root = tmp_path / "data" / "kline_30m"
        first = _read_partition(root, "2026-11-30")

        # 幂等: 重跑内容不变
        assert _run_sync() == 0
        assert _read_partition(root, "2026-11-30").equals(first)

        # 上游缩水 (缓存被清理只剩 1 根 bar): 已同步历史必须保留
        (up / "SH_600018_30m.csv").write_text(
            _CSV_HEAD + _bar_line("10:00", 5.80, 5.85, 100_000.0, 585_000.0),
            encoding="utf-8",
        )
        assert _run_sync() == 0
        assert _read_partition(root, "2026-11-30").height == 3

    def test_s5_upstream_correction_overwrites(self, tmp_path, monkeypatch):
        up = _upstream_dir(tmp_path, monkeypatch)
        _make_upstream_csv(up, "SH_600018_30m.csv", _STOCK_BARS)
        assert _run_sync() == 0
        corrected = [
            ("10:00", 5.80, 5.86, 100_000.0, 586_000.0),  # 修正值
            ("10:30", 5.85, 5.90, 120_000.0, 706_200.0),
            ("15:00", 5.90, 5.95, 80_000.0, 475_200.0),
        ]
        _make_upstream_csv(up, "SH_600018_30m.csv", corrected)
        assert _run_sync() == 0
        df = _read_partition(tmp_path / "data" / "kline_30m", "2026-11-30")
        row = df.filter(pl.col("dt").dt.time() == time(10, 0))
        assert row["close"].to_list() == [5.86]
        assert df.height == 3  # 覆盖不新增重复键

    def test_s6_redundant_columns_stripped_and_last_bar_kept(
        self, tmp_path, monkeypatch
    ):
        up = _upstream_dir(tmp_path, monkeypatch)
        _make_upstream_csv(up, "SH_600018_30m.csv", _STOCK_BARS)
        assert _run_sync() == 0
        df = _read_partition(tmp_path / "data" / "kline_30m", "2026-11-30")
        assert df.columns == [
            "symbol", "dt", "open", "high", "low", "close", "vol", "amount",
        ]
        assert df["dt"].dt.time().max() == time(15, 0)  # 15:00 末bar 在
        # 单位契约: 股票 30m vol=股/amount=元 零换算透传
        assert df["vol"].to_list() == [100_000.0, 120_000.0, 80_000.0]


class TestScheduledSync:
    """调度入口 run_scheduled_sync (daily_pipeline 16:55 job 与脚本共用)。"""

    def test_skip_when_not_configured(self, tmp_path, monkeypatch):
        from app.config import settings
        from app.custom.czsc.adapters.kline.sync_30m import run_scheduled_sync

        monkeypatch.setattr(settings, "chanlun_klines_dir", None)
        monkeypatch.setattr(settings, "data_dir", tmp_path)
        stats = run_scheduled_sync()
        assert stats == {"status": "skipped", "reason": "not_configured"}

    def test_skip_when_dir_missing(self, tmp_path, monkeypatch):
        from app.config import settings
        from app.custom.czsc.adapters.kline.sync_30m import run_scheduled_sync

        monkeypatch.setattr(settings, "chanlun_klines_dir", tmp_path / "nope")
        monkeypatch.setattr(settings, "data_dir", tmp_path)
        stats = run_scheduled_sync()
        assert stats == {"status": "skipped", "reason": "dir_missing"}

    def test_ok_returns_stats(self, tmp_path, monkeypatch):
        from app.custom.czsc.adapters.kline.sync_30m import run_scheduled_sync

        up = _upstream_dir(tmp_path, monkeypatch)
        _make_upstream_csv(up, "SH_600018_30m.csv", _STOCK_BARS)
        stats = run_scheduled_sync()
        assert stats["status"] == "ok"
        assert stats["symbols"] == 1
        assert stats["partitions"] == 1
        assert stats["rows"] == 3
        assert _read_partition(tmp_path / "data" / "kline_30m", "2026-11-30").height == 3


# ---------- 运行时源 R1-R8 ----------

@pytest.fixture
def runtime_root(tmp_path, monkeypatch):
    """已同步两只股票两个交易日的自有分区根。"""
    from app.config import settings

    root = tmp_path / "kline_30m"
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    rows = []
    for d in ("2026-11-27", "2026-11-30"):
        for sym in ("600018.SH", "000001.SZ"):
            for i, (hm, o) in enumerate([("10:00", 5.8), ("15:00", 5.9)]):
                rows.append(
                    {
                        "symbol": sym,
                        "dt": f"{d} {hm}:00",
                        "open": o,
                        "high": o + 0.1,
                        "low": o - 0.1,
                        "close": o + 0.05,
                        "vol": 1000.0 + i,
                        "amount": 5850.0,
                    }
                )
    df = pl.DataFrame(rows).with_columns(pl.col("dt").str.to_datetime())
    for d in ("2026-11-27", "2026-11-30"):
        part = root / f"date={d}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        df.filter(pl.col("dt").dt.date() == pl.lit(d).str.to_date()).write_parquet(part)
    return root


class TestLocal30mSource:
    def test_r1_hit_contract_columns_sorted(self, runtime_root):
        src = Local30mKlineSource(runtime_root)
        df = src.fetch(
            "600018.SH", "30分钟", date(2026, 11, 20), date(2026, 12, 1)
        )
        assert df is not None
        assert df.columns == ["dt", "open", "high", "low", "close", "vol", "amount"]
        assert df["dt"].is_sorted()
        assert "symbol" not in df.columns  # 契约列不含 symbol

    def test_r2_other_freq_returns_none(self, runtime_root):
        src = Local30mKlineSource(runtime_root)
        assert src.fetch("600018.SH", "日线", date(2026, 11, 20), date(2026, 12, 1)) is None

    def test_r3_non_stock_symbols_return_none(self, runtime_root):
        src = Local30mKlineSource(runtime_root)
        for sym in ("000001.SH", "510050.SH", "830001.BJ", "600809"):
            assert src.fetch(sym, "30分钟", date(2026, 11, 20), date(2026, 12, 1)) is None

    def test_r4_stale_data_returns_none(self, runtime_root):
        src = Local30mKlineSource(runtime_root)
        # 分区最大 2026-11-30, 距 end 2026-12-31 超 4 天 → 让位网络源
        assert src.fetch("600018.SH", "30分钟", date(2026, 11, 20), date(2026, 12, 31)) is None

    def test_r5_no_partitions_returns_none(self, tmp_path, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        src = Local30mKlineSource(tmp_path / "kline_30m")
        assert src.fetch("600018.SH", "30分钟", date(2026, 11, 20), date(2026, 12, 1)) is None

    def test_r6_chain_integration_and_default_order(self, runtime_root):
        from app.custom.czsc.adapters.kline.chain import (
            KlineSourceChain,
            build_default_chain,
        )

        chain = KlineSourceChain([Local30mKlineSource(runtime_root)])
        result = chain.fetch("600018.SH", "30分钟", date(2026, 11, 20), date(2026, 12, 1))
        assert result.source == "local_30m"
        assert not result.frame.is_empty()

        names = [s.name for s in build_default_chain()._sources]
        assert names == [
            "index_daily", "local_daily", "local_30m", "local_minute", "primary", "eastmoney",
        ]

    def test_r7_daily_probe_sources_unchanged(self, runtime_root):
        from app.custom.czsc.application.service import AnalyzeService as CzscService
        from app.custom.czsc.config import AnalyzeRequest

        svc = CzscService.__new__(CzscService)  # _probe_data 不依赖实例状态
        daily_req = AnalyzeRequest(symbol="600018.SH", freq="日线", start=date(2026, 11, 1), end=date(2026, 11, 30))
        probes = svc._probe_data(daily_req)
        assert set(probes) <= {"local_daily", "index_daily"}  # 日线路径不探 30m 仓
        assert "local_30m" not in probes

    def test_r8_snapshot_probe_layout_and_registration(self, runtime_root):
        from app.custom.czsc.application.snapshot_store import (
            _PROBEABLE_SOURCE_ROOTS,
            partition_probe,
            snapshot_data_probe,
        )

        assert _PROBEABLE_SOURCE_ROOTS["local_30m"] == "kline_30m"
        probed = snapshot_data_probe(
            "local_30m", "30分钟", date(2026, 11, 20), date(2026, 12, 1)
        )
        assert probed is not None
        fp, max_d = probed
        assert max_d == date(2026, 11, 30)
        # 与日线仓同构的指纹探测 (mtime/size) 直接可用
        assert partition_probe(runtime_root, date(2026, 11, 20), date(2026, 12, 1))[0] == fp

        # _probe_data 30分钟分派到 local_30m
        from app.custom.czsc.application.service import AnalyzeService as CzscService
        from app.custom.czsc.config import AnalyzeRequest

        svc = CzscService.__new__(CzscService)
        req = AnalyzeRequest(symbol="600018.SH", freq="30分钟", start=date(2026, 11, 1), end=date(2026, 11, 30))
        probes = svc._probe_data(req)
        assert "local_30m" in probes
