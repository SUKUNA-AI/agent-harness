"""Deterministic event-order regressions. No model or external services."""
from __future__ import annotations

from copy import deepcopy
import hashlib
from pathlib import Path
import sys
import tempfile
from threading import Event, get_ident
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_harness.core import HarnessError, digest
from agent_harness.failure_policy import classify, repair_decision
from agent_harness.managed_execution import (_bind_dependencies, _check_backends, _run_ready,
                                              _restore_unused_attempt, _worker,
                                              _suppression_path, _pending_integration)
from agent_harness.managed_review import _review_plan, _self_review, _validate_subject, InvalidRawVerdict
from agent_harness.agent_lifecycle import GlobalSlots, SlotCapacityUnavailable, completion_inputs
from agent_harness.execution import ProfileExecution
from agent_harness import plan_quality
import test_plan_quality_creation as creation
from agent_harness.scheduling import Scheduler, reviewer_route
from agent_harness.work_contract import normalize
from test_managed_scheduling import node


class ReadyQueueTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.supervisor = SimpleNamespace(state_dir=self.root, state={"metrics": {}, "run_id": "run"})
        self.plan = {"schema_version": 1, "task_id": "queue", "tasks": [
            node("slow", seconds=180), node("fast"), node("next", ["fast"])]}
        for item in self.plan["tasks"]:
            item["read_scope"] = [*item["write_scope"], *(d + ".py" for d in item["depends_on"])]
        self.contract = normalize({"schema_version": 1,
            "task": {"id": "queue", "objective": "tasks", "allowed_write_scopes": ["**"]},
            "mode": "managed", "budgets": {"max_concurrent_managed_agents": 2, "max_wall_seconds": 300},
            "acceptance": [{"id": "combined", "kind": "command", "required": True,
                            "argv": [sys.executable, "-V"], "timeout": 5}]})

    def test_worker_slot_refusal_does_not_consume_the_only_attempt(self):
        owner = self.supervisor
        owner.contract = self.contract
        owner.path = self.root
        source = self.root / "source"
        source.mkdir()
        deadline = "2099-01-01T00:00:00+00:00"
        owner.state.update(schema_version=2, source_cwd=str(source), deadline=deadline,
                           contract_digest=digest(owner.contract))
        owner.receipts = lambda: SimpleNamespace()
        owner._adapter = lambda: SimpleNamespace()
        owner.repository_identity = lambda: "project"
        owner.remaining = lambda: 60
        item = self.plan["tasks"][0]
        item["max_attempts"] = 1
        agent = dict(attempts_used=0, status="prepared", deadline=deadline,
                     thread_id=None, dependency_vector=[], attempt_id="slow-0")
        trees = SimpleNamespace(validate=lambda *args, **kwargs: None)
        with patch.object(GlobalSlots, "acquire", side_effect=SlotCapacityUnavailable("busy")) as lease:
            for _ in range(2):
                with self.assertRaises(SlotCapacityUnavailable):
                    _worker(owner, self.plan, trees, {}, {"slow": agent}, item,
                            dict(path=str(source), base_revision="base"),
                            dict(completions={}, intents={}), lambda: self.fail("admitted"))
                self.assertEqual((agent["status"], agent["attempts_used"]), ("prepared", 0))
            self.assertEqual(lease.call_count, 2)

    def test_new_mission_binds_new_inputs_without_resetting_cumulative_attempts(self):
        agent = dict(id="right", plan_digest="new", attempts_used=1, dependency_vector=["integration"],
                     invocation_ids=[])
        intents = [dict(node_id="right", plan_digest="old", invocation_id="old-1")]
        _bind_dependencies(agent, intents, ["fresh-acceptance"])
        self.assertEqual(agent["attempts_used"], 1)
        self.assertEqual(agent["dependency_vector"], ["fresh-acceptance"])
        intents.append(dict(node_id="right", plan_digest="new", invocation_id="new-2"))
        with self.assertRaisesRegex(HarnessError, "Cannot rebind"):
            _bind_dependencies(agent, intents, ["another-acceptance"])

    def test_only_a_proven_unused_worker_attempt_can_be_restored(self):
        agent = dict(id="left", status="spawned", attempts_used=1, attempt_id="left-1",
                     invocation_ids=[], process_identity=None, max_attempts=1)
        accounting = dict(intents={}, completions={})
        self.assertTrue(_restore_unused_attempt(agent, accounting, "plan"))
        self.assertEqual((agent["status"], agent["attempts_used"]), ("prepared", 0))
        agent.update(status="spawned", attempts_used=2, attempt_id="left-2", max_attempts=2,
                     invocation_ids=["one"], completion_ref="first")
        accounting["intents"]["one"] = dict(node_id="left", plan_digest="plan", invocation_id="one")
        self.assertFalse(_restore_unused_attempt(agent, accounting, "plan"))
        accounting["completions"]["one"] = dict(attempt_id="left-1", record_id="first")
        self.assertTrue(_restore_unused_attempt(agent, accounting, "plan"))
        self.assertEqual((agent["status"], agent["attempt_id"], agent["attempts_used"]), ("failed", "left-1", 1))
        agent["status"] = "spawned"
        self.assertFalse(_restore_unused_attempt(agent, accounting, "plan"))

    def test_recovery_keeps_saved_proof_and_single_staging_transaction(self):
        self.supervisor.store = SimpleNamespace(path=lambda name: self.root / name)
        self.assertIsNone(_suppression_path(self.supervisor))
        proof = self.root / "native-suppression-proof.yaml"
        proof.touch()
        self.assertEqual(_suppression_path(self.supervisor), str(proof))
        records = [dict(record_type="integration_intent", plan_digest="plan", node_id="slow", record_id="A")]
        self.assertEqual(_pending_integration(records, "plan"), "slow")
        with self.assertRaisesRegex(HarnessError, "Multiple"):
            _pending_integration(records * 2, "plan")
        records.append(dict(record_type="integration", plan_digest="plan", payload={"integration_intent_ref": "A"}))
        self.assertIsNone(_pending_integration(records, "plan"))

    def test_profile_change_cannot_finish_a_prepared_creation(self):
        fixture = creation.PlanQualityCreationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.initialize()
        run, store, _, _ = fixture.interrupt_creation()
        owner = SimpleNamespace(store=store, state_dir=fixture.original.state_dir)
        before = store.events()
        with patch.object(plan_quality, "_finish_creation") as finish:
            with self.assertRaisesRegex(HarnessError, "model profile conflict"):
                plan_quality.recover_creation(owner, fixture.original.contract, fixture.source,
                                               max_rounds=2, model_profile="economy")
            finish.assert_not_called()
        self.assertEqual(store.events(), before)
        self.assertFalse((run / "state.yaml").exists())
        fixture.assert_no_calls()

    def test_typed_review_rejects_contradictory_approval_and_unbound_evidence(self):
        self.supervisor.contract = {"schema_version": 1, "mode": "native"}
        verdict = {"schema_version": 1, "verdict": "approved", "findings": []}
        _validate_subject(self.supervisor, verdict, None)
        for changes in ({"schema_version": 2}, {"findings": ["defect"]}, {"requirements": []}):
            with self.assertRaises(InvalidRawVerdict):
                _validate_subject(self.supervisor, dict(verdict, **changes), None)
        self.supervisor.contract.update(schema_version=2, mission={"requirements": [{"id": "req"}]})
        proof = [{"id": "req", "status": "accepted", "evidence_ids": ["proof"]}]
        self.supervisor.plan_progress = lambda: {"requirements": proof}
        verdict.update(schema_version=2, requirements=deepcopy(proof), unrepresented_requirements=[])
        _validate_subject(self.supervisor, verdict, None)
        verdict["requirements"][0]["evidence_ids"] = ["foreign"]
        with self.assertRaisesRegex(InvalidRawVerdict, "cite all passed checks"):
            _validate_subject(self.supervisor, verdict, None)
        verdict["requirements"] = deepcopy(proof)
        proof[0]["status"] = "pending"
        with self.assertRaisesRegex(InvalidRawVerdict, "cite all passed checks"):
            _validate_subject(self.supervisor, verdict, None)

    def test_only_exact_verified_catalog_may_extend_completion_inputs(self):
        self.supervisor.path = self.root
        catalog = self.root / "catalog.json"
        catalog.write_bytes(b"{}")
        checksum = hashlib.sha256(catalog.read_bytes()).hexdigest()
        intent = {"input_refs": ["profile"]}
        completion = {"capability_receipt_ref": "profile", "client_version": "codex:1",
                      "input_refs": ["profile", checksum], "payload": {"tool_artifacts": [
                          {"path": "catalog.json", "sha256": checksum, "kind": "codex_catalog"}]}}
        self.assertEqual(completion_inputs(intent, completion, self.supervisor), completion["input_refs"])
        completion["input_refs"].append("extra")
        self.assertNotEqual(completion_inputs(intent, completion, self.supervisor), completion["input_refs"])
        catalog.write_bytes(b"modified")
        with self.assertRaisesRegex(HarnessError, "digest mismatch"):
            completion_inputs(intent, completion, self.supervisor)

    def test_profile_execution_preserves_requested_model_and_route(self):
        binding = {"identity": {"root": self.root, "cache_root": self.root}}
        adapter = SimpleNamespace(harness_route=("private", "economy", "owner"), requested_model="sol")
        with patch("agent_harness.tool_profiles.resolved_servers", return_value=[]):
            wrapped = ProfileExecution(adapter, {}, binding)
            self.assertEqual(wrapped.harness_route, adapter.harness_route)
            self.assertEqual(wrapped.requested_model, "sol")
            self.assertIsNone(ProfileExecution(object(), {}, binding).requested_model)

    def test_helper_and_profiled_task_backend_admission(self):
        self.plan["tasks"][0].update(role="helper", reasoning_effort="medium")
        Scheduler(self.plan, self.contract)
        self.plan["tasks"][0]["execution"] = {"backend": "opencode"}
        _check_backends(self.supervisor, self.plan)
        self.supervisor.state.update(environment={"model_profile": "economy"})
        with self.assertRaisesRegex(HarnessError, "external task"):
            _check_backends(self.supervisor, self.plan)

    def test_slow_first_submission_does_not_hold_unrelated_successor(self):
        scheduler = Scheduler(self.plan, self.contract)
        successor_started = Event()
        completed, observed = set(), []
        controller = get_ident()

        def run(name, admitted):
            admitted()
            if name == "slow":
                self.assertTrue(successor_started.wait(5), "unrelated completion was held behind slow")
            if name == "next":
                self.assertIn("fast", completed)
                successor_started.set()
            return name

        def dispatch(pool, queue, decision):
            observed.append(decision)
            for name in decision["selected"]:
                queue.submit(pool, name, run, name)
            return True

        def integrate(name, value):
            self.assertEqual(controller, get_ident())
            self.assertEqual(name, value)
            self.assertNotIn(name, completed)
            completed.add(name)
            return True

        with patch("agent_harness.managed_execution.os", SimpleNamespace(cpu_count=lambda: 2)):
            self.assertTrue(_run_ready(self.supervisor, scheduler, {}, completed, lambda: None, dispatch, integrate))
        self.assertEqual(completed, set(scheduler.nodes))
        self.assertEqual(observed[0]["selected"], ["slow", "fast"])
        self.assertEqual(observed[1]["active"], ["slow"])
        self.assertEqual(observed[1]["selected"], ["next"])

    def test_limits_input_conflicts_and_observed_launches_are_explained(self):
        scheduler = Scheduler(self.plan, self.contract)
        self.assertEqual(scheduler.next(cpu_count=1)["selected"], ["slow"])
        leases = [{"role": "owner"}] * 11
        self.assertEqual(scheduler.next(other_leases=leases)["cap"], 1)
        self.assertEqual(scheduler.next(blocked=["slow"])["selected"], ["fast"])
        scheduler.observe_spawns({"spawn_measurements": 2, "spawn_seconds": 122.0})
        decision = scheduler.next(active=["slow"])
        self.assertEqual(decision["deferred"], {"fast": "spawn_cost"})
        self.assertEqual(decision["spawn_cost_seconds"], 61)
        self.assertEqual(decision["spawn_cost_source"], "run_mean")
        self.assertEqual(scheduler.next(completed=["slow"])["selected"], ["fast"])
        self.plan["tasks"][1]["read_scope"] = ["SLOW.py"]
        self.assertEqual(Scheduler(self.plan, self.contract).next()["deferred"], {"fast": "input_conflict"})
        self.contract["budgets"]["max_tokens"] = 100
        self.assertEqual(Scheduler(self.plan, self.contract).next()["limits"]["token_budget"], 1)

    def test_no_progress_preserves_actual_assertions_and_attempt_identity(self):
        original = {"status": "failed", "error": "assert 12.5 == 15", "check_id": "numeric",
                    "assertion_errors": ["mismatch 20"], "artifacts": [{"path": "1/stderr.log", "sha256": "a" * 64}]}
        first = classify(original)
        prior = dict(first, snapshot_id="same", attempt=1)

        def decision(value, attempt=2):
            return repair_decision([prior], classify(value), "same", attempts=attempt, max_attempts=4)["status"]

        self.assertEqual(decision(original, 1), "REPAIRING")
        self.assertEqual(decision(original), "NO_PROGRESS")
        self.assertEqual(decision(dict(original, error="assert 12.6 == 15")), "REPAIRING")
        self.assertEqual(decision(dict(original, assertion_errors=["mismatch 21"])), "REPAIRING")
        self.assertEqual(decision(dict(original, check_id="other")), "REPAIRING")
        moved = deepcopy(original)
        moved["artifacts"][0]["path"] = "2/stderr.log"
        self.assertEqual(decision(moved), "NO_PROGRESS")
        moved["artifacts"][0]["sha256"] = "b" * 64
        self.assertEqual(decision(moved), "REPAIRING")

    def test_profile_self_review_binds_exact_attempt_and_current_snapshot_without_git(self):
        from agent_harness.core import atomic_json
        events = []
        owner = self.supervisor
        owner.contract = self.contract
        owner.contract["mode"] = "native"
        owner.state.update(plan_path=None, contract_digest=digest(owner.contract),
                           environment={"model_profile": "balanced"})
        owner.store = SimpleNamespace(events=lambda: events,
            append_event=lambda row: events.append({"payload": row}))
        self.assertEqual(_review_plan(owner), (None, None))
        self.assertEqual(reviewer_route(owner, None, "opencode"), (None, None))
        before = {"files": {}}
        before["digest"] = digest(before)
        after = {"files": {"fast.py": {"sha256": "a" * 64}}}
        after["digest"] = digest(after)
        atomic_json(self.root / "origin-baseline.json", before)
        check = {"check_id": "combined", "status": "passed", "candidate_digest": after["digest"]}
        atomic_json(self.root / "checks" / "combined" / "result.json", check)
        state = {"current_attempt": "attempt-1"}
        run = SimpleNamespace(path=self.root, state=lambda: state, attempt_dir=lambda _: self.root,
            contract=lambda _: {"permissions": ["write"], "scope": {"write_paths": ["**"]}},
            assert_current=lambda *_: after)
        with patch("agent_harness.runner.validate_artifacts", return_value=[]):
            ref = _self_review(owner, run, after["digest"], None, publish=True)
            self.assertEqual(ref, digest(events[0]["payload"]))
            self.assertEqual(_self_review(owner, run, after["digest"], None), ref)
            with self.assertRaisesRegex(HarnessError, "candidate"):
                _self_review(owner, run, before["digest"], None)
            state["current_attempt"] = "attempt-2"
            with self.assertRaisesRegex(HarnessError, "missing"):
                _self_review(owner, run, after["digest"], None)
        with self.assertRaisesRegex(HarnessError, "stale check"):
            _self_review(owner, run, after["digest"], None, publish=True)


if __name__ == "__main__":
    unittest.main()
