# -*- coding: utf-8 -*-
"""风格罗盘测试 — 同基归一叠加 + 券商/银行、中证2000/沪深300 比值口径。

覆盖: _compass_pair 比值/分位/相对强弱、_compass_series 公共交易日归一、
端点字段契约、缺指数降级、window 校验。
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest
from fastapi import HTTPException

from app.api.market import _compass_pair, _compass_series, market_style_compass


def _business_days(start: date, n: int) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _make_df(symbol: str, dates: list[date], closes: list[float]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [symbol] * len(dates),
            "date": dates,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1e6] * len(dates),
            "amount": [1e10] * len(dates),
        }
    )


def _write_partitions(root: Path, rows: pl.DataFrame) -> None:
    for (d,), part in rows.partition_by("date", maintain_order=True, as_dict=True).items():
        pdir = root / f"date={d.isoformat()}"
        pdir.mkdir(parents=True, exist_ok=True)
        part.write_parquet(pdir / "part.parquet")  # 生产布局: parquet 内保留 date 列


class TestCompassPair:
    def test_ratio_rebased_ma_percentile_relchg(self):
        dates = _business_days(date(2024, 1, 2), 25)
        # 分子首日 100 → 末日 110 (+10%); 分母恒 50 → 比值单调升, 分位=100
        num = _make_df("AAA.SZ", dates, [100.0 + 10 * i / 24 for i in range(25)])
        den = _make_df("BBB.SZ", dates, [50.0] * 25)
        res = _compass_pair(num, den, window=20)
        assert res["available"]
        assert res["n"] == 20  # tail(window)
        assert res["ratio"][0] == pytest.approx(100.0)
        assert res["ma20"][0] is None  # 前 19 根无 MA20
        assert res["ma20"][-1] is not None
        assert res["percentile"] == 100.0  # 末日为窗口最高
        assert res["num_chg_pct"] > 0
        assert res["den_chg_pct"] == pytest.approx(0.0)

    def test_empty_inputs_return_unavailable(self):
        empty = pl.DataFrame()
        assert _compass_pair(empty, empty, 20)["available"] is False
        df = _make_df("AAA.SZ", _business_days(date(2024, 1, 2), 25), [100.0] * 25)
        assert _compass_pair(df, empty, 20)["available"] is False
        assert _compass_pair(empty, df, 20)["available"] is False

    def test_denominator_zero_close_dropped(self):
        dates = _business_days(date(2024, 1, 2), 25)
        num = _make_df("AAA.SZ", dates, [100.0] * 25)
        den_closes = [0.0] + [50.0] * 24  # 首日分母为 0
        den = _make_df("BBB.SZ", dates, den_closes)
        res = _compass_pair(num, den, 20)
        # tail(20) 后窗口内无 0 值, 正常可用
        assert res["available"] and res["n"] == 20


class TestCompassSeries:
    def test_common_dates_rebased(self):
        dates = _business_days(date(2024, 1, 2), 25)
        frames = {
            "AAA.SZ": _make_df("AAA.SZ", dates, [100.0 + i for i in range(25)]),
            "BBB.SZ": _make_df("BBB.SZ", dates, [200.0] * 25),  # 平 → 恒 100
        }
        res = _compass_series(frames, window=20)
        assert res["available"]
        assert res["n"] == 20
        assert len(res["dates"]) == 20
        assert res["series"]["AAA.SZ"][0] == pytest.approx(100.0)
        assert res["series"]["AAA.SZ"][-1] > 100.0
        assert res["series"]["BBB.SZ"] == [100.0] * 20  # 平盘 rebased 恒 100

    def test_disjoint_dates_yields_empty(self):
        frames = {
            "AAA.SZ": _make_df("AAA.SZ", _business_days(date(2024, 1, 2), 25), [100.0] * 25),
            "BBB.SZ": _make_df(
                "BBB.SZ", _business_days(date(2025, 6, 2), 25), [50.0] * 25
            ),
        }
        res = _compass_series(frames, 20)
        assert res["available"] is False

    def test_empty_frames(self):
        assert _compass_series({}, 20)["available"] is False


class TestStyleCompassEndpoint:
    def _fixture(self, tmp_path: Path, symbols_closes: dict[str, list[float]]) -> Path:
        dates = _business_days(date(2024, 1, 2), 25)
        rows = pl.concat(
            [_make_df(sym, dates, closes) for sym, closes in symbols_closes.items()]
        )
        root = tmp_path / "kline_index_daily"
        _write_partitions(root, rows)
        return tmp_path

    def test_full_payload_contract(self, tmp_path, monkeypatch):
        from app.config import settings

        dates = _business_days(date(2024, 1, 2), 25)
        closes = {
            "399975.SZ": [100.0 + 2 * i for i in range(25)],  # 券商最强
            "399986.SZ": [100.0] * 25,                          # 银行平盘
            "932000.SH": [100.0 + i for i in range(25)],
            "000300.SH": [100.0 + 0.5 * i for i in range(25)],
        }
        monkeypatch.setattr(settings, "data_dir", self._fixture(tmp_path, closes))
        res = market_style_compass(window=20)
        assert res["window"] == 20
        assert res["as_of"] == dates[-1].isoformat()
        assert res["names"]["399975.SZ"] == "证券公司"
        assert set(res["overlay"]["series"]) == set(closes)
        assert res["overlay"]["n"] == 20
        assert all(s[0] == pytest.approx(100.0) for s in res["overlay"]["series"].values())

        ra = res["pairs"]["risk_appetite"]
        assert ra["available"]
        assert ra["label"] == "券商/银行"
        assert ra["left"] == "防御" and ra["right"] == "进攻"
        assert ra["numerator"]["name"] == "证券公司"
        assert ra["ratio_chg_pct"] > 0  # 券商强于银行
        assert ra["num_chg_pct"] > ra["den_chg_pct"]

        sr = res["pairs"]["size_rotation"]
        assert sr["available"]
        assert sr["numerator"]["symbol"] == "932000.SH"

    def test_missing_index_degrades_per_dimension(self, tmp_path, monkeypatch):
        from app.config import settings

        closes = {
            "399975.SZ": [100.0] * 25,
            "399986.SZ": [100.0] * 25,
            # 932000 / 000300 缺失 → size_rotation 不可用, risk_appetite 正常
        }
        monkeypatch.setattr(settings, "data_dir", self._fixture(tmp_path, closes))
        res = market_style_compass(window=20)
        assert res["pairs"]["risk_appetite"]["available"] is True
        assert res["pairs"]["size_rotation"]["available"] is False
        assert set(res["overlay"]["series"]) == set(closes)

    def test_all_missing(self, tmp_path, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        res = market_style_compass(window=20)
        assert res["overlay"]["available"] is False
        assert all(p["available"] is False for p in res["pairs"].values())
        assert res["as_of"] == ""

    def test_window_validation(self, tmp_path, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "data_dir", tmp_path)
        for bad in (19, 501):
            with pytest.raises(HTTPException) as ei:
                market_style_compass(window=bad)
            assert ei.value.status_code == 400
