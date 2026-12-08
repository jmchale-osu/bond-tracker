"""
Parent companies of finance subsidiaries, so a bond shows the credit behind it.

    python parents.py            check new issuers and new deals only
    python parents.py --redo     check every deal again

A finance subsidiary (American Medical Systems Europe B.V. for Boston Scientific, Deere Funding
Canada for Deere) borrows for its parent and files no annual report of its own; buyers look
through to the parent that guarantees it. Found by rules, free, from SEC EDGAR:
  1. Does the issuer file annual reports (10-K, 20-F, 40-F)? From its EDGAR submissions list.
  2. If not, a co-registrant on the same filing (EDGAR's filing header) that does is the parent.
  3. Failing that, the company named in "guaranteed by ..." in the structure notes, matched to
     SEC's company list.
  4. A deal filed under a company that does file annual reports, but issued by a differently named
     Capital, Finance or Funding entity (GSK Capital filed under GSK plc): that filer is the parent.
A match that is the same company under another name is dropped.
Saves deals.parent_cik and deals.parent_name. Where the parent is on the filing itself (a
co-registrant or the filer of record) and the prospectus reading left the guarantee as none,
subsidiaries or not stated, guarantees becomes 'parent'. A name match shows the parent only. Nothing here feeds the model or the thesis.
"""
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import db

HERE = Path(__file__).resolve().parent
ANNUAL = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-KT"}
REFRESH_DAYS = 120
TICKERS = HERE / "data" / "company_tickers.json"
SUFFIX = re.compile(r"\b(the|inc|incorporated|corp|corporation|company|co|plc|ltd|limited|llc|lp|l\.p|sa|s\.a|"
                    r"nv|n\.v|bv|b\.v|ag|se|holdings?|group)\b\.?", re.I)
GUARANTOR = re.compile(r"guaranteed by ([A-Z][A-Za-z0-9&.,' -]{2,80}?)(?=\s*\(|,| on | and |;|\.$|$)")
FINSUB = re.compile(r"\b(capital|finance|financing|funding|finco|treasury)\b", re.I)
KEEP = {"AG", "SE", "SA", "NV", "BV", "LP", "LLC", "US", "USA", "UK", "ASA", "AB"}
LOWER = {"of", "and", "the", "de", "for", "&"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sec_filers (
    cik      TEXT PRIMARY KEY,
    name     TEXT,
    annual   INTEGER,     -- 1 if it files annual reports of its own
    checked  TEXT
);
CREATE TABLE IF NOT EXISTS deal_parents (
    accession TEXT PRIMARY KEY,
    parent_cik TEXT,      -- NULL: issuer files its own reports, or no parent found
    source    TEXT        -- 'co-registrant', 'guarantor note', or NULL
);
"""


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": db.SEC_IDENTITY})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == 2 or e.code not in (429, 500, 502, 503, 504):
                raise
        except OSError:
            if attempt == 2:
                raise
        time.sleep(3 * (attempt + 1))
    return None


def cik_of(url):
    if url and "/data/" in url:
        part = url.split("/data/")[1].split("/")[0]
        return str(int(part)) if part.isdigit() else None
    return None


def nice(name):
    """SEC's names, readable: 'BOSTON SCIENTIFIC CORP' -> 'Boston Scientific Corp', 'CRH PUBLIC LTD CO' -> 'CRH Public Ltd Co'."""
    if not name:
        return name
    name = re.sub(r"\s*/[A-Za-z]{2,3}/?\s*$", "", name).strip()      # state tags: 'XYZ CORP /DE/'
    if not name.isupper():
        return name
    def word(i, w):
        if "&" in w or "." in w or any(ch.isdigit() for ch in w) or w in KEEP:
            return w
        if i and w.lower() in LOWER:
            return w.lower()
        if len(w) <= 4 and not re.search(r"[AEIOUY]", w) and w not in ("LTD", "PLC"):
            return w                                                    # acronyms: CRH, BMS
        return w.capitalize()
    return " ".join(word(i, w) for i, w in enumerate(name.split()))


def tokens(name):
    return set(norm(name or "").split()) - {"sab", "cv", "de", "s", "a", "b", "l", "r"}


def same(a, b):
    """The same company under two spellings: 'John Deere Capital Corporation' / 'DEERE JOHN CAPITAL CORP'."""
    ta, tb = tokens(a), tokens(b)
    return bool(ta) and ta == tb


def core(issuer):
    return [t for t in norm(issuer or "").split() if not FINSUB.fullmatch(t)
            and t not in ("uk", "us", "usa", "euro", "international", "america", "designated", "activity",
                          "unlimited", "ulc", "dac", "pte", "s", "r", "l", "a", "markets")]


def by_name(issuer, names, filers, loose=False):
    """The listed company named like a finance vehicle's issuer: 'Amcor UK Finance plc' -> Amcor plc.
    All of the issuer's name words; with loose, also its first word alone (4+ letters, and only for a
    Capital/Finance/Funding/Treasury vehicle) if that picks out one company."""
    words = core(issuer)
    if not words:
        return None
    tries = [set(words)]
    if loose and FINSUB.search(issuer) and len(words[0]) >= 4:
        tries.append({words[0]})
    for want in tries:
        hits = [c for n, c in names.items() if want <= set(n.split())]
        if len(hits) == 1 and filers.get(hits[0])[1]:
            return hits[0]
    return None


def overlap(issuer, name):
    """Name words in common, ignoring the finance-vehicle words: 'Amcor UK Finance' vs 'Amcor plc' -> 1."""
    core = {t for t in tokens(issuer) if not FINSUB.fullmatch(t)} - {"uk", "us", "usa", "euro", "international", "america"}
    return len(core & tokens(name))


class Filers:
    """Who files annual reports, from EDGAR submissions lists, cached in sec_filers."""

    def __init__(self, conn):
        self.conn = conn
        stale = (datetime.now(timezone.utc).date() - timedelta(days=REFRESH_DAYS)).isoformat()
        self.known = {c: (n, a) for c, n, a, when in conn.execute("SELECT cik, name, annual, checked FROM sec_filers")
                      if when >= stale}

    def get(self, cik):
        if cik not in self.known:
            raw = get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json")
            time.sleep(0.12)                        # SEC: under 10 requests a second
            data = json.loads(raw) if raw else {}
            forms = set((data.get("filings", {}).get("recent", {}) or {}).get("form", []))
            name, annual = data.get("name"), int(bool(forms & ANNUAL))
            self.conn.execute("INSERT OR REPLACE INTO sec_filers VALUES (?,?,?,?)",
                              (cik, name, annual, datetime.now(timezone.utc).date().isoformat()))
            self.known[cik] = (name, annual)
        return self.known[cik]


def co_registrants(cik, accession):
    raw = get(f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
              f"{accession}-index-headers.html")
    time.sleep(0.12)
    text = (raw or b"").decode("utf-8", "replace")
    found = [str(int(c)) for c in re.findall(r"CENTRAL INDEX KEY:\s*(\d+)", text)]
    return [c for c in dict.fromkeys(found) if c != cik]


def norm(name):
    return " ".join(re.sub(r"[^a-z0-9& ]", " ", SUFFIX.sub(" ", name.lower())).split())


def company_index():
    if not TICKERS.exists() or (datetime.now().timestamp() - TICKERS.stat().st_mtime) > 30 * 86400:
        TICKERS.parent.mkdir(parents=True, exist_ok=True)
        TICKERS.write_bytes(get("https://www.sec.gov/files/company_tickers.json"))
    out = {}
    for row in json.loads(TICKERS.read_text()).values():
        out.setdefault(norm(row["title"]), str(row["cik_str"]))
    return out


def main():
    conn = db.connect()
    conn.executescript(SCHEMA)
    if "--redo" in sys.argv:
        conn.execute("DELETE FROM deal_parents")
    filers = Filers(conn)
    done = {a for (a,) in conn.execute("SELECT accession FROM deal_parents")}
    deals = [(a, cik_of(u), note, issuer) for a, u, note, issuer in
             conn.execute("SELECT accession, url, guarantor_note, issuer FROM deals") if a not in done and cik_of(u)]
    print(f"{len(deals)} deals to check for a parent company")
    names, matched = None, 0
    for i, (accession, cik, note, issuer) in enumerate(deals, 1):
        try:
            filer_name, annual = filers.get(cik)
            parent = source = None
            finsub = annual and FINSUB.search(issuer or "") and not same(issuer, filer_name)
            if not annual or finsub:
                # every company on the filing that files annual reports, other than the issuer itself;
                # prefer the one whose name matches the issuer's (Amcor UK Finance -> Amcor plc)
                cands = [c for c in [cik] + co_registrants(cik, accession)
                         if filers.get(c)[1] and not same(issuer, filers.get(c)[0])]
                if cands:
                    parent = max(cands, key=lambda c: (overlap(issuer, filers.get(c)[0]), c == cik))
                    source = "filer of record" if parent == cik else "co-registrant"
                if parent is None or overlap(issuer, filers.get(parent)[0]) == 0:
                    # nobody on the filing shares the issuer's name: try SEC's company list
                    names = names if names is not None else company_index()
                    hit = by_name(issuer, names, filers, loose=parent is None)
                    if hit and not same(issuer, filers.get(hit)[0]):
                        parent, source = hit, "name match"
                if not parent and not annual and note and (m := GUARANTOR.search(note)):
                    names = names if names is not None else company_index()
                    c = names.get(norm(m.group(1)))
                    if c and c != cik and filers.get(c)[1]:
                        parent, source = c, "guarantor note"
        except Exception as e:
            print(f"  {accession}: {e} (tried again next run)")
            continue
        conn.execute("INSERT OR REPLACE INTO deal_parents VALUES (?,?,?)", (accession, parent, source))
        matched += parent is not None
        if i % 100 == 0:
            conn.commit()
            print(f"  {i}/{len(deals)} checked")
    conn.commit()

    # Attach: the parent's SEC name, unless it is the issuer itself under another name
    conn.execute("UPDATE deals SET parent_cik = NULL, parent_name = NULL")
    rows = conn.execute("""SELECT p.accession, p.parent_cik, p.source, d.issuer FROM deal_parents p
                           JOIN deals d USING (accession) WHERE p.parent_cik IS NOT NULL""").fetchall()
    for accession, parent, source, issuer in rows:
        name = nice(filers.get(parent)[0])
        if not name or same(name, issuer):
            continue                                  # the issuer itself, under its SEC name
        conn.execute("UPDATE deals SET parent_cik = ?, parent_name = ? WHERE accession = ?", (parent, name, accession))
        if source in ("co-registrant", "filer of record"):    # on the filing itself; a name match is not proof of a guarantee
            conn.execute("""UPDATE deals SET guarantees = 'parent', guarantor_note = ?
                            WHERE accession = ? AND COALESCE(guarantees, 'not_stated')
                                  IN ('none', 'subsidiaries', 'not_stated')""",
                         (f"Guaranteed by {name} (co-registrant on the filing)", accession))
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM deals WHERE parent_cik IS NOT NULL").fetchone()[0]
    print(f"{matched} new matches this run; {total} deals carry a parent company")


if __name__ == "__main__":
    main()
