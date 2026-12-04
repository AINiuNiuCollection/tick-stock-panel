# -*- coding: utf-8 -*-
"""czsc 快照库治理测试矩阵 (缓存优化工程 G2, 2026-12-03)。

用户裁定四项 + GC:
    G2-1  zlib 压缩: payload 落盘压缩, load 解压还原 (逐字节等价);
    G2-2  schema v2 bump + 旧库作废重建: v1 库整库改名 .bak 留档,
          新库从零; 损坏库同样作废重建; 当前版本库正常续用不重建;
    G2-3  目录可配置: settings.czsc_snapshot_dir (默认 data_dir/cache);
    G2-4  GC: 同 (symbol, freq) 保留最近 2 条参数变体 (旧回测 end_bucket
          自然清除), 空分组键行清除, 幂等;
    G2-5  service 落快照写入 symbol/freq 分组键 (供 GC)。
"""
from __future__ import annotations

import pickle
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from app.custom.czsc.application.snapshot_store import (
    SCHEMA_VERSION,
    SnapshotStore,
)


def _make_legacy_v1_db(path: Path) -> None:
    """构造 v1 时代旧库 (无 symbol/freq 列, 未压缩 payload, schema_version=1)。"""
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE snapshots (
            key TEXT PRIMARY KEY,
            schema_version INTEGER NOT NULL,
            data_fingerprint TEXT NOT NULL,
            n_bars INTEGER,
            last_bar_dt TEXT,
            updated_at REAL NOT NULL,
            payload BLOB NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO snapshots VALUES ('k1', 1, 'fp1', 10, '2024-01-04', 1.0, ?)",
        (pickle.dumps({"legacy": True}),),
    )
    conn.commit()
    conn.close()


def _set_updated_at(store: SnapshotStore, key: str, ts: float) -> None:
    with store._lock:
        store._conn.execute("UPDATE snapshots SET updated_at = ? WHERE key = ?", (ts, key))
        store._conn.commit()


# ---------- G2-1 压缩 ----------

class TestCompression:
    def test_payload_compressed_and_roundtrip(self, tmp_path):
        assert SCHEMA_VERSION == 2
        store = SnapshotStore(tmp_path / "s.db")
        payload = {"symbol": "AAA.SZ", "bars": list(range(1000))}
        store.save("k1", "fp1", payload, symbol="AAA.SZ", freq="日线")

        # 落盘的是 zlib 压缩 blob (非裸 pickle)
        import zlib

        conn = sqlite3.connect(str(tmp_path / "s.db"))
        raw = conn.execute("SELECT payload FROM snapshots WHERE key='k1'").fetchone()[0]
        conn.close()
        assert raw != pickle.dumps(payload)  # 非裸 pickle 字节
        assert pickle.loads(zlib.decompress(raw)) == payload
        # 高冗余 payload 压缩生效
        store.save("k2", "fp2", {"blob": "A" * 100_000}, symbol="AAA.SZ", freq="日线")
        conn = sqlite3.connect(str(tmp_path / "s.db"))
        raw2 = conn.execute("SELECT payload FROM snapshots WHERE key='k2'").fetchone()[0]
        conn.close()
        assert len(raw2) < 100_000

        # load 解压还原, 逐字节等价
        assert store.load("k1", "fp1") == payload

    def test_corrupt_compressed_payload_is_miss(self, tmp_path):
        store = SnapshotStore(tmp_path / "s.db")
        store.save("k1", "fp1", {"a": 1}, symbol="AAA.SZ", freq="日线")
        conn = sqlite3.connect(str(tmp_path / "s.db"))
        conn.execute("UPDATE snapshots SET payload = x'00FF' WHERE key='k1'")
        conn.commit()
        conn.close()
        assert store.load("k1", "fp1") is None


# ---------- G2-2 schema v2 + 作废重建 ----------

class TestLegacyRebuild:
    def test_v1_db_archived_and_rebuilt(self, tmp_path):
        db = tmp_path / "s.db"
        _make_legacy_v1_db(db)
        store = SnapshotStore(db)
        # 旧库整库改名 .bak 留档 (数据仍在, 不迁移)
        bak = tmp_path / "s.db.bak"
        assert bak.exists()
        old = sqlite3.connect(str(bak))
        assert old.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 1
        old.close()
        # 新库从零, 可正常读写
        assert store.count() == 0
        store.save("k1", "fp1", {"a": 1}, symbol="AAA.SZ", freq="日线")
        assert store.load("k1", "fp1") == {"a": 1}

    def test_corrupt_db_archived_and_rebuilt(self, tmp_path):
        db = tmp_path / "s.db"
        db.write_bytes(b"this is not a sqlite database at all")
        store = SnapshotStore(db)
        assert (tmp_path / "s.db.bak").exists()
        assert store.count() == 0
        store.save("k1", "fp1", {"a": 1}, symbol="AAA.SZ", freq="日线")
        assert store.load("k1", "fp1") == {"a": 1}

    def test_current_version_db_reused_not_rebuilt(self, tmp_path):
        db = tmp_path / "s.db"
        store = SnapshotStore(db)
        store.save("k1", "fp1", {"a": 1}, symbol="AAA.SZ", freq="日线")
        store.close()
        reopened = SnapshotStore(db)
        assert not (tmp_path / "s.db.bak").exists()  # 同版本正常续用
        assert reopened.load("k1", "fp1") == {"a": 1}

    def test_empty_shell_db_reused(self, tmp_path):
        # 只有表结构没有行的库文件: 直接复用 (重建只针对含旧版本行的库)
        db = tmp_path / "s.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE other (x INT)")
        conn.commit()
        conn.close()
        SnapshotStore(db)
        assert not (tmp_path / "s.db.bak").exists()


# ---------- G2-3 目录可配置 ----------

class TestSnapshotDir:
    def test_default_under_data_dir_cache(self, tmp_path, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        monkeypatch.setattr(settings, "czsc_snapshot_dir", None)
        store = SnapshotStore()
        assert store._path == tmp_path / "cache" / "czsc_snapshots.db"

    def test_configurable_dir(self, tmp_path, monkeypatch):
        from app.config import settings

        d = tmp_path / "snapdir"
        monkeypatch.setattr(settings, "czsc_snapshot_dir", d)
        store = SnapshotStore()
        assert store._path == d / "czsc_snapshots.db"
        assert (d / "czsc_snapshots.db").exists()
        store.save("k1", "fp1", {"a": 1}, symbol="AAA.SZ", freq="日线")
        assert store.load("k1", "fp1") == {"a": 1}

    def test_explicit_db_path_takes_precedence(self, tmp_path, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "czsc_snapshot_dir", tmp_path / "snapdir")
        store = SnapshotStore(tmp_path / "explicit.db")
        assert store._path == tmp_path / "explicit.db"


# ---------- G2-4 GC ----------

class TestGc:
    def test_keeps_recent_two_per_group(self, tmp_path):
        store = SnapshotStore(tmp_path / "s.db")
        # 同 (symbol, freq) 5 个参数变体, updated_at 递增 (k4 最新)
        for i in range(5):
            store.save(f"k{i}", f"fp{i}", {"i": i}, symbol="AAA.SZ", freq="日线")
            _set_updated_at(store, f"k{i}", 1000.0 + i)
        # 其他分组不受牵连
        store.save("w1", "fpw", {"w": 1}, symbol="AAA.SZ", freq="周线")
        store.save("b1", "fpb", {"b": 1}, symbol="BBB.SZ", freq="日线")

        removed = store.gc()
        assert removed == 3
        assert store.count() == 4
        # 保留组内最近 2 条: k4 (最新), k3
        assert store.load("k4", "fp4") == {"i": 4}
        assert store.load("k3", "fp3") == {"i": 3}
        # 旧参数变体/旧回测 end_bucket 键被清
        for i in range(3):
            assert store.load(f"k{i}", f"fp{i}") is None
        assert store.load("w1", "fpw") == {"w": 1}
        assert store.load("b1", "fpb") == {"b": 1}

    def test_idempotent_and_vacuum_no_raise(self, tmp_path):
        store = SnapshotStore(tmp_path / "s.db")
        for i in range(5):
            store.save(f"k{i}", f"fp{i}", {"blob": "A" * 50_000}, symbol="AAA.SZ", freq="日线")
            _set_updated_at(store, f"k{i}", 1000.0 + i)
        assert store.gc() == 3
        assert store.gc() == 0  # 幂等 (VACUUM 已在首轮执行, 二轮无死数据)
        assert store.count() == 2

    def test_cleans_null_group_rows(self, tmp_path):
        store = SnapshotStore(tmp_path / "s.db")
        store.save("legacy", "fpl", {"a": 1})  # 无 symbol/freq (防御路径)
        store.save("normal", "fpn", {"b": 2}, symbol="AAA.SZ", freq="日线")
        removed = store.gc()
        assert removed == 1
        assert store.load("legacy", "fpl") is None
        assert store.load("normal", "fpn") == {"b": 2}


# ---------- G2-5 service 落盘分组键 ----------

class TestServiceSaveGroupKeys:
    @pytest.fixture
    def service_env(self, tmp_path, monkeypatch):
        from app.config import settings
        import app.custom.czsc.application.snapshot_store as ss_mod
        from app.custom.czsc.application.service import AnalyzeService
        from app.custom.czsc.application.cache import AnalysisCache

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        root = tmp_path / "kline_daily_enriched"
        for d in ("2024-01-02", "2024-01-03", "2024-01-04"):
            part = root / f"date={d}" / "part.parquet"
            part.parent.mkdir(parents=True)
            part.write_bytes(b"fake")
        store = SnapshotStore(tmp_path / "snap.db")
        monkeypatch.setattr(ss_mod, "_STORE", store)

        class _NoFetchChain:
            def fetch(self, *a, **k):
                raise AssertionError("不应触发 fetch")

        svc = AnalyzeService(_NoFetchChain(), None, AnalysisCache(maxsize=8))
        return {"store": store, "service": svc}

    def test_save_records_symbol_freq(self, service_env):
        from app.custom.czsc.config import AnalyzeRequest

        req = AnalyzeRequest(
            symbol="AAA.SZ", freq="日线", end=date(2024, 1, 4)
        ).with_defaults()
        probe_pre = service_env["service"]._probe_data(req)
        assert "local_daily" in probe_pre
        service_env["service"]._save_snapshot(
            req, {"source": "local_daily", "bars": [], "symbol": "AAA.SZ"}, probe_pre
        )
        row = service_env["store"]._conn.execute(
            "SELECT symbol, freq FROM snapshots"
        ).fetchone()
        assert row == ("AAA.SZ", "日线")
