# -*- coding: utf-8 -*-
import sys; sys.path.insert(0, ".")
from app.tickflow.repository import DataStore, KlineRepository
repo = KlineRepository(DataStore())
for name, fn in [("stock", repo.get_instruments), ("etf", repo.get_etf_instruments), ("index", repo.get_index_instruments)]:
    df = fn()
    cols = df.columns
    has = [c for c in ("code","symbol","asset_type") if c in cols]
    print(name, "rows=%d" % df.height, "cols_has:", has)
    if "code" in cols:
        for probe in ("000852","512100"):
            hit = df.filter(__import__("polars").col("code")==probe)
            if not hit.is_empty():
                print("  %s -> %s" % (probe, hit["symbol"][0] if "symbol" in cols else hit.head(1)))
