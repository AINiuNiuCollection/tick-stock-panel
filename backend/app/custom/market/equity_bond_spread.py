"""沪深300 股债利差 (ERP) — 盈利收益率口径 + 5/10/30 年国债口径 + 信号分析。

口径 (pp = 百分点):
    盈利收益率口径: erp_pe = (1 / PE_TTM) × 100 − 中国 N 年期国债到期收益率(%)
    股息率口径:     erp_dp = 沪深300股息率(%) − 中国10年期国债到期收益率(%)
    N ∈ {5, 10, 30}; 主口径 erp_pe 固定为 10 年国债 (兼容旧 payload / 今日焦点)。

数据源 (2026-12-28 实探结论):
    PE_TTM 历史  — Betalpha 倍发金融数据库 app_bm_macro_csi300_pettm
                   (POST /api/v1/macro-values/series, X-API-Key; 2005-04-08 起日频)
                   未配置 BETALPHA_API_KEY 或抓取失败时回退中证指数官网 indexCsiDsPe
                   (2011-06-28 起日频, 字段 peg; 含节假日重复填充行, 对齐时剔除)
    国债收益率   — 东财数据中心 RPTA_WEB_TREASURYYIELD
                   (EMM00166462=5Y, EMM00166466=10Y, EMM00166469=30Y, 日频; 2005 起)
    股息率 DP    — 中证指数官网 /csindex-home/data-service/indexValuation
                   (仅最新交易日快照, 无公开历史接口 → 自首次抓取日起逐日累积, 起点页面标注)
    沪深300 收盘 — 中证指数官网 /csindex-home/perf/index-perf
                   (字段 close; 2005 起, 供上下两幅「指数与利差」图使用)
    baostock 无法提供指数 PE/股息率/国债收益率 (指数估值字段恒 0 且无利率接口), 故不使用。

布林带 (payload 计算): erp_pe 的 20 日滚动均值 ± 2×滚动标准差 (样本标准差 n-1),
    前 19 个样本无带 (null); 仅统计描述, 不构成方向判断。
均线 (payload 计算): erp_pe 的 20/60/250 日滚动均值, 样本不足或窗口含空值为 null。

信号分析 (build_analysis_payload, 纯函数):
    固定值上穿 / 上穿上轨 / 下穿下轨三类信号, 各自带回调滞后重新武装;
    均值/上下轨 = 所选周期 (mean_years×250 个交易日) 滚动均值 ± sigma×样本标准差;
    同日多类信号合并为一个信号日; 到见顶 = 利差见顶, 反转/底部按信号后指数收盘计算。

存储: data/research/equity_bond_spread.parquet + equity_bond_spread_fingerprint.json
    原子写 (tmp + os.replace); 单源抓取失败时沿用旧文件对应列, 不丢历史。

对齐规则 (纯函数 build_spread_frame):
    交易日历 = (PE 日 ∩ 国债日) ∪ (本地指数交易日 ∩ PE 日)
    → csindex 节假日重复填充行被剔除;
    真实交易日国债缺失按前值填充, 连续缺失 > 3 个交易日则该日不可用。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import polars as pl

from app import secrets_store
from app.services.eastmoney_kline import resolve_proxy

logger = logging.getLogger(__name__)

RESEARCH_SUBDIR = "research"
SPREAD_FNAME = "equity_bond_spread.parquet"
FINGERPRINT_FNAME = "equity_bond_spread_fingerprint.json"

_CSI_INDEX_CODE = "000300"
_CSI_INDEX_NAME = "沪深300"
_CSI_PE_URL = "https://www.csindex.com.cn/csindex-home/perf/indexCsiDsPe"
_CSI_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
_CSI_VALUATION_URL = "https://www.csindex.com.cn/csindex-home/data-service/indexValuation"
_PERF_START_DATE = "20050101"

_BETALPHA_SERIES_URL = "https://mesh.betalpha.com/api/v1/macro-values/series"
_BETALPHA_PE_CODE = "app_bm_macro_csi300_pettm"
_BETALPHA_START_DATE = date(2005, 4, 8)
_BETALPHA_PAGE_LIMIT = 100
_BETALPHA_MAX_PAGES = 300
_BETALPHA_INCREMENTAL_LOOKBACK_DAYS = 14
_BETALPHA_ENV_KEY = "BETALPHA_API_KEY"
_BETALPHA_SECRET_FIELD = "betalpha_api_key"

_EM_YIELD_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_EM_YIELD_REPORT = "RPTA_WEB_TREASURYYIELD"
_EM_YIELD_FIELDS: dict[str, str] = {
    "cn5y": "EMM00166462",
    "cn10y": "EMM00166466",
    "cn30y": "EMM00166469",
}
# 国债从 2005 年初拉取以覆盖 PE 首日 (东财 filter 显著减少分页)
_YIELD_START_DATE = "2005-01-01"

_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_REQUEST_TIMEOUT = 20.0
_MAX_RETRIES = 3
_RETRY_BASE_DELAY = 1.0
_PAGE_SIZE = 500
_MAX_YIELD_FILL_GAP = 3  # 国债连续缺失超过 3 个交易日则该日不可用
_BOLL_WINDOW = 20
_BOLL_K = 2.0
_MA_WINDOWS: tuple[int, ...] = (20, 60, 250)

_WINDOWS: tuple[tuple[str, int | None], ...] = (("5y", 5), ("10y", 10), ("all", None))

_TENOR_FIELDS: dict[str, tuple[str, str]] = {
    "5y": ("cn5y", "erp_pe_5y"),
    "10y": ("cn10y", "erp_pe"),
    "30y": ("cn30y", "erp_pe_30y"),
}
_TENOR_LABELS: dict[str, str] = {"5y": "5年国债", "10y": "10年国债", "30y": "30年国债"}
_SIGNAL_TYPES: tuple[str, ...] = ("fixed_up", "upper_band_up", "lower_band_down")
_SIGNAL_SOURCES: tuple[str, ...] = ("all", "fixed", "band")
_MEAN_TRADING_DAYS_PER_YEAR = 250

SOURCES = {
    "pe_ttm": "Betalpha 倍发金融数据库 app_bm_macro_csi300_pettm (沪深300 滚动市盈率, 2005-04-08 起; 无 BETALPHA_API_KEY 时回退中证指数官网 indexCsiDsPe 2011-06-28 起)",
    "cn10y": "东方财富 RPTA_WEB_TREASURYYIELD · EMM00166462/EMM00166466/EMM00166469 (中债 5/10/30 年期国债到期收益率)",
    "dp": "中证指数官网 indexValuation (沪深300 股息率, 最新快照逐日累积)",
    "hs300_close": "中证指数官网 index-perf (沪深300 收盘点位, 2005 起)",
}

_SPREAD_SCHEMA = {
    "date": pl.Date,
    "pe_ttm": pl.Float64,
    "earnings_yield": pl.Float64,
    "cn5y": pl.Float64,
    "cn10y": pl.Float64,
    "cn30y": pl.Float64,
    "erp_pe": pl.Float64,
    "erp_pe_5y": pl.Float64,
    "erp_pe_30y": pl.Float64,
    "dp": pl.Float64,
    "erp_dp": pl.Float64,
    "hs300_close": pl.Float64,
}

_refresh_lock = threading.Lock()


class SpreadRefreshBusyError(RuntimeError):
    """已有刷新在进行中 (进程内互斥)。"""


def research_dir(data_root: str | Path) -> Path:
    return Path(data_root) / RESEARCH_SUBDIR


def spread_path(data_root: str | Path) -> Path:
    return research_dir(data_root) / SPREAD_FNAME


def _fingerprint_path(data_root: str | Path) -> Path:
    return research_dir(data_root) / FINGERPRINT_FNAME


# ---------------------------------------------------------------------------
# HTTP + 解析 (解析函数为纯函数, 便于单测)
# ---------------------------------------------------------------------------


def _make_client(client: httpx.Client | None) -> httpx.Client:
    if client is not None:
        return client
    # verify=False 兼容企业代理自签名证书 (工程先例: eastmoney_kline / fuyao)
    return httpx.Client(
        timeout=_REQUEST_TIMEOUT,
        verify=False,
        proxy=resolve_proxy(),
        headers=_HEADERS,
    )


def _get_json(client: httpx.Client, url: str, params: dict | None = None) -> dict:
    """带退避重试的 GET JSON — 代理偶发拦截/超时由重试覆盖。"""
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES):
        try:
            resp = client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < _MAX_RETRIES - 1:
                time.sleep(_RETRY_BASE_DELAY * (2 ** attempt))
    raise RuntimeError(f"请求失败 ({url}): {last_exc}") from last_exc


def _post_json(
    client: httpx.Client,
    url: str,
    payload: dict,
    headers: dict[str, str] | None = None,
) -> dict:
    """带退避重试的 POST JSON; 4xx (鉴权/参数错误) 不重试。"""
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES):
        try:
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as exc:
            last_exc = exc
            if exc.response.status_code in (400, 401, 403, 404, 422):
                break
            if attempt < _MAX_RETRIES - 1:
                time.sleep(_RETRY_BASE_DELAY * (2 ** attempt))
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < _MAX_RETRIES - 1:
                time.sleep(_RETRY_BASE_DELAY * (2 ** attempt))
    raise RuntimeError(f"请求失败 ({url}): {last_exc}") from last_exc


def parse_pe_payload(payload: dict) -> pl.DataFrame:
    """csindex indexCsiDsPe 响应 → DataFrame[date, pe_ttm] (非法/非正 PE 跳过)。"""
    rows: list[dict] = []
    for item in payload.get("data") or []:
        td = str(item.get("tradeDate") or "")
        v = item.get("peg")
        if len(td) != 8 or v is None:
            continue
        try:
            d = date(int(td[:4]), int(td[4:6]), int(td[6:8]))
            pe = float(v)
        except (TypeError, ValueError):
            continue
        if pe <= 0:
            continue
        rows.append({"date": d, "pe_ttm": pe})
    if not rows:
        return pl.DataFrame(schema={"date": pl.Date, "pe_ttm": pl.Float64})
    return (
        pl.DataFrame(rows, schema={"date": pl.Date, "pe_ttm": pl.Float64})
        .unique(subset=["date"], keep="last")
        .sort("date")
    )


def parse_yield_payload(payload: dict) -> pl.DataFrame:
    """东财 RPTA_WEB_TREASURYYIELD 单页响应 → DataFrame[date, cn5y, cn10y, cn30y]。"""
    data = (payload.get("result") or {}).get("data") or []
    rows: list[dict] = []
    for item in data:
        sd = str(item.get("SOLAR_DATE") or "")[:10]
        if len(sd) != 10:
            continue
        try:
            d = date.fromisoformat(sd)
        except (TypeError, ValueError):
            continue
        row: dict = {"date": d}
        has_value = False
        for col, field in _EM_YIELD_FIELDS.items():
            raw = item.get(field)
            if raw is None:
                row[col] = None
                continue
            try:
                row[col] = float(raw)
                has_value = True
            except (TypeError, ValueError):
                row[col] = None
        if has_value:
            rows.append(row)
    schema = {
        "date": pl.Date,
        "cn5y": pl.Float64,
        "cn10y": pl.Float64,
        "cn30y": pl.Float64,
    }
    if not rows:
        return pl.DataFrame(schema=schema)
    return pl.DataFrame(rows, schema=schema).sort("date")


def parse_betalpha_pe_payload(payload: dict) -> tuple[pl.DataFrame, str | None]:
    """Betalpha macro-values/series 响应 → (DataFrame[date, pe_ttm], next_cursor)。

    响应信封 {"success": true, "data": {...}}; 兼容 points/items/values/series 列表,
    next_cursor 位于 data 或顶层。非法/非正 PE 跳过。
    """
    if isinstance(payload, dict) and payload.get("success") is False:
        msg = payload.get("message") or payload.get("error") or "未知错误"
        raise RuntimeError(f"Betalpha 返回失败: {msg}")
    data = payload.get("data") if isinstance(payload, dict) else None
    points: list = []
    cursor: str | None = None
    if isinstance(data, list):
        points = data
        cursor = payload.get("next_cursor")
    elif isinstance(data, dict):
        for key in ("points", "items", "values", "series"):
            value = data.get(key)
            if isinstance(value, list):
                points = value
                break
        cursor = data.get("next_cursor") or payload.get("next_cursor")
        if not cursor:
            pagination = data.get("pagination")
            if isinstance(pagination, dict):
                cursor = pagination.get("next_cursor")
    if not isinstance(cursor, str) or not cursor:
        cursor = None
    rows: list[dict] = []
    for item in points:
        if not isinstance(item, dict):
            continue
        sd = str(
            item.get("date")
            or item.get("trade_date")
            or item.get("observation_date")
            or ""
        )[:10]
        raw = item.get("value")
        if raw is None:
            raw = item.get("val")
        if len(sd) != 10 or raw is None:
            continue
        try:
            d = date.fromisoformat(sd)
            pe = float(raw)
        except (TypeError, ValueError):
            continue
        if pe <= 0:
            continue
        rows.append({"date": d, "pe_ttm": pe})
    schema = {"date": pl.Date, "pe_ttm": pl.Float64}
    if not rows:
        return pl.DataFrame(schema=schema), cursor
    df = (
        pl.DataFrame(rows, schema=schema)
        .unique(subset=["date"], keep="last")
        .sort("date")
    )
    return df, cursor


def parse_valuation_snapshot(
    payload: dict, index_name: str = _CSI_INDEX_NAME
) -> dict | None:
    """csindex indexValuation 响应 → 最新快照 {date, pe_ttm, dp} (目标指数缺 dp 时 dp=None)。"""
    data = payload.get("data") or {}
    td = str(data.get("tradeDate") or "")
    if len(td) != 8:
        return None
    try:
        d = date(int(td[:4]), int(td[4:6]), int(td[6:8]))
    except (TypeError, ValueError):
        return None
    for item in data.get("indexValuations") or []:
        if item.get("indexName") != index_name:
            continue
        dp = item.get("dp")
        peg = item.get("peg")
        return {
            "date": d,
            "pe_ttm": float(peg) if peg is not None else None,
            "dp": float(dp) if dp is not None else None,
        }
    return None


def parse_perf_payload(payload: dict) -> pl.DataFrame:
    """csindex index-perf 响应 → DataFrame[date, hs300_close] (非法/非正收盘跳过)。"""
    rows: list[dict] = []
    for item in payload.get("data") or []:
        td = str(item.get("tradeDate") or "")
        v = item.get("close")
        if len(td) != 8 or v is None:
            continue
        try:
            d = date(int(td[:4]), int(td[4:6]), int(td[6:8]))
            close = float(v)
        except (TypeError, ValueError):
            continue
        if close <= 0:
            continue
        rows.append({"date": d, "hs300_close": close})
    if not rows:
        return pl.DataFrame(schema={"date": pl.Date, "hs300_close": pl.Float64})
    return (
        pl.DataFrame(rows, schema={"date": pl.Date, "hs300_close": pl.Float64})
        .unique(subset=["date"], keep="last")
        .sort("date")
    )


def fetch_csi300_pe_history(*, client: httpx.Client | None = None) -> pl.DataFrame:
    """中证指数官网 — 沪深300 PE_TTM 全历史 (2011-06-28 起, Betalpha 回退源)。"""
    own = client is None
    c = _make_client(client)
    try:
        payload = _get_json(c, _CSI_PE_URL, {"indexCode": _CSI_INDEX_CODE})
    finally:
        if own:
            c.close()
    df = parse_pe_payload(payload)
    if df.is_empty():
        raise RuntimeError("中证指数 PE_TTM 历史返回空")
    return df


def resolve_betalpha_key() -> str:
    """Betalpha API Key: secrets.json (界面配置) 优先, 回退 BETALPHA_API_KEY 环境变量。"""
    return secrets_store.get_env_backed_secret(_BETALPHA_SECRET_FIELD, _BETALPHA_ENV_KEY)


def probe_betalpha_key(
    api_key: str, *, client: httpx.Client | None = None
) -> tuple[bool, str]:
    """用候选 Key 实探 Betalpha 沪深300 PE 指标 — 设置页「测试并保存」先探后存。"""
    key = (api_key or "").strip()
    if not key:
        return False, "API Key 为空"
    body = {
        "indicator_code": _BETALPHA_PE_CODE,
        "start_date": _BETALPHA_START_DATE.isoformat(),
        "end_date": (date.today() + timedelta(days=1)).isoformat(),
        "limit": 5,
    }
    own = client is None
    c = _make_client(client)
    try:
        payload = _post_json(
            c, _BETALPHA_SERIES_URL, body, headers={"X-API-Key": key}
        )
        part, _ = parse_betalpha_pe_payload(payload)
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "401" in text:
            return False, "API Key 无效或已过期 (401)"
        if "403" in text:
            return False, "API Key 无权限访问该指标 (403)"
        return False, f"连接失败: {text}"
    finally:
        if own:
            c.close()
    if part.is_empty():
        return False, "接口返回成功但无有效数据点"
    return True, f"连接成功（返回 {part.height} 条样本，最新 {part['date'].max()}）"


def fetch_betalpha_csi300_pe_history(
    *, client: httpx.Client | None = None, start_date: date | None = None
) -> pl.DataFrame:
    """Betalpha — 沪深300 PE_TTM 全历史 (2005-04-08 起, 需 BETALPHA_API_KEY)。"""
    key = resolve_betalpha_key()
    if not key:
        raise RuntimeError(f"未配置 {_BETALPHA_ENV_KEY}")
    start = (start_date or _BETALPHA_START_DATE).isoformat()
    end = (date.today() + timedelta(days=1)).isoformat()
    own = client is None
    c = _make_client(client)
    frames: list[pl.DataFrame] = []
    try:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_BETALPHA_MAX_PAGES):
            body: dict = {
                "indicator_code": _BETALPHA_PE_CODE,
                "start_date": start,
                "end_date": end,
                "limit": _BETALPHA_PAGE_LIMIT,
            }
            if cursor:
                body["cursor"] = cursor
            payload = _post_json(
                c, _BETALPHA_SERIES_URL, body, headers={"X-API-Key": key}
            )
            part, cursor = parse_betalpha_pe_payload(payload)
            if not part.is_empty():
                frames.append(part)
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
    finally:
        if own:
            c.close()
    if not frames:
        raise RuntimeError("Betalpha 沪深300 PE_TTM 返回空")
    return pl.concat(frames).unique(subset=["date"], keep="last").sort("date")


def fetch_cn_yields(*, client: httpx.Client | None = None) -> pl.DataFrame:
    """东财数据中心 — 中债 5/10/30 年期国债到期收益率 (2005 年至今, 分页拉全)。"""
    own = client is None
    c = _make_client(client)
    frames: list[pl.DataFrame] = []
    columns = "SOLAR_DATE," + ",".join(_EM_YIELD_FIELDS.values())
    try:
        page = 1
        pages = 1
        while page <= pages:
            payload = _get_json(
                c,
                _EM_YIELD_URL,
                {
                    "reportName": _EM_YIELD_REPORT,
                    "columns": columns,
                    "sortColumns": "SOLAR_DATE",
                    "sortTypes": "1",
                    "filter": f"(SOLAR_DATE>='{_YIELD_START_DATE}')",
                    "pageSize": _PAGE_SIZE,
                    "pageNumber": page,
                },
            )
            result = payload.get("result") or {}
            pages = int(result.get("pages") or 0)
            part = parse_yield_payload(payload)
            if not part.is_empty():
                frames.append(part)
            if not result.get("data"):
                break
            page += 1
    finally:
        if own:
            c.close()
    if not frames:
        raise RuntimeError("东财国债收益率返回空")
    return pl.concat(frames).unique(subset=["date"], keep="last").sort("date")


def fetch_csi300_valuation_snapshot(*, client: httpx.Client | None = None) -> dict | None:
    """中证指数官网 — 沪深300 最新估值快照 (含股息率 dp)。"""
    own = client is None
    c = _make_client(client)
    try:
        payload = _get_json(c, _CSI_VALUATION_URL)
    finally:
        if own:
            c.close()
    return parse_valuation_snapshot(payload)


def fetch_csi300_close_history(*, client: httpx.Client | None = None) -> pl.DataFrame:
    """中证指数官网 — 沪深300 收盘点位全历史 (与 PE 同源, 供比对图使用)。"""
    own = client is None
    c = _make_client(client)
    try:
        end = (date.today() + timedelta(days=1)).strftime("%Y%m%d")
        payload = _get_json(
            c,
            _CSI_PERF_URL,
            {"indexCode": _CSI_INDEX_CODE, "startDate": _PERF_START_DATE, "endDate": end},
        )
    finally:
        if own:
            c.close()
    df = parse_perf_payload(payload)
    if df.is_empty():
        raise RuntimeError("中证指数 index-perf 返回空")
    return df


# ---------------------------------------------------------------------------
# 对齐与计算 (纯函数)
# ---------------------------------------------------------------------------


def load_local_trading_calendar(data_root: str | Path) -> list[date]:
    """本地指数日K分区日期 (只扫目录名不读 parquet); 目录缺失返回 []。"""
    root = Path(data_root) / "kline_index_daily"
    if not root.is_dir():
        return []
    out: list[date] = []
    for entry in root.iterdir():
        name = entry.name
        if not name.startswith("date="):
            continue
        try:
            out.append(date.fromisoformat(name[5:]))
        except ValueError:
            continue
    return sorted(out)


def _forward_fill(
    by_date: dict[date, float], dates: list[date]
) -> dict[date, float | None]:
    """按交易日序列前值填充; 连续缺失 > _MAX_YIELD_FILL_GAP 后失效。"""
    out: dict[date, float | None] = {}
    last: float | None = None
    gap = 0
    for d in dates:
        if d in by_date:
            last = by_date[d]
            gap = 0
        elif last is not None:
            gap += 1
            if gap > _MAX_YIELD_FILL_GAP:
                last = None
        out[d] = last
    return out


def build_spread_frame(
    pe_df: pl.DataFrame,
    yield_df: pl.DataFrame,
    dp_df: pl.DataFrame | None = None,
    trading_calendar: list[date] | None = None,
    close_df: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """按交易日对齐 PE/国债/股息率/收盘点位并计算 5/10/30 年股债利差 (纯函数)。

    交易日历 = (PE日 ∩ 国债日) ∪ (本地交易日 ∩ PE日):
      - csindex PE 在节假日会重复填充, 这些日期不在国债日也不在本地交易日 → 剔除;
      - 真实交易日国债缺失按前值填充, 连续缺失 > _MAX_YIELD_FILL_GAP 个交易日则该日不可用。
    输出列: date/pe_ttm/earnings_yield/cn5y/cn10y/cn30y/erp_pe/erp_pe_5y/erp_pe_30y/
            dp/erp_dp/hs300_close (无 DP / 无收盘点位 / 无对应期限时对应列为 null)。
    """
    pe_by: dict[date, float] = {}
    if pe_df is not None and not pe_df.is_empty():
        pe_by = {
            d: float(v)
            for d, v in zip(pe_df["date"].to_list(), pe_df["pe_ttm"].to_list())
            if v is not None
        }
    y_by: dict[str, dict[date, float]] = {col: {} for col in _EM_YIELD_FIELDS}
    if yield_df is not None and not yield_df.is_empty():
        for col in _EM_YIELD_FIELDS:
            if col not in yield_df.columns:
                continue
            y_by[col] = {
                d: float(v)
                for d, v in zip(yield_df["date"].to_list(), yield_df[col].to_list())
                if v is not None
            }
    yield_dates: set[date] = set()
    for col in _EM_YIELD_FIELDS:
        yield_dates.update(y_by[col])
    dp_by: dict[date, float] = {}
    if dp_df is not None and not dp_df.is_empty():
        dp_by = {
            d: float(v)
            for d, v in zip(dp_df["date"].to_list(), dp_df["dp"].to_list())
            if v is not None
        }
    close_by: dict[date, float] = {}
    if close_df is not None and not close_df.is_empty():
        close_by = {
            d: float(v)
            for d, v in zip(close_df["date"].to_list(), close_df["hs300_close"].to_list())
            if v is not None
        }

    cal: set[date] = set(pe_by) & yield_dates
    for d in trading_calendar or []:
        if d in pe_by:
            cal.add(d)
    dates = sorted(cal)
    filled = {col: _forward_fill(y_by[col], dates) for col in _EM_YIELD_FIELDS}

    rows: list[dict] = []
    for d in dates:
        y5 = filled["cn5y"].get(d)
        y10 = filled["cn10y"].get(d)
        y30 = filled["cn30y"].get(d)
        if y5 is None and y10 is None and y30 is None:
            continue
        pe = pe_by[d]
        if pe <= 0:
            continue
        ey = 100.0 / pe
        dp = dp_by.get(d)
        close = close_by.get(d)
        rows.append(
            {
                "date": d,
                "pe_ttm": round(pe, 4),
                "earnings_yield": round(ey, 4),
                "cn5y": round(y5, 4) if y5 is not None else None,
                "cn10y": round(y10, 4) if y10 is not None else None,
                "cn30y": round(y30, 4) if y30 is not None else None,
                "erp_pe": round(ey - y10, 4) if y10 is not None else None,
                "erp_pe_5y": round(ey - y5, 4) if y5 is not None else None,
                "erp_pe_30y": round(ey - y30, 4) if y30 is not None else None,
                "dp": round(dp, 4) if dp is not None else None,
                "erp_dp": round(dp - y10, 4) if dp is not None and y10 is not None else None,
                "hs300_close": round(close, 2) if close is not None else None,
            }
        )
    if not rows:
        return pl.DataFrame(schema=_SPREAD_SCHEMA)
    return pl.DataFrame(rows, schema=_SPREAD_SCHEMA).sort("date")


# ---------------------------------------------------------------------------
# 存储 (原子写 + 指纹)
# ---------------------------------------------------------------------------


def load_equity_bond_spread(data_root: str | Path) -> pl.DataFrame | None:
    """读已落盘的股债利差序列; 文件不存在/损坏/为空返回 None。"""
    p = spread_path(data_root)
    if not p.is_file():
        return None
    try:
        df = pl.read_parquet(p)
    except Exception:  # noqa: BLE001
        return None
    return None if df.is_empty() else df


def load_fingerprint(data_root: str | Path) -> dict:
    p = _fingerprint_path(data_root)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _atomic_write_parquet(df: pl.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.write_parquet(tmp)
    os.replace(tmp, path)


def _atomic_write_json(obj: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 刷新编排 (定时任务 / 手动按钮共用)
# ---------------------------------------------------------------------------


def refresh_equity_bond_spread(
    data_root: str | Path, *, client: httpx.Client | None = None
) -> dict:
    """抓取四源 → 对齐 → 原子落盘 (parquet + 指纹)。单源失败沿用旧文件对应列。

    并发互斥: 进程内锁被占用时抛 SpreadRefreshBusyError; 无任何可用数据时抛 RuntimeError
    (旧文件保持不动)。返回 {as_of, rows, dp_start, dp_last, errors, fetched_at}。
    """
    if not _refresh_lock.acquire(blocking=False):
        raise SpreadRefreshBusyError("股债利差刷新已在进行中")
    try:
        root = Path(data_root)
        existing = load_equity_bond_spread(root)
        existing_fp = load_fingerprint(root)
        errors: list[str] = []

        existing_pe: pl.DataFrame | None = None
        if existing is not None and "pe_ttm" in existing.columns:
            existing_pe = existing.select(["date", "pe_ttm"]).drop_nulls()
        existing_pe_source = existing_fp.get("pe_source")

        pe_df: pl.DataFrame | None = None
        pe_source: str | None = existing_pe_source
        try:
            start: date | None = None
            if (
                existing_pe_source == "betalpha"
                and existing_pe is not None
                and not existing_pe.is_empty()
            ):
                start = existing_pe["date"].max() - timedelta(
                    days=_BETALPHA_INCREMENTAL_LOOKBACK_DAYS
                )
            pe_new = fetch_betalpha_csi300_pe_history(client=client, start_date=start)
            if (
                existing_pe_source == "betalpha"
                and existing_pe is not None
                and not existing_pe.is_empty()
            ):
                pe_df = (
                    pl.concat([existing_pe, pe_new])
                    .unique(subset=["date"], keep="last")
                    .sort("date")
                )
            else:
                pe_df = pe_new
            pe_source = "betalpha"
        except Exception as exc:  # noqa: BLE001
            logger.warning("equity bond spread: Betalpha PE 抓取失败: %s", exc)
            if existing_pe is not None and not existing_pe.is_empty():
                pe_df = existing_pe
                errors.append(f"pe: Betalpha 不可用 ({exc}), 沿用旧数据")
            else:
                try:
                    pe_df = fetch_csi300_pe_history(client=client)
                    pe_source = "csindex"
                    errors.append(f"pe: Betalpha 不可用 ({exc}), 已回退中证指数 PE")
                except Exception as exc2:  # noqa: BLE001
                    errors.append(f"pe: {exc}")
                    errors.append(f"pe(csindex): {exc2}")
                    logger.warning("equity bond spread: 中证 PE 回退也失败: %s", exc2)

        y_df: pl.DataFrame | None = None
        try:
            y_df = fetch_cn_yields(client=client)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"cn_yield: {exc}")
            logger.warning("equity bond spread: 国债收益率抓取失败, 沿用旧数据: %s", exc)
        if y_df is None and existing is not None and "cn10y" in existing.columns:
            keep = [c for c in ("date", "cn5y", "cn10y", "cn30y") if c in existing.columns]
            y_df = existing.select(keep)
            for c in ("cn5y", "cn30y"):
                if c not in y_df.columns:
                    y_df = y_df.with_columns(pl.lit(None, dtype=pl.Float64).alias(c))

        snap: dict | None = None
        try:
            snap = fetch_csi300_valuation_snapshot(client=client)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"dp: {exc}")
            logger.warning("equity bond spread: 股息率快照抓取失败: %s", exc)

        close_df: pl.DataFrame | None = None
        try:
            close_df = fetch_csi300_close_history(client=client)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"hs300: {exc}")
            logger.warning("equity bond spread: 沪深300收盘抓取失败, 沿用旧数据: %s", exc)
        if close_df is None and existing is not None and "hs300_close" in existing.columns:
            close_df = existing.select(["date", "hs300_close"]).drop_nulls()

        if pe_df is None or y_df is None or pe_df.is_empty() or y_df.is_empty():
            raise RuntimeError(
                "股债利差数据源不可用且无本地旧数据: " + ("; ".join(errors) or "unknown")
            )

        # DP 逐日累积: 旧 parquet 的 dp 列 + 最新快照 upsert
        dp_rows: dict[date, float] = {}
        if existing is not None and "dp" in existing.columns:
            for d, v in zip(existing["date"].to_list(), existing["dp"].to_list()):
                if v is not None:
                    dp_rows[d] = float(v)
        if snap and snap.get("dp") is not None:
            dp_rows[snap["date"]] = float(snap["dp"])
        dp_df = (
            pl.DataFrame(
                [{"date": d, "dp": v} for d, v in sorted(dp_rows.items())],
                schema={"date": pl.Date, "dp": pl.Float64},
            )
            if dp_rows
            else None
        )

        calendar = load_local_trading_calendar(root)
        df = build_spread_frame(pe_df, y_df, dp_df, calendar, close_df)
        if df.is_empty():
            raise RuntimeError("股债利差对齐后为空 (PE/国债无重叠交易日)")

        fetched_at = datetime.now().isoformat(timespec="seconds")
        dp_dates = [
            d for d, v in zip(df["date"].to_list(), df["dp"].to_list()) if v is not None
        ]
        close_dates = [
            d
            for d, v in zip(df["date"].to_list(), df["hs300_close"].to_list())
            if v is not None
        ]
        fp = {
            "fetched_at": fetched_at,
            "as_of": df["date"][-1].isoformat(),
            "rows": df.height,
            "pe_source": pe_source,
            "pe_start": pe_df["date"].min().isoformat(),
            "pe_last": pe_df["date"].max().isoformat(),
            "cn5y_last": y_df["date"].max().isoformat() if "cn5y" in y_df.columns else None,
            "cn10y_last": y_df["date"].max().isoformat(),
            "cn30y_last": y_df["date"].max().isoformat() if "cn30y" in y_df.columns else None,
            "dp_start": dp_dates[0].isoformat() if dp_dates else None,
            "dp_last": dp_dates[-1].isoformat() if dp_dates else None,
            "hs300_last": close_dates[-1].isoformat() if close_dates else None,
            "errors": errors,
        }
        _atomic_write_parquet(df, spread_path(root))
        _atomic_write_json(fp, _fingerprint_path(root))
        return {
            "as_of": fp["as_of"],
            "rows": fp["rows"],
            "dp_start": fp["dp_start"],
            "dp_last": fp["dp_last"],
            "errors": errors,
            "fetched_at": fetched_at,
        }
    finally:
        _refresh_lock.release()


# ---------------------------------------------------------------------------
# API payload 组装 (纯函数)
# ---------------------------------------------------------------------------


def _pctile(samples: list[float], v: float) -> float:
    """v 在 samples 中的分位 (与 thermometer/overview 同约定: 严格小于占比)。"""
    if len(samples) < 2:
        return 0.5
    return sum(1 for s in samples if s < v) / (len(samples) - 1)


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def _window_stats(
    dates: list[date],
    values: list[float | None],
    latest: float | None,
    start: date | None,
) -> dict | None:
    """窗口内有效样本的 n/均值/标准差/10-90分位/末值分位; 样本不足返回 None。"""
    if latest is None:
        return None
    pairs = [
        (d, float(v))
        for d, v in zip(dates, values)
        if v is not None and (start is None or d >= start)
    ]
    if not pairs:
        return None
    vals = sorted(v for _, v in pairs)
    n = len(vals)
    mean = sum(vals) / n
    std = (sum((x - mean) ** 2 for x in vals) / (n - 1)) ** 0.5 if n >= 2 else 0.0
    return {
        "n": n,
        "start": pairs[0][0].isoformat(),
        "end": pairs[-1][0].isoformat(),
        "mean": round(mean, 3),
        "std": round(std, 3),
        "p10": round(_quantile(vals, 0.10), 3),
        "p90": round(_quantile(vals, 0.90), 3),
        "percentile": round(_pctile(vals, latest), 4) if n >= 2 else None,
    }


def _years_ago(d: date, years: int) -> date:
    """日历年前推 (2 月 29 日回退到 2 月 28 日)。"""
    try:
        return d.replace(year=d.year - years)
    except ValueError:
        return d.replace(year=d.year - years, day=28)


def _last_non_null(dates: list[date], values: list[float | None]) -> tuple[date | None, float | None]:
    for d, v in zip(reversed(dates), reversed(values)):
        if v is not None:
            return d, float(v)
    return None, None


def _r(v: float | None, digits: int = 2) -> float | None:
    return None if v is None else round(float(v), digits)


def _bollinger(
    values: list[float | None], window: int = _BOLL_WINDOW, k: float = _BOLL_K
) -> dict:
    """滚动布林带 (纯函数): mid = 窗口均值, upper/lower = mid ± k×样本标准差(n-1)。

    样本不足 window 或窗口内含空值 → 该点三轨均为 None。
    """
    mid: list[float | None] = []
    upper: list[float | None] = []
    lower: list[float | None] = []
    for i in range(len(values)):
        if i + 1 < window:
            mid.append(None)
            upper.append(None)
            lower.append(None)
            continue
        win = values[i - window + 1 : i + 1]
        if any(v is None for v in win):
            mid.append(None)
            upper.append(None)
            lower.append(None)
            continue
        vals = [float(v) for v in win]
        m = sum(vals) / window
        std = (sum((x - m) ** 2 for x in vals) / (window - 1)) ** 0.5
        mid.append(round(m, 3))
        upper.append(round(m + k * std, 3))
        lower.append(round(m - k * std, 3))
    return {"window": window, "k": k, "mid": mid, "upper": upper, "lower": lower}


def _moving_averages(
    values: list[float | None], windows: tuple[int, ...] = _MA_WINDOWS
) -> dict[str, list[float | None]]:
    """滚动均线 (纯函数): 每个窗口独立计算; 样本不足或窗口含空值 → None。"""
    out: dict[str, list[float | None]] = {}
    for w in windows:
        series: list[float | None] = []
        for i in range(len(values)):
            if i + 1 < w:
                series.append(None)
                continue
            win = values[i - w + 1 : i + 1]
            if any(v is None for v in win):
                series.append(None)
                continue
            series.append(round(sum(float(v) for v in win) / w, 3))
        out[str(w)] = series
    return out


def build_spread_payload(df: pl.DataFrame, meta: dict | None = None) -> dict:
    """落盘帧 → API payload: 当前值 + 5y/10y/全历史统计分位 + 全序列 + 覆盖范围。

    零预测性: 只呈现数值与分位事实, 不做任何方向判断。
    """
    dates: list[date] = df["date"].to_list()
    as_of = dates[-1]
    cols = {
        c: df[c].to_list() if c in df.columns else [None] * df.height
        for c in (
            "pe_ttm",
            "earnings_yield",
            "cn5y",
            "cn10y",
            "cn30y",
            "erp_pe",
            "erp_pe_5y",
            "erp_pe_30y",
            "dp",
            "erp_dp",
            "hs300_close",
        )
    }
    # 旧 parquet 无 5Y/30Y 利差列时由盈利收益率 − 对应期限国债即时推导
    for key, yield_col in (("erp_pe_5y", "cn5y"), ("erp_pe_30y", "cn30y")):
        if all(v is None for v in cols[key]):
            cols[key] = [
                round(float(e) - float(y), 4) if e is not None and y is not None else None
                for e, y in zip(cols["earnings_yield"], cols[yield_col])
            ]

    dp_date, latest_dp = _last_non_null(dates, cols["dp"])
    _, latest_erp_dp = _last_non_null(dates, cols["erp_dp"])
    close_date, latest_close = _last_non_null(dates, cols["hs300_close"])
    latest_erp_pe = float(cols["erp_pe"][-1]) if cols["erp_pe"][-1] is not None else None

    boll = _bollinger(cols["erp_pe"])
    boll_idx = next(
        (i for i in range(len(dates) - 1, -1, -1) if boll["mid"][i] is not None), None
    )
    current_boll: dict | None = None
    if boll_idx is not None:
        b_mid = boll["mid"][boll_idx]
        b_up = boll["upper"][boll_idx]
        b_lo = boll["lower"][boll_idx]
        erp_at = cols["erp_pe"][boll_idx]
        pct_b = None
        if b_up is not None and b_lo is not None and b_up > b_lo and erp_at is not None:
            pct_b = round((float(erp_at) - b_lo) / (b_up - b_lo), 4)
        current_boll = {"mid": b_mid, "upper": b_up, "lower": b_lo, "pct_b": pct_b}

    stats: dict[str, dict] = {}
    for metric, latest in (("erp_pe", latest_erp_pe), ("erp_dp", latest_erp_dp)):
        per_window: dict[str, dict | None] = {}
        for key, years in _WINDOWS:
            start = None if years is None else _years_ago(as_of, years)
            per_window[key] = _window_stats(dates, cols[metric], latest, start)
        stats[metric] = per_window

    dp_dates = [d for d, v in zip(dates, cols["dp"]) if v is not None]
    close_dates = [d for d, v in zip(dates, cols["hs300_close"]) if v is not None]
    meta = meta or {}
    return {
        "as_of": as_of.isoformat(),
        "current": {
            "date": as_of.isoformat(),
            "pe_ttm": _r(cols["pe_ttm"][-1]),
            "earnings_yield_pct": _r(cols["earnings_yield"][-1]),
            "cn5y_pct": _r(cols["cn5y"][-1]),
            "cn10y_pct": _r(cols["cn10y"][-1]),
            "cn30y_pct": _r(cols["cn30y"][-1]),
            "erp_pe_pp": _r(cols["erp_pe"][-1]),
            "erp_pe_5y_pp": _r(cols["erp_pe_5y"][-1]),
            "erp_pe_30y_pp": _r(cols["erp_pe_30y"][-1]),
            "dp_pct": _r(latest_dp),
            "erp_dp_pp": _r(latest_erp_dp),
            "dp_date": dp_date.isoformat() if dp_date else None,
            "hs300_close": _r(latest_close, 2),
            "hs300_date": close_date.isoformat() if close_date else None,
            "boll": current_boll,
        },
        "stats": stats,
        "series": {
            "dates": [d.isoformat() for d in dates],
            "erp_pe": [_r(v, 3) for v in cols["erp_pe"]],
            "erp_pe_5y": [_r(v, 3) for v in cols["erp_pe_5y"]],
            "erp_pe_30y": [_r(v, 3) for v in cols["erp_pe_30y"]],
            "erp_dp": [_r(v, 3) for v in cols["erp_dp"]],
            "pe_ttm": [_r(v, 2) for v in cols["pe_ttm"]],
            "earnings_yield_pct": [_r(v, 2) for v in cols["earnings_yield"]],
            "cn5y_pct": [_r(v, 2) for v in cols["cn5y"]],
            "cn10y_pct": [_r(v, 2) for v in cols["cn10y"]],
            "cn30y_pct": [_r(v, 2) for v in cols["cn30y"]],
            "dp_pct": [_r(v, 2) for v in cols["dp"]],
            "hs300_close": [_r(v, 2) for v in cols["hs300_close"]],
            "boll": boll,
            "ma": _moving_averages(cols["erp_pe"]),
        },
        "coverage": {
            "rows": df.height,
            "start": dates[0].isoformat(),
            "end": as_of.isoformat(),
            "dp_start": dp_dates[0].isoformat() if dp_dates else None,
            "dp_end": dp_dates[-1].isoformat() if dp_dates else None,
            "dp_rows": len(dp_dates),
            "hs300_start": close_dates[0].isoformat() if close_dates else None,
            "hs300_end": close_dates[-1].isoformat() if close_dates else None,
            "hs300_rows": len(close_dates),
        },
        "sources": SOURCES,
        "fetched_at": meta.get("fetched_at"),
        "note": (
            f"股息率历史无公开接口, 自 {dp_dates[0].isoformat()} 起逐日累积"
            if dp_dates and dp_dates[0] > dates[0]
            else None
        ),
    }


# ---------------------------------------------------------------------------
# 信号分析 (参数化纯函数: 上穿固定值 / 上穿上轨 / 下穿下轨 + 反转/见顶/跌幅)
# ---------------------------------------------------------------------------


def _col(df: pl.DataFrame, name: str) -> list[float | None]:
    if name in df.columns:
        return df[name].to_list()
    return [None] * df.height


def _rolling_mean_std(
    values: list[float | None], window: int
) -> tuple[list[float | None], list[float | None]]:
    """滚动均值与样本标准差 (n-1); 窗口未满或含空值 → None。"""
    means: list[float | None] = []
    stds: list[float | None] = []
    for i in range(len(values)):
        if i + 1 < window:
            means.append(None)
            stds.append(None)
            continue
        win = values[i - window + 1 : i + 1]
        if any(v is None for v in win):
            means.append(None)
            stds.append(None)
            continue
        vals = [float(v) for v in win]
        m = sum(vals) / window
        std = (
            (sum((x - m) ** 2 for x in vals) / (window - 1)) ** 0.5
            if window > 1
            else 0.0
        )
        means.append(round(m, 4))
        stds.append(round(std, 4))
    return means, stds


def _band_lines(
    values: list[float | None], window: int, upper_sigma: float, lower_sigma: float
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """滚动均线 + 上轨 (均线+upper_sigma×σ) + 下轨 (均线−lower_sigma×σ)。"""
    means, stds = _rolling_mean_std(values, window)
    upper = [
        round(m + upper_sigma * s, 4) if m is not None and s is not None else None
        for m, s in zip(means, stds)
    ]
    lower = [
        round(m - lower_sigma * s, 4) if m is not None and s is not None else None
        for m, s in zip(means, stds)
    ]
    return means, upper, lower


def _detect_cross_signals(
    values: list[float | None],
    line: list[float | None] | None,
    threshold: float,
    direction: str,
    pullback: float,
) -> list[bool]:
    """检测上穿/下穿信号 (带回调滞后重新武装)。

    direction='up': 前一日 < 触发线 且 当日 >= 触发线;
    direction='down': 前一日 >= 触发线 且 当日 < 触发线;
    触发后须回到触发线另一侧且距离 > pullback 才重新武装;
    line=None 时使用常数 threshold 作为触发线。
    """
    out = [False] * len(values)
    armed = True
    for i in range(1, len(values)):
        v = values[i]
        vp = values[i - 1]
        if v is None or vp is None:
            continue
        cur_line = line[i] if line is not None else threshold
        prev_line = line[i - 1] if line is not None else threshold
        if cur_line is None or prev_line is None:
            continue
        if armed:
            if direction == "up" and vp < prev_line and v >= cur_line:
                out[i] = True
                armed = False
            elif direction == "down" and vp >= prev_line and v < cur_line:
                out[i] = True
                armed = False
        else:
            if direction == "up" and v < cur_line - pullback:
                armed = True
            elif direction == "down" and v > cur_line + pullback:
                armed = True
    return out


def _merge_signals(signal_maps: dict[str, list[bool]], source: str) -> list[dict]:
    """按信号来源筛选并合并同日多类信号。"""
    allowed = {
        "all": set(_SIGNAL_TYPES),
        "fixed": {"fixed_up"},
        "band": {"upper_band_up", "lower_band_down"},
    }[source]
    n = max((len(v) for v in signal_maps.values()), default=0)
    merged: list[dict] = []
    for i in range(n):
        types: list[str] = []
        for t in _SIGNAL_TYPES:
            if t not in allowed:
                continue
            arr = signal_maps.get(t)
            if arr is not None and i < len(arr) and arr[i]:
                types.append(t)
        if types:
            merged.append({"index": i, "types": types})
    return merged


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return float(ordered[mid])
    return (float(ordered[mid - 1]) + float(ordered[mid])) / 2.0


def _signal_outcomes(
    dates: list[date],
    erp: list[float | None],
    close: list[float | None],
    signals: list[dict],
    reversal_pct: float,
) -> list[dict]:
    """逐信号计算: 到利差见顶、指数最低点、是否反转、信号后跌幅。

    到见顶: 信号日 → 本轮反转确认日 (未反转取至数据末日) 之间利差最大值所在日。
    反转:   信号后指数先创最低点, 自该最低点收盘涨幅 ≥ reversal_pct 视为已反转。
    跌幅:   信号日收盘 → 信号后最低点收盘 (仅已反转信号参与统计)。
    """
    out: list[dict] = []
    n = len(dates)
    for sig in signals:
        i = int(sig["index"])
        base_idx: int | None = None
        for j in range(i, n):
            if close[j] is not None:
                base_idx = j
                break
        reversed_flag = False
        bottom_idx: int | None = None
        reversal_idx: int | None = None
        drawdown: float | None = None
        if base_idx is not None:
            base_close = float(close[base_idx])  # type: ignore[arg-type]
            min_close = base_close
            min_idx = base_idx
            for j in range(base_idx + 1, n):
                raw = close[j]
                if raw is None:
                    continue
                c = float(raw)
                if c < min_close:
                    min_close = c
                    min_idx = j
                if min_close > 0 and c >= min_close * (1.0 + reversal_pct / 100.0):
                    reversed_flag = True
                    reversal_idx = j
                    break
            bottom_idx = min_idx
            if base_close > 0:
                drawdown = (min_close / base_close - 1.0) * 100.0

        # 见顶窗口覆盖本轮完整周期 (至反转确认日/数据末日), 不被后续信号截断
        cycle_end = reversal_idx if reversal_idx is not None else n - 1
        peak_idx: int | None = None
        peak_val: float | None = None
        for j in range(i, max(i + 1, cycle_end + 1)):
            v = erp[j]
            if v is None:
                continue
            if peak_val is None or float(v) > peak_val:
                peak_val = float(v)
                peak_idx = j
        days_to_peak = (peak_idx - i) if peak_idx is not None else None

        out.append(
            {
                "date": dates[i].isoformat(),
                "index": i,
                "types": list(sig["types"]),
                "erp": round(float(erp[i]), 3) if erp[i] is not None else None,
                "peak_date": dates[peak_idx].isoformat() if peak_idx is not None else None,
                "days_to_peak": days_to_peak,
                "bottom_date": dates[bottom_idx].isoformat() if bottom_idx is not None else None,
                "reversed": reversed_flag,
                "reversal_date": dates[reversal_idx].isoformat() if reversal_idx is not None else None,
                "drawdown_pct": round(drawdown, 2) if drawdown is not None else None,
            }
        )
    return out


def build_analysis_payload(
    df: pl.DataFrame,
    *,
    tenor: str = "10y",
    threshold: float = 6.0,
    pullback: float = 0.5,
    reversal_pct: float = 20.0,
    mean_years: float = 2.5,
    upper_sigma: float = 2.0,
    lower_sigma: float = 2.0,
    source: str = "all",
) -> dict:
    """落盘帧 → 参数化信号分析 payload (纯函数, 零预测性只呈现统计事实)。"""
    if tenor not in _TENOR_FIELDS:
        raise ValueError(f"未知利差口径: {tenor}")
    if source not in _SIGNAL_SOURCES:
        raise ValueError(f"未知信号来源: {source}")
    if df is None or df.is_empty():
        raise ValueError("股债利差数据为空")

    dates: list[date] = df["date"].to_list()
    pe_ttm = _col(df, "pe_ttm")
    earnings_yield = _col(df, "earnings_yield")
    hs300_close = _col(df, "hs300_close")
    yield_col, erp_col = _TENOR_FIELDS[tenor]
    yields = _col(df, yield_col)
    erp = _col(df, erp_col)
    if all(v is None for v in erp):
        erp = [
            round(float(e) - float(y), 4) if e is not None and y is not None else None
            for e, y in zip(earnings_yield, yields)
        ]

    window_days = max(2, int(round(mean_years * _MEAN_TRADING_DAYS_PER_YEAR)))
    mean, upper, lower = _band_lines(erp, window_days, upper_sigma, lower_sigma)
    fixed_up = _detect_cross_signals(erp, None, threshold, "up", pullback)
    upper_band_up = _detect_cross_signals(erp, upper, threshold, "up", pullback)
    lower_band_down = _detect_cross_signals(erp, lower, threshold, "down", pullback)
    signal_maps = {
        "fixed_up": fixed_up,
        "upper_band_up": upper_band_up,
        "lower_band_down": lower_band_down,
    }
    merged = _merge_signals(signal_maps, source)
    outcomes = _signal_outcomes(dates, erp, hs300_close, merged, reversal_pct)

    reversed_signals = [o for o in outcomes if o["reversed"]]
    days_list = [int(o["days_to_peak"]) for o in outcomes if o["days_to_peak"] is not None]
    drawdowns = [
        float(o["drawdown_pct"]) for o in reversed_signals if o["drawdown_pct"] is not None
    ]
    bottom_dates = {o["bottom_date"] for o in outcomes if o["bottom_date"] is not None}

    latest_idx = next(
        (i for i in range(len(dates) - 1, -1, -1) if erp[i] is not None), None
    )
    if latest_idx is not None:
        valid_erp = [float(v) for v in erp if v is not None]
        latest_erp = float(erp[latest_idx])  # type: ignore[arg-type]
        percentile = (
            round(_pctile(valid_erp, latest_erp), 4) if len(valid_erp) >= 2 else None
        )
        current = {
            "date": dates[latest_idx].isoformat(),
            "erp": round(latest_erp, 3),
            "percentile": percentile,
            "pe_ttm": _r(pe_ttm[latest_idx], 2),
            "earnings_yield": _r(earnings_yield[latest_idx], 2),
            "yield": _r(yields[latest_idx], 2),
            "hs300_close": _r(hs300_close[latest_idx], 2),
        }
    else:
        current = {
            "date": dates[-1].isoformat(),
            "erp": None,
            "percentile": None,
            "pe_ttm": _r(pe_ttm[-1], 2),
            "earnings_yield": _r(earnings_yield[-1], 2),
            "yield": _r(yields[-1], 2),
            "hs300_close": _r(hs300_close[-1], 2),
        }

    close_dates = [d for d, v in zip(dates, hs300_close) if v is not None]
    return {
        "as_of": dates[-1].isoformat(),
        "coverage": {
            "start": dates[0].isoformat(),
            "end": dates[-1].isoformat(),
            "rows": len(dates),
            "hs300_start": close_dates[0].isoformat() if close_dates else None,
            "hs300_end": close_dates[-1].isoformat() if close_dates else None,
            "hs300_rows": len(close_dates),
        },
        "params": {
            "tenor": tenor,
            "tenor_label": _TENOR_LABELS[tenor],
            "threshold": round(threshold, 3),
            "pullback": round(pullback, 3),
            "reversal_pct": round(reversal_pct, 2),
            "mean_years": round(mean_years, 2),
            "upper_sigma": round(upper_sigma, 2),
            "lower_sigma": round(lower_sigma, 2),
            "source": source,
            "window_days": window_days,
        },
        "current": current,
        "signal_counts": {
            "fixed_up": sum(fixed_up),
            "upper_band_up": sum(upper_band_up),
            "lower_band_down": sum(lower_band_down),
            "merged": len(merged),
        },
        "stats": {
            "signal_count": len(outcomes),
            "reversed_count": len(reversed_signals),
            "distinct_bottoms": len(bottom_dates),
            "days_to_peak": (
                {
                    "median": round(_median([float(x) for x in days_list]), 1),
                    "min": int(min(days_list)),
                    "max": int(max(days_list)),
                }
                if days_list
                else None
            ),
            "post_signal_drawdown": (
                {
                    "median": round(_median(drawdowns), 1),
                    "deepest": round(min(drawdowns), 1),
                }
                if drawdowns
                else None
            ),
        },
        "series": {
            "dates": [d.isoformat() for d in dates],
            "erp": [_r(v, 3) for v in erp],
            "mean": [_r(v, 3) for v in mean],
            "upper": [_r(v, 3) for v in upper],
            "lower": [_r(v, 3) for v in lower],
            "hs300_close": [_r(v, 2) for v in hs300_close],
            "yield": [_r(v, 2) for v in yields],
            "pe_ttm": [_r(v, 2) for v in pe_ttm],
            "earnings_yield": [_r(v, 2) for v in earnings_yield],
            "signals": outcomes,
        },
    }
