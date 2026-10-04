"""One-shot import from the schema-3 project/role database."""

import os
import sqlite3
import time

from .identity import name_key, validate_public_name


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _import_name(target, desired, project):
    del target, project
    return validate_public_name(desired, "display name")


def cmd_import_legacy(target, args):
    source_path = os.path.abspath(os.path.expanduser(args.legacy_db))
    if not os.path.isfile(source_path):
        return {"ok": False, "error": "legacy-db-not-found", "path": source_path}
    occupied = sum(target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                   for table in ("contacts", "contact_bindings", "claim_audit", "rooms",
                                 "room_members", "room_posts", "post_mentions", "inbox_items",
                                 "direct_messages", "legacy_imports", "contact_title_history",
                                 "migration_reports"))
    if occupied:
        return {"ok": False, "error": "target-not-empty",
                "detail": "import-legacy requires an empty current-schema database"}
    source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    try:
        version = source.execute("PRAGMA user_version").fetchone()[0]
        if version != 3:
            return {"ok": False, "error": "not-schema-3", "source_schema": version}
        identities = source.execute(
            "SELECT project,role,session_id,last_seen FROM identities_v1 "
            "ORDER BY project,role").fetchall()
        message_cols = _columns(source, "messages_v1")
        messages = source.execute("SELECT * FROM messages_v1 ORDER BY id").fetchall()
        report = {"contacts": 0, "rooms": 0, "messages": 0,
                  "skipped_identities": [], "skipped_messages": [],
                  "alias_conflicts": []}
        if args.dry_run:
            valid = [row for row in identities if row["session_id"]]
            report["contacts"] = len({row["session_id"] for row in valid})
            report["rooms"] = len({row["project"] or "default" for row in valid})
            report["skipped_identities"] = [
                {"project": row["project"], "role": row["role"], "reason": "missing-session"}
                for row in identities if not row["session_id"]]
            valid_keys = {(row["project"] or "default", row["role"]): row["session_id"]
                          for row in valid}
            for row in messages:
                project = row["project"] or "default"
                from_project = (row["from_project"] if "from_project" in message_cols
                                else project) or project
                sender_ok = row["from_role"] is None or (from_project, row["from_role"]) in valid_keys
                if (project, row["to_role"]) in valid_keys and sender_ok:
                    report["messages"] += 1
                else:
                    report["skipped_messages"].append(row["id"])
            return {"ok": True, "action": "dry-run", **report}

        target.execute("BEGIN IMMEDIATE")
        credential_to_contact = {}
        key_to_contact = {}
        for row in identities:
            project = row["project"] or "default"
            if not row["session_id"]:
                report["skipped_identities"].append(
                    {"project": project, "role": row["role"], "reason": "missing-session"})
                continue
            contact_id = credential_to_contact.get(row["session_id"])
            if contact_id is None:
                display, key = _import_name(target, row["role"], project)
                cur = target.execute(
                    "INSERT INTO contacts(kind,display_name,name_key,name_source,created,last_seen) "
                    "VALUES('agent',?,?,'manual',?,?)",
                    (display, key, time.time(), row["last_seen"] or 0))
                contact_id = cur.lastrowid
                target.execute(
                    "INSERT INTO contact_bindings(credential,contact_id,bound_at) VALUES(?,?,?)",
                    (row["session_id"], contact_id, time.time()))
                credential_to_contact[row["session_id"]] = contact_id
                report["contacts"] += 1
            else:
                target.execute("UPDATE contacts SET last_seen=MAX(last_seen,?) WHERE id=?",
                               (row["last_seen"] or 0, contact_id))
            key_to_contact[(project, row["role"])] = contact_id

        project_to_room = {}
        for project in sorted({key[0] for key in key_to_contact}):
            display = project
            try:
                display, key = validate_public_name(project, "room name")
            except ValueError:
                display = f"legacy-{project.strip() or 'room'}"
                key = display.casefold()
            creator = next(contact for (proj, _), contact in key_to_contact.items() if proj == project)
            cur = target.execute(
                "INSERT INTO rooms(name,name_key,created_by,created) VALUES(?,?,?,?)",
                (display, key, creator, time.time()))
            project_to_room[project] = cur.lastrowid
            report["rooms"] += 1
        for (project, role), contact_id in key_to_contact.items():
            alias = role.strip()
            try:
                _, alias_key = name_key(alias)
            except ValueError:
                alias = f"legacy-{contact_id}"
                alias_key = alias.casefold()
            existing = target.execute(
                "SELECT alias,alias_key FROM room_members WHERE room_id=? AND contact_id=?",
                (project_to_room[project], contact_id)).fetchone()
            if existing:
                if existing["alias_key"] != alias_key:
                    report["alias_conflicts"].append(
                        {"project": project, "role": role, "contact": f"u{contact_id}",
                         "kept": existing["alias"]})
                continue
            try:
                target.execute(
                    "INSERT INTO room_members(room_id,contact_id,alias,alias_key,joined_at) "
                    "VALUES(?,?,?,?,?)",
                    (project_to_room[project], contact_id, alias, alias_key, time.time()))
            except sqlite3.IntegrityError:
                occupied = target.execute(
                    "SELECT contact_id,alias FROM room_members WHERE room_id=? AND alias_key=? "
                    "AND left_at IS NULL",
                    (project_to_room[project], alias_key)).fetchone()
                report["alias_conflicts"].append(
                    {"project": project, "role": role, "contact": f"u{contact_id}",
                     "kept_by": f"u{occupied['contact_id']}" if occupied else None})

        for row in messages:
            project = row["project"] or "default"
            recipient = key_to_contact.get((project, row["to_role"]))
            from_project = (row["from_project"] if "from_project" in message_cols
                            else project) or project
            sender = (key_to_contact.get((from_project, row["from_role"]))
                      if row["from_role"] is not None else None)
            if recipient is None or (row["from_role"] is not None and sender is None):
                report["skipped_messages"].append(row["id"])
                continue
            acked = (row["acked_at"] if "acked_at" in message_cols else row["consumed_at"])
            target.execute(
                "INSERT INTO direct_messages(id,from_contact,to_contact,body,attachments,"
                "needs_reply,in_reply_to,created) VALUES(?,?,?,?,?,?,?,?)",
                (row["id"], sender, recipient, row["body"], row["attachments"],
                 row["needs_reply"], None, row["created"]),
            )
            target.execute(
                "INSERT INTO inbox_items(id,to_contact,kind,from_contact,body,attachments,"
                "needs_reply,in_reply_to,dm_id,created,claimed_at,lease_until,acked_at,attempts,abandoned_at) "
                "VALUES(?,?,'dm',?,?,?,?,?,?,?,NULL,NULL,?,?,?)",
                (row["id"], recipient, sender, row["body"], row["attachments"],
                 row["needs_reply"], row["in_reply_to"], row["id"], row["created"], acked,
                 row["attempts"] if "attempts" in message_cols else (1 if acked else 0),
                 row["abandoned_at"] if "abandoned_at" in message_cols else None))
            report["messages"] += 1
        target.execute(
            "UPDATE direct_messages SET in_reply_to=(SELECT i.in_reply_to FROM inbox_items i "
            "WHERE i.dm_id=direct_messages.id) WHERE EXISTS (SELECT 1 FROM inbox_items i "
            "JOIN direct_messages parent ON parent.id=i.in_reply_to "
            "WHERE i.dm_id=direct_messages.id)"
        )
        max_id = target.execute("SELECT COALESCE(MAX(id),0) FROM inbox_items").fetchone()[0]
        target.execute("DELETE FROM sqlite_sequence WHERE name='inbox_items'")
        target.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('inbox_items',?)", (max_id,))
        target.execute("DELETE FROM sqlite_sequence WHERE name='direct_messages'")
        target.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('direct_messages',?)", (max_id,))
        target.execute("INSERT INTO legacy_imports(id,source_path,imported_at) VALUES(1,?,?)",
                       (source_path, time.time()))
        target.commit()
        return {"ok": True, "action": "imported", **report}
    except Exception:
        if target.in_transaction:
            target.rollback()
        raise
    finally:
        source.close()
