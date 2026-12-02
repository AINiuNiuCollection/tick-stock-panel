"""跨指数温度计 — 核心宽基指数横向对比矩阵 (大盘研究页首屏)。

一次分区扫描读全部核心指数 (load_index_daily 逐 symbol 调用会反复扫
~8800 个分区目录的 mtime, 9 指数 × 8800 stat 不可接受), 按各指数最新
交易日输出:
  涨跌幅 (1/5/20/60 日 + 年初至今) / 均线偏离 (MA20/60/250, %) /
  20 日已实现波动率 (年化 %) / 量能水位 (5 日均额 250 日分位, 与
  /api/market/overview 量能口径一致)。

纯函数模块: 输入 data_root, 输出 dict; 不落盘不缓存 (单次请求只读
近 ~500 日历日的分区, 开销毫秒级)。缺数据的指数行内字段为 null,
前端显示 "—", 不阻断其余指数。
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import polars as pl

_PARTITION_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")

# 核心宽基: 大票→小票→成长/科创/北交, 覆盖交易员"钱在哪边"的完整光谱。
CORE_INDEXES: list[tuple[str, str]] = [
    ("000001.SH", "上证指数"),
    ("399001.SZ", "深证成指"),
    ("000300.SH", "沪深300"),
    ("000905.SH", "中证500"),
    ("000852.SH", "中证1000"),
    ("932000.SH", "中证2000"),
    ("399006.SZ", "创业板指"),
    ("000688.SH", "科创50"),
    ("899050.BJ", "北证50"),
]

# 回看日历天数: 覆盖 MA250 (≈365 日历日) + 年初至今基准 (上年末收盘) + 余量
LOOKBACK_CALENDAR_DAYS = 500

_PCTILE_WINDOW = 250
_AMT_SMOOTH = 5


def load_multi_index_daily(
    data_root: str | Path, symbols: list[str], start: date
) -> pl.DataFrame:
    """一次扫描读多个指数的日K (仅 date >= start 的分区)。

    返回列: symbol/date/close/amount, 按 symbol+date 排序; 无数据返回空表。
    """
    root = Path(data_root) / "kline_index_daily"
    if not root.exists():
        return pl.DataFrame()
    files: list[Path] = []
    for entry in sorted(root.iterdir()):
        m = _PARTITION_RE.match(entry.name)
        if not m or date.fromisoformat(m.group(1)) < start:
            continue
        f = entry / "part.parquet"
        if f.exists():
            files.append(f)
    if not files:
        return pl.DataFrame()
    try:
        df = pl.read_parquet(files, hive_partitioning=True)
    except TypeError:  # 旧版 polars 无该参数
        df = pl.read_parquet(files)
    if df["date"].dtype != pl.Date:
        df = df.with_columns(pl.col("date").str.to_date())
    return (
        df.filter(pl.col("symbol").is_in(symbols) & pl.col("close").is_not_null())
        .select(["symbol", "date", "close", "amount"])
        .sort(["symbol", "date"])
    )


def _pctile(samples: list[float], v: float) -> float:
    """v 在 samples 中的分位 (与 overview 量能水位同约定: 严格小于占比)。"""
    if len(samples) < 2:
        return 0.5
    return sum(1 for s in samples if s < v) / (len(samples) - 1)


def _symbol_stats(
    symbol: str, name: str, dates: list[date], closes: list[float], amounts: list[float]
) -> dict:
    """单指数温度计行; 无数据时全字段 null (除 symbol/name)。"""
    row: dict = {
        "symbol": symbol,
        "name": name,
        "date": None,
        "close": None,
        "pct_1d": None,
        "pct_5d": None,
        "pct_20d": None,
        "pct_60d": None,
        "pct_ytd": None,
        "ma20_dev": None,
        "ma60_dev": None,
        "ma250_dev": None,
        "vol_20d_ann": None,
        "amt_pctile_250": None,
        "amt_level": None,
    }
    n = len(closes)
    if n == 0:
        return row
    last = closes[-1]
    row["date"] = dates[-1].isoformat()
    row["close"] = round(last, 2)

    def _pct(k: int) -> float | None:
        if n > k and closes[-k - 1]:
            return round((last / closes[-k - 1] - 1) * 100, 2)
        return None

    row["pct_1d"] = _pct(1)
    row["pct_5d"] = _pct(5)
    row["pct_20d"] = _pct(20)
    row["pct_60d"] = _pct(60)

    # 年初至今: 基准 = 上一自然年最后一个收盘
    last_year = dates[-1].year
    prev_year_close = next(
        (c for d, c in zip(reversed(dates), reversed(closes)) if d.year < last_year),
        None,
    )
    if prev_year_close:
        row["pct_ytd"] = round((last / prev_year_close - 1) * 100, 2)

    for w in (20, 60, 250):
        if n >= w:
            ma = sum(closes[-w:]) / w
            if ma:
                row[f"ma{w}_dev"] = round((last - ma) / ma * 100, 2)

    # 20 日已实现波动率 (日收益标准差年化, %)
    if n >= 21:
        rets = [closes[i] / closes[i - 1] - 1 for i in range(n - 20, n)]
        m = sum(rets) / len(rets)
        var = sum((r - m) ** 2 for r in rets) / (len(rets) - 1)
        row["vol_20d_ann"] = round((var ** 0.5) * (252 ** 0.5) * 100, 1)

    # 量能水位: 5 日均额在最近 250 个 5 日均额样本中的分位 (与总览同口径)
    if len(amounts) >= _AMT_SMOOTH + 1:
        k = _AMT_SMOOTH
        means = [
            sum(amounts[i - k + 1 : i + 1]) / k for i in range(k - 1, len(amounts))
        ]
        samples = means[-_PCTILE_WINDOW:]
        if len(samples) >= 2:
            p = _pctile(samples, samples[-1])
            row["amt_pctile_250"] = round(p, 4)
            row["amt_level"] = (
                "extreme_high" if p >= 0.9 else "extreme_low" if p <= 0.1 else "normal"
            )
    return row


def compute_thermometer(
    data_root: str | Path,
    symbols: list[tuple[str, str]] | None = None,
    lookback_days: int = LOOKBACK_CALENDAR_DAYS,
) -> dict:
    """核心指数温度计矩阵。{"as_of": ..., "rows": [单指数行...]}"""
    symbols = symbols or CORE_INDEXES
    wanted = [s for s, _ in symbols]
    start = date.today() - timedelta(days=lookback_days)
    df = load_multi_index_daily(data_root, wanted, start)

    as_of: str | None = None
    rows: list[dict] = []
    for sym, name in symbols:
        if df.is_empty():
            sub_dates: list[date] = []
            sub_closes: list[float] = []
            sub_amounts: list[float] = []
        else:
            sub = df.filter(pl.col("symbol") == sym)
            sub_dates = sub["date"].to_list()
            sub_closes = [float(c) for c in sub["close"].to_list()]
            sub_amounts = [
                float(a) if a is not None else 0.0 for a in sub["amount"].to_list()
            ]
        row = _symbol_stats(sym, name, sub_dates, sub_closes, sub_amounts)
        if row["date"] and (as_of is None or row["date"] > as_of):
            as_of = row["date"]
        rows.append(row)
    return {"as_of": as_of, "rows": rows}
