"""缠论买卖点回测信号物化.

将 czsc 分析产出的 B1/B2/B3/S1/S2/S3 买卖点转换为回测面板上的
``signal_czsc_*`` 布尔列. 信号日期按"确认日"口径:

- B1 在日线级别下优先使用区间套次级别背驰段结束日; 次级别源不可用时
  回退到本级别笔结束日. 周线/月线无次级别映射, 使用本级别笔结束日.
- B2/B3/S1/S2/S3 使用本级别笔结束日.

分析窗口与捕捉区间解耦 (2026-11-30): 笔/中枢结构计算恒用固定锚
(2015-01-01, 见 config.DAILY_ANALYSIS_ANCHOR), 与回测面板的捕捉区间
起点无关 — 捕捉区间只决定"看哪一段", 不再影响信号存在性 (消除窗口
形状幻影)。仅物化确认日落在捕捉区间内的信号。

信号日映射到该股票在回测面板中的首个不早于信号日的交易日.
"""
from __future__ import annotations

import logging
from bisect import bisect_left
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from threading import Lock
from typing import Any

import polars as pl

logger = logging.getLogger(__name__)

CZSC_SIGNAL_TYPES: tuple[str, ...] = ("B1", "B2", "B3", "S1", "S2", "S3")
CZSC_SIGNAL_COLUMNS: dict[str, str] = {
    signal_type: f"signal_czsc_{signal_type.lower()}"
    for signal_type in CZSC_SIGNAL_TYPES
}
CZSC_BACKTEST_FREQS: tuple[str, ...] = ("周线", "日线", "月线")
_DEFAULT_FREQ = "日线"
_MAX_WORKERS = 16

_ANALYZER: Any | None = None
_ANALYZER_LOCK = Lock()


def _get_analyzer():
    global _ANALYZER
    if _ANALYZER is None:
        with _ANALYZER_LOCK:
            if _ANALYZER is None:
                from app.custom.czsc.application.service import build_scan_analyzer

                _ANALYZER = build_scan_analyzer()
    return _ANALYZER


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text[:10]).date()
    except ValueError:
        return None


def _divergence_config(params: dict) -> Any:
    from app.custom.czsc.config import DivergenceConfig

    return DivergenceConfig(
        macd_area_mode=str(params.get("bs_macd_area_mode", "split")),
        use_dif=bool(params.get("bs_use_dif", True)),
        use_macd_area=bool(params.get("bs_use_macd_area", True)),
        divergence_logic=str(params.get("bs_divergence_logic", "and")),
        trend_overlap_mode=str(params.get("bs_trend_overlap_mode", "practical")),
        zs_pullback_base=str(params.get("bs_zs_pullback_base", "zg")),
        zs_pullback_min_depth=float(params.get("bs_zs_pullback_min_depth", 0.0)),
        zs_pullback_min_ratio=float(params.get("bs_zs_pullback_min_ratio", 0.02)),
        enable_interval_nest=False,
    ).normalized()


def _passes_hits(bp: Any, min_hits: int) -> bool:
    passes = list(getattr(bp, "divergence_pass", []) or [])
    bp_type = str(getattr(bp, "type", ""))
    if bp_type in ("B2", "B3", "S2", "S3") and not passes:
        return True
    return len(passes) >= min_hits


def _confirmation_date(
    bp: Any,
    *,
    symbol: str,
    freq: str,
    params: dict,
    analyzer: Any,
) -> date | None:
    point_date = _as_date(getattr(bp, "dt", None))
    if point_date is None:
        return None

    # 分型确认日: bi.range_edt = 构成终点分型的最后一根K线, 即"这天收盘后
    # 才能确认 dt 是笔终点"。dt(分型中心K线)当天不可能知道是极值点, 直接
    # 用 dt 当信号日会让回测提前 1~2 根K线入场 (前视偏差)。
    # confirm_dt 为空的旧对象/替身回退 dt, 保持兼容。
    confirm_date = _as_date(getattr(bp, "confirm_dt", None)) or point_date
    # 确认日不可能早于分型中心日, 异常数据兜底
    confirmed = max(point_date, confirm_date)

    if str(getattr(bp, "type", "")) != "B1":
        return confirmed
    if freq != _DEFAULT_FREQ or not bool(params.get("bs_b1_sub_confirm", True)):
        return confirmed
    verifier = getattr(analyzer, "nest_verifier", None)
    if verifier is None:
        return confirmed
    try:
        nest = verifier.verify(symbol, freq, point_date, "down")
    except Exception as exc:
        logger.debug("czsc B1 nest verify failed for %s: %s", symbol, exc)
        return confirmed
    if bool(getattr(nest, "confirmed", False)):
        sub_date = _as_date(getattr(nest, "sub_div_end", None))
        # 区间套确认与分型确认取更晚者 (两者都成立才算真正可确认)
        return max(confirmed, sub_date) if sub_date else confirmed
    if bool(getattr(nest, "source_unavailable", False)):
        return confirmed
    return None


def _analyze_symbol(
    symbol: str,
    *,
    end: date,
    freq: str,
    params: dict,
    wanted_types: tuple[str, ...],
) -> tuple[str, dict[str, list[date]]]:
    from app.custom.czsc.config import AnalyzeRequest

    analyzer = _get_analyzer()
    # 分析窗口与捕捉区间解耦 (2026-11-30): start 留空, service.with_defaults
    # 给日/周/月线补固定锚 2015-01-01 (DAILY_ANALYSIS_ANCHOR)。若把捕捉区间
    # (panel 捕捉起点) 当分析起点传下去, 分析头部随用户区间选择漂移, 中枢
    # 分解/趋势链判定随之翻转, 产生实盘不可得的"窗口形状幻影信号"
    # (002027 B1@2022-10-31 根因)。end 仍 = 捕捉区间末日 (数据末日)。
    request = AnalyzeRequest(
        symbol=symbol,
        freq=freq,
        start=None,
        end=end,
        features=("bs_points",),
        divergence=_divergence_config(params),
    )
    result = analyzer.analyze(request)
    min_hits = int(params.get("min_divergence_hits", 2) or 0)
    found: dict[str, list[date]] = {signal_type: [] for signal_type in wanted_types}
    for bp in result.get("bs_points") or []:
        signal_type = str(getattr(bp, "type", ""))
        if signal_type not in found:
            continue
        if not _passes_hits(bp, min_hits):
            continue
        confirmed = _confirmation_date(
            bp,
            symbol=symbol,
            freq=freq,
            params=params,
            analyzer=analyzer,
        )
        if confirmed is not None:
            found[signal_type].append(confirmed)
    return symbol, found


def _select_symbols(
    panel: pl.DataFrame,
    symbols: Iterable[str] | None,
    params: dict,
) -> list[str]:
    if symbols is None:
        selected = panel["symbol"].unique().to_list()
    else:
        selected = [str(symbol) for symbol in symbols if symbol]
    ordered = list(dict.fromkeys(str(symbol) for symbol in selected))
    max_symbols = int(params.get("max_symbols", 0) or 0)
    if max_symbols <= 0 or len(ordered) <= max_symbols:
        return ordered
    latest = panel["date"].max()
    if latest is not None and "amount" in panel.columns:
        ranked = (
            panel.filter(pl.col("date") == latest)
            .select("symbol", "amount")
            .sort("amount", descending=True, nulls_last=True)
            .head(max_symbols)["symbol"]
            .to_list()
        )
        if ranked:
            allowed = set(str(symbol) for symbol in ranked)
            trimmed = [symbol for symbol in ordered if symbol in allowed]
            if trimmed:
                return trimmed
    return ordered[:max_symbols]


def _panel_dates(panel: pl.DataFrame) -> dict[str, tuple[list[date], list[Any]]]:
    mapping: dict[str, list[Any]] = {}
    for symbol, value in panel.select("symbol", "date").unique().iter_rows():
        mapping.setdefault(str(symbol), []).append(value)
    result: dict[str, tuple[list[date], list[Any]]] = {}
    for symbol, values in mapping.items():
        values.sort(key=lambda item: _as_date(item) or date.min)
        normalized = [d for item in values if (d := _as_date(item)) is not None]
        result[symbol] = (normalized, values)
    return result


def _map_signal_date(
    dates: list[date],
    originals: list[Any],
    signal_date: date,
) -> Any | None:
    index = bisect_left(dates, signal_date)
    if index >= len(dates):
        return None
    return originals[index]


def materialize_czsc_signals(
    panel: pl.DataFrame,
    params: dict,
    wanted: Iterable[str],
    *,
    symbols: Iterable[str] | None = None,
) -> pl.DataFrame:
    if panel is None or panel.is_empty():
        return panel
    if "symbol" not in panel.columns or "date" not in panel.columns:
        return panel

    wanted_columns = {
        str(column) for column in wanted if str(column) in CZSC_SIGNAL_COLUMNS.values()
    }
    wanted_types = tuple(
        signal_type
        for signal_type, column in CZSC_SIGNAL_COLUMNS.items()
        if column in wanted_columns
    )
    if not wanted_types:
        return panel

    freq = str(params.get("czsc_freq") or _DEFAULT_FREQ)
    if freq not in CZSC_BACKTEST_FREQS:
        freq = _DEFAULT_FREQ

    selected_symbols = _select_symbols(panel, symbols, params)
    if not selected_symbols:
        for column in wanted_columns:
            panel = panel.with_columns(pl.lit(False).alias(column))
        return panel

    bounds = {
        str(row["symbol"]): _as_date(row["end"])
        for row in panel.group_by("symbol")
        .agg(pl.col("date").max().alias("end"))
        .iter_rows(named=True)
    }
    dates_by_symbol = _panel_dates(panel)

    analyzed: dict[str, dict[str, list[date]]] = {}
    workers = min(_MAX_WORKERS, len(selected_symbols))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {}
        for symbol in selected_symbols:
            end = bounds.get(symbol)
            if end is None:
                analyzed[symbol] = {signal_type: [] for signal_type in wanted_types}
                continue
            future = executor.submit(
                _analyze_symbol,
                symbol,
                end=end,
                freq=freq,
                params=params,
                wanted_types=wanted_types,
            )
            futures[future] = symbol
        for index, future in enumerate(as_completed(futures), start=1):
            symbol = futures[future]
            try:
                analyzed[symbol] = future.result()[1]
            except Exception as exc:
                logger.warning("czsc signal analysis failed for %s: %s", symbol, exc)
                analyzed[symbol] = {signal_type: [] for signal_type in wanted_types}
            if index % 50 == 0:
                logger.info(
                    "czsc signals materialized %d/%d symbols (freq=%s)",
                    index,
                    len(futures),
                    freq,
                )

    # 信号日 = 分型确认日(bi.range_edt, 见 _confirmation_date), 撮合层 T+1 开盘
    # 成交。两步叠加即"确认后可实盘执行"的最早时点, 无需额外延迟参数。
    hits: dict[tuple[str, Any], set[str]] = {}
    for symbol, by_type in analyzed.items():
        dates, originals = dates_by_symbol.get(symbol, ([], []))
        if not dates:
            continue
        # 防误映射 (2026-11-30): 分析窗口已解耦到 2015 固定锚, 会产出确认日
        # 早于捕捉区间首日的"区间外历史信号"。不加过滤时 _map_signal_date 的
        # bisect 会把它们误挂到捕捉区间第一根 K 线上 (凭空多出一个信号日)。
        capture_start = dates[0]
        for signal_type, signal_dates in by_type.items():
            column = CZSC_SIGNAL_COLUMNS[signal_type]
            for signal_date in signal_dates:
                if signal_date < capture_start:
                    continue
                panel_date = _map_signal_date(dates, originals, signal_date)
                if panel_date is None:
                    continue
                hits.setdefault((symbol, panel_date), set()).add(column)

    date_dtype = panel.schema["date"]
    rows = [
        {
            "symbol": symbol,
            "date": panel_date,
            **{column: column in columns for column in wanted_columns},
        }
        for (symbol, panel_date), columns in hits.items()
    ]
    if rows:
        signal_frame = pl.DataFrame(rows).with_columns(pl.col("date").cast(date_dtype))
    else:
        signal_frame = pl.DataFrame(
            schema={
                "symbol": panel.schema["symbol"],
                "date": date_dtype,
                **{column: pl.Boolean for column in wanted_columns},
            }
        )

    merged = (
        panel.with_row_index("__czsc_row_index__")
        .join(signal_frame, on=["symbol", "date"], how="left")
        .sort("__czsc_row_index__")
        .drop("__czsc_row_index__")
    )
    for column in wanted_columns:
        if column in merged.columns:
            merged = merged.with_columns(
                pl.col(column).fill_null(False).cast(pl.Boolean)
            )
        else:
            merged = merged.with_columns(pl.lit(False).alias(column))

    logger.info(
        "czsc signals: %d symbols, freq=%s, %d signal rows",
        len(selected_symbols),
        freq,
        len(rows),
    )
    return merged
