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
browser capability test; task 17 adds quality policy below.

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

The original foundation allowed one in-process render at a time, with a 45-second deadline and 64 MiB
output ceiling. Completed representations have unique, viewer-bound IDs,
and the in-memory LRU retains at most 16 private bindings, 16 distinct byte
objects and 128 MiB (excluding in-flight output and actively served responses);
no disk files are created. Expired bindings are pruned on access; eviction
requires a fresh prepare. Task 24 shares compatible completed bytes while
retaining separate bindings. This intentionally bounded progressive foundation
cannot guarantee large-file or real-time conversion; configured limits and
adaptive quality are separate tasks. The progressive output
uses fragmented MP4 and byte-range serving, not an HLS playlist; actual browser
seek and codec support require device verification.

The same private GET/HEAD route serves prepared bytes via the existing
range/validator/no-store implementation, with a representation-specific
ETag and source/session/schedule identity checked throughout streaming.
Another viewer or old schedule cannot use the prepared ID. Raw authorized
source delivery remains intact for task 13 callers. No new public routes,
viewer admission or gateway exposure are added by task 15.

## Entry-scoped HLS playlists and shared segments (task 16)

The internal synchronous MediaDelivery.prepare_hls(viewer_id, token_bytes,
media_id) takes the current authorized raw source reference, uses the same
probe cache, UTC occurrence, clip and default stream selection as task 15,
and returns an HLSReference (opaque playlist URL, source window, UTC anchor,
rendition-relative seek and validity). Call on a worker thread. It does not
change the schedule or pre-render the entire entry. Unknown-duration sources,
still images and unsupported/unplayable sources fail safely; direct play
remains available for compatible media and static slates.

Private GET /internal/v1/viewers/{viewer_id}/hls/{media_id}/index.m3u8 serves
an immutable entry-scoped media playlist, not an indefinite sliding live
playlist. Each six-second planned interval (shorter final interval) has
a viewer-bound opaque ID and relative segments/{segment_id} URI, with no
source path, token, query string or external URL. The VOD playlist includes
target duration, media sequence, independent segments, UTC program date-time,
discontinuities between independent timestamp domains, and ENDLIST.
The future client uses the live seek/anchor and replaces the plan at the
authoritative entry boundary. A playlist is limited to 2048 segments.

GET/HEAD /internal/v1/viewers/{viewer_id}/hls/{media_id}/segments/{segment_id}
generates the requested interval on demand, reusing the local-only,
accurate-seek H.264/AAC conversion settings and selecting MPEG-TS output.
Independent encoding avoids keyframe-only stream-copy boundaries; actual
media durations are frame/packet quantized and the playlist advertises the
planned durations. Frame-accurate playback, discontinuity handling and
decoder interoperability need real FFmpeg and browser testing. TS packet
framing is checked before publishing the result. No multi-quality variant,
track selection, remote URL or HLS client is implemented.

The same HTTP range/conditional/no-store implementation serves segment bytes,
with the ETag derived from actual bytes. Every playlist and segment request
authenticates the viewer, opens the current verified source, and matches the
plan to the current schedule and playback revision before cache access.
The source and authorization are rechecked during generation and transfer.
Plan references expire at their schedule boundary. Invalid or cross-viewer
IDs cannot read a shared segment. A client disconnect interrupts generation
and waits for its worker before closing the verified descriptor.

The in-memory shared LRU keys completed bytes by canonical source path,
full file identity, exact source interval, default stream indices and
encoding profile version, not viewer or schedule ID. Compatible concurrent
requests coalesce; each waiter checks its own authorization. A cancelled or
revoked producing request fails its waiters with a retryable error rather
than publishing stale bytes. Task 24 retains these independent authorization
checks and applies the same coalescing pattern to progressive renders. The initial bounds are 64
playlist references, 512 cached segments / 128 MiB retained, two concurrent
distinct segment renders, 8 MiB per segment and a 30-second render timeout
(excluding bytes held by active responses). No persistent files or public
gateway exposure are added; admission, browser recovery and automatic
adaptive multi-rendition HLS remain later tasks.

## Quality selection and compatible audio (task 17)

The trusted ViewerMediaContext now carries quality (auto, 480p, 720p,
1080p, 1440p, 2160p, original), a per-viewer max_resolution ceiling
(default original), and audio_only (default false). These are validated
at the authorization boundary; no media URL/query option can choose
encoder parameters. The validated service live_tv max_resolution and
max_bitrate_kbps settings reach MediaDelivery at startup. No viewer
session registry or public set_quality command is introduced yet.

The selected resolution cannot exceed the server or viewer maximum.
Auto chooses the smallest preset containing the source dimensions within
those ceilings (unknown dimensions use the ceiling). Manual selection
sets an upper bound, not a request to upscale. Original disables the
resolution cap only when both ceilings permit it. Compatible complete
sources may direct-play or remux if their video fits the cap; smaller
caps force transcoding. Verified static image slates remain direct assets.
The profile preserves aspect ratio and uses even dimensions for H.264.
Progressive and HLS references include the effective quality name and
audio-only flag; no adaptive master playlist is generated.

| Quality ceiling | Target maximum dimensions | Video encoding target |
| --- | --- | --- |
| 480p | 854 x 480 | 1200 kbps |
| 720p | 1280 x 720 | 2500 kbps |
| 1080p | 1920 x 1080 | 4000 kbps |
| 1440p | 2560 x 1440 | 7000 kbps |
| 2160p | 3840 x 2160 | 12000 kbps |
| original | Uncapped | 12000 kbps |

For transcoding the configured bitrate target limits the video and AAC
encoding budgets; AAC defaults to up to 128 kbps, stereo, 48 kHz,
low-complexity profile. Existing AAC-LC mono/stereo at 44.1/48 kHz can
be copied, as can compatible whole-file MP3. Incompatible default audio
(e.g. AC-3, multichannel AAC, PCM or unsupported sample rate) is converted
instead of switching to another track. Audio-only viewers receive the
default audio without video; sources without audio fail safely when
audio-only is requested. Video with no audio remains silent. This is
a codec compatibility heuristic, not a guarantee for every device.
The bitrate values are encoder targets, not strict bandwidth enforcement;
direct/remux source rates, segment overhead, global bandwidth and live
resource budgets are handled in later tasks.

The quality choice, per-viewer ceiling, audio-only flag and server policy
are bound into opaque revision-sensitive source references. A changed
selection makes old representations stale even if a registry has not yet
incremented the playback revision. Reprepare against the same authoritative
clock and source window; no schedule mutation, restart from the beginning,
or change to planned programme timing. Shared HLS bytes additionally key
on the effective resolution and encoding bitrates (unused video/audio
parameters do not affect the key). Identical source interval and encoding
profile still share bytes across viewers; different profiles cannot reuse
incompatible segments. Subtitle and explicit alternate audio-track
selection, browser quality controls, admission, adaptive bandwidth
estimation and client failure handling remain separate tasks.

## Test

```sh
python -m unittest test.test_live_tv_clock test.test_live_tv_timeline test.test_live_tv_service test.test_live_tv_contract test.test_live_tv_playback test.test_play_point_query test.test_live_tv_recovery test.test_live_schedule_agent test.test_live_tv_media test.test_live_tv_probe test.test_live_tv_rendition test.test_live_tv_hls test.test_live_tv_quality -v
```

Tests include the actual local socket and process ownership/crash recovery,
ASGI health/authentication/lifespan, CLI/config integration, contract checks,
and temporary SQLite schedules checked against the physical play-point query.
The real Uvicorn HTTP test requires installed Uvicorn; POSIX permission tests
run only on POSIX. The real WAV probe test requires FFprobe on PATH; actual conversion tests require FFmpeg and FFprobe. These tests do not demonstrate playback or device support.


## Subtitle and audio track selection (task 18)

The internal authorized `MediaDelivery.tracks(viewer_id, token, media_id)`
returns audio/subtitle stream indices, codec, sanitized language, default and
forced flags, and a selectable flag from the existing file-identity probe cache.
Audio defaults to the existing preferred stream; a trusted viewer context can
select a specific audio index. Subtitle defaults to off (including forced tracks)
and an explicit supported embedded text index enables WebVTT. Wrong-kind,
unknown, or unsupported indices fail closed. Selected audio is mapped alone
and converted to compatible AAC when needed. The resolved track indices and
optional subtitle URL are returned with progressive and HLS references.

The subtitle sidecar uses the same source window and authoritative seek/anchor
as the A/V rendition: overlapping cues are clipped and rebased to zero;
styling is discarded and text escaped. The fixed file-only FFmpeg input,
one concurrent extraction, 15-second deadline and 1 MiB output limit bound
work; at most 64 private sidecars remain in the process-local LRU until entry
expiry/eviction. Every GET/HEAD checks viewer, revision, current file identity
and track preferences before cache access. A change of either preference
invalidates old URLs; audio affects the shared segment key, subtitles do not.
No external subtitle files, bitmap/OCR, forced auto-enable, burn-in, HLS
alternate-rendition playlist, viewer command or browser UI is introduced.


## Buffering and media failure recovery (task 19)

The private recovery endpoint accepts a bounded report from the current
authorized viewer. It never trusts a client timestamp, seek position, failed URL
or path; it resolves the current scheduled entry using the same clock, revision,
and source/file authorization as normal media delivery. The resulting plan
uses a fresh rendition-relative live seek, not a paused position. Buffering
prefers lazy HLS; persistent buffering or a repeated media error can try the
other compatible transport. Both transports retain all trusted track and
quality choices. New HLS plans reuse valid shared segment bytes; failures do
not cache invalid output or evict unrelated viewers' data.

A per-viewer gate permits one active recovery, at most two global recoveries,
and a bounded 256-viewer retry history, with 1/2/4/8/15-second monotonic
backoff (reset after 60 seconds of inactivity). No busy retry loop, global
cache flush or schedule rebuild for a codec/network failure. For missing or
expired schedules, existing resolver/build requests provide building_schedule;
off-air and technical difficulty return explicit safe states without an old
plan. Revocation, tune/preferences changes and expired windows invalidate
the result. The internal request is bounded, and disconnect signals the
existing preparation checks to stop work. HTTP 429 includes retry_after_ms.
No viewer admission, heartbeat, browser UI or automatic browser event listener
is implemented here. The later player should report sustained buffering
rather than every waiting event, honor the returned delay, refresh current
state on 409, stop on 401/403, and attach only a fresh plan with authoritative
seek. A null plan must clear stale playback rather than retry stale bytes.

## Unique authorized viewer sessions (task 20)

The private backend accepts `POST /internal/v1/viewers` from the authenticated
`admission` actor. A bounded `ViewerCreate` JSON object can include an explicit
configured standard/loop channel, device name, and capability hints. Omitting
the channel creates an untuned viewer. Each admission reserves its own in-memory
slot, with a random viewer ID and independent 256-bit credential; only the
credential digest is retained. The private 201 response includes initial state,
heartbeat interval, server-clock expiry and cookie issuance material, and must
never be forwarded verbatim to a browser.

The scoped `GET /internal/v1/viewers/{viewer_id}/state` and existing media and
recovery routes authenticate against that exact viewer. The admission snapshot
has revision zero and no prepared plan. An unlocked viewer with an initial
channel can use existing recovery to resolve and prepare the current live entry;
admission itself does not start a transcode or generate schedules. Locked stations
cannot issue media or recover playback. `allow_new_connections`, `max_viewers`
and `session_timeout_seconds` come from the existing Live TV configuration.
Expired slots are reclaimed on admission; expired credentials are rejected, and
backend restart discards all sessions. Task 22 adds rolling heartbeat expiry.

Public console gateway/cookie issuance, pairing and administrative session
controls remain separate tasks. See tasks 21 and 22 below for tuning and liveness.
Do not expose this private API directly to browsers.

## Independent viewer tuning (task 21)

The private `POST /internal/v1/viewers/{viewer_id}/commands` route accepts
the authenticated viewer's `tune`, `channel_up`, `channel_down` and `previous`
commands using the version-1 Command/CommandResult contract. State reads expose
the viewer's current/previous channel, state version, playback revision and
event sequence. Unknown or unsupported targets fail without changing state;
channel up/down traverse visible scheduled channels in numeric order and wrap.
Explicit tune can select a configured hidden channel; locked channels show the
locked state without granting media access. Previous swaps the last two distinct
channels; re-tuning the current channel retains the previous channel.

Each accepted tuning operation advances the playback revision and clears the
plan (status tuning or locked). Existing recovery resolves the new channel at
authoritative server time using that revision; old media URLs and recovery
requests cannot authorize the new playback. Nothing changes the physical player,
other viewers, or the authoritative schedule. Neither tuning nor state reads
refresh session expiry. Command deduplication is scoped to the authenticated
viewer and retains up to 128 successful acknowledgments for 60 seconds;
capacity exhaustion safely rejects new commands rather than evicting live retry
history. Identical retries return the original acknowledgment; changed payloads
or stale revisions return 409. Remote, WebSocket, non-tuning actions and the
public gateway remain later tasks.

## Viewer heartbeats, expiry and reconnection (task 22)

`POST /internal/v1/viewers/{viewer_id}/heartbeat` authenticates the viewer actor
and its scoped credential before parsing the bounded Heartbeat JSON object,
then rechecks authorization atomically when renewing the lease. A successful
heartbeat returns the current ViewerState with fresh server time and expiry
(`server_time_ms + session_timeout_seconds * 1000`). Only heartbeats renew the
lease: state, commands, media and recovery do not. The backend retains the
last heartbeat time and bounded, validated diagnostics; browser position,
sequence and revision reports never change the channel, playback revision,
schedule or live seek. Reports for a stale revision do not replace current
diagnostics. Tuning clears old playback diagnostics. An expiry change advances
the state version and event sequence, not playback revision.

Expiry is checked at authorization and admission and periodically reaped by
the ASGI lifespan worker. A monotonic idle deadline additionally prevents a
backward server-wall-clock correction from extending a session. The worker
stops on shutdown; expired credentials cannot be renewed. An expired or unknown
credential receives the existing generic 401; there is no resurrection or
cross-instance replay. The server retains only the credential digest. The
future gateway can refresh its existing scoped cookie to `expires_at_ms` from
the successful private response, without returning the token in ViewerState.

Reconnection within the lease uses the same viewer ID and scoped credential
with GET state or POST heartbeat, preserving independent tuning, previous
channel and current revision; use the existing recovery endpoint at that
revision to resolve the current server-time plan, not the browser's last seek.
After expiry or backend restart, recreate through admission with a new ID and
credential and optionally the desired initial channel; never replay an old
session's commands. Browser cookie handling, heartbeat scheduling/backoff and
WebSocket transport are deferred to the gateway and Watch TV UI tasks.

## Concurrent viewing across channels (task 23)

Each admitted viewer remains independently tuned to its requested channel.
Viewer operations serialize only against other operations for the same viewer;
the brief registry lock protects admission, membership, expiry and atomic
publication of state. Slow policy checks do not hold that global lock. Before
returning authorized state/media or committing a heartbeat or tune, the registry
rechecks the live record and both expiry clocks, so a reaped session cannot be
resurrected by an in-flight operation.

The schedule resolver initializes shared station configuration and SQLite query
infrastructure once, under a first-use lock. Independent channel lookups then
run concurrently using the existing per-operation database connections and
authoritative clock, without a shared current-channel cursor. The existing
viewer-scoped media IDs, playback revisions, recovery permits and delivery
checks remain in force: tuning or expiring one viewer cannot revoke another
viewer's plan. Concurrent requests remain subject to existing bounded probe,
recovery, rendition and HLS work limits; task 24 adds progressive sharing and
expanded resource-budget controls remain a subsequent task.

## Shared compatible transcodes and cached segments (task 24)

Progressive remux/transcode bytes are now reused across authorized viewers,
including different channels with the same source window. The private cache key
contains canonical source path, verified file identity, rendition format and
profile version, exact source interval, selected video/audio stream indices and
effective encoding parameters. Subtitle sidecars and viewer timing are not part
of the encoded audiovisual bytes. HLS keeps its separate, equivalent segment
key with exact segment interval and TS profile. Different sources, clips,
tracks, quality parameters or output formats do not share work.

Compatible concurrent requests wait for the same in-flight render while
checking their own credentials, revision, source and schedule. An unauthorized
waiter stops independently; producer failure, cancellation or revocation never
publishes partial bytes or exposes the producer's error to other viewers.
Still-authorized waiters receive the existing retryable recovery outcome and
may retry. The initial one-progressive-render and two-segment-render limits are
replaced by the shared configured A/V transcode budget in task 25.

Each preparation still generates its own opaque viewer-bound URL, current
server-time seek, expiry, revision association and optional subtitle URL.
Cached bytes confer no authorization. A tune or expiry invalidates only that
viewer's old binding; another still-authorized viewer can continue. Progressive
shared bytes count once toward the existing LRU budget; evicting bytes removes
their bindings, never substitutes a new representation under an existing URL.
Expired bindings are removed independently of retained reusable bytes. No
public cache keys, persistent cache, shared credentials or new API are added.

## Configured resource limits (task 25)

The backend applies the validated `live_tv` startup settings, without changing
the physical player or the schedule. The registry checks `max_viewers` and
`allow_new_connections` atomically on admission, reclaiming expired leases.
Heartbeats keep only their own viewer slot alive. No extra session is admitted
when capacity is full; the existing `VIEWER_LIMIT` response is retained.

`max_bitrate_kbps` and `max_total_bandwidth_kbps` now enforce per-viewer and
aggregate media-body egress budgets in addition to the existing encoding target.
Thread-safe token buckets use monotonic elapsed time and decimal kilobits per
second. All of one viewer's concurrent media, range, HLS and subtitle requests
share a bucket. Both buckets must permit a debit atomically; bursts are bounded
to one chunk (at most 256 KiB) or one second of capacity, whichever is smaller.
HEAD, no-body conditional responses and unauthorized requests consume no media
budget. Before response headers, bounded wait failure returns retryable 429
`BANDWIDTH_LIMIT` with `Retry-After`. During transfer, debit before sending each
chunk, recheck viewer/session/source authorization after pacing, and terminate
on disconnect, expiry or the existing idle timeout rather than silently
truncating a successful response. The limits count ASGI response-body bytes,
not HTTP/TLS headers, TCP retransmissions, unrelated console traffic or the
physical player. They are not a guarantee of hardware/network capacity.

`max_concurrent_transcodes` is one process-wide nonblocking A/V render budget
shared by progressive transcodes and HLS segment encoders. A cache hit or
compatible in-flight waiter does not consume another permit. Capacity failure
returns retryable 429 `TRANSCODE_LIMIT` with `Retry-After`; permits are released
on success, failure or cancellation. A zero limit disables A/V encoding; HLS
preparation is denied and recovery selects progressive direct play/remux only.
Remuxing remains independently bounded to one job; subtitle extraction and
metadata probes retain their own original bounded work limits. Existing
producer-cancellation retry behavior remains unchanged.

`segment_cache_mb` controls retained HLS segment bytes (MiB, 1024² bytes); the
existing 512-entry LRU and 8 MiB per-segment output ceiling also apply. An
individual valid segment larger than the retention budget may be served to
the authorized request and compatible waiters without caching it. Progressive
rendered bytes retain the separate 128 MiB/16-artifact and 16-binding caps and
64 MiB output ceiling; subtitle and metadata caches remain independently
bounded. In-flight output and active response buffers are outside retained
cache accounting. All limits apply to the single backend process; changing
startup resource settings requires backend restart until config reload is
implemented. No admin diagnostics or public gateway changes are included.

### Static Watch TV page (task 26)

The console static mount serves `/static/watch_tv.html`, with the existing
default console theme and local `watch_tv.css` and `watch_tv.js` assets.
The standalone page has a responsive player/channel-area shell, accessible
disconnected status, empty channel list and a hidden, source-free video
element. `window.fs42WatchTV.renderStatus(status)` renders the documented
viewer status enum without accessing network or storage; unknown values fall
back to disconnected. No viewer session, media request, tuning, navigation
integration, or device-specific controls are introduced here. Those remain
separate subsequent tasks.

### Console navigation (task 27)

The shared console menu shows **Watch TV** when `live_tv.enabled` is true,
independently of the physical player's queue connection. A read-only
`GET /summary/features` returns only `live_tv_enabled` (a boolean); it is
public like the Home page and is not cached. An unavailable or older server
without this endpoint leaves Watch TV hidden without suppressing Remote.
The link opens `/static/watch_tv.html` under existing console authentication
rules; the feature flag is discovery only, not a viewer authorization grant.
No playback, admission, gateway, or remote commands are added in this task.

### Player and channel browser (task 28)

Watch TV connects explicitly, creates a separate viewer for each page, lists
visible scheduled channels under scoped authorization, and uses revision-checked
tune/previous commands. The viewer gateway forwards only the implemented viewer
subset of the v1 manifest to the discovered, instance-checked loopback service.
It keeps credentials in path-scoped HttpOnly SameSite=Strict cookies (Secure on
HTTPS), checks same-origin mutations, and streams authorized media/ranges without
buffering complete responses. Admission uses existing console authentication.
Native HLS is used when supported; other browsers request progressive media.
Playback seeks and plan boundaries use recovery's server-time anchor and a
monotonic client elapsed clock. Heartbeats renew the lease independently of
media preparation; expiry creates a fresh viewer and retunes, not a replay of
old commands. Disconnect revokes the viewer; abandoned tabs expire on the server.
The page holds only the viewer locator in memory (reload starts a fresh viewer
to avoid copying a duplicate tab's session). Device-specific controls, guide,
remote pairing, administration and additional channel types remain deferred.

### Adaptive Watch TV layouts (task 29)

The existing Watch TV player, buttons and channel browser use one responsive
layout; resizing or rotating the viewport does not recreate the video element,
change the viewer session, or send any command. Phones stack player and channels
with full-width Connect and 44 CSS-pixel minimum controls; portrait tablets use
a two-column channel grid. Landscape tablets, desktop and short landscape phones
place the browser alongside the player with an independently scrollable channel
rail. The video is contained within the player without cropping, including on
short viewports. Large landscape windows (or qualifying smaller non-pointer
landscape displays) use larger controls and type with safe screen margins for
TV-distance viewing. These are CSS viewport/input heuristics, not hardware
detection or user preferences. Automated Chromium geometry checks cover empty
and populated channel lists at representative phone, tablet, desktop, 1080p and
4K viewports, including long channel names and reachable final channels. This
does not establish support on particular physical TVs or mobile browsers;
directional navigation, UI scale preferences and actual device certification
remain separate tasks.

### Scheduled program information and guide (task 30)

The existing authenticated viewer channel response additionally carries a
read-only guide snapshot for the visible, supported channels. The same persisted
Liquid schedule supplies current and upcoming titles and station-local schedule
times (three-hour window, at most twelve blocks per channel). Locked channels
expose no program metadata; hidden channels are excluded. Queries project only
title/type/time columns, never media paths, plans or catalog content; this does
not generate schedules, renew leases, tune, or prepare media. Missing or failed
schedule reads leave discovery usable. The response is scoped to viewer,
instance and playback revision and includes one authoritative clock sample.
Successful recovery additionally projects the selected program title, schedule
revision and UTC program bounds from the same validated media selection.
Watch TV uses that program preferentially, with a labelled schedule-only
fallback while media is unavailable. Progress is schedule elapsed time (including
commercials), anchored to server time and monotonic browser elapsed time, not
video position or client wall time. Guide refreshes follow heartbeat, tuning and
program expiry; stale responses are discarded on viewer/revision changes and
metadata is cleared on disconnect or authorization loss. The guide is a responsive
read-only list, with station-local date/time labels rather than browser-local
timezone conversion. The current window uses the existing DST-aware timeline.

### Watch TV input and focus navigation (task 31)

Watch TV keeps its native buttons, link and video controls. Touch users tap the
same buttons and scroll the page or channel rail using normal browser behavior;
no swipe-to-tune gesture or custom touch remote is introduced. Tab/Shift+Tab and
standard Enter/Space follow browser semantics. Arrow keys (including common
legacy directional key names/codes) move focus among app controls, channel
buttons and read-only program guide cards using their rendered positions, with
same-row/column movement preferred. Offscreen channel buttons scroll into view;
long guide cards can be scrolled by the vertical arrow keys. TV OK/Select
aliases call the existing click action once, and repeated or temporarily
unavailable activations are suppressed. Directional movement alone never tunes
or changes a viewer session. Native video focus is reachable through Tab/touch;
the page does not intercept video, fullscreen, modified, or unrelated keys.

Channel buttons and guide cards retain their DOM identities across heartbeat,
guide and state updates. A temporarily busy button keeps focus while its
existing command guard rejects additional activation. If a focused channel is
removed, focus moves to a remaining channel or enabled page control; Connect
and Disconnect hand off focus when their actions become unavailable. Focus is
not moved on background updates when the user is in another region. This is
browser event navigation, not brand-specific TV remote integration; physical
remote controls, playback, authorization and later remote-overlay tasks are
unchanged. Headless Chromium covers focus and synthetic key/touch events at
representative phone, tablet, desktop and TV viewport sizes. Actual remote
hardware, native video control behavior and touch-device certification are
separate compatibility tests.
