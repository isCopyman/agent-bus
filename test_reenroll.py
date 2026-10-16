"""Released-session recovery through the CLI, using isolated temporary databases."""
import json
from contextlib import closing
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from test_bus import BUS, clean_env, enroll, run


class ReenrollTests(unittest.TestCase):
    credential = "synthetic-reenroll-full-session"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bus-reenroll-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "bus.db")
        self.original = enroll(self.db, self.credential, "old-worker")["contact"]

    def retire(self):
        run(self.db, "retire", "--session", self.credential, expect=0)

    def recover(self, session=None, **kwargs):
        return run(self.db, "whoami", "--session", session or self.credential,
                   "--reenroll", "--user-approved", "--name", "new-worker", **kwargs)

    def test_recovery_requires_permission_and_full_exact_credential(self):
        self.retire()
        self.assertEqual(run(self.db, "whoami", "--session", self.credential,
                             expect=2)["error"], "session-released")
        self.assertEqual(run(self.db, "whoami", "--session", self.credential,
                             "--reenroll", expect=2)["error"], "reenroll-authorization-required")
        for supplied in ("synthetic", self.credential + "-not-the-same"):
            self.assertEqual(self.recover(supplied, expect=2)["error"], "full-session-required")
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM contacts").fetchone()[0], 1)

    def test_fresh_contact_preserves_old_ledger_and_retirement(self):
        peer = enroll(self.db, "synthetic-peer-session", "peer")["contact"]
        sent = run(self.db, "send", "--session", "synthetic-peer-session",
                   "--to", self.original, "--body", "historical message", "--notify", expect=0)
        run(self.db, "recv", "--session", self.credential, "--all", expect=0)
        self.retire()
        new = self.recover(expect=0)
        self.assertNotEqual(new["contact"], self.original)
        self.assertTrue(new["enrolled"])
        self.assertEqual(new["name"], "new-worker")
        self.assertEqual(run(self.db, "recv", "--session", self.credential,
                             "--all", expect=0)["messages"], [])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertIsNotNone(conn.execute("SELECT retired_at FROM contacts WHERE id=1").fetchone()[0])
            self.assertEqual(conn.execute("SELECT count(*) FROM contact_bindings WHERE credential=?",
                                          (self.credential,)).fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT method FROM claim_audit").fetchone()[0],
                             "reenroll_user_approved")
            self.assertIsNotNone(conn.execute("SELECT id FROM inbox_items WHERE id=?",
                                             (sent["sent"][0]["msgid"],)).fetchone())
        self.assertEqual(run(self.db, "whoami", "--session", "synthetic-peer-session",
                             expect=0)["contact"], peer)

    def test_retries_and_multiple_generations(self):
        self.retire()
        first = self.recover(expect=0)
        retry = self.recover(expect=0)
        self.assertEqual(first["contact"], retry["contact"])
        self.assertFalse(retry["enrolled"])
        self.assertEqual(run(self.db, "whoami", "--session", "synthetic-reenroll",
                             expect=0)["contact"], first["contact"])
        self.retire()
        self.assertEqual(run(self.db, "whoami", "--session", self.credential,
                             expect=2)["error"], "session-released")
        self.assertNotEqual(self.recover(expect=0)["contact"], first["contact"])

    def test_eject_and_claim_do_not_restore_old_identity(self):
        run(self.db, "eject", "--target", self.credential, "--confirm", expect=0)
        self.assertEqual(run(self.db, "claim", self.original, "--session", self.credential,
                             "--user-approved", expect=2)["error"], "session-released")
        new = self.recover(expect=0)
        self.assertNotEqual(new["contact"], self.original)
        run(self.db, "claim", self.original, "--session", "different-session-credential",
            "--user-approved", expect=0)
        run(self.db, "claim", self.original, "--session", "another-session-credential",
            "--user-approved", expect=0)
        fresh = self.recover("different-session-credential", expect=0)
        self.assertNotEqual(fresh["contact"], self.original)
        self.assertEqual(run(self.db, "whoami", "--session", "another-session-credential",
                             expect=0)["contact"], self.original)

    def test_distinct_credentials_remain_ambiguous(self):
        self.retire()
        self.recover(expect=0)
        enroll(self.db, "synthetic-reenroll-other-session", "other")
        self.assertEqual(self.recover("synthetic-reenroll", expect=2)["error"], "session-ambiguous")

    def test_claim_cannot_merge_away_reenrollment_audit(self):
        target = enroll(self.db, "synthetic-other-session", "target")["contact"]
        self.retire()
        new = self.recover(expect=0)
        refused = run(self.db, "claim", target, "--session", self.credential,
                      "--user-approved", expect=2)
        self.assertEqual(refused["error"], "current-contact-not-empty")
        self.assertEqual(run(self.db, "whoami", "--session", self.credential,
                             expect=0)["contact"], new["contact"])

    def test_concurrent_reenrollment_creates_only_one_contact(self):
        self.retire()
        env = clean_env()
        env.update(BUS_SERVER_INTERNAL="1", BUS_DB=self.db)
        command = [sys.executable, BUS, "whoami", "--session", self.credential,
                   "--reenroll", "--user-approved", "--name", "new-worker"]
        processes = [subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for _ in range(2)]
        outputs = [process.communicate(timeout=15) for process in processes]
        self.assertTrue(all(process.returncode == 0 for process in processes), outputs)
        self.assertEqual(len({json.loads(out)["contact"] for out, _ in outputs}), 1)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM contacts").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM claim_audit").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
