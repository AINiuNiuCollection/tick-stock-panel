# -*- coding: utf-8 -*-
import json, time, urllib.request, urllib.error
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Content-Type": "application/json", **COOKIE},
        method=method or ("POST" if data is not None else "GET"))
    try:
        return json.loads(urllib.request.urlopen(req, timeout=120).read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read()[:300].decode(errors="replace")}

def wilder(n):
    return ("100 * ts_ewm(max(ts_delta(close, 1), 0), {n})"
            " / (ts_ewm(max(ts_delta(close, 1), 0), {n}) + ts_ewm(max(-ts_delta(close, 1), 0), {n}))").format(n=n)

for fid, n in [("uf_rsi_6", 6), ("uf_rsi_14", 14)]:
    r = call(f"/api/factors/custom/{fid}/update", {
        "label": f"RSI({n})", "group": "动量",
        "formula": wilder(n),
        "description": f"Wilder RSI {n}日 (ewm alpha=1/n, 与自研引擎口径一致)",
        "direction": "high",
    })
    print(fid, "->", "✅ v%s" % r.get("version") if "http_error" not in r else r)
