"""Read-only views of where the spectrometer data lives.

Both sources expose the same three calls (walk, download). Neither has any
call that writes, renames or deletes on the remote side.
"""
from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


@dataclass(frozen=True)
class Entry:
    path: str      # posix path relative to the source root
    size: int
    mtime: int
    is_dir: bool


class LocalSource:
    """A folder on this machine (a mount, or a test fixture)."""

    def __init__(self, root: str):
        self.root = Path(root).expanduser()

    def listdir(self, rel: str) -> list[Entry]:
        out = []
        for p in sorted((self.root / rel).iterdir()):
            st = p.stat()
            out.append(Entry(str(PurePosixPath(rel) / p.name) if rel else p.name,
                             st.st_size, int(st.st_mtime), p.is_dir()))
        return out

    def download(self, rel: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.root / rel, dest)

    def close(self) -> None:
        pass


class SftpSource:
    """SFTP, pull-only. The host key must already be in known_hosts."""

    def __init__(self, host: str, user: str, root: str, port: int = 22,
                 key_file: str | None = None, password_file: str | None = None,
                 known_hosts: str | None = None):
        import paramiko

        self.root = PurePosixPath(root)
        client = paramiko.SSHClient()
        client.load_system_host_keys()
        if known_hosts:
            client.load_host_keys(os.path.expanduser(known_hosts))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        kwargs: dict = dict(hostname=host, port=port, username=user, timeout=30,
                            allow_agent=True, look_for_keys=True)
        if key_file:
            kwargs["key_filename"] = os.path.expanduser(key_file)
        if password_file:
            pf = Path(password_file).expanduser()
            if not pf.exists():
                raise SystemExit(f"Password file {pf} does not exist. Write it yourself (one line, chmod 600).")
            if pf.stat().st_mode & 0o077:
                raise PermissionError(f"{pf} must be readable by you only (chmod 600)")
            kwargs["password"] = pf.read_text().strip()
            kwargs["allow_agent"] = False
            kwargs["look_for_keys"] = False
        client.connect(**kwargs)
        self._client = client
        self._sftp = client.open_sftp()

    def listdir(self, rel: str) -> list[Entry]:
        out = []
        base = str(self.root / rel) if rel else str(self.root)
        for a in sorted(self._sftp.listdir_attr(base), key=lambda a: a.filename):
            if a.filename in (".", ".."):
                continue
            out.append(Entry(str(PurePosixPath(rel) / a.filename) if rel else a.filename,
                             a.st_size or 0, int(a.st_mtime or 0),
                             stat.S_ISDIR(a.st_mode or 0)))
        return out

    def download(self, rel: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._sftp.get(str(self.root / rel), str(dest))

    def close(self) -> None:
        self._sftp.close()
        self._client.close()


def open_source(cfg: dict):
    kind = cfg.get("type", "sftp")
    if kind == "local":
        return LocalSource(cfg["root"])
    if kind == "sftp":
        return SftpSource(cfg["host"], cfg["user"], cfg["root"], cfg.get("port", 22),
                          cfg.get("key_file"), cfg.get("password_file"),
                          cfg.get("known_hosts"))
    raise ValueError(f"unknown source type {kind!r}")
