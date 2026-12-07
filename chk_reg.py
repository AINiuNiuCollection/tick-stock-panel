# -*- coding: utf-8 -*-
import json, time, urllib.request
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path):
    req = urllib.request.Request(BASE + path, headers=COOKIE)
    return json.loads(urllib.request.urlopen(req, timeout=60).read() or b"{}")
r = call("/api/factors/custom")
factors = r if isinstance(r, list) else r.get("factors", r.get("items", []))
print("自定义因子:", [f.get("id") for f in factors] if isinstance(factors, list) else r)
s = call("/api/custom-signals")
sigs = s if isinstance(s, list) else s.get("signals", s.get("items", []))
print("自定义信号:", [x.get("id") for x in sigs] if isinstance(sigs, list) else s)
