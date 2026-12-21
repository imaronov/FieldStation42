"""Shared episode history for the player and web server."""

from contextlib import closing, contextmanager
import sqlite3
import time


@contextmanager
def _connect():
    with closing(sqlite3.connect("runtime/episode_history.db")) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS episode_history (
                station TEXT NOT NULL,
                path TEXT NOT NULL,
                watched INTEGER NOT NULL,
                finished INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                position_seconds REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (station, path)
            )
        """)
        if not _has_position_column(connection):
            connection.execute("BEGIN IMMEDIATE")
            if not _has_position_column(connection):
                connection.execute(
                    "ALTER TABLE episode_history ADD COLUMN position_seconds REAL NOT NULL DEFAULT 0"
                )
        yield connection


def _has_position_column(connection):
    return any(column[1] == "position_seconds" for column in connection.execute("PRAGMA table_info(episode_history)"))


def record_episode(station, path, finished, position_seconds=0):
    with _connect() as connection:
        connection.execute("""
            INSERT INTO episode_history (station, path, watched, finished, updated_at, position_seconds)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(station, path) DO UPDATE SET
                watched = MAX(episode_history.watched, excluded.watched),
                finished = excluded.finished,
                updated_at = excluded.updated_at,
                position_seconds = excluded.position_seconds
        """, (station, path, finished, finished, time.time_ns(), 0 if finished else position_seconds))


def episode_resume_position(station, path):
    with _connect() as connection:
        record = connection.execute("""
            SELECT position_seconds FROM episode_history
            WHERE station = ? AND path = ? AND finished = 0
        """, (station, path)).fetchone()
    return record[0] if record else 0


def episode_history(station):
    with _connect() as connection:
        records = connection.execute("""
            SELECT path, watched, finished, position_seconds FROM episode_history
            WHERE station = ? ORDER BY updated_at DESC
        """, (station,)).fetchall()
    return [
        {"path": path, "watched": bool(watched), "finished": bool(finished), "position_seconds": position}
        for path, watched, finished, position in records
    ]


def clear_episode_history(station, paths):
    with _connect() as connection:
        connection.executemany(
            "DELETE FROM episode_history WHERE station = ? AND path = ?",
            ((station, path) for path in paths),
        )


def reset_playback_progress(station, paths):
    records = [(station, path) for path in paths]
    with _connect() as connection:
        connection.executemany("""
            DELETE FROM episode_history
            WHERE station = ? AND path = ? AND finished = 0 AND watched = 0
        """, records)
        connection.executemany("""
            UPDATE episode_history SET position_seconds = 0, finished = 1
            WHERE station = ? AND path = ? AND finished = 0 AND watched = 1
        """, records)
