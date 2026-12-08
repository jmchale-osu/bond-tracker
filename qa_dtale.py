"""
Eyeball the newly parsed bonds in D-Tale after a run. QA only: the weekly pipeline never imports this.

    python qa_dtale.py                  bonds new in the latest snapshot (vs the one before)
    python qa_dtale.py --all            every bond in the latest snapshot
    python qa_dtale.py --as-of DATE     use the snapshot on or before DATE
    python qa_dtale.py --print          print the flagged rows and exit, no browser

Reads through store.py (ArcticDB), so run `python store.py sync` first. D-Tale is bound to
127.0.0.1 only. Sort on the z-score columns or filter `flags` to find outliers in coupon,
maturity, yield, price and spread vs fair value.
Remove: delete this file and its line in requirements-dev.txt.
"""
import sys

import numpy as np
import pandas as pd

import store

HOST, PORT = "127.0.0.1", 40000


def bonds(as_of=None, new_only=True):
    snap = store.snapshot_for(as_of)
    t = store.read("tranches", as_of=snap[len(store.PREFIX):])
    d = store.read("deals", as_of=snap[len(store.PREFIX):])[["accession", "issuer", "trade_date", "filing_date", "url"]]
    m = store.read("model_bonds", as_of=snap[len(store.PREFIX):])[["bond_key", "fair_bps", "residual_bps"]]
    df = t.merge(d, on="accession", how="left").merge(m, on="bond_key", how="left")
    if new_only:
        earlier = [s for s in store.snapshots() if s < snap]
        if earlier:
            before = store.read("tranches", as_of=earlier[-1][len(store.PREFIX):])
            df = df[~df["bond_key"].isin(before["bond_key"])]
    return snap, qa_columns(df)


def zscore(s):
    s = pd.to_numeric(s, errors="coerce")
    sd = s.std()
    return ((s - s.mean()) / sd).round(2) if sd and not np.isnan(sd) else s * np.nan


def qa_columns(df):
    priced = pd.to_datetime(df["trade_date"].fillna(df["filing_date"]), errors="coerce")
    df = df.assign(
        years=((pd.to_datetime(df["maturity_date"], errors="coerce") - priced).dt.days / 365.25).round(2),
        yield_minus_coupon=(df["yield_pct"] - df["coupon_pct"]).round(3),
    )
    for c in ["coupon_pct", "years", "yield_pct", "price_pct_of_par", "spread_bps", "residual_bps"]:
        df[f"z_{c}"] = zscore(df[c])
    flags = []
    for r in df.itertuples():
        f = []
        if pd.notna(r.price_pct_of_par) and not 95 <= r.price_pct_of_par <= 101:
            f.append("price")
        if pd.notna(r.years) and not 0.5 <= r.years <= 41:
            f.append("maturity")
        if pd.notna(r.yield_minus_coupon) and abs(r.yield_minus_coupon) > 0.25 and not r.is_floating:
            f.append("yield vs coupon")
        if r.math_check == "MISMATCH":
            f.append("bench+spread != yield")
        if pd.notna(r.residual_bps) and abs(r.residual_bps) > 50:
            f.append("far from fair value")
        if any(abs(getattr(r, f"z_{c}")) > 3 for c in ["coupon_pct", "yield_pct", "spread_bps"]
               if pd.notna(getattr(r, f"z_{c}"))):
            f.append("z>3")
        flags.append(", ".join(f))
    df["flags"] = flags
    first = ["flags", "issuer", "title", "cusip", "trade_date", "coupon_pct", "maturity_date", "years",
             "yield_pct", "price_pct_of_par", "spread_bps", "fair_bps", "residual_bps", "spread_vs_index_bps",
             "benchmark_yield_pct", "math_check", "currency", "is_floating"]
    rest = [c for c in df.columns if c not in first]
    return df[first + rest].sort_values(["flags", "trade_date"], ascending=[False, False]).reset_index(drop=True)


def _arg(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None


if __name__ == "__main__":
    snap, df = bonds(_arg("--as-of"), new_only="--all" not in sys.argv)
    flagged = df[df["flags"] != ""]
    print(f"{snap}: {len(df)} bonds{'' if '--all' in sys.argv else ' new since the previous snapshot'}, "
          f"{len(flagged)} flagged")
    if "--print" in sys.argv:
        with pd.option_context("display.width", 200, "display.max_columns", 12):
            print(flagged[["flags", "issuer", "coupon_pct", "maturity_date", "yield_pct",
                           "price_pct_of_par", "spread_bps", "residual_bps"]].to_string())
        sys.exit()
    import dtale
    d = dtale.show(df, host=HOST, port=PORT, name=f"bonds-{snap}", subprocess=False, open_browser=True,
                   allow_cell_edits=False)
