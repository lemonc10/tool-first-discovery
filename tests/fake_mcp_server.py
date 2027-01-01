"""Deterministic line-delimited JSON-RPC MCP-like server used by the proxy tests."""
from __future__ import annotations

import json
import sys
import threading
import time

LOG_PATH = sys.argv[1] if len(sys.argv) > 1 else ""
WRITE_LOCK = threading.Lock()
SEQUENCE_COUNTS = {}


def emit(message):
    data = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with WRITE_LOCK:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def log(name):
    if not LOG_PATH:
        return
    with WRITE_LOCK:
        with open(LOG_PATH, "a", encoding="utf-8") as stream:
            stream.write(name + "\n")


def call_result(mid, content, is_error=False, structured=None):
    result = {"content": [{"type": "text", "text": content}]}
    if is_error:
        result["isError"] = True
    if structured is not None:
        result["structuredContent"] = structured
    emit({"jsonrpc": "2.0", "id": mid, "result": result})


def handle(message):
    if not isinstance(message, dict):
        return
    method = message.get("method")
    mid = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-mcp", "version": "0.1"}}})
        return
    if method == "tools/list":
        emit({"jsonrpc": "2.0", "method": "notifications/message",
              "params": {"level": "info", "data": "listing tools"}})
        emit({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}})
        return
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        log(str(name))
        if name == "slow_fail":
            delay = float(arguments.get("delay", 0.2))

            def finish():
                time.sleep(delay)
                emit({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": "slow failure"}], "isError": True}})

            threading.Thread(target=finish, daemon=True).start()
            return
        if name == "always_fail":
            call_result(mid, "upstream failure", is_error=True)
        elif name == "structured_only_fail":
            emit({"jsonrpc": "2.0", "id": mid, "result": {"structuredContent": {"ok": False}}})
        elif name == "structured_content_fail":
            call_result(mid, "structured failure", structured={"ok": False})
        elif name == "error_reply":
            emit({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "boom"}})
        elif name == "sequence":
            key = json.dumps(arguments, sort_keys=True)
            with WRITE_LOCK:
                SEQUENCE_COUNTS[key] = SEQUENCE_COUNTS.get(key, 0) + 1
                count = SEQUENCE_COUNTS[key]
            if count in (1, 3, 4):
                call_result(mid, "sequence failure", is_error=True)
            else:
                call_result(mid, "sequence ok")
        elif name == "raw_line":
            with WRITE_LOCK:
                sys.stdout.buffer.write(b"raw upstream line\n")
                sys.stdout.buffer.flush()
            call_result(mid, "ok after raw line")
        elif name == "conditional":
            if arguments.get("fail"):
                call_result(mid, "conditional failure", is_error=True)
            else:
                call_result(mid, "conditional ok")
        else:
            call_result(mid, "echo:" + json.dumps(arguments, sort_keys=True))
        return


def main():
    for raw in sys.stdin.buffer:
        try:
            message = json.loads(raw.decode("utf-8-sig"))
        except Exception:
            continue
        handle(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
