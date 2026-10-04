"""Pure, client-side receive presentation; never reads or acknowledges inboxes."""
import json
import re
from datetime import datetime


def _history_time(value):
    try:
        return datetime.fromtimestamp(value).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown time"


def _history_contact(contact):
    address = contact.get("contact")
    return str(contact.get("name") or "unknown") + (f"({address})" if address else "")


def _history_size(value):
    if not isinstance(value, (int, float)) or value < 0:
        return ""
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:g}{unit}" if size == int(size) else f"{size:.1f}{unit}"
        size /= 1024


def format_history(result, *, code=0, verbose=False):
    """Historical ledger IDs are not inbox IDs; never suggest delivery/reply actions."""
    if not isinstance(result, dict):
        return "Unrecognized history result: " + _dump(result) + "\n"
    if not result.get("ok") or code:
        return f"Error (exit {code or 2}): " + _dump(result) + "\n"
    lines = [f"History ({len(result.get('messages', []))}) | {result.get('order', 'newest-first')} | read-only",
             "Historical records only; use recv/owed to receive work and check reply obligations."]
    if result.get("around"):
        lines.append(f"Context around {result['around']} | more older={result['has_more_older']} | more newer={result['has_more_newer']}")
    for message in result.get("messages", []):
        route = _history_contact(message["from"])
        if message.get("to"):
            route += " → " + _history_contact(message["to"])
        if message.get("room"):
            room = message["room"]
            route += f" → {room['name']}({room['room']})"
        header = f"{message['ref']} | {_history_time(message['created'])} | {route}"
        if message.get("priority") or message.get("urgent"):
            header += " | PRIORITY"
        if message.get("reply_to"):
            header += " | re " + message["reply_to"]
        lines.append(header)
        if message.get("mentions"):
            lines.append("提及: " + ", ".join("@" + _history_contact(contact)
                         + (" [requested reply]" if verbose and contact.get("needs_reply") else "")
                         for contact in message["mentions"]))
        if verbose and "needs_reply" in message:
            lines.append("Original request: " + ("reply requested" if message["needs_reply"] else "no reply requested")
                         + " (historical; use owed for current obligations)")
        if verbose and "delivery" in message:
            delivery = message["delivery"]
            if delivery is None:
                lines.append("Delivery: no retained evidence (may have been garbage-collected)")
            else:
                evidence = [f"Inbox #{delivery['inbox_id']}"]
                if delivery.get("acked_at") is not None:
                    evidence.append("ACKed " + _history_time(delivery["acked_at"]))
                    evidence.append("method=" + str(delivery.get("ack_method") or "recv"))
                urgent_delivery = delivery.get("urgent_delivery")
                if urgent_delivery:
                    evidence.append(f"{urgent_delivery['channel']} submission {urgent_delivery['outcome']} "
                                    + _history_time(urgent_delivery['submitted_at']))
                if delivery.get("abandoned_at") is not None:
                    evidence.append("abandoned " + _history_time(delivery["abandoned_at"]))
                if len(evidence) == 1:
                    evidence.append("no recorded ACK or abandonment")
                lines.append("Delivery: " + "; ".join(evidence))
        for attachment in message.get("attachments", []):
            size = _history_size(attachment.get("size"))
            lines.append("附件: " + attachment.get("name", "attachment") + (f" ({size})" if size else ""))
            if verbose and attachment.get("sha256"):
                lines.append("  SHA256: " + attachment["sha256"])
        lines.extend([message["body"], "===="])
    if result.get("attachment_hint"):
        lines.append(result["attachment_hint"])
    if result.get("next_cursor"):
        lines.append("Next page: repeat the same filters with --cursor " + result["next_cursor"])
    for key in ("older_query", "latest_query"):
        if result.get(key):
            lines.append(key + " (argv): " + _dump(result[key]))
    return "\n".join(lines) + "\n"


def _dump(value):
    return json.dumps(value, ensure_ascii=False)


def _address(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r"[1-9][0-9]*", value)


def _positive_id(value):
    return type(value) is int and value > 0


def _message(message):
    if not isinstance(message, dict):
        return "Unrecognized item: " + _dump(message)
    kind = message.get("kind", "unknown")
    sender = message.get("from_contact")
    room = message.get("room")
    item_id = message.get("id")
    post_id = message.get("post_id")
    required = message.get("needs_reply") is True
    lines = [f"Inbox #{item_id} | From: {message.get('from') or 'unknown'} "
             f"({sender or 'no contact'}) | {kind}"]
    if message.get("priority") or message.get("urgent"):
        lines[0] += " | PRIORITY"
    earlier = message.get("urgent_delivery")
    if earlier and earlier.get("outcome") == "ok":
        when = _history_time(earlier["submitted_at"])
        detail = ("earlier submission was a truncated copy; full body below" if earlier["truncated"]
                  else "same message; do not act on it twice")
        lines.append(f"Earlier sent to you via {earlier['channel']} at {when} ({detail}).")
    if room is not None or message.get("room_name") is not None:
        lines.append(f"Room: {message.get('room_name') or room} ({room})"
                     + (f" | Post #{post_id}" if post_id is not None else ""))
    if "in_reply_to" in message:
        lines.append(f"In reply to inbox #{message['in_reply_to']}")
    lines.append("Reply required" if required else "No reply required")
    reply = None
    if _address(sender, "u"):
        if kind == "dm" and _positive_id(item_id):
            reply = f'bus send --to {sender} --reply-to {item_id} --body "..."'
        elif kind == "mention" and _address(room, "r") and _positive_id(post_id):
            reply = (f'bus post --room {room} --reply-to {post_id}'
                     f' --mention {sender} --body "..."')
    if reply:
        lines.append(("Reply required: " if required else "Optional reply: ") + reply)
    if kind == "follow" and _address(room, "r"):
        lines.append(f"Read room: bus read --room {room}")
        if "first_post_id" in message or "last_post_id" in message:
            lines.append(f"Posts: {message.get('first_post_id')}..{message.get('last_post_id')}"
                         f" | Count: {message.get('post_count', 'unknown')}")
    for attachment in message.get("attachments") or []:
        if isinstance(attachment, dict) and attachment.get("file"):
            lines.append(f"Attachment: {attachment['file']}"
                         + (f" ({attachment['name']})" if attachment.get("name") else ""))
        else:
            lines.append("Attachment (no local file): " + _dump(attachment))
    delivery = message.get("delivery") or {}
    if isinstance(delivery, dict):
        if delivery.get("redelivered"):
            lines.append(f"Warning: redelivered; attempt {delivery.get('attempt')}; "
                         "check the stable inbox ID before repeating work")
        if delivery.get("ack_required"):
            lines.append("Warning: delivery NOT ACKed; "
                         + str(delivery.get("ack_hint") or "inspect JSON delivery details"))
        if delivery.get("state") not in (None, "acked"):
            lines.append("Delivery: " + _dump(delivery))
    else:
        lines.append("Delivery: " + _dump(delivery))
    body = message.get("body", "")
    lines.append("Body:\n" + (body if isinstance(body, str) else _dump(body)))
    known = {"id", "kind", "from", "from_contact", "to", "to_contact", "body",
             "created", "dm_id", "in_reply_to", "room", "room_id", "room_name",
             "post_id", "first_post_id", "last_post_id", "post_count", "needs_reply",
             "reply_hint", "read_hint", "attachments", "note", "delivery", "urgent", "priority", "urgent_delivery"}
    extra = {key: value for key, value in message.items() if key not in known}
    if extra:
        lines.append("Additional fields: " + _dump(extra))
    return "\n".join(lines)


def format_recv(result, *, code=0, wait_timeout=None):
    """Render the final receive object, after the existing delivery/ACK path."""
    if not isinstance(result, dict):
        return "Unrecognized recv result: " + _dump(result) + "\n"
    lines = []
    if not result.get("ok") or code:
        lines.append(f"Error (exit {code or 2}): {result.get('error') or 'receive/delivery failed'}")
    for key in ("detail", "hint", "warning", "delivery_error", "delivery_ack_errors"):
        if key in result:
            value = result[key]
            lines.append(f"{key}: " + (value if isinstance(value, str) else _dump(value)))
    messages = result.get("messages")
    if messages is None:
        messages = [result["msg"]] if result.get("msg") is not None else []
    owed = result.get("owed") or []
    if not isinstance(messages, list) or not isinstance(owed, list):
        return "Unrecognized recv result: " + _dump(result) + "\n"
    if messages or owed:
        lines.append(f"New messages ({len(messages)})")
        lines.extend(_message(item) + "\n====" for item in messages)
        if owed:
            lines.append(f"Outstanding replies ({len(owed)})")
            lines.extend(_message(item) + "\n====" for item in owed)
    elif result.get("ok") and not code:
        suffix = f" (wait {wait_timeout:g}s timed out)" if wait_timeout is not None else ""
        lines.append("No new messages" + suffix)
    if result.get("pending_left"):
        lines.append(f"Pending messages remaining: {result['pending_left']}")
    known = {"ok", "error", "detail", "hint", "warning", "delivery_error",
             "delivery_ack_errors", "messages", "msg", "owed", "pending_left"}
    extra = {key: value for key, value in result.items() if key not in known}
    if extra:
        lines.append("Additional fields: " + _dump(extra))
    return "\n".join(lines) + "\n"
