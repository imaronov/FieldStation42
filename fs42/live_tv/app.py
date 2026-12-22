"""Versioned private ASGI application shell; health and authorized media delivery."""

from . import API_VERSION, INTERNAL_PREFIX
from .auth import InternalAuthentication, error_response, json_response
from .clock import ServerClock
from .playback import ScheduleResolver
from .media import MediaDelivery, media_route


class LiveTVApplication:
    """Health, media and lifespan handling; viewer admission is not implemented."""

    def __init__(self, owner, clock=None, request_build=None, authorize_viewer=None, resolver=None):
        self.owner = owner
        self.clock = clock if clock is not None else ServerClock()
        self.schedule_resolver = resolver if resolver is not None else ScheduleResolver(clock=self.clock, request_build=request_build)
        self.media_delivery = MediaDelivery(self.schedule_resolver, self.clock, authorize_viewer)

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
        elif (route := media_route(scope)) is not None:
            await self.media_delivery.handle(scope, receive, send, *route.groups())
        else:
            await error_response(send, 404, "NOT_FOUND", "Live TV route not implemented.", request_id)

    async def _lifespan(self, receive, send):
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


def create_app(owner, clock=None, request_build=None, authorize_viewer=None, resolver=None):
    return InternalAuthentication(LiveTVApplication(owner, clock, request_build, authorize_viewer, resolver), owner.endpoint)
