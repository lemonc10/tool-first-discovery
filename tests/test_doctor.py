from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts"))
sys.dont_write_bytecode = True

from tool_first import __version__
from tool_first.doctor import diagnose


class DoctorTests(unittest.TestCase):
    def test_complete_package_is_available_without_claiming_activation(self):
        result = diagnose(which=lambda name: None)
        self.assertEqual(result["version"], __version__)
        self.assertTrue(all(mode["available"] for mode in result["modes"].values()))
        self.assertTrue(all(mode["active_in_current_host"] is None for mode in result["modes"].values()))
        self.assertFalse(any(mode["end_to_end_verified"] for mode in result["modes"].values()))
        self.assertFalse(any(command["found_on_path"] for command in result["commands"].values()))

    def test_missing_files_are_reported_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "SKILL.md").write_text("fixture", encoding="utf-8")
            before = {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}
            result = diagnose(root, which=lambda name: None)
            self.assertTrue(result["modes"]["instructions"]["available"])
            self.assertFalse(result["modes"]["generic_hooks"]["available"])
            self.assertIn("scripts/hook_adapter.py", result["modes"]["generic_hooks"]["missing_files"])
            after = {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}
            self.assertEqual(before, after)

    def test_path_lookup_is_reported_separately_from_verification(self):
        seen = []

        def lookup(name):
            seen.append(name)
            return "fixture-codex" if name == "codex" else None

        result = diagnose(which=lookup)
        self.assertEqual(seen, ["claude", "gemini", "codex"])
        self.assertEqual(result["commands"]["codex"], {"found_on_path": True, "executable": "fixture-codex"})
        self.assertFalse(result["modes"]["codex"]["end_to_end_verified"])
        self.assertFalse(result["host_configuration_read"])

    def test_cli_emits_json_and_leaves_its_working_directory_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-X", "utf8", "-B", str(BASE / "scripts" / "doctor.py")],
                                    cwd=directory, capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertFalse(report["files_written"])
            self.assertFalse(report["network_used"])
            self.assertFalse(report["self_tests_run"])
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_cli_does_not_create_bytecode_when_invoked_without_dash_b(self):
        with tempfile.TemporaryDirectory() as directory:
            clone = Path(directory) / "tool-first-discovery"
            shutil.copytree(BASE, clone, ignore=shutil.ignore_patterns("__pycache__"))
            before = {path.relative_to(clone).as_posix(): path.read_bytes()
                      for path in clone.rglob("*") if path.is_file()}
            completed = subprocess.run([sys.executable, "-X", "utf8", str(clone / "scripts" / "doctor.py")],
                                       capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(list(clone.rglob("__pycache__")))
            after = {path.relative_to(clone).as_posix(): path.read_bytes()
                     for path in clone.rglob("*") if path.is_file()}
            self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main(verbosity=2)
