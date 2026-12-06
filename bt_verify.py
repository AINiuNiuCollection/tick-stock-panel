# -*- coding: utf-8 -*-
import json, time, urllib.request, urllib.error
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path, payload=None, method=None, timeout=300):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Content-Type": "application/json", **COOKIE},
        method=method or ("POST" if data is not None else "GET"))
    try:
        raw = urllib.request.urlopen(req, timeout=timeout).read()
        return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read()[:400].decode(errors="replace")}

r = call("/api/backtest/strategy/run", {
    "strategy_id": "custom_c7_panpan_momentum",
    "symbols": ["512100.SH"],
    "asset_type": "etf",
    "start": "2025-09-09",
    "end": "2026-11-03",
    "fees_pct": 0.0, "commission_pct": 0.0, "stamp_tax_pct": 0.0, "slippage_bps": 0,
    "initial_capital": 100000.0,
})
if "http_error" in r:
    print("❌", r)
else:
    keep = {k: r.get(k) for k in ("status","error","summary","stats","metrics","trades","equity") if k in r}
    print(json.dumps(keep, ensure_ascii=False)[:1500] if keep else json.dumps(r, ensure_ascii=False)[:800])
