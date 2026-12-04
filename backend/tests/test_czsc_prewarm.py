# -*- coding: utf-8 -*-
"""czsc 17:01 预热任务测试 — 数据驱动水位跳过 + 全量落快照语义。"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest


@pytest.fixture
def prewarm_env(tmp_path, monkeypatch):
    """伪数据根 + 临时快照库 + 替身 service。"""
    from app.config import settings
    import app.custom.czsc.application.snapshot_store as ss_mod
    from app.custom.czsc.application.snapshot_store import SnapshotStore

    monkeypatch.setattr(settings, "data_dir", tmp_path)

    root = tmp_path / "kline_daily_enriched" / "date=2024-01-04"
    root.mkdir(parents=True)
    # 最新分区必须是可读 parquet (符号池来源), 只含 symbol 列即可
    pl.DataFrame({"symbol": ["AAA.SZ", "BBB.SZ", "CCC.SZ"]}).write_parquet(
        root / "part.parquet"
    )
    older = tmp_path / "kline_daily_enriched" / "date=2024-01-03"
    older.mkdir()
    (older / "part.parquet").write_bytes(b"fake")

    store = SnapshotStore(tmp_path / "snap.db")
    monkeypatch.setattr(ss_mod, "_STORE", store)

    import app.custom.czsc.application.service as service_mod

    analyzed: list[tuple[str, str]] = []

    class _FakeService:
        def analyze(self, request):
            analyzed.append((request.symbol, request.freq))
            return {"symbol": request.symbol}

    monkeypatch.setattr(service_mod, "get_default_service", lambda: _FakeService())
    return {"tmp_path": tmp_path, "store": store, "analyzed": analyzed}


def test_prewarm_full_run_sets_watermark(prewarm_env):
    from app.custom.czsc.application.prewarm import run_prewarm

    result = run_prewarm()
    assert result["ok"] == 3 and result["fail"] == 0
    assert result["partition"] == "2024-01-04"
    # 全市场逐票逐频级 (日/周/月) 走 analyze, 一份水位覆盖三频级
    assert len(prewarm_env["analyzed"]) == 9
    assert set(prewarm_env["analyzed"]) == {
        (sym, freq)
        for sym in ("AAA.SZ", "BBB.SZ", "CCC.SZ")
        for freq in ("日线", "周线", "月线")
    }
    assert prewarm_env["store"].get_prewarm_watermark() == "2024-01-04"


def test_prewarm_skips_when_watermark_unchanged(prewarm_env):
    """周末/节假日/当日已预热: 分区未变 → 整体跳过, 零计算。"""
    from app.custom.czsc.application.prewarm import run_prewarm

    run_prewarm()
    prewarm_env["analyzed"].clear()
    result = run_prewarm()
    assert result["skipped"] is True
    assert result["reason"] == "watermark_unchanged"
    assert prewarm_env["analyzed"] == []


def test_prewarm_limit_slices_symbol_pool(prewarm_env):
    from app.custom.czsc.application.prewarm import run_prewarm

    result = run_prewarm(limit=2)
    assert result["ok"] == 2
    # limit 切的是 symbol 池: 2 票 × 3 频级 = 6 次 analyze
    assert len(prewarm_env["analyzed"]) == 6
    assert {sym for sym, _freq in prewarm_env["analyzed"]} == {"AAA.SZ", "BBB.SZ"}


def test_prewarm_skips_without_partitions(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from app.custom.czsc.application.prewarm import run_prewarm

    result = run_prewarm()
    assert result["skipped"] is True
    assert result["reason"] == "no_partitions"
