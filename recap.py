"""
The weekly recap, written from the database by rules, not a language model: same data in, same
words out. Covers the last full week (Monday to Sunday).

    python recap.py                 the last full week
    python recap.py 2026-11-09      the week starting that Monday

Writes recap.md (the GitHub Actions run posts it as an issue, which GitHub emails to anyone
watching the repository) and recap_title.txt. report.py puts the same recap on the Market page.

Every number comes from a query below. Spread vs index and the model only cover US dollar fixed
rate bonds; floaters and euro bonds are counted in volume but not in pricing.
"""
import sys
from datetime import date, timedelta
from pathlib import Path
from statistics import median

import db

HERE = Path(__file__).resolve().parent
PRICED = "COALESCE(d.trade_date, d.filing_date)"
UOP = {"acquisition": "acquisitions", "refinancing": "refinancing", "general_corporate": "general corporate purposes",
       "mixed": "a mix of uses", "not_stated": "uses not stated", None: "uses not yet read"}


def money(v):
    if v is None:
        return "n/a"
    return f"${v / 1e9:.1f}B" if v >= 1e9 else f"${v / 1e6:,.0f}mm"


def bps(v, signed=True):
    return f"{v:+.0f} bps" if signed else f"{v:.0f} bps"


def gap(v):
    """Site wording: 'wide' for a positive gap, 'inside' for a negative one."""
    if round(v) == 0:
        return "in line"
    return f"{abs(v):.0f} bps {'wide' if v > 0 else 'inside'}"


def tenor(maturity, priced):
    years = (date.fromisoformat(maturity) - date.fromisoformat(priced)).days / 365.25
    return f"{round(years)}y" if years >= 1.5 else f"{years:.1f}y"


def last_full_week(today=None):
    today = today or date.today()
    monday = today - timedelta(days=today.weekday())
    return monday - timedelta(days=7)


def bonds_between(conn, start, end):
    rows = conn.execute(f"""
        SELECT d.issuer, t.principal_usd, t.coupon_pct, t.maturity_date, t.spread_bps, t.spread_vs_index_bps,
               t.grade, d.use_of_proceeds, d.ranking, d.coupon_step, {PRICED}, m.residual_bps, d.sector,
               COALESCE(t.is_floating, 0), COALESCE(t.currency, 'USD')
        FROM tranches t JOIN deals d ON d.accession = t.accession
        LEFT JOIN model_bonds m ON m.bond_key = t.bond_key
        WHERE {PRICED} >= ? AND {PRICED} <= ?""", (start, end)).fetchall()
    keys = ["issuer", "size", "coupon", "maturity", "spread", "gap", "grade", "uop", "rank", "step", "priced",
            "resid", "sector", "frn", "ccy"]
    return [dict(zip(keys, r)) for r in rows]


def series_change(conn, family, label, start, end, scale):
    """Value on the last day before the week and on the last day of the week."""
    q = "SELECT value FROM market_data WHERE family = ? AND label = ? AND date {} ? ORDER BY date DESC LIMIT 1"
    before = conn.execute(q.format("<"), (family, label, start)).fetchone()
    after = conn.execute(q.format("<="), (family, label, end)).fetchone()
    if not before or not after:
        return None
    return before[0] * scale, after[0] * scale


def compose(conn, monday):
    """The recap as a dict: title, paragraphs (plain text) and the week's largest deals."""
    sunday = monday + timedelta(days=6)
    start, end = monday.isoformat(), sunday.isoformat()
    week = bonds_between(conn, start, end)
    label = monday.strftime("%b %-d, %Y")
    if not week:
        return {"week": start, "title": f"Week of {label}: no registered deals",
                "paragraphs": ["No registered corporate bonds priced this week in the filings read so far."], "deals": []}

    # 1. Volume against the four weeks before
    vol = sum(b["size"] or 0 for b in week)
    issuers = {b["issuer"] for b in week}
    prior = bonds_between(conn, (monday - timedelta(days=28)).isoformat(), (monday - timedelta(days=1)).isoformat())
    avg = sum(b["size"] or 0 for b in prior) / 4
    hy = sum(b["size"] or 0 for b in week if b["grade"] == "HY")
    compare = ""
    if avg:
        ratio = vol / avg
        compare = (f", {ratio:.1f} times the four-week average of {money(avg)}" if ratio >= 1.15 else
                   f", below the four-week average of {money(avg)}" if ratio <= 0.85 else
                   f", in line with the four-week average of {money(avg)}")
    p1 = (f"{money(vol)} priced across {len(week)} tranches from {len(issuers)} issuers{compare}."
          + (f" High yield was {money(hy)} of it." if hy else " All of it was investment grade or unrated."))

    # 2. The largest deals
    deals = {}
    for b in week:
        d = deals.setdefault((b["issuer"], b["priced"]), {"issuer": b["issuer"], "priced": b["priced"], "size": 0,
                                                           "bonds": [], "uop": b["uop"]})
        d["size"] += b["size"] or 0
        d["bonds"].append(b)
    top = sorted(deals.values(), key=lambda d: -d["size"])[:5]
    lines = []
    for d in top[:3]:
        tenors = sorted({tenor(b["maturity"], b["priced"]) for b in d["bonds"] if b["maturity"]},
                        key=lambda t: float(t[:-1]))
        spreads = [b["spread"] for b in d["bonds"] if b["spread"] is not None and not b["frn"] and b["ccy"] == "USD"]
        what = f"{len(d['bonds'])} tranches" if len(d["bonds"]) > 1 else "one tranche"
        span = f" from {tenors[0]} to {tenors[-1]}" if len(tenors) > 1 else (f" at {tenors[0]}" if tenors else "")
        px = (f", T+{min(spreads):.0f} to T+{max(spreads):.0f}" if len(spreads) > 1 and min(spreads) != max(spreads)
              else f", T+{spreads[0]:.0f}" if spreads else "")
        use = f" for {UOP.get(d['uop'], d['uop'])}" if d["uop"] in ("acquisition", "refinancing") else ""
        lines.append(f"{d['issuer']} sold {money(d['size'])} in {what}{span}{px}{use}")
    p2 = "The largest deals: " + "; ".join(lines) + "."

    # 3. Pricing against the index and the model
    gaps = [b for b in week if b["gap"] is not None]
    prior_gaps = [b["gap"] for b in prior if b["gap"] is not None]
    p3 = ""
    if gaps:
        m = median(b["gap"] for b in gaps)
        p3 = ("The median new bond came in line with its index" if round(m) == 0 else
              f"The median new bond came {gap(m)} {'of' if m > 0 else ''} its index".replace("  ", " "))
        if prior_gaps:
            pm = median(prior_gaps)
            p3 += (", against flat to the index over the previous four weeks" if round(pm) == 0
                   else f", against {gap(pm)} over the previous four weeks")
        wide = max(gaps, key=lambda b: b["gap"])
        tight = min(gaps, key=lambda b: b["gap"])
        p3 += (f". Widest: {wide['issuer']} {tenor(wide['maturity'], wide['priced'])}, {gap(wide['gap'])}. "
               f"Tightest: {tight['issuer']} {tenor(tight['maturity'], tight['priced'])}, {gap(tight['gap'])}.")
    scored = [b for b in week if b["resid"] is not None]
    if scored:
        cheap = max(scored, key=lambda b: b["resid"])
        rich = min(scored, key=lambda b: b["resid"])
        p3 += (f" Against the fair value model, {cheap['issuer']} came furthest wide ({abs(cheap['resid']):.0f} bps over) "
               f"and {rich['issuer']} furthest inside ({abs(rich['resid']):.0f} bps through), out of {len(scored)} bonds scored.")

    # 4. Why companies borrowed, and what was unusual in the structure
    by_use = {}
    for b in week:
        by_use[b["uop"]] = by_use.get(b["uop"], 0) + (b["size"] or 0)
    named = [(k, v) for k, v in sorted(by_use.items(), key=lambda kv: -kv[1]) if k and v]
    p4 = ""
    if named:
        p4 = "Use of proceeds by volume: " + ", ".join(f"{UOP.get(k, k)} {money(v)}" for k, v in named[:4]) + "."
    sub = [b for b in week if b["rank"] in ("subordinated", "junior_subordinated")]
    sec = [b for b in week if b["rank"] in ("senior_secured", "first_mortgage")]
    step = [b for b in week if b["step"]]
    notes = []
    if sub:
        notes.append(f"{len(sub)} subordinated ({', '.join(sorted({b['issuer'] for b in sub})[:3])})")
    if sec:
        notes.append(f"{len(sec)} secured or first mortgage")
    if step:
        notes.append(f"{len(step)} with a coupon step ({', '.join(sorted({b['issuer'] for b in step})[:3])})")
    if notes:
        p4 += " Structure: " + "; ".join(notes) + "."

    # 5. The market around it
    bits = []
    bbb = series_change(conn, "ig_rating", "BBB", start, end, 100)
    if bbb:
        bits.append(f"the BBB index moved {bbb[1] - bbb[0]:+.0f} bps to {bbb[1]:.0f}")
    ten = series_change(conn, "treasury", "10y", start, end, 1)
    if ten:
        bits.append(f"the 10-year Treasury {(ten[1] - ten[0]) * 100:+.0f} bps to {ten[1]:.2f}%")
    p5 = ("Over the week, " + " and ".join(bits) + ".") if bits else ""
    nxt = conn.execute("SELECT MIN(date) FROM events WHERE kind = 'fomc' AND date > ?", (end,)).fetchone()
    if nxt and nxt[0]:
        p5 += f" Next Fed decision: {date.fromisoformat(nxt[0]).strftime('%b %-d')}."

    rows = [{"issuer": d["issuer"], "size": money(d["size"]), "tranches": len(d["bonds"]),
             "use": UOP.get(d["uop"], d["uop"]) if d["uop"] else "", "priced": d["priced"]} for d in top]
    title = f"Week of {label}: {money(vol)} across {len(week)} tranches"
    return {"week": start, "title": title, "paragraphs": [p for p in (p1, p2, p3, p4, p5) if p], "deals": rows}


def markdown(r, site="https://jmchale-osu.github.io/bond-tracker/"):
    out = [f"## {r['title']}", ""]
    for p in r["paragraphs"]:
        out += [p, ""]
    if r["deals"]:
        out += ["| Issuer | Size | Tranches | Use of proceeds | Priced |", "|---|---:|---:|---|---|"]
        out += [f"| {d['issuer']} | {d['size']} | {d['tranches']} | {d['use']} | {d['priced']} |" for d in r["deals"]]
        out.append("")
    out.append(f"Written by `recap.py` from SEC filings and FRED data, by rules, no language model. "
               f"Full data: {site}market.html")
    return "\n".join(out) + "\n"


def main():
    monday = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else last_full_week()
    monday -= timedelta(days=monday.weekday())
    r = compose(db.connect(), monday)
    (HERE / "recap.md").write_text(markdown(r))
    (HERE / "recap_title.txt").write_text(r["title"] + "\n")
    (HERE / "recap_week.txt").write_text(r["title"].split(":")[0] + "\n")
    print(markdown(r))


if __name__ == "__main__":
    main()
