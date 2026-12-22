# Live TV backend foundation

The private headless backend is available as the `fs42.live_tv` Python package.
It does not import or start MPV, a graphical session, the physical command
queue, the public web console, or another schedule generator. It uses the
existing requirements (`uvicorn` and the `StationIO` configuration validator).

## Launch manually

From the FieldStation42 project directory, using the installed project Python
environment, set `live_tv.enabled` to `true` in `confs/main_config.json`
(preserve the other configuration properties). Then run:

```sh
python -m fs42.live_tv
```

With Live TV disabled or omitted, the command exits successfully without
creating a listener or endpoint file. Invalid configuration, unavailable
runtime permissions, a competing backend, or a server startup failure exits
nonzero. There is deliberately no public host/port or arbitrary upstream
argument. The public console continues to use its existing port. Configure
the runtime parent directory to prevent other users from replacing its
children; on POSIX the `runtime/live_tv` directory must be owner-only (0700).
On Windows protect the directory with the service account's ACL. Keep the
runtime directory out of static web serving and source control.

The private backend binds `127.0.0.1` on an OS-selected ephemeral port, obtains
exclusive ownership of `runtime/live_tv/service.lock`, and publishes the
instance credential and port atomically in `runtime/live_tv/endpoint.json`
during ASGI startup. Normal shutdown removes the endpoint file and releases the
lock; the lock file itself stays on disk. If killed abruptly, the next owner
replaces stale discovery and generates new credentials. Never print or share
the endpoint file. A successful private health request requires the instance
token, `gateway` actor, and request ID. To verify it without displaying the
token, run this from a separate Python session in the same project directory:

```python
import json
from urllib.request import Request, urlopen
from fs42.live_tv.discovery import read_endpoint

endpoint = read_endpoint()
request = Request(endpoint.base_url + "/internal/v1/health", headers={
    "X-FS42-Internal-Token": endpoint.token,
    "X-FS42-Actor": "gateway",
    "X-FS42-Request-ID": "local-health-check",
})
with urlopen(request, timeout=5) as response:
    health = json.load(response)
assert health["instance_id"] == endpoint.instance_id
print(health)
```

Health reports API version 1, the instance ID, server time and `degraded`
status, intentionally indicating that the process is reachable but viewing
is not yet implemented. Unknown/unsupported routes return errors, and all
WebSocket upgrades are rejected until the scoped handlers exist. Private
authentication is applied before route dispatch, does not accept forwarded
client addresses, and does not log access tokens or request URLs.

## Package boundaries

| Module | Responsibility |
| --- | --- |
| `fs42/live_tv/__main__.py` | `python -m fs42.live_tv` entry point |
| `fs42/live_tv/service.py` | Shared config loading, opt-in check, Uvicorn lifecycle |
| `fs42/live_tv/discovery.py` | Private loopback listener, discovery record validation and exclusive ownership |
| `fs42/live_tv/auth.py` | Private ASGI authentication, actor validation and JSON error envelope |
| `fs42/live_tv/app.py` | ASGI lifespan, health and private media route; extension point for subsequent API modules |
| `fs42/live_tv/media.py` | Current-plan authorization, opaque media references and bounded file/range delivery |
| `fs42/live_tv/clock.py` | One authoritative server-clock sample, UTC epoch milliseconds and local schedule lookup time |
| `fs42/live_tv/playback.py` | Internal scheduled-channel resolver backed by the existing SQLite `PlayPointQuery` and Liquid plans |
| `fs42/live_tv/recovery.py` | Lazy request-only schedule worker, bounded submissions and lifecycle |
| `fs42/live_tv/timeline.py` | UTC program and entry windows, source skip, live offset and plan expiry |

The [version 1 communication contract](LIVE_TV_SERVICE_CONTRACT.md) defines
all planned API operations. The internal resolver can now look up a configured
standard or loop station by channel number. Live callers must use
`ScheduleResolver.resolve_now(channel_number)`; the explicit-time
`resolve(channel_number, when)` is for internal queries and tests only. `PlayPointQuery.get_scheduled_play_point()` returns the Liquid block
and selected PlayPoint from a single database read; physical playback reuses
that same method. The result retains the persisted block plan and the effective
play point (including the shared gap fallback, if any). Treat these as
request-local read-only objects: no viewer state or duplicate schedule store
is maintained. Explicit-time lookups preserve the original schedule exceptions;
live lookups distinguish unavailable coverage as described below. Unscheduled stations are explicitly rejected by
this resolver. The objects contain private media paths and must not be returned
directly from an API.

### Authoritative server clock

The backend samples the host wall clock anew for every live lookup and health
response. The same integer UTC epoch millisecond sample is converted to the
host-local naive datetime used by SQLite and physical playback. The lookup
retains that original `server_time_ms`; never recreate it from a naive schedule
datetime or accept a client-supplied playback time. Host clock corrections
are honored on the next lookup; elapsed-time timers should use a monotonic
clock instead. Keep the backend and existing schedule generator on the same
host timezone and keep the OS clock synchronized.

DST follows the existing wall-clock schedule: a skipped spring hour is never
selected; both occurrences of a repeated fall hour select the same stored
wall-clock programming, while their UTC timestamps remain distinct. The
local-time fold is retained, but the existing naive SQLite schedule does not
encode distinct programs for each repeated hour.

### Media offsets and planned boundaries

A live lookup now carries an immutable `timing` value derived from the same
clock reading and selected shared PlayPoint. It contains program and entry
start/end UTC epoch milliseconds, intrinsic `source_offset_ms`, elapsed
wall-clock `live_offset_ms`, and exclusive `valid_until_ms`. Source seek is
the sum of both offsets; file runtime is not used to calculate a window.

Entry starts are calculated by adding the preceding Liquid plan durations,
using the same timedelta arithmetic as physical playback. The selected
entry ends at its planned end or the block end, whichever comes first.
Windows are half-open; the inclusive-only physical lookup at a terminal
block end yields no playable timing or entry. At a contiguous boundary the
shared query selects the next block. Fractional boundaries round up to the
first matching integer millisecond; offsets round down to avoid overshooting.

During daylight-saving transitions the program window is its contiguous
wall-clock occurrence in UTC, but an entry window ends at any intervening
UTC-offset transition. A new lookup is required there, even when the program
and entry are unchanged. The wall-clock live offset can jump forward or
repeat; it is relative to the original Liquid entry, not the truncated UTC
window. Distinct repeated-hour occurrences remain distinguishable in UTC.
The projection probes the host offset hourly and binary-searches detected
transitions, assuming real OS timezone transitions are separated by more
than one hour.

A gap returns no timing. When the existing query supplies its short-plan
be-right-back fallback, the effective entry begins at the current sample,
has its supplied zero live offset, and is capped by the block end. Invalid
timing raises `TimelineError` internally; the live resolver maps expected
plan and lookup failures to a safe technical difficulty state. Media delivery
is not implemented here. These are internal calculations, not a public viewer API.

### Commercials, bumps, clips and intermissions

Each playable lookup exposes an immutable internal `media` snapshot of
the selected shared plan entry: its index, content and media types, stream
flag, program title and timing. The source path is private and omitted from
its representation. Selection does not reorder entries, collapse repeated
source paths, skip commercials or reinterpret persisted content types.
Explicit intermission metadata is retained; the shared query's existing
be-right-back bump is identified as a fallback rather than a stored entry.

The timing includes an exclusive `source_end_ms` and
`remaining_media_ms`, derived from the clip offset and effective planned
duration, capped by the remaining authoritative UTC validity window. Stop
positions round down conservatively; a sub-millisecond remainder with no
playable whole milliseconds produces no media snapshot. A fresh lookup is
needed at the planned boundary or clock transition. Neither source file
runtime nor client clock extends a clip or shortens a scheduled break.

### Missing, expired and rebuilt schedules

Live lookup returns a private schedule state: `ready`, `missing`,
`expired`, `before_start`, `gap`, `unplayable` or `error`. Missing and expired
coverage (including the exact terminal end) return no block, point, timing
or media; request a build of the configured station without waiting for it.
Future-start schedules and interior gaps do not trigger builds: extending
the schedule cannot fill those holes. A lookup with an existing block but
no representable media window is unplayable, not an expired schedule.
Unknown and unscheduled channels still raise their original input errors.
Unavailable results suggest a one-second fresh lookup; `build_requested`
means only that this lookup queued work, not that generation succeeded.

The enabled backend owns one lazily started request-only
`LiveScheduleAgent`, stopped on service exit (including startup/serve
failure). It uses the existing station build lock, bounded catch-up and
ten-minute worker cooldown. It never acquires the periodic maintenance
lease, prunes or tops up. Submissions are nonblocking with a bounded
64-message queue, bounded pending jobs and a five-second per-station
monotonic submission throttle. Saturation or worker failure leaves the
lookup unavailable; later lookups retry. The console/physical maintenance
owner continues operating as before.

Every live relookup samples the host clock and reads the shared SQLite
schedule again; it never uses a previous media descriptor. For an existing
block, `schedule_revision` is a process-local keyed digest of the station,
block type, bounds, program title, ordered persisted plan and configured
fallback. It is stable as playback advances or equivalent rows are rewritten,
and changes when playback-relevant plan content changes. Missing coverage
has no revision. A reset or rebuild can be detected on the next lookup;
downstream viewer/session and media authorization must revalidate the
revision before reusing a plan. No push invalidation, viewer status UI or
media authorization is implemented by this task.

### Off-air and technical difficulty states

The same live lookup carries a contract-compatible status and optional
fixed diagnostic code, separate from its internal schedule state. These
are internal results for later viewer handlers, not a public route.

| Condition | Status | Diagnostic code |
| --- | --- | --- |
| Valid ordinary entry, including shared BRB fallback | playing | none |
| Configured off-air block or scheduled off-air autobump | off_air | SCHEDULED_OFF_AIR |
| Future schedule or interior gap | off_air | SCHEDULE_BEFORE_START / SCHEDULE_GAP |
| Missing or expired coverage awaiting recovery | building_schedule | SCHEDULE_MISSING / SCHEDULE_EXPIRED |
| Ordinary block with no playable entry | technical_difficulty | NO_PLAYABLE_ENTRY |
| Unrepresentable fractional tail with valid timing | tuning | ENTRY_BOUNDARY |
| Schedule database or I/O failure | technical_difficulty | SCHEDULE_READ_FAILED |
| Malformed plan or invalid timing | technical_difficulty | INVALID_PLAN |
| Runtime failure during schedule resolution | technical_difficulty | SCHEDULE_RESOLUTION_FAILED |

Off-air identity is based on the persisted LiquidOffAirBlock type, or the
scheduler's LiquidWebBlock with its exact Offair title. An ordinary show
with the same title remains ordinary programming. Preserve sign-off clips,
off-air pattern media and generated autobump entries with their original
shared timing, revision, and private source references. A scheduled off-air
block can also have no media (the viewer can later present an idle slate).
A short-plan BRB fallback is not automatically off-air. No new files,
standby asset substitution, browser exposure of autobump URLs, or media
inspection occurs here.

On lookup/plan failure, return a fresh clock-stamped result without a stale
block, media, point, timing or revision. Fixed diagnostics do not include
exception messages or paths. Do not request a build for a malformed plan,
database error, or intentional off-air. Requery after the one-second
retry hint (or at the fractional timing boundary); recovery uses the
new current time and schedule. Unknown/unsupported channel validation and
explicit-time query exceptions are unchanged. A missing or expired schedule
remains in building_schedule even if a request is throttled: this means
waiting for coverage, not confirmation a worker is currently building.

### Authorized source media and HTTP ranges

The backend implements private GET and HEAD
`/internal/v1/viewers/{viewer_id}/media/{media_id}`, matching the manifest.
It requires the existing private loopback token, viewer actor, request ID,
and exactly one scoped viewer session token. The media route is the only
new HTTP route; admission, sessions, cookies and gateway forwarding are
separate tasks. The default backend has no viewer registry yet and fails
closed (401). Tests inject an explicit trusted authorizer.

The future session registry supplies a callable
`authorize_viewer(viewer_id, token_bytes)` to `create_app`. It must
check the token digest, active viewer, current tune, parental policy,
admission/blocking and revocation, returning `ViewerMediaContext`
(viewer ID, channel, playback revision, expiry) or None. This is an internal
trusted interface, not a new HTTP endpoint or client-provided context.
`app.app.media_delivery.issue(viewer_id, token_bytes)` authenticates and
resolves the current schedule before returning an opaque reference and
same-origin future gateway URL. It does not create or tune a viewer.

Each media GET/HEAD, including conditional requests, repeats authorization
and resolves the live entry from the shared authoritative clock and SQLite
plan. The process-keyed opaque ID binds viewer, playback revision, channel,
schedule revision, selected entry, source offset, UTC validity window and
file identity/version. It changes on rebuild, entry changes, source changes
or instance restart, and is stable as seek advances inside one entry (including
the shared BRB fallback). A previous reference cannot grant access to a new
plan or another viewer. The current session expiry and plan expiry are
checked independently; no raw source or token is embedded in the URL.

No file path, upstream URL, query parameter, or renderer is accepted from
the client. Only the current plan supplies the source. The local file must
resolve to a regular file with an allowlisted video/audio/image extension.
Trusted absolute library paths and symlinked media are supported; relative
paths resolve against the project, reject parent traversal and device/URL
references. The opened descriptor must match the selected file identity
before bytes are sent. Stat metadata is used as the version, not a codec
probe. Streams, synthetic web/autobumps, unsupported files and missing
sources return a safe 503; there is no arbitrary upstream proxy.

Responses: full 200, single byte range 206 (closed, open-ended, suffix,
clamped end), unsatisfiable/malformed or multi-range 416 with
`Content-Range: bytes */size`. Unknown range units are ignored; HEAD
returns matching headers without a body, including errors. ETag and
Last-Modified validators support 304/412 conditions; a matching strong
ETag If-Range enables partial delivery. Weak/date If-Range validators
conservatively fall back to full 200. Content-Length, Content-Range,
Accept-Ranges, a fixed media MIME type, private/no-store and nosniff
are supplied as applicable. No path or exception detail is returned.

Reads use at most 256 KiB chunks and ASGI backpressure, with a 15-second
write idle timeout and disconnect cleanup. Viewer policy, playback revision,
file identity and plan expiry are checked before and after reads; a fresh
schedule recheck occurs at least every second while progressing. Revocation
or a changed plan interrupts the transfer rather than completing a stale
response. Local filesystem operations run in worker threads; OS-level
filesystem stalls are not hard-cancelled by the write timeout.

This route authorizes raw bytes of the currently scheduled source file,
not an independently encoded time slice. It cannot enforce time-level
clipping or protect other portions of an authorized source by byte range;
the existing timing descriptor still defines the playback window.
The task 15 preparation interface below adds compatible representations;
HLS,
browser playback/slates, viewer/session admission, client media failure
handling, bandwidth limits, remote routes, diagnostics beyond private
health, public gateway and systemd remain separate tasks. Do not enable a
public reverse proxy to this backend directly.

## Authorized source metadata (task 14)

The internal synchronous `MediaDelivery.probe(viewer_id, token_bytes, media_id)`
uses the same source selection and open-descriptor identity as media delivery.
It checks viewer authorization, authoritative schedule/entry revision and
validity both before cache access and after lookup, including cache hits.
Call it on a worker thread from async request handlers. No new HTTP endpoint
or user-controlled path is provided.

FFprobe (already used by catalog and media browser) reads only selected fields
from an authorized local file: recognized container aliases, stream indices,
codec names and types, profiles, video pixel format/dimensions, audio channels
and sample rate, default/attached-picture dispositions, and durations in
milliseconds. Container duration takes precedence, then the longest known
audio/video stream duration excluding attached pictures. Unknown duration is
None, not zero or the planned block duration. The result does not change
Liquid plans, source offsets, clipping, validity windows or server clock.

The process-local 256-entry LRU shares immutable results for identical
canonical paths and full stat identities (device/inode/size/mtime/ctime).
File changes miss the cache; identities are checked on the open handle and
current path before and after lookup. Two concurrent distinct probes are
allowed; same-key requests coalesce. Failures retry after five seconds;
busy/stale requests are not cached. FFprobe has a 15-second timeout, a
256 KiB output cap, 64-stream limit, selected demuxers and file-only protocol;
no playlist/concat or image-sequence probing. Linux with procfs uses the
verified open descriptor; other hosts probe the resolved path and check
identity before/after (not an atomic defense against transient path swaps).
Missing FFprobe, malformed output or busy capacity returns a safe 503;
changed source/revision requires a fresh media reference. Raw GET/HEAD
does not depend on FFprobe. There is no disk cache or public metadata
contract.

## Compatible media delivery (task 15)

The internal synchronous MediaDelivery.prepare(viewer_id, token_bytes,
media_id) takes only the opaque source reference issued for the authorized
current viewer. It probes through the task 14 cache, chooses a representation,
and returns a DeliveryReference with mode, MIME type, opaque media URL,
source interval, UTC anchor, rendition-relative seek and plan expiry.
Call it on a worker thread. The future viewer registry must publish the
prepared reference rather than the internal raw source reference.

The fixed baseline is progressive MP4 with conservative H.264 8-bit
baseline/main/high video and AAC-LC mono/stereo audio; compatible MP3 and
verified static PNG/JPEG can also play directly. Actual FFprobe container
aliases, stream types, codecs, profiles and dimensions are considered along
with the suffix. Only compatible whole files with known container duration
and no extra tracks qualify for raw direct play (except still images).
Compatible selected audio/video tracks in a different container or with
extra tracks are copied into fragmented MP4. Stream-copy is never used for
a scheduled time clip: nonzero source start, truncated source end, unknown
duration or incompatible streams use FFmpeg H.264/AAC transcoding with
accurate input seeking and an output duration cap, not keyframe-only cuts.
Default streams are selected, ignoring cover art; no subtitle or alternate
audio selection is implemented here. Animated image conversion is not
supported by this preparation interface. The baseline is not a comprehensive
browser capability test; quality and capabilities are later tasks.

The selected UTC occurrence defines the clip (including a clock-offset
discontinuity); the current live seek is recalculated after preparation
from the authoritative clock and the returned anchor. The source end is
bounded by the planned interval and known file duration; the schedule itself
is never modified. FFmpeg's actual media boundaries are quantized to frame
and audio-packet boundaries; no claim of sample-exact clipping is made.

The renderer invokes fixed FFmpeg arguments without a shell, allows only
local selected demuxers, uses the open source descriptor on Linux with
procfs and checks identity on other hosts, maps selected streams only,
strips metadata/chapters and discards stderr. It checks current viewer,
source and schedule before, during and after generation; a revoked or
stale plan is never published. Non-success, timeout, empty or structurally
invalid MP4, missing executable, or busy capacity fails safely instead of
falling back to an incompatible or unclipped source. The source path fallback
on non-procfs hosts has the same transient path-swap caveat as probing.

One in-process render runs at a time, with a 45-second deadline and 64 MiB
output ceiling. Completed representations have unique, viewer-bound IDs,
and the in-memory LRU retains at most 16 representations and 128 MiB
(excluding in-flight output and actively served responses); no disk files
are created. Expired entries are pruned on access; eviction requires a fresh
prepare. This intentionally bounded progressive foundation cannot guarantee
large-file or real-time conversion; shared transcodes, configured limits,
HLS, adaptive quality and client recovery are separate tasks. The output
uses fragmented MP4 and byte-range serving, not an HLS playlist; actual browser
seek and codec support require device verification.

The same private GET/HEAD route serves prepared bytes via the existing
range/validator/no-store implementation, with a representation-specific
ETag and source/session/schedule identity checked throughout streaming.
Another viewer or old schedule cannot use the prepared ID. Raw authorized
source delivery remains intact for task 13 callers. No new public routes,
HLS playlists, viewer admission or gateway exposure are added.

## Test

```sh
python -m unittest test.test_live_tv_clock test.test_live_tv_timeline test.test_live_tv_service test.test_live_tv_contract test.test_live_tv_playback test.test_play_point_query test.test_live_tv_recovery test.test_live_schedule_agent test.test_live_tv_media test.test_live_tv_probe test.test_live_tv_rendition -v
```

Tests include the actual local socket and process ownership/crash recovery,
ASGI health/authentication/lifespan, CLI/config integration, contract checks,
and temporary SQLite schedules checked against the physical play-point query.
The real Uvicorn HTTP test requires installed Uvicorn; POSIX permission tests
run only on POSIX. The real WAV probe test requires FFprobe on PATH; actual conversion tests require FFmpeg and FFprobe. These tests do not demonstrate playback or device support.
