# -*- coding: utf-8 -*-
"""czsc 全市场日线级预热 (日/周/月线) — 交易日 17:01 定时全量计算并落 sqlite 快照。

定位 (与 snapshot_store 配套):
    盘后管道 (15:35) 落盘新分区 → 分区指纹全变 → 全部快照失效。
    17:01 预热线程逐票走 **完整 analyze 全量路径** (fetch + run_czsc + 落快照),
    之后用户查询命中快照, 免 fetch 免计算 (冷 1.0s → 命中 ~0ms)。

    "增量" 语义 (铁律: 计算结果绝不失真):
        - 数据未变 (指纹匹配) → 快照零算命中, 字节即全量结果;
        - 数据已变 (指纹失配) → 整条全量重算, 无任何增量拼装路径。
        本任务自身即全量计算, 不存在近似/差量合成。

数据驱动跳过 (无需交易日历):
    预热水位 = 快照库记录的"已按最大分区日期预热过"标记。水位 == 当前
    最大分区日期 → 数据未更新 (周末/节假日/管道未跑), 直接跳过;
    服务重启后重复触发也天然幂等 (快照命中免算, 二次预热 ≈ 纯 load)。

服务接线与线上查询一致 (防失真关键):
    预热必须用 get_default_service() — sublevel/nest/extension 注入与
    单股分析页完全相同。B2/S2 的 sublevel_verified 标注依赖服务接线,
    若用 scan 接线 (sublevel=None) 预热, 快照命中会给线上查询返回与
    全量重算不同的 sublevel_verified, 违反铁律。
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

from app.config import settings

from ..config import AnalyzeRequest, DAILY_ANALYSIS_ANCHOR
from .snapshot_store import get_snapshot_store, partition_probe

logger = logging.getLogger(__name__)

PREWARM_WORKERS = 4
PREWARM_PROGRESS_STEP = 200

# 预热日线级三频 (G3): 日/周/月线同源自 kline_daily_enriched 分区指纹
# (周/月线由日线重采样, 无独立分区), 一份水位覆盖三频级, 用户查询周/月
# 线时同样快照免算; 30 分钟虽有本地分区 (kline_30m) 可指纹探测, 但预热
# 符号池来自日K最新分区, 且收益集中在日线级查询, 暂不纳入。
PREWARM_FREQS = ("日线", "周线", "月线")


def _latest_symbols(max_partition_dir: str) -> list[str]:
    """最新分区的全市场 symbol 列 — 预热符号池。"""
    import polars as pl

    part = (
        settings.data_dir / "kline_daily_enriched" / max_partition_dir / "part.parquet"
    )
    df = pl.read_parquet(part, columns=["symbol"])
    return sorted(df["symbol"].unique().to_list())


def run_prewarm(
    on_progress: Callable[..., None] | None = None,
    *,
    workers: int = PREWARM_WORKERS,
    limit: int | None = None,
) -> dict[str, Any]:
    """全市场日线级 (日/周/月) 预热: 逐票逐频级 analyze 全量路径落快照; 无新分区则跳过。

    limit: 测试/演练用, 只预热前 N 只。
    """
    import datetime as _dt

    emit = on_progress or (lambda *a, **k: None)
    store = get_snapshot_store()
    if store is None:
        logger.info("czsc prewarm skipped: snapshot store unavailable")
        return {"skipped": True, "reason": "store_unavailable"}

    today = _dt.date.today()
    probed = partition_probe(
        settings.data_dir / "kline_daily_enriched", DAILY_ANALYSIS_ANCHOR, today
    )
    if probed is None:
        logger.info("czsc prewarm skipped: no local daily partitions")
        return {"skipped": True, "reason": "no_partitions"}
    _, max_d = probed
    max_iso = max_d.isoformat()
    max_dir = f"date={max_iso}"

    # 数据驱动水位: 数据未更新 (周末/节假日/管道未跑/今日已预热) 直接跳过
    if store.get_prewarm_watermark() == max_iso:
        logger.info("czsc prewarm skipped: partitions unchanged (watermark=%s)", max_iso)
        return {"skipped": True, "reason": "watermark_unchanged", "watermark": max_iso}

    symbols = _latest_symbols(max_dir)
    if limit is not None:
        symbols = symbols[:limit]
    logger.info("czsc prewarm start: %d symbols, partition=%s", len(symbols), max_iso)
    emit("czsc_prewarm", 0, f"czsc 预热开始, {len(symbols)} 只 [{max_iso}]")

    from .service import get_default_service

    service = get_default_service()
    done = ok = fail = 0

    def _analyze_one(sym: str) -> bool:
        # 逐频级全量分析 (内部: 快照命中则免算, 未命中则全量并落快照);
        # 任一频级抛出即该票失败, 其余票不受影响。
        for freq in PREWARM_FREQS:
            service.analyze(AnalyzeRequest(symbol=sym, freq=freq))
        return True

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_analyze_one, sym): sym for sym in symbols}
        for fut in as_completed(futures):
            done += 1
            try:
                fut.result()
                ok += 1
            except Exception as exc:  # noqa: BLE001 — 单票失败不阻断整体预热
                fail += 1
                logger.warning("czsc prewarm failed for %s: %s", futures[fut], exc)
            if done % PREWARM_PROGRESS_STEP == 0 or done == len(futures):
                emit("czsc_prewarm", int(done * 100 / len(futures)), f"czsc 预热 {done}/{len(futures)}")

    # 水位推进到本次预热依据的最大分区日期; 下次触发若数据未变即整体跳过
    store.set_prewarm_watermark(max_iso)
    # GC (G2): 清理旧参数变体/旧回测 end_bucket 快照 + VACUUM 归还空间;
    # 放在预热后 — 此时本分区需要保留的快照刚写入, updated_at 最新, 不会被清
    gc_removed = store.gc()
    logger.info(
        "czsc prewarm done: ok=%d fail=%d partition=%s gc_removed=%d",
        ok, fail, max_iso, gc_removed,
    )
    emit("done", 100, f"czsc 预热完成, 成功 {ok} 失败 {fail}")
    return {
        "ok": ok, "fail": fail, "symbols": len(symbols),
        "partition": max_iso, "gc_removed": gc_removed,
    }
