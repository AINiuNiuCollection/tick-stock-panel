# -*- coding: utf-8 -*-
"""把 chanlun sqlite 的中证1000日线导入 tick-stock-panel 的 kline_index_enriched。

与现有分区 (2025-09-09~2026-11-03) 合并: date 去重, 现有分区优先, sqlite 补齐历史。
"""
import os, sqlite3, glob, shutil
import polars as pl

DATA_DIR = os.path.join("data", "kline_index_enriched")
SYMBOL = "000852.SH"
START = "2015-01-01"

# 1) 现有分区合并
frames = []
for f in sorted(glob.glob(os.path.join(DATA_DIR, "date=*", "*.parquet"))):
    frames.append(pl.read_parquet(f).filter(pl.col("symbol") == SYMBOL))
existing = pl.concat(frames).sort("date").unique(subset=["date"], keep="first") if frames else pl.DataFrame()
print("现有分区 bars:", existing.height,
      "范围:", existing["date"].min() if existing.height else "-",
      "~", existing["date"].max() if existing.height else "-")

# 2) sqlite 历史
con = sqlite3.connect(os.path.expanduser("~/.chanlun_pro/db/chanlun_klines.sqlite"))
rows = con.execute(
    "SELECT dt,o,h,l,c,v FROM a_klines_sh_0008 WHERE code=? AND f='d' AND dt>=? ORDER BY dt",
    (SYMBOL.replace(".SH", ".SH"),  # code 是 SH.000852
     ) if False else ("SH.000852", START + " 00:00:00.000000"),
).fetchall()
con.close()
hist = pl.DataFrame({
    "date": [r[0][:10] for r in rows],
    "open": [float(r[1]) for r in rows],
    "high": [float(r[2]) for r in rows],
    "low": [float(r[3]) for r in rows],
    "close": [float(r[4]) for r in rows],
    "volume": [float(r[5]) for r in rows],
    "amount": [float(r[4]) * float(r[5]) for r in rows],
}).with_columns(pl.col("date").str.to_date())
print("sqlite bars:", hist.height, "范围:", hist["date"].min(), "~", hist["date"].max())

# 3) 合并: 现有优先, sqlite 补齐
if existing.height:
    have = set(existing["date"].to_list())
    hist = hist.filter(~pl.col("date").is_in(list(have)))
merged = pl.concat([existing.select(hist.columns), hist]).sort("date").unique(subset=["date"], keep="first")
merged = merged.with_columns([
    pl.col("close").alias("raw_close"),
    pl.col("high").alias("raw_high"),
    pl.col("low").alias("raw_low"),
    pl.lit(SYMBOL).alias("symbol"),
]).select(["symbol", "date", "open", "high", "low", "close", "volume", "amount", "raw_close", "raw_high", "raw_low"])
print("合并后 bars:", merged.height, "范围:", merged["date"].min(), "~", merged["date"].max())

# 4) 按 date 分区覆写 (先备份整个目录)
backup = DATA_DIR + "_backup_20261206"
if not os.path.exists(backup):
    shutil.copytree(DATA_DIR, backup)
    print("已备份原目录 ->", backup)

for d in merged["date"].unique().to_list():
    part = merged.filter(pl.col("date") == d)
    out_dir = os.path.join(DATA_DIR, f"date={d}")
    os.makedirs(out_dir, exist_ok=True)
    part.write_parquet(os.path.join(out_dir, "part.parquet"))
print("写入分区数:", merged["date"].n_unique())
