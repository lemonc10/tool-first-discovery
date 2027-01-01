"""Merge or remove scoped native hooks without changing other Codex settings."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile


def write_json_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(data, output, ensure_ascii=False, indent=2)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def install(codex_home, workspace_root, *, remove=False, failure_limit=2, max_calls=0):
    if not isinstance(failure_limit, int) or isinstance(failure_limit, bool) or failure_limit < 1:
        raise ValueError("failure_limit must be a positive integer")
    if not isinstance(max_calls, int) or isinstance(max_calls, bool) or max_calls < 0:
        raise ValueError("max_calls must be a nonnegative integer")
    codex_home, workspace_root = Path(codex_home).resolve(), Path(workspace_root).resolve()
    if not workspace_root.is_dir():
        raise ValueError("Workspace root must be an existing directory")
    script = Path(__file__).resolve().parent / "codex_hook.py"
    if not script.is_file():
        raise ValueError("Install the complete skill before registering its hooks")
    state_dir = codex_home / "tool-first-discovery"
    receipt_path = state_dir / "installation.json"
    target = codex_home / "hooks.json"
    original = target.read_bytes() if target.exists() else None
    data = json.loads(original.decode("utf-8-sig")) if original is not None else {}
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError("Existing hooks.json has an unsupported structure")
    arguments = [sys.executable, "-X", "utf8", "-B", str(script),
                 "--workspace-root", str(workspace_root), "--state-dir", str(state_dir / "state")]
    if failure_limit != 2:
        arguments.extend(["--failure-limit", str(failure_limit)])
    if max_calls:
        arguments.extend(["--max-calls", str(max_calls)])
    command = subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.exists() else {}
    if not isinstance(receipt, dict):
        raise ValueError("Existing installation receipt must be an object")
    old_command = receipt.get("command", command)
    hooks = data.setdefault("hooks", {})
    for name in ("PreToolUse", "PostToolUse"):
        entries = hooks.get(name, [])
        if not isinstance(entries, list):
            raise ValueError(f"Existing {name} hooks must be an array")
        kept = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                raise ValueError("Existing hook entries must contain a hooks array")
            owned = [handler for handler in entry["hooks"]
                     if isinstance(handler, dict) and handler.get("command") in (command, old_command)]
            if not owned:
                kept.append(entry)
            else:
                others = [handler for handler in entry["hooks"] if handler not in owned]
                if others:
                    kept.append({**entry, "hooks": others})
        if not remove:
            kept.append({"matcher": "*", "hooks": [{"type": "command", "command": command,
                         "timeout": 5, "enabled": True, "statusMessage": "Tool-first 检查工具执行进度"}]})
        if kept:
            hooks[name] = kept
        else:
            hooks.pop(name, None)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = None
    if original is not None:
        backup = state_dir / "backups" / f"hooks-{timestamp}.json"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(original)
    write_json_atomic(target, data)
    record = {"enabled": not remove, "hooks_file": str(target), "workspace_root": str(workspace_root),
              "state_dir": str(state_dir / "state"), "command": command,
              "backup": str(backup) if backup else None, "previous_file_existed": original is not None,
              "hooks_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
              "entrypoint": str(script), "failure_limit": failure_limit, "max_calls": max_calls,
              "trust": "Review and trust these command hooks through Codex /hooks.",
              "coverage": "Documented Codex tool hook events in this workspace and its subdirectories."}
    write_json_atomic(receipt_path, record)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description="Register workspace-scoped native Codex tool hooks")
    parser.add_argument("--codex-home", default=str(Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))))
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--failure-limit", type=int, default=2)
    parser.add_argument("--max-calls", type=int, default=0)
    parser.add_argument("--uninstall", action="store_true")
    options = parser.parse_args(argv)
    print(json.dumps(install(options.codex_home, options.workspace_root, remove=options.uninstall,
                             failure_limit=options.failure_limit, max_calls=options.max_calls), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
