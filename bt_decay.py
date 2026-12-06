# -*- coding: utf-8 -*-
"""11 年窗口: 页面参数 vs 逐项还原, 定位年化衰减"""
import json, time, urllib.request, urllib.error
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(payload, timeout=900):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(BASE + "/api/backtest/strategy/run", data=data,
        headers={"Content-Type": "application/json", **COOKIE}, method="POST")
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "detail": e.read()[:200].decode(errors="replace")}

base = {"strategy_id":"custom_c7_panpan_momentum","symbols":["000852.SH"],"asset_type":"index",
    "start":"2015-01-05","end":"2026-12-06","max_positions":1,"max_exposure_pct":1,
    "position_sizing":"equal","initial_capital":1000000,"mode":"position"}
ov = {"entry_signals":["csg_sig_c7_entry"],"exit_signals":["csg_sig_c7_exit"]}
cases = [
    ("1) 页面原样(开盘建仓+全费用)", {**base, "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "commission_pct":0.0002,"stamp_tax_pct":0.001,"slippage_bps":5,"overrides":ov}),
    ("2) 零费用(开盘建仓)", {**base, "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "commission_pct":0,"stamp_tax_pct":0,"slippage_bps":0,"overrides":ov}),
    ("3) 零费用+信号日收盘建仓", {**base, "matching":"close_t","entry_fill":"close_t","exit_fill":"close_t",
        "commission_pct":0,"stamp_tax_pct":0,"slippage_bps":0,"overrides":ov}),
]
for tag, p in cases:
    r = call(p)
    if "http_error" in r: print(tag, "❌", r); continue
    s = r.get("stats") or {}
    print("%s: 笔数=%s 胜率=%.1f%% 累计=%.1f%% 年化=%.2f%% 回撤=%.2f%%" % (
        tag, s.get("n_trades"), (s.get("win_rate") or 0)*100, (s.get("total_return") or 0)*100,
        (s.get("annual_return") or 0)*100, (s.get("max_drawdown") or 0)*100))
