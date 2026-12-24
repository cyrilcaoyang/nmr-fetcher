"""The three things an agent needs: sync, list, get. Everything returns plain dicts.

The CLI (`sync`, `list`, `show`) and the HTTP server are thin wrappers around these.
"""
from __future__ import annotations

import fcntl
import json
import time
from pathlib import Path

from . import fetch as F
from .process import process_dataset
from .sources import open_source

FILES = ("spectrum.png", "spectrum.csv", "peaks.csv", "meta.json")


def _processed_dir(cfg) -> Path:
    return cfg.get("processed_dir", cfg["data_dir"] / "processed")


def _process_pending(cfg, log) -> list[str]:
    db = F.open_state(cfg["data_dir"])
    names = cfg.get("names", {})
    done = []
    for row in db.execute("SELECT * FROM datasets WHERE status='fetched'").fetchall():
        out = _processed_dir(cfg) / row["path"]
        try:
            meta = process_dataset(Path(row["local"]), row["vendor"], out, row["path"],
                                   names.get("id_regex"), names.get("id_prefix", ""))
            if "skipped" in meta:
                status, note = "skipped", meta["skipped"]
            else:
                status, note = "processed", f"{meta.get('nucleus')}, {meta.get('n_peaks')} peaks"
            log(f"{status:10s}{row['path']}: {note}")
        except Exception as exc:
            status, note = "error", f"processing failed: {exc}"
            log(f"ERROR     {row['path']}: {exc}")
        db.execute("UPDATE datasets SET status=?, note=?, processed_at=? WHERE path=?",
                   (status, note, time.time(), row["path"]))
        db.commit()
        done.append(row["path"])
    db.close()
    return done


def sync(cfg, wait_seconds: float | None = None, log=lambda m: None,
         looks: int | None = None) -> dict:
    """Look for new data, fetch what is finished, process it. Safe to call any time.

    A dataset is taken only after it looked the same on `settle_polls` looks, so this
    waits `wait_seconds` between looks when something new was seen. Datasets that were
    still changing are returned under "pending": call sync again later for those.
    """
    w = cfg.get("watch", {})
    settle = int(w.get("settle_polls", 2))
    wait = float(w.get("settle_seconds", 20) if wait_seconds is None else wait_seconds)
    cfg["data_dir"].mkdir(parents=True, exist_ok=True)
    lock = open(cfg["data_dir"] / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return {"ok": False, "busy": True, "message": "another sync is running; try again in a minute"}
    started = time.time()
    fetched: list[str] = []
    try:
        src = open_source(cfg["source"])
        db = F.open_state(cfg["data_dir"])
        try:
            n_looks = looks or settle
            for i in range(n_looks):
                fetched += F.poll(src, db, cfg["data_dir"], settle, w.get("max_depth", 6),
                                  w.get("include"), log, cfg.get("raw_dir"))
                waiting = db.execute("SELECT COUNT(*) FROM datasets WHERE status='seen'").fetchone()[0]
                if not waiting or i == n_looks - 1:
                    break
                time.sleep(wait)
            pending = [r["path"] for r in db.execute(
                "SELECT path FROM datasets WHERE status='seen' ORDER BY first_seen")]
        finally:
            db.close()
            src.close()
        _process_pending(cfg, log)
    except Exception as exc:
        return {"ok": False, "busy": False, "message": f"{type(exc).__name__}: {exc}"}
    finally:
        lock.close()
    return {"ok": True, "new": [get_dataset(cfg, p) for p in fetched], "pending": pending,
            "seconds": round(time.time() - started, 1)}


def _summary(cfg, row) -> dict:
    out = _processed_dir(cfg) / row["path"]
    d = {"path": row["path"], "status": row["status"], "vendor": row["vendor"],
         "note": row["note"],
         "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(row["fetched_at"]))
         if row["fetched_at"] else None,
         "raw_dir": row["local"]}
    mf = out / "meta.json"
    if mf.exists():
        m = json.loads(mf.read_text())
        acq = m.get("acquired_unix")
        d.update(nucleus=m.get("nucleus"), solvent=m.get("solvent"), title=m.get("title"),
                 experiment=m.get("pulse_program"), scans=m.get("scans"),
                 reaction_ids=m.get("reaction_ids", []), processing=m.get("processing"),
                 acquired_at=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(acq)) if acq else None,
                 n_peaks=m.get("n_peaks"), referencing=m.get("referencing"))
        d["files"] = {n: str(out / n) for n in FILES if (out / n).exists()}
    return d


def list_datasets(cfg, id: str | None = None, nucleus: str | None = None, q: str | None = None,
                  since: str | None = None, limit: int = 50) -> dict:
    """Datasets already fetched, newest first. All filters are optional.

    id       reaction or sample ID, e.g. CYR-20260102-example-1 (prefix match)
    nucleus  e.g. 1H, 31P
    q        text contained in the folder name or title
    since    YYYY-MM-DD, by acquisition time (fetch time if unknown)
    """
    db = F.open_state(cfg["data_dir"])
    rows = db.execute("SELECT * FROM datasets WHERE status!='seen'").fetchall()
    db.close()
    out = []
    for r in rows:
        d = _summary(cfg, r)
        when = d.get("acquired_at") or d.get("fetched_at") or ""
        if id and not any(x.lower().startswith(id.lower()) for x in d.get("reaction_ids", [])):
            continue
        if nucleus and (d.get("nucleus") or "").lower() != nucleus.lower():
            continue
        if q and q.lower() not in (d["path"] + " " + (d.get("title") or "")).lower():
            continue
        if since and when[:10] < since:
            continue
        d["_when"] = when
        out.append(d)
    out.sort(key=lambda d: d.pop("_when"), reverse=True)
    return {"ok": True, "count": len(out), "datasets": out[:int(limit)]}


def get_dataset(cfg, path: str) -> dict:
    """One dataset with its peak list. `path` is the value of "path" from list or sync."""
    db = F.open_state(cfg["data_dir"])
    row = db.execute("SELECT * FROM datasets WHERE path=?", (path,)).fetchone()
    db.close()
    if row is None:
        return {"ok": False, "message": f"no dataset {path!r}; call list to see what exists"}
    d = _summary(cfg, row)
    pk = _processed_dir(cfg) / path / "peaks.csv"
    if pk.exists():
        peaks = []
        for line in pk.read_text().splitlines()[1:]:
            ppm, _, rel = line.split(",")
            peaks.append({"ppm": float(ppm), "relative_height": float(rel)})
        d["peaks"] = peaks
        d["peaks_note"] = ("Automatic peak picking: heights relative to the tallest peak, not "
                           "integrals; multiplet lines are listed one by one.")
    d["ok"] = True
    return d


def file_path(cfg, path: str, name: str) -> Path | None:
    if name not in FILES:
        return None
    p = _processed_dir(cfg) / path / name
    root = _processed_dir(cfg).resolve()
    return p if p.exists() and root in p.resolve().parents else None
