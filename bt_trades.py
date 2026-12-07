# -*- coding: utf-8 -*-
import json, time, urllib.request, urllib.error
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path, payload=None, timeout=300):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Content-Type": "application/json", **COOKIE},
        method="POST" if data is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read() or b"{}")

r = call("/api/backtest/strategy/run", {
    "strategy_id": "custom_c7_panpan_momentum",
    "symbols": ["000852.SH"], "asset_type": "index",
    "start": "2025-09-09", "end": "2026-11-03",
    "fees_pct": 0.0, "commission_pct": 0.0, "stamp_tax_pct": 0.0, "slippage_bps": 0,
    "initial_capital": 2000000.0, "max_positions": 1, "matching": "close_t",
})
for k in ("trades", "trade_records", "transactions", "deals"):
    if k in r:
        print(k, json.dumps(r[k], ensure_ascii=False)[:2000]); break
else:
    print("keys:", list(r.keys()))
