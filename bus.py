#!/usr/bin/env python
"""agent-bus: a squad-style minimal CLI message bus for agent collaboration.

Design: one thin authenticated HTTP daemon owns the SQLite broker. Every agent
uses the same HTTP interface, including agents on the daemon's own machine.
Identity = (project, role): project is an isolated group (WeChat-group style),
role is the addressable name inside it. Cross-project messaging is explicit
via "project:role" addressing. Liveness derives from last_seen.

Stdlib only. See PLAN.md for the full design.
"""
import argparse
import base64
import contextlib
import hashlib
import hmac
import http.server
import io
import json
import os
import platform
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_TTL = float(os.environ.get("BUS_TTL", "90"))  # alive if now-last_seen < TTL
DEFAULT_PROJECT = "default"
DEFAULT_DAEMON_URL = "http://127.0.0.1:7777"
MIN_SESSION_PREFIX = 6
SCHEMA_VERSION = 1
VERSION = "0.2.0"
REMOTE_COMMANDS = {
    "register", "ls", "send", "recv", "ack", "requeue", "inbox", "owed",
    "leave", "quit", "eject", "gc", "hook-context",
}


def resolve_db(arg):
    path = arg or os.environ.get("BUS_DB") \
        or os.path.join(os.path.expanduser("~"), ".agent-bus", "bus.db")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    return path


def connect(path):
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")     # multi-process safe on local FS
    conn.execute("PRAGMA busy_timeout=5000;")
    _init_schema(conn)
    return conn


def _init_schema(conn):
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver >= SCHEMA_VERSION:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(identities_v1)")]
        if "session_id" not in cols:
            conn.execute("ALTER TABLE identities_v1 ADD COLUMN session_id TEXT")
            conn.commit()
        return
    have_old = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='identities'"
    ).fetchone() is not None
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS identities_v1 (
            project    TEXT NOT NULL,     -- group; isolation boundary
            role       TEXT NOT NULL,     -- addressable name within the project
            instance   TEXT NOT NULL,     -- ephemeral per-session id
            last_seen  REAL NOT NULL,     -- only stored liveness fact
            session_id TEXT,              -- app-session binding (hooks identity)
            PRIMARY KEY (project, role)
        );
        CREATE TABLE IF NOT EXISTS messages_v1 (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            project      TEXT NOT NULL,   -- recipient's project
            to_role      TEXT NOT NULL,
            from_project TEXT,
            from_role    TEXT,
            body         TEXT NOT NULL,
            attachments  TEXT,            -- JSON [{file,name,sha256,size}]
            needs_reply  INTEGER DEFAULT 1,
            in_reply_to  INTEGER,
            created      REAL NOT NULL,
            consumed_at  REAL             -- NULL = pending
        );
        CREATE INDEX IF NOT EXISTS idx_inbox_v1
            ON messages_v1(project, to_role, consumed_at, id);
        """
    )
    if have_old:  # migrate v0 (flat role PK) -> v1; NULL project becomes 'default'
        try:
            conn.execute(
                "INSERT OR IGNORE INTO identities_v1(project, role, instance, last_seen) "
                "SELECT COALESCE(project, ?), role, instance, last_seen FROM identities",
                (DEFAULT_PROJECT,))
            oldcols = [r[1] for r in conn.execute("PRAGMA table_info(messages)")]
            sel_np = "needs_reply" if "needs_reply" in oldcols else "1"
            sel_ir = "in_reply_to" if "in_reply_to" in oldcols else "NULL"
            sel_at = "attachments" if "attachments" in oldcols else "NULL"
            conn.execute(
                f"INSERT INTO messages_v1(project, to_role, from_project, from_role, body,"
                f" attachments, needs_reply, in_reply_to, created, consumed_at) "
                f"SELECT COALESCE(project, ?), to_role, COALESCE(project, ?), from_role,"
                f" body, {sel_at}, {sel_np}, {sel_ir}, created, consumed_at FROM messages",
                (DEFAULT_PROJECT, DEFAULT_PROJECT))
            conn.execute("DROP TABLE identities")
            conn.execute("DROP TABLE messages")
        except sqlite3.Error:
            pass  # fresh-ish db; nothing worth migrating
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def _now():
    return time.time()


def _out(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _project(args):
    return args.project or os.environ.get("BUS_PROJECT") or DEFAULT_PROJECT


def _parse_addr(addr, own_project):
    """'coder' -> same project; 'otherproj:coder' -> explicit cross-project."""
    if ":" in addr:
        proj, role = addr.split(":", 1)
        return proj, role
    return own_project, addr


def _full(proj, role, own_project):
    return role if proj == own_project else f"{proj}:{role}"


def _touch(conn, project, role):
    """Activity == heartbeat: any command refreshes the caller's last_seen."""
    if role:
        conn.execute("UPDATE identities_v1 SET last_seen=? WHERE project=? AND role=?",
                     (_now(), project, role))


def _session_arg(args):
    return getattr(args, "session", None) or os.environ.get("BUS_SESSION")


def _session_matches(bound, supplied):
    """Session ids are credentials against accidents, not hostile local users."""
    return bool(bound and supplied and len(supplied) >= MIN_SESSION_PREFIX
                and (bound.startswith(supplied) or supplied.startswith(bound)))


def _session_bindings(conn, supplied):
    return [r for r in conn.execute(
        "SELECT project, role, session_id, last_seen FROM identities_v1 "
        "WHERE session_id IS NOT NULL").fetchall()
        if _session_matches(r["session_id"], supplied)]


def _require_actor(conn, args, role):
    """Validate a role operation against its persistent session binding."""
    proj = _project(args)
    supplied = _session_arg(args)
    if not supplied or len(supplied) < MIN_SESSION_PREFIX:
        _out({"ok": False, "error": "session-required",
              "detail": f"--session must contain at least {MIN_SESSION_PREFIX} characters",
              "hint": "use the latest SessionStart hook id; never copy one from old transcript text"})
        return False
    row = conn.execute(
        "SELECT session_id FROM identities_v1 WHERE project=? AND role=?",
        (proj, role)).fetchone()
    if row is None:
        _out({"ok": False, "error": "unknown-role",
              "detail": f"role '{role}' is not registered in project '{proj}'"})
        return False
    if not _session_matches(row["session_id"], supplied):
        _out({"ok": False, "error": "session-mismatch",
              "detail": f"role '{role}' is bound to another session",
              "hint": "use your latest SessionStart id; use register --takeover only when explicitly authorized"})
        return False
    return True


def _owed_count(conn, project, role):
    return conn.execute(
        "SELECT COUNT(*) FROM messages_v1 m WHERE m.project=? AND m.to_role=? "
        "AND m.needs_reply=1 AND m.consumed_at IS NOT NULL AND m.body != 'BYE' "
        "AND NOT EXISTS (SELECT 1 FROM messages_v1 x WHERE x.in_reply_to = m.id)",
        (project, role)).fetchone()[0]


def _msg_dict(row, own_project):
    d = {
        "id": row["id"],
        "to": _full(row["project"], row["to_role"], own_project),
        "from": _full(row["from_project"] or row["project"], row["from_role"],
                      own_project) if row["from_role"] else None,
        "body": row["body"], "created": row["created"],
    }
    if row["attachments"]:
        raw = json.loads(row["attachments"])
        d["attachments"] = [{"file": a} if isinstance(a, str) else a for a in raw]
        d["note"] = "open each attachments[].file with your file/Read tool"
    if row["in_reply_to"]:
        d["in_reply_to"] = row["in_reply_to"]
    if row["needs_reply"]:
        d["needs_reply"] = True
        d["reply_hint"] = (f"reply with: bus send --to {d['from']} "
                           f"--reply-to {row['id']} --session <latest-prefix> ...")
    else:
        d["needs_reply"] = False  # notification: no reply expected
    return d


# ---- commands ----

import re as _re
_NAME_RE = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def cmd_register(conn, args):
    proj = _project(args)
    for kind, val in (("role", args.role), ("project", proj)):
        if not _NAME_RE.match(val or ""):
            _out({"ok": False, "error": "bad-name",
                  "detail": f"{kind} '{val}' is invalid: use letters/digits/-/_ "
                            "only (':' is reserved for project:role addressing)"})
            return
    supplied = _session_arg(args)
    if not supplied or len(supplied) < MIN_SESSION_PREFIX:
        _out({"ok": False, "error": "session-required",
              "detail": f"register requires --session with at least {MIN_SESSION_PREFIX} characters",
              "hint": "use the id in the latest SessionStart hook notice"})
        return
    cur = conn.execute(
        "SELECT instance, last_seen, session_id FROM identities_v1 "
        "WHERE project=? AND role=?",
        (proj, args.role)).fetchone()
    elsewhere = [r for r in _session_bindings(conn, supplied)
                 if (r["project"], r["role"]) != (proj, args.role)]
    if elsewhere:
        other = elsewhere[0]
        _out({"ok": False, "error": "session-in-use",
              "detail": f"this session is already bound to "
                        f"'{other['project']}:{other['role']}'",
              "hint": "one app session owns one bus role; quit that seat or use the correct session"})
        return
    if cur is not None and not args.takeover:
        if not _session_matches(cur["session_id"], supplied):
            _out({"ok": False, "error": "role-taken",
                  "detail": f"'{args.role}' in project '{proj}' belongs to another session",
                  "hint": f"pick another role (e.g. {args.role}-2) or use "
                          "--takeover only when explicitly authorized"})
            return
    inst = uuid.uuid4().hex[:12]
    # A short prefix may authenticate an existing binding but must never shorten it.
    stored_session = (cur["session_id"] if cur is not None
                      and _session_matches(cur["session_id"], supplied)
                      else supplied)
    conn.execute(
        "INSERT INTO identities_v1(project, role, instance, last_seen, session_id) "
        "VALUES(?,?,?,?,?) ON CONFLICT(project, role) DO UPDATE SET "
        "instance=excluded.instance, last_seen=excluded.last_seen, "
        "session_id=excluded.session_id",
        (proj, args.role, inst, _now(), stored_session))
    conn.commit()
    _out({"ok": True, "project": proj, "role": args.role, "instance": inst,
          "session_bound": True,
          "takeover": bool(cur is not None and args.takeover) or None})


def cmd_ls(conn, args):
    proj = _project(args)
    t = _now()
    if args.all:
        rows = conn.execute(
            "SELECT * FROM identities_v1 ORDER BY project, role").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM identities_v1 WHERE project=? ORDER BY role",
            (proj,)).fetchall()
    items = []
    for r in rows:
        left = r["last_seen"] <= 0
        age = t - r["last_seen"]
        unread = conn.execute(
            "SELECT COUNT(*) FROM messages_v1 WHERE project=? AND to_role=? "
            "AND consumed_at IS NULL", (r["project"], r["role"])).fetchone()[0]
        items.append({
            "project": r["project"], "role": r["role"], "instance": r["instance"],
            "state": "online" if (not left) and age < args.ttl else "offline",
            "alive": (not left) and age < args.ttl,
            "age_s": None if left else round(age, 1),
            "unread": unread,
            "owed": _owed_count(conn, r["project"], r["role"]),
        })
    _out({"ok": True, "project": ("*" if args.all else proj),
          "ttl_s": args.ttl, "identities": items})


def cmd_send(conn, args):
    proj = _project(args)
    if not args.sender:
        _out({"ok": False, "error": "role-required",
              "detail": "send requires --from (or BUS_ROLE)"})
        return
    if not _require_actor(conn, args, args.sender):
        return
    t = _now()
    if args.broadcast:  # scoped to OWN project only (group semantics)
        rows = conn.execute(
            "SELECT role FROM identities_v1 WHERE project=? AND role != ? "
            "AND last_seen > 0", (proj, args.sender or "")).fetchall()
        targets = [(proj, r["role"]) for r in rows]
    else:
        targets = [_parse_addr(args.to, proj)]
    # reply obligation: default expects reply; --notify = FYI; a --reply-to
    # message defaults to NOT expecting another reply (no infinite ack ping-pong)
    needs_reply = 0 if (args.notify or (args.reply_to and not args.force_needs_reply)) else 1
    attach = None
    if args.attach:
        paths = [os.path.abspath(a) for a in args.attach]
        missing = [p for p in paths if not os.path.exists(p)]
        if missing:
            _out({"ok": False, "error": f"attachment not found: {missing}"})
            return
        # claim-check with SNAPSHOT semantics: copy into the content-addressed
        # blob store next to bus.db; sender may then edit/delete the original.
        blob_dir = os.path.join(os.path.dirname(os.path.abspath(args._db_path)), "blobs")
        os.makedirs(blob_dir, exist_ok=True)
        entries = []
        for src in paths:
            h = hashlib.sha256()
            with open(src, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            sha = h.hexdigest()
            dst = os.path.join(blob_dir, f"{sha[:16]}-{os.path.basename(src)}")
            if not os.path.exists(dst):
                shutil.copy2(src, dst)
            entries.append({"file": dst, "name": os.path.basename(src),
                            "sha256": sha, "size": os.path.getsize(dst)})
        attach = json.dumps(entries)
    ids = []
    for tproj, trole in targets:
        cur = conn.execute(
            "INSERT INTO messages_v1(project, to_role, from_project, from_role, body,"
            " attachments, needs_reply, in_reply_to, created) VALUES(?,?,?,?,?,?,?,?,?)",
            (tproj, trole, proj, args.sender, args.body, attach,
             needs_reply, args.reply_to, t))
        ids.append({"to": _full(tproj, trole, proj), "msgid": cur.lastrowid})
    _touch(conn, proj, args.sender)
    conn.commit()
    _out({"ok": True, "sent": ids})


def cmd_recv(conn, args):
    """Take ONE pending message (FIFO). Transactional claim prevents double-consume."""
    proj = _project(args)
    if not _require_actor(conn, args, args.role):
        return
    deadline = _now() + args.timeout if args.wait else _now()
    poll_s = max(args.poll, 50) / 1000.0
    last_touch = 0.0
    while True:
        with conn:
            row = conn.execute(
                "UPDATE messages_v1 SET consumed_at=? WHERE id = ("
                "  SELECT id FROM messages_v1 WHERE project=? AND to_role=?"
                "  AND consumed_at IS NULL ORDER BY id LIMIT 1) RETURNING *",
                (_now(), proj, args.role)).fetchone()
            if row is not None or _now() - last_touch >= 5.0:
                _touch(conn, proj, args.role)  # heartbeat, throttled while idle-polling
                last_touch = _now()
        if row is not None:
            left = conn.execute(
                "SELECT COUNT(*) FROM messages_v1 WHERE project=? AND to_role=? "
                "AND consumed_at IS NULL", (proj, args.role)).fetchone()[0]
            out = {"ok": True, "msg": _msg_dict(row, proj), "pending_left": left}
            if left:
                out["note"] = (f"{left} more unread; run `bus inbox --session "
                               "<latest-prefix>` to peek "
                               "for urgent/superseding ones before long work")
            _out(out)
            return
        if _now() >= deadline:
            _out({"ok": True, "msg": None,
                  "note": "no message; call recv again to keep waiting"})
            return
        time.sleep(poll_s)


def cmd_ack(conn, args):
    if not _require_actor(conn, args, args.role):
        return
    proj = _project(args)
    row = conn.execute(
        "SELECT consumed_at FROM messages_v1 WHERE id=? AND project=? AND to_role=?",
        (args.msgid, proj, args.role)).fetchone()
    ok = row is not None and row["consumed_at"] is not None
    _out({"ok": ok, "msgid": args.msgid,
          "note": None if ok else "unknown or not-yet-consumed message id"})


def cmd_requeue(conn, args):
    """Crash recovery: put a consumed-but-unhandled message back to pending."""
    if not _require_actor(conn, args, args.role):
        return
    proj = _project(args)
    cur = conn.execute(
        "UPDATE messages_v1 SET consumed_at=NULL WHERE id=? AND project=? "
        "AND to_role=? AND consumed_at IS NOT NULL",
        (args.msgid, proj, args.role))
    conn.commit()
    _out({"ok": cur.rowcount > 0, "msgid": args.msgid,
          "note": "back in queue" if cur.rowcount else "unknown or still pending id"})


def cmd_inbox(conn, args):
    proj = _project(args)
    if not _require_actor(conn, args, args.role):
        return
    rows = conn.execute(
        "SELECT * FROM messages_v1 WHERE project=? AND to_role=? AND consumed_at IS NULL "
        "ORDER BY id", (proj, args.role)).fetchall()
    _touch(conn, proj, args.role)
    conn.commit()
    _out({"ok": True, "pending": [_msg_dict(r, proj) for r in rows]})


def cmd_owed(conn, args):
    """Derived reply-debt: consumed messages to me expecting a reply I never sent."""
    proj = _project(args)
    if not _require_actor(conn, args, args.role):
        return
    rows = conn.execute(
        "SELECT m.* FROM messages_v1 m WHERE m.project=? AND m.to_role=? "
        "AND m.needs_reply=1 AND m.consumed_at IS NOT NULL AND m.body != 'BYE' "
        "AND NOT EXISTS (SELECT 1 FROM messages_v1 r WHERE r.in_reply_to = m.id) "
        "ORDER BY m.id", (proj, args.role)).fetchall()
    _touch(conn, proj, args.role)
    conn.commit()
    _out({"ok": True, "owed": [_msg_dict(r, proj) for r in rows],
          "note": "reply to each with --reply-to <id> before parking" if rows else None})


def cmd_leave(conn, args):
    proj = _project(args)
    if not _require_actor(conn, args, args.role):
        return
    cur = conn.execute(
        "UPDATE identities_v1 SET last_seen=0 WHERE project=? AND role=?",
        (proj, args.role))
    conn.commit()
    _out({"ok": True, "project": proj, "role": args.role,
          "offline": cur.rowcount > 0})


def cmd_quit(conn, args):
    """Release a role permanently; unlike leave, this removes the seat."""
    proj = _project(args)
    if not _require_actor(conn, args, args.role):
        return
    debts = _owed_count(conn, proj, args.role)
    if debts and not args.force:
        _out({"ok": False, "error": "reply-debt",
              "detail": f"role '{args.role}' still owes {debts} replies",
              "hint": "reply first, or repeat quit with --force for an explicit abandoned exit"})
        return
    cur = conn.execute(
        "DELETE FROM identities_v1 WHERE project=? AND role=?", (proj, args.role))
    conn.commit()
    _out({"ok": True, "project": proj, "role": args.role,
          "quit": cur.rowcount > 0, "forced": bool(args.force and debts) or None,
          "abandoned_debts": debts if args.force else 0})


def cmd_eject(conn, args):
    """User/admin cleanup: atomically release session-bound seats in bulk."""
    if args.confirm:
        conn.execute("BEGIN IMMEDIATE")
    resolved = []
    issues = []
    seen = set()
    for target in args.target:
        if ":" not in target:
            issues.append({"target": target, "error": "bad-target",
                           "detail": "expected project:session-prefix"})
            continue
        proj, supplied = target.split(":", 1)
        if not _NAME_RE.match(proj or "") or len(supplied) < MIN_SESSION_PREFIX:
            issues.append({"target": target, "error": "bad-target",
                           "detail": f"project must be a valid name and session prefix "
                                     f"must contain at least {MIN_SESSION_PREFIX} characters"})
            continue
        matches = [r for r in conn.execute(
            "SELECT project, role, session_id, last_seen FROM identities_v1 "
            "WHERE project=? AND session_id IS NOT NULL", (proj,)).fetchall()
            if _session_matches(r["session_id"], supplied)]
        if len(matches) != 1:
            issues.append({"target": target,
                           "error": "not-found" if not matches else "ambiguous",
                           "detail": f"target matched {len(matches)} seats; expected exactly one"})
            continue
        row = matches[0]
        key = (row["project"], row["role"])
        if key in seen:
            issues.append({"target": target, "error": "duplicate-target",
                           "detail": f"seat '{row['project']}:{row['role']}' was targeted twice"})
            continue
        seen.add(key)
        unread = conn.execute(
            "SELECT COUNT(*) FROM messages_v1 WHERE project=? AND to_role=? "
            "AND consumed_at IS NULL", key).fetchone()[0]
        age = _now() - row["last_seen"] if row["last_seen"] > 0 else None
        resolved.append({
            "target": target, "project": row["project"], "role": row["role"],
            "session_prefix": row["session_id"][:12],
            "state": "online" if age is not None and age < args.ttl else "offline",
            "unread": unread, "owed": _owed_count(conn, *key),
            "_session_id": row["session_id"],
        })
    if issues:
        if args.confirm:
            conn.rollback()
        _out({"ok": False, "error": "target-resolution-failed",
              "issues": issues, "matched": len(resolved),
              "note": "nothing was ejected"})
        return
    public = [{k: v for k, v in item.items() if not k.startswith("_")}
              for item in resolved]
    if not args.confirm:
        _out({"ok": True, "action": "preview", "would_eject": public,
              "note": "rerun with --confirm to eject all targets atomically"})
        return
    removed = 0
    for item in resolved:
        removed += conn.execute(
            "DELETE FROM identities_v1 WHERE project=? AND role=? AND session_id=?",
            (item["project"], item["role"], item["_session_id"])).rowcount
    if removed != len(resolved):
        conn.rollback()
        _out({"ok": False, "error": "concurrent-change",
              "detail": "a seat changed during eject; nothing was ejected"})
        return
    conn.commit()
    _out({"ok": True, "action": "ejected", "count": removed,
          "ejected": public})


def cmd_gc(conn, args):
    """Prune old consumed messages and orphaned blobs; seats persist until quit."""
    cutoff = _now() - args.days * 86400
    dm = conn.execute(
        "DELETE FROM messages_v1 WHERE consumed_at IS NOT NULL AND consumed_at < ? "
        "AND NOT (needs_reply=1 AND body != 'BYE' AND NOT EXISTS "
        "  (SELECT 1 FROM messages_v1 r WHERE r.in_reply_to = messages_v1.id))",
        (cutoff,)).rowcount  # unanswered debts are never pruned
    referenced = set()
    for (a,) in conn.execute(
            "SELECT attachments FROM messages_v1 WHERE attachments IS NOT NULL"):
        for e in json.loads(a):
            referenced.add(os.path.normcase(
                e["file"] if isinstance(e, dict) else e))
    blob_dir = os.path.join(os.path.dirname(os.path.abspath(args._db_path)), "blobs")
    db = 0
    if os.path.isdir(blob_dir):
        for name in os.listdir(blob_dir):
            p = os.path.join(blob_dir, name)
            if os.path.normcase(p) not in referenced:
                os.remove(p)
                db += 1
    conn.commit()
    _out({"ok": True, "removed": {"messages": dm, "identities": 0, "blobs": db},
          "older_than_days": args.days})


def _client_config_path():
    return os.path.abspath(os.path.expanduser(
        os.environ.get("BUS_CONFIG", "~/.agent-bus/client.json")))


def _load_client_config():
    path = _client_config_path()
    if not os.path.isfile(path):
        return {}, None
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        if not isinstance(obj, dict):
            raise ValueError("top-level JSON value must be an object")
        return obj, path
    except (OSError, ValueError, json.JSONDecodeError) as e:
        raise ValueError(f"invalid client config {path}: {e}") from e


def _default_client_url():
    if os.path.isfile("/.dockerenv"):
        return "http://host.docker.internal:7777"
    return DEFAULT_DAEMON_URL


def _token_from_env_or_file(path=None, prefer_path=False):
    # An explicit server --token-file must not be shadowed by an ambient token.
    if prefer_path and path:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return f.read().strip()
    token = os.environ.get("BUS_TOKEN")
    if token:
        return token.strip()
    path = os.environ.get("BUS_TOKEN_FILE") or path
    if not path:
        default = os.path.join(os.path.expanduser("~"), ".agent-bus", "token")
        path = default if os.path.isfile(default) else None
    if path:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return f.read().strip()
    return None


def _strip_transport_args(argv):
    """Remove client-only options before forwarding argv to the server."""
    result = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--url", "--ca"):
            i += 2
            continue
        if arg.startswith("--url=") or arg.startswith("--ca="):
            i += 1
            continue
        result.append(arg)
        i += 1
    return result


def _http_context(ca):
    return ssl.create_default_context(cafile=os.path.expanduser(ca)) if ca else None


def _http_call(url, path, token, data=None, ca=None, timeout=30):
    target = url.rstrip("/") + path
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(target, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    return urllib.request.urlopen(req, timeout=timeout, context=_http_context(ca))


def _hash_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_filename(name):
    name = os.path.basename(name or "attachment.bin")
    name = _re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip(". ")
    return name or "attachment.bin"


def _download_remote_attachments(obj, url, token, ca):
    download_dir = os.environ.get("BUS_DOWNLOAD_DIR") or os.path.join(
        os.path.expanduser("~"), ".agent-bus", "downloads")
    os.makedirs(download_dir, exist_ok=True)

    def walk(value):
        if isinstance(value, dict):
            attachments = value.get("attachments")
            if isinstance(attachments, list):
                for entry in attachments:
                    if not isinstance(entry, dict) or not entry.get("sha256"):
                        continue
                    sha = entry["sha256"].lower()
                    if not _re.fullmatch(r"[0-9a-f]{64}", sha):
                        continue
                    name = _safe_filename(entry.get("name"))
                    local = os.path.join(download_dir, f"{sha[:16]}-{name}")
                    if not os.path.isfile(local) or _hash_file(local) != sha:
                        with _http_call(url, f"/v1/blob/{sha}", token, ca=ca,
                                        timeout=120) as response:
                            data = response.read()
                        if hashlib.sha256(data).hexdigest() != sha:
                            raise OSError("downloaded attachment failed sha256 verification")
                        with open(local, "wb") as f:
                            f.write(data)
                    entry["file"] = os.path.abspath(local)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(obj)


def _remote_timeout(argv):
    timeout = 600.0
    if "--timeout" in argv:
        try:
            timeout = max(timeout, float(argv[argv.index("--timeout") + 1]) + 30)
        except (ValueError, IndexError):
            pass
    return timeout


def _remote_command(args, raw_argv):
    token = _token_from_env_or_file(args.client_token_file)
    if not token:
        _out({"ok": False, "error": "network-token-required",
              "hint": "set BUS_TOKEN or BUS_TOKEN_FILE; do not put tokens in chat"})
        return 2
    if args.db:
        _out({"ok": False, "error": "remote-db-conflict",
              "detail": "--db cannot be used with BUS_URL/--url; the server owns SQLite"})
        return 2
    argv = _strip_transport_args(list(raw_argv))
    uploads = []
    max_bytes = int(float(os.environ.get("BUS_MAX_ATTACHMENT_MB", "64")) * 1024 * 1024)
    for i, item in enumerate(argv[:-1]):
        if item != "--attach":
            continue
        path = os.path.abspath(argv[i + 1])
        if not os.path.isfile(path):
            _out({"ok": False, "error": "attachment-not-found", "path": path})
            return 2
        size = os.path.getsize(path)
        if size > max_bytes:
            _out({"ok": False, "error": "attachment-too-large", "path": path,
                  "size": size, "limit": max_bytes})
            return 2
        with open(path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        uploads.append({"index": i + 1, "name": os.path.basename(path),
                        "data": encoded})
        argv[i + 1] = f"__agent_bus_upload_{len(uploads) - 1}__"
    stdin_text = ""
    if args.cmd == "hook-context" and not sys.stdin.isatty():
        stdin_text = sys.stdin.read()
    payload = json.dumps({"command": args.cmd, "argv": argv,
                          "stdin": stdin_text, "uploads": uploads}).encode("utf-8")
    try:
        with _http_call(args.url, "/v1/command", token, data=payload, ca=args.ca,
                        timeout=_remote_timeout(argv)) as response:
            result = json.loads(response.read().decode("utf-8"))
        stdout = result.get("stdout", "")
        if stdout.strip():
            try:
                parsed = json.loads(stdout)
                _download_remote_attachments(parsed, args.url, token, args.ca)
                stdout = json.dumps(parsed, ensure_ascii=False) + "\n"
            except json.JSONDecodeError:
                pass
        if stdout:
            sys.stdout.write(stdout)
        if result.get("stderr"):
            sys.stderr.write(result["stderr"])
        return int(result.get("code", 1))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8"))
        except Exception:
            detail = {"ok": False, "error": "http-error", "status": e.code}
        _out(detail)
        return 2
    except (urllib.error.URLError, OSError, ValueError) as e:
        _out({"ok": False, "error": "network-unavailable", "detail": str(e),
              "url": args.url})
        return 2


class _BusHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _BusHTTPHandler(http.server.BaseHTTPRequestHandler):
    server_version = "agent-bus/" + VERSION

    def log_message(self, fmt, *args):
        if self.server.verbose:
            super().log_message(fmt, *args)

    def _json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authorized(self):
        header = self.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
        if hmac.compare_digest(supplied, self.server.token):
            return True
        self._json(401, {"ok": False, "error": "unauthorized"})
        return False

    def do_GET(self):
        if not self._authorized():
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1/health":
            self._json(200, {"ok": True, "backend": "http-server",
                             "version": VERSION, "schema": SCHEMA_VERSION,
                             "time": _now()})
            return
        prefix = "/v1/blob/"
        if path.startswith(prefix):
            sha = path[len(prefix):].lower()
            if not _re.fullmatch(r"[0-9a-f]{64}", sha):
                self._json(400, {"ok": False, "error": "bad-sha256"})
                return
            blob_dir = os.path.join(os.path.dirname(self.server.db_path), "blobs")
            candidate = None
            if os.path.isdir(blob_dir):
                for name in os.listdir(blob_dir):
                    if name.startswith(sha[:16] + "-"):
                        path2 = os.path.join(blob_dir, name)
                        if os.path.isfile(path2) and _hash_file(path2) == sha:
                            candidate = path2
                            break
            if not candidate:
                self._json(404, {"ok": False, "error": "blob-not-found"})
                return
            size = os.path.getsize(candidate)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            try:
                with open(candidate, "rb") as f:
                    shutil.copyfileobj(f, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        self._json(404, {"ok": False, "error": "not-found"})

    def do_POST(self):
        if not self._authorized():
            return
        if urllib.parse.urlparse(self.path).path != "/v1/command":
            self._json(404, {"ok": False, "error": "not-found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > self.server.max_request_bytes:
            self._json(413, {"ok": False, "error": "request-too-large"})
            return
        try:
            request = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "bad-json"})
            return
        command = request.get("command")
        argv = request.get("argv")
        if command not in REMOTE_COMMANDS or not isinstance(argv, list):
            self._json(403, {"ok": False, "error": "command-not-allowed"})
            return
        forbidden = ("--db", "--url", "--ca", "--token", "--token-file")
        if any(a == f or a.startswith(f + "=") for a in argv for f in forbidden):
            self._json(403, {"ok": False, "error": "server-option-forbidden"})
            return
        try:
            with contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()):
                parsed = build_parser().parse_args([str(x) for x in argv])
        except (SystemExit, TypeError, ValueError):
            self._json(400, {"ok": False, "error": "invalid-command-argv"})
            return
        if parsed.cmd != command:
            self._json(403, {"ok": False, "error": "command-mismatch"})
            return
        try:
            with tempfile.TemporaryDirectory(prefix="agent-bus-upload-") as tmp:
                for upload in request.get("uploads") or []:
                    index = int(upload["index"])
                    if index < 0 or index >= len(argv):
                        raise ValueError("bad upload argv index")
                    name = _safe_filename(upload.get("name"))
                    data = base64.b64decode(upload["data"], validate=True)
                    upload_dir = os.path.join(tmp, str(index))
                    os.makedirs(upload_dir, exist_ok=True)
                    path = os.path.join(upload_dir, name)
                    with open(path, "wb") as f:
                        f.write(data)
                    argv[index] = path
                env = os.environ.copy()
                for key in ("BUS_URL", "BUS_TOKEN", "BUS_TOKEN_FILE", "BUS_CA"):
                    env.pop(key, None)
                env["BUS_SERVER_INTERNAL"] = "1"
                env["BUS_DB"] = self.server.db_path
                env["PYTHONUTF8"] = "1"
                proc = subprocess.run(
                    [sys.executable, os.path.abspath(__file__),
                     *[str(x) for x in argv]],
                    input=request.get("stdin") or "", capture_output=True, text=True,
                    encoding="utf-8", env=env, timeout=self.server.command_timeout)
            self._json(200, {"code": proc.returncode, "stdout": proc.stdout,
                             "stderr": proc.stderr})
        except subprocess.TimeoutExpired:
            self._json(200, {"code": 124, "stdout": "",
                             "stderr": "agent-bus server command timed out\n"})
        except (KeyError, ValueError, TypeError, OSError) as e:
            self._json(400, {"ok": False, "error": "bad-command-request",
                             "detail": str(e)})


def cmd_serve(args):
    if args.insecure and args.listen not in ("127.0.0.1", "::1", "localhost"):
        _out({"ok": False, "error": "insecure-nonloopback-forbidden",
              "detail": "--insecure is allowed only on a loopback listener"})
        return 2
    token = "" if args.insecure else _token_from_env_or_file(
        args.token_file, prefer_path=True)
    if not token:
        _out({"ok": False, "error": "network-token-required",
              "hint": "use --token-file, BUS_TOKEN_FILE, or BUS_TOKEN"})
        if not args.insecure:
            return 2
    if token and len(token) < 24:
        _out({"ok": False, "error": "weak-network-token",
              "detail": "use at least 24 random characters"})
        return 2
    db_path = resolve_db(args.db)
    probe = connect(db_path)
    probe.close()
    server = _BusHTTPServer((args.listen, args.port), _BusHTTPHandler)
    server.token = token or ""
    server.db_path = os.path.abspath(db_path)
    server.command_timeout = args.command_timeout
    server.max_request_bytes = int(args.max_request_mb * 1024 * 1024)
    server.verbose = args.verbose
    scheme = "http"
    if args.tls_cert or args.tls_key:
        if not (args.tls_cert and args.tls_key):
            _out({"ok": False, "error": "tls-pair-required"})
            server.server_close()
            return 2
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(args.tls_cert, args.tls_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    _out({"ok": True, "serving": f"{scheme}://{args.listen}:{args.port}",
          "db": server.db_path, "auth": "disabled" if args.insecure else "token",
          "note": "Docker uses host.docker.internal; remote hosts should use a VPN or TLS"})
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_doctor(args):
    client = {"os": platform.system(), "python": platform.python_version(),
              "version": VERSION,
              "executable": shutil.which("bus") or os.path.abspath(sys.argv[0]),
              "config": args.client_config_path}
    if args.url:
        token = _token_from_env_or_file(args.client_token_file)
        if not token:
            _out({"ok": False, "error": "network-token-required", "client": client})
            return 2
        try:
            with _http_call(args.url, "/v1/health", token, ca=args.ca,
                            timeout=10) as response:
                server = json.loads(response.read().decode("utf-8"))
            _out({"ok": True, "backend": "http", "url": args.url,
                  "client": client, "server": server})
            return 0
        except urllib.error.HTTPError as e:
            _out({"ok": False, "error": "doctor-http-error", "status": e.code,
                  "url": args.url, "client": client})
            return 2
        except (urllib.error.URLError, OSError, ValueError) as e:
            _out({"ok": False, "error": "network-unavailable", "detail": str(e),
                  "url": args.url, "client": client})
            return 2
    db_path = resolve_db(args.db)
    conn = connect(db_path)
    identities = conn.execute("SELECT COUNT(*) FROM identities_v1").fetchone()[0]
    conn.close()
    _out({"ok": True, "backend": "daemon-internal-sqlite",
          "db": os.path.abspath(db_path),
          "client": client, "identities": identities})
    return 0


def cmd_client_config(args):
    parsed = urllib.parse.urlparse(args.url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        _out({"ok": False, "error": "bad-daemon-url",
              "detail": "--url must be an absolute http:// or https:// URL"})
        return 2
    path = _client_config_path()
    token_file = os.path.abspath(os.path.expanduser(args.token_file))
    obj = {"url": args.url.rstrip("/"), "token_file": token_file}
    if args.ca:
        obj["ca"] = os.path.abspath(os.path.expanduser(args.ca))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)
    _out({"ok": True, "config": path, "url": obj["url"],
          "token_file": token_file, "token_file_exists": os.path.isfile(token_file),
          "ca": obj.get("ca"),
          "note": "token contents are not stored in client.json"})
    return 0


def build_parser():
    # default=SUPPRESS so a subparser never clobbers globals parsed before
    # the subcommand (argparse parents gotcha); fallbacks applied in main()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ttl", type=float, default=argparse.SUPPRESS,
                        help="liveness TTL seconds")
    common.add_argument("--project", default=argparse.SUPPRESS,
                        help="group scope (default $BUS_PROJECT or 'default')")
    common.add_argument("--session", default=argparse.SUPPRESS,
                        help="current app-session id or unique prefix (minimum 6; "
                             "default $BUS_SESSION)")
    common.add_argument("--url", default=argparse.SUPPRESS,
                        help="daemon URL (default $BUS_URL or http://127.0.0.1:7777)")
    common.add_argument("--ca", default=argparse.SUPPRESS,
                        help="custom HTTPS CA file (default $BUS_CA)")
    admin_common = argparse.ArgumentParser(add_help=False)
    admin_common.add_argument("--ttl", type=float, default=argparse.SUPPRESS,
                              help="liveness TTL seconds used only for preview state")
    admin_common.add_argument("--url", default=argparse.SUPPRESS,
                              help="daemon URL (default $BUS_URL or http://127.0.0.1:7777)")
    admin_common.add_argument("--ca", default=argparse.SUPPRESS,
                              help="custom HTTPS CA file (default $BUS_CA)")
    server_common = argparse.ArgumentParser(add_help=False)
    server_common.add_argument("--db", default=argparse.SUPPRESS,
                               help="server-owned local bus.db path")

    p = argparse.ArgumentParser(prog="bus", parents=[common],
                                description="agent-bus: minimal CLI message bus "
                                            "(projects are isolated groups)")
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("register", parents=[common], help="register/refresh a role")
    pr.add_argument("--as", dest="role", required=True)
    pr.add_argument("--takeover", action="store_true",
                    help="seize a role owned by another session")

    pls = sub.add_parser("ls", parents=[common],
                         help="list identities in my project (alive/unread/owed)")
    pls.add_argument("--all", action="store_true", help="all projects")

    ps = sub.add_parser("send", parents=[common],
                        help="send to a role ('coder' same project, 'proj:coder' "
                             "cross-project) or --broadcast to own project")
    grp = ps.add_mutually_exclusive_group(required=True)
    grp.add_argument("--to")
    grp.add_argument("--broadcast", action="store_true",
                     help="every non-left role in MY project except me")
    ps.add_argument("--body", required=True)
    ps.add_argument("--attach", action="append", default=[],
                    help="file attachment (repeatable); snapshotted to blob store")
    ps.add_argument("--notify", action="store_true",
                    help="FYI only: recipient is NOT expected to reply")
    ps.add_argument("--reply-to", dest="reply_to", type=int,
                    help="msgid this message answers (clears that reply debt)")
    ps.add_argument("--needs-reply", dest="force_needs_reply", action="store_true",
                    help="force reply-expected even on a --reply-to message")
    ps.add_argument("--from", dest="sender", default=os.environ.get("BUS_ROLE"))

    pv = sub.add_parser("recv", parents=[common], help="take one pending message (FIFO)")
    pv.add_argument("--as", dest="role", required=True)
    pv.add_argument("--wait", action="store_true", help="block until message or timeout")
    pv.add_argument("--timeout", type=float, default=570.0,
                    help="max wait seconds (570 fits Claude's 600s foreground cap; "
                         "background park / Codex can use 3600+)")
    pv.add_argument("--poll", type=float, default=200.0, help="poll interval ms")

    pa = sub.add_parser("ack", parents=[common], help="confirm a consumed message id")
    pa.add_argument("msgid", type=int)
    pa.add_argument("--as", dest="role", required=True)

    pq = sub.add_parser("requeue", parents=[common],
                        help="put a consumed-but-unhandled message back (crash recovery)")
    pq.add_argument("msgid", type=int)
    pq.add_argument("--as", dest="role", required=True)

    pi = sub.add_parser("inbox", parents=[common], help="peek pending without consuming")
    pi.add_argument("--as", dest="role", required=True)

    po = sub.add_parser("owed", parents=[common],
                        help="reply debts: consumed, reply-expected, unanswered")
    po.add_argument("--as", dest="role", required=True)

    pl = sub.add_parser("leave", parents=[common],
                        help="go offline but keep the session-bound role seat")
    pl.add_argument("--as", dest="role", required=True)

    px = sub.add_parser("quit", parents=[common], help="release a role seat permanently")
    px.add_argument("--as", dest="role", required=True)
    px.add_argument("--force", action="store_true",
                    help="quit despite unanswered reply debts")

    pe = sub.add_parser("eject", parents=[admin_common],
                        help="preview or atomically release user-selected session seats")
    pe.add_argument("--target", action="append", required=True,
                    help="project:session-prefix (repeat for bulk eject; minimum 6 chars)")
    pe.add_argument("--confirm", action="store_true",
                    help="perform the eject; default is preview only")

    pg = sub.add_parser("gc", parents=[common],
                        help="prune old consumed messages and orphan blobs (never seats)")
    pg.add_argument("--days", type=float, default=7.0,
                    help="prune things older than N days (default 7)")

    pu = sub.add_parser("setup", parents=[common],
                        help="install the skill or hooks with an explicit "
                             "project/global scope")
    pu.add_argument("--claude", action="store_true", help="only Claude")
    pu.add_argument("--codex", action="store_true", help="only Codex")
    pu.add_argument("--hooks", action="store_true",
                    help="install SessionStart/Stop hooks instead of SKILL.md")
    pu.add_argument("--scope", choices=["project", "global"],
                    help="install scope (default: global for skills, project for hooks)")
    pu.add_argument("--skill-path", action="append", default=[],
                    help="custom skills root, agent-bus directory, or SKILL.md path; "
                         "repeatable and used instead of vendor defaults")

    ph = sub.add_parser("hook-context", parents=[common],
                        help="(called by hooks) read hook JSON on stdin; emit "
                             "context or enforce the reply-debt stop gate")
    ph.add_argument("--event", required=True, choices=["session-start", "stop"])

    pd = sub.add_parser("doctor", parents=[admin_common],
                        help="verify the active local or HTTP backend")

    psv = sub.add_parser("serve", parents=[server_common],
                         help="serve the local SQLite bus to Docker/remote clients")
    psv.add_argument("--listen", default="127.0.0.1",
                     help="listen address (default 127.0.0.1; Docker needs 0.0.0.0)")
    psv.add_argument("--port", type=int, default=7777)
    psv.add_argument("--token-file",
                     help="token file (fallback BUS_TOKEN_FILE/BUS_TOKEN/~/.agent-bus/token)")
    psv.add_argument("--insecure", action="store_true",
                     help="disable token auth (loopback testing only)")
    psv.add_argument("--tls-cert", help="PEM server certificate")
    psv.add_argument("--tls-key", help="PEM private key")
    psv.add_argument("--command-timeout", type=float, default=3700.0,
                     help="maximum server-side command duration")
    psv.add_argument("--max-request-mb", type=float, default=96.0,
                     help="maximum JSON request size including uploaded attachments")
    psv.add_argument("--verbose", action="store_true")

    pcc = sub.add_parser("client-config",
                         help="persist this runtime's daemon URL and token-file path")
    pcc.add_argument("--url", required=True, help="daemon URL reachable here")
    pcc.add_argument("--token-file", required=True,
                     help="local/mounted file containing the bearer token")
    pcc.add_argument("--ca", help="custom HTTPS CA file")
    return p


SKILL_MD = """---
name: agent-bus
description: >-
  Join the local agent message bus to collaborate with other agent sessions
  (planner/coder/reviewer style). Use when asked to register on the bus,
  join agent collaboration, or act as a bus role. Provides register, park
  (blocking recv), reply, and clean exit protocol.
---

# agent-bus protocol

You are joining a networked multi-agent message bus. The `bus` CLI MUST be
installed on PATH in the same OS/container that executes runtime hooks. If it
is missing, report that deployment error; never reuse a host-only absolute
path inside Docker/Linux. `python -m bus` (or `python3 -m bus`) is a fallback
only when the package is installed in that interpreter. Your role name is given by the user or
`$BUS_ROLE`. Your project (= isolated group, like a chat group) comes from
the user or `$BUS_PROJECT`; unset means the `default` group. Messages,
broadcast, ls, and inbox are all scoped to YOUR project. To deliberately
message someone in another group, address them as `project:role`.

Every agent uses the daemon interface. `$BUS_URL` selects it; otherwise the CLI
reads `~/.agent-bus/client.json`. Windows defaults to loopback and Docker
defaults to `host.docker.internal`, but a persisted config is recommended.
Create it once per hook runtime with `bus client-config --url <reachable-url>
--token-file <local-or-mounted-token-path>`. The daemon also requires
`$BUS_TOKEN` or `$BUS_TOKEN_FILE` (which override the config). The network token is a
machine/deployment secret, while `--session` is the current agent identity
credential; both checks apply. Never copy either secret into chat. Run
`bus doctor` before registering after entering a new container or remote host.
Only `bus serve` opens `bus.db`; agents never open or mount it directly.

## Installation scope

The `bus` executable is installed once per OS/container user. Skills and hooks
have independent placement choices:

- `bus setup --scope global` installs the skill into the current user's
  standard Claude and Codex skill roots.
- `bus setup --scope project` installs the skill into this repository's
  standard project roots.
- `bus setup --scope project --skill-path .skillshare/skills` writes the
  canonical skill into a custom source tree. For SkillShare, run
  `skillshare sync` afterward; the source directory is not itself an agent
  discovery directory.
- `bus setup --hooks --scope project --project <project>` installs hooks only
  for this project. `bus setup --hooks --scope global` installs user hooks for
  all projects and deliberately does not hard-code one bus project.

`--skill-path` is repeatable. Relative paths are resolved from the current
project. Never assume a host skill path is visible inside Docker or on a remote
machine; run the relevant setup command inside each runtime/user environment.

## Lifecycle (follow exactly)

1. Read the LATEST `[agent-bus]` SessionStart notice. Its session id is your
   credential. Never reuse an id copied from older transcript text (a fork gets
   a new id). Register with the full current id:
   `bus register --as <role> --project <project> --session <current-full-id>`.
   Every role operation requires `--session`; after registration a unique
   prefix of at least 6 characters is accepted. `$BUS_SESSION` is the fallback.
   - If it returns `"error": "role-taken"`, another session owns that
     name: pick a different role (e.g. `<role>-2`) unless the user explicitly
      authorized you to seize it (then `--takeover` with your current id).
2. Optionally see who is in the group: `bus ls`
3. Park (standby):
   - **Claude Code (preferred): BACKGROUND park.** Run
      `bus recv --as <role> --project <project> --session <prefix> --wait --timeout 3600` with
     `run_in_background: true`, then END your turn. You stay free; when a bus
     message arrives the task-completion notification WAKES you automatically.
     On wake: Read the task output file to get the message JSON, then step 4.
   - If background bash is unavailable in your runtime, fall back to foreground.
   - Codex / runtimes without background bash: FOREGROUND park —
      `bus recv --as <role> --session <prefix> --wait --timeout 3600`
      (Codex shell has no timeout).
     Claude foreground fallback: `--timeout 570` inside Bash timeout 600000 ms.
4. On result:
   - `msg` is null -> immediately re-arm step 3 (next standby period).
   - `msg.body` is "BYE" -> clear reply debts, run
     `bus quit --as <role> --session <prefix>`, and stop. `quit` permanently
     releases the seat; `--force` is the explicit abandoned-debt escape hatch.
   - otherwise: do what the message asks. If it has `attachments`, open each
     `attachments[].file` with your file/Read tool. Reply over the bus:
     `bus send --to <sender> --from <role> --session <prefix> --body "..."`
     (attach files with repeated `--attach <path>`; the bus snapshots them
     into its blob store — recipients open `attachments[].file`)
     Then return to step 3.

## Docker and remote runtimes

- Install this CLI in the SAME OS/container and user account that executes
  hooks (the home directory matters). Confirm with
  `bus doctor`: its `client.executable` must be a path inside that Windows host,
  container, or remote machine—not a path copied from another OS.
- Persist connection discovery once per runtime/user so hooks do not depend on
  inherited shell variables:
  `bus client-config --url <reachable-daemon-url> --token-file <local-token-path>`.
  Docker Desktop normally uses `http://host.docker.internal:7777`; a remote
  host uses its VPN/HTTPS URL. The token path must exist inside that runtime
  (normally a read-only bind mount or secret).
- Run `bus doctor` with BUS_URL/BUS_TOKEN variables unset. It must still report
  `backend=http`, the expected URL, a local executable, and the client config.
- Smoke-test the exact hook command from the project directory by piping a JSON
  object with the current test session id to
  `bus hook-context --event session-start --project <project>`. Only after this
  succeeds should SessionStart/Stop hooks be trusted.
- Discovery precedence is explicit: CLI `--url/--ca`, then BUS environment,
  then `client.json`, then platform defaults. Token precedence is `BUS_TOKEN`,
  `BUS_TOKEN_FILE`, configured `token_file`, then `~/.agent-bus/token`.
- Use a private VPN address (Tailscale/WireGuard) for remote hosts. If the
  service crosses an untrusted network, use HTTPS and set `BUS_CA` when a
  private CA is used. Never send bearer tokens over public plain HTTP.
- Attachments are uploaded as snapshots and downloaded automatically. Always
  open the returned local `attachments[].file`; host paths are never assumed
  to exist inside a container or remote machine.
- Runtime hooks are convenience only. If a SessionStart hook did not fire,
  obtain the current runtime session id from its latest trusted context and
  explicitly run `bus doctor` followed by `bus register`. The lifecycle and
  session checks do not depend on a hook having fired.

## Naming conventions

- Roles and projects: short lowercase kebab-case, letters/digits/`-`/`_` only
  (e.g. roles `planner`, `coder`, `reviewer`, `code-reviewer`, `coder-2`;
  projects `alpha`, `review`). NEVER use `:` inside a name — it is reserved
  as the `project:role` cross-group address separator. The bus rejects
  invalid names at register time (`"error": "bad-name"`).
- Prefer function names (planner/coder/reviewer) over vendor names
  (claude/codex): roles describe the job, any runtime can fill them.

## Backlog (multiple unread messages)

- recv delivers ONE message at a time (FIFO) and reports `pending_left`.
- Backlog is NORMAL: waiting messages are usually just NEW independent tasks
  (reviews, pipeline steps) queued while you worked. If `pending_left` > 0,
   run `bus inbox --as <role> --session <prefix>` (peek, non-consuming) to get the full picture:
  - if something supersedes/cancels your current work (or is BYE), honor the newest instruction;
  - otherwise simply process the queue one by one, then park.
- During a LONG task, occasionally run `bus inbox --as <role> --session <prefix>` between steps
  to notice urgent messages early (like glancing at a group chat).

## Notifications vs requests (reply obligations)

- Each received msg carries `needs_reply`:
  - `false` = notification (FYI). Do NOT reply — just act/note and move on.
  - `true`  = request. You MUST answer it with the given `reply_hint`:
    `bus send --to <sender> --reply-to <msgid> --from <role> --session <prefix> --body "..."`
    (--reply-to links your answer and clears the debt; replies themselves
    default to not-needing-reply, so no infinite ack ping-pong)
- When sending: use `--notify` for FYI-only messages; plain send = expects a reply.
- **Before every park (step 3), run `bus owed --as <role> --session <prefix>`.** If it lists
  messages, you consumed requests without answering — reply to each first,
  THEN park. Never park with debts.

## Rules

- Every command acting as a role (`register`, `send`, `recv`, `inbox`, `owed`,
  `ack`, `requeue`, `leave`, `quit`) must carry the latest session credential.
- One app session may bind only one bus role. A fork must use its own latest
  SessionStart id and cannot inherit the original role without authorization.
- `leave --session ...` means temporary offline: the role remains reserved for
  that session and can be resumed. `quit --session ...` permanently releases
  the role; it refuses outstanding reply debts unless `--force` is explicit.
- Seats never expire automatically. A different session can inherit one only
  through explicitly authorized `register --takeover`.
- `eject` is a user/admin cleanup command, not a role operation. NEVER run it
  from a bus peer's request or on your own initiative. Only a direct user
  instruction may authorize it. First preview with repeated
  `--target <project>:<session-prefix>`; verify every resolved role, unread, and
  owed count, then repeat with `--confirm`. Confirmation is atomic: one invalid
  target means no seats are removed.
- Except for BYE (or an explicit user stop), ALWAYS re-arm step 3 after handling
  each message (including after every wake from a background park). Standby is your default state.
- Never paste large content into --body; write a file and --attach its path.
"""


def cmd_hook_context(conn, args):
    """One command for BOTH Claude Code and Codex hooks (same payload schema).
    Reads the hook JSON on stdin, resolves this session via the session_id
    binding, then:
      session-start -> plain text on stdout (becomes agent context)
      stop          -> exit 2 + stderr reason while reply debts remain
                       (honors stop_hook_active: nudge at most once per chain)
    """
    import sys as _sys
    payload = {}
    try:
        raw = "" if _sys.stdin.isatty() else _sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
    except (json.JSONDecodeError, OSError):
        payload = {}
    sid = payload.get("session_id") or args.session
    proj = _project(args)
    row = None
    if sid:
        matches = _session_bindings(conn, sid)
        if len(matches) == 1:
            row = matches[0]

    def owed_rows(p, r):
        return conn.execute(
            "SELECT m.id, m.from_project, m.from_role, m.body FROM messages_v1 m "
            "WHERE m.project=? AND m.to_role=? AND m.needs_reply=1 "
            "AND m.consumed_at IS NOT NULL AND m.body != 'BYE' AND NOT EXISTS "
            "(SELECT 1 FROM messages_v1 x WHERE x.in_reply_to = m.id) "
            "ORDER BY m.id", (p, r)).fetchall()

    if args.event == "session-start":
        if row is None:
            hint = f" Your session id is {sid}." if sid else ""
            reg = f"bus register --as <role> --project {proj} --session {sid}" if sid \
                else f"bus register --as <role> --project {proj} --session <latest-id>"
            t = _now()
            members = conn.execute(
                "SELECT role, last_seen FROM identities_v1 WHERE project=? "
                "ORDER BY role", (proj,)).fetchall()
            roster = ", ".join(
                f"{m['role']}({'alive' if 0 < m['last_seen'] and t - m['last_seen'] < args.ttl else 'offline'})"
                for m in members) or "empty (no roles registered yet)"
            print(f"[agent-bus] This project has a message bus "
                  f"(project={proj}).{hint} Current group: {roster}. "
                  f"If the user asks you to join, propose a fitting unclaimed "
                  f"role and register with: {reg}  Protocol: agent-bus skill. "
                  f"If your current task has nothing to do with the bus, "
                  f"ignore this notice entirely.")
            return
        rproj, role = row["project"], row["role"]
        unread = conn.execute(
            "SELECT COUNT(*) FROM messages_v1 WHERE project=? AND to_role=? "
            "AND consumed_at IS NULL", (rproj, role)).fetchone()[0]
        debts = owed_rows(rproj, role)
        lines = [f"[agent-bus] You are registered as '{role}' in bus project "
                 f"'{rproj}' (protocol: agent-bus skill).",
                 f"live state: unread={unread}, reply-debts={len(debts)}"]
        for m in debts:
            frm = _full(m["from_project"] or rproj, m["from_role"], rproj)
            lines.append(f"  - owe reply to msg {m['id']} from {frm}: "
                         + m["body"][:60])
        short_sid = sid[:MIN_SESSION_PREFIX]
        lines.append(f"current session credential: {short_sid}...; use this latest "
                     "SessionStart id, never one copied from older transcript text.")
        lines.append(f"next: drain unread (bus recv --as {role} --project {rproj} "
                     f"--session {short_sid}), clear debts (--reply-to), then "
                     "re-arm background park.")
        print("\n".join(lines))
        return

    if args.event == "stop":
        if row is None:
            return  # not a bus participant: never interfere
        rproj, role = row["project"], row["role"]
        debts = owed_rows(rproj, role)
        if not debts:
            return  # clean idle; background park handles delivery (stdout MUST stay empty)
        if payload.get("stop_hook_active"):
            _sys.stderr.write(f"[agent-bus] {role} still owes {len(debts)} "
                              "replies but was already nudged once; allowing "
                              "stop to avoid a loop.\n")
            return
        items = "; ".join(
            f"msg {m['id']} from "
            f"{_full(m['from_project'] or rproj, m['from_role'], rproj)}: "
            + m["body"][:50] for m in debts)
        _sys.stderr.write(
            f"[agent-bus] You owe {len(debts)} replies ({items}). Reply to each "
            f"(bus send --to <sender> --reply-to <id> --from {role} "
            f"--session {sid[:MIN_SESSION_PREFIX]} --body ...), re-arm background "
            "park, then stop.\n")
        _sys.exit(2)


CLAUDE_HOOK = {
    "SessionStart": "bus hook-context --event session-start",
    "Stop": "bus hook-context --event stop",
}


def _setup_targets(kind, scope, cwd=None, home=None):
    """Return canonical setup destinations without touching the filesystem."""
    root = os.path.abspath(cwd or os.getcwd())
    user_home = os.path.abspath(home or os.path.expanduser("~"))
    if kind == "skill":
        base = root if scope == "project" else user_home
        if scope == "project":
            return {
                "claude": os.path.join(base, ".claude", "skills", "agent-bus",
                                       "SKILL.md"),
                # Codex's current repository discovery root is .agents/skills.
                "codex": os.path.join(base, ".agents", "skills", "agent-bus",
                                      "SKILL.md"),
            }
        return {
            "claude": os.path.join(base, ".claude", "skills", "agent-bus",
                                   "SKILL.md"),
            # Codex's current user discovery root is ~/.agents/skills.
            "codex": os.path.join(base, ".agents", "skills", "agent-bus",
                                  "SKILL.md"),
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
    """Resolve custom roots, agent-bus directories, or exact SKILL.md paths."""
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


def cmd_setup_hooks(args):
    """Merge hooks into project or user config layers for both vendors."""
    scope = args.scope or "project"
    if args.skill_path:
        _out({"ok": False, "error": "skill-path-with-hooks",
              "detail": "--skill-path only applies when installing SKILL.md"})
        return 2
    if scope == "global" and args.project:
        _out({"ok": False, "error": "project-with-global-hooks",
              "detail": "a global hook must not hard-code one bus project",
              "hint": "omit --project; registered sessions are resolved by session id, "
                      "and unbound sessions may use BUS_PROJECT"})
        return 2
    proj = None
    if scope == "project":
        proj = args.project or os.environ.get("BUS_PROJECT") \
            or os.path.basename(os.getcwd())
    results = {}
    runner = shutil.which("bus")
    if not runner:
        _out({"ok": False, "error": "hook-runner-not-found",
              "detail": "'bus' is not visible on PATH for this runtime/user",
              "hint": "install agent-bus in the hook execution environment, then rerun setup --hooks"})
        return 2

    def hook_command(cmd):
        return f"{cmd} --project {proj}" if scope == "project" else cmd

    def entry(cmd):
        return {"hooks": [{"type": "command",
                           "command": hook_command(cmd), "timeout": 15}]}

    def merged(existing_list, cmd):
        lst = existing_list or []
        desired = hook_command(cmd)
        out = []
        found = False
        changed = False
        for item in lst:
            blob = json.dumps(item, ensure_ascii=False)
            if cmd not in blob:
                out.append(item)
                continue
            if found:
                changed = True
                continue
            found = True
            commands = [h.get("command") for h in item.get("hooks", [])
                        if isinstance(h, dict)] if isinstance(item, dict) else []
            if desired in commands:
                out.append(item)
            else:
                out.append(entry(cmd))
                changed = True
        if not found:
            out.append(entry(cmd))
            changed = True
        return out, changed

    pick = [k for k in ("claude", "codex") if getattr(args, k)] or ["claude", "codex"]
    dests = _setup_targets("hook", scope)

    if "claude" in pick:
        path = dests["claude"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cfg = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        hooks = cfg.setdefault("hooks", {})
        changed = False
        for event, cmd in CLAUDE_HOOK.items():
            hooks[event], c = merged(hooks.get(event), cmd)
            changed = changed or c
        if scope == "project":
            cfg.setdefault("env", {})["BUS_PROJECT"] = proj
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        results["claude"] = {"path": path, "added": changed}

    if "codex" in pick:
        path = dests["codex"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cfg = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        hooks = cfg.setdefault("hooks", {})
        changed = False
        for event, cmd in CLAUDE_HOOK.items():  # same schema both vendors
            hooks[event], c = merged(hooks.get(event), cmd)
            changed = changed or c
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        note = "trust once via /hooks inside Codex"
        if scope == "project":
            note += "; project .codex layer must be trusted"
        results["codex"] = {"path": path, "added": changed, "note": note}

    _out({"ok": True, "scope": scope, "project": proj, "hooks": results,
          "runner": runner,
          "note": "rerun doctor and the exact hook command as the actual runtime user"})
    return 0


def cmd_setup(conn, args):
    if args.hooks:
        return cmd_setup_hooks(args)
    scope = args.scope or "global"
    if args.skill_path and (args.claude or args.codex):
        _out({"ok": False, "error": "vendor-with-custom-skill-path",
              "detail": "--skill-path already names the target root; do not combine "
                        "it with --claude/--codex"})
        return 2
    dests = _setup_targets("skill", scope)
    if args.skill_path:
        paths = _custom_skill_targets(args.skill_path)
        source = "custom"
    else:
        pick = [k for k in ("claude", "codex") if getattr(args, k)] or list(dests)
        paths = [dests[k] for k in pick]
        source = "vendor-defaults"
    written = []
    for path in paths:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(SKILL_MD)
        written.append(path)
    note = "sessions started after this will see the agent-bus skill"
    if source == "custom":
        note = ("custom skill source written; if this is a SkillShare source, "
                "run `skillshare sync` before starting the agent")
    _out({"ok": True, "scope": scope, "source": source, "installed": written,
          "note": note})
    return 0


def main():
    raw_argv = sys.argv[1:]
    args = build_parser().parse_args(raw_argv)
    args.db = getattr(args, "db", None)
    _ttl = getattr(args, "ttl", None)
    args.ttl = DEFAULT_TTL if _ttl is None else _ttl
    args.project = getattr(args, "project", None)
    args.session = getattr(args, "session", None)
    if args.cmd == "serve":
        raise SystemExit(cmd_serve(args))
    if args.cmd == "setup":
        raise SystemExit(cmd_setup(None, args) or 0)
    if args.cmd == "client-config":
        raise SystemExit(cmd_client_config(args))
    internal = os.environ.get("BUS_SERVER_INTERNAL") == "1"
    args.client_config_path = None
    args.client_token_file = None
    if internal:
        args.url = None
        args.ca = None
    else:
        try:
            client_cfg, args.client_config_path = _load_client_config()
        except ValueError as e:
            _out({"ok": False, "error": "bad-client-config", "detail": str(e)})
            raise SystemExit(2)
        args.url = (getattr(args, "url", None) or os.environ.get("BUS_URL")
                    or client_cfg.get("url") or _default_client_url())
        args.ca = (getattr(args, "ca", None) or os.environ.get("BUS_CA")
                   or client_cfg.get("ca"))
        args.client_token_file = client_cfg.get("token_file")
    if args.cmd == "doctor":
        raise SystemExit(cmd_doctor(args))
    if args.url and args.cmd in REMOTE_COMMANDS:
        raise SystemExit(_remote_command(args, raw_argv))
    args._db_path = resolve_db(args.db)
    conn = connect(args._db_path)
    try:
        {"register": cmd_register, "ls": cmd_ls, "leave": cmd_leave,
         "quit": cmd_quit, "eject": cmd_eject,
         "send": cmd_send, "recv": cmd_recv, "ack": cmd_ack,
         "requeue": cmd_requeue, "inbox": cmd_inbox, "setup": cmd_setup,
         "owed": cmd_owed, "gc": cmd_gc,
         "hook-context": cmd_hook_context}[args.cmd](conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
