"""Read-only chat ledger queries, independent of inbox delivery and room reads."""
import base64
import hashlib
import json
import math
import re
import shlex
from datetime import datetime, timezone

from .identity import actor_error, binding_matches, session_arg


def read_history_migration(args):
    """Reject obsolete syntax before opening a DB or contacting the daemon."""
    names = ("before", "around", "search", "author", "since", "until", "before_hit")
    if not any(getattr(args, name, None) is not None for name in names):
        return None
    argv = ["bus", "history"]
    if args.around is not None:
        argv += ["--around", f"post:{args.around}"]
    else:
        # No implied global scope: offer it explicitly in the suggested command.
        argv += ["--room", args.room] if args.room else ["--all", "--kind", "room"]
        for source, dest in (("author", "--from"), ("since", "--since"), ("until", "--until")):
            if getattr(args, source, None) is not None:
                argv += [dest, str(getattr(args, source))]
        if args.search:
            argv += ["--search", *args.search]
        before = args.before if args.before is not None else args.before_hit
        if before is not None:
            argv += ["--before", f"post:{before}"]
    if args.limit is not None:
        argv += ["--limit", str(args.limit)]
    result = {"ok": False, "error": "history-required",
            "detail": "read only consumes unread room posts; use history for past records",
            "hint": shlex.join(argv), "suggested_argv": argv,
            "scope_note": "history uses stable rN/uN addresses and is not limited by room membership; --all is explicit"}
    if args.room and args.around is None and not re.fullmatch(r"r[1-9][0-9]*", args.room, re.IGNORECASE):
        result["room_resolution_required"] = "Use bus rooms to replace the old room name with its rN address."
    return result


def _parse_time(value):
    if value is None:
        return None
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        stamp = parsed.timestamp()
    if not math.isfinite(stamp):
        raise ValueError("time must be finite")
    return stamp


def _ledger_ref(conn, value):
    match = re.fullmatch(r"(dm|post):([1-9][0-9]*)", value or "")
    if not match or len(match[2]) > 18:
        raise ValueError("use an unambiguous ledger reference: dm:N or post:N")
    kind = "dm" if match[1] == "dm" else "room"
    table = "direct_messages" if kind == "dm" else "room_posts"
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (int(match[2]),)).fetchone()
    if row is None:
        raise ValueError("unknown ledger reference: " + value)
    return row, kind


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
        if args.around is not None:
            if (args.all or any(getattr(args, name) is not None for name in
                    ("contact", "with_contact", "room", "kind", "author", "search",
                     "since", "until", "cursor", "before"))):
                raise ValueError("--around infers its conversation; combine only with --limit/--text/--verbose")
            if not 1 <= args.limit <= 200:
                raise ValueError("--limit must be between 1 and 200")
            return _around(conn, args)
        target = _address(conn, args.contact, "u", "contacts") if args.contact else None
        peer = _address(conn, args.with_contact, "u", "contacts") if args.with_contact else None
        room = _address(conn, args.room, "r", "rooms") if args.room else None
        author = _address(conn, args.author, "u", "contacts") if args.author else None
        if args.all and any(value is not None for value in (target, peer, room)):
            raise ValueError("--all cannot be combined with --contact/--with/--room")
        if peer is not None and room is not None:
            raise ValueError("--with cannot be combined with --room")
        if not 1 <= args.limit <= 200:
            raise ValueError("--limit must be between 1 and 200")
        times = []
        for field in ("since", "until"):
            try:
                value = _parse_time(getattr(args, field))
            except (ValueError, OverflowError, OSError):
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
        kind = args.kind or ("dm" if peer is not None or not (target or room or args.all) else "all")
        if (peer is not None and kind == "room") or (room is not None and kind == "dm"):
            raise ValueError("--kind conflicts with the selected conversation")
        if room is not None:
            kind = "room"
        if peer is not None:
            kind = "dm"
        if target is None and room is None and not args.all:
            target = actor
        filters = {"contact": target, "with": peer, "room": room, "kind": kind,
                   "search": terms, "since": since, "until": until,
                   "from": author, "all": args.all, "before": args.before}
        before_key = None
        if args.before is not None:
            before_row, before_kind = _ledger_ref(conn, args.before)
            before_key = [before_row["created"], before_kind, before_row["id"]]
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
                   "body,attachments,in_reply_to AS reply_id,needs_reply,urgent "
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
                   "body,attachments,reply_to_post AS reply_id,0 AS needs_reply,urgent "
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
        if author is not None:
            sql += " AND from_contact=?"
            parameters.append(author)
        if since is not None:
            sql += " AND created>=?"
            parameters.append(since)
        if until is not None:
            sql += " AND created<=?"
            parameters.append(until)
        if key is not None:
            sql += " AND (created,kind,id)<(?,?,?)"
            parameters.extend(key)
        if before_key is not None:
            sql += " AND (created,kind,id)<(?,?,?)"
            parameters.extend(before_key)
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


def _around(conn, args):
    conn.execute("BEGIN")
    try:
        center, kind = _ledger_ref(conn, args.around)
        if kind == "room":
            select = ("SELECT 'room' AS kind,id,created,from_contact,NULL AS to_contact,room_id,"
                      "body,attachments,reply_to_post AS reply_id,0 AS needs_reply,urgent FROM room_posts")
            where = "room_id=?"
            params = [center["room_id"]]
            scope_argv = ["--room", f"r{center['room_id']}"]
        else:
            select = ("SELECT 'dm' AS kind,id,created,from_contact,to_contact,NULL AS room_id,"
                      "body,attachments,in_reply_to AS reply_id,needs_reply,urgent FROM direct_messages")
            # IS rather than = preserves NULL/system-origin conversations.
            where = "((from_contact IS ? AND to_contact IS ?) OR (from_contact IS ? AND to_contact IS ?))"
            params = [center["from_contact"], center["to_contact"], center["to_contact"], center["from_contact"]]
            scope_argv = (["--contact", f"u{center['from_contact']}", "--with", f"u{center['to_contact']}"]
                          if center["from_contact"] is not None else None)
        older = conn.execute(select + " WHERE " + where + " AND (created,id)<=(?,?) "
                             "ORDER BY created DESC,id DESC LIMIT ?",
                             [*params, center["created"], center["id"], args.limit + 1]).fetchall()
        newer = conn.execute(select + " WHERE " + where + " AND (created,id)>(?,?) "
                             "ORDER BY created,id LIMIT ?",
                             [*params, center["created"], center["id"], args.limit + 1]).fetchall()
        older_count = min(len(older), (args.limit + 1) // 2)
        newer_count = min(len(newer), args.limit - older_count)
        older_count = min(len(older), args.limit - newer_count)
        rows = [*older[:older_count][::-1], *newer[:newer_count]]
        messages = [_message(conn, row, _attachments(row["attachments"])) for row in rows]
        result = {"ok": True, "mode": "history", "order": "oldest-first", "read_only": True,
                  "around": args.around, "messages": messages,
                  "has_more_older": len(older) > older_count,
                  "has_more_newer": len(newer) > newer_count,
                  "has_more": len(older) > older_count or len(newer) > newer_count}
        if result["has_more_older"] and scope_argv:
            result["older_query"] = ["bus", "history", *scope_argv, "--before", messages[0]["ref"]]
        if result["has_more_newer"] and scope_argv:
            result["latest_query"] = ["bus", "history", *scope_argv]
        if any(message["attachments"] for message in messages):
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
              "urgent": bool(row["urgent"]),
              "priority": bool(row["urgent"]),
              "reply_to": f"{prefix}:{row['reply_id']}" if row["reply_id"] is not None else None}
    if row["kind"] == "dm":
        result["to"] = contact(row["to_contact"])
        result["needs_reply"] = bool(row["needs_reply"])
        # Optional delivery evidence; absence after GC does not mean never delivered.
        inbox = conn.execute("SELECT id,acked_at,abandoned_at FROM inbox_items WHERE dm_id=?",
                             (row["id"],)).fetchone()
        result["delivery"] = ({"inbox_id": inbox["id"], "acked_at": inbox["acked_at"],
                               "abandoned_at": inbox["abandoned_at"]} if inbox else None)
        if inbox:
            from .urgent import receipt_evidence
            result["delivery"].update(receipt_evidence(conn, inbox["id"]))
    else:
        room = conn.execute("SELECT name,archived_at FROM rooms WHERE id=?", (row["room_id"],)).fetchone()
        result["room"] = {"room": f"r{row['room_id']}", "name": room["name"],
                          "archived": room["archived_at"] is not None}
        result["mentions"] = [{**contact(m["contact_id"]), "needs_reply": bool(m["needs_reply"])}
                              for m in conn.execute("SELECT contact_id,needs_reply FROM post_mentions "
                                                    "WHERE post_id=? ORDER BY contact_id", (row["id"],))]
    return result
