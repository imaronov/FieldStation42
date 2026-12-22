"""Private endpoint discovery and single-instance ownership for Live TV."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import tempfile

from . import API_VERSION, LOOPBACK_HOST


DEFAULT_RUNTIME = Path("runtime/live_tv")
ENDPOINT_NAME = "endpoint.json"
MAX_ENDPOINT_BYTES = 4096
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_TOKEN = re.compile(r"[0-9a-f]{64}\Z")


class DiscoveryError(RuntimeError):
    """Discovery is unavailable, untrusted, or incompatible."""


def _private_directory(path):
    # The runtime directory itself must not be a symlink or writable by others.
    # Deployment also must protect its parent and project directory.
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.is_symlink():
        raise DiscoveryError("Live TV runtime path must be a private directory.")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise DiscoveryError("Live TV runtime directory must be owner-only (0700).")


@dataclass(frozen=True)
class Endpoint:
    api_version: int
    instance_id: str
    port: int
    token: str = field(repr=False)

    @classmethod
    def new(cls, port):
        return cls(API_VERSION, secrets.token_hex(16), port, secrets.token_hex(32))

    @property
    def base_url(self):
        return f"http://{LOOPBACK_HOST}:{self.port}"

    def as_record(self):
        return {"api_version": self.api_version, "instance_id": self.instance_id,
                "port": self.port, "token": self.token}

    @classmethod
    def from_record(cls, data):
        if not isinstance(data, dict) or set(data) != {"api_version", "instance_id", "port", "token"}:
            raise DiscoveryError("Invalid Live TV endpoint record.")
        version, instance, port, token = (data[k] for k in ("api_version", "instance_id", "port", "token"))
        if type(version) is not int or version != API_VERSION:
            raise DiscoveryError("Incompatible Live TV API version.")
        if (type(port) is not int or not 1 <= port <= 65535 or
                not isinstance(instance, str) or not _OPAQUE.fullmatch(instance) or
                not isinstance(token, str) or not _TOKEN.fullmatch(token)):
            raise DiscoveryError("Invalid Live TV endpoint record.")
        return cls(version, instance, port, token)


def read_endpoint(runtime_dir=DEFAULT_RUNTIME):
    """Read bounded, validated discovery; never trust a supplied upstream host."""
    path = Path(runtime_dir) / ENDPOINT_NAME
    fd = None
    try:
        directory = path.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or path.parent.is_symlink():
            raise DiscoveryError("Untrusted Live TV runtime directory.")
        if os.name == "posix" and (directory.st_uid != os.getuid() or directory.st_mode & 0o077):
            raise DiscoveryError("Untrusted Live TV runtime directory.")
        if path.is_symlink():
            raise DiscoveryError("Untrusted Live TV endpoint file.")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise DiscoveryError("Untrusted Live TV endpoint file.")
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise DiscoveryError("Untrusted Live TV endpoint file.")
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(MAX_ENDPOINT_BYTES + 1)
        if len(raw) > MAX_ENDPOINT_BYTES:
            raise DiscoveryError("Invalid Live TV endpoint record.")
        return Endpoint.from_record(json.loads(raw))
    except (OSError, ValueError):
        # Do not include raw file contents or credentials in exceptions/logs.
        raise DiscoveryError("Live TV endpoint unavailable or invalid.") from None
    finally:
        if fd is not None:
            os.close(fd)


class EndpointOwner:
    """Own a loopback listener, OS lock and atomically published record."""

    def __init__(self, runtime_dir=DEFAULT_RUNTIME):
        self.runtime_dir = Path(runtime_dir)
        self.path = self.runtime_dir / ENDPOINT_NAME
        self._lock_fd = None
        self.listener = None
        self.endpoint = None
        self._published = False

    def __enter__(self):
        _private_directory(self.runtime_dir)
        lock_path = self.runtime_dir / "service.lock"
        if lock_path.is_symlink():
            raise DiscoveryError("Untrusted Live TV service lock.")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise DiscoveryError("Untrusted Live TV service lock.")
            if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise DiscoveryError("Untrusted Live TV service lock.")
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise DiscoveryError("Another Live TV service owns the runtime directory.") from None
        except BaseException:
            os.close(fd)
            raise
        self._lock_fd = fd
        try:
            # Clear stale discovery only after exclusive ownership. Never unlink
            # a competing service's record; do not unlink the lock inode.
            self.path.unlink(missing_ok=True)
            self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.listener.bind((LOOPBACK_HOST, 0))
            self.listener.listen(128)
            self.endpoint = Endpoint.new(self.listener.getsockname()[1])
            return self
        except BaseException:
            self.close()
            raise

    def publish(self):
        if self._lock_fd is None or self.endpoint is None:
            raise DiscoveryError("Live TV endpoint is not owned.")
        fd, name = tempfile.mkstemp(prefix=".endpoint-", dir=self.runtime_dir)
        temp_path = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.endpoint.as_record(), stream)
            os.replace(temp_path, self.path)
            self._published = True
        finally:
            temp_path.unlink(missing_ok=True)

    def unpublish(self):
        if self._published and self._lock_fd is not None:
            self.path.unlink(missing_ok=True)
            self._published = False

    def close(self):
        if self._lock_fd is None:
            return
        try:
            self.unpublish()
        finally:
            try:
                if self.listener is not None:
                    self.listener.close()
                    self.listener = None
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    def __exit__(self, *exc):
        self.close()
