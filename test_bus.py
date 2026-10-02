#!/usr/bin/env python
"""Regression tests for agent-bus. Stdlib only: python test_bus.py"""
import json
import importlib.util
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BUS = os.path.join(HERE, "bus.py")
_SPEC = importlib.util.spec_from_file_location("agent_bus_module", BUS)
BUS_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(BUS_MODULE)
PASSED = []


def _arg(argv, flag, default=None):
    return argv[argv.index(flag) + 1] if flag in argv else default


def _test_session(argv):
    project = _arg(argv, "--project", "default")
    role = _arg(argv, "--as") or _arg(argv, "--from")
    return f"{project}-{role}-session"


def bus(db, *argv, auto_session=True, auto_ack=True):
    argv = list(argv)
    actor_commands = {"register", "send", "recv", "ack", "requeue",
                      "inbox", "owed", "leave", "quit"}
    command = next((a for a in argv if a in actor_commands), None)
    if auto_session and command and "--session" not in argv:
        argv += ["--session", _test_session(argv)]
    env = os.environ.copy()
    for key in ("BUS_URL", "BUS_TOKEN", "BUS_TOKEN_FILE", "BUS_CA", "BUS_CONFIG"):
        env.pop(key, None)
    env["BUS_SERVER_INTERNAL"] = "1"
    env["BUS_DB"] = db
    out = subprocess.run([sys.executable, BUS, *argv], env=env,
                         capture_output=True, text=True)
    assert out.returncode == 0, f"bus {argv} failed: {out.stderr}"
    obj = json.loads(out.stdout)
    deliveries = (obj.get("messages") if isinstance(obj.get("messages"), list)
                  else [obj.get("msg")])
    if auto_ack and command == "recv":
        for msg in deliveries:
            if not isinstance(msg, dict) or not msg.get("delivery", {}).get("ack_required"):
                continue
            delivery = msg["delivery"]
            ack_argv = ["ack", str(msg["id"]), "--attempt",
                        str(delivery["attempt"]), "--as", _arg(argv, "--as"),
                        "--project", _arg(argv, "--project", "default"),
                        "--session", _arg(argv, "--session", _test_session(argv))]
            ack = bus(db, *ack_argv, auto_session=False, auto_ack=False)
            assert ack["ok"], ack
    return obj


def bus_remote(env, *argv, auto_session=True):
    argv = list(argv)
    actor_commands = {"register", "send", "recv", "ack", "requeue",
                      "inbox", "owed", "leave", "quit"}
    command = next((a for a in argv if a in actor_commands), None)
    if auto_session and command and "--session" not in argv:
        argv += ["--session", _test_session(argv)]
    out = subprocess.run([sys.executable, BUS, *argv], env=env,
                         capture_output=True, text=True)
    assert out.returncode == 0, f"remote bus {argv} failed: {out.stdout} {out.stderr}"
    return json.loads(out.stdout)


def check(name, cond):
    assert cond, f"FAIL: {name}"
    PASSED.append(name)


def fresh_db(tmp, name):
    return os.path.join(tmp, f"{name}.db")


def test_register_ls_leave(tmp):
    db = fresh_db(tmp, "t1")
    bus(db, "register", "--as", "planner", "--project", "g1")
    bus(db, "register", "--as", "coder", "--project", "g1")
    ls = bus(db, "ls", "--project", "g1")
    check("register: both seats listed without inferred liveness",
          {i["role"] for i in ls["identities"]} == {"planner", "coder"}
          and all("alive" not in i and "state" not in i and "waiting" not in i
                  for i in ls["identities"]))
    bus(db, "leave", "--as", "coder", "--project", "g1")
    ls = bus(db, "ls", "--project", "g1")
    coder = [i for i in ls["identities"] if i["role"] == "coder"][0]
    check("leave: explicit fact with no runtime inference",
          coder["explicitly_left"] and coder["last_activity_at"] is None)
    r = bus(db, "register", "--as", "coder", "--project", "g1")  # same-session comeback
    check("re-register after leave allowed", r["ok"])


def test_name_validation(tmp):
    db = fresh_db(tmp, "t0")
    r = bus(db, "register", "--as", "a:b", "--project", "g")
    check("colon in role rejected", r["ok"] is False and r["error"] == "bad-name")
    r = bus(db, "register", "--as", "ok-role_2", "--project", "g")
    check("kebab/underscore role accepted", r["ok"])


def test_utf8_redirected_output(tmp):
    db = fresh_db(tmp, "t0-utf8")
    bus(db, "register", "--as", "sender", "--project", "utf8")
    bus(db, "register", "--as", "receiver", "--project", "utf8")
    body = "中文消息：前台等待与批量收件"
    bus(db, "send", "--to", "receiver", "--from", "sender",
        "--project", "utf8", "--body", body, "--notify")
    env = os.environ.copy()
    for key in ("BUS_URL", "BUS_TOKEN", "BUS_TOKEN_FILE", "BUS_CA",
                "BUS_CONFIG", "PYTHONUTF8", "PYTHONIOENCODING"):
        env.pop(key, None)
    env.update({"BUS_SERVER_INTERNAL": "1", "BUS_DB": db})
    received = subprocess.run(
        [sys.executable, BUS, "recv", "--as", "receiver", "--project", "utf8",
         "--session", "utf8-receiver-session"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    decoded = received.stdout.decode("utf-8")
    check("redirected Chinese CLI output is valid UTF-8",
          received.returncode == 0 and json.loads(decoded)["msg"]["body"] == body)


def test_collision_guard(tmp):
    db = fresh_db(tmp, "t2")
    bus(db, "register", "--as", "coder", "--project", "g")
    r = bus(db, "register", "--as", "coder", "--project", "g",
            "--session", "another-session")
    check("different-session collision refused",
          r["ok"] is False and r["error"] == "role-taken")
    r = bus(db, "register", "--as", "coder", "--project", "g", "--takeover",
            "--session", "another-session")
    check("takeover seizes", r["ok"] and r.get("takeover"))
    r = bus(db, "--ttl", "0", "register", "--as", "coder", "--project", "g",
            "--session", "third-session")
    check("stale identity stays locked",
          r["ok"] is False and r["error"] == "role-taken")


def test_concurrent_register_guard(tmp):
    db = fresh_db(tmp, "t2-race")
    barrier = threading.Barrier(3)
    results = []

    def register(role):
        env = os.environ.copy()
        env.update({"BUS_SERVER_INTERNAL": "1", "BUS_DB": db})
        for key in ("BUS_URL", "BUS_TOKEN", "BUS_TOKEN_FILE", "BUS_CA"):
            env.pop(key, None)
        barrier.wait()
        out = subprocess.run(
            [sys.executable, BUS, "register", "--as", role, "--project", "race",
             "--session", "shared-session-abcdef"],
            env=env, capture_output=True, text=True)
        results.append(json.loads(out.stdout))

    threads = [threading.Thread(target=register, args=(role,))
               for role in ("one", "two")]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()
    check("concurrent registration cannot bind one session to two roles",
          sum(bool(result.get("ok")) for result in results) == 1
          and any(result.get("error") == "session-in-use" for result in results))


def test_session_auth_and_quit(tmp):
    db = fresh_db(tmp, "ta")
    missing = bus(db, "register", "--as", "coder", "--project", "g",
                  auto_session=False)
    check("register requires session", missing["error"] == "session-required")
    bus(db, "register", "--as", "coder", "--project", "g",
        "--session", "abcdef-full-session")
    duplicate = bus(db, "register", "--as", "reviewer", "--project", "g",
                    "--session", "abcdef")
    check("one session cannot bind a second role",
          duplicate["error"] == "session-in-use")
    bad = bus(db, "inbox", "--as", "coder", "--project", "g",
              "--session", "fedcba")
    check("role operation rejects wrong session", bad["error"] == "session-mismatch")
    good = bus(db, "inbox", "--as", "coder", "--project", "g",
               "--session", "abcdef")
    check("six-character session prefix accepted", good["ok"])
    bus(db, "leave", "--as", "coder", "--project", "g", "--session", "abcdef")
    hijack = bus(db, "register", "--as", "coder", "--project", "g",
                 "--session", "999999-other-session")
    check("offline seat stays bound", hijack["error"] == "role-taken")
    resumed = bus(db, "register", "--as", "coder", "--project", "g",
                  "--session", "abcdef")
    check("same session resumes offline seat", resumed["ok"])
    bus(db, "register", "--as", "lead", "--project", "g")
    bus(db, "send", "--to", "coder", "--from", "lead", "--project", "g",
        "--body", "answer me")
    bus(db, "recv", "--as", "coder", "--project", "g", "--session", "abcdef")
    blocked = bus(db, "quit", "--as", "coder", "--project", "g",
                  "--session", "abcdef")
    check("quit blocks on reply debt", blocked["error"] == "unresolved-requests")
    forced = bus(db, "quit", "--as", "coder", "--project", "g", "--force",
                 "--session", "abcdef")
    check("forced quit releases seat and reports debt",
          forced["quit"] and forced["release_effects"]["abandoned_debts"] == 1)
    fresh = bus(db, "register", "--as", "coder", "--project", "g",
                "--session", "123456-new-session")
    check("quit makes role available to a new session", fresh["ok"])


def test_admin_eject(tmp):
    db = fresh_db(tmp, "te")
    bus(db, "register", "--as", "lead", "--project", "g")
    bus(db, "register", "--as", "worker", "--project", "g",
        "--session", "aaaaaa-worker-session")
    bus(db, "register", "--as", "reviewer", "--project", "h",
        "--session", "cccccc-reviewer-session")
    bus(db, "send", "--to", "worker", "--from", "lead", "--project", "g",
        "--body", "request")
    bus(db, "recv", "--as", "worker", "--project", "g", "--session", "aaaaaa")
    bus(db, "send", "--to", "worker", "--from", "lead", "--project", "g",
        "--body", "queued")
    preview = bus(db, "eject", "--target", "g:aaaaaa", "--target", "h:cccccc")
    check("eject defaults to preview",
          preview["action"] == "preview" and len(preview["would_eject"]) == 2)
    worker = next(i for i in preview["would_eject"] if i["role"] == "worker")
    check("eject preview reports mailbox facts without liveness labels",
          worker["pending"] == 1 and worker["owed"] == 1
          and "state" not in worker and "alive" not in worker)
    check("eject preview changes nothing",
          {i["role"] for i in bus(db, "ls", "--all")["identities"]}
          == {"lead", "worker", "reviewer"})
    failed = bus(db, "eject", "--target", "g:aaaaaa",
                 "--target", "h:missing", "--confirm")
    check("invalid bulk eject is all-or-nothing",
          failed["error"] == "target-resolution-failed"
          and any(i["role"] == "worker" for i in bus(db, "ls", "--all")["identities"]))
    done = bus(db, "eject", "--target", "g:aaaaaa",
               "--target", "h:cccccc", "--confirm")
    check("confirmed eject releases multiple project sessions",
          done["action"] == "ejected" and done["count"] == 2)
    check("eject leaves untargeted seats intact",
          [i["role"] for i in bus(db, "ls", "--all")["identities"]] == ["lead"])


def test_isolation(tmp):
    db = fresh_db(tmp, "t3")
    for proj in ("alpha", "review"):
        bus(db, "register", "--as", "coder", "--project", proj)
    bus(db, "register", "--as", "planner", "--project", "alpha")
    bus(db, "send", "--to", "coder", "--from", "planner", "--project", "alpha",
        "--body", "alpha-task")
    r = bus(db, "recv", "--as", "coder", "--project", "review")
    check("isolation: other group's coder sees nothing", r["msg"] is None)
    r = bus(db, "recv", "--as", "coder", "--project", "alpha")
    check("own group's coder receives", r["msg"]["body"] == "alpha-task")
    # broadcast stays in-group
    bus(db, "register", "--as", "reviewer", "--project", "review")
    bus(db, "send", "--broadcast", "--from", "coder", "--project", "review",
        "--body", "standup")
    r = bus(db, "inbox", "--as", "planner", "--project", "alpha")
    check("broadcast does not leak across groups", len(r["pending"]) == 0)
    r = bus(db, "inbox", "--as", "reviewer", "--project", "review")
    check("broadcast reaches own group", len(r["pending"]) == 1)
    # explicit cross-group DM carries full addresses
    bus(db, "send", "--to", "review:reviewer", "--from", "planner",
        "--project", "alpha", "--body", "x-group")
    bus(db, "recv", "--as", "reviewer", "--project", "review")  # standup first (FIFO)
    r = bus(db, "recv", "--as", "reviewer", "--project", "review")
    check("cross-group from is fully qualified", r["msg"]["from"] == "alpha:planner")
    check("cross-group reply_hint fully qualified",
          "--to alpha:planner" in r["msg"]["reply_hint"])


def test_fifo_and_race(tmp):
    db = fresh_db(tmp, "t4")
    bus(db, "register", "--as", "a")
    bus(db, "register", "--as", "b")
    for i in (1, 2, 3):
        bus(db, "send", "--to", "b", "--from", "a", "--body", f"m{i}",
            "--notify")
    r = bus(db, "recv", "--as", "b")
    check("fifo order + pending_left", r["msg"]["body"] == "m1" and r["pending_left"] == 2)
    # race: two concurrent waiters, one message -> exactly one winner
    bus(db, "recv", "--as", "b")
    bus(db, "recv", "--as", "b")  # drain
    results = []

    def waiter():
        results.append(bus(db, "recv", "--as", "b", "--wait", "--timeout", "5"))

    ts = [threading.Thread(target=waiter) for _ in range(2)]
    [t.start() for t in ts]
    time.sleep(0.6)
    bus(db, "send", "--to", "b", "--from", "a", "--body", "only-one",
        "--notify")
    [t.join() for t in ts]
    got = [r for r in results if r["msg"]]
    check("claim race: exactly one winner", len(got) == 1)


def test_reply_obligations(tmp):
    db = fresh_db(tmp, "t5")
    bus(db, "register", "--as", "p")
    bus(db, "register", "--as", "c")
    bus(db, "send", "--to", "c", "--from", "p", "--body", "request-1")
    bus(db, "send", "--to", "c", "--from", "p", "--body", "fyi", "--notify")
    r1 = bus(db, "recv", "--as", "c")
    r2 = bus(db, "recv", "--as", "c")
    check("request flagged", r1["msg"]["needs_reply"] is True)
    check("notification flagged", r2["msg"]["needs_reply"] is False)
    owed = bus(db, "owed", "--as", "c")
    check("owed lists only the request",
          [m["id"] for m in owed["owed"]] == [r1["msg"]["id"]])
    bus(db, "register", "--as", "attacker")
    forged = bus(db, "send", "--to", "p", "--from", "attacker",
                 "--reply-to", str(r1["msg"]["id"]), "--body", "fake")
    check("another role cannot forge a reply that clears debt",
          not forged["ok"] and forged["error"] == "invalid-reply-route"
          and [m["id"] for m in bus(db, "owed", "--as", "c")["owed"]]
          == [r1["msg"]["id"]])
    wrong_route = bus(db, "send", "--to", "attacker", "--from", "c",
                      "--reply-to", str(r1["msg"]["id"]), "--body", "misrouted")
    check("reply must route back to the original sender",
          not wrong_route["ok"] and wrong_route["error"] == "invalid-reply-route")
    bus(db, "send", "--to", "p", "--from", "c", "--reply-to", str(r1["msg"]["id"]),
        "--body", "done")
    check("reply clears debt", bus(db, "owed", "--as", "c")["owed"] == [])
    rp = bus(db, "recv", "--as", "p")
    check("reply itself is a notification", rp["msg"]["needs_reply"] is False
          and rp["msg"]["in_reply_to"] == r1["msg"]["id"])


def test_requeue(tmp):
    db = fresh_db(tmp, "t6")
    bus(db, "register", "--as", "x")
    bus(db, "send", "--to", "x", "--from", "x", "--body", "crashy")
    m = bus(db, "recv", "--as", "x", auto_ack=False)["msg"]
    r = bus(db, "requeue", str(m["id"]), "--attempt",
            str(m["delivery"]["attempt"]), "--as", "x")
    check("requeue puts message back", r["ok"])
    check("requeued message received again",
          bus(db, "recv", "--as", "x")["msg"]["id"] == m["id"])


def test_delivery_lease_and_redelivery(tmp):
    db = fresh_db(tmp, "t6-lease")
    bus(db, "register", "--as", "sender")
    bus(db, "register", "--as", "receiver")
    sent = bus(db, "send", "--to", "receiver", "--from", "sender",
               "--body", "lease-me")["sent"][0]["msgid"]
    first = bus(db, "recv", "--as", "receiver", "--delivery-lease", "1",
                auto_ack=False)["msg"]
    check("first delivery is leased and requires ACK",
          first["id"] == sent and first["delivery"]["attempt"] == 1
          and first["delivery"]["ack_required"])
    immediate = bus(db, "recv", "--as", "receiver", auto_ack=False)
    check("active delivery lease prevents a second claim", immediate["msg"] is None)
    time.sleep(1.05)
    second = bus(db, "recv", "--as", "receiver", "--delivery-lease", "1",
                 auto_ack=False)["msg"]
    check("expired lease redelivers same msgid with visible attempt",
          second["id"] == sent and second["delivery"]["attempt"] == 2
          and second["delivery"]["redelivered"])
    stale = bus(db, "ack", str(sent), "--attempt", "1", "--as", "receiver")
    check("stale delivery attempt cannot ACK a newer lease",
          not stale["ok"] and stale["error"] == "stale-delivery-attempt")
    stale_requeue = bus(db, "requeue", str(sent), "--attempt", "1",
                        "--as", "receiver")
    check("stale delivery attempt cannot release a newer lease",
          not stale_requeue["ok"])
    acked = bus(db, "ack", str(sent), "--attempt", "2", "--as", "receiver")
    check("exact attempt ACK succeeds with byte-receipt semantics",
          acked["ok"] and "model work is not implied" in acked["meaning"])
    check("ACKed request remains visible as reply debt",
          [m["id"] for m in bus(db, "owed", "--as", "receiver")["owed"]] == [sent])


def test_batch_recv_and_owed_reminder(tmp):
    db = fresh_db(tmp, "t6-batch")
    bus(db, "register", "--as", "sender")
    bus(db, "register", "--as", "receiver")
    old = bus(db, "send", "--to", "receiver", "--from", "sender",
              "--body", "old-request")["sent"][0]["msgid"]
    bus(db, "recv", "--as", "receiver")
    bus(db, "send", "--to", "receiver", "--from", "sender",
        "--body", "new-fyi-1", "--notify")
    bus(db, "send", "--to", "receiver", "--from", "sender",
        "--body", "new-fyi-2", "--notify")
    combined = bus(db, "recv", "--as", "receiver", "--all", "--wait",
                   "--timeout", "0.2")
    check("batch wait returns all unread mail together",
          [m["body"] for m in combined["messages"]]
          == ["new-fyi-1", "new-fyi-2"])
    check("batch wait also exposes existing read-but-unanswered debt",
          [m["id"] for m in combined["owed"]] == [old])
    reminder = bus(db, "recv", "--as", "receiver", "--all", "--wait",
                   "--timeout", "0.2")
    check("wait returns immediately with owed reminder when inbox is empty",
          reminder["messages"] == []
          and [m["id"] for m in reminder["owed"]] == [old])


def test_role_mailbox_survives_release(tmp):
    db = fresh_db(tmp, "t6-mailbox")
    bus(db, "register", "--as", "sender")
    bus(db, "register", "--as", "worker", "--session", "aaaaaa-old-worker")
    msgid = bus(db, "send", "--to", "worker", "--from", "sender",
                "--body", "for-the-role")["sent"][0]["msgid"]
    released = bus(db, "quit", "--as", "worker", "--session", "aaaaaa",
                   "--force")
    check("force release preserves unclaimed role mail",
          released["release_effects"]["pending_preserved"] == 1)
    bus(db, "register", "--as", "worker", "--session", "bbbbbb-new-worker")
    inherited = bus(db, "recv", "--as", "worker", "--session", "bbbbbb")["msg"]
    check("same-name successor inherits pending role mailbox",
          inherited["id"] == msgid and inherited["body"] == "for-the-role")


def test_attachments_snapshot(tmp):
    db = fresh_db(tmp, "t7")
    bus(db, "register", "--as", "s")
    bus(db, "register", "--as", "r")
    src = os.path.join(tmp, "doc.txt")
    with open(src, "w") as f:
        f.write("v1")
    bus(db, "send", "--to", "r", "--from", "s", "--body", "see file", "--attach", src)
    with open(src, "w") as f:
        f.write("v2-mutated")
    m = bus(db, "recv", "--as", "r")["msg"]
    blob = m["attachments"][0]["file"]
    check("attachment snapshot survives source mutation",
          open(blob).read() == "v1")
    check("attachment metadata present",
          m["attachments"][0]["name"] == "doc.txt" and m["attachments"][0]["size"] == 2)


def test_gc_keeps_debts(tmp):
    db = fresh_db(tmp, "t8")
    bus(db, "register", "--as", "p")
    bus(db, "register", "--as", "c")
    bus(db, "send", "--to", "c", "--from", "p", "--body", "unanswered-request")
    bus(db, "send", "--to", "c", "--from", "p", "--body", "old-fyi", "--notify")
    bus(db, "recv", "--as", "c")
    bus(db, "recv", "--as", "c")  # both consumed, request unanswered
    r = bus(db, "gc", "--days", "0")
    check("gc prunes consumed notification", r["removed"]["messages"] == 1)
    check("gc never prunes unanswered debts",
          len(bus(db, "owed", "--as", "c")["owed"]) == 1)
    check("gc never reclaims identity seats",
          {i["role"] for i in bus(db, "ls")["identities"]} == {"p", "c"})


def bus_hook(db, stdin_json, *argv):
    env = os.environ.copy()
    for key in ("BUS_URL", "BUS_TOKEN", "BUS_TOKEN_FILE", "BUS_CA", "BUS_CONFIG"):
        env.pop(key, None)
    env["BUS_SERVER_INTERNAL"] = "1"
    env["BUS_DB"] = db
    out = subprocess.run([sys.executable, BUS, "hook-context", *argv],
                         input=json.dumps(stdin_json), capture_output=True, text=True,
                         env=env)
    return out.returncode, out.stdout, out.stderr


def test_hook_context(tmp):
    db = fresh_db(tmp, "th")
    # unbound session-start: soft hint carrying the session id
    rc, so, _ = bus_hook(db, {"session_id": "s11111"},
                         "--event", "session-start", "--project", "g")
    check("hook: unbound hint includes session id", rc == 0 and "--session s11111" in so)
    # bind + create one debt and one unread
    bus(db, "register", "--as", "coder", "--project", "g", "--session", "s11111")
    bus(db, "register", "--as", "planner", "--project", "g")
    bus(db, "send", "--to", "coder", "--from", "planner", "--project", "g",
        "--body", "req")
    bus(db, "recv", "--as", "coder", "--project", "g", "--session", "s11111")
    bus(db, "send", "--to", "coder", "--from", "planner", "--project", "g",
        "--body", "later")
    rc, so, _ = bus_hook(db, {"session_id": "s11111", "source": "compact"},
                         "--event", "session-start")
    check("hook: bound snapshot shows state",
          rc == 0 and "pending-or-leased=1" in so and "reply-debts=1" in so)
    # stop gate: debt -> exit 2; anti-loop -> 0; cleared -> 0 silent
    rc, so, se = bus_hook(db, {"session_id": "s11111"}, "--event", "stop")
    check("hook: stop blocks on debt", rc == 2 and "owe" in se and so == "")
    rc, _, _ = bus_hook(db, {"session_id": "s11111", "stop_hook_active": True},
                        "--event", "stop")
    check("hook: stop_hook_active allows (anti-loop)", rc == 0)
    bus(db, "send", "--to", "planner", "--from", "coder", "--project", "g",
        "--reply-to", "1", "--body", "done", "--session", "s11111")
    rc, so, _ = bus_hook(db, {"session_id": "s11111"}, "--event", "stop")
    check("hook: clean stop is silent exit 0", rc == 0 and so == "")
    rc, _, _ = bus_hook(db, {"session_id": "nobody"}, "--event", "stop")
    check("hook: non-participant never blocked", rc == 0)


def test_v0_migration(tmp):
    db = fresh_db(tmp, "t9")
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE identities (role TEXT PRIMARY KEY, instance TEXT NOT NULL,
            project TEXT, last_seen REAL NOT NULL);
        CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT,
            to_role TEXT NOT NULL, from_role TEXT, body TEXT NOT NULL,
            attachments TEXT, needs_reply INTEGER DEFAULT 1, in_reply_to INTEGER,
            created REAL NOT NULL, consumed_at REAL);
        INSERT INTO identities VALUES ('legacy', 'abc', NULL, 1.0);
        INSERT INTO messages(project, to_role, from_role, body, created)
            VALUES (NULL, 'legacy', 'old', 'hello from v0', 1.0);
    """)
    conn.commit()
    conn.close()
    r = bus(db, "ls", "--all")
    check("v0 identity migrated into default project",
          r["identities"][0]["project"] == "default"
          and r["identities"][0]["role"] == "legacy")
    bus(db, "register", "--as", "legacy", "--project", "default", "--takeover",
        "--session", "legacy-session")
    m = bus(db, "recv", "--as", "legacy", "--project", "default",
            "--session", "legacy")["msg"]
    check("v0 message migrated and receivable", m["body"] == "hello from v0")


def test_http_transport(tmp):
    db = fresh_db(tmp, "network")
    token_file = os.path.join(tmp, "token")
    with open(token_file, "w", encoding="utf-8") as f:
        f.write("0123456789abcdef0123456789abcdef")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server_env = os.environ.copy()
    server_env.pop("BUS_SERVER_INTERNAL", None)
    server_env["BUS_TOKEN"] = "ambient-token-must-not-override-explicit-file"
    server = subprocess.Popen(
        [sys.executable, BUS, "serve", "--db", db, "--listen", "127.0.0.1",
         "--port", str(port), "--token-file", token_file,
         "--command-timeout", "20", "--recv-slice", "0.4"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=server_env)
    try:
        started = json.loads(server.stdout.readline())
        check("http server starts with token auth",
              started["ok"] and started["auth"] == "token"
              and started["recv_slice_s"] == 0.4)
        env = os.environ.copy()
        env.pop("BUS_SERVER_INTERNAL", None)
        env.update({"BUS_URL": f"http://127.0.0.1:{port}",
                    "BUS_TOKEN_FILE": token_file,
                    "BUS_DOWNLOAD_DIR": os.path.join(tmp, "downloads")})
        doctor = bus_remote(env, "doctor")
        check("remote doctor reaches shared backend",
              doctor["backend"] == "http" and doctor["server"]["version"] == "0.4.1")
        config_path = os.path.join(tmp, "client.json")
        config_env = os.environ.copy()
        for key in ("BUS_URL", "BUS_TOKEN", "BUS_TOKEN_FILE", "BUS_CA",
                    "BUS_SERVER_INTERNAL"):
            config_env.pop(key, None)
        config_env.update({"BUS_CONFIG": config_path,
                           "BUS_DOWNLOAD_DIR": os.path.join(tmp, "config-downloads")})
        configured = subprocess.run(
            [sys.executable, BUS, "client-config", "--url",
             f"http://127.0.0.1:{port}", "--token-file", token_file],
            env=config_env, capture_output=True, text=True)
        configured_obj = json.loads(configured.stdout)
        check("client-config persists URL and token path without token contents",
              configured.returncode == 0 and configured_obj["ok"]
              and os.path.isfile(config_path)
              and "0123456789abcdef" not in open(config_path, encoding="utf-8").read())
        configured_doctor = bus_remote(config_env, "doctor")
        check("hook-style client works without inherited BUS_URL/token env",
              configured_doctor["backend"] == "http"
              and configured_doctor["client"]["config"] == config_path)
        default_env = env.copy()
        default_env.update({"BUS_PROJECT": "client-project",
                            "BUS_SESSION": "client-session-abcdef",
                            "BUS_ROLE": "env-worker"})
        env_registered = bus_remote(
            default_env, "register", "--as", "env-worker", auto_session=False)
        env_sent = bus_remote(
            default_env, "send", "--to", "env-worker", "--body", "env-defaults",
            auto_session=False)
        env_received = bus_remote(
            default_env, "recv", "--as", "env-worker", auto_session=False)
        check("remote client materializes BUS_PROJECT, BUS_SESSION, and BUS_ROLE",
              env_registered["project"] == "client-project"
              and env_sent["sent"][0]["to"] == "env-worker"
              and env_received["msg"]["body"] == "env-defaults")
        bus_remote(env, "register", "--as", "sender", "--project", "net")
        bus_remote(env, "register", "--as", "receiver", "--project", "net")
        server_secret = os.path.join(tmp, "server-only-secret.txt")
        with open(server_secret, "w", encoding="utf-8") as f:
            f.write("must-not-be-readable-through-send")
        raw_attach_payload = json.dumps({
            "command": "send",
            "client_protocol": BUS_MODULE.PROTOCOL_VERSION,
            "argv": ["send", "--to", "receiver", "--from", "sender",
                     "--project", "net", "--session", "net-sender-session",
                     "--body", "blocked", "--attach", server_secret],
            "stdin": "", "uploads": []}).encode("utf-8")
        raw_attach_request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/command", data=raw_attach_payload,
            headers={"Authorization": "Bearer 0123456789abcdef0123456789abcdef",
                     "Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(raw_attach_request, timeout=2)
            raw_attach_error = None
        except urllib.error.HTTPError as e:
            raw_attach_error = json.loads(e.read().decode("utf-8"))
        check("remote attachments must be supplied by the client upload envelope",
              raw_attach_error is not None
              and raw_attach_error["error"] == "invalid-remote-attachments")
        src = os.path.join(tmp, "remote.txt")
        with open(src, "w", encoding="utf-8") as f:
            f.write("network snapshot")
        bus_remote(env, "send", "--to", "receiver", "--from", "sender",
                   "--project", "net", "--body", "remote task", "--notify",
                   "--attach", src)
        with open(src, "w", encoding="utf-8") as f:
            f.write("mutated")
        received = bus_remote(env, "recv", "--as", "receiver", "--project", "net")
        local_attachment = received["msg"]["attachments"][0]["file"]
        check("remote attachment downloads to client and keeps snapshot",
              os.path.isfile(local_attachment)
              and open(local_attachment, encoding="utf-8").read() == "network snapshot"
              and received["msg"]["attachments"][0]["name"] == "remote.txt")
        result = []

        def waiter():
            result.append(bus_remote(env, "recv", "--as", "receiver",
                                     "--project", "net", "--wait", "--timeout", "5"))

        thread = threading.Thread(target=waiter)
        wait_thread_started = time.monotonic()
        thread.start()
        while time.monotonic() - wait_thread_started < 0.8:
            time.sleep(0.05)
        during_wait = bus_remote(env, "ls", "--project", "net")
        receiver_facts = next(
            item for item in during_wait["identities"] if item["role"] == "receiver")
        check("ls does not persist or infer wait/runtime state",
              "waiting" not in receiver_facts and "receivable" not in receiver_facts
              and "alive" not in receiver_facts and "state" not in receiver_facts)
        bus_remote(env, "send", "--to", "receiver", "--from", "sender",
                   "--project", "net", "--body", "wake", "--notify")
        thread.join(timeout=5)
        check("remote client renews bounded recv slices and pulls new mail",
              len(result) == 1 and result[0]["msg"]["body"] == "wake")
        wait_started = time.monotonic()
        empty = bus_remote(env, "recv", "--as", "receiver", "--project", "net",
                           "--wait", "--timeout", "0.55")
        waited = time.monotonic() - wait_started
        check("remote logical timeout spans multiple daemon slices",
              empty["msg"] is None and 0.45 <= waited < 2.0)
        raw_payload = json.dumps({
            "command": "recv",
            "client_protocol": BUS_MODULE.PROTOCOL_VERSION,
            "argv": ["recv", "--as", "receiver", "--project", "net",
                     "--session", "net-receiver-session", "--wait",
                     "--timeout", "5"],
            "stdin": "", "uploads": []}).encode("utf-8")
        raw_request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/command", data=raw_payload,
            headers={"Authorization": "Bearer 0123456789abcdef0123456789abcdef",
                     "Content-Type": "application/json"}, method="POST")
        raw_started = time.monotonic()
        with urllib.request.urlopen(raw_request, timeout=2) as response:
            raw_result = json.loads(response.read().decode("utf-8"))
        raw_waited = time.monotonic() - raw_started
        raw_stdout = json.loads(raw_result["stdout"])
        check("daemon clamps one raw recv worker to its configured slice",
              raw_result["code"] == 0 and raw_stdout["msg"] is None
              and raw_waited < 1.0)
        bus_remote(env, "send", "--to", "receiver", "--from", "sender",
                   "--project", "net", "--body", "must-reply")
        bus_remote(env, "recv", "--as", "receiver", "--project", "net")
        hook = subprocess.run(
            [sys.executable, BUS, "hook-context", "--event", "stop",
             "--project", "net"], input=json.dumps({"session_id": "net-receiver-session"}),
            env=env, capture_output=True, text=True)
        check("remote Stop hook preserves exit-2 debt gate",
              hook.returncode == 2 and "owe" in hook.stderr)
        bad_env = env.copy()
        bad_env.pop("BUS_TOKEN_FILE")
        bad_env["BUS_TOKEN"] = "x" * 32
        denied = subprocess.run([sys.executable, BUS, "doctor"], env=bad_env,
                                capture_output=True, text=True)
        check("wrong network token is rejected", denied.returncode == 2
              and json.loads(denied.stdout)["status"] == 401)
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/command",
            data=json.dumps({"command": "ls",
                             "client_protocol": BUS_MODULE.PROTOCOL_VERSION,
                             "argv": ["setup"],
                             "stdin": "", "uploads": []}).encode("utf-8"),
            headers={"Authorization": "Bearer 0123456789abcdef0123456789abcdef",
                     "Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(request, timeout=5)
            mismatch_rejected = False
        except urllib.error.HTTPError as e:
            mismatch_rejected = e.code == 403
        check("server rejects command whitelist mismatch", mismatch_rejected)
        incompatible_request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/command",
            data=json.dumps({"command": "ls", "argv": ["ls"],
                             "stdin": "", "uploads": []}).encode("utf-8"),
            headers={"Authorization": "Bearer 0123456789abcdef0123456789abcdef",
                     "Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(incompatible_request, timeout=5)
            protocol_rejected = False
        except urllib.error.HTTPError as e:
            protocol_rejected = e.code == 409
        check("server rejects missing/incompatible client protocol before command",
              protocol_rejected)
        insecure = subprocess.run(
            [sys.executable, BUS, "serve", "--db", fresh_db(tmp, "insecure"),
             "--listen", "0.0.0.0", "--insecure"],
            capture_output=True, text=True, timeout=5)
        check("unauthenticated server cannot bind a non-loopback address",
              insecure.returncode == 2
              and json.loads(insecure.stdout)["error"] ==
              "insecure-nonloopback-forbidden")
        forbidden_db = fresh_db(tmp, "client-must-not-open")
        client_env = os.environ.copy()
        client_env.pop("BUS_SERVER_INTERNAL", None)
        direct = subprocess.run(
            [sys.executable, BUS, "--db", forbidden_db, "ls"], env=client_env,
            capture_output=True, text=True, timeout=5)
        check("agent clients cannot bypass daemon with --db",
              direct.returncode == 2 and not os.path.exists(forbidden_db))
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)


def test_hook_setup_portability(tmp):
    project_dir = os.path.join(tmp, "hook-project")
    os.makedirs(project_dir, exist_ok=True)
    fake_home = os.path.join(tmp, "setup-home")
    skill_targets = BUS_MODULE._setup_targets(
        "skill", "project", cwd=project_dir, home=fake_home)
    global_targets = BUS_MODULE._setup_targets(
        "skill", "global", cwd=project_dir, home=fake_home)
    hook_targets = BUS_MODULE._setup_targets(
        "hook", "global", cwd=project_dir, home=fake_home)
    check("setup target resolver uses canonical project skill directories",
          skill_targets["claude"] == os.path.join(
              project_dir, ".claude", "skills", "agent-bus", "SKILL.md")
          and skill_targets["codex"] == os.path.join(
              project_dir, ".agents", "skills", "agent-bus", "SKILL.md"))
    check("setup target resolver uses canonical global Codex and hook layers",
          global_targets["codex"] == os.path.join(
              fake_home, ".agents", "skills", "agent-bus", "SKILL.md")
          and hook_targets["claude"] == os.path.join(
              fake_home, ".claude", "settings.json")
          and hook_targets["codex"] == os.path.join(
              fake_home, ".codex", "hooks.json"))

    skill_setup = subprocess.run(
        [sys.executable, BUS, "setup", "--scope", "project"],
        cwd=project_dir, capture_output=True, text=True)
    skill_obj = json.loads(skill_setup.stdout)
    check("project skill setup writes both vendor discovery trees",
          skill_setup.returncode == 0 and skill_obj["scope"] == "project"
          and os.path.isfile(skill_targets["claude"])
          and os.path.isfile(skill_targets["codex"]))
    custom_root = os.path.join(project_dir, ".skillshare", "skills")
    custom_setup = subprocess.run(
        [sys.executable, BUS, "setup", "--scope", "project",
         "--skill-path", custom_root, "--skill-path",
         os.path.join(custom_root, "agent-bus")],
        cwd=project_dir, capture_output=True, text=True)
    custom_obj = json.loads(custom_setup.stdout)
    custom_skill = os.path.join(custom_root, "agent-bus", "SKILL.md")
    check("custom skill path supports SkillShare source and de-duplicates targets",
          custom_setup.returncode == 0 and custom_obj["source"] == "custom"
          and custom_obj["installed"][0] == custom_skill
          and all(os.path.isfile(path) for path in custom_obj["installed"]))
    with open(custom_skill, encoding="utf-8") as f:
        generated_skill = f.read()
    package_parts = []
    for path in custom_obj["installed"]:
        if path.endswith(".md"):
            with open(path, encoding="utf-8") as f:
                package_parts.append(f.read())
    generated_package = "\n".join(package_parts)
    check("generated skill starts with YAML frontmatter delimiter",
          generated_skill.startswith("---\n"))
    check("generated skill documents per-runtime configuration and secrets",
          "## Configuration and secrets"
          in generated_package
          and "One token per daemon deployment, shared by all its logical projects"
          in generated_package
          and "~/.agent-bus/client.json" in generated_package
          and "/run/secrets/agent-bus-token" in generated_package
          and "CLI contract is UTF-8 on stdout/stderr" in generated_package)
    check("generated skill gates daemon and hook activation",
          "ordinary client agent MUST NOT start" in generated_package
          and "bus serve --listen 127.0.0.1" in generated_package
          and "Hooks are OPTIONAL" in generated_package
          and "lifecycle does not require hooks" in generated_package)
    check("generated skill documents GUI recovery without false wake guarantees",
          "durable role mailbox, not anyone's liveness" in generated_package
          and "observationally equivalent" in generated_package
          and "daemon does not persist wait/online state" in generated_package
          and "block in the foreground with bus" in generated_package
          and "Never park or start new work with debts" in generated_package
          and "Never size bus park" in generated_package
          and "Do not poll it, do not narrate it" in generated_package)
    start_script = os.path.join(HERE, "scripts", "start_bus_server.ps1")
    with open(start_script, encoding="utf-8") as f:
        start_script_text = f.read()
    check("Windows daemon helper defaults to loopback",
          '[string]$ListenAddress = "127.0.0.1"' in start_script_text)

    codex_dir = os.path.join(project_dir, ".codex")
    os.makedirs(codex_dir, exist_ok=True)
    codex_path = os.path.join(codex_dir, "hooks.json")
    unrelated = {"hooks": {"SessionStart": [{"hooks": [{
        "type": "command", "command": "other-tool start"}]}]}}
    with open(codex_path, "w", encoding="utf-8") as f:
        json.dump(unrelated, f)
    first = subprocess.run(
        [sys.executable, BUS, "setup", "--hooks", "--project", "alpha"],
        cwd=project_dir, capture_output=True, text=True)
    first_obj = json.loads(first.stdout)
    check("hook setup preflights and reports the runtime bus executable",
          first.returncode == 0 and os.path.isfile(first_obj["runner"]))
    second = subprocess.run(
        [sys.executable, BUS, "setup", "--hooks", "--project", "beta"],
        cwd=project_dir, capture_output=True, text=True)
    with open(codex_path, encoding="utf-8") as f:
        cfg = json.load(f)
    serialized = json.dumps(cfg)
    check("hook setup updates an old project without deleting unrelated hooks",
          second.returncode == 0 and "--project beta" in serialized
          and "--project alpha" not in serialized and "other-tool start" in serialized)
    check("hook setup remains idempotent with one agent-bus hook per event",
          serialized.count("bus hook-context --event session-start") == 1
          and serialized.count("bus hook-context --event stop") == 1)

    global_env = os.environ.copy()
    global_env["HOME"] = fake_home
    global_env["USERPROFILE"] = fake_home
    global_setup = subprocess.run(
        [sys.executable, BUS, "setup", "--hooks", "--scope", "global"],
        cwd=project_dir, env=global_env, capture_output=True, text=True)
    global_obj = json.loads(global_setup.stdout)
    with open(hook_targets["codex"], encoding="utf-8") as f:
        global_cfg = json.load(f)
    global_serialized = json.dumps(global_cfg)
    check("global hook setup writes user layers without pinning one project",
          global_setup.returncode == 0 and global_obj["scope"] == "global"
          and "--project" not in global_serialized)
    rejected = subprocess.run(
        [sys.executable, BUS, "setup", "--hooks", "--scope", "global",
         "--project", "wrong"], cwd=project_dir, env=global_env,
        capture_output=True, text=True)
    check("global hook setup rejects a hard-coded project",
          rejected.returncode == 2
          and json.loads(rejected.stdout)["error"] == "project-with-global-hooks")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        for fn in [test_register_ls_leave, test_name_validation,
                   test_utf8_redirected_output, test_collision_guard,
                   test_concurrent_register_guard,
                   test_session_auth_and_quit, test_admin_eject, test_isolation,
                   test_fifo_and_race, test_reply_obligations, test_requeue,
                   test_delivery_lease_and_redelivery,
                   test_batch_recv_and_owed_reminder,
                   test_role_mailbox_survives_release,
                   test_attachments_snapshot, test_gc_keeps_debts,
                   test_hook_context, test_v0_migration, test_http_transport,
                   test_hook_setup_portability]:
            fn(tmp)
    print(f"OK: {len(PASSED)} checks passed")
    for name in PASSED:
        print(f"  [ok] {name}")


if __name__ == "__main__":
    main()
