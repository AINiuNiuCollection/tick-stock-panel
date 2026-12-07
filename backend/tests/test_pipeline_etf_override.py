"""ETF 修复分支响应 override_start_date 单测 (2026-12-07 潜伏 bug 修复)。

bug: daily_pipeline Step 2.3 的 ETF 起点只从本地 kline_etf_enriched 最新日期
推导 (指数分支响应 override_start_date, ETF 分支不响应) → 修复任务带着
override_start_date 进来时, ETF 日K 起点仍是本地最新日, 坏日分区永远补不上。
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

from app.market_time import CN_TZ
from app.tickflow.capabilities import Cap
from app.tickflow.repository import DataStore, KlineRepository


def test_etf_branch_respects_override_start_date(tmp_path, monkeypatch):
    from app.config import settings as app_settings
    from app.jobs import daily_pipeline
    from app.services import index_sync, instrument_sync, kline_sync, preferences

    # 本地 ETF enriched 最新只到 2026-11-10 → 不修 bug 时 etf_start=11-10
    etf_part = tmp_path / "kline_etf_enriched" / "date=2026-11-10"
    etf_part.mkdir(parents=True)

    # 网络函数离线化
    monkeypatch.setattr(instrument_sync, "sync_instruments", lambda data_dir: 0)
    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", lambda *a, **k: 0)
    monkeypatch.setattr(preferences, "get_adj_factor_provider", lambda: "tickflow")
    monkeypatch.setattr(preferences, "get_minute_sync_enabled", lambda: False)
    monkeypatch.setattr(preferences, "get_pipeline_pull_index", lambda: False)
    monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: True)
    monkeypatch.setattr(index_sync, "sync_etf_instruments", lambda *a, **k: 0)

    etf_calls: list[dict] = []

    def _fake_etf_daily(repo, capset, count=None, start_date=None, end_date=None,
                        symbols_override=None, on_chunk_done=None):
        etf_calls.append({
            "start": start_date.date() if hasattr(start_date, "date") else start_date,
        })
        return 0

    monkeypatch.setattr(index_sync, "sync_and_persist_etf_daily", _fake_etf_daily)
    # run_pipeline() 不传 data_dir 时读 settings.data_dir — 同步指到 tmp
    monkeypatch.setattr(app_settings, "data_dir", tmp_path)

    repo = KlineRepository(DataStore(tmp_path))
    capset = SimpleNamespace(has=lambda key: key == Cap.KLINE_DAILY_BATCH)

    daily_pipeline.run_now(repo, capset, override_start_date=date(2026, 12, 4))  # type: ignore[arg-type]

    # 修复起点必须透传给 ETF 日K同步, 而非本地最新日期 (2026-11-10)
    assert etf_calls, "ETF 日K同步未被调用"
    assert etf_calls[0]["start"] == date(2026, 12, 4)


def test_etf_branch_without_override_uses_local_latest(tmp_path, monkeypatch):
    """无 override (常规盘后管道) 时起点仍取本地 ETF 最新日, 行为不回归。"""
    from app.config import settings as app_settings
    from app.jobs import daily_pipeline
    from app.services import index_sync, instrument_sync, kline_sync, preferences

    local_latest = date(2026, 11, 10)
    etf_part = tmp_path / "kline_etf_enriched" / f"date={local_latest.isoformat()}"
    etf_part.mkdir(parents=True)

    monkeypatch.setattr(instrument_sync, "sync_instruments", lambda data_dir: 0)
    monkeypatch.setattr(kline_sync, "sync_and_persist_daily_batch", lambda *a, **k: 0)
    monkeypatch.setattr(preferences, "get_adj_factor_provider", lambda: "tickflow")
    monkeypatch.setattr(preferences, "get_minute_sync_enabled", lambda: False)
    monkeypatch.setattr(preferences, "get_pipeline_pull_index", lambda: False)
    monkeypatch.setattr(preferences, "get_pipeline_pull_etf", lambda: True)
    monkeypatch.setattr(index_sync, "sync_etf_instruments", lambda *a, **k: 0)

    etf_calls: list[dict] = []

    def _fake_etf_daily(repo, capset, count=None, start_date=None, end_date=None,
                        symbols_override=None, on_chunk_done=None):
        etf_calls.append({
            "start": start_date.date() if hasattr(start_date, "date") else start_date,
        })
        return 0

    monkeypatch.setattr(index_sync, "sync_and_persist_etf_daily", _fake_etf_daily)
    monkeypatch.setattr(app_settings, "data_dir", tmp_path)

    repo = KlineRepository(DataStore(tmp_path))
    capset = SimpleNamespace(has=lambda key: key == Cap.KLINE_DAILY_BATCH)

    daily_pipeline.run_now(repo, capset)  # type: ignore[arg-type]

    assert etf_calls and etf_calls[0]["start"] == local_latest
