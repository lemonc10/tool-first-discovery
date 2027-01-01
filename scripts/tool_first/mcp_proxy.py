"""Stdio MCP proxy: block repeated identical failing tool calls.

Forwarding is byte-transparent except for a blocked ``tools/call``, which is
answered locally with an MCP tool error result so the model can read the reason
and change course. State is kept per ``server_id + tool name + arguments`` in
SQLite (or in memory when ``directory`` is None).
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from .codex_hooks import classify_response
from .core import AttemptState, Policy, ProgressMonitor, digest


def classify_tool_message(message):
    """Return failure, success or unknown for one tools/call response message."""
    if not isinstance(message, dict):
        return "unknown"
    if "error" in message and "result" not in message:
        return "failure"
    result = message.get("result")
    if not isinstance(result, dict):
        return "unknown"
    kind, _ = classify_response(result)
    if kind != "unknown":
        return kind
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and any(key in structured for key in ("isError", "exit_code", "ok")):
        return "unknown"
    if any(key in result for key in ("isError", "exit_code", "ok")):
        return "unknown"
    # A tools/call result object without explicit failure markers is a success.
    return "success"


def _id_key(identifier):
    # JSON-RPC 1 and "1" are distinct identifiers.
    return json.dumps(identifier, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


SCHEMA_SQL = """CREATE TABLE IF NOT EXISTS failure_gates (
    gate_key TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, stagnant INTEGER NOT NULL DEFAULT 0,
    blocked INTEGER NOT NULL DEFAULT 0, error_tag TEXT NOT NULL DEFAULT '',
    updated REAL NOT NULL)"""

TRANSIENT_LOCK_MARKERS = ("locked", "busy", "readonly")
STATE_FIELDS = "failures,attempts,stagnant,blocked,error_tag,updated"
CHECKPOINT_SQL = SCHEMA_SQL.replace("failure_gates", "gate_checkpoints")
EVENT_SQL = """CREATE TABLE IF NOT EXISTS gate_events (
    event_id TEXT PRIMARY KEY, gate_key TEXT NOT NULL,
    kind TEXT NOT NULL, occurred REAL NOT NULL)"""


class McpGateStore:
    """Shared failure streaks; SQLite when directory is given, memory otherwise."""

    def __init__(self, directory=None, *, failure_limit=2, retention_seconds=3600.0, server_id="default",
                 store_timeout_seconds=0.5):
        if not isinstance(failure_limit, int) or isinstance(failure_limit, bool) or failure_limit < 1:
            raise ValueError("failure_limit must be a positive integer")
        if (not isinstance(retention_seconds, (int, float)) or isinstance(retention_seconds, bool)
                or retention_seconds <= 0 or retention_seconds != retention_seconds
                or retention_seconds == float("inf")):
            raise ValueError("retention_seconds must be a finite positive number")
        if (not isinstance(store_timeout_seconds, (int, float)) or isinstance(store_timeout_seconds, bool)
                or not 0 < store_timeout_seconds < float("inf")):
            raise ValueError("store_timeout_seconds must be a finite positive number")
        self.directory = Path(directory) if directory else None
        self.failure_limit = failure_limit
        self.retention_seconds = float(retention_seconds)
        self.server_id = server_id if isinstance(server_id, str) and server_id else "default"
        self.store_timeout_seconds = float(store_timeout_seconds)
        self._lock = threading.RLock()
        self._memory = {}
        self._pending = {}
        self._origin = uuid.uuid4().hex
        self._sequence = 0
        self._deadline = None
        self._warned = False

    def key(self, tool_name, arguments):
        return digest([self.server_id, tool_name, arguments])

    def _open(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        remaining = (self.store_timeout_seconds if self._deadline is None
                     else max(0.001, self._deadline - time.monotonic()))
        connection = sqlite3.connect(self.directory / "mcp-guard.sqlite3", timeout=min(0.05, remaining))
        try:
            self._ensure_schema(connection)
        except Exception:
            connection.close()
            raise
        return connection

    @staticmethod
    def _has_schema(connection):
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                  "AND name IN ('failure_gates','gate_checkpoints','gate_events')").fetchall()
        return len(rows) == 3

    def _ensure_schema(self, connection):
        """Schema work shares the caller's retry deadline with the data transaction."""
        if self._has_schema(connection):
            return
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            for statement in (SCHEMA_SQL, CHECKPOINT_SQL, EVENT_SQL):
                connection.execute(statement)
            connection.execute("CREATE INDEX IF NOT EXISTS gate_events_key_time "
                               "ON gate_events(gate_key,occurred,event_id)")

    def _database(self, operation):
        """Retry the whole operation under one monotonic deadline, including DDL."""
        self._deadline = time.monotonic() + self.store_timeout_seconds
        attempt = 0
        try:
            while True:
                try:
                    with closing(self._open()) as connection:
                        return True, operation(connection)
                except (sqlite3.Error, OSError) as error:
                    transient = (isinstance(error, sqlite3.OperationalError)
                                 and any(marker in str(error).lower() for marker in TRANSIENT_LOCK_MARKERS))
                    remaining = self._deadline - time.monotonic()
                    if not transient or remaining <= 0:
                        self._warn(error)
                        return False, None
                    attempt += 1
                    time.sleep(min(0.01 * attempt, 0.05, remaining))
        finally:
            self._deadline = None

    def _warn(self, error):
        if not self._warned:
            self._warned = True
            print(f"Tool-first MCP guard state store unavailable ({type(error).__name__}); "
                  "recent records are kept in this process memory only.",
                  file=sys.stderr, flush=True)

    @staticmethod
    def _row_state(row):
        return {"failures": row[0], "attempts": row[1], "stagnant": row[2],
                "blocked": bool(row[3]), "error_tag": row[4], "updated": row[5]}

    def _load(self, key, now):
        if self.directory is None:
            state = self._memory.get(key)
            if state and state.get("updated", 0) < now - self.retention_seconds:
                self._memory.pop(key, None)
                return None
            return dict(state) if state else None
        if self._pending.get(key):
            available, state = self._persist(key)
        else:
            def read(connection):
                row = connection.execute(f"SELECT {STATE_FIELDS} FROM failure_gates WHERE gate_key=?",
                                         (key,)).fetchone()
                return self._row_state(row) if row else None
            available, state = self._database(read)
        current = time.time()
        if available:
            if state and state["updated"] >= current - self.retention_seconds:
                self._remember(key, state, current)
                return dict(state)
            self._memory.pop(key, None)
            return None
        state = self._memory.get(key)
        if state and state.get("updated", 0) >= current - self.retention_seconds:
            return dict(state)
        return None

    def _remember(self, key, state, now):
        expired = [identity for identity, value in self._memory.items()
                   if value["updated"] < now - self.retention_seconds]
        for identity in expired:
            self._memory.pop(identity, None)
            self._pending.pop(identity, None)
        self._memory[key] = dict(state)

    def _updated_state(self, key, existing, kind, now):
        monitor = ProgressMonitor(Policy(max_attempts_per_tool=self.failure_limit,
                                         stagnation_limit=self.failure_limit))
        if existing:
            monitor.states[key] = AttemptState(
                failures=existing["failures"], attempts=existing["attempts"],
                stagnant=existing["stagnant"], blocked=existing["blocked"],
                error_tag=existing["error_tag"])
        monitor.record(key, kind == "success", "" if kind == "success" else "tool_error")
        state = monitor.states[key]
        return {"failures": state.failures, "attempts": state.attempts,
                "stagnant": state.stagnant, "blocked": state.blocked,
                "error_tag": state.error_tag, "updated": now}

    def check(self, key, tool_name):
        with self._lock:
            now = time.time()
            state = self._load(key, now)
            if not state or not state["blocked"]:
                return ""
            return (f"Tool-first blocked repeated identical failing call to {tool_name} "
                    f"({state['failures']} consecutive failures, limit {self.failure_limit}). "
                    "Check the error, change the arguments, or use another tool.")

    def record(self, key, kind):
        if kind not in ("failure", "success", "unknown"):
            raise ValueError("kind must be failure, success or unknown")
        if kind == "unknown":
            return {}
        with self._lock:
            now = time.time()
            record = None
            if self.directory is not None:
                self._sequence += 1
                self._pending.setdefault(key, []).append({
                    "id": f"{self._origin}:{self._sequence:016x}", "kind": kind, "occurred": now})
                available, record = self._persist(key)
                if available and record is None:
                    self._memory.pop(key, None)
                    return {}
            if record is None:
                existing = self._memory.get(key)
                if existing and existing["updated"] < now - self.retention_seconds:
                    existing = None
                record = self._updated_state(key, existing, kind, now)
            self._remember(key, record, now)
            return {field: record[field] for field in ("failures", "attempts", "blocked")}

    @staticmethod
    def _save_state(connection, table, key, state):
        connection.execute(f"INSERT OR REPLACE INTO {table} VALUES(?,?,?,?,?,?,?)",
                           (key, state["failures"], state["attempts"], state["stagnant"],
                            int(state["blocked"]), state["error_tag"], state["updated"]))

    def _replay(self, key, state, kind, occurred):
        if state and state["updated"] < occurred - self.retention_seconds:
            state = None
        return self._updated_state(key, state, kind, occurred)

    def _persist(self, key):
        """Replay uniquely identified pending completions against the shared journal.

        Snapshots cannot merge independently observed successes and failures. Keep
        the recent completion order, checkpoint older history, and acknowledge local
        events only after commit. A check also flushes a blocked key's pending events.
        """
        pending = list(self._pending.get(key, ()))

        def update(connection):
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                now = time.time()
                cutoff = now - self.retention_seconds
                for table in ("gate_events", "gate_checkpoints"):
                    connection.execute(f"DELETE FROM {table} WHERE gate_key IN "
                                       "(SELECT gate_key FROM failure_gates WHERE updated < ?)", (cutoff,))
                connection.execute("DELETE FROM failure_gates WHERE updated < ?", (cutoff,))
                row = connection.execute(f"SELECT {STATE_FIELDS} FROM failure_gates WHERE gate_key=?",
                                         (key,)).fetchone()
                previous = self._row_state(row) if row else None
                checkpoint_row = connection.execute(
                    f"SELECT {STATE_FIELDS} FROM gate_checkpoints WHERE gate_key=?", (key,)).fetchone()
                state = self._row_state(checkpoint_row) if checkpoint_row else None
                has_events = connection.execute("SELECT 1 FROM gate_events WHERE gate_key=? LIMIT 1",
                                                (key,)).fetchone() is not None
                if previous and state is None and not has_events:
                    # Import the aggregate produced by releases before the journal.
                    state = previous
                    self._save_state(connection, "gate_checkpoints", key, state)
                inserted = []
                for event in pending:
                    if event["occurred"] >= cutoff:
                        cursor = connection.execute("INSERT OR IGNORE INTO gate_events VALUES(?,?,?,?)",
                                                    (event["id"], key, event["kind"], event["occurred"]))
                        if cursor.rowcount:
                            inserted.append(event)
                checkpoint = state
                append_only = previous is not None and all(event["occurred"] > previous["updated"]
                                                            for event in inserted)
                if append_only:
                    # The common ordered path only replays new completions. Older
                    # journal rows are read when they reach the checkpoint horizon.
                    state = previous
                    for event in sorted(inserted, key=lambda event: (event["occurred"], event["id"])):
                        state = self._replay(key, state, event["kind"], event["occurred"])
                    older = connection.execute("SELECT kind,occurred FROM gate_events "
                                               "WHERE gate_key=? AND occurred < ? ORDER BY occurred,event_id",
                                               (key, cutoff)).fetchall()
                    for kind, occurred in older:
                        checkpoint = self._replay(key, checkpoint, kind, occurred)
                else:
                    rows = connection.execute("SELECT kind,occurred FROM gate_events "
                                              "WHERE gate_key=? ORDER BY occurred,event_id", (key,)).fetchall()
                    for kind, occurred in rows:
                        state = self._replay(key, state, kind, occurred)
                        if occurred < cutoff:
                            checkpoint = dict(state)
                if checkpoint:
                    self._save_state(connection, "gate_checkpoints", key, checkpoint)
                connection.execute("DELETE FROM gate_events WHERE gate_key=? AND occurred < ?", (key, cutoff))
                if state:
                    self._save_state(connection, "failure_gates", key, state)
                return state

        available, state = self._database(update)
        if available:
            acknowledged = {event["id"] for event in pending}
            remaining = [event for event in self._pending.get(key, ()) if event["id"] not in acknowledged]
            if remaining:
                self._pending[key] = remaining
            else:
                self._pending.pop(key, None)
        return available, state


class McpGuardProxy:
    """Line-delimited JSON-RPC stdio proxy around one upstream MCP server."""

    def __init__(self, command, gate, stdin, stdout, stderr=None):
        if not command:
            raise ValueError("An upstream MCP server command is required")
        self.command = list(command)
        self.gate = gate
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self._write_lock = threading.Lock()
        self._upstream_lock = threading.Lock()
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self.process = None
        self._guard_warned = False

    def _warn_guard(self, error):
        if not self._guard_warned:
            self._guard_warned = True
            print(f"Tool-first MCP observation unavailable ({type(error).__name__}); forwarding unchanged.",
                  file=sys.stderr, flush=True)

    def _write_client(self, data):
        with self._write_lock:
            self.stdout.write(data)
            self.stdout.flush()

    def _write_upstream(self, data):
        with self._upstream_lock:
            if self.process is None or self.process.stdin is None:
                raise BrokenPipeError("upstream is not running")
            self.process.stdin.write(data)
            self.process.stdin.flush()

    @staticmethod
    def _blocked_response(call_id, message):
        response = {"jsonrpc": "2.0", "id": call_id, "result": {
            "content": [{"type": "text", "text": message}], "isError": True}}
        return (json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")

    def handle_client_line(self, raw):
        try:
            message = json.loads(raw.decode("utf-8-sig"))
        except Exception:
            self._write_upstream(raw)
            return
        local_response = None
        try:
            if isinstance(message, dict):
                method = message.get("method")
                params = message.get("params")
                if method == "tools/call" and isinstance(params, dict) and "id" in message:
                    name = params.get("name")
                    if isinstance(name, str) and name:
                        key = self.gate.key(name, params.get("arguments", {}))
                        blocked = self.gate.check(key, name)
                        if blocked:
                            local_response = self._blocked_response(message["id"], blocked)
                        else:
                            with self._pending_lock:
                                self._pending[_id_key(message["id"])] = {"key": key, "tool": name}
                elif method == "notifications/cancelled" and isinstance(params, dict) and "requestId" in params:
                    with self._pending_lock:
                        self._pending.pop(_id_key(params["requestId"]), None)
        except Exception as error:
            self._warn_guard(error)
        if local_response is not None:
            self._write_client(local_response)
            return
        self._write_upstream(raw)

    def handle_upstream_line(self, raw):
        try:
            message = json.loads(raw.decode("utf-8-sig"))
        except Exception:
            message = None
        try:
            if isinstance(message, dict) and "id" in message and "method" not in message:
                with self._pending_lock:
                    call = self._pending.pop(_id_key(message["id"]), None)
                if call is not None:
                    self.gate.record(call["key"], classify_tool_message(message))
        except Exception as error:
            self._warn_guard(error)
        self._write_client(raw)

    def _client_lines(self, stopped):
        """Read complete pipe lines while remaining interruptible on upstream exit."""
        try:
            descriptor = self.stdin.fileno()
        except (AttributeError, OSError, ValueError):
            yield from self.stdin
            return
        peek = None
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            import msvcrt
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetFileType.argtypes = [wintypes.HANDLE]
            kernel.GetFileType.restype = wintypes.DWORD
            handle = msvcrt.get_osfhandle(descriptor)
            if kernel.GetFileType(handle) == 3:  # FILE_TYPE_PIPE
                peek = kernel.PeekNamedPipe
                peek.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                 ctypes.POINTER(wintypes.DWORD)]
                peek.restype = wintypes.BOOL
            elif kernel.GetFileType(handle) != 1:  # redirected regular files can be read to EOF
                raise ValueError("MCP stdio input must be a pipe or redirected binary file")
        buffer = b""
        while not stopped.is_set():
            count = 65536
            if peek is not None:
                available = wintypes.DWORD()
                if not peek(handle, None, 0, None, ctypes.byref(available), None):
                    error = ctypes.get_last_error()
                    if error in (109, 232, 233):
                        break
                    raise OSError(error, "Cannot inspect the MCP input pipe")
                if available.value == 0:
                    stopped.wait(0.02)
                    continue
                count = min(count, available.value)
            elif os.name != "nt":
                import select
                if not select.select([descriptor], [], [], 0.02)[0]:
                    continue
            chunk = os.read(descriptor, count)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                yield line + b"\n"
                if stopped.is_set():
                    return
        if buffer and not stopped.is_set():
            yield buffer

    def _stop(self, process):
        with self._stop_lock:
            if process.stdin:
                try:
                    process.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
            try:
                process.wait(timeout=3)
                return
            except subprocess.TimeoutExpired:
                pass
            try:
                process.terminate()
                process.wait(timeout=3)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    process.kill()
                    process.wait(timeout=3)
                except (subprocess.TimeoutExpired, OSError):
                    pass

    def serve(self):
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.stderr, creationflags=creationflags)
        process = self.process
        stopped = threading.Event()

        def pump_input():
            try:
                for line in self._client_lines(stopped):
                    if stopped.is_set():
                        break
                    self.handle_client_line(line)
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                self._stop(process)

        thread = threading.Thread(target=pump_input, daemon=True)
        thread.start()
        try:
            for line in process.stdout:
                self.handle_upstream_line(line)
        finally:
            stopped.set()
            self._stop(process)
            try:
                process.stdout.close()
            except (OSError, ValueError):
                pass
            thread.join()
        return process.returncode if process.returncode is not None else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Stdio MCP proxy that blocks repeated identical failing tool calls")
    parser.add_argument("--failure-limit", type=int, default=2)
    parser.add_argument("--retention-seconds", type=float, default=3600.0)
    parser.add_argument("--store-timeout-seconds", type=float, default=0.5,
                        help="Total SQLite retry budget per operation, including schema work")
    parser.add_argument("--state-dir", default=str(Path.home() / ".tool-first-discovery" / "mcp-guard"))
    parser.add_argument("--memory-only", action="store_true", help="Keep failure state in this process only")
    parser.add_argument("--server-id", default="")
    parser.add_argument("upstream", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    command = list(options.upstream)
    if command[:1] == ["--"]:
        command.pop(0)
    if not command:
        parser.error("Supply the upstream MCP server command after --")
    try:
        directory = None if options.memory_only else options.state_dir
        server_id = options.server_id or digest(command)
        gate = McpGateStore(directory, failure_limit=options.failure_limit,
                            retention_seconds=options.retention_seconds, server_id=server_id,
                            store_timeout_seconds=options.store_timeout_seconds)
    except ValueError as error:
        parser.error(str(error))
    try:
        proxy = McpGuardProxy(command, gate, sys.stdin.buffer, sys.stdout.buffer)
        return proxy.serve()
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"mcp_guard_proxy failed: {type(error).__name__}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
