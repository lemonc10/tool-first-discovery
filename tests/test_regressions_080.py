"""Recovery, compatibility and bounded lock-wait regressions."""
from __future__ import annotations

from contextlib import closing, redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

import install_hook_adapter as installer
from tool_first.mcp_proxy import McpGateStore, McpGuardProxy, SCHEMA_SQL


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)
        self.warnings = io.StringIO()
        context = redirect_stderr(self.warnings)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def store(self, **kwargs):
        return McpGateStore(self.state, **kwargs)

    def failed_record(self, store, key="key", kind="failure"):
        with patch.object(store, "_open", side_effect=sqlite3.OperationalError("disk I/O error")):
            return store.record(key, kind)

    def row(self):
        with closing(sqlite3.connect(self.state / "mcp-guard.sqlite3")) as connection:
            return connection.execute("SELECT failures,attempts,blocked FROM failure_gates").fetchone()

    def test_newer_memory_does_not_overwrite_other_process_failures(self):
        a, b = self.store(failure_limit=4), self.store(failure_limit=4)
        a.record("key", "failure")
        b.record("key", "failure")
        b.record("key", "failure")
        self.failed_record(a)
        result = a.record("key", "failure")
        self.assertEqual(result, {"failures": 5, "attempts": 5, "blocked": True})
        self.assertEqual(self.row(), (5, 5, 1))

    def test_newer_database_does_not_discard_pending_failure(self):
        a, b = self.store(failure_limit=3), self.store(failure_limit=3)
        self.failed_record(a)
        b.record("key", "failure")
        self.assertEqual(a.record("key", "failure"), {"failures": 3, "attempts": 3, "blocked": True})

    def test_check_flushes_blocked_memory_and_another_instance_observes_it(self):
        a = self.store(failure_limit=2)
        self.failed_record(a)
        self.failed_record(a)
        self.assertTrue(a.check("key", "tool"))
        self.assertEqual(self.row(), (2, 2, 1))
        self.assertTrue(self.store().check("key", "tool"))
        self.assertNotIn("key", a._pending)

    def test_repeated_checks_do_not_duplicate_flushed_events(self):
        a = self.store(failure_limit=1)
        self.failed_record(a)
        for _ in range(5):
            self.assertTrue(a.check("key", "tool"))
        self.assertEqual(self.row(), (1, 1, 1))

    def test_lost_commit_acknowledgement_is_idempotent(self):
        a = self.store(failure_limit=1)
        original = a._database

        def lose_ack(operation):
            available, state = original(operation)
            self.assertTrue(available)
            return False, None

        with patch.object(a, "_database", side_effect=lose_ack):
            a.record("key", "failure")
        self.assertTrue(a._pending)
        self.assertTrue(a.check("key", "tool"))
        self.assertEqual(self.row(), (1, 1, 1))

    def test_other_process_success_resets_earlier_pending_failure(self):
        a, b = self.store(failure_limit=3), self.store(failure_limit=3)
        with patch("tool_first.mcp_proxy.time.time", return_value=100):
            self.failed_record(a)
        with patch("tool_first.mcp_proxy.time.time", return_value=101):
            b.record("key", "success")
        with patch("tool_first.mcp_proxy.time.time", return_value=102):
            self.assertEqual(a.check("key", "tool"), "")
        self.assertEqual(self.row(), (0, 0, 0))

    def test_pending_success_is_replayed_before_later_shared_failure(self):
        a, b = self.store(failure_limit=4), self.store(failure_limit=4)
        with patch("tool_first.mcp_proxy.time.time", return_value=100):
            b.record("key", "failure")
        with patch("tool_first.mcp_proxy.time.time", return_value=101):
            self.failed_record(a, kind="success")
        with patch("tool_first.mcp_proxy.time.time", return_value=102):
            b.record("key", "failure")
        with patch("tool_first.mcp_proxy.time.time", return_value=103):
            a.check("key", "tool")
        self.assertEqual(self.row(), (1, 1, 0))

    def test_expired_pending_events_do_not_revive_a_blocked_gate(self):
        a = self.store(failure_limit=1, retention_seconds=10)
        with patch("tool_first.mcp_proxy.time.time", return_value=100):
            self.failed_record(a)
        with patch("tool_first.mcp_proxy.time.time", return_value=111):
            self.assertEqual(a.check("key", "tool"), "")
        self.assertIsNone(self.row())
        self.assertNotIn("key", a._pending)

    def test_compaction_keeps_active_failure_streak(self):
        a = self.store(failure_limit=100, retention_seconds=10)
        for instant in (100, 101, 104, 111, 121):
            with patch("tool_first.mcp_proxy.time.time", return_value=instant):
                result = a.record("key", "failure")
        self.assertEqual(result["failures"], 5)
        with closing(sqlite3.connect(self.state / "mcp-guard.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM gate_events").fetchone()[0], 2)
        with patch("tool_first.mcp_proxy.time.time", return_value=132):
            self.assertEqual(a.check("key", "tool"), "")

    def test_legacy_aggregate_migrates_without_resetting_it(self):
        with closing(sqlite3.connect(self.state / "mcp-guard.sqlite3")) as connection:
            connection.execute(SCHEMA_SQL)
            connection.execute("INSERT INTO failure_gates VALUES(?,?,?,?,?,?,?)",
                               ("key", 1, 1, 1, 0, "tool_error", time.time()))
            connection.commit()
        self.assertEqual(self.store().record("key", "failure"),
                         {"failures": 2, "attempts": 2, "blocked": True})

    def test_equal_timestamps_do_not_lose_cross_instance_failure_increments(self):
        a, b = self.store(failure_limit=3), self.store(failure_limit=3)
        with patch("tool_first.mcp_proxy.time.time", return_value=100):
            a.record("key", "failure")
            b.record("key", "failure")
            result = a.record("key", "failure")
        self.assertEqual(result["failures"], 3)
        self.assertTrue(result["blocked"])

    def test_database_journal_contains_no_tool_arguments(self):
        a = self.store()
        key = a.key("fixture", {"private": "UNIQUE_PRIVATE_PAYLOAD_080"})
        a.record(key, "failure")
        self.assertNotIn(b"UNIQUE_PRIVATE_PAYLOAD_080", (self.state / "mcp-guard.sqlite3").read_bytes())

    def test_unknown_result_creates_no_journal_or_directory(self):
        a = McpGateStore(self.state / "new-state")
        self.assertEqual(a.record("key", "unknown"), {})
        self.assertFalse(a.directory.exists())

    def test_real_cold_write_lock_uses_one_deadline_and_recovers_on_check(self):
        a = self.store(failure_limit=1, store_timeout_seconds=0.15)
        with closing(sqlite3.connect(self.state / "mcp-guard.sqlite3")) as locker:
            locker.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            self.assertTrue(a.record("key", "failure")["blocked"])
            elapsed = time.monotonic() - started
            locker.rollback()
        self.assertLess(elapsed, 1.5)
        self.assertTrue(a.check("key", "tool"))
        self.assertEqual(self.row(), (1, 1, 1))

    def test_real_existing_database_lock_uses_one_deadline(self):
        a = self.store(store_timeout_seconds=0.15)
        a.record("key", "failure")
        with closing(sqlite3.connect(self.state / "mcp-guard.sqlite3")) as locker:
            locker.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            a.record("key", "failure")
            elapsed = time.monotonic() - started
            locker.rollback()
        self.assertLess(elapsed, 1.5)
        self.assertTrue(a.check("key", "tool"))
        self.assertEqual(self.row(), (2, 2, 1))

    def test_invalid_store_timeouts_are_rejected(self):
        for value in (True, 0, -1, float("nan"), float("inf"), "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store(store_timeout_seconds=value)


class ProxyLifecycleTests(unittest.TestCase):
    def command(self, upstream):
        return [sys.executable, "-X", "utf8", "-B", str(BASE / "scripts/mcp_guard_proxy.py"),
                "--memory-only", "--", sys.executable, "-X", "utf8", "-B", "-u", "-c", upstream]

    def exit_with_open_client(self, code, partial=False):
        upstream = ("import sys,time; time.sleep(0.1); raise SystemExit(" + str(code) + ")" if partial else
                    "import sys; sys.stdin.buffer.readline(); raise SystemExit(" + str(code) + ")")
        process = subprocess.Popen(self.command(upstream), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            process.stdin.write(b'{"partial"' if partial else b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
            process.stdin.flush()
            process.wait(timeout=5)
            self.assertEqual(process.returncode, code)
            self.assertEqual(process.stderr.read(), b"")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()

    def test_upstream_nonzero_exit_with_client_still_open_is_preserved(self):
        self.exit_with_open_client(23)

    def test_upstream_zero_exit_with_client_still_open_is_preserved(self):
        self.exit_with_open_client(0)

    def test_partial_client_line_does_not_prevent_upstream_shutdown(self):
        self.exit_with_open_client(23, partial=True)

    def test_unpaired_surrogate_is_forwarded_without_losing_the_request(self):
        upstream = "import sys; raw=sys.stdin.buffer.readline(); sys.stdout.buffer.write(raw); sys.stdout.buffer.flush()"
        raw = (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "probe", "arguments": {"text": chr(0xD800)}}}, ensure_ascii=True) + chr(10)).encode("ascii")
        completed = subprocess.run(self.command(upstream), input=raw, capture_output=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, raw)
        self.assertIn(b"UnicodeEncodeError", completed.stderr)

    def test_check_exception_still_forwards_original_request(self):
        gate = McpGateStore(None)
        upstream = []
        proxy = McpGuardProxy([sys.executable], gate, io.BytesIO(), io.BytesIO())
        raw = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"probe","arguments":{}}}\n'
        with patch.object(gate, "check", side_effect=RuntimeError("private fixture payload")), \
             patch.object(proxy, "_write_upstream", side_effect=upstream.append), redirect_stderr(io.StringIO()) as warnings:
            proxy.handle_client_line(raw)
        self.assertEqual(upstream, [raw])
        self.assertIn("RuntimeError", warnings.getvalue())
        self.assertNotIn("private fixture payload", warnings.getvalue())

    def test_record_exception_still_forwards_original_result(self):
        gate = McpGateStore(None)
        output = io.BytesIO()
        proxy = McpGuardProxy([sys.executable], gate, io.BytesIO(), output)
        request = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"probe","arguments":{}}}\n'
        response = b'{"jsonrpc":"2.0","id":1,"result":{"isError":true,"content":[]}}\n'
        with patch.object(proxy, "_write_upstream"):
            proxy.handle_client_line(request)
        with patch.object(gate, "record", side_effect=RuntimeError("fixture")), redirect_stderr(io.StringIO()):
            proxy.handle_upstream_line(response)
        self.assertEqual(output.getvalue(), response)


class CompatibilityTests(unittest.TestCase):
    def test_doctor_accepts_the_documented_json_flag(self):
        completed = subprocess.run([sys.executable, "-X", "utf8", "-B", str(BASE / "scripts/doctor.py"), "--json"],
                                   capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(json.loads(completed.stdout)["files_written"])

    def test_uninstall_without_owned_hooks_preserves_original_bytes_and_hash(self):
        for provider, subdirectory in (("claude-code", ".claude"), ("gemini-cli", ".gemini")):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                target = root / subdirectory / "settings.json"
                target.parent.mkdir()
                original = b'{ "model": "keep-me" }\r\n'
                target.write_bytes(original)
                receipt = installer.install(provider, root, home=root / "home", remove=True)
                self.assertEqual(target.read_bytes(), original)
                self.assertEqual(receipt["config_sha256"], hashlib.sha256(original).hexdigest())

    def test_uninstall_without_owned_hooks_dry_run_does_not_add_hooks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "settings.json"
            config.write_text('{"model":"keep-me"}', encoding="utf-8")
            result = installer.install("claude-code", root, config_path=config, home=root / "home",
                                       remove=True, dry_run=True)
            self.assertEqual(result["config"], {"model": "keep-me"})
            self.assertFalse((root / "home").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
