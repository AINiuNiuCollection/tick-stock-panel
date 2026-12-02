"""历史规律统计引擎 — "同类历史情形 N 次, 之后怎么走, 现在何处"。

复刻参考图 (dapanyanjiu.jpg) 的统计叙事范式: 历史同类时点标记 +
事后分布卡片 + 当前位置 + 一句话结论; 用技术形态事件 (本地指数全历史)
替代原素材的股债交汇 (本地无债券指数, 且价格线交叉尺度敏感、样本仅 6)。

统计有效性铁律 (缺一即自欺):
1. 独立事件聚类 — 同形态在 cluster_gap 个交易日内重复触发只算一次事件
   (事件日 = 首次触发日)。否则单边行情 (如 2018 持续弱势) 会贡献几十个
   重叠样本, 分布实为同一行情。参考图数"六次"而非 200 个重叠日, 同一逻辑。
2. 基准率对照 — 每个条件分布旁放无条件基准 (全样本同窗口分布)。
   条件收益不显著高于基准 = 形态无信息量, 必须如实并列呈现,
   判断留给交易员 (与总览页"零预测性文字"铁律一致)。

形态家族 (参数均可调, 事后窗口统一 T+5/20/60 与政策事件 Tab 同口径):
  extreme_low_volume  极端缩量   5日均额 250 日分位 ≤ threshold (默认 0.10)
  crash_day           单日急跌   日跌幅 ≤ -crash_pct% (默认 3), 可选要求
                                 当日量分位 ≥ 0.90 (区分恐慌抛售与阴跌中继)
  prolonged_weakness  持续弱势   连续 ≥ min_days 日收盘 < MA20 (默认 20)
  new_high_20d        20日新高   收盘创前 20 日收盘新高
  new_low_20d         20日新低   收盘创前 20 日收盘新低
  down_streak         连续下跌   连续 ≥ min_days 日收跌 (默认 5)

纯函数模块: 输入指数日K DataFrame (date/close/amount 升序), 输出 dict。
"""
from __future__ import annotations

from typing import Any

import polars as pl

FWD_WINDOWS = (5, 20, 60)
CLUSTER_GAP_DEFAULT = 5
_PCTILE_WINDOW = 250
_AMT_SMOOTH = 5

PATTERN_DEFS: dict[str, dict[str, Any]] = {
    "extreme_low_volume": {"label": "极端缩量", "params": {"threshold": 0.10}},
    "crash_day": {
        "label": "单日急跌",
        "params": {"crash_pct": 3.0, "require_volume_spike": False},
    },
    "prolonged_weakness": {"label": "持续弱势", "params": {"min_days": 20}},
    "new_high_20d": {"label": "20日新高", "params": {}},
    "new_low_20d": {"label": "20日新低", "params": {}},
    "down_streak": {"label": "连续下跌", "params": {"min_days": 5}},
}


def describe_patterns() -> list[dict]:
    """形态注册表 — 前端下拉与默认参数面板由此驱动。"""
    return [
        {"id": pid, "label": d["label"], "params": d["params"]}
        for pid, d in PATTERN_DEFS.items()
    ]


# ───────────────────────── 基础序列 ─────────────────────────


def _rolling_amt_pctile(
    amounts: list[float], window: int = _PCTILE_WINDOW, k: int = _AMT_SMOOTH
) -> list[float | None]:
    """5 日均额在最近 window 个样本内的分位 (与总览/温度计同口径)。

    返回与 amounts 等长; 前缀样本不足处为 None。
    """
    n = len(amounts)
    means: list[float | None] = [None] * (k - 1)
    for i in range(k - 1, n):
        means.append(sum(amounts[i - k + 1 : i + 1]) / k)
    out: list[float | None] = [None] * n
    for i in range(n):
        mi = means[i]
        if mi is None:
            continue
        lo = max(0, i - window + 1)
        samples = [m for m in means[lo : i + 1] if m is not None]
        if len(samples) >= 2:
            out[i] = sum(1 for s in samples if s < samples[-1]) / (len(samples) - 1)
    return out


def _rolling_mean(values: list[float], w: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(w - 1, len(values)):
        out[i] = sum(values[i - w + 1 : i + 1]) / w
    return out


# ───────────────────────── 形态探测 ─────────────────────────


def _detect_flags(
    pattern_id: str,
    closes: list[float],
    amounts: list[float],
    params: dict[str, Any],
) -> list[bool]:
    n = len(closes)
    flags = [False] * n

    if pattern_id == "extreme_low_volume":
        th = float(params.get("threshold", 0.10))
        pcts = _rolling_amt_pctile(amounts)
        flags = [p is not None and p <= th for p in pcts]

    elif pattern_id == "crash_day":
        crash = float(params.get("crash_pct", 3.0)) / 100.0
        req_vol = bool(params.get("require_volume_spike", False))
        pcts = _rolling_amt_pctile(amounts) if req_vol else None
        for i in range(1, n):
            if not closes[i - 1]:
                continue
            r = closes[i] / closes[i - 1] - 1
            if r <= -crash and (
                not req_vol or (pcts is not None and pcts[i] is not None and pcts[i] >= 0.9)
            ):
                flags[i] = True

    elif pattern_id == "prolonged_weakness":
        min_days = int(params.get("min_days", 20))
        ma20 = _rolling_mean(closes, 20)
        streak = 0
        for i in range(n):
            if ma20[i] is not None and closes[i] < ma20[i]:
                streak += 1
                if streak >= min_days:
                    flags[i] = True
            else:
                streak = 0

    elif pattern_id in ("new_high_20d", "new_low_20d"):
        w = 20
        for i in range(w, n):
            prev = closes[i - w : i]
            if pattern_id == "new_high_20d" and closes[i] > max(prev):
                flags[i] = True
            elif pattern_id == "new_low_20d" and closes[i] < min(prev):
                flags[i] = True

    elif pattern_id == "down_streak":
        min_days = int(params.get("min_days", 5))
        streak = 0
        for i in range(1, n):
            if closes[i] < closes[i - 1]:
                streak += 1
                if streak >= min_days:
                    flags[i] = True
            else:
                streak = 0

    return flags


def _cluster_event_indices(flags: list[bool], gap: int) -> list[int]:
    """触发点聚类: 相邻触发间隔 ≤ gap 个交易日归为同一事件, 事件日 = 首次触发日。

    后续触发延长当前事件 (不另立事件), 直到出现间隔 > gap 的新触发。
    """
    events: list[int] = []
    last = -10**9
    for i, f in enumerate(flags):
        if not f:
            continue
        if i - last > gap:
            events.append(i)
        last = i
    return events


# ───────────────────────── 分布统计 ─────────────────────────


def _dist_stats(values: list[float]) -> dict:
    """分布统计: n/mean/median/min/max/胜率。空样本返回 {"n": 0}。"""
    if not values:
        return {"n": 0}
    vs = sorted(values)
    n = len(vs)
    mean = sum(vs) / n
    median = vs[n // 2] if n % 2 else (vs[n // 2 - 1] + vs[n // 2]) / 2
    return {
        "n": n,
        "mean": round(mean, 2),
        "median": round(median, 2),
        "min": round(vs[0], 2),
        "max": round(vs[-1], 2),
        "win_rate": round(sum(1 for v in vs if v > 0) / n, 4),
    }


def _fwd_returns(
    closes: list[float], idx: int, windows: tuple[int, ...]
) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for w in windows:
        j = idx + w
        if j < len(closes) and closes[idx]:
            out[str(w)] = round((closes[j] / closes[idx] - 1) * 100, 2)
        else:
            out[str(w)] = None
    return out


# ───────────────────────── 主入口 ─────────────────────────


def compute_pattern_stats(
    index_df: pl.DataFrame,
    pattern_id: str,
    params: dict[str, Any] | None = None,
    cluster_gap: int = CLUSTER_GAP_DEFAULT,
    fwd_windows: tuple[int, ...] = FWD_WINDOWS,
) -> dict:
    """形态事件统计。index_df 需含 date/close/amount 且按 date 升序。

    返回: 形态元信息 / 全历史收盘序列 (主图) / 独立事件列表 (含各窗口事后
    收益) / 条件分布 / 无条件基准 / 当前状态 (是否处于事件中)。
    """
    if pattern_id not in PATTERN_DEFS:
        raise ValueError(f"未知形态: {pattern_id}")
    if index_df.is_empty():
        raise ValueError("指数日K数据为空")

    dates = index_df["date"].to_list()
    closes = [float(c) for c in index_df["close"].to_list()]
    amounts = [
        float(a) if a is not None else 0.0 for a in index_df["amount"].to_list()
    ]
    merged = {**PATTERN_DEFS[pattern_id]["params"], **(params or {})}
    flags = _detect_flags(pattern_id, closes, amounts, merged)
    event_idx = _cluster_event_indices(flags, cluster_gap)

    events = [
        {"date": dates[i].isoformat(), "close": round(closes[i], 2), **_fwd_returns(closes, i, fwd_windows)}
        for i in event_idx
    ]

    stats: dict[str, dict] = {}
    for w in fwd_windows:
        vals = [e[str(w)] for e in events if e[str(w)] is not None]
        stats[str(w)] = _dist_stats(vals)

    # 无条件基准: 全样本逐日同窗口事后收益分布 (基准率对照铁律)
    baseline: dict[str, dict] = {}
    for w in fwd_windows:
        vals = []
        for i in range(len(closes) - w):
            if closes[i]:
                vals.append((closes[i + w] / closes[i] - 1) * 100)
        baseline[str(w)] = _dist_stats(vals)

    current = {
        "active": bool(flags[-1]) if flags else False,
        "last_event_date": events[-1]["date"] if events else None,
        "trading_days_since_last_event": (
            len(closes) - 1 - event_idx[-1] if event_idx else None
        ),
    }

    return {
        "pattern": pattern_id,
        "label": PATTERN_DEFS[pattern_id]["label"],
        "params": merged,
        "cluster_gap": cluster_gap,
        "fwd_windows": list(fwd_windows),
        "series": {
            "dates": [d.isoformat() for d in dates],
            "closes": [round(c, 2) for c in closes],
        },
        "events": events,
        "stats": stats,
        "baseline": baseline,
        "current": current,
    }
