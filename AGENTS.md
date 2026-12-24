# For agents

**Using the tool** (getting NMR spectra): read `src/nmrfetcher/AGENT_GUIDE.md`, or run
`~/Projects/nmr-fetcher/.venv/bin/nmr-fetcher guide`. Three calls: `sync`, `list`, `show`.
You do not need anything else in this repository for that.

**Changing the tool:** code is in `src/nmrfetcher/` (`sources.py` read-only access,
`fetch.py` what counts as finished, `process.py` spectra, `api.py` the three calls,
`server.py` HTTP, `cli.py`). Run `.venv/bin/python tests/test_end_to_end.py <empty folder>`
before saying a change works. The tool must stay read-only towards the spectrometer server.
Never read, print or commit `~/.config/nmr-fetcher/password` or `api_token`.
