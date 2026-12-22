"""Contract-only checks; this task does not create API handlers or a service."""

import itertools
import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = json.loads((ROOT / "docs/live_tv_contract_v1.json").read_text(encoding="utf-8"))
SPEC = (ROOT / "docs/LIVE_TV_SERVICE_CONTRACT.md").read_text(encoding="utf-8")
ROUTES = CONTRACT["routes"]


def overlaps(first, second):
    """Whether two route templates can match the same concrete path."""
    a, b = first.split("/"), second.split("/")
    return len(a) == len(b) and all(x == y or x.startswith("{") or y.startswith("{")
                                    for x, y in zip(a, b))


class ContractTests(unittest.TestCase):
    def test_versioned_loopback_gateway_and_private_routes(self):
        self.assertEqual(1, CONTRACT["api_version"])
        self.assertEqual("/live-tv/v1", CONTRACT["public_prefix"])
        self.assertEqual("/internal/v1", CONTRACT["internal_prefix"])
        self.assertEqual("loopback-http-websocket", CONTRACT["transport"])
        self.assertEqual("X-FS42-Internal-Token", CONTRACT["internal_auth_header"])
        self.assertEqual({"/health", "/config/reload"},
                         {r["path"] for r in ROUTES if r["exposure"] == "internal"})
        for route in ROUTES:
            if route["exposure"] == "internal":
                self.assertEqual(["gateway"], route["actors"])
            else:
                self.assertNotIn("gateway", route["actors"])

    def test_unique_unambiguous_method_path_pairs(self):
        for route in ROUTES:
            self.assertRegex(route["path"], r"^/(?:[a-z0-9._-]+|\{[a-z_]+\})(?:/(?:[a-z0-9._-]+|\{[a-z_]+\}))*$")
            self.assertNotIn("..", route["path"])
            self.assertIn(route["method"], {"GET", "HEAD", "POST", "PATCH", "DELETE", "WS"})
            self.assertIn(route["exposure"], {"proxy", "console", "internal"})
        for a, b in itertools.combinations(ROUTES, 2):
            if a["method"] == b["method"]:
                self.assertFalse(overlaps(a["path"], b["path"]), (a, b))

    def test_actor_isolation_and_media_access(self):
        for route in ROUTES:
            path, actors = route["path"], route["actors"]
            if path.startswith("/admin/"):
                self.assertEqual(["admin"], actors)
            elif path.startswith("/viewers/{viewer_id}"):
                self.assertEqual(["viewer"], actors)
            elif path.startswith("/remotes/{remote_id}"):
                self.assertEqual(["remote"], actors)
                self.assertNotIn("media", path)
                self.assertNotIn("hls", path)
            elif path == "/viewers":
                self.assertEqual(["admission"], actors)
            elif path == "/pairings/redeem":
                self.assertEqual(["pairing"], actors)
            else:
                self.assertEqual("internal", route["exposure"])
            if route["response"] in {"MediaBytes", "MediaHeaders", "Playlist"}:
                self.assertTrue(path.startswith("/viewers/{viewer_id}/"))
                self.assertEqual(["viewer"], actors)
            if route["method"] == "HEAD":
                self.assertTrue(any(r["method"] == "GET" and r["path"] == path for r in ROUTES))

    def test_admin_lifecycle_and_config_never_forwarded(self):
        self.assertEqual("fs42-live-tv.service", CONTRACT["service_unit"])
        for route in ROUTES:
            if route["path"] in {"/admin/service", "/admin/settings"}:
                self.assertEqual("console", route["exposure"])
                self.assertEqual(["admin"], route["actors"])
            if route["exposure"] == "console":
                self.assertIn(route["path"], {"/admin/service", "/admin/settings"})

    def test_command_actions_match_documented_table(self):
        table = dict()
        for line in SPEC.splitlines():
            match = re.match(r"^\| (.*?) \| (.*?) \| viewer, remote \|$", line)
            if not match:
                continue
            actions = re.findall(r"`([a-z_]+)`", match[1])
            args = re.findall(r"`([a-z_]+)`", match[2])
            for action in actions:
                table[action] = args
        self.assertEqual(CONTRACT["command_actions"], table)
        for action in CONTRACT["command_actions"]:
            self.assertNotIn(action, {"exit", "mpv_command", "play_file", "system_volume", "break_in"})
        for actor in ("viewer", "remote"):
            commands = [r for r in ROUTES if r["request"] == "Command" and r["actors"] == [actor]]
            events = [r for r in ROUTES if r["method"] == "WS" and r["actors"] == [actor]]
            self.assertEqual(1, len(commands))
            self.assertEqual(1, len(events))
            self.assertEqual("CommandResult", commands[0]["response"])
            self.assertEqual("CommandFrame", events[0]["request"])

    def test_every_payload_type_is_documented_and_config_fields_exist(self):
        for route in ROUTES:
            for key in ("request", "response"):
                self.assertIn(f'`{route[key]}`', SPEC, (route["path"], key))
        schema = json.loads((ROOT / "fs42/main_config_schema.json").read_text(encoding="utf-8"))
        fields = schema["properties"]["live_tv"]["properties"]
        for key in ("enabled", "allow_new_connections", "max_viewers", "session_timeout_seconds",
                    "allow_remote_pairing", "pairing_token_ttl_seconds", "max_paired_remotes",
                    "max_resolution", "max_bitrate_kbps", "max_total_bandwidth_kbps",
                    "max_concurrent_transcodes", "segment_cache_mb"):
            self.assertIn(key, fields)


if __name__ == "__main__":
    unittest.main()
