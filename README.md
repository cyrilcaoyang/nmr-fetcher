# nmr-fetcher

Pull-only watcher for NMR data. It looks at a spectrometer's SFTP folder, copies each
dataset once it has stopped changing, and processes 1D spectra with nmrglue.

It never writes, renames or deletes anything on the server. Linux and macOS only.

## Everyday use

    nmr-fetcher sync                  look for new data, fetch and process what is finished
    nmr-fetcher list --nucleus 31P    what is here (also --id, --q, --since)
    nmr-fetcher show <path>           one spectrum with peaks and file paths

Add `--json` for machine-readable output. `nmr-fetcher guide` prints the guide for AI agents
(`src/nmrfetcher/AGENT_GUIDE.md`); an agent needs only that guide.

Every command explains its options and output with `--help`.

## Set up

1. `uv venv --python 3.12 .venv && uv pip install -e .`
2. Copy `config.example.toml` to `~/.config/nmr-fetcher/config.toml` and fill it in.
3. Connect once by hand (`sftp user@host`) so the server's host key is in `~/.ssh/known_hosts`.
4. `.venv/bin/nmr-fetcher check` lists the top folder; nothing is copied.
5. `.venv/bin/nmr-fetcher sync` looks twice, a short wait apart, and copies what did not
   change in between. (`run` is a single look, meant for a scheduler.)

To run it on a schedule, add a cron line (check the facility's rules on polling first):

    */10 * * * * /home/<you>/Projects/nmr-fetcher/.venv/bin/nmr-fetcher run --quiet >> /home/<you>/nmr-fetcher.log 2>&1

## What you get

    <data_dir>/raw/<path on server>/         exact copy; a manifest sits beside it as <name>.nmrfetcher.json
    <data_dir>/processed/<path on server>/   spectrum.csv, peaks.csv, spectrum.png, meta.json
    <data_dir>/state.sqlite                  what was seen, fetched and processed

`nmr-fetcher status` lists every dataset and its state. If a dataset changes on the server
after it was copied, it is copied again and the old copy and its results are kept as
`*.superseded-<time>`.

"Finished" is a heuristic: a dataset is copied once its file list (names, sizes, times) was
the same on two looks and its data file is not empty. After copying, sizes are checked and
the server is listed again; a dataset that changed meanwhile is discarded and waits. An
acquisition that pauses for longer than the wait between looks can still be taken early; it
is fetched again when it changes.

Names coming from the server are treated as untrusted: symlinks, special files and names
that are not a plain path component are skipped. One data folder belongs to one source.

## Processing

- Bruker with a spectrum saved by the spectrometer (`pdata/1/1r`): that spectrum is used.
- Bruker with only an FID: line broadening, zero fill, FT, automatic phase, constant offset
  removed (no baseline correction). Shifts come from the spectrometer frequency only and
  are not referenced to a solvent peak.
- Varian/Agilent 1D: same own processing, **not yet checked against real data**; results
  carry a warning.
- JEOL `.jdf` and all 2D data: copied, not processed.

`meta.json` says which path was taken, and lists sample IDs found in the dataset name or
title. Two rules find them: a built-in pattern for names like `ABC-20260102-series-1`
(two to four capital letters, a date, then parts joined by dashes), and your own rule in
the config, `[names] id_regex` with optional `id_prefix`, tried on each folder name of the
dataset from the innermost outwards.

## Tested and not tested

`.venv/bin/python tests/test_end_to_end.py <empty folder>` uses synthetic Bruker FIDs on a
local folder and checks: unfinished and empty datasets are not copied; finished ones are
copied once, as exact copies; line positions come back to within a fraction of a point;
a changed dataset gives new results and keeps the old copy; a 1D dataset replaced by 2D
reports no stale peaks; a vanished dataset stops waiting; symlinks and odd names are
skipped; a short copy is reported and not kept; a deleted local copy is fetched again;
setups that would write into the source or mix two sources are refused; and the command
line's JSON errors and exit codes.

Checked on real data (24 Dec 2026, a university NMR facility server, four Bruker datasets, 1H and 31P):
the SFTP connection, fetching, and the own FID processing against the spectrometer's
spectrum. Peak positions agreed to 0.01 ppm and relative heights within a few percent, so
the ppm axis direction of the own processing is right for Bruker data.

Not tested yet: Varian and JEOL files on real data, 2D data (copied only), Bruker FIDs
with a digital filter in the synthetic test (covered only by the four real datasets), the
rclone mirror, running on a schedule, and two programs reading while a sync writes. A full walk of a large archive is slow over SFTP
(about 3.5 minutes for 800 datasets), so use `include` patterns for routine polling.
