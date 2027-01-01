from __future__ import annotations

from contextlib import contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first import Engine, ToolCatalog, ToolError, ToolSpec
from tool_first.builtins import _GuardedRedirectHandler, read_page_http, require_url
from tool_first.validators import validate_page


REDIRECT_CODES = (301, 302, 303, 307, 308)


@contextmanager
def redirect_server():
    routes, hits = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path in routes:
                status, location = routes[self.path]
                self.send_response(status)
                self.send_header("Location", location)
                self.end_headers()
                return
            body = b"Verified local redirect result. " * 12
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *arguments):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        with patch("urllib.request.getproxies", return_value={}):
            yield f"http://127.0.0.1:{server.server_port}", routes, hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def execute_http(arguments):
    catalog = ToolCatalog()
    catalog.register(ToolSpec("page.http", ("page_read",), handler=read_page_http))
    return Engine(catalog).execute("page_read", arguments, validate_page, "page-redirect-fixture-v1")


def redirect_fixture(location=None, header="Location", guard=None):
    guard = guard if guard is not None else Mock(return_value=True)
    handler = _GuardedRedirectHandler(guard)
    handler.parent = Mock()
    handler.parent.open.side_effect = lambda request, timeout: request.full_url
    request = Request("http://example.invalid/start")
    request.timeout = 1
    headers = Message()
    if location is not None:
        headers[header] = location
    return handler, request, headers, guard


class RedirectFlowTests(unittest.TestCase):
    def test_every_redirect_status_checks_raw_location_before_guard(self):
        locations = ("/a\\b", "/a b", "/a\tb", "/caf\xe9", "/a\x00b",
                     "http://[", "http://example.invalid:0/", "ftp://example.invalid/file")
        for status in REDIRECT_CODES:
            for location in locations:
                with self.subTest(status=status, location=location):
                    handler, request, headers, guard = redirect_fixture(location)
                    with self.assertRaises(ToolError) as caught:
                        handler.http_error_302(request, io.BytesIO(), status, "Found", headers)
                    self.assertEqual(caught.exception.tag, "permission")
                    guard.assert_not_called()
                    handler.parent.open.assert_not_called()

    def test_every_status_method_uses_raw_location_validation(self):
        for status in REDIRECT_CODES:
            with self.subTest(status=status):
                handler, request, headers, guard = redirect_fixture("/a\tb")
                with self.assertRaises(ToolError) as caught:
                    getattr(handler, f"http_error_{status}")(request, io.BytesIO(), status, "Found", headers)
                self.assertEqual(caught.exception.tag, "permission")
                guard.assert_not_called()
                handler.parent.open.assert_not_called()

    def test_relative_encoded_and_idna_locations_remain_supported(self):
        locations = (
            ("/done?x=1", "http://example.invalid/done?x=1", "example.invalid"),
            ("?x=1", "http://example.invalid/start?x=1", "example.invalid"),
            ("/%E8%B5%84%E6%96%99", "http://example.invalid/%E8%B5%84%E6%96%99", "example.invalid"),
            ("https://xn--fsqu00a.invalid/", "https://xn--fsqu00a.invalid/", "xn--fsqu00a.invalid"),
            ("//example.invalid/done", "http://example.invalid/done", "example.invalid"),
        )
        for location, expected, hostname in locations:
            with self.subTest(location=location):
                handler, request, headers, guard = redirect_fixture(location)
                result = handler.http_error_302(request, io.BytesIO(), 302, "Found", headers)
                self.assertEqual(result, expected)
                guard.assert_called_once_with(hostname)
                self.assertEqual(handler.parent.open.call_count, 1)

    def test_legacy_uri_header_uses_the_same_checks(self):
        handler, request, headers, guard = redirect_fixture("/a\tb", header="URI")
        with self.assertRaises(ToolError) as caught:
            handler.http_error_302(request, io.BytesIO(), 302, "Found", headers)
        self.assertEqual(caught.exception.tag, "permission")
        guard.assert_not_called()
        handler.parent.open.assert_not_called()

    def test_missing_location_retains_standard_handler_behavior(self):
        handler, request, headers, guard = redirect_fixture()
        self.assertIsNone(handler.http_error_302(request, io.BytesIO(), 302, "Found", headers))
        guard.assert_not_called()
        handler.parent.open.assert_not_called()

    def test_first_location_header_takes_precedence(self):
        handler, request, headers, guard = redirect_fixture("/done")
        headers["Location"] = "/a\tb"
        headers["URI"] = "/a\\b"
        result = handler.http_error_302(request, io.BytesIO(), 302, "Found", headers)
        self.assertEqual(result, "http://example.invalid/done")
        guard.assert_called_once_with("example.invalid")

    def test_valid_location_takes_precedence_over_invalid_uri(self):
        handler, request, headers, guard = redirect_fixture("/done")
        headers["URI"] = "/a\tb"
        result = handler.http_error_302(request, io.BytesIO(), 302, "Found", headers)
        self.assertEqual(result, "http://example.invalid/done")
        guard.assert_called_once_with("example.invalid")

    def test_allow_private_rejects_raw_invalid_local_redirects(self):
        with redirect_server() as (origin, routes, hits):
            for location in ("/a\\b", "/a b", "/a\tb", "/caf\xe9", "/a\x00b", "http://["):
                with self.subTest(location=location):
                    routes["/start"] = (302, location)
                    hits.clear()
                    outcome = execute_http({"url": origin + "/start", "allow_private": True})
                    self.assertEqual((outcome.status, outcome.attempts), ("NEEDS_AUTHORIZATION", 1))
                    self.assertEqual(hits, ["/start"])

    def test_guarded_mode_rejects_raw_invalid_local_redirects(self):
        with redirect_server() as (origin, routes, hits):
            for location in ("/a\\b", "/a b", "/a\tb", "/caf\xe9", "/a\x00b", "http://["):
                with self.subTest(location=location):
                    routes["/start"] = (302, location)
                    hits.clear()
                    # Permit the loopback fixture while retaining the real redirect handler.
                    with patch("tool_first.builtins.host_is_public", return_value=True):
                        outcome = execute_http({"url": origin + "/start"})
                    self.assertEqual((outcome.status, outcome.attempts), ("NEEDS_AUTHORIZATION", 1))
                    self.assertEqual(hits, ["/start"])

    def test_real_redirect_statuses_validate_in_both_address_modes(self):
        with redirect_server() as (origin, routes, hits):
            for allow_private in (False, True):
                for status in REDIRECT_CODES:
                    with self.subTest(allow_private=allow_private, status=status):
                        routes["/start"] = (status, "/a\tb")
                        hits.clear()
                        with patch("tool_first.builtins.host_is_public", return_value=True):
                            outcome = execute_http({"url": origin + "/start", "allow_private": allow_private})
                        self.assertEqual((outcome.status, outcome.attempts), ("NEEDS_AUTHORIZATION", 1))
                        self.assertEqual(hits, ["/start"])

    def test_real_valid_redirects_still_work_in_both_address_modes(self):
        with redirect_server() as (origin, routes, hits):
            for allow_private in (False, True):
                for status in REDIRECT_CODES:
                    with self.subTest(allow_private=allow_private, status=status):
                        routes["/start"] = (status, "/done?word=%E5%B7%A5%E5%85%B7")
                        hits.clear()
                        with patch("tool_first.builtins.host_is_public", return_value=True):
                            outcome = execute_http({"url": origin + "/start", "allow_private": allow_private})
                        self.assertEqual((outcome.status, outcome.attempts), ("SUCCESS", 1))
                        self.assertEqual(hits, ["/start", "/done?word=%E5%B7%A5%E5%85%B7"])

    def test_every_hop_is_checked_in_both_address_modes(self):
        with redirect_server() as (origin, routes, hits):
            routes.update({"/start": (302, "/next"), "/next": (307, "/a\\b")})
            for allow_private in (False, True):
                with self.subTest(allow_private=allow_private):
                    hits.clear()
                    with patch("tool_first.builtins.host_is_public", return_value=True):
                        outcome = execute_http({"url": origin + "/start", "allow_private": allow_private})
                    self.assertEqual((outcome.status, outcome.attempts), ("NEEDS_AUTHORIZATION", 1))
                    self.assertEqual(hits, ["/start", "/next"])

    def test_allow_private_relaxes_address_guard_without_removing_redirect_handler(self):
        with redirect_server() as (origin, routes, hits):
            routes["/start"] = (302, "/done")
            with patch("tool_first.builtins.host_is_public", side_effect=AssertionError("Address guard must be relaxed")) as guard:
                outcome = execute_http({"url": origin + "/start", "allow_private": True})
            self.assertEqual(outcome.status, "SUCCESS")
            self.assertEqual(hits, ["/start", "/done"])
            guard.assert_not_called()

    def test_private_redirect_is_still_blocked_by_default(self):
        with redirect_server() as (origin, routes, hits):
            routes["/start"] = (302, "/done")
            with patch("tool_first.builtins.host_is_public", side_effect=[True, False]) as guard:
                outcome = execute_http({"url": origin + "/start"})
            self.assertEqual((outcome.status, outcome.attempts), ("NEEDS_AUTHORIZATION", 1))
            self.assertEqual(hits, ["/start"])
            self.assertEqual(guard.call_count, 2)

    def test_encoded_unicode_input_and_idna_hostname_pass_without_dns_when_authorized(self):
        for url in ("https://example.invalid/%E8%B5%84%E6%96%99?q=%E5%B7%A5%E5%85%B7", "https://xn--fsqu00a.invalid/"):
            with self.subTest(url=url):
                with patch("tool_first.builtins.host_is_public", side_effect=AssertionError("Unexpected DNS check")):
                    self.assertEqual(require_url({"url": url, "allow_private": True}), url)

    def test_cli_returns_structured_error_for_invalid_real_redirect(self):
        with redirect_server() as (origin, routes, hits), tempfile.TemporaryDirectory() as folder:
            routes["/start"] = (302, "/a\tb")
            folder = Path(folder)
            arguments = folder / "arguments.json"
            arguments.write_text(json.dumps({"url": origin + "/start", "allow_private": True}), encoding="utf-8")
            environment = dict(os.environ)
            environment["NO_PROXY"] = "127.0.0.1,localhost"
            completed = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(BASE / "scripts/agent_loop.py"), "run",
                 "--capability", "page_read", "--args", str(arguments), "--state-dir", str(folder / "state")],
                capture_output=True, text=True, encoding="utf-8", env=environment, timeout=15,
            )
            self.assertEqual(completed.returncode, 2)
            outcome = json.loads(completed.stdout)
            self.assertEqual((outcome["status"], outcome["attempts"]), ("NEEDS_AUTHORIZATION", 1))
            self.assertEqual(completed.stderr, "")
            self.assertEqual(hits, ["/start"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
