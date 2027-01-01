from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first import (Engine, Policy, Session, ToolCatalog, ToolResult, ToolSpec,
                        Validation, validate_argument_schema, validate_arguments)
from tool_first.builtins import require_url
from tool_first.cli import create_engine, run_capability


def accept(arguments, data):
    return Validation(data == "complete")


class InputBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.engine = create_engine(state_dir=self.folder / "state")
        self.source = self.folder / "notes.txt"
        self.source.write_text("Actual fixture text.\n", encoding="utf-8")

    def test_missing_file_paths_return_input_error_before_verification(self):
        for capability in ("local_files", "text_read", "archive_inspect"):
            with self.subTest(capability=capability):
                result = run_capability(self.engine, capability, {})
                self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 0))
                self.assertFalse(any(event["event"] == "invoking" for event in result["events"]))

    def test_wrong_file_path_types_return_input_error_before_verification(self):
        for capability in ("local_files", "text_read", "archive_inspect"):
            for value in (123, True, None, [], {}):
                with self.subTest(capability=capability, value=value):
                    result = run_capability(self.engine, capability, {"path": value})
                    self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 0))

    def test_null_optional_limit_never_runs_text_handler(self):
        with patch("tool_first.builtins.read_text") as handler:
            result = run_capability(self.engine, "text_read", {"path": str(self.source), "max_bytes": None})
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 0))
        handler.assert_not_called()

    def test_null_encoding_never_runs_text_handler(self):
        result = run_capability(self.engine, "text_read", {"path": str(self.source), "encoding": None})
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 0))

    def test_unknown_real_suffix_still_requires_verification(self):
        path = self.folder / "report.docx"
        path.write_bytes(b"No registered validator for this format")
        result = run_capability(self.engine, "local_files", {"path": str(path)})
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_VERIFICATION", 0))

    def test_missing_output_is_an_input_error(self):
        result = run_capability(self.engine, "doc_generation", {"body": "Hello"})
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 0))

    def test_non_mapping_arguments_are_structured_input_errors(self):
        for arguments in (None, [], "arguments", 7):
            with self.subTest(arguments=arguments):
                result = self.engine.execute("test", arguments, accept, "accept-v1")
                self.assertEqual((result.status, result.attempts), ("NEEDS_INPUT", 0))

    def test_non_string_argument_names_are_structured_input_errors(self):
        result = self.engine.execute("test", {1: "a", "path": "b"}, accept, "accept-v1")
        self.assertEqual((result.status, result.attempts), ("NEEDS_INPUT", 0))

    def test_mixed_nested_dictionary_keys_do_not_crash_request_fingerprinting(self):
        result = run_capability(self.engine, "doc_generation", {
            "output": str(self.folder / "mixed.csv"), "rows": [{"a": 1, 7: 2}]})
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 0))

    def test_circular_arguments_return_input_error_without_handler_execution(self):
        arguments = {}
        arguments["self"] = arguments
        result = self.engine.execute("test", arguments, accept, "accept-v1")
        self.assertEqual((result.status, result.attempts), ("NEEDS_INPUT", 0))

    def test_schema_rejections_preserve_call_budget_and_provider_state(self):
        calls = []
        catalog = ToolCatalog()
        catalog.register(ToolSpec("typed", ("test",), handler=lambda arguments: calls.append(arguments) or ToolResult("complete"),
                                  argument_schema={"required": {"path": "string"}}))
        policy = Policy(max_calls=1, max_discoveries=2)
        session = Session(policy)
        engine = Engine(catalog, policy)
        invalid = engine.execute("test", {}, accept, "accept-v1", session=session)
        valid = engine.execute("test", {"path": "notes.txt"}, accept, "accept-v1", session=session)
        self.assertEqual((invalid.status, invalid.attempts, valid.status, session.calls),
                         ("NEEDS_INPUT", 0, "SUCCESS", 1))
        self.assertEqual(calls, [{"path": "notes.txt"}])
        self.assertFalse(any(state.blocked for state in session.monitor.states.values()))

    def test_schema_compatible_alternative_is_selected_without_running_incompatible_tool(self):
        calls = []
        catalog = ToolCatalog()
        catalog.register(ToolSpec("first", ("test",), priority=1,
                                  handler=lambda arguments: calls.append("first") or ToolResult("complete"),
                                  argument_schema={"required": {"url": "string"}}))
        catalog.register(ToolSpec("second", ("test",), priority=2,
                                  handler=lambda arguments: calls.append("second") or ToolResult("complete"),
                                  argument_schema={"required": {"path": "string"}}))
        result = Engine(catalog).execute("test", {"path": "notes.txt"}, accept, "accept-v1")
        self.assertEqual((result.status, result.tool_id, calls), ("SUCCESS", "second", ["second"]))

    def test_zero_text_limit_is_an_input_error_without_retries(self):
        result = run_capability(self.engine, "text_read", {"path": str(self.source), "max_bytes": 0})
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 1))


class CsvInputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.engine = create_engine(state_dir=self.folder / "state")

    def generate(self, rows, **extra):
        self.output = self.folder / "output.csv"
        return run_capability(self.engine, "doc_generation", {"output": str(self.output), "rows": rows, **extra})

    def assert_input_error(self, rows, **extra):
        result = self.generate(rows, **extra)
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 1))
        self.assertFalse(self.output.exists())
        self.assertFalse(any(event["event"] == "blocked" for event in result["events"]))

    def test_inconsistent_inferred_columns_return_input_error(self):
        self.assert_input_error([{"a": 1}, {"b": 2}])

    def test_scalar_first_row_returns_input_error(self):
        self.assert_input_error([7])

    def test_scalar_later_row_returns_input_error(self):
        self.assert_input_error([{"a": 1}, 7])

    def test_non_string_row_keys_return_input_error(self):
        self.assert_input_error([{7: "value"}])

    def test_duplicate_fieldnames_return_input_error(self):
        self.assert_input_error([{"a": 1}], fieldnames=["a", "a"])

    def test_non_string_fieldnames_return_input_error(self):
        self.assert_input_error([{"a": 1}], fieldnames=[7])

    def test_empty_rows_return_input_error(self):
        self.assert_input_error([])

    def test_explicit_columns_covering_all_rows_produce_verified_csv(self):
        result = self.generate([{"a": 1}, {"b": 2}], fieldnames=["a", "b"])
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(self.output.read_text(encoding="utf-8-sig"), "a,b\n1,\n,2\n")

    def test_null_fieldnames_are_rejected_before_handler(self):
        result = self.generate([{"a": 1}], fieldnames=None)
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 0))
        self.assertFalse(self.output.exists())


class SchemaContractTests(unittest.TestCase):
    def test_malformed_schemas_are_rejected_at_registration(self):
        schemas = [None, [], {"required": ["path"]}, {"optional": None},
                   {"required": {"path": "unknown"}}, {"required": {"path": ["string"]}},
                   {"required": {1: "string"}}, {"required": {"": "string"}},
                   {"required": {"path": "string"}, "optional": {"path": "string"}},
                   {"type": "object"}]
        for schema in schemas:
            with self.subTest(schema=schema):
                self.assertTrue(validate_argument_schema(schema))
                with self.assertRaises(ValueError):
                    ToolCatalog().register(ToolSpec("broken", ("test",),
                                                   handler=lambda arguments: ToolResult("complete"),
                                                   argument_schema=schema))

    def test_malformed_manifest_schema_returns_discovery_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tools.json"
            for schema in (None, [], {"required": ["path"]}):
                with self.subTest(schema=schema):
                    path.write_text(json.dumps({"tools": [{"id": "bad", "capabilities": ["test"],
                                                          "entrypoint": "missing:run", "argument_schema": schema}]}),
                                    encoding="utf-8")
                    result = Engine(ToolCatalog([path])).execute("test", {}, accept, "accept-v1")
                    self.assertEqual((result.status, result.attempts), ("DISCOVERY_FAILED", 0))

    def test_valid_schema_types_accept_expected_values_and_reject_null(self):
        values = {"string": "text", "integer": 4, "number": 2.5,
                  "boolean": True, "array": [], "object": {}}
        for kind, value in values.items():
            with self.subTest(kind=kind):
                schema = {"optional": {"value": kind}}
                self.assertEqual(validate_arguments(schema, {}), "")
                self.assertEqual(validate_arguments(schema, {"value": value}), "")
                self.assertTrue(validate_arguments(schema, {"value": None}))

    def test_non_finite_numbers_are_rejected(self):
        schema = {"required": {"timeout": "number"}}
        for value in (float("nan"), float("inf"), -float("inf"), True):
            with self.subTest(value=value):
                self.assertTrue(validate_arguments(schema, {"timeout": value}))

    def test_schema_changes_from_callback_are_reported_without_second_execution(self):
        calls = []
        discoveries = []
        def discover(capability):
            discoveries.append(capability)
            required = {"path": "string"} if len(discoveries) == 1 else {"path": "string", "limit": "integer"}
            return [ToolSpec("host", ("test",), argument_schema={"required": required},
                             handler=lambda arguments: calls.append(arguments) or ToolResult("complete"))]
        engine = Engine(ToolCatalog(discover_callback=discover))
        first = engine.execute("test", {"path": "notes.txt"}, accept, "accept-v1")
        second = engine.execute("test", {"path": "notes.txt"}, accept, "accept-v1")
        self.assertEqual((first.status, second.status, len(calls)), ("SUCCESS", "DISCOVERY_FAILED", 1))

    def test_in_place_callback_schema_changes_are_reported(self):
        tool = ToolSpec("host", ("test",), handler=lambda arguments: ToolResult("complete"),
                        argument_schema={"required": {"path": "string"}})
        engine = Engine(ToolCatalog(discover_callback=lambda capability: [tool]))
        self.assertEqual(engine.execute("test", {"path": "notes.txt"}, accept, "accept-v1").status, "SUCCESS")
        tool.argument_schema["required"]["limit"] = "integer"
        result = engine.execute("test", {"path": "notes.txt"}, accept, "accept-v1")
        self.assertEqual((result.status, result.attempts), ("DISCOVERY_FAILED", 0))

    def test_tool_definition_includes_independent_schema_copy(self):
        tool = ToolSpec("host", ("test",), handler=lambda arguments: ToolResult("complete"),
                        argument_schema={"required": {"path": "string"}})
        definition = tool.definition()
        definition["argument_schema"]["required"]["path"] = "integer"
        self.assertEqual(tool.argument_schema["required"]["path"], "string")


class UrlAndBudgetTests(unittest.TestCase):
    def test_malformed_urls_return_structured_input_errors_without_network(self):
        urls = ("http://[", "http://example.com:not-a-port/", "http://example.com:70000/",
                "ftp://example.com/", "http:///missing-host", "http://example.com/with space")
        with tempfile.TemporaryDirectory() as folder, patch("tool_first.builtins.socket.getaddrinfo") as resolve:
            engine = create_engine(state_dir=folder)
            for url in urls:
                with self.subTest(url=url):
                    result = run_capability(engine, "page_read", {"url": url})
                    self.assertEqual((result["status"], result["attempts"]), ("NEEDS_INPUT", 1))
            resolve.assert_not_called()

    def test_profile_tolerates_malformed_optional_url(self):
        value = Engine.profile("test", {"url": "http://["}, "")
        self.assertEqual(len(value), 64)

    def test_direct_url_validation_classifies_parse_errors(self):
        from tool_first import ToolError
        with self.assertRaises(ToolError) as caught:
            require_url({"url": "http://["})
        self.assertEqual(caught.exception.tag, "invalid_argument")

    def test_successful_cached_requests_preserve_discovery_budget(self):
        calls = []
        discoveries = []
        tool = ToolSpec("host", ("test",), handler=lambda arguments: calls.append(1) or ToolResult("complete"))
        def discover(capability):
            discoveries.append(capability)
            return [tool]
        policy = Policy(max_calls=8, max_discoveries=1)
        engine = Engine(ToolCatalog(discover_callback=discover), policy)
        session = Session(policy)
        outcomes = [engine.execute("test", {}, accept, "accept-v1", session=session) for _ in range(6)]
        self.assertEqual([outcome.status for outcome in outcomes], ["SUCCESS"] * 6)
        self.assertEqual((len(discoveries), session.discoveries, len(calls)), (1, 1, 6))
        self.assertTrue(any(event["event"] == "candidates_reused" for event in outcomes[-1].events))

    def test_reused_candidates_still_obey_task_call_budget(self):
        catalog = ToolCatalog()
        catalog.register(ToolSpec("host", ("test",), handler=lambda arguments: ToolResult("complete")))
        policy = Policy(max_calls=2, max_discoveries=1)
        engine = Engine(catalog, policy)
        session = Session(policy)
        statuses = [engine.execute("test", {}, accept, "accept-v1", session=session).status for _ in range(3)]
        self.assertEqual(statuses, ["SUCCESS", "SUCCESS", "BUDGET_EXHAUSTED"])

    def test_deadline_still_applies_to_cached_candidates(self):
        catalog = ToolCatalog()
        catalog.register(ToolSpec("host", ("test",), handler=lambda arguments: ToolResult("complete")))
        engine = Engine(catalog)
        session = Session()
        self.assertEqual(engine.execute("test", {}, accept, "accept-v1", session=session).status, "SUCCESS")
        session.started -= 100
        result = engine.execute("test", {}, accept, "accept-v1", session=session)
        self.assertEqual((result.status, result.attempts), ("BUDGET_EXHAUSTED", 0))

    def test_invalid_policy_values_are_rejected(self):
        for values in ({"max_calls": True}, {"max_discoveries": 1.5}, {"deadline_seconds": float("nan")},
                       {"deadline_seconds": float("inf")}, {"memory_ttl_seconds": float("inf")}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                Policy(**values)

    def test_cli_malformed_url_returns_json_and_execution_exit_code(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            arguments = folder / "args.json"
            arguments.write_text(json.dumps({"url": "http://["}), encoding="utf-8")
            completed = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "scripts/agent_loop.py"),
                                        "run", "--capability", "page_read", "--args", str(arguments),
                                        "--state-dir", str(folder / "state")],
                                       capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(completed.returncode, 2)
            self.assertEqual(json.loads(completed.stdout)["status"], "NEEDS_INPUT")
            self.assertEqual(completed.stderr, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
