"""Regression cases for bounded I/O, strict replay and immutable projections."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_harness import file_io, runner, strict_yaml
from agent_harness.core import HarnessError
from agent_harness.supervisor_store import SupervisorStore, _canonical, _digest


class ReadTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "input"

    def test_hash_streams_both_passes_and_enforces_exact_limit(self):
        self.assertIsNone(file_io.hash_regular_file(self.path, missing_ok=True))
        for raw in (b"", b"x" * (file_io._BLOCK * 3 + 17)):
            self.path.write_bytes(raw)
            sizes = []
            read = os.read

            def traced(fd, limit):
                chunk = read(fd, limit)
                sizes.append(len(chunk))
                return chunk

            with patch.object(os, "read", traced):
                actual = file_io.hash_regular_file(self.path, len(raw))
            self.assertEqual(actual, hashlib.sha256(raw).hexdigest())
            self.assertEqual(sum(sizes), 2 * len(raw))
            self.assertLessEqual(max(sizes), file_io._BLOCK)
        with self.assertRaises(file_io.FileReadError):
            file_io.hash_regular_file(self.path, len(raw) - 1)

    def test_short_reads_return_bytes_and_second_pass_detects_mutation(self):
        read, seek = os.read, os.lseek
        for reader in file_io.read_regular_file, file_io.hash_regular_file:
            self.path.write_bytes(b"abcdefghij")
            with patch.object(os, "read", lambda fd, limit: read(fd, min(3, limit))):
                value = reader(self.path)
                if reader is file_io.read_regular_file:
                    self.assertIs(type(value), bytes)
                    self.assertEqual(value, b"abcdefghij")
                else:
                    self.assertEqual(value, hashlib.sha256(b"abcdefghij").hexdigest())

            def tamper(fd, position, whence):
                self.path.write_bytes(b"abcdefghik")
                return seek(fd, position, whence)

            with patch.object(os, "lseek", tamper), patch.object(file_io, "_stamp", return_value=()):
                with self.assertRaisesRegex(file_io.FileReadError, "content verification"):
                    reader(self.path)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = SupervisorStore(folder.name)
        self.path = self.store.path("journal/events.jsonl")

    def test_cache_is_private_and_validates_only_new_rows_after_fresh_read(self):
        self.store.append_event({"kind": "progress", "items": [{"n": 1}]})
        first = self.store.events()
        first[0]["payload"]["items"][0]["n"] = 2
        with patch.object(strict_yaml, "loads", wraps=strict_yaml.loads) as loads:
            self.assertEqual(self.store.events()[0]["payload"]["items"][0]["n"], 1)
            self.store.append_event({"kind": "progress", "n": 3})
            self.assertEqual(len(self.store.events()), 2)
            self.assertEqual(sum(c.kwargs.get("json_line", False) for c in loads.call_args_list), 1)
        before = self.path.stat()
        self.path.write_bytes(self.path.read_bytes().replace(b'"n":1', b'"n":9'))
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(HarnessError, "hash chain"):
            self.store.events()

    def test_external_replacement_and_oversized_cache_require_full_validation(self):
        self.store.append_event({"kind": "progress"})
        self.store.events()
        original = self.path.read_bytes()
        replacement = self.path.with_suffix(".new")
        replacement.write_bytes(original)
        replacement.replace(self.path)
        with patch.object(self.store, "_decode_events", wraps=self.store._decode_events) as decode:
            with patch("agent_harness.supervisor_store._REPLAY_BYTES", 1):
                self.store.events()
                self.store.events()
            self.assertEqual(decode.call_count, 2)

    def test_changed_schema_and_torn_suffix_cannot_hit_validated_prefix(self):
        self.store.append_event({"kind": "progress"})
        self.store.events()
        with patch("agent_harness.supervisor_store.JOURNAL_READ_SCHEMA", False):
            with self.assertRaisesRegex(HarnessError, "Corrupt journal record"):
                self.store.events()
        self.path.write_bytes(self.path.read_bytes() + b'{"partial":')
        with self.assertRaisesRegex(HarnessError, "Torn"):
            self.store.events()

    def test_strict_json_only_no_yaml_fallback_even_with_matching_hash(self):
        row = self.store.append_event({"kind": "progress", "n": 1})
        raw = self.path.read_bytes()
        self.assertEqual(SupervisorStore._decode_events(raw.replace(b"\n", b"\r\n")), [row])
        for bad in (b'"n":1,"n":1', b'"n":1,"\\u006e":1', b'"n":1,', b'n: 1',
                    b'"n":NaN', b'"n":1e9999', b'"n":Infinity', b'"n":!!int 1', b'"n":"\\ud800"'):
            with self.subTest(bad=bad), self.assertRaisesRegex(HarnessError, "Corrupt journal record"):
                SupervisorStore._decode_events(raw.replace(b'"n":1', bad))
        for change in ({"new_field": 2}, {"timestamp": "no"}, {"schema_version": True}, {"sequence": True},
                       {"payload": {"<<": "x"}}, {"payload": {"s": "x" * (strict_yaml.MAX_STRING + 1)}}):
            revised = {**row, **change}
            revised.pop("hash")
            revised["hash"] = _digest(revised)
            with self.subTest(key=next(iter(change))), self.assertRaises(HarnessError):
                SupervisorStore._decode_events(_canonical(revised) + b"\n")

    def test_node_and_lexical_depth_limits_apply_to_json(self):
        for value in (b"[" * 49 + b"]" * 49, b"[0" + b",0" * strict_yaml.MAX_NODES + b"]"):
            with self.assertRaises(strict_yaml.StrictYAMLError):
                strict_yaml.loads(value, json_line=True)

    def test_checkpoint_projection_reread_and_immutable_comparison(self):
        self.store.commit({"n": 1}, "initial")
        self.store.recover(read_only=True)["state"]["n"] = 99
        path = self.store.path("checkpoints/000001.yaml")
        with patch.object(strict_yaml, "loads", wraps=strict_yaml.loads) as loads:
            self.assertEqual(self.store.recover(read_only=True)["state"], {"n": 1})
            self.assertNotIn(path.read_bytes(), [c.args[0] for c in loads.call_args_list])
        raw, before = path.read_bytes(), path.stat()
        self.assertIn(b"  n: 1", raw)
        path.write_bytes(raw.replace(b"  n: 1", b"  n: 2"))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(HarnessError, "Immutable checkpoint"):
            self.store.recover(read_only=True)

    def test_projection_proof_includes_schema_and_expected_value(self):
        raw = json.dumps({"n": 1}).encode()
        self.assertTrue(self.store.projection_matches(raw, {"n": 1}, True))
        self.assertFalse(self.store.projection_matches(raw, {"n": True}, True))
        with self.assertRaises(strict_yaml.StrictYAMLError):
            self.store.projection_matches(raw, {"n": 1}, False)


class CaptureTests(unittest.TestCase):
    def capture(self, code, timeout=5):
        return runner._contained_capture([sys.executable, "-B", "-c", code], max_bytes=32768, timeout=timeout)

    def test_exact_limit_for_both_pipes_and_nonzero_exit(self):
        result = self.capture("import os; os.write(2,b'e'*32768); os.write(1,b'o'*32768); raise SystemExit(7)")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, b"o"*32768, b"e"*32768))

    def test_one_excess_byte_aborts_live_process_without_partial_result(self):
        for pipe in (1, 2):
            with self.subTest(pipe=pipe), self.assertRaises(runner.CaptureLimitExceeded):
                self.capture(f"import os,time; os.write({pipe},b'x'*32769); time.sleep(20)")

    def test_timeout_remains_distinct_from_overflow(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.capture("import time; time.sleep(20)", timeout=.1)


if __name__ == "__main__":
    unittest.main()
