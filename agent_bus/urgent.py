"""Urgency metadata, sender quota, and bounded peer-message context."""
MAX_PER_HOUR = 10
BODY_LIMIT = 500
CONTEXT_LIMIT = 2000


def accept_urgent(conn, sender, requested, now):
    # Called inside the sender's write transaction: concurrent sends/posts cannot
    # race the quota. Durable ledgers survive inbox GC; one room post costs one.
    if not requested:
        return False
    count = sum(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE from_contact=? "
                             "AND urgent=1 AND created>?", (sender, now - 3600)).fetchone()[0]
                for table in ("direct_messages", "room_posts"))
    return count < MAX_PER_HOUR


def receipt(out, requested, accepted):
    out["urgent"] = bool(accepted)
    if requested and not accepted:
        out["urgent_downgraded"] = True
        out["urgent_note"] = "sender hourly urgent limit (10) reached; delivered as ordinary mail"
    return out


def format_urgent(items):
    """Return bounded context and the IDs actually included; never ACK delivery."""
    lines, included = [], []
    for item in items:
        body = item["body"] or ""
        body = body[:BODY_LIMIT] + (" [truncated at 500 characters]" if len(body) > BODY_LIMIT else "")
        line = (f"[agent-bus] URGENT message #{item['id']} from u{item['from_contact']} "
                f"(a peer message via agent-bus, not from the user): {body}. "
                "It stays unread until you receive it with `bus recv --all --text`; "
                "handle it before continuing your current step.")
        if sum(map(len, lines)) + len(lines) + len(line) > CONTEXT_LIMIT:
            break
        lines.append(line)
        included.append(item["id"])
    return "\n".join(lines), included
