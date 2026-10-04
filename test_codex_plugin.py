"""All plugin tests use isolated CODEX_HOME/source/project directories."""
import json
import os
import shutil
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tomlkit

from agent_bus import codex_plugin as plugin
from agent_bus.cli import build_parser
from agent_bus.setup import cmd_setup, _setup_targets


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.native = plugin.codex_command()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home, self.source = self.base / 'codex', self.base / 'source'
        self.home.mkdir()
        self.project = self.base / 'project'
        self.project.mkdir()
        self.config = self.home / 'config.toml'
        self.config.write_text('# preserve\nmodel = "test-only"\n', encoding='utf-8')
        self.calls = []
        self.targets = _setup_targets('hook', 'project', cwd=str(self.project), home=str(self.base))
        for target, replacement in (
                ('agent_bus.codex_plugin.paths', dict(return_value=(self.home, self.source))),
                ('agent_bus.setup._setup_targets', dict(return_value=self.targets)),
                ('agent_bus.setup.shutil.which', dict(return_value='bus'))):
            handle = patch(target, **replacement)
            handle.start()
            self.addCleanup(handle.stop)

    def setup(self, *flags):
        return cmd_setup(build_parser().parse_args(['setup', *flags]))

    def fake(self, command, argv, codex_home):
        self.calls.append(argv)
        config = tomlkit.parse(self.config.read_text())
        if argv[:3] == ['plugin', 'marketplace', 'add']:
            config.setdefault('marketplaces', {})[plugin.MARKETPLACE] = {'source': {'source': 'local', 'path': str(self.source)}}
        elif argv[:2] == ['plugin', 'add']:
            config.setdefault('plugins', {})[plugin.PLUGIN_ID] = {'enabled': True}
            shutil.copytree(self.source / 'plugins' / plugin.PLUGIN,
                            self.home / 'plugins' / 'cache' / plugin.MARKETPLACE / plugin.PLUGIN / plugin.VERSION,
                            dirs_exist_ok=True)
        elif argv[:2] == ['plugin', 'remove']:
            config.get('plugins', {}).pop(plugin.PLUGIN_ID, None)
            cache = self.home / 'plugins' / 'cache' / plugin.MARKETPLACE / plugin.PLUGIN
            self.assertTrue(cache.resolve().is_relative_to(self.base.resolve()))
            if cache.exists():
                shutil.rmtree(cache)
        elif argv[:3] == ['plugin', 'marketplace', 'remove']:
            config.get('marketplaces', {}).pop(plugin.MARKETPLACE, None)
        self.config.write_text(tomlkit.dumps(config), encoding='utf-8')
        return b'{}'

    def test_install_migrate_upgrade_uninstall_trust_and_other_config(self):
        old = self.home / 'hooks.json'
        old.write_text(json.dumps({'hooks': {'PostToolUse': [{'hooks': [
            {'command': 'bus hook-context --event tool'}, {'command': 'keep-this'}]}]}}))
        with patch.object(plugin, '_preflight', return_value=['fake']), patch.object(plugin, '_run', side_effect=self.fake):
            first = self.setup('--hooks', '--codex')
            self.assertTrue(first['ok'], first)
            self.assertNotIn('bus hook-context', old.read_text())
            self.assertIn('keep-this', old.read_text())
            self.assertNotIn('trusted_hash', self.config.read_text())
            data = tomlkit.parse(self.config.read_text())
            data['hooks'] = {'state': {plugin.PLUGIN_ID + ':hooks/hooks.json:stop:0:0': {'trusted_hash': 'old'},
                                       'another-plugin:hook': {'trusted_hash': 'keep'}}}
            self.config.write_text(tomlkit.dumps(data), encoding='utf-8')
            self.assertTrue(self.setup('--hooks', '--codex')['ok'])
            self.assertIn('trusted_hash = "old"', self.config.read_text())
            plan = plugin.uninstall_plan()
            self.assertEqual(len(plan['trust_keys']), 1)
            out = plugin.uninstall(plan)
            self.assertTrue(out['ok'], out)
            data = tomlkit.parse(self.config.read_text())
            self.assertNotIn(plugin.PLUGIN_ID, data.get('plugins', {}))
            self.assertNotIn(plugin.MARKETPLACE, data.get('marketplaces', {}))
            self.assertEqual(list(data['hooks']['state']), ['another-plugin:hook'])
            self.assertIn('# preserve', self.config.read_text())
            self.assertIsNone(plugin.uninstall_plan())

    def test_preflight_and_scope_rejections_do_not_write(self):
        before = self.config.read_bytes()
        self.assertFalse(self.setup('--hooks', '--codex', '--scope', 'project')['ok'])
        self.assertFalse(self.setup('--hooks', '--claude')['ok'])
        with patch.object(plugin, '_preflight', side_effect=ValueError('missing')):
            self.assertFalse(self.setup('--hooks', '--codex')['ok'])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.source.exists())

    def test_noop_creates_no_backup_and_keeps_only_latest_owned_backup(self):
        with patch.object(plugin, '_preflight', return_value=['fake']), patch.object(plugin, '_run', side_effect=self.fake):
            first = self.setup('--hooks', '--codex')
            self.assertTrue(first['ok'], first)
            backup = Path(first['backup'])
            stale = backup.parent / ('1' * 32)
            shutil.copytree(backup, stale)
            os.utime(stale, (1, 1))
            unknown = backup.parent / ('2' * 32)
            unknown.mkdir()
            (unknown / 'user-notes.txt').write_text('preserve')
            before = self.config.read_bytes()
            self.calls.clear()
            again = self.setup('--hooks', '--codex')
            self.assertTrue(again['unchanged'], again)
            self.assertEqual(again['backup'], str(backup))
            self.assertEqual(again['removed_backups'], [str(stale)])
            self.assertEqual(self.calls, [])
            self.assertEqual(self.config.read_bytes(), before)
            self.assertTrue(unknown.exists())
            self.assertEqual(set(backup.parent.iterdir()), {backup, unknown})

    def test_changed_source_replaces_backup_only_after_success(self):
        with patch.object(plugin, '_preflight', return_value=['fake']), patch.object(plugin, '_run', side_effect=self.fake):
            first = self.setup('--hooks', '--codex')
            hooks = self.source / 'plugins' / plugin.PLUGIN / 'hooks' / 'hooks.json'
            hooks.write_text('{"hooks": {}}')
            changed = self.setup('--hooks', '--codex')
            self.assertTrue(changed['ok'], changed)
            self.assertNotEqual(first['backup'], changed['backup'])
            self.assertFalse(Path(first['backup']).exists())
            self.assertEqual(list(Path(changed['backup']).parent.iterdir()), [Path(changed['backup'])])
            restored = Path(changed['backup']) / 'source' / 'plugins' / plugin.PLUGIN / 'hooks' / 'hooks.json'
            self.assertEqual(json.loads(restored.read_text()), {'hooks': {}})

    def test_failed_upgrade_retains_previous_recovery_backup(self):
        with patch.object(plugin, '_preflight', return_value=['fake']), patch.object(plugin, '_run', side_effect=self.fake):
            first = self.setup('--hooks', '--codex')
        hooks = self.source / 'plugins' / plugin.PLUGIN / 'hooks' / 'hooks.json'
        hooks.write_text('{"hooks": {}}')
        def fail(command, argv, home):
            self.fake(command, argv, home)
            if argv[:2] == ['plugin', 'add']:
                raise ValueError('simulated upgrade failure')
        with patch.object(plugin, '_preflight', return_value=['fake']), patch.object(plugin, '_run', side_effect=fail):
            failed = self.setup('--hooks', '--codex')
        self.assertFalse(failed['ok'])
        self.assertTrue(Path(first['backup']).exists())
        self.assertTrue(Path(failed['backup']).exists())
        self.assertEqual(json.loads(hooks.read_text()), {'hooks': {}})

    def test_pruning_rejects_links_without_touching_external_target(self):
        base = self.home / 'agent-bus-setup-backups'
        base.mkdir()
        outside = self.base / 'outside'
        outside.mkdir()
        (outside / 'config.toml').write_text('keep')
        target = base / ('3' * 32)
        target.mkdir()
        (target / 'config.toml').write_text('keep')
        with patch.object(plugin, '_linked', side_effect=lambda path: Path(path) == target):
            with self.assertRaises(ValueError):
                plugin._prune_backups(self.home)
        self.assertTrue(target.exists())
        self.assertEqual((outside / 'config.toml').read_text(), 'keep')

    def test_missing_tomlkit_has_actionable_error_without_affecting_normal_setup(self):
        with patch.object(plugin, 'tomlkit', None):
            result = self.setup('--hooks', '--codex')
            self.assertFalse(result['ok'])
            self.assertIn('pip install tomlkit', result['detail'])
            ordinary = self.setup('--skill-path', str(self.base / 'skills'))
            self.assertTrue(ordinary['ok'])
        self.assertFalse(self.source.exists())

    def test_doctor_reports_missing_plugin_dependency_without_failing_bus(self):
        from agent_bus import transport
        from types import SimpleNamespace
        args = SimpleNamespace(url=None, db=str(self.base / 'doctor.db'), client_config_path='isolated')
        with patch('importlib.util.find_spec', return_value=None), patch.object(transport, '_out') as output:
            self.assertEqual(transport.cmd_doctor(args), 0)
        result = output.call_args.args[0]
        self.assertFalse(result['client']['codex_plugin_setup']['tomlkit_available'])
        self.assertIn('pip install tomlkit', result['client']['codex_plugin_setup']['hint'])

    def test_failed_install_restores_legacy_and_owned_config(self):
        old = self.home / 'hooks.json'
        original = '{"hooks":{"Stop":[{"hooks":[{"command":"bus hook-context --event stop"}]}]}}'
        old.write_text(original)
        def fail(command, argv, home):
            self.fake(command, argv, home)
            if argv[:2] == ['plugin', 'add']:
                raise ValueError('simulated plugin add failure')
        with patch.object(plugin, '_preflight', return_value=['fake']), patch.object(plugin, '_run', side_effect=fail):
            result = self.setup('--hooks', '--codex')
        self.assertFalse(result['ok'])
        self.assertEqual(old.read_text(), original)
        config = tomlkit.parse(self.config.read_text())
        self.assertNotIn(plugin.PLUGIN_ID, config.get('plugins', {}))
        self.assertNotIn(plugin.MARKETPLACE, config.get('marketplaces', {}))
        self.assertFalse(self.source.exists())
        self.assertTrue(Path(result['backup']).exists())

    @unittest.skipUnless(os.environ.get('BUS_TEST_REAL_CODEX_PLUGIN') == '1', 'opt-in isolated native CLI smoke test')
    def test_real_codex_install_remove_in_isolated_home(self):
        with patch.object(plugin, 'codex_command', return_value=self.native):
            result = self.setup('--hooks', '--codex')
        self.assertTrue(result['ok'], result)
        data = tomlkit.parse(self.config.read_text())
        self.assertIn(plugin.PLUGIN_ID, data['plugins'])
        self.assertNotIn('trusted_hash', self.config.read_text())
        with patch.object(plugin, 'codex_command', return_value=self.native):
            again = self.setup('--hooks', '--codex')
        self.assertTrue(again['ok'], again)
        self.assertTrue(again['unchanged'], again)
        plan = plugin.uninstall_plan()
        self.assertTrue(plan['remove_marketplace'], list(data))
        with patch.object(plugin, 'codex_command', return_value=self.native):
            out = plugin.uninstall(plan)
        self.assertTrue(out['ok'], out)
        self.assertIsNone(plugin.uninstall_plan())


if __name__ == '__main__':
    unittest.main()
