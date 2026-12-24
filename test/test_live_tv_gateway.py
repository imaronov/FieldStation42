"""Watch TV gateway/session integration using the real private ASGI backend."""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fs42.live_tv.app import create_app
from fs42.live_tv.clock import ServerClock
from fs42.live_tv.discovery import Endpoint
from fs42.live_tv.playback import ScheduleResolver


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import httpx
        from fastapi import FastAPI
        from fs42.fs42_server import auth, live_tv_gateway as gateway
        self.httpx, self.gateway, self.auth = httpx, gateway, auth
        self.endpoint = Endpoint.new(12345)
        self.settings = {"live_tv": {"enabled": True, "allow_new_connections": True}, "parental_controls_pin": "1234"}
        stations = [dict(channel_number=n, network_name=f"channel{n}", network_type="standard", _has_schedule=True, **extra)
                    for n, extra in [(7, {}), (8, {"parental_controls": True}), (9, {"hidden": True})]]
        manager = SimpleNamespace(server_conf=self.settings, stations=stations,
                                  station_by_channel=lambda n: next((s for s in stations if s["channel_number"] == n), None),
                                  api_key=lambda: "test-key")
        query = Mock()
        query.get_program_metadata.return_value = []
        self.backend = create_app(SimpleNamespace(endpoint=self.endpoint), ServerClock(), resolver=ScheduleResolver(stations=manager, query=query))
        self.upstream_calls = []
        async def upstream(scope, receive, send):
            self.upstream_calls.append(scope)
            # Exercise streaming/header forwarding separately from the real
            # authorized file reader (which has its own media regression tests).
            if scope["path"].endswith("/media/range-test"):
                await send({"type": "http.response.start", "status": 206,
                            "headers": [(b"content-type", b"video/mp4"), (b"content-range", b"bytes 2-4/8"),
                                        (b"content-length", b"3"), (b"accept-ranges", b"bytes"), (b"set-cookie", b"unsafe=1")]})
                await send({"type": "http.response.body", "body": b"abc"})
                return
            await self.backend(scope, receive, send)
        real_client = httpx.AsyncClient
        app = FastAPI()
        app.middleware("http")(auth.auth_middleware)
        app.include_router(gateway.router)
        self.browser = real_client(transport=httpx.ASGITransport(app=app), base_url="https://console.test")
        self.addAsyncCleanup(self.browser.aclose)
        for p in (patch.object(gateway, "StationManager", return_value=manager),
                  patch.object(auth, "StationManager", return_value=manager),
                  patch.object(auth, "API_KEY_AUTH_ENABLED", True),
                  patch.object(gateway, "read_endpoint", return_value=self.endpoint),
                  patch.object(gateway.httpx, "AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.ASGITransport(app=upstream, client=("127.0.0.1", 1000)), **kw))):
            p.start(); self.addCleanup(p.stop)

    async def admit(self):
        response = await self.browser.post("/live-tv/v1/viewers", json={}, headers={"Origin": "https://console.test", "X-API-Key": "test-key"})
        self.assertEqual(201, response.status_code, response.text)
        self.assertNotIn("credential", response.json())
        viewer = response.json()["viewer_id"]
        cookie = response.headers["set-cookie"]
        self.assertIn(f"Path=/live-tv/v1/viewers/{viewer}", cookie)
        for flag in ("httponly", "secure", "samesite=strict"):
            self.assertIn(flag, cookie.lower())
        return viewer

    async def test_isolated_viewer_channels_tuning_heartbeat_and_close(self):
        a, b = await self.admit(), await self.admit()
        self.assertNotEqual(a, b)
        base = "/live-tv/v1/viewers/"
        channels = await self.browser.get(base + a + "/channels")
        self.assertEqual(200, channels.status_code, channels.text)
        self.assertEqual([7, 8], [c["channel_number"] for c in channels.json()["channels"]])
        self.assertTrue(channels.json()["channels"][1]["locked"])
        self.assertEqual(a, channels.json()["viewer_id"])
        self.assertEqual([7, 8], [row["channel_number"] for row in channels.json()["guide"]])
        self.assertEqual("locked", channels.json()["guide"][1]["status"])
        self.assertIsNone(channels.json()["guide"][1]["current"])
        command = {"command_id": "tune-one", "expected_playback_revision": 0, "action": "tune", "args": {"channel_number": 7}}
        headers = {"Origin": "https://console.test", "X-FS42-Actor": "admin", "X-FS42-Internal-Token": "spoof"}
        self.assertEqual(200, (await self.browser.post(base + a + "/commands", json=command, headers=headers)).status_code)
        self.assertEqual(7, (await self.browser.get(base + a + "/state")).json()["channel_number"])
        self.assertIsNone((await self.browser.get(base + b + "/state")).json()["channel_number"])
        heartbeat = await self.browser.post(base + a + "/heartbeat", json={}, headers=headers)
        self.assertEqual(200, heartbeat.status_code)
        self.assertIn("set-cookie", heartbeat.headers)
        call = self.upstream_calls[-1]
        self.assertEqual(b"viewer", dict(call["headers"])[b"x-fs42-actor"])
        self.assertEqual(self.endpoint.token.encode(), dict(call["headers"])[b"x-fs42-internal-token"])
        self.assertNotIn(b"cookie", dict(call["headers"]))
        self.assertEqual(403, (await self.browser.delete(base + a, headers={"Origin": "https://evil.test"})).status_code)
        self.assertEqual(204, (await self.browser.delete(base + a, headers=headers)).status_code)
        self.assertEqual(401, (await self.browser.get(base + a + "/state")).status_code)
        self.assertEqual(200, (await self.browser.get(base + b + "/state")).status_code)

    async def test_media_range_and_cookie_isolation(self):
        a, b = await self.admit(), await self.admit()
        base = "/live-tv/v1/viewers/"
        b_token = next(cookie.value for cookie in self.browser.cookies.jar if cookie.path == base + b)
        wrong = await self.browser.get(base + a + "/channels", headers={"Cookie": f"fs42_live_viewer={b_token}"})
        self.assertEqual(401, wrong.status_code)
        media = await self.browser.get(base + a + "/media/range-test", headers={"Range": "bytes=2-4"})
        self.assertEqual(206, media.status_code)
        self.assertEqual(b"abc", media.content)
        self.assertEqual("bytes 2-4/8", media.headers["content-range"])
        self.assertNotIn("set-cookie", media.headers)
        self.assertEqual(b"bytes=2-4", dict(self.upstream_calls[-1]["headers"])[b"range"])

    async def test_gate_rejects_foreign_origin_missing_credential_and_nonviewer_routes(self):
        base = "/live-tv/v1/viewers"
        self.assertEqual(401, (await self.browser.post(base, json={}, headers={"Origin": "https://console.test"})).status_code)
        self.assertEqual(403, (await self.browser.post(base, json={}, headers={"Origin": "https://evil.test", "X-API-Key": "test-key"})).status_code)
        self.assertEqual(401, (await self.browser.get(base + "/unknown/channels")).status_code)
        self.assertEqual(401, (await self.browser.get("/live-tv/v1/admin/health")).status_code)
        self.assertEqual([], self.upstream_calls)
        self.settings["live_tv"]["enabled"] = False
        response = await self.browser.post(base, json={}, headers={"Origin": "https://console.test", "X-API-Key": "test-key"})
        self.assertEqual(503, response.status_code)
        self.assertEqual("LIVE_TV_DISABLED", response.json()["code"])

    def test_allowlist_is_subset_of_manifest(self):
        manifest = json.loads((Path(__file__).resolve().parents[1] / "docs/live_tv_contract_v1.json").read_text())
        approved = {(r["method"], r["path"]) for r in manifest["routes"] if r["exposure"] == "proxy"}
        self.assertTrue(set(self.gateway.ROUTES) <= approved)
