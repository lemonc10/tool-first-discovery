"""Report available integration components without registering hooks or tools."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys

from . import __version__


def diagnose(skill_root=None, *, which=None):
    root = Path(skill_root) if skill_root is not None else Path(__file__).resolve().parents[2]
    find = which if which is not None else shutil.which
    supported = sys.version_info >= (3, 10)
    components = {
        "instructions": ["SKILL.md"],
        "engine": ["scripts/agent_loop.py", "scripts/tool_first/core.py", "references/integration.md"],
        "generic_hooks": ["scripts/hook_adapter.py", "scripts/tool_first/hook_adapter.py", "references/generic-hooks.md"],
        "mcp_stdio": ["scripts/mcp_guard_proxy.py", "scripts/tool_first/mcp_proxy.py"],
        "claude_code": ["scripts/install_hook_adapter.py", "scripts/hook_adapter.py"],
        "gemini_cli": ["scripts/install_hook_adapter.py", "scripts/hook_adapter.py"],
        "codex": ["scripts/install_codex_hooks.py", "scripts/codex_app_server.py"],
    }
    modes = {}
    for name, files in components.items():
        missing = [relative for relative in files if not (root / relative).is_file()]
        modes[name] = {
            "available": not missing and (supported or name == "instructions"),
            "missing_files": missing,
            "configuration_required": name != "instructions",
            "active_in_current_host": None,
            "end_to_end_verified": False,
        }
    commands = {}
    for provider, executable in (("claude_code", "claude"), ("gemini_cli", "gemini"), ("codex", "codex")):
        location = find(executable)
        commands[provider] = {"found_on_path": location is not None, "executable": location}
    return {
        "version": __version__, "skill_root": str(root.resolve()),
        "python": {"version": sys.version.split()[0], "supported": supported, "requires": ">=3.10"},
        "modes": modes, "commands": commands,
        "checks_performed": ["package files", "Python version", "PATH lookup"],
        "host_configuration_read": False, "files_written": False,
        "self_tests_run": False, "network_used": False,
        "next_action": "Choose the integration supported by the host and verify it in an isolated workspace.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only package and integration diagnostics (JSON output)")
    # JSON is the default. Keep the previously documented flag as a compatibility alias.
    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    report = diagnose()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all(mode["available"] for mode in report["modes"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
