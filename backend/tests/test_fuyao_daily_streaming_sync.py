"""扶摇流式日K同步: 大历史不得在内存中累积后再写入; 源整体不可用时降级东财兜底 (#265)。"""
from __future__ import annotations

import os
from datetime import date, datetime

import polars as pl
import pytest

from app.services import kline_sync
from app.tickflow.repository import DataStore, KlineRepository


def _daily(symbol: str, day: date) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [symbol], "date": [day], "open": [10.0], "high": [11.0],
        "low": [9.0], "close": [10.5], "volume": [100.0], "amount": [1050.0],
    })


class _StreamingProvider:
    def __init__(self, chunks, error: Exception | None = None):
        self.chunks = chunks
        self.error = error
        self.get_daily_called = False

    def iter_daily(self, *args, **kwargs):
        yield from self.chunks
        if self.error:
            raise self.error

    def get_daily(self, *args, **kwargs):
        self.get_daily_called = True
        raise AssertionError("streaming provider must not collect a full daily DataFrame")


@pytest.fixture
def repo(tmp_path):
    return KlineRepository(DataStore(tmp_path))


def _route_fuyao(monkeypatch, provider):
    monkeypatch.setattr(kline_sync.preferences, "get_daily_data_provider", lambda: "fuyao")
    from app.data_providers import custom
    monkeypatch.setattr(
        custom,
        "provider_has_dataset",
        lambda name, dataset: name == "fuyao" and dataset == "daily",
    )
    monkeypatch.setattr(custom, "get_provider", lambda name: provider)


def _stub_eastmoney(monkeypatch, *, probe=None, probe_error=None, batch=None):
    """桩掉东财兜底 (#265): probe=探针单标的返回 df, batch=全量批量返回 df。

    返回 fetch_daily_batch 的调用记录 list, 元素为 (symbols, start_time, end_time)。
    batch 桩按逐标的节奏回调 on_progress, 模拟真实兜底的进度流。
    """
    from app.services import eastmoney_kline
    batch_calls: list[tuple[list, object, object]] = []

    def _probe(symbol, start_time, end_time):
        if probe_error is not None:
            raise probe_error
        return probe if probe is not None else pl.DataFrame()

    def _batch(symbols, start_time=None, end_time=None, *, on_progress=None):
        batch_calls.append((list(symbols), start_time, end_time))
        if on_progress is not None:
            for i in range(len(symbols)):
                on_progress(i + 1, len(symbols))
        return batch if batch is not None else pl.DataFrame()

    monkeypatch.setattr(eastmoney_kline, "fetch_daily_kline", _probe)
    monkeypatch.setattr(eastmoney_kline, "fetch_daily_batch", _batch)
    return batch_calls


def test_sync_persists_streamed_fuyao_chunks_only_after_fetch(monkeypatch, repo):
    provider = _StreamingProvider([
        _daily("000001.SZ", date(2020, 1, 2)),
        _daily("000002.SZ", date(2020, 1, 2)),
    ])
    _route_fuyao(monkeypatch, provider)

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ", "000002.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
    )

    assert written == 2
    assert provider.get_daily_called is False
    stored = pl.read_parquet(
        repo.store.data_dir / "kline_daily" / "date=2020-01-02" / "part.parquet"
    )
    assert set(stored["symbol"].to_list()) == {"000001.SZ", "000002.SZ"}
    assert not (repo.store.data_dir / ".daily_sync_staging").exists()


def test_sync_falls_back_to_eastmoney_when_streaming_fails(monkeypatch, repo):
    """流式迭代中途失败 (#265): staging 半程数据不提交, 整轮降级东财兜底落库。"""
    provider = _StreamingProvider(
        [_daily("000002.SZ", date(2020, 1, 2))], error=RuntimeError("network lost")
    )
    _route_fuyao(monkeypatch, provider)
    batch_calls = _stub_eastmoney(
        monkeypatch,
        probe=_daily("000001.SZ", date(2020, 1, 2)),
        batch=_daily("000001.SZ", date(2020, 1, 2)),
    )

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
    )

    assert written == 1
    assert len(batch_calls) == 1
    assert batch_calls[0][0] == ["000001.SZ"]
    stored = pl.read_parquet(
        repo.store.data_dir / "kline_daily" / "date=2020-01-02" / "part.parquet"
    )
    # 落库的是兜底数据; 流式半程 chunk (000002.SZ) 未提交
    assert set(stored["symbol"].to_list()) == {"000001.SZ"}
    assert not (repo.store.data_dir / ".daily_sync_staging").exists()


def test_sync_falls_back_to_eastmoney_when_stream_yields_zero_rows(monkeypatch, repo):
    """fuyao 整体故障可表现为静默零行 (软返回), 零行路径同样降级东财兜底。"""
    provider = _StreamingProvider([])
    _route_fuyao(monkeypatch, provider)
    _stub_eastmoney(
        monkeypatch,
        probe=_daily("000001.SZ", date(2020, 1, 2)),
        batch=pl.concat([
            _daily("000001.SZ", date(2020, 1, 2)),
            _daily("000002.SZ", date(2020, 1, 2)),
        ]),
    )
    progress: list[tuple[int, int]] = []

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ", "000002.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
        on_chunk_done=lambda cur, tot: progress.append((cur, tot)),
    )

    assert written == 2
    assert provider.get_daily_called is False
    # 兜底进度沿 on_chunk_done → fetch_daily_batch on_progress 透传
    assert progress == [(1, 2), (2, 2)]
    stored = pl.read_parquet(
        repo.store.data_dir / "kline_daily" / "date=2020-01-02" / "part.parquet"
    )
    assert set(stored["symbol"].to_list()) == {"000001.SZ", "000002.SZ"}


def test_sync_skips_fallback_when_probe_window_empty(monkeypatch, repo):
    """探针 0 行 = 窗口无交易日数据 (周末/节假日修复): 跳过全市场兜底, fail-loud 上报。"""
    provider = _StreamingProvider([])
    _route_fuyao(monkeypatch, provider)
    batch_calls = _stub_eastmoney(monkeypatch, probe=pl.DataFrame())
    zero_rows: list[str] = []

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
        zero_row_out=zero_rows,
    )

    assert written == 0
    assert batch_calls == []  # 全市场兜底未发起
    assert zero_rows == ["000001.SZ"]
    assert not list((repo.store.data_dir / "kline_daily").glob("date=*"))


def test_sync_skips_fallback_when_probe_fails(monkeypatch, repo):
    """东财自身也不可用 (探针重试耗尽): 放弃兜底, 不发起注定失败的全量请求。"""
    provider = _StreamingProvider([], error=RuntimeError("fuyao down"))
    _route_fuyao(monkeypatch, provider)
    batch_calls = _stub_eastmoney(
        monkeypatch, probe_error=RuntimeError("mwg blocked"),
    )

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
    )

    assert written == 0
    assert batch_calls == []
    assert not list((repo.store.data_dir / "kline_daily").glob("date=*"))


def test_sync_keeps_partial_stream_success_without_fallback(monkeypatch, repo):
    """部分成功 (written>0) 不兜底: 缺口由 zero_row_out 上报, 下轮自愈。"""
    provider = _StreamingProvider([_daily("000001.SZ", date(2020, 1, 2))])
    _route_fuyao(monkeypatch, provider)
    batch_calls = _stub_eastmoney(monkeypatch)
    zero_rows: list[str] = []

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ", "000002.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
        zero_row_out=zero_rows,
    )

    assert written == 1
    assert batch_calls == []
    assert zero_rows == ["000002.SZ"]


class _FailingGetDailyProvider:
    """模拟 baostock/tdx 类非流式源: get_daily 整体抛异常。"""

    def get_daily(self, *args, **kwargs):
        raise RuntimeError("provider down")


class _EmptyGetDailyProvider:
    """非流式源返回空 df。"""

    def get_daily(self, *args, **kwargs):
        return pl.DataFrame()


def test_sync_falls_back_when_get_daily_raises(monkeypatch, repo):
    _route_fuyao(monkeypatch, _FailingGetDailyProvider())
    _stub_eastmoney(
        monkeypatch,
        probe=_daily("000001.SZ", date(2020, 1, 2)),
        batch=_daily("000001.SZ", date(2020, 1, 2)),
    )

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
    )

    assert written == 1
    stored = pl.read_parquet(
        repo.store.data_dir / "kline_daily" / "date=2020-01-02" / "part.parquet"
    )
    assert set(stored["symbol"].to_list()) == {"000001.SZ"}


def test_sync_falls_back_when_get_daily_returns_empty(monkeypatch, repo):
    _route_fuyao(monkeypatch, _EmptyGetDailyProvider())
    _stub_eastmoney(
        monkeypatch,
        probe=_daily("000001.SZ", date(2020, 1, 2)),
        batch=_daily("000001.SZ", date(2020, 1, 2)),
    )

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
    )

    assert written == 1


class _DataFrameCallbackProvider:
    """模拟 baostock/tdx: iter_daily 的 on_chunk_done 回传每块 DataFrame。"""

    def __init__(self, chunks):
        self.chunks = chunks

    def iter_daily(self, *args, on_chunk_done=None, **kwargs):
        for df in self.chunks:
            if on_chunk_done:
                on_chunk_done(df)
            yield df


class _ProgressCallbackProvider:
    """模拟 fuyao/custom: iter_daily 的 on_chunk_done 回传 (cur, total)。"""

    def __init__(self, chunks):
        self.chunks = chunks

    def iter_daily(self, *args, on_chunk_done=None, **kwargs):
        for i, df in enumerate(self.chunks):
            if on_chunk_done:
                on_chunk_done(i + 1, len(self.chunks))
            yield df


def test_sync_accepts_dataframe_style_chunk_callback(monkeypatch, repo):
    provider = _DataFrameCallbackProvider([
        _daily("000001.SZ", date(2020, 1, 2)),
        _daily("000002.SZ", date(2020, 1, 2)),
    ])
    _route_fuyao(monkeypatch, provider)
    progress: list[tuple[int, int]] = []

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ", "000002.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
        on_chunk_done=lambda cur, tot: progress.append((cur, tot)),
    )

    assert written == 2
    assert progress == [(1, 2), (2, 2)]


def test_sync_passes_through_progress_style_chunk_callback(monkeypatch, repo):
    provider = _ProgressCallbackProvider([
        _daily("000001.SZ", date(2020, 1, 2)),
        _daily("000002.SZ", date(2020, 1, 2)),
    ])
    _route_fuyao(monkeypatch, provider)
    progress: list[tuple[int, int]] = []

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ", "000002.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
        on_chunk_done=lambda cur, tot: progress.append((cur, tot)),
    )

    assert written == 2
    assert progress == [(1, 2), (2, 2)]


def test_sync_sweeps_only_stale_staging(monkeypatch, repo):
    staging = repo.store.data_dir / ".daily_sync_staging"
    stale = staging / "stale"
    fresh = staging / "fresh"
    stale.mkdir(parents=True)
    fresh.mkdir()
    os.utime(stale, (1, 1))
    provider = _StreamingProvider([])
    _route_fuyao(monkeypatch, provider)
    # 零行 provider 会触发东财兜底: 探针返回空 (窗口无数据) 跳过全量请求
    _stub_eastmoney(monkeypatch, probe=pl.DataFrame())

    written = kline_sync.sync_and_persist_daily_batch(
        ["000001.SZ"], repo, object(),
        start_date=datetime(2020, 1, 1), end_date=datetime(2020, 1, 2),
    )

    assert written == 0
    assert not stale.exists()
    assert fresh.exists()
