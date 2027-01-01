"""Regressions for the 0.7.1 fixes on top of 0.7.0."""
from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

import install_hook_adapter as installer
from tool_first import __version__ as tool_first_version
from tool_first.mcp_proxy import McpGateStore


def gate_rows(state):
    with closing(sqlite3.connect(Path(state) / "mcp-guard.sqlite3")) as connection:
        return connection.execute("SELECT failures, attempts, blocked FROM failure_gates").fetchone()


class ColdStartRaceTests(unittest.TestCase):
    def test_concurrent_first_use_persists_every_record(self):
        worker = BASE / "tests" / "mcp_cold_start_worker.py"
        for trial in range(2):
            with tempfile.TemporaryDirectory() as directory:
                state = Path(directory) / "state"
                children = [subprocess.Popen(
                    [sys.executable, "-X", "utf8", "-B", str(worker), str(BASE / "scripts"), str(state)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(6)]
                try:
                    for child in children:
                        stdout, stderr = child.communicate(timeout=30)
                        self.assertEqual(child.returncode, 0, stderr.decode("utf-8", errors="replace"))
                        self.assertEqual(stderr, b"", f"trial {trial}: {stderr.decode('utf-8', errors='replace')!r}")
                        self.assertGreaterEqual(json.loads(stdout)["attempts"], 1)
                    self.assertEqual(gate_rows(state), (6, 6, 0), f"trial {trial}")
                finally:
                    for child in children:
                        if child.poll() is None:
                            child.kill()
                            child.wait(timeout=5)
                        child.stdout.close()
                        child.stderr.close()

    def test_memory_fallback_still_counts_when_the_store_becomes_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            store = McpGateStore(Path(directory) / "state", failure_limit=2)
            key = store.key("tool", {"a": 1})
            with patch.object(store, "_open",
                              side_effect=sqlite3.OperationalError("attempt to write a readonly database")):
                first = store.record(key, "failure")
            self.assertEqual(first, {"failures": 1, "attempts": 1, "blocked": False})
            # The failed write left no row yet; the retry path must still recover
            # the in-memory failure on the next successful persist.
            second = store.record(key, "failure")
            self.assertEqual(second, {"failures": 2, "attempts": 2, "blocked": True})
            self.assertEqual(gate_rows(store.directory), (2, 2, 1))
            # check() must see the blocked state built from the recovered record.
            self.assertIn("blocked repeated identical failing call", store.check(key, "tool"))

    def test_check_prefers_a_newer_in_memory_record_than_the_persisted_row(self):
        with tempfile.TemporaryDirectory() as directory:
            store = McpGateStore(Path(directory) / "state", failure_limit=1)
            key = store.key("tool", {"a": 1})
            with patch.object(store, "_open",
                              side_effect=sqlite3.OperationalError("attempt to write a readonly database")):
                store.record(key, "failure")
            # Another process has not written anything: the DB has no row, so the
            # in-memory failure must be visible to check() while the DB is readable.
            self.assertIn("consecutive failures, limit 1", store.check(key, "tool"))


class InstallerEmptyRemovalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.workspace = self.root / "ws"
        self.workspace.mkdir()

    def test_uninstall_never_creates_a_settings_file(self):
        for provider, relative in (("claude-code", ".claude/settings.json"), ("gemini-cli", ".gemini/settings.json")):
            with self.subTest(provider=provider):
                record = installer.install(provider, self.workspace, home=self.home, remove=True)
                self.assertFalse(record["enabled"])
                self.assertFalse((self.workspace / relative).exists())

    def test_uninstall_keeps_an_existing_settings_file(self):
        target = self.workspace / ".claude" / "settings.json"
        target.parent.mkdir(parents=True)
        target.write_bytes(b'{ "model": "keep-me" }\n')
        installer.install("claude-code", self.workspace, home=self.home, remove=True)
        self.assertTrue(target.exists())
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(data.get("model"), "keep-me")
        self.assertEqual([handler for entry in data.get("hooks", {}).get("PreToolUse", [])
                          for handler in entry.get("hooks", [])], [])


class DoctorCliTests(unittest.TestCase):
    def test_cli_runs_without_flags_and_leaves_no_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            clone = Path(directory) / "tool-first-discovery"
            shutil.copytree(BASE, clone, ignore=shutil.ignore_patterns("__pycache__"))
            completed = subprocess.run([sys.executable, "-X", "utf8", str(clone / "scripts" / "doctor.py")],
                                       capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            report = json.loads(completed.stdout)
            self.assertEqual(report["version"], tool_first_version)
            self.assertFalse(list(clone.rglob("__pycache__")))
            self.assertFalse(list(Path(directory).glob("*.pyc")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
