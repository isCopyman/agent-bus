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
from agent_bus.codex_rollout import MARKER_RE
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
        # The fake runner's log represents a consumed user message in these
        # scheduler-only tests. Real pending/rollout behavior has its own suite.
        self.server.codex_rollouts = types.SimpleNamespace(observe=lambda credential, now: {
            'known': True, 'busy': False,
            'markers': set(MARKER_RE.findall(self.log.read_text() if self.log.exists() else ''))})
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
            row = conn.execute("SELECT * FROM reminders WHERE contact_id=1").fetchone()
            return dict(row) if row else None

    def preference(self, value, now=1000, session=SESSION):
        args = build_parser().parse_args(["contacts", "wake", value, "--session", session])
        args._db_path = self.db
        with contextlib.closing(connect(self.db)) as conn, patch.object(wake.time, "time", return_value=now):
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
        self.assertEqual(call[3], '--message')
        self.assertEqual(MARKER_RE.sub('', call[4]).rstrip(), "[agent-bus] 2 unread inbox items (@mention in r4; DM from u1), "
                                   "oldest waiting 6 min. Use the agent-bus skill: receive with "
                                   "`bus recv --all --text`, handle them, then return to the wait. (reminder 1 of 3)")
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.status()["queued"], 1)
        self.assertNotIn(SESSION, json.dumps(self.status()))
        self.assertNotIn("SECRET", json.dumps(self.status()))

    def test_age_lease_ack_abandon_and_kind_filters(self):
        self.add(1, age=299)
        self.add(2, acked_at=10)
        self.add(3, lease_until=1100)
        self.add(4, abandoned_at=990)
        self.add(5, "follow")
        self.add(6, "system")
        self.worker.tick(1000)
        self.assertEqual(self.calls(), [])
        self.worker.tick(1001)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("1 unread inbox", self.calls()[0][-1])

    def test_expired_lease_can_trigger(self):
        self.add(1, lease_until=999)
        self.worker.tick(1000)
        self.assertEqual(len(self.calls()), 1)

    def test_shared_staircase_exact_times_restart_and_max_three(self):
        self.add(1)
        self.worker.tick(899)
        self.assertEqual(self.calls(), [])
        self.worker.tick(900)
        worker = wake.WakeWorker(self.server, command=self.command)
        worker.tick(1499)
        self.assertEqual(len(self.calls()), 1)
        worker.tick(1500)
        worker.tick(2099)
        self.assertEqual(len(self.calls()), 2)
        worker.tick(2100)
        worker.tick(9000)
        self.assertEqual(len(self.calls()), 3)
        view = self.preference("status", now=9000)
        self.assertEqual(view["reminder_step"], 3)
        self.assertTrue(view["stopped"])
        self.assertIsNone(view["next_reminder_at"])
        self.assertEqual(view["last_channel"], "queue")

    def test_wait_and_inter_slice_grace_suppress_without_reserving(self):
        self.add(1)
        self.presence["1"] = {"wait_active": True}
        self.worker.tick(1000)
        self.assertEqual(self.status()["step"], 0)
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

    def test_binding_rotation_resets_step_and_five_minute_grace(self):
        self.add(1)
        self.worker.tick(1000)
        self.execute("UPDATE contact_bindings SET released_at=1001")
        self.execute("INSERT INTO contact_bindings(credential,contact_id,bound_at) VALUES(?,1,1001)", (NEW_SESSION,))
        self.worker.tick(1002)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.preference("status", session=NEW_SESSION)["reminder_step"], 0)
        self.worker.tick(1300)
        self.assertEqual(len(self.calls()), 1)
        self.worker.tick(1301)
        self.assertEqual(self.calls()[-1][2], NEW_SESSION)
        self.assertEqual(self.status()["step"], 1)

    def test_new_mail_never_resets_staircase_or_stopped_state(self):
        self.add(1)
        self.worker.tick(1000)
        restarted = wake.WakeWorker(self.server, command=self.command)
        for ident, now in ((2, 1600), (3, 2200), (4, 10000)):
            self.add(ident)
            restarted.tick(now)
        self.assertEqual(len(self.calls()), 3)
        self.assertTrue(self.preference("status")["stopped"])

    def test_activity_partial_ack_and_lease_never_reset_budget(self):
        for activity in ("last_seen", "acked_at", "claimed_at"):
            with self.subTest(activity=activity):
                # Independent fixture for each source of response evidence.
                self.execute("DELETE FROM inbox_items")
                self.execute("UPDATE contacts SET last_seen=1 WHERE id=1")
                with contextlib.closing(wake.open_state(self.db)) as state:
                    state.execute("DELETE FROM reminders")
                    state.commit()
                self.add(1)
                self.worker.tick(1000)
                self.add(2)
                table = "contacts" if activity == "last_seen" else "inbox_items"
                self.execute(f"UPDATE {table} SET {activity}=1000 WHERE id=1")
                self.assertEqual(self.preference("status")["reminder_step"], 1)
                self.execute(f"UPDATE {table} SET {activity}=1001 WHERE id=1")
                self.assertEqual(self.preference("status")["reminder_step"], 1)
                before = len(self.calls())
                self.worker.tick(1300)
                self.assertEqual(len(self.calls()), before)
                self.worker.tick(1600)
                self.assertEqual(len(self.calls()), before + 1)
                self.assertEqual(self.preference("status", now=1600)["reminder_step"], 2)

    def test_only_drained_episode_resets_even_between_scans(self):
        self.add(1)
        self.worker.tick(1000)
        self.execute('UPDATE inbox_items SET acked_at=1001 WHERE id=1')
        self.add(2, age=-2)
        self.assertEqual(self.preference('status', now=1002)['reminder_step'], 0)
        self.worker.tick(1301)
        self.assertEqual(len(self.calls()), 1)
        self.worker.tick(1302)
        self.assertEqual(self.status()['step'], 1)

    def test_arrival_before_episode_drains_keeps_budget(self):
        self.add(1)
        self.worker.tick(1000)
        self.add(2, age=-1)
        self.execute('UPDATE inbox_items SET acked_at=1002 WHERE id=1')
        self.worker.tick(1301)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()['step'], 1)

    def test_active_hook_selects_hook_instead_of_queue_and_shares_steps(self):
        self.add(1)
        self.assertIsNone(wake.hook_reminder(self.server, {"session": SESSION}, now=899))
        self.worker.tick(900)
        self.assertEqual(self.calls(), [])
        reminder = wake.hook_reminder(self.server, {"session": SESSION}, now=901)
        self.assertEqual(reminder["count"], 1)
        self.assertEqual(self.status()["step"], 1)
        self.assertEqual(self.status()["channel"], "hook")
        self.worker.tick(901)
        self.assertEqual(self.calls(), [])
        # No more hook calls: the second due step changes channel to queue.
        self.worker.tick(1501)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()["step"], 2)
        self.assertIsNone(wake.hook_reminder(self.server, {"session": SESSION}, now=1502))
        self.assertIsNone(wake.hook_reminder(self.server, {"session": SESSION}, now=2100))
        self.worker.tick(2101)
        self.assertEqual(len(self.calls()), 1)
        self.assertIsNotNone(wake.hook_reminder(self.server, {"session": SESSION}, now=2102))
        self.assertEqual(self.status()["step"], 2)  # Last step reserved for queue, never hook.
        self.assertTrue(self.preference("status", now=2102)["third_waiting_for_idle"])
        self.assertIsNone(wake.hook_reminder(self.server, {"session": SESSION}, now=2103))
        self.worker.tick(2223)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("(reminder 3 of 3)", self.calls()[-1][-1])
        self.assertEqual(self.status()["step"], 3)
        self.assertIsNone(wake.hook_reminder(self.server, {"session": SESSION}, now=9000))

    def test_two_hooks_leave_third_step_for_idle_queue(self):
        self.add(1)
        self.assertIsNotNone(wake.hook_reminder(self.server, {"session": SESSION}, now=900))
        self.assertIsNotNone(wake.hook_reminder(self.server, {"session": SESSION}, now=1500))
        # Repeated tools keep the session active; at most one extra is allowed.
        extra = []
        for now in range(2000, 3001, 50):
            extra.append(wake.hook_reminder(self.server, {"session": SESSION}, now=now))
            self.worker.tick(now)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.status()["step"], 2)
        self.assertEqual(sum(item is not None for item in extra), 1)
        self.worker.tick(3119)
        self.assertEqual(self.calls(), [])
        self.worker.tick(3120)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()["step"], 3)

    def test_hook_recency_expires_and_wait_suppresses_both_channels(self):
        self.add(1)
        wake.hook_reminder(self.server, {"session": SESSION}, now=899)
        self.worker.tick(1018)
        self.assertEqual(self.calls(), [])
        self.worker.tick(1019)
        self.assertEqual(len(self.calls()), 1)
        self.presence["1"] = {"wait_active": True}
        self.assertIsNone(wake.hook_reminder(self.server, {"session": SESSION}, now=1619))
        self.worker.tick(2000)
        self.assertEqual(self.status()["step"], 1)

    def test_failure_is_silent_and_bounded_by_the_same_three_steps(self):
        self.add(1)
        output = io.StringIO()
        with patch.object(wake, "codex_command", return_value=None), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(output):
            worker = wake.WakeWorker(self.server)
            worker.tick(1000)
            worker.tick(1599)
            self.assertEqual(self.status()["attempts"], 1)
            worker.tick(1600)
            worker.tick(2200)
            worker.tick(9000)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(self.status()["failures"], 3)
        self.assertEqual(self.status()["attempts"], 3)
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

    def test_hook_and_queue_race_choose_one_channel_for_the_due_step(self):
        self.add(1)
        results = []
        errors = []
        def hook():
            try:
                results.append(wake.hook_reminder(self.server, {"session": SESSION}, now=1000))
            except Exception as exc:
                errors.append(type(exc).__name__)
        def queue():
            try:
                self.worker.tick(1000)
            except Exception as exc:
                errors.append(type(exc).__name__)
        threads = [threading.Thread(target=hook), threading.Thread(target=queue)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sum(bool(item) for item in results) + len(self.calls()), 1)
        self.assertEqual(self.status()["step"], 1)

    def test_legacy_attempt_migrates_once_without_old_watermark_gate(self):
        self.add(1)
        with contextlib.closing(sqlite3.connect(wake.state_path(self.db))) as state:
            state.execute("CREATE TABLE attempts(contact_id INTEGER PRIMARY KEY,binding_id INTEGER,"
                          "watermark INTEGER,attempted_at REAL,attempts INTEGER,failures INTEGER,queued INTEGER,result TEXT)")
            state.execute("INSERT INTO attempts VALUES(1,1,999999,1000,1,0,1,'queued')")
            state.commit()
        self.assertEqual(self.status()["step"], 1)
        self.worker.tick(1599)
        self.assertEqual(self.calls(), [])
        self.worker.tick(1600)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.status()["step"], 2)
        self.assertNotIn("watermark", self.status())
        self.assertEqual(self.status()["step"], 2)  # Opening again does not repeat migration.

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
                self.assertEqual(json.loads(result.stdout)["reminder_step"], 0)
                self.assertFalse(json.loads(result.stdout)["stopped"])
                self.assertNotIn(SESSION.encode(), result.stdout + result.stderr)
            self.assertEqual(before, self.snapshot())
        finally:
            server.terminate()
            server.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
