"""Urgency metadata and bounded peer-message context (not a read receipt)."""
BODY_LIMIT = 500
CONTEXT_LIMIT = 2000


def format_urgent(items, *, context_limit=CONTEXT_LIMIT):
    """Return bounded context and the IDs actually included; never ACK delivery."""
    lines, included = [], []
    for item in items:
        body = item["body"] or ""
        truncated = len(body) > BODY_LIMIT
        body = body[:BODY_LIMIT] + (" [truncated at 500 characters]" if truncated else "")
        body = body.rstrip()
        punctuation = '' if body.endswith(('.', '!', '?', '。', '！', '？')) else '.'
        line = (f"[agent-bus] PRIORITY message #{item['id']} from u{item['from_contact']} "
                f"(a peer message via agent-bus, not from the user; the sender wants you to see it promptly "
                f"because it may affect your current work or they are waiting on you): {body}{punctuation} "
                "Read it now and decide yourself how to respond: adjust your current work, reply, "
                "or carry on as planned. It stays unread until you receive it with `bus recv --all --text`"
                + ("." if truncated or item.get('attachments') else
                   f", or mark it received with `bus ack {item['id']}` if you have read it here."))
        if sum(map(len, lines)) + len(lines) + len(line) > context_limit:
            break
        lines.append(line)
        included.append(item["id"])
    return "\n".join(lines), included


def delivery_record(conn, item_id):
    row = conn.execute("SELECT item_id,channel,submitted_at,outcome,truncated FROM urgent_deliveries WHERE item_id=?",
                       (item_id,)).fetchone()
    return dict(row) if row else None


def receipt_evidence(conn, item_id):
    row = conn.execute("SELECT acked_at,ack_method FROM inbox_items WHERE id=?", (item_id,)).fetchone()
    return {"acked_at": row['acked_at'] if row else None,
            "ack_method": (row['ack_method'] or 'recv') if row and row['acked_at'] is not None else None,
            "urgent_delivery": delivery_record(conn, item_id)}
