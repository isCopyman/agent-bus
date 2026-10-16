"""Command-line parsing and dispatch for agent-bus 0.8."""

import argparse
import os
import secrets
import sys

from . import transport
from .db import SchemaError, connect, connect_readonly, resolve_db
from .history import cmd_history, read_history_migration
from .identity import (
    cmd_claim,
    cmd_contacts,
    cmd_eject,
    cmd_legacy_exit,
    cmd_ls,
    cmd_name,
    cmd_register,
    cmd_retire,
    cmd_whoami,
)
from .hooks import cmd_hook_context
from .inbox import cmd_ack, cmd_gc, cmd_inbox, cmd_owed, cmd_recv, cmd_requeue, cmd_send
from .migration import cmd_import_legacy
from .metadata import machine_name, session_title
from .rooms import cmd_mark_read, cmd_post, cmd_read, cmd_room, cmd_rooms
from .setup import cmd_setup


def _runtime_identity(explicit=None):
    """Resolve credential and harness together; never expose credentials in errors."""
    candidates = [(os.environ.get(key), harness) for key, harness in (
        ("CODEX_THREAD_ID", "codex"), ("CODEX_SESSION_ID", "codex"),
        ("CLAUDE_CODE_SESSION_ID", "claude"), ("GROK_SESSION_ID", "grok"))]
    candidates = [(value, harness) for value, harness in candidates if value]
    explicit = explicit or os.environ.get("BUS_SESSION")
    if explicit:
        matches = {harness for value, harness in candidates if value == explicit}
        if len(matches) == 1:
            return explicit, matches.pop()
        harnesses = {harness for _, harness in candidates}
        return explicit, harnesses.pop() if len(harnesses) == 1 else "agent"
    thread = os.environ.get("CODEX_THREAD_ID")
    if thread:
        return thread, "codex"
    if len({harness for _, harness in candidates}) > 1:
        raise ValueError("Multiple harness identities found; specify --session or BUS_SESSION.")
    return candidates[0] if candidates else (None, "agent")


def _human_credential(create=False):
    path = os.path.abspath(os.path.expanduser(
        os.environ.get("BUS_HUMAN_CREDENTIAL", "~/.agent-bus/human-credential")))
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as stream:
            return stream.read().strip()
    if not create:
        return None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    credential = secrets.token_urlsafe(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(credential + "\n")
    if os.name != "nt":
        os.chmod(path, 0o600)
    return credential


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--session", default=argparse.SUPPRESS,
                        help="current session id or unique prefix of at least 6 characters")
    common.add_argument("--human", action="store_true", default=argparse.SUPPRESS,
                        help="use the local human credential explicitly")
    common.add_argument("--project", default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS)
    common.add_argument("--url", default=argparse.SUPPRESS)
    common.add_argument("--ca", default=argparse.SUPPRESS)
    common.add_argument("--client-harness", default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS)
    common.add_argument("--client-cwd-label", default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS)
    common.add_argument("--client-machine-name", default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS)
    common.add_argument("--client-session-title", default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS)
    server_common = argparse.ArgumentParser(add_help=False)
    server_common.add_argument("--db", default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(
        prog="bus", parents=[common],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="agent-bus: durable contacts, direct messages, and shared rooms",
        epilog="""commands:
  Daily      whoami, contacts, send, recv, owed, history
  Rooms      rooms, room, post, read
  Identity   name, claim, retire
  Maintenance inbox, ack, requeue, setup, doctor, ui, serve, client-config,
              eject, gc, import-legacy

Run `bus COMMAND --help` for command-specific options.""")
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    who = sub.add_parser("whoami", parents=[common])
    who.add_argument("--name")
    who.add_argument("--reenroll", action="store_true",
                     help="create a fresh contact for this released full session ID; preserves old history")
    who.add_argument("--user-approved", action="store_true",
                     help="confirm explicit user authorization for --reenroll")
    rename = sub.add_parser("name", parents=[common])
    rename.add_argument("new_name")
    contacts = sub.add_parser("contacts", parents=[common])
    contacts.add_argument("--history")
    contacts.add_argument("--find", metavar="TEXT")
    contacts.add_argument("--all", action="store_true")
    contact_sub = contacts.add_subparsers(dest="contacts_cmd")
    wake = contact_sub.add_parser("wake", parents=[common], help="low-frequency Codex idle-wake preference")
    wake.add_argument("wake_mode", nargs="?", choices=["status", "on", "off"], default="status")
    claim = sub.add_parser("claim", parents=[common])
    claim.add_argument("contact")
    claim.add_argument("--proof-session")
    claim.add_argument("--user-approved", action="store_true")

    register = sub.add_parser("register", parents=[common])
    register.add_argument("--as", dest="role", required=True)
    register.add_argument("--takeover", action="store_true")
    listing = sub.add_parser("ls", parents=[common])
    listing.add_argument("--all", action="store_true")

    send = sub.add_parser("send", parents=[common])
    target = send.add_mutually_exclusive_group(required=True)
    target.add_argument("--to")
    target.add_argument("--broadcast", action="store_true")
    send.add_argument("--body", required=True)
    send.add_argument("--attach", action="append", default=[])
    send.add_argument("--notify", action="store_true")
    send.add_argument("--priority", dest="urgent", action="store_true", help="prompt attention: affects current work or sender is waiting on your answer")
    send.add_argument("--urgent", dest="urgent", action="store_true", help=argparse.SUPPRESS)
    send.add_argument("--reply-to", dest="reply_to", type=int)
    send.add_argument("--needs-reply", dest="force_needs_reply", action="store_true")
    send.add_argument("--from", dest="sender", default=os.environ.get("BUS_ROLE"),
                      help=argparse.SUPPRESS)
    send.add_argument("--room",
                      help="room context used only to resolve the DM recipient; does not post to the room")

    recv = sub.add_parser("recv", parents=[common])
    recv.add_argument("--as", dest="role", help=argparse.SUPPRESS)
    recv.add_argument("--wait", action="store_true")
    recv.add_argument("--all", action="store_true")
    recv.add_argument("--text", action="store_true",
                      help="readable client output instead of JSON (delivery semantics unchanged)")
    recv.add_argument("--timeout", type=float, default=570.0)
    recv.add_argument("--poll", type=float, default=1000.0)
    recv.add_argument("--delivery-lease", type=float, default=transport.DEFAULT_DELIVERY_LEASE)
    ack = sub.add_parser("ack", parents=[common])
    ack.add_argument("msgid", type=int)
    ack.add_argument("--attempt", type=int, help="delivery attempt; omit only to attest reading a fully submitted urgent message")
    ack.add_argument("--as", dest="role", help=argparse.SUPPRESS)
    requeue = sub.add_parser("requeue", parents=[common])
    requeue.add_argument("msgid", type=int)
    requeue.add_argument("--attempt", type=int)
    requeue.add_argument("--as", dest="role", help=argparse.SUPPRESS)
    inbox = sub.add_parser("inbox", parents=[common])
    inbox.add_argument("--as", dest="role", help=argparse.SUPPRESS)
    owed = sub.add_parser("owed", parents=[common])
    owed.add_argument("--as", dest="role", help=argparse.SUPPRESS)
    owed.add_argument("--outgoing", action="store_true",
                      help="list tracked requests you sent that have no linked reply yet")

    history = sub.add_parser("history", parents=[common],
                             description="read-only chat history; not inbox delivery or marking read")
    history.add_argument("--contact", help="any uN: DMs plus room posts sent by or explicitly mentioning them")
    history.add_argument("--with", dest="with_contact", help="DM pair: you (or --contact) and this uN")
    history.add_argument("--room", help="all history in rN; with --contact, only their interactions")
    history.add_argument("--all", action="store_true", help="explicitly query the entire bus, not just your DMs")
    history.add_argument("--kind", choices=("dm", "room", "all"))
    history.add_argument("--from", dest="author", help="filter by author uN")
    history.add_argument("--search", nargs="+", metavar="TEXT",
                         help="AND literal body/attachment-name terms; quote phrases")
    history.add_argument("--since", help="inclusive ISO-8601 time (naive=UTC) or Unix timestamp")
    history.add_argument("--until", help="inclusive ISO-8601 time (naive=UTC) or Unix timestamp")
    history.add_argument("--limit", type=int, default=50, help="1..200; default 50, newest first")
    history.add_argument("--cursor", help="next_cursor from the same filters")
    history.add_argument("--before", help="exclude this dm:N/post:N and all later records")
    history.add_argument("--around", help="dm:N/post:N with conversation context; only --limit/--text/--verbose may accompany")
    history.add_argument("--text", action="store_true", help="readable client output instead of JSON")
    history.add_argument("--verbose", action="store_true", help="include delivery/request evidence in --text; JSON unchanged")

    leave = sub.add_parser("leave", parents=[common])
    leave.add_argument("--as", dest="role", help=argparse.SUPPRESS)
    quit_parser = sub.add_parser("quit", parents=[common])
    quit_parser.add_argument("--as", dest="role", help=argparse.SUPPRESS)
    quit_parser.add_argument("--force", action="store_true")
    retire = sub.add_parser("retire", parents=[common])
    retire.add_argument("--force", action="store_true")

    rooms = sub.add_parser("rooms", parents=[common])
    rooms.add_argument("--all", action="store_true")
    room = sub.add_parser("room", parents=[common])
    room_sub = room.add_subparsers(dest="room_cmd", required=True)
    for command in ("create", "add", "alias", "rename", "archive", "leave", "info", "follow"):
        child = room_sub.add_parser(command, parents=[common])
        child.add_argument("room")
        if command == "create":
            child.add_argument("--members")
        elif command == "add":
            child.add_argument("contact")
            child.add_argument("--alias")
        elif command in ("alias", "rename"):
            child.add_argument("value")
        elif command == "leave":
            child.add_argument("--force", action="store_true")
        elif command == "follow":
            child.add_argument("--off", action="store_true")
    post = sub.add_parser("post", parents=[common])
    post.add_argument("--room", required=True)
    post.add_argument("--body", required=True)
    post.add_argument("--attach", action="append", default=[])
    post.add_argument("--mention", action="append", default=[])
    post.add_argument("--priority", dest="urgent", action="store_true", help="priority for mentioned recipients only; requires --mention")
    post.add_argument("--urgent", dest="urgent", action="store_true", help=argparse.SUPPRESS)
    post.add_argument("--ask", action="store_true",
                      help="track a reply from the mentioned contacts (visible to both sides, "
                           "never nagged automatically)")
    post.add_argument("--reply-to", dest="reply_to_post", type=int)
    read = sub.add_parser("read", parents=[common])
    read.add_argument("--room")
    read.add_argument("--unread", action="store_true", help="read unread posts (the default), then advance read position")
    # Recognize old syntax for a precise, side-effect-free migration error only.
    read.add_argument("--before", type=int, help=argparse.SUPPRESS)
    read.add_argument("--around", type=int, help=argparse.SUPPRESS)
    read.add_argument("--search", nargs="+", help=argparse.SUPPRESS)
    read.add_argument("--from", dest="author", help=argparse.SUPPRESS)
    read.add_argument("--since", help=argparse.SUPPRESS)
    read.add_argument("--until", help=argparse.SUPPRESS)
    read.add_argument("--before-hit", type=int, help=argparse.SUPPRESS)
    read.add_argument("--limit", type=int)
    mark_read = sub.add_parser("mark-read", parents=[common])
    mark_read.add_argument("--room", required=True)
    mark_read.add_argument("--post", required=True, type=int)

    eject = sub.add_parser("eject", parents=[common])
    eject.add_argument("--target", action="append", required=True)
    eject.add_argument("--confirm", action="store_true")
    gc = sub.add_parser("gc", parents=[common])
    gc.add_argument("--days", type=float, default=7.0)

    migrate = sub.add_parser("import-legacy", parents=[server_common])
    migrate.add_argument("legacy_db")
    migrate.add_argument("--dry-run", action="store_true")

    setup = sub.add_parser("setup", parents=[common])
    setup.add_argument("--claude", action="store_true")
    setup.add_argument("--codex", action="store_true")
    setup.add_argument("--hooks", action="store_true")
    setup.add_argument("--uninstall", action="store_true", help="remove selected setup-owned skills/hooks; back up removed content")
    setup.add_argument("--dry-run", action="store_true", help="preview --uninstall without writing")
    setup.add_argument("--scope", choices=["project", "global"])
    setup.add_argument("--skill-path", action="append", default=[])
    hook = sub.add_parser("hook-context", parents=[common])
    hook.add_argument("--event", required=True, choices=["session-start", "stop", "tool", "prompt"])
    sub.add_parser("doctor", parents=[common])
    ui = sub.add_parser(
        "ui", parents=[common],
        description="open the owner communication explorer as the local human contact",
    )
    ui.add_argument("--admin-token-file",
                    help="owner UI token file (default: ~/.agent-bus/admin-token)")
    ui.add_argument("--no-open", action="store_true",
                    help="print a one-time URL instead of launching the browser")
    ui.add_argument("--read-only", action="store_true",
                    help="inspect communication without the local human writer")

    serve = sub.add_parser("serve", parents=[server_common])
    serve.add_argument("--listen", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=7777)
    serve.add_argument("--token-file")
    serve.add_argument("--admin-token-file",
                       help="enable owner UI handoff with a separate token file")
    serve.add_argument("--insecure", action="store_true")
    serve.add_argument("--tls-cert")
    serve.add_argument("--tls-key")
    serve.add_argument("--command-timeout", type=float, default=3700.0)
    serve.add_argument("--recv-slice", type=float, default=transport.DEFAULT_RECV_SLICE)
    serve.add_argument("--max-request-mb", type=float, default=96.0)
    serve.add_argument("--verbose", action="store_true")
    serve.add_argument("--no-codex-wake", action="store_true",
                       help="disable default-on Codex idle-message queue hints for this daemon")
    config = sub.add_parser("client-config")
    config.add_argument("--url", required=True)
    config.add_argument("--token-file", required=True)
    config.add_argument("--ca")
    return parser


def _emit(obj, args=None):
    code = 0 if obj.get("ok") else 2
    if args is not None and args.cmd == "history" and getattr(args, "text", False):
        from .presentation import format_history
        print(format_history(obj, code=code, verbose=args.verbose), end="", flush=True)
    elif args is not None and args.cmd == "recv" and getattr(args, "text", False):
        from .presentation import format_recv
        timeout = args.timeout if args.wait and args.timeout > 0 else None
        print(format_recv(obj, code=code, wait_timeout=timeout), end="", flush=True)
    else:
        transport.emit(obj)
    return code


def _not_implemented(args):
    return {"ok": False, "error": "not-implemented",
            "detail": f"{args.cmd} is not implemented in this development stage"}


def main():
    transport.configure_stdio_utf8()
    raw_argv = sys.argv[1:]
    args = build_parser().parse_args(raw_argv)
    if args.cmd == "hook-context" and args.event in ("tool", "prompt"):
        from .hook_notify import run_notify_hook
        raise SystemExit(run_notify_hook(args))
    if args.cmd == "read":
        migration = read_history_migration(args)
        if migration:
            raise SystemExit(_emit(migration, args))
    args.db = getattr(args, "db", None)
    explicit_session = getattr(args, "session", None)
    if args.cmd == "ui" and getattr(args, "read_only", False) \
            and getattr(args, "human", False):
        parser_error = "ui cannot combine --human with --read-only"
        raise SystemExit(_emit({"ok": False, "error": "conflicting-ui-mode",
                                "detail": parser_error}))
    ui_human_default = args.cmd == "ui" and not getattr(args, "read_only", False)
    use_human = (ui_human_default or getattr(args, "human", False)
                 or os.environ.get("BUS_HUMAN", "").casefold() in ("1", "true", "yes"))
    runtime_harness = "agent"
    if use_human or args.cmd in ("serve", "setup", "client-config", "doctor"):
        args.session = explicit_session or os.environ.get("BUS_SESSION")
    else:
        try:
            args.session, runtime_harness = _runtime_identity(explicit_session)
        except ValueError as exc:
            raise SystemExit(_emit({"ok": False, "error": "session-conflict",
                                    "detail": str(exc)}, args))
    forwarded_human = os.environ.get("BUS_REMOTE_EXECUTION") == "1" and args.session
    if use_human and not forwarded_human:
        args.session = _human_credential(create=args.cmd in ("whoami", "ui"))
    args.ui_write_requested = args.cmd == "ui" and use_human
    args.project = getattr(args, "project", None)
    args.ca = getattr(args, "ca", None)
    args.client_harness = getattr(args, "client_harness", None) or runtime_harness
    args.client_cwd_label = getattr(args, "client_cwd_label", None) or os.path.basename(os.getcwd())
    args.client_machine_name = getattr(args, "client_machine_name", None) or machine_name()
    args.client_session_title = getattr(args, "client_session_title", None)
    if args.cmd == "whoami" and os.environ.get("BUS_REMOTE_EXECUTION") != "1":
        args.client_session_title = args.client_session_title or session_title(
            args.client_harness, args.session,
            os.environ.get("BUS_TRANSCRIPT_PATH") or os.environ.get("CLAUDE_TRANSCRIPT_PATH"),
        )

    if args.cmd == "serve":
        try:
            raise SystemExit(transport.cmd_serve(args))
        except SchemaError as exc:
            out = {"ok": False, "error": exc.code, "detail": exc.detail}
            if exc.hint:
                out["hint"] = exc.hint
            raise SystemExit(_emit(out))
    if args.cmd == "setup":
        raise SystemExit(_emit(cmd_setup(args)))
    if args.cmd == "client-config":
        raise SystemExit(transport.cmd_client_config(args))

    internal = os.environ.get("BUS_SERVER_INTERNAL") == "1"
    args.client_config_path = None
    args.client_token_file = None
    if internal:
        args.url = None
    else:
        try:
            client_cfg, args.client_config_path = transport.load_client_config()
        except ValueError as exc:
            raise SystemExit(_emit({"ok": False, "error": "bad-client-config", "detail": str(exc)}, args))
        args.url = (getattr(args, "url", None) or os.environ.get("BUS_URL")
                    or client_cfg.get("url") or transport.default_client_url())
        args.ca = args.ca or os.environ.get("BUS_CA") or client_cfg.get("ca")
        args.client_token_file = client_cfg.get("token_file")
    if args.cmd == "doctor":
        try:
            raise SystemExit(transport.cmd_doctor(args))
        except SchemaError as exc:
            out = {"ok": False, "error": exc.code, "detail": exc.detail}
            if exc.hint:
                out["hint"] = exc.hint
            raise SystemExit(_emit(out))
    if args.cmd == "ui":
        raise SystemExit(transport.cmd_ui(args))
    if args.url and args.cmd in transport.REMOTE_COMMANDS:
        raise SystemExit(transport.remote_command(args, raw_argv))

    args._db_path = resolve_db(args.db, create_parent=args.cmd != "history")
    try:
        conn = (connect_readonly if args.cmd == "history" else connect)(args._db_path)
    except SchemaError as exc:
        out = {"ok": False, "error": exc.code, "detail": exc.detail}
        if exc.hint:
            out["hint"] = exc.hint
        raise SystemExit(_emit(out, args))
    try:
        handlers = {
            "whoami": cmd_whoami, "name": cmd_name, "contacts": cmd_contacts,
            "claim": cmd_claim, "register": cmd_register, "ls": cmd_ls,
            "send": cmd_send, "recv": cmd_recv, "ack": cmd_ack,
            "requeue": cmd_requeue, "inbox": cmd_inbox, "owed": cmd_owed,
            "leave": cmd_legacy_exit, "quit": cmd_legacy_exit, "gc": cmd_gc,
            "retire": cmd_retire, "eject": cmd_eject,
            "import-legacy": cmd_import_legacy,
            "room": cmd_room, "rooms": cmd_rooms, "post": cmd_post,
            "read": cmd_read, "mark-read": cmd_mark_read,
            "history": cmd_history,
        }
        if args.cmd == "hook-context":
            raise SystemExit(cmd_hook_context(conn, args))
        if args.cmd == "contacts" and getattr(args, "contacts_cmd", None) == "wake":
            from .codex_wake import cmd_preference
            raise SystemExit(_emit(cmd_preference(conn, args)))
        if args.cmd in handlers:
            result = handlers[args.cmd](conn, args)
        else:
            result = _not_implemented(args)
        code = _emit(result, args)
        if (code == 0 and args.cmd == "read" and result.get("advance_to") is not None
                and os.environ.get("BUS_REMOTE_EXECUTION") != "1"):
            args.room = result["room"]
            args.post = result["advance_to"]
            cmd_mark_read(conn, args)
        raise SystemExit(code)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
