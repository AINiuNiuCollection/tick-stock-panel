"""潘扬策略⑦(高胜率精选) — 4日动量上穿1.5%入场 + CMO10/RSI 双过滤离场

入场: mom_pct_4 上穿 1.5 (当日>1.5 且 前一日<=1.5) 且 CMO(10) > 5
离场: mom_pct_4 下穿 1.5 (当日<1.5 且 前一日>=1.5) 且 RSI(6) < 60 且 RSI(14) < 80
因子/信号均为自定义因子引擎 (uf_* 因子 + sig_c7_* 信号, csg_ 前缀列)。
"""

META = {
    "id": "custom_c7_panpan_momentum",
    "name": "潘扬策略⑦-动量CMO精选",
    "description": "4日动量%上穿1.5 + CMO10>5 入场; 下穿1.5 + RSI6<60 + RSI14<80 离场",
    "tags": ["动量", "CMO", "RSI", "指数波段"],
    "asset_types": ["stock", "etf", "index"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {},
    "required_features": ["csg_sig_c7_entry", "csg_sig_c7_exit"],
}

ENTRY_SIGNALS = ["csg_sig_c7_entry"]
EXIT_SIGNALS = ["csg_sig_c7_exit"]
REQUIRED_FEATURES = ["csg_sig_c7_entry", "csg_sig_c7_exit"]


import polars as pl


def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    """无候选过滤 — 入离场完全由自定义信号 (csg_sig_c7_*) 驱动。"""
    del df, params
    return pl.lit(True)
