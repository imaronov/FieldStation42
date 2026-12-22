"""Cross-process ownership of periodic schedule maintenance for one database."""

import os
from pathlib import Path


class ScheduleMaintenanceLock:
    """A nonblocking OS lock, released normally or when its owner exits."""

    def __init__(self, db_path):
        # Keep separate from per-station build locks, including station names
        # which happen to resemble the maintenance lock name.
        database = Path(db_path).resolve()
        self.path = database.with_name(database.name + ".maintenance.lock")
        self._fd = None

    def acquire(self):
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def close(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
