"""Shared bounded Codex reminders, independent of reliable inbox delivery.

Hook requests and the daemon share a durable three-step budget. The sidecar
contains no credentials or bodies. Reserve before delivery so uncertain results
cannot spend the same step twice. recv remains authoritative.
"""
import os
import json
import platform
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .hook_notify import inbox_summary

MIN_AGE = 300.0
REMINDER_INTERVAL = 600.0
MAX_REMINDERS = 3
HOOK_WINDOW = 120.0
PRIORITY_HOOK_WINDOW = 30.0
MAX_PRIORITY_ATTEMPTS = 3
QUEUE_TIMEOUT = 10.0
SCAN_INTERVAL = 30.0
WAIT_GRACE = 5.0


def state_path(db_path):
    return os.path.abspath(db_path) + ".codex-wake.sqlite3"


def open_state(db_path, *, timeout=1.0):
    conn = sqlite3.connect(state_path(db_path), timeout=timeout)
    conn.row_factory = sqlite3.Row
    try:
        _init_state(conn)
        return conn
    except Exception:
        conn.close()
        raise


def _init_state(conn):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute('CREATE TABLE IF NOT EXISTS priority_attempts (item_id INTEGER PRIMARY KEY, attempts INTEGER NOT NULL)')
    existing = conn.execute("SELECT 1 FROM sqlite_master WHERE name='reminders' AND type='table'").fetchone()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS preferences (
            contact_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reminders (
            contact_id INTEGER PRIMARY KEY, binding_id INTEGER NOT NULL,
            step INTEGER NOT NULL DEFAULT 0, reminded_at REAL,
            hook_seen_at REAL, channel TEXT, result TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
            queued INTEGER NOT NULL DEFAULT 0)
    """)
    if "episode_ids" not in {row[1] for row in conn.execute("PRAGMA table_info(reminders)")}:
        conn.execute("ALTER TABLE reminders ADD COLUMN episode_ids TEXT")
    if not existing and conn.execute("SELECT 1 FROM sqlite_master WHERE name='attempts' AND type='table'").fetchone():
        # Retain old rows for audit, but never consult the old watermark/cooldown.
        # A possibly delivered legacy wake counts as step 1 instead of duplicating it.
        conn.execute("INSERT INTO reminders(contact_id,binding_id,step,reminded_at,channel,result,attempts,failures,queued) "
                     "SELECT contact_id,binding_id,CASE WHEN result IN ('queued','reserved','timeout') THEN 1 ELSE 0 END,"
                     "CASE WHEN result IN ('queued','reserved','timeout') THEN attempted_at END,"
                     "'queue',result,attempts,failures,queued FROM attempts")
    conn.commit()


def pending_batch(conn, contact, now):
    where = ("to_contact=? AND kind IN ('dm','mention') AND acked_at IS NULL "
             "AND abandoned_at IS NULL AND (lease_until IS NULL OR lease_until<=?)")
    params = (contact, now)
    row = conn.execute("SELECT COUNT(*) n,MIN(created) oldest FROM inbox_items WHERE " + where, params).fetchone()
    return {"count": row["n"], "oldest": row["oldest"], "samples": [dict(r) for r in conn.execute(
        "SELECT kind,from_contact,room_id FROM inbox_items WHERE " + where + " ORDER BY id DESC LIMIT 3", params)]}


def reminder_view(conn, actor, saved, now):
    contact, binding = actor["contact_id"], actor["binding_id"]
    state = dict(saved) if saved and saved["binding_id"] == binding else {
        "contact_id": contact, "binding_id": binding, "step": 0, "reminded_at": None,
        "hook_seen_at": None, "channel": None, "result": None,
        "attempts": 0, "failures": 0, "queued": 0, "episode_ids": None}
    # Leased bytes are not consumed until ACK; lease expiry must not buy a new budget.
    unread = conn.execute("SELECT id,created FROM inbox_items WHERE to_contact=? AND kind IN ('dm','mention') "
                          "AND acked_at IS NULL AND abandoned_at IS NULL", (contact,)).fetchall()
    current_ids = {row['id'] for row in unread}
    prior_ids = set(json.loads(state.get("episode_ids") or "[]"))
    reset = not unread
    if prior_ids and not prior_ids.intersection(current_ids):
        # Account for a drain and a new arrival between scans. New arrivals before
        # the prior batch finished belong to that same still-open episode.
        ended = max((max(row['acked_at'] or 0, row['abandoned_at'] or 0)
                     for row in conn.execute("SELECT id,acked_at,abandoned_at FROM inbox_items WHERE to_contact=?",
                                             (contact,)) if row['id'] in prior_ids), default=0)
        reset = not unread or min(row['created'] for row in unread) >= ended
    if reset:
        state.update(step=0, reminded_at=None, channel=None, result=None)
    state["episode_ids"] = json.dumps(sorted(current_ids))
    batch = pending_batch(conn, contact, now)
    next_at = None
    stopped = state["step"] >= MAX_REMINDERS
    if batch["count"] and not stopped:
        next_at = (state["reminded_at"] + REMINDER_INTERVAL if state["step"] else
                   max(batch["oldest"], actor["bound_at"]) + MIN_AGE)
    return state, batch, next_at, stopped


def waiting(server, contact, now):
    fact = server.presence_snapshot().get(str(contact), {})
    ended = fact.get("last_wait_ended_at")
    return fact.get("wait_active") or (ended is not None and now - ended < WAIT_GRACE)


def claim_reminder(server, conn, state_db, actor, now, channel):
    """One shared sidecar transaction selects exactly one channel for a step."""
    contact = actor["contact_id"]
    state_db.execute("BEGIN IMMEDIATE")
    try:
        old = state_db.execute("SELECT * FROM reminders WHERE contact_id=?", (contact,)).fetchone()
        state, batch, next_at, stopped = reminder_view(conn, actor, old, now)
        if channel == "hook":
            state["hook_seen_at"] = now
        pref = state_db.execute("SELECT enabled FROM preferences WHERE contact_id=?", (contact,)).fetchone()
        allowed = (not stopped and next_at is not None and now >= next_at
                   and (not pref or pref[0]) and not waiting(server, contact, now)
                   and getattr(server, "codex_wake_enabled", False)
                   and (channel == "hook" or now >= next_at + HOOK_WINDOW))
        if allowed:
            state.update(step=state["step"] + 1, reminded_at=now, channel=channel,
                         result="reserved", attempts=state["attempts"] + 1)
        state_db.execute("INSERT OR REPLACE INTO reminders "
                         "(contact_id,binding_id,step,reminded_at,hook_seen_at,channel,result,attempts,failures,queued,episode_ids) "
                         "VALUES(:contact_id,:binding_id,:step,:reminded_at,:hook_seen_at,:channel,:result,:attempts,:failures,:queued,:episode_ids)", state)
        state_db.commit()
        return {"contact": contact, "binding": actor["binding_id"], "at": now,
                "step": state["step"], "batch": batch} if allowed else None
    except Exception:
        state_db.rollback()
        raise


def finish_reminder(state, ticket, outcome):
    state.execute("UPDATE reminders SET result=?,failures=failures+?,queued=queued+? "
                  "WHERE contact_id=? AND binding_id=? AND reminded_at=? AND step=?",
                  (outcome, int(outcome not in ("queued", "hook-returned", "suppressed")),
                   int(outcome == "queued"), ticket["contact"], ticket["binding"], ticket["at"], ticket["step"]))
    state.commit()


def record_hook_activity(state, actor, now):
    # Called under the sidecar transaction. A new binding starts a fresh budget.
    state.execute('DELETE FROM reminders WHERE contact_id=? AND binding_id!=?',
                  (actor['contact_id'], actor['binding_id']))
    state.execute("INSERT INTO reminders(contact_id,binding_id,hook_seen_at) VALUES(?,?,?) "
                  "ON CONFLICT(contact_id) DO UPDATE SET hook_seen_at=excluded.hook_seen_at",
                  (actor['contact_id'], actor['binding_id'], now))


def claim_urgent(server, conn, state, actor, now, channel):
    from .urgent import format_urgent
    contact, binding = actor["contact_id"], actor["binding_id"]
    state.execute("BEGIN IMMEDIATE")
    try:
        if channel == "hook":
            record_hook_activity(state, actor, now)
        pref = state.execute("SELECT enabled FROM preferences WHERE contact_id=?", (contact,)).fetchone()
        if waiting(server, contact, now) or (channel == "queue" and (
                not getattr(server, "codex_wake_enabled", False) or (pref and not pref[0]))):
            state.commit()
            return None
        predicate = ("to_contact=? AND urgent=1 AND kind IN ('dm','mention') "
                     "AND acked_at IS NULL AND abandoned_at IS NULL AND (lease_until IS NULL OR lease_until<=?) "
                     "AND NOT EXISTS(SELECT 1 FROM urgent_deliveries d WHERE d.item_id=inbox_items.id AND d.outcome!='failed')")
        def candidates():
            selected = []
            rows = conn.execute("SELECT id,from_contact,substr(body,1,501) body,attachments,created,"
                                "(SELECT submitted_at FROM urgent_deliveries d WHERE d.item_id=inbox_items.id) attempted_at "
                                "FROM inbox_items WHERE " + predicate + " ORDER BY id", (contact, now))
            for row in rows:
                count = state.execute('SELECT attempts FROM priority_attempts WHERE item_id=?', (row['id'],)).fetchone()
                attempts = count[0] if count else int(row['attempted_at'] is not None)
                base = max(row['created'], actor['bound_at'], row['attempted_at'] or 0)
                if attempts >= MAX_PRIORITY_ATTEMPTS or (channel == 'queue' and now < base + PRIORITY_HOOK_WINDOW):
                    continue
                selected.append({**dict(row), 'attempts': attempts})
                if len(selected) >= 20:
                    break
            return selected
        # Most hooks have nothing to submit: never contend for a main-DB write
        # lock merely to discover that fact. Recheck under the lock before claim.
        if not candidates():
            state.commit()
            return None
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute('SELECT 1 FROM contact_bindings b JOIN contacts c ON c.id=b.contact_id '
                            'WHERE b.id=? AND b.contact_id=? AND b.released_at IS NULL AND c.retired_at IS NULL',
                            (binding, contact)).fetchone():
            conn.rollback()
            state.commit()
            return None
        items = candidates()
        text, ids = format_urgent(items)
        from .urgent import BODY_LIMIT
        conn.executemany("INSERT INTO urgent_deliveries VALUES(?,?,?,'uncertain',?) "
                         "ON CONFLICT(item_id) DO UPDATE SET channel=excluded.channel,submitted_at=excluded.submitted_at,"
                         "outcome=excluded.outcome,truncated=excluded.truncated WHERE urgent_deliveries.outcome='failed'",
                         [(item['id'], channel, now, int(len(item['body']) > BODY_LIMIT))
                          for item in items if item['id'] in ids])
        state.executemany('INSERT OR REPLACE INTO priority_attempts VALUES(?,?)',
                          [(item['id'], item['attempts'] + 1) for item in items if item['id'] in ids])
        # Reserve attempts durably first. A crash may suppress a hint, never buy
        # extra retries; inbox delivery is independently reliable via recv.
        state.commit()
        conn.commit()
        return {"contact": contact, "binding": binding, "ids": ids, "text": text} if ids else None
    except Exception:
        conn.rollback()
        state.rollback()
        raise


def finish_urgent(conn, ticket, outcome):
    status = "ok" if outcome in ("queued", "hook-returned") else "uncertain" if outcome == "timeout" else "failed"
    conn.executemany("UPDATE urgent_deliveries SET outcome=? WHERE item_id=?",
                     [(status, ident) for ident in ticket["ids"]])
    conn.commit()


def delivery_connection(path, timeout):
    # Daemon-owned DB already migrated at startup. Do not rerun schema/DDL here.
    conn = sqlite3.connect(path, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def hook_reminder(server, request, now=None):
    """Record submission evidence without consuming the inbox or acknowledging it."""
    now = time.time() if now is None else now
    conn = delivery_connection(server.db_path, .1)
    state = None
    try:
        actor = conn.execute("SELECT b.id binding_id,b.contact_id,b.bound_at FROM contact_bindings b "
                             "JOIN contacts c ON c.id=b.contact_id WHERE b.credential=? AND b.released_at IS NULL "
                             "AND c.retired_at IS NULL AND c.harness='codex' AND c.kind='agent'",
                             (request.get("session"),)).fetchone()
        if actor is None:
            return None
        state = open_state(server.db_path, timeout=.1)
        if request.get('activity_only'):
            state.execute('BEGIN IMMEDIATE')
            record_hook_activity(state, actor, now)
            state.commit()
            return None
        urgent = claim_urgent(server, conn, state, actor, now, "hook")
        if urgent:
            finish_urgent(conn, urgent, "hook-returned")
            return {"urgent_context": urgent["text"]}
        if request.get("urgent_only"):
            return None
        ticket = claim_reminder(server, conn, state, actor, now, "hook")
        if ticket:
            finish_reminder(state, ticket, "hook-returned")
            return ticket["batch"]
    finally:
        if state:
            state.close()
        conn.close()


def cmd_preference(conn, args):
    from .identity import actor_error, binding_matches
    error = actor_error(conn, args)
    if error:
        return error
    actor = binding_matches(conn, args.session)[0]
    state = open_state(args._db_path)
    try:
        if args.wake_mode != "status":
            state.execute("INSERT INTO preferences VALUES(?,?) ON CONFLICT(contact_id) "
                          "DO UPDATE SET enabled=excluded.enabled",
                          (actor["contact_id"], int(args.wake_mode == "on")))
            state.commit()
        row = state.execute("SELECT enabled FROM preferences WHERE contact_id=?",
                            (actor["contact_id"],)).fetchone()
        saved = state.execute("SELECT * FROM reminders WHERE contact_id=?", (actor["contact_id"],)).fetchone()
        view, batch, next_at, stopped = reminder_view(conn, actor, saved, time.time())
        phase = ('stopped' if stopped else 'idle' if next_at is None else
                 'scheduled' if time.time() < next_at else
                 'waiting-hook' if time.time() < next_at + HOOK_WINDOW else 'queue-ready')
        return {"ok": True, "contact": f"u{actor['contact_id']}",
                "codex_wake_enabled": bool(row[0]) if row else True,
                "reminder_step": view["step"], "max_reminders": MAX_REMINDERS,
                "next_reminder_at": next_at, "stopped": stopped, "last_channel": view["channel"],
                "queue_after": next_at + HOOK_WINDOW if next_at is not None else None, "phase": phase,
                "result": view["result"], "attempts": view["attempts"], "failures": view["failures"],
                "note": "contact preference; daemon global switch and Codex availability also apply"}
    finally:
        state.close()


def codex_command():
    """Never execute Windows batch wrappers (or interpolate credentials in a shell)."""
    executable = shutil.which("codex")
    if not executable:
        return None
    if os.name != "nt" or Path(executable).suffix.lower() == ".exe":
        return [executable]
    arch = "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    npm_arch = "arm64" if arch == "aarch64" else "x64"
    package = Path(executable).parent / "node_modules" / "@openai" / "codex"
    roots = (package / "node_modules" / "@openai" / f"codex-win32-{npm_arch}", package)
    for root in roots:
        for leaf in ("bin/codex.exe", "codex/codex.exe"):
            native = root / "vendor" / f"{arch}-pc-windows-msvc" / leaf
            if native.is_file():
                return [str(native)]
    return None


def queue_hint(credential, message, *, command=None):
    # queue accepts names as well as IDs: refuse names/prefixes, never resolve a
    # different conversation accidentally. Full runtime IDs were enrolled at BOOT.
    try:
        parsed = uuid.UUID(credential)
        if str(parsed) != credential.lower():
            return "invalid-session"
    except (ValueError, TypeError, AttributeError):
        return "invalid-session"
    command = codex_command() if command is None else command
    if not command:
        return "unavailable"
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("BUS_") and key not in (
               "CODEX_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "GROK_SESSION_ID")}
    try:
        result = subprocess.run(
            [*command, "queue", "--thread", credential, "--message", message],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=QUEUE_TIMEOUT, env=env, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return "queued" if result.returncode == 0 else "failed"
    except subprocess.TimeoutExpired:
        return "timeout"
    except (OSError, ValueError):
        return "failed"


def queue_message(batch, step, now):
    minutes = max(0, int((now - batch["oldest"]) // 60))
    return (inbox_summary(batch) + f", oldest waiting {minutes} min. "
            "Use the agent-bus skill: receive with `bus recv --all --text`, handle them, "
            f"then return to the wait. (reminder {step} of {MAX_REMINDERS})")


class WakeWorker:
    def __init__(self, server, *, command=None):
        self.server = server
        self.command = command
        self.stop_event = threading.Event()
        self.trigger_event = threading.Event()
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.run, name="agent-bus-codex-wake", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.trigger_event.set()
        if self.thread:
            self.thread.join(timeout=QUEUE_TIMEOUT + 2)

    def run(self):
        while not self.stop_event.is_set():
            self.trigger_event.wait(SCAN_INTERVAL)
            self.trigger_event.clear()
            if self.stop_event.is_set():
                break
            try:
                self.tick()
            except Exception:
                # Operational failures must neither kill the HTTP daemon nor
                # leak credentials through traceback/CompletedProcess repr.
                continue

    def tick(self, now=None):
        now = time.time() if now is None else now
        if not getattr(self.server, "codex_wake_enabled", True) or self.stop_event.is_set():
            return
        conn = delivery_connection(self.server.db_path, 1.0)
        state = None
        try:
            state = open_state(self.server.db_path)
            candidates = conn.execute(
                "SELECT c.id contact_id,b.id binding_id,b.credential,b.bound_at FROM contacts c "
                "JOIN contact_bindings b ON b.contact_id=c.id AND b.released_at IS NULL "
                "WHERE c.retired_at IS NULL AND c.kind='agent' AND c.harness='codex' "
                "AND (c.machine_name IS NULL OR c.machine_name='' OR lower(c.machine_name)=?)",
                (platform.node().lower(),)).fetchall()
            for actor in candidates:
                if self.stop_event.is_set():
                    break
                contact, binding = actor["contact_id"], actor["binding_id"]
                urgent = claim_urgent(self.server, conn, state, actor, now, "queue")
                if urgent:
                    current = conn.execute("SELECT 1 FROM contact_bindings WHERE id=? AND released_at IS NULL",
                                           (binding,)).fetchone()
                    outcome = (queue_hint(actor["credential"], urgent["text"], command=self.command)
                               if current and not waiting(self.server, contact, now) and not self.stop_event.is_set()
                               else "suppressed")
                    finish_urgent(conn, urgent, outcome)
                    continue  # Immediate urgent delivery never consumes a scheduled step.
                ticket = claim_reminder(self.server, conn, state, actor, now, "queue")
                if not ticket:
                    continue
                # Minimize the unavoidable check/queue race. Do not hold main DB
                # locks across a subprocess: normal recv must remain responsive.
                current = conn.execute("SELECT b.id FROM contact_bindings b JOIN contacts c ON c.id=b.contact_id "
                                       "WHERE b.id=? AND b.contact_id=? AND b.released_at IS NULL "
                                       "AND c.retired_at IS NULL AND c.harness='codex'",
                                       (binding, contact)).fetchone()
                pref = state.execute("SELECT enabled FROM preferences WHERE contact_id=?", (contact,)).fetchone()
                fresh = pending_batch(conn, contact, now)
                if (not current or waiting(self.server, contact, now) or not fresh["count"]
                        or (pref and not pref[0]) or self.stop_event.is_set()):
                    outcome = "suppressed"
                else:
                    outcome = queue_hint(actor["credential"], queue_message(fresh, ticket["step"], now), command=self.command)
                finish_reminder(state, ticket, outcome)
        finally:
            if state:
                state.close()
            conn.close()
