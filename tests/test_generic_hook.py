from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]


class GenericHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"

    def invoke(self, payload, *, host="fixture", flags=(), workspace=BASE):
        command = [sys.executable, "-X", "utf8", "-B", str(BASE / "scripts" / "hook_adapter.py"),
                   "--provider", "generic", "--host-id", host, "--workspace-root", str(workspace),
                   "--state-dir", str(self.state), *flags]
        result = subprocess.run(command, input=json.dumps(payload), capture_output=True, text=True,
                                encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def event(self, event, call, *, outcome=None, **extra):
        payload = {"event": event, "session_id": "session-1", "turn_id": "turn-1", "call_id": call,
                   "tool_name": "read_document", "tool_input": {"path": "document.txt"}, "cwd": str(BASE)}
        if outcome is not None:
            payload["outcome"] = outcome
        payload.update(extra)
        return payload

    def failure(self, call, **kwargs):
        self.assertEqual(self.invoke(self.event("pre", call), **kwargs), {"decision": "allow"})
        return self.invoke(self.event("post", call, outcome="failure"), **kwargs)

    def test_two_failures_deny_third_and_changed_parameters_are_allowed(self):
        self.failure("one")
        self.failure("two")
        self.assertEqual(self.invoke(self.event("pre", "three"))["decision"], "deny")
        self.assertEqual(self.invoke(self.event("pre", "four", tool_input={"path": "fixed.txt"})), {"decision": "allow"})

    def test_new_turn_reassesses_the_same_request(self):
        self.failure("one")
        self.failure("two")
        self.assertEqual(self.invoke(self.event("pre", "three", turn_id="turn-2")), {"decision": "allow"})

    def test_host_namespaces_are_isolated_even_with_identical_session_ids(self):
        self.failure("one", host="host-a")
        self.failure("two", host="host-a")
        self.assertEqual(self.invoke(self.event("pre", "three"), host="host-a")["decision"], "deny")
        self.assertEqual(self.invoke(self.event("pre", "three"), host="host-b"), {"decision": "allow"})

    def test_reset_is_limited_to_the_selected_host(self):
        for host in ("host-a", "host-b"):
            self.failure("one", host=host)
            self.failure("two", host=host)
        self.invoke({}, host="host-a", flags=("--reset",))
        self.assertEqual(self.invoke(self.event("pre", "three"), host="host-a"), {"decision": "allow"})
        self.assertEqual(self.invoke(self.event("pre", "three"), host="host-b")["decision"], "deny")

    def test_duplicate_completed_events_are_counted_once(self):
        self.failure("one")
        self.invoke(self.event("post", "one", outcome="failure"))
        status = self.invoke({}, flags=("--status",))
        self.assertEqual(status["results"], {"failure": 1})
        self.assertEqual(self.invoke(self.event("pre", "two")), {"decision": "allow"})

    def test_unpaired_post_does_not_count_a_failure(self):
        self.invoke(self.event("post", "unknown-call", outcome="failure"))
        self.assertEqual(self.invoke({}, flags=("--status",))["results"], {})

    def test_mismatched_post_identity_does_not_complete_the_pending_call(self):
        self.invoke(self.event("pre", "one"))
        self.invoke(self.event("post", "one", outcome="failure", turn_id="wrong-turn"))
        self.assertEqual(self.invoke({}, flags=("--status",))["results"], {})
        self.invoke(self.event("post", "one", outcome="failure"))
        self.assertEqual(self.invoke({}, flags=("--status",))["results"], {"failure": 1})

    def test_cancelled_and_unknown_outcomes_do_not_count_as_failures(self):
        for outcome in ("unknown", "cancelled"):
            self.invoke(self.event("pre", outcome))
            self.invoke(self.event("post", outcome, outcome=outcome))
        self.assertEqual(self.invoke({}, flags=("--status",))["blocked_requests"], 0)
        self.assertEqual(self.invoke(self.event("pre", "three")), {"decision": "allow"})

    def test_success_clears_an_unblocked_failure_streak(self):
        self.failure("one")
        self.invoke(self.event("pre", "two"))
        self.invoke(self.event("post", "two", outcome="success"))
        self.failure("three")
        self.assertEqual(self.invoke(self.event("pre", "four")), {"decision": "allow"})

    def test_input_and_output_text_do_not_supply_an_outcome(self):
        payload = self.event("post", "one")
        payload["tool_response"] = {"text": "success", "isError": False}
        result = self.invoke(payload)
        self.assertEqual(result["decision"], "allow")
        self.assertEqual(result["guard_status"], "unavailable")
        self.assertFalse(self.state.exists())

    def test_outside_scope_does_not_create_state(self):
        result = self.invoke(self.event("pre", "one", cwd=str(self.root)))
        self.assertEqual(result, {"decision": "allow"})
        self.assertFalse(self.state.exists())

    def test_max_calls_budget_is_optional_and_persists_across_processes(self):
        self.assertEqual(self.invoke(self.event("pre", "one"), flags=("--max-calls", "1")), {"decision": "allow"})
        result = self.invoke(self.event("pre", "two", tool_input={}), flags=("--max-calls", "1"))
        self.assertEqual(result["decision"], "deny")

    def test_no_tool_or_host_text_is_persisted(self):
        marker = "private-secret-93801"
        extra = {"tool_name": marker, "tool_input": {"value": marker}, "session_id": marker}
        self.invoke(self.event("pre", "one", **extra), host=marker)
        self.invoke(self.event("post", "one", outcome="failure", **extra), host=marker)
        for path in self.state.rglob("*"):
            self.assertNotIn(marker, path.name)
            if path.is_file():
                self.assertNotIn(marker.encode(), path.read_bytes())

    def test_missing_host_id_is_a_configuration_error(self):
        result = subprocess.run([sys.executable, "-X", "utf8", "-B", str(BASE / "scripts" / "hook_adapter.py"),
                                 "--provider", "generic", "--state-dir", str(self.state), "--workspace-root", str(BASE)],
                                input="{}", capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.state.exists())

    def test_real_demo_host_skips_the_blocked_read_and_accepts_fixed_input(self):
        completed = subprocess.run([sys.executable, "-X", "utf8", "-B", str(BASE / "scripts" / "generic_host_demo.py")],
                                   capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertTrue(result["verified"])
        self.assertFalse(result["third_call_executed"])
        self.assertEqual(result["actual_tool_executions"], ["one", "two", "fixed", "next-turn"])
        self.assertEqual(result["results"][3]["content"], "Verified local document")


if __name__ == "__main__":
    unittest.main(verbosity=2)
