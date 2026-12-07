# -*- coding: utf-8 -*-
"""策略⑦ 满仓口径验证: max_positions=1 (单标的全仓)"""
import json, time, urllib.request, urllib.error
BASE = "http://localhost:3011"
sessions = json.load(open("data/user_data/auth.json"))["sessions"]
TOKEN = next(t for t, e in sessions.items() if e > time.time())
COOKIE = {"Cookie": f"tf_session={TOKEN}"}
def call(path, payload=None, timeout=300):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data,
        headers={"Content-Type": "application/json", **COOKIE},
        method="POST" if data is not None else "GET")
    try:
        raw = urllib.request.urlopen(req, timeout=timeout).read()
        return json.loads(raw) if raw else {"ok": True}
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read()[:300].decode(errors="replace")}

for mp, tag in [(1, "满仓1标的"), (2, "半仓2标的")]:
    r = call("/api/backtest/strategy/run", {
        "strategy_id": "custom_c7_panpan_momentum",
        "symbols": ["512100.SH"],
        "asset_type": "etf",
        "start": "2025-09-09",
        "end": "2026-11-03",
        "fees_pct": 0.0, "commission_pct": 0.0, "stamp_tax_pct": 0.0, "slippage_bps": 0,
        "initial_capital": 100000.0,
        "matching": "close_t",
        "max_positions": mp,
    })
    if "http_error" in r:
        print(tag, "❌", r); continue
    s = r.get("stats", {})
    print("%s: 笔数=%s 胜率=%.0f%% 总收益=%.2f%% 年化=%.2f%% 回撤=%.2f%% 平均敞口=%.0f%%" % (
        tag, s.get("n_trades"), (s.get("win_rate") or 0)*100, (s.get("total_return") or 0)*100,
        (s.get("annual_return") or 0)*100, (s.get("max_drawdown") or 0)*100, (s.get("avg_exposure") or 0)*100))
