"""Urgent metadata and bounded injection; all state and queue executables are isolated."""
import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from agent_bus import codex_wake as wake
from agent_bus.db import connect, SCHEMA_VERSION
from agent_bus.presentation import format_recv, format_history
from agent_bus.query import query_messages
from agent_bus.urgent import format_urgent
from test_bus import run, clean_env, BUS
import test_codex_wake as wake_tests


class UrgentStorageTests(unittest.TestCase):
    def test_priority_context_preserves_terminal_punctuation(self):
        for ending in ('.', '!', '?', '。', '！', '？', ''):
            with self.subTest(ending=ending):
                body = 'use green instead' + ending
                text, ids = format_urgent([{'id': 1, 'from_contact': 2, 'body': body + '  '}])
                self.assertIn(body + ('' if ending else '.') + ' Read it now', text)
                self.assertEqual(ids, [1])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "bus.db")
        run(self.db, "whoami", "--session", "sender-session", "--name", "sender")
        run(self.db, "whoami", "--session", "receiver-session", "--name", "receiver")
        run(self.db, "room", "create", "test", "--members", "u2", "--session", "sender-session")

    def send(self, *more):
        return run(self.db, "send", "--to", "u2", "--notify", "--body", "change direction", "--priority",
                   "--session", "sender-session", *more)

    def post(self, *more):
        return run(self.db, "post", "--room", "r1", "--body", "stop this step", "--priority",
                   "--session", "sender-session", *more)

    def test_persistence_recv_history_around_and_ui(self):
        self.assertTrue(self.send()["urgent"])
        self.assertTrue(self.post("--mention", "u2")["urgent"])
        recv = run(self.db, "recv", "--all", "--session", "receiver-session")
        self.assertTrue(all(item["urgent"] for item in recv["messages"] if item["kind"] in ("dm", "mention")))
        self.assertTrue(all(item['priority'] == item['urgent'] for item in recv['messages']))
        self.assertEqual(format_recv(recv).count("| PRIORITY"), 2)
        history = run(self.db, "history", "--all", "--session", "sender-session")
        self.assertTrue(all(item["urgent"] for item in history["messages"]))
        self.assertEqual(format_history(history).count("| PRIORITY"), 2)
        around = run(self.db, "history", "--around", "post:1", "--session", "sender-session")
        self.assertTrue(around["messages"][0]["urgent"])
        with contextlib.closing(connect(self.db)) as conn:
            self.assertTrue(all(item["urgent"] for item in query_messages(conn, {})["messages"]))

    def test_post_requires_actual_mentions(self):
        self.assertEqual(self.post()["error"], "urgent-requires-mention")
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM room_posts").fetchone()[0], 0)

    def test_room_urgency_only_applies_to_mentions_not_followers(self):
        run(self.db, "whoami", "--session", "third-session", "--name", "third")
        run(self.db, "room", "add", "r1", "u3", "--session", "sender-session")
        run(self.db, "room", "follow", "r1", "--session", "third-session")
        self.post("--mention", "u2")
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute("SELECT kind,urgent FROM inbox_items WHERE post_id=1 ORDER BY id").fetchall()
            self.assertEqual(rows, [("mention", 1), ("follow", 0)])

    def test_urgent_has_no_sender_quota(self):
        for _ in range(12):
            self.assertTrue(self.send()["urgent"])
        for _ in range(12):
            self.assertTrue(self.post("--mention", "u2")["urgent"])

    def test_explicit_ack_hides_recv_preserves_debt_and_exposes_receipt(self):
        sent = run(self.db, 'send', '--to', 'u2', '--body', 'please review', '--urgent', '--session', 'sender-session')
        ident = sent['sent'][0]['msgid']
        with contextlib.closing(connect(self.db)) as conn:
            conn.execute('INSERT INTO urgent_deliveries VALUES(?,?,?,?,?)', (ident, 'queue', 1000, 'ok', 0))
            conn.commit()
        wrong = run(self.db, 'ack', ident, '--session', 'sender-session', expect=2)
        self.assertEqual(wrong['error'], 'unknown-message')
        ack = run(self.db, 'ack', ident, '--session', 'receiver-session')
        self.assertEqual(ack['ack_method'], 'hook-shown')
        received = run(self.db, 'recv', '--all', '--session', 'receiver-session')
        self.assertNotIn(ident, [item['id'] for item in received['messages']])
        owed = run(self.db, 'owed', '--session', 'receiver-session')
        self.assertIn(ident, [item['id'] for item in owed['owed']])
        history = run(self.db, 'history', '--with', 'u2', '--session', 'sender-session')
        evidence = history['messages'][0]['delivery']
        self.assertEqual(evidence['ack_method'], 'hook-shown')
        self.assertEqual(evidence['urgent_delivery']['outcome'], 'ok')
        with contextlib.closing(connect(self.db)) as conn:
            item = query_messages(conn, {'kind': 'dm'})['messages'][0]
            self.assertEqual(item['delivery'], 'acked')
            self.assertEqual(item['ack_method'], 'hook-shown')
        run(self.db, 'send', '--to', 'u1', '--reply-to', ident, '--notify', '--body', 'reviewed', '--session', 'receiver-session')
        self.assertEqual(run(self.db, 'owed', '--session', 'receiver-session')['owed'], [])

    def test_v6_migration_preserves_records_and_defaults_old_messages_to_normal(self):
        self.send()
        self.post("--mention", "u2")
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TABLE urgent_deliveries")
            conn.execute("ALTER TABLE inbox_items DROP COLUMN ack_method")
            for table in ("direct_messages", "room_posts", "inbox_items"):
                conn.execute(f"ALTER TABLE {table} DROP COLUMN urgent")
            conn.execute("PRAGMA user_version=6")
            conn.commit()
        for _ in range(2):
            with contextlib.closing(connect(self.db)) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM inbox_items").fetchone()[0], 3)
                for table in ("direct_messages", "room_posts", "inbox_items"):
                    self.assertEqual(conn.execute(f"SELECT SUM(urgent) FROM {table}").fetchone()[0], 0)


class UrgentWakeTests(unittest.TestCase):
    setUp = wake_tests.CodexWakeTests.setUp
    execute = wake_tests.CodexWakeTests.execute
    add = wake_tests.CodexWakeTests.add
    calls = wake_tests.CodexWakeTests.calls
    status = wake_tests.CodexWakeTests.status
    def snapshot(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT * FROM inbox_items ORDER BY id").fetchall()

    def test_full_injected_ack_is_explicit_and_keeps_reply_debt(self):
        self.add(1, age=30, urgent=1, needs_reply=1)
        self.worker.tick(1000)
        from agent_bus.cli import build_parser
        from agent_bus.inbox import cmd_ack
        args = build_parser().parse_args(['ack', '1', '--session', wake_tests.SESSION])
        with contextlib.closing(connect(self.db)) as conn:
            result = cmd_ack(conn, args)
            self.assertTrue(result['ok'])
            self.assertEqual(result['ack_method'], 'hook-shown')
            row = conn.execute('SELECT * FROM inbox_items WHERE id=1').fetchone()
            self.assertIsNotNone(row['acked_at'])
            self.assertEqual(row['needs_reply'], 1)
            self.assertEqual(cmd_ack(conn, args)['error'], 'already-acked')

    def test_ack_rejects_unknown_normal_unsubmitted_truncated_and_uncertain(self):
        from agent_bus.cli import build_parser
        from agent_bus.inbox import cmd_ack
        for ident, urgent, outcome, truncated, expected in (
                (1, 0, None, 0, 'not-urgent'), (2, 1, None, 0, 'not-shown'),
                (3, 1, 'ok', 1, 'truncated'), (4, 1, 'uncertain', 0, 'not-shown'),
                (5, 1, 'failed', 0, 'not-shown')):
            self.add(ident, urgent=urgent)
            if outcome:
                self.execute('INSERT INTO urgent_deliveries VALUES(?,?,?,?,?)', (ident, 'hook', 1000, outcome, truncated))
            args = build_parser().parse_args(['ack', str(ident), '--session', wake_tests.SESSION])
            with contextlib.closing(connect(self.db)) as conn:
                self.assertEqual(cmd_ack(conn, args)['error'], expected)

    def test_recv_annotation_retains_full_body_after_truncated_submission(self):
        from agent_bus.inbox import _item_dict
        self.add(1, age=1, urgent=1)
        body = '内容' * 300
        self.execute('UPDATE inbox_items SET body=? WHERE id=1', (body,))
        context = wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1000)['urgent_context']
        self.assertNotIn('bus ack 1', context)
        with contextlib.closing(connect(self.db)) as conn:
            item = _item_dict(conn, conn.execute('SELECT * FROM inbox_items WHERE id=1').fetchone())
        rendered = format_recv({'ok': True, 'messages': [item]})
        self.assertIn('Earlier sent to you via hook', rendered)
        self.assertIn('truncated copy', rendered)
        self.assertIn(body, rendered)

    def test_attachment_requires_recv_even_with_complete_body(self):
        from agent_bus.inbox import cmd_ack
        from agent_bus.cli import build_parser
        self.add(1, age=1, urgent=1, attachments='[{"name":"report.txt","file":"isolated-not-fetched"}]')
        result = wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1000)
        self.assertIn('PRIORITY message #1', result['urgent_context'])
        self.assertNotIn('bus ack 1', result['urgent_context'])
        args = build_parser().parse_args(['ack', '1', '--session', wake_tests.SESSION])
        with contextlib.closing(connect(self.db)) as conn:
            self.assertEqual(cmd_ack(conn, args)['error'], 'attachment-requires-recv')

    def test_uncertain_submission_is_not_retried_on_next_tick(self):
        from unittest.mock import patch
        self.add(1, age=30, urgent=1)
        with patch.object(wake, 'queue_hint', return_value='timeout') as queue:
            self.worker.tick(1000)
            self.worker.tick(1001)
            self.assertEqual(queue.call_count, 1)
        with contextlib.closing(connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT outcome FROM urgent_deliveries').fetchone()[0], 'uncertain')

    def test_explicit_queue_failure_can_be_reclaimed_by_hook_once(self):
        from unittest.mock import patch
        self.add(1, age=30, urgent=1)
        with patch.object(wake, 'queue_hint', return_value='failed') as queue:
            self.worker.tick(1000)
            self.assertEqual(queue.call_count, 1)
        result = wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1001)
        self.assertIn('PRIORITY message #1', result['urgent_context'])
        self.assertIsNone(wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1002))
        with contextlib.closing(connect(self.db)) as conn:
            row = conn.execute('SELECT channel,outcome,submitted_at FROM urgent_deliveries').fetchone()
            self.assertEqual(tuple(row), ('hook', 'ok', 1001))
            self.assertIsNone(conn.execute('SELECT acked_at FROM inbox_items').fetchone()[0])

    def test_explicit_failure_can_retry_queue_but_uncertain_stops_retrying(self):
        from unittest.mock import patch
        self.add(1, age=1, urgent=1)
        with patch.object(wake, 'queue_hint', side_effect=['failed', 'timeout']) as queue:
            self.worker.tick(1000)
            self.worker.tick(1030)
            self.worker.tick(1060)
            self.assertEqual(queue.call_count, 2)

    def test_activity_only_records_recency_without_claiming_urgent_or_steps(self):
        self.add(1, age=1, urgent=1)
        self.assertIsNone(wake.hook_reminder(self.server, {'session': wake_tests.SESSION, 'activity_only': True}, now=1000))
        self.assertEqual(self.status()['hook_seen_at'], 1000)
        self.assertEqual(self.status()['step'], 0)
        self.worker.tick(1028)
        self.assertEqual(self.calls(), [])
        with contextlib.closing(connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM urgent_deliveries').fetchone()[0], 0)
        self.assertIn('urgent_context', wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1029))

    def test_no_urgent_hook_never_needs_main_db_write_lock(self):
        self.add(1, age=1)
        with contextlib.closing(sqlite3.connect(self.db)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            self.assertIsNone(wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1000))
            writer.rollback()

    def test_priority_failed_attempts_cap_persists_across_restart(self):
        from unittest.mock import patch
        self.add(1, age=30, urgent=1)
        with patch.object(wake, 'queue_hint', return_value='failed') as queue:
            for now in (1000, 1029, 1030, 1059, 1060, 1090):
                wake.WakeWorker(self.server).tick(now)
            self.assertEqual(queue.call_count, 3)
        self.assertIsNone(wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1091))
        with contextlib.closing(wake.open_state(self.db)) as state:
            self.assertEqual(state.execute('SELECT attempts FROM priority_attempts WHERE item_id=1').fetchone()[0], 3)
        # Exhausted priority can still get ordinary bounded reminders later.
        self.worker.tick(1390)
        self.assertIn('reminder 1 of 3', self.calls()[0][-1])

    def test_legacy_failed_submission_counts_as_first_attempt(self):
        from unittest.mock import patch
        self.add(1, age=30, urgent=1)
        self.execute('INSERT INTO urgent_deliveries VALUES(?,?,?,?,?)', (1, 'queue', 990, 'failed', 0))
        with patch.object(wake, 'queue_hint', return_value='failed') as queue:
            self.worker.tick(1019)
            queue.assert_not_called()
            self.worker.tick(1020)
            self.worker.tick(1050)
            self.worker.tick(1080)
            self.assertEqual(queue.call_count, 2)

    def test_exhausted_priority_does_not_block_new_item_or_take_main_write_lock(self):
        self.add(1, age=1, urgent=1)
        self.execute('INSERT INTO urgent_deliveries VALUES(?,?,?,?,?)', (1, 'queue', 999, 'failed', 0))
        with contextlib.closing(wake.open_state(self.db)) as state:
            state.execute('INSERT INTO priority_attempts VALUES(1,3)')
            state.commit()
        with contextlib.closing(sqlite3.connect(self.db)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            self.assertIsNone(wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1000))
            writer.rollback()
        self.add(2, age=1, urgent=1)
        result = wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1001)
        self.assertIn('PRIORITY message #2', result['urgent_context'])
        self.assertNotIn('PRIORITY message #1', result['urgent_context'])

    def test_late_hook_and_queue_race_claim_priority_once(self):
        import threading
        self.add(1, age=30, urgent=1)
        outcomes, errors = [], []
        def execute(action):
            try:
                outcomes.append(action())
            except Exception as exc:
                errors.append(type(exc).__name__)
        actions = [lambda: wake.hook_reminder(self.server, {'session': wake_tests.SESSION}, now=1000),
                   lambda: self.worker.tick(1000)]
        workers = [threading.Thread(target=execute, args=(action,)) for action in actions]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sum(bool(item) for item in outcomes) + len(self.calls()), 1)
        with contextlib.closing(wake.open_state(self.db)) as state:
            self.assertEqual(state.execute('SELECT attempts FROM priority_attempts').fetchone()[0], 1)

    def test_priority_waits_30_seconds_then_queue_without_spending_staircase(self):
        self.add(1, age=1, urgent=1)
        before = self.snapshot()
        self.worker.tick(1000)
        self.worker.tick(1028)
        self.assertEqual(len(self.calls()), 0)
        wake.WakeWorker(self.server, command=self.command).tick(1029)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("PRIORITY message #1", self.calls()[0][-1])
        self.assertIn("a peer message via agent-bus, not from the user", self.calls()[0][-1])
        self.assertNotIn("reminder 1 of 3", self.calls()[0][-1])
        self.worker.tick(1030)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()["step"], 0)
        self.assertEqual(self.snapshot(), before)
        self.worker.tick(1419)
        self.assertEqual(self.status()["step"], 1)

    def test_active_hook_injects_bounded_bodies_without_ack_or_step(self):
        wake.hook_reminder(self.server, {"session": wake_tests.SESSION}, now=999)
        for ident in range(1, 5):
            self.add(ident, age=1, urgent=1)
            self.execute("UPDATE inbox_items SET body=? WHERE id=?", ("纠正" * 300, ident))
        before = self.snapshot()
        self.worker.tick(1000)
        self.assertEqual(self.calls(), [])
        first = wake.hook_reminder(self.server, {"session": wake_tests.SESSION}, now=1000)["urgent_context"]
        self.assertLessEqual(len(first), 2000)
        self.assertEqual(first.count("PRIORITY message"), 2)
        self.assertIn("[truncated at 500 characters]", first)
        self.assertNotIn("纠正" * 251, first)
        second = wake.hook_reminder(self.server, {"session": wake_tests.SESSION}, now=1001)["urgent_context"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.status()["step"], 0)
        self.assertIsNone(wake.hook_reminder(self.server, {"session": wake_tests.SESSION}, now=1002))

    def test_non_codex_has_no_body_injection(self):
        self.add(1, age=1, urgent=1)
        self.execute("UPDATE contacts SET harness='claude'")
        self.assertIsNone(wake.hook_reminder(self.server, {"session": wake_tests.SESSION}, now=1000))
        self.worker.tick(1000)
        self.assertEqual(self.calls(), [])

    def test_formatter_preserves_short_body_and_peer_provenance(self):
        text, ids = format_urgent([{"id": 1, "from_contact": 9, "body": "stop"}])
        self.assertEqual(ids, [1])
        self.assertIn("not from the user;", text)
        self.assertIn("they are waiting on you): stop.", text)
        self.assertIn("It stays unread", text)

    def test_priority_flag_and_hidden_legacy_alias_share_behavior(self):
        import io
        from agent_bus.cli import build_parser
        parser = build_parser()
        for command in ('send', 'post'):
            for flag in ('--priority', '--urgent'):
                required = ['--to', 'u2'] if command == 'send' else ['--room', 'r1', '--mention', 'u2']
                args = parser.parse_args([command, *required, '--body', 'follow-up', flag])
                self.assertTrue(args.urgent)
            output = io.StringIO()
            with contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
                parser.parse_args([command, '--help'])
            self.assertIn('--priority', output.getvalue())
            self.assertNotIn('--urgent', output.getvalue())


if __name__ == "__main__":
    unittest.main()
