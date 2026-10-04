"""Uninstall never operates outside isolated project/home fixtures."""
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_bus import setup
from agent_bus.cli import build_parser
from agent_bus.skill import SKILL_MD, REFERENCE_MD


class UninstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.original_targets = setup._setup_targets
        self.patch = patch.object(setup, "_setup_targets", side_effect=lambda kind, scope:
                                 self.original_targets(kind, scope, cwd=str(self.root / "project"),
                                                       home=str(self.root / "home")))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        plugin_paths = patch('agent_bus.codex_plugin.paths', return_value=(self.root / 'home' / '.codex', self.root / 'home' / '.agent-bus' / 'codex-plugin'))
        plugin_paths.start()
        self.addCleanup(plugin_paths.stop)

    def hook_path(self, scope="global", vendor="codex"):
        return Path(setup._setup_targets("hook", scope)[vendor])

    def skill_path(self, scope="global", vendor="codex"):
        return Path(setup._setup_targets("skill", scope)[vendor])

    def put(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_setup(self, *flags):
        return setup.cmd_setup(build_parser().parse_args(["setup", *flags]))

    def install_fixture(self, scope="global"):
        config = {"unrelated": "preserve", "hooks": {
            "PostToolUse": [{"matcher": "Bash", "other_metadata": True, "hooks": [
                {"type": "command", "command": "bus hook-context --event tool"},
                {"type": "command", "command": "keep-my-hook"}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": "bus hook-context --event session-start"}]}],
            "Other": [{"hooks": [{"type": "command", "command": "bus hook-context-other"}]}]}}
        self.put(self.hook_path(scope), json.dumps(config))
        self.put(self.skill_path(scope), SKILL_MD)
        for name, body in REFERENCE_MD.items():
            self.put(self.skill_path(scope).parent / "references" / name, body)
        return config

    def test_preview_then_recoverable_remove_mixed_hooks_and_skill(self):
        original = self.install_fixture()
        before = {str(path): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        preview = self.run_setup("--uninstall", "--codex", "--scope", "global", "--dry-run")
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["planned"])
        self.assertEqual(before, {str(path): path.read_bytes() for path in self.root.rglob("*") if path.is_file()})
        result = self.run_setup("--uninstall", "--codex", "--scope", "global")
        self.assertTrue(result["ok"], result)
        updated = json.loads(self.hook_path().read_text())
        self.assertEqual(updated["unrelated"], "preserve")
        self.assertNotIn("SessionStart", updated["hooks"])
        entry = updated["hooks"]["PostToolUse"][0]
        self.assertEqual(entry["matcher"], "Bash")
        self.assertEqual(entry["hooks"], [{"type": "command", "command": "keep-my-hook"}])
        self.assertEqual(updated["hooks"]["Other"], original["hooks"]["Other"])
        self.assertFalse(self.skill_path().parent.exists())
        self.assertTrue(all(Path(item["backup"]).exists() for item in result["backups"]))
        skill_backups = [Path(item["backup"]) for item in result["backups"] if item["source"].endswith("SKILL.md")]
        self.assertTrue(all(self.skill_path().parent.parent not in path.parents for path in skill_backups))
        hook_backup = next(item["backup"] for item in result["backups"] if item["source"] == str(self.hook_path()))
        self.assertEqual(json.loads(Path(hook_backup).read_text()), original)
        again = self.run_setup("--uninstall", "--codex", "--scope", "global")
        self.assertTrue(again["ok"])
        self.assertEqual(again["planned"], [])
        self.assertEqual(again["backups"], [])

    def test_project_hooks_only_preserves_skill_and_global_config(self):
        self.install_fixture("project")
        self.install_fixture("global")
        original = self.hook_path("global").read_bytes()
        result = self.run_setup("--uninstall", "--hooks", "--codex", "--scope", "project")
        self.assertTrue(result["ok"])
        self.assertTrue(self.skill_path("project").exists())
        self.assertEqual(self.hook_path("global").read_bytes(), original)

    def test_unknown_skill_and_custom_files_are_preserved(self):
        self.install_fixture()
        extra = self.skill_path().parent / "my-notes.md"
        self.put(extra, "user notes")
        self.run_setup("--uninstall", "--codex", "--scope", "global")
        self.assertEqual(extra.read_text(), "user notes")
        self.put(self.skill_path(), "name: another-skill\n# not ours")
        result = self.run_setup("--uninstall", "--codex", "--scope", "global")
        self.assertEqual(result["removed"], [])
        self.assertTrue(result["skipped"])

    def test_skill_link_moves_only_link_and_preserves_target(self):
        target = self.root / "shared-source" / "agent-bus"
        self.put(target / "SKILL.md", SKILL_MD)
        link = self.skill_path().parent
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("directory symlink creation unavailable")
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
            if result.returncode:
                self.skipTest("directory symlink/junction creation unavailable")
        result = self.run_setup("--uninstall", "--codex", "--scope", "global")
        self.assertTrue(result["ok"], result)
        self.assertFalse(os.path.lexists(link))
        self.assertEqual((target / "SKILL.md").read_text(encoding="utf-8"), SKILL_MD)
        from agent_bus.uninstall import _linked
        self.assertTrue(_linked(result["backups"][0]["backup"]))

    def test_invalid_json_aborts_before_any_removal(self):
        self.install_fixture()
        self.put(self.hook_path(), "not-json")
        result = self.run_setup("--uninstall", "--codex", "--scope", "global")
        self.assertFalse(result["ok"])
        self.assertTrue(self.skill_path().exists())
        self.assertFalse(list(self.root.rglob(".agent-bus-uninstall-backups")))

    def test_missing_installation_is_idempotent_and_dry_run_requires_uninstall(self):
        self.assertEqual(self.run_setup("--uninstall", "--codex")["planned"], [])
        self.assertEqual(self.run_setup("--dry-run")["error"], "dry-run-requires-uninstall")


if __name__ == "__main__":
    unittest.main()
