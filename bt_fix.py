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
cases = [
    ("index 000852(无后缀,修复前❌)", {"asset_type":"index","symbols":["000852"]}),
    ("index 000852.SH",             {"asset_type":"index","symbols":["000852.SH"]}),
    ("etf  512100(无后缀,修复前❌)", {"asset_type":"etf","symbols":["512100"]}),
    ("stock 000852(无后缀→SZ)",     {"asset_type":"stock","symbols":["000852"]}),
]
for tag, extra in cases:
    r = call("/api/backtest/strategy/run", {**base, **extra})
    if "http_error" in r: print(tag, "❌", r); continue
    s = r.get("stats") or {}
    err = r.get("error")
    print("%s: %s" % (tag, "错误="+str(err) if err else "✅ 笔数=%s 收益=%.2f%% 回撤=%.2f%%" % (s.get("n_trades"), (s.get("total_return") or 0)*100, (s.get("max_drawdown") or 0)*100)))
