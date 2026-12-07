# -*- coding: utf-8 -*-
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

base = {"strategy_id":"custom_c7_panpan_momentum","symbols":["000852.SH"],"asset_type":"index",
    "start":"2025-12-06","end":"2026-12-06","initial_capital":1000000}
variants = [
    ("A: 最简(无overrides, matching默认)", base),
    ("B: A+matching=open_t+1,ef=close_t,xf=close_t", {**base, "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t"}),
    ("C: B+entry/exit_signals覆盖", {**base, "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "overrides":{"entry_signals":["csg_sig_c7_entry"],"exit_signals":["csg_sig_c7_exit"]}}),
    ("D: C+scoring覆盖", {**base, "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "overrides":{"entry_signals":["csg_sig_c7_entry"],"exit_signals":["csg_sig_c7_exit"],"scoring":{},"scoring_directions":{},"scoring_replace":True}}),
    ("E: D+max_positions=10/exposure=1/sizing=equal/mode=position/holding_days=5", {**base, "matching":"open_t+1","entry_fill":"close_t","exit_fill":"close_t",
        "overrides":{"entry_signals":["csg_sig_c7_entry"],"exit_signals":["csg_sig_c7_exit"],"scoring":{},"scoring_directions":{},"scoring_replace":True},
        "max_positions":10,"max_exposure_pct":1,"position_sizing":"equal","mode":"position","holding_days":5}),
]
for tag, payload in variants:
    r = call(payload)
    s = r.get("stats") or {}
    err = r.get("error")
    print("%s: %s" % (tag, "错误="+str(err) if err else "笔数=%s 收益=%.2f%%" % (s.get("n_trades"), (s.get("total_return") or 0)*100)))
