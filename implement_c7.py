# -*- coding: utf-8 -*-
"""实施策略⑦：创建因子+信号（复用 auth.json 中的有效会话）"""
import json, urllib.request

BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
import time
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}

def call(path, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Content-Type": "application/json", **COOKIE},
        method=method or ("POST" if data is not None else "GET"))
    return json.load(urllib.request.urlopen(req, timeout=120))

FACTORS = [
  dict(id="uf_mom_pct_4", label="动量%(4日)", group="动量",
       formula="(close - ts_delay(close, 4)) / ts_delay(close, 4) * 100",
       description="4日涨跌幅%（策略⑦基础信号）", direction="high"),
  dict(id="uf_cmo_10", label="CMO(10)", group="动量",
       formula="100 * ts_sum(max(ts_delta(close, 1), 0), 10) / ts_sum(abs(ts_delta(close, 1)), 10)",
       description="钱德动量摆动指标（简单和口径）", direction="high"),
  dict(id="uf_rsi_6", label="RSI(6)", group="动量",
       formula="100 * ts_sum(max(ts_delta(close, 1), 0), 6) / (ts_sum(max(ts_delta(close, 1), 0), 6) + ts_sum(-min(ts_delta(close, 1), 0), 6))",
       description="RSI 6日（简单和口径）", direction="high"),
  dict(id="uf_rsi_14", label="RSI(14)", group="动量",
       formula="100 * ts_sum(max(ts_delta(close, 1), 0), 14) / (ts_sum(max(ts_delta(close, 1), 0), 14) + ts_sum(-min(ts_delta(close, 1), 0), 14))",
       description="RSI 14日（简单和口径）", direction="high"),
]
for f in FACTORS:
    try:
        r = call("/api/factors/custom", f)
        print("因子 %s ✅ v%s" % (r["id"], r["version"]))
    except Exception as e:
        body = getattr(e, "read", lambda: b"")()
        print("因子 %s ❌ %s" % (f["id"], (body or str(e))[:200]))

SIGNALS = [
  dict(id="sig_c7_entry", name="策略⑦入场: mom4上穿1.5 & CMO10>5", kind="entry", enabled=True,
       timeframe="daily", min_bars=20,
       conditions=[
         dict(left="uf_mom_pct_4", op=">", right="1.5", leftDays=0, rightDays=0),
         dict(left="uf_mom_pct_4", op="<=", right="1.5", leftDays=1, rightDays=0),
         dict(left="uf_cmo_10", op=">", right="5", leftDays=0, rightDays=0),
       ]),
  dict(id="sig_c7_exit", name="策略⑦出场: mom4下穿1.5 & RSI6<60 & RSI14<80", kind="exit", enabled=True,
       timeframe="daily", min_bars=20,
       conditions=[
         dict(left="uf_mom_pct_4", op="<", right="1.5", leftDays=0, rightDays=0),
         dict(left="uf_mom_pct_4", op=">=", right="1.5", leftDays=1, rightDays=0),
         dict(left="uf_rsi_6", op="<", right="60", leftDays=0, rightDays=0),
         dict(left="uf_rsi_14", op="<", right="80", leftDays=0, rightDays=0),
       ]),
]
for s in SIGNALS:
    try:
        r = call("/api/custom-signals", s)
        print("信号 %s ✅" % r["signal"]["id"])
    except Exception as e:
        body = getattr(e, "read", lambda: b"")()
        print("信号 %s ❌ %s" % (s["id"], (body or str(e))[:300]))
