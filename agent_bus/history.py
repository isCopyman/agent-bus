"""Read-only chat ledger queries, independent of inbox delivery and room reads."""
import base64
import hashlib
import json
import math
import re

from .identity import actor_error, binding_matches, session_arg
from .rooms import _parse_search_time


def _error(code, detail):
    return {"ok": False, "error": code, "detail": detail}


def _address(conn, value, prefix, table):
    match = re.fullmatch(prefix + r"([1-9][0-9]*)", value or "", re.IGNORECASE)
    if not match or len(match[1]) > 18:
        raise ValueError(f"use a stable {prefix}N address")
    number = int(match[1])
    if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (number,)).fetchone():
        raise ValueError(f"unknown {prefix}N address: {value}")
    return number


def _attachments(raw):
    try:
        values = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    result = []
    for entry in values if isinstance(values, list) else []:
        if isinstance(entry, str):
            entry = {"file": entry}
        if not isinstance(entry, dict):
            continue
        # Never expose the daemon's local paths, URLs, or arbitrary stored fields.
        name = re.split(r"[\\/]", str(entry.get("name") or entry.get("file") or "attachment"))[-1]
        item = {"name": name}
        for field in ("size", "sha256"):
            if field in entry and isinstance(entry[field], (str, int)):
                item[field] = entry[field]
        result.append(item)
    return result


def _encode_cursor(scope, caps, key):
    data = json.dumps({"v": 1, "scope": scope, "caps": caps, "key": key},
                      separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _decode_cursor(value, scope):
    if len(value) > 2048:
        raise ValueError("cursor too long")
    try:
        data = json.loads(base64.b64decode(value + "=" * (-len(value) % 4),
                                         altchars=b"-_", validate=True))
        caps, key = data["caps"], data["key"]
        if data["v"] != 1 or data["scope"] != scope:
            raise ValueError("cursor does not match these filters")
        if (not isinstance(caps, list) or len(caps) != 2
                or any(type(x) is not int or not 0 <= x < 2**63 for x in caps)
                or not isinstance(key, list) or len(key) != 3
                or type(key[0]) not in (int, float) or not math.isfinite(key[0])
                or key[1] not in ("dm", "room")
                or type(key[2]) is not int or not 0 < key[2] < 2**63):
            raise ValueError("invalid cursor fields")
        return caps, key
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid cursor or changed filters") from exc


def cmd_history(conn, args):
    # Do not call require_contact: even its last_seen update violates this contract.
    error = actor_error(conn, args)
    if error:
        return error
    actor = binding_matches(conn, session_arg(args))[0]["contact_id"]
    try:
        target = _address(conn, args.contact, "u", "contacts") if args.contact else None
        peer = _address(conn, args.with_contact, "u", "contacts") if args.with_contact else None
        room = _address(conn, args.room, "r", "rooms") if args.room else None
        if peer is not None and room is not None:
            raise ValueError("--with cannot be combined with --room")
        if not 1 <= args.limit <= 200:
            raise ValueError("--limit must be between 1 and 200")
        times = []
        for field in ("since", "until"):
            value, error = _parse_search_time(getattr(args, field), field)
            if error or (value is not None and not math.isfinite(value)):
                raise ValueError(f"--{field} requires a finite Unix timestamp or ISO-8601 time")
            times.append(value)
        since, until = times
        if since is not None and until is not None and since > until:
            raise ValueError("--since must not be later than --until")
        terms = [term.casefold() for term in (args.search or [])]
        if args.search is not None and any(not term.strip() for term in terms):
            raise ValueError("--search terms must not be empty")
        if any(any(ord(ch) < 32 or ord(ch) == 127 for ch in term) for term in terms):
            raise ValueError("--search terms must not contain control characters")
        # A bare query means my DMs; an explicit kind can select my room interactions.
        kind = args.kind or ("dm" if peer is not None or not (target or room) else "all")
        if (peer is not None and kind == "room") or (room is not None and kind == "dm"):
            raise ValueError("--kind conflicts with the selected conversation")
        if room is not None:
            kind = "room"
        if peer is not None:
            kind = "dm"
        if target is None and room is None:
            target = actor
        filters = {"contact": target, "with": peer, "room": room, "kind": kind,
                   "search": terms, "since": since, "until": until}
        scope = hashlib.sha256(json.dumps(filters, sort_keys=True).encode()).hexdigest()
        caps, key = _decode_cursor(args.cursor, scope) if args.cursor else (None, None)
    except ValueError as exc:
        return _error("bad-history-query", str(exc))

    # One read snapshot for the ledger rows, ID caps, and their presentation metadata.
    conn.execute("BEGIN")
    try:
        if caps is None:
            caps = [conn.execute(f"SELECT COALESCE(MAX(id),0) FROM {table}").fetchone()[0]
                    for table in ("direct_messages", "room_posts")]
        selections, parameters = [], []
        if kind in ("dm", "all"):
            sql = ("SELECT 'dm' AS kind,id,created,from_contact,to_contact,NULL AS room_id,"
                   "body,attachments,in_reply_to AS reply_id,needs_reply "
                   "FROM direct_messages WHERE id<=?")
            parameters.append(caps[0])
            if peer is not None:
                sql += " AND ((from_contact=? AND to_contact=?) OR (from_contact=? AND to_contact=?))"
                parameters.extend((target, peer, peer, target))
            elif target is not None:
                sql += " AND (from_contact=? OR to_contact=?)"
                parameters.extend((target, target))
            selections.append(sql)
        if kind in ("room", "all"):
            sql = ("SELECT 'room' AS kind,id,created,from_contact,NULL AS to_contact,room_id,"
                   "body,attachments,reply_to_post AS reply_id,0 AS needs_reply "
                   "FROM room_posts p WHERE id<=?")
            parameters.append(caps[1])
            if room is not None:
                sql += " AND room_id=?"
                parameters.append(room)
            if target is not None:
                sql += (" AND (from_contact=? OR EXISTS (SELECT 1 FROM post_mentions m "
                        "WHERE m.post_id=p.id AND m.contact_id=?))")
                parameters.extend((target, target))
            selections.append(sql)
        sql = "SELECT * FROM (" + " UNION ALL ".join(selections) + ") WHERE 1=1"
        if since is not None:
            sql += " AND created>=?"
            parameters.append(since)
        if until is not None:
            sql += " AND created<=?"
            parameters.append(until)
        if key is not None:
            sql += " AND (created,kind,id)<(?,?,?)"
            parameters.extend(key)
        sql += " ORDER BY created DESC,kind DESC,id DESC"
        hits = []
        for row in conn.execute(sql, parameters):
            attachments = _attachments(row["attachments"])
            haystacks = [row["body"].casefold(), *(a["name"].casefold() for a in attachments)]
            if not all(any(term in value for value in haystacks) for term in terms):
                continue
            hits.append((row, attachments))
            if len(hits) > args.limit:
                break
        more = len(hits) > args.limit
        hits = hits[:args.limit]
        messages = [_message(conn, row, attachments) for row, attachments in hits]
        result = {"ok": True, "mode": "history", "filters": filters,
                  "order": "newest-first", "messages": messages,
                  "read_only": True, "has_more": more}
        if more:
            last = hits[-1][0]
            result["next_cursor"] = _encode_cursor(scope, caps, [last["created"], last["kind"], last["id"]])
        if any(item["attachments"] for item in messages):
            result["attachment_hint"] = "Metadata only; use the owner console (bus ui) to inspect/download files."
        return result
    finally:
        conn.rollback()


def _message(conn, row, attachments):
    def contact(number):
        if number is None:
            return {"contact": None, "name": "system", "kind": "system"}
        item = conn.execute("SELECT display_name,kind,retired_at FROM contacts WHERE id=?", (number,)).fetchone()
        return {"contact": f"u{number}", "name": item["display_name"],
                "kind": item["kind"], "retired": item["retired_at"] is not None}

    prefix = "dm" if row["kind"] == "dm" else "post"
    result = {"ref": f"{prefix}:{row['id']}", "kind": row["kind"],
              "created": row["created"], "from": contact(row["from_contact"]),
              "body": row["body"], "attachments": attachments,
              "reply_to": f"{prefix}:{row['reply_id']}" if row["reply_id"] is not None else None}
    if row["kind"] == "dm":
        result["to"] = contact(row["to_contact"])
        result["needs_reply"] = bool(row["needs_reply"])
        # Optional delivery evidence; absence after GC does not mean never delivered.
        inbox = conn.execute("SELECT id,acked_at,abandoned_at FROM inbox_items WHERE dm_id=?",
                             (row["id"],)).fetchone()
        result["delivery"] = ({"inbox_id": inbox["id"], "acked_at": inbox["acked_at"],
                               "abandoned_at": inbox["abandoned_at"]} if inbox else None)
    else:
        room = conn.execute("SELECT name,archived_at FROM rooms WHERE id=?", (row["room_id"],)).fetchone()
        result["room"] = {"room": f"r{row['room_id']}", "name": room["name"],
                          "archived": room["archived_at"] is not None}
        result["mentions"] = [{**contact(m["contact_id"]), "needs_reply": bool(m["needs_reply"])}
                              for m in conn.execute("SELECT contact_id,needs_reply FROM post_mentions "
                                                    "WHERE post_id=? ORDER BY contact_id", (row["id"],))]
    return result
