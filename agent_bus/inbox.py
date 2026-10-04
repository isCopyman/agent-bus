"""Contact inbox, direct-message delivery, debts, and retention."""

import hashlib
import json
import os
import shutil
import time

from .identity import (
    find_room,
    membership,
    require_contact,
    resolve_contact,
    validate_legacy_actor,
)


def _now():
    return time.time()


def _contact_label(conn, contact_id, room_name=None):
    if contact_id is None:
        return None
    if room_name:
        room = find_room(conn, room_name)
        if room:
            member = membership(conn, room["id"], contact_id)
            if member and member["alias"]:
                return member["alias"]
    row = conn.execute("SELECT display_name FROM contacts WHERE id=?", (contact_id,)).fetchone()
    return row["display_name"] if row else f"u{contact_id}"


def _delivery_state(row, now=None):
    if row["abandoned_at"] is not None:
        return "abandoned"
    if row["acked_at"] is not None:
        return "acked"
    if row["claimed_at"] is None:
        return "pending"
    return "leased" if (row["lease_until"] or 0) > (now or _now()) else "lease-expired"


def _item_dict(conn, row, project=None):
    sender = _contact_label(conn, row["from_contact"], project)
    recipient = _contact_label(conn, row["to_contact"], project)
    out = {
        "id": row["id"], "kind": row["kind"],
        "to_contact": f"u{row['to_contact']}",
        "from_contact": f"u{row['from_contact']}" if row["from_contact"] else None,
        "to": recipient, "from": sender,
        "body": row["body"], "created": row["created"],
        "urgent": bool(row["urgent"]),
    }
    if "dm_id" in row.keys() and row["dm_id"] is not None:
        out["dm_id"] = row["dm_id"]
    if row["attachments"]:
        raw = json.loads(row["attachments"])
        out["attachments"] = [{"file": item} if isinstance(item, str) else item for item in raw]
        out["note"] = "open each attachments[].file with your file/Read tool"
    for key in ("in_reply_to", "room_id", "post_id", "first_post_id", "last_post_id", "post_count"):
        if row[key] is not None:
            out[key] = row[key]
    if row["kind"] in ("mention", "follow") and row["room_id"] is not None:
        room = conn.execute("SELECT name FROM rooms WHERE id=?", (row["room_id"],)).fetchone()
        out["room"] = f"r{row['room_id']}"
        out["room_name"] = room["name"] if room else None
    out["needs_reply"] = bool(row["needs_reply"])
    if row["kind"] == "dm" and row["needs_reply"] and row["from_contact"]:
        out["reply_hint"] = f"reply with: bus send --to u{row['from_contact']} --reply-to {row['id']} ..."
    elif row["kind"] == "mention" and row["needs_reply"]:
        mention = f" --mention u{row['from_contact']}" if row["from_contact"] else ""
        out["reply_hint"] = (f"reply with: bus post --room r{row['room_id']} "
                             f"--reply-to {row['post_id']}{mention} --body ...")
    elif row["kind"] == "follow":
        out["read_hint"] = f"bus read --room r{row['room_id']}"
    state = _delivery_state(row)
    out["delivery"] = {"state": state, "attempt": int(row["attempts"] or 0),
                       "redelivered": int(row["attempts"] or 0) > 1}
    if state in ("leased", "lease-expired"):
        out["delivery"].update({"lease_until": row["lease_until"], "ack_required": True,
                                "ack_hint": f"bus ack {row['id']} --attempt {int(row['attempts'] or 0)}"})
    if row["acked_at"] is not None:
        out["delivery"]["acked_at"] = row["acked_at"]
        out["delivery"]["ack_method"] = row["ack_method"] or "recv"
    if row["urgent"]:
        from .urgent import delivery_record
        out["urgent_delivery"] = delivery_record(conn, row["id"])
    if row["abandoned_at"] is not None:
        out["delivery"]["abandoned_at"] = row["abandoned_at"]
    return out


def _owed_rows(conn, contact_id):
    return conn.execute(
        "SELECT i.* FROM inbox_items i WHERE i.to_contact=? AND i.needs_reply=1 "
        "AND i.acked_at IS NOT NULL AND i.abandoned_at IS NULL "
        "AND ((i.kind='dm' AND NOT EXISTS (SELECT 1 FROM direct_messages r "
        "WHERE r.in_reply_to=i.dm_id AND r.from_contact=i.to_contact "
        "AND r.to_contact=i.from_contact)) OR "
        "(i.kind='mention' AND NOT EXISTS (SELECT 1 FROM room_posts p "
        "WHERE p.room_id=i.room_id AND p.reply_to_post=i.post_id "
        "AND p.from_contact=i.to_contact))) ORDER BY i.id",
        (contact_id,),
    ).fetchall()


def owed_count(conn, contact_id):
    return len(_owed_rows(conn, contact_id))


def outgoing_items(conn, contact_id):
    """Tracked requests this contact sent that a target has not answered with a linked reply."""
    rows = conn.execute(
        "SELECT 'dm' AS kind,d.id AS source_id,NULL AS room_id,d.to_contact AS target,d.body AS body,"
        "d.created AS created,i.id AS inbox_id,i.claimed_at,i.lease_until,i.acked_at,i.abandoned_at,"
        "NULL AS left_at FROM direct_messages d LEFT JOIN inbox_items i ON i.dm_id=d.id "
        "WHERE d.from_contact=? AND d.needs_reply=1 AND NOT EXISTS (SELECT 1 FROM direct_messages r "
        "WHERE r.in_reply_to=d.id AND r.from_contact=d.to_contact AND r.to_contact=d.from_contact) "
        "UNION ALL "
        "SELECT 'mention',p.id,p.room_id,pm.contact_id,p.body,p.created,i.id,i.claimed_at,"
        "i.lease_until,i.acked_at,i.abandoned_at,m.left_at "
        "FROM room_posts p JOIN post_mentions pm ON pm.post_id=p.id AND pm.needs_reply=1 "
        "LEFT JOIN inbox_items i ON i.kind='mention' AND i.post_id=p.id AND i.to_contact=pm.contact_id "
        "LEFT JOIN room_members m ON m.room_id=p.room_id AND m.contact_id=pm.contact_id "
        "WHERE p.from_contact=? AND NOT EXISTS (SELECT 1 FROM room_posts r WHERE r.room_id=p.room_id "
        "AND r.reply_to_post=p.id AND r.from_contact=pm.contact_id) "
        "ORDER BY created,source_id,target",
        (contact_id, contact_id),
    ).fetchall()
    items = []
    for row in rows:
        target = conn.execute("SELECT display_name,retired_at FROM contacts WHERE id=?",
                              (row["target"],)).fetchone()
        room = None
        if row["room_id"] is not None:
            room = conn.execute("SELECT name FROM rooms WHERE id=?", (row["room_id"],)).fetchone()
        if target["retired_at"] is not None:
            status = "retired"
        elif row["left_at"] is not None:
            status = "left"
        else:
            status = "active"
        items.append({
            "kind": row["kind"], "source_id": row["source_id"],
            "room": f"r{row['room_id']}" if row["room_id"] is not None else None,
            "room_name": room["name"] if room else None,
            "to_contact": f"u{row['target']}", "to": target["display_name"],
            "body": row["body"][:200], "created": row["created"],
            "delivery_state": "gone" if row["inbox_id"] is None else _delivery_state(row),
            "target_status": status,
        })
    return items


def pending_request_count(conn, contact_id, room_id=None):
    sql = ("SELECT COUNT(*) FROM inbox_items WHERE to_contact=? AND needs_reply=1 "
           "AND acked_at IS NULL AND abandoned_at IS NULL")
    params = [contact_id]
    if room_id is not None:
        sql += " AND room_id=?"
        params.append(room_id)
    return conn.execute(sql, params).fetchone()[0]


def _legacy_guard(conn, actor, args):
    return validate_legacy_actor(conn, actor, getattr(args, "project", None),
                                 getattr(args, "role", None))


def _snapshot_attachments(args):
    if not getattr(args, "attach", None):
        return None
    paths = [os.path.abspath(path) for path in args.attach]
    missing = [path for path in paths if not os.path.exists(path)]
    if missing:
        raise ValueError(f"attachment not found: {missing}")
    blob_dir = os.path.join(os.path.dirname(os.path.abspath(args._db_path)), "blobs")
    os.makedirs(blob_dir, exist_ok=True)
    entries = []
    for src in paths:
        digest = hashlib.sha256()
        with open(src, "rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
        sha = digest.hexdigest()
        dst = os.path.join(blob_dir, f"{sha[:16]}-{os.path.basename(src)}")
        if not os.path.exists(dst):
            shutil.copy2(src, dst)
        entries.append({"file": dst, "name": os.path.basename(src),
                        "sha256": sha, "size": os.path.getsize(dst)})
    return json.dumps(entries)


def cmd_send(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    legacy_role = getattr(args, "sender", None)
    legacy_error = validate_legacy_actor(conn, actor, getattr(args, "project", None), legacy_role)
    if legacy_error:
        conn.rollback()
        return legacy_error
    if getattr(args, "broadcast", False):
        conn.rollback()
        return {"ok": False, "error": "broadcast-removed",
                "deprecated": "bus post --room <room> --mention all",
                "detail": "broadcast cannot preserve shared room history"}
    target_token = args.to
    target_room = getattr(args, "room", None) or getattr(args, "project", None)
    cross_project_address = bool(target_token and ":" in target_token)
    if cross_project_address:
        target_room, target_token = target_token.split(":", 1)
    target, target_error = resolve_contact(
        conn, target_token, target_room,
        actor_id=None if cross_project_address else actor["contact_id"])
    if target_error:
        conn.rollback()
        return target_error
    if target["id"] == actor["contact_id"]:
        conn.rollback()
        return {"ok": False, "error": "self-send"}
    if args.reply_to:
        original = conn.execute("SELECT * FROM inbox_items WHERE id=?", (args.reply_to,)).fetchone()
        if (not original or original["kind"] != "dm"
                or original["to_contact"] != actor["contact_id"]
                or original["from_contact"] != target["id"]):
            conn.rollback()
            return {"ok": False, "error": "invalid-reply-route"}
    try:
        attachments = _snapshot_attachments(args)
    except ValueError as exc:
        conn.rollback()
        return {"ok": False, "error": "attachment-not-found", "detail": str(exc)}
    needs_reply = 0 if (args.notify or (args.reply_to and not args.force_needs_reply)) else 1
    created = _now()
    from .urgent import accept_urgent, receipt
    urgent = accept_urgent(conn, actor["contact_id"], getattr(args, "urgent", False), created)
    reply_to_dm = ((original["dm_id"] or original["id"])
                   if args.reply_to else None)
    dm_cur = conn.execute(
        "INSERT INTO direct_messages(from_contact,to_contact,body,attachments,needs_reply,"
        "in_reply_to,created,urgent) VALUES(?,?,?,?,?,?,?,?)",
        (actor["contact_id"], target["id"], args.body, attachments,
         needs_reply, reply_to_dm, created, urgent),
    )
    cur = conn.execute(
        "INSERT INTO inbox_items(to_contact,kind,from_contact,body,attachments,needs_reply,"
        "in_reply_to,dm_id,created,urgent) VALUES(?,'dm',?,?,?,?,?,?,?,?)",
        (target["id"], actor["contact_id"], args.body, attachments,
         needs_reply, args.reply_to, dm_cur.lastrowid, created, urgent),
    )
    conn.commit()
    item = {"to": _contact_label(conn, target["id"], target_room),
            "to_contact": f"u{target['id']}", "msgid": cur.lastrowid,
            "dm_id": dm_cur.lastrowid}
    out = {"ok": True, "sent": [item]}
    receipt(out, getattr(args, "urgent", False), urgent)
    try:
        presence = json.loads(os.environ.get("BUS_PRESENCE_SNAPSHOT", "{}"))
    except json.JSONDecodeError:
        presence = {}
    out["delivery_hint"] = ("message saved and directed to the recipient; "
                            "whether it was picked up shows in its delivery receipt")
    if (presence.get(str(target["id"])) or {}).get("wait_active", False):
        out["wait_observed"] = True
        out["delivery_hint"] += "; recipient was observed in recv wait and may pick it up soon"
    if getattr(args, "project", None) or legacy_role or cross_project_address:
        out["deprecated"] = "bus send --to <uN|unique-name>"
    return out


def cmd_recv(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    legacy_role = getattr(args, "role", None)
    legacy_error = validate_legacy_actor(conn, actor, getattr(args, "project", None), legacy_role)
    if legacy_error:
        conn.rollback()
        return legacy_error
    binding_id = actor["binding_id"]
    contact_id = actor["contact_id"]

    def binding_is_active():
        return conn.execute(
            "SELECT 1 FROM contact_bindings b JOIN contacts c ON c.id=b.contact_id "
            "WHERE b.id=? AND b.contact_id=? AND b.released_at IS NULL "
            "AND c.retired_at IS NULL",
            (binding_id, contact_id),
        ).fetchone() is not None

    def released_error():
        return {"ok": False, "error": "session-released",
                "detail": "this recv binding was released while waiting; restart with the current session"}

    conn.commit()
    deadline = _now() + args.timeout if args.wait else _now()
    while True:
        if not binding_is_active():
            conn.commit()
            return released_error()
        debt_probe = _owed_rows(conn, contact_id) if args.wait else []
        now = _now()
        rows = conn.execute(
            "SELECT id FROM inbox_items WHERE to_contact=? AND acked_at IS NULL "
            "AND abandoned_at IS NULL AND (claimed_at IS NULL OR lease_until<=?) "
            "ORDER BY id" + ("" if args.all else " LIMIT 1"),
            (contact_id, now),
        ).fetchall()
        delivered = []
        debts = []
        if rows or debt_probe:
            conn.execute("BEGIN IMMEDIATE")
            if not binding_is_active():
                conn.rollback()
                return released_error()
            debts = _owed_rows(conn, contact_id) if args.wait else []
            rows = conn.execute(
                "SELECT id FROM inbox_items WHERE to_contact=? AND acked_at IS NULL "
                "AND abandoned_at IS NULL AND (claimed_at IS NULL OR lease_until<=?) "
                "ORDER BY id" + ("" if args.all else " LIMIT 1"),
                (contact_id, now),
            ).fetchall()
            for candidate in rows:
                cur = conn.execute(
                    "UPDATE inbox_items SET claimed_at=?,lease_until=?,attempts=attempts+1 "
                    "WHERE id=? AND to_contact=? AND acked_at IS NULL AND abandoned_at IS NULL "
                    "AND (claimed_at IS NULL OR lease_until<=?)",
                    (now, now + args.delivery_lease, candidate["id"],
                     contact_id, now),
                )
                if cur.rowcount:
                    row = conn.execute("SELECT * FROM inbox_items WHERE id=?",
                                       (candidate["id"],)).fetchone()
                    delivered.append(_item_dict(conn, row, getattr(args, "project", None)))
            conn.commit()
        if delivered or debts:
            left = conn.execute(
                "SELECT COUNT(*) FROM inbox_items WHERE to_contact=? AND acked_at IS NULL "
                "AND abandoned_at IS NULL AND (claimed_at IS NULL OR lease_until<=?)",
                (contact_id, _now()),
            ).fetchone()[0]
            out = ({"ok": True, "messages": delivered, "pending_left": left}
                   if args.all else {"ok": True, "msg": delivered[0] if delivered else None,
                                     "pending_left": left})
            if debts:
                out["owed"] = [_item_dict(conn, row, getattr(args, "project", None)) for row in debts]
            if getattr(args, "project", None) or legacy_role:
                out["deprecated"] = "bus recv --session <current>"
            return out
        if not args.wait or _now() >= deadline:
            conn.commit()
            out = {"ok": True, "messages": [], "pending_left": 0} if args.all else {"ok": True, "msg": None, "pending_left": 0}
            if getattr(args, "project", None) or legacy_role:
                out["deprecated"] = "bus recv --session <current>"
            return out
        time.sleep(min(max(args.poll / 1000.0, 0.01), max(0.01, deadline - _now())))


def cmd_ack(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    legacy_error = validate_legacy_actor(conn, actor, getattr(args, "project", None),
                                         getattr(args, "role", None))
    if legacy_error:
        conn.rollback()
        return legacy_error
    t = _now()
    if args.attempt is None:
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute('SELECT 1 FROM contact_bindings WHERE id=? AND released_at IS NULL',
                            (actor['binding_id'],)).fetchone():
            conn.rollback()
            return {'ok': False, 'error': 'session-released'}
        row = conn.execute("SELECT * FROM inbox_items WHERE id=? AND to_contact=?",
                           (args.msgid, actor["contact_id"])).fetchone()
        from .urgent import delivery_record
        sent = delivery_record(conn, args.msgid) if row else None
        reason = ("unknown-message" if row is None else
                  "already-acked" if row["acked_at"] is not None else
                  "abandoned" if row["abandoned_at"] is not None else
                  "not-urgent" if not row["urgent"] else
                  "attachment-requires-recv" if row["attachments"] and json.loads(row["attachments"]) else
                  "not-shown" if not sent or sent["outcome"] != "ok" else
                  "truncated" if sent["truncated"] else None)
        if reason:
            conn.rollback()
            return {"ok": False, "error": reason, "msgid": args.msgid}
        conn.execute("UPDATE inbox_items SET acked_at=?,lease_until=NULL,ack_method='hook-shown' WHERE id=?",
                     (t, args.msgid))
        conn.commit()
        return {"ok": True, "msgid": args.msgid, "acked_at": t, "ack_method": "hook-shown",
                "meaning": "agent explicitly attests reading the full urgent context; reply obligations remain"}
    cur = conn.execute(
        "UPDATE inbox_items SET acked_at=?,lease_until=NULL,ack_method='recv' WHERE id=? AND to_contact=? "
        "AND attempts=? AND acked_at IS NULL AND abandoned_at IS NULL "
        "AND claimed_at IS NOT NULL",
        (t, args.msgid, actor["contact_id"], args.attempt),
    )
    conn.commit()
    if not cur.rowcount:
        existing = conn.execute(
            "SELECT attempts,acked_at FROM inbox_items WHERE id=? AND to_contact=?",
            (args.msgid, actor["contact_id"]),
        ).fetchone()
        if (existing and existing["acked_at"] is not None
                and existing["attempts"] == args.attempt):
            return {"ok": True, "msgid": args.msgid, "attempt": args.attempt,
                    "acked_at": existing["acked_at"], "already_acked": True,
                    "meaning": "the client had already received this exact delivery attempt"}
        return {"ok": False, "error": "stale-or-unknown-delivery", "msgid": args.msgid}
    out = {"ok": True, "msgid": args.msgid, "attempt": args.attempt,
           "acked_at": t, "already_acked": False,
           "meaning": "the client received the message bytes; model work is not implied"}
    if getattr(args, "project", None) or getattr(args, "role", None):
        out["deprecated"] = "bus ack <msgid> --attempt <n> --session <current>"
    return out


def cmd_requeue(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    legacy_error = _legacy_guard(conn, actor, args)
    if legacy_error:
        conn.rollback()
        return legacy_error
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    sql = ("UPDATE inbox_items SET claimed_at=NULL,lease_until=NULL WHERE id=? "
           "AND to_contact=? AND acked_at IS NULL AND abandoned_at IS NULL "
           "AND claimed_at IS NOT NULL")
    params = [args.msgid, actor["contact_id"]]
    if args.attempt is not None:
        sql += " AND attempts=?"
        params.append(args.attempt)
    cur = conn.execute(sql, params)
    merged = []
    if cur.rowcount:
        item = conn.execute("SELECT * FROM inbox_items WHERE id=?", (args.msgid,)).fetchone()
        if item and item["kind"] == "follow" and item["room_id"] is not None:
            rows = conn.execute(
                "SELECT * FROM inbox_items WHERE to_contact=? AND kind='follow' AND room_id=? "
                "AND acked_at IS NULL AND abandoned_at IS NULL AND claimed_at IS NULL ORDER BY id",
                (actor["contact_id"], item["room_id"])).fetchall()
            if len(rows) > 1:
                keep = rows[0]
                first = min((row["first_post_id"] or row["post_id"] or 0) for row in rows)
                last = max((row["last_post_id"] or row["post_id"] or 0) for row in rows)
                count = sum(int(row["post_count"] or 1) for row in rows)
                room = conn.execute("SELECT name FROM rooms WHERE id=?", (item["room_id"],)).fetchone()
                conn.execute("UPDATE inbox_items SET body=?,first_post_id=?,last_post_id=?,"
                             "post_count=?,post_id=? WHERE id=?",
                             (f"{room['name']} has {count} new posts since #{first}", first,
                              last, count, first, keep["id"]))
                merged = [row["id"] for row in rows[1:]]
                conn.executemany("DELETE FROM inbox_items WHERE id=?",
                                 [(row_id,) for row_id in merged])
    conn.commit()
    return {"ok": bool(cur.rowcount), "msgid": args.msgid,
            "requeued": bool(cur.rowcount), "merged_follow_items": merged,
            **({"deprecated": "bus requeue <msgid> --session <current>"}
               if getattr(args, "project", None) or getattr(args, "role", None) else {})}


def cmd_inbox(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    legacy_error = _legacy_guard(conn, actor, args)
    if legacy_error:
        conn.rollback()
        return legacy_error
    rows = conn.execute(
        "SELECT * FROM inbox_items WHERE to_contact=? AND acked_at IS NULL "
        "AND abandoned_at IS NULL ORDER BY id", (actor["contact_id"],),
    ).fetchall()
    conn.commit()
    out = {"ok": True, "pending": [_item_dict(conn, row, getattr(args, "project", None)) for row in rows]}
    if getattr(args, "project", None) or getattr(args, "role", None):
        out["deprecated"] = "bus inbox --session <current>"
    return out


def cmd_owed(conn, args):
    actor, error = require_contact(conn, args)
    if error:
        return error
    legacy_error = _legacy_guard(conn, actor, args)
    if legacy_error:
        conn.rollback()
        return legacy_error
    if getattr(args, "outgoing", False):
        items = outgoing_items(conn, actor["contact_id"])
        conn.commit()
        return {"ok": True, "direction": "outgoing", "outgoing": items,
                "note": ("tracked requests you sent that have no linked reply yet; "
                         "nothing is re-sent or nagged automatically") if items else None}
    rows = _owed_rows(conn, actor["contact_id"])
    conn.commit()
    out = {"ok": True, "owed": [_item_dict(conn, row, getattr(args, "project", None)) for row in rows],
           "note": "reply to each structured request before parking" if rows else None}
    if getattr(args, "project", None) or getattr(args, "role", None):
        out["deprecated"] = "bus owed --session <current>"
    return out


def cmd_gc(conn, args):
    cutoff = _now() - args.days * 86400
    removed = conn.execute(
        "DELETE FROM inbox_items WHERE (abandoned_at IS NOT NULL AND abandoned_at<?) OR "
        "(acked_at IS NOT NULL AND acked_at<? AND needs_reply=0) OR "
        "(acked_at IS NOT NULL AND acked_at<? AND needs_reply=1 AND "
        "((kind='dm' AND EXISTS (SELECT 1 FROM direct_messages r WHERE r.in_reply_to=inbox_items.dm_id "
        "AND r.from_contact=inbox_items.to_contact AND r.to_contact=inbox_items.from_contact)) OR "
        "(kind='mention' AND EXISTS (SELECT 1 FROM room_posts p WHERE p.room_id=inbox_items.room_id "
        "AND p.reply_to_post=inbox_items.post_id AND p.from_contact=inbox_items.to_contact))))",
        (cutoff, cutoff, cutoff),
    ).rowcount
    referenced = set()
    for table in ("inbox_items", "room_posts", "direct_messages"):
        for (raw,) in conn.execute(f"SELECT attachments FROM {table} WHERE attachments IS NOT NULL"):
            for entry in json.loads(raw):
                referenced.add(os.path.normcase(entry["file"] if isinstance(entry, dict) else entry))
    blob_dir = os.path.join(os.path.dirname(os.path.abspath(args._db_path)), "blobs")
    blobs = 0
    if os.path.isdir(blob_dir):
        for name in os.listdir(blob_dir):
            path = os.path.join(blob_dir, name)
            if os.path.normcase(path) not in referenced:
                os.remove(path)
                blobs += 1
    conn.commit()
    return {"ok": True, "removed": {"messages": removed, "contacts": 0, "blobs": blobs},
            "older_than_days": args.days}
