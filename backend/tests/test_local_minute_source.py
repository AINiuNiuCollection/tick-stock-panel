# -*- coding: utf-8 -*-
"""local_minute 分钟级本地仓测试矩阵 (缓存优化工程 G1, 2026-12-03)。

矩阵 (docs 缓存优化设计文档 G1 节):
    S1  命中契约: 基础列/排序/无 symbol;
    S2  freq 门 (仅分钟级, 各频级独立目录) + symbol 门 (无后缀拒绝);
    S3  覆盖门: 本地最早一根距 start 超 30 天 → None (primary 全窗口重拉自愈);
    S4  同日新鲜度门: latest.date() < end → None (让位 primary 增量补尾部);
    S5  persist upsert: 幂等 (unique(symbol,dt))、修正覆盖、他标的影响隔离;
    S6  primary 增量合并: fetch_start 收紧到本地最新、增量为空返回本地、
        本地已含 end 当日零请求、无本地无增量 → None;
    S7  除权水位: invalidate 推水位 → 读路径全过滤; persist 以
        min(旧水位, fetched_from) 收缩 → 重拉区间重新生效;
    S8  链注册顺序 + 快照频级根探测 + _probe_data 分派 + 快照同日门;
    S9  10 年保留窗口: 超期分区 persist 时删除。
"""
from __future__ import annotations

from datetime import date, datetime

import polars as pl
import pytest

from app.custom.czsc.adapters.kline.local_minute import (
    RETENTION_DAYS,
    LocalMinuteKlineSource,
    _prune_old_partitions,
    invalidate_minute_symbols,
    load_for_merge,
    minute_root,
    persist_minute_bars,
    stale_before,
    strip_symbol,
)

SYM = "600018.SH"
FREQ = "15分钟"

_BASE_COLS = ["dt", "open", "high", "low", "close", "vol", "amount"]


# ---------- 构造工具 ----------

def _mk_frame(specs: list[tuple[str, str, float, float]], symbol: str | None = None) -> pl.DataFrame:
    """specs = [(day, "HH:MM", open, close)]; 基础列 df, 可选附 symbol 列。"""
    rows = []
    for day, hm, o, c in specs:
        rows.append(
            {
                "dt": f"{day} {hm}:00",
                "open": o,
                "high": max(o, c) + 0.01,
                "low": min(o, c) - 0.01,
                "close": c,
                "vol": 1000.0,
                "amount": o * 1000.0,
            }
        )
    df = pl.DataFrame(rows).with_columns(pl.col("dt").str.to_datetime())
    if symbol is not None:
        df = df.with_columns(pl.lit(symbol).alias("symbol"))
        df = df.select(["symbol"] + _BASE_COLS)
    return df


def _seed(minute_env, freq: str, df: pl.DataFrame) -> None:
    """按 dt 日期写分区 (df 需含 symbol 列)。"""
    root = minute_root(freq)
    for day in df["dt"].dt.date().unique().sort().to_list():
        sub = df.filter(pl.col("dt").dt.date() == pl.lit(day))
        part = root / f"date={day}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        sub.write_parquet(part)


def _read_part(minute_env, freq: str, day: str) -> pl.DataFrame:
    return pl.read_parquet(minute_env / "kline_minute_czsc" / freq / f"date={day}" / "part.parquet")


@pytest.fixture
def minute_env(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def seeded(minute_env):
    """两个交易日 × 单标的 15分钟 仓 (2026-11-27 ~ 11-28)。"""
    _seed(
        minute_env,
        FREQ,
        _mk_frame(
            [
                ("2026-11-27", "10:00", 5.80, 5.85),
                ("2026-11-27", "15:00", 5.85, 5.88),
                ("2026-11-28", "10:00", 5.90, 5.92),
            ],
            symbol=SYM,
        ),
    )
    return minute_env


# ---------- S1 命中契约 ----------

class TestSourceGates:
    def test_s1_hit_contract(self, seeded):
        src = LocalMinuteKlineSource()
        df = src.fetch(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 28))
        assert df is not None
        assert df.columns == _BASE_COLS
        assert "symbol" not in df.columns
        assert df["dt"].is_sorted()
        assert df.height == 3

    def test_s2_freq_and_symbol_gates(self, seeded):
        src = LocalMinuteKlineSource()
        # freq 门: 日线/周线/月线不在分钟级频级集合
        for freq in ("日线", "周线", "月线"):
            assert src.fetch(SYM, freq, date(2026, 11, 20), date(2026, 11, 28)) is None
        # 频级目录隔离: 仓只有 15分钟, 30分钟 目录为空 → None
        assert src.fetch(SYM, "30分钟", date(2026, 11, 20), date(2026, 11, 28)) is None
        # symbol 门: 无后缀精确 symbol 不入仓 (吸取 local 源静默落空教训)
        for sym in ("600018", "600809", ""):
            assert src.fetch(sym, FREQ, date(2026, 11, 20), date(2026, 11, 28)) is None

    def test_s3_coverage_gate(self, seeded):
        src = LocalMinuteKlineSource()
        # 本地最早 2026-11-27, start=2026-10-01 → 最早 > start+30 天 → None
        assert src.fetch(SYM, FREQ, date(2026, 10, 1), date(2026, 11, 28)) is None
        # start=2026-11-01 → 最早 ≤ start+30 天 → 通过
        assert src.fetch(SYM, FREQ, date(2026, 11, 1), date(2026, 11, 28)) is not None

    def test_s4_same_day_freshness_gate(self, seeded):
        src = LocalMinuteKlineSource()
        # 本地最大 2026-11-28 < end=2026-11-30 → 同日门不满足 → None
        # (比 local_daily/local_30m 的 4 天门更严: 分钟级 end=今天是盘中
        #  时间敏感视图, 缺 end 当日数据必须走网络补尾部)
        assert src.fetch(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 30)) is None
        # end=本地最大当日 → 命中
        assert src.fetch(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 28)) is not None

    def test_empty_env_returns_none(self, minute_env):
        src = LocalMinuteKlineSource()
        assert src.fetch(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 28)) is None


# ---------- S5 persist upsert ----------

class TestPersist:
    def test_s5_idempotent_correction_and_symbol_isolation(self, minute_env):
        bars = _mk_frame(
            [
                ("2026-11-30", "10:00", 5.80, 5.85),
                ("2026-11-30", "10:05", 5.85, 5.90),
                ("2026-11-30", "10:10", 5.90, 5.95),
            ]
        )
        persist_minute_bars(SYM, FREQ, bars, fetched_from=date(2026, 11, 30))
        part = _read_part(minute_env, FREQ, "2026-11-30")
        assert part.height == 3
        assert part["symbol"].unique().to_list() == [SYM]

        # 幂等: 重落同一批 → unique(symbol, dt) 不新增
        persist_minute_bars(SYM, FREQ, bars, fetched_from=date(2026, 11, 30))
        assert _read_part(minute_env, FREQ, "2026-11-30").height == 3

        # 修正覆盖: 上游修正第一根 close
        corrected = _mk_frame([("2026-11-30", "10:00", 5.80, 5.86)])
        persist_minute_bars(SYM, FREQ, corrected, fetched_from=date(2026, 11, 30))
        part = _read_part(minute_env, FREQ, "2026-11-30")
        assert part.height == 3  # 覆盖不新增重复键
        row = part.filter(pl.col("dt").dt.time() == pl.time(10, 0))
        assert row["close"].to_list() == [5.86]

        # 他标的影响隔离: 另一标的落同日分区, 再回写本标的不丢他标的行
        other = _mk_frame([("2026-11-30", "10:00", 10.0, 10.1)])
        persist_minute_bars("000001.SZ", FREQ, other, fetched_from=date(2026, 11, 30))
        persist_minute_bars(SYM, FREQ, corrected, fetched_from=date(2026, 11, 30))
        part = _read_part(minute_env, FREQ, "2026-11-30")
        assert sorted(part["symbol"].unique().to_list()) == ["000001.SZ", SYM]
        assert part.height == 4

    def test_persist_rejects_bad_inputs(self, minute_env):
        assert persist_minute_bars("600018", FREQ, _mk_frame([("2026-11-30", "10:00", 1.0, 1.0)]), fetched_from=date(2026, 11, 30)) == 0
        assert persist_minute_bars(SYM, "日线", _mk_frame([("2026-11-30", "10:00", 1.0, 1.0)]), fetched_from=date(2026, 11, 30)) == 0
        assert persist_minute_bars(SYM, FREQ, pl.DataFrame(), fetched_from=date(2026, 11, 30)) == 0


# ---------- S6 primary 增量合并 ----------

def _call_persistent(src, fake_minute, *, start, end):
    """直接调 _fetch_minute_persistent, 网络层替换为 fake (记录实参)。"""
    calls: list[tuple[datetime, datetime]] = []

    def _fake(symbol, s_dt, e_dt, provider_freq, preferences, custom_sources, get_builtin):
        calls.append((s_dt, e_dt))
        return fake_minute

    src._fetch_minute = _fake
    result = src._fetch_minute_persistent(
        SYM,
        FREQ,
        start,
        end,
        datetime.combine(start, datetime.min.time()),
        datetime.combine(end, datetime.max.time().replace(microsecond=0)),
        "15m",
        None,
        None,
        None,
    )
    return result, calls


class TestPrimaryPersistent:
    def test_s6a_increment_merge_and_persist(self, seeded):
        from app.custom.czsc.adapters.kline.primary import PrimaryKlineSource

        # 增量: 修正 11-28 10:00 (重复键以增量为准) + 新增 11-30 尾部
        inc = _mk_frame(
            [
                ("2026-11-28", "10:00", 5.90, 5.91),
                ("2026-11-30", "15:00", 5.95, 6.00),
            ]
        )
        src = PrimaryKlineSource()
        result, calls = _call_persistent(src, inc, start=date(2026, 11, 20), end=date(2026, 11, 30))

        # 历史零请求: 网络起点收紧到本地最新时刻
        assert len(calls) == 1
        assert calls[0][0] == datetime(2026, 11, 28, 10, 0)
        # 合并: 本地 2 根 (11-27×2) + 增量 2 根, 11-28 重复键取增量修正值
        assert result is not None
        assert result.columns == _BASE_COLS
        assert result.height == 4
        assert result["dt"].is_sorted()
        dup = result.filter(pl.col("dt") == pl.lit(datetime(2026, 11, 28, 10, 0)))
        assert dup["close"].to_list() == [5.91]
        # 增量已落盘: 11-30 分区存在且含尾部 bar; 11-28 分区被修正
        part_30 = _read_part(seeded, FREQ, "2026-11-30")
        assert part_30.height == 1
        part_28 = _read_part(seeded, FREQ, "2026-11-28")
        assert part_28.filter(pl.col("dt") == pl.lit(datetime(2026, 11, 28, 10, 0)))["close"].to_list() == [5.91]

    def test_s6b_local_covers_end_zero_request(self, seeded):
        from app.custom.czsc.adapters.kline.primary import PrimaryKlineSource

        src = PrimaryKlineSource()
        # 本地已含 end=2026-11-28 当日分区 → 零网络请求直接返回本地
        result, calls = _call_persistent(src, pl.DataFrame(), start=date(2026, 11, 20), end=date(2026, 11, 28))
        assert calls == []
        assert result is not None
        assert result.height == 3

    def test_s6c_empty_increment_returns_local(self, seeded):
        from app.custom.czsc.adapters.kline.primary import PrimaryKlineSource

        src = PrimaryKlineSource()
        # 本地缺 11-30 → 请求增量; 休市/非交易日增量为空 → 返回本地
        result, calls = _call_persistent(src, pl.DataFrame(), start=date(2026, 11, 20), end=date(2026, 11, 30))
        assert len(calls) == 1
        assert result is not None
        assert result.height == 3

    def test_s6d_no_local_no_increment_none(self, minute_env):
        from app.custom.czsc.adapters.kline.primary import PrimaryKlineSource

        src = PrimaryKlineSource()
        result, calls = _call_persistent(src, pl.DataFrame(), start=date(2026, 11, 20), end=date(2026, 11, 30))
        assert calls == [(
            datetime(2026, 11, 20, 0, 0),
            datetime(2026, 11, 30, 23, 59, 59),
        )]
        assert result is None


# ---------- S7 除权水位 ----------

class TestStaleBeforeWatermark:
    def test_s7_invalidate_then_shrink(self, minute_env):
        # 1) 正常落盘两日数据
        persist_minute_bars(
            SYM,
            FREQ,
            _mk_frame([("2026-11-27", "10:00", 5.80, 5.85), ("2026-11-28", "10:00", 5.90, 5.92)]),
            fetched_from=date(2026, 11, 27),
        )
        assert load_for_merge(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 28)) is not None

        # 2) 除权失效: 水位推到今天 → 全部现存行即刻不可用
        assert invalidate_minute_symbols([SYM, "600018", SYM]) == 1  # 去重+无后缀过滤
        assert stale_before(SYM) == date.today()
        assert load_for_merge(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 28)) is None
        assert LocalMinuteKlineSource().fetch(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 28)) is None

        # 3) primary 全窗口重拉后 persist: min(旧水位, fetched_from) 收缩
        #    → 重拉区间 [2026-11-27, ...] 自动重新生效
        persist_minute_bars(
            SYM,
            FREQ,
            _mk_frame([("2026-11-27", "10:00", 3.80, 3.85), ("2026-11-28", "10:00", 3.90, 3.92)]),
            fetched_from=date(2026, 11, 27),
        )
        assert stale_before(SYM) == date(2026, 11, 27)
        merged = load_for_merge(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 28))
        assert merged is not None
        df, latest = merged
        assert df["close"].to_list() == [3.85, 3.92]  # 新 qfq 值生效
        assert latest == datetime(2026, 11, 28, 10, 0)

    def test_watermark_keeps_unfetched_history_filtered(self, minute_env):
        # 远期历史未重拉: 水位只收缩到本次拉取起点, 更早分区行保持过滤
        persist_minute_bars(
            SYM,
            FREQ,
            _mk_frame([("2026-11-05", "10:00", 5.80, 5.85)]),
            fetched_from=date(2026, 11, 5),
        )
        invalidate_minute_symbols([SYM])
        # 只重拉近端 (fetched_from=2026-11-27), 远期 11-05 不在拉取区间
        persist_minute_bars(
            SYM,
            FREQ,
            _mk_frame([("2026-11-27", "10:00", 3.80, 3.85)]),
            fetched_from=date(2026, 11, 27),
        )
        assert stale_before(SYM) == date(2026, 11, 27)
        # 旧分区仍在盘上 (O(1) 失效不触碰分区), 但读路径一律过滤
        assert (minute_env / "kline_minute_czsc" / FREQ / "date=2026-11-05").exists()
        # 读 [11-01, 11-28]: 11-05 行 < 水位 → 过滤, 仅剩 11-27
        df, _ = load_for_merge(SYM, FREQ, date(2026, 11, 1), date(2026, 11, 28))
        assert df["dt"].dt.date().to_list() == [date(2026, 11, 27)]


# ---------- S8 链注册 + 快照探测 + 分派 ----------

class TestChainAndSnapshot:
    def test_s8a_chain_registration_order(self):
        from app.custom.czsc.adapters.kline.chain import build_default_chain

        names = [s.name for s in build_default_chain()._sources]
        assert names == [
            "index_daily", "local_daily", "local_30m", "local_minute", "primary", "eastmoney",
        ]

    def test_s8b_chain_fetch_hits_local_minute(self, seeded):
        from app.custom.czsc.adapters.kline.chain import KlineSourceChain

        chain = KlineSourceChain([LocalMinuteKlineSource()])
        result = chain.fetch(SYM, FREQ, date(2026, 11, 20), date(2026, 11, 28))
        assert result.source == "local_minute"
        assert not result.frame.is_empty()

    def test_s8c_snapshot_freq_scoped_probe(self, seeded):
        from app.custom.czsc.application.snapshot_store import (
            _FREQ_SCOPED_SOURCE_ROOTS,
            partition_probe,
            snapshot_data_probe,
        )

        assert _FREQ_SCOPED_SOURCE_ROOTS["local_minute"] == "kline_minute_czsc"
        probed = snapshot_data_probe("local_minute", FREQ, date(2026, 11, 20), date(2026, 11, 28))
        assert probed is not None
        fp, max_d = probed
        assert max_d == date(2026, 11, 28)
        # 与 kline_30m 同构的 hive 布局 → partition_probe 直接可用
        assert partition_probe(minute_root(FREQ), date(2026, 11, 20), date(2026, 11, 28))[0] == fp
        # 其他频级目录隔离 → 指纹互不相同
        assert snapshot_data_probe("local_minute", "5分钟", date(2026, 11, 20), date(2026, 11, 28)) is None

    def test_s8d_probe_data_dispatch(self, seeded):
        from app.custom.czsc.application.service import AnalyzeService as CzscService
        from app.custom.czsc.config import AnalyzeRequest

        svc = CzscService.__new__(CzscService)
        # 15分钟 → 仅 local_minute
        req15 = AnalyzeRequest(symbol=SYM, freq="15分钟", start=date(2026, 11, 1), end=date(2026, 11, 28))
        probes = svc._probe_data(req15)
        assert set(probes) == {"local_minute"}
        # 30分钟 → local_30m (未同步, 探不到) + local_minute (同步 30分钟分区后可探)
        _seed(seeded, "30分钟", _mk_frame([("2026-11-28", "10:00", 5.90, 5.92)], symbol=SYM))
        req30 = AnalyzeRequest(symbol=SYM, freq="30分钟", start=date(2026, 11, 1), end=date(2026, 11, 28))
        probes = svc._probe_data(req30)
        assert set(probes) == {"local_minute"}
        # 日线路径不探分钟仓
        req_d = AnalyzeRequest(symbol=SYM, freq="日线", start=date(2026, 11, 1), end=date(2026, 11, 28))
        assert "local_minute" not in svc._probe_data(req_d)

    def test_s8e_snapshot_same_day_gate(self, seeded):
        from app.custom.czsc.application.service import AnalyzeService as CzscService
        from app.custom.czsc.config import AnalyzeRequest

        svc = CzscService.__new__(CzscService)
        req = AnalyzeRequest(symbol=SYM, freq="15分钟", start=date(2026, 11, 1), end=date(2026, 11, 30))
        # max_d=11-28 < end=11-30 → 同日门不满足 → 快照不得命中
        # (与 LocalMinuteKlineSource.fetch 同一道门, 零失真铁律)
        assert svc._load_snapshot(req, {"local_minute": ("fp-stale", date(2026, 11, 28))}) is None
        # max_d=end 当日: 门通过 (无已存快照 → 仍 None, 但不因门拦截)
        assert svc._load_snapshot(req, {"local_minute": ("fp-fresh", date(2026, 11, 30))}) is None


# ---------- S9 10 年保留窗口 ----------

class TestRetention:
    def test_s9_prune_old_partitions(self, minute_env):
        root = minute_root(FREQ)
        for day in ("2015-06-01", "2026-11-30"):
            part = root / f"date={day}" / "part.parquet"
            part.parent.mkdir(parents=True, exist_ok=True)
            _mk_frame([(day, "10:00", 1.0, 1.0)], symbol=SYM).write_parquet(part)
        assert RETENTION_DAYS == 3650  # 用户裁定: 起码 10 年
        removed = _prune_old_partitions(root)
        assert removed == 1
        assert not (root / "date=2015-06-01").exists()
        assert (root / "date=2026-11-30" / "part.parquet").exists()
