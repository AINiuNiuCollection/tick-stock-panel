"""取数链 — 按顺序尝试数据源, 首个非空结果胜出。

线程安全 TTL 结果缓存: 扫描/次级别验证会对同一 (symbol, freq, start, end)
重复取数, 网络源 (TickFlow/baostock 免费档) 间歇失败时单次可达数十秒,
缓存让重复请求毫秒级命中。
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from datetime import date

from .eastmoney import EastmoneyKlineSource
from .index_daily import IndexDailyKlineSource
from .local_30m import Local30mKlineSource
from .local_daily import LocalDailyKlineSource
from .local_minute import LocalMinuteKlineSource
from .primary import PrimaryKlineSource
from .source import KlineResult, KlineSource, empty_kline

logger = logging.getLogger(__name__)

_CACHE_TTL_S = 600.0       # 10 分钟
_CACHE_MAXSIZE = 4096      # 覆盖 300 只 × 多级别扫描


class KlineSourceChain:
    def __init__(self, sources: list[KlineSource], *, cache_ttl_s: float = _CACHE_TTL_S) -> None:
        self._sources = list(sources)
        self._cache: OrderedDict[tuple[object, ...], tuple[float, KlineResult]] = OrderedDict()
        self._cache_ttl = cache_ttl_s
        self._cache_lock = threading.Lock()

    def fetch(self, symbol: str, freq: str, start: date, end: date) -> KlineResult:
        key = (symbol, freq, start, end)
        now = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit is not None:
                ts, result = hit
                if now - ts <= self._cache_ttl:
                    self._cache.move_to_end(key)
                    return result
                self._cache.pop(key, None)

        for source in self._sources:
            try:
                frame = source.fetch(symbol, freq, start, end)
            except Exception as exc:
                logger.warning("kline source %s failed: %s", source.name, exc)
                continue
            if frame is not None and not frame.is_empty():
                result = KlineResult(frame=frame, source=source.name)
                with self._cache_lock:
                    self._cache[key] = (time.monotonic(), result)
                    self._cache.move_to_end(key)
                    while len(self._cache) > _CACHE_MAXSIZE:
                        self._cache.popitem(last=False)
                return result
        return KlineResult(frame=empty_kline(), source="empty")


def build_default_chain() -> KlineSourceChain:
    # index_daily 首位: 白名单指数精确匹配, 其余 symbol 一律返回 None,
    # 对个股零影响; 命中时毫秒级读本地 36 年指数全历史。
    # local_daily 优先: 全市场日K本地持久副本, 毫秒级且零网络依赖;
    # 数据过旧/缺失时自然落到 primary (TickFlow/自定义源) 与 eastmoney 兜底。
    # local_30m: 仅 30分钟 × 股票, 读自有分区 data/kline_30m (由
    # scripts/sync_chanlun_30m.py 从 chanlun-pro 缓存同步), 毫秒级零网络;
    # 未同步/数据过旧/其余 freq 一律 None, 落到 primary/eastmoney。
    # local_minute: 分钟级 (5/15/30/60) 本地仓 data/kline_minute_czsc (G1),
    # 覆盖门 + 同日新鲜度门, 命中零网络; 30分钟 在 local_30m 之后兜自有仓
    # 缺口, 未命中落到 primary (本地历史 + 网络增量合并后落盘)。
    return KlineSourceChain(
        [
            IndexDailyKlineSource(),
            LocalDailyKlineSource(),
            Local30mKlineSource(),
            LocalMinuteKlineSource(),
            PrimaryKlineSource(),
            EastmoneyKlineSource(),
        ]
    )
