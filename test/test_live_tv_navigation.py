"""Console navigation is independent of the physical player and viewer admission."""

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch


STATIC = Path(__file__).resolve().parents[1] / "fs42/fs42_server/static"


class WatchNavigationTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required for JavaScript runtime check")
    def test_menu_feature_and_player_queue_are_independent(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const existing = ['/', '/static/catalog_directory_manager.html', '/static/catalog.html',
    '/static/schedule.html', '/static/guide.html', '/static/stations.html', '/static/manage.html'];
async function check(features, queue, watch, remote) {
    const calls = [];
    const window = {
        fetch: () => { throw Error('Unexpected direct fetch'); },
        addEventListener: () => {},
        fs42Api: { async get(endpoint, options) {
            calls.push(endpoint);
            if (endpoint === 'summary/features') {
                assert.equal(options.cache, 'no-store');
                if (features instanceof Error) throw features;
                return features;
            }
            assert.equal(endpoint, 'player/status/queue_connected');
            if (queue instanceof Error) throw queue;
            return {queue_connected: queue};
        } }
    };
    vm.runInNewContext(source, {window, console: {log: () => {}}});
    const menu = await window.fs42Common.createMainMenu();
    assert.deepEqual(calls.sort(), ['player/status/queue_connected', 'summary/features']);
    const links = [...menu.matchAll(/href="([^"]+)" class="pure-menu-link"/g)].map(m => m[1]);
    assert.equal(links.includes('/static/watch_tv.html'), watch);
    assert.equal(links.includes('/static/remote.html'), remote);
    assert.deepEqual(links.filter(link => !['/static/watch_tv.html', '/static/remote.html'].includes(link)), existing);
    assert.equal((menu.match(/>Watch TV<\/a>/g) || []).length, watch ? 1 : 0);
    assert.equal((menu.match(/>Remote<\/a>/g) || []).length, remote ? 1 : 0);
    assert.ok(menu.includes('class="menu-toggle"'));
}
(async () => {
    for (const queue of [true, false, new Error('headless')]) {
        await check({live_tv_enabled: true}, queue, true, queue === true);
        for (const flags of [{live_tv_enabled: false}, {}, null, {live_tv_enabled: 'true'}, new Error('old server')])
            await check(flags, queue, false, queue === true);
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(STATIC / "common.js")],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue((STATIC / "watch_tv.html").is_file())


class ConsoleFeaturesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fs42.fs42_server import auth
        from fs42.fs42_server.api import summary
        from starlette.requests import Request
        from starlette.responses import Response
        cls.auth, cls.summary = auth, summary
        cls.Request, cls.Response = Request, Response

    def test_feature_response_is_read_only_and_exposes_only_boolean(self):
        route = next(r for r in self.summary.router.routes if r.path == "/summary/features")
        self.assertEqual({"GET"}, route.methods)
        for config, expected in (({}, False), ({"live_tv": {}}, False),
                                 ({"live_tv": {"enabled": False}}, False),
                                 ({"live_tv": {"enabled": True, "internal_secret": "private"}, "api_key": "private"}, True),
                                 ({"live_tv": {"enabled": "true"}}, False)):
            with self.subTest(config=config), patch.object(self.summary, "StationManager", return_value=SimpleNamespace(server_conf=config)):
                response = route.endpoint()
                self.assertEqual({"live_tv_enabled": expected}, json.loads(response.body))
                self.assertEqual("no-store", response.headers["cache-control"])

    def test_discovery_is_public_but_watch_page_uses_existing_authentication(self):
        auth = self.auth
        key = "test-console-key"
        async def call_next(_):
            return self.Response("ok")

        def request(path, method="GET", headers=()):
            return self.Request({"type": "http", "method": method, "path": path,
                                 "headers": list(headers), "query_string": b""})

        def run(path, method="GET", headers=()):
            return asyncio.run(auth.auth_middleware(request(path, method, headers), call_next))

        with patch.object(auth, "API_KEY_AUTH_ENABLED", True), patch.object(auth, "StationManager", return_value=SimpleNamespace(api_key=lambda: key)):
            self.assertEqual(200, run("/summary/features").status_code)
            self.assertEqual(401, run("/summary/features", "POST").status_code)
            self.assertEqual(200, run("/player/status/queue_connected").status_code)
            self.assertEqual(200, run("/static/remote.html").status_code)
            path = "/static/watch_tv.html"
            redirected = run(path, headers=[(b"accept", b"text/html")])
            self.assertEqual(302, redirected.status_code)
            self.assertEqual("/login?next=%2Fstatic%2Fwatch_tv.html", redirected.headers["location"])
            self.assertEqual(401, run(path).status_code)
            cookie = f"{auth.SESSION_COOKIE}={auth.session_token(key)}".encode()
            self.assertEqual(200, run(path, headers=[(b"cookie", cookie)]).status_code)
            self.assertEqual(200, run(path, headers=[(b"x-api-key", key.encode())]).status_code)
            self.assertEqual(401, run("/static/watch_tv.js").status_code)
        with patch.object(auth, "API_KEY_AUTH_ENABLED", False):
            self.assertEqual(200, run("/static/watch_tv.html").status_code)
