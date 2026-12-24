"""Versioned private ASGI application shell; health and authorized media delivery."""

import asyncio

from . import API_VERSION, INTERNAL_PREFIX
from .auth import InternalAuthentication, error_response, json_response
from .clock import ServerClock
from .playback import ScheduleResolver
from .media import MediaDelivery, media_route, hls_route, subtitle_route, recovery_route
from .sessions import ViewerRegistry, state_route, command_route, heartbeat_route, channels_route, delete_route


class LiveTVApplication:
    """Health, viewer admission, authorized media and lifespan handling."""

    def __init__(self, owner, clock=None, request_build=None, authorize_viewer=None, resolver=None, max_resolution="1080p", max_bitrate_kbps=8000, *, allow_new_connections=True, max_viewers=10, session_timeout_seconds=60, max_total_bandwidth_kbps=80000, max_concurrent_transcodes=3, segment_cache_mb=512):
        self.owner = owner
        self.clock = clock if clock is not None else ServerClock()
        self.schedule_resolver = resolver if resolver is not None else ScheduleResolver(clock=self.clock, request_build=request_build)
        self.viewer_registry = ViewerRegistry(self.clock, self.schedule_resolver, owner.endpoint.instance_id,
                                              allow_new_connections=allow_new_connections, max_viewers=max_viewers,
                                              session_timeout_seconds=session_timeout_seconds)
        self.media_delivery = MediaDelivery(self.schedule_resolver, self.clock,
                                            authorize_viewer if authorize_viewer is not None else self.viewer_registry.authorize_media,
                                            max_resolution=max_resolution, max_bitrate_kbps=max_bitrate_kbps,
                                            max_viewers=max_viewers, max_total_bandwidth_kbps=max_total_bandwidth_kbps,
                                            max_concurrent_transcodes=max_concurrent_transcodes,
                                            segment_cache_mb=segment_cache_mb)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] == "websocket":
            # No session WS routes exist at the foundation stage. Never upgrade
            # a socket or acknowledge a command until real handlers authorize it.
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        request_id = scope["fs42.request_id"]
        if scope.get("path") == INTERNAL_PREFIX + "/health" and scope.get("method") == "GET":
            if scope["fs42.actor"] != "gateway":
                await error_response(send, 403, "FORBIDDEN", "Gateway actor required.", request_id)
                return
            await json_response(send, 200, {"api_version": API_VERSION,
                                           "instance_id": self.owner.endpoint.instance_id,
                                           # Process is reachable, but playback is not implemented.
                                           "status": "degraded",
                                           "server_time_ms": self.clock.now().server_time_ms}, request_id)
        elif scope.get("path") == INTERNAL_PREFIX + "/viewers" and scope.get("method") == "POST":
            await self.viewer_registry.handle(scope, receive, send)
        elif (route := state_route(scope)) is not None:
            await self.viewer_registry.handle(scope, receive, send, *route.groups())
        elif (route := command_route(scope)) is not None:
            await self.viewer_registry.handle(scope, receive, send, *route.groups(), command=True)
        elif (route := heartbeat_route(scope)) is not None:
            await self.viewer_registry.handle(scope, receive, send, *route.groups(), heartbeat=True)
        elif (route := channels_route(scope)) is not None:
            await self.viewer_registry.handle(scope, receive, send, *route.groups(), channels=True)
        elif (route := delete_route(scope)) is not None:
            await self.viewer_registry.handle(scope, receive, send, *route.groups(), close=True)
        elif (route := recovery_route(scope)) is not None:
            await self.media_delivery.handle_recovery(scope, receive, send, *route.groups())
        elif (route := media_route(scope)) is not None:
            await self.media_delivery.handle(scope, receive, send, *route.groups())
        elif (route := hls_route(scope)) is not None:
            await self.media_delivery.handle(scope, receive, send, *route.groups(), hls=True)
        elif (route := subtitle_route(scope)) is not None:
            await self.media_delivery.handle(scope, receive, send, *route.groups(), subtitle=True)
        else:
            await error_response(send, 404, "NOT_FOUND", "Live TV route not implemented.", request_id)

    async def _reap_idle_viewers(self):
        interval = max(0.25, min(5, self.viewer_registry.timeout_ms / 3000))
        while True:
            await asyncio.sleep(interval)
            await asyncio.to_thread(self.viewer_registry.reap_expired)

    async def _lifespan(self, receive, send):
        reaper = asyncio.create_task(self._reap_idle_viewers())
        try:
            await self._run_lifespan(receive, send)
        finally:
            reaper.cancel()
            await asyncio.gather(reaper, return_exceptions=True)

    async def _run_lifespan(self, receive, send):
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    # Listener already exists; only publish when the ASGI app
                    # enters startup, not on module import or disabled config.
                    self.owner.publish()
                except Exception:
                    await send({"type": "lifespan.startup.failed", "message": "Live TV discovery publication failed."})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                try:
                    self.owner.unpublish()
                except Exception:
                    await send({"type": "lifespan.shutdown.failed", "message": "Live TV discovery cleanup failed."})
                    return
                await send({"type": "lifespan.shutdown.complete"})
                return


def create_app(owner, clock=None, request_build=None, authorize_viewer=None, resolver=None, max_resolution="1080p", max_bitrate_kbps=8000, *, allow_new_connections=True, max_viewers=10, session_timeout_seconds=60, max_total_bandwidth_kbps=80000, max_concurrent_transcodes=3, segment_cache_mb=512):
    return InternalAuthentication(LiveTVApplication(owner, clock, request_build, authorize_viewer, resolver,
                                                  max_resolution, max_bitrate_kbps,
                                                  allow_new_connections=allow_new_connections, max_viewers=max_viewers,
                                                  session_timeout_seconds=session_timeout_seconds,
                                                  max_total_bandwidth_kbps=max_total_bandwidth_kbps,
                                                  max_concurrent_transcodes=max_concurrent_transcodes,
                                                  segment_cache_mb=segment_cache_mb), owner.endpoint)
