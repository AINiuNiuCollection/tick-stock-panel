"""大盘高低点择时 (valuation timing) — ERP 分位数体系 + 宽度/量能复合概率分。

定位 (区别于 equity_bond_spread 的三信号引擎):
    股债利差引擎回答"利差处于什么绝对位置、历史上同位置发生过什么" (描述性);
    本模块回答"当前处于底部区/顶部区的概率是多少、触发买卖信号后历史上赚不赚钱"
    (概率化前瞻预测, 交易决策导向)。

诊断依据 (2026-12-30 实测, 2005-2026 数据):
    1) ERP 绝对阈值跨期失效 — ERP 中枢从 2005-2010 的 1.07% 漂移到 2024-2026 的
       5.88%, 固定 6.0% 阈值早期不触发、2010-2015 频繁触发 → 改用滚动分位数体系;
    2) ERP 高 ≠ 立刻见底 (2011-2014 高位钝化连跌 3 年) → 叠加宽度恐慌 + 量能确认;
    3) 复合信号实测预测力: ERP 分位≥80% 单因子 65% 胜率 → +宽度恐慌 73% →
       +放量确认 93% (前瞻 250 日); 顶部 (ERP 低分位+宽度高位) 0% 胜率、-33% 前瞻;
    4) 事后 20% 反转确认不具前瞻性 → 改为信号时刻的前瞻收益分布/胜率/期望。

无前视原则:
    所有滚动分位只用当前日之前的数据; 任何信号统计均基于信号时刻可知信息。

输入: equity_bond_spread.parquet (erp_pe, hs300_close) + breadth_daily.parquet
     (pct_above_ma20, amount_pctile_250); 按日 inner join (2010-01 宽度起始)。
计算为实时派生纯函数 (约 4k 行, 毫秒级), 不落盘。
"""
from __future__ import annotations

from bisect import bisect_left, insort
from dataclasses import dataclass, field

import polars as pl

TRADING_DAYS_PER_YEAR = 250
DEFAULT_MIN_SAMPLES = 250
DEFAULT_HORIZONS = (60, 120, 250)
# 前瞻样本不足 horizon 的 60% 时记为 null, 避免截尾样本冒充完整周期
MIN_FWD_RATIO = 0.6


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimingParams:
    """择时参数 (全部可从 API Query 覆盖, 网格寻优的目标空间)。"""

    pctile_years: float = 5.0  # 滚动分位窗口 (年)
    bottom_threshold: float = 70.0  # 底部分上穿触发买入信号
    top_threshold: float = 70.0  # 顶部分上穿触发减仓信号
    rearm_level: float = 50.0  # 分数回落到此值以下才能再次触发
    w_erp: float = 0.5  # 底/顶部分中 ERP 分位权重
    w_breadth: float = 0.3  # 宽度因子权重
    w_amount: float = 0.2  # 量能确认权重 (仅底部分)
    strong_erp_level: float = 0.7  # 强信号档: 底部 ERP 分位≥此值 / 顶部 ≤1−此值
    horizons: tuple[int, ...] = field(default_factory=lambda: DEFAULT_HORIZONS)

    def __post_init__(self) -> None:
        total = self.w_erp + self.w_breadth + self.w_amount
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"权重之和必须为 1.0, 当前 {total:.4f}")
        if not (0 < self.rearm_level < min(self.bottom_threshold, self.top_threshold)):
            raise ValueError("rearm_level 必须在 (0, threshold) 区间")
        if self.pctile_years <= 0:
            raise ValueError("pctile_years 必须为正")
        if not (0.5 <= self.strong_erp_level <= 0.95):
            raise ValueError("strong_erp_level 必须在 [0.5, 0.95] 区间")

    @property
    def window(self) -> int:
        return int(self.pctile_years * TRADING_DAYS_PER_YEAR)

    def as_dict(self) -> dict:
        return {
            "pctile_years": self.pctile_years,
            "bottom_threshold": self.bottom_threshold,
            "top_threshold": self.top_threshold,
            "rearm_level": self.rearm_level,
            "w_erp": self.w_erp,
            "w_breadth": self.w_breadth,
            "w_amount": self.w_amount,
            "strong_erp_level": self.strong_erp_level,
            "horizons": list(self.horizons),
        }


# ---------------------------------------------------------------------------
# 无前视滚动分位
# ---------------------------------------------------------------------------


def rolling_pctile_queue(
    values: list[float | None],
    window: int,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> list[float]:
    """滚动历史分位: 只用 [i-window, i) 的过去值, 返回 (过去值 < 当前值) 占比。

    有序列表 + bisect + 同步队列记录最旧值, O(n·log window); 无前视
    (当前值不参与自身分位计算); 当前值缺失或过去样本不足时为 nan。
    """
    n = len(values)
    out: list[float] = [float("nan")] * n
    ordered: list[float] = []
    queue: list[float] = []
    for i in range(n):
        v = values[i]
        if v is not None and not (v != v):  # not nan
            if len(ordered) >= min_samples:
                out[i] = bisect_left(ordered, float(v)) / len(ordered)
            insort(ordered, float(v))
            queue.append(float(v))
            if len(queue) > window:
                oldest = queue.pop(0)
                idx = bisect_left(ordered, oldest)
                del ordered[idx]
    return out


def _clean(series: pl.Series) -> list[float | None]:
    return [None if v is None or v != v else float(v) for v in series.to_list()]


# ---------------------------------------------------------------------------
# 复合概率分
# ---------------------------------------------------------------------------


def compute_probability_scores(
    df: pl.DataFrame,
    params: TimingParams,
) -> pl.DataFrame:
    """计算逐日底部分/顶部分 (0~100, 全部无前视派生列)。

    底部分 = 100 × (w_erp·ERP分位 + w_breadth·(1−宽度分位) + w_amount·量能分位)
        — ERP 便宜 (高分位) + 宽度恐慌 (低分位) + 放量确认 (高分位) → 高分;
    顶部分 = 100 × (w_erp·(1−ERP分位) + w_breadth·宽度分位)
        — ERP 贵 (低分位) + 宽度亢奋 (高分位) → 高分。
    分位因子缺失时按权重剩余比例归一 (不因单因子缺数而清零)。
    """
    erp = _clean(df["erp_pe"])
    breadth = _clean(df["pct_above_ma20"])
    amount = _clean(df["amount_pctile_250"])
    win = params.window
    erp_pct = rolling_pctile_queue(erp, win)
    breadth_pct = rolling_pctile_queue(breadth, win)
    amount_pct = rolling_pctile_queue(amount, win)

    n = df.height
    bottom = [float("nan")] * n
    top = [float("nan")] * n
    for i in range(n):
        parts_b: list[tuple[float, float]] = []  # (weight, value)
        parts_t: list[tuple[float, float]] = []
        if erp_pct[i] == erp_pct[i]:
            parts_b.append((params.w_erp, erp_pct[i]))
            parts_t.append((params.w_erp, 1.0 - erp_pct[i]))
        if breadth_pct[i] == breadth_pct[i]:
            parts_b.append((params.w_breadth, 1.0 - breadth_pct[i]))
            parts_t.append((params.w_breadth, breadth_pct[i]))
        if params.w_amount > 0 and amount_pct[i] == amount_pct[i]:
            parts_b.append((params.w_amount, amount_pct[i]))
        if parts_b:
            wb = sum(w for w, _ in parts_b)
            bottom[i] = 100.0 * sum(w * v for w, v in parts_b) / wb
        if parts_t:
            wt = sum(w for w, _ in parts_t)
            top[i] = 100.0 * sum(w * v for w, v in parts_t) / wt

    return df.with_columns(
        pl.Series("erp_pct", erp_pct),
        pl.Series("breadth_pct", breadth_pct),
        pl.Series("amount_pct", amount_pct),
        pl.Series("bottom_score", bottom),
        pl.Series("top_score", top),
    )


# ---------------------------------------------------------------------------
# 信号检测 (上穿触发 + 回落重新武装)
# ---------------------------------------------------------------------------


def detect_score_signals(
    scores: list[float],
    threshold: float,
    rearm: float,
    direction: str,
    start: int = 0,
) -> list[int]:
    """分数上穿 threshold 触发信号索引; 回落至 rearm 以下重新武装 (去重)。"""
    armed = True
    out: list[int] = []
    for i in range(start, len(scores)):
        s = scores[i]
        if s != s:  # nan
            continue
        if armed and s >= threshold:
            out.append(i)
            armed = False
        elif not armed and s <= rearm:
            armed = True
    return out


# ---------------------------------------------------------------------------
# 前瞻统计
# ---------------------------------------------------------------------------


def _fwd_snapshot(
    close: list[float | None], i: int, horizon: int
) -> dict | None:
    """信号日 i 的前瞻 horizon 日快照: 收益/最低/最高; 未来天数不足 60% 时 None。"""
    base = close[i]
    if base is None:
        return None
    seg = [c for c in close[i + 1 : i + 1 + horizon] if c is not None]
    if len(seg) < int(horizon * MIN_FWD_RATIO):
        return None
    ret = seg[-1] / base - 1.0 if len(seg) >= horizon else None
    return {
        "horizon": horizon,
        "ret_pct": round(ret * 100, 2) if ret is not None else None,
        "min_pct": round((min(seg) / base - 1.0) * 100, 2),
        "max_pct": round((max(seg) / base - 1.0) * 100, 2),
    }


def _winsor_ci(win_rate: float, n: int) -> list[float]:
    """胜率的 95% 正态近似置信区间 (n<1 时返回 [0,1])。"""
    if n < 1:
        return [0.0, 1.0]
    import math

    se = math.sqrt(max(win_rate * (1 - win_rate), 1e-12) / n)
    return [max(0.0, round(win_rate - 1.96 * se, 4)), min(1.0, round(win_rate + 1.96 * se, 4))]


def signal_forward_stats(
    dates: list,
    close: list[float | None],
    idxs: list[int],
    horizons: tuple[int, ...],
) -> tuple[list[dict], dict]:
    """逐信号前瞻明细 + 按 horizon 汇总 (独立信号计数, 非重叠天数)。

    返回 (signals, summary); summary[horizon] = {n, win_rate, win_ci95, mean_ret,
    median_ret, p10_ret, p90_ret, mean_min_pct}。
    """
    import numpy as np

    signals: list[dict] = []
    per_h: dict[int, list[dict]] = {h: [] for h in horizons}
    for i in idxs:
        item = {
            "index": i,
            "date": dates[i].isoformat(),
            "fwd": {h: _fwd_snapshot(close, i, h) for h in horizons},
        }
        for h in horizons:
            snap = item["fwd"][h]
            if snap and snap["ret_pct"] is not None:
                per_h[h].append(snap)
        signals.append(item)

    summary: dict = {}
    for h in horizons:
        snaps = per_h[h]
        n = len(snaps)
        if n == 0:
            summary[str(h)] = {"n": 0}
            continue
        rets = np.array([s["ret_pct"] for s in snaps])
        wins = float((rets > 0).mean())
        summary[str(h)] = {
            "n": n,
            "win_rate": round(wins, 4),
            "win_ci95": _winsor_ci(wins, n),
            "mean_ret_pct": round(float(rets.mean()), 2),
            "median_ret_pct": round(float(np.median(rets)), 2),
            "p10_ret_pct": round(float(np.percentile(rets, 10)), 2),
            "p90_ret_pct": round(float(np.percentile(rets, 90)), 2),
            "mean_min_pct": round(float(np.mean([s["min_pct"] for s in snaps])), 2),
        }
    return signals, summary


# ---------------------------------------------------------------------------
# 历史同分数切片 (当前读数的经验对照)
# ---------------------------------------------------------------------------


def score_bucket_stats(
    close: list[float | None],
    scores: list[float],
    horizons: tuple[int, ...],
    bucket_size: int = 10,
) -> dict[str, dict]:
    """按分数桶 (0-9, 10-19, ...) 统计前瞻收益/胜率 — 分数与胜率的单调性证据。"""
    import numpy as np

    n = len(scores)
    out: dict[str, dict] = {}
    for b0 in range(0, 100, bucket_size):
        idxs = [i for i in range(n) if scores[i] == scores[i] and b0 <= scores[i] < b0 + bucket_size]
        if not idxs:
            continue
        row: dict = {"n_days": len(idxs)}
        for h in horizons:
            rets, wins = [], []
            for i in idxs:
                snap = _fwd_snapshot(close, i, h)
                if snap and snap["ret_pct"] is not None:
                    rets.append(snap["ret_pct"])
                    wins.append(1.0 if snap["ret_pct"] > 0 else 0.0)
            if rets:
                row[str(h)] = {
                    "n": len(rets),
                    "win_rate": round(float(np.mean(wins)), 4),
                    "mean_ret_pct": round(float(np.mean(rets)), 2),
                }
            else:
                row[str(h)] = {"n": 0}
        out[f"{b0:02d}-{b0 + bucket_size - 1:02d}"] = row
    # 尾部 100 分桶
    idxs = [i for i in range(n) if scores[i] == scores[i] and scores[i] >= 100]
    if idxs:
        row = {"n_days": len(idxs)}
        for h in horizons:
            rets = [
                s["ret_pct"]
                for i in idxs
                if (s := _fwd_snapshot(close, i, h)) and s["ret_pct"] is not None
            ]
            row[str(h)] = (
                {
                    "n": len(rets),
                    "win_rate": round(float(np.mean([r > 0 for r in rets])), 4),
                    "mean_ret_pct": round(float(np.mean(rets)), 2),
                }
                if rets
                else {"n": 0}
            )
        out["100"] = row
    return out


# ---------------------------------------------------------------------------
# walk-forward: 分段稳定性 + 参数稳健性网格
# ---------------------------------------------------------------------------


def walk_forward_segments(
    dates: list,
    close: list[float | None],
    bottom_scores: list[float],
    params: TimingParams,
    segment_years: int = 2,
) -> list[dict]:
    """把信号历史按 segment_years 切段, 逐段统计底部信号的 250 日前瞻胜率/收益。

    用于回答"这个分数体系是不是只靠某一两段行情撑起来的" (样本外稳定性证据)。
    """
    n = len(dates)
    if n == 0:
        return []
    import numpy as np

    seg_days = segment_years * TRADING_DAYS_PER_YEAR
    segments: list[dict] = []
    idxs = detect_score_signals(bottom_scores, params.bottom_threshold, params.rearm_level, "bottom")
    for s in range(0, n, seg_days):
        e = min(s + seg_days, n)
        seg_sigs = [i for i in idxs if s <= i < e]
        rets = [
            snap["ret_pct"]
            for i in seg_sigs
            if (snap := _fwd_snapshot(close, i, max(params.horizons))) and snap["ret_pct"] is not None
        ]
        segments.append(
            {
                "start": dates[s].isoformat(),
                "end": dates[e - 1].isoformat(),
                "signals": len(seg_sigs),
                "win_rate_250d": round(float(np.mean([r > 0 for r in rets])), 4) if rets else None,
                "mean_ret_250d": round(float(np.mean(rets)), 2) if rets else None,
            }
        )
    return segments


def robustness_grid(
    df: pl.DataFrame,
    base_params: TimingParams,
    pctile_years_grid: tuple[float, ...] = (3.0, 5.0, 8.0),
    threshold_grid: tuple[float, ...] = (60.0, 70.0, 80.0),
) -> list[dict]:
    """窗口 × 阈值网格上重算底部信号并统计前瞻 250 日 — 输出稳健性"平台"而非尖峰。

    平台判读: 相邻参数组合的胜率/信号数变化平缓 → 规律稳健; 单点突变 → 过拟合嫌疑。
    """
    dates = [d for d in df["date"].to_list()]
    close = _clean(df["hs300_close"])
    erp = _clean(df["erp_pe"])
    breadth = _clean(df["pct_above_ma20"])
    amount = _clean(df["amount_pctile_250"])
    rows: list[dict] = []
    for years in pctile_years_grid:
        win = int(years * TRADING_DAYS_PER_YEAR)
        erp_pct = rolling_pctile_queue(erp, win)
        breadth_pct = rolling_pctile_queue(breadth, win)
        amount_pct = rolling_pctile_queue(amount, win)
        n = len(erp_pct)
        bottom = [float("nan")] * n
        for i in range(n):
            parts = []
            if erp_pct[i] == erp_pct[i]:
                parts.append((base_params.w_erp, erp_pct[i]))
            if breadth_pct[i] == breadth_pct[i]:
                parts.append((base_params.w_breadth, 1.0 - breadth_pct[i]))
            if amount_pct[i] == amount_pct[i]:
                parts.append((base_params.w_amount, amount_pct[i]))
            if parts:
                wsum = sum(w for w, _ in parts)
                bottom[i] = 100.0 * sum(w * v for w, v in parts) / wsum
        for th in threshold_grid:
            rearm = min(base_params.rearm_level, th - 5)
            idxs = detect_score_signals(bottom, th, rearm, "bottom")
            _, summary = signal_forward_stats(dates, close, idxs, (250,))
            s250 = summary["250"]
            rows.append(
                {
                    "pctile_years": years,
                    "threshold": th,
                    "signals": len(idxs),
                    "win_rate_250d": s250.get("win_rate"),
                    "mean_ret_250d": s250.get("mean_ret_pct"),
                }
            )
    return rows


# ---------------------------------------------------------------------------
# 主 payload
# ---------------------------------------------------------------------------


def _join_inputs(
    spread_df: pl.DataFrame, breadth_df: pl.DataFrame | None
) -> pl.DataFrame:
    cols = ["date", "erp_pe", "hs300_close"]
    df = spread_df.select(cols).drop_nulls(subset=["erp_pe", "hs300_close"]).sort("date")
    if breadth_df is None or breadth_df.is_empty():
        # 宽度不可用时仍可运行 (复合分自动降级为 ERP 单因子)
        return df.with_columns(
            pl.lit(None, dtype=pl.Float64).alias("pct_above_ma20"),
            pl.lit(None, dtype=pl.Float64).alias("amount_pctile_250"),
        )
    b = breadth_df.select(["date", "pct_above_ma20", "amount_pctile_250"]).sort("date")
    return df.join(b, on="date", how="inner")


def build_valuation_timing_payload(
    spread_df: pl.DataFrame,
    breadth_df: pl.DataFrame | None,
    params: TimingParams | None = None,
) -> dict:
    """主入口 (纯函数): 当前读数 + 双向信号 + 前瞻统计 + 同分切片 + walk-forward。"""
    params = params or TimingParams()
    df = _join_inputs(spread_df, breadth_df)
    if df.is_empty():
        raise ValueError("输入数据为空")
    n = df.height
    dates = df["date"].to_list()
    close = _clean(df["hs300_close"])

    scored = compute_probability_scores(df, params)
    bottom_scores = [float(x) if x is not None and x == x else float("nan") for x in scored["bottom_score"].to_list()]
    top_scores = [float(x) if x is not None and x == x else float("nan") for x in scored["top_score"].to_list()]

    b_idx = detect_score_signals(bottom_scores, params.bottom_threshold, params.rearm_level, "bottom")
    t_idx = detect_score_signals(top_scores, params.top_threshold, params.rearm_level, "top")
    b_signals, b_summary = signal_forward_stats(dates, close, b_idx, params.horizons)
    t_signals, t_summary = signal_forward_stats(dates, close, t_idx, params.horizons)

    # 当前读数 (末行)
    last = n - 1
    cur = {
        "date": dates[last].isoformat(),
        "bottom_score": round(bottom_scores[last], 1),
        "top_score": round(top_scores[last], 1),
        "erp": round(float(scored["erp_pe"][last]), 3),
        "erp_pct": round(scored["erp_pct"][last], 4) if scored["erp_pct"][last] == scored["erp_pct"][last] else None,
        "breadth_pct": round(scored["breadth_pct"][last], 4) if scored["breadth_pct"][last] == scored["breadth_pct"][last] else None,
        "amount_pct": round(scored["amount_pct"][last], 4) if scored["amount_pct"][last] == scored["amount_pct"][last] else None,
        "hs300_close": close[last],
        "breadth_available": breadth_df is not None and not breadth_df.is_empty(),
    }

    # 信号明细附读数; 强信号 = 复合分达标且 ERP 分位到位 (双档: 普通/强)
    # 弱 ERP 触发的复合分 (如 2021-07 erp_pct 0.51) 历史上显著拖低胜率, 强档单独统计
    lvl = params.strong_erp_level
    b_strong_idx = [
        i
        for i in b_idx
        if scored["erp_pct"][i] == scored["erp_pct"][i] and scored["erp_pct"][i] >= lvl
    ]
    t_strong_idx = [
        i
        for i in t_idx
        if scored["erp_pct"][i] == scored["erp_pct"][i] and scored["erp_pct"][i] <= 1.0 - lvl
    ]
    b_strong_set, t_strong_set = set(b_strong_idx), set(t_strong_idx)
    for sig, i in zip(b_signals, b_idx):
        sig["score"] = round(bottom_scores[i], 1)
        sig["direction"] = "bottom"
        sig["strong"] = i in b_strong_set
        sig["erp_pct"] = round(scored["erp_pct"][i], 4)
        sig["breadth_pct"] = round(scored["breadth_pct"][i], 4) if scored["breadth_pct"][i] == scored["breadth_pct"][i] else None
        sig["amount_pct"] = round(scored["amount_pct"][i], 4) if scored["amount_pct"][i] == scored["amount_pct"][i] else None
    for sig, i in zip(t_signals, t_idx):
        sig["score"] = round(top_scores[i], 1)
        sig["direction"] = "top"
        sig["strong"] = i in t_strong_set
        sig["erp_pct"] = round(scored["erp_pct"][i], 4)

    _, b_strong_summary = signal_forward_stats(dates, close, b_strong_idx, params.horizons)
    _, t_strong_summary = signal_forward_stats(dates, close, t_strong_idx, params.horizons)

    return {
        "as_of": dates[last].isoformat(),
        "n_days": n,
        "params": params.as_dict(),
        "current": cur,
        "bottom_signals": b_signals,
        "top_signals": t_signals,
        "signal_stats": {"bottom": b_summary, "top": t_summary},
        "strong_stats": {"bottom": b_strong_summary, "top": t_strong_summary},
        "score_buckets": {
            "bottom": score_bucket_stats(close, bottom_scores, params.horizons),
        },
        "walk_forward": walk_forward_segments(dates, close, bottom_scores, params),
        "robustness_grid": robustness_grid(df, params),
    }
