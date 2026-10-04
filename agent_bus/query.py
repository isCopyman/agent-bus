"""Read-only owner queries over durable AgentBus communication history."""

import base64
import json
import time
from datetime import datetime, timezone


def _parse_address(value, prefix, field):
    if value in (None, ""):
        return None
    text = str(value).strip().lower()
    if not text.startswith(prefix) or not text[len(prefix):].isdigit():
        raise ValueError(f"{field} must be a stable {prefix}N address")
    number = int(text[len(prefix):])
    if number <= 0:
        raise ValueError(f"{field} must be a stable {prefix}N address")
    return number


def _parse_time(value, field):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        text = str(value).strip()
        parsed = datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith("Z") else text
        )
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{field} must be ISO-8601 or a Unix timestamp") from exc


def _encode_cursor(row):
    raw = json.dumps(
        [row["created"], row["kind"], row["id"]], separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(value):
    if not value:
        return None
    try:
        text = str(value)
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        created, kind, item_id = json.loads(raw.decode("utf-8"))
        if kind not in ("dm", "room") or int(item_id) <= 0:
            raise ValueError
        return float(created), kind, int(item_id)
    except (TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("before is not a valid query cursor") from exc


def _attachment_metadata(raw):
    if not raw:
        return []
    try:
        values = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    result = []
    for value in values if isinstance(values, list) else []:
        if isinstance(value, dict):
            item = {key: value[key] for key in ("name", "sha256", "size") if key in value}
            if not item.get("name") and value.get("file"):
                item["name"] = str(value["file"]).replace("\\", "/").rsplit("/", 1)[-1]
        elif isinstance(value, str):
            item = {"name": value.replace("\\", "/").rsplit("/", 1)[-1]}
        else:
            continue
        result.append(item)
    return result


def _delivery_state(row):
    if row["inbox_id"] is None:
        return None
    if row["abandoned_at"] is not None:
        return "abandoned"
    if row["acked_at"] is not None:
        return "acked"
    if row["claimed_at"] is None:
        return "pending"
    return "leased" if (row["lease_until"] or 0) > time.time() else "lease-expired"


_UNIFIED_SQL = """
WITH unified AS (
    SELECT 'room' AS kind,p.id,p.created,p.body,p.attachments,p.from_contact,p.urgent,
           NULL AS to_contact,p.room_id,p.reply_to_post AS reply_to,
           NULL AS inbox_id,NULL AS needs_reply,NULL AS claimed_at,
           NULL AS lease_until,NULL AS acked_at,NULL AS attempts,NULL AS abandoned_at,
           (SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id) AS mention_count,
           (SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id AND pm.needs_reply=1) AS ask_count,
           (SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id
                AND pm.needs_reply=1 AND EXISTS (SELECT 1 FROM room_posts rp
                WHERE rp.room_id=p.room_id AND rp.reply_to_post=p.id
                AND rp.from_contact=pm.contact_id)) AS reply_count,
           (SELECT COUNT(*) FROM room_posts rp WHERE rp.room_id=p.room_id
                AND rp.reply_to_post=p.id) AS discussion_reply_count,
           NULL AS replied
    FROM room_posts p
    UNION ALL
    SELECT 'dm' AS kind,d.id,d.created,d.body,d.attachments,d.from_contact,d.urgent,
           d.to_contact,NULL AS room_id,d.in_reply_to AS reply_to,
           i.id AS inbox_id,d.needs_reply,i.claimed_at,i.lease_until,i.acked_at,
           i.attempts,i.abandoned_at,0 AS mention_count,0 AS ask_count,0 AS reply_count,
           0 AS discussion_reply_count,
           EXISTS(SELECT 1 FROM direct_messages dr WHERE dr.in_reply_to=d.id
               AND dr.from_contact=d.to_contact AND dr.to_contact=d.from_contact) AS replied
    FROM direct_messages d LEFT JOIN inbox_items i ON i.dm_id=d.id
)
"""


def _query_rows(conn, filters, cursor, batch_size=200):
    clauses = ["1=1"]
    params = []
    if filters["kind"] != "all":
        clauses.append("kind=?")
        params.append(filters["kind"])
    if filters["contact"] is not None and filters.get("peer") is not None:
        clauses.append("kind='dm' AND ((from_contact=? AND to_contact=?) "
                       "OR (from_contact=? AND to_contact=?))")
        params.extend([filters["contact"], filters["peer"],
                       filters["peer"], filters["contact"]])
    elif filters["contact"] is not None:
        clauses.append("(from_contact=? OR to_contact=?)")
        params.extend([filters["contact"], filters["contact"]])
    if filters["room"] is not None:
        clauses.append("room_id=?")
        params.append(filters["room"])
    if filters["since"] is not None:
        clauses.append("created>=?")
        params.append(filters["since"])
    if filters["until"] is not None:
        clauses.append("created<=?")
        params.append(filters["until"])
    if cursor is not None:
        created, kind, item_id = cursor
        clauses.append(
            "(created<? OR (created=? AND (kind<? OR (kind=? AND id<?))))"
        )
        params.extend([created, created, kind, kind, item_id])
    sql = (_UNIFIED_SQL + " SELECT * FROM unified WHERE " + " AND ".join(clauses)
           + " ORDER BY created DESC,kind DESC,id DESC LIMIT ?")
    params.append(batch_size)
    return conn.execute(sql, params).fetchall()


def _decorate(conn, rows):
    contact_ids = {
        value for row in rows for value in (row["from_contact"], row["to_contact"])
        if value is not None
    }
    contacts = {}
    if contact_ids:
        marks = ",".join("?" for _ in contact_ids)
        for row in conn.execute(
            f"SELECT id,display_name,retired_at FROM contacts WHERE id IN ({marks})",
            tuple(contact_ids),
        ):
            contacts[row["id"]] = row
    room_ids = {row["room_id"] for row in rows if row["room_id"] is not None}
    rooms = {}
    if room_ids:
        marks = ",".join("?" for _ in room_ids)
        for row in conn.execute(
            f"SELECT id,name,archived_at FROM rooms WHERE id IN ({marks})",
            tuple(room_ids),
        ):
            rooms[row["id"]] = row
    post_ids = [row["id"] for row in rows if row["kind"] == "room"]
    mentions = {}
    if post_ids:
        marks = ",".join("?" for _ in post_ids)
        for row in conn.execute(
            f"SELECT pm.post_id,pm.contact_id,pm.needs_reply,i.id inbox_id,"
            f"i.claimed_at,i.lease_until,i.acked_at,i.attempts,i.abandoned_at,"
            f"EXISTS(SELECT 1 FROM room_posts reply "
            f"WHERE reply.room_id=p.room_id AND reply.reply_to_post=pm.post_id "
            f"AND reply.from_contact=pm.contact_id) replied "
            f"FROM post_mentions pm JOIN room_posts p ON p.id=pm.post_id "
            f"LEFT JOIN inbox_items i ON i.id=(SELECT latest.id FROM inbox_items latest "
            f"WHERE latest.kind='mention' AND latest.post_id=pm.post_id "
            f"AND latest.to_contact=pm.contact_id ORDER BY latest.id DESC LIMIT 1) "
            f"WHERE pm.post_id IN ({marks}) ORDER BY pm.contact_id", tuple(post_ids)
        ):
            from .urgent import receipt_evidence
            mentions.setdefault(row["post_id"], []).append({
                **receipt_evidence(conn, row["inbox_id"]),
                "contact": f"u{row['contact_id']}",
                "needs_reply": bool(row["needs_reply"]),
                "replied": bool(row["replied"]),
                "delivery": _delivery_state(row),
                "attempts": int(row["attempts"] or 0),
            })
    result = []
    for row in rows:
        sender = contacts.get(row["from_contact"])
        recipient = contacts.get(row["to_contact"])
        room = rooms.get(row["room_id"])
        item = {
            "kind": row["kind"],
            "id": row["id"],
            "created": row["created"],
            "body": row["body"],
            "urgent": bool(row["urgent"]),
            "priority": bool(row["urgent"]),
            "from_contact": f"u{row['from_contact']}" if row["from_contact"] else None,
            "from": sender["display_name"] if sender else None,
            "from_retired": bool(sender and sender["retired_at"] is not None),
            "attachments": _attachment_metadata(row["attachments"]),
        }
        if row["reply_to"] is not None:
            item["reply_to"] = row["reply_to"]
        if row["kind"] == "dm":
            from .urgent import receipt_evidence
            item.update({
                **receipt_evidence(conn, row["inbox_id"]),
                "to_contact": f"u{row['to_contact']}" if row["to_contact"] else None,
                "to": recipient["display_name"] if recipient else None,
                "inbox_id": row["inbox_id"],
                "needs_reply": bool(row["needs_reply"]),
                "replied": bool(row["replied"]),
                "delivery": _delivery_state(row),
                "attempts": int(row["attempts"] or 0),
            })
        else:
            item.update({
                "room": f"r{row['room_id']}",
                "room_name": room["name"] if room else None,
                "archived": bool(room and room["archived_at"] is not None),
                "mentions": mentions.get(row["id"], []),
                "mention_count": row["mention_count"],
                "ask_count": row["ask_count"],
                "reply_count": row["reply_count"],
                "discussion_reply_count": row["discussion_reply_count"],
            })
        result.append(item)
    return result


def _matches(row, query):
    if not query:
        return True
    needle = query.casefold()
    if needle in row["body"].casefold():
        return True
    return any(needle in (item.get("name") or "").casefold()
               for item in _attachment_metadata(row["attachments"]))


def query_messages(conn, params):
    kind = (params.get("kind") or "all").strip().lower()
    if kind not in ("all", "room", "dm"):
        raise ValueError("kind must be all, room, or dm")
    limit = max(1, min(int(params.get("limit") or 50), 100))
    filters = {
        "kind": kind,
        "contact": _parse_address(params.get("contact"), "u", "contact"),
        "peer": _parse_address(params.get("peer"), "u", "peer"),
        "room": _parse_address(params.get("room"), "r", "room"),
        "since": _parse_time(params.get("since"), "since"),
        "until": _parse_time(params.get("until"), "until"),
    }
    if filters["since"] is not None and filters["until"] is not None \
            and filters["since"] > filters["until"]:
        raise ValueError("since must not be later than until")
    if filters["peer"] is not None and filters["contact"] is None:
        raise ValueError("peer requires contact")
    if filters["peer"] is not None and filters["peer"] == filters["contact"]:
        raise ValueError("peer must differ from contact")
    if filters["peer"] is not None and kind == "room":
        raise ValueError("peer selects a direct conversation; kind must be all or dm")
    query = (params.get("q") or "").strip()
    cursor = _decode_cursor(params.get("before"))
    hits = []
    exhausted = False
    while len(hits) <= limit:
        rows = _query_rows(conn, filters, cursor)
        if not rows:
            exhausted = True
            break
        for row in rows:
            if _matches(row, query):
                hits.append(row)
                if len(hits) > limit:
                    break
        cursor = (rows[-1]["created"], rows[-1]["kind"], rows[-1]["id"])
        if len(rows) < 200:
            exhausted = True
            break
    more = len(hits) > limit or not exhausted
    page = hits[:limit]
    result = {
        "ok": True,
        "query": query,
        "filters": {
            "kind": kind,
            "contact": f"u{filters['contact']}" if filters["contact"] else None,
            "peer": f"u{filters['peer']}" if filters["peer"] else None,
            "room": f"r{filters['room']}" if filters["room"] else None,
            "since": filters["since"],
            "until": filters["until"],
        },
        "messages": _decorate(conn, page),
    }
    if more and page:
        result["next"] = _encode_cursor(page[-1])
    return result


def query_context(conn, params):
    kind = (params.get("kind") or "").strip().lower()
    if kind not in ("room", "dm"):
        raise ValueError("kind must be room or dm")
    try:
        item_id = int(params.get("id") or 0)
        radius = max(1, min(int(params.get("radius") or 12), 50))
    except (TypeError, ValueError) as exc:
        raise ValueError("id and radius must be integers") from exc
    if item_id <= 0:
        raise ValueError("id must be positive")
    if kind == "room":
        target = conn.execute("SELECT room_id FROM room_posts WHERE id=?", (item_id,)).fetchone()
        if not target:
            raise LookupError("room post not found")
        before = conn.execute(
            "SELECT p.*, 'room' AS kind,NULL AS to_contact,p.reply_to_post AS reply_to,"
            "NULL AS inbox_id,NULL AS needs_reply,NULL AS claimed_at,NULL AS lease_until,"
            "NULL AS acked_at,NULL AS attempts,NULL AS abandoned_at,"
            "(SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id) mention_count,"
            "(SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id AND pm.needs_reply=1) ask_count,"
            "(SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id AND pm.needs_reply=1 "
            "AND EXISTS (SELECT 1 FROM room_posts rp WHERE rp.room_id=p.room_id "
            "AND rp.reply_to_post=p.id AND rp.from_contact=pm.contact_id)) reply_count,"
            "(SELECT COUNT(*) FROM room_posts rp WHERE rp.room_id=p.room_id "
            "AND rp.reply_to_post=p.id) discussion_reply_count,"
            "NULL AS replied FROM room_posts p WHERE p.room_id=? AND p.id<=? "
            "ORDER BY p.id DESC LIMIT ?",
            (target["room_id"], item_id, radius + 1),
        ).fetchall()[::-1]
        after = conn.execute(
            "SELECT p.*, 'room' AS kind,NULL AS to_contact,p.reply_to_post AS reply_to,"
            "NULL AS inbox_id,NULL AS needs_reply,NULL AS claimed_at,NULL AS lease_until,"
            "NULL AS acked_at,NULL AS attempts,NULL AS abandoned_at,"
            "(SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id) mention_count,"
            "(SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id AND pm.needs_reply=1) ask_count,"
            "(SELECT COUNT(*) FROM post_mentions pm WHERE pm.post_id=p.id AND pm.needs_reply=1 "
            "AND EXISTS (SELECT 1 FROM room_posts rp WHERE rp.room_id=p.room_id "
            "AND rp.reply_to_post=p.id AND rp.from_contact=pm.contact_id)) reply_count,"
            "(SELECT COUNT(*) FROM room_posts rp WHERE rp.room_id=p.room_id "
            "AND rp.reply_to_post=p.id) discussion_reply_count,"
            "NULL AS replied FROM room_posts p WHERE p.room_id=? AND p.id>? "
            "ORDER BY p.id LIMIT ?",
            (target["room_id"], item_id, radius),
        ).fetchall()
        rows = [*before, *after]
    else:
        target = conn.execute(
            "SELECT from_contact,to_contact FROM direct_messages WHERE id=?", (item_id,)
        ).fetchone()
        if not target:
            raise LookupError("direct message not found")
        normalized = (
            "SELECT d.*, 'dm' AS kind,NULL AS room_id,d.in_reply_to AS reply_to,"
            "i.id AS inbox_id,d.needs_reply,i.claimed_at,i.lease_until,i.acked_at,i.attempts,"
            "i.abandoned_at,0 AS mention_count,0 AS ask_count,0 AS reply_count,"
            "0 AS discussion_reply_count,"
            "EXISTS(SELECT 1 FROM direct_messages dr WHERE dr.in_reply_to=d.id "
            "AND dr.from_contact=d.to_contact AND dr.to_contact=d.from_contact) replied "
            "FROM direct_messages d LEFT JOIN inbox_items i ON i.dm_id=d.id "
        )
        if target["from_contact"] is None:
            rows = conn.execute(normalized + "WHERE d.id=?", (item_id,)).fetchall()
            return {"ok": True, "kind": kind, "selected": item_id,
                    "messages": _decorate(conn, rows)}
        low, high = sorted((target["from_contact"], target["to_contact"]))
        pair = "MIN(d.from_contact,d.to_contact)=? AND MAX(d.from_contact,d.to_contact)=?"
        before = conn.execute(
            normalized + f"WHERE {pair} AND d.id<=? ORDER BY d.id DESC LIMIT ?",
            (low, high, item_id, radius + 1),
        ).fetchall()[::-1]
        after = conn.execute(
            normalized + f"WHERE {pair} AND d.id>? ORDER BY d.id LIMIT ?",
            (low, high, item_id, radius),
        ).fetchall()
        rows = [*before, *after]
    return {"ok": True, "kind": kind, "selected": item_id,
            "messages": _decorate(conn, rows)}


def query_bootstrap(conn, presence=None):
    presence = presence or {}
    contacts = []
    for row in conn.execute(
        "SELECT id,kind,display_name,name_source,harness,machine_name,cwd_label,"
        "session_title,created,last_seen,retired_at FROM contacts ORDER BY id"
    ):
        live = presence.get(str(row["id"])) or {}
        contacts.append({
            "contact": f"u{row['id']}", "name": row["display_name"],
            "kind": row["kind"], "name_source": row["name_source"],
            "harness": row["harness"], "machine": row["machine_name"],
            "cwd": row["cwd_label"], "title": row["session_title"],
            "created": row["created"], "last_activity_at": row["last_seen"],
            "retired": row["retired_at"] is not None,
            "wait_active": bool(live.get("wait_active")),
            "last_wait_ended_at": live.get("last_wait_ended_at"),
        })
    members = {}
    for row in conn.execute(
        "SELECT m.room_id,m.contact_id,m.alias,m.follow_all,m.last_read_post_id,m.left_at,"
        "(SELECT COUNT(*) FROM room_posts p WHERE p.room_id=m.room_id "
        "AND p.id>m.last_read_post_id) unread_posts,"
        "(SELECT COUNT(*) FROM inbox_items i WHERE i.kind='mention' "
        "AND i.room_id=m.room_id AND i.to_contact=m.contact_id "
        "AND i.acked_at IS NULL AND i.abandoned_at IS NULL) pending_mentions,"
        "(SELECT COUNT(*) FROM inbox_items i WHERE i.kind='mention' "
        "AND i.room_id=m.room_id AND i.to_contact=m.contact_id "
        "AND i.needs_reply=1 AND i.acked_at IS NOT NULL AND i.abandoned_at IS NULL "
        "AND NOT EXISTS(SELECT 1 FROM room_posts reply WHERE reply.room_id=i.room_id "
        "AND reply.reply_to_post=i.post_id AND reply.from_contact=i.to_contact)) owed_replies "
        "FROM room_members m ORDER BY m.room_id,m.contact_id"
    ):
        members.setdefault(row["room_id"], []).append({
            "contact": f"u{row['contact_id']}", "alias": row["alias"],
            "following": bool(row["follow_all"]),
            "last_read_post_id": row["last_read_post_id"],
            "unread_posts": row["unread_posts"],
            "pending_mentions": row["pending_mentions"],
            "owed_replies": row["owed_replies"],
            "left": row["left_at"] is not None,
        })
    rooms = []
    for row in conn.execute(
        "SELECT r.id,r.name,r.created,r.archived_at,COUNT(p.id) post_count,MAX(p.created) last_post_at "
        "FROM rooms r LEFT JOIN room_posts p ON p.room_id=r.id "
        "GROUP BY r.id ORDER BY r.id"
    ):
        rooms.append({
            "room": f"r{row['id']}", "name": row["name"],
            "created": row["created"], "archived": row["archived_at"] is not None,
            "post_count": row["post_count"], "last_post_at": row["last_post_at"],
            "members": members.get(row["id"], []),
        })
    conversations = []
    for row in conn.execute(
        "SELECT MIN(from_contact,to_contact) low,MAX(from_contact,to_contact) high,"
        "COUNT(*) message_count,MAX(created) last_at,MAX(id) last_id "
        "FROM direct_messages WHERE from_contact IS NOT NULL AND to_contact IS NOT NULL "
        "GROUP BY low,high ORDER BY last_at DESC"
    ):
        last = conn.execute(
            "SELECT from_contact,body FROM direct_messages WHERE id=?", (row["last_id"],)
        ).fetchone()
        conversations.append({
            "contacts": [f"u{row['low']}", f"u{row['high']}"],
            "message_count": row["message_count"], "last_at": row["last_at"],
            "last_from": f"u{last['from_contact']}",
            "last_preview": (last["body"] or "")[:120],
        })
    stats = {
        "contacts": len(contacts),
        "rooms": len(rooms),
        "room_posts": conn.execute("SELECT COUNT(*) FROM room_posts").fetchone()[0],
        "direct_messages": conn.execute("SELECT COUNT(*) FROM direct_messages").fetchone()[0],
        "pending": conn.execute(
            "SELECT COUNT(*) FROM inbox_items WHERE acked_at IS NULL AND abandoned_at IS NULL"
        ).fetchone()[0],
    }
    return {"ok": True, "contacts": contacts, "rooms": rooms,
            "conversations": conversations, "stats": stats,
            "semantics": {"read_only": True, "presence_is_advisory": True,
                          "queries_change_delivery_state": False}}


__all__ = ["query_bootstrap", "query_context", "query_messages"]
