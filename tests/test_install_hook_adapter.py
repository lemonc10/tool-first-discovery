from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]
INSTALLER = BASE / "scripts" / "install_hook_adapter.py"
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from install_hook_adapter import default_config_path, install  # noqa: E402


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"

    def read_config(self, provider, scope="project"):
        path = default_config_path(provider, scope, self.workspace, self.home)
        return json.loads(path.read_text(encoding="utf-8"))

    def test_dry_run_previews_without_writing(self):
        record = install("claude-code", self.workspace, home=self.home, state_dir=self.state, dry_run=True)
        self.assertTrue(record["dry_run"])
        self.assertEqual(record["config_path"], str((self.workspace / ".claude" / "settings.json").resolve()))
        self.assertFalse((self.workspace / ".claude" / "settings.json").exists())
        self.assertFalse((self.state / "installation.json").exists())
        hooks = record["config"]["hooks"]
        self.assertEqual(set(hooks), {"PreToolUse", "PostToolUse", "PostToolUseFailure"})
        handler = hooks["PreToolUse"][0]["hooks"][0]
        self.assertEqual(handler["type"], "command")
        self.assertEqual(handler["command"], sys.executable)
        self.assertTrue(any(value.endswith("hook_adapter.py") for value in handler["args"]))
        self.assertEqual(handler["args"][handler["args"].index("--provider") + 1], "claude-code")
        self.assertEqual(handler["timeout"], 5)

    def test_install_merges_backs_up_reinstalls_and_uninstalls(self):
        config_path = self.workspace / ".claude" / "settings.json"
        config_path.parent.mkdir(parents=True)
        original = {"model": "x", "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "other-hook"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "stop-hook"}]}]}}
        original_bytes = json.dumps(original, indent=2).encode("utf-8")
        config_path.write_bytes(original_bytes)

        record = install("claude-code", self.workspace, home=self.home, state_dir=self.state)
        self.assertTrue(record["enabled"])
        self.assertEqual(record["provider"], "claude-code")
        self.assertEqual(record["config_path"], str(config_path.resolve()))
        self.assertEqual(record["events"], ["PreToolUse", "PostToolUse", "PostToolUseFailure"])
        self.assertTrue(Path(record["backup"]).is_file())
        self.assertEqual(Path(record["backup"]).read_bytes(), original_bytes)
        stored = self.read_config("claude-code")
        self.assertEqual(stored["model"], "x")
        self.assertEqual(stored["hooks"]["Stop"], original["hooks"]["Stop"])
        self.assertEqual(len(stored["hooks"]["PreToolUse"]), 2)
        self.assertEqual(stored["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "other-hook")
        self.assertEqual(stored["hooks"]["PreToolUse"][1]["hooks"][0], record["handler"])
        self.assertEqual(len(stored["hooks"]["PostToolUse"]), 1)
        self.assertEqual(len(stored["hooks"]["PostToolUseFailure"]), 1)
        receipt = json.loads((self.state / "installation.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["command"], record["command"])
        self.assertTrue((self.state / "universal-hooks.sqlite3").exists() is False)

        second = install("claude-code", self.workspace, home=self.home, state_dir=self.state)
        self.assertEqual(second["command"], record["command"])
        stored = self.read_config("claude-code")
        self.assertEqual(len(stored["hooks"]["PreToolUse"]), 2)
        self.assertEqual(len(stored["hooks"]["PostToolUse"]), 1)

        removed = install("claude-code", self.workspace, home=self.home, state_dir=self.state, remove=True)
        self.assertFalse(removed["enabled"])
        stored = self.read_config("claude-code")
        self.assertEqual(stored["model"], "x")
        self.assertEqual(stored["hooks"]["PreToolUse"], original["hooks"]["PreToolUse"])
        self.assertEqual(stored["hooks"]["Stop"], original["hooks"]["Stop"])
        self.assertNotIn("PostToolUse", stored["hooks"])
        self.assertNotIn("PostToolUseFailure", stored["hooks"])

    def test_gemini_project_and_user_paths(self):
        record = install("gemini-cli", self.workspace, home=self.home, state_dir=self.state)
        self.assertEqual(record["config_path"], str((self.workspace / ".gemini" / "settings.json").resolve()))
        self.assertEqual(record["events"], ["BeforeTool", "AfterTool", "BeforeAgent"])
        stored = self.read_config("gemini-cli")
        self.assertEqual(set(stored["hooks"]), {"BeforeTool", "AfterTool", "BeforeAgent"})
        handler = stored["hooks"]["BeforeTool"][0]["hooks"][0]
        self.assertEqual(handler["name"], "tool-first-retry-guard")
        self.assertEqual(handler["timeout"], 5000)
        self.assertEqual(record["argv"][record["argv"].index("--provider") + 1], "gemini-cli")
        self.assertIn("--state-dir", record["argv"])

        user_record = install("gemini-cli", self.workspace, scope="user", home=self.home,
                              state_dir=self.root / "user-state")
        self.assertEqual(user_record["config_path"], str((self.home / ".gemini" / "settings.json").resolve()))
        self.assertTrue((self.home / ".gemini" / "settings.json").is_file())

    def test_reinstall_with_new_python_replaces_old_command_and_preserves_other_handler(self):
        first = install("claude-code", self.workspace, home=self.home, state_dir=self.state, python="old-python")
        config_path = self.workspace / ".claude" / "settings.json"
        stored = json.loads(config_path.read_text(encoding="utf-8"))
        stored["hooks"]["PreToolUse"][0]["hooks"].append({"type": "command", "command": "other-handler"})
        config_path.write_text(json.dumps(stored), encoding="utf-8")

        second = install("claude-code", self.workspace, home=self.home, state_dir=self.state, python="new-python")
        self.assertNotEqual(first["command"], second["command"])
        stored = json.loads(config_path.read_text(encoding="utf-8"))
        entries = stored["hooks"]["PreToolUse"]
        commands = [handler["command"] for entry in entries for handler in entry["hooks"]]
        self.assertEqual(len(commands), 2)
        self.assertIn("other-handler", commands)
        self.assertIn("new-python", commands)
        self.assertTrue(any(handler.get("command") == "new-python" and
                            any(value.endswith("hook_adapter.py") for value in handler.get("args", []))
                            for entry in entries for handler in entry["hooks"]))
        self.assertFalse(any(command.startswith("old-python") for command in commands))

    def test_policy_flags_are_embedded_in_command(self):
        record = install("gemini-cli", self.workspace, home=self.home, state_dir=self.state,
                         failure_limit=3, max_calls=5)
        self.assertEqual(record["argv"][record["argv"].index("--failure-limit") + 1], "3")
        self.assertEqual(record["argv"][record["argv"].index("--max-calls") + 1], "5")
        self.assertEqual(record["failure_limit"], 3)
        self.assertEqual(record["max_calls"], 5)

    def test_malformed_existing_config_is_rejected_without_writing(self):
        config_path = self.workspace / ".claude" / "settings.json"
        config_path.parent.mkdir(parents=True)
        config_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            install("claude-code", self.workspace, home=self.home, state_dir=self.state)
        self.assertEqual(config_path.read_text(encoding="utf-8"), "{not json")
        self.assertFalse((self.state / "installation.json").exists())

        config_path.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": "not-a-list"}]}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            install("claude-code", self.workspace, home=self.home, state_dir=self.state)

    def test_uninstall_without_receipt_removes_current_command(self):
        install("claude-code", self.workspace, home=self.home, state_dir=self.state)
        (self.state / "installation.json").unlink()
        record = install("claude-code", self.workspace, home=self.home, state_dir=self.state, remove=True)
        self.assertFalse(record["enabled"])
        stored = self.read_config("claude-code")
        self.assertNotIn("PreToolUse", stored["hooks"])
        self.assertNotIn("PostToolUse", stored["hooks"])

    def test_cli_dry_run_outputs_json(self):
        config_path = self.workspace / ".gemini" / "settings.json"
        completed = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(INSTALLER), "--provider", "gemini-cli",
             "--workspace-root", str(self.workspace), "--state-dir", str(self.state),
             "--config", str(config_path), "--dry-run"],
            capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, "")
        record = json.loads(completed.stdout)
        self.assertTrue(record["dry_run"])
        self.assertFalse(config_path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
