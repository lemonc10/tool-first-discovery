"""Provider-neutral command-hook adapter for Claude Code and Gemini CLI.

Each provider codec normalizes its stdin payload into one event shape and
encodes the guard decision back into that provider's stdin/stdout dialect.
A single SQLite state machine (shared with the Codex adapter through the same
ProgressMonitor logic) counts consecutive failures per request.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

from .codex_hooks import CodexHookStore, classify_response
from .core import AttemptState, Policy, ProgressMonitor, digest


MAX_INPUT_BYTES = 8 * 1024 * 1024


class InvalidPayload(ValueError):
    pass


def _text(value):
    return value if isinstance(value, str) else ""


class ClaudeCodeCodec:
    provider = "claude-code"
    EVENT_MAP = {"PreToolUse": "pre", "PostToolUse": "post", "PostToolUseFailure": "post_failure"}

    def normalize(self, payload):
        raw_event = payload.get("hook_event_name")
        event = self.EVENT_MAP.get(raw_event)
        if event is None:
            return {"event": "noop"}
        for field in ("session_id", "cwd", "tool_name"):
            if not isinstance(payload.get(field), str) or not payload[field]:
                raise InvalidPayload(f"missing {field}")
        call_id = _text(payload.get("tool_use_id"))
        if not call_id:
            raise InvalidPayload("missing tool_use_id")
        turn_id = _text(payload.get("prompt_id")) or payload["session_id"]
        return {
            "event": event, "provider": self.provider, "raw_event": raw_event,
            "session_id": payload["session_id"], "turn_id": turn_id, "call_id": call_id,
            "tool_name": payload["tool_name"], "tool_input": payload.get("tool_input"),
            "cwd": payload["cwd"], "agent_id": _text(payload.get("agent_id")),
            "timestamp": _text(payload.get("timestamp")), "payload": payload,
        }

    def classify_post(self, normalized):
        if normalized["event"] == "post_failure":
            if normalized["payload"].get("is_interrupt") is True:
                return "unknown"
            return "failure"
        kind, _ = classify_response(normalized["payload"].get("tool_response"))
        return kind if kind in ("failure", "success") else "success"

    def encode_deny(self, normalized, reason):
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}

    def encode_context(self, normalized, text):
        event_name = normalized.get("raw_event")
        if event_name not in ("PostToolUse", "PostToolUseFailure"):
            event_name = "PostToolUse"
        return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}}


class GeminiCliCodec:
    provider = "gemini-cli"
    EVENT_MAP = {"BeforeTool": "pre", "AfterTool": "post", "BeforeAgent": "prompt"}

    def normalize(self, payload):
        raw_event = payload.get("hook_event_name")
        event = self.EVENT_MAP.get(raw_event)
        if event is None:
            return {"event": "noop"}
        for field in ("session_id", "cwd"):
            if not isinstance(payload.get(field), str) or not payload[field]:
                raise InvalidPayload(f"missing {field}")
        timestamp = _text(payload.get("timestamp"))
        if event == "prompt":
            return {"event": "prompt", "provider": self.provider, "raw_event": raw_event,
                    "session_id": payload["session_id"], "cwd": payload["cwd"],
                    "prompt": payload.get("prompt"), "timestamp": timestamp, "payload": payload}
        if not isinstance(payload.get("tool_name"), str) or not payload["tool_name"]:
            raise InvalidPayload("missing tool_name")
        return {
            "event": event, "provider": self.provider, "raw_event": raw_event,
            "session_id": payload["session_id"], "turn_id": "", "call_id": "",
            "tool_name": payload["tool_name"], "tool_input": payload.get("tool_input"),
            "cwd": payload["cwd"], "agent_id": "", "timestamp": timestamp, "payload": payload,
        }

    def classify_post(self, normalized):
        response = normalized["payload"].get("tool_response")
        if isinstance(response, dict) and response.get("error") not in (None, False, "", [], {}):
            return "failure"
        kind, _ = classify_response(response)
        if kind != "unknown":
            return kind
        return "success"

    def encode_deny(self, normalized, reason):
        return {"decision": "deny", "reason": reason}

    def encode_context(self, normalized, text):
        return {"hookSpecificOutput": {"hookEventName": "AfterTool", "additionalContext": text}}


class GenericCodec:
    """Explicit host events for agents without one of the native hook dialects."""

    provider = "generic"

    def normalize(self, payload):
        if payload.get("event") not in ("pre", "post"):
            raise InvalidPayload("event must be pre or post")
        for field in ("session_id", "turn_id", "call_id", "tool_name", "cwd"):
            if not isinstance(payload.get(field), str) or not payload[field]:
                raise InvalidPayload(f"missing {field}")
        if not Path(payload["cwd"]).is_absolute() or not isinstance(payload.get("tool_input"), dict):
            raise InvalidPayload("cwd must be absolute and tool_input must be an object")
        if payload["event"] == "post" and payload.get("outcome") not in ("success", "failure", "unknown", "cancelled"):
            raise InvalidPayload("post must declare its outcome")
        return {**{key: payload[key] for key in ("event", "session_id", "turn_id", "call_id", "tool_name", "cwd", "tool_input")},
                "provider": self.provider, "agent_id": _text(payload.get("agent_id")),
                "timestamp": "", "payload": payload}

    def classify_post(self, normalized):
        outcome = normalized["payload"]["outcome"]
        return "unknown" if outcome == "cancelled" else outcome

    def encode_deny(self, normalized, reason):
        return {"decision": "deny", "reason": reason}

    def encode_context(self, normalized, text):
        return {"decision": "allow", "context": text}


CODECS = {"claude-code": ClaudeCodeCodec(), "gemini-cli": GeminiCliCodec(), "generic": GenericCodec()}


class UniversalHookStore:
    """Failure streaks, paired calls and Gemini turn markers in one SQLite file."""

    def __init__(self, directory, provider, *, failure_limit=2, max_calls=0, retention_days=7):
        if not isinstance(provider, str) or not provider:
            raise ValueError("provider must be a nonempty string")
        if not isinstance(failure_limit, int) or isinstance(failure_limit, bool) or failure_limit < 1:
            raise ValueError("failure_limit must be a positive integer")
        if not isinstance(max_calls, int) or isinstance(max_calls, bool) or max_calls < 0:
            raise ValueError("max_calls must be a nonnegative integer")
        if (not isinstance(retention_days, (int, float)) or isinstance(retention_days, bool)
                or not math.isfinite(retention_days) or retention_days <= 0):
            raise ValueError("retention_days must be finite and positive")
        self.directory = Path(directory)
        self.provider = provider
        self.failure_limit = failure_limit
        self.max_calls = max_calls
        self.retention_seconds = retention_days * 86400

    def connect(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.directory / "universal-hooks.sqlite3", timeout=2)
        try:
            return self._initialize(connection)
        except Exception:
            connection.close()
            raise

    @staticmethod
    def _initialize(connection):
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""CREATE TABLE IF NOT EXISTS requests (
            request_key TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0, stagnant INTEGER NOT NULL DEFAULT 0,
            blocked INTEGER NOT NULL DEFAULT 0, error_tag TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)""")
        connection.execute("""CREATE TABLE IF NOT EXISTS calls (
            session_key TEXT NOT NULL, call_key TEXT NOT NULL, request_key TEXT NOT NULL,
            turn_key TEXT NOT NULL, provider TEXT NOT NULL, status TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT '', counted INTEGER NOT NULL DEFAULT 1, updated REAL NOT NULL,
            input_key TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (session_key, call_key))""")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(calls)")}
        if "input_key" not in columns:
            connection.execute("ALTER TABLE calls ADD COLUMN input_key TEXT NOT NULL DEFAULT ''")
        connection.execute("""CREATE TABLE IF NOT EXISTS turns (
            session_key TEXT PRIMARY KEY, turn_key TEXT NOT NULL, updated REAL NOT NULL)""")
        connection.execute("CREATE INDEX IF NOT EXISTS calls_turn ON calls(provider, turn_key, status, counted)")
        connection.execute("CREATE INDEX IF NOT EXISTS calls_updated ON calls(updated)")
        connection.execute("CREATE INDEX IF NOT EXISTS calls_input ON calls(session_key, input_key, status, updated)")
        connection.execute("CREATE INDEX IF NOT EXISTS requests_updated ON requests(updated)")
        connection.execute("CREATE INDEX IF NOT EXISTS turns_updated ON turns(updated)")
        connection.commit()
        return connection

    def _cleanup(self, connection, cutoff):
        connection.execute("DELETE FROM calls WHERE updated < ?", (cutoff,))
        connection.execute("DELETE FROM requests WHERE updated < ?", (cutoff,))
        connection.execute("DELETE FROM turns WHERE updated < ?", (cutoff,))

    def _session_key(self, session_id):
        return digest(["session", self.provider, session_id])

    @staticmethod
    def _turn_key(provider, session_key, turn_id):
        return digest(["turn", provider, session_key, turn_id])

    def _current_turn(self, connection, session_key, now):
        row = connection.execute("SELECT turn_key, updated FROM turns WHERE session_key=?",
                                 (session_key,)).fetchone()
        if row and row[1] >= now - self.retention_seconds:
            return row[0]
        return self._turn_key(self.provider, session_key, "session")

    def _request_key(self, session_key, turn_key, normalized):
        return digest(["request", self.provider, session_key, turn_key,
                       normalized.get("agent_id", ""), normalized["tool_name"],
                       str(Path(normalized["cwd"]).resolve()), normalized.get("tool_input")])

    def _input_key(self, normalized):
        return digest([self.provider, normalized.get("agent_id", ""), normalized["tool_name"],
                       str(Path(normalized["cwd"]).resolve()), normalized.get("tool_input")])

    def begin_turn(self, session_id, prompt, timestamp):
        now = time.time()
        session_key = self._session_key(session_id)
        turn_key = digest(["turn", self.provider, session_key, timestamp, prompt])
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._cleanup(connection, now - self.retention_seconds)
            connection.execute("INSERT OR REPLACE INTO turns VALUES(?,?,?)", (session_key, turn_key, now))
        return turn_key

    def _denial(self):
        return (f"Tool-first 已拦截本轮重复失败的相同工具调用，连续失败阈值为 {self.failure_limit}。"
                "请根据实际错误修改输入、选择替代工具或向用户说明具体缺口。")

    def _blocked_notice(self):
        return (f"Tool-first 已记录同一工具同一输入连续 {self.failure_limit} 次执行失败。"
                "后续相同调用会被拦截，请检查错误、修正参数或换用合适工具。")

    def process(self, normalized, *, kind=""):
        event = normalized["event"]
        if event == "prompt":
            self.begin_turn(normalized["session_id"], normalized.get("prompt"),
                            normalized.get("timestamp") or str(time.time_ns()))
            return {}
        if event in ("post", "post_failure") and kind not in ("success", "failure", "unknown"):
            raise ValueError("Completion kind must be success, failure or unknown")
        now = time.time()
        session_key = self._session_key(normalized["session_id"])
        call_id = normalized.get("call_id", "")
        input_key = self._input_key(normalized)
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._cleanup(connection, now - self.retention_seconds)
            if event == "pre":
                if normalized.get("turn_id"):
                    turn_key = self._turn_key(self.provider, session_key, normalized["turn_id"])
                else:
                    turn_key = self._current_turn(connection, session_key, now)
                request_key = self._request_key(session_key, turn_key, normalized)
                if call_id:
                    call_key = digest(["call", call_id])
                else:
                    call_key = digest(["pre", session_key, uuid4().hex, input_key])
                call = connection.execute("SELECT status FROM calls WHERE session_key=? AND call_key=?",
                                          (session_key, call_key)).fetchone()
                if call:
                    return {"deny": self._denial()} if call[0] == "denied" else {}
                row = connection.execute("SELECT blocked FROM requests WHERE request_key=?",
                                         (request_key,)).fetchone()
                blocked = bool(row and row[0])
                if self.max_calls:
                    count = connection.execute(
                        "SELECT count(*) FROM calls WHERE provider=? AND turn_key=? AND counted=1 AND status!='denied'",
                        (self.provider, turn_key)).fetchone()[0]
                    if count >= self.max_calls:
                        return {"deny": "Tool-first 当前轮次的可配置调用预算已耗尽，请汇总结果并调整计划。"}
                connection.execute(
                    "INSERT INTO calls(session_key,call_key,request_key,turn_key,provider,status,kind,counted,updated,input_key) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (session_key, call_key, request_key, turn_key, self.provider,
                     "denied" if blocked else "pending", "", 1, now, input_key))
                return {"deny": self._denial()} if blocked else {}
            if event not in ("post", "post_failure"):
                return {}
            if normalized.get("turn_id"):
                turn_key = self._turn_key(self.provider, session_key, normalized["turn_id"])
            else:
                turn_key = self._current_turn(connection, session_key, now)
            request_key = self._request_key(session_key, turn_key, normalized)
            if call_id:
                call_key = digest(["call", call_id])
            else:
                # Pair an id-less completion with an outstanding call, including
                # its original turn. Completion timestamps are not unique ids.
                pending = connection.execute(
                    "SELECT call_key,request_key FROM calls WHERE session_key=? AND input_key=? "
                    "AND status='pending' AND counted=1 ORDER BY updated, rowid LIMIT 1",
                    (session_key, input_key)).fetchone()
                if pending is None:
                    return {}
                call_key, request_key = pending
            call = connection.execute(
                "SELECT request_key,status,kind FROM calls WHERE session_key=? AND call_key=?",
                (session_key, call_key)).fetchone()
            if call is None or call[1] in ("denied", "completed"):
                return {}
            if self.provider == "generic" and call[0] != request_key:
                return {}
            request_key = call[0]
            connection.execute(
                "UPDATE calls SET status='completed', kind=?, updated=? WHERE session_key=? AND call_key=?",
                (kind, now, session_key, call_key))
            if kind == "unknown":
                return {}
            row = connection.execute(
                "SELECT failures,attempts,stagnant,blocked,error_tag FROM requests WHERE request_key=?",
                (request_key,)).fetchone()
            monitor = ProgressMonitor(Policy(max_attempts_per_tool=self.failure_limit,
                                             stagnation_limit=self.failure_limit))
            if row:
                monitor.states[request_key] = AttemptState(
                    failures=row[0], attempts=row[1], stagnant=row[2],
                    blocked=bool(row[3]), error_tag=row[4])
            monitor.record(request_key, kind == "success", "" if kind == "success" else "tool_error")
            state = monitor.states[request_key]
            connection.execute("INSERT OR REPLACE INTO requests VALUES(?,?,?,?,?,?,?)",
                               (request_key, state.failures, state.attempts, state.stagnant,
                                int(state.blocked), state.error_tag, now))
            if kind == "failure" and state.blocked:
                return {"context": self._blocked_notice()}
            return {}

    def status(self):
        with closing(self.connect()) as connection:
            calls = dict(connection.execute("SELECT status,count(*) FROM calls GROUP BY status"))
            results = dict(connection.execute("SELECT kind,count(*) FROM calls WHERE status='completed' GROUP BY kind"))
            blocked = connection.execute("SELECT count(*) FROM requests WHERE blocked=1").fetchone()[0]
        return {"provider": self.provider, "calls": calls, "results": results,
                "blocked_requests": blocked, "failure_limit": self.failure_limit,
                "max_calls_per_turn": self.max_calls, "retention_days": self.retention_seconds / 86400,
                "stored_content": "Hashed identities and counters. No tool input, output, command, URL, or transcript text."}

    def reset(self):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            calls = connection.execute("DELETE FROM calls").rowcount
            requests = connection.execute("DELETE FROM requests").rowcount
            turns = connection.execute("DELETE FROM turns").rowcount
        return {"cleared_calls": calls, "cleared_requests": requests, "cleared_turns": turns}


def _read_payload():
    data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError("Hook input size limit exceeded")
    payload = json.loads(data.decode("utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("Hook input must be an object")
    return payload


def _in_workspace(cwd, workspace_root):
    return (isinstance(cwd, str) and bool(cwd)
            and Path(cwd).resolve().is_relative_to(Path(workspace_root).resolve()))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Provider-neutral Tool-first command-hook adapter")
    parser.add_argument("--provider", required=True, choices=(*CODECS, "codex"))
    parser.add_argument("--host-id", default="", help="Required namespace for a generic host")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--failure-limit", type=int, default=2)
    parser.add_argument("--max-calls", type=int, default=0)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--reset", action="store_true")
    options = parser.parse_args(argv)
    if options.provider == "generic" and not options.host_id.strip():
        parser.error("--host-id is required for a generic host")
    if options.provider != "generic" and options.host_id:
        parser.error("--host-id only applies to generic hosts")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        if options.provider == "codex":
            store = CodexHookStore(options.state_dir, failure_limit=options.failure_limit,
                                   max_calls=options.max_calls)
            if options.reset:
                output = store.reset()
            elif options.status:
                output = store.status()
            else:
                payload = _read_payload()
                cwd = payload.get("cwd")
                output = store.process(payload) if _in_workspace(cwd, options.workspace_root) else {}
        else:
            codec = CODECS[options.provider]
            state_dir = (Path(options.state_dir) / ("generic-" + digest(options.host_id))
                         if options.provider == "generic" else options.state_dir)
            store = UniversalHookStore(state_dir, options.provider,
                                       failure_limit=options.failure_limit, max_calls=options.max_calls)
            if options.reset:
                output = store.reset()
            elif options.status:
                output = store.status()
            else:
                payload = _read_payload()
                normalized = codec.normalize(payload)
                if normalized.get("event") == "noop":
                    output = {}
                elif not _in_workspace(normalized.get("cwd"), options.workspace_root):
                    output = {}
                elif normalized["event"] == "prompt":
                    store.process(normalized)
                    output = {}
                else:
                    kind = codec.classify_post(normalized) if normalized["event"] in ("post", "post_failure") else ""
                    result = store.process(normalized, kind=kind)
                    if result.get("deny"):
                        output = codec.encode_deny(normalized, result["deny"])
                    elif result.get("context"):
                        output = codec.encode_context(normalized, result["context"])
                    else:
                        output = {}
    except InvalidPayload:
        output = {"systemMessage": "Tool-first 未收到完整的宿主事件，本次保留正常工具流程。"}
    except Exception as error:
        # This retry aid preserves the host's own permission and security decisions.
        output = {"systemMessage": f"Tool-first 钩子暂时不可用，保留宿主原有流程。错误类型 {type(error).__name__}。"}
    if options.provider == "generic" and not (options.status or options.reset):
        output.setdefault("decision", "allow")
        if "systemMessage" in output:
            output["guard_status"] = "unavailable"
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
