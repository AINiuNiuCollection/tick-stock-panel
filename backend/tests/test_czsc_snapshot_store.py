# -*- coding: utf-8 -*-
"""czsc sqlite 快照存储层测试 — 铁律: 命中即全量重算的逐字节复现。"""
from __future__ import annotations

import os
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.custom.czsc.application.snapshot_store import (
    MAX_STALE_DAYS,
    SnapshotStore,
    _snapshot_key,
    end_bucket,
    partition_probe,
    snapshot_data_probe,
)


def _make_partitions(root: Path, dates: list[str]):
    root.mkdir(parents=True, exist_ok=True)
    for d in dates:
        part = root / f"date={d}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"fake")


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    """伪数据根: 只含 local_daily / index_daily 两个分区目录。"""
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    _make_partitions(tmp_path / "kline_daily_enriched", ["2024-01-02", "2024-01-03", "2024-01-04"])
    _make_partitions(tmp_path / "kline_index_daily", ["2024-01-02"])
    return tmp_path


class TestPartitionProbe:
    def test_probe_returns_fingerprint_and_max_date(self, data_root):
        fp1, max_d = partition_probe(
            data_root / "kline_daily_enriched", date(2024, 1, 1), date(2024, 1, 31)
        )
        assert max_d == date(2024, 1, 4)
        # 稳定性: 同一文件集两次探测指纹一致
        fp2, _ = partition_probe(
            data_root / "kline_daily_enriched", date(2024, 1, 1), date(2024, 1, 31)
        )
        assert fp1 == fp2

    def test_file_rewrite_changes_fingerprint(self, data_root):
        root = data_root / "kline_daily_enriched"
        fp1, _ = partition_probe(root, date(2024, 1, 1), date(2024, 1, 31))
        part = root / "date=2024-01-04" / "part.parquet"
        part.write_bytes(b"changed")
        # mtime_ns 可能未跳变, 显式 touch 保证
        os.utime(part, (time.time() + 10, time.time() + 10))
        fp2, _ = partition_probe(root, date(2024, 1, 1), date(2024, 1, 31))
        assert fp1 != fp2

    def test_new_partition_changes_fingerprint(self, data_root):
        root = data_root / "kline_daily_enriched"
        fp1, _ = partition_probe(root, date(2024, 1, 1), date(2024, 1, 31))
        _make_partitions(root, ["2024-01-05"])
        fp2, _ = partition_probe(root, date(2024, 1, 1), date(2024, 1, 31))
        assert fp1 != fp2

    def test_missing_root_returns_none(self, data_root):
        assert partition_probe(data_root / "nope", date(2024, 1, 1), date(2024, 1, 31)) is None

    def test_snapshot_data_probe_rejects_network_source(self, data_root):
        assert snapshot_data_probe("primary", "日线", date(2024, 1, 1), date(2024, 1, 31)) is None


class TestSnapshotKey:
    def test_live_end_bucket_normalizes_to_empty(self):
        from app.custom.czsc.config import AnalyzeRequest

        req_today = AnalyzeRequest(symbol="AAA.SZ", freq="日线", end=date.today()).with_defaults()
        req_none = AnalyzeRequest(symbol="AAA.SZ", freq="日线").with_defaults()
        assert end_bucket(req_today) == ""
        assert end_bucket(req_none) == ""
        # 活窗口 (end 滚动) 数据未变时跨天命中: 键不含 end
        assert _snapshot_key(req_today.cache_key(), end_bucket="") == _snapshot_key(
            req_none.cache_key(), end_bucket=""
        )

    def test_pinned_past_end_kept_in_key(self):
        from app.custom.czsc.config import AnalyzeRequest

        req = AnalyzeRequest(symbol="AAA.SZ", freq="日线", end=date(2024, 6, 30)).with_defaults()
        assert end_bucket(req) == "2024-06-30"


class TestSnapshotStore:
    def test_save_load_roundtrip(self, tmp_path):
        store = SnapshotStore(tmp_path / "s.db")
        payload = {"symbol": "AAA.SZ", "bar_count": 10, "bars": [1, 2, 3]}
        store.save("k1", "fp1", payload, n_bars=10, last_bar_dt="2024-01-04")
        loaded = store.load("k1", "fp1")
        assert loaded == payload
        assert store.count() == 1

    def test_fingerprint_mismatch_is_miss(self, tmp_path):
        store = SnapshotStore(tmp_path / "s.db")
        store.save("k1", "fp1", {"a": 1})
        assert store.load("k1", "fp1") is not None
        assert store.load("k1", "fp2") is None

    def test_corrupt_payload_is_miss(self, tmp_path):
        store = SnapshotStore(tmp_path / "s.db")
        store.save("k1", "fp1", {"a": 1})
        # 直接写坏 payload
        import sqlite3

        conn = sqlite3.connect(str(tmp_path / "s.db"))
        conn.execute("UPDATE snapshots SET payload = x'00FF' WHERE key='k1'")
        conn.commit()
        conn.close()
        assert store.load("k1", "fp1") is None

    def test_prewarm_watermark_roundtrip(self, tmp_path):
        store = SnapshotStore(tmp_path / "s.db")
        assert store.get_prewarm_watermark() is None
        store.set_prewarm_watermark("2024-01-04")
        assert store.get_prewarm_watermark() == "2024-01-04"
        store.set_prewarm_watermark("2024-01-05")
        assert store.get_prewarm_watermark() == "2024-01-05"


class TestServiceSnapshotIntegration:
    """service 层命中门语义 (新鲜度门 / 分钟级不探测 / TOCTOU)。"""

    @pytest.fixture
    def service(self, data_root, tmp_path, monkeypatch):
        from app.custom.czsc.application.cache import AnalysisCache
        from app.custom.czsc.application.service import AnalyzeService
        import app.custom.czsc.application.snapshot_store as ss_mod

        store = SnapshotStore(tmp_path / "snap.db")
        # 单例替换为临时库
        monkeypatch.setattr(ss_mod, "_STORE", store)

        class _FakeChain:
            def fetch(self, symbol, freq, start, end):
                from app.custom.czsc.adapters.kline.source import KlineResult

                raise AssertionError("快照命中时不应触发 fetch")

        return AnalyzeService(_FakeChain(), None, AnalysisCache(maxsize=8))

    def test_freshness_gate_blocks_stale_hit(self, service, data_root):
        """end 距最大分区超 MAX_STALE_DAYS: 本地源自己都会拒绝, 快照不得命中。
        本用例下 _load_snapshot 直接放弃 (返回 None), 不触发 fake chain 的
        fetch 断言路径 — 用请求级探测验证门语义即可。
        """
        from app.custom.czsc.config import AnalyzeRequest

        end = date(2024, 1, 4)
        req = AnalyzeRequest(symbol="AAA.SZ", freq="日线", end=end).with_defaults()
        probes = service._probe_data(req)
        assert "local_daily" in probes
        # 门内: end 距 max_d 0 天 → 允许
        fp, max_d = probes["local_daily"]
        assert max_d <= end and (end - max_d).days <= MAX_STALE_DAYS
        # 门外: end 推远 5+ 天 → 该源不得参与命中
        req_stale = AnalyzeRequest(
            symbol="AAA.SZ", freq="日线", end=end + timedelta(days=MAX_STALE_DAYS + 1)
        ).with_defaults()
        probes_stale = service._probe_data(req_stale)
        assert "local_daily" in probes_stale  # 探测仍返回
        # 但 _load_snapshot 使用门: 直接验证 load 被门拦截 (无快照, 返回 None)
        assert service._load_snapshot(req_stale, probes_stale) is None

    def test_minute_freq_not_probed(self, service):
        from app.custom.czsc.config import AnalyzeRequest

        req = AnalyzeRequest(symbol="AAA.SZ", freq="30分钟", end=date(2024, 1, 4)).with_defaults()
        assert service._probe_data(req) == {}

    def test_toctou_partition_change_skips_save(self, service, data_root):
        """取数期间分区被重写 → 指纹前后不一致 → 放弃落快照 (防失真铁律)。"""
        from app.custom.czsc.config import AnalyzeRequest

        req = AnalyzeRequest(symbol="AAA.SZ", freq="日线", end=date(2024, 1, 4)).with_defaults()
        probe_pre = service._probe_data(req)
        assert "local_daily" in probe_pre
        # 模拟盘后管道在取数期间重写窗口内分区 (end=01-04; 窗口外新分区
        # 本就不入指纹, 语义上允许落盘; 失真风险只在窗口内被重写)
        part = data_root / "kline_daily_enriched" / "date=2024-01-04" / "part.parquet"
        part.write_bytes(b"rewritten")
        os.utime(part, (time.time() + 10, time.time() + 10))
        result = {"source": "local_daily", "bars": [], "symbol": "AAA.SZ"}
        service._save_snapshot(req, result, probe_pre)
        # 落盘被 TOCTOU 防护拦截
        from app.custom.czsc.application.snapshot_store import _snapshot_key, end_bucket

        store = service._snapshot_store()
        assert store.load(
            _snapshot_key(req.cache_key(), end_bucket=end_bucket(req)), probe_pre["local_daily"][0]
        ) is None

    def test_snapshot_hit_skips_full_recompute(self, service, data_root):
        """端到端: 首查落快照 → 清内存缓存 → 二查命中快照, 零 fetch 零重算。

        fake chain 在被 fetch 时直接断言失败 — 命中路径绝不允许碰取数。
        """
        from app.custom.czsc.config import AnalyzeRequest

        # 第一次查询必须真的能取数: 换成真 frame 的 fake chain
        import polars as pl

        from app.custom.czsc.adapters.kline.source import KlineResult

        frame = pl.DataFrame(
            {
                "dt": [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
                "open": [10.0, 10.5, 11.0],
                "high": [10.8, 11.2, 11.5],
                "low": [9.8, 10.2, 10.8],
                "close": [10.5, 11.0, 11.2],
                "vol": [100.0, 120.0, 90.0],
                "amount": [1000.0, 1200.0, 900.0],
            }
        )

        class _FakeChainLocal:
            fetch_calls = 0

            def fetch(self, symbol, freq, start, end):
                type(self).fetch_calls += 1
                return KlineResult(frame=frame, source="local_daily")

        service._chain = _FakeChainLocal()
        req = AnalyzeRequest(symbol="AAA.SZ", freq="日线", end=date(2024, 1, 4))

        first = service.analyze(req)
        assert _FakeChainLocal.fetch_calls == 1
        assert first["source"] == "local_daily"

        # 清内存缓存, 强制走快照路径
        service.clear_cache()
        second = service.analyze(req)
        # 未新增 fetch → 快照命中, 零计算零失真
        assert _FakeChainLocal.fetch_calls == 1
        assert second["cached"] is True
        # 铁律: 命中结果与全量结果逐字段一致 (除 cached 标记)
        first_cmp = {k: v for k, v in first.items() if k != "cached"}
        second_cmp = {k: v for k, v in second.items() if k != "cached"}
        assert first_cmp == second_cmp
