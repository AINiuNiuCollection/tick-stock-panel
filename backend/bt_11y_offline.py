# -*- coding: utf-8 -*-
import sys
from datetime import date
sys.path.insert(0, ".")
from app.tickflow.repository import DataStore
from app.factors.store import load_into_registry
store = DataStore(); load_into_registry(store.data_dir)
from app.backtest.strategy import StrategyBacktestConfig
from app.backtest.worker import make_worker_task, run_worker_task

cfg = StrategyBacktestConfig(
    strategy_id="custom_c7_panpan_momentum", symbols=["000852.SH"],
    start=date(2015, 1, 5), end=date(2026, 12, 4),
    matching="close_t", commission_pct=0, stamp_tax_pct=0, slippage_bps=0,
    max_positions=1, max_exposure_pct=1, position_sizing="equal",
    initial_capital=1000000, mode="position", asset_type="index",
)

def main():
    task = make_worker_task("backtest", store.data_dir, cfg)
    r = run_worker_task(task)
    if isinstance(r, dict):
        s = r.get("stats") or {}
        print("笔数=%s 胜率=%.1f%% 累计=%.1f%% 年化=%.2f%% 回撤=%.2f%%" % (
            s.get("n_trades"), (s.get("win_rate") or 0) * 100, (s.get("total_return") or 0) * 100,
            (s.get("annual_return") or 0) * 100, (s.get("max_drawdown") or 0) * 100))
        tr = r.get("trades") or []
        if tr:
            print("首笔:", tr[0].get("entry_date"), "->", tr[0].get("exit_date"),
                  "| 末笔:", tr[-1].get("entry_date"), "->", tr[-1].get("exit_date"))
    else:
        s = getattr(r, "stats", None)
        print("result type:", type(r), str(s)[:300])

if __name__ == "__main__":
    main()
