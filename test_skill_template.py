"""Exercise generated skill examples and references against the implementation."""
from pathlib import Path
import re
import shlex
import tempfile
import unittest

from agent_bus.cli import build_parser
from agent_bus.setup import cmd_setup
from agent_bus.skill import REFERENCE_MD, SKILL_MD
from test_bus import run


class SkillTemplateTests(unittest.TestCase):
    def test_setup_renders_complete_self_contained_skill_in_isolated_target(self):
        with tempfile.TemporaryDirectory() as directory:
            args = build_parser().parse_args(["setup", "--skill-path", directory])
            result = cmd_setup(args)
            root = Path(directory) / "agent-bus"
            self.assertTrue(result["ok"])
            self.assertEqual((root / "SKILL.md").read_text(encoding="utf-8"), SKILL_MD)
            for name, content in REFERENCE_MD.items():
                self.assertEqual((root / "references" / name).read_text(encoding="utf-8"), content)
            for name in re.findall(r"references/([\w-]+\.md)", SKILL_MD):
                self.assertTrue((root / "references" / name).is_file())

    def test_urgent_examples_actually_send_and_only_mention_target(self):
        examples = re.findall(r"^bus (?:send|post) .*--priority.*$", SKILL_MD, re.M)
        self.assertEqual(len(examples), 2)
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / "bus.db")
            run(db, "whoami", "--session", "template-sender", "--name", "sender")
            run(db, "whoami", "--session", "template-receiver", "--name", "receiver")
            run(db, "room", "create", "example", "--members", "u2", "--session", "template-sender")
            for example in examples:
                argv = [{"uN": "u2", "rN": "r1"}.get(token, token) for token in shlex.split(example)[1:]]
                result = run(db, *argv, "--session", "template-sender")
                self.assertTrue(result["urgent"], result)
                if argv[0] == "post":
                    self.assertEqual(result["mentions"], ["u2"])

    def test_documented_uninstall_preview_and_contact_switch_commands_parse(self):
        commands = re.findall(r"^bus setup --uninstall.*$", REFERENCE_MD["daemon-ops.md"], re.M)
        for command in commands:
            args = build_parser().parse_args(shlex.split(command)[1:])
            self.assertTrue(args.uninstall)
            self.assertIn(args.scope, ("project", "global"))
        self.assertTrue(any("--dry-run" in command for command in commands))
        for mode in ("status", "on", "off"):
            args = build_parser().parse_args(["contacts", "wake", mode])
            self.assertEqual(args.wake_mode, mode)


if __name__ == "__main__":
    unittest.main()
