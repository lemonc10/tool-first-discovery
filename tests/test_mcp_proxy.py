from __future__ import annotations

import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BASE = Path(__file__).resolve().parents[1]
PROXY = BASE / "scripts" / "mcp_guard_proxy.py"
FAKE = Path(__file__).resolve().parent / "fake_mcp_server.py"
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first.mcp_proxy import McpGateStore, classify_tool_message  # noqa: E402


class ProxySession:
    def __init__(self, folder: Path, state_dir: Path, failure_limit: int = 2):
        self.log_path = folder / "upstream.log"
        command = [sys.executable, "-X", "utf8", "-B", str(PROXY),
                   "--failure-limit", str(failure_limit), "--state-dir", str(state_dir),
                   "--server-id", "test-server", "--",
                   sys.executable, "-X", "utf8", "-B", str(FAKE), str(self.log_path)]
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
        self.lines: queue.Queue = queue.Queue()
        self.stderr = b""
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_reader.start()

    def _read_stdout(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _read_stderr(self):
        self.stderr = self.process.stderr.read()

    def send(self, message: dict):
        self.send_raw((json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))

    def send_raw(self, data: bytes):
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def receive(self, timeout: float = 5.0) -> bytes:
        line = self.lines.get(timeout=timeout)
        if line is None:
            raise EOFError("proxy closed stdout")
        return line

    def receive_json(self, timeout: float = 5.0) -> dict:
        return json.loads(self.receive(timeout).decode("utf-8"))

    def call(self, identifier, name: str, arguments: dict, timeout: float = 5.0) -> dict:
        self.send({"jsonrpc": "2.0", "id": identifier, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}})
        return self.receive_json(timeout)

    def upstream_calls(self, name: str = "") -> list[str]:
        if not self.log_path.exists():
            return []
        values = self.log_path.read_text(encoding="utf-8").splitlines()
        return [value for value in values if not name or value == name]

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
        self._stderr_reader.join(timeout=2)
        self._reader.join(timeout=2)
        for stream in (self.process.stdout, self.process.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


class ClassifyTests(unittest.TestCase):
    def test_explicit_status_fields(self):
        self.assertEqual(classify_tool_message({"result": {"isError": True}}), "failure")
        self.assertEqual(classify_tool_message({"result": {"content": [], "isError": False}}), "success")
        self.assertEqual(classify_tool_message({"result": {"content": []}}), "success")
        self.assertEqual(classify_tool_message({"error": {"code": -1, "message": "x"}}), "failure")
        self.assertEqual(classify_tool_message({"result": {"structuredContent": {"ok": False}}}), "failure")
        self.assertEqual(classify_tool_message({"result": {"structuredContent": {"isError": True}}}), "failure")
        self.assertEqual(classify_tool_message({"result": {"structuredContent": {"exit_code": 0, "ok": False}}}),
                         "failure")
        self.assertEqual(classify_tool_message({"result": {"structuredContent": {"exit_code": 0}}}), "success")
        self.assertEqual(classify_tool_message({"result": {"structuredContent": {"ok": "false"}}}), "unknown")
        self.assertEqual(classify_tool_message({"result": "not-an-object"}), "unknown")

    def test_gate_blocks_and_expires(self):
        gate = McpGateStore(None, failure_limit=2, retention_seconds=0.2, server_id="s")
        key = gate.key("tool", {"a": 1, "b": 2})
        self.assertEqual(key, gate.key("tool", {"b": 2, "a": 1}))
        self.assertNotEqual(key, gate.key("tool", {"a": 2, "b": 2}))
        self.assertNotEqual(key, gate.key("other", {"a": 1, "b": 2}))
        self.assertNotEqual(key, McpGateStore(None, server_id="other").key("tool", {"a": 1, "b": 2}))
        self.assertEqual(gate.check(key, "tool"), "")
        gate.record(key, "failure")
        self.assertEqual(gate.check(key, "tool"), "")
        gate.record(key, "failure")
        self.assertIn("Tool-first blocked repeated identical failing call", gate.check(key, "tool"))
        gate.record(key, "success")
        self.assertNotEqual(gate.check(key, "tool"), "")  # a late success does not lift a block
        time.sleep(0.25)
        self.assertEqual(gate.check(key, "tool"), "")
        self.assertEqual(gate.record(key, "unknown"), {})


class ProxyIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.state_dir = self.folder / "state"
        self.session = self.new_session()
        self.addCleanup(self.session.close)

    def new_session(self, state_dir=None, failure_limit=2):
        session = ProxySession(self.folder, state_dir or self.state_dir, failure_limit)
        self.addCleanup(session.close)
        return session

    def test_initialize_and_tools_list_are_transparent(self):
        self.session.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "t"}}})
        response = self.session.receive_json()
        self.assertEqual(response["id"], 1)
        self.assertEqual(response["result"]["serverInfo"], {"name": "fake-mcp", "version": "0.1"})

        self.session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.session.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        notification = self.session.receive_json()
        self.assertEqual(notification["method"], "notifications/message")
        self.assertEqual(notification["params"]["data"], "listing tools")
        listing = self.session.receive_json()
        self.assertEqual(listing["result"]["tools"][0]["name"], "echo")
        self.assertEqual(self.session.upstream_calls(), [])

    def test_repeated_identical_failure_blocks_third_call(self):
        arguments = {"x": 1, "y": 2}
        first = self.session.call(10, "always_fail", arguments)
        second = self.session.call(11, "always_fail", arguments)
        self.assertTrue(first["result"]["isError"])
        self.assertTrue(second["result"]["isError"])
        self.assertEqual(self.session.upstream_calls("always_fail"), ["always_fail", "always_fail"])

        blocked = self.session.call(12, "always_fail", {"y": 2, "x": 1})
        self.assertEqual(blocked["id"], 12)
        self.assertTrue(blocked["result"]["isError"])
        self.assertEqual(len(blocked["result"]["content"]), 1)
        self.assertIn("Tool-first blocked repeated identical failing call", blocked["result"]["content"][0]["text"])
        self.assertEqual(blocked["result"]["content"][0]["type"], "text")
        self.assertEqual(len(self.session.upstream_calls("always_fail")), 2)

        changed = self.session.call(13, "always_fail", {"x": 2, "y": 2})
        self.assertTrue(changed["result"]["isError"])
        self.assertEqual(len(self.session.upstream_calls("always_fail")), 3)

    def test_structured_content_only_failure_counts(self):
        self.session.call("a", "structured_only_fail", {})
        self.session.call("b", "structured_only_fail", {})
        blocked = self.session.call("c", "structured_only_fail", {})
        self.assertIn("Tool-first blocked", blocked["result"]["content"][0]["text"])
        self.assertEqual(len(self.session.upstream_calls("structured_only_fail")), 2)

    def test_structured_content_with_content_failure_counts(self):
        self.session.call(1, "structured_content_fail", {})
        self.session.call(2, "structured_content_fail", {})
        blocked = self.session.call(3, "structured_content_fail", {})
        self.assertIn("Tool-first blocked", blocked["result"]["content"][0]["text"])
        self.assertEqual(len(self.session.upstream_calls("structured_content_fail")), 2)

    def test_json_rpc_error_counts_as_failure(self):
        self.session.call(1, "error_reply", {"k": "v"})
        self.session.call(2, "error_reply", {"k": "v"})
        blocked = self.session.call(3, "error_reply", {"k": "v"})
        self.assertIn("Tool-first blocked", blocked["result"]["content"][0]["text"])
        self.assertEqual(len(self.session.upstream_calls("error_reply")), 2)

    def test_success_resets_failure_streak(self):
        arguments = {"k": 1}
        first = self.session.call(1, "sequence", arguments)
        second = self.session.call(2, "sequence", arguments)
        third = self.session.call(3, "sequence", arguments)
        fourth = self.session.call(4, "sequence", arguments)
        blocked = self.session.call(5, "sequence", arguments)
        self.assertTrue(first["result"]["isError"])
        self.assertFalse(second["result"].get("isError", False))
        self.assertTrue(third["result"]["isError"])
        self.assertTrue(fourth["result"]["isError"])
        self.assertIn("Tool-first blocked", blocked["result"]["content"][0]["text"])
        self.assertEqual(len(self.session.upstream_calls("sequence")), 4)

    def test_parallel_calls_correlate_by_id_across_out_of_order_responses(self):
        arguments = {"delay": 0.25}
        self.session.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "slow_fail", "arguments": arguments}})
        self.session.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                           "params": {"name": "echo", "arguments": {"v": "fast"}}})
        first = self.session.receive_json()
        second = self.session.receive_json()
        self.assertEqual([first["id"], second["id"]], [2, 1])
        self.assertIn("echo:", first["result"]["content"][0]["text"])
        self.assertTrue(second["result"]["isError"])

        self.session.call(3, "slow_fail", arguments)
        blocked = self.session.call(4, "slow_fail", arguments)
        self.assertIn("Tool-first blocked", blocked["result"]["content"][0]["text"])
        self.assertEqual(len(self.session.upstream_calls("slow_fail")), 2)

    def test_numeric_and_string_ids_are_distinct(self):
        self.session.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "slow_fail", "arguments": {"delay": 0.15}}})
        self.session.send({"jsonrpc": "2.0", "id": "1", "method": "tools/call",
                           "params": {"name": "echo", "arguments": {"v": "string id"}}})
        answers = [self.session.receive_json(), self.session.receive_json()]
        by_type = {(type(item["id"]).__name__, item["id"]): item for item in answers}
        self.assertIn("echo:", by_type[("str", "1")]["result"]["content"][0]["text"])
        self.assertTrue(by_type[("int", 1)]["result"]["isError"])

    def test_cancelled_call_is_not_counted(self):
        arguments = {"delay": 0.05}
        self.session.send({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                           "params": {"name": "slow_fail", "arguments": arguments}})
        self.session.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}})
        answer = self.session.receive_json(timeout=5)
        self.assertEqual(answer["id"], 9)
        self.assertTrue(self.session.call(10, "slow_fail", arguments)["result"]["isError"])
        self.assertTrue(self.session.call(11, "slow_fail", arguments)["result"]["isError"])
        blocked = self.session.call(12, "slow_fail", arguments)
        self.assertIn("Tool-first blocked", blocked["result"]["content"][0]["text"])
        self.assertEqual(len(self.session.upstream_calls("slow_fail")), 3)

    def test_non_json_upstream_line_is_forwarded_verbatim(self):
        self.session.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "raw_line", "arguments": {}}})
        self.assertEqual(self.session.receive(), b"raw upstream line\n")
        response = self.session.receive_json()
        self.assertEqual(response["id"], 1)
        self.assertEqual(response["result"]["content"][0]["text"], "ok after raw line")

    def test_state_persists_across_proxy_processes(self):
        first = self.new_session()
        first.call(1, "always_fail", {"shared": True})
        first.call(2, "always_fail", {"shared": True})
        first.close()

        second = self.new_session()
        blocked = second.call(3, "always_fail", {"shared": True})
        self.assertIn("Tool-first blocked", blocked["result"]["content"][0]["text"])
        self.assertEqual(len(second.upstream_calls("always_fail")), 2)

    def test_corrupt_state_store_falls_back_to_memory(self):
        corrupt_dir = self.folder / "corrupt"
        corrupt_dir.mkdir()
        (corrupt_dir / "mcp-guard.sqlite3").write_bytes(b"not a sqlite database")
        session = self.new_session(corrupt_dir)
        session.call(1, "always_fail", {"corrupt": True})
        session.call(2, "always_fail", {"corrupt": True})
        blocked = session.call(3, "always_fail", {"corrupt": True})
        self.assertIn("Tool-first blocked", blocked["result"]["content"][0]["text"])
        session.close()
        self.assertIn(b"state store unavailable (DatabaseError)", session.stderr)
        self.assertEqual(len(session.upstream_calls("always_fail")), 2)

    def test_clean_shutdown_and_no_stderr_output(self):
        self.session.call(1, "echo", {"a": 1})
        self.session.close()
        self.assertEqual(self.session.process.returncode, 0)
        self.assertEqual(self.session.stderr, b"")


if __name__ == "__main__":
    unittest.main(verbosity=2)
