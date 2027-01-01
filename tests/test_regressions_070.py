from __future__ import annotations

from contextlib import closing
import json
import os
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
from tool_first.codex_bridge import completion_kind
from tool_first.codex_hooks import CodexHookStore, classify_response
from tool_first.hook_adapter import CODECS, UniversalHookStore
from tool_first.mcp_proxy import McpGateStore, classify_tool_message


def handlers(config, event="PreToolUse"):
    data = json.loads(config.read_text(encoding="utf-8"))
    return [handler for entry in data["hooks"].get(event, []) for handler in entry["hooks"]]


class ClassificationTests(unittest.TestCase):
    def test_same_named_explicit_failures_are_never_overwritten(self):
        for field, success, failure in (("isError", False, True), ("ok", True, False), ("exit_code", 0, 7)):
            for outer, inner in ((success, failure), (failure, success)):
                with self.subTest(field=field, outer=outer):
                    result = {"content": [], field: outer, "structuredContent": {field: inner}}
                    self.assertEqual(classify_response(result)[0], "failure")
                    self.assertEqual(classify_tool_message({"result": result}), "failure")
                    self.assertEqual(completion_kind({"type": "mcpToolCall", "status": "completed", "result": result}), "failure")

    def test_invalid_outer_status_cannot_erase_inner_failure(self):
        for field, failure in (("isError", True), ("ok", False), ("exit_code", 7)):
            with self.subTest(field=field):
                self.assertEqual(classify_response({field: None, "structuredContent": {field: failure}})[0], "failure")

    def test_malformed_machine_status_remains_unknown(self):
        for result in ({"ok": "false"}, {"exit_code": True}, {"isError": 1},
                       {"structuredContent": {"ok": []}}):
            with self.subTest(result=result):
                self.assertEqual(classify_tool_message({"result": result}), "unknown")

    def test_native_hook_blocks_after_two_conflicting_results(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            for index in (1, 2):
                pre = {"hook_event_name": "PreToolUse", "session_id": "s", "turn_id": "t",
                       "tool_use_id": str(index), "tool_name": "fixture", "cwd": str(BASE), "tool_input": {}}
                store.process(pre)
                store.process({**pre, "hook_event_name": "PostToolUse", "tool_response": {
                    "isError": False, "structuredContent": {"isError": True}}})
            result = store.process({**pre, "tool_use_id": "three"})
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertEqual(store.status()["results"], {"failure": 2})


class AtomicStoreTests(unittest.TestCase):
    def test_two_real_processes_preserve_both_failure_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state, barrier = root / "state", root / "barrier"
            barrier.mkdir()
            store = McpGateStore(state, server_id="atomic-fixture")
            with closing(store._open()):
                pass
            children = [subprocess.Popen(
                [sys.executable, "-X", "utf8", "-B", str(BASE / "tests" / "mcp_race_worker.py"),
                 str(BASE / "scripts"), str(state), str(barrier)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
            try:
                results = []
                for child in children:
                    stdout, stderr = child.communicate(timeout=25)
                    self.assertEqual(child.returncode, 0, stderr.decode("utf-8", errors="replace"))
                    results.append(json.loads(stdout))
                self.assertTrue(all(item["reads_in_transaction"] == [True] for item in results))
                with closing(sqlite3.connect(state / "mcp-guard.sqlite3")) as connection:
                    row = connection.execute("SELECT failures,attempts,blocked FROM failure_gates").fetchone()
                self.assertEqual(row, (2, 2, 1))
                self.assertTrue(store.check(store.key("check", {"value": 1}), "check"))
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)
                    child.stdout.close()
                    child.stderr.close()

    def test_memory_retention_removes_old_unrelated_records(self):
        store = McpGateStore(None, retention_seconds=10)
        with patch("tool_first.mcp_proxy.time.time", return_value=100):
            store.record("old-key", "failure")
        with patch("tool_first.mcp_proxy.time.time", return_value=111):
            store.record("new-key", "failure")
        self.assertNotIn("old-key", store._memory)
        self.assertIn("new-key", store._memory)

    def test_expired_read_does_not_delete_another_process_update(self):
        with tempfile.TemporaryDirectory() as directory:
            store = McpGateStore(directory, retention_seconds=10)
            with patch("tool_first.mcp_proxy.time.time", return_value=100):
                store.record("key", "failure")
            with patch("tool_first.mcp_proxy.time.time", return_value=111):
                self.assertEqual(store.check("key", "tool"), "")
            with closing(sqlite3.connect(Path(directory) / "mcp-guard.sqlite3")) as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM failure_gates").fetchone()[0], 1)


class InstallerRegressionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.a = self.root / "项目 & $sample's A"
        self.b = self.root / "project-b"
        self.a.mkdir()
        self.b.mkdir()

    def install(self, provider="claude-code", workspace=None, **kwargs):
        return installer.install(provider, workspace or self.a, home=self.home, **kwargs)

    def test_exec_form_runs_the_generated_hook_without_a_shell(self):
        preview = self.install(dry_run=True)
        handler = preview["handler"]
        self.assertIn("args", handler)
        payload = {"hook_event_name": "PreToolUse", "session_id": "s", "prompt_id": "t", "cwd": str(self.a),
                   "tool_name": "Bash", "tool_input": {"command": "echo 中文"}, "tool_use_id": "call-1"}
        completed = subprocess.run([handler["command"], *handler["args"]], input=json.dumps(payload),
                                   capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {})
        self.assertEqual(completed.stderr, "")

    def test_legacy_claude_shell_command_runs_in_real_bash(self):
        bash = (os.environ.get("CLAUDE_CODE_GIT_BASH_PATH", "C:/Program Files/Git/bin/bash.exe")
                if os.name == "nt" else shutil.which("bash"))
        if not bash or not Path(bash).is_file():
            self.skipTest("Bash is unavailable")
        preview = self.install(command_mode="shell", dry_run=True)
        payload = {"hook_event_name": "PreToolUse", "session_id": "s", "prompt_id": "t", "cwd": str(self.a),
                   "tool_name": "Bash", "tool_input": {"command": "false"}, "tool_use_id": "call-1"}
        completed = subprocess.run([bash, "--noprofile", "--norc", "-c", preview["command"]],
                                   input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {})

    def test_generated_gemini_command_runs_in_the_platform_shell(self):
        preview = self.install("gemini-cli", dry_run=True)
        payload = {"hook_event_name": "BeforeTool", "session_id": "s", "cwd": str(self.a), "timestamp": "t1",
                   "tool_name": "run_shell_command", "tool_input": {"command": "false"}}
        command = (["cmd.exe", "/d", "/s", "/c", preview["command"]] if os.name == "nt"
                   else ["/bin/sh", "-c", preview["command"]])
        completed = subprocess.run(command, input=json.dumps(payload), capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {})

    def test_gemini_generated_hook_preserves_unicode_and_blocks_third_call(self):
        preview = self.install("gemini-cli", dry_run=True)
        command = (["cmd.exe", "/d", "/s", "/c", preview["command"]] if os.name == "nt"
                   else ["/bin/sh", "-c", preview["command"]])

        def invoke(event, timestamp, response=None):
            payload = {"hook_event_name": event, "session_id": "unicode-session", "cwd": str(self.a),
                       "timestamp": timestamp, "tool_name": "run_shell_command", "tool_input": {"command": "中文"}}
            if response is not None:
                payload["tool_response"] = response
            completed = subprocess.run(command, input=json.dumps(payload, ensure_ascii=False), capture_output=True,
                                       text=True, encoding="utf-8", errors="replace", timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stderr, "")
            return json.loads(completed.stdout)

        for index in (1, 2):
            self.assertEqual(invoke("BeforeTool", f"pre-{index}"), {})
            invoke("AfterTool", f"post-{index}", {"error": "失败"})
        third = invoke("BeforeTool", "pre-3")
        self.assertEqual(third["decision"], "deny")
        self.assertIn("拦截", third["reason"])

    def test_interleaved_project_upgrades_leave_one_hook_and_uninstall_cleanly(self):
        for provider, event, settings in (("claude-code", "PreToolUse", ".claude"),
                                          ("gemini-cli", "BeforeTool", ".gemini")):
            with self.subTest(provider=provider):
                self.install(provider, self.a, python="old-python")
                self.install(provider, self.b, python="old-python")
                update = self.install(provider, self.a, python="new-python")
                path = self.a / settings / "settings.json"
                self.assertEqual(handlers(path, event), [update["handler"]])
                self.install(provider, self.a, python="new-python", remove=True)
                self.assertEqual(handlers(path, event), [])

    def test_user_scope_keeps_two_workspace_registrations_independent(self):
        a = self.install(workspace=self.a, scope="user")
        b = self.install(workspace=self.b, scope="user")
        path = self.home / ".claude" / "settings.json"
        self.assertEqual(handlers(path), [a["handler"], b["handler"]])
        self.install(workspace=self.a, scope="user", remove=True)
        self.assertEqual(handlers(path), [b["handler"]])

    def test_another_exec_hook_using_python_is_preserved(self):
        record = self.install()
        path = Path(record["config_path"])
        data = json.loads(path.read_text(encoding="utf-8"))
        other = {"type": "command", "command": sys.executable, "args": ["unrelated.py"]}
        data["hooks"]["PreToolUse"][0]["hooks"].append(other)
        path.write_text(json.dumps(data), encoding="utf-8")
        self.install(remove=True)
        self.assertEqual(handlers(path), [other])

    def test_migrates_a_scoped_legacy_string_command_receipt(self):
        preview = self.install(dry_run=True)
        command = subprocess.list2cmdline(preview["argv"]) if os.name == "nt" else __import__("shlex").join(preview["argv"])
        path = Path(preview["config_path"])
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}), encoding="utf-8")
        state = self.home / ".tool-first-discovery" / "hooks" / "claude-code"
        state.mkdir(parents=True)
        (state / "installation.json").write_text(json.dumps({"provider": "claude-code", "config_path": str(path),
            "workspace_root": str(self.a.resolve()), "command": command}), encoding="utf-8")
        updated = self.install()
        self.assertEqual(handlers(path), [updated["handler"]])
        receipt = json.loads((state / "installation.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["schema_version"], 2)
        self.assertEqual(len(receipt["installations"]), 1)

    def test_receipt_write_failure_restores_original_config_bytes(self):
        path = self.a / ".claude" / "settings.json"
        path.parent.mkdir(parents=True)
        original = b'{ "model": "keep-me", "hooks": {} }\n'
        path.write_bytes(original)
        real_write = installer.write_json_atomic

        def fail_receipt(target, data):
            if target.name == "installation.json":
                raise OSError("fixture write failure")
            real_write(target, data)

        with patch.object(installer, "write_json_atomic", side_effect=fail_receipt):
            with self.assertRaises(OSError):
                self.install()
        self.assertEqual(path.read_bytes(), original)

    def test_invalid_exec_mode_for_gemini_does_not_write(self):
        with self.assertRaises(ValueError):
            self.install("gemini-cli", command_mode="exec")
        self.assertFalse((self.a / ".gemini").exists())


def gemini_event(event, timestamp, **extra):
    return CODECS["gemini-cli"].normalize({
        "hook_event_name": event, "session_id": "s", "cwd": str(BASE), "timestamp": timestamp,
        "tool_name": "run_shell_command", "tool_input": {"command": "false"}, **extra})


class GeminiPairingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = UniversalHookStore(temporary.name, "gemini-cli")

    def test_identical_completion_timestamps_still_finish_two_pending_calls(self):
        self.store.process(gemini_event("BeforeTool", "pre-1"))
        self.store.process(gemini_event("BeforeTool", "pre-2"))
        post = gemini_event("AfterTool", "same-time")
        self.store.process(post, kind="failure")
        self.store.process(post, kind="failure")
        self.assertIn("deny", self.store.process(gemini_event("BeforeTool", "pre-3")))
        self.assertEqual(self.store.status()["results"], {"failure": 2})

    def test_identical_pre_timestamps_register_separate_actual_invocations(self):
        event = gemini_event("BeforeTool", "same-time")
        self.store.process(event)
        self.store.process(event)
        self.assertEqual(self.store.status()["calls"], {"pending": 2})
        after = gemini_event("AfterTool", "same-completion")
        self.store.process(after, kind="failure")
        self.store.process(after, kind="failure")
        self.assertIn("deny", self.store.process(gemini_event("BeforeTool", "third")))

    def test_unpaired_completions_are_ignored(self):
        for timestamp in ("one", "two"):
            self.store.process(gemini_event("AfterTool", timestamp), kind="failure")
        self.assertEqual(self.store.status()["results"], {})

    def test_explicit_gemini_error_wins_over_other_success_fields(self):
        normalized = gemini_event("AfterTool", "post", tool_response={"isError": False, "error": "failed"})
        self.assertEqual(CODECS["gemini-cli"].classify_post(normalized), "failure")

    def test_late_completion_uses_the_original_turn(self):
        self.store.process(gemini_event("BeforeTool", "old-pre"))
        prompt = CODECS["gemini-cli"].normalize({"hook_event_name": "BeforeAgent", "session_id": "s",
                "cwd": str(BASE), "timestamp": "new-turn", "prompt": "next task"})
        self.store.process(prompt)
        self.store.process(gemini_event("AfterTool", "old-post"), kind="failure")
        self.store.process(gemini_event("BeforeTool", "new-pre"))
        self.store.process(gemini_event("AfterTool", "new-post"), kind="failure")
        self.assertEqual(self.store.process(gemini_event("BeforeTool", "new-pre-2")), {})

    def test_migrates_the_legacy_call_schema(self):
        with closing(self.store.connect()) as connection:
            connection.execute("DROP INDEX calls_input")
            connection.execute("ALTER TABLE calls DROP COLUMN input_key")
            connection.commit()
        self.store.process(gemini_event("BeforeTool", "pre"))
        self.store.process(gemini_event("AfterTool", "post"), kind="failure")
        self.assertEqual(self.store.status()["results"], {"failure": 1})

    def test_rejects_nonfinite_retention(self):
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                UniversalHookStore("unused", "fixture", retention_days=value)


if __name__ == "__main__":
    unittest.main(verbosity=2)
