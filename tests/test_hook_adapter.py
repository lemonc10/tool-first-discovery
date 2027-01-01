from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]
ADAPTER = BASE / "scripts" / "hook_adapter.py"
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True


def run_adapter(provider, state_dir, payload, workspace=None, extra=()):
    command = [sys.executable, "-X", "utf8", "-B", str(ADAPTER), "--provider", provider,
               "--workspace-root", str(workspace or BASE), "--state-dir", str(state_dir), *extra]
    completed = subprocess.run(command, input=json.dumps(payload, ensure_ascii=False),
                               capture_output=True, text=True, encoding="utf-8", timeout=20)
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    if completed.stderr:
        raise AssertionError(f"unexpected stderr: {completed.stderr}")
    return json.loads(completed.stdout)


def claude_pre(call="toolu_1", name="Bash", tool_input=None, prompt="prompt-1", **extra):
    payload = {"hook_event_name": "PreToolUse", "session_id": "session-1", "prompt_id": prompt,
               "cwd": str(BASE), "tool_name": name, "tool_input": tool_input or {"command": "false"},
               "tool_use_id": call}
    payload.update(extra)
    return payload


def claude_post(call="toolu_1", name="Bash", tool_input=None, prompt="prompt-1",
                response=None, failure=False, **extra):
    payload = {"hook_event_name": "PostToolUseFailure" if failure else "PostToolUse",
               "session_id": "session-1", "prompt_id": prompt, "cwd": str(BASE),
               "tool_name": name, "tool_input": tool_input or {"command": "false"}, "tool_use_id": call}
    if failure:
        payload.update({"error": "command failed", "is_interrupt": False})
    else:
        payload["tool_response"] = {"stdout": "ok"} if response is None else response
    payload.update(extra)
    return payload


def gemini_prompt(session="gemini-1", prompt="do the task", timestamp="2027-01-01T00:00:00Z", **extra):
    payload = {"hook_event_name": "BeforeAgent", "session_id": session, "cwd": str(BASE),
               "timestamp": timestamp, "prompt": prompt}
    payload.update(extra)
    return payload


def gemini_before(session="gemini-1", name="run_shell_command", tool_input=None, timestamp="t-pre", **extra):
    payload = {"hook_event_name": "BeforeTool", "session_id": session, "cwd": str(BASE),
               "timestamp": timestamp, "tool_name": name, "tool_input": tool_input or {"command": "false"}}
    payload.update(extra)
    return payload


def gemini_after(session="gemini-1", name="run_shell_command", tool_input=None, timestamp="t-post",
                 response=None, **extra):
    payload = {"hook_event_name": "AfterTool", "session_id": session, "cwd": str(BASE),
               "timestamp": timestamp, "tool_name": name, "tool_input": tool_input or {"command": "false"},
               "tool_response": {} if response is None else response}
    payload.update(extra)
    return payload


class ClaudeCodeHookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state = Path(self.temporary.name) / "state"

    def hook(self, payload, **kwargs):
        return run_adapter("claude-code", self.state, payload, **kwargs)

    def test_two_failures_block_third_with_claude_output_shape(self):
        self.assertEqual(self.hook(claude_pre("call-1")), {})
        self.assertEqual(self.hook(claude_post("call-1", failure=True)), {})

        self.assertEqual(self.hook(claude_pre("call-2")), {})
        notice = self.hook(claude_post("call-2", failure=True))
        self.assertEqual(notice["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")
        self.assertIn("Tool-first", notice["hookSpecificOutput"]["additionalContext"])

        blocked = self.hook(claude_pre("call-3"))
        specific = blocked["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PreToolUse")
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn("Tool-first", specific["permissionDecisionReason"])

        changed = self.hook(claude_pre("call-4", tool_input={"command": "true"}))
        self.assertEqual(changed, {})

    def test_post_tool_use_explicit_failure_also_counts(self):
        self.hook(claude_pre("call-1"))
        self.hook(claude_post("call-1", response={"isError": True}))
        self.hook(claude_pre("call-2"))
        result = self.hook(claude_post("call-2", response={"structuredContent": {"ok": False}}))
        self.assertEqual(result["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("Tool-first", result["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.hook(claude_pre("call-3"))["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_successful_post_resets_failure_streak(self):
        self.hook(claude_pre("call-1"))
        self.hook(claude_post("call-1", failure=True))
        self.hook(claude_pre("call-2"))
        self.assertEqual(self.hook(claude_post("call-2", response={"stdout": "fine"})), {})
        self.hook(claude_pre("call-3"))
        self.hook(claude_post("call-3", failure=True))
        self.hook(claude_pre("call-4"))
        blocked_notice = self.hook(claude_post("call-4", failure=True))
        self.assertIn("Tool-first", blocked_notice["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.hook(claude_pre("call-5"))["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_interrupt_does_not_count_as_failure(self):
        for index in (1, 2):
            self.hook(claude_pre(f"call-{index}"))
            self.assertEqual(self.hook(claude_post(f"call-{index}", failure=True, is_interrupt=True)), {})
        self.assertEqual(self.hook(claude_pre("call-3")), {})

    def test_new_prompt_id_reassesses_same_input(self):
        for call in ("call-1", "call-2"):
            self.hook(claude_pre(call, prompt="prompt-1"))
            self.hook(claude_post(call, prompt="prompt-1", failure=True))
        self.assertEqual(self.hook(claude_pre("call-3", prompt="prompt-1"))["hookSpecificOutput"]["permissionDecision"],
                         "deny")
        self.assertEqual(self.hook(claude_pre("call-4", prompt="prompt-2")), {})

    def test_agent_id_participates_in_request_identity(self):
        for call in ("call-1", "call-2"):
            self.hook(claude_pre(call, agent_id="agent-a"))
            self.hook(claude_post(call, agent_id="agent-a", failure=True))
        self.assertEqual(self.hook(claude_pre("call-3", agent_id="agent-a"))["hookSpecificOutput"]["permissionDecision"],
                         "deny")
        self.assertEqual(self.hook(claude_pre("call-4", agent_id="agent-b")), {})

    def test_unpaired_post_does_not_create_state(self):
        self.assertEqual(self.hook(claude_post("unknown-call", failure=True)), {})
        self.assertEqual(self.hook(claude_pre("call-1")), {})
        status = run_adapter("claude-code", self.state, {}, extra=("--status",))
        self.assertEqual(status["calls"], {"pending": 1})
        self.assertEqual(status["results"], {})

    def test_incomplete_payload_warns_without_blocking(self):
        payload = claude_pre("call-1")
        payload.pop("tool_use_id")
        result = self.hook(payload)
        self.assertIn("systemMessage", result)
        self.assertNotIn("hookSpecificOutput", result)

    def test_outside_workspace_is_ignored_without_creating_database(self):
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        payload = claude_pre("call-1", cwd=str(outside))
        self.assertEqual(self.hook(payload), {})
        self.assertFalse((self.state / "universal-hooks.sqlite3").exists())

    def test_status_and_reset_cli(self):
        for call in ("call-1", "call-2"):
            self.hook(claude_pre(call))
            self.hook(claude_post(call, failure=True))
        status = run_adapter("claude-code", self.state, {}, extra=("--status",))
        self.assertEqual(status["provider"], "claude-code")
        self.assertEqual(status["blocked_requests"], 1)
        cleared = run_adapter("claude-code", self.state, {}, extra=("--reset",))
        self.assertGreaterEqual(cleared["cleared_requests"], 1)
        self.assertEqual(self.hook(claude_pre("call-3")), {})


class GeminiCliHookTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state = Path(self.temporary.name) / "state"

    def hook(self, payload, **kwargs):
        return run_adapter("gemini-cli", self.state, payload, **kwargs)

    def test_before_agent_turn_and_two_failures_block_third(self):
        self.assertEqual(self.hook(gemini_prompt()), {})
        self.assertEqual(self.hook(gemini_before(timestamp="t1")), {})
        self.assertEqual(self.hook(gemini_after(timestamp="t2", response={"error": "exit 1"})), {})
        self.assertEqual(self.hook(gemini_before(timestamp="t3")), {})
        notice = self.hook(gemini_after(timestamp="t4", response={"error": "exit 1"}))
        self.assertEqual(notice["hookSpecificOutput"]["hookEventName"], "AfterTool")
        self.assertIn("Tool-first", notice["hookSpecificOutput"]["additionalContext"])

        blocked = self.hook(gemini_before(timestamp="t5"))
        self.assertEqual(blocked["decision"], "deny")
        self.assertIn("Tool-first", blocked["reason"])
        self.assertEqual(self.hook(gemini_before(timestamp="t6", tool_input={"command": "true"})), {})

    def test_new_prompt_starts_new_turn_for_same_input(self):
        for index in (1, 2):
            self.hook(gemini_before(timestamp=f"pre-{index}"))
            self.hook(gemini_after(timestamp=f"post-{index}", response={"error": "bad"}))
        self.assertEqual(self.hook(gemini_before(timestamp="pre-3"))["decision"], "deny")
        self.assertEqual(self.hook(gemini_prompt(prompt="try again", timestamp="t-new")), {})
        self.assertEqual(self.hook(gemini_before(timestamp="pre-4")), {})

    def test_successful_after_tool_resets_failure_streak(self):
        self.hook(gemini_before(timestamp="a1"))
        self.hook(gemini_after(timestamp="b1", response={"error": "bad"}))
        self.hook(gemini_before(timestamp="a2"))
        self.assertEqual(self.hook(gemini_after(timestamp="b2", response={"llmContent": "ok"})), {})
        self.hook(gemini_before(timestamp="a3"))
        self.hook(gemini_after(timestamp="b3", response={"error": "bad"}))
        self.hook(gemini_before(timestamp="a4"))
        notice = self.hook(gemini_after(timestamp="b4", response={"error": "bad"}))
        self.assertIn("Tool-first", notice["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.hook(gemini_before(timestamp="a5"))["decision"], "deny")

    def test_structured_status_failure_without_error_field_counts(self):
        self.hook(gemini_before(timestamp="s1"))
        self.hook(gemini_after(timestamp="s2", response={"structuredContent": {"ok": False}}))
        self.hook(gemini_before(timestamp="s3"))
        self.hook(gemini_after(timestamp="s4", response={"structuredContent": {"ok": False}}))
        self.assertEqual(self.hook(gemini_before(timestamp="s5"))["decision"], "deny")

    def test_duplicate_after_tool_event_is_not_double_counted(self):
        self.hook(gemini_before(timestamp="d1"))
        self.hook(gemini_after(timestamp="d2", response={"error": "bad"}))
        self.assertEqual(self.hook(gemini_after(timestamp="d2", response={"error": "bad"})), {})
        self.assertEqual(self.hook(gemini_before(timestamp="d3")), {})
        self.assertEqual(self.hook(gemini_after(timestamp="d4", response={"error": "bad"}))["hookSpecificOutput"]["hookEventName"],
                         "AfterTool")
        self.assertEqual(self.hook(gemini_before(timestamp="d5"))["decision"], "deny")

    def test_session_scope_used_when_before_agent_never_fired(self):
        for index in (1, 2):
            self.hook(gemini_before(timestamp=f"n-{index}"))
            self.hook(gemini_after(timestamp=f"m-{index}", response={"error": "bad"}))
        self.assertEqual(self.hook(gemini_before(timestamp="n-3"))["decision"], "deny")

    def test_max_calls_budget_per_turn(self):
        self.hook(gemini_prompt(timestamp="t0"))
        self.assertEqual(self.hook(gemini_before(timestamp="t1"), extra=("--max-calls", "1")), {})
        # The adapter process is recreated per hook; budgets are per turn, so use one shared state.
        second = self.hook(gemini_before(timestamp="t2", tool_input={"command": "other"}), extra=("--max-calls", "1"))
        self.assertEqual(second["decision"], "deny")
        self.assertIn("预算", second["reason"])
        self.assertEqual(self.hook(gemini_prompt(prompt="next", timestamp="t3")), {})
        self.assertEqual(self.hook(gemini_before(timestamp="t4"), extra=("--max-calls", "1")), {})


class CodexDelegateTests(unittest.TestCase):
    def test_codex_provider_uses_existing_store(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"

            def event(name, call, response=None):
                payload = {"hook_event_name": name, "session_id": "s", "turn_id": "t", "tool_use_id": call,
                           "tool_name": "Bash", "cwd": str(BASE), "tool_input": {"command": "false"}}
                if response is not None:
                    payload["tool_response"] = response
                return run_adapter("codex", state, payload)

            for call in ("c1", "c2"):
                self.assertEqual(event("PreToolUse", call), {})
                event("PostToolUse", call, {"exit_code": 7})
            blocked = event("PreToolUse", "c3")
            self.assertEqual(blocked["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertTrue((state / "codex-hooks.sqlite3").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
