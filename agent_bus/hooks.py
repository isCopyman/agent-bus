"""SessionStart and Stop hook context for contacts."""

import json
import sys

from .identity import _refresh_metadata, binding_matches, session_arg
from .metadata import session_title
from .inbox import _owed_rows


CLAUDE_HOOK = {
    "SessionStart": "bus hook-context --event session-start",
    "Stop": "bus hook-context --event stop",
    "PostToolUse": "bus hook-context --event tool",
    "UserPromptSubmit": "bus hook-context --event prompt",
}


def quiet_hook_payload(payload):
    """Unsupported Grok input and subagent events must not act as a parent contact."""
    if not isinstance(payload, dict):
        return True
    if "sessionId" in payload or "hookEventName" in payload:
        return True  # Grok inherits Claude's config; camelCase is intentionally unsupported.
    event = payload.get("hook_event_name", "")
    if event in ("SubagentStart", "SubagentStop", "subagent_start", "subagent_stop"):
        return True
    return any(payload.get(key) for key in ("agent_id", "agentId", "subagent_id", "subagentId"))


def cmd_hook_context(conn, args):
    payload = {}
    try:
        raw = "" if sys.stdin.isatty() else sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
    except (json.JSONDecodeError, OSError):
        payload = {}
    if quiet_hook_payload(payload):
        return 0
    supplied = payload.get("session_id") or session_arg(args)
    matches = binding_matches(conn, supplied, active_only=True) if supplied else []
    actor = matches[0] if len(matches) == 1 else None
    if actor is not None:
        discovered = getattr(args, "client_session_title", None)
        if not discovered and payload.get("transcript_path"):
            discovered = session_title(
                getattr(args, "client_harness", None), supplied, payload.get("transcript_path"))
        if discovered:
            args.client_session_title = discovered
            actor = _refresh_metadata(conn, actor, args)
            conn.commit()
    if args.event == "session-start":
        if actor is None:
            return 0
        pending = conn.execute(
            "SELECT COUNT(*) FROM inbox_items WHERE to_contact=? AND acked_at IS NULL "
            "AND abandoned_at IS NULL", (actor["contact_id"],)).fetchone()[0]
        debts = _owed_rows(conn, actor["contact_id"])
        rooms = conn.execute(
            "SELECT r.id,r.name,m.last_read_post_id,(SELECT COUNT(*) FROM room_posts p "
            "WHERE p.room_id=r.id AND p.id>m.last_read_post_id) unread "
            "FROM room_members m JOIN rooms r ON r.id=m.room_id "
            "WHERE m.contact_id=? AND m.left_at IS NULL ORDER BY r.id",
            (actor["contact_id"],)).fetchall()
        print(f"[agent-bus] You are u{actor['contact_id']} ({actor['display_name']}).")
        print(f"inbox facts: pending-or-leased={pending}, reply-debts={len(debts)}")
        if rooms:
            print("rooms: " + ", ".join(f"r{row['id']}:{row['name']} unread={row['unread']}"
                                         for row in rooms))
        print("next: run `bus owed`, drain `bus recv --all`, then re-arm `bus recv --wait --all`.")
        return 0
    if actor is None:
        return 0
    debts = _owed_rows(conn, actor["contact_id"])
    if not debts:
        return 0
    if payload.get("stop_hook_active"):
        sys.stderr.write(f"[agent-bus] u{actor['contact_id']} still owes {len(debts)} replies; "
                         "already nudged once, allowing stop.\n")
        return 0
    def debt_label(row):
        if row["kind"] == "mention":
            return (f"room r{row['room_id']} post {row['post_id']} "
                    f"from u{row['from_contact']}")
        return f"item {row['id']} from u{row['from_contact']}"

    summary = "; ".join(debt_label(row) for row in debts)
    sys.stderr.write(f"[agent-bus] You owe {len(debts)} replies ({summary}). "
                     "Reply to each structured request before stopping.\n")
    return 2
