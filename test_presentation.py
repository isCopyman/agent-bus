"""Read-only rendering and actual redirected CLI-byte regression tests."""
import copy
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from agent_bus.presentation import format_recv
from agent_bus.cli import build_parser
from test_bus import BUS, clean_env, enroll, run


def item(**changes):
    message = {"id": 757, "kind": "dm", "from": "same name", "from_contact": "u7",
               "needs_reply": True, "body": "中文🙂\nline two\n", "delivery": {
                   "state": "acked", "attempt": 1, "ack_required": False,
                   "acked_at": 12345}}
    message.update(changes)
    return message


class PresentationTests(unittest.TestCase):
    def test_text_option_is_recv_or_history_only_and_json_stays_default(self):
        parser = build_parser()
        self.assertFalse(parser.parse_args(["recv"]).text)
        self.assertTrue(parser.parse_args(["recv", "--text"]).text)
        self.assertFalse(parser.parse_args(["history"]).text)
        self.assertTrue(parser.parse_args(["history", "--text"]).text)
        for command in ("read", "owed"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                parser.parse_args([command, "--text"])
            self.assertEqual(error.exception.code, 2)

    def test_dm_uses_inbox_id_not_dm_ledger_id_or_display_name(self):
        output = format_recv({"ok": True, "msg": item(dm_id=999)})
        self.assertIn('Reply required: bus send --to u7 --reply-to 757 --body "..."', output)
        self.assertIn("same name (u7)", output)
        self.assertNotIn("--reply-to 999", output)
        self.assertNotIn("acked_at", output)

    def test_mention_uses_room_post_and_sender(self):
        output = format_recv({"ok": True, "messages": [item(
            kind="mention", room="r4", room_name="project", post_id=101)]})
        self.assertIn("Room: project (r4) | Post #101", output)
        self.assertIn('bus post --room r4 --reply-to 101 --mention u7 --body "..."', output)
        self.assertNotIn("bus send", output)
        self.assertNotIn("--reply-to 757", output)

    def test_notification_has_optional_reply_not_required(self):
        output = format_recv({"ok": True, "messages": [item(needs_reply=False)]})
        self.assertIn("Optional reply: bus send", output)
        self.assertNotIn("Reply required", output)

    def test_follow_only_offers_read_and_keeps_range(self):
        output = format_recv({"ok": True, "messages": [item(
            kind="follow", room="r4", needs_reply=False,
            first_post_id=30, last_post_id=50, post_count=4)]})
        self.assertIn("Read room: bus read --room r4", output)
        self.assertIn("Posts: 30..50 | Count: 4", output)
        self.assertNotIn("bus send", output)
        self.assertNotIn("bus post", output)

    def test_missing_routes_and_system_messages_never_invent_reply_commands(self):
        for changes in ({"kind": "system"}, {"from_contact": None}, {"id": None},
                        {"kind": "mention", "room": "r4"},
                        {"from_contact": "u7; malicious"},
                        {"kind": "mention", "room": "r4", "post_id": True}):
            with self.subTest(changes=changes):
                output = format_recv({"ok": True, "msg": item(**changes)})
                self.assertNotIn("bus send", output)
                self.assertNotIn("bus post", output)

    def test_full_body_attachments_pending_and_owed_remain_visible(self):
        body = "中文🙂\n" + "long message " * 1000 + "\nfinal line\n"
        result = {"ok": True, "messages": [item(body=body, attachments=[{
            "file": r"C:\downloads\report 中文.md", "name": "report 中文.md"}])],
            "owed": [item(id=700, from_contact="u8", body="older outstanding request")],
            "pending_left": 3}
        before = copy.deepcopy(result)
        output = format_recv(result)
        self.assertEqual(result, before)
        self.assertIn(body, output)
        self.assertIn(r"Attachment: C:\downloads\report 中文.md", output)
        self.assertLess(output.index("New messages (1)"), output.index("Outstanding replies (1)"))
        self.assertIn("older outstanding request", output)
        self.assertIn("same name (u8)", output)
        self.assertIn("Pending messages remaining: 3", output)

    def test_owed_only_is_not_a_timeout(self):
        output = format_recv({"ok": True, "messages": [], "owed": [item()]}, wait_timeout=7000)
        self.assertIn("New messages (0)", output)
        self.assertIn("Outstanding replies (1)", output)
        self.assertNotIn("timed out", output)

    def test_empty_poll_wait_and_error_are_distinct(self):
        result = {"ok": True, "messages": [], "pending_left": 0}
        self.assertEqual(format_recv(result), "No new messages\n")
        self.assertEqual(format_recv(result, wait_timeout=7000),
                         "No new messages (wait 7000s timed out)\n")
        error = format_recv({"ok": False, "error": "network-unavailable",
                             "detail": "connection refused"}, code=2, wait_timeout=7000)
        self.assertIn("Error (exit 2): network-unavailable", error)
        self.assertIn("connection refused", error)
        self.assertNotIn("No new messages", error)
        self.assertNotIn("timed out", error)

    def test_delivery_failure_and_redelivery_not_hidden(self):
        output = format_recv({"ok": True, "messages": [item(delivery={
            "state": "leased", "ack_required": True, "attempt": 2,
            "redelivered": True, "ack_hint": "bus ack 757 --attempt 2"})],
            "warning": "ACK failed", "delivery_ack_errors": [{"error": "stale-attempt"}]}, code=2)
        for needed in ("Error (exit 2)", "ACK failed", "stale-attempt", "redelivered",
                       "attempt 2", "NOT ACKed", "bus ack 757 --attempt 2"):
            self.assertIn(needed, output)

    def test_unknown_data_is_preserved_not_mistaken_for_empty_mail(self):
        output = format_recv({"ok": True, "messages": [item(new_field={"value": "future"})],
                              "new_top_field": "extra"})
        self.assertIn('"new_field": {"value": "future"}', output)
        self.assertIn('"new_top_field": "extra"', output)
        for malformed in ([1], {"ok": True, "messages": "unexpected"}):
            output = format_recv(malformed)
            self.assertIn("Unrecognized", output)
            self.assertNotIn("No new messages", output)


class RedirectedBytesTests(unittest.TestCase):
    def test_existing_json_and_text_stdout_are_utf8_even_with_legacy_encoding_env(self):
        with tempfile.TemporaryDirectory(prefix="bus-text-bytes-") as tmp:
            db = os.path.join(tmp, "test.db")
            enroll(db, "sender-synthetic", "sender")
            enroll(db, "reader-synthetic", "reader")
            body = "中文🙂\nsecond line\n"
            env = clean_env()
            env.update(BUS_SERVER_INTERNAL="1", BUS_DB=db, PYTHONIOENCODING="gbk")
            for text in (False, True):
                sent = run(db, "send", "--session", "sender-synthetic", "--to", "u2",
                           "--notify", "--body", body)
                argv = [sys.executable, BUS, "recv", "--session", "reader-synthetic", "--all"]
                if text:
                    argv.append("--text")
                target = Path(tmp) / ("readable.txt" if text else "raw.json")
                with target.open("wb") as output:
                    proc = subprocess.run(argv, env=env, stdout=output, stderr=subprocess.PIPE)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                raw = target.read_bytes()
                decoded = raw.decode("utf-8")
                if text:
                    self.assertIn(body.encode("utf-8"), raw.replace(b"\r\n", b"\n"))
                    self.assertIn("Optional reply: bus send --to u1", decoded)
                else:
                    self.assertEqual(json.loads(decoded)["messages"][0]["body"], body)
                # Local recv intentionally remains leased in both formats.
                with sqlite3.connect(db) as conn:
                    state = conn.execute("SELECT acked_at, attempts FROM inbox_items WHERE id=?",
                                         (sent["sent"][0]["msgid"],)).fetchone()
                conn.close()
                self.assertEqual(state, (None, 1))


if __name__ == "__main__":
    unittest.main()
