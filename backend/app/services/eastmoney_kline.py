"""东方财富日K兜底取数 — push2his (指数/ETF + 股票 custom 源兜底)。

背景 (2026-12-07): TickFlow free-api 在企业网络被 MWG 针对性拦截
(直连/代理均恒 302 认证页), 指数/ETF 日K全 chunk 失败 → 修复任务
零行"成功" → 完整性门禁无限重建任务。东财 push2his 经华为代理实测
可用 (偶发 407/SSL 超时为间歇性, 由重试覆盖), 作为 tickflow 返回
空时的兜底数据源。

2026-12-08: 股票日K custom provider (扶摇等) 整体不可用 (流式异常或
0 行) 时, 经 kline_sync._daily_eastmoney_fallback 同样走本模块
逐标的兜底 (#265)。

口径契约 (CONTRIBUTING §3.1, 对齐 kline_sync.adjust=none):
  - fqt=0 不复权 — 项目内前复权一律由 indicators.pipeline 用本地因子计算;
  - f56 成交量单位为手, 与本项目日K契约(手)一致, 直接透传;
  - f57 成交额单位为元, 直接透传;
  - 输出经 kline_sync._normalize_daily 规范到 CANONICAL_DAILY_COLS。

代理: EASTMONEY_PROXY 三级优先 (对齐 BAOSTOCK_PROXY / FUYAO_PROXY 模式):
  1. EASTMONEY_PROXY=host:port — 显式指定
  2. EASTMONEY_PROXY=off/0/false — 显式禁用 (排障用)
  3. 未设置 → 系统代理探测 (getproxies; dev.ps1 的 NO_PROXY='*' 会失效,
     企业网络必须显式配置)
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta

import httpx
import polars as pl

from app.services import kline_sync

logger = logging.getLogger(__name__)

PROXY_ENV = "EASTMONEY_PROXY"

_API_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

_MAX_RETRIES = 3
_RETRY_BASE_DELAY = 1.0
_REQUEST_TIMEOUT = 10.0
# 逐标的请求节流 (公开接口, 避免高频封禁)。2026-12-07 实测: 企业代理
# (proxy.huawei.com) 在 0.15s 快连发约 100 请求后批量断连 (Server
# disconnected); MWG 按 ClientID 对 push2his 分类限流, >1000 请求的
# 补数任务 (ETF 全量 ~1800 只 / 股票全市场 ~5900 只) 按 1s 节流可持续
# 拉取 (3h ETF 补齐收敛于该口径); 限流窗口内任何节流都拒服务, 由
# 重试退避 + 下轮修复覆盖。
_SYMBOL_INTERVAL_S = 1.0

# symbol 后缀 → 东财 secid 市场前缀 (北交所东财归入沪市 secid=1,
# 与 custom/czsc/eastmoney_fallback._MARKET_PREFIX 同口径)
_MARKET_PREFIX: dict[str, int] = {
    ".SH": 1,
    ".SZ": 0,
    ".BJ": 1,
}


def resolve_proxy() -> str | None:
    """解析东财出网代理 (三级优先, 对齐 FUYAO_PROXY 模式)。None = 不注入。"""
    raw = os.environ.get(PROXY_ENV, "").strip()
    if raw.lower() in ("off", "0", "false", "none"):
        return None
    if not raw:
        try:
            import urllib.request

            raw = (
                urllib.request.getproxies().get("https")
                or urllib.request.getproxies().get("http")
                or ""
            ).strip()
        except Exception:
            raw = ""
        if not raw:
            return None
        logger.info("%s not set; using system proxy for eastmoney", PROXY_ENV)
    if "://" not in raw:
        raw = f"http://{raw}"
    return raw


def symbol_to_secid(symbol: str) -> str | None:
    """510300.SH → 1.510300; 159915.SZ → 0.159915。未知后缀返回 None。"""
    for suffix, market in _MARKET_PREFIX.items():
        if symbol.endswith(suffix):
            code = symbol[: -len(suffix)]
            if code.isdigit():
                return f"{market}.{code}"
            return None
    return None


def _parse_klines(symbol: str, klines: list) -> list[dict]:
    """东财 klines 字符串数组 ("date,open,close,high,low,volume,amount") → 行 dict。"""
    rows: list[dict] = []
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 7:
            logger.warning("eastmoney: skip malformed kline for %s: %s", symbol, line)
            continue
        try:
            rows.append({
                "symbol": symbol,
                "date": parts[0],
                "open": float(parts[1]),
                "close": float(parts[2]),
                "high": float(parts[3]),
                "low": float(parts[4]),
                "volume": float(parts[5]),
                "amount": float(parts[6]),
            })
        except (ValueError, IndexError):
            logger.warning("eastmoney: parse kline failed for %s: %s", symbol, line)
    return rows


def fetch_daily_kline(
    symbol: str,
    start_time: datetime,
    end_time: datetime,
    *,
    client: httpx.Client | None = None,
) -> pl.DataFrame:
    """单标的日K → CANONICAL_DAILY_COLS 契约 df。失败抛异常, 空数据返回空 df。

    重试仅覆盖传输层失败 (407/302 拦截页/SSL 超时/非 JSON 响应体) —
    企业代理偶发拦截重试可恢复; secid 无数据 (data=null) 是业务结果, 不重试。
    """
    secid = symbol_to_secid(symbol)
    if secid is None:
        raise ValueError(f"eastmoney: 无法映射 secid 的 symbol: {symbol}")

    params = {
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57",
        "klt": 101,   # 日K
        "fqt": 0,     # 不复权 (adjust=none 契约)
        "beg": start_time.strftime("%Y%m%d"),
        "end": end_time.strftime("%Y%m%d"),
        "lmt": 100000,
    }

    own_client = client is None
    if client is None:
        # verify=False 兼容企业代理自签名证书 (工程先例: fuyao/eastmoney_fallback)
        client = httpx.Client(
            timeout=_REQUEST_TIMEOUT, verify=False, proxy=resolve_proxy(),
            headers=_HEADERS,
        )

    last_exc: Exception | None = None
    try:
        for attempt in range(_MAX_RETRIES):
            try:
                resp = client.get(_API_URL, params=params)
                resp.raise_for_status()
                # 响应体可能是代理拦截页 (HTML) → json() 抛 ValueError, 归入重试
                try:
                    data = resp.json()
                except ValueError as exc:
                    body_preview = resp.text[:200] if resp.text else "(empty)"
                    logger.warning(
                        "eastmoney: %s 响应非 JSON (attempt %d/%d): %s; body: %s",
                        symbol, attempt + 1, _MAX_RETRIES, exc, body_preview,
                    )
                    last_exc = exc
                    if attempt < _MAX_RETRIES - 1:
                        time.sleep(_RETRY_BASE_DELAY * (2 ** attempt))
                        continue
                    raise RuntimeError(
                        f"eastmoney 取数失败 ({symbol}, 重试 {_MAX_RETRIES} 次): "
                        f"响应非 JSON; body: {body_preview}"
                    ) from exc
                payload = data.get("data")
                if not payload:
                    # secid 无数据 (退市/代码不存在) — 业务结果, 不重试
                    return pl.DataFrame()
                klines = payload.get("klines")
                if not isinstance(klines, list):
                    return pl.DataFrame()
                rows = _parse_klines(symbol, klines)
                if not rows:
                    return pl.DataFrame()
                df = kline_sync._normalize_daily(pl.DataFrame(rows))
                # 按日期窗口过滤 (东财可能返回略超范围的边界数据)
                if not df.is_empty():
                    df = df.filter(
                        (pl.col("date") >= start_time.date())
                        & (pl.col("date") <= end_time.date())
                    )
                return df
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                logger.warning(
                    "eastmoney: %s HTTP %s (attempt %d/%d)",
                    symbol, exc.response.status_code, attempt + 1, _MAX_RETRIES,
                )
            except httpx.RequestError as exc:
                last_exc = exc
                logger.warning(
                    "eastmoney: %s 请求失败 (attempt %d/%d): %s",
                    symbol, attempt + 1, _MAX_RETRIES, exc,
                )
            if attempt < _MAX_RETRIES - 1:
                time.sleep(_RETRY_BASE_DELAY * (2 ** attempt))
    finally:
        if own_client:
            client.close()

    raise RuntimeError(f"eastmoney 取数失败 ({symbol}, 重试 {_MAX_RETRIES} 次): {last_exc}")


def fetch_daily_batch(
    symbols: list[str],
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    *,
    on_progress: Callable[[int, int], None] | None = None,
) -> pl.DataFrame:
    """多标的日K兜底取数 → 合并 canonical df。单标的失败不连坐, 全失败返回空 df。

    on_progress(done, total): 每完成一只标的回调 (成功/失败/无法映射均计)。
    任务取消 (JobCancelledError 等 BaseException) 沿回调穿透, 不被单标的
    异常隔离吞掉 —— 全市场兜底 (~5900 只 × 1s 节流 ≈ 100 分钟) 必须可协作式终止。
    """
    if not symbols:
        return pl.DataFrame()
    end_dt = end_time or datetime.now()
    start_dt = start_time or (end_dt - timedelta(days=365))

    rows: list[pl.DataFrame] = []
    with httpx.Client(
        timeout=_REQUEST_TIMEOUT, verify=False, proxy=resolve_proxy(),
        headers=_HEADERS,
    ) as client:
        for i, symbol in enumerate(symbols):
            if symbol_to_secid(symbol) is None:
                logger.warning("eastmoney: 跳过无法映射 secid 的 symbol: %s", symbol)
                if on_progress is not None:
                    on_progress(i + 1, len(symbols))
                continue
            if i:
                time.sleep(_SYMBOL_INTERVAL_S)
            try:
                df = fetch_daily_kline(symbol, start_dt, end_dt, client=client)
            except Exception as e:  # noqa: BLE001
                logger.warning("eastmoney: %s 日K兜底失败: %s", symbol, e)
                if on_progress is not None:
                    on_progress(i + 1, len(symbols))
                continue
            if not df.is_empty():
                rows.append(df)
            if on_progress is not None:
                on_progress(i + 1, len(symbols))

    if not rows:
        return pl.DataFrame()
    return pl.concat(rows, how="vertical_relaxed")
