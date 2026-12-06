# -*- coding: utf-8 -*-
import json, time, urllib.request, urllib.error
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(payload, timeout=600):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(BASE + "/api/backtest/strategy/run", data=data,
        headers={"Content-Type": "application/json", **COOKIE}, method="POST")
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "detail": e.read()[:250].decode(errors="replace")}
r = call({"strategy_id":"custom_c7_panpan_momentum","symbols":["000852.SH"],"asset_type":"index",
    "start":"2015-01-05","end":"2026-12-04",
    "matching":"close_t","commission_pct":0,"stamp_tax_pct":0,"slippage_bps":0,
    "max_positions":1,"max_exposure_pct":1,"position_sizing":"equal",
    "initial_capital":500000000,"mode":"position"})
if "http_error" in r: print("❌", r)
else:
    s = r.get("stats") or {}
    print("指数 2015-01-05~2026-12-04 (信号日收盘/满仓/零费): 笔数=%s 胜率=%.1f%% 累计=%.1f%% 年化=%.2f%% 回撤=%.2f%%" % (
        s.get("n_trades"), (s.get("win_rate") or 0)*100, (s.get("total_return") or 0)*100,
        (s.get("annual_return") or 0)*100, (s.get("max_drawdown") or 0)*100))
    tr = r.get("trades") or []
    if tr: print("首笔:", tr[0].get("entry_date"), "->", tr[0].get("exit_date"), "| 末笔:", tr[-1].get("entry_date"), "->", tr[-1].get("exit_date"))
