"""Runtime identity selection must not silently bind a parent harness."""
import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

from agent_bus.cli import _runtime_identity, main


class RuntimeIdentityTests(unittest.TestCase):
    def resolve(self, env, explicit=None):
        with patch.dict(os.environ, env, clear=True):
            return _runtime_identity(explicit)

    def test_codex_thread_over_inherited_claude(self):
        self.assertEqual(self.resolve({"CLAUDE_CODE_SESSION_ID": "parent",
                                      "CODEX_THREAD_ID": "child"}), ("child", "codex"))

    def test_thread_only_and_thread_over_legacy(self):
        self.assertEqual(self.resolve({"CODEX_THREAD_ID": "current"}), ("current", "codex"))
        self.assertEqual(self.resolve({"CODEX_THREAD_ID": "current",
                                      "CODEX_SESSION_ID": "old"}), ("current", "codex"))

    def test_explicit_overrides(self):
        env = {"CLAUDE_CODE_SESSION_ID": "claude", "CODEX_THREAD_ID": "codex",
               "BUS_SESSION": "claude"}
        self.assertEqual(self.resolve(env), ("claude", "claude"))
        self.assertEqual(self.resolve(env, "codex"), ("codex", "codex"))
        self.assertEqual(self.resolve(env, "other"), ("other", "agent"))

    def test_ambiguous_nesting_is_rejected_without_credentials(self):
        env = {"CLAUDE_CODE_SESSION_ID": "private-parent",
               "CODEX_SESSION_ID": "private-child"}
        with self.assertRaises(ValueError):
            self.resolve(env)
        output = io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["bus", "whoami"]), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as error:
            main()
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(json.loads(output.getvalue())["error"], "session-conflict")
        self.assertNotIn("private-", output.getvalue())

    def test_single_family_and_empty(self):
        self.assertEqual(self.resolve({}), (None, "agent"))
        self.assertEqual(self.resolve({"GROK_SESSION_ID": "grok"}), ("grok", "grok"))


if __name__ == "__main__":
    unittest.main()
