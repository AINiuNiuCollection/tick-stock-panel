# -*- coding: utf-8 -*-
import json, time, urllib.request
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
req = urllib.request.Request(BASE + "/api/factors", headers=COOKIE)
r = json.loads(urllib.request.urlopen(req, timeout=60).read())
ids = [f["id"] for f in r["factors"]]
print("uf_ 因子:", [i for i in ids if i.startswith("uf_")])
print("状态:", {f["id"]: f.get("status") for f in r["factors"] if f["id"].startswith("uf_")})
