"""Find finished datasets on the source and copy them here.

A dataset is one acquisition folder:
  Bruker   <sample>/<expno>/   holding acqus and fid (1D) or ser (nD)
  Varian   <name>.fid/         holding procpar and fid
  JEOL     a single *.jdf file

A dataset is copied only after its file list (names, sizes, times) was the
same on `settle_polls` polls in a row, so a half-written FID is never taken.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path

from .sources import Entry

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
  path TEXT PRIMARY KEY, vendor TEXT, signature TEXT, stable INTEGER DEFAULT 0,
  status TEXT DEFAULT 'seen', local TEXT, files INTEGER, bytes INTEGER,
  first_seen REAL, fetched_at REAL, processed_at REAL, note TEXT
);
"""


def open_state(data_dir: Path) -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data_dir / "state.sqlite")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def _walk_all(src, rel: str) -> list[Entry]:
    out = []
    for e in src.listdir(rel):
        if e.is_dir:
            out.extend(_walk_all(src, e.path))
        else:
            out.append(e)
    return out


def find_datasets(src, rel: str = "", depth: int = 0, max_depth: int = 6,
                  include: list[str] | None = None):
    """Yield (path, vendor, files) for every dataset under rel."""
    entries = src.listdir(rel)
    names = {e.path.rsplit("/", 1)[-1]: e for e in entries}
    if "acqus" in names and ("fid" in names or "ser" in names):
        yield rel, "bruker", _walk_all(src, rel)
        return
    if "procpar" in names and "fid" in names:
        yield rel, "varian", _walk_all(src, rel)
        return
    for e in entries:
        name = e.path.rsplit("/", 1)[-1]
        if not e.is_dir and name.lower().endswith(".jdf"):
            yield e.path, "jeol", [e]
        elif e.is_dir and depth < max_depth:
            if depth == 0 and include and not any(fnmatch.fnmatch(name, p) for p in include):
                continue
            yield from find_datasets(src, e.path, depth + 1, max_depth, include)


def signature(files: list[Entry]) -> str:
    h = hashlib.sha256()
    for e in sorted(files, key=lambda e: e.path):
        h.update(f"{e.path}\0{e.size}\0{e.mtime}\n".encode())
    return h.hexdigest()


def poll(src, db: sqlite3.Connection, data_dir: Path, settle_polls: int = 2,
         max_depth: int = 6, include: list[str] | None = None, log=print,
         raw_dir: Path | None = None) -> list[str]:
    """One pass. Returns the dataset paths fetched on this pass."""
    fetched = []
    now = time.time()
    for path, vendor, files in find_datasets(src, max_depth=max_depth, include=include):
        sig = signature(files)
        row = db.execute("SELECT * FROM datasets WHERE path=?", (path,)).fetchone()
        if row is None:
            db.execute("INSERT INTO datasets(path,vendor,signature,stable,first_seen) "
                       "VALUES(?,?,?,1,?)", (path, vendor, sig, now))
            stable, done = 1, False
            log(f"new      {path} ({vendor}, {len(files)} files)")
        elif row["signature"] != sig:
            db.execute("UPDATE datasets SET signature=?, stable=1, status='seen' WHERE path=?",
                       (sig, path))
            stable, done = 1, False
            log(f"changed  {path}")
        else:
            done = row["status"] in ("fetched", "processed", "skipped", "error")
            stable = row["stable"] + (0 if done else 1)
            db.execute("UPDATE datasets SET stable=? WHERE path=?", (stable, path))
        db.commit()
        if done or stable < settle_polls:
            continue
        local = (raw_dir or data_dir / "raw") / path
        tmp = data_dir / "tmp" / hashlib.sha1(path.encode()).hexdigest()
        if tmp.exists():
            shutil.rmtree(tmp)
        try:
            for e in files:
                relname = e.path[len(path):].lstrip("/") if vendor != "jeol" else e.path.rsplit("/", 1)[-1]
                src.download(e.path, tmp / relname)
            manifest = {"source_path": path, "vendor": vendor, "signature": sig,
                        "fetched_at": now,
                        "files": [{"path": e.path, "size": e.size, "mtime": e.mtime} for e in files]}
            (tmp / "_nmrfetcher_manifest.json").write_text(json.dumps(manifest, indent=1))
            target = local if vendor != "jeol" else local.with_suffix("")
            if target.exists():   # the dataset changed after an earlier fetch: keep the old copy
                target.rename(target.with_name(f"{target.name}.superseded-{int(now)}"))
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp.rename(target)
            db.execute("UPDATE datasets SET status='fetched', local=?, files=?, bytes=?, "
                       "fetched_at=?, note=NULL WHERE path=?",
                       (str(target), len(files), sum(e.size for e in files), now, path))
            fetched.append(path)
            log(f"fetched  {path} -> {target}")
        except Exception as exc:  # leave it for the next poll
            db.execute("UPDATE datasets SET stable=0, note=? WHERE path=?",
                       (f"fetch failed: {exc}", path))
            log(f"FAILED   {path}: {exc}")
        db.commit()
    return fetched
