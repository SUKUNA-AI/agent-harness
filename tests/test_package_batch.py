"""Fresh package bytes and bounded sibling groups on the real filesystem."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_harness import file_io, native, receipt_identity
from agent_harness.core import HarnessError


class PackageBatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.package = self.root / "src" / "agent_harness"
        self.package.mkdir(parents=True)
        self.module = self.package / "module.py"
        self.module.write_bytes(b"first")
        self.other = self.package / "other.py"
        self.other.write_bytes(b"second")
        self.mode = patch.dict(os.environ, {"AGENT_HARNESS_BACKEND": "python"})
        self.mode.start()
        self.addCleanup(self.mode.stop)

    def manifest(self):
        return receipt_identity._package_manifest(self.package)

    def test_group_reuses_parent_but_never_skips_either_read(self):
        with patch.object(file_io, "ParentDirectory", wraps=file_io.ParentDirectory) as pin, \
                patch.object(file_io, "_hash_bounded", wraps=file_io._hash_bounded) as read:
            first = self.manifest()
            stamp = self.module.stat()
            self.module.write_bytes(b"other")
            os.utime(self.module, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            second = self.manifest()
            self.assertEqual(pin.call_count, 2)
            self.assertEqual(read.call_count, 8)
        self.assertNotEqual(first, second)
        self.assertEqual(second["module.py"], hashlib.sha256(b"other").hexdigest())
        extra = self.package / "extra.py"
        extra.write_bytes(b"new")
        self.assertIn("extra.py", self.manifest())
        extra.unlink()
        self.assertEqual(second, self.manifest())

    def test_file_added_during_hashing_is_not_silently_excluded(self):
        hash_paths = receipt_identity._package_hashes

        def inject(paths):
            rows = hash_paths(paths)
            (self.package / "late.py").write_bytes(b"late")
            return rows

        with patch.object(receipt_identity, "_package_hashes", inject):
            with self.assertRaisesRegex(HarnessError, "INVENTORY_CHANGED"):
                self.manifest()

    def test_non_siblings_and_oversize_are_refused(self):
        for files in ([self.module, self.root / "other.py"], [Path("relative.py")],
                      [self.module, self.package / ".." / "module.py"]):
            with self.assertRaises(file_io.FileReadError):
                file_io.hash_regular_siblings(files, max_bytes=1024)
        with self.assertRaises(file_io.FileReadError):
            file_io.hash_regular_siblings([self.module, self.other], max_bytes=5)

    def test_explicit_native_refusal_does_not_fall_back(self):
        os.environ["AGENT_HARNESS_BACKEND"] = "native"
        with patch.object(native, "hash_files", side_effect=HarnessError("rejected")):
            with self.assertRaisesRegex(HarnessError, "rejected"):
                self.manifest()

    def test_auto_still_rejects_bad_native_configuration(self):
        os.environ.update(AGENT_HARNESS_BACKEND="auto", AGENT_HARNESS_NATIVE="relative-tool")
        with self.assertRaisesRegex(HarnessError, "AGENT_HARNESS_NATIVE"):
            self.manifest()

    def test_linked_leaf_is_never_adopted(self):
        try:
            (self.package / "link.py").symlink_to(self.module)
        except OSError:
            self.skipTest("symlink privilege unavailable")
        with self.assertRaises(file_io.FileReadError):
            self.manifest()

    @unittest.skipUnless(os.name == "nt", "Windows sharing contract")
    def test_existing_writer_and_new_writer_are_denied(self):
        with self.module.open("r+b"), self.assertRaises(PermissionError):
            self.manifest()
        read = file_io._hash_bounded
        attempted = []

        def check(fd, size):
            if not attempted:
                with self.assertRaises(PermissionError):
                    self.module.write_bytes(b"other")
                attempted.append(True)
            return read(fd, size)

        with patch.object(file_io, "_hash_bounded", check):
            self.manifest()
        self.assertEqual(attempted, [True])
        self.assertEqual(self.module.read_bytes(), b"first")

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_junction_parent_rejected_even_without_symlink_privilege(self):
        link = self.root / "alias"
        created = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(self.package)], capture_output=True)
        self.assertEqual(created.returncode, 0, created.stderr)
        self.addCleanup(link.rmdir)
        with self.assertRaises(file_io.FileReadError):
            file_io.hash_regular_siblings([link / self.module.name], max_bytes=1024)

    @unittest.skipUnless(os.name == "nt", "Windows device names and alternate streams")
    def test_rejects_nonlocal_paths_devices_and_alternate_streams_before_open(self):
        for path in (Path(r"\\server\share\file.py"), self.package / "COM1.py", self.package / "mod.py:stream"):
            with self.subTest(path=path), self.assertRaises(file_io.FileReadError):
                file_io.hash_regular_siblings([path], max_bytes=1024)
