"""Contact identity, bindings, naming, claims, and legacy enrollment."""

import json
import os
import re
import sqlite3
import time
import unicodedata

MIN_SESSION_PREFIX = 6


_CONTACT_RE = re.compile(r"^u([1-9][0-9]*)$", re.IGNORECASE)
_ROOM_RE = re.compile(r"^r([1-9][0-9]*)$", re.IGNORECASE)
_RESERVED_RE = re.compile(r"^[ur][0-9]+$", re.IGNORECASE)
_RESERVED_NAMES = {"all", "human"}


def now():
    return time.time()


def name_key(value):
    value = (value or "").strip()
    if not value:
        raise ValueError("name must not be empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("name must not contain control characters")
    return value, unicodedata.normalize("NFKC", value).casefold()


def validate_public_name(value, kind="name"):
    value, key = name_key(value)
    if key in _RESERVED_NAMES or _RESERVED_RE.fullmatch(key):
        raise ValueError(f"{kind} '{value}' is reserved")
    return value, key


def session_arg(args):
    return getattr(args, "session", None) or os.environ.get("BUS_SESSION")


def session_matches(bound, supplied):
    return bool(bound and supplied and len(supplied) >= MIN_SESSION_PREFIX
                and (bound.startswith(supplied) or supplied.startswith(bound)))


def binding_matches(conn, supplied, active_only=True):
    if not supplied or len(supplied) < MIN_SESSION_PREFIX:
        return []
    where = "WHERE b.released_at IS NULL" if active_only else ""
    rows = conn.execute(
        "SELECT b.id AS binding_id,b.credential,b.contact_id,b.bound_at,"
        "b.released_at,b.release_reason,c.* FROM contact_bindings b "
        "JOIN contacts c ON c.id=b.contact_id " + where + " ORDER BY b.id DESC"
    ).fetchall()
    # Explicit re-enrollment retains historical bindings. Only the newest
    # generation of each exact credential participates in authentication;
    # distinct credentials still participate in prefix ambiguity checks.
    latest = {}
    for row in rows:
        latest.setdefault(row["credential"], row)
    return [row for row in latest.values() if session_matches(row["credential"], supplied)]


def actor_error(conn, args):
    supplied = session_arg(args)
    if not supplied or len(supplied) < MIN_SESSION_PREFIX:
        return {"ok": False, "error": "session-required",
                "detail": f"--session must contain at least {MIN_SESSION_PREFIX} characters"}
    all_matches = binding_matches(conn, supplied, active_only=False)
    if len(all_matches) > 1:
        return {"ok": False, "error": "session-ambiguous",
                "detail": "session prefix matches more than one binding; use a longer prefix"}
    if len(all_matches) == 1 and all_matches[0]["released_at"] is None:
        if all_matches[0]["retired_at"] is not None:
            return {"ok": False, "error": "contact-retired",
                    "contact": f"u{all_matches[0]['contact_id']}"}
        return None
    if all_matches:
        return {"ok": False, "error": "session-released",
                "detail": "this session binding was released; use a new current session to claim, "
                          "or explicitly authorized `whoami --reenroll --user-approved` for a fresh contact"}
    return {"ok": False, "error": "not-enrolled",
            "hint": "run `bus whoami --session <current-session-id>` first"}


def require_contact(conn, args):
    error = actor_error(conn, args)
    if error:
        return None, error
    row = binding_matches(conn, session_arg(args), active_only=True)[0]
    conn.execute("UPDATE contacts SET last_seen=? WHERE id=?", (now(), row["contact_id"]))
    return row, None


def public_contact(row):
    contact_id = row["contact_id"] if "contact_id" in row.keys() else row["id"]
    return {"contact": f"u{contact_id}", "name": row["display_name"],
            "name_source": row["name_source"],
            "kind": row["kind"], "harness": row["harness"],
            "machine": row["machine_name"], "session_title": row["session_title"],
            "title_observed_at": row["title_observed_at"],
            "cwd": row["cwd_label"], "last_activity_at": row["last_seen"],
            "retired": row["retired_at"] is not None}


def _default_name(args):
    harness = getattr(args, "client_harness", None) or "agent"
    cwd = getattr(args, "client_cwd_label", None) or "workspace"
    safe_cwd = "-".join(cwd.strip().split()) or "workspace"
    return f"{harness}·{safe_cwd}"


def enroll(conn, args, desired_name=None, kind="agent"):
    supplied = session_arg(args)
    reenroll = getattr(args, "reenroll", False)
    if reenroll and not getattr(args, "user_approved", False):
        return None, {"ok": False, "error": "reenroll-authorization-required",
                      "hint": "obtain explicit user permission, then pass --user-approved"}
    if not supplied or len(supplied) < MIN_SESSION_PREFIX:
        return None, {"ok": False, "error": "session-required",
                      "detail": f"--session must contain at least {MIN_SESSION_PREFIX} characters"}
    conn.execute("BEGIN IMMEDIATE")
    all_matches = binding_matches(conn, supplied, active_only=False)
    if len(all_matches) == 1 and all_matches[0]["released_at"] is None:
        conn.commit()
        return all_matches[0], None
    if len(all_matches) > 1:
        conn.rollback()
        return None, {"ok": False, "error": "session-ambiguous"}
    previous = all_matches[0] if all_matches else None
    if previous and not reenroll:
        conn.rollback()
        return None, {"ok": False, "error": "session-released",
                      "hint": "use a new session to claim, or authorized whoami --reenroll for a fresh contact"}
    if previous and supplied != previous["credential"]:
        conn.rollback()
        return None, {"ok": False, "error": "full-session-required",
                      "hint": "re-enrollment requires the exact full runtime session ID, not a prefix"}
    title = getattr(args, "client_session_title", None)
    if title:
        try:
            title, _ = name_key(title)
        except ValueError:
            title = None
    if desired_name:
        source = "manual"
        initial = desired_name
    elif title:
        try:
            validate_public_name(title, "display name")
            source = "title_seed"
            initial = title
        except ValueError:
            source = "fallback"
            initial = _default_name(args)
    else:
        source = "fallback"
        initial = _default_name(args)
    display, key = validate_public_name(initial, "display name")
    t = now()
    cur = conn.execute(
        "INSERT INTO contacts(kind,display_name,name_key,name_source,harness,machine_name,"
        "cwd_label,session_title,title_observed_at,created,last_seen) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (kind, display, key, source, getattr(args, "client_harness", None),
         getattr(args, "client_machine_name", None), getattr(args, "client_cwd_label", None),
         title, t if title else None, t, t))
    contact_id = cur.lastrowid
    binding = conn.execute(
        "INSERT INTO contact_bindings(credential,contact_id,bound_at) VALUES(?,?,?)",
        (supplied, contact_id, t))
    if previous:
        conn.execute(
            "INSERT INTO claim_audit(contact_id,at,old_binding_id,new_binding_id,method) "
            "VALUES(?,?,?,?,?)",
            (contact_id, t, previous["binding_id"], binding.lastrowid, "reenroll_user_approved"))
    if title:
        _record_title(conn, contact_id, title, t)
    conn.commit()
    row = conn.execute(
        "SELECT b.id AS binding_id,b.credential,b.contact_id,b.bound_at,b.released_at,"
        "b.release_reason,c.* FROM contact_bindings b JOIN contacts c ON c.id=b.contact_id "
        "WHERE b.id=?", (binding.lastrowid,)).fetchone()
    return row, None


def _record_title(conn, contact_id, title, observed_at=None):
    if not title or not title.strip():
        return
    try:
        title, key = name_key(title)
    except ValueError:
        return
    observed_at = observed_at or now()
    conn.execute(
        "INSERT INTO contact_title_history(contact_id,title,title_key,observed_at) "
        "VALUES(?,?,?,?) ON CONFLICT(contact_id,title_key) DO UPDATE SET "
        "title=excluded.title,observed_at=excluded.observed_at",
        (contact_id, title, key, observed_at),
    )
    conn.execute(
        "DELETE FROM contact_title_history WHERE contact_id=? AND title_key NOT IN "
        "(SELECT title_key FROM contact_title_history WHERE contact_id=? "
        "ORDER BY observed_at DESC,title_key DESC LIMIT 10)",
        (contact_id, contact_id),
    )


def _refresh_metadata(conn, row, args):
    title = getattr(args, "client_session_title", None)
    t = now()
    updates = {
        "harness": getattr(args, "client_harness", None),
        "machine_name": getattr(args, "client_machine_name", None),
        "cwd_label": getattr(args, "client_cwd_label", None),
    }
    if title:
        try:
            title, _ = name_key(title)
        except ValueError:
            title = None
    if title:
        updates.update({"session_title": title, "title_observed_at": t})
        _record_title(conn, row["contact_id"], title, t)
        if row["name_source"] == "fallback":
            try:
                display, key = validate_public_name(title, "display name")
            except ValueError:
                pass
            else:
                updates.update({"display_name": display, "name_key": key,
                                "name_source": "title_seed"})
    assignments = ",".join(f"{column}=?" for column in updates)
    conn.execute(f"UPDATE contacts SET {assignments} WHERE id=?",
                 [*updates.values(), row["contact_id"]])
    return conn.execute(
        "SELECT b.id AS binding_id,b.credential,b.contact_id,b.bound_at,b.released_at,"
        "b.release_reason,c.* FROM contact_bindings b JOIN contacts c ON c.id=b.contact_id "
        "WHERE b.id=?", (row["binding_id"],)).fetchone()


def cmd_whoami(conn, args):
    if getattr(args, "reenroll", False) and not getattr(args, "user_approved", False):
        return {"ok": False, "error": "reenroll-authorization-required",
                "hint": "obtain explicit user permission, then pass --user-approved"}
    row, error = require_contact(conn, args)
    enrolled = False
    if error and (error.get("error") == "not-enrolled" or
                  (error.get("error") == "session-released" and getattr(args, "reenroll", False))):
        row, error = enroll(conn, args, getattr(args, "name", None),
                            "human" if getattr(args, "human", False) else "agent")
        enrolled = error is None
    if error:
        return error
    row = _refresh_metadata(conn, row, args)
    conn.commit()
    return {"ok": True, "enrolled": enrolled, **public_contact(row), "binding": "active"}


def cmd_name(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    try:
        display, key = validate_public_name(args.new_name, "display name")
    except ValueError as exc:
        conn.rollback()
        return {"ok": False, "error": "bad-name", "detail": str(exc)}
    conn.execute("UPDATE contacts SET display_name=?,name_key=?,name_source='manual' WHERE id=?",
                 (display, key, actor["contact_id"]))
    conn.commit()
    return {"ok": True, "contact": f"u{actor['contact_id']}", "name": display}


def _presence_snapshot():
    try:
        value = json.loads(os.environ.get("BUS_PRESENCE_SNAPSHOT", "{}"))
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}


def _common_rooms(conn, actor_id, contact_id):
    if actor_id is None:
        return []
    rows = conn.execute(
        "SELECT r.id,r.name,theirs.alias FROM room_members mine "
        "JOIN room_members theirs ON theirs.room_id=mine.room_id "
        "JOIN rooms r ON r.id=mine.room_id "
        "WHERE mine.contact_id=? AND theirs.contact_id=? "
        "AND mine.left_at IS NULL AND theirs.left_at IS NULL ORDER BY r.id",
        (actor_id, contact_id),
    ).fetchall()
    return [{"room": f"r{row['id']}", "name": row["name"], "alias": row["alias"]}
            for row in rows]


def contact_card(conn, row, actor_id=None, match_reason=None):
    card = public_contact(row)
    contact_id = row["contact_id"] if "contact_id" in row.keys() else row["id"]
    card["created_at"] = row["created"]
    card["common_rooms"] = _common_rooms(conn, actor_id, contact_id)
    binding = conn.execute(
        "SELECT 1 FROM contact_bindings WHERE contact_id=? AND released_at IS NULL",
        (contact_id,),
    ).fetchone()
    card["binding"] = "active" if binding else "released"
    if row["retired_at"] is not None:
        card["binding"] = "retired"
    presence = _presence_snapshot().get(str(contact_id), {})
    card["wait_active"] = bool(presence.get("wait_active", False))
    card["last_wait_ended_at"] = presence.get("last_wait_ended_at")
    if match_reason:
        card["match_reason"] = sorted(set(match_reason))
    return card


def cmd_contacts(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    if getattr(args, "history", None):
        match = _CONTACT_RE.fullmatch(args.history)
        if not match:
            conn.rollback()
            return {"ok": False, "error": "bad-contact", "target": args.history}
        contact_id = int(match.group(1))
        audit = conn.execute(
            "SELECT id,at,old_binding_id,new_binding_id,method FROM claim_audit "
            "WHERE contact_id=? ORDER BY id", (contact_id,)).fetchall()
        conn.commit()
        return {"ok": True, "contact": f"u{contact_id}",
                "history": [dict(row) for row in audit]}
    include_retired = bool(getattr(args, "all", False))
    rows = conn.execute(
        "SELECT * FROM contacts " + ("" if include_retired else "WHERE retired_at IS NULL ")
        + "ORDER BY id"
    ).fetchall()
    query = getattr(args, "find", None)
    if query:
        try:
            _, query_key = name_key(query)
        except ValueError as exc:
            conn.rollback()
            return {"ok": False, "error": "bad-query", "detail": str(exc)}
        matches = []
        for row in rows:
            reasons = []
            current_title_key = None
            if query_key in row["name_key"]:
                reasons.append("name")
            if row["session_title"]:
                _, current_title_key = name_key(row["session_title"])
                if query_key in current_title_key:
                    reasons.append("session_title")
            past = conn.execute(
                "SELECT title FROM contact_title_history WHERE contact_id=? "
                "AND instr(title_key,?)>0 AND (? IS NULL OR title_key!=?) "
                "ORDER BY observed_at DESC",
                (row["id"], query_key, current_title_key, current_title_key),
            ).fetchall()
            if past:
                reasons.append("past_title")
            aliases = conn.execute(
                "SELECT r.id FROM room_members m JOIN rooms r ON r.id=m.room_id "
                "WHERE m.contact_id=? AND m.left_at IS NULL AND m.alias_key IS NOT NULL "
                "AND instr(m.alias_key,?)>0 ORDER BY r.id",
                (row["id"], query_key),
            ).fetchall()
            reasons.extend(f"room_alias:r{alias['id']}" for alias in aliases)
            if reasons:
                matches.append(contact_card(conn, row, actor["contact_id"], reasons))
        conn.commit()
        return {"ok": True, "self": f"u{actor['contact_id']}",
                "query": query, "contacts": matches}
    conn.commit()
    return {"ok": True, "self": f"u{actor['contact_id']}",
            "contacts": [contact_card(conn, row, actor["contact_id"]) for row in rows]}


def _resolution_error(conn, token, actor_id, rows, reasons, unknown=False):
    by_id = {row["id"]: row for row in rows}
    return {
        "ok": False,
        "error": "unknown-contact" if unknown else "ambiguous-contact",
        "target": token,
        "candidates": [contact_card(conn, row, actor_id, reasons.get(row["id"], []))
                       for row in by_id.values()],
    }


def resolve_contact(conn, token, room_name=None, active_only=True, actor_id=None):
    token = (token or "").strip()
    match = _CONTACT_RE.fullmatch(token)
    retired = "AND c.retired_at IS NULL" if active_only else ""
    if match:
        row = conn.execute("SELECT c.* FROM contacts c WHERE c.id=? " + retired,
                           (int(match.group(1)),)).fetchone()
        return row, None if row else {"ok": False, "error": "unknown-contact", "target": token}
    try:
        _, key = name_key(token)
    except ValueError as exc:
        return None, {"ok": False, "error": "bad-target", "detail": str(exc)}
    if room_name:
        room = find_room(conn, room_name, active_only=True)
        if not room:
            return None, {"ok": False, "error": "unknown-room", "room": room_name}
        if actor_id is not None:
            mine = membership(conn, room["id"], actor_id)
            if not mine or mine["left_at"] is not None:
                return None, {"ok": False, "error": "not-room-member",
                              "room": f"r{room['id']}"}
        alias_rows = conn.execute(
            "SELECT c.* FROM room_members m JOIN contacts c ON c.id=m.contact_id "
            "WHERE m.room_id=? AND m.left_at IS NULL AND m.alias_key=? " + retired,
            (room["id"], key)).fetchall()
        if len(alias_rows) == 1:
            return alias_rows[0], None

    alias_rows = []
    if room_name is None and actor_id is not None:
        alias_rows = conn.execute(
            "SELECT c.*,mine.room_id AS match_room_id FROM room_members mine "
            "JOIN room_members theirs ON theirs.room_id=mine.room_id "
            "JOIN contacts c ON c.id=theirs.contact_id "
            "WHERE mine.contact_id=? AND mine.left_at IS NULL "
            "AND theirs.left_at IS NULL AND theirs.alias_key=? " + retired,
            (actor_id, key)).fetchall()
    name_rows = conn.execute("SELECT c.* FROM contacts c WHERE c.name_key=? " + retired,
                             (key,)).fetchall()
    all_rows = [*alias_rows, *name_rows]
    if not all_rows:
        return None, _resolution_error(conn, token, actor_id, [], {}, unknown=True)
    candidate_ids = {row["id"] for row in all_rows}
    if len(candidate_ids) == 1:
        return all_rows[0], None
    reasons = {}
    for row in alias_rows:
        reasons.setdefault(row["id"], []).append(f"common_room_alias:r{row['match_room_id']}")
    for row in name_rows:
        reasons.setdefault(row["id"], []).append("name")
    return None, _resolution_error(conn, token, actor_id, all_rows, reasons)


def find_room(conn, token, active_only=False):
    token = (token or "").strip()
    match = _ROOM_RE.fullmatch(token)
    if match:
        row = conn.execute("SELECT * FROM rooms WHERE id=?", (int(match.group(1)),)).fetchone()
    else:
        try:
            _, key = name_key(token)
        except ValueError:
            return None
        row = conn.execute(
            "SELECT * FROM rooms WHERE name_key=? AND archived_at IS NULL", (key,)).fetchone()
    if active_only and row is not None and row["archived_at"] is not None:
        return None
    return row


def ensure_room(conn, name, creator_id):
    room = find_room(conn, name)
    if room:
        return room
    display, key = validate_public_name(name, "room name")
    cur = conn.execute("INSERT INTO rooms(name,name_key,created_by,created) VALUES(?,?,?,?)",
                       (display, key, creator_id, now()))
    return conn.execute("SELECT * FROM rooms WHERE id=?", (cur.lastrowid,)).fetchone()


def membership(conn, room_id, contact_id):
    return conn.execute("SELECT * FROM room_members WHERE room_id=? AND contact_id=?",
                        (room_id, contact_id)).fetchone()


def join_room(conn, room, contact_id, alias=None):
    alias_display = alias_key = None
    if alias:
        alias_display, alias_key = validate_public_name(alias, "alias")
    current = membership(conn, room["id"], contact_id)
    if current:
        if current["left_at"] is None:
            if alias is not None:
                conn.execute("UPDATE room_members SET alias=?,alias_key=? "
                             "WHERE room_id=? AND contact_id=?",
                             (alias_display, alias_key, room["id"], contact_id))
        else:
            conn.execute("UPDATE room_members SET alias=?,alias_key=?,left_at=NULL,joined_at=? "
                         "WHERE room_id=? AND contact_id=?",
                         (alias_display, alias_key, now(), room["id"], contact_id))
    else:
        conn.execute("INSERT INTO room_members(room_id,contact_id,alias,alias_key,joined_at) "
                     "VALUES(?,?,?,?,?)",
                     (room["id"], contact_id, alias_display, alias_key, now()))


def validate_legacy_actor(conn, actor, project, claimed_role):
    if not project or not claimed_role:
        return None
    room = find_room(conn, project)
    if not room:
        return {"ok": False, "error": "unknown-room", "room": project}
    member = membership(conn, room["id"], actor["contact_id"])
    if (not member or member["left_at"] is not None or not member["alias"]
            or member["alias"].casefold() != claimed_role.strip().casefold()):
        return {"ok": False, "error": "session-mismatch",
                "detail": "--as/--from does not match the current contact's room alias"}
    return None


def contact_is_empty(conn, contact_id):
    checks = [
        ("SELECT 1 FROM inbox_items WHERE to_contact=? OR from_contact=? LIMIT 1",
         (contact_id, contact_id)),
        ("SELECT 1 FROM room_members WHERE contact_id=? LIMIT 1", (contact_id,)),
        ("SELECT 1 FROM room_posts WHERE from_contact=? LIMIT 1", (contact_id,)),
        # A recovered contact is not a disposable enrollment placeholder.
        ("SELECT 1 FROM claim_audit WHERE contact_id=? LIMIT 1", (contact_id,)),
    ]
    return all(conn.execute(sql, params).fetchone() is None for sql, params in checks)


def claim_contact(conn, args, target_id, method):
    supplied = session_arg(args)
    if not supplied or len(supplied) < MIN_SESSION_PREFIX:
        return {"ok": False, "error": "session-required"}
    conn.execute("BEGIN IMMEDIATE")
    target = conn.execute("SELECT * FROM contacts WHERE id=? AND retired_at IS NULL",
                          (target_id,)).fetchone()
    if not target:
        conn.rollback()
        return {"ok": False, "error": "unknown-contact", "contact": f"u{target_id}"}
    all_current_matches = binding_matches(conn, supplied, active_only=False)
    if len(all_current_matches) > 1:
        conn.rollback()
        return {"ok": False, "error": "session-ambiguous"}
    if all_current_matches and all_current_matches[0]["released_at"] is not None:
        conn.rollback()
        return {"ok": False, "error": "session-released",
                "detail": "the claiming session credential was already released"}
    current = all_current_matches[0] if all_current_matches else None
    credential = current["credential"] if current else supplied
    if current and current["contact_id"] == target_id:
        conn.commit()
        return {"ok": True, "contact": f"u{target_id}", "claimed": False}
    if current and not contact_is_empty(conn, current["contact_id"]):
        conn.rollback()
        return {"ok": False, "error": "current-contact-not-empty",
                "hint": "retire the current contact first or keep the identities separate"}
    if method == "proof_session":
        old = binding_matches(conn, getattr(args, "proof_session", None), active_only=True)
        if len(old) != 1 or old[0]["contact_id"] != target_id:
            conn.rollback()
            return {"ok": False, "error": "invalid-claim-proof"}
    old_binding = conn.execute(
        "SELECT * FROM contact_bindings WHERE contact_id=? AND released_at IS NULL",
        (target_id,)).fetchone()
    t = now()
    if old_binding:
        conn.execute("UPDATE contact_bindings SET released_at=?,release_reason='claim' WHERE id=?",
                     (t, old_binding["id"]))
    conn.execute("UPDATE inbox_items SET claimed_at=NULL,lease_until=NULL "
                 "WHERE to_contact=? AND acked_at IS NULL AND abandoned_at IS NULL",
                 (target_id,))
    if current:
        conn.execute("DELETE FROM contact_bindings WHERE id=?", (current["binding_id"],))
        conn.execute("DELETE FROM contacts WHERE id=?", (current["contact_id"],))
    cur = conn.execute("INSERT INTO contact_bindings(credential,contact_id,bound_at) VALUES(?,?,?)",
                       (credential, target_id, t))
    conn.execute("INSERT INTO claim_audit(contact_id,at,old_binding_id,new_binding_id,method) "
                 "VALUES(?,?,?,?,?)",
                 (target_id, t, old_binding["id"] if old_binding else None,
                  cur.lastrowid, method))
    conn.commit()
    return {"ok": True, "contact": f"u{target_id}", "claimed": True, "method": method}


def cmd_claim(conn, args):
    match = _CONTACT_RE.fullmatch(args.contact)
    if not match:
        return {"ok": False, "error": "bad-contact", "target": args.contact}
    if not args.user_approved and not args.proof_session:
        return {"ok": False, "error": "claim-authorization-required",
                "hint": "use --user-approved only after explicit user authorization"}
    return claim_contact(conn, args, int(match.group(1)),
                         "proof_session" if args.proof_session else "user_approved")


def cmd_register(conn, args):
    actor, error = require_contact(conn, args)
    room = find_room(conn, args.project) if args.project else None
    target = None
    if room:
        try:
            _, alias_key = name_key(args.role)
        except ValueError:
            alias_key = None
        if alias_key:
            target = conn.execute(
                "SELECT c.* FROM room_members m JOIN contacts c ON c.id=m.contact_id "
                "WHERE m.room_id=? AND m.left_at IS NULL AND m.alias_key=?",
                (room["id"], alias_key)).fetchone()
    if error and error.get("error") == "not-enrolled":
        if target and not args.takeover:
            return {"ok": False, "error": "role-taken"}
        if target and args.takeover:
            result = claim_contact(conn, args, target["id"], "user_approved")
            if not result.get("ok"):
                return result
            actor, error = require_contact(conn, args)
        else:
            actor, error = enroll(conn, args, args.role)
    if error:
        return error
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        room = ensure_room(conn, args.project, actor["contact_id"])
        _, alias_key = name_key(args.role)
        occupied = conn.execute(
            "SELECT c.* FROM room_members m JOIN contacts c ON c.id=m.contact_id "
            "WHERE m.room_id=? AND m.left_at IS NULL AND m.alias_key=?",
            (room["id"], alias_key),
        ).fetchone()
        if occupied and occupied["id"] != actor["contact_id"]:
            conn.rollback()
            return {"ok": False, "error": "role-taken"}
        join_room(conn, room, actor["contact_id"], args.role)
        conn.commit()
    except (ValueError, sqlite3.IntegrityError) as exc:
        conn.rollback()
        return {"ok": False, "error": "bad-legacy-registration", "detail": str(exc)}
    return {"ok": True, "project": args.project, "role": args.role,
            "contact": f"u{actor['contact_id']}", "session_bound": True,
            "deprecated": "bus whoami; bus room create/add/alias"}


def cmd_ls(conn, args):
    rooms = conn.execute("SELECT * FROM rooms ORDER BY id").fetchall() if args.all else [find_room(conn, args.project)]
    identities = []
    for room in [room for room in rooms if room]:
        members = conn.execute(
            "SELECT c.*,m.alias FROM room_members m JOIN contacts c ON c.id=m.contact_id "
            "WHERE m.room_id=? AND m.left_at IS NULL ORDER BY m.alias,c.id", (room["id"],)).fetchall()
        for member in members:
            pending = conn.execute("SELECT COUNT(*) FROM inbox_items WHERE to_contact=? "
                                   "AND acked_at IS NULL AND abandoned_at IS NULL",
                                   (member["id"],)).fetchone()[0]
            identities.append({"project": room["name"], "role": member["alias"] or member["display_name"],
                               "instance": f"u{member['id']}", "explicitly_left": False,
                               "last_activity_at": member["last_seen"], "pending": pending,
                               "leased": 0, "owed": 0})
    conn.commit()
    return {"ok": True, "project": "*" if args.all else args.project,
            "identities": identities, "deprecated": "bus room info <room>"}


def cmd_legacy_exit(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    conn.commit()
    replacement = "bus room leave <room>" if args.cmd == "leave" else "bus retire"
    return {"ok": False, "error": "deprecated-command", "deprecated": replacement,
            "detail": f"`bus {args.cmd}` is ambiguous in the contact model"}


def _unresolved_requests(conn, contact_id):
    from .inbox import _owed_rows
    pending = conn.execute(
        "SELECT * FROM inbox_items WHERE to_contact=? AND needs_reply=1 "
        "AND acked_at IS NULL AND abandoned_at IS NULL ORDER BY id", (contact_id,)).fetchall()
    return pending, _owed_rows(conn, contact_id)


def _force_release_requests(conn, contact_id, reason):
    pending, owed = _unresolved_requests(conn, contact_id)
    t = now()
    conn.execute("UPDATE inbox_items SET claimed_at=NULL,lease_until=NULL "
                 "WHERE to_contact=? AND acked_at IS NULL AND abandoned_at IS NULL",
                 (contact_id,))
    seen = set()
    for item in [*pending, *owed]:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        conn.execute("UPDATE inbox_items SET abandoned_at=? WHERE id=?", (t, item["id"]))
        if item["from_contact"]:
            conn.execute(
                "INSERT INTO inbox_items(to_contact,kind,from_contact,body,room_id,post_id,created) "
                "VALUES(?,'system',?,?,?,?,?)",
                (item["from_contact"], contact_id,
                 f"request {item['id']} was abandoned because u{contact_id} {reason}",
                 item["room_id"], item["post_id"], t))
    return {"pending_abandoned": len(pending), "owed_abandoned": len(owed)}


def cmd_retire(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    pending, owed = _unresolved_requests(conn, actor["contact_id"])
    if (pending or owed) and not args.force:
        conn.rollback()
        return {"ok": False, "error": "unresolved-requests",
                "pending": len(pending), "owed": len(owed)}
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    effects = _force_release_requests(conn, actor["contact_id"], "retired") if args.force else {
        "pending_abandoned": 0, "owed_abandoned": 0}
    t = now()
    conn.execute("UPDATE room_members SET left_at=COALESCE(left_at,?) WHERE contact_id=?",
                 (t, actor["contact_id"]))
    conn.execute("UPDATE contact_bindings SET released_at=?,release_reason='retire' "
                 "WHERE contact_id=? AND released_at IS NULL", (t, actor["contact_id"]))
    conn.execute("UPDATE contacts SET retired_at=?,last_seen=? WHERE id=?",
                 (t, t, actor["contact_id"]))
    conn.execute("UPDATE inbox_items SET claimed_at=NULL,lease_until=NULL,"
                 "acked_at=COALESCE(acked_at,?) WHERE to_contact=? AND needs_reply=0 "
                 "AND abandoned_at IS NULL", (t, actor["contact_id"]))
    conn.commit()
    return {"ok": True, "contact": f"u{actor['contact_id']}", "retired": True,
            "forced": bool(args.force), "release_effects": effects}


def _eject_match(conn, target):
    supplied = target.split(":", 1)[-1]
    matches = binding_matches(conn, supplied, active_only=True)
    return matches


def cmd_eject(conn, args):
    resolved = []
    issues = []
    for target in args.target:
        matches = _eject_match(conn, target)
        if len(matches) != 1:
            issues.append({"target": target,
                           "error": "not-found" if not matches else "ambiguous"})
            continue
        row = matches[0]
        pending, owed = _unresolved_requests(conn, row["contact_id"])
        resolved.append({"target": target, "contact": f"u{row['contact_id']}",
                         "name": row["display_name"], "pending_requests": len(pending),
                         "owed": len(owed), "_binding": row["binding_id"],
                         "_contact": row["contact_id"]})
    if issues:
        return {"ok": False, "error": "target-resolution-failed", "issues": issues,
                "note": "nothing was ejected"}
    public = [{k: v for k, v in item.items() if not k.startswith("_")} for item in resolved]
    if not args.confirm:
        return {"ok": True, "action": "preview", "would_eject": public}
    conn.execute("BEGIN IMMEDIATE")
    for item in resolved:
        item["release_effects"] = _force_release_requests(
            conn, item["_contact"], "was ejected by the user")
        conn.execute("UPDATE contact_bindings SET released_at=?,release_reason='eject' "
                     "WHERE id=? AND released_at IS NULL", (now(), item["_binding"]))
    conn.commit()
    return {"ok": True, "action": "ejected", "count": len(resolved),
            "ejected": [{k: v for k, v in item.items() if not k.startswith("_")}
                         for item in resolved]}
