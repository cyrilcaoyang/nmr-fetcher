"""nmr-fetcher: fetch finished NMR datasets and process them.

For people and agents:
  nmr-fetcher sync      look for new data, fetch what is finished, process it
  nmr-fetcher list      spectra already here (filters: --id --nucleus --q --since)
  nmr-fetcher show P    one spectrum with its peaks
  nmr-fetcher guide     how an agent should use this tool
  nmr-fetcher serve     the same three calls over HTTP on this machine only

Maintenance:
  nmr-fetcher check     test the connection and list the top folder (reads only)
  nmr-fetcher status    every dataset known and its state
  nmr-fetcher mirror    copy the raw folder to the rclone remote in the config (copy only)
  nmr-fetcher run       one single look at the server (for a scheduler)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import warnings
from pathlib import Path

from . import api
from . import fetch as F
from .sources import open_source

DEFAULT_CONFIG = "~/.config/nmr-fetcher/config.toml"


def load_config(path: str) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        sys.exit(f"No config at {p}. Copy config.example.toml there and fill it in.")
    with open(p, "rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("watch", {})
    loc = cfg.get("local", {})
    cfg["data_dir"] = Path(loc.get("data_dir", "~/Documents/nmr_data")).expanduser()
    cfg["raw_dir"] = Path(loc["raw_dir"]).expanduser() if loc.get("raw_dir") else cfg["data_dir"] / "raw"
    cfg["processed_dir"] = (Path(loc["processed_dir"]).expanduser() if loc.get("processed_dir")
                            else cfg["data_dir"] / "processed")
    return cfg


def do_mirror(cfg, log):
    """One-way copy of the raw folder to an rclone remote. Copies only; never deletes there."""
    remote = cfg.get("mirror", {}).get("rclone_remote")
    if not remote:
        return False
    exe = shutil.which("rclone")
    if not exe:
        log("MIRROR   skipped: rclone is not installed")
        return False
    r = subprocess.run([exe, "copy", str(cfg["raw_dir"]), remote, "--exclude", ".DS_Store"],
                       capture_output=True, text=True)
    if r.returncode:
        log(f"MIRROR   FAILED ({r.returncode}): {r.stderr.strip()[-300:]}")
        return False
    log(f"mirrored {cfg['raw_dir']} -> {remote}")
    return True


def do_status(cfg):
    db = F.open_state(cfg["data_dir"])
    rows = db.execute("SELECT * FROM datasets ORDER BY first_seen").fetchall()
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["fetched_at"])) if r["fetched_at"] else "-"
        print(f"{r['status']:10s}{r['vendor']:8s}{when:18s}{r['path']}  {r['note'] or ''}")
    print(f"{len(rows)} dataset(s); data in {cfg['data_dir']}")


def do_check(cfg):
    src = open_source(cfg["source"])
    try:
        entries = src.listdir("")
        print(f"Connected. {len(entries)} entries in the root folder:")
        for e in entries[:40]:
            print(("  dir  " if e.is_dir else "  file ") + e.path)
    finally:
        src.close()


def _line(d: dict) -> str:
    ids = ", ".join(d.get("reaction_ids") or []) or "-"
    return (f"{(d.get('acquired_at') or d.get('fetched_at') or '')[:16]:17s}{d.get('nucleus') or '?':5s}"
            f"{d['status']:10s}{ids:32s}{d['path']}")


def _emit(result: dict, as_json: bool, human) -> int:
    if as_json:
        print(json.dumps(result, indent=1))
    elif not result.get("ok"):
        print(result.get("message", "failed"))
    else:
        human(result)
    return 0 if result.get("ok") else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="nmr-fetcher", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("NMR_FETCHER_CONFIG", DEFAULT_CONFIG))
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("sync"); p.add_argument("--json", action="store_true")
    p.add_argument("--wait", type=float, default=None, help="seconds between the two looks")
    p = sub.add_parser("list"); p.add_argument("--json", action="store_true")
    p.add_argument("--id"); p.add_argument("--nucleus"); p.add_argument("--q")
    p.add_argument("--since"); p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("show"); p.add_argument("path"); p.add_argument("--json", action="store_true")
    sub.add_parser("guide"); sub.add_parser("serve"); sub.add_parser("check")
    sub.add_parser("status"); sub.add_parser("mirror")
    p = sub.add_parser("run"); p.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    warnings.filterwarnings("ignore")       # nmrglue is chatty about harmless things

    if args.command == "guide":
        print(Path(__file__).with_name("AGENT_GUIDE.md").read_text())
        return 0
    cfg = load_config(args.config)
    stamp = lambda m: print(time.strftime("%Y-%m-%d %H:%M:%S ") + m, file=sys.stderr, flush=True)

    if args.command == "sync":
        r = api.sync(cfg, args.wait, (lambda m: None) if args.json else stamp)
        if r.get("ok") and r["new"]:
            do_mirror(cfg, stamp)

        def human(r):
            for d in r["new"]:
                print("new      " + _line(d))
            for path in r["pending"]:
                print("pending  " + path + "  (still changing; sync again later)")
            if not r["new"] and not r["pending"]:
                print("nothing new")
        return _emit(r, args.json, human)
    if args.command == "list":
        r = api.list_datasets(cfg, args.id, args.nucleus, args.q, args.since, args.limit)
        return _emit(r, args.json, lambda r: print("\n".join(_line(d) for d in r["datasets"])
                                                    or "no spectra match"))
    if args.command == "show":
        def human(d):
            print(_line(d))
            for k in ("title", "solvent", "experiment", "scans", "processing", "referencing"):
                if d.get(k):
                    print(f"  {k}: {str(d[k]).splitlines()[0]}")
            for pk in sorted(d.get("peaks", []), key=lambda p: -p["ppm"]):
                print(f"  {pk['ppm']:9.3f} ppm   {pk['relative_height']:.2f}")
            for n, f in (d.get("files") or {}).items():
                print(f"  {f}")
        return _emit(api.get_dataset(cfg, args.path), args.json, human)
    if args.command == "serve":
        from .server import serve
        return serve(cfg)
    if args.command == "status":
        return do_status(cfg)
    if args.command == "check":
        return do_check(cfg)
    if args.command == "mirror":
        return 0 if do_mirror(cfg, stamp) else 1
    if args.command == "run":               # one look only; a scheduler supplies the repeats
        r = api.sync(cfg, 0, stamp, looks=1)
        if not r.get("ok"):
            if not (args.quiet and r.get("busy")):
                print(r.get("message"))
            return 1
        if r["new"]:
            do_mirror(cfg, stamp)
        elif not args.quiet:
            print("nothing new")
        return 0


if __name__ == "__main__":
    sys.exit(main())
