"""Persistent playback durations for unchanged media files."""

from contextlib import ExitStack, closing, contextmanager
import logging
from pathlib import Path
import sqlite3
import threading


CACHE_PATH = Path("runtime/myflix_duration_cache.db")
_locks = tuple(threading.Lock() for _ in range(32))
_logger = logging.getLogger("MYFLIX_DURATION_CACHE")
_upsert_duration = """
    INSERT INTO duration_cache (path, modified_ns, size, seconds) VALUES (?, ?, ?, ?)
    ON CONFLICT(path) DO UPDATE SET modified_ns = excluded.modified_ns,
        size = excluded.size, seconds = excluded.seconds
"""


@contextmanager
def _connect():
    with closing(sqlite3.connect(CACHE_PATH)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS duration_cache (
                path TEXT PRIMARY KEY,
                modified_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                seconds REAL NOT NULL
            )
        """)
        yield connection


def cached_durations():
    if not CACHE_PATH.is_file():
        return {}
    try:
        with _connect() as connection:
            return {path: (modified, size, seconds) for path, modified, size, seconds in connection.execute(
                "SELECT path, modified_ns, size, seconds FROM duration_cache"
            )}
    except sqlite3.Error:
        _logger.exception("Could not read saved media durations")
        return {}


def indexed_durations(db_path):
    """Read previously measured durations from the station's file index."""
    if not db_path or not Path(db_path).is_file():
        return {}
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            return {path: (modified, size, seconds) for path, modified, size, seconds in connection.execute(
                "SELECT path, last_mod, size, duration FROM file_meta WHERE duration > 0 AND size > 0"
            )}
    except sqlite3.Error:
        _logger.debug("Could not read the station file index for durations", exc_info=True)
        return {}


def store_durations(records):
    if not records:
        return
    try:
        with _connect() as connection:
            connection.executemany(_upsert_duration, records)
    except sqlite3.Error:
        _logger.exception("Could not save media durations")


def get_duration(path, modified_ns, size, probe):
    with _locks[hash(path) % len(_locks)]:
        try:
            with _connect() as connection:
                record = connection.execute(
                    "SELECT seconds FROM duration_cache WHERE path = ? AND modified_ns = ? AND size = ?",
                    (path, modified_ns, size),
                ).fetchone()
            if record is not None:
                return record[0]
        except sqlite3.Error:
            _logger.exception("Could not read saved duration for %s", path)

        seconds = probe(path)
        if seconds is None:
            return None
        store_durations([(path, modified_ns, size, seconds)])
        return seconds


def clear_duration_cache():
    with ExitStack() as stack:
        for lock in _locks:
            stack.enter_context(lock)
        CACHE_PATH.unlink(missing_ok=True)
