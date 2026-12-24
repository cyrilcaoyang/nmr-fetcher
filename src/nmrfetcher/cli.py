"""Command line for nmr-fetcher. Every command has its own --help."""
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
from .sources import ConfigError, open_source

try:
    from importlib.metadata import version as _v
    VERSION = _v("nmr-fetcher")
except Exception:
    VERSION = "unknown"
DEFAULT_CONFIG = "~/.config/nmr-fetcher/config.toml"

TOP = """\
Get NMR spectra: fetch finished datasets from the spectrometer's server, process
them, and look them up. Read-only towards the server.

Three commands cover normal use (people and AI agents alike):

  sync    get whatever is new          nmr-fetcher sync --json
  list    find spectra already here    nmr-fetcher list --json --id CYR-20260102-example-1
  show    read one spectrum            nmr-fetcher show --json --id CYR-20260102-example-1 --nucleus 31P

Add --json to any of them for machine-readable output. Without it you get a short
table for people. Each command explains its options and output with --help.

AI agents: run `nmr-fetcher guide` once. It is the whole manual: what to call,
what the fields mean, and what you must not do.
"""

EXIT = """\
exit status:
  0  worked (also when sync found nothing new, or list matched nothing)
  1  failed: with --json the output is {"ok": false, "message": "..."}.
     Also when `show` finds no such spectrum, or a dataset could not be copied.
  2  the command line itself was wrong
"""

SYNC = """\
Look at the server, copy every dataset that has finished, and process it.

One call does everything: it looks, waits a short time, looks again, and copies
only datasets that did not change in between, so a spectrum still being acquired
is never taken half-written. Safe to run at any time; it never changes the server.
Do not run it in a loop: once after samples were submitted, and again a few
minutes later if something came back as pending.
"""
SYNC_OUT = """\
output with --json:
  {"ok": true,
   "new":     [ {dataset}, ... ],   spectra that arrived on this call, each as `show` gives it
   "pending": [ "path", ... ],      seen but still changing: sync again in a few minutes
   "failed":  [ {"path", "message"} ],  could not be copied or processed ("ok" is false then)
   "seconds": 21.4}
  Check each new dataset's "status": only "processed" ones have peaks and files.
  or {"ok": false, "busy": true|false, "message": "..."}

examples:
  nmr-fetcher sync
  nmr-fetcher sync --json
"""

LIST = """\
List spectra that are already here, newest first. Does not contact the server:
run `sync` first if you expect something new. All filters are optional and combine.
"""
LIST_OUT = """\
output with --json:
  {"ok": true, "count": N, "datasets": [ {dataset without peaks}, ... ]}
  Pass a dataset's "path" to `show` to get its peaks.

examples:
  nmr-fetcher list
  nmr-fetcher list --json --id CYR-20260102-example-1
  nmr-fetcher list --json --nucleus 31P --since 2026-12-01
  nmr-fetcher list --q crude
"""

SHOW = """\
Show one spectrum: what it is, its peaks, and where its files are.

Name it by PATH (the "path" value from `list` or `sync`), or let the tool pick
the newest spectrum that matches --id and --nucleus.
"""
SHOW_OUT = """\
output with --json (a dataset):
  path           its name; pass unchanged to `show`
  status         processed | skipped (raw data only, e.g. 2D) | error | fetched
                 Only "processed" has peaks and files.
  reaction_ids   sample or reaction IDs read from the name
  nucleus, solvent, experiment, scans, acquired_at, title
  peaks          [{"ppm": 34.149, "relative_height": 1.0}, ...]
                 height against the tallest peak. NOT an integral.
  files          full paths: spectrum.png (plot), spectrum.csv (ppm,intensity),
                 peaks.csv, meta.json
  raw_dir        untouched copy of the instrument data
  processing     who made the spectrum: the spectrometer, or nmr-fetcher
  referencing    present only if shifts were not referenced to a solvent or standard
  warnings       present only if something about the spectrum needs a human look

If PATH starts with a dash, put -- before it: nmr-fetcher show --json -- -odd-name

examples:
  nmr-fetcher show 20261223-user-20260102-example-1-2.bkr
  nmr-fetcher show --json --id CYR-20260102-example-1 --nucleus 31P
"""


def load_config(path: str) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        raise ConfigError(f"No config at {p}. Copy config.example.toml there and fill it in.")
    try:
        with open(p, "rb") as f:
            cfg = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{p} is not valid TOML: {exc}")
    cfg.setdefault("watch", {})
    loc = cfg.get("local", {})
    cfg["data_dir"] = Path(loc.get("data_dir", "~/Documents/nmr_data")).expanduser()
    cfg["raw_dir"] = Path(loc["raw_dir"]).expanduser() if loc.get("raw_dir") else cfg["data_dir"] / "raw"
    cfg["processed_dir"] = (Path(loc["processed_dir"]).expanduser() if loc.get("processed_dir")
                            else cfg["data_dir"] / "processed")
    return cfg


def do_mirror(cfg, log) -> str | None:
    """One-way copy of the raw folder to an rclone remote. Copies only; never deletes there.

    Returns None if no mirror is configured, "ok", or "failed: <why>".
    """
    remote = cfg.get("mirror", {}).get("rclone_remote")
    if not remote:
        return None
    exe = shutil.which("rclone")
    if not exe:
        log("MIRROR   failed: rclone is not installed")
        return "failed: rclone is not installed"
    r = subprocess.run([exe, "copy", str(cfg["raw_dir"]), remote, "--exclude", ".DS_Store",
                        "--exclude", ".*.part-*/**"], capture_output=True, text=True)
    if r.returncode:
        log(f"MIRROR   FAILED ({r.returncode}): {r.stderr.strip()[-300:]}")
        return f"failed: rclone exit {r.returncode}: {r.stderr.strip()[-300:]}"
    log(f"mirrored {cfg['raw_dir']} -> {remote}")
    return "ok"


def _safe(text) -> str:
    """Text from the instrument, made safe to print on a terminal."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


def _with_mirror(cfg, r: dict, log) -> dict:
    if r.get("new"):
        m = do_mirror(cfg, log)
        if m:
            r["mirror"] = m
            if m != "ok":
                r["ok"] = False
                r["message"] = (r.get("message", "") + " mirror " + m).strip()
    return r


def do_status(cfg):
    db = F.open_state(cfg["data_dir"])
    rows = db.execute("SELECT * FROM datasets ORDER BY first_seen").fetchall()
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["fetched_at"])) if r["fetched_at"] else "-"
        print(f"{r['status']:10s}{r['vendor']:8s}{when:18s}{_safe(r['path'])}  {_safe(r['note'] or '')}")
    db.close()
    print(f"{len(rows)} dataset(s); data in {cfg['data_dir']}")


def do_check(cfg):
    src = open_source(cfg["source"])
    try:
        entries = src.listdir("")
        print(f"Connected. {len(entries)} entries in the root folder:")
        for e in entries[:40]:
            print(("  dir  " if e.is_dir else "  file ") + _safe(e.path))
    finally:
        src.close()


def _line(d: dict) -> str:
    ids = ", ".join(d.get("reaction_ids") or []) or "-"
    return (f"{(d.get('acquired_at') or d.get('fetched_at') or '')[:16]:17s}{d.get('nucleus') or '?':5s}"
            f"{d['status']:10s}{_safe(ids):32s}{_safe(d['path'])}")


def _emit(result: dict, as_json: bool, human) -> int:
    if as_json:
        print(json.dumps(result, indent=1))
    elif not result.get("ok"):
        if "new" in result:
            human(result)
        print(result.get("message", "failed"), file=sys.stderr)
    else:
        human(result)
    return 0 if result.get("ok") else 1


def _nonneg_int(v: str) -> int:
    n = int(v)
    if n < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return n


def _nonneg_float(v: str) -> float:
    x = float(v)
    if not 0 <= x < 86400:
        raise argparse.ArgumentTypeError("must be between 0 and 86400 seconds")
    return x


def build_parser() -> argparse.ArgumentParser:
    raw = argparse.RawDescriptionHelpFormatter
    ap = argparse.ArgumentParser(prog="nmr-fetcher", description=TOP, epilog=EXIT, formatter_class=raw)
    ap.add_argument("--version", action="version", version=f"nmr-fetcher {VERSION}")
    ap.add_argument("--config", default=os.environ.get("NMR_FETCHER_CONFIG", DEFAULT_CONFIG),
                    help=f"config file (default {DEFAULT_CONFIG}, or $NMR_FETCHER_CONFIG). "
                         "Agents: leave this alone.")
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND",
                            title="commands")
    js = dict(action="store_true", help="print JSON instead of a table (use this from scripts and agents)")

    p = sub.add_parser("sync", help="get whatever is new from the server", description=SYNC,
                       epilog=SYNC_OUT + "\n" + EXIT, formatter_class=raw)
    p.add_argument("--json", **js)
    p.add_argument("--wait", type=_nonneg_float, default=None, metavar="SECONDS",
                   help="pause between the two looks (default from config, usually 20)")

    p = sub.add_parser("list", help="find spectra already here", description=LIST,
                       epilog=LIST_OUT + "\n" + EXIT, formatter_class=raw)
    p.add_argument("--json", **js)
    p.add_argument("--id", metavar="ID", help="sample or reaction ID: the exact ID, or its "
                   "beginning up to a dash, so CYR-20260102-example-1 also finds ...-1-42h "
                   "(but not ...-10)")
    p.add_argument("--nucleus", metavar="NUC", help="1H, 13C, 31P, 19F, ... (case does not matter)")
    p.add_argument("--q", metavar="TEXT", help="text contained in the dataset name or title")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="acquired on or after this day "
                   "(fetch day if the acquisition time is unknown)")
    p.add_argument("--limit", type=_nonneg_int, default=50, metavar="N", help="at most N results (default 50)")

    p = sub.add_parser("show", help="read one spectrum: details, peaks, files", description=SHOW,
                       epilog=SHOW_OUT + "\n" + EXIT, formatter_class=raw)
    p.add_argument("path", nargs="?", metavar="PATH", help='the "path" of a dataset from list or sync')
    p.add_argument("--json", **js)
    p.add_argument("--id", metavar="ID", help="instead of PATH: newest spectrum with this ID "
                   "(matched as in `list --id`). Check reaction_ids in the answer.")
    p.add_argument("--nucleus", metavar="NUC", help="with --id: only this nucleus")

    sub.add_parser("guide", help="print the manual for AI agents",
                   description="Print the manual for AI agents (markdown).")
    sub.add_parser("status", help="maintenance: every dataset known and its state",
                   description="List every dataset the tool has seen, with its state. For the owner.")
    sub.add_parser("check", help="maintenance: test the connection, list the top folder",
                   description="Connect and list the top folder. Reads only. For the owner.")
    sub.add_parser("mirror", help="maintenance: copy raw data to the rclone remote",
                   description="One-way copy of the raw folder to the rclone remote in the config. "
                               "Copies only; never deletes there. For the owner.")
    p = sub.add_parser("run", help="maintenance: one single look, for a scheduler",
                       description="One look at the server without waiting. A dataset is copied on "
                                   "the second run that sees it unchanged. Meant for cron; people "
                                   "and agents use `sync`.")
    p.add_argument("--quiet", action="store_true", help="print only when something happened")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    warnings.filterwarnings("ignore", module="nmrglue")   # chatty about harmless things

    if args.command == "guide":
        print(Path(__file__).with_name("AGENT_GUIDE.md").read_text(encoding="utf-8"))
        return 0
    as_json = bool(getattr(args, "json", False))
    try:
        return _run(ap, args, as_json)
    except ConfigError as exc:
        message = str(exc)
    except Exception as exc:            # never a traceback: callers get one error shape
        message = f"{type(exc).__name__}: {exc}"
    if as_json:
        print(json.dumps({"ok": False, "message": message}, indent=1))
    else:
        print(message, file=sys.stderr)
    return 1


def _run(ap, args, as_json: bool) -> int:
    cfg = load_config(args.config)
    stamp = lambda m: print(time.strftime("%Y-%m-%d %H:%M:%S ") + m, file=sys.stderr, flush=True)

    if args.command == "sync":
        quiet = (lambda m: None) if args.json else stamp
        r = _with_mirror(cfg, api.sync(cfg, args.wait, quiet), quiet)

        def human(r):
            for d in r["new"]:
                print("new      " + _line(d))
            for path in r["pending"]:
                print("pending  " + _safe(path) + "  (still changing; sync again in a few minutes)")
            for f in r.get("failed", []):
                print("FAILED   " + _safe(f["path"]) + "  " + _safe(f["message"]))
            if not r["new"] and not r["pending"] and not r.get("failed"):
                print("nothing new")
        return _emit(r, args.json, human)

    if args.command == "list":
        r = api.list_datasets(cfg, args.id, args.nucleus, args.q, args.since, args.limit)
        return _emit(r, args.json, lambda r: print("\n".join(_line(d) for d in r["datasets"])
                                                    or "no spectra match"))

    if args.command == "show":
        if args.path and (args.id or args.nucleus):
            ap.error("show takes either a PATH, or --id (with --nucleus), not both")
        if args.nucleus and not args.id:
            ap.error("--nucleus needs --id")
        if args.path:
            r = api.get_dataset(cfg, args.path)
        elif args.id:
            found = api.list_datasets(cfg, args.id, args.nucleus, limit=1)["datasets"]
            r = (api.get_dataset(cfg, found[0]["path"]) if found else
                 {"ok": False, "message": f"no spectrum with ID {args.id!r}"
                  + (f" and nucleus {args.nucleus}" if args.nucleus else "")
                  + "; run sync, or list to see what exists"})
        else:
            ap.error("show needs a PATH, or --id")

        def human(d):
            print(_line(d))
            for k in ("title", "solvent", "experiment", "scans", "processing", "referencing", "note"):
                if d.get(k):
                    print(f"  {k}: {_safe(str(d[k]).splitlines()[0])}")
            for wmsg in d.get("warnings", []):
                print(f"  WARNING: {_safe(wmsg)}")
            for pk in sorted(d.get("peaks", []), key=lambda p: -p["ppm"]):
                print(f"  {pk['ppm']:9.3f} ppm   {pk['relative_height']:.2f}")
            for f in (d.get("files") or {}).values():
                print(f"  {f}")
        return _emit(r, args.json, human)

    if args.command == "status":
        do_status(cfg)
        return 0
    if args.command == "check":
        do_check(cfg)
        return 0
    if args.command == "mirror":
        m = do_mirror(cfg, stamp)
        if m is None:
            print("no [mirror] rclone_remote in the config", file=sys.stderr)
        return 0 if m == "ok" else 1
    if args.command == "run":               # one look only; a scheduler supplies the repeats
        r = _with_mirror(cfg, api.sync(cfg, 0, stamp, looks=1), stamp)
        if not r.get("ok"):
            if not (args.quiet and r.get("busy")):
                print(r.get("message"), file=sys.stderr)
            return 1
        if not r["new"] and not args.quiet:
            print("nothing new")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
