"""Small HTTP API on this machine only (127.0.0.1), with a bearer token.

  GET  /v1/health
  GET  /v1/instructions                 how an agent should use this (no token needed)
  POST /v1/sync                         look for new data, fetch and process it
  GET  /v1/datasets?id=&nucleus=&q=&since=&limit=
  GET  /v1/dataset?path=<path>          one dataset with peaks
  GET  /v1/file?path=<path>&name=spectrum.png|spectrum.csv|peaks.csv|meta.json
"""
from __future__ import annotations

import hmac
import json
import mimetypes
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import api

INSTRUCTIONS = Path(__file__).with_name("AGENT_GUIDE.md")


def token_path(cfg) -> Path:
    return Path(cfg.get("api", {}).get("token_file", "~/.config/nmr-fetcher/api_token")).expanduser()


def ensure_token(cfg) -> str:
    p = token_path(cfg)
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch(mode=0o600)
        p.write_text(secrets.token_urlsafe(32) + "\n")
    return p.read_text().strip()


def make_handler(cfg, token: str):
    class H(BaseHTTPRequestHandler):
        server_version = "nmr-fetcher"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body, indent=1).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authed(self):
            got = self.headers.get("Authorization", "")
            return hmac.compare_digest(got, f"Bearer {token}")

        def _route(self, method):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/v1/health":
                return self._send(200, {"ok": True, "service": "nmr-fetcher"})
            if u.path in ("/v1/instructions", "/"):
                return self._send(200, INSTRUCTIONS.read_bytes(), "text/markdown; charset=utf-8")
            if not self._authed():
                return self._send(401, {"ok": False, "message": "missing or wrong bearer token; "
                                        "see /v1/instructions"})
            if u.path == "/v1/sync":
                if method != "POST":
                    return self._send(405, {"ok": False, "message": "use POST"})
                r = api.sync(cfg)
                return self._send(200 if r["ok"] else (409 if r.get("busy") else 502), r)
            if method != "GET":
                return self._send(405, {"ok": False, "message": "use GET"})
            if u.path == "/v1/datasets":
                return self._send(200, api.list_datasets(
                    cfg, q.get("id"), q.get("nucleus"), q.get("q"), q.get("since"),
                    int(q.get("limit", 50))))
            if u.path == "/v1/dataset":
                r = api.get_dataset(cfg, q.get("path", ""))
                return self._send(200 if r["ok"] else 404, r)
            if u.path == "/v1/file":
                p = api.file_path(cfg, q.get("path", ""), q.get("name", ""))
                if p is None:
                    return self._send(404, {"ok": False, "message": "no such file"})
                return self._send(200, p.read_bytes(),
                                  mimetypes.guess_type(p.name)[0] or "application/octet-stream")
            return self._send(404, {"ok": False, "message": "unknown endpoint; see /v1/instructions"})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

    return H


def serve(cfg):
    a = cfg.get("api", {})
    host, port = a.get("host", "127.0.0.1"), int(a.get("port", 8477))
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("api.host must be a loopback address; this API is for this machine only")
    token = ensure_token(cfg)
    httpd = ThreadingHTTPServer((host, port), make_handler(cfg, token))
    print(f"nmr-fetcher API on http://{host}:{port}  (token in {token_path(cfg)})", flush=True)
    httpd.serve_forever()
