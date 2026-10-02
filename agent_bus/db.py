"""SQLite schema and connection helpers for the contact/room model."""

import os
import sqlite3

SCHEMA_VERSION = 4


class SchemaError(RuntimeError):
    def __init__(self, code, detail, hint=None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.hint = hint


def resolve_db(arg):
    path = arg or os.environ.get("BUS_DB") \
        or os.path.join(os.path.expanduser("~"), ".agent-bus", "bus.db")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    return path


def connect(path):
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    _init_schema(conn)
    return conn


def _init_schema(conn):
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver > SCHEMA_VERSION:
        raise SchemaError(
            "future-schema",
            f"database schema {ver} is newer than supported schema {SCHEMA_VERSION}",
            "upgrade agent-bus before opening this database",
        )
    if ver == SCHEMA_VERSION:
        return
    legacy_tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('identities','identities_v1','messages','messages_v1')"
    ).fetchall()
    if ver in (1, 2, 3) or legacy_tables:
        raise SchemaError(
            "legacy-db-unsupported",
            f"role-mailbox schema {ver or 'legacy'} cannot be opened as a 0.5 database",
            "back it up, create an empty database, then run `bus import-legacy <old-bus.db>`",
        )
    conn.executescript(
        """
        CREATE TABLE contacts (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            kind         TEXT NOT NULL CHECK (kind IN ('agent','human')),
            display_name TEXT NOT NULL,
            name_key     TEXT NOT NULL,
            harness      TEXT,
            cwd_label    TEXT,
            created      REAL NOT NULL,
            last_seen    REAL NOT NULL,
            retired_at   REAL
        );
        CREATE UNIQUE INDEX active_contact_name
            ON contacts(name_key) WHERE retired_at IS NULL;
        CREATE TABLE contact_bindings (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            credential     TEXT NOT NULL,
            contact_id     INTEGER NOT NULL REFERENCES contacts(id),
            bound_at       REAL NOT NULL,
            released_at    REAL,
            release_reason TEXT
        );
        CREATE UNIQUE INDEX one_live_binding
            ON contact_bindings(contact_id) WHERE released_at IS NULL;
        CREATE UNIQUE INDEX one_live_credential
            ON contact_bindings(credential) WHERE released_at IS NULL;
        CREATE TABLE claim_audit (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            contact_id     INTEGER NOT NULL REFERENCES contacts(id),
            at             REAL NOT NULL,
            old_binding_id INTEGER REFERENCES contact_bindings(id),
            new_binding_id INTEGER REFERENCES contact_bindings(id),
            method         TEXT NOT NULL
        );
        CREATE TABLE rooms (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            name_key    TEXT NOT NULL UNIQUE,
            created_by  INTEGER NOT NULL REFERENCES contacts(id),
            created     REAL NOT NULL,
            archived_at REAL
        );
        CREATE TABLE room_members (
            room_id           INTEGER NOT NULL REFERENCES rooms(id),
            contact_id        INTEGER NOT NULL REFERENCES contacts(id),
            alias             TEXT,
            alias_key         TEXT,
            follow_all        INTEGER NOT NULL DEFAULT 0,
            last_read_post_id INTEGER NOT NULL DEFAULT 0,
            joined_at         REAL NOT NULL,
            left_at           REAL,
            PRIMARY KEY (room_id, contact_id)
        );
        CREATE UNIQUE INDEX active_room_alias
            ON room_members(room_id, alias_key)
            WHERE alias_key IS NOT NULL AND left_at IS NULL;
        CREATE TABLE room_posts (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id        INTEGER NOT NULL REFERENCES rooms(id),
            from_contact   INTEGER NOT NULL REFERENCES contacts(id),
            body           TEXT NOT NULL,
            attachments    TEXT,
            reply_to_post  INTEGER,
            created        REAL NOT NULL
        );
        CREATE INDEX room_post_order ON room_posts(room_id, id);
        CREATE TABLE post_mentions (
            post_id     INTEGER NOT NULL REFERENCES room_posts(id),
            contact_id  INTEGER NOT NULL REFERENCES contacts(id),
            needs_reply INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (post_id, contact_id)
        );
        CREATE TABLE inbox_items (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            to_contact    INTEGER NOT NULL REFERENCES contacts(id),
            kind          TEXT NOT NULL CHECK (kind IN ('dm','mention','follow','system')),
            from_contact  INTEGER REFERENCES contacts(id),
            body          TEXT NOT NULL,
            attachments   TEXT,
            needs_reply   INTEGER NOT NULL DEFAULT 0,
            in_reply_to   INTEGER,
            room_id       INTEGER REFERENCES rooms(id),
            post_id       INTEGER REFERENCES room_posts(id),
            first_post_id INTEGER,
            last_post_id  INTEGER,
            post_count    INTEGER,
            created       REAL NOT NULL,
            claimed_at    REAL,
            lease_until   REAL,
            acked_at      REAL,
            attempts      INTEGER NOT NULL DEFAULT 0,
            abandoned_at  REAL
        );
        CREATE INDEX inbox_ready ON inbox_items(
            to_contact, acked_at, abandoned_at, lease_until, id
        );
        CREATE TABLE legacy_imports (
            id          INTEGER PRIMARY KEY CHECK (id=1),
            source_path TEXT NOT NULL,
            imported_at REAL NOT NULL
        );
        """
    )
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


__all__ = ["SCHEMA_VERSION", "SchemaError", "connect", "resolve_db"]
