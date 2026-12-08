"""东财 push2his 日K兜底 (eastmoney_kline) 单测 — 全离线, 不打真实网络。

覆盖: 代理三级解析 / secid 映射 / klines 解析与契约规范 / 重试 / 空数据 /
批量合并 / index_sync 兜底接线 (tickflow 空 → 东财被调; 非空 → 不调)。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import eastmoney_kline
from app.services import index_sync


# ── resolve_proxy 三级优先 ─────────────────────────────────────────


def test_resolve_proxy_explicit_host_port(monkeypatch):
    monkeypatch.setenv("EASTMONEY_PROXY", "proxy.huawei.com:8080")
    assert eastmoney_kline.resolve_proxy() == "http://proxy.huawei.com:8080"


def test_resolve_proxy_explicit_with_scheme_passthrough(monkeypatch):
    monkeypatch.setenv("EASTMONEY_PROXY", "http://10.1.2.3:3128")
    assert eastmoney_kline.resolve_proxy() == "http://10.1.2.3:3128"


def test_resolve_proxy_off_disables(monkeypatch):
    monkeypatch.setenv("EASTMONEY_PROXY", "off")
    assert eastmoney_kline.resolve_proxy() is None
    monkeypatch.setenv("EASTMONEY_PROXY", "0")
    assert eastmoney_kline.resolve_proxy() is None


def test_resolve_proxy_unset_falls_back_to_system(monkeypatch):
    monkeypatch.delenv("EASTMONEY_PROXY", raising=False)
    monkeypatch.setattr(
        "urllib.request.getproxies",
        lambda: {"https": "http://sys-proxy:8080"},
    )
    assert eastmoney_kline.resolve_proxy() == "http://sys-proxy:8080"


def test_resolve_proxy_unset_no_system_returns_none(monkeypatch):
    monkeypatch.delenv("EASTMONEY_PROXY", raising=False)
    monkeypatch.setattr("urllib.request.getproxies", lambda: {})
    assert eastmoney_kline.resolve_proxy() is None


# ── secid 映射 ─────────────────────────────────────────────────────


@pytest.mark.parametrize("symbol,secid", [
    ("510300.SH", "1.510300"),   # 沪 ETF
    ("159915.SZ", "0.159915"),   # 深 ETF
    ("000001.SH", "1.000001"),   # 上证指数
    ("399001.SZ", "0.399001"),   # 深证成指
    ("600519.SH", "1.600519"),
    ("830799.BJ", "1.830799"),   # 北交所 (东财归沪市)
])
def test_symbol_to_secid(symbol, secid):
    assert eastmoney_kline.symbol_to_secid(symbol) == secid


def test_symbol_to_secid_unknown_suffix_returns_none():
    assert eastmoney_kline.symbol_to_secid("510300.HK") is None
    assert eastmoney_kline.symbol_to_secid("510300") is None
    assert eastmoney_kline.symbol_to_secid("abc.SH") is None


# ── fetch_daily_kline: 解析/契约/过滤 ───────────────────────────────


class _FakeResponse:
    def __init__(self, payload=None, text=""):
        self._payload = payload
        self.text = text

    def raise_for_status(self):
        return None

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeClient:
    """按序返回预设响应; 记录请求参数。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, params=None):
        self.calls.append({"url": url, "params": params})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        return None


def _kline_payload(lines):
    return {"data": {"klines": lines}}


def _lines(start="2026-12-01", days=3):
    d0 = date.fromisoformat(start)
    return [
        f"{(d0 + timedelta(days=i)).isoformat()},{10.0 + i:.2f},{10.5 + i:.2f},{10.8 + i:.2f},{9.9 + i:.2f},{1000 + i},{100000 + i}"
        for i in range(days)
    ]


def test_fetch_daily_kline_parses_to_canonical_contract():
    client = _FakeClient([_FakeResponse(_kline_payload(_lines()))])
    df = eastmoney_kline.fetch_daily_kline(
        "510300.SH", datetime(2026, 12, 1), datetime(2026, 12, 31),
        client=client,
    )
    assert df.columns == [
        "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    ]
    assert df.height == 3
    assert df["symbol"].unique().to_list() == ["510300.SH"]
    assert df["date"].to_list() == [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]
    # fqt=0 不复权契约 (adjust=none)
    assert client.calls[0]["params"]["fqt"] == 0
    assert client.calls[0]["params"]["klt"] == 101
    assert client.calls[0]["params"]["secid"] == "1.510300"


def test_fetch_daily_kline_filters_out_of_window():
    client = _FakeClient([_FakeResponse(_kline_payload(_lines("2026-11-28", days=4)))])
    df = eastmoney_kline.fetch_daily_kline(
        "510300.SH", datetime(2026, 12, 1), datetime(2026, 12, 31),
        client=client,
    )
    # 东财返回了 11-28/29/30 边界数据, 窗口外被过滤
    assert df["date"].to_list() == [date(2026, 12, 1)]


def test_fetch_daily_kline_null_data_returns_empty_without_retry():
    client = _FakeClient([_FakeResponse({"data": None})])
    df = eastmoney_kline.fetch_daily_kline(
        "510300.SH", datetime(2026, 12, 1), datetime(2026, 12, 31),
        client=client,
    )
    assert df.is_empty()
    assert len(client.calls) == 1  # 业务空结果不重试


def test_fetch_daily_kline_retries_transport_error_then_succeeds(monkeypatch):
    monkeypatch.setattr(eastmoney_kline.time, "sleep", lambda *_: None)
    import httpx

    client = _FakeClient([
        _FakeResponse(text="<html>302 proxy intercept</html>"),  # 非 JSON → 重试
        httpx.HTTPStatusError("407", request=None, response=_Resp407()),
        _FakeResponse(_kline_payload(_lines())),
    ])
    df = eastmoney_kline.fetch_daily_kline(
        "510300.SH", datetime(2026, 12, 1), datetime(2026, 12, 31),
        client=client,
    )
    assert df.height == 3
    assert len(client.calls) == 3


class _Resp407:
    status_code = 407
    text = ""


def test_fetch_daily_kline_all_retries_exhausted_raises(monkeypatch):
    monkeypatch.setattr(eastmoney_kline.time, "sleep", lambda *_: None)
    client = _FakeClient([
        _FakeResponse(text="intercept"),
        _FakeResponse(text="intercept"),
        _FakeResponse(text="intercept"),
    ])
    with pytest.raises(RuntimeError, match="重试 3 次"):
        eastmoney_kline.fetch_daily_kline(
            "510300.SH", datetime(2026, 12, 1), datetime(2026, 12, 31),
            client=client,
        )


def test_fetch_daily_kline_skips_malformed_lines():
    lines = _lines()[:1] + ["garbage,line", "2026-12-02,10.0,10.5,10.8,9.9,1000,100000"]
    client = _FakeClient([_FakeResponse(_kline_payload(lines))])
    df = eastmoney_kline.fetch_daily_kline(
        "510300.SH", datetime(2026, 12, 1), datetime(2026, 12, 31),
        client=client,
    )
    assert df.height == 2


def test_fetch_daily_kline_unmapped_symbol_raises():
    with pytest.raises(ValueError, match="无法映射"):
        eastmoney_kline.fetch_daily_kline(
            "00700.HK", datetime(2026, 12, 1), datetime(2026, 12, 31),
        )


# ── fetch_daily_batch ──────────────────────────────────────────────


def test_fetch_daily_batch_merges_and_isolates_failures(monkeypatch):
    monkeypatch.setattr(eastmoney_kline, "resolve_proxy", lambda: None)
    monkeypatch.setattr(eastmoney_kline.time, "sleep", lambda *_: None)

    def _fake_fetch(symbol, start_time, end_time, client=None):
        if symbol == "159915.SZ":
            raise RuntimeError("boom")
        return pl.DataFrame({
            "symbol": [symbol], "date": [date(2026, 12, 4)],
            "open": [1.0], "high": [1.1], "low": [0.9], "close": [1.0],
            "volume": [100.0], "amount": [1000.0],
        })

    monkeypatch.setattr(eastmoney_kline, "fetch_daily_kline", _fake_fetch)
    df = eastmoney_kline.fetch_daily_batch(
        ["510300.SH", "159915.SZ", "510500.SH"],
        datetime(2026, 12, 1), datetime(2026, 12, 4),
    )
    # 单标的失败不连坐
    assert sorted(df["symbol"].unique().to_list()) == ["510300.SH", "510500.SH"]


def test_fetch_daily_batch_all_fail_returns_empty(monkeypatch):
    monkeypatch.setattr(eastmoney_kline, "resolve_proxy", lambda: None)
    monkeypatch.setattr(eastmoney_kline.time, "sleep", lambda *_: None)

    def _fake_fetch(symbol, start_time, end_time, client=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(eastmoney_kline, "fetch_daily_kline", _fake_fetch)
    df = eastmoney_kline.fetch_daily_batch(["510300.SH"])
    assert df.is_empty()


# ── index_sync 兜底接线 ────────────────────────────────────────────


class _FakeRepo:
    def __init__(self, data_dir):
        self.store = SimpleNamespace(data_dir=data_dir)
        self.etf_daily_frames: list[pl.DataFrame] = []
        self.etf_enriched_frames: list[pl.DataFrame] = []

    def append_etf_daily(self, df):
        self.etf_daily_frames.append(df)

    def append_etf_enriched(self, df):
        self.etf_enriched_frames.append(df)

    def refresh_index_views(self):
        return None


def _capset():
    return SimpleNamespace(has=lambda key: True, limits=lambda cap: None)


def _small_canonical(symbol="510300.SH", d=date(2026, 12, 4)):
    return pl.DataFrame({
        "symbol": [symbol], "date": [d],
        "open": [1.0], "high": [1.1], "low": [0.9], "close": [1.0],
        "volume": [100.0], "amount": [1000.0],
    })


def test_etf_daily_falls_back_to_eastmoney_when_tickflow_empty(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(
        index_sync.preferences, "get_index_daily_batch_size", lambda: 50,
    )
    monkeypatch.setattr(
        index_sync.kline_sync, "sync_daily_batch",
        lambda *a, **k: pl.DataFrame(),
    )
    fallback_calls: list[list[str]] = []

    def _fake_fallback(symbols, start_time, end_time):
        fallback_calls.append(list(symbols))
        return _small_canonical()

    monkeypatch.setattr(
        index_sync.eastmoney_kline, "fetch_daily_batch", _fake_fallback,
    )

    repo = _FakeRepo(tmp_path)
    rows = index_sync.sync_and_persist_etf_daily(
        repo, _capset(),  # type: ignore[arg-type]
        symbols_override=["510300.SH", "510500.SH"],
        start_date=datetime(2026, 12, 1),
        end_date=datetime(2026, 12, 4),
    )
    assert rows == 1
    assert fallback_calls == [["510300.SH", "510500.SH"]]
    assert repo.etf_daily_frames[0]["symbol"].to_list() == ["510300.SH"]


def test_etf_daily_no_fallback_when_tickflow_returns_data(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(
        index_sync.preferences, "get_index_daily_batch_size", lambda: 50,
    )
    monkeypatch.setattr(
        index_sync.kline_sync, "sync_daily_batch",
        lambda *a, **k: _small_canonical(),
    )
    fallback_calls: list = []
    monkeypatch.setattr(
        index_sync.eastmoney_kline, "fetch_daily_batch",
        lambda *a, **k: fallback_calls.append(a) or pl.DataFrame(),
    )

    repo = _FakeRepo(tmp_path)
    rows = index_sync.sync_and_persist_etf_daily(
        repo, _capset(),  # type: ignore[arg-type]
        symbols_override=["510300.SH"],
        start_date=datetime(2026, 12, 1),
        end_date=datetime(2026, 12, 4),
    )
    assert rows == 1
    assert fallback_calls == []  # 主源有数据 → 兜底不触发


def test_etf_daily_reports_progress_for_empty_chunks(tmp_path, monkeypatch):
    """空 chunk 也必须回调 on_chunk_done: tickflow 恒 302 时空烧 ~8min/chunk,
    不上报进度会被修复任务的停滞熔断 (1200s) 误杀 (2026-12-08 教训)。"""
    monkeypatch.setattr(
        index_sync.preferences, "get_index_daily_batch_size", lambda: 1,
    )
    monkeypatch.setattr(
        index_sync.kline_sync, "sync_daily_batch",
        lambda *a, **k: pl.DataFrame(),
    )
    monkeypatch.setattr(
        index_sync.eastmoney_kline, "fetch_daily_batch",
        lambda *a, **k: pl.DataFrame(),
    )

    repo = _FakeRepo(tmp_path)
    progress: list[tuple[int, int]] = []
    rows = index_sync.sync_and_persist_etf_daily(
        repo, _capset(),  # type: ignore[arg-type]
        symbols_override=["510300.SH", "510500.SH"],
        start_date=datetime(2026, 12, 1),
        end_date=datetime(2026, 12, 4),
        on_chunk_done=lambda cur, tot: progress.append((cur, tot)),
    )
    assert rows == 0
    assert progress == [(1, 2), (2, 2)]  # 空 chunk 也上报, 不允许进度空洞


def test_index_daily_reports_progress_for_empty_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(
        index_sync.preferences, "get_index_daily_batch_size", lambda: 1,
    )
    monkeypatch.setattr(
        index_sync.kline_sync, "sync_daily_batch",
        lambda *a, **k: pl.DataFrame(),
    )
    monkeypatch.setattr(
        index_sync.eastmoney_kline, "fetch_daily_batch",
        lambda *a, **k: pl.DataFrame(),
    )

    class _IndexRepo(_FakeRepo):
        def append_index_daily(self, df):
            return None

        def append_index_enriched(self, df):
            return None

    repo = _IndexRepo(tmp_path)
    progress: list[tuple[int, int]] = []
    rows = index_sync.sync_and_persist_index_daily(
        repo, _capset(),  # type: ignore[arg-type]
        symbols_override=["000001.SH", "000300.SH"],
        start_date=datetime(2026, 12, 1),
        end_date=datetime(2026, 12, 4),
        on_chunk_done=lambda cur, tot: progress.append((cur, tot)),
    )
    assert rows == 0
    assert progress == [(1, 2), (2, 2)]


def test_index_daily_falls_back_to_eastmoney_when_tickflow_empty(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(
        index_sync.preferences, "get_index_daily_batch_size", lambda: 50,
    )
    monkeypatch.setattr(
        index_sync.kline_sync, "sync_daily_batch",
        lambda *a, **k: pl.DataFrame(),
    )
    monkeypatch.setattr(
        index_sync.eastmoney_kline, "fetch_daily_batch",
        lambda *a, **k: _small_canonical(symbol="000001.SH"),
    )

    class _IndexRepo(_FakeRepo):
        def __init__(self, data_dir):
            super().__init__(data_dir)
            self.index_daily_frames: list[pl.DataFrame] = []

        def append_index_daily(self, df):
            self.index_daily_frames.append(df)

        def append_index_enriched(self, df):
            return None

    repo = _IndexRepo(tmp_path)
    rows = index_sync.sync_and_persist_index_daily(
        repo, _capset(),  # type: ignore[arg-type]
        symbols_override=["000001.SH"],
        start_date=datetime(2026, 12, 1),
        end_date=datetime(2026, 12, 4),
    )
    assert rows == 1
    assert repo.index_daily_frames[0]["symbol"].to_list() == ["000001.SH"]
