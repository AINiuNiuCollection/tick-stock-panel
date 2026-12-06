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
r = call({"strategy_id":"custom_c7_panpan_momentum","symbols":["000852.SH"],"asset_type":"index",
    "start":"2025-09-09","end":"2026-11-03","initial_capital":1000000})
s = r.get("stats") or {}
sl = s.get("selection_log") or []
print("selection_log 条数:", len(sl))
for item in sl[:8]:
    print(" ", json.dumps(item, ensure_ascii=False)[:300])
ex = s.get("execution") or {}
print("execution:", ex)
for k in ("timing_ms","warnings","coverage","data"):
    if k in r: print(k, ":", str(r[k])[:200])
