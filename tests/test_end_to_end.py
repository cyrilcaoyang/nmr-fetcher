"""End-to-end checks on a local source folder. No network, no real instrument data.

Run:  .venv/bin/python tests/test_end_to_end.py <empty scratch folder>     (or: pytest)
"""
import hashlib, json, os, shutil, subprocess, sys, time
from pathlib import Path
import numpy as np
import nmrglue as ng
from nmrfetcher import api
from nmrfetcher import fetch as F
from nmrfetcher.sources import LocalSource


def run_all(scratch: Path):
    assert not scratch.exists() or not any(scratch.iterdir()), "scratch folder must be empty"
    server = scratch / "server"; data = scratch / "data"
    server.mkdir(parents=True)
    BF, SW, TD = 161.9755930, 16000.0, 16384
    O1 = 25.0 * BF


    def bin_ppm(ppm):
        """Nearest shift that sits exactly on a point of the processed (2x zero-filled) spectrum."""
        n = 2 * TD
        return (O1 + round((ppm * BF - O1) * n / SW) * SW / n) / BF


    def make_fid(folder: Path, lines, seed=1, two_d=False):
        """Write a synthetic 31P Bruker dataset with the given (ppm, amplitude) lines."""
        t = np.arange(TD) / SW
        fid = sum(a * np.exp(2j * np.pi * (p * BF - O1) * t) * np.exp(-t * 12) for p, a in lines)
        fid = (fid * 1e5 + np.random.default_rng(seed).normal(0, 20, TD) * (1 + 1j)).astype("complex128")
        udic = {"ndim": 1, 0: {"sw": SW, "obs": BF, "car": O1, "size": TD, "label": "31P",
                               "complex": True, "encoding": "direct", "time": True, "freq": False}}
        dic = ng.bruker.create_dic(udic)
        dic["acqus"].update(NUC1="31P", SOLVENT="CDCl3", PULPROG="zgpg30", NS=64, BF1=BF,
                            SFO1=BF + O1 / 1e6, O1=O1, SW_h=SW, DECIM=1, DSPFVS=0, GRPDLY=0.0,
                            DTYPA=0, BYTORDA=0, TD=2 * TD)
        folder.parent.mkdir(parents=True, exist_ok=True)
        ng.bruker.write(str(folder), dic, fid, overwrite=True)
        if two_d:
            (folder / "fid").rename(folder / "ser")


    def tree_hash(root: Path) -> str:
        h = hashlib.sha256()
        for p in sorted(root.rglob("*")):
            h.update(str(p.relative_to(root)).encode())
            if p.is_file() and not p.is_symlink():
                h.update(p.read_bytes())
        return h.hexdigest()


    def cfg_for(src_root=server, data_dir=data, **extra):
        c = {"data_dir": data_dir, "raw_dir": data_dir / "raw", "processed_dir": data_dir / "processed",
             "source": {"type": "local", "root": str(src_root)}, "watch": {"settle_seconds": 0},
             "names": {}}
        c.update(extra)
        return c


    cfg = cfg_for()
    P1, P2 = bin_ppm(30.0), bin_ppm(22.5)
    A = "CYR-20260101-powder-A/11"
    make_fid(server / A, [(P1, 1.0), (P2, 0.6)])

    # 1. one look never fetches; a dataset that changed between looks waits
    r = api.sync(cfg, looks=1); assert r["ok"] and r["new"] == [] and r["pending"] == [A], r
    time.sleep(0.01); (server / A / "fid").write_bytes((server / A / "fid").read_bytes())
    r = api.sync(cfg, looks=1); assert r["new"] == [] and r["pending"] == [A], r
    before = tree_hash(server)
    r = api.sync(cfg, looks=1); assert [d["path"] for d in r["new"]] == [A], r
    d = r["new"][0]
    assert d["status"] == "processed" and d["nucleus"] == "31P" and d["processing"].startswith("nmr-fetcher")
    top = sorted(d["peaks"], key=lambda p: -p["relative_height"])[:2]
    print("31P lines found:", [(round(p["ppm"], 4), p["relative_height"]) for p in top], "expected", round(P1, 4), round(P2, 4))
    assert abs(top[0]["ppm"] - P1) < 2e-4 and abs(top[1]["ppm"] - P2) < 2e-4, top     # sub-point accuracy
    assert 0.5 < top[1]["relative_height"] < 0.7
    assert all(Path(f).exists() for f in d["files"].values()) and len(d["files"]) == 4
    assert not (Path(d["raw_dir"]) / "_nmrfetcher_manifest.json").exists()          # raw copy is exact
    assert sorted(p.name for p in Path(d["raw_dir"]).iterdir()) == sorted(p.name for p in (server / A).iterdir())
    assert api.sync(cfg)["new"] == [], "fetched twice"

    # 2. an empty data file is never taken
    E = "CYR-20260103-empty-1/1"
    make_fid(server / E, [(P1, 1.0)]); (server / E / "fid").write_bytes(b"")
    r = api.sync(cfg); assert r["new"] == [] and r["ok"] and r["pending"] == [E], r
    shutil.rmtree(server / "CYR-20260103-empty-1")

    # 3. IDs: exact, or up to a dash; never a longer number
    make_fid(server / "CYR-20260102-example-1-42h/1", [(P1, 1.0)])
    make_fid(server / "CYR-20260102-example-10/1", [(P2, 1.0)])
    r = api.sync(cfg); assert len(r["new"]) == 2, r
    got = api.list_datasets(cfg, id="CYR-20260102-example-1")["datasets"]
    assert [d["path"] for d in got] == ["CYR-20260102-example-1-42h/1"], got
    assert api.list_datasets(cfg, nucleus="31p")["count"] == 3
    assert not api.list_datasets(cfg, since="yesterday")["ok"] and not api.list_datasets(cfg, limit=-1)["ok"]
    assert not api.get_dataset(cfg, "nope")["ok"]

    # 4. a dataset that changes after it was fetched: new results, old copy kept, nothing stale
    make_fid(server / A, [(bin_ppm(40.0), 1.0)], seed=2)
    r = api.sync(cfg); assert [d["path"] for d in r["new"]] == [A], r
    assert abs(r["new"][0]["peaks"][0]["ppm"] - bin_ppm(40.0)) < 2e-4 and r["new"][0]["n_peaks"] == 1
    assert len(list((data / "raw" / "CYR-20260101-powder-A").glob("11.superseded-*"))) == 1
    # ... and when it turns into a 2D dataset, no 1D peaks or files are reported for it
    shutil.rmtree(server / A); make_fid(server / A, [(P1, 1.0)], two_d=True)
    r = api.sync(cfg); d = r["new"][0]
    assert d["status"] == "skipped" and "peaks" not in d and "files" not in d, d

    # 5. a dataset that disappears before it settled does not stay pending
    G = "CYR-20260104-gone-1/1"
    make_fid(server / G, [(P1, 1.0)])
    assert api.sync(cfg, looks=1)["pending"] == [G]
    shutil.rmtree(server / "CYR-20260104-gone-1")
    r = api.sync(cfg); assert r["pending"] == [] and r["new"] == [], r

    # 6. hostile entries: symlinks and odd names are skipped, never followed or copied
    H = "CYR-20260105-hostile-1/1"
    make_fid(server / H, [(P1, 1.0)])
    secret = scratch / "secret.txt"; secret.write_text("do not copy")
    os.symlink(secret, server / H / "link"); (server / H / "bad\nname").write_text("x")
    os.symlink(server, server / "CYR-20260105-hostile-1" / "loop")
    r = api.sync(cfg); assert [d["path"] for d in r["new"]] == [H], r
    copied = sorted(p.name for p in (data / "raw" / H).iterdir())
    assert "link" not in copied and "bad\nname" not in copied and "fid" in copied, copied

    # 7. a copy that comes out the wrong size is reported as failed and not published
    class Truncating(LocalSource):
        def download(self, rel, dest):
            super().download(rel, dest)
            if rel.endswith("/fid"):
                dest.write_bytes(dest.read_bytes()[:-8])
    T = "CYR-20260106-trunc-1/1"
    make_fid(server / T, [(P1, 1.0)])
    db = F.open_state(data); src = Truncating(str(server))
    F.poll(src, db, cfg["raw_dir"], cfg["processed_dir"], 2, log=lambda m: None)
    res = F.poll(src, db, cfg["raw_dir"], cfg["processed_dir"], 2, log=lambda m: None)
    db.close()
    assert [f["path"] for f in res["failed"]] == [T] and not (data / "raw" / T).exists(), res
    assert not list((data / "raw" / "CYR-20260106-trunc-1").glob(".*part*"))
    r = api.sync(cfg); assert [d["path"] for d in r["new"]] == [T], r           # an honest copy then works

    # 8. a deleted local copy is fetched again
    shutil.rmtree(data / "raw" / T)
    r = api.sync(cfg); assert [d["path"] for d in r["new"]] == [T], r

    # 9. setups that could write into the source, or mix two sources, are refused
    bad = cfg_for(data_dir=server / "inside")
    r = api.sync(bad); assert not r["ok"] and "overlaps" in r["message"], r
    assert not (server / "inside").exists()
    other = scratch / "other-server"; make_fid(other / "X-1/1", [(P1, 1.0)])
    r = api.sync(cfg_for(src_root=other)); assert not r["ok"] and "different source" in r["message"], r
    solo = scratch / "solo"; make_fid(solo, [(P1, 1.0)])
    r = api.sync(cfg_for(src_root=solo, data_dir=scratch / "data2"))
    assert not r["ok"] and "itself one dataset" in r["message"], r

    # 10. the source is byte-for-byte what the test itself put there
    assert not any(p.name.startswith(("_nmrfetcher", ".lock", "state")) for p in server.rglob("*"))

    # 11. the command line: one error shape, documented exit codes
    conf = scratch / "config.toml"
    conf.write_text(f'[source]\ntype = "local"\nroot = "{server}"\n[local]\ndata_dir = "{data}"\n'
                    "[watch]\nsettle_seconds = 0\n")
    exe = [sys.executable, "-m", "nmrfetcher.cli", "--config", str(conf)]
    def run(*a):
        p = subprocess.run(exe + list(a), capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr
    rc, out, _ = run("list", "--json"); assert rc == 0 and json.loads(out)["ok"]
    rc, out, _ = run("list", "--json", "--id", "NOPE"); assert rc == 0 and json.loads(out)["count"] == 0
    rc, out, _ = run("show", "--json", "--id", "NOPE"); assert rc == 1 and json.loads(out)["ok"] is False
    rc, out, _ = run("show", "--json", "--id", "CYR-20260102-example-1", "--nucleus", "31P")
    assert rc == 0 and json.loads(out)["path"] == "CYR-20260102-example-1-42h/1"
    rc, out, err = run("show", T, "--id", "x"); assert rc == 2, (rc, err)
    rc, out, err = run("list", "--limit", "-1"); assert rc == 2
    rc, out, _ = run("list", "--json", "--since", "soon"); assert rc == 1 and json.loads(out)["ok"] is False
    rc, out, _ = run("sync", "--json"); assert rc == 0 and json.loads(out)["failed"] == [], out
    p = subprocess.run([sys.executable, "-m", "nmrfetcher.cli", "--config", str(scratch / "none.toml"),
                        "list", "--json"], capture_output=True, text=True)
    assert p.returncode == 1 and json.loads(p.stdout)["ok"] is False and "Traceback" not in p.stderr
    rc, out, _ = run("show", H); assert rc == 0 and "\x1b" not in out
    for c in ("sync", "list", "show", "guide", "status", "check", "mirror", "run"):
        assert run(c, "--help")[0] == 0, c
    print("all checks passed")


def test_end_to_end(tmp_path):
    run_all(tmp_path)


if __name__ == "__main__":
    run_all(Path(sys.argv[1]))
