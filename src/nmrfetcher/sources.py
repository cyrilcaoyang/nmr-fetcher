"""Read-only views of where the spectrometer data lives.

Both sources expose the same calls (listdir, download). Neither has any call that
writes, renames or deletes on the source side. Names that come from the source are
checked before they are used: anything that is not a plain single path component, and
every symlink or special file, is skipped and remembered in `skipped`.
"""
from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class ConfigError(Exception):
    """Something about the setup is wrong; the message is for the person."""


@dataclass(frozen=True)
class Entry:
    path: str      # posix path relative to the source root
    size: int
    mtime: int     # seconds (SFTP) or nanoseconds (local); only ever compared for equality
    is_dir: bool


def safe_name(name: str) -> bool:
    """True if `name` is one ordinary path component."""
    if name in ("", ".", "..") or "/" in name or "\\" in name:
        return False
    return not any(ord(c) < 32 or ord(c) == 127 for c in name)


def _join(rel: str, name: str) -> str:
    return str(PurePosixPath(rel) / name) if rel else name


class LocalSource:
    """A folder on this machine (a mount, or a test fixture)."""

    def __init__(self, root: str):
        self.root = Path(root).expanduser()
        self.skipped: list[str] = []

    def identity(self) -> str:
        return f"local:{self.root.resolve()}"

    def listdir(self, rel: str) -> list[Entry]:
        out = []
        with os.scandir(self.root / rel) as it:
            for e in sorted(it, key=lambda e: e.name):
                if not safe_name(e.name) or e.is_symlink():
                    self.skipped.append(_join(rel, repr(e.name)))
                    continue
                st = e.stat(follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    out.append(Entry(_join(rel, e.name), 0, st.st_mtime_ns, True))
                elif stat.S_ISREG(st.st_mode):
                    out.append(Entry(_join(rel, e.name), st.st_size, st.st_mtime_ns, False))
                else:
                    self.skipped.append(_join(rel, repr(e.name)))
        return out

    def download(self, rel: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.root / rel, dest, follow_symlinks=False)

    def close(self) -> None:
        pass


def read_secret(path: str) -> str:
    """Read a one-line secret from a private regular file owned by the current user."""
    p = Path(path).expanduser()
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise ConfigError(f"Password file {p} does not exist. Write it yourself (one line, chmod 600).")
    except OSError as exc:
        raise ConfigError(f"Password file {p} cannot be opened (a symlink is not accepted): {exc}")
    with os.fdopen(fd, "r") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"{p} is not a regular file")
        if st.st_uid != os.getuid():
            raise ConfigError(f"{p} must be owned by you")
        if st.st_mode & 0o077:
            raise ConfigError(f"{p} must be readable by you only (chmod 600)")
        return f.read().rstrip("\r\n")


class SftpSource:
    """SFTP, pull-only. The host key must already be in known_hosts."""

    def __init__(self, host: str, user: str, root: str, port: int = 22,
                 key_file: str | None = None, password_file: str | None = None,
                 known_hosts: str | None = None):
        import paramiko

        self.root = PurePosixPath(root)
        self.skipped: list[str] = []
        self._id = f"sftp://{user}@{host}:{port}{self.root}"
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
            kwargs["password"] = read_secret(password_file)
            kwargs["allow_agent"] = False
            kwargs["look_for_keys"] = False
        client.connect(**kwargs)
        self._client = client
        try:
            self._sftp = client.open_sftp()
            self._sftp.get_channel().settimeout(120)    # a stalled server must not hang a sync
        except Exception:
            client.close()
            raise

    def identity(self) -> str:
        return self._id

    def listdir(self, rel: str) -> list[Entry]:
        out = []
        base = str(self.root / rel) if rel else str(self.root)
        for a in sorted(self._sftp.listdir_attr(base), key=lambda a: a.filename):
            mode = a.st_mode or 0
            if not safe_name(a.filename) or stat.S_ISLNK(mode):
                self.skipped.append(_join(rel, repr(a.filename)))
            elif stat.S_ISDIR(mode):
                out.append(Entry(_join(rel, a.filename), 0, int(a.st_mtime or 0), True))
            elif stat.S_ISREG(mode):
                out.append(Entry(_join(rel, a.filename), a.st_size or 0, int(a.st_mtime or 0), False))
            else:
                self.skipped.append(_join(rel, repr(a.filename)))
        return out

    def download(self, rel: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._sftp.get(str(self.root / rel), str(dest))

    def close(self) -> None:
        try:
            self._sftp.close()
        finally:
            self._client.close()


def open_source(cfg: dict):
    kind = cfg.get("type", "sftp")
    try:
        if kind == "local":
            return LocalSource(cfg["root"])
        if kind == "sftp":
            return SftpSource(cfg["host"], cfg["user"], cfg["root"], cfg.get("port", 22),
                              cfg.get("key_file"), cfg.get("password_file"),
                              cfg.get("known_hosts"))
    except KeyError as exc:
        raise ConfigError(f"[source] in the config is missing {exc}")
    raise ConfigError(f"unknown source type {kind!r}")
