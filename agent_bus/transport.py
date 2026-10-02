#!/usr/bin/env python
"""Authenticated HTTP transport and client configuration for agent-bus."""
import base64
import contextlib
import hashlib
import hmac
import http.server
import io
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import PROTOCOL_VERSION, VERSION
from .db import SCHEMA_VERSION, connect, resolve_db

DEFAULT_DAEMON_URL = "http://127.0.0.1:7777"
DEFAULT_RECV_SLICE = 30.0
DEFAULT_DELIVERY_LEASE = 60.0
REMOTE_COMMANDS = {
    "whoami", "name", "contacts", "claim", "retire", "register", "ls",
    "send", "recv", "ack", "requeue", "inbox", "owed", "leave", "quit",
    "room", "rooms", "post", "read", "mark-read", "eject", "gc", "hook-context",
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


def _strip_transport_args(argv):
    """Remove client-only options before forwarding argv to the server."""
    result = []
    i = 0
    while i < len(argv):
        arg = argv[i]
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
    """Return argv with one canonical `flag value` pair."""
    result = []
    found = False
    skip = False
    for item in argv:
        if skip:
            skip = False
            continue
        if item == flag:
            if not found:
                result.extend([flag, str(value)])
                found = True
            skip = True
        elif item.startswith(flag + "="):
            if not found:
                result.extend([flag, str(value)])
                found = True
        else:
            result.append(item)
    if not found:
        result.extend([flag, str(value)])
    return result


def _remote_request(args, token, command, argv, stdin_text, uploads):
    payload = json.dumps({"command": command, "argv": argv,
                          "stdin": stdin_text, "uploads": uploads,
                          "client_protocol": PROTOCOL_VERSION}).encode("utf-8")
    with _http_call(args.url, "/v1/command", token, data=payload, ca=args.ca,
                    timeout=_remote_timeout(argv)) as response:
        return json.loads(response.read().decode("utf-8"))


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
                    "--session", _session_arg(args)]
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
    token = _token_from_env_or_file(args.client_token_file)
    if not token:
        _out({"ok": False, "error": "network-token-required",
              "hint": "set BUS_TOKEN or BUS_TOKEN_FILE; do not put tokens in chat"})
        return 2
    try:
        with _http_call(args.url, "/v1/health", token, ca=args.ca,
                        timeout=10) as response:
            health = json.loads(response.read().decode("utf-8"))
        if health.get("protocol") != PROTOCOL_VERSION:
            _out({"ok": False, "error": "protocol-mismatch",
                  "client_protocol": PROTOCOL_VERSION,
                  "server_protocol": health.get("protocol"),
                  "server_version": health.get("version"),
                  "hint": "upgrade/restart daemon and clients together before retrying"})
            return 2
    except (urllib.error.HTTPError, urllib.error.URLError, OSError,
            ValueError, json.JSONDecodeError) as e:
        _out({"ok": False, "error": "protocol-preflight-failed",
              "detail": str(e), "url": args.url})
        return 2
    if args.db:
        _out({"ok": False, "error": "remote-db-conflict",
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
        "rooms", "post", "read", "mark-read",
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
            _out({"ok": False, "error": "attachment-not-found", "path": path})
            return 2
        size = os.path.getsize(path)
        if size > max_bytes:
            _out({"ok": False, "error": "attachment-too-large", "path": path,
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
    sliced_recv = args.cmd == "recv" and args.wait
    deadline = time.monotonic() + max(0.0, args.timeout) if sliced_recv else None
    client_slice = max(0.1, float(os.environ.get(
        "BUS_REMOTE_RECV_SLICE", DEFAULT_RECV_SLICE)))
    try:
        while True:
            request_argv = argv
            if sliced_recv:
                remaining = max(0.0, deadline - time.monotonic())
                request_argv = _replace_option(
                    argv, "--timeout", min(client_slice, remaining))
            result = _remote_request(
                args, token, args.cmd, request_argv, stdin_text, uploads)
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
                                 str(parsed["advance_to"]), "--session", _session_arg(args)]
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
            if stdout:
                sys.stdout.write(stdout)
            if result.get("stderr"):
                sys.stderr.write(result["stderr"])
            return 2 if delivery_failed else int(result.get("code", 1))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8"))
        except Exception:
            detail = {"ok": False, "error": "http-error", "status": e.code}
        _out(detail)
        return 2
    except (urllib.error.URLError, OSError, ValueError) as e:
        _out({"ok": False, "error": "network-unavailable", "detail": str(e),
              "url": args.url})
        return 2


remote_command = _remote_command


class _BusHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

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


class _BusHTTPHandler(http.server.BaseHTTPRequestHandler):
    server_version = "agent-bus/" + VERSION

    def log_message(self, fmt, *args):
        if self.server.verbose:
            super().log_message(fmt, *args)

    def _json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authorized(self):
        header = self.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
        if hmac.compare_digest(supplied, self.server.token):
            return True
        self._json(401, {"ok": False, "error": "unauthorized"})
        return False

    def do_GET(self):
        if not self._authorized():
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1/health":
            self._json(200, {"ok": True, "backend": "http-server",
                             "version": VERSION, "schema": SCHEMA_VERSION,
                             "protocol": PROTOCOL_VERSION,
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

    def do_POST(self):
        if not self._authorized():
            return
        if urllib.parse.urlparse(self.path).path != "/v1/command":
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
        forbidden = ("--db", "--url", "--ca", "--token", "--token-file")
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
    db_path = resolve_db(args.db)
    probe = connect(db_path)
    probe.close()
    server = _BusHTTPServer((args.listen, args.port), _BusHTTPHandler)
    server.token = token or ""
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
          "recv_slice_s": server.recv_slice,
          "note": "Docker uses host.docker.internal; remote hosts should use a VPN or TLS"})
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_doctor(args):
    client = {"os": platform.system(), "python": platform.python_version(),
              "version": VERSION,
              "executable": shutil.which("bus") or os.path.abspath(sys.argv[0]),
              "config": args.client_config_path}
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
