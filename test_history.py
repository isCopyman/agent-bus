"""History ledger, no-write, pagination, and real HTTP/CLI regression tests."""
import base64
import contextlib
import copy
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest.mock import patch

from agent_bus.cli import build_parser
from agent_bus.db import connect, connect_readonly, SchemaError
from agent_bus.history import cmd_history
from agent_bus.presentation import format_history
from agent_bus import transport
from test_bus import BUS, clean_env, free_port


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = os.path.join(self.temp.name, "history.db")
        conn = connect(self.db)
        for n in range(1, 4):
            conn.execute("INSERT INTO contacts(id,kind,display_name,name_key,name_source,created,last_seen) "
                         "VALUES (?,'agent',?,?,'manual',1,2)", (n, f"agent{n}", f"agent{n}"))
            conn.execute("INSERT INTO contact_bindings(credential,contact_id,bound_at) VALUES (?,?,1)",
                         (f"test0{n}-session", n))
        conn.execute("INSERT INTO rooms(id,name,name_key,created_by,created) VALUES (1,'room','room',2,1)")
        # u1 is deliberately NOT a member; u2 has left the room.
        conn.execute("INSERT INTO room_members(room_id,contact_id,joined_at,left_at) VALUES (1,2,1,50)")
        attachments = json.dumps([{"name": "报告 STRASSE.txt", "file": "C:/private/source/file.txt",
                                   "sha256": "a" * 64, "size": 42, "credential": "NEVER_EXPOSE"}])
        conn.executemany("INSERT INTO direct_messages(id,from_contact,to_contact,body,created,needs_reply) "
                         "VALUES (?,?,?,?,?,1)", [
                             (1, 1, 2, "one 中文", 100), (2, 2, 1, "two", 100),
                             (3, 2, 3, "third pair", 100), (4, None, 2, "system ledger", 90)])
        conn.execute("UPDATE direct_messages SET attachments=? WHERE id=1", (attachments,))
        conn.execute("UPDATE direct_messages SET in_reply_to=1 WHERE id=2")
        conn.executemany("INSERT INTO room_posts(id,room_id,from_contact,body,created) VALUES (?,1,?,?,?)",
                         [(1, 2, "authored", 100), (2, 3, "mentioned", 100), (3, 3, "unrelated", 100)])
        conn.execute("INSERT INTO post_mentions(post_id,contact_id,needs_reply) VALUES (2,2,1)")
        # Both authored AND mentioned should still appear only once.
        conn.execute("INSERT INTO post_mentions(post_id,contact_id,needs_reply) VALUES (1,2,1)")
        conn.executemany("INSERT INTO inbox_items(id,to_contact,kind,from_contact,body,dm_id,created,"
                         "acked_at,claimed_at,lease_until,attempts,needs_reply) "
                         "VALUES (?,?, 'dm',?,?,?,100,?,?,?,?,1)", [
                             (11, 2, 1, "one 中文", 1, 110, 105, None, 1),
                             (12, 1, 2, "two", 2, None, 105, 9999999999, 2)])
        conn.commit()
        conn.close()

    def snapshot(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return "\n".join(conn.iterdump())

    def query(self, *flags, session="test01-session"):
        args = build_parser().parse_args(["history", "--session", session, *map(str, flags)])
        conn = connect_readonly(self.db)
        try:
            return cmd_history(conn, args)
        finally:
            conn.close()

    def refs(self, result):
        self.assertTrue(result["ok"], result)
        return [message["ref"] for message in result["messages"]]

    def test_default_dm_pair_and_any_contacts(self):
        self.assertEqual(self.refs(self.query()), ["dm:2", "dm:1"])
        self.assertEqual(self.refs(self.query("--with", "u2")), ["dm:2", "dm:1"])
        self.assertEqual(self.refs(self.query("--contact", "u2", "--with", "u3")), ["dm:3"])
        self.assertEqual(self.refs(self.query("--contact", "u2", "--kind", "dm")),
                         ["dm:3", "dm:2", "dm:1", "dm:4"])

    def test_mixed_contact_history_and_room_scope_without_membership(self):
        self.assertEqual(self.refs(self.query("--contact", "u2")),
                         ["post:2", "post:1", "dm:3", "dm:2", "dm:1", "dm:4"])
        self.assertEqual(self.refs(self.query("--room", "r1")), ["post:3", "post:2", "post:1"])
        self.assertEqual(self.refs(self.query("--contact", "u2", "--room", "r1")), ["post:2", "post:1"])
        self.assertEqual(self.refs(self.query("--kind", "room")), [])

    def test_all_is_explicit_and_author_filter_is_not_recipient_filter(self):
        self.assertEqual(self.refs(self.query("--all")),
                         ["post:3", "post:2", "post:1", "dm:3", "dm:2", "dm:1", "dm:4"])
        self.assertEqual(self.refs(self.query("--all", "--from", "u2")), ["post:1", "dm:3", "dm:2"])
        self.assertEqual(self.refs(self.query("--all", "--kind", "room", "--from", "u3")),
                         ["post:3", "post:2"])
        self.assertEqual(self.refs(self.query("--from", "u3")), [])
        for flag, value in (("--contact", "u2"), ("--with", "u2"), ("--room", "r1")):
            self.assertFalse(self.query("--all", flag, value)["ok"])

    def test_before_uses_typed_composite_key_and_paginates(self):
        expected = ["post:1", "dm:3", "dm:2", "dm:1", "dm:4"]
        self.assertEqual(self.refs(self.query("--all", "--before", "post:2")), expected)
        first = self.query("--all", "--before", "post:2", "--limit", 2)
        second = self.query("--all", "--before", "post:2", "--limit", 3, "--cursor", first["next_cursor"])
        self.assertEqual(self.refs(first) + self.refs(second), expected)
        self.assertFalse(self.query("--all", "--cursor", first["next_cursor"])["ok"])
        for value in ("1", "post:999", "dm:0", "post:1 OR 1=1"):
            self.assertFalse(self.query("--before", value)["ok"])

    def test_around_infers_conversation_orders_and_never_consumes(self):
        before = self.snapshot()
        self.assertEqual(self.refs(self.query("--around", "post:2")), ["post:1", "post:2", "post:3"])
        self.assertEqual(self.refs(self.query("--around", "dm:1")), ["dm:1", "dm:2"])
        self.assertEqual(self.refs(self.query("--around", "dm:3")), ["dm:3"])
        self.assertEqual(self.refs(self.query("--around", "dm:4")), ["dm:4"])
        one = self.query("--around", "post:2", "--limit", 1)
        self.assertEqual(self.refs(one), ["post:2"])
        self.assertTrue(one["has_more_older"])
        self.assertTrue(one["has_more_newer"])
        self.assertEqual(one["older_query"], ["bus", "history", "--room", "r1", "--before", "post:2"])
        self.assertIn("oldest-first", format_history(one))
        self.assertIn("more newer=True", format_history(one))
        self.assertEqual(self.refs(self.query("--around", "post:3", "--limit", 2)), ["post:2", "post:3"])
        self.assertEqual(self.refs(self.query("--around", "post:1", "--limit", 2)), ["post:1", "post:2"])
        for flags in [("--all",), ("--contact", "u2"), ("--room", "r1"), ("--with", "u2"),
                      ("--search", "x"), ("--from", "u2"), ("--since", 0), ("--until", 200),
                      ("--before", "post:3"), ("--cursor", "x"), ("--kind", "room")]:
            self.assertFalse(self.query("--around", "post:2", *flags)["ok"], flags)
        for value in ("1", "dm:999", "post:0"):
            self.assertFalse(self.query("--around", value)["ok"])
        self.assertEqual(self.snapshot(), before)

    def test_old_read_queries_fail_before_db_open_network_or_enrollment(self):
        env = clean_env()
        missing = Path(self.temp.name) / "must-not-create" / "bus.db"
        env.update({"BUS_SERVER_INTERNAL": "1", "BUS_DB": str(missing)})
        for flag, value in (("--before", "2"), ("--around", "2"), ("--search", "中文"),
                            ("--from", "u2"), ("--since", "0"), ("--until", "100"),
                            ("--before-hit", "2")):
            proc = subprocess.run([sys.executable, BUS, "read", flag, value],
                                  env=env, capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 2)
            result = json.loads(proc.stdout)
            self.assertEqual(result["error"], "history-required")
            self.assertEqual(result["suggested_argv"][:2], ["bus", "history"])
            self.assertFalse(missing.parent.exists())
        help_output = subprocess.run([sys.executable, BUS, "read", "--help"],
                                     env=env, capture_output=True, timeout=10).stdout.decode()
        self.assertNotIn("--search", help_output)
        self.assertNotIn("--before", help_output)

    def test_acked_gc_retired_archived_and_system_records_survive(self):
        message = self.query("--with", "u2")["messages"][1]
        self.assertEqual(message["delivery"]["inbox_id"], 11)
        self.assertEqual(message["delivery"]["acked_at"], 110)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM inbox_items WHERE id=11")
            conn.execute("UPDATE contacts SET retired_at=150 WHERE id=2")
            conn.execute("UPDATE rooms SET archived_at=150")
        result = self.query("--contact", "u2")
        self.assertIn("dm:1", self.refs(result))
        by_ref = {m["ref"]: m for m in result["messages"]}
        self.assertIsNone(by_ref["dm:1"]["delivery"])
        self.assertTrue(by_ref["post:1"]["from"]["retired"])
        self.assertTrue(by_ref["post:1"]["room"]["archived"])
        self.assertEqual(by_ref["dm:4"]["from"]["kind"], "system")

    def test_query_and_format_have_no_state_changes_or_local_paths(self):
        before = self.snapshot()
        result = self.query("--contact", "u2")
        self.assertEqual(self.snapshot(), before)
        output = format_history(result)
        self.assertIn("read-only", output)
        self.assertIn("dm:1", output)
        self.assertIn("post:1", output)
        self.assertIn("报告 STRASSE.txt", output)
        self.assertNotIn("Delivery:", output)
        self.assertNotIn("Original request:", output)
        self.assertIn("Inbox #11", format_history(result, verbose=True))
        for secret in ("C:/private", "NEVER_EXPOSE", "test01-session", "--reply-to"):
            self.assertNotIn(secret, output + json.dumps(result))
        self.assertEqual(result["messages"][-2]["attachments"][0]["size"], 42)

    def test_compact_text_local_minutes_routes_mentions_and_verbose(self):
        result = self.query("--contact", "u2")
        original = copy.deepcopy(result)
        output = format_history(result)
        self.assertIn(f"dm:2 | {datetime.fromtimestamp(100).strftime('%m-%d %H:%M')} | agent2(u2) → agent1(u1) | re dm:1", output)
        self.assertIn("提及: @agent2(u2)", output)
        self.assertIn("附件: 报告 STRASSE.txt (42B)", output)
        self.assertNotIn('"contact"', output)
        self.assertNotIn('"inbox_id"', output)
        self.assertNotIn("needs_reply", output)
        self.assertNotIn("+00:00", output)
        verbose = format_history(result, verbose=True)
        self.assertIn("Delivery: Inbox #11; ACKed", verbose)
        self.assertIn("Original request: reply requested", verbose)
        self.assertIn("SHA256: " + "a" * 64, verbose)
        self.assertEqual(original, result)
        result["messages"][-2]["attachments"][0]["size"] = 15 * 1024
        self.assertIn("(15KB)", format_history(result))

    def test_unicode_literal_search_filename_and_time_filters(self):
        self.assertEqual(self.refs(self.query("--search", "中文", "straße")), ["dm:1"])
        self.assertEqual(self.refs(self.query("--search", "one 中文")), ["dm:1"])
        self.assertEqual(self.refs(self.query("--search", "%")), [])
        self.assertEqual(self.refs(self.query("--since", "100", "--until", "1970-01-01T00:01:40Z")),
                         ["dm:2", "dm:1"])
        self.assertEqual(self.refs(self.query("--since", "1970-01-01T00:01:41")), [])

    def test_composite_pagination_and_new_backdated_inserts(self):
        expected = self.refs(self.query("--contact", "u2"))
        first = self.query("--contact", "u2", "--limit", 2)
        seen = self.refs(first)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO direct_messages(from_contact,to_contact,body,created) "
                         "VALUES (1,2,'new backdated',95)")
            conn.execute("INSERT INTO room_posts(room_id,from_contact,body,created) VALUES (1,2,'new',100)")
        page = first
        while page.get("next_cursor"):
            page = self.query("--contact", "u2", "--limit", 1, "--cursor", page["next_cursor"])
            seen += self.refs(page)
        self.assertEqual(seen, expected)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertFalse(page["has_more"])

    def test_cursor_rejects_changed_filters_and_malformed_values(self):
        cursor = self.query("--limit", 1)["next_cursor"]
        self.assertFalse(self.query("--contact", "u2", "--cursor", cursor)["ok"])
        for value in ("!", "e30", "W10", "a" * 2049,
                      base64.urlsafe_b64encode(b'{"key":null}').decode()):
            self.assertFalse(self.query("--cursor", value)["ok"], value)

    def test_bad_parameters_and_unknown_actor_do_not_write(self):
        before = self.snapshot()
        for flags in [("--contact", "agent2"), ("--contact", "u999"), ("--room", "r999"),
                      ("--limit", 0), ("--limit", 201), ("--since", "NaN"), ("--until", "inf"),
                      ("--since", 101, "--until", 100), ("--with", "u2", "--room", "r1"),
                      ("--with", "u2", "--kind", "room"), ("--room", "r1", "--kind", "dm"),
                      ("--search", ""), ("--search", "\n")]:
            self.assertFalse(self.query(*flags)["ok"], flags)
        self.assertEqual(self.query(session="unknown-session")["error"], "not-enrolled")
        self.assertEqual(self.snapshot(), before)

    def test_readonly_connection_enforces_no_writes_or_migration(self):
        conn = connect_readonly(self.db)
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("UPDATE contacts SET last_seen=999")
        conn.close()
        missing = Path(self.temp.name) / "missing" / "db.sqlite"
        with self.assertRaises(SchemaError):
            connect_readonly(missing)
        self.assertFalse(missing.parent.exists())
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("PRAGMA user_version=5")
        before = self.snapshot()
        with self.assertRaises(SchemaError):
            connect_readonly(self.db)
        self.assertEqual(self.snapshot(), before)

    def test_real_http_json_and_text_are_readonly_and_never_download(self):
        token = "history-network-token-0123456789abcdef"
        token_file = Path(self.temp.name) / "token"
        token_file.write_text(token, encoding="utf-8")
        env = clean_env()
        for key in ("BUS_SERVER_INTERNAL", "BUS_REMOTE_EXECUTION", "BUS_HUMAN"):
            env.pop(key, None)
        env["BUS_CONFIG"] = str(Path(self.temp.name) / "no-config")
        env["BUS_TOKEN"] = token
        env["BUS_DOWNLOAD_DIR"] = str(Path(self.temp.name) / "must-not-create")
        port = free_port()
        url = f"http://127.0.0.1:{port}"
        server = subprocess.Popen([sys.executable, BUS, "serve", "--port", str(port),
                                   "--token-file", str(token_file), "--db", self.db],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for _ in range(100):
                if server.poll() is not None:
                    self.fail(server.stderr.read().decode())
                try:
                    request = urllib.request.Request(url + "/v1/health", headers={"Authorization": "Bearer " + token})
                    with urllib.request.urlopen(request, timeout=.2):
                        break
                except OSError:
                    time.sleep(.03)
            else:
                self.fail("test daemon failed to start")
            before = self.snapshot()
            command = [sys.executable, BUS, "history", "--url", url, "--session", "test01-session",
                       "--contact", "u2", "--limit", "2"]
            raw = subprocess.run(command, env=env, capture_output=True, timeout=10)
            self.assertEqual(raw.returncode, 0, raw.stderr + raw.stdout)
            result = json.loads(raw.stdout)
            text = subprocess.run([*command, "--text"], env=env, capture_output=True, timeout=10)
            self.assertEqual(text.returncode, 0, text.stderr + text.stdout)
            self.assertEqual(text.stdout.decode("utf-8"), format_history(result).replace("\n", os.linesep))
            verbose_json = subprocess.run([*command, "--verbose"], env=env, capture_output=True, timeout=10)
            self.assertEqual(verbose_json.returncode, 0, verbose_json.stderr + verbose_json.stdout)
            self.assertEqual(json.loads(verbose_json.stdout), result)
            verbose_text = subprocess.run([*command, "--text", "--verbose"], env=env, capture_output=True, timeout=10)
            self.assertEqual(verbose_text.returncode, 0, verbose_text.stderr + verbose_text.stdout)
            self.assertEqual(verbose_text.stdout.decode("utf-8"), format_history(result, verbose=True).replace("\n", os.linesep))
            # Include attachment-bearing DMs on the HTTP path too.
            command += ["--cursor", result["next_cursor"]]
            page = subprocess.run(command, env=env, capture_output=True, timeout=10)
            self.assertEqual(page.returncode, 0, page.stderr + page.stdout)
            env["BUS_SESSION"] = "test01-session"
            implicit = subprocess.run([sys.executable, BUS, "history", "--url", url],
                                      env=env, capture_output=True, timeout=10)
            self.assertEqual(implicit.returncode, 0, implicit.stderr + implicit.stdout)
            self.assertEqual(self.refs(json.loads(implicit.stdout)), ["dm:2", "dm:1"])
            args = build_parser().parse_args(["history", "--url", url, "--session", "test01-session"])
            args.db = None
            args.ca = None
            args.client_token_file = None
            args.client_harness = "test"
            args.client_cwd_label = "history-test"
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(transport, "_download_remote_attachments", side_effect=AssertionError("download called")), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(transport.remote_command(args, ["history", "--session", "test01-session"]), 0)
            self.assertIn("报告 STRASSE.txt", output.getvalue())
            self.assertEqual(self.snapshot(), before)
            self.assertFalse(Path(env["BUS_DOWNLOAD_DIR"]).exists())
        finally:
            server.terminate()
            server.communicate(timeout=10)

    def test_local_cli_errors_and_missing_database_do_not_create_state(self):
        env = clean_env()
        env.update({"BUS_SERVER_INTERNAL": "1", "BUS_DB": self.db, "BUS_HUMAN": "0"})
        before = self.snapshot()
        proc = subprocess.run([sys.executable, BUS, "history", "--session", "unknown-session", "--text"],
                              env=env, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"not-enrolled", proc.stdout)
        self.assertEqual(self.snapshot(), before)
        missing = Path(self.temp.name) / "missing-parent" / "db.sqlite"
        env["BUS_DB"] = str(missing)
        proc = subprocess.run([sys.executable, BUS, "history", "--session", "test01-session"],
                              env=env, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stdout)["error"], "history-db-unavailable")
        self.assertFalse(missing.parent.exists())


if __name__ == "__main__":
    unittest.main()
