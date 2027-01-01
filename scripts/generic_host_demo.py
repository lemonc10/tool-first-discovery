"""A local host that obeys generic hook decisions before real file reads."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile


def run_demo():
    adapter = Path(__file__).resolve().with_name("hook_adapter.py")
    with tempfile.TemporaryDirectory(prefix="tool-first-host-") as directory:
        root = Path(directory)
        good = root / "readable.txt"
        good.write_text("Verified local document", encoding="utf-8")
        command = [sys.executable, "-X", "utf8", "-B", str(adapter), "--provider", "generic",
                   "--host-id", "demo-host", "--workspace-root", str(root), "--state-dir", str(root / "state")]
        executions = []

        def hook(payload):
            completed = subprocess.run(command, input=json.dumps(payload), capture_output=True,
                                       text=True, encoding="utf-8", check=True, timeout=15)
            if completed.stderr:
                raise RuntimeError("Hook wrote unexpected diagnostics")
            return json.loads(completed.stdout)

        def attempt(call, turn, path):
            pre = {"event": "pre", "session_id": "demo-session", "turn_id": turn, "call_id": call,
                   "tool_name": "read_document", "tool_input": {"path": str(path)}, "cwd": str(root)}
            decision = hook(pre)
            if decision.get("guard_status") == "unavailable":
                raise RuntimeError("The demo guard is unavailable")
            if decision.get("decision") == "deny":
                return {"call": call, "status": "BLOCKED", "executed": False}
            executions.append(call)
            try:
                content = path.read_text(encoding="utf-8")
            except OSError:
                hook({**pre, "event": "post", "outcome": "failure"})
                return {"call": call, "status": "FAILURE", "executed": True}
            hook({**pre, "event": "post", "outcome": "success"})
            return {"call": call, "status": "SUCCESS", "executed": True, "content": content}

        missing = root / "missing.txt"
        results = [attempt("one", "turn-1", missing), attempt("two", "turn-1", missing),
                   attempt("three", "turn-1", missing), attempt("fixed", "turn-1", good),
                   attempt("next-turn", "turn-2", missing)]
        verified = ([item["status"] for item in results] == ["FAILURE", "FAILURE", "BLOCKED", "SUCCESS", "FAILURE"]
                    and executions == ["one", "two", "fixed", "next-turn"]
                    and results[3].get("content") == "Verified local document")
        return {"verified": verified, "results": results, "actual_tool_executions": executions,
                "third_call_executed": "three" in executions, "external_model_used": False}


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    result = run_demo()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
