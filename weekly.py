"""
The weekly update: find new deals, read them, compare them to the index, rebuild the site.

    python weekly.py            run every step
    python weekly.py --dry-run  show what backfill would pick up, change nothing

Runs every Monday on GitHub Actions (.github/workflows/weekly.yml), and works the same
locally. No API keys: every source is free (EDGAR, FRED, the Fed's calendar).
Each step only does work that is missing, so a rerun is cheap. The search window
reaches back a week past the newest deal in the database, so a missed week is caught up
and filings that arrive late are not lost. A failing required step stops the run before
the site is rebuilt; a failing optional step is skipped with a warning.
"""
import subprocess
import sys
from datetime import date
from pathlib import Path

import db

HERE = Path(__file__).resolve().parent
MIN_DAYS = 10


def window():
    """Days back to search: from a week before the newest deal we have, at least MIN_DAYS."""
    last = db.connect().execute("SELECT MAX(filing_date) FROM deals").fetchone()[0]
    if not last:
        return 30
    return max(MIN_DAYS, (date.today() - date.fromisoformat(last)).days + 7)


def run(*args, optional=False):
    """Run one step. A failing required step stops the update; an optional one (a free outside
    source that might be down this week) prints a warning and the update carries on."""
    print(f"\n=== {' '.join(args)}", flush=True)
    done = subprocess.run([sys.executable, *args], cwd=HERE, check=not optional)
    if optional and done.returncode:
        # "::warning::" makes GitHub Actions show it on the run's summary page
        print(f"::warning::{args[0]} failed (exit {done.returncode}); continuing without it", flush=True)


def main():
    days = window()
    if "--dry-run" in sys.argv:
        run("backfill.py", str(days), "--dry-run")
        return
    run("backfill.py", str(days))       # new term sheets, read by the rule-based parser
    run("fred.py")                      # index spreads and the Treasury curve
    run("macro.py")                     # inflation, jobs, the Fed's rate, and data release days
    run("prospectus_deals.py", optional=True)   # Amazon, Oracle, Microsoft; looks back 30 days, so the next run catches up
    run("proceeds.py")                  # use of proceeds, for deals missing it
    run("structure.py")                 # ranking, guarantees, CoC, coupon steps, for deals missing them
    run("issuer_info.py")               # sector and domicile from EDGAR
    run("parents.py", optional=True)    # the parent company behind a finance subsidiary
    run("dedupe.py")                    # a deal filed twice counts once
    run("enrich.py")                    # spread vs index
    run("model.py")                     # fair value model, scored out of sample
    run("recap.py")                     # the week's recap: recap.md, posted as a GitHub issue
    run("report.py")                    # the site
    print(f"\nWeekly update done: searched the last {days} days.")


if __name__ == "__main__":
    main()
