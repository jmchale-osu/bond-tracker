"""
Cross-check bond math against QuantLib, offline. Report only: changes no stored or published number.

    python crosscheck_quantlib.py [--trade-date 2026-12-08] [--out DIR]

Sample: 50 US dollar fixed rate bonds from the latest ArcticDB snapshot, fixed seed, stratified so
short (3y or less), long (20y or more) and callable (has a par call) issues are all in it.
Conventions: clean price per 100 par, semiannual compounding, 30/360, yield to maturity (callable
bonds are flagged, not priced to call). Settlement is T+2 business days after --trade-date.

  A. yield from price at the fixed settlement: prospectus_deals.ytm() vs QuantLib, same inputs
  B. price from yield, and yield from price, at each bond's own issue settlement: the term sheet's
     printed price and yield vs QuantLib (a printed reoffer price only matches its yield there)
  C. modified duration and convexity at the fixed settlement: QuantLib only (the repo has no
     duration or convexity function to compare with)
Flags: price over 0.01 per 100, yield over 0.01 percentage points, duration over 0.05 years.
Remove: delete this file and QuantLib's line in requirements-dev.txt.
"""
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import QuantLib as ql

import store
from prospectus_deals import ytm

SEED, N = 2026, 50
PRICE_TOL, YIELD_TOL, DUR_TOL = 0.01, 0.01, 0.05
DC = ql.Thirty360(ql.Thirty360.BondBasis)
CAL = ql.UnitedStates(ql.UnitedStates.GovernmentBond)


def qd(s):
    y, m, d = map(int, s[:10].split("-"))
    return ql.Date(d, m, y)


def pyd(d):
    return date(d.year(), d.month(), d.dayOfMonth())


def bond(issue, maturity, coupon):
    sched = ql.Schedule(issue, maturity, ql.Period(ql.Semiannual), ql.NullCalendar(), ql.Unadjusted,
                        ql.Unadjusted, ql.DateGeneration.Backward, False)
    return ql.FixedRateBond(0, 100.0, sched, [coupon / 100], DC)


def ql_yield(b, price, settle):
    return 100 * ql.BondFunctions.bondYield(b, ql.BondPrice(price, ql.BondPrice.Clean), DC, ql.Compounded,
                                            ql.Semiannual, settle)


def rate(y):
    return ql.InterestRate(y / 100, DC, ql.Compounded, ql.Semiannual)


def sample(df, settle):
    """Fixed seed, by bucket: 10 callable (par call, any tenor), then 12 short, 12 long and 16 in
    between among the rest, so every kind is in the 50."""
    years = (pd.to_datetime(df["maturity_date"]) - pd.Timestamp(pyd(settle))).dt.days / 365.25
    df = df.assign(years=years, callable=df["par_call_date"].notna()).sort_values("bond_key")
    df = df[df["years"] > 0.5]
    rng = np.random.default_rng(SEED)
    rest = df[~df["callable"]]
    groups = ((df[df["callable"]], 10), (rest[rest["years"] <= 3], 12), (rest[rest["years"] >= 20], 12),
              (rest[(rest["years"] > 3) & (rest["years"] < 20)], 16))
    return pd.concat([g.iloc[np.sort(rng.choice(len(g), k, replace=False))] for g, k in groups])


def main():
    args = sys.argv[1:]
    trade = qd(args[args.index("--trade-date") + 1] if "--trade-date" in args else "2026-12-08")
    out_dir = Path(args[args.index("--out") + 1] if "--out" in args else
                   Path.home() / "bond-tracker-crosscheck")
    out_dir.mkdir(parents=True, exist_ok=True)
    settle = CAL.advance(trade, 2, ql.Days)
    ql.Settings.instance().evaluationDate = trade

    t = store.read("tranches")
    d = store.read("deals")[["accession", "issuer", "trade_date", "settlement_date"]]
    t = t.merge(d, on="accession", how="left")
    t = t[(t["is_floating"] != 1) & (t["currency"].fillna("USD") == "USD")
          & t[["coupon_pct", "maturity_date", "price_pct_of_par", "yield_pct"]].notna().all(axis=1)]
    s = sample(t, settle)

    rows = []
    for r in s.itertuples():
        mat = qd(r.maturity_date)
        issue_s = r.settlement_date or r.trade_date
        issue = qd(issue_s) if issue_s else settle
        b = bond(issue, mat, r.coupon_pct)
        # A: yield from price at the fixed settlement, same inputs on both sides
        years = (pyd(mat) - pyd(settle)).days / 365.25
        own_y = ytm(r.price_pct_of_par, r.coupon_pct, years)
        ql_y = ql_yield(b, r.price_pct_of_par, settle)
        # B: the term sheet at its own issue settlement
        ql_px_issue = ql.BondFunctions.cleanPrice(b, rate(r.yield_pct), issue)
        ql_y_issue = ql_yield(b, r.price_pct_of_par, issue)
        # C: duration and convexity at the fixed settlement, from the term sheet yield
        dur = ql.BondFunctions.duration(b, rate(r.yield_pct), ql.Duration.Modified, settle)
        cvx = ql.BondFunctions.convexity(b, rate(r.yield_pct), settle)
        rows.append({
            "bond_key": r.bond_key, "issuer": r.issuer, "coupon": r.coupon_pct, "maturity": r.maturity_date,
            "years": round(r.years, 2), "callable": bool(r.callable), "par_call": r.par_call_date,
            "issue_settle": issue_s, "sheet_price": r.price_pct_of_par, "sheet_yield": r.yield_pct,
            "A_own_yield": own_y, "A_ql_yield": round(ql_y, 4), "A_diff_pp": round(own_y - ql_y, 4),
            "B_ql_price": round(ql_px_issue, 4), "B_price_diff": round(r.price_pct_of_par - ql_px_issue, 4),
            "B_ql_yield": round(ql_y_issue, 4), "B_yield_diff_pp": round(r.yield_pct - ql_y_issue, 4),
            "C_ql_mod_duration": round(dur, 3), "C_ql_convexity": round(cvx, 2),
        })
    df = pd.DataFrame(rows)
    df["flag_A_yield"] = df["A_diff_pp"].abs() > YIELD_TOL
    df["flag_B_price"] = df["B_price_diff"].abs() > PRICE_TOL
    df["flag_B_yield"] = df["B_yield_diff_pp"].abs() > YIELD_TOL
    df.to_csv(out_dir / "crosscheck.csv", index=False)
    report(df, pyd(trade), pyd(settle), out_dir)


def table(df, cols):
    if df.empty:
        return "None.\n"
    head = "| " + " | ".join(cols) + " |\n|" + "---|" * len(cols) + "\n"
    return head + "".join("| " + " | ".join(str(v) for v in row) + " |\n" for row in df[cols].values)


def report(df, trade, settle, out_dir):
    short, long_ = (df["years"] <= 3).sum(), (df["years"] >= 20).sum()
    lines = [
        f"# QuantLib cross-check, {len(df)} bonds\n",
        f"Trade date {trade}, settlement {settle} (T+2). Clean price per 100, semiannual, 30/360, yield to "
        f"maturity. Seed {SEED}. Sample: {short} short (3y or less), {long_} long (20y or more), "
        f"{len(df) - short - long_} in between; {df['callable'].sum()} callable (par call, priced to maturity).\n",
        f"## A. Yield from price: prospectus_deals.ytm() vs QuantLib (fixed settlement)\n",
        f"{df['flag_A_yield'].sum()} of {len(df)} differ by more than {YIELD_TOL} pp. "
        f"Median absolute difference {df['A_diff_pp'].abs().median():.4f} pp, max {df['A_diff_pp'].abs().max():.4f}.\n",
        table(df[df["flag_A_yield"]].sort_values("A_diff_pp", key=abs, ascending=False),
              ["bond_key", "issuer", "coupon", "maturity", "callable", "sheet_price", "A_own_yield", "A_ql_yield", "A_diff_pp"]),
        f"\n## B. Term sheet vs QuantLib at each bond's issue settlement\n",
        f"Price from the printed yield: {df['flag_B_price'].sum()} of {len(df)} differ by more than {PRICE_TOL}. "
        f"Yield from the printed price: {df['flag_B_yield'].sum()} differ by more than {YIELD_TOL} pp.\n",
        table(df[df["flag_B_price"] | df["flag_B_yield"]].sort_values("B_price_diff", key=abs, ascending=False),
              ["bond_key", "issuer", "coupon", "maturity", "callable", "issue_settle", "sheet_price", "B_ql_price",
               "B_price_diff", "sheet_yield", "B_ql_yield", "B_yield_diff_pp"]),
        f"\n## C. Duration and convexity (QuantLib only)\n",
        "The repo has no duration or convexity function, so there is nothing to compare; values are in "
        "crosscheck.csv (C_ql_mod_duration, C_ql_convexity). Duration tolerance 0.05 years not applied.\n",
        "\n## Callable bonds\n",
        table(df[df["callable"]], ["bond_key", "issuer", "maturity", "par_call", "A_diff_pp", "B_price_diff", "B_yield_diff_pp"]),
        "\nNo stored or published number was changed.\n",
    ]
    (out_dir / "report.md").write_text("".join(l if l.endswith("\n") else l + "\n" for l in lines))
    print("".join(lines[:6]))
    print(f"Wrote {out_dir / 'report.md'} and crosscheck.csv")


if __name__ == "__main__":
    main()
