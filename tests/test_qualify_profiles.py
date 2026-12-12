"""No client executable or account is required for these qualification tests."""
from contextlib import chdir
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import qualify_profiles as q
from agent_harness.work_contract import load_contract


class ProfileQualificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_dry_run_six_matching_inputs_and_red_green_acceptance(self):
        out = self.root / "dry"
        with patch.object(q, "login", side_effect=AssertionError), patch.object(q, "live_task", side_effect=AssertionError):
            self.assertEqual(q.main(["--output-dir", str(out)]), 0)
        matrix = json.loads((out / "matrix.json").read_bytes())
        self.assertEqual(matrix["status"], "NOT_RUN")
        self.assertEqual(matrix["max_invocations"], 30)
        self.assertEqual(len(matrix["tasks"]), 6)
        for task in q.TASKS:
            rows = [r for r in matrix["tasks"] if r["task"] == task]
            self.assertEqual({r["profile"] for r in rows}, {"balanced", "quality", "economy"})
            self.assertEqual(len({(r["contract_digest"], r["revision"]) for r in rows}), 1)
            self.assertTrue(all(r["baseline_exit"] == 1 for r in rows))
            folder = out / "balanced" / task
            contract = load_contract(folder / "contract.yaml")
            self.assertEqual(contract["mode"], "native")
            self.assertEqual(contract["budgets"]["max_attempts"], 2)
            source = folder / "source"
            if task == "bug":
                file = source / "spans.py"
                file.write_text(file.read_text().replace("<=", "<"))
            else:
                (source / "labels.py").write_text(
                    "def unique_labels(values):\n    seen = {}\n    for value in values:\n"
                    "        if value.strip():\n            seen.setdefault(value.strip().casefold(), value.strip())\n"
                    "    return list(seen.values())\n")
                (source / "report.py").write_text(
                    "from labels import unique_labels\ndef render(values):\n    return ', '.join(unique_labels(values)) or '-'\n")
            result = subprocess.run(contract["acceptance"][0]["argv"], cwd=source, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_cap_includes_resume_and_review_and_cannot_use_discovery_suffix(self):
        (self.root / "source").mkdir()
        model = "gpt-6.2-sol"
        edit = ["-c", 'sandbox_mode="workspace-write"', "exec", "--model", model, "--json", "edit"]
        repair = [*edit[:3], "resume", "id-1", *edit[3:]]
        review = ["-c", 'sandbox_mode="read-only"', "exec", "--model", model, "--json", "--output-schema", "v1", "review"]
        def dispatch(args):
            with patch.dict(os.environ, {"HARNESS_QUALIFICATION_TRIAL": str(self.root)}):
                q.gateway(self.root, "fake", "economy", args)

        with chdir(self.root / "source"), patch.object(q, "login", return_value=[]), \
                patch.object(subprocess, "call", return_value=0) as call, patch.object(q, "discovery") as discovery:
            with self.assertRaises(RuntimeError):
                q.gateway(self.root, "fake", "economy", edit)
            for argv in (edit, review, repair, review, repair):
                dispatch(argv)
            for argv in (review, [*edit, "app-server", "--stdio"], [*edit[:4], "gpt-6.3-astra", *edit[5:]],
                         ["-c", "model_provider='third_party'", *edit]):
                with self.assertRaises(RuntimeError):
                    dispatch(argv)
            self.assertEqual(call.call_count, 5)
            discovery.assert_not_called()
        self.assertEqual(len(list(self.root.glob("call-*.json"))), 5)

    def test_api_login_and_custom_provider_are_rejected(self):
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root), "OPENAI_API_KEY": "unused"}), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"", b"Using API key")):
            self.assertNotIn("OPENAI_API_KEY", q.environment())
            with self.assertRaises(RuntimeError):
                q.login("fake", self.root)
        for settings in ({"model_provider": "other"}, {"forced_login_method": "api"},
                         {"model_providers": {"openai": {}}}, {"openai_base_url": "custom"}):
            with self.assertRaises(RuntimeError):
                q.client_flags(settings)

    def test_accounting_rejects_missing_and_mismatched_calls_but_allows_server_reroute(self):
        metrics = dict(model_invocations=2, model_turns=2, usage_status="reported", coverage_status="complete",
                       input_tokens=8, output_tokens=4)
        roles = ["coordinator", "reviewer"]
        model = "gpt-6.2-sol"
        routes = {role: dict(model=model, effort="high") for role in roles}
        usage = dict(profile="economy", calls=[
            dict(role=role, requested=model, profile="economy", effort="high", effective="gpt-6.3-astra",
                 reroutes=1, usage=dict(input_tokens=4, output_tokens=2)) for role in roles])
        requests = [dict(requested=model, effort="high", sandbox=scope) for scope in ("workspace-write", "read-only")]
        q.validate_usage("economy", usage, requests, metrics, routes)
        for change in ({"coverage_status": "partial"}, {"input_tokens": 9}, {"model_turns": 3}):
            with self.assertRaises(RuntimeError):
                q.validate_usage("economy", usage, requests, {**metrics, **change}, routes)
        requests[-1]["sandbox"] = "workspace-write"
        with self.assertRaises(RuntimeError):
            q.validate_usage("economy", usage, requests, metrics, routes)
