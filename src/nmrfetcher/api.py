"""The three things a caller needs: sync, list, get. Everything returns plain dicts.

The command line (`sync`, `list`, `show`) is a thin wrapper around these.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import shutil
import time
from pathlib import Path

from . import fetch as F
from .process import process_dataset
from .sources import ConfigError, open_source

FILES = ("spectrum.png", "spectrum.csv", "peaks.csv", "meta.json")


def _when(t) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t)) if t else None


def _overlap(a: Path, b: Path) -> bool:
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def check_layout(cfg) -> None:
    """Refuse setups where copying could touch the source or mix raw with processed data."""
    raw, proc, data = cfg["raw_dir"], cfg["processed_dir"], cfg["data_dir"]
    if _overlap(raw, proc):
        raise ConfigError("raw_dir and processed_dir must be separate folders")
    s = cfg.get("source", {})
    if s.get("type") == "local":
        root = Path(s["root"]).expanduser()
        for name, p in (("data_dir", data), ("raw_dir", raw), ("processed_dir", proc)):
            if _overlap(root, p):
                raise ConfigError(f"{name} overlaps the source folder; this tool must never write "
                                  "into the spectrometer's own data")


def _process_pending(cfg, log) -> list[dict]:
    """Process what is fetched. Earlier processing errors are tried again each time."""
    db = F.open_state(cfg["data_dir"])
    names = cfg.get("names", {})
    failed = []
    for row in db.execute("SELECT * FROM datasets WHERE status IN ('fetched','error')").fetchall():
        local = Path(row["local"] or "")
        out = cfg["processed_dir"] / row["path"]
        if not row["local"] or not local.exists():
            continue            # the next look at the source fetches it again
        tmp = out.with_name(f".{out.name}.part-{os.getpid()}")
        try:
            if not F._under(out, cfg["processed_dir"]):
                raise ValueError("dataset path leaves the processed folder")
            if tmp.exists():
                shutil.rmtree(tmp)
            meta = process_dataset(local, row["vendor"], tmp, row["path"],
                                   names.get("id_regex"), names.get("id_prefix", ""))
            if out.exists():    # a failed earlier attempt at this same copy
                shutil.rmtree(out)
            tmp.rename(out)     # readers see either nothing or the complete result
            if "skipped" in meta:
                status, note = "skipped", meta["skipped"]
            else:
                status, note = "processed", f"{meta.get('nucleus')}, {meta.get('n_peaks')} peaks"
            log(f"{status:10s}{row['path']}: {note}")
        except Exception as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            status, note = "error", f"processing failed: {type(exc).__name__}: {exc}"
            failed.append({"path": row["path"], "message": note})
            log(f"ERROR     {row['path']}: {exc}")
        db.execute("UPDATE datasets SET status=?, note=?, processed_at=? WHERE path=?",
                   (status, note, time.time(), row["path"]))
        db.commit()
    db.close()
    return failed


def sync(cfg, wait_seconds: float | None = None, log=lambda m: None,
         looks: int | None = None) -> dict:
    """Look for new data, fetch what is finished, process it. Safe to call any time.

    A dataset is taken only after it looked the same on `settle_polls` looks, so this
    waits `wait_seconds` between looks when something new was seen. Datasets that were
    still changing are returned under "pending": call sync again later for those.
    "failed" lists datasets that could not be copied or processed; "ok" is false then.
    """
    w = cfg.get("watch", {})
    settle = int(w.get("settle_polls", 2))
    wait = float(w.get("settle_seconds", 20) if wait_seconds is None else wait_seconds)
    started = time.time()
    try:
        check_layout(cfg)
        cfg["data_dir"].mkdir(parents=True, exist_ok=True)
        lock = open(cfg["data_dir"] / ".lock", "w")
    except (ConfigError, OSError) as exc:
        return {"ok": False, "busy": False, "message": str(exc)}
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return {"ok": False, "busy": True, "message": "another sync is running; try again in a minute"}
    fetched: list[str] = []
    failed: dict[str, str] = {}
    pending: list[str] = []
    try:
        src = open_source(cfg["source"])
        db = F.open_state(cfg["data_dir"])
        try:
            F.check_source(db, src.identity())
            n_looks = looks or settle
            for i in range(n_looks):
                r = F.poll(src, db, cfg["raw_dir"], cfg["processed_dir"], settle,
                           w.get("max_depth", 6), w.get("include"), log)
                fetched += r["fetched"]
                failed = {f["path"]: f["message"] for f in r["failed"]}
                pending = [row["path"] for row in db.execute(
                    "SELECT path FROM datasets WHERE status='seen' ORDER BY first_seen")
                    if row["path"] in r["seen"] and row["path"] not in failed]
                if not pending or i == n_looks - 1:
                    break
                time.sleep(max(wait, 0))
        finally:
            db.close()
            src.close()
        for f in _process_pending(cfg, log):
            failed[f["path"]] = f["message"]
    except Exception as exc:
        return {"ok": False, "busy": False, "message": f"{type(exc).__name__}: {exc}"}
    finally:
        lock.close()
    out = {"ok": not failed, "new": [get_dataset(cfg, p) for p in fetched], "pending": pending,
           "failed": [{"path": p, "message": m} for p, m in failed.items()],
           "seconds": round(time.time() - started, 1)}
    if failed:
        out["busy"] = False
        out["message"] = f"{len(failed)} dataset(s) failed; see \"failed\""
    return out


def _summary(cfg, row) -> dict:
    out = cfg["processed_dir"] / row["path"]
    d = {"path": row["path"], "status": row["status"], "vendor": row["vendor"],
         "note": row["note"], "fetched_at": _when(row["fetched_at"]), "raw_dir": row["local"],
         "reaction_ids": []}
    mf = out / "meta.json"
    if row["status"] in ("processed", "skipped") and mf.exists():
        try:
            m = json.loads(mf.read_text())
        except (OSError, ValueError):
            return d
        d.update(nucleus=m.get("nucleus"), solvent=m.get("solvent"), title=m.get("title"),
                 experiment=m.get("pulse_program"), scans=m.get("scans"),
                 reaction_ids=m.get("reaction_ids", []), processing=m.get("processing"),
                 acquired_at=_when(m.get("acquired_unix")), n_peaks=m.get("n_peaks"),
                 _acq=m.get("acquired_unix"))
        for k in ("referencing", "warnings"):
            if m.get(k):
                d[k] = m[k]
        if row["status"] == "processed":
            d["files"] = {n: str(out / n) for n in FILES if (out / n).exists()}
    return d


def _id_matches(have: list[str], want: str) -> bool:
    """Exact ID, or `want` followed by a dash: ...-1 finds ...-1-42h but not ...-10."""
    w = want.lower()
    return any(x.lower() == w or x.lower().startswith(w + "-") for x in have)


def list_datasets(cfg, id: str | None = None, nucleus: str | None = None, q: str | None = None,
                  since: str | None = None, limit: int = 50) -> dict:
    """Datasets already fetched, newest first. All filters are optional.

    id       sample or reaction ID: the exact ID, or its beginning up to a dash
    nucleus  e.g. 1H, 31P
    q        text contained in the folder name or title
    since    YYYY-MM-DD, by acquisition time (fetch time if that is unknown)
    """
    if since:
        try:
            datetime.date.fromisoformat(since)
        except ValueError:
            return {"ok": False, "message": f"--since must be a date like 2026-12-01, not {since!r}"}
    if int(limit) < 0:
        return {"ok": False, "message": "--limit must not be negative"}
    db = F.open_state(cfg["data_dir"])
    rows = db.execute("SELECT * FROM datasets WHERE status!='seen'").fetchall()
    db.close()
    out = []
    for r in rows:
        d = _summary(cfg, r)
        when = d.get("acquired_at") or d.get("fetched_at") or ""
        d["_t"] = d.pop("_acq", None) or r["fetched_at"] or 0
        if id and not _id_matches(d["reaction_ids"], id):
            continue
        if nucleus and (d.get("nucleus") or "").lower() != nucleus.lower():
            continue
        if q and q.lower() not in (d["path"] + " " + (d.get("title") or "")).lower():
            continue
        if since and when[:10] < since:
            continue
        out.append(d)
    out.sort(key=lambda d: d["_t"], reverse=True)
    for d in out:
        d.pop("_t")
    return {"ok": True, "count": len(out), "datasets": out[:int(limit)]}


def get_dataset(cfg, path: str) -> dict:
    """One dataset with its peak list. `path` is the value of "path" from list or sync."""
    db = F.open_state(cfg["data_dir"])
    row = db.execute("SELECT * FROM datasets WHERE path=?", (path,)).fetchone()
    db.close()
    if row is None or row["status"] == "seen":
        return {"ok": False, "message": f"no fetched dataset {path!r}; run list to see what exists"}
    d = _summary(cfg, row)
    d.pop("_acq", None)
    pk = cfg["processed_dir"] / path / "peaks.csv"
    if row["status"] == "processed" and pk.exists():
        peaks = []
        for line in pk.read_text().splitlines()[1:]:
            ppm, _, rel = line.split(",")
            peaks.append({"ppm": float(ppm), "relative_height": float(rel)})
        d["peaks"] = peaks
        d["peaks_note"] = ("Automatic peak picking of positive peaks: heights relative to the "
                           "tallest peak, not integrals. Weak, broad or overlapping lines can be "
                           "missing. Look at spectrum.png.")
    d["ok"] = True
    return d
