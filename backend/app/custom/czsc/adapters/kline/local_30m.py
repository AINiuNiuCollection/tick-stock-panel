"""本地 30 分钟K分区数据源 — 读 sync_chanlun_30m.py 同步的 kline_30m parquet。

数据来源 (docs/chanlun_csv_source_design_2026-12-02.md):
    scripts/sync_chanlun_30m.py 把 chanlun-pro 本地缓存 (~/.chanlun_pro/klines/a)
    的股票 30m CSV 幂等合并进本工程自有分区 data/kline_30m/。运行时只读自有
    分区, 对 chanlun-pro 零依赖 (未安装/缓存被清均不影响已同步数据)。

覆盖面 (与链上其他源零交叠):
    - 仅 freq == "30分钟" 且 symbol 为 A 股股票 (SH=60/68, SZ=00/30);
    - 指数/ETF/北交所/无后缀代码/其余级别一律返回 None, 落回链上下一个源;
    - 指数 30m 刻意排除: chanlun 指数分钟 CSV 的 vol 列是派生垃圾列
      (vol = amount/100, 2026-12-02 实测 8 根 bar 恒成立), 指数日线由
      index_daily 源负责 (36 年深历史, 链首位)。

单位契约 (2026-12-02 实测, 600018 验证 amount/vol = 收盘价):
    chanlun 股票 30m CSV 的 vol 已是股、amount 已是元, 同步时原样透传零换算
    —— 与其日线 vol=手 (需 ×100) 不同, 严禁套用日线换算。

新鲜度: 分区最大日期距请求 end 超过 _MAX_STALE_DAYS 天 → None 让位网络源
(数据随同步停更而老化; 与 local_daily/index_daily 同款门)。
"""
from __future__ import annotations

import logging
import re
from datetime import date
from pathlib import Path

import polars as pl

from app.config import settings
from app.parquet import scan_parquet_compat

from .index_daily import INDEX_SYMBOLS

logger = logging.getLogger(__name__)

_MAX_STALE_DAYS = 4  # 分区最大日期距 end 的最大容差 (自然日), 与 index_daily 一致

_PARTITION_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")

# 两种输入格式: 本工程 "600018.SH" 与 chanlun 文件名前缀 "SH_600018"
_PROJECT_SYMBOL_RE = re.compile(r"^(\d{6})\.(SH|SZ)$")
_CHANLUN_PREFIX_RE = re.compile(r"^(SH|SZ)_(\d{6})$")

# A 股股票代码前缀族 × 交易所一致性白名单。ETF (51/15 族) 与指数天然不匹配:
# SH_000001 (上证指数) 的 "00" 不属 SH 族 → 拒绝; SZ_000001 (平安银行) 正常通过。
_STOCK_CODE_FAMILY: dict[str, tuple[str, ...]] = {"SH": ("60", "68"), "SZ": ("00", "30")}


def parse_stock_symbol(raw: str) -> tuple[str, str] | None:
    """校验 A 股股票代码 → (code, exchange); 非股票返回 None。

    运行时源与同步脚本共用 (单一实现, 避免两处规则漂移):
      - 接受本工程格式 "600018.SH" 与 chanlun 文件名前缀 "SH_600018";
      - 前缀族与交易所一致才接受: SH=60xxxx/68xxxx, SZ=00xxxx/30xxxx;
      - 无后缀/ETF/北交所/指数 (INDEX_SYMBOLS 黑名单双保险) 一律 None。
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    m = _PROJECT_SYMBOL_RE.match(raw)
    if m:
        code, ex = m.group(1), m.group(2)
    else:
        m = _CHANLUN_PREFIX_RE.match(raw)
        if not m:
            return None
        ex, code = m.group(1), m.group(2)
    if not code.startswith(_STOCK_CODE_FAMILY[ex]):
        return None
    if f"{code}.{ex}" in INDEX_SYMBOLS:
        return None
    return code, ex


class Local30mKlineSource:
    name = "local_30m"

    def __init__(self, root: Path | None = None) -> None:
        self._root = root or Path(settings.data_dir) / "kline_30m"

    def fetch(self, symbol: str, freq: str, start: date, end: date) -> pl.DataFrame | None:
        if freq != "30分钟":
            return None
        if not self._root.exists():
            return None
        if parse_stock_symbol(symbol) is None:
            # 无后缀代码刻意不做推断 (吸取 local 源静默落空排查教训):
            # 分区 symbol 均为带后缀精确值, 拒绝后由链下游处理。
            logger.debug("local_30m skip non-stock symbol: %s", symbol)
            return None
        try:
            return self._fetch_30m(symbol, start, end)
        except Exception as exc:  # noqa: BLE001 — 本地读失败静默降级到链下游
            logger.warning("local_30m fetch failed for %s: %s", symbol, exc)
            return None

    def _fetch_30m(self, symbol: str, start: date, end: date) -> pl.DataFrame | None:
        # 收集覆盖 [start, end] 的分区目录 (分区名 date=YYYY-MM-DD, 与
        # kline_index_daily 同构, 快照层 partition_probe 可直接指纹探测)
        files: list[Path] = []
        for entry in sorted(self._root.iterdir()):
            m = _PARTITION_RE.match(entry.name)
            if not m:
                continue
            d = date.fromisoformat(m.group(1))
            if start <= d <= end:
                part = entry / "part.parquet"
                if part.exists():
                    files.append(part)
        if not files:
            return None

        # 分区可能混存缺列/多列 schema, 用兼容扫描避免跨分区冲突
        df = scan_parquet_compat(files).collect()
        df = df.filter(
            (pl.col("symbol") == symbol)
            & (pl.col("dt").dt.date() >= start)
            & (pl.col("dt").dt.date() <= end)
        )
        if df.is_empty():
            return None

        # 新鲜度: 分区最大日期距 end 超过容差 → 同步停更, 交给网络源
        max_d = df["dt"].max().date()
        if (end - max_d).days > _MAX_STALE_DAYS:
            return None

        return df.select(["dt", "open", "high", "low", "close", "vol", "amount"]).sort("dt")
