# -*- coding: utf-8 -*-
"""czsc 分钟级 (5/15/30/60) 本地持久仓 — 读 primary 落盘的 kline_minute_czsc 分区。

背景 (缓存优化工程 G1, 2026-12-03):
    分钟级分析窗口 = end - (365 + WARMUP) 天 (config.with_defaults), 修复前每次
    分析都全量网络拉一年分钟K, 仅 chain 进程内 TTL 600s 缓存, 重启即失; 且
    网络源不可指纹探测 → 分钟分析结果永不落 sqlite 快照。

本模块落地 "可重复使用的数据本地缓存, 后续只更新新增的数据":
    - 存储: data/kline_minute_czsc/{freq}/date=YYYY-MM-DD/part.parquet
      (hive 布局与 kline_30m 同构, 快照层 partition_probe 可直接指纹探测);
    - 写侧: primary 分钟网络拉取成功后 upsert 落盘 (persist_minute_bars),
      幂等合并 unique(symbol, dt), 失败降级为 "仅返回不落盘";
    - 增量: local 覆盖充分时 primary 只从本地最新时刻起拉增量再合并,
      历史部分零请求 (见 primary._fetch_minute_persistent);
    - 读侧 (LocalMinuteKlineSource): 覆盖门 + 同日新鲜度门, 任一不满足
      返回 None 让位 primary 增量补拉。

新鲜度门 = 同日门 (latest.date() >= end), 刻意比 local_daily/local_30m 的
4 天门更严: 分钟级 "end=今天" 的分析是盘中时间敏感视图, 本地缺今天数据时
必须走网络补尾部, 否则快照命中会给出与全量重算不同的结果 (零失真铁律)。
非交易日 (end=周末/节假日) 由 primary 的 "增量为空 → 返回本地" 分支兜底。

除权失效 (qfq 分钟数据在除权后整体失真, 方案a):
    .stale_before.json = {symbol: "YYYY-MM-DD"} 水位 — 该标的 dt < 水位的
    分区行视为已失效, 读路径一律过滤; 管道 sync_adj_factor 的
    affected_symbols 联动把水位推到当天 (invalidate_minute_symbols);
    之后 primary 全窗口重拉, persist 以 min(旧水位, 本次拉取起点) 收缩水位
    — 重拉区间自动重新生效, 未重拉的远期历史保持过滤 (正确性优先)。

保留窗口: 10 年 (RETENTION_DAYS=3650, 用户裁定), 超期分区在 persist 时删除。
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.config import settings
from app.parquet import scan_parquet_compat
from app.tickflow.repository import replace_with_retry

logger = logging.getLogger(__name__)

# 分钟级频级 (与 czsc config.MINUTE_FREQS 一致; 避免绕圈 import 在此独立声明)
MINUTE_FREQS: tuple[str, ...] = ("5分钟", "15分钟", "30分钟", "60分钟")

# 分区根: data/kline_minute_czsc/{freq}/date=.../part.parquet
_ROOT_DIRNAME = "kline_minute_czsc"

# 带后缀精确 symbol 才入仓 (吸取 local 源无后缀静默落空教训);
# 指数/ETF/股票不区分族 — 全部按完整 symbol 键存取
_SYMBOL_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")

_PARTITION_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")

# 覆盖门: 本地最早一根距请求 start 超过该天数 → 视为历史不足, 让位 primary
# 全窗口重拉 (防止仅几天数据的残仓给出严重缺历史的分析)
_COVERAGE_GRACE_DAYS = 30

# 保留窗口 (自然日): 超期分区在 persist 时删除
RETENTION_DAYS = 3650

_BASE_COLS = ["dt", "open", "high", "low", "close", "vol", "amount"]

# 写锁: 读-改-写 upsert 防并发竞争 (请求线程 + 预热线程)
_WRITE_LOCK = threading.Lock()


def minute_root(freq: str) -> Path:
    return Path(settings.data_dir) / _ROOT_DIRNAME / freq


def _stale_before_path() -> Path:
    return Path(settings.data_dir) / _ROOT_DIRNAME / ".stale_before.json"


def _load_stale_before() -> dict[str, str]:
    path = _stale_before_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001 — 损坏按无水位 (数据可信) 处理
        logger.warning("stale_before json corrupt (treat as empty): %s", exc)
        return {}


def _save_stale_before(data: dict[str, str]) -> None:
    path = _stale_before_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    replace_with_retry(tmp, path)


def stale_before(symbol: str) -> date | None:
    """该标的的失效水位; dt < 水位的分区行视为除权前旧 qfq, 不可用。"""
    val = _load_stale_before().get(symbol)
    if not val:
        return None
    try:
        return date.fromisoformat(val)
    except ValueError:
        return None


def invalidate_minute_symbols(symbols: list[str]) -> int:
    """除权失效联动: 把水位推到今天 (该标的全部现存分钟行即刻不可用)。

    供管道 Step 1.5 (个股 adj_factor) 与 ETF adj 同步后调用; O(1) 只写水位
    文件, 不触碰分区。返回本次新增失效的标的数。
    """
    cleaned = [s for s in {s for s in symbols or [] if _SYMBOL_RE.match(s or "")}]
    if not cleaned:
        return 0
    today = date.today().isoformat()
    with _WRITE_LOCK:
        data = _load_stale_before()
        added = sum(1 for s in cleaned if data.get(s) != today)
        data.update({s: today for s in cleaned})
        _save_stale_before(data)
    if added:
        logger.info("分钟缓存除权失效: %d 只标的水位推至 %s (样例: %s)",
                    added, today, cleaned[:5])
    return added


def _read_symbol_partitions(symbol: str, freq: str, start: date, end: date) -> pl.DataFrame:
    """读 [start, end] 分区中该 symbol 的行 (含 stale_before 过滤); 空返回空 df。"""
    root = minute_root(freq)
    if not root.exists():
        return pl.DataFrame()
    files: list[Path] = []
    for entry in sorted(root.iterdir()):
        m = _PARTITION_RE.match(entry.name)
        if not m:
            continue
        d = date.fromisoformat(m.group(1))
        if start <= d <= end:
            part = entry / "part.parquet"
            if part.exists():
                files.append(part)
    if not files:
        return pl.DataFrame()

    # 分区可能混存缺列/多列 schema, 用兼容扫描避免跨分区冲突
    df = scan_parquet_compat(files).collect()
    if df.is_empty() or "symbol" not in df.columns:
        return pl.DataFrame()
    df = df.filter(pl.col("symbol") == symbol)
    watermark = stale_before(symbol)
    if watermark is not None and not df.is_empty():
        df = df.filter(pl.col("dt") >= pl.lit(watermark))
    return df.sort("dt")


def load_for_merge(
    symbol: str, freq: str, start: date, end: date
) -> tuple[pl.DataFrame, object] | None:
    """供 primary 增量合并: 返回 (本地全历史 df[含 symbol], 本地最新时刻)。

    仅做覆盖门 (earliest ≤ start + 30 天); 不做新鲜度门 — primary 正是为补
    尾部增量而来。覆盖不足/无数据/水位过滤后为空 → None (调用方全窗口拉取)。
    """
    if freq not in MINUTE_FREQS or not _SYMBOL_RE.match(symbol or ""):
        return None
    df = _read_symbol_partitions(symbol, freq, start, end)
    if df.is_empty():
        return None
    earliest = df["dt"].min().date()
    if earliest > start + timedelta(days=_COVERAGE_GRACE_DAYS):
        return None
    return df, df["dt"].max()


def persist_minute_bars(
    symbol: str,
    freq: str,
    df: pl.DataFrame,
    *,
    fetched_from: date,
) -> int:
    """primary 网络结果落盘: 按 dt 日期分区 upsert, unique(symbol, dt) 幂等。

    - df 为无 symbol 列的标准 schema (dt/open/high/low/close/vol/amount);
    - fetched_from: 本次网络拉取起点 — 若该标的处于除权失效水位, 以
      min(旧水位, fetched_from) 收缩水位 (重拉区间重新生效);
    - 附带 10 年保留窗口清理; 任何失败上抛由调用方降级 (仅返回不落盘)。
    """
    if freq not in MINUTE_FREQS or not _SYMBOL_RE.match(symbol or ""):
        return 0
    if df is None or df.is_empty():
        return 0
    keep = [c for c in _BASE_COLS if c in df.columns]
    df = (
        df.select(keep)
        .filter(pl.col("dt").is_not_null())
        .with_columns(pl.lit(symbol).alias("symbol"))
        .with_columns(pl.col("dt").dt.date().alias("_trade_date"))
    )
    if df.is_empty():
        return 0

    root = minute_root(freq)
    written = 0
    with _WRITE_LOCK:
        for day_df in df.partition_by("_trade_date"):
            trade_date = day_df["_trade_date"][0]
            out = root / f"date={trade_date}" / "part.parquet"
            out.parent.mkdir(parents=True, exist_ok=True)
            if out.exists():
                existing = pl.read_parquet(out)
                if "dt" in existing.columns:
                    existing = existing.filter(pl.col("dt").is_not_null())
                new_rows = day_df.drop("_trade_date")
                # 只合并本标的行, 其他标的行原样保留 (避免全分区 unique 写放大)
                same = existing.filter(pl.col("symbol") == symbol)
                other = existing.filter(pl.col("symbol") != symbol)
                merged = pl.concat([same, new_rows], how="diagonal_relaxed").unique(
                    subset=["symbol", "dt"], keep="last",
                )
                day_df = pl.concat([other, merged], how="diagonal_relaxed")
            else:
                day_df = day_df.drop("_trade_date")
            day_df = day_df.sort("symbol", "dt")
            tmp = out.with_suffix(".parquet.tmp")
            day_df.write_parquet(tmp)
            replace_with_retry(tmp, out)
            written += day_df.height

        # 除权水位收缩: 本次拉取区间 [fetched_from, ...] 的行已全部为新 qfq
        data = _load_stale_before()
        old = data.get(symbol)
        if old is not None:
            new_watermark = min(date.fromisoformat(old), fetched_from)
            if new_watermark != date.fromisoformat(old):
                data[symbol] = new_watermark.isoformat()
                _save_stale_before(data)

        _prune_old_partitions(root)
    return written


def _prune_old_partitions(root: Path, *, retention_days: int = RETENTION_DAYS) -> int:
    """删除超过保留窗口的 date 分区 (10 年滚动); 返回删除数。"""
    if not root.exists():
        return 0
    cutoff = date.today() - timedelta(days=retention_days)
    removed = 0
    for entry in root.iterdir():
        m = _PARTITION_RE.match(entry.name)
        if not m:
            continue
        if date.fromisoformat(m.group(1)) < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


def strip_symbol(df: pl.DataFrame) -> pl.DataFrame:
    """合并结果 → czsc 源契约 (无 symbol 列, 基础列按 dt 排序)。"""
    keep = [c for c in _BASE_COLS if c in df.columns]
    return df.select(keep).sort("dt")


class LocalMinuteKlineSource:
    """链上分钟级本地仓只读源 — 覆盖门 + 同日新鲜度门, 命中零网络。"""

    name = "local_minute"

    def fetch(self, symbol: str, freq: str, start: date, end: date) -> pl.DataFrame | None:
        if freq not in MINUTE_FREQS:
            return None
        if not _SYMBOL_RE.match(symbol or ""):
            return None
        try:
            df = _read_symbol_partitions(symbol, freq, start, end)
            if df.is_empty():
                return None
            earliest = df["dt"].min().date()
            if earliest > start + timedelta(days=_COVERAGE_GRACE_DAYS):
                return None  # 历史覆盖不足 → primary 全窗口重拉自愈
            latest = df["dt"].max().date()
            if latest < end:
                return None  # 缺 end 当日数据 → primary 增量补尾部 (同日门)
            return strip_symbol(df)
        except Exception as exc:  # noqa: BLE001 — 本地读失败静默降级到链下游
            logger.warning("local_minute fetch failed for %s: %s", symbol, exc)
            return None
