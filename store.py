"""
Versioned bond history in ArcticDB (local LMDB, free, no cloud).

SQLite (data/bonds.db) stays the pipeline's working store, so the weekly GitHub Actions run is
unchanged. This module keeps a dated, never-overwritten copy of every table on this Mac, so a
model refit or the site can be rebuilt from the data exactly as it was on a given run.

    python store.py sync [--date YYYY-MM-DD] [--db PATH]   snapshot data/bonds.db as run-DATE
    python store.py backfill-history                     one snapshot per commit of data/bonds.db
    python store.py list                                 snapshots stored
    python store.py export [--as-of DATE] [--out DIR]    rebuild the site from a snapshot
    python store.py restore [--as-of DATE] [--out FILE]  rebuild a SQLite file from a snapshot

In code: store.read("tranches", as_of="2026-11-24") returns a DataFrame.

The library lives in data/arctic/ (gitignored). Remove it with: rm -rf data/arctic store.py,
then drop arcticdb from requirements-dev.txt.
Each table is stored losslessly: values keep their SQLite type (integer, real, text, NULL),
rows keep their order, and the table's CREATE statement rides along as metadata.
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ARCTIC_DIR = Path(os.environ.get("BOND_TRACKER_ARCTIC") or HERE / "data" / "arctic")
LIBRARY = "bonds"
PREFIX = "run-"


def library():
    from arcticdb import Arctic
    ARCTIC_DIR.mkdir(parents=True, exist_ok=True)
    ac = Arctic(f"lmdb://{ARCTIC_DIR}")
    return ac.get_library(LIBRARY, create_if_missing=True)


# ---------- encoding: SQLite table <-> DataFrame, no information lost ----------

def encode(conn, table):
    """A table as a DataFrame plus metadata. Each column is stored as text, int64 or float64;
    NULLs and ints inside a real column get a marker column so they come back exactly."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
    rows = conn.execute(f'SELECT rowid, {", ".join(chr(34) + c + chr(34) for c in cols)} FROM "{table}" ORDER BY rowid').fetchall()
    data = {"_rowid": np.array([r[0] for r in rows], dtype="int64")}
    kinds = {}
    for i, c in enumerate(cols, start=1):
        vals = [r[i] for r in rows]
        types = {type(v) for v in vals if v is not None}
        nulls = np.array([v is None for v in vals])
        if types <= {str}:
            kinds[c] = "text"
            data[c] = pd.array([v for v in vals], dtype=object)
        elif types == {int}:
            kinds[c] = "int"
            data[c] = np.array([0 if v is None else v for v in vals], dtype="int64")
        elif types <= {int, float}:
            kinds[c] = "real"
            data[c] = np.array([np.nan if v is None else float(v) for v in vals], dtype="float64")
            if int in types:
                data[f"_int:{c}"] = np.array([isinstance(v, int) for v in vals])
        else:
            raise TypeError(f"{table}.{c} mixes types {types}; store.py cannot keep it exactly")
        if kinds[c] != "text" and nulls.any():
            data[f"_null:{c}"] = nulls
    df = pd.DataFrame(data)
    return df, {"create_sql": sql, "columns": cols, "kinds": kinds}


def decode_rows(df, meta):
    """Rows as Python tuples with the original SQLite types, in the original order."""
    out = []
    cols = meta["columns"]
    series = []
    for c in cols:
        kind = meta["kinds"][c]
        vals = df[c].tolist()
        nulls = df[f"_null:{c}"].tolist() if f"_null:{c}" in df else [False] * len(df)
        ints = df[f"_int:{c}"].tolist() if f"_int:{c}" in df else [False] * len(df)
        if kind == "text":
            vals = [None if (v is None or (isinstance(v, float) and np.isnan(v))) else v for v in vals]
        elif kind == "int":
            vals = [None if n else int(v) for v, n in zip(vals, nulls)]
        else:
            vals = [None if n else (int(v) if i else float(v)) for v, n, i in zip(vals, nulls, ints)]
        series.append(vals)
    rowids = df["_rowid"].tolist()
    for j in range(len(df)):
        out.append((int(rowids[j]), *[s[j] for s in series]))
    return out


def frame(df, meta):
    """The user-facing DataFrame: original columns, NULLs as None/NaN, ints back to ints."""
    rows = decode_rows(df, meta)
    return pd.DataFrame([r[1:] for r in rows], columns=meta["columns"])


# ---------- snapshots ----------

def snapshots():
    return sorted(s for s in library().list_snapshots() if s.startswith(PREFIX))


def snapshot_for(as_of=None):
    """The newest snapshot taken on or before as_of (YYYY-MM-DD); the newest of all without."""
    names = snapshots()
    if as_of:
        names = [s for s in names if s[len(PREFIX):len(PREFIX) + 10] <= as_of]
    if not names:
        raise SystemExit(f"No snapshot on or before {as_of}" if as_of else "No snapshots yet: run python store.py sync")
    return names[-1]


def sync(db_path=None, run_date=None):
    """Write every table of the SQLite file as a new version and snapshot them as run-DATE.
    A snapshot that already exists is never replaced: a second run that day gets -2, -3..."""
    lib = library()
    db_path = Path(db_path or HERE / "data" / "bonds.db")
    run_date = run_date or date.today().isoformat()
    existing = set(lib.list_snapshots())
    name, n = f"{PREFIX}{run_date}", 1
    while name in existing:
        n += 1
        name = f"{PREFIX}{run_date}-{n}"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY rowid")]
    for t in tables:
        df, meta = encode(conn, t)
        meta["order"] = tables.index(t)
        lib.write(t, df, metadata=meta, prune_previous_versions=False)
    conn.close()
    others = [s for s in lib.list_symbols() if s not in tables]
    lib.snapshot(name, versions={t: lib.read_metadata(t).version for t in tables}, skip_symbols=others or None,
                 metadata={"source": str(db_path), "tables": tables})
    print(f"Snapshot {name}: {len(tables)} tables from {db_path}")
    return name


def read(table, as_of=None):
    """One table as a DataFrame, as it was in the snapshot for as_of (latest without)."""
    item = library().read(table, as_of=snapshot_for(as_of))
    return frame(item.data, item.metadata)


def restore(as_of=None, out=None):
    """Rebuild a SQLite file from a snapshot: same CREATE statements, rows, order and types."""
    lib = library()
    name = snapshot_for(as_of)
    tables = lib.list_snapshots(load_metadata=True)[name]["tables"]
    out = Path(out or Path(tempfile.mkdtemp(prefix="bonds-")) / "bonds.db")
    if out.exists():
        out.unlink()
    conn = sqlite3.connect(out)
    for t in tables:
        item = lib.read(t, as_of=name)
        meta = item.metadata
        conn.execute(meta["create_sql"])
        cols = ["rowid", *meta["columns"]]
        conn.executemany(
            f'INSERT INTO "{t}" ({", ".join(chr(34) + c + chr(34) if c != "rowid" else c for c in cols)}) '
            f'VALUES ({", ".join("?" * len(cols))})', decode_rows(item.data, meta))
    conn.commit()
    conn.close()
    return out


def export(as_of=None, out=None):
    """Rebuild the site from a snapshot, with the unchanged report.py, into out (default site/)."""
    db_file = restore(as_of)
    out = Path(out or HERE / "site").resolve()
    out.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "BOND_TRACKER_DB": str(db_file), "BOND_TRACKER_SITE": str(out)}
    subprocess.run([sys.executable, "report.py"], cwd=HERE, env=env, check=True)
    print(f"Site from snapshot {snapshot_for(as_of)} written to {out}")


def backfill_history():
    """One snapshot per commit of data/bonds.db, oldest first, named by commit date. Commits
    whose date already has a snapshot are skipped, so this is safe to rerun."""
    have = {s[len(PREFIX):len(PREFIX) + 10] for s in snapshots()}
    log = subprocess.run(["git", "log", "--reverse", "--format=%H %cs", "--", "data/bonds.db"],
                         cwd=HERE, capture_output=True, text=True, check=True).stdout.split("\n")
    with tempfile.TemporaryDirectory() as tmp:
        for line in filter(None, log):
            sha, day = line.split()
            if day in have:
                continue
            path = Path(tmp) / f"{sha}.db"
            blob = subprocess.run(["git", "show", f"{sha}:data/bonds.db"], cwd=HERE, capture_output=True, check=True).stdout
            path.write_bytes(blob)
            sync(path, day)
            have.add(day)


def _arg(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "sync":
        sync(_arg("--db"), _arg("--date"))
    elif cmd == "backfill-history":
        backfill_history()
    elif cmd == "export":
        export(_arg("--as-of"), _arg("--out"))
    elif cmd == "restore":
        print(restore(_arg("--as-of"), _arg("--out")))
    else:
        for s in snapshots():
            print(s)
