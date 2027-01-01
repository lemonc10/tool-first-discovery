from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first import ToolError
from tool_first.builtins import _GuardedRedirectHandler, read_page_browser, require_url
from tool_first.cli import create_engine, run_capability


@contextmanager
def local_server():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b"<html><head><title>local secret</title></head><body><p>" + b"internal " * 20 + b"</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class UrlDifferentialTests(unittest.TestCase):
    def test_backslash_userinfo_is_rejected_before_dns(self):
        urls = (
            "http://127.0.0.1:9000\\@example.com/",
            "http://127.0.0.1:9000\\\\@example.com/",
            "http://localhost:9000\\@example.com/",
            "http://0x7f000001:9000\\@example.com/",
            "http://[::1]:9000\\@example.com/",
        )
        with patch("tool_first.builtins.socket.getaddrinfo") as resolve:
            for url in urls:
                with self.subTest(url=url), self.assertRaises(ToolError) as caught:
                    require_url({"url": url})
                self.assertEqual(caught.exception.tag, "invalid_argument")
            resolve.assert_not_called()

    def test_backslash_userinfo_cannot_reach_local_http_endpoint(self):
        with local_server() as (authority, hits), tempfile.TemporaryDirectory() as folder:
            url = f"http://{authority}\\@example.com/"
            result = run_capability(create_engine(state_dir=Path(folder) / "state"), "page_read", {"url": url})
            self.assertEqual((result["status"], result["tool_id"], result["attempts"]),
                             ("NEEDS_INPUT", "page.http", 1))
            self.assertEqual(hits, [])

    def test_browser_entry_rejects_backslash_url_before_launch(self):
        with self.assertRaises(ToolError) as caught:
            read_page_browser({"url": "http://127.0.0.1:9000\\@example.com/"})
        self.assertEqual(caught.exception.tag, "invalid_argument")

    def test_redirect_targets_with_disallowed_characters_are_permission_errors(self):
        handler = _GuardedRedirectHandler(lambda host: True)
        targets = ("http://127.0.0.1:9000\\@example.com/", "http://example.com\\@127.0.0.1:9000/",
                   "http://example.com:0/", "http://example.com/\u3000", "http://example.com/a\\b")
        for target in targets:
            with self.subTest(target=target), self.assertRaises(ToolError) as caught:
                handler.redirect_request(None, None, 302, "Found", {}, target)
            self.assertEqual(caught.exception.tag, "permission")

    def test_port_zero_and_non_ascii_urls_are_input_errors(self):
        bad = ("http://example.com:0/", "http://example.com/\u3000", "http://example.com/\u00a0",
               "http://exa\tmple.com/", "http://example.com/a b", "http://例え.jp/")
        with patch("tool_first.builtins.socket.getaddrinfo") as resolve:
            for url in bad:
                with self.subTest(url=url), self.assertRaises(ToolError) as caught:
                    require_url({"url": url})
                self.assertEqual(caught.exception.tag, "invalid_argument")
            resolve.assert_not_called()
        self.assertEqual(require_url({"url": "http://8.8.8.8:65535/"}), "http://8.8.8.8:65535/")
        self.assertEqual(require_url({"url": "http://8.8.8.8:1/"}), "http://8.8.8.8:1/")

    def test_userinfo_without_backslash_still_blocks_loopback(self):
        with self.assertRaises(ToolError) as caught:
            require_url({"url": "http://user:pass@127.0.0.1:9000/"})
        self.assertEqual(caught.exception.tag, "permission")

    def test_cli_backslash_url_returns_structured_input_error(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            arguments = folder / "args.json"
            arguments.write_text(json.dumps({"url": "http://127.0.0.1:9\\@example.com/"}), encoding="utf-8")
            completed = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "scripts" / "agent_loop.py"),
                                        "run", "--capability", "page_read", "--args", str(arguments),
                                        "--state-dir", str(folder / "state")],
                                       capture_output=True, text=True, encoding="utf-8", timeout=20)
            self.assertEqual(completed.returncode, 2)
            self.assertEqual(json.loads(completed.stdout)["status"], "NEEDS_INPUT")
            self.assertEqual(completed.stderr, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
