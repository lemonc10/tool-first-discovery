from __future__ import annotations

from dataclasses import asdict, dataclass, field
from contextlib import closing
import hashlib
import importlib
import importlib.util
import json
import math
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Callable


def digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ToolError(Exception):
    def __init__(self, tag: str, message: str, progress_token: str = ""):
        super().__init__(message)
        self.tag = tag
        self.progress_token = progress_token


@dataclass
class ToolResult:
    data: Any = None
    ok: bool = True
    error_tag: str = ""
    message: str = ""
    progress_token: str = ""


@dataclass
class Validation:
    accepted: bool
    message: str = ""
    progress_token: str = ""
    error_tag: str = "validation_failed"


def _is_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and (not isinstance(value, float) or math.isfinite(value)))


_ARGUMENT_TYPES = {
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": _is_number,
    "boolean": lambda value: isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}


def validate_argument_schema(schema) -> str:
    """Return a configuration error for unsupported argument-schema declarations."""
    if not isinstance(schema, dict):
        return "argument_schema must be an object"
    if set(schema) - {"required", "optional"}:
        return "argument_schema supports only required and optional field maps"
    declared = set()
    for section in ("required", "optional"):
        fields = schema.get(section, {})
        if not isinstance(fields, dict):
            return f"argument_schema.{section} must be an object mapping names to types"
        for name, kind in fields.items():
            if not isinstance(name, str) or not name:
                return "Argument names must be nonempty strings"
            if not isinstance(kind, str) or kind not in _ARGUMENT_TYPES:
                return f"Unsupported type for argument {name}"
            if name in declared:
                return f"Argument {name} is declared in both required and optional"
            declared.add(name)
    return ""


def validate_arguments(schema: dict, arguments: dict) -> str:
    """Check declared argument names and types before a handler runs. Returns an error message or ''."""
    if not isinstance(arguments, dict):
        return "Tool arguments must be a mapping"
    problem = validate_argument_schema(schema)
    if problem:
        raise ValueError(problem)
    required = schema.get("required", {})
    optional = schema.get("optional", {})
    for name, kind in required.items():
        check = _ARGUMENT_TYPES.get(kind)
        if name not in arguments:
            return f"Missing required argument: {name}"
        if check is None or not check(arguments[name]):
            return f"Argument {name} must be of type {kind}"
    for name, kind in optional.items():
        if name in arguments:
            check = _ARGUMENT_TYPES.get(kind)
            if check is None or not check(arguments[name]):
                return f"Argument {name} must be of type {kind}"
    return ""


@dataclass(frozen=True)
class Policy:
    max_calls: int = 8
    max_discoveries: int = 4
    max_attempts_per_tool: int = 4
    stagnation_limit: int = 2
    deadline_seconds: float = 60.0
    memory_ttl_seconds: float = 30 * 86400

    def __post_init__(self):
        for name in ("max_calls", "max_discoveries", "max_attempts_per_tool", "stagnation_limit"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if any(not _is_number(value) or value <= 0
               for value in (self.deadline_seconds, self.memory_ttl_seconds)):
            raise ValueError("Time limits must be finite positive numbers")


@dataclass
class ToolSpec:
    id: str
    capabilities: tuple[str, ...]
    description: str = ""
    version: str = "1"
    priority: int = 100
    entrypoint: str = ""
    handler: Callable[[dict], ToolResult] | None = field(default=None, repr=False)
    suffixes: tuple[str, ...] = ()
    output_suffixes: tuple[str, ...] = ()
    required_executable: str = ""
    argument_schema: dict = field(default_factory=dict)
    base_directory: Path | None = field(default=None, repr=False)

    def supports(self, arguments: dict) -> bool:
        path = arguments.get("path")
        if self.suffixes and isinstance(path, str) and path:
            if Path(path).suffix.casefold() not in {s.casefold() for s in self.suffixes}:
                return False
        output = arguments.get("output")
        if self.output_suffixes and isinstance(output, str) and output:
            if Path(output).suffix.casefold() not in {s.casefold() for s in self.output_suffixes}:
                return False
        return True

    def definition(self) -> dict:
        return {"id": self.id, "capabilities": list(self.capabilities), "description": self.description,
                "version": self.version, "loaded": self.handler is not None,
                "argument_schema": json.loads(json.dumps(self.argument_schema))}


class ToolCatalog:
    """Discover real local definitions and lazily load their Python handlers."""

    def __init__(self, manifests=(), discover_callback=None):
        self.manifests = tuple(Path(path) for path in manifests)
        self.discover_callback = discover_callback
        self.tools: dict[str, ToolSpec] = {}
        self._scanned_paths: set[Path] = set()
        self._contracts: dict[str, str] = {}

    @staticmethod
    def _contract(tool):
        return digest([tool.version, tool.capabilities, tool.entrypoint, tool.argument_schema])

    def register(self, tool: ToolSpec):
        if not tool.id or not tool.capabilities or not (tool.handler or tool.entrypoint):
            raise ValueError("A tool needs an id, capabilities, and an executable handler")
        problem = validate_argument_schema(tool.argument_schema)
        if problem:
            raise ValueError(f"Invalid schema for {tool.id}: {problem}")
        current = self.tools.get(tool.id)
        if current is not None and current is not tool:
            raise ValueError(f"Duplicate tool id {tool.id}")
        self.tools[tool.id] = tool
        self._contracts[tool.id] = self._contract(tool)

    def _scan(self):
        for manifest in self.manifests:
            paths = sorted(manifest.glob("*.json")) if manifest.is_dir() else [manifest]
            for path in paths:
                if path.resolve() in self._scanned_paths:
                    continue
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                definitions = data["tools"]
                for row in definitions:
                    spec = ToolSpec(
                        id=row["id"], capabilities=tuple(row["capabilities"]),
                        description=row.get("description", ""), version=str(row.get("version", "1")),
                        priority=int(row.get("priority", 100)), entrypoint=row["entrypoint"],
                        suffixes=tuple(row.get("suffixes", ())),
                        output_suffixes=tuple(row.get("output_suffixes", ())),
                        required_executable=row.get("required_executable", ""),
                        argument_schema=row.get("argument_schema", {}),
                        base_directory=path.resolve().parent,
                    )
                    if spec.required_executable:
                        from .builtins import find_browser
                        if spec.required_executable == "browser" and not find_browser():
                            continue
                    self.register(spec)
                self._scanned_paths.add(path.resolve())

    def discover(self, capability: str, arguments: dict) -> list[ToolSpec]:
        self._scan()
        if self.discover_callback:
            for tool in self.discover_callback(capability):
                current = self.tools.get(tool.id)
                if current is None:
                    self.register(tool)
                elif self._contracts[tool.id] != self._contract(tool):
                    raise ValueError(f"Provider changed the definition of {tool.id} during execution")
        return sorted((tool for tool in self.tools.values()
                       if capability in tool.capabilities and tool.supports(arguments)),
                      key=lambda tool: (tool.priority, tool.id))

    def load(self, tool: ToolSpec):
        if tool.handler is None:
            module_name, separator, attribute = tool.entrypoint.partition(":")
            if not separator or not module_name or not attribute:
                raise ToolError("load_failed", "Invalid Python entrypoint")
            try:
                if module_name.endswith(".py"):
                    location = (tool.base_directory or Path.cwd()) / module_name
                    name = "_tool_first_plugin_" + digest([str(location.resolve()), tool.version])[:20]
                    definition = importlib.util.spec_from_file_location(name, location.resolve())
                    if definition is None or definition.loader is None:
                        raise ImportError("No loader for this plugin")
                    module = importlib.util.module_from_spec(definition)
                    sys.modules[name] = module
                    try:
                        definition.loader.exec_module(module)
                    except Exception:
                        sys.modules.pop(name, None)
                        raise
                else:
                    module = importlib.import_module(module_name)
                handler = getattr(module, attribute)
            except Exception as error:
                raise ToolError("load_failed", f"Cannot load {tool.id}: {type(error).__name__}") from error
            if not callable(handler):
                raise ToolError("load_failed", "Entrypoint is not callable")
            tool.handler = handler
        return tool.handler


class MemoryStore:
    """Remember verified provider choices without retaining task content."""

    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.execute("""CREATE TABLE IF NOT EXISTS recipes (
                profile TEXT NOT NULL, tool TEXT NOT NULL, version TEXT NOT NULL,
                validator TEXT NOT NULL, verified REAL NOT NULL,
                PRIMARY KEY (profile, tool, validator))""")
        except Exception:
            connection.close()
            raise
        return connection

    def preferred(self, profile: str, validator: str, tools: list[ToolSpec], ttl: float) -> list[str]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "SELECT tool, version FROM recipes WHERE profile=? AND validator=? AND verified>=? ORDER BY verified DESC",
                (profile, validator, time.time() - ttl),
            ).fetchall()
        current = {tool.id: tool.version for tool in tools}
        return [tool_id for tool_id, version in rows if current.get(tool_id) == version]

    def remember(self, profile: str, tool: ToolSpec, validator: str):
        with closing(self._connect()) as connection, connection:
            connection.execute("INSERT OR REPLACE INTO recipes VALUES (?, ?, ?, ?, ?)",
                               (profile, tool.id, tool.version, validator, time.time()))

    def forget(self, profile: str, tool_id: str, validator: str):
        with closing(self._connect()) as connection, connection:
            connection.execute("DELETE FROM recipes WHERE profile=? AND tool=? AND validator=?",
                               (profile, tool_id, validator))


@dataclass
class AttemptState:
    attempts: int = 0
    failures: int = 0
    stagnant: int = 0
    seen_progress: set[str] = field(default_factory=set)
    blocked: bool = False
    error_tag: str = ""


class ProgressMonitor:
    """Shared state machine for the runtime and history inspection CLI."""

    def __init__(self, policy: Policy):
        self.policy = policy
        self.states: dict[str, AttemptState] = {}

    def record(self, tool_id: str, ok: bool, error_tag="", progress_token="") -> str:
        state = self.states.setdefault(tool_id, AttemptState())
        state.attempts += 1
        if ok:
            state.failures = 0
            state.stagnant = 0
            state.error_tag = ""
            # A verified success ends the failure streak, so later attempts get a fresh budget.
            state.attempts = 0
            # A late result cannot silently clear a task's blocked provider.
            return "CONTINUE"
        state.failures += 1
        state.error_tag = error_tag
        novel = bool(progress_token and progress_token not in state.seen_progress)
        if progress_token:
            state.seen_progress.add(progress_token)
        state.stagnant = 0 if novel else state.stagnant + 1
        if error_tag == "invalid_argument":
            return "NEEDS_INPUT"
        if error_tag in {"permission", "authentication_required"}:
            return "NEEDS_AUTHORIZATION"
        immediate = error_tag in {"missing_data", "unsupported_format", "no_capability", "load_failed", "invalid_result"}
        if immediate or state.attempts >= self.policy.max_attempts_per_tool or state.stagnant >= self.policy.stagnation_limit:
            state.blocked = True
            return "STOP_RETRY_AND_DISCOVER"
        return "RETRY_ONCE"

    def replay(self, history: list[dict]):
        decisions = {}
        for event in history:
            tool_id = event.get("tool_id") or event.get("capability")
            if not tool_id:
                raise ValueError("History entry needs tool_id or capability")
            decisions[tool_id] = self.record(tool_id, event.get("ok", True),
                                              event.get("error_tag", ""), event.get("progress_token", ""))
        return decisions


@dataclass
class Outcome:
    status: str
    capability: str
    tool_id: str = ""
    data: Any = None
    message: str = ""
    attempts: int = 0
    events: list[dict] = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


@dataclass
class Session:
    """Reuse this object throughout one user task, including model decision turns."""

    policy: Policy = field(default_factory=Policy)
    started: float = field(default_factory=time.monotonic)
    calls: int = 0
    discoveries: int = 0
    monitor: ProgressMonitor = field(init=False)
    known_tools: dict[str, set[str]] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        self.monitor = ProgressMonitor(self.policy)


class Engine:
    """Execute one capability request through real tools and an independent validator."""

    def __init__(self, catalog: ToolCatalog, policy: Policy | None = None,
                 memory: MemoryStore | None = None, event_sink=None):
        self.catalog = catalog
        self.policy = policy or Policy()
        self.memory = memory
        self.event_sink = event_sink

    @staticmethod
    def profile(capability: str, arguments: dict, context_key: str) -> str:
        from urllib.parse import urlsplit
        url = arguments.get("url")
        path = arguments.get("path")
        output = arguments.get("output")
        try:
            host = urlsplit(url).netloc if isinstance(url, str) else ""
        except ValueError:
            host = ""
        return digest({"capability": capability,
                       "host": host,
                       "extension": Path(path).suffix.casefold() if isinstance(path, str) else "",
                       "output_extension": Path(output).suffix.casefold() if isinstance(output, str) else "",
                       "keys": sorted(str(key) for key in arguments), "context": context_key})

    def execute(self, capability: str, arguments: dict, validator=None,
                validator_id="", context_key="", session: Session | None = None) -> Outcome:
        session = session or Session(self.policy)
        policy = session.policy
        started = session.started
        monitor = session.monitor
        events = []
        initial_calls = session.calls
        last_message = ""
        last_tool = ""

        def emit(kind, **details):
            event = {"sequence": len(events) + 1, "event": kind, **details}
            events.append(event)
            if self.event_sink:
                try:
                    self.event_sink(event)
                except Exception as error:
                    events.append({"sequence": len(events) + 1, "event": "event_sink_error",
                                   "error_type": type(error).__name__})

        def finish(status, data=None, message=""):
            calls = session.calls - initial_calls
            emit("finished", status=status, calls=calls, task_calls=session.calls)
            return Outcome(status, capability, last_tool, data, message, calls, events)

        def memory_call(method, *values):
            if not self.memory:
                return None
            try:
                return getattr(self.memory, method)(*values)
            except Exception as error:
                emit("memory_unavailable", error_type=type(error).__name__)
                return None

        if not isinstance(arguments, dict) or any(not isinstance(key, str) for key in arguments):
            return finish("NEEDS_INPUT", message="Tool arguments must be an object with string field names")
        try:
            request_key = digest({"capability": capability, "arguments": arguments, "validator": validator_id})
            profile = self.profile(capability, arguments, context_key)
        except (TypeError, ValueError, RecursionError) as error:
            return finish("NEEDS_INPUT", message=f"Tool arguments could not be processed: {error}")
        while session.calls < policy.max_calls:
            if time.monotonic() - started >= policy.deadline_seconds:
                return finish("BUDGET_EXHAUSTED", message="Execution time budget exhausted")
            known = session.known_tools.get(request_key, set())
            cached = [self.catalog.tools[tool_id] for tool_id in known if tool_id in self.catalog.tools]
            can_reuse = (session.calls == initial_calls and any(
                not monitor.states.get(request_key + tool.id, AttemptState()).blocked for tool in cached))
            if can_reuse:
                candidates = sorted(cached, key=lambda item: (item.priority, item.id))
                emit("candidates_reused", capability=capability, candidates=[tool.id for tool in candidates])
            elif session.discoveries >= policy.max_discoveries:
                # A request whose discovered tools are already blocked keeps its blocked status
                # even after the discovery budget is spent, instead of turning into a budget error.
                blocked_known = bool(known) and all(
                    monitor.states.get(request_key + tool_id, AttemptState()).blocked for tool_id in known)
                if blocked_known and session.calls == initial_calls:
                    return finish("BLOCKED", message=last_message or "No usable tool supplies this capability")
                return finish("BUDGET_EXHAUSTED", message="Discovery budget exhausted")
            else:
                session.discoveries += 1
                try:
                    candidates = self.catalog.discover(capability, arguments)
                except Exception as error:
                    return finish("DISCOVERY_FAILED", message=f"{type(error).__name__}: {error}")
                session.known_tools.setdefault(request_key, set()).update(tool.id for tool in candidates)
                emit("discovered", capability=capability, candidates=[tool.id for tool in candidates])
            usable = [tool for tool in candidates if not monitor.states.get(request_key + tool.id, AttemptState()).blocked]
            try:
                problems = [(tool, validate_arguments(tool.argument_schema, arguments)) for tool in usable]
            except (ValueError, TypeError) as error:
                return finish("DISCOVERY_FAILED", message=f"Invalid tool argument schema: {error}")
            compatible = [tool for tool, problem in problems if not problem]
            if usable and not compatible:
                last_tool = usable[0].id
                return finish("NEEDS_INPUT", message=problems[0][1])
            if validator is None or not validator_id:
                return finish("NEEDS_VERIFICATION", message="Provide a validator and its versioned id before execution")
            if not usable:
                return finish("BLOCKED" if candidates else "NEEDS_CAPABILITY", message=last_message or "No usable tool supplies this capability")
            preferred = memory_call("preferred", profile, validator_id, candidates, policy.memory_ttl_seconds) or []
            rank = {tool_id: index for index, tool_id in enumerate(preferred)}
            compatible.sort(key=lambda tool: (rank.get(tool.id, len(rank)), tool.priority, tool.id))
            tool = compatible[0]
            state_key = request_key + tool.id
            last_tool = tool.id
            emit("selected", tool_id=tool.id, from_memory=tool.id in rank)
            while session.calls < policy.max_calls:
                if time.monotonic() - started >= policy.deadline_seconds:
                    return finish("BUDGET_EXHAUSTED", message="Execution time budget exhausted")
                session.calls += 1
                emit("invoking", tool_id=tool.id, attempt=session.calls - initial_calls, task_attempt=session.calls)
                try:
                    handler = self.catalog.load(tool)
                    result = handler(dict(arguments))
                    if not isinstance(result, ToolResult):
                        raise ToolError("invalid_result", "Tool handlers must return ToolResult")
                except ToolError as error:
                    result = ToolResult(ok=False, error_tag=error.tag, message=str(error), progress_token=error.progress_token)
                except PermissionError as error:
                    result = ToolResult(ok=False, error_tag="permission", message=str(error))
                except Exception as error:
                    result = ToolResult(ok=False, error_tag="tool_error", message=f"{type(error).__name__}: {error}")
                if time.monotonic() - started >= policy.deadline_seconds:
                    return finish("BUDGET_EXHAUSTED", message="Tool returned after the execution deadline")
                if result.ok:
                    try:
                        check = validator(arguments, result.data)
                        if not isinstance(check, Validation):
                            raise TypeError("Validators must return Validation")
                    except Exception as error:
                        emit("validator_error", tool_id=tool.id, error_type=type(error).__name__)
                        return finish("VERIFICATION_FAILED", message=f"Validator could not run: {error}")
                    if time.monotonic() - started >= policy.deadline_seconds:
                        return finish("BUDGET_EXHAUSTED", message="Validation exceeded the execution deadline")
                    emit("validated", tool_id=tool.id, accepted=check.accepted, message=check.message)
                    if check.accepted:
                        monitor.record(state_key, True)
                        memory_call("remember", profile, tool, validator_id)
                        return finish("SUCCESS", result.data, check.message)
                    result.ok = False
                    result.error_tag = check.error_tag
                    result.message = check.message
                    result.progress_token = check.progress_token
                last_message = result.message
                memory_call("forget", profile, tool.id, validator_id)
                decision = monitor.record(state_key, False, result.error_tag, result.progress_token)
                emit("result", tool_id=tool.id, error_tag=result.error_tag, decision=decision,
                     consecutive_failures=monitor.states[state_key].failures,
                     stagnant_failures=monitor.states[state_key].stagnant)
                if decision in {"NEEDS_INPUT", "NEEDS_AUTHORIZATION"}:
                    return finish(decision, message=result.message)
                if decision == "STOP_RETRY_AND_DISCOVER":
                    emit("blocked", tool_id=tool.id)
                    break
        return finish("BUDGET_EXHAUSTED", message="Tool call budget exhausted")
