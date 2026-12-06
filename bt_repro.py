# -*- coding: utf-8 -*-
"""复现用户完整请求 (含 overrides.basic_filter)"""
import json, time, urllib.request, urllib.parse
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path, payload=None, timeout=600):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Content-Type": "application/json", **COOKIE},
        method="POST" if data is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read() or b"{}")

overrides_user = {
    "basic_filter": {"price_min":3,"price_max":300,"market_cap_min":1000000000,"float_cap_min":None,
        "float_cap_max":None,"amount_min":20000000,"amount_max":None,"turnover_min":None,"turnover_max":None,
        "exclude_st":True,"exclude_new_days":30,
        "boards":["沪主板","深主板","创业板","科创板","北交所"]},
    "entry_signals":["csg_sig_c7_entry"], "exit_signals":["csg_sig_c7_exit"],
    "scoring":{}, "scoring_directions":{}, "scoring_replace":True,
    "stop_loss":None,"take_profit":None,"trailing_stop":None,
    "trailing_take_profit_activate":None,"trailing_take_profit_drawdown":None,
    "score_min":None,"score_max":None,"max_hold_days":None,
    "cooldown_loss_streak":None,"cooldown_days":None,
}
base = {"strategy_id":"custom_c7_panpan_momentum","symbols":["000852.SH"],"asset_type":"index",
    "start":"2025-12-06","end":"2026-12-06","matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
    "commission_pct":0.0002,"stamp_tax_pct":0.001,"slippage_bps":5,"max_positions":10,"max_exposure_pct":1,
    "initial_capital":1000000,"position_sizing":"equal","mode":"position","holding_days":5}

ov_no_filter = {k:v for k,v in overrides_user.items() if k != "basic_filter"}
ov_relaxed = {**overrides_user, "basic_filter": {**overrides_user["basic_filter"], "price_min":None, "price_max":None}}

for tag, ov in [("用户原始(含价格过滤3-300)", overrides_user),
                ("去掉 basic_filter", ov_no_filter),
                ("价格上下限置空", ov_relaxed)]:
    r = call("/api/backtest/strategy/run", {**base, "overrides": ov})
    s = r.get("stats") or {}
    err = r.get("error")
    print("%s: %s" % (tag, "错误="+str(err) if err else "笔数=%s 收益=%.2f%%" % (s.get("n_trades"), (s.get("total_return") or 0)*100)))
