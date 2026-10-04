"""Idle wake tests use an isolated database and a fake Codex; never queue real chats."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.request
from unittest.mock import patch

from agent_bus import codex_wake as wake
from agent_bus.cli import build_parser
from agent_bus.db import connect
from test_bus import BUS, clean_env, free_port

SESSION = "00000000-0000-4000-8000-000000000001"
NEW_SESSION = "00000000-0000-4000-8000-000000000002"


class CodexWakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "bus.db")
        self.log = Path(self.temp.name) / "fake-calls.jsonl"
        fake = Path(self.temp.name) / "fake-codex.py"
        fake.write_text("import json,sys\nfrom pathlib import Path\n"
                        "with Path(sys.argv[1]).open('a') as f: f.write(json.dumps(sys.argv[2:])+'\\n')\n",
                        encoding="utf-8")
        conn = connect(self.db)
        conn.execute("INSERT INTO contacts(id,kind,display_name,name_key,name_source,harness,created,last_seen) "
                     "VALUES(1,'agent','worker','worker','manual','codex',1,1)")
        conn.execute("INSERT INTO contact_bindings(credential,contact_id,bound_at) VALUES(?,1,1)", (SESSION,))
        conn.commit()
        conn.close()
        self.presence = {}
        self.server = types.SimpleNamespace(db_path=self.db, codex_wake_enabled=True,
                                            presence_snapshot=lambda: self.presence)
        self.command = [sys.executable, str(fake), str(self.log)]
        self.worker = wake.WakeWorker(self.server, command=self.command)

    def execute(self, sql, params=()):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute(sql, params)
            conn.commit()

    def add(self, ident, kind="dm", age=400, **fields):
        self.execute("INSERT INTO inbox_items(id,to_contact,from_contact,kind,body,room_id,created) "
                     "VALUES(?,1,1,?,'SECRET MESSAGE BODY',?,?)", (ident, kind, 4 if kind == "mention" else None, 1000-age))
        for key, value in fields.items():
            self.execute(f"UPDATE inbox_items SET {key}=? WHERE id=?", (value, ident))

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def status(self):
        with contextlib.closing(wake.open_state(self.db)) as conn:
            row = conn.execute("SELECT * FROM attempts WHERE contact_id=1").fetchone()
            return dict(row) if row else None

    def preference(self, value):
        args = build_parser().parse_args(["contacts", "wake", value, "--session", SESSION])
        args._db_path = self.db
        with contextlib.closing(connect(self.db)) as conn:
            return wake.cmd_preference(conn, args)

    def snapshot(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return "\n".join(conn.iterdump())

    def test_trigger_facts_only_and_no_inbox_mutation(self):
        self.add(1)
        self.add(2, "mention")
        before = self.snapshot()
        self.worker.tick(1000)
        call, = self.calls()
        self.assertEqual(call[:3], ["queue", "--thread", SESSION])
        self.assertEqual(call[3:], ["--message", "[agent-bus] 2 new inbox item(s) (@mention in r4; DM from u1)."])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.status()["queued"], 1)
        self.assertNotIn(SESSION, json.dumps(self.status()))
        self.assertNotIn("SECRET", json.dumps(self.status()))

    def test_age_lease_ack_abandon_and_kind_filters(self):
        self.add(1, age=179)
        self.add(2, acked_at=990)
        self.add(3, lease_until=1100)
        self.add(4, abandoned_at=990)
        self.add(5, "follow")
        self.add(6, "system")
        self.worker.tick(1000)
        self.assertEqual(self.calls(), [])
        self.worker.tick(1001)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("1 new inbox", self.calls()[0][-1])

    def test_expired_lease_can_trigger(self):
        self.add(1, lease_until=999)
        self.worker.tick(1000)
        self.assertEqual(len(self.calls()), 1)

    def test_watermark_survives_worker_restart_and_rate_limit(self):
        self.add(1)
        self.worker.tick(1000)
        worker = wake.WakeWorker(self.server, command=self.command)
        worker.tick(2000)
        self.assertEqual(len(self.calls()), 1)
        self.add(2)
        worker.tick(1599)
        self.assertEqual(len(self.calls()), 1)
        self.execute("UPDATE contacts SET last_seen=1500 WHERE id=1")
        worker.tick(1600)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("1 new inbox", self.calls()[-1][-1])

    def test_wait_and_inter_slice_grace_suppress_without_reserving(self):
        self.add(1)
        self.presence["1"] = {"wait_active": True}
        self.worker.tick(1000)
        self.assertIsNone(self.status())
        self.presence["1"] = {"wait_active": False, "last_wait_ended_at": 999}
        self.worker.tick(1000)
        self.assertEqual(self.calls(), [])
        self.worker.tick(1005)
        self.assertEqual(len(self.calls()), 1)

    def test_global_and_persistent_contact_switches(self):
        self.add(1)
        self.server.codex_wake_enabled = False
        self.worker.tick(1000)
        self.assertFalse(Path(wake.state_path(self.db)).exists())
        self.server.codex_wake_enabled = True
        before = self.snapshot()
        self.assertFalse(self.preference("off")["codex_wake_enabled"])
        wake.WakeWorker(self.server, command=self.command).tick(1000)
        self.assertEqual(self.calls(), [])
        self.assertTrue(self.preference("on")["codex_wake_enabled"])
        self.worker.tick(1000)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(before, self.snapshot())

    def test_non_codex_retired_and_other_machine_never_trigger(self):
        self.add(1)
        for column, value in (("harness", "claude"), ("retired_at", 2), ("machine_name", "some-other-machine")):
            self.execute(f"UPDATE contacts SET {column}=?", (value,))
            self.worker.tick(1000)
            self.assertEqual(self.calls(), [])
            self.execute(f"UPDATE contacts SET {column}=?", ("codex" if column == "harness" else None,))

    def test_binding_rotation_uses_new_session_and_keeps_contact_cooldown(self):
        self.add(1)
        self.worker.tick(1000)
        self.execute("UPDATE contact_bindings SET released_at=1001")
        self.execute("INSERT INTO contact_bindings(credential,contact_id,bound_at) VALUES(?,1,1001)", (NEW_SESSION,))
        self.worker.tick(1002)
        self.assertEqual(len(self.calls()), 1)
        self.worker.tick(1600)
        self.assertEqual(self.calls()[-1][2], NEW_SESSION)

    def test_unanswered_wake_blocks_new_mail_across_restart(self):
        self.add(1)
        self.assertFalse(self.preference("status")["waiting_for_response"])
        self.worker.tick(1000)
        self.add(2)
        restarted = wake.WakeWorker(self.server, command=self.command)
        for now in (1600, 2200, 10000):
            restarted.tick(now)
        self.assertEqual(len(self.calls()), 1)
        self.assertTrue(self.preference("status")["waiting_for_response"])
        self.assertEqual(self.status()["watermark"], 1)

    def test_activity_or_ack_or_recv_rearms_but_equal_time_does_not(self):
        for activity in ("last_seen", "acked_at", "claimed_at"):
            with self.subTest(activity=activity):
                # Independent fixture for each source of response evidence.
                self.execute("DELETE FROM inbox_items")
                self.execute("UPDATE contacts SET last_seen=1 WHERE id=1")
                with contextlib.closing(wake.open_state(self.db)) as state:
                    state.execute("DELETE FROM attempts")
                    state.commit()
                self.add(1)
                self.worker.tick(1000)
                self.add(2)
                table = "contacts" if activity == "last_seen" else "inbox_items"
                self.execute(f"UPDATE {table} SET {activity}=1000 WHERE id=1")
                self.assertTrue(self.preference("status")["waiting_for_response"])
                self.execute(f"UPDATE {table} SET {activity}=1001 WHERE id=1")
                self.assertFalse(self.preference("status")["waiting_for_response"])
                before = len(self.calls())
                self.worker.tick(1600)
                self.assertEqual(len(self.calls()), before + 1)
                self.assertTrue(self.preference("status")["waiting_for_response"])

    def test_rebinding_clears_unanswered_gate(self):
        self.add(1)
        self.worker.tick(1000)
        old = self.status()
        self.assertTrue(self.preference("status")["waiting_for_response"])
        self.execute("UPDATE contact_bindings SET released_at=1001")
        self.execute("INSERT INTO contact_bindings(credential,contact_id,bound_at) VALUES(?,1,1001)", (NEW_SESSION,))
        with contextlib.closing(connect(self.db)) as conn:
            binding = conn.execute("SELECT id FROM contact_bindings WHERE released_at IS NULL").fetchone()[0]
            self.assertFalse(wake.waiting_for_response(conn, 1, binding, old))

    def test_uncertain_queue_blocks_but_known_failure_does_not(self):
        self.add(1)
        with patch.object(wake, "queue_hint", return_value="timeout"):
            self.worker.tick(1000)
        self.assertTrue(self.preference("status")["waiting_for_response"])
        self.add(2)
        self.worker.tick(1600)
        self.assertEqual(self.calls(), [])
        with contextlib.closing(wake.open_state(self.db)) as state:
            state.execute("UPDATE attempts SET result='unavailable'")
            state.commit()
        self.assertFalse(self.preference("status")["waiting_for_response"])
        self.worker.tick(1600)
        self.assertEqual(len(self.calls()), 1)

    def test_failure_is_silent_persistent_and_not_retried(self):
        self.add(1)
        output = io.StringIO()
        with patch.object(wake, "codex_command", return_value=None), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output):
            worker = wake.WakeWorker(self.server)
            worker.tick(1000)
            worker.tick(9000)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(self.status()["failures"], 1)
        self.assertEqual(self.status()["attempts"], 1)
        self.assertEqual(self.status()["result"], "unavailable")

    def test_nonzero_timeout_and_missing_executable_do_not_expose_credentials(self):
        for event, expected in ((subprocess.CompletedProcess([], 1), "failed"),
                                (subprocess.TimeoutExpired(["queue", SESSION], 10), "timeout"),
                                (FileNotFoundError(SESSION), "failed")):
            with self.subTest(expected=expected), patch.object(wake.subprocess, "run") as run:
                if isinstance(event, Exception):
                    run.side_effect = event
                else:
                    run.return_value = event
                self.assertEqual(wake.queue_hint(SESSION, "facts", command=["fake"]), expected)
                self.assertEqual(run.call_args.kwargs["timeout"], 10)
                self.assertFalse(run.call_args.kwargs["shell"])
                self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_invalid_session_never_resolves_by_name_or_prefix(self):
        with patch.object(wake.subprocess, "run") as run:
            for credential in ("thread-name", "000000", "-arbitrary", None):
                self.assertEqual(wake.queue_hint(credential, "facts", command=["fake"]), "invalid-session")
            run.assert_not_called()

    def test_stop_prevents_more_attempts(self):
        self.add(1)
        self.worker.stop()
        self.worker.tick(1000)
        self.assertEqual(self.calls(), [])

    def test_two_workers_reserve_one_attempt(self):
        self.add(1)
        errors = []
        def tick():
            try:
                wake.WakeWorker(self.server, command=self.command).tick(1000)
            except Exception as exc:
                errors.append(type(exc).__name__)
        threads = [threading.Thread(target=tick) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()["attempts"], 1)

    def test_unbound_preference_never_creates_state(self):
        args = build_parser().parse_args(["contacts", "wake", "off", "--session", "not-enrolled"])
        args._db_path = self.db
        with contextlib.closing(connect(self.db)) as conn:
            self.assertEqual(wake.cmd_preference(conn, args)["error"], "not-enrolled")
        self.assertFalse(Path(wake.state_path(self.db)).exists())

    def test_remote_contact_preference_and_global_health(self):
        token = "wake-test-network-token-0123456789abcdef"
        env = clean_env()
        for key in ("BUS_SERVER_INTERNAL", "BUS_REMOTE_EXECUTION", "BUS_HUMAN"):
            env.pop(key, None)
        env.update(BUS_CONFIG=str(Path(self.temp.name) / "no-config"), BUS_TOKEN=token)
        port = free_port()
        url = f"http://127.0.0.1:{port}"
        server = subprocess.Popen([sys.executable, BUS, "serve", "--port", str(port),
                                   "--db", self.db, "--no-codex-wake"], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for _ in range(100):
                if server.poll() is not None:
                    self.fail("isolated daemon did not start")
                try:
                    request = urllib.request.Request(url + "/v1/health",
                                                     headers={"Authorization": "Bearer " + token})
                    with urllib.request.urlopen(request, timeout=.2) as response:
                        self.assertFalse(json.load(response)["codex_wake_enabled"])
                    break
                except OSError:
                    time.sleep(.03)
            else:
                self.fail("isolated daemon startup timeout")
            before = self.snapshot()
            for mode, enabled in (("off", False), ("status", False), ("on", True)):
                result = subprocess.run([sys.executable, BUS, "contacts", "wake", mode,
                                         "--url", url, "--session", SESSION], env=env,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)["codex_wake_enabled"], enabled)
                self.assertFalse(json.loads(result.stdout)["waiting_for_response"])
                self.assertNotIn(SESSION.encode(), result.stdout + result.stderr)
            self.assertEqual(before, self.snapshot())
        finally:
            server.terminate()
            server.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
