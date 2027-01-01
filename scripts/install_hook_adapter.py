"""Merge, back up or remove Tool-first command hooks for Claude Code and Gemini CLI."""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile


PROVIDERS = {
    "claude-code": {
        "events": ("PreToolUse", "PostToolUse", "PostToolUseFailure"),
        "timeout": 5,
    },
    "gemini-cli": {
        "events": ("BeforeTool", "AfterTool", "BeforeAgent"),
        "timeout": 5000,
    },
}


def write_bytes_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_json_atomic(path, data):
    write_bytes_atomic(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def build_handler(provider, arguments, command_mode=None):
    mode = command_mode or ("exec" if provider == "claude-code" else "shell")
    handler = {"type": "command", "timeout": PROVIDERS[provider]["timeout"]}
    if mode == "exec":
        if provider != "claude-code":
            raise ValueError("This provider does not document exec-form hooks")
        handler.update(command=arguments[0], args=arguments[1:])
    elif mode == "shell":
        if os.name == "nt" and provider == "gemini-cli":
            # Encode user-controlled paths outside cmd.exe's expansion rules.
            quoted = ["'" + argument.replace("'", "''") + "'" for argument in arguments]
            script = ("[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
                      "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                      "$OutputEncoding = [Console]::OutputEncoding; & " + " ".join(quoted) + "; exit $LASTEXITCODE")
            encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
            handler["command"] = "powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand " + encoded
        else:
            portable = [argument.replace("\\", "/") if os.name == "nt" else argument for argument in arguments]
            handler["command"] = shlex.join(portable)
            if os.name == "nt":
                handler["shell"] = "bash"
    else:
        raise ValueError("command_mode must be exec or shell")
    if provider == "gemini-cli":
        handler["name"] = "tool-first-retry-guard"
    return handler


def handler_identity(handler):
    if not isinstance(handler, dict):
        return None
    return json.dumps({key: handler[key] for key in ("type", "command", "args", "shell") if key in handler},
                      sort_keys=True, ensure_ascii=False)


def installation_key(provider, target, workspace):
    identity = [provider, os.path.normcase(str(target)), os.path.normcase(str(workspace))]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()


def read_installations(receipt):
    if receipt.get("schema_version") == 2:
        registrations = receipt.get("installations")
        if not isinstance(registrations, dict) or any(not isinstance(value, dict) for value in registrations.values()):
            raise ValueError("Existing installation records must be objects")
        return dict(registrations)
    if all(isinstance(receipt.get(key), str) and receipt[key]
           for key in ("provider", "config_path", "workspace_root", "command")):
        key = installation_key(receipt["provider"], Path(receipt["config_path"]).resolve(),
                               Path(receipt["workspace_root"]).resolve())
        return {key: receipt}
    return {}


def default_config_path(provider, scope, workspace_root, home):
    base = workspace_root if scope == "project" else home
    directory = ".claude" if provider == "claude-code" else ".gemini"
    return base / directory / "settings.json"


def install(provider, workspace_root, *, scope="project", config_path=None, state_dir=None, home=None,
            failure_limit=2, max_calls=0, remove=False, dry_run=False, python=None, command_mode=None):
    if provider not in PROVIDERS:
        raise ValueError(f"Unsupported provider: {provider}")
    if scope not in ("project", "user"):
        raise ValueError("scope must be project or user")
    if not isinstance(failure_limit, int) or isinstance(failure_limit, bool) or failure_limit < 1:
        raise ValueError("failure_limit must be a positive integer")
    if not isinstance(max_calls, int) or isinstance(max_calls, bool) or max_calls < 0:
        raise ValueError("max_calls must be a nonnegative integer")
    home = Path(home if home is not None else Path.home()).expanduser().resolve()
    workspace_root = Path(workspace_root).expanduser().resolve()
    if not workspace_root.is_dir():
        raise ValueError("Workspace root must be an existing directory")
    script = Path(__file__).resolve().parent / "hook_adapter.py"
    if not script.is_file():
        raise ValueError("Install the complete skill before registering its hooks")
    state_dir = Path(state_dir if state_dir is not None
                     else home / ".tool-first-discovery" / "hooks" / provider).expanduser().resolve()
    target = Path(config_path if config_path is not None
                  else default_config_path(provider, scope, workspace_root, home)).expanduser().resolve()
    original = target.read_bytes() if target.exists() else None
    data = json.loads(original.decode("utf-8-sig")) if original is not None else {}
    if not isinstance(data, dict):
        raise ValueError("Existing settings file must contain a JSON object")
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Existing hooks setting must be an object")
    arguments = [python or sys.executable, "-X", "utf8", "-B", str(script),
                 "--provider", provider, "--workspace-root", str(workspace_root),
                 "--state-dir", str(state_dir)]
    if failure_limit != 2:
        arguments.extend(["--failure-limit", str(failure_limit)])
    if max_calls:
        arguments.extend(["--max-calls", str(max_calls)])
    handler = build_handler(provider, arguments, command_mode)
    command = handler["command"]
    receipt_path = state_dir / "installation.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.exists() else {}
    if not isinstance(receipt, dict):
        raise ValueError("Existing installation receipt must be an object")
    registrations = read_installations(receipt)
    key = installation_key(provider, target, workspace_root)
    previous = registrations.get(key, {})
    owned_handlers = {handler_identity(handler)}
    if isinstance(previous.get("handler"), dict):
        owned_handlers.add(handler_identity(previous["handler"]))
    elif isinstance(previous.get("command"), str):
        owned_handlers.add(handler_identity({"type": "command", "command": previous["command"]}))
    # A missing 0.6.0 receipt can only be recovered for an exactly reconstructed command.
    legacy_command = subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments)
    owned_handlers.add(handler_identity({"type": "command", "command": legacy_command}))
    events = PROVIDERS[provider]["events"]
    removed_handlers = False
    for name in events:
        entries = hooks.get(name, [])
        if not isinstance(entries, list):
            raise ValueError(f"Existing {name} hooks must be an array")
        kept = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                raise ValueError("Existing hook entries must contain a hooks array")
            owned = [handler for handler in entry["hooks"]
                     if handler_identity(handler) in owned_handlers]
            if not owned:
                kept.append(entry)
            else:
                removed_handlers = True
                others = [handler for handler in entry["hooks"] if handler not in owned]
                if others:
                    kept.append({**entry, "hooks": others})
        if not remove:
            kept.append({"matcher": "*", "hooks": [handler]})
        if kept:
            hooks[name] = kept
        else:
            hooks.pop(name, None)
    unchanged_removal = remove and original is not None and not removed_handlers
    if unchanged_removal:
        data = json.loads(original.decode("utf-8-sig"))
    if dry_run:
        return {"dry_run": True, "provider": provider, "config_path": str(target),
                "command": command, "handler": handler, "argv": arguments,
                "config": data, "remove": remove}
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = None
    if original is not None:
        backup = state_dir / "backups" / f"{provider}-hooks-{timestamp}.json"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(original)
    record = {
        "enabled": not remove, "provider": provider, "config_path": str(target),
        "workspace_root": str(workspace_root), "state_dir": str(state_dir), "command": command,
        "backup": str(backup) if backup else None, "previous_file_existed": original is not None,
        "entrypoint": str(script),
        "failure_limit": failure_limit, "max_calls": max_calls,
        "handler": handler, "argv": arguments, "installation_id": key,
        "events": [] if remove else list(events),
        "privacy": "Stores hashed identities and counters in state_dir; hooks never persist tool text.",
    }
    # Uninstalling a configuration that never existed must not create an empty file.
    empty_removal = remove and original is None and data in ({}, {"hooks": {}})
    rendered = original if unchanged_removal else (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    record["config_sha256"] = None if empty_removal else hashlib.sha256(rendered).hexdigest()
    registrations[key] = record
    try:
        if not empty_removal and not unchanged_removal:
            write_json_atomic(target, data)
        write_json_atomic(receipt_path, {**record, "schema_version": 2, "installations": registrations})
    except OSError:
        if original is None:
            if not empty_removal:
                target.unlink(missing_ok=True)
        elif not unchanged_removal:
            write_bytes_atomic(target, original)
        raise
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description="Register workspace-scoped command hooks for Claude Code or Gemini CLI")
    parser.add_argument("--provider", required=True, choices=tuple(PROVIDERS))
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--scope", choices=("project", "user"), default="project")
    parser.add_argument("--config", default=None, help="Override the settings.json path")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--failure-limit", type=int, default=2)
    parser.add_argument("--max-calls", type=int, default=0)
    parser.add_argument("--command-mode", choices=("exec", "shell"), default=None,
                        help="Claude defaults to shell-free exec form; shell supports older hosts")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Print the merged settings without writing files")
    options = parser.parse_args(argv)
    try:
        record = install(options.provider, options.workspace_root, scope=options.scope,
                         config_path=options.config, state_dir=options.state_dir,
                         failure_limit=options.failure_limit, max_calls=options.max_calls,
                         remove=options.uninstall, dry_run=options.dry_run, command_mode=options.command_mode)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
