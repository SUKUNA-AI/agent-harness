"""Synthetic input only. Never opens a real transcript, service or Codex session."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_harness import native_observability as observer
from agent_harness import native_session as session
from agent_harness.core import HarnessError
from agent_harness.memory import Memory
from agent_harness.observation_index import INDEX
from agent_harness.strict_yaml import dump, load


class EventIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.state = self.base / "state"
        self.root = self.base / "пример"
        self.root.mkdir()

    def event(self, name="PostModelRequest", **extra):
        return {"session_id": "ex-parent", "cwd": str(self.root), "hook_event_name": name, **extra}

    def observe(self, **extra):
        return observer.observe(self.state, self.event(**extra))

    def test_wire_status_retries_and_model_switch_never_infer_totals(self):
        private = "private-text-must-not-leak"
        for name in observer.EVENT_HOOKS:
            session.event_hook(self.state, self.event(name, agent_id="child", agent_type="explorer",
                model="fixture-v1", status="failed", token_usage={"input_tokens": 23, "output_tokens": 4,
                "noise": private}, error=private, prompt=private, transcript_path=private, last_assistant_message=private))
        for status in ("cancelled", "completed"):
            self.observe(agent_id="child", agent_type="explorer", status=status, model="fixture-v2",
                         token_usage=None, turn_id="same")
        report = observer.usage(self.root, self.state)
        self.assertEqual(report["source"], "sqlite_cache")
        self.assertEqual(report["event_counts"]["PostModelRequest"], 3)
        self.assertEqual(report["request_outcomes"], {"completed": 1, "failed": 1, "cancelled": 1})
        self.assertEqual(report["model_changes"], 1)
        self.assertEqual(report["model"]["observed"], "fixture-v2")
        self.assertEqual(report["usage_unreconciled"], {"input_tokens": 23, "output_tokens": 4})
        self.assertEqual(report["usage_observed"], {})
        self.assertIsNone(report["authoritative_usage"])
        self.assertEqual(report["verification"], "UNKNOWN")
        self.assertEqual(report["usage_coverage"], "unknown")
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(private.encode(), path.read_bytes())

    def test_cache_hit_reads_only_tip_and_query_never_writes_or_reads_yaml(self):
        self.assertEqual(observer.usage(self.root, self.state)["registered_events"], 0)
        self.assertFalse(self.state.exists())
        for i in range(3):
            self.observe(event_id=f"delivery{i}")
        with patch.object(observer, "_read", wraps=observer._read) as tracking:
            self.observe(event_id="new")
            self.assertEqual(tracking.call_count, 1)
            files = {path: path.stat().st_mtime_ns for path in self.state.rglob("*")}
            self.assertEqual(observer.usage(self.root, self.state)["registered_events"], 4)
            self.assertEqual(tracking.call_count, 1)
            self.assertEqual(files, {path: path.stat().st_mtime_ns for path in self.state.rglob("*")})
            self.assertEqual(observer.status(self.state, self.root)["invalid_records"], 0)
            self.assertEqual(tracking.call_count, 5)

    def test_deleted_stale_corrupt_cache_and_interrupted_append_recover_from_originals(self):
        first = Path(self.observe(event_id="fixed")["path"])
        index = first.with_name(INDEX)
        # 1.7-style block YAML and no index are legitimate pre-upgrade inputs.
        dump(first, load(first, observer.OBSERVER_SCHEMA))
        original = first.read_bytes()
        index.unlink()
        self.assertEqual(observer.usage(self.root, self.state)["source"], "yaml")
        self.assertFalse(index.exists())
        self.observe()
        index.write_bytes(b"not sqlite")
        self.assertEqual(observer.usage(self.root, self.state)["registered_events"], 2)
        self.assertEqual(index.read_bytes(), b"not sqlite")
        self.observe()
        with closing(sqlite3.connect(index)) as db, db:
            db.execute("UPDATE events SET checksum='damaged' WHERE generation=1")
        self.assertEqual(observer.usage(self.root, self.state)["source"], "yaml")
        with patch.object(observer.observation_index, "append", return_value=False):
            self.assertFalse(self.observe()["indexed"])
        self.assertEqual(observer.usage(self.root, self.state)["registered_events"], 4)
        self.observe()
        report = observer.usage(self.root, self.state)
        self.assertEqual((report["source"], report["as_of_generation"]), ("sqlite_cache", 5))
        self.assertEqual(first.read_bytes(), original)
        self.assertTrue(self.observe(event_id="fixed")["idempotent"])
        first.write_text("invalid: [", encoding="utf-8")
        self.assertEqual(observer.usage(self.root, self.state)["invalid_records"], 1)
        with self.assertRaises((ValueError, HarnessError)):
            self.observe()

    def test_hardlinked_index_is_not_opened_for_writes(self):
        index = Path(self.observe()["path"]).with_name(INDEX)
        other = self.base / "other"
        other.write_bytes(b"private external bytes")
        index.unlink()
        try:
            os.link(other, index)
        except OSError:
            self.skipTest("Hard links unavailable in fixture")
        self.assertFalse(self.observe()["indexed"])
        self.assertEqual(other.read_bytes(), b"private external bytes")
        self.assertEqual(observer.usage(self.root, self.state)["source"], "yaml")

    def test_auto_note_keeps_manual_checkpoint_and_discards_empty_bootstraps(self):
        start = session.hook_packet(self.state, self.event("SessionStart", source="startup"))
        identifier = start["required"]["session"]
        resumed = session.hook_packet(self.state, self.event("SessionStart", source="resume"))
        raw = json.loads(session.packet_path(resumed, "raw_pointer").read_bytes())
        self.assertEqual(raw["previous_short_term"], [])
        self.assertNotIn("automatic_checkpoint", session.event_hook(self.state, self.event("Stop")))
        session.session_packet(self.state, session=identifier, note="Manual note", next_step="Continue tests")
        own = next(self.state.rglob(identifier + ".yaml"))
        before = own.read_bytes()
        self.observe(status="failed", model="fixture")
        saved = session.event_hook(self.state, self.event("PreCompact"))
        self.assertIn("automatic_checkpoint", saved)
        self.assertNotIn("automatic_checkpoint", session.event_hook(self.state, self.event("SubagentStop", agent_id="other")))
        self.assertEqual(before, own.read_bytes())
        after = session.hook_packet(self.state, self.event("SessionStart", source="compact"))
        raw = json.loads(session.packet_path(after, "raw_pointer").read_bytes())
        notes = raw["previous_short_term"]
        self.assertIn("Manual note", str(notes))
        self.assertIn("fixture", str(notes))
        self.assertIn("failed", str(notes))
        self.assertNotIn("started", str(notes))
        self.assertEqual(len(list(self.state.rglob("auto-*.yaml"))), 1)
        self.assertTrue(all(note["payload"]["source_validity"] == "unverified" for note in notes))

    def test_unknown_bootstrap_memory_counts_without_opening_assertions(self):
        current = session.current_provenance(self.root)
        memory = Memory(self.state / "memory", current["repository_identity"], enabled=True)
        (memory.root / "semantic").mkdir()
        (memory.root / "semantic" / "unknown.yaml").write_text("bad: [")
        with patch.object(Memory, "_records", side_effect=AssertionError("unexpected full scan")):
            recalled = memory.bootstrap("task", current)
        self.assertEqual(recalled["verified_facts"], [])
        self.assertEqual(recalled["stale_memory_prevented"], 1)
        self.assertTrue(all(metric["verification"] == "UNKNOWN" for metric in recalled["scan_metrics"]))

    def test_passive_cli_does_not_block_or_echo_invalid_deliveries(self):
        tool = Path(__file__).resolve().parents[1] / "tools/session.py"
        def run(raw):
            return subprocess.run([sys.executable, "-B", str(tool), "--state", str(self.state), "event-hook"],
                                  input=raw, capture_output=True, timeout=30)
        for raw in (b'{"private":"not-for-log"', b'{"a":1,"a":"not-for-log"}', b"x" * 65537):
            result = run(raw)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
            self.assertNotIn(b"not-for-log", result.stderr)
        self.assertFalse(self.state.exists())
        result = run(json.dumps(self.event("PostModelRequest", status="completed", model="fixture")).encode())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {})
        self.assertEqual(observer.usage(self.root, self.state)["registered_events"], 1)


if __name__ == "__main__":
    unittest.main()
