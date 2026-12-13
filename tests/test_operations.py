"""Read-only operation, MCP projection and narrowly owned cache regressions."""
from __future__ import annotations

from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_harness import cache_gc, operations
from agent_harness.core import HarnessError, Run, atomic_json, digest
from agent_harness.mcp_server import RunMetadataStore, MetadataError
from agent_harness.strict_yaml import dump
from agent_harness.supervisor import Supervisor


class OperationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.source = self.base / "source"
        self.source.mkdir()
        (self.source / "main.py").write_text("value=1")
        self.path = self.base / "demo"
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.base / "home")})
        env.start()
        self.addCleanup(env.stop)

    def core(self, count=1):
        checks = [dict(id="unit" + str(i), kind="command", required=True,
                       argv=[sys.executable, "-c", "pass"], timeout=2) for i in range(count)]
        return Run.create(self.path, dict(schema_version=1, run_id="demo", task_id="task", attempt_id="a1",
                          workflow="change", process_level="standard", goal="Inspect " + "тест" * 256,
                          cwd=str(self.source), permissions=["read", "write", "test"],
                          scope={"write_paths": ["main.py"]}, checks=checks))

    def files(self):
        return {p.relative_to(self.base): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}

    def call(self, *args, expected=0):
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            code = operations.dispatch(list(map(str, args)))
        self.assertEqual(expected, code, stream.getvalue())
        return stream.getvalue()

    def test_run_views_with_bounded_utf8_and_no_execution(self):
        run = self.core(103)
        run.checkpoint("original", "inspect")
        with run.edit() as state:
            state["status"] = "blocked"
        before = self.files()
        with patch("subprocess.run", side_effect=AssertionError), patch.object(Run, "resume", side_effect=AssertionError):
            for action in ("inspect", "next", "review", "explain", "replay", "diff"):
                for style in ("text", "json"):
                    text = self.call(action, "--run-dir", self.path, "--root", self.source, "--format", style,
                                     "--max-bytes", "2048")
                    self.assertLessEqual(len(text.encode("utf-8")) + 1, 2048)
                    if style == "json":
                        data = json.loads(text)
                        self.assertEqual("not_evaluated", data["acceptance"])
                        self.assertEqual(103, data["required_unconfirmed"])
                        self.assertEqual("inspect_blocker", data["next"])
                        if action == "diff":
                            self.assertEqual("status", data["changes"]["items"][0]["field"])
                        if action == "replay":
                            self.assertEqual("planned", data["history"]["items"][0]["status"])
                        if action == "review":
                            self.assertEqual("unknown", data["review"]["self_review"])
        self.assertEqual(before, self.files())
        self.call("inspect", "--run-dir", self.path, "--root", self.base, expected=2)
        self.call("diff", "--run-dir", self.path, "--since", "2", expected=2)
        self.call("replay", "--run-dir", self.path, "--since", "-1", expected=2)

    def test_stale_and_corrupt_checkpoints(self):
        run = self.core()
        run.checkpoint("initial", "inspect")
        run.freeze()
        state = run.state()
        record = {key: state[key] for key in ("run_id", "task_id", "contract_digest")}
        record.update(check_id="unit0", status="passed", attempt_id="a1", candidate_digest="0" * 64)
        record["digest"] = digest(record)
        atomic_json(run.attempt_dir(state) / "checks/unit0/result.json", record)
        result = operations.inspect_run(self.path)
        self.assertEqual("stale", result["checks"]["items"][0]["status"])
        self.assertEqual("inspect_required_checks", result["next"])
        (self.path / "checkpoints/000001.json").write_text("{}")
        self.call("replay", "--run-dir", self.path, expected=2)

    def test_managed_journal_no_lock_writes_and_torn_tail(self):
        task = self.base / "task.yaml"
        dump(task, dict(schema_version=1, task=dict(id="task", objective="check", allowed_write_scopes=["main.py"]),
                        acceptance=[dict(id="unit", kind="command", required=True,
                                         argv=[sys.executable, "-c", "pass"], timeout=2)]))
        owner = Supervisor.create(task, run_dir=self.path, cwd=self.source, state_dir=self.base / "state")
        owner.transition("PREFLIGHT", "inspect")
        before = self.files()
        with patch("subprocess.run", side_effect=AssertionError), patch("agent_harness.core.atomic_json", side_effect=AssertionError):
            result = operations.inspect_run(self.path, "inspect", state_dir=self.base / "state")
            self.assertEqual("PREFLIGHT", result["status"])
            self.assertEqual("pending", result["checks"]["items"][0]["status"])
            hist = operations.inspect_run(self.path, "replay", since=result["version"] - 1)
            self.assertEqual("checkpoint", hist["history"]["items"][-1]["kind"])
            self.assertEqual("PREFLIGHT", hist["history"]["items"][-1]["status"])
            change = operations.inspect_run(self.path, "diff")
            self.assertIn("status", {row["field"] for row in change["changes"]["items"]})
        self.assertEqual(before, self.files())
        managed = self.base / owner.state["run_id"]
        managed.mkdir()
        (managed / "state.yaml").write_bytes((self.path / "state.yaml").read_bytes())
        usage = RunMetadataStore(self.base).usage(managed.name)
        self.assertEqual(0, usage["usage"]["model_invocations"])
        self.assertIsNone(usage["usage"]["output_tokens"])
        journal = self.path / "journal/events.jsonl"
        with journal.open("ab") as stream:
            stream.write(b"{")
        self.call("replay", "--run-dir", self.path, expected=2)
        self.assertTrue(journal.read_bytes().endswith(b"{"))

    def test_profiled_native_review_records_are_bound_to_core_attempt(self):
        from agent_harness.managed_review import _publish_verdict_record
        from agent_harness.runner import run_check
        from agent_harness.work_contract import legacy_contract

        task = self.base / "native.yaml"
        dump(task, dict(schema_version=1, mode="native",
                        task=dict(id="task", objective="check", allowed_write_scopes=["main.py"]),
                        acceptance=[dict(id="unit", kind="command", required=True,
                                         argv=[sys.executable, "-B", "-c", "pass"], timeout=10)]))
        owner = Supervisor.create(task, run_dir=self.path, cwd=self.source, state_dir=self.base / "state")
        state = owner.state
        state["environment"]["model_profile"] = "balanced"
        contract = legacy_contract(owner.contract, cwd=self.source, run_id=state["run_id"],
                                   attempt=1, deadline=state["deadline"])
        core = Run.create(self.path / "verification", contract)
        candidate = core.freeze()["digest"]
        result = run_check(core, "unit")
        state.update(core_run=str(core.path), candidate_digest=candidate, attempts_used=1)
        state["acceptance"][0].update(status="passed", evidence_id="unit:" + candidate)
        owner._save("profiled native verification")
        event = dict(kind="self_review", schema_version=1, verdict="passed", run_id=state["run_id"],
                     profile="balanced", plan_digest=None, candidate_digest=candidate, baseline_digest=candidate,
                     contract_digest=state["contract_digest"], attempt="attempt-1", changed_paths_digest=digest([]),
                     changed_count=0, required_checks={"unit": digest(result)})
        owner.store.append_event(event)
        receipts = owner.receipts()
        intent = receipts.intent("@review", "review-1", checkout=self.source, owner="reviewer",
                                 candidate_digest=candidate, input_refs=[digest(event)])
        completed = receipts.completion(intent, {"status": "completed", "process_tree_stopped": True})
        _publish_verdict_record(receipts, {}, intent, completed, candidate, "review",
                                dict(completion_ref=completed["record_id"], candidate_digest=candidate,
                                     verdict="approved", findings=[]))
        before = self.files()
        with patch("subprocess.run", side_effect=AssertionError):
            for action in ("review", "inspect", "explain"):
                report = operations.inspect_run(self.path, action)
                review = report["review"]
                self.assertEqual("passed", review["self_review"])
                self.assertEqual("automatic_check", review["self_review_kind"])
                self.assertEqual("recorded", review["self_review_source"])
                self.assertEqual("approved", review["recorded_independent_verdict"])
                self.assertEqual("recorded", review["independent_source"])
                self.assertEqual("not_checked", review["evidence_freshness"])
                self.assertEqual("not_evaluated", report["acceptance"])
        self.assertEqual(before, self.files())
        # A revalidation can use identical bytes without another model attempt.
        core.new_attempt(dict(contract, attempt_id="attempt-2"), reason="revalidate")
        self.assertEqual(candidate, core.freeze()["digest"])
        result = run_check(core, "unit")
        review = operations.inspect_run(self.path, "review")["review"]
        self.assertEqual("unknown", review["self_review"])
        self.assertEqual("unknown", review["recorded_independent_verdict"])
        owner.store.append_event(dict(event, attempt="attempt-2", required_checks={"unit": digest(result)}))
        review = operations.inspect_run(self.path, "review")["review"]
        self.assertEqual("passed", review["self_review"])
        self.assertEqual("unknown", review["recorded_independent_verdict"])

    def test_mcp_no_paths_or_invented_counts(self):
        run = self.core()
        reader = RunMetadataStore(self.base)
        self.assertIsNone(reader.impact_summary("demo")["changed"])
        self.assertIsNone(reader.usage("demo")["usage"]["input_tokens"])
        (self.source / "main.py").write_text("value=2")
        run.freeze()
        with run.edit() as state:
            state["metrics"] = {"output_tokens": "PRIVATE", "input_tokens": 0, "cwd": "PRIVATE"}
        before = self.files()
        for method in (reader.usage, reader.run_next, reader.impact_summary):
            data = method("demo")
            self.assertNotIn("PRIVATE", json.dumps(data))
            self.assertNotIn("main.py", json.dumps(data))
            self.assertEqual("not_checked", data["evidence_freshness"])
            with self.assertRaises(MetadataError):
                method("../demo")
        self.assertEqual(1, reader.impact_summary("demo")["modified"])
        self.assertEqual(0, reader.usage("demo")["usage"]["input_tokens"])
        self.assertIsNone(reader.usage("demo")["usage"]["output_tokens"])
        self.assertEqual(before, self.files())
        atomic_json(self.path / "origin-baseline.json", {"files": {}})
        with self.assertRaises(MetadataError):
            reader.impact_summary("demo")

    def test_gc_only_owned_disposable_data(self):
        self.core()
        expired = cache_gc.store(self.base, b"past", kind="temp")
        current = cache_gc.store(self.base, b"now")
        changed = cache_gc.store(self.base, b"owned")
        changed.write_bytes(b"foreign")
        linked = cache_gc.store(self.base, b"link")
        os.link(linked, self.base / "other")
        other = expired.parent / "impact-99.sqlite3"
        other.write_bytes(b"do not touch")
        past = time.time() - 31 * 86400
        for path in (expired, changed, linked, other):
            os.utime(path, (past, past))
        before = self.files()
        report = json.loads(self.call("clean", "--state-dir", self.base, "--dry-run", "--cache", "--report"))
        self.assertEqual(1, report["eligible"])
        self.assertEqual(1, report["by_kind"]["temp"]["count"])
        self.assertEqual(before, self.files())
        lock = expired.parent / "owner.lock"
        lock.write_text("active")
        self.assertEqual("busy", cache_gc.auto_clean(self.base)["status"])
        self.assertTrue(expired.exists())
        lock.unlink()
        self.assertEqual(1, json.loads(self.call("clean", "--state-dir", self.base, "--cache"))["removed"])
        del before[expired.relative_to(self.base)]
        self.assertEqual(before, self.files())
        with patch.object(cache_gc, "MAX_BYTES", 1):
            self.assertEqual(1, cache_gc.auto_clean(self.base)["removed"])
        self.assertFalse(current.exists())

    def test_gc_refuses_unowned_or_tampered_namespace(self):
        target = cache_gc.store(self.base, b"data")
        self.assertEqual(target, cache_gc.store(self.base, b"data"))
        marker = target.parent / "harness-owner.json"
        marker.write_bytes(b"{}")
        self.assertEqual("unavailable", cache_gc.auto_clean(self.base)["status"])
        marker.unlink()
        with self.assertRaises(HarnessError):
            cache_gc.store(self.base, b"test")
        self.assertTrue(target.exists())

    def test_gc_refuses_retargeted_or_missing_store(self):
        missing = self.base / "missing"
        self.assertEqual(0, cache_gc.auto_clean(missing)["removed"])
        self.assertFalse(missing.exists())
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(self.source), str(self.base / "cache"))
        else:
            (self.base / "cache").symlink_to(self.source, target_is_directory=True)
        self.assertEqual("unavailable", cache_gc.auto_clean(self.base)["status"])
        self.assertFalse((self.source / "harness-v2").exists())
