"""Backend foundation tests; core tests need only the standard library."""

import asyncio
import importlib.util
import http.client
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fs42.live_tv.app import create_app
from fs42.live_tv.clock import ServerClock
from fs42.live_tv.discovery import DiscoveryError, Endpoint, EndpointOwner, read_endpoint
from fs42.live_tv.service import load_settings, main, run_backend, serve_asgi


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = Path(directory.name) / "live_tv"

    def test_disabled_does_not_create_runtime_or_start_socket(self):
        serve = Mock()
        self.assertFalse(run_backend({"enabled": False}, self.runtime, serve))
        serve.assert_not_called()
        self.assertFalse(self.runtime.exists())

    def test_discovery_owner_and_cleanup(self):
        with EndpointOwner(self.runtime) as owner:
            self.assertEqual("127.0.0.1", owner.listener.getsockname()[0])
            self.assertFalse(owner.path.exists())
            owner.publish()
            endpoint = read_endpoint(self.runtime)
            self.assertEqual(owner.endpoint, endpoint)
            self.assertEqual(f"http://127.0.0.1:{owner.listener.getsockname()[1]}", endpoint.base_url)
            self.assertNotIn(endpoint.token, repr(endpoint))
            if os.name == "posix":
                self.assertEqual(0o700, stat.S_IMODE(self.runtime.stat().st_mode))
                self.assertEqual(0o600, stat.S_IMODE(owner.path.stat().st_mode))
            with socket.create_connection(("127.0.0.1", endpoint.port), timeout=1):
                pass
            with self.assertRaises(DiscoveryError):
                with EndpointOwner(self.runtime):
                    self.fail("Duplicate ownership")
            self.assertEqual(endpoint, read_endpoint(self.runtime))
        self.assertFalse((self.runtime / "endpoint.json").exists())
        with self.assertRaises(DiscoveryError):
            read_endpoint(self.runtime)

    def test_crash_recovery_replaces_credentials_and_record(self):
        script = ("import sys; from fs42.live_tv.discovery import EndpointOwner; "
                  "owner=EndpointOwner(sys.argv[1]); owner.__enter__(); owner.publish(); "
                  "print('ready', flush=True); sys.stdin.read()")
        with subprocess.Popen([sys.executable, "-u", "-c", script, str(self.runtime)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual("ready", child.stdout.readline().strip())
                old = read_endpoint(self.runtime)
                with self.assertRaises(DiscoveryError):
                    with EndpointOwner(self.runtime):
                        self.fail("Duplicate ownership")
            finally:
                child.kill()
                child.wait(timeout=5)
        self.assertEqual(old, read_endpoint(self.runtime))  # stale record
        with EndpointOwner(self.runtime) as new:
            self.assertFalse(new.path.exists())
            new.publish()
            self.assertNotEqual(old.token, new.endpoint.token)
            self.assertNotEqual(old.instance_id, new.endpoint.instance_id)
            self.assertEqual(new.endpoint, read_endpoint(self.runtime))

    def test_rejects_invalid_discovery_and_untrusted_host_input(self):
        self.runtime.mkdir(mode=0o700)
        endpoint_file = self.runtime / "endpoint.json"
        original = Endpoint.new(4243).as_record()
        for changes in ({"port": 0}, {"port": True}, {"port": 65536}, {"port": "4243"},
                        {"api_version": 2}, {"token": "short"}, {"instance_id": "../wrong"},
                        {"host": "example.com"}):
            endpoint_file.write_text(json.dumps({**original, **changes}), encoding="utf-8")
            if os.name == "posix":
                endpoint_file.chmod(0o600)
            with self.subTest(changes=changes), self.assertRaises(DiscoveryError):
                read_endpoint(self.runtime)
        endpoint_file.write_text("x" * 4097, encoding="utf-8")
        with self.assertRaises(DiscoveryError):
            read_endpoint(self.runtime)

    @unittest.skipUnless(os.name == "posix", "POSIX owner-only permissions")
    def test_refuses_group_or_world_readable_runtime(self):
        self.runtime.mkdir(mode=0o755)
        with self.assertRaises(DiscoveryError):
            with EndpointOwner(self.runtime):
                self.fail("Unsafe runtime")

    def test_backend_releases_owner_on_serve_failure(self):
        def failed_serve(app, listener):
            raise RuntimeError("failed startup")
        with self.assertRaisesRegex(RuntimeError, "failed startup"):
            run_backend({"enabled": True}, self.runtime, failed_serve)
        with EndpointOwner(self.runtime):
            pass

    def test_backend_owns_recovery_worker_even_on_serve_failure(self):
        from fs42.live_tv.recovery import ScheduleBuildRequests

        agent = Mock()
        agent.request_build.return_value = True
        requests = ScheduleBuildRequests(factory=Mock(return_value=agent))
        def failed_serve(app, listener):
            self.assertTrue(app.app.schedule_resolver._request_build("A"))
            raise RuntimeError("serve failed")
        with patch("fs42.live_tv.service.ScheduleBuildRequests", return_value=requests):
            with self.assertRaisesRegex(RuntimeError, "serve failed"):
                run_backend({"enabled": True}, self.runtime, failed_serve)
        agent.request_build.assert_called_once_with("A")
        agent.stop.assert_called_once_with()
        self.assertFalse(requests.request_build("A"))

    def test_backend_passes_validated_quality_settings(self):
        def serve(app, listener):
            self.assertEqual("720p", app.app.media_delivery._max_resolution)
            self.assertEqual(2200, app.app.media_delivery._max_bitrate_kbps)
        self.assertTrue(run_backend({"enabled": True, "max_resolution": "720p",
                                     "max_bitrate_kbps": 2200}, self.runtime, serve))

    def test_backend_run_publishes_and_cleans_up_through_lifespan(self):
        def serve(app, listener):
            self.assertEqual("127.0.0.1", listener.getsockname()[0])
            events = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

            async def receive():
                return next(events)

            async def send(message):
                if message["type"] == "lifespan.startup.complete":
                    self.assertEqual(listener.getsockname()[1], read_endpoint(self.runtime).port)

            asyncio.run(app({"type": "lifespan"}, receive, send))

        self.assertTrue(run_backend({"enabled": True}, self.runtime, serve))
        self.assertFalse((self.runtime / "endpoint.json").exists())

    @unittest.skipUnless(importlib.util.find_spec("uvicorn"), "requires installed Uvicorn")
    def test_real_uvicorn_http_health(self):
        script = ("import sys; from fs42.live_tv.service import run_backend; "
                  "run_backend({'enabled': True}, sys.argv[1])")
        with subprocess.Popen([sys.executable, "-u", "-c", script, str(self.runtime)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            try:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        endpoint = read_endpoint(self.runtime)
                        with socket.create_connection(("127.0.0.1", endpoint.port), timeout=0.5):
                            pass
                        break
                    except (DiscoveryError, OSError):
                        if time.monotonic() >= deadline or child.poll() is not None:
                            self.fail("Live TV server did not start")
                        time.sleep(0.1)
                conn = http.client.HTTPConnection("127.0.0.1", endpoint.port, timeout=5)
                try:
                    conn.request("GET", "/internal/v1/health")
                    response = conn.getresponse()
                    self.assertEqual(401, response.status)
                    response.read()
                    conn.request("GET", "/internal/v1/health", headers={
                        "X-FS42-Internal-Token": endpoint.token, "X-FS42-Actor": "gateway",
                        "X-FS42-Request-ID": "integration-health",
                    })
                    response = conn.getresponse()
                    self.assertEqual(200, response.status)
                    self.assertEqual(endpoint.instance_id, json.loads(response.read())["instance_id"])
                finally:
                    conn.close()
            finally:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


class AppTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.owner = EndpointOwner(Path(directory.name) / "live_tv")
        self.owner.__enter__()
        self.addCleanup(self.owner.close)
        self.app = create_app(self.owner)

    def scope(self, **overrides):
        return {"type": "http", "method": "GET", "path": "/internal/v1/health",
                "client": ("127.0.0.1", 1234), "headers": [
                    (b"x-fs42-internal-token", self.owner.endpoint.token.encode()),
                    (b"x-fs42-actor", b"gateway"), (b"x-fs42-request-id", b"health-1")],
                **overrides}

    async def call(self, scope):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            messages.append(message)

        await self.app(scope, receive, send)
        return messages

    async def test_authenticated_health_only(self):
        start, body = await self.call(self.scope())
        health = json.loads(body["body"])
        self.assertEqual(200, start["status"])
        self.assertEqual({"api_version", "instance_id", "status", "server_time_ms"}, set(health))
        self.assertEqual(1, health["api_version"])
        self.assertEqual(self.owner.endpoint.instance_id, health["instance_id"])
        self.assertEqual("degraded", health["status"])
        self.assertEqual(b"health-1", dict(start["headers"])[b"x-fs42-request-id"])
        self.assertNotIn(self.owner.endpoint.token, body["body"].decode())
        for method, path in [("GET", "/player/status"),
                             ("GET", "/live-tv/v1/health"), ("POST", "/internal/v1/health")]:
            start, body = await self.call(self.scope(method=method, path=path))
            self.assertEqual(404, start["status"])
            self.assertEqual("NOT_FOUND", json.loads(body["body"])["code"])
        start, body = await self.call(self.scope(method="POST", path="/internal/v1/viewers"))
        self.assertEqual(403, start["status"])
        self.assertEqual("FORBIDDEN", json.loads(body["body"])["code"])

    async def test_health_uses_fresh_authoritative_clock_not_client_time(self):
        now = Mock(side_effect=[1760000000123456789, 1760000000987654321])
        self.app = create_app(self.owner, ServerClock(now))
        scope = self.scope(query_string=b"server_time_ms=0")
        scope["headers"].append((b"x-client-time-ms", b"123"))
        start, body = await self.call(scope)
        self.assertEqual(1760000000123, json.loads(body["body"])["server_time_ms"])
        self.assertEqual(b"no-store", dict(start["headers"])[b"cache-control"])
        _, body = await self.call(scope)
        self.assertEqual(1760000000987, json.loads(body["body"])["server_time_ms"])
        self.assertEqual(2, now.call_count)

    async def test_missing_duplicate_invalid_headers_and_nonlocal_peer(self):
        headers = self.scope()["headers"]
        for scope, expected in [
            (self.scope(headers=[]), 401),
            (self.scope(headers=headers + [headers[0]]), 401),
            (self.scope(client=("192.0.2.1", 1234)), 401),
            (self.scope(headers=[(b"x-fs42-internal-token", b"wrong"), *headers[1:]]), 401),
            (self.scope(headers=[headers[0], (b"x-fs42-actor", b"admin"), headers[2]]), 403),
            (self.scope(headers=[*headers[:2], (b"x-fs42-request-id", b"bad id")]), 400),
        ]:
            start, body = await self.call(scope)
            self.assertEqual(expected, start["status"])
            self.assertNotIn(self.owner.endpoint.token, body["body"].decode())

    async def test_websocket_never_upgrades_in_foundation(self):
        for headers in ([], self.scope()["headers"]):
            messages = await self.call(self.scope(type="websocket", headers=headers))
            self.assertEqual([{"type": "websocket.close", "code": 1008}], messages)

    async def test_lifespan_publication_and_cleanup(self):
        events = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
        sent = []

        async def receive():
            return next(events)

        async def send(message):
            sent.append(message["type"])
            if message["type"] == "lifespan.startup.complete":
                self.assertEqual(self.owner.endpoint, read_endpoint(self.owner.runtime_dir))
            elif message["type"] == "lifespan.shutdown.complete":
                self.assertFalse(self.owner.path.exists())

        await self.app({"type": "lifespan"}, receive, send)
        self.assertEqual(["lifespan.startup.complete", "lifespan.shutdown.complete"], sent)


class EntryPointTests(unittest.TestCase):
    def test_settings_reuse_station_io_without_station_manager(self):
        io = Mock()
        io.load_main_config.return_value = {"live_tv": {"enabled": True}}
        io.resolve_live_tv_config.return_value = {"enabled": True, "max_viewers": 10}
        with patch.dict(sys.modules, {"fs42.station_io": SimpleNamespace(StationIO=lambda: io)}):
            self.assertEqual({"enabled": True, "max_viewers": 10}, load_settings())
        io.resolve_live_tv_config.assert_called_once_with({"enabled": True})

    def test_uvicorn_adapter_uses_prebound_socket_and_disables_proxy_headers(self):
        config, server = Mock(), Mock()
        server.return_value.started = True
        with patch.dict(sys.modules, {"uvicorn": SimpleNamespace(Config=config, Server=server)}):
            app, sock = Mock(), Mock()
            serve_asgi(app, sock)
        kwargs = config.call_args.kwargs
        self.assertEqual("127.0.0.1", kwargs["host"])
        self.assertEqual(0, kwargs["port"])
        self.assertEqual(1, kwargs["workers"])
        self.assertFalse(kwargs["proxy_headers"])
        self.assertFalse(kwargs["access_log"])
        server.return_value.run.assert_called_once_with(sockets=[sock])

    def test_main_disabled_and_failed_start_exit_codes(self):
        with patch("fs42.live_tv.service.load_settings", return_value={"enabled": False}):
            self.assertEqual(0, main([]))
        with patch("fs42.live_tv.service.load_settings", side_effect=ValueError("invalid")):
            self.assertEqual(1, main([]))

    def test_module_cli_help_needs_no_optional_dependencies(self):
        result = subprocess.run([sys.executable, "-B", "-m", "fs42.live_tv", "--help"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("headless", result.stdout)


if __name__ == "__main__":
    unittest.main()
