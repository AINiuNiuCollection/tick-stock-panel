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
        raw = urllib.request.urlopen(req, timeout=120).read()
        return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read()[:400].decode(errors="replace")}

code = open("data/strategies/custom/custom_c7_panpan_momentum.py", encoding="utf-8").read()
r = call("/api/strategies/code/save", {
    "code": code,
    "strategy_id": "custom_c7_panpan_momentum",
    "target_source": "custom",
    "mode": "create",
    "name": "潘扬策略⑦-动量CMO精选",
    "description": "4日动量%上穿1.5 + CMO10>5 入场; 下穿1.5 + RSI6<60 + RSI14<80 离场",
})
print("save:", json.dumps(r, ensure_ascii=False)[:500])
ss = call("/api/strategies").get("strategies", [])
hit = [s for s in ss if s["id"] == "custom_c7_panpan_momentum"]
print("策略⑦已注册 ✅" if hit else "❌ 未找到")
if hit: print("meta:", {k: hit[0].get(k) for k in ("id","name","asset_types","timeframes","source","execution_backend")})
