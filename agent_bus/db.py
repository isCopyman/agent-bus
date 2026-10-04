"""SQLite schema and connection helpers for the contact/room model."""

import os
import sqlite3
import re
import time
import unicodedata
from pathlib import Path

SCHEMA_VERSION = 8


class SchemaError(RuntimeError):
    def __init__(self, code, detail, hint=None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.hint = hint


def resolve_db(arg, *, create_parent=True):
    path = arg or os.environ.get("BUS_DB") \
        or os.path.join(os.path.expanduser("~"), ".agent-bus", "bus.db")
    if create_parent:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    return path


def connect_readonly(path, *, timeout=5.0):
    """Open an existing schema without creating, repairing, or migrating it."""
    try:
        conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
    except sqlite3.OperationalError as exc:
        raise SchemaError("history-db-unavailable", "cannot open existing history database") from exc
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        conn.close()
        raise SchemaError("history-schema-mismatch",
                          f"history requires schema {SCHEMA_VERSION}; found {version}",
                          "upgrade the daemon separately; history never migrates databases")
    return conn


def connect(path):
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    try:
        _init_schema(conn)
    except Exception:
        conn.close()
        raise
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
        _repair_schema6_rooms(conn)
        return
    if ver == 4:
        _migrate_v4_to_v5(conn)
        ver = 5
    if ver == 5:
        _migrate_v5_to_v6(conn)
        ver = 6
    if ver == 6:
        _repair_schema6_rooms(conn)
        _migrate_v6_to_v7(conn)
        ver = 7
    if ver == 7:
        _migrate_v7_to_v8(conn)
        return
    legacy_tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('identities','identities_v1','messages','messages_v1')"
    ).fetchall()
    if ver in (1, 2, 3) or legacy_tables:
        raise SchemaError(
            "legacy-db-unsupported",
            f"role-mailbox schema {ver or 'legacy'} cannot be opened as a 0.8 database",
            "back it up, create an empty database, then run `bus import-legacy <old-bus.db>`",
        )
    conn.executescript(
        """
        CREATE TABLE contacts (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            kind         TEXT NOT NULL CHECK (kind IN ('agent','human')),
            display_name TEXT NOT NULL,
            name_key     TEXT NOT NULL,
            name_source  TEXT NOT NULL CHECK (name_source IN ('manual','title_seed','fallback')),
            harness      TEXT,
            machine_name TEXT,
            cwd_label    TEXT,
            session_title TEXT,
            title_observed_at REAL,
            created      REAL NOT NULL,
            last_seen    REAL NOT NULL,
            retired_at   REAL
        );
        CREATE INDEX contact_name_lookup ON contacts(name_key);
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
        CREATE TABLE contact_title_history (
            contact_id  INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
            title       TEXT NOT NULL,
            title_key   TEXT NOT NULL,
            observed_at REAL NOT NULL,
            PRIMARY KEY (contact_id, title_key)
        );
        CREATE INDEX contact_title_lookup ON contact_title_history(title_key);
        CREATE TABLE rooms (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            name_key    TEXT NOT NULL,
            created_by  INTEGER NOT NULL REFERENCES contacts(id),
            created     REAL NOT NULL,
            archived_at REAL
        );
        CREATE UNIQUE INDEX active_room_name ON rooms(name_key) WHERE archived_at IS NULL;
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
        CREATE TABLE direct_messages (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            from_contact  INTEGER REFERENCES contacts(id),
            to_contact    INTEGER NOT NULL REFERENCES contacts(id),
            body          TEXT NOT NULL,
            attachments   TEXT,
            needs_reply   INTEGER NOT NULL DEFAULT 0,
            in_reply_to   INTEGER REFERENCES direct_messages(id),
            created       REAL NOT NULL
        );
        CREATE INDEX direct_message_pair
            ON direct_messages(from_contact,to_contact,id);
        CREATE TABLE inbox_items (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            to_contact    INTEGER NOT NULL REFERENCES contacts(id),
            kind          TEXT NOT NULL CHECK (kind IN ('dm','mention','follow','system')),
            from_contact  INTEGER REFERENCES contacts(id),
            body          TEXT NOT NULL,
            attachments   TEXT,
            needs_reply   INTEGER NOT NULL DEFAULT 0,
            in_reply_to   INTEGER,
            dm_id         INTEGER REFERENCES direct_messages(id),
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
        CREATE UNIQUE INDEX inbox_dm ON inbox_items(dm_id) WHERE dm_id IS NOT NULL;
        CREATE TABLE legacy_imports (
            id          INTEGER PRIMARY KEY CHECK (id=1),
            source_path TEXT NOT NULL,
            imported_at REAL NOT NULL
        );
        CREATE TABLE migration_reports (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            version INTEGER NOT NULL,
            kind    TEXT NOT NULL,
            detail  TEXT NOT NULL,
            created REAL NOT NULL
        );
        """
    )
    conn.execute("PRAGMA user_version = 6")
    conn.commit()
    _migrate_v6_to_v7(conn)
    _migrate_v7_to_v8(conn)


def _migrate_v7_to_v8(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] == 7:
            conn.execute("ALTER TABLE inbox_items ADD COLUMN ack_method TEXT")
            conn.execute("CREATE TABLE urgent_deliveries (item_id INTEGER PRIMARY KEY REFERENCES inbox_items(id) "
                         "ON DELETE CASCADE,channel TEXT NOT NULL CHECK(channel IN ('hook','queue')),"
                         "submitted_at REAL NOT NULL,outcome TEXT NOT NULL CHECK(outcome IN ('ok','failed','uncertain')),"
                         "truncated INTEGER NOT NULL CHECK(truncated IN (0,1)))")
            conn.execute("PRAGMA user_version=8")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _migrate_v6_to_v7(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] == 6:
            for table in ("direct_messages", "room_posts", "inbox_items"):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN urgent INTEGER NOT NULL DEFAULT 0 CHECK(urgent IN (0,1))")
            conn.execute("PRAGMA user_version = 7")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _room_name_index_state(conn):
    desired = False
    inline_unique = False
    for row in conn.execute("PRAGMA index_list(rooms)"):
        columns = [item["name"] for item in conn.execute(
            f"PRAGMA index_info({row['name']!r})"
        )]
        if columns != ["name_key"] or not row["unique"]:
            continue
        if row["name"] == "active_room_name" and row["partial"]:
            desired = True
        if row["origin"] == "u":
            inline_unique = True
    return desired, inline_unique


def _repair_schema6_rooms(conn):
    """Repair schema-6 databases produced by the pre-release v5 migration."""
    desired, inline_unique = _room_name_index_state(conn)
    if desired and not inline_unique:
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        desired, inline_unique = _room_name_index_state(conn)
        if desired and not inline_unique:
            conn.commit()
            return
        conn.execute(
            "CREATE TABLE rooms_repair (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "name TEXT NOT NULL,name_key TEXT NOT NULL,"
            "created_by INTEGER NOT NULL REFERENCES contacts(id),"
            "created REAL NOT NULL,archived_at REAL)"
        )
        conn.execute(
            "INSERT INTO rooms_repair(id,name,name_key,created_by,created,archived_at) "
            "SELECT id,name,name_key,created_by,created,archived_at FROM rooms"
        )
        conn.execute("DROP TABLE rooms")
        conn.execute("ALTER TABLE rooms_repair RENAME TO rooms")
        conn.execute(
            "CREATE UNIQUE INDEX active_room_name "
            "ON rooms(name_key) WHERE archived_at IS NULL"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS migration_reports ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,version INTEGER NOT NULL,"
            "kind TEXT NOT NULL,detail TEXT NOT NULL,created REAL NOT NULL)"
        )
        conn.execute(
            "INSERT INTO migration_reports(version,kind,detail,created) VALUES(6,?,?,?)",
            ("rooms-active-name-repair",
             "replaced pre-release global room-name uniqueness with the active-room index",
             time.time()),
        )
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise sqlite3.IntegrityError(
                f"foreign key check failed during schema 6 room repair: {broken}"
            )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _normalized_key(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _migrate_v4_to_v5(conn):
    """Upgrade the deployed contact database atomically in place."""
    import time

    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP INDEX IF EXISTS active_contact_name")
        conn.execute("ALTER TABLE contacts ADD COLUMN name_source TEXT NOT NULL DEFAULT 'manual' "
                     "CHECK (name_source IN ('manual','title_seed','fallback'))")
        conn.execute("ALTER TABLE contacts ADD COLUMN machine_name TEXT")
        conn.execute("ALTER TABLE contacts ADD COLUMN session_title TEXT")
        conn.execute("ALTER TABLE contacts ADD COLUMN title_observed_at REAL")
        conn.execute(
            "CREATE TABLE rooms_v5 (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "name TEXT NOT NULL,name_key TEXT NOT NULL,"
            "created_by INTEGER NOT NULL REFERENCES contacts(id),"
            "created REAL NOT NULL,archived_at REAL)"
        )
        conn.execute(
            "INSERT INTO rooms_v5(id,name,name_key,created_by,created,archived_at) "
            "SELECT id,name,name_key,created_by,created,archived_at FROM rooms"
        )
        conn.execute("DROP TABLE rooms")
        conn.execute("ALTER TABLE rooms_v5 RENAME TO rooms")
        statements = [
            "CREATE INDEX contact_name_lookup ON contacts(name_key)",
            "CREATE UNIQUE INDEX active_room_name ON rooms(name_key) WHERE archived_at IS NULL",
            """CREATE TABLE contact_title_history (
                contact_id  INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
                title       TEXT NOT NULL,
                title_key   TEXT NOT NULL,
                observed_at REAL NOT NULL,
                PRIMARY KEY (contact_id, title_key)
            )""",
            "CREATE INDEX contact_title_lookup ON contact_title_history(title_key)",
            """CREATE TABLE migration_reports (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                version INTEGER NOT NULL,
                kind    TEXT NOT NULL,
                detail  TEXT NOT NULL,
                created REAL NOT NULL
            )""",
        ]
        for statement in statements:
            conn.execute(statement)

        # Schema 4's importer made globally duplicated roles unique by changing
        # role -> role@project[-N]. Display names are now allowed to repeat, so
        # restore only names that exactly match that generated pattern.
        rows = conn.execute(
            "SELECT c.id,c.display_name,m.alias,r.name room_name "
            "FROM contacts c JOIN room_members m ON m.contact_id=c.id "
            "JOIN rooms r ON r.id=m.room_id WHERE m.alias IS NOT NULL "
            "ORDER BY c.id,r.id"
        ).fetchall()
        restored = set()
        for row in rows:
            if row["id"] in restored:
                continue
            pattern = rf"^{re.escape(row['alias'])}@{re.escape(row['room_name'])}(?:-[2-9][0-9]*)?$"
            if re.fullmatch(pattern, row["display_name"], re.IGNORECASE):
                conn.execute(
                    "UPDATE contacts SET display_name=?,name_key=? WHERE id=?",
                    (row["alias"], _normalized_key(row["alias"]), row["id"]),
                )
                restored.add(row["id"])

        # This should be impossible under schema 4's unique index, but record
        # the factual conflict if a hand-edited database reaches migration.
        conflicts = conn.execute(
            "SELECT room_id,alias_key,GROUP_CONCAT(contact_id) contacts "
            "FROM room_members WHERE alias_key IS NOT NULL AND left_at IS NULL "
            "GROUP BY room_id,alias_key HAVING COUNT(*)>1"
        ).fetchall()
        for row in conflicts:
            conn.execute(
                "INSERT INTO migration_reports(version,kind,detail,created) VALUES(5,?,?,?)",
                ("room-alias-conflict",
                 f"r{row['room_id']} alias key {row['alias_key']!r}: {row['contacts']}",
                 time.time()),
            )
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise sqlite3.IntegrityError(f"foreign key check failed during schema 5 migration: {broken}")
        conn.execute("PRAGMA user_version = 5")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_v5_to_v6(conn):
    """Split durable direct-message history from disposable inbox delivery state."""
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE direct_messages ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "from_contact INTEGER REFERENCES contacts(id),"
            "to_contact INTEGER NOT NULL REFERENCES contacts(id),"
            "body TEXT NOT NULL,attachments TEXT,needs_reply INTEGER NOT NULL DEFAULT 0,"
            "in_reply_to INTEGER REFERENCES direct_messages(id),"
            "created REAL NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX direct_message_pair "
            "ON direct_messages(from_contact,to_contact,id)"
        )
        conn.execute(
            "INSERT INTO direct_messages(id,from_contact,to_contact,body,attachments,"
            "needs_reply,in_reply_to,created) "
            "SELECT i.id,i.from_contact,i.to_contact,i.body,i.attachments,i.needs_reply,"
            "CASE WHEN EXISTS(SELECT 1 FROM inbox_items parent "
            "WHERE parent.kind='dm' AND parent.id=i.in_reply_to) "
            "THEN i.in_reply_to ELSE NULL END,i.created "
            "FROM inbox_items i WHERE i.kind='dm' ORDER BY i.id"
        )
        conn.execute(
            "ALTER TABLE inbox_items ADD COLUMN dm_id INTEGER REFERENCES direct_messages(id)"
        )
        conn.execute("UPDATE inbox_items SET dm_id=id WHERE kind='dm'")
        conn.execute(
            "CREATE UNIQUE INDEX inbox_dm ON inbox_items(dm_id) WHERE dm_id IS NOT NULL"
        )
        max_id = conn.execute("SELECT COALESCE(MAX(id),0) FROM direct_messages").fetchone()[0]
        conn.execute("DELETE FROM sqlite_sequence WHERE name='direct_messages'")
        conn.execute(
            "INSERT INTO sqlite_sequence(name,seq) VALUES('direct_messages',?)", (max_id,)
        )
        broken = conn.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise sqlite3.IntegrityError(
                f"foreign key check failed during schema 6 migration: {broken}"
            )
        conn.execute("PRAGMA user_version = 6")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


__all__ = ["SCHEMA_VERSION", "SchemaError", "connect", "resolve_db"]
