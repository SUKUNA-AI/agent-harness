from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_harness import native_session
from agent_harness.core import HarnessError, now
from agent_harness.execution_ledger import Ledger
from agent_harness.memory import Memory, SHORT_SCHEMA, typed_reference
from agent_harness.receipt_identity import seal
from agent_harness.strict_yaml import dump, load


class Memory181Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        (self.root / "sample.py").write_text("value = 1\n", encoding="utf-8")
        self.state = self.base / "state"
        self.current = native_session.current_provenance(self.root)
        self.memory = Memory(self.state / "memory", self.current["repository_identity"], enabled=True)

    def start(self):
        return native_session.session_packet(self.state, root=self.root, goal="Review sample")["required"]["session"]

    def checkpoint_path(self, identifier):
        return self.memory.root / "short_term" / (identifier + ".yaml")

    def request(self, identifier, **fields):
        return native_session.session_packet(self.state, session=identifier, note="Reviewed sample", next_step="Continue", **fields)

    def supersede(self, fact):
        return self.memory.record_semantic({"schema_version": 1, "id": "superseding",
            "repository_identity": self.current["repository_identity"], "document": "decisions", "claim": "Sample retired",
            "source": "fixture", "actor": "test", "confidence": "hypothesis", "last_checked": now(),
            "provenance": self.current, "validity_status": "valid", "relations": [],
            "supersedes": typed_reference(self.current["repository_identity"], "fact", fact)})

    def test_incomplete_supersession_inventory_cannot_promote_or_replay(self):
        identifier = self.start()
        fact = self.memory.record_file_fact(self.root, "sample.py", record_id="sample-fact")
        def recall():
            return self.memory.recall("sample", self.current, optional=True)

        self.assertEqual([row["id"] for row in recall()["verified_facts"]], [fact["id"]])
        initial = self.request(identifier, operation_id="valid")
        self.assertEqual(self.request(identifier, operation_id="valid"), initial)

        semantic = self.supersede(fact)
        path = self.memory.root / "semantic" / "superseding.yaml"
        original = path.read_bytes()
        complete = recall()
        self.assertEqual(complete["verified_facts"], [])
        self.assertIn({"id": fact["id"], "status": "superseded"}, complete["stale_items"])
        self.assertTrue(all(scan["complete"] for scan in complete["scan_metrics"]))

        for problem in ("invalid", "oversized"):
            with self.subTest(problem=problem):
                if problem == "invalid":
                    dump(path, {**semantic, "confidence": "invalid"})
                else:
                    path.write_bytes(original + b"\n#" + b"x" * self.memory.scan_limits["max_record_bytes"])
                partial = recall()
                self.assertEqual(partial["verified_facts"], [])
                self.assertFalse(next(scan for scan in partial["scan_metrics"] if scan["kind"] == "semantic")["complete"])
                self.assertIn({"id": fact["id"], "status": "needs_revalidation"}, partial["stale_items"])
                before = self.checkpoint_path(identifier).read_bytes()
                with self.assertRaisesRegex(HarnessError, "context proof incomplete on replay"):
                    self.request(identifier, operation_id="valid")
                self.assertEqual(self.checkpoint_path(identifier).read_bytes(), before)

        incomplete = self.request(identifier, operation_id="incomplete")
        path.write_bytes(original)
        self.assertEqual(json.loads(native_session.packet_path(incomplete, "raw_pointer").read_bytes())["memory"]["verified_facts"], [])
        with self.assertRaisesRegex(HarnessError, "original context proof unavailable"):
            self.request(identifier, operation_id="incomplete")

    def assert_unavailable_inventory_blocks_recall_and_replay(self, identifier):
        partial = self.memory.recall("sample", self.current, optional=True)
        self.assertEqual(partial["verified_facts"], [])
        self.assertFalse(next(scan for scan in partial["scan_metrics"] if scan["kind"] == "semantic")["complete"])
        self.assertIn({"kind": "semantic", "reason": "inventory_unavailable", "complete": False}, partial["diagnostics"])
        with self.assertRaises(OSError):
            self.memory.recall("sample", self.current)
        with self.assertRaisesRegex(HarnessError, "context proof incomplete on replay"):
            self.request(identifier, operation_id="valid")

    def test_inventory_errors_opening_and_iterating_block_recall_and_replay(self):
        identifier = self.start()
        fact = self.memory.record_file_fact(self.root, "sample.py", record_id="sample-fact")
        self.supersede(fact)
        original = self.request(identifier, operation_id="valid")
        directory = self.memory.root / "semantic"
        scandir = os.scandir

        @contextmanager
        def partial_entries():
            def failing_iterator():
                yield SimpleNamespace(name="ignored.txt")
                raise OSError("semantic inventory iteration failed")

            yield failing_iterator()

        for stage in ("open", "iterate"):
            def failed_scan(path):
                if path == directory or path == str(directory):
                    if stage == "open":
                        raise PermissionError("semantic inventory access denied")
                    return partial_entries()
                return scandir(path)

            with self.subTest(stage=stage), patch("agent_harness.memory.os.scandir", side_effect=failed_scan):
                self.assert_unavailable_inventory_blocks_recall_and_replay(identifier)
        self.assertEqual(self.request(identifier, operation_id="valid"), original)

    def test_file_in_place_of_memory_directory_blocks_recall_and_replay(self):
        identifier = self.start()
        fact = self.memory.record_file_fact(self.root, "sample.py", record_id="sample-fact")
        self.supersede(fact)
        original = self.request(identifier, operation_id="valid")
        directory = self.memory.root / "semantic"
        saved = directory.with_name("semantic-saved")
        directory.rename(saved)
        try:
            directory.write_text("Wrong object type\n", encoding="utf-8")
            self.assert_unavailable_inventory_blocks_recall_and_replay(identifier)
        finally:
            directory.unlink(missing_ok=True)
            saved.rename(directory)
        self.assertEqual(self.request(identifier, operation_id="valid"), original)

    def test_foreign_checkpoint_changed_during_commit_cannot_validate_stale_replay(self):
        owner, foreign = self.start(), self.start()
        native_session.session_packet(self.state, session=foreign, note="Foreign checkpoint A", next_step="Continue")
        original_persist = native_session.persist

        def mutate_after_read(path, value, **kwargs):
            if path.parent.name == owner and path.name.startswith("packet-"):
                native_session.session_packet(self.state, session=foreign, note="Foreign checkpoint B", next_step="Continue")
            return original_persist(path, value, **kwargs)

        with patch.object(native_session, "persist", side_effect=mutate_after_read):
            packet = self.request(owner, operation_id="race")
        raw = json.loads(native_session.packet_path(packet, "raw_pointer").read_bytes())
        self.assertIn("Foreign checkpoint A", json.dumps(raw["previous_short_term"]))
        self.assertEqual(load(self.checkpoint_path(foreign), SHORT_SCHEMA)["checkpoint"], "Foreign checkpoint B")
        with self.assertRaisesRegex(HarnessError, "context proof changed"):
            self.request(owner, operation_id="race")

        fresh = self.request(owner, operation_id="fresh")
        self.assertEqual(self.request(owner, operation_id="fresh"), fresh)

    def test_ledger_change_during_commit_cannot_validate_stale_replay(self):
        owner = self.start()
        directory = self.state / "native-sessions" / owner
        ledger = Ledger(directory, self.current["repository_identity"], task_id="native-session")
        original_persist = native_session.persist

        def append_after_read(path, value, **kwargs):
            if path.parent == directory and path.name == "pending-generation.json":
                ledger.append("decision", {"reason": "Arrived while publishing"}, self.current)
            return original_persist(path, value, **kwargs)

        with patch.object(native_session, "persist", side_effect=append_after_read):
            self.request(owner, operation_id="ledger-race")
        with self.assertRaisesRegex(HarnessError, "context proof changed"):
            self.request(owner, operation_id="ledger-race")

    def test_receipt_without_original_ledger_proof_is_preserved_and_unreplayable(self):
        owner = self.start()
        self.request(owner, operation_id="legacy-proof")
        path = self.state / "native-sessions" / owner / "operation-legacy-proof.yaml"
        receipt = load(path)
        receipt["input_refs"] = [ref for ref in receipt["input_refs"] if ref["kind"] != "ledger_event"]
        seal(receipt)
        dump(path, receipt)
        saved = path.read_bytes()
        with self.assertRaisesRegex(HarnessError, "original context proof unavailable"):
            self.request(owner, operation_id="legacy-proof")
        self.assertEqual(path.read_bytes(), saved)

    def test_invalid_evidence_path_leaves_no_pending_generation_and_can_retry(self):
        directory = self.base
        while len(str(directory)) < 380:
            directory /= "d" * 80
            directory.mkdir()
        prefix = "e" * (511 - len(str(directory)))
        good, bad = directory / prefix, directory / (prefix + "e")
        for expected, path in ((512, good), (513, bad)):
            self.assertEqual(len(str(path)), expected)
            path.write_text("Test evidence\n", encoding="utf-8")
        owner = self.start()
        directory = self.state / "native-sessions" / owner
        before = {path.name: path.read_bytes() for path in directory.glob("*.json")}
        with self.assertRaises((HarnessError, ValueError)) as rejected:
            self.request(owner, evidence=bad, operation_id="retry")
        self.assertEqual({path.name: path.read_bytes() for path in directory.glob("*.json")}, before)
        self.assertIn("evidence path length must be 1..512", str(rejected.exception))
        packet = self.request(owner, evidence=good, operation_id="retry")
        self.assertEqual(load(self.checkpoint_path(owner), SHORT_SCHEMA)["evidence_refs"][0]["path"], str(good))
        self.assertEqual(self.request(owner, evidence=good, operation_id="retry"), packet)

    def test_registered_reference_must_validate_before_publication(self):
        owner = self.start()
        directory = self.state / "native-sessions" / owner
        evidence = self.base / "receipt.txt"
        evidence.write_bytes(b"test evidence\n")
        invalid = {"id": "x" * 513, "path": str(evidence), "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}
        before = {path.name: path.read_bytes() for path in directory.glob("*.json")}
        with patch.object(Memory, "reference_for_evidence", return_value=invalid):
            with self.assertRaisesRegex(ValueError, "string length limit"):
                self.request(owner, evidence=evidence)
        self.assertEqual({path.name: path.read_bytes() for path in directory.glob("*.json")}, before)
        self.request(owner, evidence=evidence)

    def test_explicit_root_agent_does_not_open_legacy_root_session(self):
        runtime = "runtime-001"
        legacy = "native-" + hashlib.sha256((runtime + "\0root\0" + str(self.root)).encode()).hexdigest()[:32]
        native_session.session_packet(self.state, root=self.root, session=legacy, goal="Legacy root goal")
        self.request(legacy)
        saved = self.checkpoint_path(legacy).read_bytes()
        event = {"hook_event_name": "SessionStart", "session_id": runtime, "source": "resume",
                 "cwd": str(self.root), "event_id": "delivery-001"}
        child = native_session.hook_packet(self.state, {**event, "agent_id": "root", "agent_type": "child"})
        root = native_session.hook_packet(self.state, event)
        self.assertEqual(root["required"]["session"], legacy)
        self.assertEqual(root["required"]["goal"], "Legacy root goal")
        self.assertNotEqual(child["required"]["session"], legacy)
        self.assertEqual(child["required"]["goal"], native_session.HOOK_GOAL)
        self.assertEqual(self.checkpoint_path(legacy).read_bytes(), saved)
        observed = self.state / "native-observations" / self.current["repository_identity"]
        rows = [load(path) for path in observed.glob("observed-*.yaml")]
        self.assertEqual({row["agent_id"] for row in rows}, {None, "root"})
        self.assertEqual(len({row["namespace"] for row in rows}), 2)

    def test_unambiguous_legacy_agent_session_still_resumes(self):
        identity = ("runtime-002", "worker-001", str(self.root))
        legacy = "native-" + hashlib.sha256("\0".join(identity).encode()).hexdigest()[:32]
        native_session.session_packet(self.state, root=self.root, session=legacy, goal="Legacy worker goal")
        packet = native_session.hook_packet(self.state, {"hook_event_name": "SessionStart", "source": "resume",
            "session_id": identity[0], "agent_id": identity[1], "cwd": identity[2], "agent_type": "child"})
        self.assertEqual(packet["required"]["session"], legacy)
        self.assertEqual(packet["required"]["goal"], "Legacy worker goal")
