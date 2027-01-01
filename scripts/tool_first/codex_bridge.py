"""Observe public app-server completions without modifying protocol messages."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time

from .codex_hooks import CodexHookStore, classify_response


MAX_OBSERVED_BYTES = 8 * 1024 * 1024


def completion_kind(item):
    """Read host status fields. Output text never supplies a status."""
    if not isinstance(item, dict):
        return "unknown"
    if item.get("type") == "commandExecution":
        if item.get("status") not in ("completed", "failed"):
            return "unknown"
        return classify_response({"exit_code": item.get("exitCode")})[0]
    if item.get("type") == "mcpToolCall":
        if item.get("status") == "failed":
            return "failure"
        if item.get("status") != "completed":
            return "unknown"
        result = item.get("result")
        if not isinstance(result, dict):
            return "unknown"
        kind = classify_response(result)[0]
        return kind if kind != "unknown" else "success"
    return "unknown"


class AppServerObserver:
    def __init__(self, store, workspace_root, *, warn=None):
        self.store = store
        self.workspace_root = Path(workspace_root).resolve()
        self.threads = {}
        self.counts = Counter()
        self.warn = warn or (lambda message: None)

    def _track_thread(self, thread):
        if not isinstance(thread, dict):
            return
        identity, cwd = thread.get("id"), thread.get("cwd")
        if not isinstance(identity, str) or not isinstance(cwd, str) or not Path(cwd).is_absolute():
            return
        self.threads[identity] = Path(cwd).resolve().is_relative_to(self.workspace_root)

    def consume(self, message):
        """Accept trusted server messages. Persist only a paired classification."""
        if not isinstance(message, dict):
            return
        result = message.get("result")
        if isinstance(result, dict):
            self._track_thread(result.get("thread"))
        method, params = message.get("method"), message.get("params")
        if not isinstance(params, dict):
            return
        if method == "thread/started":
            self._track_thread(params.get("thread"))
            return
        if method == "thread/archived":
            self.threads.pop(params.get("threadId"), None)
            return
        if method != "item/completed":
            return
        session_id = params.get("threadId")
        if self.threads.get(session_id) is not True:
            return
        item = params.get("item")
        if not isinstance(item, dict) or item.get("type") not in ("commandExecution", "mcpToolCall"):
            return
        kind = completion_kind(item)
        self.counts[kind] += 1
        if kind != "unknown":
            self.store.observe_completion(session_id, item.get("id"), kind)

    def consume_line(self, line):
        try:
            if len(line) > MAX_OBSERVED_BYTES:
                raise ValueError("Oversized observer message")
            self.consume(json.loads(line))
        except Exception as error:
            self.counts["observer_errors"] += 1
            # Never put commands, tool results, or malformed messages in diagnostics.
            if self.counts["observer_errors"] == 1:
                self.warn(f"Tool-first 事件桥接暂时无法读取状态，保留宿主流程。错误类型 {type(error).__name__}。")


def resolve_codex(explicit=None):
    """Resolve the Codex executable from the flag, TOOL_FIRST_CODEX, or PATH."""
    if explicit:
        return explicit
    configured = os.environ.get("TOOL_FIRST_CODEX", "").strip()
    if configured:
        return configured
    return shutil.which("codex")


def child_command(codex, arguments):
    arguments = list(arguments)
    if arguments[:1] == ["--"]:
        arguments.pop(0)
    for index, argument in enumerate(arguments):
        if argument in {"proxy", "daemon", "generate-ts", "generate-json-schema"}:
            raise ValueError("The bridge requires a stdio app-server process")
        if argument == "--listen" and (index + 1 == len(arguments) or arguments[index + 1] != "stdio://"):
            raise ValueError("The bridge supports only the stdio transport")
        if argument.startswith("--listen=") and argument != "--listen=stdio://":
            raise ValueError("The bridge supports only the stdio transport")
    return [str(codex), "app-server", "--stdio", *arguments]


def _stop(process):
    if process.stdin:
        try:
            process.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def relay(command, observer, *, stdin=None, stdout=None, stderr=None):
    """Forward bytes unchanged. Approval requests and replies remain client-owned."""
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)

    def forward_input():
        try:
            for line in stdin:
                process.stdin.write(line)
                process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            _stop(process)

    threading.Thread(target=forward_input, daemon=True).start()
    try:
        for line in process.stdout:
            observer.consume_line(line)
            stdout.write(line)
            stdout.flush()
        _stop(process)
        return process.returncode
    finally:
        _stop(process)
        process.stdout.close()


def check_host(command, workspace_root, state_dir, *, failure_limit=2, max_calls=0, timeout=20):
    """Read the native hook inventory without running a model or approving hooks."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               text=True, encoding="utf-8",
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    messages = queue.Queue()

    def reader():
        for line in process.stdout:
            try:
                messages.put(json.loads(line))
            except ValueError:
                pass
        messages.put(None)

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()

    def send(message):
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def response(identifier):
        deadline = time.monotonic() + timeout
        while True:
            try:
                message = messages.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty as error:
                raise TimeoutError("Host readiness check did not complete") from error
            if message is None or time.monotonic() > deadline:
                raise TimeoutError("Host readiness check did not complete")
            if message.get("id") == identifier and "method" not in message:
                if "error" in message:
                    raise RuntimeError("Host rejected the readiness query")
                return message.get("result", {})

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "tool_first_readiness", "version": "0.8.0"},
              "capabilities": {"experimentalApi": True}}})
        response(1)
        send({"method": "initialized"})
        send({"id": 2, "method": "hooks/list", "params": {"cwds": [str(Path(workspace_root).resolve())]}})
        inventory = response(2)
        receipt_path = Path(state_dir).parent / "installation.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else {}
        command_text = receipt.get("command")
        owned = [hook for entry in inventory.get("data", []) for hook in entry.get("hooks", [])
                 if command_text and hook.get("command") == command_text]
        ready = (receipt.get("enabled") is True
                 and Path(receipt.get("workspace_root", "")).resolve() == Path(workspace_root).resolve()
                 and Path(receipt.get("state_dir", "")).resolve() == Path(state_dir).resolve()
                 and receipt.get("failure_limit", 2) == failure_limit and receipt.get("max_calls", 0) == max_calls
                 and (not receipt.get("entrypoint") or Path(receipt["entrypoint"]).is_file())
                 and {hook.get("eventName") for hook in owned if hook.get("enabled")
                      and hook.get("trustStatus") in ("trusted", "managed")} == {"preToolUse", "postToolUse"}
                 and all(not entry.get("errors") and not entry.get("warnings") for entry in inventory.get("data", [])))
        return {"ready": ready, "native_hooks": [{key: hook.get(key) for key in ("eventName", "enabled", "trustStatus")} for hook in owned],
                "workspace_root": str(Path(workspace_root).resolve()), "state_dir": str(Path(state_dir).resolve()),
                "failure_limit": failure_limit, "max_calls": max_calls,
                "transport": "stdio", "automatic_approval": False, "existing_desktop_session_attached": False,
                "message": "可通过本桥接入口启动新宿主会话。" if ready else "请检查钩子注册、信任与工作区和状态目录是否一致。"}
    finally:
        _stop(process)
        reader_thread.join(timeout=2)
        process.stdout.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Tool-first public app-server event bridge")
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--state-dir", default=str(Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "tool-first-discovery/state"))
    parser.add_argument("--codex", default=None)
    parser.add_argument("--failure-limit", type=int, default=2)
    parser.add_argument("--max-calls", type=int, default=0)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--skip-readiness-check", action="store_true")
    parser.add_argument("server_arguments", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    codex = resolve_codex(options.codex)
    if not codex:
        parser.error("Codex executable was not found; pass --codex or set TOOL_FIRST_CODEX")
    if not Path(options.workspace_root).is_dir():
        parser.error("Workspace root must be an existing directory")
    try:
        command = child_command(codex, options.server_arguments)
        if options.check or not options.skip_readiness_check:
            result = check_host(command, options.workspace_root, options.state_dir,
                                failure_limit=options.failure_limit, max_calls=options.max_calls)
            if options.check:
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0 if result["ready"] else 2
            if not result["ready"]:
                print(result["message"], file=sys.stderr, flush=True)
                return 2
        store = CodexHookStore(options.state_dir, failure_limit=options.failure_limit, max_calls=options.max_calls)
        observer = AppServerObserver(store, options.workspace_root, warn=lambda text: print(text, file=sys.stderr, flush=True))
        return relay(command, observer)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"Tool-first 桥接启动失败。错误类型 {type(error).__name__}。", file=sys.stderr, flush=True)
        return 2
