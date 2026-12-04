# -*- coding: utf-8 -*-
"""bi_context 笔序列缓存 LRU 治理测试 (缓存优化工程 G4, 2026-12-03)。

背景: _BI_CACHE 原为无上限 dict — 多标的/多参数长会话下 (事件页逐
symbol 全历史笔计算) 只增不减, 属内存泄漏式增长。改为 OrderedDict LRU:
    G4-1  容量上限: 超过 _BI_CACHE_MAX (2048) 条驱逐最旧条目;
    G4-2  命中刷新新近度: 再次命中的条目不会被后续插入驱逐;
    G4-3  None 占位 (降级标记: czsc 未装/笔计算失败) 同受上限治理;
    G4-4  读写包装语义: _cache_get miss 返回 None, _cache_put 覆盖旧值。
"""
from __future__ import annotations

import pytest


@pytest.fixture
def cache():
    """隔离被测模块级缓存: 清空进入, 恢复退出。"""
    from app.custom.market import bi_context

    saved = dict(bi_context._BI_CACHE)
    bi_context._BI_CACHE.clear()
    yield bi_context
    bi_context._BI_CACHE.clear()
    bi_context._BI_CACHE.update(saved)


def test_cache_max_is_2048(cache):
    assert cache._BI_CACHE_MAX == 2048


def test_capacity_evicts_oldest(cache):
    n = cache._BI_CACHE_MAX + 10
    for i in range(n):
        cache._cache_put((f"sym{i}", "2020-01-01", "2026-12-01", 100, 2000, 7), (i,))
    # 容量封顶, 最旧的 10 条被驱逐, 最新条在
    assert len(cache._BI_CACHE) == cache._BI_CACHE_MAX
    assert (f"sym0", "2020-01-01", "2026-12-01", 100, 2000, 7) not in cache._BI_CACHE
    assert (f"sym9", "2020-01-01", "2026-12-01", 100, 2000, 7) not in cache._BI_CACHE
    assert (f"sym10", "2020-01-01", "2026-12-01", 100, 2000, 7) in cache._BI_CACHE
    assert cache._cache_get((f"sym{n - 1}", "2020-01-01", "2026-12-01", 100, 2000, 7)) == (n - 1,)


def test_hit_refreshes_recency(cache):
    for i in range(cache._BI_CACHE_MAX):
        cache._cache_put((i,), (i,))
    # 命中最旧键 → 刷新新近度 (移到尾部)
    assert cache._cache_get((0,)) == (0,)
    # 再插入 1 条 → 驱逐的是"次旧"键 (1,), 键 0 因刚被命中而保留
    cache._cache_put(("new",), ("new",))
    assert (0,) in cache._BI_CACHE
    assert (1,) not in cache._BI_CACHE
    assert len(cache._BI_CACHE) == cache._BI_CACHE_MAX


def test_none_placeholder_governed_by_cap(cache):
    for i in range(cache._BI_CACHE_MAX + 5):
        cache._cache_put((i,), None)
    assert len(cache._BI_CACHE) == cache._BI_CACHE_MAX
    # 最新 None 占位在 (且可区分于 miss: 键存在)
    assert (cache._BI_CACHE_MAX + 4,) in cache._BI_CACHE
    # 最旧 None 占位被驱逐
    assert (0,) not in cache._BI_CACHE


def test_get_put_semantics(cache):
    # miss 返回 None
    assert cache._cache_get(("missing",)) is None
    assert ("missing",) not in cache._BI_CACHE
    # put 后命中; 覆盖旧值生效
    cache._cache_put(("k",), "v1")
    assert cache._cache_get(("k",)) == "v1"
    cache._cache_put(("k",), "v2")
    assert cache._cache_get(("k",)) == "v2"
    assert len(cache._BI_CACHE) == 1
