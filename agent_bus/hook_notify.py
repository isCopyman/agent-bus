"""Best-effort activity hints: read-only bus peek, local debounce, no delivery."""
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time

from . import PROTOCOL_VERSION
from .hooks import quiet_hook_payload

EVENTS = {"tool": "PostToolUse", "prompt": "UserPromptSubmit"}
HOOK_BUDGET = 1.5
THROTTLE_SECONDS = 5.0
MAX_PAYLOAD = 65536


def peek(conn, request, *, waiting=()):
    """Called in the daemon with a read-only connection; never returns message bodies."""
    supplied = request.get("session")
    if not isinstance(supplied, str) or not 6 <= len(supplied) <= 1024:
        return {"ok": True, "protocol": PROTOCOL_VERSION, "bound": False}
    actor = conn.execute(
        "SELECT b.id,b.contact_id,b.bound_at FROM contact_bindings b "
        "JOIN contacts c ON c.id=b.contact_id WHERE b.credential=? "
        "AND b.released_at IS NULL AND c.retired_at IS NULL", (supplied,)).fetchone()
    if actor is None:
        return {"ok": True, "protocol": PROTOCOL_VERSION, "bound": False}
    binding = f"{actor['contact_id']}:{actor['id']}:{actor['bound_at']}"
    after = request.get("after", 0) if request.get("binding") == binding else 0
    if type(after) is not int or not 0 <= after < 2**63:
        after = 0
    out = {"ok": True, "protocol": PROTOCOL_VERSION, "bound": True,
           "binding": binding, "after": after, "count": 0, "samples": []}
    if actor["contact_id"] in waiting or request.get('activity_only'):
        return out
    predicate = ("to_contact=? AND id>? AND kind IN ('dm','mention') "
                 "AND acked_at IS NULL AND abandoned_at IS NULL "
                 "AND (lease_until IS NULL OR lease_until<=?) "
                 "AND NOT EXISTS (SELECT 1 FROM urgent_deliveries d "
                 "WHERE d.item_id=inbox_items.id AND d.outcome='ok')")
    params = (actor["contact_id"], after, time.time())
    row = conn.execute("SELECT COUNT(*) AS n,MAX(id) AS newest FROM inbox_items WHERE " + predicate, params).fetchone()
    out.update(count=row["n"], after=row["newest"] or after)
    if row["n"]:
        out["samples"] = [dict(item) for item in conn.execute(
            "SELECT kind,from_contact,room_id FROM inbox_items WHERE " + predicate
            + " ORDER BY id DESC LIMIT 3", params)]
    return out


def _bus_tool(payload):
    if payload.get("tool_name") in ("write_stdin", "wait", "functions.wait"):
        return True
    value = payload.get("tool_input") or {}
    command = (value.get("command") or value.get("cmd") or value.get("code") or "") if isinstance(value, dict) else ""
    if not isinstance(command, str):
        return False
    # Conservative detection includes absolute launchers and compound commands.
    return bool(re.search(r"(?i)(?:^|[\s;&|('\\\"])(?:[^\s;'\"]*[\\/])?bus(?:\.exe|\.py)?(?=[\s)'\";]|$)", command)
                or re.search(r"(?i)\bpython(?:\d+(?:\.\d+)*)?(?:\.exe)?\s+-m\s+agent_bus(?:\.cli)?\b", command))


@contextlib.contextmanager
def _locked(path):
    """Nonblocking process-wide lock shared by project/global and both hook events."""
    stream = open(path, "a+b")
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = True
        yield
    finally:
        if acquired:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)
        stream.close()


def _save(path, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(path),
                                         prefix=".hook-", delete=False) as stream:
            temporary = stream.name
            json.dump(value, stream)
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _read_payload():
    if sys.stdin.isatty():
        return None
    # Use raw OS reads in the deadline worker: no Python buffered-stdin lock is
    # held during interpreter shutdown if a broken hook caller never closes stdin.
    chunks, length = [], 0
    while length <= MAX_PAYLOAD:
        data = os.read(sys.stdin.fileno(), min(8192, MAX_PAYLOAD + 1 - length))
        if not data:
            payload = json.loads(b"".join(chunks))
            return payload if isinstance(payload, dict) else None
        chunks.append(data)
        length += len(data)
    return None


def inbox_summary(result):
    if type(result.get("count")) is not int or result["count"] <= 0:
        return None
    labels = []
    for sample in (result.get("samples") or [])[:3]:
        kind = sample.get("kind")
        author, room = sample.get("from_contact"), sample.get("room_id")
        if kind == "dm":
            labels.append("DM from " + (f"u{author}" if type(author) is int and author > 0 else "system"))
        elif kind == "mention" and type(room) is int and room > 0:
            labels.append(f"@mention in r{room}")
    summary = "; ".join(dict.fromkeys(labels))
    return f"[agent-bus] {result['count']} unread inbox items" + (f" ({summary})" if summary else "")


def _message(result):
    summary = inbox_summary(result)
    return (summary + ". Receive them with the agent-bus skill when you reach a convenient point."
            if summary else None)


def _notify(args, payload, deadline):
    from . import transport
    if quiet_hook_payload(payload) or args.event not in EVENTS:
        return None
    if payload.get("hook_event_name") not in (None, EVENTS[args.event]):
        return None
    activity_only = args.event == "tool" and _bus_tool(payload)
    supplied = payload.get("session_id") or getattr(args, "session", None)
    if not isinstance(supplied, str) or not 6 <= len(supplied) <= 1024:
        return None
    config, _ = transport.load_client_config()
    url = (getattr(args, "url", None) or os.environ.get("BUS_URL") or config.get("url")
           or transport.default_client_url()).rstrip("/")
    ca = getattr(args, "ca", None) or os.environ.get("BUS_CA") or config.get("ca")
    token = transport._token_from_env_or_file(config.get("token_file"))
    if not token:
        return None
    key = hashlib.sha256((url + "\0" + supplied).encode()).hexdigest()
    directory = os.path.expanduser(os.environ.get("BUS_HOOK_STATE_DIR", "~/.agent-bus/hook-state"))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    path = os.path.join(directory, key + ".json")
    with _locked(os.path.join(directory, key + ".lock")):
        try:
            with open(path, encoding="utf-8") as stream:
                state = json.load(stream)
            if not isinstance(state, dict):
                state = {}
        except (FileNotFoundError, ValueError):
            state = {}
        now = time.time()
        checked = state.get("checked_at")
        throttled = isinstance(checked, (int, float)) and 0 <= now - checked < THROTTLE_SECONDS
        if not throttled and not activity_only:
            state["checked_at"] = now
        _save(path, state)  # Failures are throttled too; no message watermark advances.
        request = {"client_protocol": PROTOCOL_VERSION, "session": supplied,
                   "after": state.get("after", 0), "binding": state.get("binding"),
                   "urgent_only": throttled, "activity_only": activity_only}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        with transport._http_call(url, "/v1/hooks/peek", token, json.dumps(request).encode(),
                                  ca=ca, timeout=min(1.0, remaining)) as response:
            result = json.loads(response.read(8192))
        if (not isinstance(result, dict) or not result.get("ok")
                or result.get("protocol") != PROTOCOL_VERSION or time.monotonic() >= deadline):
            return None
        if activity_only:
            return None  # Activity selects channel, never emits or consumes a hint.
        if not result.get("bound"):
            _save(path, {"checked_at": now})
            return None
        # Scheduled reminders share the daemon's bounded staircase. The immediate
        # new-ID watermark remains independent; combine simultaneous hints once.
        message = result.get("urgent_context") or (None if throttled else _message(result.get("reminder") or result))
        if not throttled and not result.get("urgent_context"):
            state.update(binding=result.get("binding"), after=result.get("after", 0))
        _save(path, state)
        if message:
            return {"hookSpecificOutput": {"hookEventName": EVENTS[args.event],
                                            "additionalContext": message}}
    return None


def run_notify_hook(args):
    """Bound the entire hook, including DNS/response streaming, without blocking shutdown."""
    if os.environ.get("BUS_HOOK_ACTIVE") or os.environ.get("BUS_REMOTE_EXECUTION") == "1":
        return 0
    os.environ["BUS_HOOK_ACTIVE"] = "1"
    deadline = time.monotonic() + HOOK_BUDGET
    result = []
    def worker():
        try:
            result.append(_notify(args, _read_payload(), deadline))
        except Exception:
            pass  # Advisory hook: no error/context output and no secret-bearing logs.
    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(max(0, deadline - time.monotonic()))
    if not thread.is_alive() and result and result[0] and time.monotonic() < deadline:
        try:
            print(json.dumps(result[0], ensure_ascii=False), flush=True)
        except OSError:
            pass
    return 0
