import json
import logging
import mimetypes
import os
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from hashlib import sha256
from html.parser import HTMLParser
from math import ceil, isfinite
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from requests import RequestException

from fs42.nfo_agent import NFOAgent
from fs42.episode_history import clear_episode_history, episode_history, record_episode, reset_playback_progress
from fs42.station_manager import StationManager
from .duration_cache import cached_durations, clear_duration_cache, get_duration, indexed_durations, store_durations
from .player import connected_command_queue
from .tmdb_helper import TMDBHelper, TMDB_MOVIE_GENRES, clear_movie_metadata_cache, get_tmdb_helper
from . import tvmaze_helper


router = APIRouter(prefix="/media-browser", tags=["media-browser"])

VIDEO_EXTENSIONS = {".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv", ".webm", ".m4v"}
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
CATALOG_CACHE_DIR = Path("runtime/myflix_catalog_cache")
EPISODE_METADATA_CACHE_DIR = Path("runtime/myflix_episode_metadata_cache")
EPISODE_NO_MATCH_TTL = 86400
CATALOG_REFRESH_INTERVAL = 60
_catalog_lock = threading.Lock()
_catalog_clearing = False
_catalog_states = {}
_catalog_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="myflix-catalog")
_duration_cache_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="myflix-duration-cache")
_duration_jobs = {}
_metadata_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="myflix-metadata")
_episode_metadata_locks = tuple(threading.Lock() for _ in range(32))
_episode_cache_epoch = 0
IOS_SEGMENT_SECONDS = 6
_ios_transcode_slots = threading.BoundedSemaphore(2)
_ios_segment_locks = tuple(threading.Lock() for _ in range(16))


def configured_libraries(station):
    """Normalize the movie/show rows declared in station_conf.media_browser."""
    config = station.get("media_browser")
    if not isinstance(config, dict):
        return []

    libraries = []
    for kind, default_title in (("movies", "Movies"), ("shows", "TV Shows")):
        entries = config.get(kind, [])
        if isinstance(entries, (str, dict)):
            entries = [entries]
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            if isinstance(entry, str):
                path = entry
                title = default_title
            elif isinstance(entry, dict):
                path = entry.get("path")
                title = entry.get("title") or default_title
            else:
                continue
            if isinstance(path, str) and path.strip():
                libraries.append(
                    {
                        "id": f"{kind}-{index}",
                        "kind": kind,
                        "title": str(title),
                        "path": path,
                    }
                )
    return libraries


def station_media_roots(station):
    roots = []
    content_dir = station.get("content_dir")
    if isinstance(content_dir, str) and content_dir.strip():
        roots.append(content_dir)
    roots.extend(library["path"] for library in configured_libraries(station))
    return roots


def _is_video_file(path):
    return os.path.splitext(path)[1].lower() in VIDEO_EXTENSIONS


def _read_nfo(path, directory_files=None):
    if directory_files is not None and os.path.normcase(os.path.splitext(os.path.basename(path))[0] + ".nfo") not in directory_files:
        return {}, {}
    metadata = NFOAgent.read_metadata_from_disk(path)
    fields = NFOAgent.display_fields(metadata) if metadata else None
    return metadata or {}, fields or {}


def _read_tvshow_nfo(directory):
    path = os.path.join(directory, "tvshow.nfo")
    try:
        with open(path, "r", encoding="utf-8") as file:
            metadata = NFOAgent.parse_nfo_string(file.read()) or {}
    except OSError:
        metadata = {}
    return metadata if metadata.get("type") == "tvshow" else {}


def _find_sidecar_image(path, directory_files=None):
    base_path = os.path.splitext(path)[0]
    for extension in IMAGE_EXTENSIONS:
        candidate = base_path + extension
        if directory_files is not None and os.path.normcase(os.path.basename(candidate)) not in directory_files:
            continue
        if os.path.isfile(candidate):
            return candidate
    return None


def _find_directory_image(directory):
    directory_name = os.path.basename(os.path.normpath(directory))
    for stem in ("poster", "folder", directory_name):
        for extension in IMAGE_EXTENSIONS:
            candidate = os.path.join(directory, stem + extension)
            if os.path.isfile(candidate):
                return candidate
    return None


def _art_url(channel_number, library, image_path):
    if not image_path:
        return None
    relative = os.path.relpath(image_path, library["path"]).replace(os.sep, "/")
    return f"/media-browser/{channel_number}/art/{library['id']}/{quote(relative, safe='/')}"


def _media_item(path, channel_number, library, fallback_title=None, *, nfo=None, directory_files=None):
    metadata, fields = _read_nfo(path, directory_files) if nfo is None else nfo
    filename_title = os.path.splitext(os.path.basename(path))[0]
    image_url = _art_url(channel_number, library, _find_sidecar_image(path, directory_files))
    title = fields.get("title") or fallback_title or filename_title
    genres = metadata.get("genre", [])
    if isinstance(genres, str):
        genres = [genres]
    file_stat = os.stat(path)
    return {
        "type": metadata.get("type", "movie"),
        "title": title,
        "info": fields.get("info", ""),
        "description": fields.get("description", ""),
        "year": metadata.get("year", ""),
        "genres": genres,
        "content_rating": NFOAgent.normalize_content_rating(metadata.get("content_rating")),
        "video_path": path,
        "image_url": image_url,
        "tmdb_query": filename_title,
        "modified_at": file_stat.st_mtime,
        "_runtime_version": (file_stat.st_mtime_ns, file_stat.st_size),
    }


def _walk_media_files(root, *, sort_files=False):
    for directory, _, filenames in os.walk(root, followlinks=True):
        directory_files = {os.path.normcase(filename) for filename in filenames}
        for filename in sorted(filenames) if sort_files else filenames:
            if _is_video_file(filename):
                yield os.path.join(directory, filename), directory_files


def scan_movie_library(channel_number, library, *, executor=None):
    def scan(entry):
        path, directory_files = entry
        item = _media_item(path, channel_number, library, directory_files=directory_files)
        movie_path = os.path.relpath(path, library["path"]).replace(os.sep, "/")
        item.update({
            "library_id": library["id"],
            "movie_path": movie_path,
            "history_path": os.path.abspath(path),
            "runtime_url": f"/media-browser/{channel_number}/runtime/{library['id']}/{quote(movie_path, safe='/')}",
        })
        return item

    paths = _walk_media_files(library["path"], sort_files=True)
    items = executor.map(scan, paths) if executor is not None else map(scan, paths)
    return sorted(items, key=lambda item: item["title"].casefold())


def _episode_numbers(metadata, path):
    season = metadata.get("season")
    episode = metadata.get("episode")
    match = re.search(r"[Ss](\d{1,3})[Ee](\d{1,3})", os.path.basename(path))
    if match:
        season = season if isinstance(season, int) else int(match.group(1))
        episode = episode if isinstance(episode, int) else int(match.group(2))
    if not isinstance(season, int):
        for part in reversed(os.path.normpath(path).split(os.sep)):
            season_match = re.match(r"season\s*(\d+)", part, re.IGNORECASE)
            if season_match:
                season = int(season_match.group(1))
                break
    return season if isinstance(season, int) else 0, episode if isinstance(episode, int) else 0


def _episode_title_from_filename(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    normalized = re.fullmatch(r".+ \(\d{4}\) - S\d{1,3}E\d{1,3}(?:(?:-E|E)\d{1,3})* - (.+)", stem, re.I)
    return normalized[1] if normalized else stem


def _scan_show_directory(channel_number, library, show_directory, loose_files=None):
    show_metadata = _read_tvshow_nfo(show_directory)
    show_title = show_metadata.get("title") or os.path.basename(os.path.normpath(show_directory))
    show_year = str(show_metadata.get("year") or "")
    if re.fullmatch(r"\d{4}", show_year) and not re.search(r"\(\d{4}\)$", show_title):
        tvmaze_show_query = f"{show_title} ({show_year})"
    else:
        tvmaze_show_query = show_title
    tvmaze_id_query = tvmaze_helper.show_id_query(show_metadata)
    episode_paths = ((path, None) for path in loose_files) if loose_files else _walk_media_files(show_directory)

    seasons = {}
    latest = 0
    first_episode_image = None
    for path, directory_files in episode_paths:
        metadata, fields = _read_nfo(path, directory_files)
        season_number, episode_number = _episode_numbers(metadata, path)
        episode_item = _media_item(path, channel_number, library, nfo=(metadata, fields), directory_files=directory_files)
        relative_path = os.path.relpath(path, library["path"]).replace(os.sep, "/")
        media_url = f"{library['id']}/{quote(relative_path, safe='/')}"
        series = metadata.get("show_title") or show_title
        filename_series = re.match(r"(.+ \(\d{4}\)) - S\d{1,3}E\d{1,3}(?:(?:-E|E)\d{1,3})*(?: - |\.)", os.path.basename(path), re.I)
        episode_item.update(
            {
                "type": "episode",
                "show_title": series,
                "tvmaze_query": tvmaze_id_query or (filename_series[1] if filename_series else tvmaze_show_query if not loose_files else series),
                "season": season_number,
                "episode": episode_number,
                "episode_path": relative_path,
                "history_path": os.path.abspath(path),
                "title": fields.get("title") or _episode_title_from_filename(path),
                "runtime_url": f"/media-browser/{channel_number}/runtime/{media_url}",
                "screenshot_url": f"/media-browser/{channel_number}/screenshot/{media_url}",
            }
        )
        seasons.setdefault(season_number, []).append(episode_item)
        latest = max(latest, episode_item["modified_at"])
        first_episode_image = first_episode_image or episode_item["image_url"]

    season_list = []
    for number, episodes in sorted(seasons.items()):
        episodes.sort(key=lambda item: (item["episode"], item["title"].casefold()))
        season_list.append(
            {
                "number": number,
                "title": "Specials" if number == 0 else f"Season {number}",
                "episodes": episodes,
            }
        )

    genres = show_metadata.get("genre", [])
    if isinstance(genres, str):
        genres = [genres]
    return {
        "type": "show",
        "library_id": library["id"],
        "title": show_title,
        "info": str(show_metadata.get("year", "")),
        "description": show_metadata.get("plot", ""),
        "year": show_metadata.get("year", ""),
        "genres": genres,
        "content_rating": NFOAgent.normalize_content_rating(show_metadata.get("content_rating")),
        "image_url": _art_url(channel_number, library, _find_directory_image(show_directory)) or first_episode_image,
        "modified_at": latest,
        "seasons": season_list,
    }


def scan_show_library(channel_number, library, *, parallel=False, executor=None):
    try:
        entries = sorted(os.scandir(library["path"]), key=lambda entry: entry.name.casefold())
    except OSError:
        return []

    shows = []
    loose_by_title = {}
    directories = []
    for entry in entries:
        if entry.is_dir(follow_symlinks=True):
            directories.append(entry.path)
        elif entry.is_file(follow_symlinks=True) and _is_video_file(entry.name):
            metadata, _ = _read_nfo(entry.path)
            title = metadata.get("show_title") or "Other"
            loose_by_title.setdefault(title, []).append(entry.path)

    def scan(directory):
        return _scan_show_directory(channel_number, library, directory)

    scanned = (executor or _metadata_workers).map(scan, directories) if parallel else map(scan, directories)
    shows.extend(show for show in scanned if show["seasons"])
    for title, paths in loose_by_title.items():
        show = _scan_show_directory(channel_number, library, library["path"], paths)
        show["title"] = title
        if show["seasons"]:
            shows.append(show)
    return sorted(shows, key=lambda item: item["title"].casefold())


def _build_catalog(channel_number, config, lookup_missing=False, report_progress=None, cancelled=None, missing_durations=None,
                   *, executor=None):
    rows = []
    durations = cached_durations()
    helper = get_tmdb_helper() if config["tmdb_enabled"] else None
    movies_by_title = {}
    for library in config["libraries"]:
        if cancelled is not None and cancelled.is_set():
            return None
        if not os.path.isdir(library["path"]):
            logging.getLogger("MEDIA_BROWSER_API").warning(
                "Skipping missing media browser directory: %s", library["path"]
            )
            continue
        items = (
            scan_movie_library(channel_number, library, executor=executor)
            if library["kind"] == "movies"
            else scan_show_library(channel_number, library, parallel=lookup_missing, executor=executor)
        )
        if helper and library["kind"] == "movies":
            for item in items:
                movies_by_title.setdefault(item["tmdb_query"], []).append(item)
        if library["kind"] == "movies":
            _apply_cached_durations(items, durations, missing_durations)
        else:
            for show in items:
                for season in show["seasons"]:
                    _apply_cached_durations(season["episodes"], durations, missing_durations)
        if items:
            rows.append(
                {
                    "id": library["id"],
                    "kind": library["kind"],
                    "title": library["title"],
                    "items": items,
                }
            )

    if helper and lookup_missing:
        _refresh_movie_metadata(helper, movies_by_title, report_progress, cancelled, executor=executor)
    elif helper:
        for title, items in movies_by_title.items():
            movie = helper.get_cached_movie(title)
            if movie and not movie.get("no_match"):
                for item in items:
                    _apply_movie_metadata(item, movie)
    return {
        "channel_number": channel_number,
        "network_name": config["network_name"],
        "tmdb_movie_genres": sorted(set(TMDB_MOVIE_GENRES.values())),
        "rows": rows,
    }


def _apply_cached_durations(items, durations, missing_durations=None):
    for item in items:
        version = item.pop("_runtime_version")
        path = item["history_path"]
        cached = durations.get(path)
        if cached and cached[:2] == version:
            item["runtime_seconds"] = cached[2]
        elif missing_durations is not None:
            missing_durations[(path, version)] = item["modified_at"]


def _run_metadata_checks(groups, check_group, phase, total, report_progress, *, executor=None):
    active = {}
    completed = 0
    progress_lock = threading.Lock()

    @contextmanager
    def checking(title):
        nonlocal completed
        token = object()
        with progress_lock:
            active[token] = title
            if report_progress:
                report_progress(phase, completed, total, title)
        try:
            yield
        finally:
            with progress_lock:
                completed += 1
                del active[token]
                if report_progress:
                    report_progress(phase, completed, total, next(reversed(active.values()), None))

    def check(group):
        check_group(group, checking)

    executor = executor or _metadata_workers
    jobs = [executor.submit(check, group) for group in groups]
    wait(jobs)
    for job in jobs:
        job.result()


def _refresh_movie_metadata(helper, movies_by_title, report_progress, cancelled, *, executor=None):
    provider_failed = threading.Event()
    worker = threading.local()

    def check_movie(group, checking):
        if cancelled is not None and cancelled.is_set():
            return
        title, items = group
        with checking(items[0]["title"]):
            movie = helper.get_cached_movie(title)
            if movie is None and not provider_failed.is_set():
                if not hasattr(worker, "helper"):
                    worker.helper = TMDBHelper(api_key=helper.api_key)
                movie = worker.helper.search_movie(title)
                if movie is None and helper.get_cached_movie(title) is None:
                    provider_failed.set()
            if movie and not movie.get("no_match"):
                for item in items:
                    _apply_movie_metadata(item, movie)

    _run_metadata_checks(movies_by_title.items(), check_movie, "metadata", len(movies_by_title), report_progress, executor=executor)


def _warm_catalog_durations(missing_durations, cancelled, threads):
    cached = cached_durations()
    groups = [(key, modified_at) for key, modified_at in missing_durations.items()
              if cached.get(key[0], ())[:2] != key[1]]
    if not groups:
        return
    indexed = indexed_durations(StationManager().server_conf.get("db_path"))
    batch_size = min(16, (len(groups) + threads - 1) // threads)
    batches = (groups[index:index + batch_size] for index in range(0, len(groups), batch_size))

    def check_batch(batch):
        measured = []
        try:
            for (path, version), modified_at in batch:
                if cancelled.is_set():
                    return
                seconds = _catalog_duration(path, version, modified_at, indexed)
                if seconds is not None:
                    measured.append((path, *version, seconds))
        finally:
            store_durations(measured)

    with ThreadPoolExecutor(max_workers=threads, thread_name_prefix="myflix-duration") as executor:
        for _ in executor.map(check_batch, batches):
            pass


def _cache_pending_durations(state):
    while True:
        with _catalog_lock:
            pending = state.pop("pending_durations", {})
            if not pending or state["cancelled"].is_set():
                state.pop("duration_active", None)
                return
            state["duration_active"] = pending
            threads = state["duration_threads"]
        try:
            _warm_catalog_durations(pending, state["cancelled"], threads)
        except Exception:
            logging.getLogger("MEDIA_BROWSER_API").exception("Could not cache MyFlix durations")


def _queue_catalog_durations(state, missing_durations, threads):
    active = state.get("duration_active", {})
    pending = state.setdefault("pending_durations", {})
    pending.update((key, value) for key, value in missing_durations.items() if key not in active)
    state["duration_threads"] = threads
    if "duration_active" not in state:
        state["duration_active"] = {}
        for job in list(_duration_jobs):
            if job.done():
                del _duration_jobs[job]
        job = _duration_cache_workers.submit(_cache_pending_durations, state)
        _duration_jobs[job] = state["cancelled"]


def _catalog_duration(path, version, modified_at, indexed):
    if indexed:
        entry = indexed.get(path) or indexed.get(os.path.realpath(path))
        if entry and entry[:2] == (modified_at, version[1]) and isfinite(entry[2]) and entry[2] > 0:
            return entry[2]
    try:
        stat = os.stat(path)
        if (stat.st_mtime_ns, stat.st_size) != version:
            return None
    except OSError:
        return None
    return _probe_runtime_seconds(path)


def _apply_movie_metadata(item, movie):
    item["tmdb_id"] = movie.get("tmdb_id")
    item["tmdb_title"] = movie.get("title")
    item["tmdb_rating"] = movie.get("vote_average")
    item["genres"] = item["genres"] or movie.get("genres", [])
    item["image_url"] = item["image_url"] or movie.get("poster_url")
    item["description"] = item["description"] or movie.get("overview", "")
    item["year"] = item["year"] or (movie.get("release_date") or "")[:4]
    item["info"] = item["info"] or item["year"]


def _read_catalog_snapshot(path, config):
    try:
        content = path.read_text(encoding="utf-8")
        saved = json.loads(content)
        if saved["config"] == config and isinstance(saved["catalog"]["rows"], list):
            if "\n" not in content.strip():
                _save_cache_entry(path, saved)
            return saved
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def _save_cache_entry(path, snapshot):
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(snapshot, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        temporary.replace(path)
        return True
    except OSError:
        logging.getLogger("MEDIA_BROWSER_API").exception("Could not save MyFlix cache entry: %s", path)
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _refresh_catalog(channel_number, path, state):
    def report_progress(phase, completed=0, total=0, title=None):
        with _catalog_lock:
            state["progress"] = {"phase": phase, "completed": completed, "total": total, "title": title}

    while True:
        if state["cancelled"].is_set():
            return
        with _catalog_lock:
            snapshot = state["snapshot"]
            config = snapshot["config"]
            refresh_threads = state.pop("refresh_threads", None)
            episode_epoch = _episode_cache_epoch
        warnings = []
        missing_durations = {} if refresh_threads is not None else None
        try:
            with ExitStack() as stack:
                executor = None
                if refresh_threads is not None:
                    executor = stack.enter_context(
                        ThreadPoolExecutor(max_workers=refresh_threads, thread_name_prefix="myflix-refresh")
                    )
                report_progress("scanning")
                catalog = _build_catalog(
                    channel_number, config, lookup_missing=True, report_progress=report_progress,
                    cancelled=state["cancelled"], missing_durations=missing_durations, executor=executor,
                )
                if refresh_threads is not None and catalog is not None and not state["cancelled"].is_set():
                    warnings.append(_warm_episode_metadata(
                        catalog, StationManager().server_conf, report_progress, episode_epoch, state["cancelled"],
                        executor=executor,
                    ))
        except Exception:
            logging.getLogger("MEDIA_BROWSER_API").exception("Could not refresh MyFlix catalog for channel %s", channel_number)
            catalog = None
        with _catalog_lock:
            if (not state["cancelled"].is_set() and _catalog_states.get(channel_number) is state
                    and "refresh_threads" in state):
                continue
            try:
                if _catalog_states.get(channel_number) is not state or state["cancelled"].is_set():
                    return
                if catalog is None:
                    state["refresh_error"] = "Could not refresh the catalog."
                    return
                if catalog != snapshot["catalog"]:
                    state["snapshot"] = {"config": config, "catalog": catalog, "revision": uuid4().hex}
                if state["snapshot"] is not snapshot:
                    if not _save_cache_entry(path, state["snapshot"]):
                        state["refresh_error"] = "Could not save the refreshed catalog."
                warning = " ".join(message for message in warnings if message)
                if warning and not state.get("refresh_error"):
                    state["refresh_error"] = warning
                if missing_durations:
                    _queue_catalog_durations(state, missing_durations, refresh_threads)
            finally:
                state["last_refresh"] = time.monotonic()
                state["refreshing"] = False
            return


def _catalog_config(channel_number):
    station = StationManager().station_by_channel(channel_number)
    if station is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")
    libraries = configured_libraries(station)
    if not libraries:
        raise HTTPException(status_code=400, detail="This station does not define station_conf.media_browser movies or shows")
    return {
        "network_name": station.get("network_name", f"Channel {channel_number}"),
        "libraries": libraries,
        "tmdb_enabled": get_tmdb_helper().is_configured(),
    }


def _catalog_state(channel_number, path, config, *, defer_build=False):
    state = _catalog_states.get(channel_number)
    if state is None or state["snapshot"]["config"] != config:
        snapshot = _read_catalog_snapshot(path, config)
        if snapshot is None:
            catalog = {} if defer_build else _build_catalog(channel_number, config)
            snapshot = {"config": config, "catalog": catalog, "revision": uuid4().hex}
            if not defer_build:
                _save_cache_entry(path, snapshot)
        state = {
            "snapshot": snapshot, "refreshing": False, "last_refresh": float("-inf"),
            "cancelled": threading.Event(),
        }
        _catalog_states[channel_number] = state
    return state


def _start_catalog_refresh(channel_number, path, state):
    state.pop("refresh_error", None)
    state["progress"] = {"phase": "scanning", "completed": 0, "total": 0}
    state["job"] = _catalog_workers.submit(_refresh_catalog, channel_number, path, state)
    state["refreshing"] = True


def _catalog_status(state):
    status = {"revision": state["snapshot"]["revision"], "refreshing": state["refreshing"]}
    if "duration_active" in state:
        status["caching_durations"] = True
    if state["refreshing"]:
        status["progress"] = state.get("progress")
    if state.get("refresh_error"):
        status["refresh_error"] = state["refresh_error"]
    return status


@router.get("/{channel_number}")
def get_catalog(channel_number: int, since: str | None = None, status_only: bool = False):
    """Return the cached catalog and refresh it in the background."""
    if status_only:
        with _catalog_lock:
            if not _catalog_clearing and channel_number in _catalog_states:
                return _catalog_status(_catalog_states[channel_number])
    config = _catalog_config(channel_number)
    path = CATALOG_CACHE_DIR / f"{channel_number}.json"
    with _catalog_lock:
        if _catalog_clearing:
            raise HTTPException(status_code=409, detail="The MyFlix cache is being cleared")
        if since is not None and channel_number not in _catalog_states and not path.exists():
            return {"revision": since, "refreshing": False}
        state = _catalog_state(channel_number, path, config)
        refreshing = state["refreshing"]
        if since is None and not status_only and not refreshing and time.monotonic() - state["last_refresh"] >= CATALOG_REFRESH_INTERVAL:
            _start_catalog_refresh(channel_number, path, state)
            refreshing = True
        snapshot = state["snapshot"]
        status = _catalog_status(state)
        return status if status_only or since == snapshot["revision"] else {**snapshot["catalog"], **status}


@router.post("/{channel_number}/catalog-cache/{action}")
def manage_catalog_cache(channel_number: int, action: str, threads: int = 4):
    if action not in {"refresh", "clear"}:
        raise HTTPException(status_code=404, detail="Unknown catalog cache action")
    config = _catalog_config(channel_number)
    path = CATALOG_CACHE_DIR / f"{channel_number}.json"
    if action == "clear":
        try:
            _clear_myflix_caches()
        except OSError as error:
            raise HTTPException(status_code=500, detail="Could not clear the MyFlix cache") from error
        return {"cleared": True}
    if not 1 <= threads <= 8:
        raise HTTPException(status_code=422, detail="Threads must be between 1 and 8")
    with _catalog_lock:
        if _catalog_clearing:
            raise HTTPException(status_code=409, detail="The MyFlix cache is being cleared")
        state = _catalog_state(channel_number, path, config, defer_build=True)
        state["refresh_threads"] = threads
        if not state["refreshing"]:
            _start_catalog_refresh(channel_number, path, state)
        return {"revision": state["snapshot"]["revision"], "refreshing": True, "progress": state.get("progress")}


def _clear_myflix_caches():
    global _catalog_clearing
    with _catalog_lock:
        if _catalog_clearing:
            raise HTTPException(status_code=409, detail="The MyFlix cache is already being cleared")
        _catalog_clearing = True
        for state in _catalog_states.values():
            state["cancelled"].set()
        for cancelled in _duration_jobs.values():
            cancelled.set()
        jobs = [state["job"] for state in _catalog_states.values() if "job" in state] + list(_duration_jobs)
    try:
        wait(jobs)
        if CATALOG_CACHE_DIR.is_symlink():
            raise OSError("MyFlix catalog cache directory must not be a symbolic link")
        for entry in CATALOG_CACHE_DIR.glob("*.json"):
            if re.fullmatch(r"-?\d+\.json", entry.name):
                entry.unlink(missing_ok=True)
        clear_movie_metadata_cache()
        _clear_episode_metadata_cache()
        clear_duration_cache()
        _episode_screenshot.cache_clear()
    finally:
        with _catalog_lock:
            _catalog_states.clear()
            _duration_jobs.clear()
            _catalog_clearing = False


@router.get("/{channel_number}/art/{library_id}/{image_path:path}")
async def get_art(channel_number: int, library_id: str, image_path: str):
    """Serve artwork below one of the station's explicitly configured library roots."""
    station = StationManager().station_by_channel(channel_number)
    library = next(
        (entry for entry in configured_libraries(station or {}) if entry["id"] == library_id),
        None,
    )
    if library is None:
        raise HTTPException(status_code=404, detail="Library not found")

    root = os.path.abspath(os.path.normpath(library["path"]))
    candidate = os.path.abspath(os.path.normpath(os.path.join(root, image_path)))
    try:
        is_inside_library = os.path.commonpath((root, candidate)) == root
    except ValueError:
        is_inside_library = False
    if not is_inside_library or not os.path.isfile(candidate):
        raise HTTPException(status_code=404, detail="Artwork not found")

    extension = os.path.splitext(candidate)[1].lower()
    if extension not in IMAGE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Unsupported artwork type")
    media_type, _ = mimetypes.guess_type(candidate)
    return FileResponse(
        candidate,
        media_type=media_type or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=3600"},
    )


def _probe_runtime_seconds(path):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", "mov,matroska,avi,asf,flv", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, check=True, timeout=5,
        )
        seconds = float(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return seconds if isfinite(seconds) and seconds > 0 else None


def _library_video_path(channel_number, library_id, video_path, kind="shows"):
    station = StationManager().station_by_channel(channel_number)
    library = next((entry for entry in configured_libraries(station or {})
                    if entry["id"] == library_id and entry["kind"] == kind), None)
    if library is None:
        library_type = "Show" if kind == "shows" else "Movie"
        raise HTTPException(status_code=404, detail=f"{library_type} library not found")

    root = os.path.abspath(library["path"])
    candidate = os.path.abspath(os.path.join(root, video_path))
    try:
        is_inside_library = os.path.commonpath((root, candidate)) == root
    except ValueError:
        is_inside_library = False
    if not is_inside_library or not _is_video_file(candidate) or not os.path.isfile(candidate):
        media_type = "Episode" if kind == "shows" else "Movie"
        raise HTTPException(status_code=404, detail=f"{media_type} not found")
    return candidate


class EpisodePlaybackRequest(BaseModel):
    library_id: str
    episode_paths: list[str]
    resume: bool = False
    autoplay: bool = True


class MoviePlaybackRequest(BaseModel):
    library_id: str
    movie_path: str
    resume: bool = False


class BrowserPlaybackProgress(BaseModel):
    position_seconds: float = 0
    finished: bool = False


def _browser_video_path(channel_number, library_id, video_path):
    kind = "movies" if library_id.startswith("movies-") else "shows"
    candidate = _library_video_path(channel_number, library_id, video_path, kind)
    station = StationManager().station_by_channel(channel_number)
    library = next(entry for entry in configured_libraries(station or {}) if entry["id"] == library_id)
    root = os.path.realpath(library["path"])
    try:
        inside = os.path.commonpath((root, os.path.realpath(candidate))) == root
    except ValueError:
        inside = False
    if not inside:
        raise HTTPException(status_code=404, detail="Video not found")
    return station, candidate


@router.api_route("/{channel_number}/video/{library_id}/{video_path:path}", methods=["GET", "HEAD"])
def stream_browser_video(channel_number: int, library_id: str, video_path: str):
    _, candidate = _browser_video_path(channel_number, library_id, video_path)
    return FileResponse(candidate, headers={"Cache-Control": "private, no-store"})


@lru_cache(maxsize=24)
def _encode_ios_segment(path, modified_ns, size, index, seconds):
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
         "-format_whitelist", "matroska,avi", "-threads", "2", "-ss", str(index * IOS_SEGMENT_SECONDS),
         "-i", path, "-t", f"{seconds:.6f}", "-map", "0:V:0", "-map", "0:a:0?",
         "-filter_threads", "1",
         "-vf", "scale=w='min(960,iw)':h='min(540,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,fps=30",
         "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-crf", "23", "-maxrate", "2400k", "-bufsize", "2400k",
         "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000",
         "-f", "mpegts", "pipe:1"],
        capture_output=True, check=True, timeout=25,
    )
    if len(result.stdout) < 188:
        raise ValueError("Empty video segment")
    return result.stdout


@router.get("/{channel_number}/ios-video/{part}/{library_id}/{video_path:path}")
def stream_ios_video(channel_number: int, part: str, library_id: str, video_path: str):
    _, path = _browser_video_path(channel_number, library_id, video_path)
    if Path(path).suffix.lower() not in {".mkv", ".avi"}:
        raise HTTPException(status_code=404, detail="No iOS stream for this file type")
    segment = re.fullmatch(r"(\d{1,6})\.ts", part)
    if part != "index.m3u8" and segment is None:
        raise HTTPException(status_code=404, detail="Stream part not found")
    try:
        stat = os.stat(path)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Video not found") from exc
    duration = get_duration(path, stat.st_mtime_ns, stat.st_size, _probe_runtime_seconds)
    if duration is None or not isfinite(duration) or duration <= 0:
        raise HTTPException(status_code=422, detail="Could not determine video duration")
    count = ceil(duration / IOS_SEGMENT_SECONDS)
    headers = {"Cache-Control": "private, no-store"}

    def segment_duration(index):
        return min(IOS_SEGMENT_SECONDS, duration - index * IOS_SEGMENT_SECONDS)

    if part == "index.m3u8":
        playlist = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{IOS_SEGMENT_SECONDS}",
                    "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS"]
        suffix = f"{quote(library_id, safe='')}/{quote(video_path, safe='/')}"
        for index in range(count):
            if index:
                playlist.append("#EXT-X-DISCONTINUITY")
            playlist.extend((f"#EXTINF:{segment_duration(index):.6f},",
                             f"/media-browser/{channel_number}/ios-video/{index}.ts/{suffix}"))
        playlist.append("#EXT-X-ENDLIST")
        return Response("\n".join(playlist) + "\n", media_type="application/vnd.apple.mpegurl", headers=headers)

    index = int(segment[1])
    if index >= count:
        raise HTTPException(status_code=404, detail="Video segment not found")
    lock = _ios_segment_locks[hash((path, index)) % len(_ios_segment_locks)]
    try:
        with lock, _ios_transcode_slots:
            data = _encode_ios_segment(path, stat.st_mtime_ns, stat.st_size, index, segment_duration(index))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logging.getLogger("MEDIA_BROWSER_API").warning("Could not encode iOS video segment %s: %s", index, exc)
        raise HTTPException(status_code=503, detail="Could not prepare this video segment") from exc
    return Response(data, media_type="video/mp2t", headers=headers)


@router.post("/{channel_number}/video-progress/{library_id}/{video_path:path}")
def save_browser_progress(channel_number: int, library_id: str, video_path: str, progress: BrowserPlaybackProgress):
    if not isfinite(progress.position_seconds) or progress.position_seconds < 0:
        raise HTTPException(status_code=422, detail="Invalid playback position")
    station, candidate = _browser_video_path(channel_number, library_id, video_path)
    record_episode(station["network_name"], candidate, progress.finished, progress.position_seconds)
    return {"success": True}


@router.get("/{channel_number}/episode-history")
def get_episode_history(channel_number: int):
    station = StationManager().station_by_channel(channel_number)
    if station is None:
        raise HTTPException(status_code=404, detail="Channel not found")
    return episode_history(station["network_name"])


@router.post("/{channel_number}/clear-episode-history")
def clear_show_history(channel_number: int, show: EpisodePlaybackRequest, progress_only: bool = False):
    station = StationManager().station_by_channel(channel_number)
    if station is None:
        raise HTTPException(status_code=404, detail="Channel not found")
    if not show.episode_paths:
        raise HTTPException(status_code=400, detail="Select a show to clear")
    paths = [_library_video_path(channel_number, show.library_id, path) for path in show.episode_paths]
    clear = reset_playback_progress if progress_only else clear_episode_history
    clear(station["network_name"], paths)
    return {"success": True}


@router.post("/{channel_number}/clear-movie-history")
def clear_movie_history(channel_number: int, movie: MoviePlaybackRequest, progress_only: bool = False):
    station = StationManager().station_by_channel(channel_number)
    if station is None:
        raise HTTPException(status_code=404, detail="Channel not found")
    path = _library_video_path(channel_number, movie.library_id, movie.movie_path, kind="movies")
    clear = reset_playback_progress if progress_only else clear_episode_history
    clear(station["network_name"], [path])
    return {"success": True}


@router.post("/{channel_number}/play-episodes")
def play_episodes(channel_number: int, playback: EpisodePlaybackRequest, request: Request):
    if not playback.episode_paths:
        raise HTTPException(status_code=400, detail="Select an episode to play")
    episode_paths = playback.episode_paths if playback.autoplay else playback.episode_paths[:1]
    paths = [
        _library_video_path(channel_number, playback.library_id, path)
        for path in episode_paths
    ]
    return _queue_media_playback(channel_number, paths, playback.resume, request)


@router.post("/{channel_number}/play-movie")
def play_movie(channel_number: int, playback: MoviePlaybackRequest, request: Request):
    path = _library_video_path(channel_number, playback.library_id, playback.movie_path, kind="movies")
    return _queue_media_playback(channel_number, [path], playback.resume, request)


def _queue_media_playback(channel_number, paths, resume, request):
    connected_command_queue(request).put({
        "command": "play_episodes",
        "channel_number": channel_number,
        "episode_paths": paths,
        "resume": resume,
    })
    return {"success": True}


@router.get("/{channel_number}/runtime/{library_id}/{video_path:path}")
def get_episode_runtime(channel_number: int, library_id: str, video_path: str):
    kind = "movies" if library_id.startswith("movies-") else "shows"
    candidate = _library_video_path(channel_number, library_id, video_path, kind)
    try:
        stat = os.stat(candidate)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Episode not found") from exc
    seconds = get_duration(candidate, stat.st_mtime_ns, stat.st_size, _probe_runtime_seconds)
    return {"seconds": seconds, "minutes": max(1, int(seconds / 60 + 0.5)) if seconds else None}


@lru_cache(maxsize=128)
def _episode_screenshot(path, modified_ns, size):
    try:
        for position in (30, 0):
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                 "-format_whitelist", "mov,matroska,avi,asf,flv", "-ss", str(position),
                 "-i", path, "-map", "0:V:0", "-frames:v", "1",
                 "-vf", "scale=640:360:force_original_aspect_ratio=decrease",
                 "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"],
                capture_output=True, check=True, timeout=5,
            )
            if result.stdout:
                return result.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return None


@router.get("/{channel_number}/screenshot/{library_id}/{video_path:path}")
def get_episode_screenshot(channel_number: int, library_id: str, video_path: str):
    candidate = _library_video_path(channel_number, library_id, video_path)
    try:
        stat = os.stat(candidate)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Episode not found") from exc
    jpeg = _episode_screenshot(candidate, stat.st_mtime_ns, stat.st_size)
    if jpeg is None:
        raise HTTPException(status_code=404, detail="Episode screenshot unavailable")
    return Response(jpeg, media_type="image/jpeg")


def _tvmaze_summary_text(summary):
    parts = []

    class SummaryParser(HTMLParser):
        def handle_data(self, data):
            parts.append(data)

        def handle_starttag(self, tag, attrs):
            if tag in {"p", "br", "div", "li"}:
                parts.append(" ")

    SummaryParser().feed(summary or "")
    return " ".join("".join(parts).split())


@router.get("/{channel_number}/episode-metadata")
def get_episode_metadata(channel_number: int, show: str, season: int, number: int):
    manager = StationManager()
    if manager.station_by_channel(channel_number) is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")
    if not show.strip() or len(show) > 300 or not 0 <= season <= 999 or not 1 <= number <= 999:
        raise HTTPException(status_code=400, detail="A valid show, season and episode number are required")

    metadata = _episode_metadata_entry(show.strip(), season, number, manager.server_conf)
    if metadata is None:
        raise HTTPException(status_code=404, detail="No unique TVmaze episode match")
    return metadata


def _episode_metadata_path(show, season, number, config):
    key = json.dumps(
        [show, season, number, config.get("episode_orders", {}), bool(config.get("tvdb_api_key"))],
        sort_keys=True,
    ).encode()
    return EPISODE_METADATA_CACHE_DIR / f"{sha256(key).hexdigest()}.json"


def _episode_metadata_entry(show, season, number, config, *, use_episode_list=False, cache_epoch=None):
    path = _episode_metadata_path(show, season, number, config)
    lock = _episode_metadata_locks[int(path.stem[:2], 16) % len(_episode_metadata_locks)]
    with lock:
        if cache_epoch is not None and cache_epoch != _episode_cache_epoch:
            return None
        return _cached_episode_metadata(path, show, season, number, config, use_episode_list=use_episode_list)


def _cached_episode_metadata(path, show, season, number, config, *, use_episode_list=False):
    hit = path.with_suffix(".hit.json")
    miss = path.with_suffix(".miss.json")
    for candidate in (hit, miss, path):
        try:
            saved = json.loads(candidate.read_text(encoding="utf-8"))
            metadata = saved["metadata"]
            if isinstance(metadata, dict) or (metadata is None and time.time() - saved["saved_at"] < EPISODE_NO_MATCH_TTL):
                if candidate == path:
                    try:
                        path.replace(hit if metadata is not None else miss)
                    except OSError:
                        pass
                return metadata
        except (OSError, ValueError, KeyError, TypeError):
            continue
    metadata = _lookup_episode_metadata(show, season, number, config, use_episode_list=use_episode_list)
    _save_cache_entry(hit if metadata is not None else miss, {"metadata": metadata, "saved_at": time.time()})
    return metadata


def _fresh_episode_cache_ids():
    """Index the files in one pass so a refresh can skip cached episodes without opening each entry."""
    cutoff = time.time() - EPISODE_NO_MATCH_TTL
    cached = set()
    try:
        with os.scandir(EPISODE_METADATA_CACHE_DIR) as entries:
            for entry in entries:
                match = re.fullmatch(r"([0-9a-f]{64})(?:\.(hit|miss))?\.json", entry.name)
                if not match or not entry.is_file(follow_symlinks=False):
                    continue
                if match[2] == "hit" or entry.stat(follow_symlinks=False).st_mtime > cutoff:
                    cached.add(match[1])
    except OSError:
        pass
    return cached


def _clear_episode_metadata_cache():
    global _episode_cache_epoch
    with ExitStack() as stack:
        for lock in _episode_metadata_locks:
            stack.enter_context(lock)
        if EPISODE_METADATA_CACHE_DIR.is_symlink():
            raise OSError("Episode metadata cache directory must not be a symbolic link")
        for entry in EPISODE_METADATA_CACHE_DIR.glob("*.json"):
            if re.fullmatch(r"[0-9a-f]{64}(?:\.(?:hit|miss))?\.json", entry.name):
                entry.unlink(missing_ok=True)
        tvmaze_helper.clear_metadata_cache()
        _episode_cache_epoch += 1


def _lookup_episode_metadata(show, season, number, config, *, use_episode_list=False):
    try:
        matches = tvmaze_helper.search_shows(show)
        episode = tvmaze_helper.get_episode(
            matches[0], season, number, config, include_metadata=True, use_episode_list=use_episode_list,
        ) if len(matches) == 1 else None
    except tvmaze_helper.EpisodeOrderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RequestException, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Episode provider lookup failed") from exc
    if not episode:
        return None

    image = episode.get("image") or {}
    image_url = image.get("original") or image.get("medium")
    return {
        "description": _tvmaze_summary_text(episode.get("summary")),
        "image_url": image_url if image_url and image_url.startswith("https://static.tvmaze.com/") else None,
        "source_url": f"https://www.tvmaze.com/episodes/{episode['id']}" if episode.get("id") else None,
    }


def _warm_episode_metadata(catalog, config, report_progress, epoch, cancelled, *, executor=None):
    shows = {}
    cached_ids = _fresh_episode_cache_ids()
    for row in catalog["rows"]:
        if row["kind"] != "shows":
            continue
        for show in row["items"]:
            for season in show["seasons"]:
                for episode in season["episodes"]:
                    query = (episode.get("tvmaze_query") or episode.get("show_title") or "").strip()
                    season_number, number = episode.get("season"), episode.get("episode")
                    if (query and len(query) <= 300 and type(season_number) is int and type(number) is int
                            and 0 <= season_number <= 999 and 1 <= number <= 999):
                        if _episode_metadata_path(query, season_number, number, config).stem in cached_ids:
                            continue
                        shows.setdefault(query, {})[(season_number, number)] = f"{show['title']} · {episode['title']}"
    provider_failed = threading.Event()
    invalid_orders = threading.Event()

    def check_show(group, checking):
        query, episodes = group
        for (season, number), title in episodes.items():
            if epoch != _episode_cache_epoch or provider_failed.is_set() or cancelled.is_set():
                return
            with checking(title):
                try:
                    _episode_metadata_entry(query, season, number, config, use_episode_list=True, cache_epoch=epoch)
                except HTTPException as error:
                    if error.status_code == 400:
                        invalid_orders.set()
                    else:
                        provider_failed.set()
                    return

    total = sum(len(episodes) for episodes in shows.values())
    _run_metadata_checks(shows.items(), check_show, "episodes", total, report_progress, executor=executor)
    if provider_failed.is_set():
        return "Catalog refreshed. Episode metadata caching paused because the provider was unavailable."
    if invalid_orders.is_set():
        return "Catalog refreshed. Some shows have invalid episode order settings and were skipped."


@router.get("/{channel_number}/tmdb")
def get_tmdb_metadata(channel_number: int, title: str):
    """Return one movie's TMDB data without blocking the initial catalog response."""
    if StationManager().station_by_channel(channel_number) is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")
    if not title.strip() or len(title) > 300:
        raise HTTPException(status_code=400, detail="A valid movie title is required")

    helper = get_tmdb_helper()
    if not helper.is_configured():
        return {"configured": False, "movie": None}
    return {"configured": True, "movie": helper.search_movie(title.strip())}
