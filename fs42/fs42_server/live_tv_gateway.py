"""Narrow same-origin gateway for the Watch TV viewer (not admin or remote)."""

import asyncio
import json
import re
import secrets

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from fs42.live_tv import API_VERSION, INTERNAL_PREFIX
from fs42.live_tv.discovery import DiscoveryError, read_endpoint
from fs42.station_manager import StationManager


PREFIX = "/live-tv/v1"
COOKIE = "fs42_live_viewer"
OPAQUE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
# Explicit implemented subset of docs/live_tv_contract_v1.json.
ROUTES = (
    ("POST", "/viewers"),
    ("GET", "/viewers/{viewer_id}/state"),
    ("GET", "/viewers/{viewer_id}/channels"),
    ("POST", "/viewers/{viewer_id}/heartbeat"),
    ("POST", "/viewers/{viewer_id}/commands"),
    ("POST", "/viewers/{viewer_id}/recovery"),
    ("DELETE", "/viewers/{viewer_id}"),
    *((method, "/viewers/{viewer_id}/" + path) for method in ("GET", "HEAD") for path in (
        "media/{media_id}", "hls/{media_id}/segments/{segment_id}", "subtitles/{subtitle_id}")),
    ("GET", "/viewers/{viewer_id}/hls/{media_id}/index.m3u8"),
)
_SCOPED = tuple((method, re.compile(re.sub(r"\\\{\w+\\\}", "[A-Za-z0-9_-]{1,128}", re.escape(PREFIX + path)) + r"\Z"))
                for method, path in ROUTES if "{viewer_id}" in path)
_MEDIA_HEADERS = {"range", "if-range", "if-match", "if-none-match", "if-modified-since", "if-unmodified-since"}
_RESPONSE_HEADERS = {"content-type", "content-length", "content-range", "accept-ranges", "etag", "last-modified", "retry-after", "x-fs42-request-id"}
router = APIRouter(prefix=PREFIX, tags=["live-tv-viewer"])


def scoped_route(path, method):
    return any(method == verb and pattern.fullmatch(path) for verb, pattern in _SCOPED)


def _error(status, code, request_id):
    return JSONResponse({"code": code, "detail": "Live TV request unavailable.",
                         "request_id": request_id, "retryable": status in (429, 503)}, status_code=status,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


async def _bounded_json(response, limit=65536):
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > limit:
            raise ValueError("Oversized upstream response")
        body.extend(chunk)
    return json.loads(body)


async def _until_disconnect(request, operation):
    task = asyncio.create_task(operation)
    try:
        while not task.done():
            if await request.is_disconnected():
                raise asyncio.CancelledError
            await asyncio.wait((task,), timeout=.1)
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _cookie(response, request, viewer, token, data):
    state = data.get("state", data)
    expiry, now = data["expires_at_ms"], state["server_time_ms"]
    if type(expiry) is not int or type(now) is not int or expiry <= now:
        raise ValueError("Invalid viewer expiry")
    response.set_cookie(COOKIE, token, max_age=(expiry - now + 999) // 1000,
                        path=f"{PREFIX}/viewers/{viewer}", httponly=True,
                        samesite="strict", secure=request.url.scheme == "https")


async def forward(request: Request):
    request_id = secrets.token_hex(16)
    settings = StationManager().server_conf.get("live_tv", {})
    if settings.get("enabled") is not True:
        return _error(503, "LIVE_TV_DISABLED", request_id)
    if request.url.query or b"%" in request.scope.get("raw_path", b"") or not all(OPAQUE.fullmatch(v) for v in request.path_params.values()):
        return _error(400, "INVALID_REQUEST", request_id)
    viewer = request.path_params.get("viewer_id")
    if request.method in ("POST", "DELETE"):
        # The browser cannot forge Origin; never accept cross-site or missing
        # Origin for cookie-backed mutations (including open-console admission).
        if request.headers.get("origin") != f"{request.url.scheme}://{request.url.netloc}":
            return _error(403, "FORBIDDEN", request_id)
    if viewer is None and settings.get("allow_new_connections", True) is not True:
        return _error(503, "ADMISSION_CLOSED", request_id)
    token = request.cookies.get(COOKIE) if viewer else None
    if viewer and (not token or not OPAQUE.fullmatch(token)):
        return _error(401, "AUTH_REQUIRED", request_id)
    async def read_body():
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 65536:
                raise ValueError("Oversized request")
            body.extend(chunk)
        return body
    try:
        body = await asyncio.wait_for(read_body(), 2) if request.method == "POST" else b""
    except (ValueError, asyncio.TimeoutError):
        return _error(400, "INVALID_REQUEST", request_id)
    suffix = request.url.path[len(PREFIX):]
    media = any(part in suffix for part in ("/media/", "/hls/", "/subtitles/"))
    timeout = 90 if suffix.endswith("/recovery") else 45 if media else 5
    client = httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=1), trust_env=False, follow_redirects=False)
    upstream = None
    streaming = False
    try:
        endpoint = await asyncio.to_thread(read_endpoint)
        headers = {"X-FS42-Internal-Token": endpoint.token, "X-FS42-Request-ID": request_id,
                   "X-FS42-Actor": "gateway"}
        async def connect():
            async with client.stream("GET", endpoint.base_url + INTERNAL_PREFIX + "/health", headers=headers, timeout=5) as health:
                if health.status_code != 200:
                    raise ValueError("Unhealthy endpoint")
                data = await _bounded_json(health)
                if data.get("api_version") != API_VERSION or data.get("instance_id") != endpoint.instance_id:
                    raise ValueError("Endpoint instance mismatch")
            client.cookies.clear()
            headers["X-FS42-Actor"] = "viewer" if viewer else "admission"
            if token:
                headers["X-FS42-Session-Token"] = token
            if request.client:
                headers["X-FS42-Client-IP"] = request.client.host
            if body:
                headers["Content-Type"] = "application/json"
            if media:
                headers.update({k: v for k, v in request.headers.items() if k in _MEDIA_HEADERS})
            outbound = client.build_request(request.method, endpoint.base_url + INTERNAL_PREFIX + suffix,
                                            headers=headers, content=bytes(body))
            return await client.send(outbound, stream=True)
        upstream = await _until_disconnect(request, connect())
        if 300 <= upstream.status_code < 400 and upstream.status_code != 304:
            raise ValueError("Unexpected redirect")
        safe = {k: v for k, v in upstream.headers.items() if k in _RESPONSE_HEADERS}
        safe.update({"cache-control": "no-store", "referrer-policy": "no-referrer"})
        if media:
            async def close():
                await upstream.aclose()
                await client.aclose()
            async def chunks():
                try:
                    async for chunk in upstream.aiter_raw():
                        yield chunk
                finally:
                    await close()
            streaming = True
            return StreamingResponse(chunks(), status_code=upstream.status_code, headers=safe, background=BackgroundTask(close))
        if upstream.status_code == 204:
            response = Response(status_code=204, headers={"Cache-Control": "no-store"})
            response.delete_cookie(COOKIE, path=f"{PREFIX}/viewers/{viewer}")
            return response
        data = await _until_disconnect(request, _bounded_json(upstream))
        credential = data.pop("credential", None)
        response = JSONResponse(data, status_code=upstream.status_code,
                                headers={k: v for k, v in safe.items() if k not in ("content-length", "content-type")})
        if upstream.status_code == 201 and viewer is None:
            viewer = data["viewer_id"]
            token = credential["token"]
            if not OPAQUE.fullmatch(viewer) or not OPAQUE.fullmatch(token):
                raise ValueError("Invalid viewer credential")
            _cookie(response, request, viewer, token, data)
        elif upstream.status_code == 200 and suffix.endswith("/heartbeat"):
            _cookie(response, request, viewer, token, data)
        return response
    except (DiscoveryError, httpx.HTTPError, ValueError, KeyError, TypeError):
        return _error(503, "SERVICE_UNAVAILABLE", request_id)
    finally:
        if not streaming:
            if upstream is not None:
                await upstream.aclose()
            await client.aclose()


for method, path in ROUTES:
    router.add_api_route(path, forward, methods=[method], include_in_schema=False)
