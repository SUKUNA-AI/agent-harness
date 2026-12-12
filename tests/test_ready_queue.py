"""Deterministic event-order regressions. No model or external services."""
from __future__ import annotations

from copy import deepcopy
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
from agent_harness.managed_execution import _check_backends, _run_ready
from agent_harness.managed_review import _review_plan, _self_review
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
