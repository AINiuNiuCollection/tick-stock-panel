# -*- coding: utf-8 -*-
import json, time, urllib.request
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path):
    req = urllib.request.Request(BASE + path, headers=COOKIE)
    raw = urllib.request.urlopen(req, timeout=60).read()
    return json.loads(raw) if raw else None
for p in ("/api/factors/custom/list", "/api/factors/custom", "/api/factors/factors", "/api/custom-signals/list"):
    try:
        r = call(p)
        if isinstance(r, list): print(p, "->", [x.get("id") for x in r][:10]); continue
        if isinstance(r, dict):
            for k in ("factors","signals","items","columns"):
                if k in r and isinstance(r[k], list):
                    print(p, "->", [x.get("id") for x in r[k]][:10]); break
            else: print(p, "->", str(r)[:120])
    except Exception as e:
        print(p, "ERR", e)
