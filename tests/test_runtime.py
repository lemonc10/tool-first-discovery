from __future__ import annotations

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first import Engine, MemoryStore, Policy, Session, ToolCatalog, ToolError, ToolResult, ToolSpec, Validation
from tool_first.builtins import _GuardedRedirectHandler, find_browser, host_is_public, require_url
from tool_first.capabilities import detect, normalize_available
from tool_first.cli import check_history, create_engine, run_capability
from tool_first.core import ProgressMonitor
from tool_first.validators import validate_archive, validate_document, validate_page, validator_for


def accept(arguments, data):
    return Validation(data == "complete", "Expected task result")


def registered(*handlers):
    catalog = ToolCatalog()
    for index, handler in enumerate(handlers):
        catalog.register(ToolSpec(f"tool.{index}", ("test",), priority=index, handler=handler))
    return catalog


def failing(calls, tag="transient"):
    def execute(arguments):
        calls.append(arguments)
        raise ToolError(tag, "Observed failure")
    return execute


class RuntimeTests(unittest.TestCase):
    def run_engine(self, catalog, **kwargs):
        return Engine(catalog, **kwargs).execute("test", {}, accept, "expected-result-v1")

    def test_registered_handler_really_executes(self):
        calls = []
        def handler(arguments):
            calls.append(arguments)
            return ToolResult("complete")
        result = self.run_engine(registered(handler))
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(len(calls), 1)

    def test_missing_capability_never_executes(self):
        result = self.run_engine(ToolCatalog())
        self.assertEqual((result.status, result.attempts), ("NEEDS_CAPABILITY", 0))

    def test_no_validator_does_not_claim_success_or_execute(self):
        calls = []
        result = Engine(registered(failing(calls))).execute("test", {})
        self.assertEqual(result.status, "NEEDS_VERIFICATION")
        self.assertEqual(calls, [])

    def test_blocked_tool_does_not_fall_through(self):
        calls = []
        result = self.run_engine(registered(failing(calls)))
        self.assertEqual(result.status, "BLOCKED")
        self.assertEqual(len(calls), 2)

    def test_already_loaded_alternative_is_used(self):
        primary = []
        secondary = []
        def alternative(arguments):
            secondary.append(arguments)
            return ToolResult("complete")
        result = self.run_engine(registered(failing(primary), alternative))
        self.assertEqual((result.status, result.tool_id), ("SUCCESS", "tool.1"))
        self.assertEqual((len(primary), len(secondary)), (2, 1))

    def test_failed_alternative_never_reenables_original(self):
        primary, secondary = [], []
        result = self.run_engine(registered(failing(primary), failing(secondary)))
        self.assertEqual(result.status, "BLOCKED")
        self.assertEqual((len(primary), len(secondary)), (2, 2))
        self.assertEqual([event["tool_id"] for event in result.events if event["event"] == "blocked"], ["tool.0", "tool.1"])

    def test_ok_flag_with_wrong_output_fails_validation(self):
        result = self.run_engine(registered(lambda arguments: ToolResult("incorrect")))
        self.assertEqual((result.status, result.attempts), ("BLOCKED", 2))

    def test_invalid_arguments_return_input_request(self):
        primary, secondary = [], []
        result = self.run_engine(registered(failing(primary, "invalid_argument"), failing(secondary)))
        self.assertEqual(result.status, "NEEDS_INPUT")
        self.assertEqual((len(primary), len(secondary)), (1, 0))

    def test_authorization_error_preserves_boundary(self):
        primary, secondary = [], []
        result = self.run_engine(registered(failing(primary, "permission"), failing(secondary)))
        self.assertEqual(result.status, "NEEDS_AUTHORIZATION")
        self.assertEqual((len(primary), len(secondary)), (1, 0))

    def test_novel_progress_allows_bounded_exploration(self):
        calls = []
        def handler(arguments):
            calls.append(arguments)
            raise ToolError("transient", "New evidence", str(len(calls)))
        result = self.run_engine(registered(handler, lambda arguments: ToolResult("complete")))
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(len(calls), 4)

    def test_repeated_invalid_output_eventually_stops(self):
        calls = []
        def handler(arguments):
            calls.append(arguments)
            return ToolResult("unchanged")
        validator = lambda arguments, data: Validation(False, "Still incomplete", "same-observation")
        result = Engine(registered(handler)).execute("test", {}, validator, "stagnation-v1")
        self.assertEqual((result.status, len(calls)), ("BLOCKED", 3))

    def test_call_budget_is_enforced(self):
        calls = []
        result = self.run_engine(registered(failing(calls)), policy=Policy(max_calls=1))
        self.assertEqual((result.status, len(calls)), ("BUDGET_EXHAUSTED", 1))

    def test_discovery_budget_is_enforced(self):
        primary, secondary = [], []
        result = self.run_engine(registered(failing(primary), failing(secondary)), policy=Policy(max_discoveries=1))
        self.assertEqual((result.status, len(primary), len(secondary)), ("BUDGET_EXHAUSTED", 2, 0))

    def test_deadline_applies_to_validation(self):
        def slow_validation(arguments, data):
            time.sleep(0.03)
            return Validation(True)
        result = Engine(registered(lambda arguments: ToolResult("complete")),
                        policy=Policy(deadline_seconds=0.01)).execute("test", {}, slow_validation, "slow-v1")
        self.assertEqual(result.status, "BUDGET_EXHAUSTED")

    def test_validator_failure_cannot_become_success(self):
        def validator(arguments, data):
            raise RuntimeError("Verifier unavailable")
        result = Engine(registered(lambda arguments: ToolResult("complete"))).execute("test", {}, validator, "broken-v1")
        self.assertEqual(result.status, "VERIFICATION_FAILED")

    def test_discovery_can_find_a_new_provider_after_failure(self):
        primary = ToolSpec("primary", ("test",), handler=lambda arguments: ToolResult(ok=False, error_tag="missing_data"))
        alternative = ToolSpec("alternative", ("test",), priority=200, handler=lambda arguments: ToolResult("complete"))
        discoveries = []
        def discover(capability):
            discoveries.append(capability)
            return [primary] if len(discoveries) == 1 else [primary, alternative]
        result = self.run_engine(ToolCatalog(discover_callback=discover))
        self.assertEqual((result.status, result.tool_id, len(discoveries)), ("SUCCESS", "alternative", 2))

    def test_event_sink_failure_does_not_abort_work(self):
        def broken_sink(event):
            raise OSError("Log target unavailable")
        result = self.run_engine(registered(lambda arguments: ToolResult("complete")), event_sink=broken_sink)
        self.assertEqual(result.status, "SUCCESS")
        self.assertTrue(any(event["event"] == "event_sink_error" for event in result.events))

    def test_duplicate_tool_ids_are_rejected(self):
        catalog = registered(lambda arguments: ToolResult("complete"))
        with self.assertRaises(ValueError):
            catalog.register(ToolSpec("tool.0", ("test",), handler=lambda arguments: ToolResult("other")))

    def test_same_task_cannot_reset_blocked_provider_by_calling_again(self):
        calls = []
        engine = Engine(registered(failing(calls)))
        session = Session()
        first = engine.execute("test", {}, accept, "expected-v1", session=session)
        second = engine.execute("test", {}, accept, "expected-v1", session=session)
        self.assertEqual((first.status, second.status, len(calls), second.attempts), ("BLOCKED", "BLOCKED", 2, 0))

    def test_task_budget_is_shared_between_model_turns(self):
        engine = Engine(registered(lambda arguments: ToolResult("complete")))
        session = Session(Policy(max_calls=1))
        first = engine.execute("test", {"step": 1}, accept, "expected-v1", session=session)
        second = engine.execute("test", {"step": 2}, accept, "expected-v1", session=session)
        self.assertEqual((first.status, second.status, second.attempts), ("SUCCESS", "BUDGET_EXHAUSTED", 0))

    def test_new_task_can_recheck_previously_failed_provider(self):
        calls = []
        engine = Engine(registered(failing(calls)))
        engine.execute("test", {}, accept, "expected-v1", session=Session())
        engine.execute("test", {}, accept, "expected-v1", session=Session())
        self.assertEqual(len(calls), 4)

    def test_relative_file_plugin_is_discovered_and_executed(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "provider.py").write_text('from tool_first import ToolResult\ndef run(arguments):\n    return ToolResult("complete")\n', encoding="utf-8")
            (folder / "tools.json").write_text(json.dumps({"tools": [{"id": "local.plugin", "capabilities": ["test"], "entrypoint": "./provider.py:run"}]}), encoding="utf-8")
            result = self.run_engine(ToolCatalog([folder]))
            self.assertEqual((result.status, result.tool_id), ("SUCCESS", "local.plugin"))

    def test_new_manifest_is_discovered_during_the_task(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "alternative.py").write_text('from tool_first import ToolResult\ndef run(arguments):\n    return ToolResult("complete")\n', encoding="utf-8")
            catalog = ToolCatalog([folder])
            def primary(arguments):
                (folder / "discovered.json").write_text(json.dumps({"tools": [{"id": "new.provider", "capabilities": ["test"], "entrypoint": "./alternative.py:run"}]}), encoding="utf-8")
                raise ToolError("missing_data", "Try the newly available provider")
            catalog.register(ToolSpec("initial", ("test",), handler=primary))
            result = self.run_engine(catalog)
            self.assertEqual((result.status, result.tool_id), ("SUCCESS", "new.provider"))


class MemoryTests(unittest.TestCase):
    def test_only_verified_provider_is_reused_and_revalidated(self):
        with tempfile.TemporaryDirectory() as folder:
            primary, alternative = [], []
            def success(arguments):
                alternative.append(arguments)
                return ToolResult("complete")
            catalog = registered(failing(primary), success)
            engine = Engine(catalog, memory=MemoryStore(Path(folder) / "memory.sqlite3"))
            first = engine.execute("test", {}, accept, "expected-v1")
            second = engine.execute("test", {}, accept, "expected-v1")
            self.assertEqual((first.status, second.status), ("SUCCESS", "SUCCESS"))
            self.assertEqual((len(primary), len(alternative)), (2, 2))
            self.assertEqual(second.attempts, 1)
            self.assertTrue(any(event["event"] == "validated" for event in second.events))
            self.assertTrue(any(event.get("from_memory") for event in second.events))

    def test_provider_version_change_invalidates_recipe(self):
        with tempfile.TemporaryDirectory() as folder:
            catalog = registered(lambda arguments: ToolResult("complete"))
            memory = MemoryStore(Path(folder) / "memory.sqlite3")
            engine = Engine(catalog, memory=memory)
            engine.execute("test", {}, accept, "expected-v1")
            catalog.tools["tool.0"].version = "2"
            second = engine.execute("test", {}, accept, "expected-v1")
            self.assertFalse(next(event for event in second.events if event["event"] == "selected")["from_memory"])

    def test_validator_version_change_invalidates_recipe(self):
        with tempfile.TemporaryDirectory() as folder:
            catalog = registered(lambda arguments: ToolResult("complete"))
            engine = Engine(catalog, memory=MemoryStore(Path(folder) / "memory.sqlite3"))
            engine.execute("test", {}, accept, "expected-v1")
            second = engine.execute("test", {}, accept, "expected-v2")
            self.assertFalse(next(event for event in second.events if event["event"] == "selected")["from_memory"])

    def test_expired_recipe_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            memory = MemoryStore(Path(folder) / "memory.sqlite3")
            tool = ToolSpec("provider", ("test",), handler=lambda arguments: ToolResult("complete"))
            memory.remember("profile", tool, "validator")
            with closing(sqlite3.connect(memory.path)) as connection, connection:
                connection.execute("UPDATE recipes SET verified=0")
            self.assertEqual(memory.preferred("profile", "validator", [tool], 60), [])

    def test_corrupted_optional_memory_does_not_block_execution(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "broken.sqlite3"
            path.write_text("Not a database", encoding="utf-8")
            result = Engine(registered(lambda arguments: ToolResult("complete")), memory=MemoryStore(path)).execute("test", {}, accept, "expected-v1")
            self.assertEqual(result.status, "SUCCESS")
            self.assertTrue(any(event["event"] == "memory_unavailable" for event in result.events))


class CapabilityAndHistoryTests(unittest.TestCase):
    def test_bare_url_requires_page_read(self):
        result = detect("https://example.com/guide", available=set())
        self.assertEqual(result["decision"], "DISCOVER_AND_LOAD")
        self.assertIn("page_read", [row["id"] for row in result["gaps"]])

    def test_lowercase_excel_is_recognized(self):
        self.assertIn("doc_generation", [row["id"] for row in detect("做成excel")["required_capabilities"]])

    def test_attachment_supplies_context_for_short_request(self):
        result = detect("这个", attachments=["tool-first-skill.zip"])
        self.assertIn("local_files", [row["id"] for row in result["required_capabilities"]])

    def test_unknown_task_does_not_claim_ready(self):
        self.assertEqual(detect("这个", available=set())["decision"], "NEEDS_ASSESSMENT")

    def test_available_provider_maps_to_its_capabilities(self):
        available = normalize_available([{"id": "provider.alt", "capabilities": ["page_read"]}])
        self.assertEqual(detect("https://example.com/guide", available)["decision"], "READY")

    def test_success_clears_historical_error(self):
        result = check_history([{"capability": "code_exec", "ok": False, "error_tag": "permission"},
                                {"capability": "code_exec", "ok": True}])
        self.assertEqual((result["consecutive_failures"], result["error_tag"], result["decision"]), (0, "", "CONTINUE"))

    def test_interleaved_capabilities_keep_independent_counts(self):
        result = check_history([{"capability": "code_exec", "ok": False, "error_tag": "transient"},
                                {"capability": "doc_generation", "ok": True},
                                {"capability": "code_exec", "ok": False, "error_tag": "transient"}])
        self.assertEqual((result["consecutive_failures"], result["decision"]), (2, "STOP_RETRY_AND_DISCOVER"))

    def test_switch_does_not_clear_blocked_provider(self):
        monitor = ProgressMonitor(Policy())
        monitor.record("old", False, "missing_data")
        monitor.record("new", True)
        self.assertTrue(monitor.states["old"].blocked)


class RegressionTests(unittest.TestCase):
    def test_success_resets_attempt_budget_for_same_request(self):
        calls = []
        def flaky(arguments):
            calls.append(1)
            if len(calls) <= 3:
                return ToolResult("complete")
            raise ToolError("transient", "blip")
        policy = Policy(max_calls=50, max_discoveries=50, max_attempts_per_tool=4, stagnation_limit=10)
        engine = Engine(registered(flaky), policy=policy)
        session = Session(policy)
        for _ in range(3):
            self.assertEqual(engine.execute("test", {}, accept, "expected-v1", session=session).status, "SUCCESS")
        failed = engine.execute("test", {}, accept, "expected-v1", session=session)
        self.assertEqual((failed.status, len(calls)), ("BLOCKED", 7))

    def test_blocked_request_stays_blocked_after_discovery_budget_is_spent(self):
        calls = []
        def always_fail(arguments):
            calls.append(1)
            raise ToolError("transient", "nope")
        engine = Engine(registered(always_fail))
        session = Session(Policy(max_discoveries=3))
        statuses = [engine.execute("test", {}, accept, "expected-v1", session=session).status for _ in range(3)]
        self.assertEqual(statuses, ["BLOCKED", "BLOCKED", "BLOCKED"])
        self.assertEqual(len(calls), 2)

    def test_malformed_argument_fields_do_not_crash_profile(self):
        calls = []
        def handler(arguments):
            calls.append(arguments)
            return ToolResult("complete")
        result = Engine(registered(handler)).execute("test", {"url": 123, "path": 456, "output": None}, accept, "expected-v1")
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(calls, [{"url": 123, "path": 456, "output": None}])

    def test_schema_rejects_bad_arguments_before_handler_runs(self):
        calls = []
        def handler(arguments):
            calls.append(arguments)
            return ToolResult("complete")
        catalog = ToolCatalog()
        catalog.register(ToolSpec("typed", ("test",), handler=handler,
                                  argument_schema={"required": {"path": "string"},
                                                   "optional": {"limit": "integer"}}))
        wrong_type = Engine(catalog).execute("test", {"path": 123}, accept, "expected-v1")
        missing = Engine(catalog).execute("test", {}, accept, "expected-v1")
        boolean = Engine(catalog).execute("test", {"path": "a.txt", "limit": True}, accept, "expected-v1")
        self.assertEqual((wrong_type.status, wrong_type.attempts, missing.status, boolean.status),
                         ("NEEDS_INPUT", 0, "NEEDS_INPUT", "NEEDS_INPUT"))
        self.assertEqual(calls, [])

    def test_handler_internal_error_is_not_reported_as_input_error(self):
        def broken(arguments):
            raise ValueError("internal parser bug")
        result = Engine(registered(broken)).execute("test", {}, accept, "expected-v1")
        tags = {event.get("error_tag") for event in result.events if event["event"] == "result"}
        self.assertEqual((result.status, tags), ("BLOCKED", {"tool_error"}))

    def test_unknown_format_has_no_default_validator(self):
        self.assertEqual(validator_for("local_files", {"path": "report.docx"}), (None, ""))
        self.assertEqual(validator_for("local_files", {"path": "notes.md"})[1], "text-content-v1")
        self.assertEqual(validator_for("archive_inspect", {"path": "bundle.zip"})[1], "zip-inventory-v1")
        self.assertEqual(validator_for("page_read", {"url": "https://example.com"})[1], "page-body-v1")

    def test_custom_binary_provider_without_validator_needs_verification(self):
        catalog = ToolCatalog()
        catalog.register(ToolSpec("local.docx", ("local_files",),
                                  handler=lambda arguments: ToolResult({"path": arguments["path"], "text": "", "sha256": ""})))
        validator, validator_id = validator_for("local_files", {"path": "report.docx"})
        result = Engine(catalog).execute("local_files", {"path": "report.docx"}, validator, validator_id)
        self.assertEqual((result.status, result.attempts), ("NEEDS_VERIFICATION", 0))

    def test_private_network_targets_require_explicit_permission(self):
        for url in ("http://127.0.0.1/", "http://10.0.0.8/admin", "http://169.254.169.254/latest/meta-data",
                    "http://192.168.1.1/", "http://[::1]/"):
            with self.assertRaises(ToolError) as context:
                require_url({"url": url})
            self.assertEqual(context.exception.tag, "permission")
        self.assertEqual(require_url({"url": "http://127.0.0.1/", "allow_private": True}), "http://127.0.0.1/")
        self.assertTrue(host_is_public("8.8.8.8"))
        self.assertFalse(host_is_public("192.168.1.1"))

    def test_redirect_to_private_address_is_blocked(self):
        handler = _GuardedRedirectHandler(lambda host: False)
        with self.assertRaises(ToolError) as context:
            handler.redirect_request(None, None, 302, "Found", {}, "http://10.0.0.1/secret")
        self.assertEqual(context.exception.tag, "permission")


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.engine = create_engine(state_dir=self.folder / "state")

    def make_zip(self, entries):
        path = self.folder / "input.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for name, content in entries.items():
                archive.writestr(name, content)
        return path

    def test_real_zip_inventory_and_extraction(self):
        source = self.make_zip({"folder/notes.txt": "测试内容", "data.json": '{"ok": true}'})
        destination = self.folder / "extracted"
        result = run_capability(self.engine, "archive_inspect", {"path": str(source), "extract_to": str(destination)})
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["data"]["file_count"], 2)
        self.assertEqual((destination / "folder" / "notes.txt").read_text(encoding="utf-8"), "测试内容")

    def test_zip_traversal_is_rejected_before_writing(self):
        source = self.make_zip({"../outside.txt": "unwanted"})
        result = run_capability(self.engine, "archive_inspect", {"path": str(source), "extract_to": str(self.folder / "target")})
        self.assertEqual(result["status"], "BLOCKED")
        self.assertFalse((self.folder / "outside.txt").exists())

    def test_existing_extraction_file_is_preserved(self):
        source = self.make_zip({"notes.txt": "new"})
        destination = self.folder / "target"
        destination.mkdir()
        (destination / "notes.txt").write_text("original", encoding="utf-8")
        result = run_capability(self.engine, "archive_inspect", {"path": str(source), "extract_to": str(destination)})
        self.assertEqual(result["status"], "NEEDS_INPUT")
        self.assertEqual((destination / "notes.txt").read_text(), "original")

    def test_duplicate_normalized_zip_paths_are_rejected_before_writing(self):
        source = self.make_zip({"folder//notes.txt": "first", "folder/notes.txt": "second"})
        destination = self.folder / "target"
        result = run_capability(self.engine, "archive_inspect", {"path": str(source), "extract_to": str(destination)})
        self.assertEqual(result["status"], "BLOCKED")
        self.assertFalse(destination.exists())

    def test_invalid_zip_is_not_reported_success(self):
        source = self.folder / "broken.zip"
        source.write_bytes(b"not a zip archive")
        self.assertEqual(run_capability(self.engine, "archive_inspect", {"path": str(source)})["status"], "BLOCKED")

    def test_fabricated_archive_inventory_fails_validation(self):
        source = self.make_zip({"notes.txt": "content"})
        self.assertFalse(validate_archive({"path": str(source)}, {"entries": [], "sha256": "fake"}).accepted)

    def test_text_read_returns_actual_file(self):
        path = self.folder / "notes.md"
        path.write_text("真实文本", encoding="utf-8")
        result = run_capability(self.engine, "text_read", {"path": str(path)})
        self.assertEqual((result["status"], result["data"]["text"]), ("SUCCESS", "真实文本"))

    def test_markdown_document_matches_requested_content(self):
        output = self.folder / "result.md"
        result = run_capability(self.engine, "doc_generation", {"output": str(output), "title": "标题", "body": "正文"})
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(output.read_text(encoding="utf-8"), "标题\n\n正文\n")

    def test_csv_writer_is_selected_for_csv_output(self):
        output = self.folder / "result.csv"
        result = run_capability(self.engine, "doc_generation", {"output": str(output), "rows": [{"名称": "样本", "数值": 3}]})
        self.assertEqual((result["status"], result["tool_id"]), ("SUCCESS", "document.csv"))

    def test_existing_different_document_is_preserved(self):
        output = self.folder / "result.md"
        output.write_text("original", encoding="utf-8")
        result = run_capability(self.engine, "doc_generation", {"output": str(output), "body": "new"})
        self.assertEqual(result["status"], "NEEDS_INPUT")
        self.assertEqual(output.read_text(), "original")

    def test_unsupported_document_format_has_no_fake_provider(self):
        result = run_capability(self.engine, "doc_generation", {"output": str(self.folder / "result.docx"), "body": "text"})
        self.assertEqual((result["status"], result["attempts"]), ("NEEDS_CAPABILITY", 0))

    def test_legacy_history_command_uses_shared_logic(self):
        path = self.folder / "history.json"
        path.write_text(json.dumps([{"capability": "page_read", "ok": False, "error_tag": "permission"},
                                    {"capability": "page_read", "ok": True}]), encoding="utf-8")
        completed = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "scripts" / "check_stuck.py"),
                                    "--history", str(path), "--json"], capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
        self.assertEqual(json.loads(completed.stdout)["decision"], "CONTINUE")


STATIC_TEXT = "This is the complete body of a local test page. " * 6
DYNAMIC_TEXT = "The browser rendered this verified dynamic content. " * 6


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/auth":
            self.send_response(401)
            self.end_headers()
            return
        if self.path == "/dynamic":
            body = '<html><head><title>Dynamic fixture</title></head><body><div id="root"></div><script>document.getElementById("root").textContent=' + json.dumps(DYNAMIC_TEXT) + ';</script></body></html>'
        else:
            body = "<html><head><title>Static fixture</title></head><body><p>" + STATIC_TEXT + "</p></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, *args):
        pass


class PageIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_real_http_page_is_read_and_verified(self):
        with tempfile.TemporaryDirectory() as folder:
            result = run_capability(create_engine(state_dir=folder), "page_read",
                                    {"url": self.url + "/static", "required_text": STATIC_TEXT.strip(), "allow_private": True})
            self.assertEqual((result["status"], result["tool_id"]), ("SUCCESS", "page.http"))

    def test_loopback_page_read_requires_explicit_permission(self):
        with tempfile.TemporaryDirectory() as folder:
            result = run_capability(create_engine(state_dir=folder), "page_read", {"url": self.url + "/static"})
            self.assertEqual((result["status"], result["tool_id"], result["attempts"]),
                             ("NEEDS_AUTHORIZATION", "page.http", 1))
            self.assertEqual(result["events"][-2]["error_tag"], "permission")

    def test_page_read_rejects_non_string_url_without_crashing(self):
        with tempfile.TemporaryDirectory() as folder:
            result = run_capability(create_engine(state_dir=folder), "page_read", {"url": 123})
            self.assertEqual(result["status"], "NEEDS_INPUT")

    @unittest.skipUnless(find_browser(), "No installed Chromium browser")
    def test_empty_http_body_switches_to_real_browser(self):
        with tempfile.TemporaryDirectory() as folder:
            engine = create_engine(state_dir=folder)
            arguments = {"url": self.url + "/dynamic", "required_text": DYNAMIC_TEXT.strip(),
                         "render_wait_ms": 1000, "allow_private": True}
            first = run_capability(engine, "page_read", arguments)
            self.assertEqual((first["status"], first["tool_id"]), ("SUCCESS", "page.browser"))
            self.assertTrue(any(event["event"] == "blocked" and event["tool_id"] == "page.http" for event in first["events"]))
            second = run_capability(engine, "page_read", arguments)
            self.assertEqual((second["status"], second["attempts"]), ("SUCCESS", 1))

    def test_http_authentication_error_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            result = run_capability(create_engine(state_dir=folder), "page_read",
                                    {"url": self.url + "/auth", "allow_private": True})
            self.assertEqual((result["status"], result["attempts"]), ("NEEDS_AUTHORIZATION", 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
