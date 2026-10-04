#!/usr/bin/env python
"""Authenticated HTTP transport and client configuration for agent-bus."""
import base64
import contextlib
import datetime
import errno
import hashlib
import hmac
import http.server
import io
import json
import mimetypes
import os
import platform
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from . import PROTOCOL_VERSION, VERSION
from .db import SCHEMA_VERSION, connect, resolve_db

DEFAULT_DAEMON_URL = "http://127.0.0.1:7777"
DEFAULT_RECV_SLICE = 30.0
DEFAULT_DELIVERY_LEASE = 60.0
RECV_RETRY_DELAYS = (0.5, 1.0, 2.0)
RECV_RESPONSE_GRACE = 2.0  # HTTP response/child cleanup only, never a new wait budget.
REMOTE_COMMANDS = {
    "whoami", "name", "contacts", "claim", "retire", "register", "ls",
    "send", "recv", "ack", "requeue", "inbox", "owed", "leave", "quit",
    "room", "rooms", "post", "read", "mark-read", "eject", "gc", "hook-context", "history",
}


def _now():
    return time.time()


def _out(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _configure_stdio_utf8():
    """Make redirected CLI output deterministic across Windows locales."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):
                pass


def _session_arg(args):
    return getattr(args, "session", None) or os.environ.get("BUS_SESSION")


def _client_config_path():
    return os.path.abspath(os.path.expanduser(
        os.environ.get("BUS_CONFIG", "~/.agent-bus/client.json")))


def _load_client_config():
    path = _client_config_path()
    if not os.path.isfile(path):
        return {}, None
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        if not isinstance(obj, dict):
            raise ValueError("top-level JSON value must be an object")
        return obj, path
    except (OSError, ValueError, json.JSONDecodeError) as e:
        raise ValueError(f"invalid client config {path}: {e}") from e


def _default_client_url():
    if os.path.isfile("/.dockerenv"):
        return "http://host.docker.internal:7777"
    return DEFAULT_DAEMON_URL


# Public names keep transport details out of CLI call sites.
emit = _out
configure_stdio_utf8 = _configure_stdio_utf8
load_client_config = _load_client_config
default_client_url = _default_client_url


def _token_from_env_or_file(path=None, prefer_path=False):
    # An explicit server --token-file must not be shadowed by an ambient token.
    if prefer_path and path:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return f.read().strip()
    token = os.environ.get("BUS_TOKEN")
    if token:
        return token.strip()
    path = os.environ.get("BUS_TOKEN_FILE") or path
    if not path:
        default = os.path.join(os.path.expanduser("~"), ".agent-bus", "token")
        path = default if os.path.isfile(default) else None
    if path:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return f.read().strip()
    return None


def _admin_token_from_file(path=None):
    path = (path or os.environ.get("BUS_ADMIN_TOKEN_FILE")
            or os.path.join(os.path.expanduser("~"), ".agent-bus", "admin-token"))
    with open(os.path.abspath(os.path.expanduser(path)), encoding="utf-8") as stream:
        return stream.read().strip()


def _strip_transport_args(argv):
    """Remove client-only options before forwarding argv to the server."""
    result = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--text", "--verbose"):
            i += 1
            continue
        if arg in ("--url", "--ca"):
            i += 2
            continue
        if arg.startswith("--url=") or arg.startswith("--ca="):
            i += 1
            continue
        result.append(arg)
        i += 1
    return result


def _canonicalize_attachment_args(argv):
    """Normalize --attach=value so remote uploads always have a value index."""
    result = []
    for item in argv:
        if item.startswith("--attach="):
            result.extend(["--attach", item.split("=", 1)[1]])
        else:
            result.append(item)
    return result


def _attachment_value_indices(argv):
    """Return canonical --attach value indexes or reject malformed argv."""
    indexes = []
    for i, item in enumerate(argv):
        if item.startswith("--attach="):
            raise ValueError("remote --attach must use an uploaded placeholder")
        if item == "--attach":
            if i + 1 >= len(argv) or argv[i + 1].startswith("--"):
                raise ValueError("--attach is missing its uploaded value")
            indexes.append(i + 1)
    return indexes


def _http_context(ca):
    return ssl.create_default_context(cafile=os.path.expanduser(ca)) if ca else None


def _http_call(url, path, token, data=None, ca=None, timeout=30):
    target = url.rstrip("/") + path
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(target, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    return urllib.request.urlopen(req, timeout=timeout, context=_http_context(ca))


def _hash_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_filename(name):
    name = os.path.basename(name or "attachment.bin")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip(". ")
    return name or "attachment.bin"


def _download_remote_attachments(obj, url, token, ca):
    download_dir = os.environ.get("BUS_DOWNLOAD_DIR") or os.path.join(
        os.path.expanduser("~"), ".agent-bus", "downloads")
    os.makedirs(download_dir, exist_ok=True)

    def walk(value):
        if isinstance(value, dict):
            attachments = value.get("attachments")
            if isinstance(attachments, list):
                for entry in attachments:
                    if not isinstance(entry, dict) or not entry.get("sha256"):
                        continue
                    sha = entry["sha256"].lower()
                    if not re.fullmatch(r"[0-9a-f]{64}", sha):
                        continue
                    name = _safe_filename(entry.get("name"))
                    local = os.path.join(download_dir, f"{sha[:16]}-{name}")
                    if not os.path.isfile(local) or _hash_file(local) != sha:
                        with _http_call(url, f"/v1/blob/{sha}", token, ca=ca,
                                        timeout=120) as response:
                            data = response.read()
                        if hashlib.sha256(data).hexdigest() != sha:
                            raise OSError("downloaded attachment failed sha256 verification")
                        with open(local, "wb") as f:
                            f.write(data)
                    entry["file"] = os.path.abspath(local)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(obj)


def _remote_timeout(argv):
    timeout = 600.0
    if "--timeout" in argv:
        try:
            timeout = max(timeout, float(argv[argv.index("--timeout") + 1]) + 30)
        except (ValueError, IndexError):
            pass
    return timeout


def _replace_option(argv, flag, value):
    """Canonicalize an option; credentials use equals form for leading hyphens."""
    replacement = [flag + "=" + str(value)] if flag == "--session" else [flag, str(value)]
    result = []
    found = False
    skip = False
    for item in argv:
        if skip:
            skip = False
            continue
        if item == flag:
            if not found:
                result.extend(replacement)
                found = True
            skip = True
        elif item.startswith(flag + "="):
            if not found:
                result.extend(replacement)
                found = True
        else:
            result.append(item)
    if not found:
        result.extend(replacement)
    return result


def _remote_request(args, token, command, argv, stdin_text, uploads, timeout=None):
    payload = json.dumps({"command": command, "argv": argv,
                          "stdin": stdin_text, "uploads": uploads,
                          "client_protocol": PROTOCOL_VERSION}).encode("utf-8")
    request_timeout = _remote_timeout(argv)
    if timeout is not None:
        request_timeout = min(request_timeout, timeout)
    with _http_call(args.url, "/v1/command", token, data=payload, ca=args.ca,
                    timeout=request_timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _transient_wait_error(error):
    # HTTP status errors, TLS/authentication failures and malformed responses
    # are not temporary connection failures. Do not retry mutations either.
    if isinstance(error, urllib.error.HTTPError):
        return False
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    if isinstance(error, ssl.SSLError):
        return False
    return (isinstance(error, (ConnectionRefusedError, ConnectionResetError, TimeoutError))
            or isinstance(error, OSError) and (
                error.errno in (errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT,
                                10061, 10054, 10060)
                or getattr(error, "winerror", None) in (10061, 10054, 10060)))


def _recv_wait_call(call, deadline):
    """Retry one waiting receive/preflight, never delivery work or mutations."""
    for attempt in range(len(RECV_RETRY_DELAYS) + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("recv wait deadline exhausted during connection recovery")
        try:
            return call(remaining)
        except (urllib.error.URLError, OSError) as error:
            if not _transient_wait_error(error) or attempt == len(RECV_RETRY_DELAYS):
                raise
            delay = RECV_RETRY_DELAYS[attempt]
            if delay >= deadline - time.monotonic():
                raise
            time.sleep(delay)


def _delivered_messages(parsed):
    if not isinstance(parsed, dict):
        return []
    batch = parsed.get("messages")
    if isinstance(batch, list):
        return [msg for msg in batch if isinstance(msg, dict)]
    msg = parsed.get("msg")
    return [msg] if isinstance(msg, dict) else []


def _remote_ack_deliveries(args, token, parsed):
    results = []
    for msg in _delivered_messages(parsed):
        delivery = msg.get("delivery")
        if not isinstance(delivery, dict) or not delivery.get("ack_required"):
            continue
        ack_argv = ["ack", str(msg["id"]), "--attempt", str(delivery["attempt"]),
                    "--session=" + _session_arg(args)]
        if getattr(args, "role", None):
            ack_argv.extend(["--as", args.role])
        if getattr(args, "project", None):
            ack_argv.extend(["--project", args.project])
        result = _remote_request(args, token, "ack", ack_argv, "", [])
        try:
            ack = json.loads(result.get("stdout") or "{}")
        except json.JSONDecodeError:
            ack = {"ok": False, "error": "invalid-ack-response",
                   "stderr": result.get("stderr")}
        if ack.get("ok"):
            delivery["state"] = "acked"
            delivery["acked_at"] = ack.get("acked_at")
            delivery["ack_required"] = False
            delivery.pop("lease_until", None)
            delivery.pop("ack_hint", None)
        results.append(ack)
    return results


def _remote_command(args, raw_argv):
    text_output = args.cmd in ("recv", "history") and getattr(args, "text", False)

    def emit_result(obj):
        if text_output:
            from .presentation import format_recv, format_history
            rendered = (format_history(obj, code=2, verbose=getattr(args, "verbose", False))
                        if args.cmd == "history" else format_recv(obj, code=2))
            print(rendered, end="", flush=True)
        else:
            _out(obj)

    token = _token_from_env_or_file(args.client_token_file)
    if not token:
        emit_result({"ok": False, "error": "network-token-required",
              "hint": "set BUS_TOKEN or BUS_TOKEN_FILE; do not put tokens in chat"})
        return 2
    sliced_recv = args.cmd == "recv" and args.wait
    deadline = time.monotonic() + max(0.0, args.timeout) if sliced_recv else None
    # Preserve --wait --timeout 0 as a single nonblocking receive; no retries.
    retry_wait = sliced_recv and args.timeout > 0

    def get_health(remaining=10):
        with _http_call(args.url, "/v1/health", token, ca=args.ca,
                        timeout=min(10, remaining + RECV_RESPONSE_GRACE)) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        health = _recv_wait_call(get_health, deadline) if retry_wait else get_health()
        if health.get("protocol") != PROTOCOL_VERSION:
            emit_result({"ok": False, "error": "protocol-mismatch",
                  "client_protocol": PROTOCOL_VERSION,
                  "server_protocol": health.get("protocol"),
                  "server_version": health.get("version"),
                  "hint": "upgrade/restart daemon and clients together before retrying"})
            return 2
    except (urllib.error.HTTPError, urllib.error.URLError, OSError,
            ValueError, json.JSONDecodeError) as e:
        emit_result({"ok": False, "error": "protocol-preflight-failed",
              "detail": str(e), "url": args.url})
        return 2
    if args.db:
        emit_result({"ok": False, "error": "remote-db-conflict",
              "detail": "--db cannot be used with BUS_URL/--url; the server owns SQLite"})
        return 2
    argv = _canonicalize_attachment_args(_strip_transport_args(list(raw_argv)))
    # Parser defaults based on the client environment must be made explicit in
    # the forwarded argv; the daemon intentionally runs with its own sanitized
    # environment.
    legacy_project = getattr(args, "project", None) or os.environ.get("BUS_PROJECT")
    if legacy_project and args.cmd != "eject":
        argv = _replace_option(argv, "--project", legacy_project)
    actor_commands = {
        "whoami", "name", "contacts", "claim", "retire", "register", "send",
        "recv", "ack", "requeue", "inbox", "owed", "leave", "quit", "room",
        "rooms", "post", "read", "mark-read", "history",
    }
    if args.cmd in actor_commands and _session_arg(args):
        argv = _replace_option(argv, "--session", _session_arg(args))
    if args.cmd == "send" and args.sender:
        argv = _replace_option(argv, "--from", args.sender)
    argv = _replace_option(argv, "--client-harness", args.client_harness)
    argv = _replace_option(argv, "--client-cwd-label", args.client_cwd_label)
    if getattr(args, "client_machine_name", None):
        argv = _replace_option(argv, "--client-machine-name", args.client_machine_name)
    if getattr(args, "client_session_title", None):
        argv = _replace_option(argv, "--client-session-title", args.client_session_title)
    uploads = []
    max_bytes = int(float(os.environ.get("BUS_MAX_ATTACHMENT_MB", "64")) * 1024 * 1024)
    for i in _attachment_value_indices(argv):
        path = os.path.abspath(argv[i])
        if not os.path.isfile(path):
            emit_result({"ok": False, "error": "attachment-not-found", "path": path})
            return 2
        size = os.path.getsize(path)
        if size > max_bytes:
            emit_result({"ok": False, "error": "attachment-too-large", "path": path,
                  "size": size, "limit": max_bytes})
            return 2
        with open(path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("ascii")
        uploads.append({"index": i, "name": os.path.basename(path),
                        "data": encoded})
        argv[i] = f"__agent_bus_upload_{len(uploads) - 1}__"
    stdin_text = ""
    if args.cmd == "hook-context" and not sys.stdin.isatty():
        stdin_text = sys.stdin.read()
        try:
            hook_payload = json.loads(stdin_text) if stdin_text.strip() else {}
        except json.JSONDecodeError:
            hook_payload = {}
        transcript_path = hook_payload.get("transcript_path") if isinstance(hook_payload, dict) else None
        hook_session = hook_payload.get("session_id") if isinstance(hook_payload, dict) else None
        if transcript_path and hook_session:
            from .metadata import session_title
            discovered = session_title(args.client_harness, hook_session, transcript_path)
            if discovered:
                argv = _replace_option(argv, "--client-session-title", discovered)
    client_slice = max(0.1, float(os.environ.get(
        "BUS_REMOTE_RECV_SLICE", DEFAULT_RECV_SLICE)))

    def receive(remaining):
        # Recompute both timeouts after backoff; never restart the user's budget.
        slice_timeout = min(client_slice, remaining)
        request_argv = _replace_option(argv, "--timeout", slice_timeout)
        return _remote_request(args, token, args.cmd, request_argv, stdin_text,
                               uploads, timeout=slice_timeout + RECV_RESPONSE_GRACE)

    try:
        while True:
            if retry_wait:
                result = _recv_wait_call(receive, deadline)
            else:
                result = _remote_request(
                    args, token, args.cmd, argv, stdin_text, uploads)
            stdout = result.get("stdout", "")
            parsed = None
            if stdout.strip():
                try:
                    parsed = json.loads(stdout)
                except json.JSONDecodeError:
                    pass
            if (sliced_recv and int(result.get("code", 1)) == 0
                    and isinstance(parsed, dict) and parsed.get("ok")
                    and not _delivered_messages(parsed) and not parsed.get("owed")
                    and time.monotonic() < deadline):
                continue
            delivery_failed = False
            if parsed is not None:
                try:
                    if args.cmd != "history":
                        _download_remote_attachments(parsed, args.url, token, args.ca)
                except (OSError, ValueError, urllib.error.HTTPError,
                        urllib.error.URLError) as e:
                    msg = parsed.get("msg") if isinstance(parsed, dict) else None
                    parsed["delivery_error"] = {
                        "detail": str(e),
                        "msgid": msg.get("id") if isinstance(msg, dict) else None,
                        "attempt": ((msg.get("delivery") or {}).get("attempt")
                                    if isinstance(msg, dict) else None),
                        "action": "delivery was not ACKed; retry later or use the "
                                  "message's ack_hint to accept an incomplete delivery",
                    }
                    delivery_failed = True
                if not delivery_failed and args.cmd == "read" and parsed.get("advance_to"):
                    mark_argv = ["mark-read", "--room", parsed["room"], "--post",
                                 str(parsed["advance_to"]), "--session=" + _session_arg(args)]
                    mark_result = _remote_request(args, token, "mark-read", mark_argv, "", [])
                    try:
                        mark = json.loads(mark_result.get("stdout") or "{}")
                    except json.JSONDecodeError:
                        mark = {"ok": False, "error": "invalid-mark-read-response"}
                    parsed["mark_read_ack"] = mark
                    if not mark.get("ok"):
                        parsed["warning"] = "room bytes arrived but mark-read failed"
                        delivery_failed = True
                if not delivery_failed and args.cmd == "recv":
                    acks = _remote_ack_deliveries(args, token, parsed)
                    failed_acks = [ack for ack in acks if not ack.get("ok")]
                    if failed_acks:
                        parsed["delivery_ack_errors"] = failed_acks
                        parsed["warning"] = (
                            "message bytes arrived but ACK failed; affected msgids may be redelivered")
                        delivery_failed = True
                stdout = json.dumps(parsed, ensure_ascii=False) + "\n"
            code = 2 if delivery_failed else int(result.get("code", 1))
            if text_output:
                from .presentation import format_recv, format_history
                timeout = args.timeout if sliced_recv and args.timeout > 0 else None
                if parsed is not None:
                    stdout = (format_history(parsed, code=code, verbose=getattr(args, "verbose", False)) if args.cmd == "history"
                              else format_recv(parsed, code=code, wait_timeout=timeout))
                else:
                    stdout = (f"Unrecognized {args.cmd} response (exit {code})\n" + stdout
                              if stdout else f"{args.cmd} returned no result (exit {code})\n")
            if stdout:
                sys.stdout.write(stdout)
            if result.get("stderr"):
                sys.stderr.write(result["stderr"])
            return code
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8"))
        except Exception:
            detail = {"ok": False, "error": "http-error", "status": e.code}
        emit_result(detail)
        return 2
    except (urllib.error.URLError, OSError, ValueError) as e:
        emit_result({"ok": False, "error": "network-unavailable", "detail": str(e),
              "url": args.url})
        return 2


remote_command = _remote_command


class _BusHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        # One timestamped record, including the traceback; no request headers/body.
        sys.stderr.write(f"[{timestamp}] request handler error from {client_address!r}\n"
                         + traceback.format_exc())
        sys.stderr.flush()

    def begin_wait(self, session):
        from .identity import binding_matches
        conn = connect(self.db_path)
        try:
            matches = binding_matches(conn, session, active_only=True)
            binding = ((matches[0]["binding_id"], matches[0]["contact_id"])
                       if len(matches) == 1 else None)
        finally:
            conn.close()
        if binding is not None:
            binding_id, contact_id = binding
            with self.presence_lock:
                self.wait_counts[binding_id] = self.wait_counts.get(binding_id, 0) + 1
                self.wait_contacts[binding_id] = contact_id
        return binding

    def end_wait(self, binding):
        if binding is None:
            return
        binding_id, contact_id = binding
        with self.presence_lock:
            count = self.wait_counts.get(binding_id, 0)
            if count <= 1:
                self.wait_counts.pop(binding_id, None)
                self.wait_contacts.pop(binding_id, None)
            else:
                self.wait_counts[binding_id] = count - 1
            self.last_wait_ended[contact_id] = _now()

    def presence_snapshot(self):
        with self.presence_lock:
            active_contacts = {
                self.wait_contacts[binding_id]
                for binding_id, count in self.wait_counts.items() if count > 0
            }
            ids = active_contacts | set(self.last_wait_ended)
            return {
                str(contact_id): {
                    "wait_active": contact_id in active_contacts,
                    "last_wait_ended_at": self.last_wait_ended.get(contact_id),
                }
                for contact_id in ids
            }

    def issue_ui_handoff(self, writer_credential=None):
        writer = None
        if writer_credential:
            from .identity import binding_matches, enroll, join_room
            conn = connect(self.db_path)
            try:
                matches = binding_matches(conn, writer_credential, active_only=True)
                if not matches:
                    args = types.SimpleNamespace(
                        session=writer_credential,
                        client_harness="human",
                        client_machine_name=platform.node() or None,
                        client_cwd_label=None,
                        client_session_title=None,
                    )
                    enrolled, error = enroll(conn, args, "Owner", "human")
                    if error:
                        raise ValueError(error.get("detail") or error.get("error"))
                    matches = [enrolled]
                if len(matches) != 1:
                    raise ValueError("writer credential does not identify one active contact")
                contact = conn.execute(
                    "SELECT id,kind,display_name FROM contacts WHERE id=? AND retired_at IS NULL",
                    (matches[0]["contact_id"],),
                ).fetchone()
                if not contact or contact["kind"] != "human":
                    raise ValueError("interactive UI requires an active human contact")
                for room in conn.execute(
                        "SELECT * FROM rooms WHERE archived_at IS NULL ORDER BY id"):
                    join_room(conn, room, contact["id"])
                conn.commit()
                writer = {"contact_id": contact["id"], "credential": writer_credential,
                          "name": contact["display_name"]}
            finally:
                conn.close()
        now = _now()
        code = secrets.token_urlsafe(24)
        with self.ui_lock:
            self._prune_ui_auth(now)
            self.ui_handoffs[code] = {"expires": now + 60.0, "writer": writer}
        return code, "human-writer" if writer else "read-only"

    def exchange_ui_handoff(self, code):
        now = _now()
        with self.ui_lock:
            self._prune_ui_auth(now)
            handoff = self.ui_handoffs.pop(code, None)
            if not handoff or handoff["expires"] < now:
                return None
            token = secrets.token_urlsafe(32)
            self.ui_sessions[token] = {
                "expires": now + 12 * 3600,
                "writer": handoff["writer"],
            }
            return token

    def ui_session(self, token):
        if not token:
            return None
        now = _now()
        with self.ui_lock:
            self._prune_ui_auth(now)
            match = next((candidate for candidate in self.ui_sessions
                          if hmac.compare_digest(candidate, token)), None)
            if match is None:
                return None
            session = self.ui_sessions[match]
            session["expires"] = now + 12 * 3600
            return {"expires": session["expires"], "writer": session["writer"]}

    def drop_ui_session(self, token):
        with self.ui_lock:
            match = next((candidate for candidate in self.ui_sessions
                          if token and hmac.compare_digest(candidate, token)), None)
            if match is not None:
                self.ui_sessions.pop(match, None)

    def _prune_ui_auth(self, now):
        self.ui_handoffs = {
            key: value for key, value in self.ui_handoffs.items()
            if value["expires"] >= now
        }
        self.ui_sessions = {
            key: value for key, value in self.ui_sessions.items()
            if value["expires"] >= now
        }


class _BusHTTPHandler(http.server.BaseHTTPRequestHandler):
    server_version = "agent-bus/" + VERSION

    def log_message(self, fmt, *args):
        if self.server.verbose:
            super().log_message(fmt, *args)

    def _bytes(self, status, data, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _json(self, status, obj, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._bytes(status, data, "application/json; charset=utf-8", headers)

    def _authorized(self):
        header = self.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
        if hmac.compare_digest(supplied, self.server.token):
            return True
        self._json(401, {"ok": False, "error": "unauthorized"})
        return False

    def _admin_authorized(self):
        header = self.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
        if self.server.admin_token and hmac.compare_digest(supplied, self.server.admin_token):
            return True
        self._json(401, {"ok": False, "error": "admin-unauthorized"})
        return False

    def _ui_token(self):
        return self.headers.get("X-AgentBus-UI", "").strip()

    def _ui_origins(self):
        port = self.server.server_address[1]
        scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
        suffix = "" if (scheme, port) in (("http", 80), ("https", 443)) else f":{port}"
        return {f"{scheme}://127.0.0.1{suffix}", f"{scheme}://localhost{suffix}"}

    def _ui_host_allowed(self):
        allowed = {urllib.parse.urlparse(origin).netloc.casefold()
                   for origin in self._ui_origins()}
        if self.headers.get("Host", "").strip().casefold() in allowed:
            return True
        self._json(421, {"ok": False, "error": "ui-host-forbidden"},
                   {"Cache-Control": "no-store"})
        return False

    def _ui_origin_allowed(self):
        if self.headers.get("Origin", "").strip().casefold() in {
                origin.casefold() for origin in self._ui_origins()}:
            return True
        self._json(403, {"ok": False, "error": "ui-origin-forbidden"},
                   {"Cache-Control": "no-store"})
        return False

    def _ui_session(self):
        session = self.server.ui_session(self._ui_token())
        if session is None:
            self._json(401, {"ok": False, "error": "ui-session-required",
                             "hint": "run `bus ui` again"})
        return session

    def _read_json(self, max_bytes=65536):
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
        if content_type != "application/json":
            raise TypeError("Content-Type must be application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("invalid content length") from exc
        if length <= 0 or length > max_bytes:
            raise ValueError("request body size is invalid")
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("request body is not valid UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("request body must be a JSON object")
        return value

    def _serve_ui(self, path):
        if path in ("/ui", "/ui/"):
            name = "index.html"
        else:
            name = path[len("/ui/"):]
        if name not in ("index.html", "app.js", "style.css"):
            self._json(404, {"ok": False, "error": "not-found"})
            return
        file_path = os.path.join(os.path.dirname(__file__), "ui", name)
        try:
            with open(file_path, "rb") as stream:
                data = stream.read()
        except OSError:
            self._json(503, {"ok": False, "error": "ui-assets-unavailable"})
            return
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type += "; charset=utf-8"
        self._bytes(200, data, content_type, {
            "Cache-Control": "no-cache",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'"
            ),
            "Referrer-Policy": "no-referrer",
        })

    def _ui_query(self, path, query):
        session = self._ui_session()
        if session is None:
            return
        from .query import query_bootstrap, query_context, query_messages
        params = {key: values[-1] for key, values in urllib.parse.parse_qs(
            query, keep_blank_values=True).items()}
        conn = connect(self.server.db_path)
        try:
            if path == "/v1/ui/bootstrap":
                result = query_bootstrap(conn, self.server.presence_snapshot())
                result.update({"version": VERSION, "schema": SCHEMA_VERSION,
                               "protocol": PROTOCOL_VERSION})
                writer = session.get("writer")
                result["writer"] = ({"contact": f"u{writer['contact_id']}",
                                     "name": writer["name"]} if writer else None)
                result["can_post"] = writer is not None
                if writer:
                    from .inbox import outgoing_items
                    result["outgoing"] = outgoing_items(conn, writer["contact_id"])
            elif path == "/v1/ui/messages":
                result = query_messages(conn, params)
            elif path == "/v1/ui/context":
                result = query_context(conn, params)
            else:
                self._json(404, {"ok": False, "error": "not-found"})
                return
            conn.commit()
            self._json(200, result, {"Cache-Control": "no-store"})
        except ValueError as exc:
            conn.rollback()
            self._json(400, {"ok": False, "error": "bad-query", "detail": str(exc)})
        except LookupError as exc:
            conn.rollback()
            self._json(404, {"ok": False, "error": "not-found", "detail": str(exc)})
        finally:
            conn.close()

    def _ui_post_room(self, session):
        writer = session.get("writer")
        if writer is None:
            self._json(403, {"ok": False, "error": "ui-read-only",
                             "hint": "open with `bus ui` (without --read-only)"})
            return
        try:
            payload = self._read_json(max_bytes=262144)
            room = str(payload.get("room") or "").strip()
            body = str(payload.get("body") or "")
            mentions = payload.get("mentions") or []
            if not room or not body.strip():
                raise ValueError("room and non-empty body are required")
            if not isinstance(mentions, list) or len(mentions) > 64 \
                    or any(not isinstance(value, str) for value in mentions):
                raise ValueError("mentions must be a list of at most 64 contact addresses")
            reply_to = payload.get("reply_to")
            if reply_to not in (None, ""):
                reply_to = int(reply_to)
                if reply_to <= 0:
                    raise ValueError("reply_to must be positive")
            args = types.SimpleNamespace(
                session=writer["credential"], room=room, body=body,
                attach=[], mention=mentions, ask=bool(payload.get("ask")),
                reply_to_post=reply_to, _db_path=self.server.db_path,
            )
        except TypeError as exc:
            self._json(415, {"ok": False, "error": "ui-json-required",
                             "detail": str(exc)})
            return
        except ValueError as exc:
            self._json(400, {"ok": False, "error": "bad-ui-post", "detail": str(exc)})
            return
        from .rooms import cmd_post
        conn = connect(self.server.db_path)
        try:
            result = cmd_post(conn, args)
            if not result.get("ok"):
                self._json(400, result)
                return
            presence = self.server.presence_snapshot()
            result["mention_delivery"] = [
                {"contact": contact,
                 "wait_observed": bool((presence.get(contact[1:]) or {}).get("wait_active")),
                 "effect": ("wait-may-return" if (presence.get(contact[1:]) or {}).get("wait_active")
                            else "persisted-for-later-recv")}
                for contact in result.get("mentions", [])
            ]
            result["activation_note"] = (
                "A structured mention is durable. An observed recv wait may return, "
                "but this never proves the agent is online or has acted."
            )
            self._json(200, result, {"Cache-Control": "no-store"})
        finally:
            conn.close()

    def _ui_mark_read(self, session):
        writer = session.get("writer")
        if writer is None:
            self._json(403, {"ok": False, "error": "ui-read-only"})
            return
        try:
            payload = self._read_json()
            room = str(payload.get("room") or "").strip()
            post = payload.get("up_to_post")
            if not room or isinstance(post, bool) or not isinstance(post, int) or post <= 0:
                raise ValueError("room and a positive integer up_to_post are required")
        except TypeError as exc:
            self._json(415, {"ok": False, "error": "ui-json-required", "detail": str(exc)})
            return
        except ValueError as exc:
            self._json(400, {"ok": False, "error": "bad-ui-read", "detail": str(exc)})
            return
        from .rooms import ui_mark_read
        conn = connect(self.server.db_path)
        try:
            result = ui_mark_read(conn, types.SimpleNamespace(
                session=writer["credential"], room=room, post=post))
            if result.get("ok"):
                status = 200
            elif result.get("error") in ("unknown-room", "post-not-in-room"):
                status = 400
            else:
                status = 403
            self._json(status, result, {"Cache-Control": "no-store"})
        finally:
            conn.close()

    def do_GET(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        if path == "/ui" or path.startswith("/ui/"):
            if not self._ui_host_allowed():
                return
            self._serve_ui(path)
            return
        if path.startswith("/v1/ui/"):
            if not self._ui_host_allowed():
                return
            self._ui_query(path, parsed_url.query)
            return
        if not self._authorized():
            return
        if path == "/v1/health":
            self._json(200, {"ok": True, "backend": "http-server",
                             "version": VERSION, "schema": SCHEMA_VERSION,
                             "protocol": PROTOCOL_VERSION,
                             "codex_wake_enabled": getattr(self.server, "codex_wake_enabled", False),
                             "time": _now()})
            return
        prefix = "/v1/blob/"
        if path.startswith(prefix):
            sha = path[len(prefix):].lower()
            if not re.fullmatch(r"[0-9a-f]{64}", sha):
                self._json(400, {"ok": False, "error": "bad-sha256"})
                return
            blob_dir = os.path.join(os.path.dirname(self.server.db_path), "blobs")
            candidate = None
            if os.path.isdir(blob_dir):
                for name in os.listdir(blob_dir):
                    if name.startswith(sha[:16] + "-"):
                        path2 = os.path.join(blob_dir, name)
                        if os.path.isfile(path2) and _hash_file(path2) == sha:
                            candidate = path2
                            break
            if not candidate:
                self._json(404, {"ok": False, "error": "blob-not-found"})
                return
            size = os.path.getsize(candidate)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            try:
                with open(candidate, "rb") as f:
                    shutil.copyfileobj(f, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        self._json(404, {"ok": False, "error": "not-found"})

    def _hook_peek(self):
        """Small authenticated query handled directly, without a command child."""
        from .db import connect_readonly
        from .hook_notify import peek
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("invalid hook request size")
            request = self._read_json()
            if not isinstance(request, dict) or request.get("client_protocol") != PROTOCOL_VERSION:
                raise ValueError("invalid hook protocol")
            conn = connect_readonly(self.server.db_path, timeout=0.1)
            try:
                deadline = time.monotonic() + 0.25
                conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                conn.execute("BEGIN")
                waiting = {int(contact) for contact, state in self.server.presence_snapshot().items()
                           if state.get("wait_active")}
                result = peek(conn, request, waiting=waiting)
            finally:
                conn.close()
            if result.get("bound"):
                try:
                    from .codex_wake import hook_reminder
                    reminder = hook_reminder(self.server, request)
                    if reminder:
                        if reminder.get("urgent_context"):
                            result["urgent_context"] = reminder["urgent_context"]
                        else:
                            result["reminder"] = reminder
                except Exception:
                    pass  # Scheduled reminder failure must not drop the immediate new-ID hint.
            self._json(200, result, {"Cache-Control": "no-store"})
        except Exception:
            # No echo of the credential, request payload, or database paths.
            self._json(200, {"ok": False, "protocol": PROTOCOL_VERSION}, {"Cache-Control": "no-store"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/v1/ui/") and not self._ui_host_allowed():
            return
        if path == "/v1/ui/handoff":
            if not self._admin_authorized():
                return
            try:
                request = self._read_json()
                if request.get("client_protocol") != PROTOCOL_VERSION:
                    self._json(409, {"ok": False, "error": "protocol-mismatch",
                                     "server_protocol": PROTOCOL_VERSION,
                                     "client_protocol": request.get("client_protocol")})
                    return
                code, mode = self.server.issue_ui_handoff(request.get("writer_credential"))
                self._json(200, {"ok": True, "code": code, "mode": mode,
                                 "expires_in": 60}, {"Cache-Control": "no-store"})
            except TypeError as exc:
                self._json(415, {"ok": False, "error": "ui-json-required",
                                 "detail": str(exc)})
            except ValueError as exc:
                self._json(400, {"ok": False, "error": "bad-ui-handoff",
                                 "detail": str(exc)})
            return
        if path == "/v1/ui/session":
            if not self._ui_origin_allowed():
                return
            try:
                request = self._read_json()
                token = self.server.exchange_ui_handoff(str(request.get("code") or ""))
                if not token:
                    self._json(401, {"ok": False, "error": "invalid-ui-handoff"})
                    return
                self._json(200, {"ok": True, "ui_token": token, "expires_in": 43200},
                           {"Cache-Control": "no-store"})
            except TypeError as exc:
                self._json(415, {"ok": False, "error": "ui-json-required",
                                 "detail": str(exc)})
            except ValueError as exc:
                self._json(400, {"ok": False, "error": "bad-ui-session",
                                 "detail": str(exc)})
            return
        if path == "/v1/ui/logout":
            if not self._ui_origin_allowed():
                return
            try:
                self._read_json()
            except TypeError as exc:
                self._json(415, {"ok": False, "error": "ui-json-required",
                                 "detail": str(exc)})
                return
            except ValueError as exc:
                self._json(400, {"ok": False, "error": "bad-ui-logout",
                                 "detail": str(exc)})
                return
            session = self._ui_session()
            if session is None:
                return
            self.server.drop_ui_session(self._ui_token())
            self._json(200, {"ok": True}, {"Cache-Control": "no-store"})
            return
        if path == "/v1/ui/post":
            if not self._ui_origin_allowed():
                return
            session = self._ui_session()
            if session is not None:
                self._ui_post_room(session)
            return
        if path == "/v1/ui/read":
            if not self._ui_origin_allowed():
                return
            session = self._ui_session()
            if session is not None:
                self._ui_mark_read(session)
            return
        if not self._authorized():
            return
        if path == "/v1/hooks/peek":
            self._hook_peek()
            return
        if path != "/v1/command":
            self._json(404, {"ok": False, "error": "not-found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > self.server.max_request_bytes:
            self._json(413, {"ok": False, "error": "request-too-large"})
            return
        try:
            request = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": "bad-json"})
            return
        if request.get("client_protocol") != PROTOCOL_VERSION:
            self._json(409, {"ok": False, "error": "protocol-mismatch",
                             "server_protocol": PROTOCOL_VERSION,
                             "client_protocol": request.get("client_protocol")})
            return
        command = request.get("command")
        argv = request.get("argv")
        if command not in REMOTE_COMMANDS or not isinstance(argv, list):
            self._json(403, {"ok": False, "error": "command-not-allowed"})
            return
        forbidden = ("--db", "--url", "--ca", "--token", "--token-file", "--text", "--verbose")
        if any(a == f or a.startswith(f + "=") for a in argv for f in forbidden):
            self._json(403, {"ok": False, "error": "server-option-forbidden"})
            return
        try:
            with contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()):
                from agent_bus.cli import build_parser as current_build_parser
                parsed = current_build_parser().parse_args([str(x) for x in argv])
        except (SystemExit, TypeError, ValueError):
            self._json(400, {"ok": False, "error": "invalid-command-argv"})
            return
        if parsed.cmd != command:
            self._json(403, {"ok": False, "error": "command-mismatch"})
            return
        uploads = request.get("uploads") or []
        try:
            if not isinstance(uploads, list):
                raise ValueError("uploads must be a list")
            attachment_indexes = _attachment_value_indices(argv) if command in ("send", "post") else []
            if command not in ("send", "post") and uploads:
                raise ValueError("uploads are allowed only for send/post --attach")
            seen_upload_indexes = set()
            for ordinal, upload in enumerate(uploads):
                if not isinstance(upload, dict):
                    raise ValueError("each upload must be an object")
                index = int(upload["index"])
                if index in seen_upload_indexes:
                    raise ValueError("duplicate upload index")
                seen_upload_indexes.add(index)
                if index not in attachment_indexes:
                    raise ValueError("upload index is not a --attach value")
                if argv[index] != f"__agent_bus_upload_{ordinal}__":
                    raise ValueError("upload placeholder does not match its envelope")
            if seen_upload_indexes != set(attachment_indexes):
                raise ValueError("every remote --attach must have exactly one upload")
        except (KeyError, TypeError, ValueError) as e:
            self._json(400, {"ok": False, "error": "invalid-remote-attachments",
                             "detail": str(e)})
            return
        if command == "recv" and parsed.wait:
            argv = _replace_option(
                argv, "--timeout",
                min(max(0.0, parsed.timeout), self.server.recv_slice))
        try:
            with tempfile.TemporaryDirectory(prefix="agent-bus-upload-") as tmp:
                for upload in uploads:
                    index = int(upload["index"])
                    if index < 0 or index >= len(argv):
                        raise ValueError("bad upload argv index")
                    name = _safe_filename(upload.get("name"))
                    data = base64.b64decode(upload["data"], validate=True)
                    upload_dir = os.path.join(tmp, str(index))
                    os.makedirs(upload_dir, exist_ok=True)
                    path = os.path.join(upload_dir, name)
                    with open(path, "wb") as f:
                        f.write(data)
                    argv[index] = path
                env = os.environ.copy()
                for key in ("BUS_URL", "BUS_TOKEN", "BUS_TOKEN_FILE", "BUS_CA"):
                    env.pop(key, None)
                env["BUS_SERVER_INTERNAL"] = "1"
                env["BUS_REMOTE_EXECUTION"] = "1"
                env["BUS_DB"] = self.server.db_path
                env["PYTHONUTF8"] = "1"
                wait_contact = None
                if command == "recv" and parsed.wait:
                    wait_contact = self.server.begin_wait(getattr(parsed, "session", None))
                env["BUS_PRESENCE_SNAPSHOT"] = json.dumps(
                    self.server.presence_snapshot(), ensure_ascii=False)
                try:
                    proc = subprocess.run(
                        [sys.executable, "-m", "agent_bus.cli", *[str(x) for x in argv]],
                        input=request.get("stdin") or "", capture_output=True, text=True,
                        encoding="utf-8", env=env, timeout=self.server.command_timeout)
                finally:
                    self.server.end_wait(wait_contact)
            if command in ("send", "post") and proc.returncode == 0 and getattr(parsed, "urgent", False):
                worker = getattr(self.server, "wake_worker", None)
                if worker:
                    worker.trigger_event.set()  # Dispatch in worker, never block the sender on queue.
            self._json(200, {"code": proc.returncode, "stdout": proc.stdout,
                             "stderr": proc.stderr})
        except subprocess.TimeoutExpired:
            self._json(200, {"code": 124, "stdout": "",
                             "stderr": "agent-bus server command timed out\n"})
        except (KeyError, ValueError, TypeError, OSError) as e:
            self._json(400, {"ok": False, "error": "bad-command-request",
                             "detail": str(e)})


def cmd_serve(args):
    if args.insecure and args.listen not in ("127.0.0.1", "::1", "localhost"):
        _out({"ok": False, "error": "insecure-nonloopback-forbidden",
              "detail": "--insecure is allowed only on a loopback listener"})
        return 2
    token = "" if args.insecure else _token_from_env_or_file(
        args.token_file, prefer_path=True)
    if not token:
        _out({"ok": False, "error": "network-token-required",
              "hint": "use --token-file, BUS_TOKEN_FILE, or BUS_TOKEN"})
        if not args.insecure:
            return 2
    if token and len(token) < 24:
        _out({"ok": False, "error": "weak-network-token",
              "detail": "use at least 24 random characters"})
        return 2
    admin_token = None
    admin_path = (args.admin_token_file or os.environ.get("BUS_ADMIN_TOKEN_FILE")
                  or os.path.join(os.path.expanduser("~"), ".agent-bus", "admin-token"))
    if os.path.isfile(os.path.abspath(os.path.expanduser(admin_path))):
        try:
            admin_token = _admin_token_from_file(admin_path)
        except OSError as exc:
            _out({"ok": False, "error": "admin-token-unavailable", "detail": str(exc)})
            return 2
        if len(admin_token) < 24:
            _out({"ok": False, "error": "weak-admin-token",
                  "detail": "use at least 24 random characters"})
            return 2
        if token and hmac.compare_digest(admin_token, token):
            _out({"ok": False, "error": "admin-token-must-differ",
                  "detail": "the owner UI token must not equal the network bearer token"})
            return 2
    elif args.admin_token_file:
        _out({"ok": False, "error": "admin-token-unavailable",
              "detail": f"admin token file does not exist: {admin_path}"})
        return 2
    db_path = resolve_db(args.db)
    probe = connect(db_path)
    probe.close()
    server = _BusHTTPServer((args.listen, args.port), _BusHTTPHandler)
    server.token = token or ""
    server.admin_token = admin_token
    server.db_path = os.path.abspath(db_path)
    server.command_timeout = args.command_timeout
    server.recv_slice = max(0.1, min(
        args.recv_slice, max(0.1, args.command_timeout - 1.0)))
    server.max_request_bytes = int(args.max_request_mb * 1024 * 1024)
    server.verbose = args.verbose
    server.presence_lock = threading.Lock()
    server.wait_counts = {}
    server.wait_contacts = {}
    server.last_wait_ended = {}
    server.ui_lock = threading.Lock()
    server.ui_handoffs = {}
    server.ui_sessions = {}
    server.codex_wake_enabled = (not getattr(args, "no_codex_wake", False)
        and os.environ.get("BUS_CODEX_WAKE", "1").casefold() not in ("0", "false", "no", "off"))
    scheme = "http"
    if args.tls_cert or args.tls_key:
        if not (args.tls_cert and args.tls_key):
            _out({"ok": False, "error": "tls-pair-required"})
            server.server_close()
            return 2
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(args.tls_cert, args.tls_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    _out({"ok": True, "serving": f"{scheme}://{args.listen}:{args.port}",
          "db": server.db_path, "auth": "disabled" if args.insecure else "token",
          "owner_ui": bool(admin_token),
          "recv_slice_s": server.recv_slice,
          "codex_wake_enabled": server.codex_wake_enabled,
          "note": "Docker uses host.docker.internal; remote hosts should use a VPN or TLS"})
    from .codex_wake import WakeWorker
    wake_worker = WakeWorker(server)
    server.wake_worker = wake_worker
    if server.codex_wake_enabled:
        wake_worker.start()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        wake_worker.stop()
        server.server_close()
    return 0


def cmd_doctor(args):
    import importlib.util
    plugin_toml = importlib.util.find_spec('tomlkit') is not None
    client = {"os": platform.system(), "python": platform.python_version(),
              "version": VERSION,
              "executable": shutil.which("bus") or os.path.abspath(sys.argv[0]),
              "config": args.client_config_path,
              "codex_plugin_setup": {"tomlkit_available": plugin_toml,
                  "hint": None if plugin_toml else
                  "Codex plugin install/uninstall requires tomlkit: python -m pip install tomlkit; ordinary bus commands remain usable"}}
    if args.url:
        token = _token_from_env_or_file(args.client_token_file)
        if not token:
            _out({"ok": False, "error": "network-token-required", "client": client})
            return 2
        try:
            with _http_call(args.url, "/v1/health", token, ca=args.ca,
                            timeout=10) as response:
                server = json.loads(response.read().decode("utf-8"))
            if server.get("protocol") != PROTOCOL_VERSION:
                _out({"ok": False, "error": "protocol-mismatch",
                      "client_protocol": PROTOCOL_VERSION,
                      "server_protocol": server.get("protocol"),
                      "url": args.url, "client": client, "server": server})
                return 2
            _out({"ok": True, "backend": "http", "url": args.url,
                  "client": client, "server": server})
            return 0
        except urllib.error.HTTPError as e:
            _out({"ok": False, "error": "doctor-http-error", "status": e.code,
                  "url": args.url, "client": client})
            return 2
        except (urllib.error.URLError, OSError, ValueError) as e:
            _out({"ok": False, "error": "network-unavailable", "detail": str(e),
                  "url": args.url, "client": client})
            return 2
    db_path = resolve_db(args.db)
    conn = connect(db_path)
    identities = conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
    conn.close()
    _out({"ok": True, "backend": "daemon-internal-sqlite",
          "db": os.path.abspath(db_path),
          "client": client, "contacts": identities})
    return 0


def cmd_ui(args):
    try:
        admin_token = _admin_token_from_file(args.admin_token_file)
    except OSError as exc:
        _out({"ok": False, "error": "admin-token-unavailable", "detail": str(exc),
              "hint": "run on the daemon owner host or pass --admin-token-file"})
        return 2
    if len(admin_token) < 24:
        _out({"ok": False, "error": "weak-admin-token"})
        return 2
    payload = {"client_protocol": PROTOCOL_VERSION}
    if getattr(args, "ui_write_requested", False):
        if not args.session:
            _out({"ok": False, "error": "human-credential-unavailable",
                  "hint": "check that the local human credential path is writable"})
            return 2
        payload["writer_credential"] = args.session
    try:
        with _http_call(
            args.url, "/v1/ui/handoff", admin_token,
            data=json.dumps(payload).encode("utf-8"), ca=args.ca, timeout=10,
        ) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8"))
        except Exception:
            detail = {"ok": False, "error": "ui-http-error", "status": exc.code}
        _out(detail)
        return 2
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        _out({"ok": False, "error": "ui-unavailable", "detail": str(exc)})
        return 2
    # The fragment never reaches HTTP access logs; app.js exchanges it once and
    # immediately removes it from browser history.
    target = args.url.rstrip("/") + "/ui/#code=" + urllib.parse.quote(result["code"])
    opened = False if args.no_open else bool(webbrowser.open(target))
    _out({"ok": True, "ui": (args.url.rstrip("/") + "/ui/" if opened else target),
          "opened": opened,
          "mode": result.get("mode", "read-only"),
          "note": ("open the one-time URL shown in ui"
                   if not opened else "one-time browser authorization issued")})
    return 0


def cmd_client_config(args):
    parsed = urllib.parse.urlparse(args.url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        _out({"ok": False, "error": "bad-daemon-url",
              "detail": "--url must be an absolute http:// or https:// URL"})
        return 2
    path = _client_config_path()
    token_file = os.path.abspath(os.path.expanduser(args.token_file))
    obj = {"url": args.url.rstrip("/"), "token_file": token_file}
    if args.ca:
        obj["ca"] = os.path.abspath(os.path.expanduser(args.ca))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)
    if os.name != "nt":
        os.chmod(path, 0o600)
    _out({"ok": True, "config": path, "url": obj["url"],
          "token_file": token_file, "token_file_exists": os.path.isfile(token_file),
          "ca": obj.get("ca"),
          "note": "token contents are not stored in client.json"})
    return 0
