"""Portable policy regressions for native Windows tool launchers."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_harness import local_tool_integrations as local
from agent_harness.core import HarnessError


class PrivateToolBindingsTests(unittest.TestCase):
    def test_explicit_python_backend_seeds_only_owned_absent_or_empty_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            root = base / "source"; root.mkdir()
            project = base / "private"; project.mkdir()
            local._seed_python_project(root, project)
            path = project / "project.yml"
            self.assertFalse(path.exists())
            local._seed_python_project(root, project, python_lsp={})
            self.assertEqual(json.loads(path.read_text())["language_servers"], ["python"])
            selected = path.read_bytes()
            local._seed_python_project(root, project, python_lsp={})
            self.assertEqual(path.read_bytes(), selected)
            old = {"project_name": "source", "language_servers": [], "encoding": "utf-8", "ignored_paths": ["cache"]}
            raw = json.dumps(old).encode(); path.write_bytes(raw)
            local._seed_python_project(root, project, python_lsp={})
            updated = json.loads(path.read_text()); updated["language_servers"] = []
            self.assertEqual(updated, old)
            self.assertEqual(next(project.glob("project.yml.before-python-*")).read_bytes(), raw)
            self.assertFalse((root / ".serena").exists())

    def test_python_backend_does_not_overwrite_language_or_unsafe_override(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            root = base / "source"; root.mkdir()
            project = base / "private"; project.mkdir()
            path = project / "project.yml"
            for value, message in (({"language_servers": ["typescript"]}, "NOT_SELECTED"),
                    ({"language_servers": [], "activation_command": "unsafe"}, "POLICY_FORBIDDEN")):
                raw = json.dumps(value).encode(); path.write_bytes(raw)
                with self.assertRaisesRegex(HarnessError, message):
                    local._seed_python_project(root, project, python_lsp={})
                self.assertEqual(path.read_bytes(), raw)
            path.write_text('{"language_servers": ["python"]}')
            (project / "project.local.yml").write_text('{"language_servers": []}')
            with self.assertRaisesRegex(HarnessError, "LOCAL_OVERRIDE"):
                local._seed_python_project(root, project, python_lsp={})

    def test_platform_homes_and_temp_are_private_without_ambient_injection(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(os, 'environ', {**os.environ,
            "OPENROUTER_API_KEY": "fixture-secret", "NODE_OPTIONS": "fixture-injection",
            "USERPROFILE": "fixture-ambient", "APPDATA": "fixture-ambient"}):
            root = Path(folder).resolve()
            env = local._private_env(root)
            self.assertEqual(env["USERPROFILE"], env["HOME"])
            self.assertEqual(env["APPDATA"], env["XDG_CONFIG_HOME"])
            self.assertEqual(env["LOCALAPPDATA"], env["XDG_DATA_HOME"])
            self.assertEqual(env["TEMP"], env["TMP"])
            for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
                self.assertTrue(Path(env[key]).is_relative_to(root))
            self.assertNotIn("OPENROUTER_API_KEY", env)
            self.assertNotIn("NODE_OPTIONS", env)

    def test_lsp_binding_rejects_shell_flags_and_changes_when_source_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            script = root / "language-server.js"
            script.write_text("original")
            first = local._python_lsp_binding([str(Path(sys.executable).resolve(strict=True)), str(script)])
            script.write_text("changed")
            second = local._python_lsp_binding([str(Path(sys.executable).resolve(strict=True)), str(script)])
            self.assertNotEqual(first, second)
            for argv in (["relative.js"], [str(Path(sys.executable).resolve(strict=True)), "--eval"], [str(root / "server.cmd")], []):
                with self.subTest(argv=argv), self.assertRaises((HarnessError, OSError)):
                    local._python_lsp_binding(argv)

    def test_windows_handoff_preserves_spaced_argv_and_exact_exit_status(self):
        invocation = {"argv": ["C:/Program Files/Node/node.exe", "C:/Private Tools/server.js", "--transport", "stdio"],
                      "cwd": "C:/Private Project", "environment": {"HOME": "C:/Private Home"}}
        fake_os = SimpleNamespace(name="nt", chdir=lambda value: None,
            execve=lambda *args: self.fail("Windows must use contained argv handoff"))
        with patch.object(local, "os", fake_os), patch.object(local, "prepare_context7", return_value=invocation), \
                patch.object(local.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
                patch.object(local.subprocess, "run", return_value=SimpleNamespace(returncode=19)) as launch:
            result = local.main(["context7-stdio", "--project", "C:/Private Project", "--cache-root", "C:/Private Cache"])
        self.assertEqual(result, 19)
        self.assertEqual(launch.call_args.args[0], invocation["argv"])
        self.assertEqual(launch.call_args.kwargs["env"], invocation["environment"])
        self.assertNotIn("shell", launch.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
