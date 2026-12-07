# -*- coding: utf-8 -*-
import json, time, urllib.request
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path):
    req = urllib.request.Request(BASE + path, headers=COOKIE)
    raw = urllib.request.urlopen(req, timeout=60).read()
    print(path, "->", raw[:400].decode(errors="replace"))
call("/api/factors")
call("/api/custom-signals")
