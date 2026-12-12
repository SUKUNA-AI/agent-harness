"""Opt-in local event registration and diagnostic hints in disposable homes."""
import contextlib
import io
import json
import subprocess
import sys
import tomllib
import unittest

from agent_harness import installation as install
import test_install


class ProfileInstallationTests(unittest.TestCase):
    setUp = test_install.InstallerTests.setUp

    def cli(self, command, *args, expected=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = install.dispatch(command, [
                "--package-root", str(self.package), "--codex-home", str(self.home),
                "--state-dir", str(self.state), "--skills-home", str(self.skills), *args])
        self.assertEqual(expected, code, output.getvalue())
        return json.loads(output.getvalue())

    def test_explicit_mode_skill_and_defaults(self):
        self.cli("install", "--apply")
        instructions = (self.home / "AGENTS.md").read_text(encoding="utf-8")
        for expected in [install.VERSION, "саморевью", "независимого ревью", "economy", "только Sol",
                         "short/direct", str(self.home / "harness-machine.json")]:
            self.assertIn(expected, instructions)
        skill = self.skills / "harness-mode"
        self.assertIn("allow_implicit_invocation: false",
                      (skill / "agents/openai.yaml").read_text(encoding="utf-8"))
        self.assertIn(self.package.as_posix(), (skill / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual("mine", tomllib.loads((self.home / "config.toml").read_text(encoding="utf-8"))["model"])
        for role, effort in (("owner", "high"), ("reviewer", "high"), ("helper", "medium")):
            data = tomllib.loads((self.home / f"agents/delivery_{role}.toml").read_text(encoding="utf-8"))
            self.assertEqual(effort, data["model_reasoning_effort"])
            self.assertNotIn("model", data)
        self.cli("uninstall", "--apply")
        self.assertFalse((skill / "agents/openai.yaml").exists())

    def test_default_and_event_opt_in_preserve_trust_and_rollback(self):
        config = self.home / "config.toml"
        trust = '[hooks.state.local]\ntrusted = true\n'
        config.write_text(self.original_config + trust, encoding="utf-8")
        hooks = self.home / "hooks.json"
        foreign = {"hooks": [{"type": "command", "command": "custom-action"}]}
        hooks.write_text(json.dumps({"hooks": {"Stop": [foreign], "PreCompact": []}}), encoding="utf-8")
        self.cli("install", "--apply")
        startup = hooks.read_bytes()
        launcher = self.home / "agent-harness-event-hook.py"
        self.assertFalse(launcher.exists())
        preview = self.cli("install", "--event-hooks")
        self.assertEqual("dry_run", preview["status"])
        self.assertNotIn("custom-action", json.dumps(preview))
        self.assertIn("SessionEnd", json.dumps(preview))
        self.assertEqual(startup, hooks.read_bytes())
        self.cli("install", "--apply", "--event-hooks")
        self.assertIn(trust, config.read_text(encoding="utf-8"))
        self.assertTrue(launcher.is_file())
        enabled = json.loads(hooks.read_bytes())["hooks"]
        self.assertEqual(json.loads(startup)["hooks"]["SessionStart"], enabled["SessionStart"])
        self.assertEqual(foreign, enabled["Stop"][0])
        for event in install.EVENT_HOOKS:
            self.assertIn(launcher.name, enabled[event][-1]["hooks"][0]["command"])
        self.assertEqual("unchanged", self.cli("install", "--apply")["status"])
        self.assertEqual("unchanged", self.cli("install", "--event-hooks", "--apply")["status"])
        self.assertEqual("structural_verified", self.cli("verify")["status"])
        self.assertEqual("blocked", self.cli("verify", "--event-hooks", expected=2)["status"])
        report = self.cli("doctor")["event_hooks"]
        self.assertEqual({"SessionStart", *install.EVENT_HOOKS}, set(report["harness_command_counts"]))
        self.assertEqual({1}, set(report["harness_command_counts"].values()))
        self.assertEqual("unknown", report["trust"])
        enabled["SessionEnd"].insert(0, foreign)
        hooks.write_bytes(install.canonical({"hooks": enabled}))
        self.cli("rollback", "--apply")
        restored = json.loads(startup)
        restored["hooks"]["SessionEnd"] = [foreign]
        self.assertEqual(restored, json.loads(hooks.read_bytes()))
        self.assertFalse(launcher.exists())
        self.assertIn(trust, config.read_text(encoding="utf-8"))

    def test_event_launcher_uses_static_action_inherited_stdin(self):
        (self.package / "tools/session.py").write_text(
            "import json, sys\nprint(json.dumps([sys.argv[1:], sys.stdin.read()]))\n", encoding="utf-8")
        self.cli("install", "--event-hooks", "--apply")
        payload = '{"arbitrary": "$() && \\"quoted\\""}'
        for filename, action in [("agent-harness-hook.py", "hook"), ("agent-harness-event-hook.py", "event-hook")]:
            result = subprocess.run([sys.executable, "-B", str(self.home / filename)], input=payload,
                                    capture_output=True, text=True, timeout=15, check=True)
            self.assertEqual([[action], payload], json.loads(result.stdout))

    def test_edited_or_duplicate_event_blocks_update_and_rollback(self):
        self.cli("install", "--event-hooks", "--apply")
        path = self.home / "hooks.json"
        original = path.read_bytes()
        for kind in ("duplicate", "edited", "removed"):
            doc = json.loads(original)
            groups = doc["hooks"]["PreModelRequest"]
            if kind == "duplicate":
                groups.append(groups[0])
            elif kind == "edited":
                groups[0]["hooks"][0]["timeout"] = 42
            else:
                groups.clear()
            modified = install.canonical(doc)
            path.write_bytes(modified)
            if kind == "duplicate":
                self.assertEqual(["PreModelRequest"], self.cli("doctor")["event_hooks"]["duplicate_events"])
            self.assertEqual("failed", self.cli("verify", expected=1)["status"])
            for command in ("install", "rollback"):
                self.assertEqual("blocked", self.cli(command, "--apply", expected=2)["status"])
                self.assertEqual(modified, path.read_bytes())

    def test_unmanaged_event_cannot_be_adopted(self):
        path = self.home / "hooks.json"
        user = {"hooks": [{"command": "python session.py event-hook"}]}
        original = install.canonical({"hooks": {"Stop": [user]}})
        path.write_bytes(original)
        self.cli("install", "--event-hooks", "--apply", expected=2)
        self.assertEqual(original, path.read_bytes())
        self.assertFalse((self.home / "harness-machine.json").exists())

    def test_instructions_and_cached_limits_are_hints_without_private_text(self):
        line = "Opus Sonnet do-not-disclose-the-instructions"
        (self.home / "AGENTS.md").write_text(line, encoding="utf-8")
        project = self.base / "project"
        project.mkdir()
        (project / "AGENTS.override.md").write_text(
            line + "\n**Codex не использовать.**\n" + (install.START + install.END) * 2, encoding="utf-8")
        (self.home / "config.toml").write_text(
            'model="sol"\nmodel_reasoning_effort="max"\nmodel_context_window=900000\n'
            'model_auto_compact_token_limit=500000\n[agents]\ndefault_subagent_model="sol"\n'
            'default_subagent_reasoning_effort="high"\n[profiles.alt]\nmodel="other"\n', encoding="utf-8")
        cache = self.home / "models_cache.json"
        cache.write_text(json.dumps({"models": [{"slug": "sol", "context_window": 350000,
            "supported_reasoning_levels": [{"effort": "high", "description": "do-not-disclose"}],
            "base_instructions": "do-not-disclose"}]}), encoding="utf-8")
        report = self.cli("doctor", "--cwd", str(project))
        flags = {finding["code"] for row in report["instruction_diagnostics"]["files"]
                 for finding in row["findings"]}
        self.assertTrue({"opus_reference", "sonnet_reference", "codex_disabled",
                         "repeated_instruction_line", "duplicate_harness_blocks"} <= flags)
        self.assertNotIn("do-not-disclose", json.dumps(report))
        models = report["model_configuration"]
        self.assertEqual("read", models["model_catalog"]["status"])
        self.assertEqual("model_not_in_cache", models["inline_profile_tables"][0]["compatibility"]["status"])
        self.assertEqual([], models["base"]["agent_defaults_compatibility"]["warnings"])
        self.assertEqual({"reasoning_effort_not_in_cached_levels", "context_window_exceeds_cached_limit",
                          "compaction_threshold_at_or_above_cached_limit"},
                         set(models["base"]["compatibility"]["warnings"]))
        cache.write_text('{"models":[],"models":[]}', encoding="utf-8")
        self.assertEqual("unreadable_or_invalid", self.cli("doctor")["model_configuration"]["model_catalog"]["status"])
        cache.unlink()
        self.assertEqual("missing", self.cli("doctor")["model_configuration"]["model_catalog"]["status"])
