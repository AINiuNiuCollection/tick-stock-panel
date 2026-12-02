"""chanlun-pro 股票 30 分钟K → 自有分区同步核心 (手动脚本与 17:00 前调度任务共用)。

调用方:
    - scripts/sync_chanlun_30m.py        手动 CLI (打印统计)
    - app/jobs/daily_pipeline.py         交易日 16:55 自动调度 (logger 记录)

三层架构/单位契约/合并语义详见 docs/chanlun_csv_source_design_2026-12-02.md:
    运行时源 Local30mKlineSource 只读自有分区 data/kline_30m/, 对 chanlun-pro
    零依赖; 按 (symbol, dt) upsert, 上游缩水绝不删除已同步数据; 股票 30m
    的 vol 已是股、amount 已是元, 原样透传零换算 (严禁套用日线 ×100)。
"""
from __future__ import annotations

import logging
from pathlib import Path

import polars as pl

from app.config import settings

from .local_30m import parse_stock_symbol

logger = logging.getLogger(__name__)

_OUTPUT_COLUMNS = ["symbol", "dt", "open", "high", "low", "close", "vol", "amount"]


def load_upstream_frames(upstream_dir: Path) -> list[tuple[str, pl.DataFrame]]:
    """扫描上游 *_30m.csv → [(symbol 本工程格式, DataFrame)]; 非股票文件跳过。

    上游文件名形如 SH_600018_30m.csv (前缀格式), parse_stock_symbol
    同时接受本工程 "600018.SH" 格式 — 指数 (SH_000001) / ETF / 北交所
    因前缀族不一致被自然拒绝。
    """
    frames: list[tuple[str, pl.DataFrame]] = []
    for csv_path in sorted(upstream_dir.glob("*_30m.csv")):
        stem = csv_path.name[: -len("_30m.csv")]
        parsed = parse_stock_symbol(stem)
        if parsed is None:
            logger.info("skip non-stock file: %s", csv_path.name)
            continue
        code, ex = parsed
        symbol = f"{code}.{ex}"
        df = pl.read_csv(csv_path)
        # 冗余列 (year/month/day/hour/minute/up_count/down_count/date)
        # 刻意剥离, 分区只保留运行时契约列
        df = (
            df.with_columns(
                pl.col("datetime")
                .str.strptime(pl.Datetime, format="%Y-%m-%d %H:%M")
                .alias("dt")
            )
            .with_columns(pl.lit(symbol).alias("symbol"))
            .select(_OUTPUT_COLUMNS)
        )
        frames.append((symbol, df))
    return frames


def _merge_partition(part: Path, new_rows: pl.DataFrame) -> tuple[bool, int]:
    """分区级 (symbol, dt) upsert; 返回 (是否有变化, 合并后行数)。

    keep="last" → new_rows 中重复键覆盖旧值 (上游修正历史数据生效);
    上游缺键绝不删除旧值 (防御上游 15 天清理缩水)。
    """
    if part.exists():
        old = pl.read_parquet(part)
        merged = pl.concat([old, new_rows]).unique(
            subset=["symbol", "dt"], keep="last", maintain_order=True
        )
    else:
        merged = new_rows.unique(subset=["symbol", "dt"], keep="last")
    merged = merged.sort(["symbol", "dt"])
    if part.exists() and merged.equals(old):
        return False, merged.height
    tmp = part.with_suffix(".parquet.tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    merged.write_parquet(tmp)
    tmp.replace(part)
    return True, merged.height


def sync(upstream_dir: Path, root: Path) -> dict[str, int | str]:
    """全量扫描上游并逐日分区合并; 返回统计 dict。"""
    frames = load_upstream_frames(upstream_dir)
    if not frames:
        logger.info("no stock 30m CSV found upstream; nothing to do")
        return {"symbols": 0, "partitions": 0, "changed": 0, "rows": 0, "root": str(root)}

    # 逐日分区合并: 同一交易日的所有 symbol 行写入同一 part.parquet
    per_day: dict[str, list[pl.DataFrame]] = {}
    for _, df in frames:
        df = df.with_columns(pl.col("dt").dt.date().alias("_day"))
        for (day,), day_df in df.group_by("_day", maintain_order=True):
            per_day.setdefault(str(day), []).append(day_df.drop("_day"))

    changed_days = 0
    total_rows = 0
    for day, dfs in sorted(per_day.items()):
        new_rows = pl.concat(dfs)
        part = root / f"date={day}" / "part.parquet"
        changed, n = _merge_partition(part, new_rows)
        changed_days += int(changed)
        total_rows += n
    stats = {
        "symbols": len(frames),
        "partitions": len(per_day),
        "changed": changed_days,
        "rows": total_rows,
        "root": str(root),
    }
    logger.info(
        "chanlun 30m sync: %(symbols)d symbols, %(partitions)d partitions "
        "(%(changed)d changed), %(rows)d rows total in %(root)s",
        stats,
    )
    return stats


def run_scheduled_sync() -> dict[str, int | str]:
    """调度/CLI 统一入口: 读 settings, 未配置或目录不存在时静默跳过。

    返回 dict 恒含 "status": ok | skipped。
    """
    upstream = settings.chanlun_klines_dir
    if upstream is None:
        logger.info("CHANLUN_KLINES_DIR not set; skip 30m sync")
        return {"status": "skipped", "reason": "not_configured"}
    upstream = Path(upstream)
    if not upstream.exists():
        logger.warning("chanlun klines dir not found: %s; skip 30m sync", upstream)
        return {"status": "skipped", "reason": "dir_missing"}
    root = Path(settings.data_dir) / "kline_30m"
    stats = sync(upstream, root)
    stats["status"] = "ok"
    return stats
