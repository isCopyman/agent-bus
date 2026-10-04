"""Install the agent-bus skill and optional runtime hooks."""

import json
import os
import shutil

from .hooks import CLAUDE_HOOK


def _setup_targets(kind, scope, cwd=None, home=None):
    root = os.path.abspath(cwd or os.getcwd())
    user_home = os.path.abspath(home or os.path.expanduser("~"))
    if kind == "skill":
        base = root if scope == "project" else user_home
        return {
            "claude": os.path.join(base, ".claude", "skills", "agent-bus", "SKILL.md"),
            "codex": os.path.join(base, ".agents", "skills", "agent-bus", "SKILL.md"),
        }
    if kind == "hook":
        if scope == "project":
            return {
                "claude": os.path.join(root, ".claude", "settings.local.json"),
                "codex": os.path.join(root, ".codex", "hooks.json"),
            }
        return {
            "claude": os.path.join(user_home, ".claude", "settings.json"),
            "codex": os.path.join(user_home, ".codex", "hooks.json"),
        }
    raise ValueError(f"unknown setup target kind: {kind}")


def _custom_skill_targets(paths, cwd=None):
    root = os.path.abspath(cwd or os.getcwd())
    out = []
    seen = set()
    for supplied in paths:
        expanded = os.path.expandvars(os.path.expanduser(supplied))
        if not os.path.isabs(expanded):
            expanded = os.path.join(root, expanded)
        leaf = os.path.basename(os.path.normpath(expanded)).lower()
        if leaf == "skill.md":
            dest = os.path.abspath(expanded)
        elif leaf == "agent-bus":
            dest = os.path.abspath(os.path.join(expanded, "SKILL.md"))
        else:
            dest = os.path.abspath(os.path.join(expanded, "agent-bus", "SKILL.md"))
        key = os.path.normcase(dest)
        if key not in seen:
            seen.add(key)
            out.append(dest)
    return out


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(obj, stream, indent=2, ensure_ascii=False)
        stream.write("\n")


def _merge_hook(entries, command, *, timeout=15):
    entries = entries or []
    result = []
    found = False
    changed = False
    desired = {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}
    for entry in entries:
        owned = [hook for hook in entry.get("hooks", [])
                 if isinstance(hook, dict) and isinstance(hook.get("command"), str)
                 and (hook["command"] == command or hook["command"].startswith(command + " "))] if isinstance(entry, dict) else []
        if not owned:
            result.append(entry)
            continue
        others = [hook for hook in entry.get("hooks", []) if hook not in owned]
        if found:
            if others:
                result.append({**entry, "hooks": others})
            changed = True
            continue
        found = True
        commands = [hook.get("command") for hook in entry.get("hooks", [])
                    if isinstance(hook, dict)] if isinstance(entry, dict) else []
        if commands == [command]:
            updated = {**entry, "hooks": [{**entry["hooks"][0], "timeout": timeout}]}
            result.append(updated)
            changed = changed or updated != entry
        else:
            result.append({**entry, **desired})
            if others:
                result.append({**entry, "hooks": others})
            changed = True
    if not found:
        result.append(desired)
        changed = True
    return result, changed


def cmd_setup_hooks(args):
    scope = args.scope or "project"
    if args.skill_path:
        return {"ok": False, "error": "skill-path-with-hooks",
                "detail": "--skill-path only applies when installing SKILL.md"}
    runner = shutil.which("bus")
    if not runner:
        return {"ok": False, "error": "hook-runner-not-found",
                "detail": "'bus' is not visible on PATH for this runtime/user",
                "hint": "install agent-bus in the hook runtime, then rerun setup --hooks"}
    selected = [name for name in ("claude", "codex") if getattr(args, name)] \
        or ["claude", "codex"]
    targets = _setup_targets("hook", scope)
    results = {}
    for vendor in selected:
        path = targets[vendor]
        config = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as stream:
                config = json.load(stream)
        hooks = config.setdefault("hooks", {})
        changed = False
        for event, command in CLAUDE_HOOK.items():
            hooks[event], event_changed = _merge_hook(
                hooks.get(event), command, timeout=2 if event in ("PostToolUse", "UserPromptSubmit") else 15)
            changed = changed or event_changed
        _write_json(path, config)
        result = {"path": path, "added": changed}
        if vendor == "codex":
            result["note"] = "review and trust new or changed hooks via /hooks inside Codex; installation does not grant trust"
        results[vendor] = result
    return {"ok": True, "scope": scope, "hooks": results, "runner": runner,
            "note": "hooks resolve contacts from the current session; no room is hard-coded"}


def cmd_setup(args):
    from .skill import REFERENCE_MD, SKILL_MD

    if getattr(args, "uninstall", False):
        from .uninstall import cmd_uninstall
        return cmd_uninstall(args)
    if getattr(args, "dry_run", False):
        return {"ok": False, "error": "dry-run-requires-uninstall"}
    if args.hooks:
        return cmd_setup_hooks(args)
    scope = args.scope or "global"
    if args.skill_path and (args.claude or args.codex):
        return {"ok": False, "error": "vendor-with-custom-skill-path",
                "detail": "--skill-path names the target; do not combine it with vendor flags"}
    targets = _setup_targets("skill", scope)
    if args.skill_path:
        paths = _custom_skill_targets(args.skill_path)
        source = "custom"
    else:
        selected = [name for name in ("claude", "codex") if getattr(args, name)] \
            or list(targets)
        paths = [targets[name] for name in selected]
        source = "vendor-defaults"
    written = []
    for path in paths:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(SKILL_MD)
        written.append(path)
        reference_dir = os.path.join(os.path.dirname(path), "references")
        os.makedirs(reference_dir, exist_ok=True)
        for name, content in REFERENCE_MD.items():
            ref_path = os.path.join(reference_dir, name)
            with open(ref_path, "w", encoding="utf-8") as stream:
                stream.write(content)
            written.append(ref_path)
    note = "sessions started after this will see the agent-bus skill"
    if source == "custom":
        note = "custom skill source written; run skillshare sync if this is a SkillShare source"
    return {"ok": True, "scope": scope, "source": source, "installed": written,
            "note": note}


__all__ = ["_setup_targets", "cmd_setup", "cmd_setup_hooks"]
