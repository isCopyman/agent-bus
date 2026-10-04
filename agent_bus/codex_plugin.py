"""Owned Codex hooks plugin lifecycle. Never grants hook trust.

Only explicit setup calls mutate host configuration; tests use isolated roots.
TOML edits preserve unrelated keys/comments. Backups are kept for recovery.
"""
import copy
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

try:
    import tomlkit
except ImportError:
    tomlkit = None

from .codex_wake import codex_command
from . import VERSION
from .hooks import CLAUDE_HOOK
from .uninstall import _linked, _linked_parent, remove_hooks

MARKETPLACE = "agent-bus-local"
PLUGIN = "agent-bus-hooks"
PLUGIN_ID = PLUGIN + "@" + MARKETPLACE


def paths():
    home = Path(os.path.expanduser('~'))
    codex = Path(os.environ.get('CODEX_HOME') or home / '.codex').absolute()
    return codex, home / '.agent-bus' / 'codex-plugin'


def _read_config(path):
    if tomlkit is None:
        raise ValueError('plugin setup requires tomlkit; run python -m pip install tomlkit')
    return tomlkit.parse(path.read_text(encoding='utf-8')) if path.exists() else tomlkit.document()


def _safe(path):
    if _linked(path) or _linked_parent(path):
        raise ValueError('linked plugin/configuration path; leave unchanged: ' + str(path))


def _writable(path):
    _safe(path)
    existing = path
    while not existing.exists():
        existing = existing.parent
    if not os.access(existing, os.W_OK):
        raise ValueError('configuration/source path is not writable: ' + str(path))
    if path.is_file():
        with path.open('r+b'):
            pass  # Test access without changing contents.


def _write(path, text):
    _safe(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = stream.name
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _run(command, argv, codex_home):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('BUS_') and key not in ('CODEX_THREAD_ID', 'CODEX_SESSION_ID')}
    env['CODEX_HOME'] = str(codex_home)
    try:
        result = subprocess.run([*command, *argv], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                                timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('Codex plugin operation unavailable or timed out; inspect recovery backup') from exc
    if result.returncode:
        # No credentials/config contents in exceptions or command reprs.
        raise ValueError('Codex plugin command failed: ' + ' '.join(argv[:3]))
    return result.stdout


def _preflight(codex_home):
    command = codex_command()
    if not command:
        raise ValueError('native codex executable not found; nothing installed')
    for argv in (['plugin', 'add', '--help'], ['plugin', 'remove', '--help'],
                 ['plugin', 'marketplace', 'add', '--help'], ['plugin', 'marketplace', 'remove', '--help']):
        _run(command, argv, codex_home)
    return command


def _catalog(root):
    return root / '.agents' / 'plugins' / 'marketplace.json'


def _check_owned_root(root):
    _safe(root)
    catalog = _catalog(root)
    _safe(catalog)
    if root.exists() and any(root.iterdir()):
        if not catalog.is_file():
            raise ValueError('existing plugin source is not an owned marketplace')
        data = json.loads(catalog.read_text(encoding='utf-8'))
        if data.get('name') != MARKETPLACE or data.get('plugins') != [{
                'name': PLUGIN, 'source': {'source': 'local', 'path': './plugins/' + PLUGIN}}]:
            raise ValueError('marketplace contains unrelated sources; refusing to replace/remove it')


def _backup(path, directory, label):
    _safe(path)
    if not path.exists():
        return None
    target = directory / label
    if path.is_dir():
        # Refuse links anywhere in the owned tree rather than copy external data.
        for child in path.rglob('*'):
            _safe(child)
        shutil.copytree(path, target)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    return target


def _desired_files(root):
    plugin = root / 'plugins' / PLUGIN
    return {
        plugin / '.codex-plugin' / 'plugin.json': {
            'name': PLUGIN, 'version': VERSION, 'description': 'AgentBus hooks (skills remain shared)'},
        plugin / 'hooks' / 'hooks.json': {'hooks': {
            event: [{'hooks': [{'type': 'command', 'command': command_text,
                               'timeout': 2 if event in ('PostToolUse', 'UserPromptSubmit') else 15}]}]
            for event, command_text in CLAUDE_HOOK.items()}},
        _catalog(root): {'name': MARKETPLACE, 'plugins': [
            {'name': PLUGIN, 'source': {'source': 'local', 'path': './plugins/' + PLUGIN}}]},
    }


def _matches_files(files):
    for path, expected in files.items():
        _safe(path)
        if not path.is_file():
            return False
        try:
            if json.loads(path.read_text(encoding='utf-8')) != expected:
                return False
        except (ValueError, UnicodeError):
            return False
    return True


def _prune_backups(codex_home, keep=None):
    """Only validated direct UUID children of our backup root may be removed."""
    base = (codex_home / 'agent-bus-setup-backups').absolute()
    _safe(base)
    if not base.exists():
        return None, []
    if keep is not None:
        _safe(keep)
        if keep.resolve().parent != base.resolve() or not keep.is_dir():
            raise ValueError('latest backup is outside owned directory or missing')
    allowed = {'config.toml', 'source', 'cache', 'failed-source', 'failed-cache', 'removed-source'}
    candidates = []
    for path in base.iterdir():
        if not re.fullmatch('[0-9a-f]{32}', path.name) or not path.is_dir():
            continue
        _safe(path)
        if path.resolve().parent != base.resolve():
            raise ValueError('backup path escaped owned directory')
        children = list(path.iterdir())
        if not children or any(child.name not in allowed for child in children):
            continue  # Unknown/manual content is never removed.
        for child in path.rglob('*'):
            _safe(child)
            if not child.resolve().is_relative_to(base.resolve()):
                raise ValueError('backup content escaped owned directory')
        candidates.append(path)
    keep = keep or (max(candidates, key=lambda path: path.stat().st_mtime_ns) if candidates else None)
    removed = []
    for path in candidates:
        if path != keep:
            shutil.rmtree(path)
            removed.append(str(path))
    return str(keep) if keep else None, removed


def _restore_owned_config(config, previous):
    current = _read_config(config)
    for table, key in (('plugins', PLUGIN_ID), ('marketplaces', MARKETPLACE)):
        prior = previous.get(table, {})
        if key in prior:
            current.setdefault(table, tomlkit.table())[key] = copy.deepcopy(prior[key])
        elif key in current.get(table, {}):
            del current[table][key]
    _write(config, tomlkit.dumps(current))


def install(args):
    if args.scope not in (None, 'global'):
        return {'ok': False, 'error': 'codex-plugin-global-only',
                'detail': 'plugin installation is user-level; choose --scope global explicitly'}
    if args.claude:
        return {'ok': False, 'error': 'claude-hooks-not-installed',
                'detail': 'Claude uses its background recv; choose --codex for hooks'}
    codex_home, root = paths()
    config = codex_home / 'config.toml'
    backup = None
    previous = None
    old_hooks = []
    ready = False
    try:
        _writable(config)
        _writable(root)
        _check_owned_root(root)
        previous = _read_config(config)
        # Refuse collisions with a marketplace already registered from another root.
        registered = previous.get('marketplaces', {}).get(MARKETPLACE)
        if registered and str(root).replace('\\', '/') not in json.dumps(registered.unwrap()).replace('\\\\', '/'):
            raise ValueError('marketplace name already registered to another source')
        command = _preflight(codex_home)
        from .setup import _setup_targets
        candidates = {codex_home / 'hooks.json', Path(_setup_targets('hook', 'project')['codex'])}
        for path in candidates:
            _safe(path)
            if path.exists():
                raw = path.read_text(encoding='utf-8')
                updated, count = remove_hooks(json.loads(raw))
                if count:
                    old_hooks.append((path, raw, json.dumps(updated, ensure_ascii=False, indent=2) + '\n'))
        desired = _desired_files(root)
        cache = codex_home / 'plugins' / 'cache' / MARKETPLACE / PLUGIN
        plugin_root = root / 'plugins' / PLUGIN
        cached = {cache / VERSION / path.relative_to(plugin_root): content
                  for path, content in desired.items() if path.is_relative_to(plugin_root)}
        enabled = previous.get('plugins', {}).get(PLUGIN_ID, {}).get('enabled') is True
        if registered and enabled and not old_hooks and _matches_files(desired) and _matches_files(cached):
            kept, removed = _prune_backups(codex_home)
            return {'ok': True, 'scope': 'global', 'plugin': PLUGIN_ID, 'unchanged': True,
                    'backup': kept, 'removed_backups': removed, 'migrated_hooks': [],
                    'note': 'plugin configuration unchanged; no new backup or installation; trust unchanged'}
        backup = codex_home / 'agent-bus-setup-backups' / uuid.uuid4().hex
        _safe(backup)
        backup.mkdir(parents=True)
        _backup(config, backup, 'config.toml')
        source_backup = _backup(root, backup, 'source')
        cache_backup = _backup(cache, backup, 'cache')
        ready = True
        for path, content in desired.items():
            _write(path, json.dumps(content, indent=2) + '\n')
        _run(command, ['plugin', 'marketplace', 'add', str(root)], codex_home)
        _run(command, ['plugin', 'add', PLUGIN_ID], codex_home)
        for path, raw, updated in old_hooks:
            if path.read_text(encoding='utf-8') != raw:
                raise ValueError('legacy hook configuration changed; retry setup')
            legacy_backup = Path(str(path) + '.agent-bus-bak')
            _safe(legacy_backup)
            shutil.copy2(path, legacy_backup)  # Keep one latest legacy migration backup.
            _write(path, updated)
        # Cleanup failure must not roll back an otherwise successful install.
        ready = False
        kept, removed = _prune_backups(codex_home, backup)
        return {'ok': True, 'scope': 'global', 'plugin': PLUGIN_ID, 'backup': kept, 'removed_backups': removed,
                'migrated_hooks': [str(path) for path, _, _ in old_hooks],
                'note': 'review /hooks and trust once; installation does not grant trust; skills remain shared'}
    except (OSError, ValueError, TypeError) as exc:
        rollback_error = None
        if ready:
            try:
                _restore_owned_config(config, previous)
                for path, raw, updated in old_hooks:
                    if path.read_text(encoding='utf-8') == updated:
                        _write(path, raw)
                # Move failed candidates aside rather than destructively delete them.
                for path, saved, name in ((root, source_backup, 'failed-source'), (cache, cache_backup, 'failed-cache')):
                    if path.exists():
                        os.replace(path, backup / name)
                    if saved:
                        shutil.copytree(saved, path)
            except (OSError, ValueError, TypeError) as rollback:
                rollback_error = str(rollback)
        return {'ok': False, 'error': 'codex-plugin-setup-failed', 'detail': str(exc),
                'backup': str(backup) if backup else None, 'rollback_error': rollback_error}


def uninstall_plan():
    codex_home, root = paths()
    config = codex_home / 'config.toml'
    _safe(config)
    _check_owned_root(root)
    data = _read_config(config)
    trust = [key for key in data.get('hooks', {}).get('state', {}) if key.startswith(PLUGIN_ID + ':')]
    cache = codex_home / 'plugins' / 'cache' / MARKETPLACE / PLUGIN
    _safe(cache)
    present = PLUGIN_ID in data.get('plugins', {}) or cache.exists()
    marketplace = MARKETPLACE in data.get('marketplaces', {})
    others = [key for key in data.get('plugins', {}) if key != PLUGIN_ID and key.endswith('@' + MARKETPLACE)]
    if marketplace and others:
        raise ValueError('marketplace is shared by another plugin; refusing to remove it')
    if not (present or marketplace or trust or root.exists()):
        return None
    return {'action': 'remove-codex-plugin', 'plugin': PLUGIN_ID, 'marketplace': MARKETPLACE,
            'path': str(root), 'config': str(config), 'trust_keys': trust,
            'remove_plugin': present, 'remove_marketplace': marketplace}


def uninstall(plan):
    codex_home, root = paths()
    if plan != uninstall_plan():
        raise ValueError('plugin configuration changed after preview; retry uninstall')
    _writable(codex_home / 'config.toml')
    command = _preflight(codex_home)  # No files removed if unavailable.
    config = codex_home / 'config.toml'
    backup = codex_home / 'agent-bus-setup-backups' / uuid.uuid4().hex
    _safe(backup)
    backup.mkdir(parents=True)
    _backup(config, backup, 'config.toml')
    _backup(root, backup, 'source')
    _backup(codex_home / 'plugins' / 'cache' / MARKETPLACE / PLUGIN, backup, 'cache')
    try:
        if plan['remove_plugin']:
            _run(command, ['plugin', 'remove', PLUGIN_ID], codex_home)
        if plan['remove_marketplace']:
            _run(command, ['plugin', 'marketplace', 'remove', MARKETPLACE], codex_home)
        data = _read_config(config)
        state = data.get('hooks', {}).get('state', {})
        for key in list(state):
            if key.startswith(PLUGIN_ID + ':'):
                del state[key]
        if config.exists():
            _write(config, tomlkit.dumps(data))
        if root.exists():
            os.replace(root, backup / 'removed-source')
        kept, removed = _prune_backups(codex_home, backup)
        return {'ok': True, 'backup': kept, 'removed_backups': removed, 'plugin': PLUGIN_ID}
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': 'codex-plugin-uninstall-incomplete', 'detail': str(exc),
                'backup': str(backup), 'hint': 'retry is safe; prior config/source/cache are backed up'}
