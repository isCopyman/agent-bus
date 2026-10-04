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
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "bus.db")
        run(self.db, "whoami", "--session", "sender-session", "--name", "sender")
        run(self.db, "whoami", "--session", "receiver-session", "--name", "receiver")
        run(self.db, "room", "create", "test", "--members", "u2", "--session", "sender-session")

    def send(self, *more):
        return run(self.db, "send", "--to", "u2", "--notify", "--body", "change direction", "--urgent",
                   "--session", "sender-session", *more)

    def post(self, *more):
        return run(self.db, "post", "--room", "r1", "--body", "stop this step", "--urgent",
                   "--session", "sender-session", *more)

    def test_persistence_recv_history_around_and_ui(self):
        self.assertTrue(self.send()["urgent"])
        self.assertTrue(self.post("--mention", "u2")["urgent"])
        recv = run(self.db, "recv", "--all", "--session", "receiver-session")
        self.assertTrue(all(item["urgent"] for item in recv["messages"] if item["kind"] in ("dm", "mention")))
        self.assertEqual(format_recv(recv).count("| URGENT"), 2)
        history = run(self.db, "history", "--all", "--session", "sender-session")
        self.assertTrue(all(item["urgent"] for item in history["messages"]))
        self.assertEqual(format_history(history).count("| URGENT"), 2)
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

    def test_sender_quota_shared_between_dm_and_posts_and_then_expires(self):
        for _ in range(6):
            self.assertTrue(self.send()["urgent"])
        for _ in range(4):
            self.assertTrue(self.post("--mention", "u2")["urgent"])
        downgraded = self.send()
        self.assertFalse(downgraded["urgent"])
        self.assertTrue(downgraded["urgent_downgraded"])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE direct_messages SET created=1")
            conn.execute("UPDATE room_posts SET created=1")
            conn.commit()
        self.assertTrue(self.send()["urgent"])

    def test_concurrent_last_quota_slot_is_not_double_spent(self):
        for _ in range(9):
            self.send()
        env = clean_env()
        env.update(BUS_SERVER_INTERNAL="1", BUS_DB=self.db)
        argv = [sys.executable, BUS, "send", "--to", "u2", "--notify", "--body", "update",
                "--urgent", "--session", "sender-session"]
        procs = [subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        results = [json.loads(proc.communicate(timeout=10)[0]) for proc in procs]
        self.assertEqual(sum(result["urgent"] for result in results), 1)

    def test_v6_migration_preserves_records_and_defaults_old_messages_to_normal(self):
        self.send()
        self.post("--mention", "u2")
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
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
    snapshot = wake_tests.CodexWakeTests.snapshot

    def test_queue_immediate_deduplicated_and_does_not_spend_staircase(self):
        self.add(1, age=1, urgent=1)
        before = self.snapshot()
        self.worker.tick(1000)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("URGENT message #1", self.calls()[0][-1])
        self.assertIn("a peer message via agent-bus, not from the user", self.calls()[0][-1])
        self.assertNotIn("reminder 1 of 3", self.calls()[0][-1])
        self.worker.tick(1001)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()["step"], 0)
        self.assertEqual(self.snapshot(), before)
        self.worker.tick(1300)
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
        self.assertEqual(first.count("URGENT message"), 2)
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
        self.assertIn("not from the user): stop.", text)
        self.assertIn("It stays unread", text)


if __name__ == "__main__":
    unittest.main()
