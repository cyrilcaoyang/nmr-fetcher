"""Turn one fetched 1D dataset into a spectrum, a peak list, a plot and a meta file.

Bruker: if the spectrometer saved its own processed spectrum (pdata/1/1r) that
is used, because its phasing and referencing were set at the instrument. If
not, the FID is processed here (line broadening, zero fill, FT, automatic
phase, flat baseline). Which path was taken is written to meta.json.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np

LB_HZ = {"1H": 0.3, "19F": 1.0, "31P": 2.0, "13C": 1.0, "11B": 5.0}
ID_RE = re.compile(r"[A-Z]{2,4}R?-\d{8}-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


def _clean(v):
    if isinstance(v, (np.floating, np.integer)):
        return v.item()
    return v


def _bruker(path: Path):
    import nmrglue as ng

    pdata = path / "pdata" / "1"
    title = (pdata / "title").read_text(errors="replace").strip() if (pdata / "title").exists() else ""
    if (path / "ser").exists() and not (path / "fid").exists():
        return None, None, {"title": title, "skipped": "nD dataset (ser); only 1D is processed"}
    dic, fid = ng.bruker.read(str(path))
    a = dic["acqus"]
    nuc = str(a.get("NUC1", "")).strip("<>")
    meta = {"vendor": "bruker", "title": title, "nucleus": nuc,
            "solvent": str(a.get("SOLVENT", "")).strip("<>"),
            "pulse_program": str(a.get("PULPROG", "")).strip("<>"),
            "scans": _clean(a.get("NS")), "sfo1_mhz": _clean(a.get("SFO1")),
            "sw_hz": _clean(a.get("SW_h")), "temperature_k": _clean(a.get("TE")),
            "acquired_unix": _clean(a.get("DATE"))}
    if (pdata / "1r").exists():
        pdic, data = ng.bruker.read_pdata(str(pdata))
        p = pdic["procs"]
        n = data.shape[-1]
        left = float(p["OFFSET"])
        ppm = left - np.arange(n) * (float(p["SW_p"]) / float(p["SF"])) / n
        meta["processing"] = "spectrometer (pdata/1/1r)"
        return ppm, np.asarray(data, float), meta
    if float(a.get("GRPDLY", 0) or 0) > 0 or float(a.get("DECIM", 0) or 0) > 1:
        fid = ng.bruker.remove_digital_filter(dic, fid)   # else: no digital filter was used
    sw, sfo1, bf1, o1 = float(a["SW_h"]), float(a["SFO1"]), float(a["BF1"]), float(a["O1"])
    lb = LB_HZ.get(nuc, 1.0)
    fid = ng.proc_base.em(fid, lb=lb / sw)
    fid = ng.proc_base.zf_size(fid, 2 ** int(np.ceil(np.log2(fid.shape[-1])) + 1))
    spec = ng.proc_base.fft(fid)
    spec = ng.proc_autophase.autops(spec, "acme", disp=False)
    data = ng.proc_base.rev(ng.proc_base.di(spec))   # highest frequency first
    n = data.shape[-1]
    ppm = (o1 + sw / 2 - np.arange(n) * sw / n) / bf1
    meta["processing"] = f"nmr-fetcher (em {lb} Hz, zero fill x2, FT, automatic phase)"
    meta["referencing"] = "from spectrometer frequency only, not to a solvent or standard peak"
    return ppm, data, meta


def _varian(path: Path):
    import nmrglue as ng

    dic, fid = ng.varian.read(str(path))
    if fid.ndim != 1:
        return None, None, {"skipped": "nD dataset; only 1D is processed"}
    pp = dic["procpar"]
    val = lambda k, d=None: pp[k]["values"][0] if k in pp else d
    sw, sfrq = float(val("sw")), float(val("sfrq"))
    nuc = str(val("tn", ""))
    nuc = re.sub(r"^([A-Za-z]+)(\d+)$", r"\2\1", nuc)
    lb = LB_HZ.get(nuc, 1.0)
    fid = ng.proc_base.em(fid, lb=lb / sw)
    fid = ng.proc_base.zf_size(fid, 2 ** int(np.ceil(np.log2(fid.shape[-1])) + 1))
    spec = ng.proc_base.fft(fid)
    spec = ng.proc_autophase.autops(spec, "acme", disp=False)
    data = ng.proc_base.di(spec)
    n = data.shape[-1]
    rfl, rfp = float(val("rfl", sw / 2)), float(val("rfp", 0.0))
    ppm = ((sw - rfl + rfp) - np.arange(n) * sw / n) / sfrq
    meta = {"vendor": "varian", "title": str(val("samplename", "")), "nucleus": nuc,
            "solvent": str(val("solvent", "")), "pulse_program": str(val("seqfil", "")),
            "scans": _clean(val("ct")), "sfo1_mhz": sfrq, "sw_hz": sw,
            "processing": f"nmr-fetcher (em {lb} Hz, zero fill x2, FT, automatic phase)"}
    return ppm, data, meta


def _peaks(ppm, y):
    from scipy.signal import find_peaks

    edge = max(len(y) // 20, 10)
    base = np.median(y)
    noise = 1.4826 * np.median(np.abs(y[:edge] - np.median(y[:edge])))
    noise = noise or (np.std(y[:edge]) or 1.0)
    idx, _ = find_peaks(y - base, height=max(8 * noise, 0.01 * (y.max() - base)),
                        prominence=5 * noise)
    return [(float(ppm[i]), float(y[i] - base)) for i in idx], float(noise), float(base)


def process_dataset(local: Path, vendor: str, out_dir: Path, source_path: str,
                    id_regex: str | None = None, id_prefix: str = "") -> dict:
    """Process one dataset folder. Returns the meta dict (also written to disk)."""
    if vendor == "bruker":
        ppm, y, meta = _bruker(local)
    elif vendor == "varian":
        ppm, y, meta = _varian(local)
    else:
        ppm, y, meta = None, None, {"skipped": f"{vendor} files are fetched but not processed yet"}
    meta["source_path"] = source_path
    meta["local_raw"] = str(local)
    ids = ID_RE.findall(source_path + " " + str(meta.get("title", "")))
    if id_regex:   # site rule: pull the sample part out of the folder name
        m = re.search(id_regex, source_path.rsplit("/", 1)[-1])
        if m:
            ids.append(id_prefix + (m.groupdict().get("id") or m.group(1)))
    meta["reaction_ids"] = sorted(set(ids))
    out_dir.mkdir(parents=True, exist_ok=True)
    if y is not None:
        y = y - np.median(y)
        peaks, noise, _ = _peaks(ppm, y)
        meta["noise"] = noise
        meta["n_points"] = int(len(y))
        meta["ppm_range"] = [float(ppm.max()), float(ppm.min())]
        meta["n_peaks"] = len(peaks)
        np.savetxt(out_dir / "spectrum.csv", np.column_stack([ppm, y]), delimiter=",",
                   header="ppm,intensity", comments="", fmt="%.6g")
        with open(out_dir / "peaks.csv", "w") as f:
            f.write("ppm,height,relative\n")
            top = max((h for _, h in peaks), default=1.0)
            for p, h in peaks:
                f.write(f"{p:.4f},{h:.6g},{h / top:.4f}\n")
        _plot(ppm, y, peaks, meta, out_dir / "spectrum.png")
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=1, default=str))
    return meta


def _plot(ppm, y, peaks, meta, png: Path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(11, 4.2), dpi=140)
    ax.plot(ppm, y, lw=0.7, color="#1f3b6f")
    if peaks:
        lo, hi = min(p for p, _ in peaks), max(p for p, _ in peaks)
        pad = max(0.08 * (hi - lo), 0.5)
        ax.set_xlim(hi + pad, lo - pad)
        top = max(h for _, h in peaks)
        ax.set_ylim(-0.05 * top, 1.18 * top)
        for p, h in sorted(peaks, key=lambda t: -t[1])[:25]:
            ax.annotate(f"{p:.2f}", (p, h), xytext=(0, 3), textcoords="offset points",
                        ha="center", va="bottom", fontsize=6, rotation=90)
    else:
        ax.set_xlim(ppm.max(), ppm.min())
    ax.set_xlabel(f"{meta.get('nucleus', '')} chemical shift (ppm)")
    ax.set_yticks([])
    for s in ("left", "right", "top"):
        ax.spines[s].set_visible(False)
    name = meta["source_path"]
    ax.set_title(f"{name}   {meta.get('solvent', '')}   {meta.get('pulse_program', '')}\n"
                 f"processing: {meta.get('processing', '')}", fontsize=8, loc="left")
    fig.tight_layout()
    fig.savefig(png)
    plt.close(fig)
