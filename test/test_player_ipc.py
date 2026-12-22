import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from fs42.player_ipc import PlayerCommandClient, PlayerCommandReceiver, PlayerUnavailable


class PlayerIPCTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.channel_socket = Path(self.directory.name) / "channel.socket"
        self.client = PlayerCommandClient(self.channel_socket)
        self.receiver = PlayerCommandReceiver(self.channel_socket)
        self.addCleanup(self.receiver.close)

    def test_connect_disconnect_reconnect(self):
        self.assertFalse(self.client)
        with self.assertRaises(PlayerUnavailable):
            self.client.put({"command": "up"})
        self.receiver.start()
        self.assertTrue(self.client)
        for command in ({"command": "direct", "channel": 4}, {"command": "web_key", "key": "Enter"}, {"command": "exit"}):
            self.client.put(command)
            self.assertEqual(self.receiver.queue.get(timeout=1), command)
        self.receiver.close()
        self.assertFalse(self.client)
        self.assertFalse(self.client.path.exists())
        replacement = PlayerCommandReceiver(self.channel_socket)
        self.addCleanup(replacement.close)
        replacement.start()
        self.assertTrue(self.client)
        self.assertTrue(replacement.queue.empty())

    def test_duplicate_receiver_cannot_replace_active_endpoint(self):
        self.receiver.start()
        duplicate = PlayerCommandReceiver(self.channel_socket)
        with self.assertRaises(RuntimeError):
            duplicate.start()
        duplicate.close()
        self.assertTrue(self.client)

    def test_rejects_unauthenticated_and_invalid_commands(self):
        self.receiver.start()
        endpoint = json.loads(self.client.path.read_text())
        with socket.create_connection(("127.0.0.1", endpoint["port"]), timeout=2) as conn:
            conn.sendall(b'{"token":"invalid","message":{"command":"exit"}}\n')
            self.assertEqual(conn.recv(16), b"")
        with self.assertRaises(PlayerUnavailable):
            self.client.put({"bad": "message"})
        with self.assertRaises(PlayerUnavailable):
            self.client.put({"command": "ticker", "message": "x" * (256 * 1024)})
        self.assertTrue(self.receiver.queue.empty())

    def test_bounded_queue(self):
        self.receiver.start()
        for _ in range(self.receiver.queue.maxsize):
            self.client.put({"command": "up"})
        with self.assertRaises(PlayerUnavailable):
            self.client.put({"command": "exit"})
        self.assertTrue(self.client)

    def test_independent_process_and_crash_recovery(self):
        script = """
import sys
from fs42.player_ipc import PlayerCommandReceiver
receiver = PlayerCommandReceiver(sys.argv[1])
receiver.start()
print('ready', flush=True)
print(receiver.queue.get(timeout=10)['command'], flush=True)
sys.stdin.read()
"""
        with subprocess.Popen([sys.executable, "-u", "-c", script, str(self.channel_socket)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
            try:
                self.assertEqual(process.stdout.readline().strip(), "ready")
                self.assertTrue(self.client)
                self.client.put({"command": "exit"})
                self.assertEqual(process.stdout.readline().strip(), "exit")
            finally:
                process.kill()
                process.wait(timeout=5)
        self.assertTrue(self.client.path.exists())  # stale rendezvous after crash
        self.assertFalse(self.client)
        self.receiver.start()
        self.assertTrue(self.client)
        self.assertTrue(self.receiver.queue.empty())


if __name__ == "__main__":
    unittest.main()
