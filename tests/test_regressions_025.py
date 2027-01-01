from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first.codex_bridge import completion_kind, resolve_codex
from tool_first.codex_hooks import CodexHookStore, classify_response


def hook_event(event_name, call="call-1", response=None):
    payload = {"hook_event_name": event_name, "session_id": "session-1", "turn_id": "turn-1",
               "tool_use_id": call, "tool_name": "mcp__fixture__check", "cwd": str(BASE),
               "tool_input": {"id": 1}}
    if response is not None:
        payload["tool_response"] = response
    return payload


class ClassificationRegressionTests(unittest.TestCase):
    def test_structured_content_without_content_list_is_classified(self):
        cases = [
            ({"structuredContent": {"ok": False}}, "failure"),
            ({"structuredContent": {"isError": True}}, "failure"),
            ({"structuredContent": {"exit_code": 7}}, "failure"),
            ({"structuredContent": {"exit_code": 0}}, "success"),
            ({"structuredContent": {"ok": True}}, "success"),
            ({"structuredContent": {"nested": {"ok": False}}}, "unknown"),
            ({"structuredContent": {"ok": "false"}}, "unknown"),
            ({"content": [], "structuredContent": {"ok": False}}, "failure"),
        ]
        for response, expected in cases:
            with self.subTest(response=response):
                self.assertEqual(classify_response(response)[0], expected)

    def test_conflicting_status_fields_fail_closed(self):
        self.assertEqual(classify_response({"structuredContent": {"exit_code": 0, "ok": False}})[0], "failure")
        self.assertEqual(
            classify_response({"isError": False, "structuredContent": {"ok": False}})[0], "failure")
        self.assertEqual(
            classify_response({"isError": False, "content": [], "structuredContent": {"exit_code": 0}})[0],
            "success")

    def test_bridge_mcp_completion_handles_structured_only_result(self):
        item = {"type": "mcpToolCall", "status": "completed", "result": {"structuredContent": {"ok": False}}}
        self.assertEqual(completion_kind(item), "failure")
        item["result"] = {"structuredContent": {"ok": True}}
        self.assertEqual(completion_kind(item), "success")
        item["result"] = {"content": [{"type": "text", "text": "error"}]}
        self.assertEqual(completion_kind(item), "success")

    def test_hook_store_blocks_structured_only_mcp_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            failure = {"structuredContent": {"ok": False}}
            for call in ("one", "two"):
                self.assertEqual(store.process(hook_event("PreToolUse", call)), {})
                store.process(hook_event("PostToolUse", call, failure))
            third = store.process(hook_event("PreToolUse", "three"))
            self.assertEqual(third["hookSpecificOutput"]["permissionDecision"], "deny")


class ResetAndCodexPathTests(unittest.TestCase):
    def test_hook_cli_reset_clears_state(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            for call in ("one", "two"):
                store.process(hook_event("PreToolUse", call))
                store.process(hook_event("PostToolUse", call, {"exit_code": 7}))
            self.assertEqual(store.status()["blocked_requests"], 1)
            completed = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(BASE / "scripts" / "codex_hook.py"),
                 "--state-dir", directory, "--workspace-root", str(BASE), "--reset"],
                capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(completed.returncode, 0)
            self.assertEqual(completed.stderr, "")
            cleared = json.loads(completed.stdout)
            self.assertEqual(cleared, {"cleared_calls": 2, "cleared_requests": 1})
            self.assertEqual(store.status()["calls"], {})
            self.assertEqual(store.status()["blocked_requests"], 0)

    def test_resolve_codex_prefers_flag_then_environment(self):
        with patch.dict(os.environ, {"TOOL_FIRST_CODEX": "C:/custom/codex.exe"}):
            self.assertEqual(resolve_codex("C:/flag/codex.exe"), "C:/flag/codex.exe")
            self.assertEqual(resolve_codex(None), "C:/custom/codex.exe")
            self.assertEqual(resolve_codex(""), "C:/custom/codex.exe")
        with patch.dict(os.environ, {}, clear=True), patch("tool_first.codex_bridge.shutil.which", return_value=None):
            self.assertIsNone(resolve_codex(None))
        with patch.dict(os.environ, {}, clear=True), patch("tool_first.codex_bridge.shutil.which",
                                                           return_value="/usr/bin/codex"):
            self.assertEqual(resolve_codex(None), "/usr/bin/codex")


if __name__ == "__main__":
    unittest.main(verbosity=2)
