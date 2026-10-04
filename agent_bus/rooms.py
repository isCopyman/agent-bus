"""Shared room ledger, membership, mentions, asks, follows, and reads."""

import json
import os
import re
import sqlite3
import time

from .identity import (
    ensure_room,
    find_room,
    join_room,
    membership,
    name_key,
    require_contact,
    resolve_contact,
    validate_public_name,
)
from .inbox import _item_dict, _snapshot_attachments, _owed_rows

# An @ that starts a word (not the middle of an address like a@b).
_BODY_AT = re.compile(r"(?<![\w.@])@[^\s@`]+")

def _now():
    return time.time()


def _room_ref(room):
    return {"room": f"r{room['id']}", "name": room["name"],
            "archived": room["archived_at"] is not None}


def _require_member(conn, args, allow_archived=True):
    actor, error = require_contact(conn, args)
    if error:
        return None, None, None, error
    room = find_room(conn, getattr(args, "room", None))
    if not room:
        conn.rollback()
        return None, None, None, {"ok": False, "error": "unknown-room"}
    if not allow_archived and room["archived_at"] is not None:
        conn.rollback()
        return None, None, None, {"ok": False, "error": "room-archived"}
    member = membership(conn, room["id"], actor["contact_id"])
    if not member or member["left_at"] is not None:
        conn.rollback()
        return None, None, None, {"ok": False, "error": "not-room-member",
                                  "room": f"r{room['id']}"}
    return actor, room, member, None


def _room_contact(conn, room, token):
    token = token.strip()
    direct, direct_error = resolve_contact(conn, token)
    if direct and re.fullmatch(r"u[1-9][0-9]*", token, re.IGNORECASE):
        member = membership(conn, room["id"], direct["id"])
        if member and member["left_at"] is None:
            return direct, None
        return None, {"ok": False, "error": "mention-not-member", "target": token}
    try:
        _, key = name_key(token)
    except ValueError as exc:
        return None, {"ok": False, "error": "bad-mention", "detail": str(exc)}
    alias_rows = conn.execute(
        "SELECT c.* FROM room_members m JOIN contacts c ON c.id=m.contact_id "
        "WHERE m.room_id=? AND m.left_at IS NULL AND m.alias_key=? AND c.retired_at IS NULL",
        (room["id"], key)).fetchall()
    if len(alias_rows) == 1:
        return alias_rows[0], None
    name_rows = conn.execute(
        "SELECT c.* FROM room_members m JOIN contacts c ON c.id=m.contact_id "
        "WHERE m.room_id=? AND m.left_at IS NULL AND c.name_key=? AND c.retired_at IS NULL",
        (room["id"], key)).fetchall()
    candidates = {row["id"]: row for row in [*alias_rows, *name_rows]}
    if len(candidates) == 1:
        return next(iter(candidates.values())), None
    if len(candidates) > 1:
        return None, {"ok": False, "error": "ambiguous-contact", "target": token}
    return None, direct_error or {"ok": False, "error": "unknown-contact", "target": token}


def cmd_rooms(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    rows = conn.execute(
        "SELECT r.*,m.alias,m.follow_all,m.last_read_post_id,m.left_at,"
        "(SELECT COUNT(*) FROM room_posts p WHERE p.room_id=r.id AND p.id>m.last_read_post_id) unread "
        "FROM room_members m JOIN rooms r ON r.id=m.room_id "
        "WHERE m.contact_id=? ORDER BY r.id", (actor["contact_id"],)).fetchall()
    result = []
    for row in rows:
        info = _room_ref(row)
        info.update({"alias": row["alias"], "following": bool(row["follow_all"]),
                     "unread": row["unread"], "left": row["left_at"] is not None})
        result.append(info)
    conn.commit()
    return {"ok": True, "rooms": result}


def _room_info(conn, room):
    members = conn.execute(
        "SELECT c.id,c.display_name,c.retired_at,m.alias,m.follow_all,m.last_read_post_id,"
        "m.joined_at,m.left_at FROM room_members m JOIN contacts c ON c.id=m.contact_id "
        "WHERE m.room_id=? ORDER BY c.id", (room["id"],)).fetchall()
    return {"ok": True, **_room_ref(room), "members": [
        {"contact": f"u{row['id']}", "name": row["display_name"], "alias": row["alias"],
         "following": bool(row["follow_all"]), "last_read_post_id": row["last_read_post_id"],
         "joined_at": row["joined_at"], "left_at": row["left_at"],
         "retired": row["retired_at"] is not None} for row in members]}


def cmd_room(conn, args):
    if args.room_cmd == "create":
        actor, error = require_contact(conn, args)
        if error:
            return error
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        if find_room(conn, args.room):
            conn.rollback()
            return {"ok": False, "error": "room-name-taken"}
        try:
            room = ensure_room(conn, args.room, actor["contact_id"])
            join_room(conn, room, actor["contact_id"])
            # The owner UI human is a real, auditable room member. Keep active
            # local humans in every new room so ordinary UI posting needs no
            # separate enrol/add ceremony or membership bypass.
            humans = conn.execute(
                "SELECT DISTINCT c.id FROM contacts c "
                "JOIN contact_bindings b ON b.contact_id=c.id "
                "WHERE c.kind='human' AND c.retired_at IS NULL "
                "AND b.released_at IS NULL ORDER BY c.id"
            ).fetchall()
            for human in humans:
                join_room(conn, room, human["id"])
            for token in filter(None, (args.members or "").split(",")):
                contact, target_error = resolve_contact(conn, token.strip())
                if target_error:
                    raise ValueError(target_error["error"] + ": " + token)
                join_room(conn, room, contact["id"])
                conn.execute(
                    "INSERT INTO inbox_items(to_contact,kind,from_contact,body,room_id,created) "
                    "VALUES(?,'system',?,?,?,?)",
                    (contact["id"], actor["contact_id"],
                     f"added to room {room['name']}; use `bus read --room r{room['id']}`", room["id"], _now()))
            conn.commit()
            return {"ok": True, **_room_ref(room), "created": True}
        except (ValueError, sqlite3.IntegrityError) as exc:
            conn.rollback()
            return {"ok": False, "error": "room-create-failed", "detail": str(exc)}

    actor, room, member, error = _require_member(conn, args, allow_archived=args.room_cmd == "info")
    if error:
        return error
    if args.room_cmd == "info":
        result = _room_info(conn, room)
        conn.commit()
        return result
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if args.room_cmd == "add":
            contact, target_error = resolve_contact(conn, args.contact)
            if target_error:
                conn.rollback()
                return target_error
            join_room(conn, room, contact["id"], args.alias)
            conn.execute(
                "INSERT INTO inbox_items(to_contact,kind,from_contact,body,room_id,created) "
                "VALUES(?,'system',?,?,?,?)",
                (contact["id"], actor["contact_id"],
                 f"added to room {room['name']} by u{actor['contact_id']}; "
                 f"use `bus read --room r{room['id']}`", room["id"], _now()))
            result = {"ok": True, **_room_ref(room), "added": f"u{contact['id']}"}
        elif args.room_cmd == "alias":
            join_room(conn, room, actor["contact_id"], args.value)
            result = {"ok": True, **_room_ref(room), "alias": args.value}
        elif args.room_cmd == "rename":
            display, key = validate_public_name(args.value, "room name")
            conn.execute("UPDATE rooms SET name=?,name_key=? WHERE id=?", (display, key, room["id"]))
            room = conn.execute("SELECT * FROM rooms WHERE id=?", (room["id"],)).fetchone()
            result = {"ok": True, **_room_ref(room)}
        elif args.room_cmd == "archive":
            conn.execute("UPDATE rooms SET archived_at=? WHERE id=?", (_now(), room["id"]))
            result = {"ok": True, "room": f"r{room['id']}", "archived": True}
        elif args.room_cmd == "follow":
            conn.execute("UPDATE room_members SET follow_all=? WHERE room_id=? AND contact_id=?",
                         (0 if args.off else 1, room["id"], actor["contact_id"]))
            result = {"ok": True, **_room_ref(room), "following": not args.off}
        elif args.room_cmd == "leave":
            debts = [row for row in _owed_rows(conn, actor["contact_id"])
                     if row["kind"] == "mention" and row["room_id"] == room["id"]]
            pending = conn.execute(
                "SELECT * FROM inbox_items WHERE to_contact=? AND room_id=? AND kind='mention' "
                "AND needs_reply=1 AND acked_at IS NULL AND abandoned_at IS NULL",
                (actor["contact_id"], room["id"])).fetchall()
            if (debts or pending) and not args.force:
                conn.rollback()
                return {"ok": False, "error": "unresolved-room-asks",
                        "pending": len(pending), "owed": len(debts)}
            if args.force:
                for item in [*pending, *debts]:
                    conn.execute("UPDATE inbox_items SET abandoned_at=? WHERE id=?",
                                 (_now(), item["id"]))
                    if item["from_contact"]:
                        conn.execute(
                            "INSERT INTO inbox_items(to_contact,kind,from_contact,body,room_id,post_id,created) "
                            "VALUES(?,'system',?,?,?,?,?)",
                            (item["from_contact"], actor["contact_id"],
                             f"u{actor['contact_id']} left and abandoned ask {item['id']}",
                             room["id"], item["post_id"], _now()))
            conn.execute("UPDATE room_members SET left_at=? WHERE room_id=? AND contact_id=?",
                         (_now(), room["id"], actor["contact_id"]))
            result = {"ok": True, **_room_ref(room), "left": True,
                      "abandoned": len(pending) + len(debts) if args.force else 0}
        else:
            conn.rollback()
            return {"ok": False, "error": "unknown-room-command"}
        conn.commit()
        return result
    except (ValueError, sqlite3.IntegrityError) as exc:
        conn.rollback()
        return {"ok": False, "error": "room-update-failed", "detail": str(exc)}


def _parse_mentions(conn, room, actor_id, values):
    tokens = []
    for value in values:
        tokens.extend(part.strip() for part in value.split(",") if part.strip())
    ids = set()
    if any(token.casefold() == "all" for token in tokens):
        ids.update(row[0] for row in conn.execute(
            "SELECT contact_id FROM room_members WHERE room_id=? AND left_at IS NULL",
            (room["id"],)))
        tokens = [token for token in tokens if token.casefold() != "all"]
    for token in tokens:
        contact, error = _room_contact(conn, room, token)
        if error:
            return None, error
        ids.add(contact["id"])
    ids.discard(actor_id)
    return sorted(ids), None


def cmd_post(conn, args):
    actor, room, _, error = _require_member(conn, args, allow_archived=False)
    if error:
        return error
    mentions, mention_error = _parse_mentions(conn, room, actor["contact_id"], args.mention)
    if mention_error:
        conn.rollback()
        return mention_error
    if args.ask and not mentions:
        conn.rollback()
        return {"ok": False, "error": "ask-requires-mention"}
    if getattr(args, "urgent", False) and not mentions:
        conn.rollback()
        return {"ok": False, "error": "urgent-requires-mention"}
    if args.reply_to_post:
        original = conn.execute("SELECT room_id FROM room_posts WHERE id=?",
                                (args.reply_to_post,)).fetchone()
        if not original or original["room_id"] != room["id"]:
            conn.rollback()
            return {"ok": False, "error": "cross-room-reply"}
    try:
        attachments = _snapshot_attachments(args)
    except ValueError as exc:
        conn.rollback()
        return {"ok": False, "error": "attachment-not-found", "detail": str(exc)}
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    from .urgent import accept_urgent, receipt
    created = _now()
    urgent = accept_urgent(conn, actor["contact_id"], getattr(args, "urgent", False), created)
    cur = conn.execute(
        "INSERT INTO room_posts(room_id,from_contact,body,attachments,reply_to_post,created,urgent) "
        "VALUES(?,?,?,?,?,?,?)",
        (room["id"], actor["contact_id"], args.body, attachments,
         args.reply_to_post, created, urgent))
    post_id = cur.lastrowid
    snapshot = args.body
    if len(snapshot) > 2000:
        snapshot = (snapshot[:2000]
                    + f"\n[…truncated; use `bus read --room r{room['id']} --around {post_id}`]")
    for contact_id in mentions:
        conn.execute("INSERT INTO post_mentions(post_id,contact_id,needs_reply) VALUES(?,?,?)",
                     (post_id, contact_id, int(args.ask)))
        conn.execute(
            "INSERT INTO inbox_items(to_contact,kind,from_contact,body,attachments,needs_reply,"
            "room_id,post_id,created,urgent) VALUES(?,'mention',?,?,?,?,?,?,?,?)",
            (contact_id, actor["contact_id"], snapshot, attachments, int(args.ask),
             room["id"], post_id, created, urgent))
    followers = conn.execute(
        "SELECT contact_id FROM room_members WHERE room_id=? AND left_at IS NULL "
        "AND follow_all=1 AND contact_id!=?", (room["id"], actor["contact_id"])).fetchall()
    for follower in followers:
        contact_id = follower["contact_id"]
        if contact_id in mentions:
            continue
        pending = conn.execute(
            "SELECT * FROM inbox_items WHERE to_contact=? AND kind='follow' AND room_id=? "
            "AND acked_at IS NULL AND abandoned_at IS NULL AND claimed_at IS NULL ORDER BY id LIMIT 1",
            (contact_id, room["id"])).fetchone()
        if pending:
            count = int(pending["post_count"] or 1) + 1
            first = pending["first_post_id"] or pending["post_id"] or post_id
            conn.execute(
                "UPDATE inbox_items SET body=?,last_post_id=?,post_count=? WHERE id=?",
                (f"{room['name']} has {count} new posts since #{first}", post_id, count, pending["id"]))
        else:
            conn.execute(
                "INSERT INTO inbox_items(to_contact,kind,from_contact,body,room_id,post_id,"
                "first_post_id,last_post_id,post_count,created) VALUES(?,'follow',?,?,?,?,?,?,1,?)",
                (contact_id, actor["contact_id"], f"{room['name']} has a new post #{post_id}",
                 room["id"], post_id, post_id, post_id, _now()))
    conn.commit()
    out = {"ok": True, **_room_ref(room), "post": post_id,
           "mentions": [f"u{contact_id}" for contact_id in mentions], "ask": bool(args.ask)}
    receipt(out, getattr(args, "urgent", False), urgent)
    if mentions:
        try:
            presence = json.loads(os.environ.get("BUS_PRESENCE_SNAPSHOT", "{}"))
        except json.JSONDecodeError:
            presence = {}
        waiting = [f"u{contact_id}" for contact_id in mentions
                   if (presence.get(str(contact_id)) or {}).get("wait_active", False)]
        out["delivery_hint"] = ("post saved and directed to the mentioned contacts; "
                                "whether each picked it up shows in its delivery receipt")
        if waiting:
            out["wait_observed"] = waiting
            out["delivery_hint"] += f"; observed in recv wait and may pick it up soon: {', '.join(waiting)}"
    elif not args.mention and _BODY_AT.search(re.sub(r"`[^`]*`", "", args.body)):
        out["hint"] = ("body contains @… but no --mention; nobody was notified. "
                       "Add --mention uN to notify.")
    return out


def _post_dict(conn, row, actor_id):
    author = conn.execute("SELECT display_name,retired_at FROM contacts WHERE id=?",
                          (row["from_contact"],)).fetchone()
    mentions = conn.execute("SELECT contact_id,needs_reply FROM post_mentions WHERE post_id=?",
                            (row["id"],)).fetchall()
    mentioned = next((item for item in mentions if item["contact_id"] == actor_id), None)
    owed = False
    if mentioned and mentioned["needs_reply"]:
        owed = conn.execute(
            "SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM room_posts WHERE room_id=? "
            "AND reply_to_post=? AND from_contact=?)",
            (row["room_id"], row["id"], actor_id)).fetchone() is not None
    out = {"post": row["id"], "room": f"r{row['room_id']}",
           "from_contact": f"u{row['from_contact']}",
           "from": author["display_name"] + (" (retired)" if author["retired_at"] else ""),
           "body": row["body"], "created": row["created"],
           "urgent": bool(row["urgent"]),
           "mentioned_me": mentioned is not None, "owed_by_me": owed}
    asked = [item for item in mentions if item["needs_reply"]]
    if asked:
        replied = sum(1 for item in asked if conn.execute(
            "SELECT 1 FROM room_posts WHERE room_id=? AND reply_to_post=? "
            "AND from_contact=? LIMIT 1",
            (row["room_id"], row["id"], item["contact_id"])).fetchone())
        out["ask_progress"] = {"replied": replied, "total": len(asked)}
    if row["reply_to_post"]:
        out["reply_to_post"] = row["reply_to_post"]
    if row["attachments"]:
        out["attachments"] = json.loads(row["attachments"])
    return out


def cmd_read(conn, args):
    from .history import read_history_migration
    migration = read_history_migration(args)
    if migration:
        return migration
    if not args.room:
        return {"ok": False, "error": "room-required",
                "detail": "read requires --room; use history to query past records"}
    actor, room, member, error = _require_member(conn, args, allow_archived=True)
    if error:
        return error
    limit = max(1, min(args.limit if args.limit is not None else 50, 200))
    rows = conn.execute("SELECT * FROM room_posts WHERE room_id=? AND id>? "
                        "ORDER BY id LIMIT ?",
                        (room["id"], member["last_read_post_id"], limit)).fetchall()
    advance_to = rows[-1]["id"] if rows else None
    conn.commit()
    result = {"ok": True, **_room_ref(room),
              "posts": [_post_dict(conn, row, actor["contact_id"]) for row in rows]}
    if advance_to is not None:
        result["advance_to"] = advance_to
        result["mark_read"] = {"room": f"r{room['id']}", "post": advance_to}
    return result


def ui_mark_read(conn, args):
    """A human saw a room up to a post in the web UI: advance their cursor and ACK
    their mentions up to it. Reading is not replying, so reply debt is untouched.
    Identity, membership and the cutoff are checked inside the write transaction."""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    actor, room, _, error = _require_member(conn, args, allow_archived=True)
    if error:
        return error
    if actor["kind"] != "human":
        conn.rollback()
        return {"ok": False, "error": "human-required"}
    exists = conn.execute("SELECT 1 FROM room_posts WHERE room_id=? AND id=?",
                          (room["id"], args.post)).fetchone()
    if not exists:
        conn.rollback()
        return {"ok": False, "error": "post-not-in-room"}
    conn.execute("UPDATE room_members SET last_read_post_id=MAX(last_read_post_id,?) "
                 "WHERE room_id=? AND contact_id=?",
                 (args.post, room["id"], actor["contact_id"]))
    acked = conn.execute(
        "UPDATE inbox_items SET acked_at=?,lease_until=NULL WHERE to_contact=? AND kind='mention' "
        "AND room_id=? AND post_id<=? AND acked_at IS NULL AND abandoned_at IS NULL",
        (_now(), actor["contact_id"], room["id"], args.post)).rowcount
    cursor = conn.execute("SELECT last_read_post_id FROM room_members WHERE room_id=? AND contact_id=?",
                          (room["id"], actor["contact_id"])).fetchone()[0]
    conn.commit()
    return {"ok": True, "room": f"r{room['id']}", "last_read_post_id": cursor, "acked": acked}


def cmd_mark_read(conn, args):
    actor, room, member, error = _require_member(conn, args, allow_archived=True)
    if error:
        return error
    exists = conn.execute("SELECT 1 FROM room_posts WHERE room_id=? AND id=?",
                          (room["id"], args.post)).fetchone()
    if not exists:
        conn.rollback()
        return {"ok": False, "error": "post-not-in-room"}
    conn.execute("UPDATE room_members SET last_read_post_id=MAX(last_read_post_id,?) "
                 "WHERE room_id=? AND contact_id=?",
                 (args.post, room["id"], actor["contact_id"]))
    conn.commit()
    return {"ok": True, "room": f"r{room['id']}", "last_read_post_id": args.post}
