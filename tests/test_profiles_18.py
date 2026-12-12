"""Profile policy, recovery, command composition and real native stream parity."""
from contextlib import redirect_stdout, redirect_stderr
from types import SimpleNamespace
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_harness import model_profiles as profiles, native
from agent_harness.cli import main
from agent_harness.core import HarnessError
from agent_harness.managed_review import _independent
from agent_harness.codex_execution import CodexAdapter
from agent_harness.supervisor import Supervisor


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "private"
        self.project = self.root / "repo"
        self.project.mkdir()
        self.sup = SimpleNamespace(state={"environment": {"model_profile": "economy"}}, path=self.root)

    def cli(self, *args, code=0):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            actual = main([*args, "--root", str(self.project), "--state-dir", str(self.state)])
        self.assertEqual(actual, code, out.getvalue())
        return json.loads(out.getvalue())

    def test_project_override_follows_git_subdirectories_and_explicit_wins(self):
        subprocess.run(["git", "init", "-q", "--template="], cwd=self.project, env=dict(os.environ), check=True)
        self.assertEqual(self.cli("mode")["profile"], "balanced")
        self.cli("mode", "quality", "--global")
        self.assertEqual(self.cli("mode")["scope"], "global")
        self.cli("mode", "economy")
        sub = self.project / "src"
        sub.mkdir()
        self.assertEqual(profiles.resolve(sub, self.state), ("economy", "project"))
        self.assertEqual(profiles.resolve(sub, self.state, "quality"), ("quality", "command"))
        self.assertEqual(profiles.resolve(self.root, self.state), ("quality", "global"))
        self.assertEqual(set(p.name for p in self.project.iterdir()), {".git", "src"})
        from agent_harness.work_contract import require_checkout_root
        with self.assertRaisesRegex(HarnessError, "checkout root"):
            require_checkout_root(sub)
        with patch("agent_harness.core._git", return_value=None), self.assertRaises(HarnessError):
            profiles.resolve(sub, self.state)

    def test_bound_route_does_not_mutate_adapter_or_inherit_ultra(self):
        base = CodexAdapter((sys.executable,))
        for profile in profiles.PROFILES:
            self.sup.state["environment"]["model_profile"] = profile
            for role in profiles.ROLES:
                adapter, effort = profiles.route(self.sup, base, role, effort="ultra")
                self.assertIn(effort, {"low", "medium", "high", "xhigh", "max"})
                self.assertIsNone(base.requested_model)
                if profile == "economy":
                    self.assertEqual(adapter.requested_model, profiles.SOL)
                for session in (None, "fresh"):
                    argv = adapter.argv("objective", session_id=session, read_only=True, reasoning_effort=effort)
                    self.assertEqual(argv[argv.index("--model")+1], adapter.requested_model)
                    self.assertIn("agents.enabled=false", argv)
            self.assertEqual(profiles.route(self.sup, base, "helper")[0].requested_model, profiles.SOL)
        self.sup.state["environment"]["model_profile"] = "balanced"
        self.assertEqual(profiles.route(self.sup, base, "owner")[0].requested_model, profiles.SOL)
        self.assertEqual(profiles.route(self.sup, base, "owner", risk="high")[0].requested_model, profiles.ASTRA)

    def test_catalog_absent_and_unknown_profile_fail_before_invocation(self):
        client = SimpleNamespace(list_models=lambda **kw: [])
        with self.assertRaises(HarnessError):
            profiles.probe(client, "balanced", self.project)
        with self.assertRaises(HarnessError):
            profiles.resolve(self.project, self.state, "other")
        self.assertFalse(self.state.exists())

    def test_only_distinct_reviewer_identity_is_accepted(self):
        rows = [dict(record_type="completion", node_id="@root", payload={"thread_id": "owner"})]
        for name in (None, "owner", "review"):
            self.assertEqual(_independent(self.sup, rows, dict(payload={"thread_id": name})), name == "review")

    def test_reroute_observation_does_not_change_requested_policy(self):
        adapter, effort = profiles.route(self.sup, CodexAdapter((sys.executable,)), "reviewer")
        profiles.observe(adapter, {"reasoning_effort": effort}, {"status": "completed", "model_reroutes": [{}],
            "effective_model": profiles.ASTRA, "usage": {"input_tokens": 2, "output_tokens": 3}})
        metrics = {"model_invocations": 1, "coverage_status": "partial", "missing_usage_turns": 1}
        with patch.object(Supervisor, "load", lambda s: setattr(s, "state", dict(self.sup.state, metrics=metrics))), \
                patch.object(Supervisor, "receipts", return_value=SimpleNamespace(reconcile_usage=lambda: {"completions": {}})):
            row = self.cli("usage", "--run-dir", str(self.root))
        self.assertFalse(row["complete"])
        self.assertEqual(row["reroutes"], 1)
        self.assertEqual(row["calls"][0]["requested"], profiles.SOL)
        self.assertEqual(row["calls"][0]["effective"], profiles.ASTRA)
        self.assertEqual(row["profile"], "economy")

    def test_preview_selects_checks_and_never_grants_new_permissions(self):
        (self.project / "tests").mkdir()
        (self.project / "tests/test_calc.py").touch()
        row = self.cli("task", "fix", "Repair the sum", "--write", "calc.py", "--dry-run")
        self.assertEqual(row["worker"]["model"], profiles.SOL)
        self.assertEqual(row["checks"][0]["id"], "python")
        self.assertFalse(self.state.exists())
        for args in (("fix", "goal"), ("review", "goal", "--write", "calc.py"),
                     ("implement", "goal", "--write", "../private"), ("release", "goal", "--write", "dist/**")):
            self.cli("recipe", *args, code=2)

    def test_role_policy_only_adds_known_checks(self):
        data = {"role": "helper", "context": [], "priority": 10, "checks": []}
        path = self.root / "policy.lua"
        path.write_text('return "helper"')
        args = ["recipe", "fix", "mechanical update", "--policy", str(path),
                "--check", '["python","-V"]', "--write", "calc.py"]
        with patch.object(native, "lua_policy", return_value=data):
            row = self.cli(*args)
            self.assertEqual(row["worker"], profiles.routes("balanced")["helper"])
            self.assertTrue(row["checks"][0]["required"])
            data["checks"] = ["new-command"]
            self.cli(*args, code=2)

    def test_output_schema_projection_keeps_local_validation_and_types_every_field(self):
        from agent_harness.task_packets import schema_file, _strict_output, _wire_options
        from agent_harness.strict_yaml import _schema
        from agent_harness.failure_policy import classify
        sup = Supervisor(self.root)
        sup.state, sup.contract = self.sup.state, {}
        def typed(node):
            self.assertIn("type", node)
            if node["type"] == "object":
                self.assertEqual(set(node["required"]), set(node["properties"]))
                self.assertFalse(node["additionalProperties"])
                for child in node["properties"].values():
                    typed(child)
            elif node["type"] == "array":
                typed(node["items"])
        adapter = SimpleNamespace(harness_route=(self.root, "economy", "reviewer"))
        for name, versions in (("agent-plan", (1, 2)), ("managed-review", (1, 2, 3))):
            for version in versions:
                local = Path(schema_file(sup, name + ".schema.json", version))
                original = local.read_bytes()
                options = {"output_schema": str(local)}
                _wire_options(adapter, options)
                wire = json.loads(Path(options["output_schema"]).read_bytes())
                typed(wire)
                self.assertEqual(wire["properties"]["schema_version"], {"type":"integer", "enum":[version]})
                self.assertEqual(local.read_bytes(), original)
        typed(_strict_output(_schema("plan-quality-assessment.v1.schema.json")))
        failure = classify({"status": "failed", "error": "HTTP 400 invalid_json_schema"})
        self.assertFalse(failure["repairable"])

    def test_batch_hash_bounds_and_order(self):
        files = [self.project / "a", self.project / "пример"]
        for file in files:
            file.write_bytes(file.name.encode())
        hashes = native.hash_files(files*151, max_bytes=128)
        self.assertEqual([r["sha256"] for r in hashes], [hashlib.sha256(p.name.encode()).hexdigest() for p in files]*151)
        with self.assertRaises((HarnessError, OSError, ValueError)):
            native.hash_files(files, max_bytes=1)

    def test_real_native_worker_and_lua_limits(self):
        if native._mode() == "python" or not native.find_binary():
            self.skipTest("Native v2 not enabled")
        with native.session() as worker:
            self.assertEqual(native.lua_policy('return "helper"', {})["role"], "helper")
            process = worker.process
            self.assertEqual(native.lua_policy('return context.role', {"role": "specialist"})["role"], "specialist")
            self.assertIs(process, worker.process)
            for source in ("return os.getenv('HOME')", "while true do end", 'return "bogus"'):
                with self.assertRaises(HarnessError):
                    native.lua_policy(source, {})
        self.assertIsNotNone(process.poll())
