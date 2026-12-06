# -*- coding: utf-8 -*-
import sys; sys.path.insert(0, ".")
import polars as pl, numpy as np, pandas as pd, glob
from app.factors.store import load_into_registry
from app.tickflow.repository import DataStore
from app.strategy.scoring import materialize_scoring_columns
store = DataStore(); load_into_registry(store.data_dir)

# 直接编译测试 Wilder RSI 公式
from app.factors.dsl import compile_formula, FACTOR_COLUMN
f = ("100 * ts_ewm(max(ts_delta(close, 1), 0), 14)"
     " / (ts_ewm(max(ts_delta(close, 1), 0), 14) + ts_ewm(max(-ts_delta(close, 1), 0), 14))")
cf = compile_formula(f)
print("编译:", cf.ok, cf.errors if not cf.ok else "", "warmup:", cf.warmup_bars)

files = sorted(glob.glob("../data/kline_index_enriched/date=*/*.parquet"))
frames = [pl.read_parquet(x).filter(pl.col("symbol")=="000852.SH") for x in files]
df = pl.concat(frames).sort("date").select(["date","symbol","close"])
out = cf.frame_transform(df)
v_dsl = out[FACTOR_COLUMN].to_numpy()

# 参照: pandas Wilder
s = pd.Series(df["close"].to_numpy()); d = s.diff()
ag = d.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
al = (-d.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
ref = (100*ag/(ag+al)).fillna(50).values
m = ~np.isnan(v_dsl) & ~np.isnan(ref)
# 跳过前 70 根收敛期
skip = 70
print("Wilder RSI14 最大差(跳过前70根): %.6f" % np.max(np.abs(v_dsl[m][skip:]-ref[m][skip:])))
print("样本: dsl[100:105] =", np.round(v_dsl[100:105],3), "| ref =", np.round(ref[100:105],3))
