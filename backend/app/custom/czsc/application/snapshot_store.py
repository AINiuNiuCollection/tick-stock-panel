"""czsc 分析结果 sqlite 快照存储 — 查询免算 + 17:01 预热的持久层。

设计结论 (2026-12-01 实测定稿):
    冷路径拆解: chain.fetch 567ms + 计算 488ms ≈ 1.0s; 暖 (内存 LRU) 0ms,
    但 maxsize/TTL/重启即失效。CZSC 全量构造 2676 根仅 18ms, 状态级增量
    (pickle dump 33ms + load 31ms) 反而更慢 — **故不做状态级增量**。

铁律 — "计算增量结果绝对不能失真" 的工程落实:
    快照 = 全量计算路径的逐字节 pickle 输出, 不存在任何增量拼装/近似路径。
    命中要求三个指纹同时匹配, 任一不匹配 → 舍弃快照, 整条全量重算:
      1. key: 参数指纹 (symbol/freq/窗口起点/全参数; "活窗口"的 end 滚动
         归一为空桶, 数据未变时跨天命中 — 见 _snapshot_key)
      2. schema_version: 代码结构版本, bump 即全量失效
      3. data_fingerprint: 底层 K 线分区文件 (目录名, mtime_ns, size) 指纹。
         分区文件未被盘后管道重写 → 数据逐字节未变 → 快照即全量结果。
    仅对可指纹探测的本地数据源 (local_daily / index_daily) 开放免 fetch 命中;
    网络源 (primary/eastmoney) 无法廉价证明数据未变, 一律不落快照 (正确性优先)。
"""
from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

# 代码/存储结构版本: schema 变更、算法语义变更时 bump, 旧快照自动全量失效。
SCHEMA_VERSION = 1

_PARTITION_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")

# 与 local_daily/index_daily 的新鲜度门一致 (距 end 超过该天数本地源返回 None,
# 链落到网络源)。快照命中沿用同一道门: 本地源自己都不会返回的数据区间,
# 快照同样不得命中 (铁律: 任何时点快照命中都不得给出与全量重算不同的结果)。
MAX_STALE_DAYS = 4

# 可指纹探测的本地数据源 → 分区根目录 (与 local_daily.py / index_daily.py /
# local_30m.py 一致)。local_30m 分区由 scripts/sync_chanlun_30m.py 写入,
# 同步重写分区 → mtime 变化 → 指纹失配 → 旧快照自动失效, 语义与其余源相同。
_PROBEABLE_SOURCE_ROOTS: dict[str, str] = {
    "local_daily": "kline_daily_enriched",
    "index_daily": "kline_index_daily",
    "local_30m": "kline_30m",
}


def _source_root(source: str) -> Path | None:
    dirname = _PROBEABLE_SOURCE_ROOTS.get(source)
    return Path(settings.data_dir) / dirname if dirname else None


def partition_probe(
    root: Path, start: date, end: date
) -> tuple[str, date] | None:
    """[start, end] 覆盖分区探测 → (指纹, 最大分区日期); 不可探测返回 None。

    指纹 = 各分区 (目录名, mtime_ns, size) 哈希, 仅读目录元数据, 毫秒级。
    管道重写任何相关分区 (新增日分区/回补历史) 均改变 mtime → 指纹失配。
    最大分区日期用于本地源新鲜度门 (见 MAX_STALE_DAYS): 分区按日 hive 布局,
    每分区即该交易日全市场一行, 最大分区日期 == 本地数据最大日期。
    """
    if not root.exists():
        return None
    parts: list[str] = []
    max_d: date | None = None
    try:
        for entry in sorted(root.iterdir()):
            m = _PARTITION_RE.match(entry.name)
            if not m:
                continue
            d = date.fromisoformat(m.group(1))
            if start <= d <= end:
                part = entry / "part.parquet"
                if part.exists():
                    st = part.stat()
                    parts.append(f"{entry.name}:{st.st_mtime_ns}:{st.st_size}")
                    if max_d is None or d > max_d:
                        max_d = d
    except OSError as exc:
        logger.warning("partition fingerprint failed for %s: %s", root, exc)
        return None
    if not parts or max_d is None:
        return None
    return hashlib.sha256("\n".join(parts).encode()).hexdigest(), max_d


# 兼容旧名: 仅取指纹
def partition_fingerprint(root: Path, start: date, end: date) -> str | None:
    probed = partition_probe(root, start, end)
    return probed[0] if probed else None


def snapshot_data_probe(
    source: str, freq: str, start: date, end: date
) -> tuple[str, date] | None:
    """按数据源解析分区根并探测 (指纹, 最大分区日期); 非本地源返回 None。

    日线级 (周/月线由日线重采样) 探 kline_daily_enriched / kline_index_daily;
    30 分钟探自有 kline_30m 分区 (hive 布局与日线仓同构)。频级 → 源的
    分派在调用方 (service._probe_data) 完成。
    """
    if source not in _PROBEABLE_SOURCE_ROOTS:
        return None
    root = _source_root(source)
    if root is None:
        return None
    return partition_probe(root, start, end)


def _snapshot_key(cache_key: tuple[object, ...], *, end_bucket: str) -> str:
    """参数指纹键 (sha256) — 与 AnalyzeRequest.cache_key 同源。

    cache_key 布局:  (symbol, freq, start, end, max_bi_num, min_bi_len,
                      features, symbol_name, ma_periods, divergence, center_unit)
    "活窗口"语义: end 为 None/今天 (随日历滚动的实时视图) 归一为空桶 ""，
    数据指纹才是命中判据 — 数据没变时跨天直接命中昨日快照 (盘后管道
    落盘前, 上午查询零重算); end 固定在过去 (回测) 时用精确日期入键,
    避免不同回测 end 互相覆盖驱逐 (thrash)。
    """
    normalized = cache_key[:3] + (end_bucket,) + cache_key[4:]
    return hashlib.sha256(repr(normalized).encode()).hexdigest()


def end_bucket(req) -> str:
    """end 归一: 活窗口 → ""; 固定过去日期 (回测) → isoformat。"""
    end = req.end
    if end is None or end >= date.today():
        return ""
    return end.isoformat()


class SnapshotStore:
    """sqlite (WAL) 快照存取, 线程安全; 任何存储层异常静默降级为未命中。

    表结构:
        snapshots(key TEXT PK, schema_version INT, data_fingerprint TEXT,
                  n_bars INT, last_bar_dt TEXT, updated_at REAL, payload BLOB)
        prewarm_state(id INT PK CHECK(id=1), last_partition TEXT, updated_at REAL)
    """

    def __init__(self, db_path: Path | str | None = None) -> None:
        path = Path(db_path) if db_path else Path(settings.data_dir) / "cache" / "czsc_snapshots.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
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
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS prewarm_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_partition TEXT,
                updated_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    # ---------- 快照读写 ----------

    def load(self, key: str, data_fingerprint: str) -> dict[str, Any] | None:
        """命中条件三重匹配: key + schema_version + data_fingerprint。"""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT payload FROM snapshots "
                    "WHERE key = ? AND schema_version = ? AND data_fingerprint = ?",
                    (key, SCHEMA_VERSION, data_fingerprint),
                ).fetchone()
        except sqlite3.Error as exc:
            logger.warning("snapshot load failed (treat as miss): %s", exc)
            return None
        if row is None:
            return None
        import pickle

        try:
            return pickle.loads(row[0])  # noqa: S301 — payload 仅本进程写入
        except Exception as exc:  # noqa: BLE001 — 损坏快照按未命中处理
            logger.warning("snapshot payload corrupt (treat as miss): %s", exc)
            return None

    def save(
        self,
        key: str,
        data_fingerprint: str,
        payload: dict[str, Any],
        *,
        n_bars: int | None = None,
        last_bar_dt: str | None = None,
    ) -> None:
        import pickle

        try:
            blob = pickle.dumps(payload)
        except Exception as exc:  # noqa: BLE001 — 不可序列化则放弃持久化
            logger.warning("snapshot payload not picklable, skip save: %s", exc)
            return
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO snapshots
                        (key, schema_version, data_fingerprint, n_bars, last_bar_dt, updated_at, payload)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        schema_version = excluded.schema_version,
                        data_fingerprint = excluded.data_fingerprint,
                        n_bars = excluded.n_bars,
                        last_bar_dt = excluded.last_bar_dt,
                        updated_at = excluded.updated_at,
                        payload = excluded.payload
                    """,
                    (key, SCHEMA_VERSION, data_fingerprint, n_bars, last_bar_dt, time.time(), blob),
                )
                self._conn.commit()
        except sqlite3.Error as exc:
            logger.warning("snapshot save failed (ignore): %s", exc)

    def delete(self, key: str) -> None:
        try:
            with self._lock:
                self._conn.execute("DELETE FROM snapshots WHERE key = ?", (key,))
                self._conn.commit()
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("snapshot delete failed (ignore): %s", exc)

    def count(self) -> int:
        try:
            with self._lock:
                row = self._conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()
            return int(row[0])
        except sqlite3.Error:
            return 0

    # ---------- 17:01 预热水位 (节假日/周末自动跳过) ----------

    def get_prewarm_watermark(self) -> str | None:
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT last_partition FROM prewarm_state WHERE id = 1"
                ).fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None

    def set_prewarm_watermark(self, last_partition: str) -> None:
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO prewarm_state (id, last_partition, updated_at)
                    VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        last_partition = excluded.last_partition,
                        updated_at = excluded.updated_at
                    """,
                    (last_partition, time.time()),
                )
                self._conn.commit()
        except sqlite3.Error as exc:
            logger.warning("prewarm watermark save failed (ignore): %s", exc)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_STORE: SnapshotStore | None = None
_STORE_LOCK = threading.Lock()


def get_snapshot_store() -> SnapshotStore | None:
    """进程级单例; 构造失败 (目录只读等) 返回 None, 全链自动退化为无快照路径。"""
    global _STORE
    if _STORE is None:
        with _STORE_LOCK:
            if _STORE is None:
                try:
                    _STORE = SnapshotStore()
                except Exception as exc:  # noqa: BLE001 — 存储不可用不阻断分析
                    logger.warning("czsc snapshot store unavailable: %s", exc)
                    return None
    return _STORE
