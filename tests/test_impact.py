"""Focused regressions for bounded, source-bound impact navigation."""
from contextlib import redirect_stdout, redirect_stderr
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_harness import file_io, impact
from agent_harness.core import HarnessError, canonical
from agent_harness.impact import analyze
from agent_harness.repomap_queries import query_repository, impact_dispatch


class ImpactTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        self.cache = self.base / "private"
        self.repo.mkdir()
        self.write("auth.py", "import base\ndef authorize(): pass\n")
        self.write("base.py", "class Base: pass\n")
        self.write("client.py", "import auth\n")
        self.write("tests/test_client.py", "import client\n")
        self.write("tests/test_security.py", "from auth import authorize\n")

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def lookup(self, **kwargs):
        return analyze(self.repo, changed=["auth.py"], **kwargs)

    def test_graph_and_cli(self):
        self.write("base.rs", "fn different() {}\n")
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(0, impact_dispatch(["--root", str(self.repo), "--changed", "auth.py"]))
        value = json.loads(output.getvalue())
        self.assertFalse(value["partial"])
        self.assertEqual([("tests/test_security.py", "import_name"), ("tests/test_client.py", "indirect_import")],
                         [(item["file"], item["reason"]) for item in value["tests"]])
        self.assertEqual(["base.py"], [r["file"] for r in value["dependencies"]])
        self.assertEqual(["client.py"], [r["file"] for r in value["dependents"]])
        self.assertEqual("disabled", value["cache"]["status"])
        self.assertNotIn("authorize", output.getvalue())

    def test_cache_hit_invalidation_same_size_same_mtime_and_deletion(self):
        cold = self.lookup(cache_dir=self.cache)
        self.assertEqual(5, cold["cache"]["parsed"])
        db = next(self.cache.glob("*.sqlite3"))
        initial = db.read_bytes()
        self.assertNotIn(b"authorize", initial)
        self.assertNotIn(b"client.py", initial)
        with patch.object(impact, "_extract", side_effect=AssertionError("unexpected rebuild")):
            hot = self.lookup(cache_dir=self.cache)
        self.assertEqual(initial, db.read_bytes())
        self.assertEqual(5, hot["cache"]["hits"])
        self.assertEqual(cold["snapshot_id"], hot["snapshot_id"])
        self.assertEqual(cold["tests"], hot["tests"])
        old = (self.repo / "client.py").stat()
        path = self.write("client.py", "import base\n")
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        update = self.lookup(cache_dir=self.cache)
        self.assertEqual(1, update["cache"]["parsed"])
        self.assertEqual(4, update["cache"]["hits"])
        self.assertNotEqual(cold["snapshot_id"], update["snapshot_id"])
        self.assertEqual(1, len(update["tests"]))
        self.assertFalse(update["dependents"])
        (self.repo / "base.py").unlink()
        self.assertFalse(self.lookup(cache_dir=self.cache)["dependencies"])
        with sqlite3.connect(db) as connection:
            self.assertEqual((4,), connection.execute("SELECT COUNT(*) FROM facts").fetchone())
        connection.close()

    def test_cache_corrupt_record_lock_and_scoped_clear(self):
        self.lookup(cache_dir=self.cache)
        db = next(self.cache.glob("*.sqlite3"))
        with sqlite3.connect(db) as connection:
            connection.execute("UPDATE facts SET payload=? WHERE rowid=1", (b"[]",))
        connection.close()
        self.assertEqual(1, self.lookup(cache_dir=self.cache)["cache"]["parsed"])
        unrelated = self.cache / "ignored.sqlite3"
        unrelated.write_bytes(b"untouched")
        lock = db.with_name(db.name + ".lock")
        lock.touch()
        with self.assertRaisesRegex(HarnessError, "locked"):
            analyze(self.repo, clear_cache=True, cache_dir=self.cache)
        self.assertTrue(db.exists())
        self.assertTrue(lock.exists())
        lock.unlink()
        self.assertTrue(analyze(self.repo, clear_cache=True, cache_dir=self.cache)["cleared"])
        self.assertFalse(db.exists())
        self.assertEqual(b"untouched", unrelated.read_bytes())
        self.assertFalse(analyze(self.repo, clear_cache=True, cache_dir=self.cache)["cleared"])

    def test_no_cache_inside_checkout_or_alteration_of_unowned_database(self):
        with self.assertRaises(HarnessError):
            self.lookup(cache_dir=self.repo / "cache")
        self.assertFalse((self.repo / "cache").exists())
        self.lookup(cache_dir=self.cache)
        db = next(self.cache.glob("*.sqlite3"))
        for raw in (b"not sqlite", b""):
            db.write_bytes(raw)
            with redirect_stderr(StringIO()):
                self.assertEqual(2, impact_dispatch(["--root", str(self.repo), "--cache-dir", str(self.cache),
                                                     "--clear-cache"]))
            self.assertEqual(raw, db.read_bytes())

    def test_reject_stale_snapshot_before_publishing(self):
        original = impact._rank

        def race(*args):
            self.write("client.py", "import base\n")
            return original(*args)

        with patch.object(impact, "_rank", side_effect=race), self.assertRaisesRegex(HarnessError, "changed"):
            self.lookup(cache_dir=self.cache)
        self.assertFalse(list(self.cache.iterdir()))

    def test_recheck_environment_even_on_warm_cache(self):
        marker = "MarkerForImpactSafety"
        self.write("secret.py", "import auth\n# " + marker + "\n")
        self.assertEqual(2, len(self.lookup(cache_dir=self.cache)["dependents"]))
        key = "TEST_IMPACT_SECRET_" + self.base.name
        os.environ[key] = marker
        try:
            result = self.lookup(cache_dir=self.cache)
            legacy = query_repository(self.repo, "change-impact", changed=["auth.py"])
        finally:
            del os.environ[key]
        self.assertTrue(result["partial"])
        self.assertIn("source_safety_filter", result["reasons"])
        self.assertEqual(1, len(result["dependents"]))
        self.assertNotIn(marker, json.dumps(result))
        self.assertNotIn(marker, json.dumps(legacy))
        self.assertFalse(legacy["results_complete"])
        self.assertIn("source_safety_filter", legacy["truncation_reasons"])
        self.assertIsNone(legacy["total_results"])
        self.assertNotIn(marker.encode(), next(self.cache.glob("*.sqlite3")).read_bytes())

    def test_limits_and_skipped_sources(self):
        self.write("large.py", "x" * 262145)
        self.write("invalid.py", "").write_bytes(b"\xff")
        self.write(".env.py", "import auth\n")
        self.write("bad.py", "from auth import (\n")
        for idx in range(50):
            self.write(f"tests/test_auth_{idx}.py", "import auth\n")
        result = self.lookup(max_bytes=2048)
        self.assertLessEqual(len(canonical(result)) + 2, 2048)
        self.assertTrue(result["partial"])
        self.assertTrue({"path_filter", "syntax_fallback", "source_byte_bound",
                         "output_byte_cap", "source_encoding_unavailable"} <= set(result["reasons"]))
        self.assertGreater(result["observed"]["tests"], len(result["tests"]))
        self.assertTrue(all(result[kind] for kind in ("tests", "delta", "dependents", "dependencies")))

    def test_native_final_hash_mismatch(self):
        def changed(paths, *, max_bytes):
            self.assertTrue(all(path.is_absolute() for path in paths))
            self.assertLessEqual(len(paths), 256)
            return [{"path": str(path), "sha256": hashlib.sha256(b"stale").hexdigest(),
                     "bytes": path.stat().st_size} for path in paths]

        with patch.object(impact.native, "_mode", return_value="native"), \
                patch.object(impact.native, "hash_files", changed):
            with self.assertRaisesRegex(HarnessError, "changed"):
                self.lookup(cache_dir=self.cache)

    def test_grouped_final_hash_rechecks_each_sibling_and_validates_bytes(self):
        seen = []

        def changed(group, *, max_bytes):
            self.assertEqual(len({p.parent for p in group}), 1)
            self.assertEqual(max_bytes, 262144)
            seen.extend(path.name for path in group)
            return [{"path": str(path), "sha256": "0" * 64, "bytes": path.stat().st_size} for path in group]

        mode = "auto" if os.name == "nt" else "python"
        with patch.object(impact.native, "_mode", return_value=mode), \
                patch.object(impact.native, "find_binary", return_value=None) as verify, \
                patch.object(file_io, "hash_regular_siblings", side_effect=changed), \
                patch.object(impact.native, "hash_files", side_effect=AssertionError("unexpected dispatch")):
            with self.assertRaisesRegex(HarnessError, "changed"):
                self.lookup(cache_dir=self.cache)
        self.assertCountEqual(seen, ["auth.py", "base.py", "client.py", "test_client.py", "test_security.py"])
        if mode == "auto":
            verify.assert_called_once_with()
        self.assertFalse(list(self.cache.iterdir()))

    def test_no_retry_after_native_refusal(self):
        with patch.object(impact.native, "_mode", return_value="native"), \
                patch.object(impact.native, "hash_files", side_effect=HarnessError("refused")), \
                patch.object(file_io, "hash_regular_siblings", side_effect=AssertionError("fallback")):
            with self.assertRaisesRegex(HarnessError, "refused"):
                self.lookup(cache_dir=self.cache)
        self.assertFalse(list(self.cache.iterdir()))

    @unittest.skipUnless(shutil.which("git"), "Git not installed")
    def test_since_commit_and_worktree_delta(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.repo), *args]).decode().strip()

        git("init", "-q")
        self.write(".gitignore", "tests/test_security.py\nignored.py\n")
        git("add", ".")
        git("add", "-f", "tests/test_security.py")
        git("-c", "user.name=Harness", "-c", "user.email=harness@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        (self.repo / "base.py").unlink()
        self.write("auth.py", "import other\n")
        self.write("ignored.py", "import auth\n")
        self.write("other.py", "pass\n")
        git("add", "auth.py")
        result = analyze(self.repo, since="HEAD")
        self.assertEqual(base, result["since"])
        self.assertEqual({"auth.py": "modified", "base.py": "deleted", "other.py": "untracked"},
                         {r["file"]: r["status"] for r in result["delta"]})
        self.assertIn("tests/test_security.py", {r["file"] for r in result["tests"]})
        self.assertNotIn("ignored.py", json.dumps(result))
        with self.assertRaises(HarnessError):
            analyze(self.repo, since="--help")
        with self.assertRaises(HarnessError):
            analyze(self.repo, since="HEAD", changed=["auth.py"])

    @unittest.skipUnless(shutil.which("rg"), "rg not installed")
    def test_single_rg_batch_and_fallback_for_multiple_symbols(self):
        self.write("auth.py", "def alpha(): pass\ndef beta(): pass\n")
        self.write("other.py", "alpha()\nbeta()\n")
        original = subprocess.run
        with patch("agent_harness.repomap_queries.subprocess.run", wraps=original) as run:
            rg = query_repository(self.repo, "change-impact", changed=["auth.py"])
        self.assertEqual(1, sum("--no-config" in call.args[0] for call in run.call_args_list))
        with patch("agent_harness.repomap_queries.shutil.which", return_value=None):
            python = query_repository(self.repo, "change-impact", changed=["auth.py"])
        self.assertEqual(rg["results"], python["results"])
        self.assertEqual({"alpha", "beta"}, {r["symbol"] for r in rg["results"] if r["file"] == "other.py"})
