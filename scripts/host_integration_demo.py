"""Run synchronous host callbacks locally without modifying an agent application."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile

from tool_first import Engine, Policy, Session, ToolCatalog, ToolError, ToolResult, ToolSpec, Validation


class LocalExampleHost:
    """Provide tool discovery and invocation through a small local host interface."""

    def __init__(self):
        self.calls = []
        self.discoveries = []

    def list_tools_for(self, capability):
        self.discoveries.append(capability)
        if capability != "example_read":
            return []
        return [
            {"id": tool_id, "capabilities": ["example_read"], "version": "1", "priority": priority,
             "description": "Read the local example file", "argument_schema": {"required": {"path": "string"}}}
            for tool_id, priority in (("host.primary", 10), ("host.fallback", 20))
        ]

    def invoke(self, tool_id, arguments):
        self.calls.append(tool_id)
        if tool_id == "host.primary":
            raise ToolError("unsupported_format", "The example primary reader cannot read this format")
        if tool_id == "host.fallback":
            return {"text": Path(arguments["path"]).read_text(encoding="utf-8")}
        raise ToolError("no_capability", "Unknown example host tool")


def create_host_engine(host, *, policy=None, event_sink=None):
    """Adapt this example's host interface. invoke returns data or raises ToolError."""
    def discover(capability):
        for definition in host.list_tools_for(capability):
            def invoke(arguments, tool_id=definition["id"]):
                return ToolResult(host.invoke(tool_id, arguments))
            yield ToolSpec(
                id=definition["id"], capabilities=tuple(definition["capabilities"]),
                description=definition.get("description", ""), version=definition["version"],
                priority=definition.get("priority", 100), argument_schema=definition.get("argument_schema", {}),
                handler=invoke,
            )
    return Engine(ToolCatalog(discover_callback=discover), policy=policy, event_sink=event_sink)


def run_demo():
    expected_text = "A local file read through the host tool callback.\n"
    with tempfile.TemporaryDirectory(prefix="tool-first-host-") as directory:
        path = Path(directory) / "example.txt"
        path.write_text(expected_text, encoding="utf-8")
        host = LocalExampleHost()
        events = []
        engine = create_host_engine(host, event_sink=events.append)
        session = Session(Policy(max_calls=3))

        def verify(arguments, data):
            accepted = isinstance(data, dict) and data.get("text") == expected_text
            return Validation(accepted, "Compare the returned text with the local example file")

        results = [engine.execute(
            "example_read", {"path": str(path)}, verify, "example-text-v1", session=session,
        ).to_dict() for _ in range(3)]
        return {
            "scope": "Local example host. No external agent runtime is modified.",
            "statuses": [result["status"] for result in results],
            "host_calls": host.calls, "host_discoveries": host.discoveries,
            "task_calls": session.calls, "task_discoveries": session.discoveries,
            "event_count": len(events), "results": results,
        }


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    report = run_demo()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["statuses"] == ["SUCCESS", "SUCCESS", "BUDGET_EXHAUSTED"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
