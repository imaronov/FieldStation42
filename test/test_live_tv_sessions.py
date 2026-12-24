"""Viewer admission, private credentials and existing media authorization."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fs42.live_tv.app import create_app
from fs42.live_tv.clock import ServerClock
from fs42.live_tv.discovery import Endpoint
from fs42.live_tv.playback import ScheduleResolver, ScheduledMedia
from fs42.live_tv.timeline import PlaybackTiming
from fs42.live_tv.sessions import SessionError


NOW = 1760000000000


class ViewerSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = NOW
        self.clock = ServerClock(lambda: self.now * 1_000_000)
        self.owner = SimpleNamespace(endpoint=Endpoint.new(4243))
        self.station = {"network_type": "standard", "network_name": "test"}
        self.stations = SimpleNamespace(server_conf={"parental_controls_pin": "1234"},
                                        station_by_channel=lambda n: self.station if n == 7 else None)
        self.resolver = ScheduleResolver(stations=self.stations, clock=self.clock)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "private-source.mp4"
        path.write_bytes(b"test-media")
        timing = PlaybackTiming(NOW - 5000, NOW + 60000, NOW - 5000, NOW + 60000,
                                0, 5000, NOW + 60000, 65000)
        media = ScheduledMedia(str(path), 0, "feature", "video", False, "Test", False, timing)
        self.resolver.resolve_now = Mock(side_effect=lambda n: SimpleNamespace(
            channel_number=n, media=media, status="playing", schedule_revision="test", server_time_ms=self.now))
        self.app = create_app(self.owner, self.clock, resolver=self.resolver, max_viewers=2,
                              session_timeout_seconds=30)

    async def request(self, path="/viewers", method="POST", actor=b"admission", token=None,
                      body=b"{}", extra=(), app=None, private=True):
        headers = [(b"x-fs42-actor", actor), (b"x-fs42-request-id", b"session-test")]
        if private:
            headers.append((b"x-fs42-internal-token", self.owner.endpoint.token.encode()))
        if token is not None:
            headers.append((b"x-fs42-session-token", token.encode()))
        queue = asyncio.Queue()
        queue.put_nowait({"type": "http.request", "body": body})
        sent = []
        async def send(message):
            sent.append(message)
        await (app or self.app)({"type": "http", "path": "/internal/v1" + path, "method": method,
                                "client": ("127.0.0.1", 1234), "headers": headers + list(extra)}, queue.get, send)
        return sent[0]["status"], dict(sent[0]["headers"]), b"".join(m.get("body", b"") for m in sent[1:])

    async def admit(self, **data):
        status, headers, raw = await self.request(body=json.dumps(data).encode())
        self.assertEqual(201, status, raw)
        self.assertEqual(b"no-store", headers[b"cache-control"])
        self.assertEqual(b"no-referrer", headers[b"referrer-policy"])
        return json.loads(raw)

    async def test_unique_scoped_tokens_and_authorized_media(self):
        a = await self.admit(channel_number=7, device_name="Same browser")
        b = await self.admit(channel_number=7, device_name="Same browser")
        aid, bid = a["viewer_id"], b["viewer_id"]
        at, bt = a["credential"]["token"], b["credential"]["token"]
        self.assertNotEqual(aid, bid)
        self.assertNotEqual(at, bt)
        self.assertEqual(NOW + 30000, a["expires_at_ms"])
        self.assertEqual(10000, a["heartbeat_interval_ms"])
        self.assertEqual(NOW, a["state"]["server_time_ms"])
        self.assertNotIn(at, repr(self.app.app.viewer_registry._sessions))
        for credential, expected in [(at, 200), (bt, 401), (None, 401)]:
            status, _, raw = await self.request(f"/viewers/{aid}/state", "GET", b"viewer", credential)
            self.assertEqual(expected, status)
            self.assertNotIn(at.encode(), raw)
        delivery = self.app.app.media_delivery
        ref = delivery.issue(aid, at.encode())
        path = ref.media_url.removeprefix("/live-tv/v1")
        self.assertEqual(200, (await self.request(path, "GET", b"viewer", at))[0])
        self.assertEqual(401, (await self.request(path, "GET", b"viewer", bt))[0])
        self.assertNotEqual(ref.media_id, delivery.issue(bid, bt.encode()).media_id)
        recovery = json.dumps({"reason": "retry", "delivery": "hls", "playback_revision": 1}).encode()
        self.assertEqual(409, (await self.request(f"/viewers/{aid}/recovery", "POST", b"viewer", at, recovery))[0])
        self.assertEqual(401, (await self.request(f"/viewers/{aid}/recovery", "POST", b"viewer", bt, recovery))[0])

    async def test_admission_auth_and_input_validation(self):
        self.assertEqual(401, (await self.request(private=False))[0])
        for actor in (b"gateway", b"viewer", b"admin", b"remote", b"pairing"):
            self.assertEqual(403, (await self.request(actor=actor))[0])
        for body in (b"[]", b'{"channel_number":true}', b'{"token":"x"}',
                     b'{"device_name":"a","device_name":"b"}', b'{"capabilities":{"hls":1}}',
                     b'{"capabilities":{"device_pixel_ratio":NaN}}', b"x" * 65537):
            self.assertEqual(400, (await self.request(body=body))[0], body[:100])
        self.assertEqual(404, (await self.request(body=b'{"channel_number":99}'))[0])
        self.assertFalse(self.app.app.viewer_registry._sessions)
        result = await self.admit()
        self.assertIsNone(result["state"]["channel_number"])
        self.assertIsNone(self.app.app.viewer_registry.authorize_media(result["viewer_id"], result["credential"]["token"].encode()))

    async def test_authorized_recovery_uses_current_server_schedule(self):
        result = await self.admit(channel_number=7)
        viewer, token = result["viewer_id"], result["credential"]["token"]
        self.now += 1234
        self.resolver.resolve_now.side_effect = None
        self.resolver.resolve_now.return_value = SimpleNamespace(
            channel_number=7, media=None, status="building_schedule",
            schedule_revision=None, server_time_ms=self.now)
        body = b'{"reason":"retry","delivery":"hls","playback_revision":0}'
        status, _, raw = await self.request(f"/viewers/{viewer}/recovery", "POST", b"viewer", token, body)
        recovery = json.loads(raw)
        self.assertEqual(200, status)
        self.assertEqual(("building_schedule", self.now, 0, None),
                         (recovery["status"], recovery["server_time_ms"], recovery["playback_revision"], recovery["plan"]))
        self.assertTrue(all(call.args == (7,) for call in self.resolver.resolve_now.call_args_list))
        _, _, raw = await self.request(f"/viewers/{viewer}/state", "GET", b"viewer", token)
        self.assertEqual(result["expires_at_ms"], json.loads(raw)["expires_at_ms"])

    async def test_expiry_capacity_restart_and_locked_channel(self):
        self.station["parental_controls"] = True
        a = await self.admit(channel_number=7)
        self.assertTrue(a["state"]["locked"])
        aid, at = a["viewer_id"], a["credential"]["token"]
        registry = self.app.app.viewer_registry
        self.assertIsNone(registry.authorize_media(aid, at.encode()))
        await self.admit()
        self.assertEqual(429, (await self.request())[0])
        restarted = create_app(self.owner, self.clock, resolver=self.resolver)
        self.assertEqual(401, (await self.request(f"/viewers/{aid}/state", "GET", b"viewer", at, app=restarted))[0])
        self.now += 30000
        self.assertEqual(401, (await self.request(f"/viewers/{aid}/state", "GET", b"viewer", at))[0])
        await self.admit()
        closed = create_app(self.owner, self.clock, resolver=self.resolver, allow_new_connections=False)
        self.assertEqual(503, (await self.request(app=closed))[0])

    def test_atomic_admission_capacity(self):
        registry = self.app.app.viewer_registry
        def create(_):
            try:
                return registry.create({})["viewer_id"]
            except SessionError as exc:
                self.assertEqual(429, exc.status)
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = [value for value in pool.map(create, range(16)) if value is not None]
        self.assertEqual(2, len(set(results)))

    def tuning_channels(self):
        self.station["channel_number"] = 7
        self.stations.stations = [self.station,
            {"channel_number": 9, "network_type": "loop", "network_name": "second"},
            {"channel_number": 11, "network_type": "standard", "network_name": "hidden", "hidden": True},
            {"channel_number": 12, "network_type": "web", "network_name": "unsupported"},
            {"channel_number": 15, "network_type": "standard", "network_name": "locked", "parental_controls": True}]
        self.stations.station_by_channel = lambda n: next((s for s in self.stations.stations if s["channel_number"] == n), None)

    def make_command(self, command_id, revision, action, **args):
        return {"command_id": command_id, "expected_playback_revision": revision, "action": action, "args": args}

    async def send_command(self, viewer, data, token=None, actor=b"viewer"):
        status, _, raw = await self.request(f"/viewers/{viewer['viewer_id']}/commands", "POST", actor,
            viewer["credential"]["token"] if token is None else token, json.dumps(data).encode())
        return status, json.loads(raw)

    async def viewer_state(self, viewer):
        status, _, raw = await self.request(f"/viewers/{viewer['viewer_id']}/state", "GET", b"viewer", viewer["credential"]["token"])
        self.assertEqual(200, status)
        return json.loads(raw)

    async def test_independent_tuning_previous_and_revision_invalidation(self):
        self.tuning_channels()
        a = await self.admit(channel_number=7)
        b = await self.admit(channel_number=7)
        delivery = self.app.app.media_delivery
        aid, at = a["viewer_id"], a["credential"]["token"].encode()
        bid, bt = b["viewer_id"], b["credential"]["token"].encode()
        old_a, old_b = delivery.issue(aid, at), delivery.issue(bid, bt)
        data = self.make_command("tune-a", 0, "tune", channel_number=9)
        status, result = await self.send_command(a, data)
        self.assertEqual(200, status)
        self.assertEqual((1, 1, 1, "tuning"), tuple(result[k] for k in ("state_version", "playback_revision", "event_sequence", "status")))
        self.assertEqual((200, result), await self.send_command(a, data))
        state = await self.viewer_state(a)
        self.assertEqual((9, 7, 1), (state["channel_number"], state["previous_channel_number"], state["playback_revision"]))
        self.assertEqual(b["state"], await self.viewer_state(b))
        self.assertEqual(old_b, delivery.issue(bid, bt))
        self.assertNotEqual(old_a.media_id, delivery.issue(aid, at).media_id)
        old_path = old_a.media_url.removeprefix("/live-tv/v1")
        self.assertEqual(409, (await self.request(old_path, "GET", b"viewer", at.decode()))[0])
        # Previous toggles, and tuning the same channel never erases history.
        for i, action, args, expected in [(1, "previous", {}, (7, 9)),
                                           (2, "tune", {"channel_number": 7}, (7, 9)),
                                           (3, "previous", {}, (9, 7))]:
            self.assertEqual(200, (await self.send_command(a, self.make_command(f"cmd-{i}", i, action, **args)))[0])
            state = await self.viewer_state(a)
            self.assertEqual(expected, (state["channel_number"], state["previous_channel_number"]))
        self.assertEqual((200, result), await self.send_command(a, data))
        self.assertEqual(4, (await self.viewer_state(a))["playback_revision"])
        self.assertEqual(a["expires_at_ms"], state["expires_at_ms"])

    async def test_channel_navigation_locked_and_invalid_targets(self):
        self.tuning_channels()
        a = await self.admit()
        self.assertEqual(400, (await self.send_command(a, self.make_command("no-prev", 0, "previous")))[0])
        for i, action, target in [(0, "channel_down", 15), (1, "channel_up", 7), (2, "channel_up", 9), (3, "channel_up", 15)]:
            status, _ = await self.send_command(a, self.make_command(f"nav-{i}", i, action))
            self.assertEqual(200, status)
            state = await self.viewer_state(a)
            self.assertEqual(target, state["channel_number"])
            self.assertEqual(target == 15, state["locked"])
        registry = self.app.app.viewer_registry
        self.assertIsNone(registry.authorize_media(a["viewer_id"], a["credential"]["token"].encode()))
        for target, status in [(12, 400), (99, 404), (True, 400)]:
            self.assertEqual(status, (await self.send_command(a, self.make_command(f"bad-{target}", 4, "tune", channel_number=target)))[0])
        self.assertEqual(4, (await self.viewer_state(a))["playback_revision"])
        # Explicit hidden channel selection follows the existing direct-tune policy.
        self.assertEqual(200, (await self.send_command(a, self.make_command("hidden", 4, "tune", channel_number=11)))[0])
        self.assertEqual(11, (await self.viewer_state(a))["channel_number"])

    async def test_command_auth_conflicts_expiry_and_atomic_revision(self):
        self.tuning_channels()
        a, b = await self.admit(channel_number=7), await self.admit(channel_number=7)
        data = self.make_command("first", 0, "tune", channel_number=9)
        self.assertEqual(401, (await self.send_command(a, data, token=b["credential"]["token"]))[0])
        self.assertEqual(403, (await self.send_command(a, data, actor=b"admin"))[0])
        outcomes = await asyncio.gather(self.send_command(a, data), self.send_command(a, self.make_command("race", 0, "tune", channel_number=11)))
        self.assertEqual([200, 409], sorted(status for status, _ in outcomes))
        stale = next(body for status, body in outcomes if status == 409)
        self.assertEqual(("STALE_REVISION", 1, 1), (stale["code"], stale["playback_revision"], stale["state_version"]))
        winning = "first" if outcomes[0][0] == 200 else "race"
        status, body = await self.send_command(a, self.make_command(winning, 1, "previous"))
        self.assertEqual((409, "COMMAND_CONFLICT"), (status, body["code"]))
        self.now += 30000
        self.assertEqual(401, (await self.send_command(a, data))[0])

    async def test_command_history_bounded_and_retry_window(self):
        self.tuning_channels()
        a = await self.admit(channel_number=7)
        with patch("fs42.live_tv.sessions.MAX_COMMAND_HISTORY", 2), patch.object(self.app.app.viewer_registry, "_monotonic", return_value=10) as mono:
            first = self.make_command("one", 0, "tune", channel_number=9)
            expected = await self.send_command(a, first)
            self.assertEqual(200, expected[0])
            self.assertEqual(200, (await self.send_command(a, self.make_command("two", 1, "previous")))[0])
            self.assertEqual(429, (await self.send_command(a, self.make_command("three", 2, "previous")))[0])
            self.assertEqual(expected, await self.send_command(a, first))
            mono.return_value = 71
            self.assertEqual(200, (await self.send_command(a, self.make_command("three", 2, "previous")))[0])

    async def test_recovery_after_tune_resolves_new_channel_and_server_time(self):
        self.tuning_channels()
        a = await self.admit(channel_number=7)
        viewer, token = a["viewer_id"], a["credential"]["token"]
        self.assertEqual(200, (await self.send_command(a, self.make_command("tune", 0, "tune", channel_number=9)))[0])
        self.now += 4200
        self.resolver.resolve_now.reset_mock()
        self.resolver.resolve_now.side_effect = lambda n: SimpleNamespace(
            channel_number=n, media=None, status="building_schedule", schedule_revision=None,
            server_time_ms=self.now)
        path = f"/viewers/{viewer}/recovery"
        def body(rev):
            return json.dumps({"reason": "retry", "delivery": "hls", "playback_revision": rev}).encode()
        self.assertEqual(409, (await self.request(path, "POST", b"viewer", token, body(0)))[0])
        self.resolver.resolve_now.assert_not_called()
        status, _, raw = await self.request(path, "POST", b"viewer", token, body(1))
        self.assertEqual(200, status)
        result = json.loads(raw)
        self.assertEqual((1, self.now, "building_schedule"), (result["playback_revision"], result["server_time_ms"], result["status"]))
        self.assertTrue(self.resolver.resolve_now.call_args_list)
        self.assertTrue(all(call.args == (9,) for call in self.resolver.resolve_now.call_args_list))

    async def send_heartbeat(self, viewer, data=None, *, token=None, actor=b"viewer", app=None):
        status, headers, raw = await self.request(f"/viewers/{viewer['viewer_id']}/heartbeat", "POST", actor,
            viewer["credential"]["token"] if token is None else token, json.dumps({} if data is None else data).encode(), app=app)
        return status, headers, json.loads(raw)

    async def test_heartbeat_rolling_expiry_and_media_revision(self):
        self.tuning_channels()
        a, b = await self.admit(channel_number=7), await self.admit(channel_number=9)
        aid, at = a["viewer_id"], a["credential"]["token"].encode()
        delivery = self.app.app.media_delivery
        old_ref = delivery.issue(aid, at)
        self.now += 10000
        report = {"playback_revision": 0, "last_event_sequence": 0,
                  "diagnostics": {"buffered_ms": 1000, "position_ms": 42, "player_state": "playing", "delivery": "hls"}}
        status, headers, state = await self.send_heartbeat(a, report)
        self.assertEqual(200, status)
        self.assertEqual((b"no-store", b"no-referrer"), (headers[b"cache-control"], headers[b"referrer-policy"]))
        self.assertEqual((NOW + 40000, self.now, 0, 1, 1), tuple(state[k] for k in
            ("expires_at_ms", "server_time_ms", "playback_revision", "state_version", "event_sequence")))
        self.assertNotIn("credential", state)
        self.assertNotIn("diagnostics", state)
        record = self.app.app.viewer_registry._sessions[aid]
        self.assertEqual((self.now, 0, report["diagnostics"]), (record.last_heartbeat_ms, record.last_event_sequence, record.diagnostics))
        self.assertEqual(b["expires_at_ms"], (await self.viewer_state(b))["expires_at_ms"])
        self.now = NOW + 30001  # past the original admission expiry
        self.assertEqual(old_ref, delivery.issue(aid, at))
        self.assertEqual(401, (await self.send_heartbeat(b))[0])
        self.assertEqual(200, (await self.send_heartbeat(a))[0])
        self.assertEqual(self.now + 30000, (await self.viewer_state(a))["expires_at_ms"])

    async def test_heartbeat_validation_and_actor_scope_never_extend_invalid_requests(self):
        a, b = await self.admit(channel_number=7), await self.admit(channel_number=7)
        self.now += 5000
        self.assertEqual(401, (await self.send_heartbeat(a, token=b["credential"]["token"]))[0])
        for actor in (b"admin", b"remote", b"gateway", b"admission", b"pairing"):
            self.assertEqual(403, (await self.send_heartbeat(a, actor=actor))[0])
        for data in ({"playback_revision": True}, {"last_event_sequence": -1}, {"expires_at_ms": 9999999999999},
                     {"diagnostics": {"position_ms": -1}}, {"diagnostics": {"buffered_ms": float("nan")}},
                     {"diagnostics": {"delivery": "http://private"}}, {"diagnostics": {"last_error_code": "file:///private"}},
                     {"diagnostics": {"media_url": "secret"}}):
            self.assertEqual(400, (await self.send_heartbeat(a, data))[0], data)
        path = f"/viewers/{a['viewer_id']}/heartbeat"
        token = a["credential"]["token"]
        self.assertEqual(401, (await self.request(path, "POST", b"viewer", token, extra=[(b"x-fs42-session-token", token.encode())]))[0])
        for raw in (b'{"playback_revision":0,"playback_revision":1}', b"x" * 65537):
            self.assertEqual(400, (await self.request(path, "POST", b"viewer", token, raw))[0])
        self.assertEqual(a["expires_at_ms"], (await self.viewer_state(a))["expires_at_ms"])
        self.assertIsNone(self.app.app.viewer_registry._sessions[a["viewer_id"]].last_heartbeat_ms)

    async def test_reconnect_returns_current_state_without_replay(self):
        self.tuning_channels()
        a = await self.admit(channel_number=7)
        initial = self.make_command("tune", 0, "tune", channel_number=9)
        self.assertEqual(200, (await self.send_command(a, initial))[0])
        self.now += 17000  # temporary network loss within lease
        status, _, snapshot = await self.send_heartbeat(a, {"playback_revision": 0, "last_event_sequence": 999,
            "diagnostics": {"position_ms": 999999, "player_state": "buffering"}})
        self.assertEqual(200, status)
        self.assertEqual((9, 7, 1, 2), tuple(snapshot[k] for k in ("channel_number", "previous_channel_number", "playback_revision", "state_version")))
        record = self.app.app.viewer_registry._sessions[a["viewer_id"]]
        self.assertEqual({}, record.diagnostics)
        self.assertIsNone(record.last_event_sequence)
        self.assertEqual(200, (await self.send_command(a, initial))[0])  # original ack, no re-tune
        self.assertEqual(1, (await self.viewer_state(a))["playback_revision"])
        # Recovery ignores reported position and resolves the current channel.
        self.resolver.resolve_now.reset_mock()
        self.resolver.resolve_now.side_effect = lambda n: SimpleNamespace(
            channel_number=n, media=None, status="building_schedule", schedule_revision=None, server_time_ms=self.now)
        body = b'{"reason":"retry","delivery":"hls","playback_revision":1}'
        status, _, raw = await self.request(f"/viewers/{a['viewer_id']}/recovery", "POST", b"viewer", a["credential"]["token"], body)
        self.assertEqual(200, status)
        self.assertEqual(self.now, json.loads(raw)["server_time_ms"])
        self.assertTrue(all(call.args == (9,) for call in self.resolver.resolve_now.call_args_list))
        self.assertEqual(snapshot["expires_at_ms"], (await self.viewer_state(a))["expires_at_ms"])

    async def test_expiry_boundary_reaping_and_restart_requires_new_admission(self):
        a, b = await self.admit(channel_number=7), await self.admit()
        self.now = NOW + 29999
        self.assertEqual(200, (await self.send_heartbeat(a))[0])
        self.now = NOW + 30000
        registry = self.app.app.viewer_registry
        self.assertEqual(1, registry.reap_expired())
        self.assertEqual(401, (await self.send_heartbeat(b))[0])
        self.assertEqual(401, (await self.request(f"/viewers/{b['viewer_id']}/state", "GET", b"viewer", b["credential"]["token"]))[0])
        c = await self.admit()
        self.assertNotEqual(b["viewer_id"], c["viewer_id"])
        self.assertEqual(0, registry.reap_expired())
        restarted = create_app(SimpleNamespace(endpoint=Endpoint.new(4243)), self.clock, resolver=self.resolver)
        # Old instance token is rejected before dispatch, and a surviving
        # gateway with the new token cannot reuse the old scoped credential.
        self.assertEqual(401, (await self.send_heartbeat(a, app=restarted))[0])
        self.owner = restarted.app.owner
        self.assertEqual(401, (await self.send_heartbeat(a, app=restarted))[0])
        self.app = restarted
        new = await self.admit(channel_number=7)
        self.assertNotEqual(new["viewer_id"], a["viewer_id"])
        self.assertNotEqual(new["state"]["instance_id"], a["state"]["instance_id"])

    async def test_heartbeat_and_tune_race_preserves_both_updates(self):
        self.tuning_channels()
        a = await self.admit(channel_number=7)
        self.now += 10000
        results = await asyncio.gather(self.send_heartbeat(a, {"playback_revision": 0, "diagnostics": {"position_ms": 25}}),
            self.send_command(a, self.make_command("race", 0, "tune", channel_number=9)))
        self.assertEqual([200, 200], [result[0] for result in results])
        state = await self.viewer_state(a)
        self.assertEqual((9, 7, 1, 2, NOW + 40000), tuple(state[k] for k in
            ("channel_number", "previous_channel_number", "playback_revision", "state_version", "expires_at_ms")))
        self.assertEqual({}, self.app.app.viewer_registry._sessions[a["viewer_id"]].diagnostics)

    async def test_lifespan_reaper_reclaims_idle_slots_and_stops(self):
        self.owner.publish = Mock()
        self.owner.unpublish = Mock()
        self.app = create_app(self.owner, self.clock, resolver=self.resolver, max_viewers=1, session_timeout_seconds=1)
        await self.admit()
        registry = self.app.app.viewer_registry
        messages = asyncio.Queue()
        messages.put_nowait({"type": "lifespan.startup"})
        started = asyncio.Event()
        async def send(message):
            if message["type"] == "lifespan.startup.complete":
                started.set()
        task = asyncio.create_task(self.app({"type": "lifespan"}, messages.get, send))
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.now += 1000
            for _ in range(40):
                if not registry._sessions:
                    break
                await asyncio.sleep(0.05)
            self.assertFalse(registry._sessions)
            await self.admit()
        finally:
            messages.put_nowait({"type": "lifespan.shutdown"})
            await asyncio.wait_for(task, 2)
        self.owner.publish.assert_called_once()
        self.owner.unpublish.assert_called_once()
        self.now += 1000
        await asyncio.sleep(0.4)
        self.assertTrue(registry._sessions)  # background reaper has stopped

    async def test_idle_timeout_is_not_extended_by_backwards_wall_clock(self):
        registry = self.app.app.viewer_registry
        with patch.object(registry, "_lease_clock", return_value=100) as elapsed:
            a = await self.admit(channel_number=7)
            self.now = NOW - 5000
            elapsed.return_value = 110
            status, _, state = await self.send_heartbeat(a)
            self.assertEqual(200, status)
            self.assertEqual(self.now + 30000, state["expires_at_ms"])
            self.now -= 1000
            elapsed.return_value = 140
            self.assertEqual(401, (await self.send_heartbeat(a))[0])
            self.assertNotIn(a["viewer_id"], registry._sessions)
