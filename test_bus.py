#!/usr/bin/env python
"""Regression tests for agent-bus 0.8. Stdlib only: python test_bus.py"""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error


HERE = os.path.dirname(os.path.abspath(__file__))
BUS = os.path.join(HERE, "bus.py")
PASSED = []


def check(name, condition):
    assert condition, f"FAIL: {name}"
    PASSED.append(name)


def clean_env():
    env = os.environ.copy()
    for key in ("BUS_URL", "BUS_TOKEN", "BUS_TOKEN_FILE", "BUS_CA", "BUS_CONFIG",
                "BUS_PROJECT", "BUS_ROLE", "BUS_SESSION", "CODEX_SESSION_ID",
                "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "GROK_SESSION_ID",
                "BUS_PRESENCE_SNAPSHOT", "BUS_TRANSCRIPT_PATH"):
        env.pop(key, None)
    return env


def run(db, *argv, expect=None):
    env = clean_env()
    env["BUS_SERVER_INTERNAL"] = "1"
    env["BUS_DB"] = db
    proc = subprocess.run([sys.executable, BUS, *map(str, argv)], env=env,
                          capture_output=True, text=True, encoding="utf-8")
    if expect is not None:
        assert proc.returncode == expect, (argv, proc.returncode, proc.stdout, proc.stderr)
    assert proc.stdout.strip(), (argv, proc.returncode, proc.stderr)
    return json.loads(proc.stdout)


def ack(db, session, message, *legacy):
    return run(db, "ack", message["id"], "--attempt", message["delivery"]["attempt"],
               "--session", session, *legacy)


def enroll(db, session, name):
    return run(db, "whoami", "--session", session, "--name", name)


def fresh(tmp, name):
    return os.path.join(tmp, name + ".db")


def test_identity_and_names(tmp):
    db = fresh(tmp, "identity")
    first = enroll(db, "aaaaaa-alice-session", "alice")
    check("whoami enrols stable public contact", first["enrolled"] and first["contact"] == "u1")
    again = run(db, "whoami", "--session", "aaaaaa")
    check("unique session prefix resolves existing contact", not again["enrolled"] and again["contact"] == "u1")
    missing = run(db, "send", "--to", "alice", "--body", "x",
                  "--session", "zzzzzz-unknown", expect=2)
    check("non-whoami command never auto-enrols", missing["error"] == "not-enrolled")
    second = enroll(db, "bbbbbb-bob-session", "alice")
    check("duplicate display names are preserved", second["name"] == "alice"
          and second["name_source"] == "manual")
    ambiguous = run(db, "send", "--to", "alice", "--body", "x",
                    "--session", "aaaaaa", expect=2)
    check("duplicate display-name routing returns candidate cards",
          ambiguous["error"] == "ambiguous-contact"
          and {item["contact"] for item in ambiguous["candidates"]} == {"u1", "u2"}
          and all("match_reason" in item for item in ambiguous["candidates"]))
    renamed = run(db, "name", "bob", "--session", "bbbbbb")
    check("contact can rename itself", renamed["name"] == "bob")
    contacts = run(db, "contacts", "--session", "aaaaaa")
    check("contacts lists factual public identities", [c["contact"] for c in contacts["contacts"]] == ["u1", "u2"])
    conn = sqlite3.connect(db)
    credentials = [row[0] for row in conn.execute("SELECT credential FROM contact_bindings")]
    conn.close()
    check("local trust model stores full session for prefix matching",
          credentials == ["aaaaaa-alice-session", "bbbbbb-bob-session"])


def test_identity_concurrency_prefix_and_human(tmp):
    db = fresh(tmp, "identity-edge")
    run(db, "doctor")
    env = clean_env()
    env.update({"BUS_SERVER_INTERNAL": "1", "BUS_DB": db})
    command = [sys.executable, BUS, "whoami", "--session", "same00-full-session",
               "--name", "same"]
    processes = [subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for _ in range(2)]
    results = [process.communicate(timeout=10) for process in processes]
    parsed = [json.loads(stdout) for stdout, _ in results]
    check("concurrent whoami creates one stable contact",
          all(process.returncode == 0 for process in processes)
          and {item["contact"] for item in parsed} == {"u1"})

    enroll(db, "shared-one-session", "one")
    enroll(db, "shared-two-session", "two")
    ambiguous = run(db, "whoami", "--session", "shared", expect=2)
    check("ambiguous session prefix is rejected", ambiguous["error"] == "session-ambiguous")
    run(db, "retire", "--session", "shared-one")
    historical = run(db, "whoami", "--session", "shared", expect=2)
    check("released bindings still participate in prefix ambiguity",
          historical["error"] == "session-ambiguous")

    human_db = fresh(tmp, "human")
    human_credential = os.path.join(tmp, "human-credential")
    human_env = clean_env()
    human_env.update({"BUS_SERVER_INTERNAL": "1", "BUS_DB": human_db,
                      "BUS_HUMAN_CREDENTIAL": human_credential})
    first = subprocess.run([sys.executable, BUS, "whoami", "--human", "--name", "person"],
                           env=human_env, capture_output=True, text=True)
    second = subprocess.run([sys.executable, BUS, "contacts", "--human"], env=human_env,
                            capture_output=True, text=True)
    first_json, second_json = json.loads(first.stdout), json.loads(second.stdout)
    check("human credential persists without exposing it",
          first.returncode == second.returncode == 0 and first_json["kind"] == "human"
          and second_json["self"] == first_json["contact"]
          and open(human_credential, encoding="utf-8").read().strip() not in first.stdout)
    accidental = subprocess.run([sys.executable, BUS, "contacts"], env=human_env,
                                capture_output=True, text=True)
    check("missing session never falls back to human identity",
          accidental.returncode == 2 and json.loads(accidental.stdout)["error"]
          == "session-required")


def test_titles_search_and_resolution(tmp):
    db = fresh(tmp, "titles-search")
    fallback = run(db, "whoami", "--session", "aaaaaa-fallback")
    check("missing explicit name and title uses a marked fallback",
          fallback["name_source"] == "fallback")
    promoted = run(db, "whoami", "--session", "aaaaaa-fallback",
                   "--client-session-title", "Payments redesign")
    check("first observed title upgrades fallback exactly once",
          promoted["name"] == "Payments redesign"
          and promoted["name_source"] == "title_seed")
    frozen = run(db, "whoami", "--session", "aaaaaa-fallback",
                 "--client-session-title", "Different task")
    check("later title changes do not rename a title-seeded contact",
          frozen["name"] == "Payments redesign" and frozen["session_title"] == "Different task")
    manual = run(db, "whoami", "--session", "bbbbbb-manual", "--name", "Reviewer",
                 "--client-session-title", "Secret task")
    check("automatic title never overrides a manual name",
          manual["name"] == "Reviewer" and manual["name_source"] == "manual")

    for label in "ABCDEFGHIJK":
        run(db, "whoami", "--session", "aaaaaa-fallback",
            "--client-session-title", f"topic-{label}-unique")
    old = run(db, "contacts", "--session", "bbbbbb-manual", "--find", "Different task")
    kept = run(db, "contacts", "--session", "bbbbbb-manual", "--find", "topic-B-unique")
    pruned = run(db, "contacts", "--session", "bbbbbb-manual", "--find", "topic-A-unique")
    check("title search labels retained history and caps it at ten distinct titles",
          old["contacts"] == [] and kept["contacts"][0]["match_reason"] == ["past_title"]
          and pruned["contacts"] == [])

    route_db = fresh(tmp, "routing")
    enroll(route_db, "sender-session", "sender")
    enroll(route_db, "target-b-session", "beta")
    enroll(route_db, "target-c-session", "buddy-name")
    run(route_db, "room", "create", "one", "--session", "sender", "--members", "u2")
    run(route_db, "room", "alias", "one", "buddy", "--session", "target-b")
    run(route_db, "room", "create", "two", "--session", "sender", "--members", "u2")
    run(route_db, "room", "alias", "two", "buddy", "--session", "target-b")
    unique_alias = run(route_db, "send", "--to", "buddy", "--session", "sender",
                       "--body", "same target")
    check("same alias across common rooms resolves only when all point to one contact",
          unique_alias["sent"][0]["to_contact"] == "u2")
    run(route_db, "room", "create", "three", "--session", "sender", "--members", "u3")
    run(route_db, "room", "alias", "three", "buddy", "--session", "target-c")
    conflicting_aliases = run(route_db, "send", "--to", "buddy", "--session", "sender",
                              "--body", "ambiguous aliases", expect=2)
    check("conflicting aliases across common rooms cannot be overridden by another match",
          conflicting_aliases["error"] == "ambiguous-contact"
          and {item["contact"] for item in conflicting_aliases["candidates"]} == {"u2", "u3"})
    run(route_db, "room", "alias", "one", "buddy-name", "--session", "target-b")
    cross_namespace = run(route_db, "send", "--to", "buddy-name", "--session", "sender",
                          "--body", "must not guess", expect=2)
    check("global name and common-room alias disagreement is ambiguous",
          cross_namespace["error"] == "ambiguous-contact"
          and {item["contact"] for item in cross_namespace["candidates"]} == {"u2", "u3"})
    scoped = run(route_db, "send", "--to", "buddy-name", "--room", "one",
                 "--session", "sender", "--body", "room context")
    check("explicit room context resolves a DM alias without posting to the room",
          scoped["sent"][0]["to_contact"] == "u2")
    found = run(route_db, "contacts", "--session", "sender", "--find", "buddy-name")
    check("fuzzy directory search is read-only and explains every match",
          {item["contact"] for item in found["contacts"]} == {"u2", "u3"}
          and all(item["match_reason"] for item in found["contacts"]))

    unicode_db = fresh(tmp, "unicode-names")
    enroll(unicode_db, "unicode-one-session", "Ａlice")
    enroll(unicode_db, "unicode-two-session", "alice")
    normalized = run(unicode_db, "send", "--to", "ALICE", "--session", "unicode-one",
                     "--body", "x", expect=2)
    check("NFKC plus casefold detects confusable duplicate display names",
          normalized["error"] == "ambiguous-contact"
          and len(normalized["candidates"]) == 2)


def test_metadata_collectors_and_help(tmp):
    from agent_bus.metadata import session_title

    codex_home = os.path.join(tmp, "codex-home")
    os.makedirs(codex_home)
    with open(os.path.join(codex_home, "session_index.jsonl"), "w", encoding="utf-8") as stream:
        stream.write(json.dumps({"id": "exact-session", "title": "Indexed title"}) + "\n")
        stream.write(json.dumps({"id": "other-session", "title": "Wrong title"}) + "\n")
    old_codex_home = os.environ.get("CODEX_HOME")
    os.environ["CODEX_HOME"] = codex_home
    try:
        check("Codex title lookup requires an exact session-index match",
              session_title("codex", "exact-session") == "Indexed title"
              and session_title("codex", "exact") is None)
    finally:
        if old_codex_home is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = old_codex_home
    transcript = os.path.join(tmp, "claude.jsonl")
    with open(transcript, "w", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "ai-title", "title": "AI title"}) + "\n")
        stream.write(json.dumps({"type": "custom-title", "customTitle": "Custom title"}) + "\n")
    check("Claude title lookup prefers the last exact transcript title event",
          session_title("claude", "unused", transcript) == "Custom title")

    help_text = subprocess.run([sys.executable, BUS, "--help"], env=clean_env(),
                               capture_output=True, text=True, encoding="utf-8").stdout
    send_help = subprocess.run([sys.executable, BUS, "send", "--help"], env=clean_env(),
                               capture_output=True, text=True, encoding="utf-8").stdout
    check("top-level help groups canonical commands and hides compatibility commands",
          all(label in help_text for label in ("Daily", "Rooms", "Identity", "Maintenance"))
          and all(name not in help_text for name in ("register", " leave", " quit", " mark-read")))
    check("legacy routing parameters stay functional but hidden from command help",
          "--from" not in send_help and "--project" not in send_help)


def test_legacy_compatibility(tmp):
    db = fresh(tmp, "legacy")
    a = run(db, "register", "--as", "alice", "--project", "demo",
            "--session", "aaaaaa-alice")
    run(db, "register", "--as", "alice-dev", "--project", "dev",
        "--session", "aaaaaa")
    b = run(db, "register", "--as", "bob", "--project", "demo",
            "--session", "bbbbbb-bob")
    check("legacy register enrols and reports deprecation",
          a["contact"] == "u1" and b["contact"] == "u2" and "deprecated" in a)
    rooms = run(db, "rooms", "--session", "aaaaaa")
    check("one contact may join multiple legacy projects", len(rooms["rooms"]) == 2)
    sent = run(db, "send", "--to", "bob", "--from", "alice", "--project", "demo",
               "--session", "aaaaaa", "--body", "legacy request")
    received = run(db, "recv", "--as", "bob", "--project", "demo",
                   "--session", "bbbbbb", "--all")
    msg = received["messages"][0]
    check("legacy send resolves room alias", sent["sent"][0]["msgid"] == msg["id"] and msg["from"] == "alice")
    acked = ack(db, "bbbbbb", msg, "--as", "bob", "--project", "demo")
    check("legacy ack remains functional", acked["ok"] and "deprecated" in acked)
    debt = run(db, "owed", "--as", "bob", "--project", "demo", "--session", "bbbbbb")
    check("legacy owed sees ACKed request", [item["id"] for item in debt["owed"]] == [msg["id"]])
    run(db, "send", "--to", "alice", "--from", "bob", "--project", "demo",
        "--session", "bbbbbb", "--reply-to", msg["id"], "--body", "done")
    check("legacy structured reply clears debt",
          run(db, "owed", "--session", "bbbbbb")["owed"] == [])
    listing = run(db, "ls", "--project", "demo")
    check("legacy ls maps to room roster without session", {x["role"] for x in listing["identities"]} == {"alice", "bob"})
    broadcast = run(db, "send", "--broadcast", "--from", "alice", "--project", "demo",
                    "--session", "aaaaaa", "--body", "x", expect=2)
    check("legacy broadcast gives explicit room migration", broadcast["error"] == "broadcast-removed")
    leaving = run(db, "leave", "--as", "alice", "--project", "demo",
                  "--session", "aaaaaa", expect=2)
    check("ambiguous legacy exit refuses with replacement", leaving["deprecated"].startswith("bus room leave"))
    cross = run(db, "send", "--to", "dev:alice-dev", "--from", "bob",
                "--project", "demo", "--session", "bbbbbb", "--body", "cross-project")
    cross_pending = run(db, "inbox", "--session", "aaaaaa")["pending"]
    check("legacy project-role address resolves the target room alias",
          "deprecated" in cross and any(item["body"] == "cross-project"
                                        for item in cross_pending))

    takeover_db = fresh(tmp, "legacy-takeover")
    run(takeover_db, "register", "--as", "worker", "--project", "demo",
        "--session", "oldold-session")
    takeover = run(takeover_db, "register", "--as", "worker", "--project", "demo",
                   "--session", "newnew-session", "--takeover")
    check("legacy takeover maps to an audited contact claim",
          takeover["contact"] == "u1"
          and run(takeover_db, "whoami", "--session", "oldold", expect=2)["error"]
          == "session-released")
    dup_member_db = fresh(tmp, "legacy-dup-member")
    run(dup_member_db, "whoami", "--session", "host-full-session-0001", "--name", "host")
    run(dup_member_db, "whoami", "--session", "peer-one-full-session", "--name", "peer")
    run(dup_member_db, "whoami", "--session", "peer-two-full-session", "--name", "peer")
    dup_create = run(dup_member_db, "room", "create", "ops", "--members", "peer",
                     "--session", "host-full", expect=2)
    check("creating a room with a duplicated member name reports candidates",
          dup_create["error"] == "room-create-failed"
          and "ambiguous" in dup_create.get("detail", ""))
    dup_add = run(dup_member_db, "room", "create", "ops2", "--session", "host-full")
    dup_add_result = run(dup_member_db, "room", "add", "ops2", "peer",
                         "--session", "host-full", expect=2)
    check("adding a duplicated member name to a room reports candidates",
          dup_add_result["error"] == "ambiguous-contact"
          and len(dup_add_result["candidates"]) == 2)

    namespace_db = fresh(tmp, "legacy-namespaces")
    first_role = run(namespace_db, "register", "--as", "worker", "--project", "one",
                     "--session", "worker-one-session")
    second_role = run(namespace_db, "register", "--as", "worker", "--project", "two",
                      "--session", "worker-two-session")
    check("legacy roles remain scoped independently per project",
          first_role["role"] == second_role["role"] == "worker"
          and first_role["contact"] != second_role["contact"])


def test_delivery_and_debts(tmp):
    db = fresh(tmp, "delivery")
    enroll(db, "aaaaaa-sender", "sender")
    enroll(db, "bbbbbb-receiver", "receiver")
    sent = run(db, "send", "--to", "u2", "--session", "aaaaaa", "--body", "work")
    first = run(db, "recv", "--session", "bbbbbb", "--delivery-lease", "1")["msg"]
    blocked = run(db, "recv", "--session", "bbbbbb")["msg"]
    check("active lease prevents double delivery", blocked is None)
    time.sleep(1.05)
    second = run(db, "recv", "--session", "bbbbbb")["msg"]
    check("expired lease redelivers stable id with attempt", second["id"] == first["id"] and second["delivery"]["attempt"] == 2)
    stale = run(db, "ack", first["id"], "--attempt", 1, "--session", "bbbbbb", expect=2)
    check("stale delivery attempt cannot ACK", stale["error"] == "stale-or-unknown-delivery")
    ack(db, "bbbbbb", second)
    repeated = ack(db, "bbbbbb", second)
    check("repeating ACK for the same delivery attempt is idempotent",
          repeated["ok"] and repeated["already_acked"])
    check("ACKed request becomes debt", len(run(db, "owed", "--session", "bbbbbb")["owed"]) == 1)
    replied = run(db, "send", "--to", "u1", "--session", "bbbbbb", "--reply-to",
                  sent["sent"][0]["msgid"], "--body", "result")
    check("direct reply clears route-specific debt", run(db, "owed", "--session", "bbbbbb")["owed"] == [])
    reply_delivery = run(db, "recv", "--session", "aaaaaa")["msg"]
    ack(db, "aaaaaa", reply_delivery)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE inbox_items SET acked_at=? WHERE id=?",
                 (time.time() - 2 * 86400, replied["sent"][0]["msgid"]))
    conn.execute("UPDATE inbox_items SET acked_at=? WHERE id=?",
                 (time.time(), sent["sent"][0]["msgid"]))
    conn.commit()
    conn.close()
    run(db, "gc", "--days", "1")
    check("GC cannot revive a reply settled in the durable DM ledger",
          run(db, "owed", "--session", "bbbbbb")["owed"] == [])


def drain_and_ack(db, session):
    batch = run(db, "recv", "--session", session, "--all")["messages"]
    for message in batch:
        ack(db, session, message)
    return batch


def test_rooms_mentions_reads_and_follow(tmp):
    db = fresh(tmp, "rooms")
    enroll(db, "aaaaaa-a", "alice")
    enroll(db, "bbbbbb-b", "bob")
    enroll(db, "cccccc-c", "carol")
    created = run(db, "room", "create", "team", "--session", "aaaaaa", "--members", "u2,u3")
    check("room create writes one shared room", created["room"] == "r1")
    run(db, "room", "alias", "team", "bob-role", "--session", "bbbbbb")
    run(db, "room", "follow", "team", "--session", "cccccc")
    drain_and_ack(db, "bbbbbb")
    drain_and_ack(db, "cccccc")
    post = run(db, "post", "--room", "team", "--session", "aaaaaa",
               "--body", "question", "--mention", "bob-role", "--ask")
    check("structured mention resolves room alias", post["mentions"] == ["u2"] and post["ask"])
    mention = drain_and_ack(db, "bbbbbb")[0]
    check("mentioned member receives room-aware ask hint",
          mention["kind"] == "mention" and mention["post_id"] == 1
          and mention["room_name"] == "team"
          and "bus post --room r1 --reply-to 1" in mention["reply_hint"])
    check("ACKed room ask becomes independent debt", len(run(db, "owed", "--session", "bbbbbb")["owed"]) == 1)
    unread = run(db, "read", "--room", "team", "--session", "bbbbbb")
    after_local_read = run(db, "rooms", "--session", "bbbbbb")["rooms"][0]["unread"]
    check("local read advances only after stdout delivery",
          unread["advance_to"] == 1 and after_local_read == 0)
    run(db, "mark-read", "--room", "team", "--post", 1, "--session", "bbbbbb")
    after_mark = run(db, "rooms", "--session", "bbbbbb")["rooms"][0]["unread"]
    check("explicit mark-read remains idempotent", after_mark == 0)
    run(db, "post", "--room", "team", "--session", "bbbbbb", "--body", "answer",
        "--reply-to", 1, "--mention", "u1")
    check("following mention reply hint clears the room ask",
          run(db, "owed", "--session", "bbbbbb")["owed"] == [])
    run(db, "post", "--room", "team", "--session", "aaaaaa", "--body", "news 1")
    run(db, "post", "--room", "team", "--session", "aaaaaa", "--body", "news 2")
    carol_pending = run(db, "inbox", "--session", "cccccc")["pending"]
    follows = [item for item in carol_pending if item["kind"] == "follow"]
    check("unclaimed follow notifications coalesce structurally",
          len(follows) == 1 and follows[0]["post_count"] >= 2)
    ask_again = run(db, "post", "--room", "team", "--session", "aaaaaa",
                    "--body", "second ask", "--mention", "u2", "--ask")
    drain_and_ack(db, "bbbbbb")
    refused = run(db, "room", "leave", "team", "--session", "bbbbbb", expect=2)
    check("room leave protects unresolved asks", refused["error"] == "unresolved-room-asks")
    forced = run(db, "room", "leave", "team", "--session", "bbbbbb", "--force")
    check("forced room leave records abandonment", forced["left"] and forced["abandoned"] >= 1)
    archived = run(db, "room", "archive", "team", "--session", "aaaaaa")
    check("peer member may archive room", archived["archived"])
    blocked = run(db, "post", "--room", "r1", "--session", "aaaaaa",
                  "--body", "late", expect=2)
    check("archived room is read-only", blocked["error"] == "room-archived")
    replacement = run(db, "room", "create", "team", "--session", "aaaaaa")
    old_room = run(db, "room", "info", "r1", "--session", "aaaaaa")
    active_room = run(db, "room", "info", "team", "--session", "aaaaaa")
    check("archived rooms release their name and remain addressable only by rN",
          replacement["room"] == "r2" and old_room["archived"]
          and active_room["room"] == "r2" and not active_room["archived"])


def test_room_resolution_and_follow_edges(tmp):
    db = fresh(tmp, "room-edges")
    enroll(db, "aaaaaa-a", "alice")
    enroll(db, "bbbbbb-b", "bob")
    enroll(db, "cccccc-c", "carol")
    enroll(db, "dddddd-d", "userOutside")
    run(db, "room", "create", "team", "--session", "aaaaaa", "--members", "u3")
    drain_and_ack(db, "cccccc")
    run(db, "room", "alias", "team", "bob", "--session", "aaaaaa")
    added = run(db, "room", "add", "team", "u2", "--session", "aaaaaa")
    drain_and_ack(db, "bbbbbb")
    alias_wins = run(db, "post", "--room", "team", "--session", "cccccc",
                     "--body", "scoped", "--mention", "bob")
    check("room alias may equal a display name and wins in explicit room context",
          added["added"] == "u2" and alias_wins["mentions"] == ["u1"])
    drain_and_ack(db, "aaaaaa")
    run(db, "room", "alias", "team", "lead", "--session", "aaaaaa")
    run(db, "room", "alias", "team", "userOutside", "--session", "bbbbbb")
    alias_post = run(db, "post", "--room", "team", "--session", "aaaaaa",
                     "--body", "alias wins", "--mention", "userOutside")
    check("u-prefixed alias resolves inside room before global display name",
          alias_post["mentions"] == ["u2"])
    drain_and_ack(db, "bbbbbb")

    textual = run(db, "post", "--room", "team", "--session", "aaaaaa",
                  "--body", "hello @bob")
    check("textual at-name is inert", textual["mentions"] == []
          and run(db, "inbox", "--session", "bbbbbb")["pending"] == [])
    nonmember = run(db, "post", "--room", "team", "--session", "aaaaaa",
                    "--body", "x", "--mention", "u4", expect=2)
    check("mention rejects non-members", nonmember["error"] == "mention-not-member")
    run(db, "post", "--room", "team", "--session", "bbbbbb", "--body", "quoted",
        "--reply-to", textual["post"])
    check("quoted room reply does not notify original author",
          run(db, "inbox", "--session", "aaaaaa")["pending"] == [])

    run(db, "room", "follow", "team", "--session", "cccccc")
    first_post = run(db, "post", "--room", "team", "--session", "aaaaaa", "--body", "one")
    leased = run(db, "recv", "--session", "cccccc")["msg"]
    run(db, "post", "--room", "team", "--session", "aaaaaa", "--body", "two")
    two_items = [item for item in run(db, "inbox", "--session", "cccccc")["pending"]
                 if item["kind"] == "follow"]
    check("leased follow is not mutated by a new post", len(two_items) == 2
          and leased["post_id"] == first_post["post"])
    merged = run(db, "requeue", leased["id"], "--attempt", leased["delivery"]["attempt"],
                 "--session", "cccccc")
    remaining = [item for item in run(db, "inbox", "--session", "cccccc")["pending"]
                 if item["kind"] == "follow"]
    check("requeue merges compatible follow hints", len(merged["merged_follow_items"]) == 1
          and len(remaining) == 1 and remaining[0]["post_count"] == 2)
    ack(db, "cccccc", run(db, "recv", "--session", "cccccc")["msg"])
    run(db, "room", "follow", "team", "--off", "--session", "cccccc")
    run(db, "post", "--room", "team", "--session", "aaaaaa", "--body", "three")
    check("disabled follow stops new notifications",
          [item for item in run(db, "inbox", "--session", "cccccc")["pending"]
           if item["kind"] == "follow"] == [])

    long_body = "x" * 2100
    run(db, "post", "--room", "team", "--session", "aaaaaa", "--body", long_body,
        "--mention", "u2")
    long_mention = run(db, "inbox", "--session", "bbbbbb")["pending"][-1]
    check("long mention snapshot points back to shared history",
          "truncated" in long_mention["body"] and "--around" in long_mention["body"])


def test_room_history_search(tmp):
    db = fresh(tmp, "room-search")
    enroll(db, "aaaaaa-alice-search", "alice")
    enroll(db, "bbbbbb-bob-search", "bob")
    enroll(db, "cccccc-carol-search", "carol")
    run(db, "room", "create", "alpha", "--session", "aaaaaa", "--members", "u2")
    run(db, "room", "create", "archive", "--session", "aaaaaa", "--members", "u2")
    run(db, "room", "create", "left", "--session", "aaaaaa", "--members", "u2")
    drain_and_ack(db, "bbbbbb")

    long_body = "prefix " + ("x" * 230) + " Needle_PCT% phrase " + ("y" * 230)
    first = run(db, "post", "--room", "alpha", "--session", "aaaaaa",
                "--body", long_body)
    second = run(db, "post", "--room", "alpha", "--session", "bbbbbb",
                 "--body", "alpha second exact 100% _value", "--reply-to", first["post"])
    third = run(db, "post", "--room", "alpha", "--session", "aaaaaa",
                "--body", "other latest needle_pct% phrase")
    archived = run(db, "post", "--room", "archive", "--session", "aaaaaa",
                   "--body", "archived needle_pct% phrase")
    left = run(db, "post", "--room", "left", "--session", "aaaaaa",
               "--body", "left needle_pct% phrase")
    run(db, "room", "archive", "archive", "--session", "aaaaaa")
    run(db, "room", "leave", "left", "--session", "bbbbbb")

    attachment_path = os.path.join(tmp, "证据_100%_Q1.txt")
    with open(attachment_path, "w", encoding="utf-8") as stream:
        stream.write("attachment body is deliberately not indexed")
    attachment_post = run(db, "post", "--room", "alpha", "--session", "aaaaaa",
                          "--body", "filename-only hit", "--attach", attachment_path)
    ask = run(db, "post", "--room", "alpha", "--session", "aaaaaa",
              "--body", "debt sentinel", "--mention", "u2", "--ask")
    drain_and_ack(db, "bbbbbb")
    run(db, "send", "--to", "u2", "--session", "aaaaaa", "--body", "needle-private")

    conn = sqlite3.connect(db)
    conn.executemany("UPDATE room_posts SET created=? WHERE id=?", [
        (100, first["post"]), (200, second["post"]), (300, third["post"]),
        (400, archived["post"]), (500, left["post"]),
        (600, attachment_post["post"]), (700, ask["post"]),
    ])
    before_cursor = conn.execute(
        "SELECT last_read_post_id FROM room_members WHERE room_id=1 AND contact_id=2"
    ).fetchone()[0]
    conn.commit()
    conn.close()
    owed_before = [item["id"] for item in run(db, "owed", "--session", "bbbbbb")["owed"]]

    page = run(db, "read", "--search", "needle_pct%", "phrase", "--session", "bbbbbb",
               "--limit", "2")
    check("cross-room search returns newest current memberships including archived rooms",
          [hit["post"] for hit in page["hits"]] == [archived["post"], third["post"]]
          and page["hits"][0]["archived"] and not page["hits"][1]["archived"]
          and page["next_before_hit"] == third["post"])
    next_page = run(db, "read", "--search", "needle_pct%", "phrase",
                    "--before-hit", third["post"], "--session", "bbbbbb")
    check("search pagination uses the globally unique post id and excludes rooms already left",
          [hit["post"] for hit in next_page["hits"]] == [first["post"]]
          and left["post"] not in [hit["post"] for hit in page["hits"] + next_page["hits"]])

    literal = run(db, "read", "--search", "Needle_PCT%", "--room", "alpha",
                  "--session", "bbbbbb")
    first_hit = next(hit for hit in literal["hits"] if hit["post"] == first["post"])
    check("LIKE wildcards are escaped and snippets expose character offsets and truncation",
          {hit["post"] for hit in literal["hits"]} == {first["post"], third["post"]}
          and first_hit["snippet"]["truncated_before"]
          and first_hit["snippet"]["truncated_after"]
          and first_hit["snippet"]["text"][first_hit["snippet"]["match_start"]:
                                        first_hit["snippet"]["match_end"]] == "Needle_PCT%")

    file_hit = run(db, "read", "--search", "100%_Q1", "--session", "bbbbbb")
    check("search matches attachment filenames without reading attachment bodies",
          [hit["post"] for hit in file_hit["hits"]] == [attachment_post["post"]]
          and file_hit["hits"][0]["attachment_matches"] == ["证据_100%_Q1.txt"]
          and file_hit["hits"][0]["snippet"] is None)
    unicode_file_hit = run(db, "read", "--search", "证据", "--session", "bbbbbb")
    check("search decodes Unicode attachment filenames before matching",
          [hit["post"] for hit in unicode_file_hit["hits"]] == [attachment_post["post"]])

    filtered = run(db, "read", "--search", "needle_pct%", "phrase", "--session", "bbbbbb",
                   "--since", "250", "--until", "450", "--from", "u1")
    check("search filters by stable author and inclusive time range",
          [hit["post"] for hit in filtered["hits"]] == [archived["post"], third["post"]]
          and all(hit["from_contact"] == "u1" for hit in filtered["hits"]))
    bad_author = run(db, "read", "--search", "x", "--from", "alice",
                     "--session", "bbbbbb", expect=2)
    check("search author filter refuses a mutable display name",
          bad_author["error"] == "bad-search-author")

    archived_by_name = run(db, "read", "--search", "archived", "--room", "archive",
                           "--session", "bbbbbb", expect=2)
    archived_by_id = run(db, "read", "--search", "archived", "--room", "r2",
                         "--session", "bbbbbb")
    check("archived room search requires rN and marks every hit archived",
          archived_by_name["error"] == "unknown-room"
          and archived_by_id["hits"][0]["archived"])
    forbidden = run(db, "read", "--search", "needle", "--room", "alpha",
                    "--session", "cccccc", expect=2)
    check("search enforces current room membership", forbidden["error"] == "not-room-member")

    conn = sqlite3.connect(db)
    after_cursor = conn.execute(
        "SELECT last_read_post_id FROM room_members WHERE room_id=1 AND contact_id=2"
    ).fetchone()[0]
    conn.close()
    owed_after = [item["id"] for item in run(db, "owed", "--session", "bbbbbb")["owed"]]
    private = run(db, "read", "--search", "needle-private", "--session", "bbbbbb")
    check("search does not advance read state, ACK inbox items, clear debt, or search DMs",
          before_cursor == after_cursor == 0 and owed_before == owed_after
          and private["hits"] == [] and "advance_to" not in page and "mark_read" not in page)

    missing_room = run(db, "read", "--session", "bbbbbb", expect=2)
    stray_filter = run(db, "read", "--room", "alpha", "--from", "u1",
                       "--session", "bbbbbb", expect=2)
    check("ordinary read still requires room and rejects search-only filters",
          missing_room["error"] == "room-required"
          and stray_filter["error"] == "search-option-without-search")
    env = clean_env()
    env.update({"BUS_SERVER_INTERNAL": "1", "BUS_DB": db})
    conflict = subprocess.run(
        [sys.executable, BUS, "read", "--search", "x", "--around", "1",
         "--session", "bbbbbb"], env=env, capture_output=True, text=True)
    check("search mode is parser-exclusive with unread, before, and around",
          conflict.returncode == 2 and "not allowed with argument" in conflict.stderr)
    phrase = run(db, "read", "--search", '"needle_pct% phrase"', "--session", "bbbbbb")
    check("quoted search phrase is matched literally", len(phrase["hits"]) >= 1)
    unbalanced = run(db, "read", "--search", '"unclosed', "--session", "bbbbbb", expect=2)
    check("unbalanced quote in search is rejected",
          unbalanced["error"] == "bad-search-syntax")


def test_owner_query_model(tmp):
    from agent_bus.db import connect
    from agent_bus.query import query_bootstrap, query_context, query_messages

    db = fresh(tmp, "owner-query")
    enroll(db, "aaaaaa-query-alice", "alice")
    enroll(db, "bbbbbb-query-bob", "bob")
    run(db, "room", "create", "research", "--session", "aaaaaa", "--members", "u2")
    drain_and_ack(db, "bbbbbb")
    room_post = run(db, "post", "--room", "research", "--session", "aaaaaa",
                    "--body", "room architecture evidence", "--mention", "u2", "--ask")
    run(db, "post", "--room", "research", "--session", "aaaaaa",
        "--body", "author clarification", "--reply-to", str(room_post["post"]))
    request = run(db, "send", "--to", "u2", "--session", "aaaaaa",
                  "--body", "private architecture request")
    delivered = run(db, "recv", "--session", "bbbbbb", "--all")["messages"]
    for message in delivered:
        ack(db, "bbbbbb", message)
    reply = run(db, "send", "--to", "u1", "--session", "bbbbbb",
                "--reply-to", request["sent"][0]["msgid"], "--body", "private answer")
    alice_delivery = run(db, "recv", "--session", "aaaaaa", "--all")["messages"]
    for message in alice_delivery:
        ack(db, "aaaaaa", message)

    conn = connect(db)
    try:
        before = conn.execute(
            "SELECT last_read_post_id FROM room_members WHERE room_id=1 AND contact_id=2"
        ).fetchone()[0]
        pending_before = conn.execute("SELECT COUNT(*) FROM inbox_items").fetchone()[0]
        bootstrap = query_bootstrap(conn, {"2": {"wait_active": True}})
        dm_hits = query_messages(conn, {"q": "architecture", "kind": "dm"})
        room_hits = query_messages(conn, {"q": "architecture", "room": "r1"})
        contact_hits = query_messages(conn, {"contact": "u2", "limit": "1"})
        dm_context = query_context(conn, {"kind": "dm", "id": str(reply["sent"][0]["dm_id"])})
        room_context = query_context(conn, {"kind": "room", "id": str(room_post["post"])})
        after = conn.execute(
            "SELECT last_read_post_id FROM room_members WHERE room_id=1 AND contact_id=2"
        ).fetchone()[0]
        pending_after = conn.execute("SELECT COUNT(*) FROM inbox_items").fetchone()[0]
    finally:
        conn.close()
    check("owner bootstrap exposes factual contacts, rooms, and advisory waits",
          bootstrap["stats"]["contacts"] == 2 and bootstrap["stats"]["rooms"] == 1
          and bootstrap["stats"]["direct_messages"] == 2
          and bootstrap["contacts"][1]["wait_active"]
          and bootstrap["rooms"][0]["members"][1]["unread_posts"] == 2
          and bootstrap["rooms"][0]["members"][1]["pending_mentions"] == 0
          and bootstrap["rooms"][0]["members"][1]["owed_replies"] == 1)
    check("owner query unifies durable DM and room history with filters",
          [item["body"] for item in dm_hits["messages"]] == ["private architecture request"]
          and [item["body"] for item in room_hits["messages"]] == ["room architecture evidence"]
          and room_hits["messages"][0]["mentions"] == [{
              "contact": "u2", "needs_reply": True, "replied": False,
              "delivery": "acked", "attempts": 1,
          }]
          and room_hits["messages"][0]["reply_count"] == 0
          and room_hits["messages"][0]["discussion_reply_count"] == 1
          and contact_hits.get("next") is not None)
    check("owner context expands DM pairs and room ledgers without side effects",
          [item["body"] for item in dm_context["messages"]]
          == ["private architecture request", "private answer"]
          and room_context["messages"][0]["body"] == "room architecture evidence"
          and before == after == 0 and pending_before == pending_after)
    collected = run(db, "gc", "--days", "0")
    conn = connect(db)
    try:
        durable = conn.execute("SELECT body FROM direct_messages ORDER BY id").fetchall()
        durable_query = query_messages(conn, {"q": "private architecture request",
                                              "kind": "dm"})["messages"][0]
    finally:
        conn.close()
    check("GC removes delivery rows but preserves the durable direct-message ledger",
          collected["removed"]["messages"] >= 2
          and [row["body"] for row in durable]
          == ["private architecture request", "private answer"]
          and durable_query["needs_reply"] and durable_query["replied"]
          and durable_query["delivery"] is None)

def test_owner_pair_conversations(tmp):
    from agent_bus.db import connect
    from agent_bus.query import query_bootstrap, query_messages

    db = fresh(tmp, "owner-pairs")
    enroll(db, "aaaaaa-pair-alice", "alice")
    enroll(db, "bbbbbb-pair-bob", "bob")
    enroll(db, "cccccc-pair-carol", "carol")
    run(db, "room", "create", "lab", "--session", "aaaaaa", "--members", "u2")
    run(db, "post", "--room", "lab", "--session", "aaaaaa", "--body", "room note")
    run(db, "send", "--to", "u2", "--session", "aaaaaa", "--body", "alice to bob")
    run(db, "send", "--to", "u1", "--session", "bbbbbb", "--body", "bob to alice")
    run(db, "send", "--to", "u2", "--session", "cccccc", "--body", "carol to bob")
    conn = connect(db)
    try:
        pair = query_messages(conn, {"contact": "u2", "peer": "u1"})
        pair_dm = query_messages(conn, {"contact": "u1", "peer": "u2", "kind": "dm"})
        everything = query_messages(conn, {"contact": "u2"})
        bootstrap = query_bootstrap(conn)
        errors = []
        for params in ({"peer": "u1"}, {"contact": "u1", "peer": "u1"},
                       {"contact": "u1", "peer": "u2", "kind": "room"},
                       {"contact": "u1", "peer": "r2"}):
            try:
                query_messages(conn, params)
                errors.append(None)
            except ValueError as exc:
                errors.append(str(exc))
    finally:
        conn.close()
    check("peer filter shows only the direct messages between that pair",
          [item["body"] for item in pair["messages"]] == ["bob to alice", "alice to bob"]
          and [item["body"] for item in pair_dm["messages"]] == ["bob to alice", "alice to bob"]
          and pair["filters"]["peer"] == "u1"
          and {item["body"] for item in everything["messages"]}
          == {"alice to bob", "bob to alice", "carol to bob"})
    check("peer filter rejects a missing contact, itself, rooms, and bad addresses",
          all(errors) and len(errors) == 4)
    conversations = bootstrap["conversations"]
    check("bootstrap lists one entry per DM pair, most recent first",
          [item["contacts"] for item in conversations] == [["u2", "u3"], ["u1", "u2"]]
          and [item["message_count"] for item in conversations] == [1, 2]
          and conversations[0]["last_from"] == "u3"
          and conversations[1]["last_preview"] == "bob to alice")


def test_claim_retire_and_eject(tmp):
    db = fresh(tmp, "lifecycle")
    target = enroll(db, "aaaaaa-old", "worker")
    current = enroll(db, "bbbbbb-new", "temporary")
    claimed = run(db, "claim", target["contact"], "--session", "bbbbbb-new",
                  "--user-approved")
    check("authorized claim rebinds empty current contact", claimed["claimed"] and claimed["contact"] == "u1")
    released = run(db, "whoami", "--session", "aaaaaa-old", expect=2)
    check("old session reports released after claim", released["error"] == "session-released")
    contacts = run(db, "contacts", "--session", "bbbbbb")
    check("empty temporary contact is merged away", [c["contact"] for c in contacts["contacts"]] == ["u1"])
    enroll(db, "cccccc-sender", "sender")
    run(db, "send", "--to", "u1", "--session", "cccccc", "--body", "pending")
    refused = run(db, "retire", "--session", "bbbbbb", expect=2)
    check("plain retire refuses pending reply request", refused["error"] == "unresolved-requests")
    forced = run(db, "retire", "--session", "bbbbbb", "--force")
    check("force retire abandons request and retires contact", forced["retired"] and forced["release_effects"]["pending_abandoned"] == 1)
    preview = run(db, "eject", "--target", "cccccc", expect=None)
    check("eject defaults to non-mutating preview", preview["action"] == "preview")
    confirmed = run(db, "eject", "--target", "cccccc", "--confirm")
    check("confirmed eject releases selected binding", confirmed["count"] == 1)


def test_claim_fences_inflight_wait(tmp):
    db = fresh(tmp, "claim-fence")
    target = enroll(db, "oldold-alice-session", "alice")
    enroll(db, "bbbbbb-bob-session", "bob")
    env = clean_env()
    env.update({"BUS_SERVER_INTERNAL": "1", "BUS_DB": db})
    waiter = subprocess.Popen(
        [sys.executable, BUS, "recv", "--session", "oldold-alice-session", "--wait",
         "--all", "--timeout", "5", "--poll", "20"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8")
    try:
        time.sleep(0.25)
        run(db, "claim", target["contact"], "--session", "newnew-alice-session",
            "--user-approved")
        sent = run(db, "send", "--session", "bbbbbb-bob-session", "--to", target["contact"],
                   "--body", "after claim", "--notify")
        stdout, stderr = waiter.communicate(timeout=5)
        old_result = json.loads(stdout)
        pending = run(db, "inbox", "--session", "newnew-alice-session")["pending"]
        check("claim fences an already-waiting old binding before delivery",
              waiter.returncode == 2 and not stderr and old_result["error"] == "session-released"
              and any(item["id"] == sent["sent"][0]["msgid"]
                      and item["delivery"]["attempt"] == 0 for item in pending))
    finally:
        if waiter.poll() is None:
            waiter.kill()
            waiter.wait()


def create_legacy_db(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE identities_v1(project TEXT NOT NULL, role TEXT NOT NULL,
            instance TEXT NOT NULL, last_seen REAL NOT NULL, session_id TEXT,
            PRIMARY KEY(project,role));
        CREATE TABLE messages_v1(id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,to_role TEXT NOT NULL,from_project TEXT,from_role TEXT,
            body TEXT NOT NULL,attachments TEXT,needs_reply INTEGER DEFAULT 1,
            in_reply_to INTEGER,created REAL NOT NULL,consumed_at REAL,claimed_at REAL,
            lease_until REAL,acked_at REAL,attempts INTEGER NOT NULL DEFAULT 0,
            abandoned_at REAL);
        PRAGMA user_version=3;
    """)
    t = time.time()
    conn.execute("INSERT INTO identities_v1 VALUES(?,?,?,?,?)",
                 ("demo", "alice", "a", t, "aaaaaa-old"))
    conn.execute("INSERT INTO identities_v1 VALUES(?,?,?,?,?)",
                 ("demo", "bob", "b", t, "bbbbbb-old"))
    conn.execute("INSERT INTO identities_v1 VALUES(?,?,?,?,?)",
                 ("junk", "ping", "c", t, None))
    conn.execute("INSERT INTO messages_v1(project,to_role,from_project,from_role,body,"
                 "needs_reply,created) VALUES(?,?,?,?,?,?,?)",
                 ("demo", "bob", "demo", "alice", "legacy hello", 1, t))
    conn.commit()
    conn.close()


def create_schema4_db(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,
            display_name TEXT NOT NULL,name_key TEXT NOT NULL,harness TEXT,cwd_label TEXT,
            created REAL NOT NULL,last_seen REAL NOT NULL,retired_at REAL);
        CREATE UNIQUE INDEX active_contact_name
            ON contacts(name_key) WHERE retired_at IS NULL;
        CREATE TABLE rooms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,
            name_key TEXT NOT NULL UNIQUE,created_by INTEGER NOT NULL REFERENCES contacts(id),
            created REAL NOT NULL,archived_at REAL);
        CREATE TABLE room_members (
            room_id INTEGER NOT NULL REFERENCES rooms(id),
            contact_id INTEGER NOT NULL REFERENCES contacts(id),alias TEXT,alias_key TEXT,
            follow_all INTEGER NOT NULL DEFAULT 0,last_read_post_id INTEGER NOT NULL DEFAULT 0,
            joined_at REAL NOT NULL,left_at REAL,PRIMARY KEY(room_id,contact_id));
        CREATE UNIQUE INDEX active_room_alias ON room_members(room_id,alias_key)
            WHERE alias_key IS NOT NULL AND left_at IS NULL;
        CREATE TABLE inbox_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,to_contact INTEGER NOT NULL,
            kind TEXT NOT NULL,from_contact INTEGER,body TEXT NOT NULL,attachments TEXT,
            needs_reply INTEGER NOT NULL DEFAULT 0,in_reply_to INTEGER,room_id INTEGER,
            post_id INTEGER,first_post_id INTEGER,last_post_id INTEGER,post_count INTEGER,
            created REAL NOT NULL,claimed_at REAL,lease_until REAL,acked_at REAL,
            attempts INTEGER NOT NULL DEFAULT 0,abandoned_at REAL);
        PRAGMA user_version=4;
    """)
    t = time.time()
    conn.execute("INSERT INTO contacts VALUES(1,'agent','worker','worker',NULL,NULL,?,?,NULL)",
                 (t, t))
    conn.execute("INSERT INTO contacts VALUES(2,'agent','worker@other','worker@other',NULL,NULL,?,?,NULL)",
                 (t, t))
    conn.execute("INSERT INTO rooms VALUES(1,'demo','demo',1,?,?)", (t, t))
    conn.execute("INSERT INTO rooms VALUES(2,'other','other',2,?,NULL)", (t,))
    conn.execute("INSERT INTO room_members(room_id,contact_id,alias,alias_key,joined_at) "
                 "VALUES(1,1,'worker','worker',?)", (t,))
    conn.execute("INSERT INTO room_members(room_id,contact_id,alias,alias_key,joined_at) "
                 "VALUES(2,2,'worker','worker',?)", (t,))
    conn.execute(
        "INSERT INTO inbox_items(id,to_contact,kind,from_contact,body,needs_reply,created) "
        "VALUES(7,2,'dm',1,'schema four message',1,?)", (t,)
    )
    conn.execute(
        "INSERT INTO inbox_items(id,to_contact,kind,from_contact,body,needs_reply,in_reply_to,created) "
        "VALUES(8,1,'dm',2,'orphaned historical reply',0,99,?)", (t + 1,)
    )
    conn.commit()
    conn.close()


def test_schema6_in_place_migration(tmp):
    from agent_bus.db import connect

    path = fresh(tmp, "schema4-live")
    create_schema4_db(path)
    conn = connect(path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        contacts = conn.execute(
            "SELECT display_name,name_source FROM contacts ORDER BY id").fetchall()
        index_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='active_room_name'"
        ).fetchone()[0]
        dm = conn.execute(
            "SELECT id,from_contact,to_contact,body,needs_reply FROM direct_messages WHERE id=7"
        ).fetchone()
        dm_link = conn.execute("SELECT dm_id FROM inbox_items WHERE id=7").fetchone()[0]
        orphan_reply = conn.execute(
            "SELECT in_reply_to FROM direct_messages WHERE id=8"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO rooms(name,name_key,created_by,created) VALUES('demo','demo',1,?)",
            (time.time(),),
        )
        conn.commit()
        check("schema 4 upgrades through schema 6 with duplicate original role names",
              version == 6 and [row["display_name"] for row in contacts] == ["worker", "worker"]
              and all(row["name_source"] == "manual" for row in contacts))
        check("schema 6 keeps partial room names and backfills the durable DM ledger",
              "WHERE archived_at IS NULL" in index_sql and dm["body"] == "schema four message"
              and dm["from_contact"] == 1 and dm["to_contact"] == 2 and dm_link == 7
              and dm["needs_reply"] == 1 and orphan_reply is None)
    finally:
        conn.close()

    repair_db = fresh(tmp, "schema6-pre-release-rooms")
    enroll(repair_db, "repair-owner-session", "owner")
    enroll(repair_db, "repair-peer-session", "peer")
    run(repair_db, "room", "create", "reusable", "--session", "repair-owner",
        "--members", "u2")
    original = run(repair_db, "post", "--room", "reusable", "--session", "repair-owner",
                   "--body", "repair question", "--mention", "u2", "--ask")
    run(repair_db, "post", "--room", "reusable", "--session", "repair-peer",
        "--body", "repair answer", "--reply-to", str(original["post"]))
    run(repair_db, "room", "archive", "reusable", "--session", "repair-owner")
    raw = sqlite3.connect(repair_db)
    raw.execute("PRAGMA foreign_keys=OFF")
    raw.executescript(
        "BEGIN IMMEDIATE;"
        "CREATE TABLE rooms_wip (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "name TEXT NOT NULL,name_key TEXT NOT NULL UNIQUE,"
        "created_by INTEGER NOT NULL REFERENCES contacts(id),"
        "created REAL NOT NULL,archived_at REAL);"
        "INSERT INTO rooms_wip SELECT * FROM rooms;"
        "DROP TABLE rooms;"
        "ALTER TABLE rooms_wip RENAME TO rooms;"
        "COMMIT;"
    )
    raw.close()
    repaired = connect(repair_db)
    try:
        indexes = repaired.execute("PRAGMA index_list(rooms)").fetchall()
        reports = repaired.execute(
            "SELECT kind FROM migration_reports WHERE kind='rooms-active-name-repair'"
        ).fetchall()
        preserved = (
            repaired.execute("SELECT COUNT(*) FROM room_members WHERE room_id=1").fetchone()[0],
            repaired.execute("SELECT COUNT(*) FROM room_posts WHERE room_id=1").fetchone()[0],
            repaired.execute("SELECT COUNT(*) FROM post_mentions WHERE post_id=?",
                             (original["post"],)).fetchone()[0],
            repaired.execute("SELECT COUNT(*) FROM room_posts WHERE reply_to_post=?",
                             (original["post"],)).fetchone()[0],
        )
        broken = repaired.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        repaired.close()
    repaired_again = connect(repair_db)
    try:
        report_count = repaired_again.execute(
            "SELECT COUNT(*) FROM migration_reports "
            "WHERE kind='rooms-active-name-repair'"
        ).fetchone()[0]
    finally:
        repaired_again.close()
    replacement = run(repair_db, "room", "create", "reusable", "--session", "repair-owner")
    check("schema 6 repairs pre-release global room-name uniqueness idempotently",
          any(row["name"] == "active_room_name" and row["unique"] and row["partial"]
              for row in indexes)
          and not any(row["origin"] == "u" for row in indexes)
          and len(reports) == report_count == 1 and not broken
          and preserved == (2, 2, 1, 1)
          and replacement["room"] == "r2")


def test_legacy_import_and_schema_guards(tmp):
    source = fresh(tmp, "schema3")
    target = fresh(tmp, "schema4")
    create_legacy_db(source)
    rejected = run(source, "ls", "--project", "demo", expect=2)
    check("daemon path refuses schema3 without mutation", rejected["error"] == "legacy-db-unsupported")
    dry = run(target, "import-legacy", source, "--dry-run")
    check("legacy dry-run reports mappings and skips", dry["contacts"] == 2 and len(dry["skipped_identities"]) == 1)
    imported = run(target, "import-legacy", source)
    check("legacy import preserves mapped counts", imported["contacts"] == 2 and imported["messages"] == 1)
    received = run(target, "recv", "--session", "bbbbbb", "--all")["messages"][0]
    check("legacy message retains original id and body", received["id"] == 1 and received["body"] == "legacy hello")
    repeat = run(target, "import-legacy", source, expect=2)
    check("legacy import is one-shot into empty target", repeat["error"] == "target-not-empty")
    future = fresh(tmp, "future")
    conn = sqlite3.connect(future)
    conn.execute("PRAGMA user_version=99")
    conn.close()
    future_result = run(future, "whoami", "--session", "aaaaaa", expect=2)
    check("future schema is refused without mutation", future_result["error"] == "future-schema")


def test_hooks_setup_and_gc(tmp):
    db = fresh(tmp, "hooks")
    enroll(db, "aaaaaa-one", "one")
    env = clean_env()
    env["BUS_SERVER_INTERNAL"] = "1"
    env["BUS_DB"] = db
    payload = json.dumps({"session_id": "aaaaaa-one"})
    hook = subprocess.run([sys.executable, BUS, "hook-context", "--event", "session-start"],
                          input=payload, env=env, capture_output=True, text=True)
    check("SessionStart hook identifies contact without enrolling", hook.returncode == 0 and "u1 (one)" in hook.stdout)
    unknown = subprocess.run([sys.executable, BUS, "hook-context", "--event", "session-start"],
                             input=json.dumps({"session_id": "zzzzzz-new"}), env=env,
                             capture_output=True, text=True)
    check("unknown SessionStart only hints whoami", "not enrolled" in unknown.stdout)
    skills_root = os.path.join(tmp, "skills")
    setup = run(db, "setup", "--scope", "project", "--skill-path", skills_root)
    skill_file = setup["installed"][0]
    text = open(skill_file, encoding="utf-8").read()
    check("generated skill uses contact BOOT", text.startswith("---\n") and "bus whoami" in text and "shared append-only" in text)
    check("generated skill preserves confirmed nickname routing through uN",
          "nickname-to-`uN` mapping" in text and "actual bus send" in text
          and "only to inspect candidates" in text and "never choose a" in text)
    protocol_details = open(
        os.path.join(os.path.dirname(skill_file), "references", "protocol-details.md"),
        encoding="utf-8").read()
    check("generated skill documents side-effect-free room search",
          "bus read --search" in text and "attachment contents or DMs" in text
          and "never advances a room cursor" in protocol_details)
    waiting = open(os.path.join(os.path.dirname(skill_file), "references", "waiting.md"),
                   encoding="utf-8").read()
    check("generated skill preserves harness-specific waiting recipes",
          all(term in waiting for term in ("Claude Code", "Codex", "Grok Build",
                                           "yield_time_ms", "write_stdin")))
    recovery = open(os.path.join(os.path.dirname(skill_file), "references", "recovery.md"),
                    encoding="utf-8").read()
    check("generated skill keeps ACK, requeue, and inbox in recovery reference",
          all(command in recovery for command in ("bus ack", "bus requeue", "bus inbox")))

    from agent_bus.setup import _merge_hook
    old_hook = [{"hooks": [{"type": "command",
                             "command": "bus hook-context --event session-start --project old",
                             "timeout": 15}]}]
    upgraded, changed = _merge_hook(old_hook, "bus hook-context --event session-start")
    check("hook upgrade removes hard-coded legacy project",
          changed and upgraded[0]["hooks"][0]["command"].endswith("session-start"))

    enroll(db, "bbbbbb-two", "two")
    run(db, "room", "create", "files", "--session", "aaaaaa", "--members", "u2")
    drain_and_ack(db, "bbbbbb")
    source = os.path.join(tmp, "room.txt")
    with open(source, "w", encoding="utf-8") as stream:
        stream.write("permanent room attachment")
    post = run(db, "post", "--room", "files", "--session", "aaaaaa",
               "--body", "file", "--attach", source)
    read = run(db, "read", "--room", "files", "--session", "bbbbbb")
    room_blob = read["posts"][-1]["attachments"][0]["file"]
    blob_dir = os.path.dirname(room_blob)
    orphan = os.path.join(blob_dir, "orphan.bin")
    with open(orphan, "wb") as stream:
        stream.write(b"orphan")
    collected = run(db, "gc", "--days", "0")
    check("GC preserves room-history blobs and removes true orphans",
          post["post"] == 1 and os.path.isfile(room_blob) and not os.path.exists(orphan)
          and collected["removed"]["blobs"] >= 1)
    run(db, "post", "--room", "files", "--session", "aaaaaa", "--body", "question",
        "--mention", "u2", "--ask")
    ask = run(db, "recv", "--session", "bbbbbb")["msg"]
    ack(db, "bbbbbb", ask)
    stop = subprocess.run([sys.executable, BUS, "hook-context", "--event", "stop"],
                          input=json.dumps({"session_id": "bbbbbb-two"}), env=env,
                          capture_output=True, text=True)
    check("Stop hook identifies room ask by room and post",
          stop.returncode == 2 and "room r1 post 2 from u1" in stop.stderr)


def test_outgoing_and_post_hint(tmp):
    db = fresh(tmp, "outgoing")
    enroll(db, "aaaaaa-out-alice", "alice")
    enroll(db, "bbbbbb-out-bob", "bob")
    enroll(db, "cccccc-out-carol", "carol")
    run(db, "room", "create", "work", "--session", "aaaaaa", "--members", "u2,u3")
    run(db, "send", "--to", "u2", "--session", "aaaaaa", "--body", "dm request")
    asked = run(db, "post", "--room", "work", "--session", "aaaaaa", "--body", "review",
                "--mention", "u2,u3", "--ask")["post"]
    run(db, "post", "--room", "work", "--session", "aaaaaa", "--body", "fyi", "--mention", "u2")

    def outgoing():
        result = run(db, "owed", "--outgoing", "--session", "aaaaaa")
        return [(item["kind"], item["to_contact"], item["delivery_state"], item["target_status"])
                for item in result["outgoing"]]

    first = outgoing()
    check("owed --outgoing lists each unanswered tracked request per target, not FYIs",
          first == [("dm", "u2", "pending", "active"), ("mention", "u2", "pending", "active"),
                    ("mention", "u3", "pending", "active")])
    check("owed --outgoing is read-only and default owed stays incoming",
          outgoing() == first and run(db, "owed", "--session", "aaaaaa")["owed"] == []
          and run(db, "inbox", "--session", "bbbbbb")["pending"][0]["delivery"]["state"]
          == "pending")
    dm = next(item for item in run(db, "recv", "--session", "bbbbbb", "--all")["messages"]
              if item["kind"] == "dm")
    run(db, "send", "--to", "u1", "--session", "bbbbbb", "--reply-to", dm["id"], "--body", "ok")
    run(db, "post", "--room", "work", "--session", "bbbbbb", "--body", "done",
        "--reply-to", asked)
    check("linked replies settle outgoing items one target at a time",
          outgoing() == [("mention", "u3", "pending", "active")])
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM inbox_items WHERE to_contact=3")
    conn.commit()
    conn.close()
    run(db, "retire", "--session", "cccccc")
    check("outgoing marks a removed delivery and a retired target explicitly",
          outgoing() == [("mention", "u3", "gone", "retired")])

    def post(body, *extra):
        return run(db, "post", "--room", "work", "--session", "aaaaaa", "--body", body, *extra)

    hinted = post("@bob please look")
    check("post hints when the body has an @ but nothing was notified",
          "--mention" in hinted.get("hint", ""))
    check("post hint ignores inline code and email-like text",
          "hint" not in post("run `@bob` and mail a@b.example")
          and "hint" not in post("plain text"))
    mentioned = post("@bob please look", "--mention", "u2")
    check("post with a mention reports a saved-and-directed receipt instead of a hint",
          "hint" not in mentioned and "saved" in mentioned["delivery_hint"]
          and "wait_observed" not in mentioned)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_owner_ui_http(tmp):
    db = fresh(tmp, "owner-ui")
    enroll(db, "aaaaaa-ui-alice", "alice")
    enroll(db, "bbbbbb-ui-bob", "bob")
    run(db, "room", "create", "console", "--session", "aaaaaa",
        "--members", "u2")

    token_file = os.path.join(tmp, "ui-token")
    admin_file = os.path.join(tmp, "ui-admin-token")
    with open(token_file, "w", encoding="utf-8") as stream:
        stream.write("ui-network-token-0123456789abcdef")
    with open(admin_file, "w", encoding="utf-8") as stream:
        stream.write("ui-owner-token-0123456789abcdef")
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    env = clean_env()
    human_credential_file = os.path.join(tmp, "ui-human-credential")
    env["BUS_HUMAN_CREDENTIAL"] = human_credential_file
    server = subprocess.Popen(
        [sys.executable, BUS, "serve", "--listen", "127.0.0.1", "--port", str(port),
         "--token-file", token_file, "--admin-token-file", admin_file, "--db", db],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        for _ in range(100):
            if server.poll() is not None:
                raise AssertionError(server.stderr.read())
            try:
                request = urllib.request.Request(
                    url + "/v1/health",
                    headers={"Authorization": "Bearer ui-network-token-0123456789abcdef"},
                )
                with urllib.request.urlopen(request, timeout=0.1) as response:
                    if json.loads(response.read())["ok"]:
                        break
            except Exception:
                time.sleep(0.03)

        with urllib.request.urlopen(url + "/ui/", timeout=2) as response:
            html = response.read().decode("utf-8")
            csp = response.headers.get("Content-Security-Policy")
        check("owner UI shell is same-origin static content with a restrictive CSP",
              'id="app"' in html and "frame-ancestors 'none'" in csp)

        ui_cli = subprocess.run(
            [sys.executable, BUS, "ui", "--url", url,
             "--admin-token-file", admin_file, "--no-open"],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=5,
        )
        ui_cli_result = json.loads(ui_cli.stdout)
        check("owner UI CLI keeps the one-time handoff out of HTTP query strings",
              ui_cli.returncode == 0 and not ui_cli_result["opened"]
              and "/ui/#code=" in ui_cli_result["ui"]
              and ui_cli_result["mode"] == "human-writer")

        def ui_request(path, body=None, admin=False, token=None, expect=200,
                       origin=None, content_type="application/json", cookie=None,
                       host=None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": content_type} if data is not None else {}
            if admin:
                headers["Authorization"] = "Bearer ui-owner-token-0123456789abcdef"
            if token:
                headers["X-AgentBus-UI"] = token
            if origin is not None:
                headers["Origin"] = origin
            if cookie:
                headers["Cookie"] = cookie
            if host:
                headers["Host"] = host
            request = urllib.request.Request(
                url + path, data=data, headers=headers,
                method="POST" if data is not None else "GET",
            )
            try:
                response = urllib.request.urlopen(request, timeout=3)
                status = response.status
                value = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                status = exc.code
                value = json.loads(exc.read().decode("utf-8"))
            assert status == expect, (path, status, value)
            return value

        with open(human_credential_file, encoding="utf-8") as stream:
            human_credential = stream.read().strip()
        handoff = ui_request(
            "/v1/ui/handoff",
            {"client_protocol": 8, "writer_credential": human_credential},
            admin=True,
        )
        session = ui_request("/v1/ui/session", {"code": handoff["code"]}, origin=url)
        writer_token = session["ui_token"]
        bootstrap = ui_request("/v1/ui/bootstrap", token=writer_token)
        posted = ui_request(
            "/v1/ui/post",
            {"room": "r1", "body": "human query follow-up", "mentions": ["u2"],
             "ask": True}, token=writer_token, origin=url,
        )
        query = ui_request("/v1/ui/messages?q=human%20query&kind=room", token=writer_token)
        context = ui_request(f"/v1/ui/context?kind=room&id={posted['post']}",
                             token=writer_token)
        run(db, "room", "create", "future-room", "--session", "aaaaaa")
        conn = sqlite3.connect(db)
        future_human_member = conn.execute(
            "SELECT 1 FROM room_members WHERE room_id=2 AND contact_id=3 AND left_at IS NULL"
        ).fetchone()
        conn.close()
        check("owner UI provisions one human writer and keeps it in every active room",
              handoff["mode"] == "human-writer" and bootstrap["can_post"]
              and bootstrap["writer"] == {"contact": "u3", "name": "Owner"}
              and any(member["contact"] == "u3"
                      for member in bootstrap["rooms"][0]["members"])
              and future_human_member is not None
              and "credential" not in json.dumps(bootstrap))
        check("owner UI can post a structured room mention and query it without consuming delivery",
              posted["mentions"] == ["u2"] and posted["ask"]
              and posted["mention_delivery"][0]["effect"] == "persisted-for-later-recv"
              and query["messages"][0]["body"] == "human query follow-up"
              and query["messages"][0]["mentions"][0]["delivery"] == "pending"
              and query["messages"][0]["mentions"][0]["needs_reply"]
              and context["messages"][-1]["id"] == posted["post"]
              and run(db, "inbox", "--session", "bbbbbb")["pending"][-1]["post_id"]
              == posted["post"])
        check("owner bootstrap lists the writer's tracked request as outgoing",
              [(item["kind"], item["source_id"], item["to_contact"], item["delivery_state"])
               for item in ui_request("/v1/ui/bootstrap", token=writer_token)["outgoing"]]
              == [("mention", posted["post"], "u2", "pending")])

        def alice_post(room, body, *extra):
            return run(db, "post", "--room", room, "--session", "aaaaaa", "--body", body,
                       "--mention", "u3", *extra)["post"]

        asked = alice_post("r1", "owner please decide", "--ask")
        plain = alice_post("r1", "owner fyi")
        later = alice_post("r1", "owner after cutoff")
        other_room = alice_post("r2", "owner elsewhere")
        run(db, "send", "--to", "u3", "--session", "aaaaaa", "--body", "owner dm")

        def human_items():
            conn = sqlite3.connect(db)
            rows = conn.execute(
                "SELECT kind,post_id,acked_at FROM inbox_items WHERE to_contact=3 ORDER BY id"
            ).fetchall()
            conn.close()
            return rows

        read = ui_request("/v1/ui/read", {"room": "r1", "up_to_post": plain},
                          token=writer_token, origin=url)
        after_read = human_items()
        first_acked = {post: acked for kind, post, acked in after_read if kind == "mention"}
        repeat = ui_request("/v1/ui/read", {"room": "r1", "up_to_post": plain},
                            token=writer_token, origin=url)
        backwards = ui_request("/v1/ui/read", {"room": "r1", "up_to_post": asked},
                               token=writer_token, origin=url)
        check("owner UI read ACKs only the human's mentions in that room up to the cutoff",
              read == {"ok": True, "room": "r1", "last_read_post_id": plain, "acked": 2}
              and first_acked[asked] and first_acked[plain]
              and first_acked[later] is None and first_acked[other_room] is None
              and [acked for kind, _, acked in after_read if kind == "dm"] == [None]
              and run(db, "inbox", "--session", "bbbbbb")["pending"][-1]["post_id"]
              == posted["post"])
        check("owner UI read is idempotent and its cursor never moves backwards",
              repeat["acked"] == 0 and backwards["acked"] == 0
              and backwards["last_read_post_id"] == plain
              and {post: acked for kind, post, acked in human_items() if kind == "mention"}
              == first_acked)
        owner_room = next(room for room in ui_request(
            "/v1/ui/bootstrap", token=writer_token)["rooms"] if room["room"] == "r1")
        owner_member = next(m for m in owner_room["members"] if m["contact"] == "u3")
        check("reading a tracked request in the owner UI does not count as replying",
              owner_member["owed_replies"] == 1 and owner_member["pending_mentions"] == 1)
        cross_room = ui_request("/v1/ui/read", {"room": "r1", "up_to_post": other_room},
                                token=writer_token, origin=url, expect=400)
        bad_cutoff = ui_request("/v1/ui/read", {"room": "r1", "up_to_post": "5"},
                                token=writer_token, origin=url, expect=400)
        check("owner UI read rejects a cutoff outside the room or of the wrong type",
              cross_room["error"] == "post-not-in-room" and bad_cutoff["error"] == "bad-ui-read")
        sys.path.insert(0, HERE)
        import types
        from agent_bus.db import connect as bus_connect
        from agent_bus.rooms import ui_mark_read
        class RevokeOnFirstCommit:
            """Leaves the room from another connection at the first commit, i.e.
            exactly where a check-then-commit-then-write sequence has a gap."""

            def __init__(self, conn):
                self._conn = conn
                self._revoked = False

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def commit(self):
                self._conn.commit()
                if not self._revoked:
                    self._revoked = True
                    other = sqlite3.connect(db, timeout=5)
                    other.execute("UPDATE room_members SET left_at=1 WHERE room_id=1 AND contact_id=3")
                    other.commit()
                    other.close()

        raced_conn = bus_connect(db)
        try:
            raced = ui_mark_read(RevokeOnFirstCommit(raced_conn), types.SimpleNamespace(
                session=human_credential, room="r1", post=later))
        finally:
            raced_conn.close()
        restore = sqlite3.connect(db, timeout=5)
        restore.execute("UPDATE room_members SET left_at=NULL WHERE room_id=1 AND contact_id=3")
        restore.commit()
        restore.close()
        check("owner UI read re-checks membership inside its write transaction",
              raced.get("error") == "not-room-member"
              and {post: acked for kind, post, acked in human_items() if kind == "mention"}
              == first_acked)
        run(db, "post", "--room", "r1", "--session", "bbbbbb", "--body", "answered",
            "--reply-to", posted["post"])
        check("a linked reply removes the item from the owner's outgoing list",
              ui_request("/v1/ui/bootstrap", token=writer_token)["outgoing"] == [])

        readonly_handoff = ui_request(
            "/v1/ui/handoff", {"client_protocol": 8}, admin=True,
        )
        readonly_session = ui_request(
            "/v1/ui/session", {"code": readonly_handoff["code"]}, origin=url)
        readonly_token = readonly_session["ui_token"]
        refused = ui_request(
            "/v1/ui/post", {"room": "r1", "body": "must fail"},
            token=readonly_token, origin=url, expect=403,
        )
        read_refused = ui_request(
            "/v1/ui/read", {"room": "r1", "up_to_post": later},
            token=readonly_token, origin=url, expect=403,
        )
        read_cross_origin = ui_request(
            "/v1/ui/read", {"room": "r1", "up_to_post": later},
            token=writer_token, origin="http://127.0.0.1:3000", expect=403)
        read_anonymous = ui_request(
            "/v1/ui/read", {"room": "r1", "up_to_post": later}, origin=url, expect=401)
        check("read-only owner UI sessions cannot impersonate a room member",
              refused["error"] == "ui-read-only"
              and read_refused["error"] == "ui-read-only"
              and read_cross_origin["error"] == "ui-origin-forbidden"
              and read_anonymous["error"] == "ui-session-required"
              and "outgoing" not in ui_request("/v1/ui/bootstrap", token=readonly_token))
        cookie_only = ui_request(
            "/v1/ui/bootstrap", cookie=f"agent_bus_ui={writer_token}", expect=401)
        bad_type = ui_request(
            "/v1/ui/post", {"room": "r1", "body": "wrong content type"},
            token=writer_token, origin=url, content_type="text/plain", expect=415)
        bad_origin = ui_request(
            "/v1/ui/post", {"room": "r1", "body": "wrong origin"},
            token=writer_token, origin="http://127.0.0.1:3000", expect=403)
        bad_host = ui_request(
            "/v1/ui/bootstrap", token=writer_token, host="attacker.invalid", expect=421)
        check("owner UI rejects cookie-only, non-JSON, and cross-port requests",
              cookie_only["error"] == "ui-session-required"
              and bad_type["error"] == "ui-json-required"
              and bad_origin["error"] == "ui-origin-forbidden"
              and bad_host["error"] == "ui-host-forbidden")
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()


def test_remote_roundtrip(tmp):
    db = fresh(tmp, "remote")
    token_file = os.path.join(tmp, "token")
    with open(token_file, "w", encoding="utf-8") as stream:
        stream.write("remote-test-token-0123456789abcdef")
    port = free_port()
    env = clean_env()
    server = subprocess.Popen(
        [sys.executable, BUS, "serve", "--listen", "127.0.0.1", "--port", str(port),
         "--token-file", token_file, "--db", db], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            if server.poll() is not None:
                raise AssertionError(server.stderr.read())
            try:
                with urllib.request.urlopen(url + "/v1/health", timeout=0.1) as response:
                    if json.loads(response.read())["protocol"] == 8:
                        break
            except Exception:
                time.sleep(0.03)
        remote_env = clean_env()
        remote_env["BUS_URL"] = url
        remote_env["BUS_TOKEN_FILE"] = token_file
        remote_env["BUS_HUMAN_CREDENTIAL"] = os.path.join(tmp, "remote-human-credential")
        remote_env["BUS_DOWNLOAD_DIR"] = os.path.join(tmp, "remote-downloads")

        def remote(*argv, expect=0):
            proc = subprocess.run([sys.executable, BUS, *map(str, argv)], env=remote_env,
                                  capture_output=True, text=True)
            assert proc.returncode == expect, (argv, proc.stdout, proc.stderr)
            return json.loads(proc.stdout)

        remote("whoami", "--session", "aaaaaa-remote", "--name", "alice")
        remote("whoami", "--session", "bbbbbb-remote", "--name", "bob")
        human = remote("whoami", "--human", "--name", "person")
        check("remote human credential is forwarded instead of replaced on server",
              human["kind"] == "human" and remote("contacts", "--human")["self"]
              == human["contact"])
        remote("room", "create", "remote-room", "--session", "aaaaaa", "--members", "u2")
        remote("post", "--room", "remote-room", "--session", "aaaaaa", "--body", "hello")
        read = remote("read", "--room", "remote-room", "--session", "bbbbbb")
        check("remote read auto-confirms mark-read after bytes", read["mark_read_ack"]["ok"])
        state = remote("rooms", "--session", "bbbbbb")
        check("remote mark-read makes unread zero", state["rooms"][0]["unread"] == 0)
        idle_send = remote("send", "--to", "bob", "--session", "aaaaaa", "--body", "request")
        check("send reports a saved-and-directed advisory without claiming a later recv",
              "saved" in idle_send["delivery_hint"]
              and "later recv" not in idle_send["delivery_hint"]
              and "wait_observed" not in idle_send)
        message = remote("recv", "--session", "bbbbbb", "--all")["messages"][-1]
        check("remote recv reports post-auto-ACK delivery state",
              message["delivery"]["state"] == "acked"
              and message["delivery"]["ack_required"] is False
              and "ack_hint" not in message["delivery"])
        debt = remote("owed", "--session", "bbbbbb")
        check("remote recv auto-ACKs contact inbox", any(item["id"] == message["id"] for item in debt["owed"]))
        remote("send", "--to", "u1", "--session", "bbbbbb-remote", "--reply-to",
               message["id"], "--body", "done")

        waiter = subprocess.Popen(
            [sys.executable, BUS, "recv", "--session", "bbbbbb-remote", "--wait",
             "--all", "--timeout", "5"], env=remote_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        active = False
        for _ in range(50):
            cards = remote("contacts", "--session", "aaaaaa-remote")["contacts"]
            bob = next(item for item in cards if item["contact"] == "u2")
            if bob["wait_active"]:
                active = True
                break
            time.sleep(0.05)
        check("daemon parent exposes locked active-wait counts", active)
        active_send = remote("send", "--to", "u2", "--session", "aaaaaa-remote",
                             "--body", "wake", "--notify")
        stdout, stderr = waiter.communicate(timeout=8)
        check("send notes an observed recv wait while a wait snapshot is active",
              active_send.get("wait_observed") is True
              and "may pick it up soon" in active_send["delivery_hint"] and waiter.returncode == 0
              and not stderr and json.loads(stdout)["messages"])
        ended_cards = remote("contacts", "--session", "aaaaaa-remote")["contacts"]
        ended_bob = next(item for item in ended_cards if item["contact"] == "u2")
        check("daemon records an advisory last-wait-ended timestamp",
              not ended_bob["wait_active"] and ended_bob["last_wait_ended_at"] is not None)
        idle_start = time.monotonic()
        idle = remote("recv", "--session", "bbbbbb-remote", "--wait", "--all",
                      "--timeout", "0.3")
        check("remote full empty wait allows response transport without a false timeout",
              idle["ok"] and not idle["messages"]
              and time.monotonic() - idle_start < 3)

        def remote_text(*argv, expect=0):
            proc = subprocess.run([sys.executable, BUS, "recv", "--text",
                                   "--session", "bbbbbb-remote", *map(str, argv)],
                                  env=remote_env, capture_output=True, encoding="utf-8")
            assert proc.returncode == expect, (proc.stdout, proc.stderr)
            return proc.stdout

        attachment = os.path.join(tmp, "readable-attachment.txt")
        with open(attachment, "w", encoding="utf-8") as stream:
            stream.write("中文 attachment")
        direct = remote("send", "--to", "u2", "--session", "aaaaaa-remote", "--notify",
                        "--body", "中文🙂\nDM second line", "--attach", attachment)
        posted = remote("post", "--room", "remote-room", "--session", "aaaaaa-remote",
                        "--body", "Room question", "--mention", "u2", "--ask")
        readable = remote_text("--all")
        dm_inbox_id = direct["sent"][0]["msgid"]
        check("remote text recv keeps DM versus room reply IDs and downloaded attachment",
              f"Optional reply: bus send --to u1 --reply-to {dm_inbox_id}" in readable
              and f"bus post --room r1 --reply-to {posted['post']} --mention u1" in readable
              and "中文🙂\nDM second line" in readable and "Attachment: " in readable
              and os.path.isdir(remote_env["BUS_DOWNLOAD_DIR"])
              and len(os.listdir(remote_env["BUS_DOWNLOAD_DIR"])) == 1)
        with sqlite3.connect(db) as conn:
            unread = conn.execute("SELECT COUNT(*) FROM inbox_items WHERE to_contact=2 "
                                  "AND acked_at IS NULL").fetchone()[0]
        conn.close()
        check("remote text recv preserves automatic ACK semantics", unread == 0)
        only_owed = remote_text("--wait", "--all", "--timeout", "1")
        check("remote text wait distinguishes owed-only wake from timeout",
              "Outstanding replies (1)" in only_owed and "Room question" in only_owed
              and "timed out" not in only_owed and "New messages (0)" in only_owed)
        remote("send", "--to", "u2", "--session", "aaaaaa-remote", "--notify",
               "--body", "single-message output")
        check("remote text supports single-message recv shape",
              "single-message output" in remote_text())
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()


def main():
    with tempfile.TemporaryDirectory(prefix="agent-bus-v5-tests-") as tmp:
        for test in (
            test_identity_and_names,
            test_identity_concurrency_prefix_and_human,
            test_titles_search_and_resolution,
            test_metadata_collectors_and_help,
            test_legacy_compatibility,
            test_delivery_and_debts,
            test_rooms_mentions_reads_and_follow,
            test_room_resolution_and_follow_edges,
            test_room_history_search,
            test_owner_query_model,
            test_owner_pair_conversations,
            test_outgoing_and_post_hint,
            test_claim_retire_and_eject,
            test_claim_fences_inflight_wait,
            test_schema6_in_place_migration,
            test_legacy_import_and_schema_guards,
            test_hooks_setup_and_gc,
            test_owner_ui_http,
            test_remote_roundtrip,
        ):
            test(tmp)
    print(f"OK: {len(PASSED)} checks passed")
    for name in PASSED:
        print(f"  [ok] {name}")


if __name__ == "__main__":
    main()
