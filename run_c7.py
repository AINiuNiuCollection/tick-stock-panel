# -*- coding: utf-8 -*-
import json, time, urllib.request

BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())

payload = {
  "symbols": ["000852.SH"],
  "start": "2015-01-05", "end": "2026-11-03",
  "entries": ["sig_c7_entry"], "exits": ["sig_c7_exit"],
  "stop_loss_pct": None, "max_hold_days": None,
  "fees_pct": 0, "slippage_bps": 0,
  "matching": "close_t", "asset_type": "index",
}
req = urllib.request.Request(BASE + "/api/backtest/run", data=json.dumps(payload).encode(),
    headers={"Content-Type": "application/json", "Cookie": f"tf_session={TOKEN}"}, method="POST")
t0 = time.time()
r = json.load(urllib.request.urlopen(req, timeout=580))
print("耗时 %.1fs" % (time.time()-t0))
out = {k: r[k] for k in ("config","stats")}
if "error" in (r.get("stats") or {}): print("错误:", r["stats"])
json.dump(r, open("C:/Users/wy/c7_backtest_result.json","w"), ensure_ascii=False)
st = r["stats"]
for k in ["total_return","cagr","annual_return","max_drawdown","sharpe","win_rate","total_trades","n_trades","profit_factor","calmar"]:
    if k in st: print("%s: %s" % (k, st[k]))
print("--- stats 全部 ---")
print(json.dumps(st, ensure_ascii=False, indent=1)[:1500])
tr = r.get("trades") or []
print("成交笔数:", len(tr), "| 前3笔:", json.dumps(tr[:3], ensure_ascii=False)[:400])
