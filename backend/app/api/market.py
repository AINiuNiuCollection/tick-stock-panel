"""大盘研究 API — 信号注册表 / 单参数组回测 / 参数网格寻优 / 政策事件库。

路由前缀: /api/market (设计文档 docs/index_tracker_design_2026-11-27.md §6.2)

端点:
  GET  /stats/modules   信号模块注册表 (id/label/参数 schema) — 前端自动渲染参数面板
  GET  /overview        总览仪表盘快照 (价格/均线/量能/缠论笔/日历, 设计 §1.1)
  POST /backtest        单参数组回测 (逐笔明细 + 资金曲线 + 信号序列, 供双K线联动)
  POST /optimize        入场×出场参数网格寻优 (train/validation 过拟合防护)
  GET  /events          政策事件库 (列表 + 效果统计 + direction×背景聚合, P3 §2.2)
  GET  /events/series   单事件迷你路径 (前5日→后60日归一化, P3 §2.3 检视/叠加层)

缠论多级别分析不在此包装 — P0-2 后 /api/czsc/analyze 已可直接分析
白名单指数 (IndexDailyKlineSource 挂链首位), 前端 Tab 2 直接调用。
K 线蜡烛数据同理复用既有 /api/kline/daily?asset_type=index|etf。
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import polars as pl
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.custom.market import events as events_store
from app.custom.market.backtest import (
    BacktestResult,
    CostSpec,
    ExitSpec,
    run_backtest,
)
from app.custom.market.bi_context import bi_directions_for, current_bi_direction
from app.custom.market.breadth import (
    compute_breadth as _compute_breadth,
)
from app.custom.market.breadth import (
    load_breadth as _load_breadth,
)
from app.custom.market.data import load_etf_daily, load_index_daily
from app.custom.market.equity_bond_spread import (
    SpreadRefreshBusyError,
    build_analysis_payload,
    build_spread_payload,
    load_equity_bond_spread,
)
from app.custom.market.equity_bond_spread import (
    load_fingerprint as _load_spread_fingerprint,
)
from app.custom.market.equity_bond_spread import (
    refresh_equity_bond_spread as _refresh_equity_bond_spread,
)
from app.custom.market.event_series import series_from_dfs
from app.custom.market.event_stats import aggregate, compute_events_stats
from app.custom.market.fetcher import fetch_policy_drafts
from app.custom.market.optimizer import optimize_grid
from app.custom.market.pattern_stats import (
    PATTERN_DEFS,
    compute_pattern_stats,
    describe_patterns,
)
from app.custom.market.stats.registry import REGISTRY, describe_modules
from app.custom.market.thermometer import compute_thermometer
from app.services.market_phase import PHASE_LABELS
from app.services.regime_builder import load_regime_history

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/market", tags=["market"])

_WARMUP_DAYS = 550  # 信号暖机: MA250 / 量价 250 日分位等最长窗口的自然日冗余


class ExitSpecModel(BaseModel):
    mode: str = "time"
    hold_days: int = Field(default=5, ge=1, le=250)
    take_profit_pct: float = Field(default=5.0, ge=0.1, le=100.0)
    stop_loss_pct: float = Field(default=3.0, ge=0.1, le=50.0)


class CostSpecModel(BaseModel):
    commission_rate: float = Field(default=0.00025, ge=0.0, le=0.01)
    stamp_tax_rate: float = Field(default=0.0, ge=0.0, le=0.01)
    slippage_rate: float = Field(default=0.001, ge=0.0, le=0.05)


class BacktestRequest(BaseModel):
    index_symbol: str = "000001.SH"
    target_symbol: str = "510300.SH"
    module_id: str = "crash_speed"
    entry_params: dict = Field(default_factory=dict)
    exit: ExitSpecModel = Field(default_factory=ExitSpecModel)
    start: date | None = None   # 缺省=标的最早数据日
    end: date | None = None     # 缺省=最新数据日
    initial_capital: float = Field(default=100000.0, gt=0)
    position_ratio: float = Field(default=1.0, gt=0, le=1.0)
    cost: CostSpecModel = Field(default_factory=CostSpecModel)


class OptimizeRequest(BacktestRequest):
    entry_grid: dict = Field(default_factory=dict)   # {param: [values]}; 缺省用 entry_params 单值
    exit_grid: dict | None = None                    # 缺省用 optimizer 默认网格
    train_ratio: float = Field(default=0.7, gt=0.1, lt=0.95)
    sort_by: str = "validation"


def _load_pair(req: BacktestRequest):
    """加载指数/ETF 日K — 指数多取暖机段, 信号再按 start 裁剪。"""
    if req.module_id not in REGISTRY:
        raise HTTPException(400, f"未知的信号模块: {req.module_id}")
    index_df_probe = load_index_daily(req.index_symbol, date(1990, 12, 19), date(2100, 1, 1))
    if index_df_probe.is_empty():
        raise HTTPException(404, f"本地无指数 {req.index_symbol} 日K数据")
    target_df_probe = load_etf_daily(req.target_symbol, date(1990, 12, 19), date(2100, 1, 1))
    if target_df_probe.is_empty():
        raise HTTPException(404, f"本地无 ETF {req.target_symbol} 日K数据")

    start = req.start or target_df_probe["date"].min()
    end = req.end or target_df_probe["date"].max()
    index_df = load_index_daily(req.index_symbol, start - timedelta(days=_WARMUP_DAYS), end)
    target = load_etf_daily(req.target_symbol, start, end)
    if index_df.is_empty() or target.is_empty():
        raise HTTPException(404, f"指定日期区间 [{start}, {end}] 无可用数据")
    return index_df, target, start, end


def _clip_signals(module, index_df, entry_params, start):
    signals = module.to_signals(index_df, entry_params)
    return [s for s in signals if s.dt >= start]


def _bars(df) -> list[dict]:
    """OHLCV 序列化 — raw 分区深历史, 供前端双K线联动图 (enriched 分区仅近一年, 不可用)。"""
    keep = df.select(["date", "open", "high", "low", "close", "volume"]).to_dicts()
    return [
        {
            "date": r["date"].isoformat(),
            "open": r["open"],
            "high": r["high"],
            "low": r["low"],
            "close": r["close"],
            "volume": r["volume"],
        }
        for r in keep
    ]


def _serialize(r: BacktestResult) -> dict:
    return {
        "trades": [
            {
                "entry_signal_dt": t.entry_signal_dt.isoformat(),
                "entry_dt": t.entry_dt.isoformat(),
                "entry_price": t.entry_price,
                "exit_dt": t.exit_dt.isoformat() if t.exit_dt else None,
                "exit_price": t.exit_price,
                "exit_reason": t.exit_reason,
                "shares": t.shares,
                "pnl": t.pnl,
                "return_pct": t.return_pct,
            }
            for t in r.trades
        ],
        "metrics": {
            "n_trades": len(r.trades),
            "initial_capital": r.initial_capital,
            "final_equity": r.final_equity,
            "total_return_pct": round(r.total_return_pct, 2),
            "annual_return_pct": round(r.annual_return_pct, 2),
            "max_drawdown_pct": round(r.max_drawdown_pct, 2),
            "sharpe": None if r.sharpe in (float("inf"),) else round(r.sharpe, 3),
            "win_rate": round(r.win_rate, 2),
            "profit_loss_ratio": (
                None if r.profit_loss_ratio in (float("inf"),) else round(r.profit_loss_ratio, 3)
            ),
            "avg_hold_days": round(r.avg_hold_days, 1),
        },
        "equity_curve": [
            {"dt": d.isoformat(), "equity": e} for d, e in r.equity_curve
        ],
    }


@router.get("/stats/modules")
def list_stats_modules():
    """信号模块注册表 — 前端策略实验室的模块列表与参数面板由此驱动。"""
    return {"modules": describe_modules()}


@router.post("/backtest")
def backtest(req: BacktestRequest):
    """单参数组回测 — 返回逐笔明细 + 统计面板 + 资金曲线 + 信号序列。"""
    index_df, target, start, end = _load_pair(req)
    module = REGISTRY[req.module_id]
    signals = _clip_signals(module, index_df, req.entry_params, start)
    result = run_backtest(
        target,
        signals,
        ExitSpec(**req.exit.model_dump()),
        CostSpec(**req.cost.model_dump()),
        req.initial_capital,
        req.position_ratio,
    )
    return {
        "index_symbol": req.index_symbol,
        "target_symbol": req.target_symbol,
        "module_id": req.module_id,
        "entry_params": req.entry_params,
        "exit": req.exit.model_dump(),
        "cost": req.cost.model_dump(),  # 生效费用可溯源 (设计 §8.5 全可配)
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "signals": [
            {"dt": s.dt.isoformat(), "direction": s.direction, "note": s.note} for s in signals
        ],
        "buy_signals": [
            {"dt": s.dt.isoformat(), "note": s.note} for s in signals if s.direction > 0
        ],
        "target_bars": _bars(target),
        "index_bars": _bars(index_df.filter(pl.col("date") >= start)),
        **_serialize(result),
    }


@router.post("/optimize")
def optimize(req: OptimizeRequest):
    """参数网格寻优 — 全枚举 + train/validation 三段对照。"""
    index_df, target, start, end = _load_pair(req)
    entry_grid = req.entry_grid or {k: [v] for k, v in req.entry_params.items()}
    if not entry_grid:
        raise HTTPException(400, "entry_grid 与 entry_params 至少提供一个")
    entry_grid = {
        k: ([v] if not isinstance(v, (list, tuple)) else list(v)) for k, v in entry_grid.items()
    }
    try:
        res = optimize_grid(
            index_df,
            target,
            module_id=req.module_id,
            entry_grid=entry_grid,
            exit_grid=req.exit_grid,
            cost=CostSpec(**req.cost.model_dump()),
            initial_capital=req.initial_capital,
            position_ratio=req.position_ratio,
            train_ratio=req.train_ratio,
            sort_by=req.sort_by,
            signal_from=start,  # 暖机段信号不入场
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    res["window"] = {"start": start.isoformat(), "end": end.isoformat()}
    res["cost"] = req.cost.model_dump()
    return res


# ---------------------------------------------------------------------------
# 政策事件 (P3, 设计 §2): 统计只认 approved+major+有 source (is_countable 铁律)
# ---------------------------------------------------------------------------

_FULL_START = date(1990, 12, 19)  # 上证指数发布日
_FULL_END = date(2100, 1, 1)


def _data_root() -> Path:
    return Path(settings.data_dir)


@router.get("/events")
def list_events(
    index_symbol: str = "000001.SH",
    status: str | None = None,
    category: str | None = None,
    group_by: str = "ma20",
):
    """政策事件库 — 全量列表 (含 draft, 前端标灰) + 效果统计 + 聚合 + 固定日历。

    group_by: 聚合维度 "ma20" (默认, 20日线上/下) 或 "bi" (缠论日线笔方向, v2)。"""
    if group_by not in ("ma20", "bi"):
        raise HTTPException(400, f"未知聚合维度: {group_by} (可选 ma20 / bi)")
    root = _data_root()
    all_events = events_store.load_events(root)
    if status:
        all_events = [e for e in all_events if e.status == status]
    if category:
        all_events = [e for e in all_events if e.category == category]
    countable = [e for e in all_events if events_store.is_countable(e)]

    stats_by_id: dict = {}
    agg_rows: list[dict] = []
    kline = load_index_daily(index_symbol, _FULL_START, _FULL_END)
    if countable and not kline.is_empty():
        # 事件技术背景: 缠论日线笔方向 (v2, 设计 §2.2; czsc 缺席时优雅降级为 None)
        bi_dirs = bi_directions_for(countable, kline, index_symbol)
        sts = compute_events_stats(countable, kline, bi_dirs)
        stats_by_id = {s.event_id: s for s in sts}
        agg_rows = aggregate(countable, sts, group_by)

    return {
        "index_symbol": index_symbol,
        "group_by": group_by,
        # 全历史指数 OHLCV (raw 分区) — 事件 Tab 主图旗标定位
        "index_bars": _bars(kline) if not kline.is_empty() else [],
        "counts": {
            "total": len(all_events),
            "countable": len(countable),
            "draft": sum(1 for e in all_events if e.status == "draft"),
        },
        "events": [
            {
                **ev.to_dict(),
                "countable": events_store.is_countable(ev),
                "stats": stats_by_id[ev.id].to_dict() if ev.id in stats_by_id else None,
            }
            for ev in all_events
        ],
        "aggregate": agg_rows,
        "calendar": [c.to_dict() for c in events_store.load_fixed_calendar(root)],
    }


@router.post("/events/refresh")
def refresh_events(pages: int = 40, since_days: int = 7):
    """抓取东财快讯 → 关键词过滤 → draft 增量合并 (页面按钮 / 每日凌晨任务共用)。

    抓取只产出 status=draft 候选, 不覆盖人工已修改条目; 统计层仍只认
    approved+major+有 source。返回本次抓取候选数与新增/跳过条数。
    """
    if not (1 <= pages <= 200):
        raise HTTPException(400, "pages 需在 1..200")
    if not (1 <= since_days <= 60):
        raise HTTPException(400, "since_days 需在 1..60")
    try:
        drafts = fetch_policy_drafts(pages=pages, since_days=since_days)
    except Exception as exc:
        raise HTTPException(502, f"抓取政策事件失败: {exc}") from exc
    added, skipped = events_store.merge_fetched(_data_root(), drafts)
    logger.info(
        "policy events refresh: fetched=%d added=%d skipped=%d",
        len(drafts), added, len(skipped),
    )
    return {"fetched": len(drafts), "added": added, "skipped": len(skipped)}


def _levels_payload(kline: pl.DataFrame) -> dict | None:
    """关键价位表 (交易员次日计划用): MA20/60/250 + 250日高低 + 年内高低 + 现价距离%。

    只呈现价位与距离事实, 不做任何方向判断 (零预测性铁律)。
    均线严格要求数据足够 (不足该窗口不出行, 不用短样本均值冒充)。
    """
    if kline.is_empty():
        return None
    latest = float(kline["close"][-1])
    as_of = kline["date"][-1]

    def _row(label: str, value: float | None) -> dict | None:
        if value is None or value != value:  # None 或 NaN
            return None
        dist = None if value == 0 else round((latest - value) / value * 100, 2)
        return {"label": label, "value": round(float(value), 2), "dist_pct": dist}

    rows: list[dict] = []
    for w in (20, 60, 250):
        if kline.height >= w:
            r = _row(f"MA{w}", float(kline["close"].tail(w).mean()))
            if r:
                rows.append(r)
    last250 = kline.tail(250)
    for label, col in (("250日最高", "high"), ("250日最低", "low")):
        r = _row(label, float(last250[col].max() if col == "high" else last250[col].min()))
        if r:
            rows.append(r)
    ytd = kline.filter(pl.col("date").dt.year() == as_of.year)
    if not ytd.is_empty():
        for label, col in (("年内最高", "high"), ("年内最低", "low")):
            r = _row(label, float(ytd[col].max() if col == "high" else ytd[col].min()))
            if r:
                rows.append(r)
    if not rows:
        return None
    return {"close": round(latest, 2), "as_of": as_of.isoformat(), "rows": rows}


def _style_ratio(df_small: pl.DataFrame, df_large: pl.DataFrame, window: int) -> dict:
    """大小盘风格比价 — 小盘/大盘收盘比 rebased 100, 附两指数各自 rebased 序列 (纯函数)。"""
    empty = {"available": False, "dates": [], "ratio": [], "small": [], "large": [], "n": 0}
    if df_small.is_empty() or df_large.is_empty():
        return empty
    j = (
        df_small.select(["date", "close"])
        .join(df_large.select(["date", "close"]), on="date", how="inner", suffix="_large")
        .sort("date")
        .tail(window)
    )
    if j.is_empty():
        return empty
    small = j["close"].to_list()
    large = j["close_large"].to_list()
    ratio = [s / l for s, l in zip(small, large) if l]
    if not ratio:
        return empty
    base_s, base_l, base_r = small[0], large[0], ratio[0]
    return {
        "available": True,
        "dates": [d.isoformat() for d in j["date"].to_list()],
        "ratio": [round(r / base_r * 100, 4) for r in ratio],
        "small": [round(s / base_s * 100, 4) for s in small],
        "large": [round(l / base_l * 100, 4) for l in large],
        "last_ratio": round(ratio[-1] / base_r * 100, 4),
        "ratio_chg_pct": round((ratio[-1] / ratio[0] - 1) * 100, 2),
        "n": j.height,
    }


@router.get("/style")
def market_style(
    small: str = "932000.SH",
    large: str = "000300.SH",
    window: int = 250,
):
    """大小盘风格比价 (v5) — 小盘/大盘收盘比 rebased 100, 判断风格切换的事实基准。"""
    if not (20 <= window <= 500):
        raise HTTPException(400, "window 需在 20..500")
    df_s = load_index_daily(small, _FULL_START, _FULL_END)
    df_l = load_index_daily(large, _FULL_START, _FULL_END)
    if df_s.is_empty():
        raise HTTPException(404, f"本地无指数 {small} 日K数据")
    if df_l.is_empty():
        raise HTTPException(404, f"本地无指数 {large} 日K数据")
    return {"small_symbol": small, "large_symbol": large, "window": window, **_style_ratio(df_s, df_l, window)}


# ---------------------------------------------------------------------------
# 风格罗盘 — 参考指数组同基归一 + 风格对比值 (券商/银行=风险偏好, 中证2000/沪深300=大小盘)
# ---------------------------------------------------------------------------

_STYLE_COMPASS_INDICES: tuple[tuple[str, str], ...] = (
    ("399975.SZ", "证券公司"),
    ("399986.SZ", "中证银行"),
    ("932000.SH", "中证2000"),
    ("000300.SH", "沪深300"),
)

_STYLE_COMPASS_PAIRS: tuple[dict, ...] = (
    {
        "key": "risk_appetite",
        "label": "券商/银行",
        "left": "防御",
        "right": "进攻",
        "numerator": ("399975.SZ", "证券公司"),
        "denominator": ("399986.SZ", "中证银行"),
    },
    {
        "key": "size_rotation",
        "label": "中证2000/沪深300",
        "left": "大盘",
        "right": "小盘",
        "numerator": ("932000.SH", "中证2000"),
        "denominator": ("000300.SH", "沪深300"),
    },
)


def _rebased_closes(df: pl.DataFrame) -> pl.DataFrame:
    """close 序列 rebased 100 (首日=100)。空表/首值为 0 原样返回空。"""
    if df.is_empty():
        return df
    base = float(df["close"][0])
    if not base:
        return df.head(0)
    return df.with_columns((pl.col("close") / base * 100).alias("close"))


def _compass_pair(
    df_num: pl.DataFrame,
    df_den: pl.DataFrame,
    window: int,
    chg_days: int = 20,
) -> dict:
    """风格对 — 分子/分母收盘比 rebased 100 + MA20 + 窗口内分位 + 20日相对强弱 (纯函数)。

    percentile: 末值比值在窗口内的分位 (0-100), 高位=该风格走极端, 交易员用于
    判断风格切换是否已到拥挤区; rel_chg: 分子与分母近 chg_days 日涨跌幅之差,
    正值=右侧风格 (如进攻/小盘) 占优。
    """
    ma_window = 20
    empty = {"available": False, "ratio": [], "ma20": [], "n": 0}
    if df_num.is_empty() or df_den.is_empty():
        return empty
    j = (
        df_num.select(["date", "close"])
        .join(df_den.select(["date", "close"]), on="date", how="inner", suffix="_den")
        .sort("date")
        .tail(window)
    )
    if j.is_empty() or j.height < 2:
        return empty
    num = j["close"].to_list()
    den = j["close_den"].to_list()
    ratio = [n / d for n, d in zip(num, den) if d]
    if not ratio:
        return empty
    base_r = ratio[0]
    rebased = [r / base_r * 100 for r in ratio]
    ma = pl.Series(rebased).rolling_mean(ma_window).round(4).to_list()
    last = rebased[-1]
    sorted_r = sorted(rebased)
    rank = sum(1 for r in sorted_r if r <= last)
    c = min(chg_days, len(num) - 1)
    num_chg = (num[-1] / num[-1 - c] - 1) * 100 if num[-1 - c] else None
    den_chg = (den[-1] / den[-1 - c] - 1) * 100 if den[-1 - c] else None
    return {
        "available": True,
        "dates": [d.isoformat() for d in j["date"].to_list()],
        "ratio": [round(r, 4) for r in rebased],
        "ma20": ma,
        "last_ratio": round(last, 4),
        "ratio_chg_pct": round((ratio[-1] / ratio[0] - 1) * 100, 2),
        "percentile": round(rank / len(sorted_r) * 100, 1),
        "num_chg_pct": round(num_chg, 2) if num_chg is not None else None,
        "den_chg_pct": round(den_chg, 2) if den_chg is not None else None,
        "n": j.height,
    }


def _compass_series(frames: dict[str, pl.DataFrame], window: int) -> dict:
    """多指数公共交易日 inner join 后各自 rebased 100 (纯函数)。

    公共日期对齐保证叠加图共享 x 轴 — 谁在上面谁就是窗口内强风格, 无需读数。"""
    if not frames:
        return {"available": False, "dates": [], "series": {}, "n": 0}
    joined: pl.DataFrame | None = None
    for symbol, df in frames.items():
        part = df.select(["date", "close"]).sort("date")
        joined = part.rename({"close": symbol}) if joined is None else joined.join(
            part.rename({"close": symbol}), on="date", how="inner"
        )
    if joined is None or joined.is_empty():
        return {"available": False, "dates": [], "series": {}, "n": 0}
    joined = joined.sort("date").tail(window)
    dates = [d.isoformat() for d in joined["date"].to_list()]
    series: dict[str, list[float]] = {}
    for symbol in frames:
        col = joined[symbol]
        base = float(col[0])
        if not base:
            continue
        series[symbol] = [round(v / base * 100, 4) for v in col.to_list()]
    return {"available": bool(series), "dates": dates, "series": series, "n": joined.height}


@router.get("/style_compass")
def market_style_compass(window: int = 250):
    """风格罗盘 — 参考指数组同基归一 + 两组风格比值 (事实性呈现, 零预测)。

    series: 券商/银行/中证2000/沪深300 四指数 rebased 100 (公共交易日);
    pairs: 券商/银行 (风险偏好) 与 中证2000/沪深300 (大小盘) 比值序列,
    各附 MA20 / 窗口内分位 / 近20日相对强弱。单指数缺数据时对应维度
    available=false, 不影响其余维度。"""
    if not (20 <= window <= 500):
        raise HTTPException(400, "window 需在 20..500")
    frames = {
        sym: load_index_daily(sym, _FULL_START, _FULL_END)
        for sym, _name in _STYLE_COMPASS_INDICES
    }
    available_frames = {s: df for s, df in frames.items() if not df.is_empty()}
    as_of = ""
    for df in available_frames.values():
        as_of = max(as_of, df["date"].max().isoformat())
    pairs = {}
    for p in _STYLE_COMPASS_PAIRS:
        num_sym, den_sym = p["numerator"][0], p["denominator"][0]
        res = _compass_pair(frames.get(num_sym, pl.DataFrame()), frames.get(den_sym, pl.DataFrame()), window)
        pairs[p["key"]] = {
            "label": p["label"],
            "left": p["left"],
            "right": p["right"],
            "numerator": {"symbol": p["numerator"][0], "name": p["numerator"][1]},
            "denominator": {"symbol": p["denominator"][0], "name": p["denominator"][1]},
            **res,
        }
    return {
        "window": window,
        "as_of": as_of,
        "names": {sym: name for sym, name in _STYLE_COMPASS_INDICES},
        "overlay": _compass_series(available_frames, window),
        "pairs": pairs,
    }


@router.get("/overview")
def market_overview(
    index_symbol: str = "000001.SH",
    year: int | None = None,
    all_history: bool = False,
):
    """Tab 0 总览仪表盘快照 (设计 §1.1) — 只呈现状态与统计事实, 零预测性文字。

    范围 (P4): 价格状态 / MA20 连续天数 / 量能水位 / 日线缠论笔方向 /
    未来 7 天固定日历 / 信号模块注册表。多级别缠论快照与宽度快照留后续。

    图表窗口 (year/all_history, 缺省=近250日, 保持既有契约):
      - year=YYYY: 只展示该自然年 K 线, 均线用该年之前的历史数据暖机;
      - all_history=true: 从本地数据最早日起的全历史;
      - 缺省: 最近 250 个交易日。
    快照卡片 (price/ma20_streak/volume/czsc) 始终按最新交易日口径, 不随窗口变化。
    """
    if year is not None and all_history:
        raise HTTPException(400, "year 与 all_history 不能同时指定")
    if year is not None and not (1990 <= year <= 2100):
        raise HTTPException(400, "year 需在 1990..2100")
    kline = load_index_daily(index_symbol, _FULL_START, _FULL_END)
    if kline.is_empty():
        raise HTTPException(404, f"本地无指数 {index_symbol} 日K数据")
    as_of = kline["date"].max()
    closes = kline["close"]

    ma = {w: closes.tail(w).mean() for w in (20, 60, 250)}
    latest = closes[-1]
    prev = closes[-2] if kline.height >= 2 else None

    # MA20 上/下方连续天数 (从尾部回数)
    d = kline.with_columns(pl.col("close").rolling_mean(20).alias("ma20")).drop_nulls(
        subset=["ma20"]
    )
    streak_above = None
    if d.height:
        above = (d["close"] >= d["ma20"]).to_list()
        streak = 0
        for flag in reversed(above):
            if flag == above[-1]:
                streak += 1
            else:
                break
        streak_above = {"above": bool(above[-1]), "days": streak}

    # 量能水位: 近5日成交额均值在最近 250 个 5日均值样本中的分位
    amt = (
        kline.with_columns(pl.col("amount").rolling_mean(5).alias("amt5"))
        .drop_nulls(subset=["amt5"])
        ["amt5"]
    )
    volume = None
    if amt.len() >= 2:
        samples = amt.tail(250)
        last5 = samples[-1]
        pctile = float((samples < last5).sum()) / (samples.len() - 1)
        level = (
            "extreme_high" if pctile >= 0.9
            else "extreme_low" if pctile <= 0.1
            else "normal"
        )
        volume = {
            "last_5d_amount": round(float(last5), 2),
            "percentile_250": round(pctile, 4),
            "level": level,
        }

    # 未来 7 天固定政策日历
    today = date.today()
    horizon = today + timedelta(days=7)
    upcoming = [
        c.to_dict()
        for c in events_store.load_fixed_calendar(_data_root())
        if today <= c.date <= horizon
    ]

    # 图表窗口 (v3-④ 总览图表化): OHLC + MA20/60 + 5日均额 + 窗口内事件旗标。
    # 均线先在全历史上滚动计算, 再按窗口裁剪 — 选某年时用该年之前的数据暖机,
    # 不出现"年初 20/60 根均线为空"的截断偏差。
    full = kline.with_columns(
        pl.col("close").rolling_mean(20).alias("ma20"),
        pl.col("close").rolling_mean(60).alias("ma60"),
        pl.col("amount").rolling_mean(5).alias("amt5"),
    )
    if all_history:
        win = full
        scope = "all"
        scope_year = None
    elif year is not None:
        win = full.filter(
            (pl.col("date") >= date(year, 1, 1)) & (pl.col("date") <= date(year, 12, 31))
        )
        if win.is_empty():
            raise HTTPException(404, f"{index_symbol} 在 {year} 年无日K数据")
        scope = "year"
        scope_year = year
    else:
        win = full.tail(250)
        scope = "recent250"
        scope_year = None
    win_dates = win["date"].to_list()
    win_start = win_dates[0]
    win_end = win_dates[-1]

    def _f(v) -> float | None:
        return None if v is None else round(float(v), 4)

    chart = {
        "dates": [d.isoformat() for d in win_dates],
        "ohlc": [
            [r["open"], r["close"], r["low"], r["high"]]
            for r in win.select(["open", "close", "low", "high"]).to_dicts()
        ],
        "ma20": [_f(v) for v in win["ma20"].to_list()],
        "ma60": [_f(v) for v in win["ma60"].to_list()],
        "amounts": [_f(v) for v in win["amount"].to_list()],
        "amt5": [_f(v) for v in win["amt5"].to_list()],
        "event_flags": [
            {"date": e.date.isoformat(), "title": e.title, "category": e.category}
            for e in events_store.load_events(_data_root())
            if events_store.is_countable(e) and win_start <= e.date <= win_end
        ],
    }

    first_year = kline["date"].min().year
    last_year = kline["date"].max().year
    available_years = list(range(last_year, first_year - 1, -1))

    return {
        "index_symbol": index_symbol,
        "as_of": as_of.isoformat(),
        "price": {
            "close": float(latest),
            "prev_close": None if prev is None else float(prev),
            "pct_change_pct": (
                None if prev is None or prev == 0
                else round((latest - prev) / prev * 100, 2)
            ),
            "ma20_dev_pct": None if ma[20] is None else round((latest - ma[20]) / ma[20] * 100, 2),
            "ma60_dev_pct": None if ma[60] is None else round((latest - ma[60]) / ma[60] * 100, 2),
            "ma250_dev_pct": None if ma[250] is None else round((latest - ma[250]) / ma[250] * 100, 2),
        },
        "ma20_streak": streak_above,
        "levels": _levels_payload(kline),
        "volume": volume,
        "czsc": {
            "daily_bi_direction": current_bi_direction(kline, index_symbol, as_of),
        },
        "upcoming": upcoming,
        "modules": describe_modules(),
        "scope": scope,
        "year": scope_year,
        "available_years": available_years,
        "chart_window": {
            "start": win_start.isoformat(),
            "end": win_end.isoformat(),
        },
        "chart": chart,
    }


@router.get("/events/series")
def event_series(
    event_id: str,
    index_symbol: str = "000001.SH",
):
    """单事件迷你路径 — 前5日→后60日归一化 (基期=事件前收盘=100), 供抽屉/扇形图。"""
    ev = next(
        (e for e in events_store.load_events(_data_root()) if e.id == event_id), None
    )
    if ev is None:
        raise HTTPException(404, f"事件不存在: {event_id}")
    kline = load_index_daily(index_symbol, _FULL_START, _FULL_END)
    res = series_from_dfs(ev, kline, None)
    if res is None:
        raise HTTPException(404, f"事件 {event_id} 超出 {index_symbol} K 线数据范围")
    return {"event": ev.to_dict(), "index_symbol": index_symbol, **res}


# ---------------------------------------------------------------------------
# 市场结构 breadth (v3-⑤) — 全市场逐日宽度序列
# ---------------------------------------------------------------------------


def _breadth_rows(df: pl.DataFrame, limit: int) -> list[dict]:
    out = df.tail(limit).with_columns(
        pl.col("pct_above_ma20").round(4),
        pl.col("pct_new_high_60d").round(4),
        pl.col("amount_pctile_250").round(4),
    )
    return [
        {
            "date": r["date"].isoformat(),
            "pct_above_ma20": r["pct_above_ma20"],
            "pct_new_high_60d": r["pct_new_high_60d"],
            "total_amount": r["total_amount"],
            "amount_pctile_250": (
                None if r["amount_pctile_250"] is None or r["amount_pctile_250"] != r["amount_pctile_250"]
                else r["amount_pctile_250"]
            ),
            "amount_level": r["amount_level"],
            "sample_count": r["sample_count"],
        }
        for r in out.to_dicts()
    ]


@router.get("/breadth")
def market_breadth(limit: int = 250):
    """市场结构 — 逐日宽度序列 (近 limit 日, 默认 250)。

    数据来自 data/research/breadth_daily.parquet (指纹缓存);
    不存在或指纹过期 (enriched 分区有更新) 时返回 404, 前端提示重建。"""
    df = _load_breadth(_data_root())
    if df is None or df.is_empty():
        raise HTTPException(404, "宽度序列未计算或已过期 — 请先 POST /api/market/breadth/rebuild")
    if limit < 1 or limit > df.height:
        limit = df.height
    rows = _breadth_rows(df, limit)
    return {
        "as_of": rows[-1]["date"],
        "total_days": df.height,
        "rows": rows,
    }


@router.post("/breadth/rebuild")
def market_breadth_rebuild():
    """全量重算宽度序列 (扫 enriched 全历史, 分钟级耗时, 显式触发)。"""
    df = _compute_breadth(_data_root())
    return {"as_of": df["date"].max().isoformat(), "total_days": df.height}


# ---------------------------------------------------------------------------
# 跨指数温度计 / 情绪周期 / 历史规律 / 轮动视图 (交易员视图 v4)
# ---------------------------------------------------------------------------


@router.get("/thermometer")
def market_thermometer():
    """跨指数温度计 — 9 大宽基指数横向对比矩阵。

    涨跌幅 (1/5/20/60日+年初至今) / 均线偏离 / 20日年化波动 / 量能分位,
    回答"现在是什么市、钱在大票还是小票、趋势还是背离"。
    """
    return compute_thermometer(_data_root())


# ---------------------------------------------------------------------------
# 沪深300 股债利差 (ERP) — 盈利收益率口径 + 股息率口径
# ---------------------------------------------------------------------------


@router.get("/equity_bond_spread")
def market_equity_bond_spread():
    """沪深300 股债利差 — 全历史序列 + 当前值 + 5y/10y/全历史分位与均值±σ。

    数据来自 data/research/equity_bond_spread.parquet (每日 17:05 刷新 / 手动刷新);
    未生成时返回 404, 前端提示刷新。零预测性: 只给数值与分位事实。
    """
    df = load_equity_bond_spread(_data_root())
    if df is None or df.is_empty():
        raise HTTPException(
            404,
            "股债利差数据未生成 — 请先 POST /api/market/equity_bond_spread/refresh",
        )
    return build_spread_payload(df, _load_spread_fingerprint(_data_root()))


@router.get("/equity_bond_spread/analysis")
def market_equity_bond_spread_analysis(
    tenor: str = Query("10y", pattern="^(5y|10y|30y)$", description="利差口径: 5y/10y/30y"),
    threshold: float = Query(6.0, ge=0.0, le=20.0, description="固定值上穿阈值 (%)"),
    pullback: float = Query(0.5, ge=0.0, le=5.0, description="再次触发所需回撤 (pp)"),
    reversal_pct: float = Query(20.0, ge=1.0, le=100.0, description="反转涨幅阈值 (%)"),
    mean_years: float = Query(2.5, ge=0.5, le=10.0, description="均值周期 (年)"),
    upper_sigma: float = Query(2.0, ge=0.1, le=5.0, description="上轨 σ 倍数"),
    lower_sigma: float = Query(2.0, ge=0.1, le=5.0, description="下轨 σ 倍数"),
    source: str = Query("all", pattern="^(all|fixed|band)$", description="信号来源"),
):
    """参数化股债利差信号分析 — 纯函数计算, 参数变化时由前端防抖请求。"""
    df = load_equity_bond_spread(_data_root())
    if df is None or df.is_empty():
        raise HTTPException(
            404,
            "股债利差数据未生成 — 请先 POST /api/market/equity_bond_spread/refresh",
        )
    try:
        return build_analysis_payload(
            df,
            tenor=tenor,
            threshold=threshold,
            pullback=pullback,
            reversal_pct=reversal_pct,
            mean_years=mean_years,
            upper_sigma=upper_sigma,
            lower_sigma=lower_sigma,
            source=source,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ---------------------------------------------------------------------------
# 大盘高低点择时 (valuation timing) — ERP 分位数 + 宽度/量能复合概率分
# ---------------------------------------------------------------------------


@router.get("/valuation_timing")
def market_valuation_timing(
    pctile_years: float = Query(5.0, ge=1.0, le=10.0, description="滚动分位窗口 (年)"),
    bottom_threshold: float = Query(70.0, ge=50.0, le=95.0, description="底部分触发阈值"),
    top_threshold: float = Query(70.0, ge=50.0, le=95.0, description="顶部分触发阈值"),
    rearm_level: float = Query(50.0, ge=0.0, le=90.0, description="回落重武装水位"),
    w_erp: float = Query(0.5, ge=0.0, le=1.0, description="ERP 分位权重"),
    w_breadth: float = Query(0.3, ge=0.0, le=1.0, description="宽度因子权重"),
    w_amount: float = Query(0.2, ge=0.0, le=1.0, description="量能确认权重"),
    strong_erp_level: float = Query(0.7, ge=0.5, le=0.95, description="强信号档: 底部 ERP 分位≥此值 / 顶部 ≤1−此值"),
):
    """大盘高低点概率分与买卖信号 — 纯函数实时派生, 参数变化时由前端防抖请求。

    底部分 = ERP 滚动分位 + 宽度恐慌 + 量能确认的加权合成 (0~100);
    顶部分 = ERP 低分位 + 宽度亢奋加权合成。分数上穿阈值触发信号并输出
    历史同分数前瞻胜率/收益分布 (无前视), 附 walk-forward 分段稳定性与参数网格。
    """
    spread_df = load_equity_bond_spread(_data_root())
    if spread_df is None or spread_df.is_empty():
        raise HTTPException(
            404,
            "股债利差数据未生成 — 请先 POST /api/market/equity_bond_spread/refresh",
        )
    try:
        from app.custom.market import breadth as _breadth
        from app.custom.market.valuation_timing import (
            TimingParams,
            build_valuation_timing_payload,
        )

        breadth_df = _breadth.load_breadth(_data_root())
        if breadth_df is None:
            parq = _breadth.breadth_path(_data_root())
            breadth_df = pl.read_parquet(parq) if parq.is_file() else None
        payload = build_valuation_timing_payload(
            spread_df,
            breadth_df,
            TimingParams(
                pctile_years=pctile_years,
                bottom_threshold=bottom_threshold,
                top_threshold=top_threshold,
                rearm_level=rearm_level,
                w_erp=w_erp,
                w_breadth=w_breadth,
                w_amount=w_amount,
                strong_erp_level=strong_erp_level,
            ),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return payload


@router.post("/equity_bond_spread/refresh")
def market_equity_bond_spread_refresh():
    """手动刷新股债利差数据 (与每日 17:05 定时任务同一函数, 进程内互斥)。

    单源失败沿用旧文件对应列; 无任何可用数据时返回 502。
    """
    try:
        return _refresh_equity_bond_spread(_data_root())
    except SpreadRefreshBusyError as exc:
        raise HTTPException(409, str(exc))
    except RuntimeError as exc:
        raise HTTPException(502, f"股债利差刷新失败: {exc}")


# 情绪周期透出列 (regime_history 的交易员子集; 列缺失时自动跳过)
_SENTIMENT_COLS = [
    "date", "phase", "state", "score",
    "limit_up", "limit_down", "broken_limit", "max_consecutive",
    "first_board", "ge2_count", "promo_rate", "seal_rate",
    "up_count", "down_count", "up_ratio", "above_ma20_pct",
    "index_pct", "total_amount",
]


def _sentiment_payload(df: pl.DataFrame | None, limit: int = 250) -> dict:
    """regime 时序 → 情绪周期 payload。空数据返回 available=False (前端给重算引导)。"""
    if df is None or df.is_empty():
        return {
            "available": False,
            "as_of": None,
            "rows": [],
            "current": None,
            "hint": "市场环境序列未回算 — 请先触发 POST /api/regime/recompute",
        }
    keep = [c for c in _SENTIMENT_COLS if c in df.columns]
    tail = df.select(keep).sort("date").tail(limit)
    rows = []
    for r in tail.to_dicts():
        r["date"] = str(r["date"])
        if r.get("phase"):
            r["phase_label"] = PHASE_LABELS.get(r["phase"], r["phase"])
        rows.append(r)
    return {"available": True, "as_of": rows[-1]["date"], "rows": rows, "current": rows[-1]}


@router.get("/sentiment")
def market_sentiment(limit: int = Query(250, ge=10, le=1000)):
    """情绪周期序列 — 薄接线 regime_history (连板梯队/涨跌家数/六阶段), 不重算。

    未回算时返回 available=False; 重算走既有 POST /api/regime/recompute。
    """
    df = load_regime_history(_data_root())
    return _sentiment_payload(df, limit)


@router.get("/patterns")
def list_patterns():
    """历史规律形态注册表 — 前端形态下拉与默认参数由此驱动。"""
    return {"patterns": describe_patterns()}


@router.get("/patterns/stats")
def pattern_stats_endpoint(
    index_symbol: str = "000001.SH",
    pattern: str = "extreme_low_volume",
    threshold: float | None = Query(None, ge=0.0, le=1.0, description="极端缩量分位阈值"),
    crash_pct: float | None = Query(None, ge=0.5, le=10.0, description="单日急跌幅度(%)"),
    require_volume_spike: bool = Query(False, description="急跌需伴极端放量(恐慌抛售)"),
    min_days: int | None = Query(None, ge=3, le=120, description="持续弱势/连续下跌天数"),
    cluster_gap: int = Query(5, ge=1, le=20, description="事件聚类间隔(交易日)"),
):
    """历史规律统计 — 独立事件聚类 + T+5/20/60 分布 + 无条件基准对照。"""
    if pattern not in PATTERN_DEFS:
        raise HTTPException(400, f"未知形态: {pattern} (可选: {'/'.join(PATTERN_DEFS)})")
    kline = load_index_daily(index_symbol, _FULL_START, _FULL_END)
    if kline.is_empty():
        raise HTTPException(404, f"本地无指数 {index_symbol} 日K数据")
    params: dict = {}
    if threshold is not None:
        params["threshold"] = threshold
    if crash_pct is not None:
        params["crash_pct"] = crash_pct
    if require_volume_spike:
        params["require_volume_spike"] = True
    if min_days is not None and pattern in ("prolonged_weakness", "down_streak"):
        params["min_days"] = min_days
    try:
        return compute_pattern_stats(kline, pattern, params or None, cluster_gap)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _rotation_view(res: dict, top_n: int = 10, drop_threshold: int = 30) -> dict:
    """轮动矩阵 → 新晋/持续/退潮三栏 (纯函数, 便于单测)。

    - 持续强势: 最新 Top-N 且全窗口平均排名 ≤ top_n*1.5
    - 新晋: 最新 Top-N 且 5 个交易日前排名在 drop_threshold 之外
    - 退潮: 5 个交易日前 Top-N 且最新排名跌出 drop_threshold
    """
    dates: list[str] = res.get("dates") or []
    cols: dict = res.get("columns") or {}
    base = {
        "available": False,
        "as_of": None,
        "past_ref": None,
        "kind_count": res.get("concept_count", 0),
        "top_n": top_n,
        "drop_threshold": drop_threshold,
        "persistent": [],
        "rising": [],
        "fading": [],
    }
    if not dates:
        return base

    def _rank_map(d: str) -> dict[str, int]:
        return {m: i + 1 for i, (m, _) in enumerate(cols[d])}

    latest = dates[0]
    past = dates[min(5, len(dates) - 1)]
    ranks_now = _rank_map(latest)
    ranks_past = _rank_map(past)

    mean_rank: dict[str, float] = {}
    for d in dates:
        for i, (m, _) in enumerate(cols[d]):
            mean_rank[m] = mean_rank.get(m, 0) + (i + 1)
    n_dates = len(dates)

    def _row(m: str, pct: float | None) -> dict:
        return {
            "member": m,
            "pct": None if pct is None else round(pct * 100, 2),
            "rank_now": ranks_now.get(m),
            "rank_past": ranks_past.get(m),
            "mean_rank": round(mean_rank.get(m, 0) / n_dates, 1),
        }

    top_now = cols[latest][:top_n]
    persistent = [
        _row(m, p) for m, p in top_now if mean_rank.get(m, 0) / n_dates <= top_n * 1.5
    ]
    rising = [_row(m, p) for m, p in top_now if ranks_past.get(m, 10**9) > drop_threshold]
    fading = [
        _row(m, p)
        for m, p in cols[past][:top_n]
        if ranks_now.get(m, 10**9) > drop_threshold
    ]
    return {
        **base,
        "available": True,
        "as_of": latest,
        "past_ref": past,
        "persistent": persistent,
        "rising": rising,
        "fading": fading,
    }


@router.get("/rotation")
def market_rotation(
    request: Request,
    days: int = Query(12, ge=7, le=30, description="最近 N 个交易日"),
    kind: str = Query("concept", pattern="concept|industry", description="维度: concept/industry"),
    level: int | None = Query(None, ge=1, le=3, description="行业层级(仅 kind=industry)"),
    top_n: int = Query(10, ge=3, le=30),
    drop_threshold: int = Query(30, ge=10, le=200),
):
    """轮动研究视图 — 薄包装 rps_rotation 矩阵, 输出新晋/持续/退潮三栏。"""
    from app.services.rps_rotation import build_rps_rotation

    res = build_rps_rotation(request.app.state.repo, days, kind, level)
    return _rotation_view(res, top_n, drop_threshold)
