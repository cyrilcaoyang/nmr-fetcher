# nmr-fetcher

Pull-only watcher for NMR data. It looks at a spectrometer's SFTP folder, copies each
dataset once it has stopped changing, and processes 1D spectra with nmrglue.

It never writes, renames or deletes anything on the server.

## Everyday use

    nmr-fetcher sync                  look for new data, fetch and process what is finished
    nmr-fetcher list --nucleus 31P    what is here (also --id, --q, --since)
    nmr-fetcher show <path>           one spectrum with peaks and file paths

Add `--json` for machine-readable output. `nmr-fetcher guide` prints the guide for AI agents
(`src/nmrfetcher/AGENT_GUIDE.md`); an agent needs only that guide.

The same three calls exist over HTTP with `nmr-fetcher serve` (127.0.0.1:8477 only, bearer
token in `~/.config/nmr-fetcher/api_token`, created on first start): `POST /v1/sync`,
`GET /v1/datasets`, `GET /v1/dataset?path=`, `GET /v1/file?path=&name=`,
`GET /v1/instructions`.

## Set up

1. `uv venv --python 3.12 .venv && uv pip install -e .`
2. Copy `config.example.toml` to `~/.config/nmr-fetcher/config.toml` and fill it in.
3. Connect once by hand (`sftp user@host`) so the server's host key is in `~/.ssh/known_hosts`.
4. `.venv/bin/nmr-fetcher check` lists the top folder; nothing is copied.
5. `.venv/bin/nmr-fetcher sync` looks twice, a short wait apart, and copies what did not
   change in between. (`run` is a single look, meant for a scheduler.)

To run it on a schedule, add a cron line (check the facility's rules on polling first):

    */10 * * * * /home/<you>/Projects/nmr-fetcher/.venv/bin/nmr-fetcher run --quiet >> ~/.local/state/nmr-fetcher.log 2>&1

## What you get

    <data_dir>/raw/<path on server>/         exact copy, plus _nmrfetcher_manifest.json
    <data_dir>/processed/<path on server>/   spectrum.csv, peaks.csv, spectrum.png, meta.json
    <data_dir>/state.sqlite                  what was seen, fetched and processed

`nmr-fetcher status` lists every dataset and its state. If a dataset changes on the server
after it was copied, it is copied again and the old copy is kept as `*.superseded-<time>`.

## Processing

- Bruker with a spectrum saved by the spectrometer (`pdata/1/1r`): that spectrum is used.
- Bruker with only an FID: line broadening, zero fill, FT, automatic phase. Shifts come
  from the spectrometer frequency only and are not referenced to a solvent peak.
- Varian/Agilent 1D: same own processing.
- JEOL `.jdf` and all 2D data: copied, not processed.

`meta.json` says which path was taken, and lists reaction IDs found in the sample name or
title (pattern `CYR-YYYYMMDD-series-number`).

## Tested and not tested

`.venv/bin/python tests/test_end_to_end.py <empty folder>` checks, on a local folder, that
a dataset still being written is not copied, that finished ones are copied once, and that
a synthetic 31P FID gives lines at the right shifts.

Checked on real data (24 Dec 2026, a university NMR facility server, four Bruker datasets, 1H and 31P):
the SFTP connection, fetching, and the own FID processing against the spectrometer's
spectrum. Peak positions agreed to 0.01 ppm and relative heights within a few percent, so
the ppm axis direction of the own processing is right for Bruker data.

The HTTP endpoints were exercised once by hand (token check, wrong method, path traversal).

Not tested yet: Varian and JEOL files on real data, 2D data (copied only), the rclone
mirror, and running on a schedule. A full walk of a large archive is slow over SFTP
(about 3.5 minutes for 800 datasets), so use `include` patterns for routine polling.

## Running the HTTP API as a service

A user service file (`~/.config/systemd/user/nmr-fetcher.service`) runs `nmr-fetcher serve`:

    systemctl --user status nmr-fetcher     # is it running
    systemctl --user restart nmr-fetcher    # after changing code or config
    systemctl --user disable --now nmr-fetcher   # turn it off

Without `loginctl enable-linger <user>` the service only runs while that user has a login
session on the machine and does not start at boot.
