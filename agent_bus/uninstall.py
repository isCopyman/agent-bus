"""Conservative, previewable removal of setup-owned hooks and skill files."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid


def _linked(path):
    if not os.path.lexists(path):
        return False
    return os.path.islink(path) or bool(getattr(os.lstat(path), "st_file_attributes", 0) & 0x400)


def _linked_parent(path):
    return any(_linked(parent) for parent in Path(os.path.abspath(path)).parents)


def _owned_hook(hook):
    command = hook.get("command") if isinstance(hook, dict) else None
    return isinstance(command, str) and re.match(r"^bus hook-context(?:\s|$)", command) is not None


def remove_hooks(config):
    """Keep unrelated hooks, entry metadata, events, and root settings intact."""
    events = config.get("hooks", {})
    if not isinstance(events, dict):
        raise ValueError("hooks must be an object")
    result, removed = {}, 0
    for event, entries in events.items():
        if not isinstance(entries, list):
            result[event] = entries
            continue
        kept = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                kept.append(entry)
                continue
            hooks = [hook for hook in entry["hooks"] if not _owned_hook(hook)]
            removed += len(entry["hooks"]) - len(hooks)
            if hooks or len(hooks) == len(entry["hooks"]):
                kept.append({**entry, "hooks": hooks})
        if kept or not entries:
            result[event] = kept
    return {**config, "hooks": result}, removed


def _fingerprint(path):
    with open(path, "rb") as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def _write_atomic(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(path),
                                         prefix=".bus-uninstall-", delete=False) as stream:
            temporary = stream.name
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def cmd_uninstall(args):
    from .setup import _setup_targets, _custom_skill_targets
    from .skill import REFERENCE_MD
    scope = args.scope or "global"
    selected = [name for name in ("claude", "codex") if getattr(args, name)] or ["claude", "codex"]
    if args.skill_path and (args.hooks or args.claude or args.codex):
        return {"ok": False, "error": "conflicting-uninstall-targets"}
    planned, skipped, cleanup = [], [], set()
    plugin_plan = None
    try:
        if scope == 'global' and 'codex' in selected and not args.skill_path:
            from .codex_plugin import uninstall_plan
            plugin_plan = uninstall_plan()
        # With --hooks remove hooks only; without it remove selected skills AND hooks.
        if not args.skill_path:
            targets = _setup_targets("hook", scope)
            hook_paths = [targets[vendor] for vendor in selected]
            if scope == 'global' and 'codex' in selected:
                hook_paths.append(_setup_targets('hook', 'project')['codex'])
            for path in dict.fromkeys(hook_paths):
                if not os.path.exists(path):
                    continue
                if _linked(path) or _linked_parent(path):
                    skipped.append({"path": path, "reason": "linked hook configuration; target preserved"})
                    continue
                with open(path, "rb") as stream:
                    raw = stream.read()
                config = json.loads(raw)
                if not isinstance(config, dict):
                    raise ValueError("hook configuration must be an object")
                updated, count = remove_hooks(config)
                if count:
                    planned.append({"action": "edit-hooks", "path": path, "count": count,
                                    "expected": hashlib.sha256(raw).hexdigest(), "updated": updated})
        if not args.hooks:
            targets = _setup_targets("skill", scope)
            paths = _custom_skill_targets(args.skill_path) if args.skill_path else [targets[name] for name in selected]
            for path in paths:
                root = os.path.abspath(os.path.dirname(path))
                if not os.path.lexists(root):
                    continue
                if os.path.basename(root).casefold() != "agent-bus" or _linked_parent(root):
                    skipped.append({"path": root, "reason": "unsafe or shared parent; preserved"})
                    continue
                if not os.path.isfile(path):
                    skipped.append({"path": root, "reason": "no recognizable installed skill"})
                    continue
                with open(path, encoding="utf-8") as stream:
                    source = stream.read()
                if not re.search(r"(?m)^name:\s*agent-bus\s*$", source) or "# agent-bus protocol" not in source:
                    skipped.append({"path": root, "reason": "not an agent-bus setup skill; preserved"})
                    continue
                if _linked(root):
                    planned.append({"action": "move-skill-link", "path": root})
                    continue
                # No recursive delete: unknown/custom files remain in the directory.
                for leaf in ("SKILL.md", *("references/" + name for name in REFERENCE_MD)):
                    target = os.path.abspath(os.path.join(root, leaf))
                    if os.path.commonpath([root, target]) != root or _linked_parent(target):
                        skipped.append({"path": target, "reason": "linked or unsafe reference; preserved"})
                        continue
                    if os.path.isfile(target) or os.path.islink(target):
                        planned.append({"action": "move-skill-file", "path": target,
                                        "expected": None if _linked(target) else _fingerprint(target),
                                        "root": root})
                cleanup.update((os.path.join(root, "references"), root))
    except (OSError, ValueError, TypeError) as exc:
        return {"ok": False, "error": "uninstall-plan-failed", "detail": str(exc)}
    public = [{key: action[key] for key in ("action", "path", "count") if key in action} for action in planned]
    if plugin_plan:
        public.insert(0, plugin_plan)
    out = {"ok": True, "scope": scope, "dry_run": bool(args.dry_run), "planned": public,
           "skipped": skipped, "removed": [], "updated": [], "backups": []}
    if args.dry_run:
        return out
    run_id = uuid.uuid4().hex
    try:
        # Preflight all fingerprints before any mutation.
        for action in planned:
            if action.get("expected") and _fingerprint(action["path"]) != action["expected"]:
                raise ValueError("target changed after preview; retry uninstall")
        if plugin_plan:
            from .codex_plugin import uninstall
            result = uninstall(plugin_plan)
            out['plugin'] = result
            if not result['ok']:
                out.update(ok=False, error='uninstall-incomplete')
                return out
        for action in planned:
            path = action["path"]
            base = os.path.dirname(action.get("root", path))
            # Keep archived SKILL.md files outside the scanned skills directory.
            backup_base = os.path.dirname(base) if action["action"].startswith("move-skill") else base
            backup_root = os.path.join(backup_base, ".agent-bus-uninstall-backups", run_id)
            relative = os.path.relpath(path, base)
            backup = os.path.abspath(os.path.join(backup_root, relative))
            if os.path.commonpath([os.path.abspath(backup_root), backup]) != os.path.abspath(backup_root):
                raise ValueError("unsafe backup destination")
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            if action["action"] == "edit-hooks":
                shutil.copy2(path, backup)
                _write_atomic(path, action["updated"])
                out["updated"].append(path)
            else:
                os.replace(path, backup)  # Move the link itself, never its external target.
                out["removed"].append(path)
            out["backups"].append({"source": path, "backup": backup})
        for directory in sorted(cleanup, key=len, reverse=True):
            if not _linked(directory):
                try:
                    os.rmdir(directory)  # Only empty, explicitly named owned directories.
                except OSError:
                    pass
    except (OSError, ValueError) as exc:
        out.update(ok=False, error="uninstall-incomplete", detail=str(exc))
    out["note"] = "removed content is recoverable from backups; unrelated files and shared link targets are preserved"
    return out
