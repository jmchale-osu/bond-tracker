"""
Offline replay of the backfill for memory profiling (Memray). Dev only; the pipeline never runs it.

    python profile_slice.py 2026-09            one month of term sheets
    python profile_slice.py all                every term sheet (the full parse)
    memray run -o out.bin profile_slice.py 2026-09

Runs the real backfill.main() loop (get_html -> parse -> db.save) on filings already in the
HTML cache, with EDGAR search replaced by the list of filings in the frozen database. Saves into a
scratch database (BOND_TRACKER_DB), never data/bonds.db. Prints resident memory every 25 filings
so growth across batches shows up.
Remove: delete this file and memray's line in requirements-dev.txt.
"""
import os
import resource
import sqlite3
import sys
import tempfile
from pathlib import Path

SOURCE = Path(os.environ.get("PROFILE_SOURCE_DB") or Path(__file__).resolve().parent / "data" / "bonds.db")
os.environ.setdefault("BOND_TRACKER_DB", str(Path(tempfile.mkdtemp(prefix="profile-")) / "bonds.db"))

import backfill  # noqa: E402  (after BOND_TRACKER_DB is set)

month = sys.argv[1] if len(sys.argv) > 1 else "2026-09"
src = sqlite3.connect(f"file:{SOURCE}?mode=ro", uri=True)
rows = src.execute(
    "SELECT accession, issuer, filing_date, url FROM deals WHERE form = 'FWP' AND (? = 'all' OR filing_date LIKE ?) "
    "ORDER BY filing_date, accession", (month, f"{month}%")).fetchall()
HTML = Path(__file__).resolve().parent / "data" / "html"
rows = [r for r in rows if (HTML / f"{r[0]}.html").exists()]     # cached only: the replay never fetches
candidates = [{"accession": a, "company": i or "", "filing_date": d, "cik": int((u or "/0/").split("/data/")[-1].split("/")[0] or 0),
               "doc_url": None} for a, i, d, u in rows]


def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576  # macOS reports bytes


real_save, count = backfill.db.save, [0]


def save(*a, **k):
    count[0] += 1
    if count[0] % 25 == 0:
        print(f"  batch {count[0] // 25:3}: {count[0]:5} saved, peak RSS {rss_mb():6.1f} MB", flush=True)
    return real_save(*a, **k)


backfill.find_candidates = lambda start, end: candidates
backfill.db.save = save
backfill.time.sleep = lambda s: None
sys.argv = ["backfill.py", "--since", "2024-11-01"]
print(f"Replaying {len(candidates)} term sheets ({month}) into {os.environ['BOND_TRACKER_DB']}")
backfill.main()
print(f"Peak RSS {rss_mb():.1f} MB")
