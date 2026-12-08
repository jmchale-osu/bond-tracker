# New Issue Credit Tracker

Tests a thesis: **the bond market prices what's in the prospectus.** Reads SEC filings for
every registered corporate bond deal since November 2024, reads each tranche's terms with a
rule-based parser, scores every bond against a fair value model out of sample, and checks
whether ranking, collateral, change of control puts, coupon steps and use of proceeds show
up in new issue spreads.

Free to run: no API keys. Every source is public (SEC EDGAR and its XBRL financial statements, FRED,
the Federal Reserve).

**Live site: https://jmchale-osu.github.io/bond-tracker/**

| Page | What it shows |
|---|---|
| Thesis | The claim, a scorecard of five sub-claims with verdicts, and the chart that tests them |
| Evidence | Every bond behind each claim, what each term means, robustness checks |
| Model | Fair value model: out-of-sample error vs a baseline, bonds that came wide or inside, what moves spreads |
| Market | The week's recap, weekly issuance, index spreads, the macro backdrop, cheap or rich by tenor |
| Deals | Every tranche with its CUSIP, searchable, each linked to its filing |
| Method | How the thesis is measured, limits, how it is built |

## How it works

`python weekly.py` runs every step. GitHub Actions runs it every Monday.

| Step | File | What it does |
|---|---|---|
| Find | `backfill.py` | EDGAR full-text search for FWPs with pricing terms ("Spread to Benchmark Treasury" and variants) |
| Read | `parse_fwp.py` | Parses each term sheet's tables: size, coupon, maturity, CUSIP, spread, yield, price, make-whole, par call, ratings |
| Prospectus only | `prospectus_deals.py` | Amazon, Oracle, Microsoft: price from the filing fee table, yield and spread computed over the Treasury curve |
| Structure | `structure.py`, `rules.py` | Ranking, guarantees, change of control, coupon steps from the term sheet and prospectus supplement |
| Proceeds | `proceeds.py`, `rules.py` | Use of proceeds: named acquisition, named debt to repay, or general corporate purposes |
| Enrich | `fred.py`, `enrich.py` | Index spreads and the Treasury curve from FRED; spread vs index for US dollar fixed rate bonds |
| Macro | `macro.py` | Inflation, jobs, the fed funds target, Fed decision and CPI and jobs report dates |
| Company | `fundamentals.py` | Total assets, revenue, debt and book leverage from SEC XBRL, as of the last annual report before each bond priced |
| Clean | `dedupe.py` | A bond filed twice counts once (CUSIP, or issuer + coupon + maturity) |
| Model | `model.py` | Ridge regression refit weekly on earlier deals only; scores each new bond out of sample |
| Test | `thesis.py` | Matched comparisons (same issuer and day, else same rating and maturity), resampled by issuer |
| Recap | `recap.py` | The week's recap, written by rules; the weekly run posts it as a GitHub issue |
| Publish | `report.py` | Builds the six-page site into `site/` |

`python parse_fwp.py --check` scores the parser against 215 bonds extracted earlier by an LLM
and checked by hand: it finds 213, with coupon and maturity right on all of them and yield and
price on 99%. `extract.py` and `agent.py` are the earlier LLM versions, kept for reference.

## Versioned history (ArcticDB, local only)

`store.py` keeps a dated, never-overwritten snapshot of every table in a local ArcticDB library
(`data/arctic/`, gitignored, LMDB on disk, no cloud). After a Monday run, `git pull` then
`python store.py sync`. Run `python store.py backfill-history` once to load every past weekly commit of `bonds.db`. Then:
`python model.py --as-of 2026-11-24` refits on the data as it was; `python store.py export --as-of DATE --out DIR`
rebuilds the site from a snapshot. Install with `pip install -r requirements-dev.txt`.
Remove: delete `store.py`, `data/arctic/` and its line in `requirements-dev.txt` (the pipeline never imports it).

## Outlier check (D-Tale, local only)

`python qa_dtale.py` opens the bonds new in the latest snapshot in D-Tale at http://127.0.0.1:40000
(localhost only), with z-scores and a `flags` column for coupon, maturity, yield, price and spread vs fair value.
`--all` shows every bond, `--print` lists the flagged rows without a browser. Run `python store.py sync` first.
Remove: delete `qa_dtale.py` and its line in `requirements-dev.txt`. The pipeline never imports it.

## Memory profile (Memray, local only)

`profile_slice.py` replays the backfill's read-and-save loop offline on term sheets already cached, into a
scratch database, printing memory every 25 filings. Profile a month with
`memray run -o /tmp/parse.bin profile_slice.py 2026-09`, then `memray flamegraph /tmp/parse.bin`; use `all` for every filing.
Remove: delete `profile_slice.py` and memray's line in `requirements-dev.txt`.

## Bond math cross-check (QuantLib, local only)

`python crosscheck_quantlib.py --trade-date 2026-12-08` checks 50 fixed-seed bonds (short, long, callable) against
QuantLib offline: `prospectus_deals.ytm()` vs QuantLib yield, term sheet price and yield vs QuantLib at issue, and
QuantLib duration and convexity. It writes `report.md` and `crosscheck.csv` to `~/bond-tracker-crosscheck` and changes no stored number.
Remove: delete `crosscheck_quantlib.py` and QuantLib's line in `requirements-dev.txt`.

## Checks

Every tranche is validated against its own arithmetic: benchmark yield plus spread
should equal the yield. Failures are flagged, not discarded. Floaters (spread to SOFR) and
non-dollar bonds (spread to Bunds or gilts) are kept out of the index comparison.

## Limits

Registered deals only, so most 144A high yield is out of scope. Index spreads are
option-adjusted and matched by rating category, so the comparison is directional.
Filings do not disclose order books, price talk or new issue concession. Secondary prices (FINRA TRACE)
are left out: FINRA's free public data may not be collected by a program or republished.

## Weekly email

Each Monday the workflow posts the recap as an issue. GitHub emails new issues to anyone
watching the repository: click **Watch** on the repo (All Activity, or Custom with Issues) to get it.

Not investment advice.
