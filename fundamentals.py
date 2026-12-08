"""
Company size and leverage for each issuer, from the financial statements companies file
with the SEC in XBRL. Free: one public JSON file per company, no API key.

    python fundamentals.py              fetch issuers not seen yet (or not refreshed in 120 days)
    python fundamentals.py --refresh    fetch every issuer again

For each deal it keeps the latest annual report the company had filed BEFORE the bond priced,
so the model never sees numbers the market did not have yet.

Saves to the database:
  fundamentals   one row per company, concept and fiscal year end (annual reports only)
  deals          cik, total_assets, revenue, total_debt, debt_to_assets, fundamentals_end

Total debt is long-term debt including the current portion, plus short-term borrowings and
commercial paper. Leverage is book leverage: total debt over total assets.

A finance subsidiary that files no statements of its own (GSK Capital, say) takes its guarantor
parent's numbers, since bond investors look through to the parent. The parent is found by rules:
  1. a co-registrant on the same filing (EDGAR's filing header) that has statements, else
  2. the company named in "guaranteed by ..." in the structure notes, matched to SEC's company list.
If neither works the deal is left blank rather than guessed. Table fundamentals_parent records
the match; deals.fundamentals_source says 'issuer' or 'parent'.
"""
import gzip
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import db

ANNUAL_FORMS = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-KT"}
REFRESH_DAYS = 120
KEEP_FROM = "2021-01-01"     # deals start in late 2024; older years are not needed

# Concepts in order of preference. The first one a company reports wins.
CONCEPTS = {
    "assets": [("us-gaap", "Assets"), ("ifrs-full", "Assets")],
    "revenue": [("us-gaap", "Revenues"),
                ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
                ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
                ("us-gaap", "SalesRevenueNet"),
                ("us-gaap", "RevenuesNetOfInterestExpense"),           # banks
                ("ifrs-full", "Revenue")],
    "debt_all": [("us-gaap", "DebtLongtermAndShorttermCombinedAmount")],   # already includes short-term
    "debt_long": [("us-gaap", "LongTermDebt"),                           # includes the current portion
                  ("us-gaap", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"),
                  ("ifrs-full", "Borrowings")],
    "debt_noncurrent": [("us-gaap", "LongTermDebtNoncurrent"),
                        ("us-gaap", "LongTermDebtAndCapitalLeaseObligations"),
                        ("ifrs-full", "NoncurrentPortionOfNoncurrentBorrowings")],
    "debt_current": [("us-gaap", "LongTermDebtCurrent"),
                     ("us-gaap", "LongTermDebtAndCapitalLeaseObligationsCurrent"),
                     ("ifrs-full", "CurrentPortionOfNoncurrentBorrowings")],
    "short_borrowings": [("us-gaap", "ShortTermBorrowings")],
    "commercial_paper": [("us-gaap", "CommercialPaper")],
}
DURATION = {"revenue"}            # flows over a year; everything else is a balance at year end

SCHEMA = """
CREATE TABLE IF NOT EXISTS fundamentals (
    cik      TEXT,
    concept  TEXT,      -- assets, revenue, debt_long, ...
    end      TEXT,      -- fiscal year end
    value    REAL,      -- US dollars
    filed    TEXT,      -- when the annual report was filed
    form     TEXT,
    PRIMARY KEY (cik, concept, end)
);
CREATE TABLE IF NOT EXISTS fundamentals_parent (
    accession  TEXT PRIMARY KEY,
    parent_cik TEXT,    -- NULL when no parent with statements was found
    source     TEXT     -- 'co-registrant' or 'guarantor note'
);
CREATE TABLE IF NOT EXISTS fundamentals_fetched (
    cik      TEXT PRIMARY KEY,
    fetched  TEXT,      -- UTC date of the last download
    found    INTEGER    -- 1 if the SEC had XBRL statements for this company
);
"""


def cik_of(url):
    if url and "/data/" in url:
        part = url.split("/data/")[1].split("/")[0]
        return part if part.isdigit() else None
    return None


def get(url, gz=False):
    req = urllib.request.Request(url, headers={"User-Agent": db.SEC_IDENTITY, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        return gzip.decompress(raw) if r.headers.get("Content-Encoding") == "gzip" else raw


def download(cik):
    """The company's XBRL facts, or None if the SEC has none (a 404: no statements of its own)."""
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{int(cik):010d}.json"
    req = urllib.request.Request(url, headers={"User-Agent": db.SEC_IDENTITY, "Accept-Encoding": "gzip"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 503) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise
    return None


def annual_values(facts, taxonomy, concept, duration):
    """{fiscal year end: (value, filed, form)} from annual reports, US dollars only.
    A fact repeated in later filings keeps its first filing date: that is when the market knew it."""
    units = facts.get("facts", {}).get(taxonomy, {}).get(concept, {}).get("units", {})
    out = {}
    for f in units.get("USD", []):
        if f.get("form") not in ANNUAL_FORMS or f.get("val") is None or not f.get("end"):
            continue
        if duration:
            if not f.get("start"):
                continue
            days = (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days
            if not 330 <= days <= 400:
                continue
        elif f.get("start"):
            continue
        end, filed = f["end"], f.get("filed") or f["end"]
        if end < KEEP_FROM:
            continue
        if end not in out or filed < out[end][1]:
            out[end] = (float(f["val"]), filed, f["form"])
    return out


def extract(facts):
    """Rows for the fundamentals table: the first concept in each list that the company reports."""
    rows = []
    for name, options in CONCEPTS.items():
        for taxonomy, concept in options:
            values = annual_values(facts, taxonomy, concept, name in DURATION)
            if values:
                rows += [(name, end, v, filed, form) for end, (v, filed, form) in values.items()]
                break
    return rows


def as_of(series, priced):
    """{concept: value} for the latest fiscal year whose annual report was filed before the bond
    priced, and that year's end date. series is {end: {concept: (value, filed)}}."""
    for end in sorted(series, reverse=True):
        values = {c: v for c, (v, filed) in series[end].items() if filed <= priced}
        if "assets" in values:
            return values, end
    return {}, None


def total_debt(v):
    if "debt_all" in v:
        return v["debt_all"]
    long = v.get("debt_long")
    if long is None and "debt_noncurrent" in v:
        long = v["debt_noncurrent"] + v.get("debt_current", 0.0)
    if long is None:
        return None
    return long + v.get("short_borrowings", 0.0) + v.get("commercial_paper", 0.0)


# ---------- finance subsidiaries: use the guarantor parent's statements ----------

SUFFIX = re.compile(r"\b(the|inc|incorporated|corp|corporation|company|co|plc|ltd|limited|llc|lp|l\.p|sa|s\.a|"
                    r"nv|n\.v|bv|b\.v|ag|se|holdings?|group)\b\.?", re.I)
GUARANTOR = re.compile(r"guaranteed by ([A-Z][A-Za-z0-9&.,' -]{2,80}?)(?=\s*\(|,| on | and |;|\.$|$)")
TICKERS = Path(__file__).resolve().parent / "data" / "company_tickers.json"


def norm(name):
    """Company name without punctuation or legal suffixes: 'Deere & Company' -> 'deere &'."""
    return " ".join(re.sub(r"[^a-z0-9& ]", " ", SUFFIX.sub(" ", name.lower())).split())


def company_index():
    """SEC's public list of companies with tickers, by normalized name. Cached for 30 days."""
    if not TICKERS.exists() or (datetime.now().timestamp() - TICKERS.stat().st_mtime) > 30 * 86400:
        TICKERS.parent.mkdir(parents=True, exist_ok=True)
        TICKERS.write_bytes(get("https://www.sec.gov/files/company_tickers.json"))
    out = {}
    for row in json.loads(TICKERS.read_text()).values():
        out.setdefault(norm(row["title"]), str(row["cik_str"]))
    return out


def co_registrants(issuer_cik, accession):
    """Other companies on the same filing, from EDGAR's filing header."""
    url = (f"https://www.sec.gov/Archives/edgar/data/{int(issuer_cik)}/{accession.replace('-', '')}/"
           f"{accession}-index-headers.html")
    text = get(url).decode("utf-8", "replace")
    ciks = re.findall(r"CENTRAL INDEX KEY:\s*(\d+)", text)
    return [str(int(c)) for c in dict.fromkeys(ciks) if int(c) != int(issuer_cik)]


def fetch(conn, cik, today):
    """Download one company's statements into the database; True if it has any."""
    facts = download(cik)
    time.sleep(0.15)                          # the SEC asks for under 10 requests a second
    rows = extract(facts) if facts else []
    conn.execute("DELETE FROM fundamentals WHERE cik = ?", (cik,))
    conn.executemany("INSERT OR REPLACE INTO fundamentals VALUES (?,?,?,?,?,?)", [(cik, *r) for r in rows])
    conn.execute("INSERT OR REPLACE INTO fundamentals_fetched VALUES (?,?,?)", (cik, today, int(bool(rows))))
    return bool(rows)


def find_parents(conn, today):
    """For deals whose issuer files no statements, find a parent that does. Each deal is tried once."""
    has = {c: bool(f) for c, f in conn.execute("SELECT cik, found FROM fundamentals_fetched")}
    todo = conn.execute("""
        SELECT d.accession, d.url, d.guarantor_note FROM deals d
        WHERE d.accession NOT IN (SELECT accession FROM fundamentals_parent)""").fetchall()
    todo = [(a, cik_of(u), note) for a, u, note in todo if cik_of(u) and has.get(cik_of(u)) is False]
    if not todo:
        return
    print(f"\nLooking for a parent with statements for {len(todo)} deals whose issuer files none")
    names = None

    def usable(cik):
        if cik not in has:
            try:
                has[cik] = fetch(conn, cik, today)
            except Exception as e:
                print(f"  CIK {cik}: {e}")
                return False
        return has[cik]

    found = 0
    for accession, cik, note in todo:
        parent, source = None, None
        try:
            others = co_registrants(cik, accession)
            time.sleep(0.15)
        except Exception as e:
            print(f"  {accession}: header not read ({e})")
            continue                          # try again next run
        parent = next((c for c in others if usable(c)), None)
        source = "co-registrant" if parent else None
        if not parent and note:
            m = GUARANTOR.search(note)
            if m:
                names = names if names is not None else company_index()
                c = names.get(norm(m.group(1)))
                if c and c != str(int(cik)) and usable(c):
                    parent, source = c, "guarantor note"
        conn.execute("INSERT OR REPLACE INTO fundamentals_parent VALUES (?,?,?)", (accession, parent, source))
        found += parent is not None
    conn.commit()
    print(f"  {found} of {len(todo)} matched to a parent with statements")


def main():
    refresh = "--refresh" in sys.argv
    conn = db.connect()
    conn.executescript(SCHEMA)

    deals = conn.execute("SELECT accession, url, COALESCE(trade_date, filing_date) FROM deals").fetchall()
    for accession, url, _ in deals:
        cik = cik_of(url)
        if cik:
            conn.execute("UPDATE deals SET cik = ? WHERE accession = ? AND cik IS NULL", (cik, accession))
    conn.commit()

    ciks = sorted({cik_of(url) for _, url, _ in deals} - {None})
    stale = (datetime.now(timezone.utc).date() - timedelta(days=REFRESH_DAYS)).isoformat()
    fetched = dict(conn.execute("SELECT cik, fetched FROM fundamentals_fetched"))
    todo = [c for c in ciks if refresh or c not in fetched or fetched[c] < stale]
    print(f"{len(ciks)} issuers, {len(todo)} to fetch from SEC XBRL")

    found = missing = failed = 0
    today = datetime.now(timezone.utc).date().isoformat()
    for i, cik in enumerate(todo, 1):
        try:
            facts = download(cik)
        except Exception as e:
            failed += 1
            print(f"  CIK {cik}: {e}")
            continue
        finally:
            time.sleep(0.15)                  # the SEC asks for under 10 requests a second
        rows = extract(facts) if facts else []
        conn.execute("DELETE FROM fundamentals WHERE cik = ?", (cik,))
        conn.executemany("INSERT OR REPLACE INTO fundamentals VALUES (?,?,?,?,?,?)",
                         [(cik, *r) for r in rows])
        conn.execute("INSERT OR REPLACE INTO fundamentals_fetched VALUES (?,?,?)", (cik, today, int(bool(rows))))
        found += bool(rows)
        missing += not rows
        if i % 50 == 0 or i == len(todo):
            conn.commit()
            print(f"  {i}/{len(todo)} fetched")
    conn.commit()
    if todo:
        print(f"  {found} with annual statements, {missing} with none (finance subsidiaries, funds, "
              f"foreign filers in other currencies), {failed} failed")

    # Attach the latest annual numbers known when each bond priced
    find_parents(conn, today)
    parents = dict(conn.execute("SELECT accession, parent_cik FROM fundamentals_parent WHERE parent_cik IS NOT NULL"))
    series = {}
    for cik, concept, end, value, filed in conn.execute("SELECT cik, concept, end, value, filed FROM fundamentals"):
        series.setdefault(cik, {}).setdefault(end, {})[concept] = (value, filed)
    attached = 0
    for accession, url, priced in deals:
        cik = cik_of(url)
        values, end = as_of(series.get(cik, {}), priced or "9999") if cik else ({}, None)
        source = "issuer" if values else None
        if not values and accession in parents:
            cik = parents[accession]
            values, end = as_of(series.get(cik, {}), priced or "9999")
            source = "parent" if values else None
        assets = values.get("assets")
        debt = total_debt(values) if values else None
        lev = round(debt / assets, 4) if debt is not None and assets else None
        conn.execute("""UPDATE deals SET total_assets = ?, revenue = ?, total_debt = ?, debt_to_assets = ?,
                        fundamentals_end = ?, fundamentals_cik = ?, fundamentals_source = ? WHERE accession = ?""",
                     (assets, values.get("revenue"), debt, lev, end, cik if source else None, source, accession))
        attached += assets is not None
    conn.commit()

    bonds, covered = conn.execute("""
        SELECT COUNT(*), SUM(d.total_assets IS NOT NULL) FROM tranches t JOIN deals d ON d.accession = t.accession
    """).fetchone()
    print(f"\n{attached} of {len(deals)} deals have company size; {covered or 0} of {bonds} bonds.")
    for sector, n, assets, lev in conn.execute("""
            SELECT d.sector, COUNT(*), AVG(d.total_assets) / 1e9, AVG(d.debt_to_assets)
            FROM tranches t JOIN deals d ON d.accession = t.accession
            WHERE d.total_assets IS NOT NULL GROUP BY d.sector ORDER BY 2 DESC LIMIT 12"""):
        print(f"  {sector or 'Unknown':20} {n:5} bonds  avg assets ${assets:8,.0f}B  "
              f"debt/assets {lev * 100 if lev is not None else float('nan'):4.0f}%")


if __name__ == "__main__":
    main()
