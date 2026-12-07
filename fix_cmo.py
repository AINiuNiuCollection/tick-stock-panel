# -*- coding: utf-8 -*-
"""修复 uf_cmo_10: 由"上涨占比"口径改为标准 CMO (up-down)/(up+down)*100"""
import json, time, urllib.request

BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}

def call(path, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Content-Type": "application/json", **COOKIE},
        method=method or ("POST" if data is not None else "GET"))
    return json.load(urllib.request.urlopen(req, timeout=120))

FORMULA = ("100 * (ts_sum(max(ts_delta(close, 1), 0), 10) - ts_sum(max(-ts_delta(close, 1), 0), 10))"
           " / (ts_sum(max(ts_delta(close, 1), 0), 10) + ts_sum(max(-ts_delta(close, 1), 0), 10))")
payload = dict(
    label="CMO(10)", group="动量",
    formula=FORMULA,
    description="钱德动量摆动指标（标准口径: (上涨和-下跌和)/(上涨和+下跌和)*100）",
    direction="high",
)
try:
    r = call("/api/factors/custom/uf_cmo_10/update", payload)
    print("更新成功 ✅ v%s 状态=%s" % (r.get("version"), r.get("status")))
    print("公式:", r.get("formula"))
except Exception as e:
    body = getattr(e, "read", lambda: b"")()
    print("❌", (body or str(e))[:500])
