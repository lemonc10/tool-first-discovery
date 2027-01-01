from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from host_integration_demo import LocalExampleHost, create_host_engine, run_demo
from tool_first import ToolError, Validation


class HostIntegrationTests(unittest.TestCase):
    def test_local_host_executes_fallback_and_shares_state_and_budget(self):
        report = run_demo()
        self.assertEqual(report["statuses"], ["SUCCESS", "SUCCESS", "BUDGET_EXHAUSTED"])
        self.assertEqual(report["host_calls"], ["host.primary", "host.fallback", "host.fallback"])
        self.assertEqual((report["task_calls"], report["task_discoveries"]), (3, 2))
        self.assertEqual([result["attempts"] for result in report["results"]], [2, 1, 0])
        self.assertTrue(report["results"][0]["data"]["text"])
        self.assertEqual(report["results"][0]["data"], report["results"][1]["data"])

    def test_invalid_arguments_do_not_invoke_the_host(self):
        host = LocalExampleHost()
        result = create_host_engine(host).execute("example_read", {}, lambda arguments, data: Validation(True), "v1")
        self.assertEqual((result.status, result.attempts), ("NEEDS_INPUT", 0))
        self.assertEqual(host.calls, [])

    def test_host_permission_failure_stops_before_alternative(self):
        class PermissionHost(LocalExampleHost):
            def invoke(self, tool_id, arguments):
                self.calls.append(tool_id)
                raise ToolError("permission", "The host requires authorization")

        host = PermissionHost()
        result = create_host_engine(host).execute(
            "example_read", {"path": "unused.txt"}, lambda arguments, data: Validation(True), "v1",
        )
        self.assertEqual((result.status, result.attempts), ("NEEDS_AUTHORIZATION", 1))
        self.assertEqual(host.calls, ["host.primary"])

    def test_successful_host_reply_still_requires_validation(self):
        class IncorrectHost(LocalExampleHost):
            def invoke(self, tool_id, arguments):
                self.calls.append(tool_id)
                return {"text": "incomplete"}

        host = IncorrectHost()
        result = create_host_engine(host).execute(
            "example_read", {"path": "unused.txt"},
            lambda arguments, data: Validation(data.get("text") == "complete"), "complete-v1",
        )
        self.assertEqual((result.status, result.attempts), ("BLOCKED", 4))
        self.assertEqual(host.calls, ["host.primary", "host.primary", "host.fallback", "host.fallback"])

    def test_host_event_sink_observes_execution_and_verification(self):
        host = LocalExampleHost()
        events = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.txt"
            path.write_text("complete", encoding="utf-8")
            result = create_host_engine(host, event_sink=events.append).execute(
                "example_read", {"path": str(path)},
                lambda arguments, data: Validation(data.get("text") == "complete"), "complete-v1",
            )
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(events, result.events)
        self.assertTrue(any(event["event"] == "blocked" and event["tool_id"] == "host.primary" for event in events))
        self.assertTrue(any(event["event"] == "validated" and event["accepted"] for event in events))
        self.assertEqual(events[-1]["status"], "SUCCESS")

    def test_host_demo_runs_as_standalone_json_command(self):
        completed = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(BASE / "scripts/host_integration_demo.py")],
            capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(json.loads(completed.stdout)["statuses"], ["SUCCESS", "SUCCESS", "BUDGET_EXHAUSTED"])
        self.assertEqual(completed.stderr, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
