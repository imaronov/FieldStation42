# Live TV Web Viewer: architecture audit

**Scope:** Phase 1, task 1 — audit the existing service, scheduling and media architecture. This records the current checkout and recommendations for subsequent tasks; it does not implement the viewer or change runtime behavior.

## 1. Existing service ownership

| Area | Current behavior | Live TV implication |
| --- | --- | --- |
| `field_player.py` | The main player launches the FastAPI process using `multiprocessing.Process` and passes a command queue and shutdown queue. `--no_server` disables this child. | Stopping the player normally takes its web console with it. A dedicated viewer cannot rely on this process for continuous access. |
| `station_42.py`, `fs42/fs42_server/fs42_server.py` | Standalone `station_42.py --server` already starts the console; `mount_fs42_api()` sets the player command queue to `None`. `_serve()` binds the configured host/port and mounts static files. | This is a starting point for an independent console, but merely moving the server leaves queue-dependent physical commands disconnected. Avoid two servers binding the same public port. |
| `api/player.py` | Channel changes write the shared channel socket; playback status reads the shared status socket. Other commands use the player queue; volume controls target the host mixer. | These are physical-player interfaces, not viewer-session interfaces. Browser commands must never fall through to them. A later decoupling task must preserve physical-player IPC. |
| `install/systemd/fs42.service.template` | The physical player depends on `graphical-session.target`, sets `DISPLAY`, and starts `field_player.py`. | The proposed `fs42-live-tv.service` must not inherit graphical dependencies. |
| `install/systemd/fs42-standby.service.template` | Starts a console-only server and conflicts with the physical player, cable box and OSD; the remote controller remains independent. | Reconcile console ownership and global standby with independent service stops. Do not make the existing physical remote power control stop unrelated browser sessions. |
| `api/manage.py` | Discovers active and enabled `fs42*` user units. Global restart/start use those lists; global stop prefers the standby unit. Uses `systemd-run` to hand off disruptive actions. | Add dedicated, allowlisted service controls and test both global and individual operations. The fallback to the physical unit in `_boot_units()` needs review for headless mode. |
| `docker/` | Container installation includes MPV and FFmpeg; the entrypoint initializes API authentication and executes the supplied command. | A headless or hybrid container needs explicit process ownership and shutdown behavior; systemd cannot be assumed. |

**Recommended boundary:** one public, authenticated console (normally port 4242); an optional Live TV backend reachable only through a local/internal transport; a separate physical player; and a single effective schedule-maintenance owner. The exact service topology and IPC contracts remain decisions for later Phase 1 tasks.

## 2. Scheduling and channel model

### Reusable components

- `station_manager.py`: configuration loading, station lookup by name/number, channel types and reload methods. Its Borg/shared state is process-local, so an independent service needs explicit refresh/invalidation when station configuration changes.
- `liquid_io.py`: shared SQLite schedule storage, indexed by station and time. `get_liquid_block_at()` reads a single block; `query_all_liquid_blocks()` handles guide time windows. Plans are stored as JSON alongside schedule bounds and catalog references.
- `play_point_query.py`: current physical-player lookup path, backed by the database rather than preloading schedules. Distinguishes missing, future, past and uncovered schedule periods. A streaming station returns a streaming plan instead of a scheduled block.
- `liquid_manager.py`: `play_point_in_block()` resolves the current plan entry and offset, and returns configured be-right-back media when a plan ends before its block. `LiquidManager` itself caches schedules in-process; prefer `PlayPointQuery` for live tuning.
- `block_plan.py`: `BlockPlanEntry` carries `path`, `skip`, `duration`, `is_stream`, `content_type` and `media_type`. The existing player computes `entry.skip + play_point.offset` for the first entry and uses the remaining planned duration, not necessarily the full file runtime (`station_player.py`, `_play_from_point`). These semantics preserve commercials, bumps and clipped programming.
- `api/summary.py`, `/summary/channels`: lightweight channel list with number, name, hidden flag and schedule availability. It does not expose media capability or viewer state.
- `api/schedules.py`, `/schedules/all`: batched guide projection with title and start/end timestamps, optionally metadata. Useful for listings, not sufficient for playback segment authorization.

### Schedule ownership and timing issues

- `field_player.py` instantiates `LiveScheduleAgent`; its daemon worker is owned by that process. It receives requests when a schedule is missing or expired, and performs configured top-ups and pruning. Without configured top-ups it only builds on demand; the standalone web console does not start that worker.
- `build_lock.py` already supplies a cross-process, per-station lock next to the configured database. `live_schedule_agent.py` rechecks schedule extents after acquiring it, and `api/build.py` uses it for catalog rebuild/reset operations. Reuse this lock rather than introducing another schedule generator or independent schedule database.
- Headless operation must retain periodic top-up/prune behavior and a way to request an on-demand build. Avoid duplicate workers in hybrid mode and do not block a browser request on a long build.
- Existing schedules use server-local, generally naive `datetime` values and the physical player calls `datetime.now()`. A browser must not substitute its own local time zone. Specify server-clock/UTC conversion at the API boundary and test DST, exact boundaries and reconnects without changing persisted schedule semantics casually.
- `get_liquid_block_at()` uses inclusive start/end bounds and chooses the latest start; guide window queries use overlap conditions. `play_point_in_block()` advances when an entry's end is reached. Preserve tested physical semantics first and explicitly test the last schedule instant, plan exhaustion and adjacent blocks in the viewer.
- A schedule rebuild may replace rows while a viewer is active. Playback plans and media references need a revision/expiry strategy; resynchronization should fetch the current authoritative block, not continue a stale plan indefinitely.

### Channel coverage

The station schema currently defines `standard`, `loop`, `streaming`, `guide`, `web` and `executable`. `StationManager.no_schedule` excludes guide, streaming, web and executable. Audio-only radio is a media capability (e.g. streaming `media_type`), not a separate schema type. MyFlix is a web-channel experience.

Standard/loop should use persisted plans. Streaming sources need a separate live-feed strategy (the current `build_stream_point()` starts its configured sequence at index 0, offset 0; it is not a shared wall-clock timeline). Guide and web channels need browser-aware handling; external embedding restrictions and executable channels require explicit supported fallbacks. Keep protected and hidden stations subject to existing configuration semantics; do not assume the guide's hidden flag is authorization.

## 3. Browser media delivery

| Existing component | Reuse opportunity / limitation |
| --- | --- |
| `api/media.py`, `/media/file` | Uses `FileResponse` for allowed project-relative media. Not a session-authorized schedule delivery endpoint and not intended to expose arbitrary external library paths. Its `safe_resolve()` uses a string-prefix containment check; do not copy that check as the viewer's trust boundary. |
| `api/media_browser.py`, `_browser_video_path()` / `stream_browser_video()` | Configured MyFlix library validation and real-path containment, GET/HEAD file delivery. These paths are scoped to MyFlix libraries rather than all scheduled programs, commercials and bumps. |
| `api/media_browser.py`, `_encode_ios_segment()` / `stream_ios_video()` | Existing six-second per-file HLS VOD segments, H.264/AAC encoding, timeouts, bounded semaphore of two and an in-process LRU cache (24 encoded segments). The playlist has `PLAYLIST-TYPE:VOD` and `ENDLIST`; not a live channel playlist. |
| `api/duration_cache.py`, `_probe_runtime_seconds()` | Existing duration lookup/probe infrastructure to evaluate for reuse. Duration alone does not determine browser codec support. |
| `install/requirements.in`, `docker/Dockerfile` | FastAPI, Uvicorn, FFmpeg Python wrapper already listed; Docker installs FFmpeg. Host binaries, optional WebSocket support, codec support and platform requirements still need validation. |

**Recommendations for later implementation:** resolve media from server-owned plan entries and issue opaque authorized references; do not accept arbitrary file or upstream URLs from the browser. Verify GET/HEAD, byte ranges and actual codecs against target browsers. Prefer compatible direct play, then remux/transcode as needed. For live HLS, expose a rolling bounded playlist or equivalent schedule-aware segment mechanism with timestamps and discontinuities; synchronize to the live edge after tuning and reconnecting. Cache by source identity/version, exact clip interval and rendition; distinguish shared segment work from access authorization. Bound and cancel jobs, enforce disk/memory budgets and coordinate FFmpeg limits with existing MyFlix workloads.

## 4. Viewer, remote and authorization boundaries

- `static/remote.html` currently calls `/player/channels/*`, `/player/status`, system volume and MPV controls. Introduce separate physical and viewer command adapters; preserve physical fallback behavior only in explicitly physical mode. A missing or expired viewer session must never issue a physical command.
- `fs42/fs42_server/auth.py` uses a configured shared API key and a signed session cookie; without a key, normal API access is allowed. `require_admin()` independently requires the key or valid cookie. This is not a role-separated household viewer system. Scoped viewer/remote credentials, an authorized pairing redemption path and explicit WebSocket authorization are required if a paired phone is to control only its viewer without acquiring global administrator access.
- `station_player.py` implements parental checks and unlock state locally for the physical player. A viewer cannot inherit or mutate that unlock; validate channel access for both tuning and subsequent segment delivery. Existing administrative media APIs remain separate trust boundaries.
- `static/common.js`, `guide_frame.html` and the guide API are reusable navigation/listing references; build a separate responsive viewer surface rather than embedding the physical output. Test browser capabilities; autoplay, programmatic volume, custom fullscreen overlays, external page embedding and TV remote keys cannot be guaranteed on all platforms.

## 5. Downstream dependencies and validation

| Priority | Requirement for later tasks | Existing regression coverage to preserve |
| --- | --- | --- |
| P0 | Single public web-console owner; physical IPC and headless schedule lifecycle | `test/test_manage.py`, `test/test_command_endpoints.py`, `test/test_live_schedule_agent.py` |
| P0 | Correct shared schedule lookup, boundaries and build locking | `test/test_play_point_query.py`, `test/test_play_point_gaps.py`, `test/test_build_lock.py` |
| P0 | Scoped credentials, paired-session isolation and parental enforcement | `test/test_api_auth.py` plus new viewer/media/remote integration tests |
| P0 | Secure schedule-derived media paths, segment access and process limits | `test/test_media_folders.py` plus new range, HLS, cache and transcode tests |
| P1 | Independent service controls, optional install/uninstall and headless/standby behavior | `test/test_manage.py` plus Linux systemd and Docker smoke tests |
| P1 | Device-specific playback and navigation | New desktop, iOS/iPadOS and representative smart-TV tests; actual devices required for claims of compatibility |

## Audit verification and scope boundary

Verified by reading the current working-tree service entry points, configuration/lookup code, database queries, playback logic, API routes, media encoder, remote controls, auth middleware, systemd templates, deployment scripts and existing regression test sources. The existing checkout contains unrelated local changes, including physical-player and MyFlix changes; this audit describes the working tree, not a clean upstream release.

Runtime tests could not be run from the available shell: the Python command resolves to an inaccessible Windows Store alias, and the bundled runtime lookup also failed. No claim of passing tests, streaming performance or device compatibility is made. This is a source audit; no runtime source, service files or configuration have been changed. The next task is to define backward-compatible Live TV configuration defaults and validation, not to begin service implementation ahead of the remaining foundation tasks.
