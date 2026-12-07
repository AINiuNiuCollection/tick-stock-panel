# -*- coding: utf-8 -*-
import polars as pl, glob
files = sorted(glob.glob("../data/kline_etf_enriched/date=*/*.parquet"))
frames = [pl.read_parquet(f).filter(pl.col("symbol")=="512100.SH").select(["date","close"]) for f in files]
df = pl.concat(frames).sort("date")
print("512100.SH enriched bars:", df.height, "| 范围:", df["date"].min(), "~", df["date"].max())
