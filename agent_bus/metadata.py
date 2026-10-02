"""Best-effort client-side session metadata discovery."""

import json
import os
import platform
from pathlib import Path


def machine_name():
    return platform.node() or None


def _jsonl(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    value = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(value, dict):
                    yield value
    except OSError:
        return


def _codex_title(session_id):
    root = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    path = os.path.join(root, "session_index.jsonl")
    found = None
    for item in _jsonl(path):
        item_id = item.get("id") or item.get("session_id") or item.get("thread_id")
        if str(item_id or "") != session_id:
            continue
        title = item.get("title") or item.get("name") or item.get("thread_name")
        if isinstance(title, str) and title.strip():
            found = title.strip()
    return found


def _claude_title_from_transcript(path):
    found = None
    for item in _jsonl(path):
        event_type = str(item.get("type") or item.get("event") or "").casefold()
        if event_type not in ("custom-title", "ai-title", "custom_title", "ai_title"):
            continue
        title = (item.get("title") or item.get("customTitle")
                 or item.get("custom_title") or item.get("name"))
        if isinstance(title, str) and title.strip():
            found = title.strip()
    return found


def _claude_title(session_id, transcript_path=None):
    if transcript_path and os.path.isfile(transcript_path):
        title = _claude_title_from_transcript(transcript_path)
        if title:
            return title
    root = Path(os.path.expanduser("~")) / ".claude" / "projects"
    if not root.is_dir():
        return None
    # The filename is exact; do not heuristically choose a similar session.
    for path in root.glob(f"*/{session_id}.jsonl"):
        title = _claude_title_from_transcript(str(path))
        if title:
            return title
    return None


def session_title(harness, session_id, transcript_path=None):
    """Return a title when the owning client can prove an exact session match."""
    if not session_id:
        return None
    try:
        if harness == "codex":
            return _codex_title(session_id)
        if harness == "claude":
            return _claude_title(session_id, transcript_path)
    except (OSError, ValueError):
        return None
    return None


__all__ = ["machine_name", "session_title"]
