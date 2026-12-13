"""Format-specific report criteria and dependency evidence publication."""
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_harness import dependency_commit, runner, validation, work_contract
from agent_harness.core import HarnessError, Run, validate_contract
from agent_harness.strict_yaml import StrictYAMLError, validate


def contract(run_id, checks):
    return {"schema_version": 1, "run_id": run_id, "task_id": "acceptance", "attempt_id": "a1",
            "workflow": "review", "process_level": "standard", "goal": "Check isolated fixture evidence",
            "permissions": ["read", "test"], "checks": checks}


class ReportCriteriaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.json = self.root / "report.json"
        self.xml = self.root / "report.xml"
        self.json.write_text('{"required": {"passed": true, "tests": 2}}', encoding="utf-8")
        self.xml.write_text('<testsuite><testcase name="mandatory"/><testcase name="extra"><skipped/></testcase></testsuite>',
                            encoding="utf-8")

    def report(self, fmt, **criteria):
        path = self.json if fmt == "json" else self.xml
        return {"format": fmt, "path": str(path), **criteria}

    def core(self, report):
        check = {"id": "test", "kind": "command", "required": True, "timeout": 3,
                 "argv": [sys.executable, "-c", "pass"], "reports": [report]}
        return {**contract("report-run", [check]), "cwd": str(self.root)}

    def work(self, report, *, node=False, tooling=False):
        check = self.core(report)["checks"][0]
        result = {"schema_version": 1, "task": {"id": "acceptance", "objective": "Verify reports", "read_only": True},
                  "acceptance": [check]}
        if node:
            result.update(schema_version=2, mode="managed", node_checks=[check],
                          acceptance=[{key: value for key, value in check.items() if key != "reports"}],
                          mission={"id": "mission", "generation": 1, "original_request": "Verify reports",
                                   "global_constraints": [], "non_goals": [], "requirements": [
                                       {"id": "report", "text": "Verify reports", "provenance": "user",
                                        "kind": "behavior", "required": True, "acceptance_ids": ["test"]}]})
        if tooling:
            result["tooling_schema_version"] = 1
        return result

    def parse(self, report):
        return validation.validate({"schema_version": 1,
                                    "reports": [{"definition": report, "path": report["path"]}]})

    def test_inapplicable_criteria_rejected_on_every_active_path(self):
        for fmt, criteria in [("json", {"required_cases": []}), ("json", {"min_tests": 1}),
                              ("json", {"max_skipped": 0}), ("junit", {"equals": {}})]:
            with self.subTest(format=fmt, criteria=criteria):
                report = self.report(fmt, **criteria)
                definition = self.core(report)
                with self.assertRaisesRegex(HarnessError, "does not support fields"):
                    validate_contract(definition)
                with self.assertRaises(StrictYAMLError):
                    validate(definition, "contract.schema.json")
                for node in (False, True):
                    with self.assertRaisesRegex(ValueError, "does not support fields"):
                        work_contract.normalize(self.work(report, node=node))
                    with self.assertRaises(StrictYAMLError):
                        validate(self.work(report, node=node, tooling=True), work_contract.WORK_CONTRACT_TOOLING_SCHEMA)
                response = self.parse(report)
                self.assertEqual("failed", response["status"], response)
                self.assertIn("does not support fields", response["errors"][0])

    def test_applicable_criteria_still_apply(self):
        junit = self.report("junit", min_tests=2, max_skipped=1, required_cases=["mandatory$"])
        json = self.report("json", equals={"required": {"passed": True, "tests": 2}})
        for report in (junit, json):
            with self.subTest(report=report):
                validate_contract(self.core(report))
                validate(self.core(report), "contract.schema.json")
                for node in (False, True):
                    work_contract.normalize(self.work(report, node=node))
                    work_contract.normalize(self.work(report, node=node, tooling=True))
                self.assertEqual("passed", self.parse(report)["status"])
        self.assertEqual("failed", self.parse({**junit, "required_cases": ["extra$"]})["status"])
        self.assertEqual("failed", self.parse({**json, "equals": {"required.tests": 3}})["status"])


class AcceptanceGraphTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.artifact = self.root / "evidence.txt"
        self.artifact.write_text("fixture observation", encoding="utf-8")

    def record(self, run, check="assessment"):
        return runner.record_evidence(run, check, {"kind": "content", "status": "satisfied", "method": "agent_assessment",
            "assessor": "fixture-assessor", "assessment": "Read the fixture observation",
            "criteria": {"observed": "The captured text contains the fixture observation"},
            "artifact_paths": [str(self.artifact)]})

    def frozen(self, name, dependencies=(), *, optional=False):
        checks = [{"id": "assessment", "kind": "content", "required": True, "criteria": ["observed"]}]
        if optional:
            checks.append({"id": "optional", "kind": "content", "required": False, "criteria": ["observed"]})
        definition = contract(name, checks)
        definition["dependencies"] = [{"run_dir": str(run.path), "verdict_digest": verdict["digest"]}
                                      for run, verdict in dependencies]
        run = Run.create(self.root / name, definition)
        run.freeze()
        self.record(run)
        return run

    def accept(self, run):
        verdict = runner.gate(run)
        self.assertEqual("accepted", verdict["verdict"], verdict["errors"])
        return run, verdict

    def gate_with_late_receipt(self, target, writer):
        original = dependency_commit.commit_guard
        attempts = []

        @contextmanager
        def intervene(run, observed, **options):
            attempts.append(True)
            if len(attempts) == 1:
                state = writer.state_path.read_bytes()
                self.record(writer, "optional")
                self.assertEqual(state, writer.state_path.read_bytes())
            with original(run, observed, **options) as locked:
                yield locked

        with patch.object(dependency_commit, "commit_guard", intervene):
            verdict = runner.gate(target)
        self.assertEqual(2, len(attempts))
        return verdict

    def test_optional_root_receipt_between_preparation_and_commit_is_bound(self):
        run = self.frozen("root", optional=True)
        verdict = self.gate_with_late_receipt(run, run)
        self.assertEqual("accepted", verdict["verdict"], verdict["errors"])
        self.assertEqual(["assessment", "optional"], [item["check_id"] for item in verdict["receipts"]])
        self.assertTrue(run.status(verify_evidence=True)["evidence_current"])

    def test_optional_transitive_receipt_between_preparation_and_commit_prevents_acceptance(self):
        leaf = self.accept(self.frozen("leaf", optional=True))
        branch = self.accept(self.frozen("branch", [leaf]))
        root = self.frozen("root", [branch])
        verdict = self.gate_with_late_receipt(root, leaf[0])
        self.assertEqual("rejected", verdict["verdict"])
        self.assertTrue(any("accepted check receipts changed or missing" in error for error in verdict["errors"]))
        self.assertIsNone(root.state()["accepted"])
        recorded = leaf[0].state_path.read_bytes()
        self.assertEqual("stale", leaf[0].status(verify_evidence=True)["status"])
        self.assertEqual(recorded, leaf[0].state_path.read_bytes())

    def test_existing_receipt_mutation_between_preparation_and_commit_cannot_retry(self):
        run = self.frozen("root")
        original = dependency_commit.commit_guard

        @contextmanager
        def intervene(run, observed, **options):
            receipt = runner._result_path(run, run.state(), "assessment")
            receipt.write_bytes(receipt.read_bytes() + b"\n")
            with original(run, observed, **options) as locked:
                yield locked

        with patch.object(dependency_commit, "commit_guard", intervene):
            with self.assertRaisesRegex(HarnessError, "check receipt integrity changed"):
                runner.gate(run)
        self.assertIsNone(run.state()["accepted"])

    def test_diamond_checks_each_unique_dependency_once_in_gate_and_history(self):
        leaf = self.accept(self.frozen("shared"))
        layer = [leaf]
        for level in range(5):
            layer = [self.accept(self.frozen(f"node-{level}-{side}", layer)) for side in range(2)]
        root = self.frozen("root", layer)
        original = runner._check_evidence_errors
        checked = Counter()

        def observe(run, *args, **kwargs):
            checked[run.path] += 1
            return original(run, *args, **kwargs)

        with patch.object(runner, "_check_evidence_errors", observe):
            self.accept(root)
            self.assertEqual([1] * 12, sorted(checked.values()))
            checked.clear()
            self.assertTrue(root.status(verify_evidence=True)["evidence_current"])
            self.assertEqual([1] * 12, sorted(checked.values()))
            checked.clear()
            receipt = leaf[1]["receipts"][0]
            result = runner.read_json(runner._result_path(leaf[0], leaf[0].state(), receipt["check_id"]))
            (leaf[0].path / result["artifacts"][0]["path"]).write_text("changed evidence", encoding="utf-8")
            status = root.status(verify_evidence=True)
            self.assertEqual("stale", status["status"])
            self.assertEqual([1] * 12, sorted(checked.values()))
            errors = status["evidence_validation"]["errors"]
            self.assertEqual(1, sum("artifact integrity failed" in error for error in errors))

    def test_cache_distinguishes_pins_for_the_same_dependency(self):
        leaf = self.accept(self.frozen("leaf"))
        wrong = {**leaf[1], "digest": "0" * 64}
        root = self.frozen("root", [leaf, (leaf[0], wrong)])
        verdict = runner.gate(root)
        self.assertEqual("rejected", verdict["verdict"])
        self.assertTrue(any("accepted verdict identity changed" in error for error in verdict["errors"]))

    def test_shared_dependency_generation_change_during_history_is_detected(self):
        leaf = self.accept(self.frozen("leaf"))
        left = self.accept(self.frozen("left", [leaf]))
        right = self.accept(self.frozen("right", [leaf]))
        root, _ = self.accept(self.frozen("root", [left, right]))
        recorded = root.state_path.read_bytes()
        original = runner._check_evidence_errors

        def intervene(run, *args, **kwargs):
            if run.path == right[0].path:
                with leaf[0].edit() as state:
                    state["checkpoints"] += 1
            return original(run, *args, **kwargs)

        with patch.object(runner, "_check_evidence_errors", intervene):
            status = root.status(verify_evidence=True)
        self.assertEqual("stale", status["status"])
        self.assertIn("accepted inputs/state changed during read-only validation", status["evidence_validation"]["errors"])
        self.assertEqual(recorded, root.state_path.read_bytes())
