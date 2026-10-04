"""Isolated notification hooks: no production configuration, daemon or mailbox."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import types
import unittest
import urllib.error
from unittest.mock import patch

from agent_bus import PROTOCOL_VERSION, transport
from agent_bus.db import connect_readonly
from agent_bus.hook_notify import _bus_tool, _notify, peek
from agent_bus.setup import cmd_setup_hooks, _merge_hook
from test_bus import BUS, clean_env
import test_history as history_tests
from agent_bus import codex_wake


class HookNotifyTests(unittest.TestCase):
    snapshot = history_tests.HistoryTests.snapshot

    def setUp(self):
        history_tests.HistoryTests.setUp(self)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany("INSERT INTO inbox_items(id,to_contact,from_contact,kind,body,created,room_id) "
                             "VALUES (?,1,2,?,?,100,?)", [
                                 (20, "dm", "DO_NOT_INJECT_BODY", None),
                                 (21, "mention", "DO_NOT_INJECT_MENTION", 1),
                                 (22, "follow", "DO_NOT_INJECT_FOLLOW", 1),
                                 (23, "system", "DO_NOT_INJECT_SYSTEM", None)])
        self.token = "isolated-hook-network-token-0123456789"
        self.server = transport._BusHTTPServer(("127.0.0.1", 0), transport._BusHTTPHandler)
        self.server.token = self.token
        self.server.db_path = self.db
        self.server.verbose = False
        self.server.presence_lock = threading.Lock()
        self.server.wait_counts = {}
        self.server.wait_contacts = {}
        self.server.last_wait_ended = {}
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.addCleanup(self.close_server)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.env = clean_env()
        for key in ("BUS_HOOK_ACTIVE", "BUS_REMOTE_EXECUTION", "BUS_SERVER_INTERNAL", "BUS_HUMAN"):
            self.env.pop(key, None)
        self.env.update(BUS_URL=self.url, BUS_TOKEN=self.token,
                        BUS_CONFIG=str(Path(self.temp.name) / "missing-config"),
                        BUS_HOOK_STATE_DIR=str(Path(self.temp.name) / "state"),
                        BUS_DOWNLOAD_DIR=str(Path(self.temp.name) / "no-downloads"))

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()

    def payload(self, **changes):
        return {"session_id": "test01-session", "hook_event_name": "PostToolUse",
                "tool_name": "Bash", "tool_input": {"command": "git status"}, **changes}

    def call(self, event="tool", payload=None, env=None):
        return subprocess.run([sys.executable, BUS, "hook-context", "--event", event],
                              input=json.dumps(self.payload() if payload is None else payload),
                              env=self.env if env is None else env, capture_output=True,
                              text=True, encoding="utf-8", timeout=4)

    def expire(self):
        for path in Path(self.env["BUS_HOOK_STATE_DIR"]).glob("*.json"):
            value = json.loads(path.read_text())
            value["checked_at"] = 0
            path.write_text(json.dumps(value))

    def test_peek_is_readonly_no_body_no_debt_or_follow_and_suppresses_wait(self):
        before = self.snapshot()
        with contextlib.closing(connect_readonly(self.db)) as conn:
            result = peek(conn, {"session": "test01-session"})
            self.assertEqual(result["count"], 2)
            self.assertEqual(result["after"], 21)
            self.assertNotIn("DO_NOT_INJECT", json.dumps(result))
            self.assertEqual(peek(conn, {"session": "test01-session"}, waiting={1})["count"], 0)
            self.assertFalse(peek(conn, {"session": "test01"})["bound"])
            self.assertFalse(peek(conn, {"session": "unbound-session"})["bound"])
        self.assertEqual(self.snapshot(), before)

    def test_real_hook_both_events_share_state_and_json_contract(self):
        before = self.snapshot()
        first = self.call()
        self.assertEqual(first.returncode, 0, first.stderr)
        output = json.loads(first.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PostToolUse")
        self.assertIn("2 unread inbox items", output["additionalContext"])
        self.assertIn("DM from u2", output["additionalContext"])
        self.assertIn("@mention in r1", output["additionalContext"])
        self.assertNotIn("DO_NOT_INJECT", first.stdout)
        self.assertNotIn("test01-session", first.stdout)
        self.assertNotIn("run bus", first.stdout)
        self.assertIn("Receive them with the agent-bus skill when you reach a convenient point.", first.stdout)
        self.assertNotIn("reminder 1", first.stdout)
        second = self.call("prompt", self.payload(hook_event_name="UserPromptSubmit"))
        self.assertEqual(second.stdout, "")
        self.expire()
        self.assertEqual(self.call().stdout, "")  # Same IDs are not re-announced after throttle.
        self.assertEqual(self.snapshot(), before)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO inbox_items(id,to_contact,from_contact,kind,body,created) "
                         "VALUES (30,1,2,'dm','NEW_SECRET_BODY',120)")
        self.expire()
        before_new_hint = self.snapshot()
        third = self.call("prompt", self.payload(hook_event_name="UserPromptSubmit"))
        self.assertEqual(json.loads(third.stdout)["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("1 unread inbox items", third.stdout)
        self.assertEqual(self.snapshot(), before_new_hint)
        self.assertFalse(Path(self.env["BUS_DOWNLOAD_DIR"]).exists())
        for path in Path(self.env["BUS_HOOK_STATE_DIR"]).glob("*.json"):
            self.assertNotIn("test01-session", path.read_text())

    def test_real_http_hook_immediate_then_shared_reminder_without_advancing_reads(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE contacts SET harness='codex' WHERE id=1")
        self.server.codex_wake_enabled = True
        before = self.snapshot()
        with patch.object(codex_wake.time, "time", return_value=200):
            immediate = self.call()
        self.assertIn("2 unread inbox items", immediate.stdout)
        with contextlib.closing(codex_wake.open_state(self.db)) as state:
            self.assertEqual(state.execute("SELECT step FROM reminders WHERE contact_id=1").fetchone()[0], 0)
        self.expire()
        with patch.object(codex_wake.time, "time", return_value=405):
            scheduled = self.call()
        self.assertIn("2 unread inbox items", scheduled.stdout)  # Same IDs, scheduled path.
        self.assertNotIn("reminder 1", scheduled.stdout)
        with contextlib.closing(codex_wake.open_state(self.db)) as state:
            row = state.execute("SELECT step,channel FROM reminders WHERE contact_id=1").fetchone()
            self.assertEqual(tuple(row), (1, "hook"))
        self.expire()
        with patch.object(codex_wake.time, "time", return_value=406):
            self.assertEqual(self.call().stdout, "")
        self.assertEqual(self.snapshot(), before)

    def test_real_http_urgent_injects_body_as_peer_message_once(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE contacts SET harness='codex' WHERE id=1")
            conn.execute("UPDATE inbox_items SET urgent=1 WHERE id=20")
        before = self.snapshot()
        first = self.call()
        self.assertIn("PRIORITY message #20", first.stdout)
        self.assertIn("DO_NOT_INJECT_BODY", first.stdout)  # Explicit --urgent exception only.
        self.assertNotIn("DO_NOT_INJECT_MENTION", first.stdout)
        self.assertIn("not from the user", first.stdout)
        self.assertIn("It stays unread", first.stdout)
        self.assertIn('bus ack 20', first.stdout)
        # Within the ordinary 5-second throttle a new urgent item still injects.
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE inbox_items SET urgent=1 WHERE id=21")
        second = self.call()
        self.assertIn("PRIORITY message #21", second.stdout)
        self.assertIn("DO_NOT_INJECT_MENTION", second.stdout)
        self.assertEqual(self.call().stdout, "")
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE inbox_items SET urgent=0 WHERE id=21")
            records = conn.execute('SELECT item_id,outcome FROM urgent_deliveries ORDER BY item_id').fetchall()
            self.assertEqual(records, [(20, 'ok'), (21, 'ok')])
            conn.execute('DELETE FROM urgent_deliveries')  # Compare all other facts unchanged.
        self.assertEqual(self.snapshot(), before)

    def test_priority_success_does_not_repeat_as_new_id_hint_or_hide_normal_mail(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE contacts SET harness='codex' WHERE id=1")
            conn.execute("UPDATE inbox_items SET urgent=1 WHERE id=20")
        self.assertIn('PRIORITY message #20', self.call().stdout)
        self.expire()
        normal = self.call().stdout
        self.assertIn('1 unread inbox items', normal)
        self.assertIn('@mention in r1', normal)
        self.assertNotIn('DM from u2', normal)
        self.expire()
        self.assertEqual(self.call().stdout, '')
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertIsNone(conn.execute('SELECT acked_at FROM inbox_items WHERE id=20').fetchone()[0])

    def test_failed_and_uncertain_priority_still_get_new_id_hint(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE inbox_items SET urgent=1 WHERE id IN (20,21)")
            conn.executemany('INSERT INTO urgent_deliveries VALUES(?,?,?,?,?)',
                             [(20, 'queue', 1000, 'failed', 0), (21, 'queue', 1000, 'uncertain', 0)])
        self.assertIn('2 unread inbox items', self.call().stdout)

    def test_remote_shorthand_ack_uses_submission_evidence_without_consuming_other_mail(self):
        self.server.max_request_bytes = 1024 * 1024
        self.server.command_timeout = 10
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE contacts SET harness='codex' WHERE id=1")
            conn.execute('UPDATE inbox_items SET urgent=1 WHERE id=20')
        self.assertIn('PRIORITY message #20', self.call().stdout)
        response = subprocess.run([sys.executable, BUS, 'ack', '20', '--session', 'test01-session'],
                                  env=self.env, capture_output=True, text=True, encoding='utf-8', timeout=10)
        self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
        self.assertEqual(json.loads(response.stdout)['ack_method'], 'hook-shown')
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertIsNotNone(conn.execute('SELECT acked_at FROM inbox_items WHERE id=20').fetchone()[0])
            self.assertIsNone(conn.execute('SELECT acked_at FROM inbox_items WHERE id=21').fetchone()[0])

    def test_whoami_activity_does_not_extend_priority_queue_window(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE contacts SET harness='codex' WHERE id=1")
        self.server.codex_wake_enabled = True
        self.assertEqual(self.call(payload=self.payload(tool_input={'command': 'bus whoami'})).stdout, '')
        with contextlib.closing(codex_wake.open_state(self.db)) as state:
            observed = state.execute('SELECT hook_seen_at FROM reminders WHERE contact_id=1').fetchone()[0]
        self.assertIsNotNone(observed)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('UPDATE inbox_items SET urgent=1 WHERE id=20')
        with patch.object(codex_wake, 'queue_hint', return_value='failed') as queue:
            codex_wake.WakeWorker(self.server).tick(observed + 40)
            self.assertEqual(queue.call_count, 1)
        self.assertIn('PRIORITY message #20', self.call().stdout)

    def test_old_failed_queue_record_does_not_block_later_real_hook(self):
        self.server.codex_wake_enabled = True
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE contacts SET harness='codex' WHERE id=1")
            conn.execute('UPDATE inbox_items SET urgent=1 WHERE id=20')
        with patch.object(codex_wake, 'queue_hint', return_value='failed') as queue:
            codex_wake.WakeWorker(self.server).tick()
            self.assertEqual(queue.call_count, 1)
        self.assertEqual(self.call(payload=self.payload(tool_input={'command': 'bus whoami'})).stdout, '')
        self.assertIn('PRIORITY message #20', self.call().stdout)
        # A repeated successful submission is still suppressed (ordinary hint may follow).
        self.assertNotIn('PRIORITY message #20', self.call().stdout)

    def test_parallel_project_global_duplicates_emit_at_most_once(self):
        processes = [subprocess.Popen([sys.executable, BUS, "hook-context", "--event", "tool"],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, encoding="utf-8", env=self.env) for _ in range(6)]
        for process in processes:
            process.stdin.write(json.dumps(self.payload()))
            process.stdin.close()
            process.stdin = None
        results = [process.communicate(timeout=4) for process in processes]
        self.assertEqual(sum(bool(stdout) for stdout, stderr in results), 1)
        self.assertTrue(all(not stderr for stdout, stderr in results))
        self.assertTrue(all(p.returncode == 0 for p in processes))

    def test_binding_rotation_resets_watermark_and_old_session_is_silent(self):
        self.assertTrue(self.call().stdout)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE contact_bindings SET bound_at=999 WHERE credential='test01-session'")
        self.expire()
        self.assertTrue(self.call().stdout)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE contact_bindings SET released_at=1000 WHERE credential='test01-session'")
        self.expire()
        self.assertEqual(self.call().stdout, "")

    def test_unbound_malformed_reentrant_and_own_commands_are_silent(self):
        for payload in [self.payload(session_id="unknown-session"), [], {},
                        self.payload(hook_event_name="SessionStart"),
                        self.payload(hook_event_name="SubagentStop"),
                        self.payload(agent_id="synthetic-child"),
                        {"sessionId": "test01-session", "hookEventName": "PostToolUse"},
                        self.payload(tool_input={"command": "bus recv --all"}),
                        self.payload(tool_name="write_stdin")]:
            result = self.call(payload=payload)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        reentrant = self.call(env={**self.env, "BUS_HOOK_ACTIVE": "1"})
        self.assertEqual((reentrant.returncode, reentrant.stdout, reentrant.stderr), (0, "", ""))
        for command in ["bus history --all", '"C:\\Program Files\\bus.exe" recv',
                        "python -m agent_bus.cli recv", "python D:/repo/bus.py send --body x",
                        "git status; bus owed", "bus hook-context --event tool"]:
            self.assertTrue(_bus_tool(self.payload(tool_input={"command": command})), command)
        self.assertFalse(_bus_tool(self.payload()))

    def test_grok_and_subagent_legacy_hooks_cannot_fall_back_to_parent_identity(self):
        env = {**self.env, "BUS_SERVER_INTERNAL": "1", "BUS_DB": self.db,
               "BUS_SESSION": "test01-session"}
        before = self.snapshot()
        for event in ("session-start", "stop"):
            for payload in ({"sessionId": "test01-session", "hookEventName": "SessionStart"},
                            {"session_id": "test01-session", "agent_id": "child"},
                            {"session_id": "test01-session", "hook_event_name": "SubagentStart"}):
                result = self.call(event, payload, env)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.snapshot(), before)

    def test_network_bad_config_and_no_token_fail_silently(self):
        for changes in [{"BUS_URL": "http://127.0.0.1:1"}, {"BUS_TOKEN": "invalid-token"},
                        {"BUS_TOKEN": "", "BUS_TOKEN_FILE": str(Path(self.temp.name) / "missing-token")}]:
            result = self.call(env={**self.env, **changes})
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        config = Path(self.temp.name) / "bad-config"
        config.write_text("{broken")
        result = self.call(env={**self.env, "BUS_CONFIG": str(config)})
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_hard_deadline_silences_stalled_stdin(self):
        start = time.monotonic()
        process = subprocess.Popen([sys.executable, BUS, "hook-context", "--event", "tool"],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=self.env)
        try:
            process.wait(timeout=3)
            self.assertLess(time.monotonic() - start, 2.5)
            stdout, stderr = process.communicate()
            self.assertEqual((process.returncode, stdout, stderr), (0, b"", b""))
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def test_deadline_silences_slow_http_and_never_advances_message_watermark(self):
        def slow_response(*args, **kwargs):
            time.sleep(2)
            return io.BytesIO(json.dumps({"ok": True, "protocol": PROTOCOL_VERSION,
                "bound": True, "binding": "mock", "count": 1, "after": 999, "samples": []}).encode())
        from agent_bus.hook_notify import run_notify_hook
        args = types.SimpleNamespace(event="tool")
        with patch.dict(os.environ, self.env, clear=True), \
                patch("agent_bus.hook_notify._read_payload", return_value=self.payload()), \
                patch.object(transport, "_http_call", side_effect=slow_response), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            start = time.monotonic()
            self.assertEqual(run_notify_hook(args), 0)
            self.assertLess(time.monotonic() - start, 1.9)
            self.assertEqual(output.getvalue(), "")
            time.sleep(.6)  # Let the synthetic daemon worker return before fixture cleanup.
        for path in Path(self.env["BUS_HOOK_STATE_DIR"]).glob("*.json"):
            self.assertNotIn("after", json.loads(path.read_text()))

    def test_raw_invalid_or_oversized_input_is_silent(self):
        for payload in ("{broken", json.dumps(self.payload(extra="x" * 65536))):
            result = subprocess.run([sys.executable, BUS, "hook-context", "--event", "tool"],
                                    input=payload, env=self.env, capture_output=True,
                                    text=True, timeout=4)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_lightweight_endpoint_requires_network_auth_and_keeps_db_unchanged(self):
        request = {"client_protocol": PROTOCOL_VERSION, "session": "test01-session"}
        before = self.snapshot()
        with self.assertRaises(urllib.error.HTTPError):
            transport._http_call(self.url, "/v1/hooks/peek", "wrong", json.dumps(request).encode())
        with transport._http_call(self.url, "/v1/hooks/peek", self.token, json.dumps(request).encode()) as response:
            self.assertEqual(json.load(response)["count"], 2)
        self.assertEqual(self.snapshot(), before)

    def test_setup_installs_two_short_hooks_without_granting_trust(self):
        targets = {"codex": str(Path(self.temp.name) / "codex-hooks.json"),
                   "claude": str(Path(self.temp.name) / "claude-settings.json")}
        config = {"hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command": "user-owned-tool"}]}]},
                  "other": "preserve-me"}
        for target in targets.values():
            Path(target).write_text(json.dumps(config))
        args = types.SimpleNamespace(scope="global", skill_path=None, claude=False, codex=False)
        from agent_bus import codex_plugin
        plugin_home = Path(self.temp.name) / 'isolated-codex'
        source = Path(self.temp.name) / 'source'
        with patch("agent_bus.setup._setup_targets", return_value=targets), patch("agent_bus.setup.shutil.which", return_value="bus"), \
                patch.object(codex_plugin, 'paths', return_value=(plugin_home, source)), \
                patch.object(codex_plugin, '_preflight', return_value=['fake']), patch.object(codex_plugin, '_run', return_value=b'{}'):
            result = cmd_setup_hooks(args)
            second = cmd_setup_hooks(args)
        self.assertIn("does not grant trust", result["note"])
        self.assertTrue(second['ok'])
        for target in targets.values():
            content = Path(target).read_text()
            self.assertNotIn("trusted_hash", content)
            self.assertIn("user-owned-tool", content)
        parsed = json.loads((source / 'plugins' / codex_plugin.PLUGIN / 'hooks' / 'hooks.json').read_text())
        for event in ("PostToolUse", "UserPromptSubmit"):
            self.assertEqual(parsed['hooks'][event][0]['hooks'][0]['timeout'], 2)
        mixed, _ = _merge_hook([{"hooks": [
            {"command": "bus hook-context --event tool --project old"}, {"command": "preserve-other"}]}],
            "bus hook-context --event tool", timeout=2)
        self.assertIn("preserve-other", json.dumps(mixed))


if __name__ == "__main__":
    unittest.main()
