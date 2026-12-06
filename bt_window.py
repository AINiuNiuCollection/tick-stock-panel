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
base = {"strategy_id":"custom_c7_panpan_momentum","symbols":["000852.SH"],"asset_type":"index","initial_capital":1000000}
for tag, s, e in [
    ("2025-09-09~2026-11-03 (之前成功)", "2025-09-09", "2026-11-03"),
    ("2025-12-06~2026-12-06 (用户)",     "2025-12-06", "2026-12-06"),
    ("2025-12-06~2026-11-03",            "2025-12-06", "2026-11-03"),
    ("2025-12-06~2026-06-30",            "2025-12-06", "2026-06-30"),
    ("2026-01-01~2026-06-30",            "2026-01-01", "2026-06-30"),
]:
    r = call({**base, "start": s, "end": e})
    st = r.get("stats") or {}
    err = r.get("error")
    print("%s: %s" % (tag, "错误="+str(err) if err else "笔数=%s 收益=%.2f%%" % (st.get("n_trades"), (st.get("total_return") or 0)*100)))
