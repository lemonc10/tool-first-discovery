from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import gc
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import warnings
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first.codex_bridge import AppServerObserver, check_host, child_command, completion_kind, relay
from tool_first.codex_hooks import CodexHookStore
from install_codex_hooks import install, write_json_atomic


def pre(call="call-1", **kwargs):
    return {"hook_event_name": "PreToolUse", "session_id": "session-1", "turn_id": "turn-1",
            "tool_use_id": call, "tool_name": "Bash", "cwd": str(BASE),
            "tool_input": {"command": "exit 7"}, **kwargs}


def done(call="call-1", code=7, **kwargs):
    item = {"type": "commandExecution", "id": call, "status": "failed" if code else "completed", "exitCode": code}
    item.update(kwargs.pop("item", {}))
    return {"method": "item/completed", "params": {"threadId": "session-1", "turnId": "turn-1", "item": item, **kwargs}}


def denied(result):
    return result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


class BridgeTests(unittest.TestCase):
    def observer(self, directory):
        store = CodexHookStore(directory)
        observer = AppServerObserver(store, BASE)
        observer.consume({"method": "thread/started", "params": {"thread": {"id": "session-1", "cwd": str(BASE)}}})
        return store, observer

    def test_command_exit_code_is_taken_from_protocol(self):
        for code, expected in ((7, "failure"), (0, "success"), (-9, "failure"), (None, "unknown"), (True, "unknown")):
            with self.subTest(code=code):
                self.assertEqual(completion_kind(done(code=code)["params"]["item"]), expected)

    def test_command_pending_declined_and_text_remain_unknown(self):
        for item in ({"type": "commandExecution", "status": "declined", "exitCode": 7},
                     {"type": "commandExecution", "status": "inProgress", "exitCode": 7},
                     {"type": "commandExecution", "status": "completed", "aggregatedOutput": '{"exitCode":7}'},
                     {"type": "agentMessage", "status": "failed", "exitCode": 7}):
            self.assertEqual(completion_kind(item), "unknown")

    def test_mcp_failed_host_status_overrides_business_success(self):
        item = {"type": "mcpToolCall", "status": "failed", "result": {"content": [], "structuredContent": {"ok": True}}}
        self.assertEqual(completion_kind(item), "failure")

    def test_mcp_business_failure_and_transport_success(self):
        item = {"type": "mcpToolCall", "status": "completed", "result": {"content": [], "structuredContent": {"ok": False}}}
        self.assertEqual(completion_kind(item), "failure")
        item["result"] = {"content": [{"type": "text", "text": "error"}]}
        self.assertEqual(completion_kind(item), "success")
        item["result"] = None
        self.assertEqual(completion_kind(item), "unknown")

    def test_two_observed_failures_block_third_native_call(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            for call in ("one", "two"):
                store.process(pre(call))
                observer.consume(done(call))
            self.assertTrue(denied(store.process(pre("three"))))

    def test_unknown_post_can_be_refined_by_observer(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            for call in ("one", "two"):
                store.process(pre(call))
                store.process(pre(call, hook_event_name="PostToolUse", tool_response="raw stdout"))
                observer.consume(done(call))
            self.assertTrue(denied(store.process(pre("three"))))
            self.assertEqual(store.status()["results"], {"failure": 2})

    def test_observer_before_post_does_not_double_count(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre())
            observer.consume(done())
            store.process(pre(hook_event_name="PostToolUse", tool_response={"exit_code": 7}))
            self.assertFalse(denied(store.process(pre("two"))))
            self.assertEqual(store.status()["results"], {"failure": 1})

    def test_explicit_native_result_is_not_counted_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre())
            store.process(pre(hook_event_name="PostToolUse", tool_response={"exit_code": 7}))
            observer.consume(done())
            self.assertFalse(denied(store.process(pre("two"))))

    def test_duplicate_observer_event_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre())
            observer.consume(done())
            observer.consume(done())
            self.assertFalse(denied(store.process(pre("two"))))

    def test_observer_without_matching_pre_cannot_create_request(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            for call in ("one", "two"):
                observer.consume(done(call))
            self.assertEqual(store.status()["calls"], {})
            self.assertFalse(denied(store.process(pre("three"))))

    def test_observer_cannot_modify_denied_call(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            for call in ("one", "two"):
                store.process(pre(call))
                observer.consume(done(call))
            self.assertTrue(denied(store.process(pre("three"))))
            observer.consume(done("three", code=0))
            self.assertTrue(denied(store.process(pre("four"))))
            self.assertEqual(store.status()["results"], {"failure": 2})

    def test_changed_arguments_and_new_turn_allow_reassessment(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            for call in ("one", "two"):
                store.process(pre(call))
                observer.consume(done(call))
            self.assertFalse(denied(store.process(pre("fixed", tool_input={"command": "exit 0"}))))
            self.assertFalse(denied(store.process(pre("new-turn", turn_id="turn-2"))))

    def test_observed_success_resets_unblocked_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            for call, code in (("one", 7), ("two", 0), ("three", 7)):
                store.process(pre(call))
                observer.consume(done(call, code=code))
            self.assertFalse(denied(store.process(pre("four"))))

    def test_late_observation_retains_original_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory, failure_limit=1)
            store.process(pre())
            store.observe_completion("session-1", "call-1", "failure")
            self.assertTrue(denied(store.process(pre("two"))))
            self.assertFalse(denied(store.process(pre("later", turn_id="turn-2"))))

    def test_other_session_cannot_match_call_id(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre())
            store.observe_completion("other-session", "call-1", "failure")
            self.assertEqual(store.status()["results"], {})

    def test_untracked_and_outside_threads_are_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            observer = AppServerObserver(store, BASE)
            store.process(pre())
            observer.consume(done())
            observer.consume({"result": {"thread": {"id": "session-1", "cwd": directory}}})
            observer.consume(done())
            self.assertEqual(store.status()["results"], {})

    def test_thread_response_tracks_scope_and_archive_clears_it(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            observer = AppServerObserver(store, BASE)
            observer.consume({"id": 2, "result": {"thread": {"id": "session-1", "cwd": str(BASE)}}})
            store.process(pre())
            observer.consume(done())
            self.assertEqual(store.status()["results"], {"failure": 1})
            observer.consume({"method": "thread/archived", "params": {"threadId": "session-1"}})
            self.assertNotIn("session-1", observer.threads)

    def test_invalid_messages_warn_without_logging_the_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            warnings = []
            observer = AppServerObserver(CodexHookStore(directory), BASE, warn=warnings.append)
            observer.consume_line(b"secret-invalid-json")
            observer.consume_line(b"another secret")
            self.assertEqual(observer.counts["observer_errors"], 2)
            self.assertEqual(len(warnings), 1)
            self.assertNotIn("secret", warnings[0])

    def test_database_failure_does_not_escape_message_observer(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "file"
            path.write_text("blocked", encoding="utf-8")
            _, observer = self.observer(path)
            observer.consume_line(json.dumps(done()).encode("utf-8"))
            self.assertEqual(observer.counts["observer_errors"], 1)

    def test_parallel_native_and_observer_completions_are_counted_once(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre())
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [pool.submit(store.observe_completion, "session-1", "call-1", "failure"),
                           pool.submit(store.process, pre(hook_event_name="PostToolUse", tool_response={"exit_code": 7})),
                           pool.submit(store.observe_completion, "session-1", "call-1", "failure")]
                for future in futures:
                    future.result()
            self.assertEqual(store.status()["results"], {"failure": 1})
            self.assertFalse(denied(store.process(pre("two"))))

    def test_observer_does_not_persist_output_or_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre(tool_input={"command": "secret-native-command"}))
            observer.consume(done(item={"aggregatedOutput": "secret-output", "command": "secret-command"}))
            data = (Path(directory) / "codex-hooks.sqlite3").read_bytes()
            for secret in (b"secret-command", b"secret-output", b"secret-native-command", b"session-1"):
                self.assertNotIn(secret, data)

    def test_unknown_observation_and_invalid_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CodexHookStore(directory)
            self.assertEqual(store.observe_completion("s", "c", "unknown"), {})
            self.assertFalse((Path(directory) / "codex-hooks.sqlite3").exists())
            with self.assertRaises(ValueError):
                store.observe_completion("s", "c", "maybe")

    def test_legacy_database_schema_remains_usable(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre())
            with closing(store.connect()) as connection:
                self.assertEqual([row[1] for row in connection.execute("PRAGMA table_info(calls)")],
                                 ["session_key", "call_key", "request_key", "turn_key", "status", "kind", "updated"])
            observer.consume(done())
            self.assertEqual(store.status()["results"], {"failure": 1})

    def test_child_command_preserves_host_options(self):
        self.assertEqual(child_command("codex", ["--", "-c", 'features.hooks=true']),
                         ["codex", "app-server", "--stdio", "-c", 'features.hooks=true'])

    def test_non_stdio_transports_and_subcommands_are_rejected(self):
        for args in (["--listen", "ws://127.0.0.1:8080"], ["--listen=off"], ["proxy"], ["daemon"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                child_command("codex", args)

    def test_relay_forwards_json_and_approval_requests_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre())
            messages = [done(), {"id": 7, "method": "item/commandExecution/requestApproval", "params": {"command": "never-run"}}]
            data = b"".join(json.dumps(item).encode("utf-8") + b"\n" for item in messages)
            script = "import sys; data=sys.stdin.buffer.read(); sys.stdout.buffer.write(data); sys.stdout.buffer.flush()"
            output = io.BytesIO()
            code = relay([sys.executable, "-X", "utf8", "-B", "-c", script], observer,
                         stdin=io.BytesIO(data), stdout=output, stderr=subprocess.DEVNULL)
            self.assertEqual(code, 0)
            self.assertEqual(output.getvalue(), data)
            self.assertEqual(store.status()["results"], {"failure": 1})
            self.assertNotIn(b'"decision"', output.getvalue())

    def test_relay_preserves_malformed_bytes_and_child_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            _, observer = self.observer(directory)
            script = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.buffer.flush(); raise SystemExit(7)"
            output = io.BytesIO()
            code = relay([sys.executable, "-B", "-c", script], observer, stdin=io.BytesIO(b'not-json\n'), stdout=output, stderr=subprocess.DEVNULL)
            self.assertEqual(code, 7)
            self.assertEqual(output.getvalue(), b'not-json\n')

    def test_oversized_observer_message_is_forwarded_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            _, observer = self.observer(directory)
            output = io.BytesIO()
            script = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.buffer.flush()"
            data = b'{"payload":"some content"}\n'
            with patch("tool_first.codex_bridge.MAX_OBSERVED_BYTES", 2):
                self.assertEqual(relay([sys.executable, "-B", "-c", script], observer,
                                       stdin=io.BytesIO(data), stdout=output, stderr=subprocess.DEVNULL), 0)
            self.assertEqual(output.getvalue(), data)
            self.assertEqual(observer.counts["observer_errors"], 1)

    def test_expired_call_cannot_be_revived_by_late_observer(self):
        with tempfile.TemporaryDirectory() as directory:
            store, observer = self.observer(directory)
            store.process(pre())
            with closing(store.connect()) as connection, connection:
                connection.execute("UPDATE calls SET updated=0")
            observer.consume(done())
            self.assertEqual(store.status()["results"], {})

    def test_installer_configures_policy_and_preserves_other_handlers(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            receipt = install(home, BASE, failure_limit=3, max_calls=20)
            self.assertIn("--failure-limit 3", receipt["command"])
            self.assertIn("--max-calls 20", receipt["command"])
            self.assertEqual((receipt["failure_limit"], receipt["max_calls"]), (3, 20))
            install(home, BASE, remove=True)
            self.assertEqual(json.loads((home / "hooks.json").read_text(encoding="utf-8")), {"hooks": {}})

    def test_atomic_config_failure_preserves_original_and_cleans_temporary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hooks.json"
            path.write_text("original", encoding="utf-8")
            with patch("install_codex_hooks.os.replace", side_effect=PermissionError), self.assertRaises(PermissionError):
                write_json_atomic(path, {"hooks": {}})
            self.assertEqual(path.read_text(encoding="utf-8"), "original")
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_invalid_policy_does_not_write_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            for policy in ({"failure_limit": 0}, {"failure_limit": True}, {"max_calls": -1}):
                with self.subTest(policy=policy), self.assertRaises(ValueError):
                    install(directory, BASE, **policy)
            self.assertFalse((Path(directory) / "hooks.json").exists())

    def check_fixture(self, directory, *, trust="trusted", hook_enabled=True, receipt_policy=2, expected_policy=2, error=False):
        directory = Path(directory)
        state = directory / "tool-first-discovery/state"
        state.parent.mkdir(parents=True)
        receipt = {"enabled": True, "command": "fixture-command", "workspace_root": str(BASE),
                   "state_dir": str(state), "failure_limit": receipt_policy}
        (state.parent / "installation.json").write_text(json.dumps(receipt), encoding="utf-8")
        inventory = {"data": [{"hooks": [{"command": "fixture-command", "eventName": event,
                                         "enabled": hook_enabled, "trustStatus": trust} for event in ("preToolUse", "postToolUse")],
                                "warnings": [], "errors": []}]}
        script = directory / "fake_app_server.py"
        script.write_text("import json,sys\nfor line in sys.stdin:\n request=json.loads(line)\n if 'id' not in request: continue\n"
                          " response={'id':request['id'],'result':" + repr(inventory) + " if request['method']=='hooks/list' else {}}\n"
                          + (" response={'id':request['id'],'error':{'message':'fixture error'}}\n" if error else "")
                          + " print(json.dumps(response),flush=True)\n", encoding="utf-8")
        return check_host([sys.executable, "-X", "utf8", "-B", str(script)], BASE, state, failure_limit=expected_policy, timeout=3)

    def test_readiness_confirms_both_trusted_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            gc.collect()
            with warnings.catch_warnings(record=True) as observed:
                warnings.simplefilter("always", ResourceWarning)
                result = self.check_fixture(directory)
                gc.collect()
            self.assertFalse([item for item in observed if issubclass(item.category, ResourceWarning)])
            self.assertTrue(result["ready"])
            self.assertFalse(result["automatic_approval"])
            self.assertFalse(result["existing_desktop_session_attached"])

    def test_readiness_rejects_untrusted_or_disabled_hooks(self):
        for settings in ({"trust": "untrusted"}, {"trust": "modified"}, {"hook_enabled": False}):
            with self.subTest(settings=settings), tempfile.TemporaryDirectory() as directory:
                self.assertFalse(self.check_fixture(directory, **settings)["ready"])

    def test_readiness_rejects_mismatched_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(self.check_fixture(directory, receipt_policy=3, expected_policy=2)["ready"])

    def test_readiness_host_error_does_not_grant_trust(self):
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(RuntimeError):
            self.check_fixture(directory, error=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
