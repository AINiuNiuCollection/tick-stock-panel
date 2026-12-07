# -*- coding: utf-8 -*-
"""复现 UI 默认参数组合, 找出'无数据'的触发条件"""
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

cases = [
    ("UI默认: stock 全市场 近3月", {"asset_type":"stock","symbols":[],"start":"2026-09-06","end":"2026-12-06"}),
    ("UI默认: index 全市场 近3月", {"asset_type":"index","symbols":[],"start":"2026-09-06","end":"2026-12-06"}),
    ("index + 000852 近3月",       {"asset_type":"index","symbols":["000852.SH"],"start":"2026-09-06","end":"2026-12-06"}),
    ("etf + 512100 近3月",         {"asset_type":"etf","symbols":["512100.SH"],"start":"2026-09-06","end":"2026-12-06"}),
]
base = {"strategy_id":"custom_c7_panpan_momentum","fees_pct":0,"commission_pct":0,"stamp_tax_pct":0,
        "slippage_bps":0,"initial_capital":1000000,"max_positions":1,"matching":"close_t"}
for tag, extra in cases:
    r = call("/api/backtest/strategy/run", {**base, **extra})
    if "http_error" in r: print(tag, "❌", r); continue
    s = r.get("stats") or {}
    err = r.get("error")
    print("%s: %s" % (tag, "错误="+str(err) if err else "✅ 笔数=%s 收益=%.2f%%" % (s.get("n_trades"), (s.get("total_return") or 0)*100)))
