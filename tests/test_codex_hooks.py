from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first.codex_hooks import CodexHookStore, classify_response
from install_codex_hooks import install


def event(kind="PreToolUse", call="call-1", turn="turn-1", command="exit 7", **extra):
    return {"hook_event_name": kind, "session_id": "session-1", "turn_id": turn,
            "tool_use_id": call, "tool_name": "Bash", "cwd": str(BASE),
            "tool_input": {"command": command}, **extra}


def denied(output):
    return output.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def complete(store, call, response=None, **kwargs):
    store.process(event(call=call, **kwargs))
    return store.process(event("PostToolUse", call=call, tool_response={"exit_code": 7} if response is None else response, **kwargs))


class NativeHookTests(unittest.TestCase):
    def test_installer_merges_preserves_and_removes_only_owned_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            existing = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "existing-hook"}]}]}, "other": "preserved"}
            (home / "hooks.json").write_text(json.dumps(existing), encoding="utf-8")
            first = install(home, BASE)
            self.assertTrue(Path(first["backup"]).is_file())
            second = install(home, BASE)
            data = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(len(data["hooks"]["PreToolUse"]), 2)
            self.assertEqual(len(data["hooks"]["PostToolUse"]), 1)
            self.assertEqual(first["command"], second["command"])
            install(home, BASE, remove=True)
            self.assertEqual(json.loads((home / "hooks.json").read_text(encoding="utf-8")), existing)

    def test_installer_rejects_malformed_configuration_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            target = home / "hooks.json"
            original = '{"hooks":{"PreToolUse":42}}'
            target.write_text(original, encoding="utf-8")
            with self.assertRaises(ValueError):
                install(home, BASE)
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_two_failures_block_third_call_across_store_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            complete(CodexHookStore(directory), "one")
            complete(CodexHookStore(directory), "two")
            self.assertTrue(denied(CodexHookStore(directory).process(event(call="three"))))

    def test_changed_arguments_allow_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            complete(store, "one")
            complete(store, "two")
            self.assertFalse(denied(store.process(event(call="three", command="exit 0"))))

    def test_new_turn_can_reassess_same_tool_input(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            complete(store, "one")
            complete(store, "two")
            self.assertFalse(denied(store.process(event(call="three", turn="turn-2"))))

    def test_different_tool_does_not_inherit_failure_state(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            complete(store, "one")
            complete(store, "two")
            self.assertFalse(denied(store.process(event(call="three", tool_name="mcp__reader__read"))))

    def test_success_resets_failure_streak(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            complete(store, "one")
            complete(store, "two", {"exit_code": 0})
            complete(store, "three")
            self.assertFalse(denied(store.process(event(call="four"))))

    def test_unknown_output_preserves_failure_streak(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            complete(store, "one")
            complete(store, "two", {"output": "No machine-readable status"})
            complete(store, "three")
            self.assertTrue(denied(store.process(event(call="four"))))

    def test_duplicate_post_does_not_increment_failure_count(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            complete(store, "one")
            store.process(event("PostToolUse", call="one", tool_response={"exit_code": 7}))
            self.assertFalse(denied(store.process(event(call="two"))))

    def test_duplicate_pre_does_not_consume_budget_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory, max_calls=2)
            self.assertFalse(denied(store.process(event())))
            self.assertFalse(denied(store.process(event())))
            self.assertFalse(denied(store.process(event(call="two"))))
            self.assertTrue(denied(store.process(event(call="three"))))

    def test_unpaired_post_cannot_create_failure_state(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            for call in ("one", "two"):
                store.process(event("PostToolUse", call=call, tool_response={"exit_code": 7}))
            self.assertFalse(denied(store.process(event(call="three"))))

    def test_late_post_is_attached_to_original_pre_request(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory, failure_limit=1)
            store.process(event(call="one"))
            store.process(event("PostToolUse", call="one", turn="later", tool_response={"exit_code": 7}))
            self.assertTrue(denied(store.process(event(call="two"))))

    def test_parallel_post_updates_are_serialized(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            store.process(event(call="one"))
            store.process(event(call="two"))
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda call: CodexHookStore(directory).process(event("PostToolUse", call=call, tool_response={"exit_code": 7})), ("one", "two")))
            self.assertTrue(denied(store.process(event(call="three"))))

    def test_no_total_call_limit_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            for index in range(12):
                self.assertFalse(denied(store.process(event(call=str(index)))))

    def test_sensitive_arguments_and_outputs_are_not_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            complete(CodexHookStore(directory), "secret-call", {"exit_code": 7, "output": "secret-output"}, command="secret-command")
            data = (Path(directory) / "codex-hooks.sqlite3").read_bytes()
            for value in (b"secret-command", b"secret-output", b"secret-call", b"session-1"):
                self.assertNotIn(value, data)

    def test_expired_records_are_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            complete(store, "one")
            with closing(store.connect()) as connection, connection:
                connection.execute("UPDATE calls SET updated=0")
                connection.execute("UPDATE requests SET updated=0")
            store.process(event(call="two"))
            self.assertEqual(store.status()["calls"], {"pending": 1})

    def test_explicit_machine_statuses_and_unclassified_text(self):
        for response, expected in [
            ({"exit_code": 0}, "success"), ({"exit_code": 7}, "failure"),
            ({"isError": True}, "failure"), ({"isError": False}, "success"),
            ({"ok": False}, "failure"), ({"ok": True}, "success"),
            ("Wall time: 0.5 seconds\nProcess exited with code 7\nOutput:\nexpected error", "unknown"),
            ("Process exited with code 0\nOutput:\nerror in searched documentation", "unknown"),
            ("output contains error and failed", "unknown"),
            ({"exit_code": None, "session_id": 22}, "unknown"),
            ("Process running with session ID 22\nOutput:\npartial", "unknown"),
            ({"exit_code": True}, "unknown"),
        ]:
            with self.subTest(response=response):
                self.assertEqual(classify_response(response)[0], expected)

    def test_stdout_cannot_impersonate_structured_status(self):
        for response in ('{"exit_code":7}', '{"ok":false}', '{"isError":true}',
                         'Process exited with code 7\nOutput:\nsample',
                         {"content": [{"type": "text", "text": '{"ok":false}'}]},
                         {"output": {"exit_code": 7}},
                         {"content": [], "structuredContent": {"nested": {"ok": False}}}):
            with self.subTest(response=response):
                self.assertEqual(classify_response(response)[0], "unknown")

    def test_mcp_structured_status_is_used_without_parsing_content(self):
        for status, expected in [({"ok": False}, "failure"), ({"ok": True}, "success"),
                                 ({"exit_code": 7}, "failure"), ({"exit_code": 0}, "success"),
                                 ({"exit_code": None}, "success")]:
            response = {"isError": False, "content": [], "structuredContent": status}
            with self.subTest(status=status):
                self.assertEqual(classify_response(response)[0], expected)
        self.assertEqual(classify_response({"isError": True, "exit_code": 0})[0], "failure")

    def test_mcp_structured_failures_block_repeated_call(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            response = {"isError": False, "content": [], "structuredContent": {"ok": False}}
            for call in ("one", "two"):
                complete(store, call, response, tool_name="mcp__fixture__check")
            self.assertTrue(denied(store.process(event(call="three", tool_name="mcp__fixture__check"))))

    def test_missing_turn_identity_cannot_block_future_user_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            payload = event(turn=None)
            self.assertIn("systemMessage", store.process(payload))
            self.assertFalse((Path(directory) / "codex-hooks.sqlite3").exists())

    def test_status_reports_unknown_results_without_content(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            complete(store, "one", "TOOL_FIRST_NATIVE_FIXTURE")
            complete(store, "two", {"exit_code": 7})
            complete(store, "three", {"exit_code": 0})
            self.assertEqual(store.status()["results"], {"unknown": 1, "failure": 1, "success": 1})

    def test_workspace_scope_skips_other_directories_without_creating_database(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            result = self.run_hook(state, event(cwd=directory))
            self.assertEqual(result, {})
            self.assertFalse(state.exists())

    def test_entrypoint_persists_across_real_subprocesses(self):
        with tempfile.TemporaryDirectory() as directory:
            for call in ("one", "two"):
                self.run_hook(directory, event(call=call))
                self.run_hook(directory, event("PostToolUse", call=call, tool_response={"exit_code": 7}))
            self.assertTrue(denied(self.run_hook(directory, event(call="three"))))

    def test_unavailable_database_warns_without_granting_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "file"
            state.write_text("not a directory", encoding="utf-8")
            result = self.run_hook(state, event())
            self.assertIn("systemMessage", result)
            self.assertNotIn("permissionDecision", json.dumps(result))

    def test_invalid_event_identity_is_not_enforced(self):
        with tempfile.TemporaryDirectory() as directory:
            result = CodexHookStore(directory).process({"hook_event_name": "PreToolUse"})
            self.assertIn("systemMessage", result)
            self.assertFalse(denied(result))

    def test_invalid_policy_values_are_rejected(self):
        for kwargs in ({"failure_limit": 0}, {"failure_limit": True}, {"max_calls": -1},
                       {"retention_days": True}, {"retention_days": float("nan")}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                CodexHookStore("unused", **kwargs)

    def run_hook(self, directory, payload):
        result = subprocess.run([sys.executable, "-X", "utf8", "-B", str(BASE / "scripts/codex_hook.py"),
                                 "--state-dir", str(directory), "--workspace-root", str(BASE)],
                                input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
