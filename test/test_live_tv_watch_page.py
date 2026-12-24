"""Static Watch TV shell and its presentation-only JavaScript contract."""

from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "fs42/fs42_server/static"


class Markup(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.elements = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class WatchPageTests(unittest.TestCase):
    def setUp(self):
        self.html = (STATIC / "watch_tv.html").read_text(encoding="utf-8")
        self.css = (STATIC / "watch_tv.css").read_text(encoding="utf-8")
        self.js = STATIC / "watch_tv.js"
        self.markup = Markup(self.html)
        self.ids = {attrs["id"]: (tag, attrs) for tag, attrs in self.markup.elements if "id" in attrs}

    def test_static_assets_and_semantic_landmarks(self):
        all_ids = [attrs["id"] for _, attrs in self.markup.elements if "id" in attrs]
        self.assertEqual(len(set(all_ids)), len(all_ids))
        self.assertEqual(1, sum(tag == "main" for tag, _ in self.markup.elements))
        self.assertEqual(1, sum(tag == "h1" for tag, _ in self.markup.elements))
        self.assertEqual("section", next(tag for tag, attrs in self.markup.elements
                                         if attrs.get("aria-labelledby") == "watch-tv-player-title"))
        self.assertEqual("aside", next(tag for tag, attrs in self.markup.elements
                                       if attrs.get("aria-labelledby") == "watch-tv-channels-title"))
        for _, attrs in self.markup.elements:
            if "aria-labelledby" in attrs:
                self.assertTrue(all(ref in self.ids for ref in attrs["aria-labelledby"].split()))
        assets = {attrs.get("href") or attrs.get("src") for tag, attrs in self.markup.elements
                  if tag in ("link", "script")}
        self.assertEqual({"/static/themes/default.css", "/static/watch_tv.css", "/static/watch_tv.js", "/static/remote_commands.js"}, assets)
        for asset in assets:
            self.assertTrue((STATIC / asset.removeprefix("/static/")).is_file(), asset)

    def test_safe_empty_playback_and_accessible_status(self):
        _, video = self.ids["watch-tv-video"]
        self.assertIn("playsinline", video)
        self.assertIn("hidden", video)
        self.assertEqual("none", video["preload"])
        self.assertNotIn("src", video)
        self.assertNotIn("autoplay", video)
        self.assertFalse(any(tag in ("source", "iframe", "track") for tag, _ in self.markup.elements))
        _, status = self.ids["watch-tv-status"]
        self.assertEqual("disconnected", status["data-status"])
        self.assertEqual("status", status["role"])
        self.assertEqual("polite", status["aria-live"])
        self.assertIn("watch-tv-channel-list", self.ids)
        self.assertIn("watch-tv-slate", self.ids)
        self.assertNotIn("/internal/v1", self.html)
        self.assertNotIn("/player/", self.html)

    def test_responsive_shell_has_no_fixed_overflow_layout(self):
        self.assertIn('name="viewport" content="width=device-width, initial-scale=1.0"', self.html)
        self.assertIn("aspect-ratio: 16 / 9", self.css)
        self.assertRegex(self.css, r"\.watch-tv-layout\s*\{[^}]*grid-template-columns: minmax\(0, 1fr\);")
        self.assertIn("repeat(2, minmax(0, 1fr))", self.css)
        self.assertIn("overflow-y: auto", self.css)
        self.assertIn("--watch-tv-control-min: max(44px, 2.6em)", self.css)
        self.assertIn("@media (min-width: 100em)", self.css)
        self.assertIn("focus-visible", self.css)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for JavaScript runtime check")
    def test_status_hook_matches_contract_and_performs_no_network_or_storage(self):
        spec = (ROOT / "docs/LIVE_TV_SERVICE_CONTRACT.md").read_text(encoding="utf-8")
        line = next(line for line in spec.splitlines() if line.startswith("Viewer status enum:"))
        statuses = re.findall(r"`([a-z_]+)`", line.split(". ", 1)[0])
        self.assertEqual(9, len(statuses))
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const [path, statuses] = process.argv.slice(1);
const indicator = { dataset: {} }, label = { textContent: '' };
let callback;
const document = {
    readyState: 'loading',
    getElementById: id => ({ 'watch-tv-status': indicator, 'watch-tv-status-label': label })[id],
    addEventListener(event, handler, options) {
        assert.equal(event, 'DOMContentLoaded');
        assert.equal(options.once, true);
        callback = handler;
    }
};
const forbidden = () => { throw Error('Unexpected network/storage access'); };
const window = { fetch: forbidden, localStorage: { getItem: forbidden, setItem: forbidden } };
vm.runInNewContext(fs.readFileSync(path, 'utf8'), { window, document, fetch: forbidden, XMLHttpRequest: forbidden, WebSocket: forbidden });
callback();
assert.equal(indicator.dataset.status, 'disconnected');
assert.equal(label.textContent, 'Not connected');
for (const value of JSON.parse(statuses)) {
    window.fs42WatchTV.renderStatus(value);
    assert.equal(indicator.dataset.status, value);
    assert.ok(label.textContent);
}
for (const invalid of ['__proto__', '<img src=x onerror=alert(1)>', null, {}, ['playing']]) {
    window.fs42WatchTV.renderStatus(invalid);
    assert.equal(indicator.dataset.status, 'disconnected');
    assert.equal(label.textContent, 'Not connected');
}
"""
        result = subprocess.run([shutil.which("node"), "-e", script, str(self.js), json.dumps(statuses)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
