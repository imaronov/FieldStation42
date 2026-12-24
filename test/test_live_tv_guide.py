"""Read-only metadata projection and viewer-scoped guide authorization."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from fs42.liquid_io import LiquidIO
from fs42.play_point_query import PlayPointQuery
from fs42.live_tv.clock import ServerClock
from fs42.live_tv.playback import ScheduleResolver, GUIDE_LIMIT
from fs42.live_tv.sessions import ViewerRegistry, SessionError


class GuideTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.io = LiquidIO.__new__(LiquidIO)
        self.io.db_path = str(Path(folder.name) / 'guide.db')
        self.start = datetime(2026, 12, 23, 12)
        self.now = int(self.start.replace(tzinfo=timezone.utc).timestamp() * 1000)
        self.clock = ServerClock(lambda: self.now * 1_000_000, timezone.utc)
        with self.io._get_connection() as db:
            db.execute('CREATE TABLE liquid_blocks (station, title, liquid_type, start_time, end_time, plan_json)')
        query = PlayPointQuery.__new__(PlayPointQuery)
        query._io = self.io
        query.get_program_metadata = Mock(wraps=query.get_program_metadata)
        self.query = query
        stations = [dict(channel_number=n, network_name=name, network_type='standard', **extra)
                    for n, name, extra in [(7, 'seven', {}), (8, 'locked', {'parental_controls': True}),
                                          (9, 'hidden', {'hidden': True}), (10, 'empty', {})]]
        manager = SimpleNamespace(stations=stations, server_conf={'parental_controls_pin': '1234'},
                                  station_by_channel=lambda n: next((s for s in stations if s['channel_number'] == n), None))
        self.resolver = ScheduleResolver(query=query, stations=manager, clock=self.clock, request_build=Mock())
        self.registry = ViewerRegistry(self.clock, self.resolver, 'instance', max_viewers=2)

    def insert(self, station, title, start_minutes, end_minutes, kind='LiquidBlock'):
        with self.io._get_connection() as db:
            db.execute('INSERT INTO liquid_blocks VALUES (?, ?, ?, ?, ?, ?)',
                       (station, title, kind, self.start + timedelta(minutes=start_minutes),
                        self.start + timedelta(minutes=end_minutes), '/private/path/media.mp4'))

    def test_visible_unlocked_metadata_and_boundaries(self):
        self.insert('seven', 'Past', -60, 0)
        self.insert('seven', '<Current>', 0, 30)
        self.insert('seven', 'Offair', 30, 60, 'LiquidWebBlock')
        for n in range(60, 180, 5):
            self.insert('seven', f'Later {n}', n, n + 5)
        self.insert('locked', 'Private locked', 0, 60)
        self.insert('hidden', 'Private hidden', 0, 60)
        a = self.registry.create({'channel_number': 7})
        b = self.registry.create({'channel_number': 10})
        aid, token = a['viewer_id'], a['credential']['token'].encode()
        data = self.registry.channels(aid, token)
        self.assertEqual([7, 8, 10], [row['channel_number'] for row in data['guide']])
        current, locked, empty = data['guide']
        self.assertEqual('<Current>', current['current']['title'])
        self.assertEqual(self.now, current['current']['program_start_ms'])
        self.assertEqual(self.now + 1800000, current['current']['program_end_ms'])
        self.assertEqual('Off air', current['upcoming'][0]['title'])
        self.assertLessEqual(1 + len(current['upcoming']), GUIDE_LIMIT)
        self.assertEqual({'channel_number': 8, 'current': None, 'upcoming': [], 'status': 'locked'}, locked)
        self.assertEqual('unavailable', empty['status'])
        self.assertNotIn('Private', str(data)); self.assertNotIn('/private/', str(data))
        self.assertEqual(['seven', 'empty'], [call.args[0] for call in self.query.get_program_metadata.call_args_list])
        self.resolver._request_build.assert_not_called()
        self.assertEqual(aid, data['viewer_id']); self.assertEqual(0, data['playback_revision'])
        self.assertEqual(a['state'], self.registry.state(aid, token))  # no tune, expiry renewal or playback mutation
        with self.assertRaises(SessionError):
            self.registry.channels(aid, b['credential']['token'].encode())
        self.now += 1800000
        # New viewer because the old lease expired, not a guide-triggered extension.
        with self.assertRaises(SessionError):
            self.registry.channels(aid, token)
        c = self.registry.create({'channel_number': 7})
        fresh = self.registry.channels(c['viewer_id'], c['credential']['token'].encode())
        self.assertEqual('Off air', fresh['guide'][0]['current']['title'])

    def test_missing_schedule_read_failure_does_not_hide_channels(self):
        self.query.get_program_metadata.side_effect = sqlite3.OperationalError('private database error')
        a = self.registry.create({})
        data = self.registry.channels(a['viewer_id'], a['credential']['token'].encode())
        self.assertEqual([7, 8, 10], [c['channel_number'] for c in data['channels']])
        self.assertEqual('unavailable', data['guide'][0]['status'])
        self.assertNotIn('private database error', str(data))

    def test_policy_and_revision_rechecked_after_guide_read(self):
        self.insert('seven', 'Protected after read', 0, 60)
        a = self.registry.create({'channel_number': 7})
        aid, token = a['viewer_id'], a['credential']['token'].encode()
        original = self.resolver.viewer_program_guide
        def lock_after_read(channels, reading):
            rows = original(channels, reading)
            self.resolver._stations.station_by_channel(7)['parental_controls'] = True
            return rows
        self.resolver.viewer_program_guide = lock_after_read
        data = self.registry.channels(aid, token)
        self.assertEqual('locked', data['guide'][0]['status'])
        self.assertNotIn('Protected after read', str(data))
        def tune_after_read(channels, reading):
            rows = original(channels, reading)
            self.registry.command(aid, token, {'command_id': 'changed', 'expected_playback_revision': 0,
                                               'action': 'tune', 'args': {'channel_number': 10}})
            return rows
        self.resolver.viewer_program_guide = tune_after_read
        with self.assertRaises(SessionError) as error:
            self.registry.channels(aid, token)
        self.assertEqual(409, error.exception.status)
        self.assertEqual(10, self.registry.state(aid, token)['channel_number'])
