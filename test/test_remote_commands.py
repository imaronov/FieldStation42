"""Verify command adapter parity without mixing targets or wire contracts."""
import asyncio
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import json
import tempfile
import importlib.util
import sys

from fs42.remote_commands import ChannelAction, ChannelCommand
from fs42.live_tv.sessions import validate_command, SessionError


def load_physical_api():
    """Load real route implementations without importing unrelated API routers."""
    folder = Path(__file__).resolve().parents[1] / "fs42/fs42_server/api"
    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    media = load("fs42_test_media", folder / "media.py")
    name = "fs42.fs42_server.api.media"
    original = sys.modules.get(name)
    sys.modules[name] = media
    try:
        return load("fs42_test_player", folder / "player.py")
    finally:
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original


class RemoteCommandTests(unittest.TestCase):
    def test_legacy_payloads_and_viewer_intents(self):
        for legacy, action, args, payload in (
            ("7", "tune", {"channel_number": 7}, {"command": "direct", "channel": 7}),
            ("up", "channel_up", {}, {"command": "up", "channel": -1}),
            ("down", "channel_down", {}, {"command": "down", "channel": -1}),
        ):
            with self.subTest(action=action):
                physical = ChannelCommand.from_physical_channel(legacy)
                viewer = ChannelCommand.from_viewer(action, args)
                self.assertEqual(physical, viewer)
                self.assertEqual(payload, physical.physical_payload())
        self.assertEqual({"command": "previous"}, ChannelCommand(ChannelAction.PREVIOUS).physical_payload())
        self.assertIsNone(ChannelCommand.from_physical_channel("previous"))
        self.assertIsNone(ChannelCommand.from_physical_channel("-1"))
        self.assertEqual(2**32, ChannelCommand.from_physical_channel(str(2**32)).channel_number)

    def test_viewer_validation_stays_narrow(self):
        for action, args in (
            ("tune", {"channel_number": True}), ("tune", {"channel_number": 2**31}),
            ("tune", {"channel_number": 1, "viewer_id": "other"}), ("channel_up", {"channel_number": 1}),
            ("direct", {"channel_number": 1}), ("exit", {}), ("guide", {}), ("system_volume", {}),
            ("break_in", {}), ("mpv_command", {}), ("previous", None),
        ):
            with self.subTest(action=action, args=args):
                with self.assertRaises(SessionError) as error:
                    validate_command({"command_id": "test", "expected_playback_revision": 0, "action": action, "args": args})
                self.assertEqual(400, error.exception.status)
                self.assertEqual("INVALID_REQUEST", error.exception.code)
        valid = {"command_id": "one", "expected_playback_revision": 2, "action": "tune", "args": {"channel_number": -1}}
        self.assertIs(valid, validate_command(valid))

    def test_physical_previous_keeps_legacy_queue(self):
        player = load_physical_api()
        queue = MagicMock()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(player_command_queue=queue)))
        self.assertEqual({"status": "ok"}, asyncio.run(player.player_previous_channel(request)))
        queue.put.assert_called_once_with({"command": "previous"})

    def test_physical_tuning_ipc_and_bundled_socket(self):
        player = load_physical_api()
        from fs42.player_ipc import PlayerCommandClient, PlayerCommandReceiver, PlayerUnavailable
        from fastapi import HTTPException
        with tempfile.TemporaryDirectory() as folder:
            socket = Path(folder) / "channel.socket"
            client = PlayerCommandClient(socket)
            receiver = PlayerCommandReceiver(socket)
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(player_command_queue=client)))
            with self.assertRaises(PlayerUnavailable):
                asyncio.run(player.player_channel("7", request))
            receiver.start()
            try:
                for value, payload in (("7", {"command": "direct", "channel": 7}),
                                       ("up", {"command": "up", "channel": -1}),
                                       ("down", {"command": "down", "channel": -1})):
                    self.assertEqual({"command": payload}, asyncio.run(player.player_channel(value, request)))
                    self.assertEqual(payload, receiver.queue.get(timeout=1))
                asyncio.run(player.player_previous_channel(request))
                self.assertEqual({"command": "previous"}, receiver.queue.get(timeout=1))
                self.assertIn("error", asyncio.run(player.player_channel("bad", request)))
                self.assertTrue(receiver.queue.empty())
            finally:
                receiver.close()
            disconnected = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(player_command_queue=None)))
            with self.assertRaises(HTTPException) as error:
                asyncio.run(player.player_previous_channel(disconnected))
            self.assertEqual(503, error.exception.status_code)
            with patch.object(player, "StationManager") as manager:
                manager.return_value.server_conf = {"channel_socket": socket}
                for value, payload in (("7", {"command": "direct", "channel": 7}),
                                       ("up", {"command": "up", "channel": -1}),
                                       ("down", {"command": "down", "channel": -1})):
                    self.assertEqual({"command": payload}, asyncio.run(player.player_channel(value, disconnected)))
                    self.assertEqual(payload, json.loads(socket.read_text()))

    @unittest.skipUnless(shutil.which("node"), "Node required")
    def test_frontend_adapters_use_explicit_target_only(self):
        js = Path(__file__).resolve().parents[1] / "fs42/fs42_server/static/remote_commands.js"
        harness = r"""
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
const window={}; vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),{window});
const physical=[], viewer=[];
const api={get:p=>physical.push(['GET',p]),post:p=>physical.push(['POST',p])};
const p=window.fs42RemoteCommands.physical(api);
const v=window.fs42RemoteCommands.viewer((action,args)=>viewer.push([action,args]));
p.tune(7);p.channelUp();p.channelDown();p.previous();p.guide();
assert.equal(viewer.length,0);
assert.deepEqual(physical,[['GET','player/channels/7'],['GET','player/channels/up'],['GET','player/channels/down'],['POST','player/channels/previous'],['POST','player/channels/guide']]);
v.tune(8);v.channelUp();v.channelDown();v.previous();
assert.equal(physical.length,5);
assert.deepEqual(JSON.parse(JSON.stringify(viewer)),[['tune',{channel_number:8}],['channel_up',{}],['channel_down',{}],['previous',{}]]);
assert.equal(v.guide,undefined);assert.equal(v.stop,undefined);
const failure=new Error('viewer offline');
const offline=window.fs42RemoteCommands.viewer(()=>{throw failure;});
assert.throws(()=>offline.previous(),e=>e===failure);assert.equal(physical.length,5);
"""
        result = subprocess.run([shutil.which("node"), "-e", harness, str(js)], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
