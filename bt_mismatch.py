# -*- coding: utf-8 -*-
import json, time, urllib.request, urllib.error
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path, payload=None, timeout=600):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Content-Type": "application/json", **COOKIE},
        method="POST" if data is not None else "GET")
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "detail": e.read()[:200].decode(errors="replace")}
base = {"strategy_id":"custom_c7_panpan_momentum","fees_pct":0,"commission_pct":0,"stamp_tax_pct":0,
        "slippage_bps":0,"initial_capital":1000000,"max_positions":1,"matching":"close_t",
        "start":"2025-09-09","end":"2026-11-03"}
print("用户场景 000852.SH+etf:", json.dumps(call("/api/backtest/strategy/run", {**base, "asset_type":"etf","symbols":["000852.SH"]}), ensure_ascii=False)[:200])
r = call("/api/backtest/strategy/run", {**base, "asset_type":"index","symbols":["000852.SH"]})
print("正确场景 000852.SH+index:", "✅ 笔数=%s" % (r.get("stats") or {}).get("n_trades") if "http_error" not in r else r)
