"""Best-effort idle Codex hints, independent of reliable inbox delivery.

The daemon alone dispatches. A small sidecar stores preferences and attempts,
never credentials or message bodies. Reserve before queueing: a crash may lose
a hint, but cannot repeat that batch on restart. recv remains authoritative.
"""
import os
import platform
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .db import connect_readonly
from .hook_notify import _message

MIN_AGE = 180.0
COOLDOWN = 600.0
QUEUE_TIMEOUT = 10.0
SCAN_INTERVAL = 30.0
WAIT_GRACE = 5.0


def state_path(db_path):
    return os.path.abspath(db_path) + ".codex-wake.sqlite3"


def open_state(db_path):
    conn = sqlite3.connect(state_path(db_path), timeout=1.0)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS preferences (
            contact_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS attempts (
            contact_id INTEGER PRIMARY KEY, binding_id INTEGER NOT NULL,
            watermark INTEGER NOT NULL, attempted_at REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
            queued INTEGER NOT NULL DEFAULT 0, result TEXT NOT NULL);
    """)
    return conn


def waiting_for_response(conn, contact, binding, attempt):
    """A successful or uncertain queue attempt needs subsequent bus activity.

    last_activity_at is the public name for contacts.last_seen. Status/peek are
    deliberately read-only and cannot themselves release this gate.
    """
    if (attempt is None or attempt["binding_id"] != binding
            or attempt["result"] not in ("queued", "reserved", "timeout")):
        return False
    since = attempt["attempted_at"]
    activity = conn.execute("SELECT 1 FROM contacts WHERE id=? AND last_seen>?",
                            (contact, since)).fetchone()
    if activity:
        return False
    received = conn.execute("SELECT 1 FROM inbox_items WHERE to_contact=? "
                            "AND (acked_at>? OR claimed_at>?) LIMIT 1",
                            (contact, since, since)).fetchone()
    return received is None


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
        attempt = state.execute("SELECT binding_id,watermark,attempted_at,attempts,failures,queued,result "
                                "FROM attempts WHERE contact_id=?", (actor["contact_id"],)).fetchone()
        pending = waiting_for_response(conn, actor["contact_id"], actor["binding_id"], attempt)
        public_attempt = dict(attempt) if attempt else None
        if public_attempt:
            public_attempt.pop("binding_id")
        return {"ok": True, "contact": f"u{actor['contact_id']}",
                "codex_wake_enabled": bool(row[0]) if row else True,
                "waiting_for_response": pending,
                "last_attempt": public_attempt,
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


class WakeWorker:
    def __init__(self, server, *, command=None):
        self.server = server
        self.command = command
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.run, name="agent-bus-codex-wake", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=QUEUE_TIMEOUT + 2)

    def run(self):
        while not self.stop_event.wait(SCAN_INTERVAL):
            try:
                self.tick()
            except Exception:
                # Operational failures must neither kill the HTTP daemon nor
                # leak credentials through traceback/CompletedProcess repr.
                continue

    def waiting(self, contact, now):
        fact = self.server.presence_snapshot().get(str(contact), {})
        ended = fact.get("last_wait_ended_at")
        return fact.get("wait_active") or (ended is not None and now - ended < WAIT_GRACE)

    def batch(self, conn, contact, after, now):
        where = ("to_contact=? AND id>? AND kind IN ('dm','mention') "
                 "AND acked_at IS NULL AND abandoned_at IS NULL "
                 "AND (lease_until IS NULL OR lease_until<=?) AND created<=?")
        params = (contact, after, now, now - MIN_AGE)
        row = conn.execute("SELECT COUNT(*) n,MAX(id) newest FROM inbox_items WHERE " + where,
                           params).fetchone()
        return {"count": row["n"], "after": row["newest"] or after,
                "samples": [dict(r) for r in conn.execute(
                    "SELECT kind,from_contact,room_id FROM inbox_items WHERE " + where
                    + " ORDER BY id DESC LIMIT 3", params)]}

    def tick(self, now=None):
        now = time.time() if now is None else now
        if not getattr(self.server, "codex_wake_enabled", True) or self.stop_event.is_set():
            return
        conn = connect_readonly(self.server.db_path, timeout=1.0)
        state = None
        try:
            state = open_state(self.server.db_path)
            candidates = conn.execute(
                "SELECT c.id,b.id binding_id,b.credential FROM contacts c "
                "JOIN contact_bindings b ON b.contact_id=c.id AND b.released_at IS NULL "
                "WHERE c.retired_at IS NULL AND c.kind='agent' AND c.harness='codex' "
                "AND (c.machine_name IS NULL OR c.machine_name='' OR lower(c.machine_name)=?)",
                (platform.node().lower(),)).fetchall()
            for actor in candidates:
                if self.stop_event.is_set():
                    break
                contact, binding = actor["id"], actor["binding_id"]
                if self.waiting(contact, now):
                    continue
                state.execute("BEGIN IMMEDIATE")
                pref = state.execute("SELECT enabled FROM preferences WHERE contact_id=?", (contact,)).fetchone()
                old = state.execute("SELECT * FROM attempts WHERE contact_id=?", (contact,)).fetchone()
                if (pref and not pref[0]) or (old and now - old["attempted_at"] < COOLDOWN):
                    state.rollback()
                    continue
                if waiting_for_response(conn, contact, binding, old):
                    state.rollback()
                    continue
                after = old["watermark"] if old and old["binding_id"] == binding else 0
                batch = self.batch(conn, contact, after, now)
                if not batch["count"]:
                    state.rollback()
                    continue
                # Commit the attempt before any external action, including failure.
                state.execute("INSERT INTO attempts(contact_id,binding_id,watermark,attempted_at,attempts,result) "
                              "VALUES(?,?,?,?,1,'reserved') ON CONFLICT(contact_id) DO UPDATE SET "
                              "binding_id=excluded.binding_id,watermark=excluded.watermark,"
                              "attempted_at=excluded.attempted_at,attempts=attempts+1,result='reserved'",
                              (contact, binding, batch["after"], now))
                state.commit()
                # Minimize the unavoidable check/queue race. Do not hold main DB
                # locks across a subprocess: normal recv must remain responsive.
                current = conn.execute("SELECT b.id FROM contact_bindings b JOIN contacts c ON c.id=b.contact_id "
                                       "WHERE b.id=? AND b.contact_id=? AND b.released_at IS NULL "
                                       "AND c.retired_at IS NULL AND c.harness='codex'",
                                       (binding, contact)).fetchone()
                pref = state.execute("SELECT enabled FROM preferences WHERE contact_id=?", (contact,)).fetchone()
                fresh = self.batch(conn, contact, after, now)
                if (not current or self.waiting(contact, now) or not fresh["count"]
                        or (pref and not pref[0]) or self.stop_event.is_set()):
                    outcome = "suppressed"
                else:
                    outcome = queue_hint(actor["credential"], _message(batch), command=self.command)
                state.execute("UPDATE attempts SET result=?,failures=failures+?,queued=queued+? "
                              "WHERE contact_id=? AND binding_id=? AND attempted_at=?",
                              (outcome, int(outcome not in ("queued", "suppressed")), int(outcome == "queued"),
                               contact, binding, now))
                state.commit()
        finally:
            if state:
                state.close()
            conn.close()
