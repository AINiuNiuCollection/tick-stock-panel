# -*- coding: utf-8 -*-
"""逐项还原口径差异: 用户页面参数 vs 离线基准口径"""
import json, time, urllib.request
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(payload, timeout=600):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(BASE + "/api/backtest/strategy/run", data=data,
        headers={"Content-Type": "application/json", **COOKIE}, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read() or b"{}")

ov_signals = {"entry_signals":["csg_sig_c7_entry"],"exit_signals":["csg_sig_c7_exit"]}
base = {"strategy_id":"custom_c7_panpan_momentum","symbols":["512100.SH"],"asset_type":"etf",
    "start":"2025-12-06","end":"2026-12-06","initial_capital":1000000}

cases = [
    ("① 页面原样(次日开盘+费用+10仓位+5天强平)", {**base,
        "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "commission_pct":0.0002,"stamp_tax_pct":0.001,"slippage_bps":5,
        "max_positions":10,"max_exposure_pct":1,"position_sizing":"equal",
        "mode":"position","holding_days":5,"overrides":ov_signals}),
    ("② ①但去掉5天强平", {**base,
        "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "commission_pct":0.0002,"stamp_tax_pct":0.001,"slippage_bps":5,
        "max_positions":10,"max_exposure_pct":1,"position_sizing":"equal",
        "mode":"position","overrides":ov_signals}),
    ("③ ②+满仓单标的", {**base,
        "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "commission_pct":0.0002,"stamp_tax_pct":0.001,"slippage_bps":5,
        "max_positions":1,"max_exposure_pct":1,"position_sizing":"equal",
        "mode":"position","overrides":ov_signals}),
    ("④ ③+零费用零滑点", {**base,
        "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "commission_pct":0,"stamp_tax_pct":0,"slippage_bps":0,
        "max_positions":1,"max_exposure_pct":1,"position_sizing":"equal",
        "mode":"position","overrides":ov_signals}),
    ("⑤ ④+信号日收盘成交(=离线口径)", {**base,
        "matching":"close_t","entry_fill":"close_t","exit_fill":"close_t",
        "commission_pct":0,"stamp_tax_pct":0,"slippage_bps":0,
        "max_positions":1,"max_exposure_pct":1,"position_sizing":"equal",
        "mode":"position","overrides":ov_signals}),
]
for tag, payload in cases:
    r = call(payload)
    s = r.get("stats") or {}
    err = r.get("error")
    if err: print("%s: 错误=%s" % (tag, err)); continue
    print("%s: 笔数=%s 胜率=%.0f%% 收益=%.2f%% 回撤=%.2f%%" % (
        tag, s.get("n_trades"), (s.get("win_rate") or 0)*100,
        (s.get("total_return") or 0)*100, (s.get("max_drawdown") or 0)*100))
