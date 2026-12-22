"""Local physical-player command transport for the standalone web console.

The player owns an ephemeral loopback listener and a private rendezvous file.
No command is persisted for delivery to a future player process.
"""

import hmac
import json
import os
from pathlib import Path
from queue import Full, Queue
import secrets
import socket
import socketserver
import tempfile
import threading


TIMEOUT = 1.0
MAX_MESSAGE = 256 * 1024


class PlayerUnavailable(Exception):
    """The physical player could not acknowledge a command."""


def endpoint_path(channel_socket):
    return Path(str(channel_socket) + ".ipc.json").absolute()


class PlayerCommandClient:
    """Queue-compatible sender; discovers the current player on each request."""

    def __init__(self, channel_socket):
        self.path = endpoint_path(channel_socket)

    def _send(self, command=None):
        try:
            endpoint = json.loads(self.path.read_text(encoding="utf-8"))
            payload = json.dumps({"token": endpoint["token"], "message": command}).encode() + b"\n"
            if len(payload) > MAX_MESSAGE:
                raise PlayerUnavailable("Player command is too large.")
            with socket.create_connection(("127.0.0.1", endpoint["port"]), timeout=TIMEOUT) as conn:
                conn.sendall(payload)
                with conn.makefile("rb") as response:
                    if response.readline(16) != b"ok\n":
                        raise PlayerUnavailable("Player rejected the command or is busy.")
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            raise PlayerUnavailable("Player command queue is not connected.") from exc

    def __bool__(self):
        try:
            self._send()
            return True
        except PlayerUnavailable:
            return False

    def put(self, command):
        self._send(command)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(TIMEOUT)
        try:
            raw = self.rfile.readline(MAX_MESSAGE + 1)
            if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
                return
            request = json.loads(raw)
            token = request.get("token")
            if not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.server.token.encode()):
                return
            message = request["message"]
            if message is not None:
                if not isinstance(message, dict) or not isinstance(message.get("command"), str):
                    return
                self.server.commands.put_nowait(message)
            self.wfile.write(b"ok\n")
        except (OSError, ValueError, AttributeError, KeyError, Full):
            # Invalid or unacknowledged commands never get retried automatically.
            return


class PlayerCommandReceiver:
    """The physical player owns the listener, queue and rendezvous lifecycle."""

    def __init__(self, channel_socket):
        self.path = endpoint_path(channel_socket)
        self.queue = Queue(maxsize=128)
        self._server = None
        self._thread = None
        self._lock_fd = None

    def start(self):
        # An OS lock prevents competing players from publishing the same endpoint.
        # The lock is released even after an abrupt process exit.
        fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise RuntimeError("Another physical player owns the command endpoint.") from None
        self._lock_fd = fd
        try:
            self._server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
            self._server.token = secrets.token_hex(32)
            self._server.commands = self.queue
            self._thread = threading.Thread(target=self._server.serve_forever,
                                            kwargs={"poll_interval": 0.1}, daemon=True)
            self._thread.start()
            # NamedTemporaryFile is owner-only on POSIX; atomic replacement means
            # clients never read a partially written endpoint.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=".player-ipc-", delete=False) as temp:
                temp_path = Path(temp.name)
                try:
                    json.dump({"port": self._server.server_address[1], "token": self._server.token}, temp)
                except BaseException:
                    temp.close()
                    temp_path.unlink(missing_ok=True)
                    raise
            try:
                os.replace(temp_path, self.path)
            finally:
                temp_path.unlink(missing_ok=True)
            if hasattr(os, "register_at_fork"):
                os.register_at_fork(after_in_child=self._after_fork)
        except BaseException:
            self.close()
            raise

    def _after_fork(self):
        # Guide/web helpers may fork after playback starts. They must not keep
        # the listener or ownership lock alive when the physical player dies.
        if self._lock_fd is not None:
            self._server.server_close()
            os.close(self._lock_fd)
            self._lock_fd = None

    def close(self):
        if self._lock_fd is None:
            return
        try:
            self.path.unlink(missing_ok=True)
            if self._server:
                if self._thread and self._thread.is_alive():
                    self._server.shutdown()
                    self._thread.join()
                self._server.server_close()
        finally:
            try:
                # Explicit unlock also releases a POSIX lock inherited by a
                # subsequently forked helper when the owner shuts down normally.
                if os.name == "nt":
                    import msvcrt
                    os.lseek(self._lock_fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._lock_fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None
