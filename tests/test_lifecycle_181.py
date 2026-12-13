"""Regression cases for interrupted execution, explicit retries and publication."""
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_harness import supervisor as control
from agent_harness.core import HarnessError
from agent_harness.strict_yaml import dump
from agent_harness.supervisor import Supervisor
import test_execution_durability as durability
import test_verified_flow as verified
import test_work_supervisor as native


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(Path(self.home) / "codex")}))
        self.fixture = native.WorkSupervisorTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)

    def untouched(self, phase):
        t = self.fixture
        task = t.root / "inspect.yaml"
        dump(task, dict(schema_version=1, task=dict(id="inspect", objective="managed", read_only=True),
                        acceptance=[dict(id="sanity", kind="command", required=True,
                                         argv=[sys.executable, "-c", "pass"])]))
        s = Supervisor.create(task, cwd=t.source, run_dir=t.run, state_dir=t.root / "state",
                              adapter=t.adapter, model_profile="balanced")
        if phase != "NEW":
            s.transition("PREFLIGHT", "interrupted preflight")
        return Supervisor(t.run, adapter=t.adapter)

    def test_preflight_resume_must_execute_even_when_all_checks_already_pass(self):
        s = self.untouched("PREFLIGHT")
        # Only the catalog and routing are emulated. Actual process, receipts,
        # required check and read-only revalidation use the production path.
        with patch.object(s, "_profile_preflight"), patch("agent_harness.model_profiles.route",
                return_value=(s.adapter, "high")):
            result = s.resume()
        self.assertEqual(self.fixture.calls(), ["exec"])
        self.assertEqual(result["status"], "ACCEPTED", result["reason"])
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(result["verification"]["execution"], "completed")
        self.assertTrue(result["evidence_current"])

    def test_new_resume_detects_baseline_drift_without_dispatch(self):
        s = self.untouched("NEW")
        (self.fixture.source / "calc.py").write_text("VALUE = 1024\n")
        with patch.object(s, "_profile_preflight"), self.assertRaisesRegex(HarnessError, "Source changed"):
            s.resume()
        self.assertFalse(self.fixture.fake.with_suffix(".calls").exists())
        self.assertFalse(s.status(verify=True)["progress"]["complete"])

    def test_edit_after_unknown_completion_cannot_be_attributed_to_the_worker(self):
        t = self.fixture
        t.fake.write_text(native.FAKE.replace("if mode!='managed':", "if mode not in ('managed','partial'):"))
        s = t.create("partial")
        self.assertEqual(s.start()["status"], "UNKNOWN_OUTCOME")
        self.assertEqual((t.source / "calc.py").read_text(), "VALUE = 0\n")
        (t.source / "calc.py").write_text("VALUE = 42\n")
        result = Supervisor(s.path, adapter=t.adapter).resume()
        self.assertEqual(result["status"], "UNKNOWN_OUTCOME")
        self.assertEqual(t.calls(), ["exec"])

    def test_unknown_completion_rejects_later_drift_even_if_checks_would_pass(self):
        t = self.fixture
        s = t.create("partial")
        self.assertEqual(s.start()["status"], "UNKNOWN_OUTCOME")
        (t.source / "calc.py").write_text("VALUE = 42  # edited later\n")
        self.assertEqual(Supervisor(s.path, adapter=t.adapter).resume()["status"], "UNKNOWN_OUTCOME")
        self.assertEqual(t.calls(), ["exec"])
        self.assertFalse(s.status(verify=True)["progress"]["complete"])

    def test_recorded_acceptance_without_dispatch_is_stale(self):
        s = self.untouched("NEW")
        s.load()
        with s.store.lease("historical empty acceptance fixture"):
            s.state["status"] = "ACCEPTED"
            s._save("historical zero-attempt verdict")
        status = s.status(verify=True)
        self.assertEqual(status["status"], "STALE")
        self.assertFalse(status["evidence_current"])

    def test_stop_during_real_gate_wins_over_acceptance(self):
        s = self.fixture.create()
        gate = control.gate
        def cancel(run):
            self.assertEqual(Supervisor(s.path).stop()["status"], "CANCEL_REQUESTED")
            return gate(run)
        with patch.object(control, "gate", cancel):
            self.assertEqual(s.start()["status"], "CANCELLED")
        self.assertFalse(s.store.path("acceptance/report.yaml").exists())

    def test_stop_serializes_with_publication_without_retroactive_cancel(self):
        s = self.fixture.create()
        transition = s.transition
        responses = []
        started = threading.Event()
        def stop():
            started.set()
            responses.append(Supervisor(s.path).stop())
        thread = threading.Thread(target=stop)
        def pause(target, reason):
            if target == "PASS":
                thread.start()
                self.assertTrue(started.wait(5))
            transition(target, reason)
        with patch.object(s, "transition", pause):
            self.assertEqual(s.start()["status"], "ACCEPTED")
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(responses[0]["status"], "ACCEPTED")
        self.assertFalse((s.path / "cancel.yaml").exists())

    def test_signal_during_acceptance_commit_cannot_publish_retroactive_cancel(self):
        from agent_harness.work_cli import _run_with_signals
        s = self.fixture.create()
        append = s.store.append_event
        observed = []
        def interrupt(event, **kwargs):
            if event.get("new_status") == "ACCEPTED":
                signal.raise_signal(signal.SIGINT)
                observed.append(s.state["status"])
            return append(event, **kwargs)
        with patch.object(s.store, "append_event", interrupt):
            result = _run_with_signals(s, s.start)
        self.assertEqual(observed, ["PASS"])
        self.assertEqual(result["status"], "ACCEPTED")
        self.assertFalse((s.path / "cancel.yaml").exists())

    def test_signal_before_publication_cancels(self):
        from agent_harness.work_cli import _run_with_signals
        s = self.fixture.create()
        gate = control.gate
        def interrupt(run):
            verdict = gate(run)
            signal.raise_signal(signal.SIGINT)
            return verdict
        with patch.object(control, "gate", interrupt):
            result = _run_with_signals(s, s.start)
        self.assertEqual(result["status"], "CANCELLED")
        self.assertTrue((s.path / "cancel.yaml").exists())

    def test_optional_missing_dependency_does_not_change_repair(self):
        t = self.fixture
        task = t.create("repair").contract
        for first in (True, False):
            with self.subTest(first=first):
                path = t.root / "optional.yaml"
                checks = [*task["acceptance"]]
                checks.insert(0 if first else 1, dict(id="optional", kind="command", required=False,
                              argv=[str(t.root / "not-installed")], timeout=15))
                dump(path, dict(task, acceptance=checks))
                s = Supervisor.create(path, run_dir=t.root / str(first), cwd=t.source,
                                      state_dir=t.root / "state", adapter=t.adapter)
                result = s.start()
                self.assertEqual(result["status"], "ACCEPTED", result["reason"])
                self.assertEqual(result["attempt"], 2)
                self.assertEqual({row["id"]: row["status"] for row in result["acceptance"]},
                                 {"value-test": "passed", "optional": "failed"})

    def test_managed_freezing_resumes_exact_integration(self):
        s, fake = durability.ExecutionDurabilityTests().fixture(Path(self.home))
        transition = s.transition
        def crash(target, reason):
            transition(target, reason)
            if target == "FREEZING":
                raise durability.Crash()
        with patch.object(s, "transition", crash), self.assertRaises(durability.Crash):
            s.start()
        self.assertEqual(len(fake.with_suffix(".calls").read_text().splitlines()), 3)
        result = Supervisor(s.path, adapter=s.adapter).resume()
        self.assertEqual(result["status"], "ACCEPTED", result["reason"])
        self.assertEqual(len(fake.with_suffix(".calls").read_text().splitlines()), 4)
        self.assertEqual(result["attempt"], 1)

    def test_reopen_only_the_stopped_worker_with_remaining_budget(self):
        t = verified.VerifiedFlowTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        marker = "if mode in ('left','right'):target=mode+'.py'"
        fail = "\nif mode=='left':value=0"
        s, fake = t.fixture(script_edit=lambda script: script.replace(marker, marker + fail))
        original_deadline = s.state["deadline"]
        self.assertEqual(s.start()["status"], "NO_PROGRESS")
        self.assertIsNone(s.state["current_failure"])
        with self.assertRaises(HarnessError):
            Supervisor(s.path, adapter=s.adapter).resume()
        fake.write_text(fake.read_text().replace(marker + fail, marker))
        recovered = Supervisor(s.path, adapter=s.adapter)
        result = recovered.resume(new_attempt="Exercise the corrected branch in the worker")
        self.assertEqual(result["status"], "ACCEPTED", result["reason"])
        self.assertEqual(recovered.state["deadline"], original_deadline)
        self.assertEqual(recovered.store.read("agents/left.yaml")["attempts_used"], 3)
        self.assertEqual(recovered.store.read("agents/right.yaml")["attempts_used"], 1)

    def test_explicit_reviewer_retry_is_bound_to_the_failed_candidate(self):
        t = verified.VerifiedFlowTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        marker = "if 'HARNESS_FINAL_REVIEW' in prompt:\n"
        fail = " event('turn.failed',error={'message':'unchanged reviewer failure'});raise SystemExit(1)\n"
        s, fake = t.fixture(script_edit=lambda script: script.replace(marker, marker + fail))
        self.assertEqual(s.start()["status"], "NO_PROGRESS")
        original = s.state["attempts_used"], s.state["deadline"]
        calls = fake.with_suffix(".calls")
        before = calls.read_text().splitlines()
        fake.write_text(fake.read_text().replace(marker + fail, marker))
        target = Path(s.state["cwd"]) / "left.py"
        data = target.read_bytes()
        target.write_bytes(data + b"# later change\n")
        with self.assertRaises(HarnessError):
            Supervisor(s.path, adapter=s.adapter).resume(new_attempt="Verify again")
        self.assertEqual(calls.read_text().splitlines(), before)
        target.write_bytes(data)
        resumed = Supervisor(s.path, adapter=s.adapter)
        result = resumed.resume(new_attempt="Verify after restoring the local review service")
        self.assertEqual(result["status"], "ACCEPTED", result["reason"])
        self.assertEqual((resumed.state["attempts_used"], resumed.state["deadline"]), original)
        self.assertEqual(len(calls.read_text().splitlines()), len(before) + 1)
