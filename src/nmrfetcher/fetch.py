"""Find finished datasets on the source and copy them here.

A dataset is one acquisition folder:
  Bruker   a folder holding acqus and fid (1D) or ser (nD)
  Varian   a folder holding procpar and fid
  JEOL     a single *.jdf file

"Finished" is a heuristic: a dataset is copied only after its file list (names, sizes,
times) was the same on `settle_polls` looks in a row and its data file is not empty.
After copying, every file's size is checked and the source is listed once more; if
anything changed meanwhile the copy is thrown away and the dataset waits again.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

from .sources import ConfigError, Entry

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
  path TEXT PRIMARY KEY, vendor TEXT, signature TEXT, stable INTEGER DEFAULT 0,
  status TEXT DEFAULT 'seen', local TEXT, files INTEGER, bytes INTEGER,
  first_seen REAL, fetched_at REAL, processed_at REAL, note TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""
DONE = ("fetched", "processed", "skipped", "error")
MAX_FILES_DEPTH = 8          # how deep files may sit inside one dataset
MANIFEST_SUFFIX = ".nmrfetcher.json"


def open_state(data_dir: Path) -> sqlite3.Connection:
    data_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data_dir / "state.sqlite")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def check_source(db: sqlite3.Connection, identity: str) -> None:
    """One data folder belongs to one source; mixing two would confuse their datasets."""
    row = db.execute("SELECT value FROM meta WHERE key='source'").fetchone()
    if row is None:
        db.execute("INSERT INTO meta VALUES('source', ?)", (identity,))
        db.commit()
    elif row["value"] != identity:
        raise ConfigError(f"this data folder was filled from {row['value']}, but the config now "
                          f"points to {identity}. Use a different data_dir for a different source.")


def _under(child: Path, root: Path) -> bool:
    c, r = child.resolve(), root.resolve()
    return r in c.parents


def _walk_all(src, rel: str, depth: int = 0, entries: list[Entry] | None = None) -> list[Entry]:
    if depth > MAX_FILES_DEPTH:
        raise ValueError(f"{rel}: folders nested deeper than {MAX_FILES_DEPTH} levels")
    out = []
    for e in (src.listdir(rel) if entries is None else entries):
        out.extend(_walk_all(src, e.path, depth + 1) if e.is_dir else [e])
    return out


def find_datasets(src, rel: str = "", depth: int = 0, max_depth: int = 6,
                  include: list[str] | None = None):
    """Yield (path, vendor, files) for every dataset under rel.

    A folder that cannot be listed (no permission, vanished) is skipped and noted in
    src.skipped, so one bad folder does not stop the others. The root itself must list.
    """
    try:
        entries = src.listdir(rel)
    except OSError as exc:
        if rel == "":
            raise
        src.skipped.append(f"{rel!r} (cannot list: {exc})")
        return
    names = {e.path.rsplit("/", 1)[-1]: e for e in entries if not e.is_dir}
    vendor = ("bruker" if "acqus" in names and ("fid" in names or "ser" in names) else
              "varian" if "procpar" in names and "fid" in names else None)
    if vendor:
        if rel == "":
            raise ConfigError("the source root is itself one dataset; point root at the folder "
                              "that contains the datasets")
        try:
            files = _walk_all(src, rel, entries=entries)
        except (OSError, ValueError) as exc:
            src.skipped.append(f"{rel!r} (cannot read whole dataset: {exc})")
            return
        yield rel, vendor, files
        return
    for e in entries:
        name = e.path.rsplit("/", 1)[-1]
        if depth == 0 and include and not any(fnmatch.fnmatch(name, p) for p in include):
            continue
        if not e.is_dir and name.lower().endswith(".jdf"):
            yield e.path, "jeol", [e]
        elif e.is_dir and depth < max_depth:
            yield from find_datasets(src, e.path, depth + 1, max_depth, include)


def _files_of(src, path: str, vendor: str) -> list[Entry]:
    if vendor != "jeol":
        return _walk_all(src, path)
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    return [e for e in src.listdir(parent) if e.path == path and not e.is_dir]


def signature(files: list[Entry]) -> str:
    h = hashlib.sha256()
    for e in sorted(files, key=lambda e: e.path):
        h.update(f"{e.path}\0{e.size}\0{e.mtime}\n".encode())
    return h.hexdigest()


def has_data(path: str, vendor: str, files: list[Entry]) -> bool:
    """The files that make a dataset usable exist and are not empty."""
    size = {e.path[len(path):].lstrip("/"): e.size for e in files}
    if vendor == "bruker":
        return size.get("acqus", 0) > 0 and (size.get("fid", 0) > 0 or size.get("ser", 0) > 0)
    if vendor == "varian":
        return size.get("procpar", 0) > 0 and size.get("fid", 0) > 0
    return bool(files) and files[0].size > 0


def _aside(p: Path, stamp: int) -> Path:
    """Move an older copy out of the way under a name that is not taken yet."""
    n = 0
    while True:
        new = p.with_name(f"{p.name}.superseded-{stamp}" + (f"-{n}" if n else ""))
        if not new.exists():
            p.rename(new)
            return new
        n += 1


def _fetch_one(src, path, vendor, files, sig, raw_dir: Path, processed_dir: Path, now) -> Path | None:
    """Copy one dataset. Returns its folder, or None if it changed while being copied."""
    target = raw_dir / path
    if not _under(target, raw_dir):
        raise ValueError("dataset path leaves the raw folder")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.part-{os.getpid()}")     # same filesystem as target
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        for e in files:
            rel = e.path[len(path):].lstrip("/") if vendor != "jeol" else e.path.rsplit("/", 1)[-1]
            dest = tmp / rel
            if not _under(dest, tmp):
                raise ValueError(f"file path {rel!r} leaves the dataset folder")
            src.download(e.path, dest)
            got = dest.stat().st_size
            if got != e.size:
                raise IOError(f"{rel}: copied {got} bytes, expected {e.size}")
        if signature(_files_of(src, path, vendor)) != sig:
            shutil.rmtree(tmp)
            return None
        stamp = int(now)
        old = None
        if target.exists():      # changed after an earlier fetch: keep the old copy
            old = _aside(target, stamp)
        try:
            tmp.rename(target)
        except OSError:
            if old is not None:
                old.rename(target)
            raise
        done = processed_dir / path
        if done.exists():        # results of the old copy must not be read as the new one's
            _aside(done, stamp)
        manifest = {"source_path": path, "vendor": vendor, "signature": sig, "fetched_at": now,
                    "files": [{"path": e.path, "size": e.size, "mtime": e.mtime} for e in files]}
        target.with_name(target.name + MANIFEST_SUFFIX).write_text(json.dumps(manifest, indent=1))
        return target
    except BaseException:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        raise


def poll(src, db: sqlite3.Connection, raw_dir: Path, processed_dir: Path, settle_polls: int = 2,
         max_depth: int = 6, include: list[str] | None = None, log=print) -> dict:
    """One look at the source. Returns {"fetched": [paths], "failed": [{path, message}]}."""
    fetched, failed, seen_now = [], [], set()
    now = time.time()
    for path, vendor, files in find_datasets(src, max_depth=max_depth, include=include):
        seen_now.add(path)
        sig = signature(files)
        ready = has_data(path, vendor, files)
        row = db.execute("SELECT * FROM datasets WHERE path=?", (path,)).fetchone()
        if row is None:
            db.execute("INSERT INTO datasets(path,vendor,signature,stable,first_seen) "
                       "VALUES(?,?,?,?,?)", (path, vendor, sig, 1 if ready else 0, now))
            stable, done = (1 if ready else 0), False
            log(f"new      {path} ({vendor}, {len(files)} files)")
        elif row["signature"] != sig:
            db.execute("UPDATE datasets SET signature=?, vendor=?, stable=?, status='seen', note=NULL "
                       "WHERE path=?", (sig, vendor, 1 if ready else 0, path))
            stable, done = (1 if ready else 0), False
            log(f"changed  {path}")
        else:
            done = row["status"] in DONE
            if done and not (row["local"] and Path(row["local"]).exists()):
                done = False     # the local copy is gone: fetch it again
                db.execute("UPDATE datasets SET status='seen', stable=0 WHERE path=?", (path,))
                log(f"missing  local copy of {path}; will fetch again")
                row = db.execute("SELECT * FROM datasets WHERE path=?", (path,)).fetchone()
            stable = row["stable"] + (0 if done or not ready else 1)
            if stable != row["stable"]:
                db.execute("UPDATE datasets SET stable=? WHERE path=?", (stable, path))
        if db.in_transaction:
            db.commit()
        if done or not ready or stable < settle_polls:
            continue
        try:
            target = _fetch_one(src, path, vendor, files, sig, raw_dir, processed_dir, now)
        except Exception as exc:      # leave it for a later look, and say so
            db.execute("UPDATE datasets SET stable=0, note=? WHERE path=?",
                       (f"fetch failed: {exc}", path))
            failed.append({"path": path, "message": f"fetch failed: {exc}"})
            log(f"FAILED   {path}: {exc}")
        else:
            if target is None:
                db.execute("UPDATE datasets SET stable=0, signature='' WHERE path=?", (path,))
                log(f"changed  {path} while it was being copied; will look again")
            else:
                db.execute("UPDATE datasets SET status='fetched', local=?, files=?, bytes=?, "
                           "fetched_at=?, processed_at=NULL, note=NULL WHERE path=?",
                           (str(target), len(files), sum(e.size for e in files), now, path))
                fetched.append(path)
                log(f"fetched  {path}")
        db.commit()
    # datasets that were waiting but are no longer on the source (or out of scope) stop waiting
    for row in db.execute("SELECT path FROM datasets WHERE status='seen'").fetchall():
        if row["path"] not in seen_now:
            db.execute("DELETE FROM datasets WHERE path=? AND local IS NULL", (row["path"],))
            db.execute("UPDATE datasets SET stable=0 WHERE path=?", (row["path"],))
    db.commit()
    for name in getattr(src, "skipped", []):
        log(f"skipped  unsafe or special entry {name}")
    return {"fetched": fetched, "failed": failed, "seen": seen_now}
