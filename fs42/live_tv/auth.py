"""ASGI private-interface authentication, independent of public console auth."""

import hmac
import json
import re
import secrets

from . import LOOPBACK_HOST


ACTORS = frozenset({b"gateway", b"admission", b"viewer", b"remote", b"pairing", b"admin"})
_REQUEST_ID = re.compile(rb"[A-Za-z0-9_-]{1,128}\Z")


def _single_header(scope, name):
    values = [value for key, value in scope.get("headers", ()) if key.lower() == name]
    return values[0] if len(values) == 1 else None


async def json_response(send, status, body, request_id, *, no_referrer=False, retry_after_ms=None):
    payload = json.dumps(body, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(payload)).encode("ascii")),
                            (b"cache-control", b"no-store"),
                            (b"x-fs42-request-id", request_id.encode("ascii"))]
                + ([(b"referrer-policy", b"no-referrer")] if no_referrer else [])
                + ([(b"retry-after", str(max(1, (retry_after_ms + 999) // 1000)).encode("ascii"))]
                   if retry_after_ms is not None else [])})
    await send({"type": "http.response.body", "body": payload})


async def error_response(send, status, code, detail, request_id, retryable=False):
    await json_response(send, status, {"code": code, "detail": detail,
                                       "request_id": request_id, "retryable": retryable}, request_id)


class InternalAuthentication:
    """Protect every HTTP route and WS upgrade before dispatch.

    A gateway actor is only a trusted assertion from an authenticated local
    gateway. Route-specific authorization (including scoped sessions) is still
    required by every future handler. No public or physical credentials enter.
    """

    def __init__(self, app, endpoint):
        self.app = app
        self._token = endpoint.token.encode("ascii")

    async def __call__(self, scope, receive, send):
        # HEAD has the same headers as GET but never a response body, even
        # when authorization fails before media route dispatch.
        if scope["type"] == "http" and scope.get("method") == "HEAD":
            original_send = send

            async def send(message):
                if message["type"] == "http.response.body":
                    message = dict(message, body=b"")
                await original_send(message)

        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        provided_id = _single_header(scope, b"x-fs42-request-id")
        valid_id = provided_id is not None and _REQUEST_ID.fullmatch(provided_id)
        request_id = provided_id.decode("ascii") if valid_id else secrets.token_hex(16)
        token = _single_header(scope, b"x-fs42-internal-token")
        peer = scope.get("client")
        actor = _single_header(scope, b"x-fs42-actor")
        authenticated = bool(peer and peer[0] == LOOPBACK_HOST and token is not None
                             and hmac.compare_digest(token, self._token))
        if not authenticated or actor not in ACTORS or not valid_id:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            elif not authenticated:
                await error_response(send, 401, "AUTH_REQUIRED", "Private service authentication required.", request_id)
            elif actor not in ACTORS:
                await error_response(send, 403, "FORBIDDEN", "Invalid gateway actor.", request_id)
            else:
                await error_response(send, 400, "INVALID_REQUEST", "Invalid request identifier.", request_id)
            return
        scope = dict(scope)
        scope["fs42.request_id"] = request_id
        scope["fs42.actor"] = actor.decode("ascii")
        await self.app(scope, receive, send)
