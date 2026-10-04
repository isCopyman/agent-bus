"""Rollout and pending-queue guards, using only synthetic local transcripts."""
import contextlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from agent_bus import codex_wake as wake
from agent_bus.codex_rollout import RolloutReader, marked, MARKER_RE
import test_codex_wake as fixtures


class RolloutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'sessions' / '2026' / '10' / '04' / ('rollout-test-' + fixtures.SESSION + '.jsonl')
        self.path.parent.mkdir(parents=True)
        self.reader = RolloutReader(self.root)

    def append(self, kind, **payload):
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': 'event_msg', 'payload': {'type': kind, **payload}}) + '\n')
        os.utime(self.path, (100, 100))

    def test_started_turn_busy_even_with_old_mtime_until_matching_end(self):
        self.append('task_started', turn_id='one')
        self.assertTrue(self.reader.observe(fixtures.SESSION, 1000)['busy'])
        self.append('task_complete', turn_id='another')
        self.assertTrue(self.reader.observe(fixtures.SESSION, 1000)['busy'])
        self.append('turn_aborted', turn_id='one')
        self.assertFalse(self.reader.observe(fixtures.SESSION, 1000)['busy'])

    def test_recent_write_busy_even_after_task_complete(self):
        self.append('task_started', turn_id='one')
        self.append('task_complete', turn_id='one')
        self.assertTrue(self.reader.observe(fixtures.SESSION, 219)['busy'])
        self.assertFalse(self.reader.observe(fixtures.SESSION, 220)['busy'])

    def test_marker_requires_user_event_not_assistant_or_tool_quote(self):
        marker = '0123456789abcdef'
        self.append('agent_message', message=marked('quoted', marker))
        self.assertNotIn(marker, self.reader.observe(fixtures.SESSION, 1000)['markers'])
        self.append('user_message', message=marked('reminder', marker))
        self.assertIn(marker, self.reader.observe(fixtures.SESSION, 1000)['markers'])
        marker2 = 'fedcba9876543210'
        with self.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': marked('reminder', marker2)}]}}) + '\n')
        self.assertIn(marker2, self.reader.observe(fixtures.SESSION, 1000)['markers'])

    def test_missing_invalid_or_partial_logs_are_safe(self):
        self.assertFalse(self.reader.observe(fixtures.SESSION, 1000)['known'])
        self.assertFalse(self.reader.observe('../unsafe', 1000)['known'])
        self.path.write_text('{"type":', encoding='utf-8')
        self.assertTrue(self.reader.observe(fixtures.SESSION, 1031)['busy'])
        self.path.write_text('{bad}\n', encoding='utf-8')
        os.utime(self.path, (100, 100))
        self.assertFalse(self.reader.observe(fixtures.SESSION, 1032)['busy'])


class QueueGuardTests(unittest.TestCase):
    setUp = fixtures.CodexWakeTests.setUp
    add = fixtures.CodexWakeTests.add
    execute = fixtures.CodexWakeTests.execute
    calls = fixtures.CodexWakeTests.calls
    status = fixtures.CodexWakeTests.status

    def reader(self):
        self.server.codex_rollouts = RolloutReader(self.temp.name)
        self.worker = wake.WakeWorker(self.server, command=self.command)
        path = Path(self.temp.name) / 'sessions' / ('rollout-test-' + fixtures.SESSION + '.jsonl')
        path.parent.mkdir(exist_ok=True)
        return path

    def test_busy_turn_blocks_normal_and_priority_without_spending(self):
        path = self.reader()
        path.write_text(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'one'}}) + '\n')
        os.utime(path, (100, 100))
        self.add(1)
        self.worker.tick(1000)
        self.execute('UPDATE inbox_items SET urgent=1 WHERE id=1')
        self.worker.tick(1100)
        self.assertEqual(self.calls(), [])
        self.assertIsNone(self.status())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM urgent_deliveries').fetchone()[0], 0)

    def test_one_pending_queue_persists_until_user_marker_seen(self):
        path = self.reader()
        self.add(1)
        self.worker.tick(1000)  # Missing log permits the first attempt, not piling up.
        marker = MARKER_RE.search(self.calls()[0][-1]).group(1)
        restarted = wake.WakeWorker(self.server, command=self.command)
        restarted.tick(1600)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()['step'], 1)
        path.write_text(json.dumps({'type': 'event_msg', 'payload': {
            'type': 'user_message', 'message': marked('consumed', marker)}}) + '\n')
        os.utime(path, (100, 100))
        restarted.tick(1700)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.status()['step'], 2)

    def test_pending_priority_also_blocks_normal_queue_but_not_hook(self):
        self.reader()
        self.add(1, urgent=1)
        self.worker.tick(1000)
        self.add(2, urgent=1)
        self.worker.tick(2000)
        self.assertEqual(len(self.calls()), 1)
        result = wake.hook_reminder(self.server, {'session': fixtures.SESSION}, now=2001)
        self.assertIn('message #2', result['urgent_context'])
        self.assertNotIn('message #1', result['urgent_context'])

    def test_queue_timeout_retains_pending_gate_after_restart(self):
        from unittest.mock import patch
        self.reader()
        self.add(1)
        with patch.object(wake, 'queue_hint', return_value='timeout') as queue:
            self.worker.tick(1000)
            wake.WakeWorker(self.server, command=self.command).tick(2000)
            self.assertEqual(queue.call_count, 1)
        self.assertEqual(self.status()['step'], 1)

    def test_consumed_marker_does_not_override_recent_write_busy_guard(self):
        path = self.reader()
        self.add(1)
        self.worker.tick(1000)
        marker = MARKER_RE.search(self.calls()[0][-1]).group(1)
        path.write_text(json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message',
                         'message': marked('consumed', marker)}}) + '\n')
        os.utime(path, (1599, 1599))
        self.worker.tick(1600)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()['step'], 1)
        self.worker.tick(1719)
        self.assertEqual(len(self.calls()), 2)


if __name__ == '__main__':
    unittest.main()
