"""End-to-end check on a local source: nothing is fetched while a dataset is
still changing, finished ones are fetched once and processed, and a synthetic
FID with known lines comes back at the right shifts.

Run:  .venv/bin/python tests/test_end_to_end.py <empty scratch folder>
"""
import json, shutil, sys, time
from pathlib import Path
import numpy as np
import nmrglue as ng
from nmrfetcher import fetch as F
from nmrfetcher import api
from nmrfetcher.sources import LocalSource

scratch = Path(sys.argv[1]); src_root = scratch / "server"; data = scratch / "data"
assert not any(scratch.iterdir()) if scratch.exists() else True, "scratch folder must be empty"
src_root.mkdir(parents=True)

# 1. spectrometer-processed dataset (the sample shipped with nmrglue)
sample = Path(ng.__file__).parent / "fileio/tests/bruker_test_data/1"
d1 = src_root / "CYR-20260102-example-1-42h" / "10"
shutil.copytree(sample, d1); (d1 / "fid").write_bytes(b"\0" * 64)
(d1 / "pdata/1/title").write_text("CYR-20260102-example-1-42h crude in CDCl3")

# 2. synthetic 31P FID: lines at 30.0 and 22.5 ppm, carrier 25 ppm, no pdata
bf, sw, td = 161.9755930, 16000.0, 16384
o1 = 25.0 * bf
t = np.arange(td) / sw
fid = sum(a * np.exp(2j * np.pi * (ppm * bf - o1) * t) * np.exp(-t * 12)
          for ppm, a in ((30.0, 1.0), (22.5, 0.6)))
fid = (fid * 1e5 + np.random.default_rng(1).normal(0, 20, td) * (1 + 1j)).astype("complex128")
udic = {"ndim": 1, 0: {"sw": sw, "obs": bf, "car": o1, "size": td, "label": "31P",
                       "complex": True, "encoding": "direct", "time": True, "freq": False}}
dic = ng.bruker.create_dic(udic)
dic["acqus"].update(NUC1="31P", SOLVENT="CDCl3", PULPROG="zgpg30", NS=64, BF1=bf, SFO1=bf + o1 / 1e6,
                    O1=o1, SW_h=sw, DECIM=1, DSPFVS=0, GRPDLY=0.0, DTYPA=0, BYTORDA=0, TD=2 * td)
d2 = src_root / "CYR-20260101-powder-A" / "11"
d2.parent.mkdir()
ng.bruker.write(str(d2), dic, fid, overwrite=True)

logs = []
src = LocalSource(str(src_root)); db = F.open_state(data)
assert F.poll(src, db, data, 2, log=logs.append) == [], "fetched on first sight"
(d2 / "fid").touch()                       # dataset 2 is still being written
time.sleep(1.1); (d2 / "fid").write_bytes((d2 / "fid").read_bytes())
got = F.poll(src, db, data, 2, log=logs.append)
assert got == ["CYR-20260102-example-1-42h/10"], got
got = F.poll(src, db, data, 2, log=logs.append)
assert got == ["CYR-20260101-powder-A/11"], got
assert F.poll(src, db, data, 2, log=logs.append) == [], "fetched twice"
db.close()

api._process_pending({"data_dir": data}, logs.append)
cfg = {"data_dir": data, "source": {"type": "local", "root": str(src_root)}, "watch": {"settle_seconds": 0}}
r = api.sync(cfg); assert r["ok"] and r["new"] == [] and r["pending"] == [], r
(src_root / "CYR-20270101-new-1" / "1").mkdir(parents=True)
for f in ("acqus", "fid"): shutil.copy(d2 / f, src_root / "CYR-20270101-new-1" / "1" / f)
r = api.sync(cfg); assert [d["path"] for d in r["new"]] == ["CYR-20270101-new-1/1"], r
assert r["new"][0]["nucleus"] == "31P" and len(r["new"][0]["peaks"]) >= 2, r["new"][0]
ls = api.list_datasets(cfg, id="CYR-20260102"); assert ls["count"] == 1, ls
assert api.list_datasets(cfg, nucleus="31p")["count"] == 2
assert not api.get_dataset(cfg, "nope")["ok"] and api.file_path(cfg, "../..", "meta.json") is None
shutil.rmtree(src_root / "CYR-20270101-new-1")
m1 = json.loads((data / "processed/CYR-20260102-example-1-42h/10/meta.json").read_text())
assert m1["processing"].startswith("spectrometer"), m1
assert m1["reaction_ids"] == ["CYR-20260102-example-1-42h"], m1["reaction_ids"]
m2 = json.loads((data / "processed/CYR-20260101-powder-A/11/meta.json").read_text())
peaks = np.loadtxt(data / "processed/CYR-20260101-powder-A/11/peaks.csv", delimiter=",", skiprows=1, ndmin=2)
top = peaks[np.argsort(-peaks[:, 1])][:2]
print("synthetic 31P peaks found (ppm, relative):", [(round(p, 2), round(r, 2)) for p, _, r in top])
assert abs(top[0, 0] - 30.0) < 0.05 and abs(top[1, 0] - 22.5) < 0.05, top
assert 0.45 < top[1, 2] < 0.75, top
assert m2["nucleus"] == "31P" and m2["processing"].startswith("nmr-fetcher")
# the source must be untouched apart from what this test wrote itself
assert sorted(p.name for p in src_root.iterdir()) == ["CYR-20260101-powder-A", "CYR-20260102-example-1-42h"]
print("\n".join(logs)); print("all checks passed")
