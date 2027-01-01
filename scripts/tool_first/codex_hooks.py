"""Persist progress across Codex command-hook processes using documented events."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import sys
import time

from .core import AttemptState, Policy, ProgressMonitor, digest


MAX_INPUT_BYTES = 8 * 1024 * 1024


def _status_fields(source):
    if not isinstance(source, dict):
        return {}
    return {key: source[key] for key in ("isError", "exit_code", "ok") if key in source}


def _classify_fields(fields):
    """Classify explicit machine status fields; any failure signal wins."""
    failure = success = False
    value = fields.get("isError")
    if isinstance(value, bool):
        if value:
            failure = True
        else:
            success = True
    value = fields.get("exit_code")
    if isinstance(value, int) and not isinstance(value, bool):
        if value != 0:
            failure = True
        else:
            success = True
    value = fields.get("ok")
    if isinstance(value, bool):
        if value:
            success = True
        else:
            failure = True
    if failure:
        return "failure"
    if success:
        return "success"
    return "unknown"


def classify_response(response):
    """Classify structured result metadata without interpreting output text."""
    if not isinstance(response, dict):
        return "unknown", ""
    if response.get("isError") is True:
        return "failure", "tool_error"
    # MCP structuredContent is a declared tool result, separate from text blocks.
    # Inspect its explicit status fields whenever it is an object, even when the
    # legacy content list is absent. Never search content or output text.
    kinds = [_classify_fields(_status_fields(source))
             for source in (response, response.get("structuredContent"))]
    if "failure" in kinds:
        return "failure", "tool_error"
    if "success" in kinds:
        return "success", ""
    # Preserve unknown results. Text containing words such as 'error' is insufficient.
    return "unknown", ""


def hook_message(event, text, *, deny=False):
    details = {"hookEventName": event}
    if deny:
        details.update(permissionDecision="deny", permissionDecisionReason=text)
    else:
        details["additionalContext"] = text
    return {"hookSpecificOutput": details}


class CodexHookStore:
    def __init__(self, directory, *, failure_limit=2, max_calls=0, retention_days=7):
        if not isinstance(failure_limit, int) or isinstance(failure_limit, bool) or failure_limit < 1:
            raise ValueError("failure_limit must be a positive integer")
        if not isinstance(max_calls, int) or isinstance(max_calls, bool) or max_calls < 0:
            raise ValueError("max_calls must be a nonnegative integer")
        if (not isinstance(retention_days, (int, float)) or isinstance(retention_days, bool)
                or not math.isfinite(retention_days) or retention_days <= 0):
            raise ValueError("retention_days must be finite and positive")
        self.directory = Path(directory)
        self.failure_limit = failure_limit
        self.max_calls = max_calls
        self.retention_seconds = retention_days * 86400

    def connect(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.directory / "codex-hooks.sqlite3", timeout=2)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("""CREATE TABLE IF NOT EXISTS requests (
            request_key TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0, stagnant INTEGER NOT NULL DEFAULT 0,
            blocked INTEGER NOT NULL DEFAULT 0, error_tag TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS calls (
            session_key TEXT NOT NULL, call_key TEXT NOT NULL, request_key TEXT NOT NULL,
            turn_key TEXT NOT NULL, status TEXT NOT NULL, kind TEXT NOT NULL DEFAULT '',
            updated REAL NOT NULL, PRIMARY KEY (session_key, call_key))""")
        connection.execute("CREATE INDEX IF NOT EXISTS calls_turn ON calls(turn_key, status)")
        connection.execute("CREATE INDEX IF NOT EXISTS calls_updated ON calls(updated)")
        connection.execute("CREATE INDEX IF NOT EXISTS requests_updated ON requests(updated)")
        connection.commit()
        return connection

    def process(self, payload):
        event = payload.get("hook_event_name")
        if event not in ("PreToolUse", "PostToolUse"):
            return {}
        fields = ("session_id", "turn_id", "tool_use_id", "tool_name", "cwd")
        if any(not isinstance(payload.get(field), str) or not payload[field] for field in fields):
            return {"systemMessage": "Tool-first 未收到完整的宿主事件，本次保留正常工具流程。"}
        session_key = digest(payload["session_id"])
        call_key = digest(payload["tool_use_id"])
        turn_key = digest([payload["session_id"], payload["turn_id"]])
        request_key = digest([turn_key, payload.get("agent_id", ""), payload["tool_name"],
                              str(Path(payload["cwd"]).resolve()), payload.get("tool_input")])
        now = time.time()
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cutoff = now - self.retention_seconds
            connection.execute("DELETE FROM calls WHERE updated < ?", (cutoff,))
            connection.execute("DELETE FROM requests WHERE updated < ?", (cutoff,))
            call = connection.execute("SELECT request_key, status FROM calls WHERE session_key=? AND call_key=?",
                                      (session_key, call_key)).fetchone()
            if event == "PreToolUse":
                row = connection.execute("SELECT blocked FROM requests WHERE request_key=?", (request_key,)).fetchone()
                blocked = bool(row and row[0])
                if call:
                    blocked = call[1] == "denied"
                    return self._denial(event) if blocked else {}
                if self.max_calls:
                    count = connection.execute("SELECT count(*) FROM calls WHERE turn_key=? AND status!='denied'", (turn_key,)).fetchone()[0]
                    if count >= self.max_calls:
                        return hook_message(event, "Tool-first 当前轮次的可配置调用预算已耗尽，请汇总结果并调整计划。", deny=True)
                connection.execute("INSERT INTO calls(session_key,call_key,request_key,turn_key,status,updated) VALUES(?,?,?,?,?,?)",
                                   (session_key, call_key, request_key, turn_key, "denied" if blocked else "pending", now))
                return self._denial(event) if blocked else {}
            kind, error_tag = classify_response(payload.get("tool_response"))
            return self._complete(connection, session_key, call_key, kind, error_tag, now)

    def observe_completion(self, session_id, call_id, kind):
        """Use a public app-server completion only when a native pre-hook exists.

        A terminal status can refine an earlier unknown result. It is counted once
        even when the observer and native post-hook arrive in either order.
        """
        if kind not in ("success", "failure", "unknown"):
            raise ValueError("Invalid completion kind")
        if any(not isinstance(value, str) or not value for value in (session_id, call_id)):
            return {}
        if kind == "unknown":
            return {}
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._complete(connection, digest(session_id), digest(call_id), kind,
                                  "tool_error" if kind == "failure" else "", time.time(), refine=True)

    def _complete(self, connection, session_key, call_key, kind, error_tag, now, *, refine=False):
        call = connection.execute("SELECT request_key,status,kind,updated FROM calls WHERE session_key=? AND call_key=?",
                                  (session_key, call_key)).fetchone()
        if call is None or call[1] == "denied" or call[3] < now - self.retention_seconds:
            return {}
        if call[1] == "completed" and not (refine and call[2] == "unknown" and kind != "unknown"):
            return {}
        request_key = call[0]
        connection.execute("UPDATE calls SET status='completed',kind=?,updated=? WHERE session_key=? AND call_key=?",
                           (kind, now, session_key, call_key))
        if kind == "unknown":
            return {}
        row = connection.execute("SELECT failures,attempts,stagnant,blocked,error_tag FROM requests WHERE request_key=?", (request_key,)).fetchone()
        monitor = ProgressMonitor(Policy(max_attempts_per_tool=self.failure_limit, stagnation_limit=self.failure_limit))
        if row:
            monitor.states[request_key] = AttemptState(failures=row[0], attempts=row[1], stagnant=row[2], blocked=bool(row[3]), error_tag=row[4])
        monitor.record(request_key, kind == "success", error_tag)
        state = monitor.states[request_key]
        connection.execute("INSERT OR REPLACE INTO requests VALUES(?,?,?,?,?,?,?)",
                           (request_key, state.failures, state.attempts, state.stagnant, int(state.blocked), state.error_tag, now))
        if kind == "failure" and state.blocked:
            return hook_message("PostToolUse", f"Tool-first 已记录同一工具同一输入连续 {self.failure_limit} 次执行失败。后续相同调用会被拦截，请检查错误、修正参数或换用合适工具。")
        return {}

    def _denial(self, event):
        return hook_message(event, f"Tool-first 已拦截本轮重复失败的相同工具调用，连续失败阈值为 {self.failure_limit}。请根据实际错误修改输入、选择替代工具或向用户说明具体缺口。", deny=True)

    def status(self):
        with closing(self.connect()) as connection:
            calls = dict(connection.execute("SELECT status,count(*) FROM calls GROUP BY status"))
            results = dict(connection.execute("SELECT kind,count(*) FROM calls WHERE status='completed' GROUP BY kind"))
            blocked = connection.execute("SELECT count(*) FROM requests WHERE blocked=1").fetchone()[0]
        return {"calls": calls, "results": results, "blocked_requests": blocked, "failure_limit": self.failure_limit,
                "max_calls_per_turn": self.max_calls, "retention_days": self.retention_seconds / 86400,
                "stored_content": "Hashed identities and counters. No tool input, output, command, URL, or transcript text."}

    def reset(self):
        """Remove stored counters and call records; returns the number of cleared rows."""
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            calls = connection.execute("DELETE FROM calls").rowcount
            requests = connection.execute("DELETE FROM requests").rowcount
        return {"cleared_calls": calls, "cleared_requests": requests}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Codex native retry guard using documented tool hooks")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--failure-limit", type=int, default=2)
    parser.add_argument("--max-calls", type=int, default=0)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--reset", action="store_true", help="Clear stored call records and counters before returning")
    options = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        store = CodexHookStore(options.state_dir, failure_limit=options.failure_limit, max_calls=options.max_calls)
        if options.reset:
            output = store.reset()
        elif options.status:
            output = store.status()
        else:
            data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
            if len(data) > MAX_INPUT_BYTES:
                raise ValueError("Hook input size limit exceeded")
            payload = json.loads(data.decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("Hook input must be an object")
            cwd = payload.get("cwd")
            if not isinstance(cwd, str) or not Path(cwd).resolve().is_relative_to(Path(options.workspace_root).resolve()):
                output = {}
            else:
                output = store.process(payload)
    except Exception as error:
        # This retry aid preserves the host's own permission and security decisions.
        output = {"systemMessage": f"Tool-first 钩子暂时不可用，保留宿主原有流程。错误类型 {type(error).__name__}。"}
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
