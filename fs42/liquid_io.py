import sqlite3
import json
from contextlib import contextmanager
from datetime import datetime
from fs42.catalog_entry import CatalogEntry
from fs42.autobump_agent import AutoBumpAgent
from fs42.station_manager import StationManager
from fs42.liquid_blocks import LiquidBlock, LiquidLoopBlock, LiquidClipBlock, LiquidOffAirBlock, LiquidWebBlock
from fs42.block_plan import BlockPlanEntry
from fs42.catalog_api import CatalogAPI
from fs42.title_parser import TitleParser


class LiquidIO:
    """
    LiquidIO is a class that handles the input and output of liquid data.
    It provides methods to read and write liquid data to a database.
    """

    def __init__(self):
        self.db_path = StationManager().server_conf["db_path"]
        self._init_liquid_table()

    @contextmanager
    def _get_connection(self):
        connection = sqlite3.connect(self.db_path)
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _init_liquid_table(self):
        """
        Creates a database table to hold liquid data.
        """
        with self._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute("""CREATE TABLE IF NOT EXISTS liquid_blocks (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                station TEXT NOT NULL,
                                liquid_type TEXT NOT NULL,
                                start_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                end_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                break_strategy TEXT NOT NULL,
                                title TEXT NOT NULL,
                                sequence_key TEXT,
                                break_info TEXT,
                                content_json TEXT NOT NULL,
                                plan_json TEXT NOT NULL
                            )""")

            # Create indexes for performance
            cursor.execute("""CREATE INDEX IF NOT EXISTS idx_liquid_blocks_station
                            ON liquid_blocks(station)""")
            cursor.execute("""CREATE INDEX IF NOT EXISTS idx_liquid_blocks_station_time
                            ON liquid_blocks(station, start_time, end_time)""")
            # Supports window queries that span every station (see query_all_liquid_blocks)
            cursor.execute("""CREATE INDEX IF NOT EXISTS idx_liquid_blocks_time
                            ON liquid_blocks(start_time, end_time)""")

            cursor.execute("""CREATE TABLE IF NOT EXISTS rotation_blocks (
                station TEXT NOT NULL, start_time TEXT NOT NULL, path TEXT NOT NULL,
                played_at TEXT, PRIMARY KEY (station, start_time, path)
            )""")
            cursor.execute("CREATE TABLE IF NOT EXISTS rotation_tracking (started_at TEXT NOT NULL)")
            if not cursor.execute("SELECT 1 FROM rotation_tracking").fetchone():
                cursor.execute("BEGIN IMMEDIATE")
                if not cursor.execute("SELECT 1 FROM rotation_tracking").fetchone():
                    cursor.execute("""
                        INSERT OR IGNORE INTO rotation_blocks (station, start_time, path)
                        SELECT b.station, b.start_time, json_extract(p.value, '$.path')
                        FROM liquid_blocks b, json_each(b.plan_json) p
                        WHERE COALESCE(json_extract(p.value, '$.content_type'), 'feature') = 'feature'
                          AND NOT COALESCE(json_extract(p.value, '$.is_stream'), 0)
                          AND json_extract(p.value, '$.path') IS NOT NULL
                    """)
                    cursor.execute("INSERT INTO rotation_tracking VALUES (?)", (datetime.now(),))
            cursor.close()
            connection.commit()

    def get_liquid_blocks(self, station_name: str) -> list[LiquidBlock]:
        """
        Retrieve liquid blocks from the database for a given station.
        """
        with self._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute("SELECT * FROM liquid_blocks WHERE station = ? ORDER BY start_time", (station_name,))
            rows = cursor.fetchall()
            cursor.close()

            # Collect all content IDs for batch lookup
            content_ids = set()
            for row in rows:
                content_json = json.loads(row[9]) if row[9] else None
                if content_json:
                    if isinstance(content_json, list):
                        content_ids.update(content_json)
                    else:
                        content_ids.add(content_json)

            # Batch fetch all content entries
            content_cache = CatalogAPI.get_entries_by_ids(list(content_ids)) if content_ids else {}

            # Build blocks with cached content
            liquid_blocks = []
            for row in rows:
                block = LiquidIO._build_block_from_row(row, content_cache)
                liquid_blocks.append(block)

            return liquid_blocks

    def query_liquid_blocks(self, station_name: str, start: str, end: str) -> list[LiquidBlock]:
        with self._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM liquid_blocks WHERE station = ? AND start_time < ? AND end_time > ? ORDER BY start_time",
                (station_name, end, start),
            )
            rows = cursor.fetchall()
            cursor.close()

            # Collect all content IDs for batch lookup
            content_ids = set()
            for row in rows:
                content_json = json.loads(row[9]) if row[9] else None
                if content_json:
                    if isinstance(content_json, list):
                        content_ids.update(content_json)
                    else:
                        content_ids.add(content_json)

            # Batch fetch all content entries
            content_cache = CatalogAPI.get_entries_by_ids(list(content_ids)) if content_ids else {}

            # Build blocks with cached content
            liquid_blocks = []
            for row in rows:
                block = LiquidIO._build_block_from_row(row, content_cache)
                liquid_blocks.append(block)

            return liquid_blocks

    def query_program_metadata(self, station_name, start, end, limit):
        """Bounded guide projection of the persisted schedule, without media or catalog hydration."""
        with self._get_connection() as connection:
            return connection.execute(
                "SELECT title, liquid_type, start_time, end_time FROM liquid_blocks "
                "WHERE station = ? AND start_time < ? AND end_time > ? "
                "ORDER BY start_time LIMIT ?", (station_name, end, start, limit)
            ).fetchall()

    def get_liquid_block_at(self, station_name: str, when: datetime) -> LiquidBlock | None:
        ts = when.isoformat(sep=" ")
        with self._get_connection() as connection:
            row = connection.execute(
                "SELECT * FROM liquid_blocks WHERE station = ? AND start_time <= ? AND end_time >= ? "
                "ORDER BY start_time DESC LIMIT 1",
                (station_name, ts, ts),
            ).fetchone()

        if row is None:
            return None

        content_json = json.loads(row[9]) if row[9] else None
        content_ids = []
        if content_json:
            content_ids = content_json if isinstance(content_json, list) else [content_json]
        content_cache = CatalogAPI.get_entries_by_ids(content_ids) if content_ids else {}
        return LiquidIO._build_block_from_row(row, content_cache)

    def get_liquid_extents(self, station_name: str) -> tuple[datetime | None, datetime | None]:
        with self._get_connection() as connection:
            start, end = connection.execute(
                "SELECT MIN(start_time), MAX(end_time) FROM liquid_blocks WHERE station = ?",
                (station_name,),
            ).fetchone()
        if start is None:
            return (None, None)
        return (datetime.fromisoformat(start), datetime.fromisoformat(end))

    def prune_liquid_blocks(self, ended_before: datetime) -> int:
        with self._get_connection() as connection:
            cursor = connection.execute(
                "DELETE FROM liquid_blocks WHERE end_time < ?",
                (ended_before.isoformat(sep=" "),),
            )
            return cursor.rowcount

    def query_all_liquid_blocks(self, start: str, end: str) -> dict[str, list[LiquidBlock]]:

        with self._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM liquid_blocks WHERE start_time < ? AND end_time > ? ORDER BY station, start_time",
                (end, start),
            )
            rows = cursor.fetchall()
            cursor.close()

            # Collect content IDs across every station for one batch lookup
            content_ids = set()
            for row in rows:
                content_json = json.loads(row[9]) if row[9] else None
                if content_json:
                    if isinstance(content_json, list):
                        content_ids.update(content_json)
                    else:
                        content_ids.add(content_json)

            content_cache = CatalogAPI.get_entries_by_ids(list(content_ids)) if content_ids else {}

            by_station = {}
            for row in rows:
                block = LiquidIO._build_block_from_row(row, content_cache)
                by_station.setdefault(row[1], []).append(block)

            return by_station

    def rotation(self, station_name):
        with self._get_connection() as connection:
            started = connection.execute("SELECT started_at FROM rotation_tracking").fetchone()[0]
            rows = connection.execute("""
                SELECT path, COUNT(*), COUNT(played_at), SUM(start_time > ?), MAX(played_at)
                FROM rotation_blocks WHERE station = ? GROUP BY path
            """, (datetime.now(), station_name))
            return started, [
                dict(path=path, scheduled=scheduled, played=played, upcoming=upcoming, last_played=last)
                for path, scheduled, played, upcoming, last in rows
            ]

    def upcoming_file_blocks(self, station_name, path):
        with self._get_connection() as connection:
            rows = connection.execute("""
                SELECT DISTINCT b.start_time, b.end_time
                FROM rotation_blocks r
                JOIN liquid_blocks b ON b.station = r.station AND b.start_time = r.start_time
                WHERE r.station = ? AND r.path = ? AND r.start_time > ?
                ORDER BY b.start_time
            """, (station_name, path, datetime.now()))
            return [dict(start_time=start, end_time=end) for start, end in rows]

    def record_play(self, station_name, start_time, path):
        with self._get_connection() as connection:
            connection.execute("""
                UPDATE rotation_blocks SET played_at = ?
                WHERE station = ? AND start_time = ? AND path = ? AND played_at IS NULL
            """, (datetime.now(), station_name, start_time, path))

    def put_liquid_blocks(self, station_name: str, liquid_blocks: list[LiquidBlock]):
        """
        Store liquid blocks in the database.
        """
        with self._get_connection() as connection:
            cursor = connection.cursor()

            cursor.execute("BEGIN IMMEDIATE")
            for block in liquid_blocks:

                paths = {entry.path for entry in block.plan
                         if entry.content_type == "feature" and not entry.is_stream and entry.path}
                key = (station_name, block.start_time)
                previous = cursor.execute(
                    "SELECT path FROM rotation_blocks WHERE station = ? AND start_time = ? AND played_at IS NULL",
                    key,
                ).fetchall()
                cursor.executemany(
                    "DELETE FROM rotation_blocks WHERE station = ? AND start_time = ? AND path = ?",
                    [(*key, path) for (path,) in previous if path not in paths],
                )
                cursor.executemany(
                    "INSERT OR IGNORE INTO rotation_blocks (station, start_time, path) VALUES (?, ?, ?)",
                    [(*key, path) for path in paths],
                )
                cursor.execute("DELETE FROM liquid_blocks WHERE station = ? AND start_time = ?", key)

                if block.content and not isinstance(block.content, list):
                    content_json = json.dumps(block.content.dbid)

                elif block.content:
                    content_json = json.dumps([c.dbid for c in block.content])
                else:
                    content_json = json.dumps(None)


                # plan_json = json.dumps(block.plan.toJSON()) if block.plan else None
                plan_json = json.dumps([p.toJSON() for p in block.plan])
                block_type = type(block).__name__
                break_info = json.dumps(block.break_info) if block.break_info else None
                seq_json = json.dumps(block.sequence_key) if block.sequence_key else None
               
                cursor.execute(
                    """INSERT OR REPLACE INTO liquid_blocks 
                       (station, liquid_type, start_time, end_time, break_strategy, title, sequence_key, break_info, content_json, plan_json) 
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        station_name,
                        block_type,
                        block.start_time,
                        block.end_time,
                        block.break_strategy,
                        block.title,
                        seq_json,
                        break_info,
                        content_json,
                        plan_json,
                    ),
                )
            cursor.close()
            connection.commit()

    def delete_liquid_blocks(self, station_name: str):
        with self._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute("DELETE FROM rotation_blocks WHERE station = ?", (station_name,))
            cursor.execute("DELETE FROM liquid_blocks WHERE station = ?", (station_name,))
            cursor.close()
            connection.commit()

    @staticmethod
    def _build_block_from_row(row, content_cache: dict = None):
        """
        Helper method to build a LiquidBlock from a database row.
        If content_cache is provided, uses it for batch lookups instead of individual CatalogAPI calls.
        """
        _id = row[0]
        _station = row[1]
        _liquid_type = row[2]
        _start_time = datetime.fromisoformat(row[3])
        _end_time = datetime.fromisoformat(row[4])
        _break_strategy = row[5]
        _title = row[6]
        _sequence_key = json.loads(row[7]) if row[7] else None
        _break_info = json.loads(row[8]) if row[8] else None 
        _content_json = json.loads(row[9]) if row[9] else None
        _plan_json = json.loads(row[10]) if row[10] else []
    

        content_obj = None
        if _content_json:
            if not isinstance(_content_json, list):
                # Single content entry
                if content_cache is not None:
                    content_obj = content_cache.get(int(_content_json))
                else:
                    content_obj = CatalogAPI.get_entry_by_id(int(_content_json))
            else:
                # Multiple content entries
                content_obj = []
                for entry in _content_json:
                    if content_cache is not None:
                        cached_entry = content_cache.get(int(entry))
                        if cached_entry:
                            content_obj.append(cached_entry)
                    else:
                        content_obj.append(CatalogAPI.get_entry_by_id(int(entry)))
        elif _liquid_type == "LiquidWebBlock":
            jobj = next((j for j in _plan_json if AutoBumpAgent.is_autobump_url(j["path"])), _plan_json[0])
            content_obj = CatalogEntry(jobj["path"], jobj["duration"], AutoBumpAgent.tag_str)

        main_normal = StationManager().server_conf.get("normalize_titles", True)
        the_title = _title

        if main_normal:
            server_conf = StationManager().server_conf
            the_title = TitleParser.parse_title(
                the_title,
                server_conf.get("title_patterns", []),
                uppercase_words=server_conf.get("title_uppercase_words", []),
            )

        args = (
            content_obj,
            _start_time,
            _end_time,
            the_title,  # title
            _break_strategy,  # break_strategy
            _break_info,
        )

        block = LiquidIO._block_factory(_liquid_type, args)
        block.sequence_key = _sequence_key

        plans = []
        for p in _plan_json:
            plans.append(BlockPlanEntry(p["path"], p["skip"], p["duration"], p["is_stream"], p.get("content_type", "feature"), p.get("media_type", "video")))
        block.plan = plans
        return block

    @staticmethod
    def _block_factory(liquid_type, args):
        match liquid_type:
            case "LiquidBlock":
                return LiquidBlock(*args)
            case "LiquidOffAirBlock":
                return LiquidOffAirBlock(*args)
            case "LiquidClipBlock":
                return LiquidClipBlock(*args)
            case "LiquidLoopBlock":
                return LiquidLoopBlock(*args)
            case "LiquidWebBlock":
                return LiquidWebBlock(*args)
            case _:
                raise ValueError(f"Unknown liquid type: {liquid_type}")

    def search_liquid_blocks(self, station_name: str, query: str) -> list[LiquidBlock]:
        """
        Search liquid blocks by title for a given station.
        """
        with self._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM liquid_blocks WHERE station = ? AND title LIKE ? ORDER BY start_time", 
                (station_name, f"%{query}%")
            )
            rows = cursor.fetchall()
            cursor.close()

        blocks = []
        for row in rows:
            blocks.append(LiquidIO._build_block_from_row(row))

        return blocks

    def search_all_liquid_blocks(self, query: str) -> dict:
        """
        Search liquid blocks by title across all stations.
        Returns a dictionary with station names as keys and lists of blocks as values.
        """
        with self._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT * FROM liquid_blocks WHERE title LIKE ? ORDER BY station, start_time", 
                (f"%{query}%",)
            )
            rows = cursor.fetchall()
            cursor.close()

        results = {}
        for row in rows:
            station = row[1]  # station is at index 1
            if station not in results:
                results[station] = []
            results[station].append(LiquidIO._build_block_from_row(row))

        return results
