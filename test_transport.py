"""Transport fault-injection tests; no production daemon or database access."""
import contextlib
import errno
import io
import json
import ssl
import types
import unittest
import urllib.error
from unittest.mock import Mock, patch

from agent_bus import transport as bus


class Clock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay


class RemoteWaitTests(unittest.TestCase):
    def run_command(self, events, command="recv", wait=True, timeout=30, text=False,
                    session="synthetic-test-session"):
        self.clock = Clock()
        self.calls = []
        events = {key: list(value) for key, value in events.items()}
        args = types.SimpleNamespace(
            cmd=command, wait=wait, timeout=timeout, db=None,
            url="http://test.invalid", ca=None, client_token_file=None,
            session=session, client_harness="codex",
            client_cwd_label="test", sender=None, text=text)
        argv = [command]
        if command == "recv":
            argv += ["--all", "--timeout", str(timeout)]
            if wait:
                argv.append("--wait")
            if text:
                argv.append("--text")
        message = {"id": 42, "delivery": {
            "attempt": 2, "ack_required": True, "state": "leased"}}

        def http(url, path, token, data=None, ca=None, timeout=30):
            payload = json.loads(data) if data is not None else None
            stage = payload["command"] if payload else "health"
            self.calls.append((stage, timeout, payload, self.clock.now))
            sequence = events.get(stage, [])
            event = sequence.pop(0) if sequence else None
            if callable(event):
                event = event(timeout)
            if isinstance(event, Exception):
                raise event
            if event is None:
                if stage == "health":
                    event = {"protocol": bus.PROTOCOL_VERSION}
                else:
                    body = ({"ok": True, "messages": [message]} if stage == "recv"
                            else {"ok": True, "acked_at": 123})
                    event = {"code": 0, "stdout": json.dumps(body), "stderr": ""}
            return io.BytesIO(event if isinstance(event, bytes)
                              else json.dumps(event).encode())

        output = io.StringIO()
        with patch.object(bus, "_token_from_env_or_file", return_value="test-token"), \
                patch.object(bus, "_http_call", side_effect=http), \
                patch.object(bus, "_download_remote_attachments") as download, \
                patch.object(bus.time, "monotonic", side_effect=lambda: self.clock.now), \
                patch.object(bus.time, "sleep", side_effect=self.clock.sleep), \
                patch.dict(bus.os.environ, {"BUS_REMOTE_RECV_SLICE": "5"}), \
                contextlib.redirect_stdout(output):
            if events.get("download"):
                download.side_effect = events["download"][0]
            code = bus._remote_command(args, argv)
        self.raw_output = output.getvalue()
        self.output = self.raw_output if text else json.loads(self.raw_output)
        return code

    def test_leading_hyphen_session_survives_command_and_delivery_ack(self):
        from agent_bus.cli import build_parser
        credential = "-synthetic-human-credential"
        self.assertEqual(self.run_command({}, session=credential), 0)
        for stage, _, payload, _ in self.calls:
            if payload:
                self.assertEqual(build_parser().parse_args(payload["argv"]).session, credential)
        self.assertEqual([call[0] for call in self.calls], ["health", "recv", "ack"])

    def test_session_replacement_accepts_hyphen_and_deduplicates(self):
        from agent_bus.cli import build_parser
        for argv in (["whoami", "--human"],
                     ["whoami", "--session", "old", "--session=older"],
                     ["whoami", "--session=-old"]):
            with self.subTest(argv=argv):
                result = bus._replace_option(argv, "--session", "-synthetic-human-credential")
                self.assertEqual(sum(item.startswith("--session=") for item in result), 1)
                self.assertEqual(build_parser().parse_args(result).session,
                                 "-synthetic-human-credential")

    def test_leading_hyphen_session_survives_room_read_confirmation(self):
        from agent_bus.cli import build_parser
        response = {"code": 0, "stdout": json.dumps({"ok": True, "room": "r1",
                                                   "advance_to": 7, "posts": []})}
        self.assertEqual(self.run_command({"read": [response]}, command="read",
                                         session="-synthetic-human-credential"), 0)
        mark = next(call[2] for call in self.calls if call[0] == "mark-read")
        self.assertEqual(build_parser().parse_args(mark["argv"]).session,
                         "-synthetic-human-credential")

    def test_text_renders_after_ack_without_forwarding_format_flag(self):
        self.assertEqual(self.run_command({}, text=True), 0)
        self.assertEqual([c[0] for c in self.calls], ["health", "recv", "ack"])
        self.assertNotIn("--text", self.calls[1][2]["argv"])
        self.assertIn("Inbox #42", self.output)
        self.assertNotIn("NOT ACKed", self.output)

    def test_text_and_json_have_identical_requests_and_final_receive_model(self):
        from agent_bus.presentation import format_recv
        self.assertEqual(self.run_command({}), 0)
        json_result = self.output
        json_requests = [call[2] for call in self.calls]
        self.assertEqual(self.run_command({}, text=True), 0)
        self.assertEqual([call[2] for call in self.calls], json_requests)
        self.assertEqual(self.output, format_recv(json_result))

    def test_text_download_failure_keeps_body_error_and_no_ack(self):
        self.assertEqual(self.run_command({"download": [TimeoutError("download timeout")]}, text=True), 2)
        self.assertIn("Error (exit 2)", self.output)
        self.assertIn("download timeout", self.output)
        self.assertIn("NOT ACKed", self.output)
        self.assertNotIn("No new messages", self.output)
        self.assertEqual([c[0] for c in self.calls], ["health", "recv"])

    def test_text_errors_keep_exit_codes_and_details(self):
        for stage in ("health", "recv", "ack"):
            with self.subTest(stage=stage):
                self.assertEqual(self.run_command({stage: [PermissionError("denied")]}, text=True), 2)
                self.assertIn("Error (exit 2)", self.output)
                self.assertIn("denied", self.output)
                self.assertNotIn("No new messages", self.output)

    def test_text_reports_full_wait_not_empty_transport_slice(self):
        def empty_slice(limit):
            self.clock.now += 5
            return {"code": 0, "stdout": '{"ok":true,"messages":[]}'}
        self.assertEqual(self.run_command({"recv": [empty_slice] * 2}, timeout=10, text=True), 0)
        self.assertEqual(self.output, "No new messages (wait 10s timed out)\n")
        self.assertEqual(sum(c[0] == "recv" for c in self.calls), 2)

    def test_text_ack_rejection_keeps_warning_and_lease(self):
        rejection = {"code": 2, "stdout": '{"ok":false,"error":"stale-attempt"}'}
        self.assertEqual(self.run_command({"ack": [rejection]}, text=True), 2)
        self.assertIn("stale-attempt", self.output)
        self.assertIn("message bytes arrived but ACK failed", self.output)
        self.assertIn("NOT ACKed", self.output)

    def test_wait_retries_refused_reset_and_timeout_then_acks_once(self):
        for error in (ConnectionRefusedError(10061, "refused"),
                      ConnectionResetError(10054, "reset"), TimeoutError("timeout"),
                      urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))):
            with self.subTest(error=error):
                self.assertEqual(self.run_command({"recv": [error]}), 0)
                self.assertEqual([c[0] for c in self.calls], ["health", "recv", "recv", "ack"])
                self.assertEqual(self.clock.sleeps, [0.5])
                self.assertEqual(self.output["messages"][0]["id"], 42)
                self.assertEqual(self.output["messages"][0]["delivery"]["attempt"], 2)
                self.assertEqual(self.output["messages"][0]["delivery"]["state"], "acked")
                self.assertEqual(self.calls[-1][2]["argv"][:4], ["ack", "42", "--attempt", "2"])

    def test_preflight_transient_failure_retries_only_for_wait(self):
        self.assertEqual(self.run_command({"health": [TimeoutError()]}), 0)
        self.assertEqual([c[0] for c in self.calls], ["health", "health", "recv", "ack"])

    def test_preflight_retries_are_also_finite(self):
        self.assertEqual(self.run_command({"health": [TimeoutError()] * 10}), 2)
        self.assertEqual([c[0] for c in self.calls], ["health"] * 4)
        self.assertEqual(self.clock.sleeps, [0.5, 1.0, 2.0])
        self.assertEqual(self.output["error"], "protocol-preflight-failed")

    def test_scheduler_delay_during_backoff_cannot_start_a_late_attempt(self):
        clock = Clock()
        call = Mock(side_effect=TimeoutError())
        def delayed_sleep(delay):
            clock.now += delay + 10  # e.g. host suspension during sleep
        with patch.object(bus.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(bus.time, "sleep", side_effect=delayed_sleep):
            with self.assertRaises(TimeoutError):
                bus._recv_wait_call(call, 101)
        call.assert_called_once_with(1)

    def test_retries_are_finite_and_exponential(self):
        self.assertEqual(self.run_command({"recv": [ConnectionRefusedError()] * 10}), 2)
        self.assertEqual(self.clock.sleeps, [0.5, 1.0, 2.0])
        self.assertEqual(sum(c[0] == "recv" for c in self.calls), 4)
        self.assertEqual(self.output["error"], "network-unavailable")

    def test_retry_does_not_start_if_backoff_would_exhaust_deadline(self):
        self.assertEqual(self.run_command({"recv": [TimeoutError()] * 10}, timeout=0.4), 2)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(sum(c[0] == "recv" for c in self.calls), 1)
        self.assertTrue(all(c[1] <= 0.4 + bus.RECV_RESPONSE_GRACE + 1e-9 for c in self.calls))

    def test_preflight_and_retries_share_original_deadline(self):
        def slow_health(limit):
            self.clock.now += 1.0
            return TimeoutError()
        self.assertEqual(self.run_command({"health": [slow_health], "recv": [TimeoutError()] * 10}, timeout=2), 2)
        self.assertEqual(self.clock.sleeps, [0.5])
        self.assertLessEqual(self.clock.now, 102)
        recv = next(c for c in self.calls if c[0] == "recv")
        self.assertEqual(recv[1], 0.5 + bus.RECV_RESPONSE_GRACE)
        forwarded = recv[2]["argv"]
        self.assertEqual(float(forwarded[forwarded.index("--timeout") + 1]), 0.5)

    def test_successful_empty_slices_still_continue(self):
        def empty_slice(limit):
            self.clock.now += 5
            return {"code": 0, "stdout": '{"ok":true,"messages":[]}'}
        self.assertEqual(self.run_command({"recv": [empty_slice, TimeoutError()]}), 0)
        self.assertEqual(sum(c[0] == "recv" for c in self.calls), 3)

    def test_normal_full_timeout_is_not_a_network_error(self):
        def empty_slice(limit):
            # Server finishes its wait, then spends some of the HTTP-only grace.
            self.assertEqual(limit, 1 + bus.RECV_RESPONSE_GRACE)
            self.clock.now += 1.2
            return {"code": 0, "stdout": '{"ok":true,"messages":[]}'}
        self.assertEqual(self.run_command({"recv": [empty_slice]}, timeout=1), 0)
        self.assertEqual(self.output["messages"], [])
        self.assertEqual(self.clock.sleeps, [])

    def test_no_retry_after_socket_timeout_uses_up_grace(self):
        def stalled_socket(limit):
            self.clock.now += limit
            return TimeoutError()
        self.assertEqual(self.run_command({"recv": [stalled_socket]}, timeout=1), 2)
        self.assertEqual([c[0] for c in self.calls], ["health", "recv"])
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.clock.now, 101 + bus.RECV_RESPONSE_GRACE)

    def test_zero_timeout_remains_one_nonblocking_receive_without_retry(self):
        self.assertEqual(self.run_command({}, timeout=0), 0)
        self.assertEqual([c[0] for c in self.calls], ["health", "recv", "ack"])
        self.assertEqual(self.run_command({"recv": [TimeoutError()]}, timeout=0), 2)
        self.assertEqual(self.clock.sleeps, [])

    def test_send_post_and_nonwaiting_recv_do_not_retry(self):
        for command, wait in (("send", False), ("post", False), ("recv", False)):
            for stage in ("health", command):
                with self.subTest(command=command, stage=stage):
                    self.assertEqual(self.run_command({stage: [TimeoutError()]}, command=command, wait=wait), 2)
                    self.assertEqual(sum(c[0] == stage for c in self.calls), 1)
                    self.assertEqual(self.clock.sleeps, [])

    def test_http_auth_protocol_tls_and_other_os_errors_are_not_retried(self):
        for stage in ("health", "recv"):
            for error in (urllib.error.HTTPError("http://test.invalid", 401, "denied", {}, None),
                          urllib.error.HTTPError("http://test.invalid", 409, "protocol", {}, None),
                          ssl.SSLError("TLS failed"), PermissionError("denied"),
                          urllib.error.URLError("unknown failure")):
                with self.subTest(stage=stage, error=error):
                    self.assertEqual(self.run_command({stage: [error]}), 2)
                    self.assertEqual(self.clock.sleeps, [])
                    self.assertEqual(sum(c[0] == stage for c in self.calls), 1)

    def test_health_protocol_mismatch_does_not_retry(self):
        self.assertEqual(self.run_command({"health": [{"protocol": -1}]}), 2)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.output["error"], "protocol-mismatch")

    def test_released_binding_does_not_retry(self):
        self.assertEqual(self.run_command({"recv": [{"code": 2, "stdout": '{"ok":false,"error":"binding-released"}'}]}), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.clock.sleeps, [])

    def test_malformed_envelope_does_not_retry(self):
        self.assertEqual(self.run_command({"recv": [b"not-json"]}), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.clock.sleeps, [])

    def test_ack_connection_failure_does_not_restart_recv_or_retry_ack(self):
        self.assertEqual(self.run_command({"ack": [TimeoutError()]}), 2)
        self.assertEqual([c[0] for c in self.calls], ["health", "recv", "ack"])
        self.assertEqual(self.clock.sleeps, [])

    def test_download_failure_never_acks_or_retries_recv(self):
        self.assertEqual(self.run_command({"download": [TimeoutError()]}), 2)
        self.assertEqual([c[0] for c in self.calls], ["health", "recv"])
        self.assertIn("delivery_error", self.output)
        self.assertTrue(self.output["messages"][0]["delivery"]["ack_required"])
        self.assertEqual(self.clock.sleeps, [])


class ServerFailureTests(unittest.TestCase):
    def test_listener_queue_is_64(self):
        with bus._BusHTTPServer(("127.0.0.1", 0), bus._BusHTTPHandler,
                                bind_and_activate=False) as server:
            server.socket = Mock(wraps=server.socket)
            server.server_bind()
            server.server_activate()
            server.socket.listen.assert_called_once_with(64)

    def test_post_disconnected_headers_or_body_do_not_send_second_response(self):
        for failure in ("headers", "body", "broken-pipe"):
            with self.subTest(failure=failure):
                handler = bus._BusHTTPHandler.__new__(bus._BusHTTPHandler)
                handler.path = "/v1/command"
                body = json.dumps({"client_protocol": bus.PROTOCOL_VERSION,
                                   "command": "recv", "argv": ["recv"]}).encode()
                handler.headers = {"Content-Length": str(len(body))}
                handler.rfile = io.BytesIO(body)
                handler._authorized = Mock(return_value=True)
                handler.send_response = Mock()
                handler.send_header = Mock()
                handler.end_headers = Mock()
                handler.wfile = Mock()
                broken = handler.wfile.write if failure == "body" else handler.end_headers
                broken.side_effect = (BrokenPipeError("peer left") if failure == "broken-pipe"
                                      else ConnectionResetError(10054, "peer left"))
                handler.server = types.SimpleNamespace(
                    max_request_bytes=65536, db_path="unused-test-path",
                    presence_snapshot=lambda: {}, end_wait=Mock(), command_timeout=5)
                proc = types.SimpleNamespace(returncode=0, stdout="{}", stderr="")
                with patch.object(bus.subprocess, "run", return_value=proc):
                    handler.do_POST()
                handler.send_response.assert_called_once_with(200)
                broken.assert_called_once()

    def test_unhandled_server_error_has_timestamp(self):
        server = bus._BusHTTPServer.__new__(bus._BusHTTPServer)
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            try:
                raise ConnectionResetError("synthetic disconnect")
            except ConnectionResetError:
                server.handle_error(None, ("127.0.0.1", 1234))
        self.assertRegex(output.getvalue(), r"\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00\]")
        self.assertIn("ConnectionResetError", output.getvalue())


if __name__ == "__main__":
    unittest.main()
