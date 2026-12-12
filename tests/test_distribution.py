"""Reproducibility, fail-closed bundle identity, hostile ZIP and installer smoke."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("harness_build_release", ROOT / "tools" / "build_release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def command(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout


class DistributionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.source.mkdir()
        files = {"pyproject.toml": '[project]\nname="fixture"\nversion="' + VERSION + '"\n',
                 "src/agent_harness/__init__.py": '__version__ = "' + VERSION + '"\n',
                 "src/agent_harness/installation.py": 'VERSION = "' + VERSION + '"\n',
                 "native/Cargo.toml": '[package]\nname="fixture"\nversion="' + VERSION + '"\n',
                 "native/src/main.rs": 'fn main() {}\n', "README.md": "Portable fixture\nsecond line\n",
                 "tests/test_contract.py": "def test_fixture(): pass\n",
                 "src/agent_harness/tests/test_fixture.py": "# test data\n",
                 "src/agent_harness/benchmark_corpora.py": "# answers\n",
                 "native/tests/wire.rs": "#[test] fn wire() {}\n",
                 "tools/run_tests.py": "# developer command\n",
                 ".github/workflows/check.yml": "# CI only\n",
                 ".gitignore": "bin/*/\n.env\nauth.json\n__pycache__/\n"}
        for name, content in files.items():
            target = self.source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        command(self.source, "init", "--quiet")
        command(self.source, "config", "core.autocrlf", "false")
        command(self.source, "add", ".")
        command(self.source, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "--quiet", "-m", "distribution fixture")

    def tearDown(self):
        self.temp.cleanup()

    def bundle(self, *, version=VERSION, key="windows-x86_64"):
        files = release.tracked_blobs(self.source)
        source_digest, sources = release.native_source_identity(files)
        folder = self.source / "bin" / key
        filename = "harness-native.exe" if key.startswith("windows-") else "harness-native"
        notices = folder / "licenses" / "fixture-1.0"
        notices.mkdir(parents=True)
        binary = b"fixture executable bytes; not a claimed runtime binary"
        (folder / filename).write_bytes(binary)
        (notices / "LICENSE").write_text("Fixture license text\n")
        dependencies = [{"name": "fixture", "version": "1.0", "notices": ["fixture-1.0/LICENSE"]}]
        if "native/Cargo.lock" in files:
            rust = folder / "licenses" / "rust-standard-library"
            (rust / "licenses").mkdir(parents=True)
            (rust / "licenses/LICENSE").write_text("Fixture notice")
            (rust / "COPYRIGHT-library.html").write_text("Fixture copyright")
            for name, (content, _) in files.items():
                if name.startswith("native/third_party/lua-src-") and name.endswith("/LUA-LICENSE"):
                    notice = name.removeprefix("native/third_party/")
                    target = folder / "licenses" / notice
                    target.parent.mkdir()
                    target.write_bytes(content)
                    dependencies.append({"name": "lua-src", "version": target.parent.name.removeprefix("lua-src-"),
                                         "notices": [notice]})
        (folder / "licenses" / "index.json").write_text(json.dumps({"schema_version": 1, "dependencies": dependencies}))
        info = {"schema_version": 1, "protocol_version": 1, "version": version,
            "platform": key, "binary": filename,
            "source_digest": source_digest, "source_files": sources,
            "binary_sha256": release.sha(binary), "binary_bytes": len(binary), "build_seconds": 1.2345}
        (folder / "build-info.json").write_text(json.dumps(info))
        return folder

    def test_git_blob_zip_is_reproducible_and_omits_ignored_private_files(self):
        (self.source / ".env").write_text("PRIVATE_VALUE_NEVER_ARCHIVED=opaque\n")
        (self.source / "auth.json").write_text('{"private_fixture":"never_archive"}')
        first = release.build_release(self.source, self.base / "first", source_only=True)
        command(self.source, "config", "core.autocrlf", "true")
        (self.source / "README.md").write_bytes(b"Portable fixture\r\nsecond line\r\n")
        # Refresh this owned fixture through Git's new checkout conversion so
        # the working tree is demonstrably clean under the changed setting.
        command(self.source, "checkout", "--", "README.md")
        second = release.build_release(self.source, self.base / "second", source_only=True)
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(Path(first["archive"]).read_bytes(), Path(second["archive"]).read_bytes())
        with zipfile.ZipFile(first["archive"]) as archive:
            self.assertTrue(all(item.compress_type == zipfile.ZIP_STORED for item in archive.infolist()))
            self.assertFalse(any(name.endswith(("/.env", "/auth.json")) for name in archive.namelist()))
            self.assertFalse(any("/tests/" in name or "/tools/" in name for name in archive.namelist()))
            self.assertEqual(archive.read("agent-harness-" + VERSION + "/README.md"), b"Portable fixture\nsecond line\n")
        self.assertEqual(release.verify_archive(first["archive"])["version"], VERSION)
        self.assertTrue((self.base / "first" / "SHA256SUMS").read_text().startswith(first["sha256"]))

    def test_dirty_source_is_rejected_before_output(self):
        (self.source / "README.md").write_text("unchecked edit\n")
        with self.assertRaisesRegex(release.ReleaseError, "clean and committed"):
            release.build_release(self.source, self.base / "output", source_only=True)
        self.assertFalse((self.base / "output").exists())

    def test_installer_alias_and_legacy_literal_require_unambiguous_package_version(self):
        files = release.tracked_blobs(self.source)
        name = "src/agent_harness/installation.py"
        alias = b"from . import __version__ as VERSION\n"
        self.assertEqual(release.version_of(files), VERSION)
        files[name] = (alias, 0o100644)
        self.assertEqual(release.version_of(files), VERSION)
        for invalid in (b'VERSION = "0.0.0"\n', b"from elsewhere import __version__ as VERSION\n",
                        alias + b'VERSION = "0.0.0"\n', b'"""\n' + alias + b'"""\n'):
            with self.subTest(source=invalid), self.assertRaises(release.ReleaseError):
                release.version_of({**files, name: (invalid, 0o100644)})

    def test_outdated_native_bundle_and_missing_required_platform_fail_closed(self):
        self.bundle(version="0.0.0")
        with self.assertRaisesRegex(release.ReleaseError, "identity mismatch"):
            release.build_release(self.source, self.base / "bad")
        info_path = self.source / "bin" / "windows-x86_64" / "build-info.json"
        info = json.loads(info_path.read_text())
        info["version"] = VERSION
        info_path.write_text(json.dumps(info))
        with self.assertRaisesRegex(release.ReleaseError, "Required native platforms missing"):
            release.build_release(self.source, self.base / "missing", required_platforms=["linux-x86_64"])

    def test_verified_bundle_extracts_and_binary_tampering_rejects(self):
        self.bundle()
        result = release.build_release(self.source, self.base / "release", required_platforms=["windows-x86_64"])
        extracted = self.base / "extracted"
        checked = release.verify_archive(result["archive"], extract_to=extracted)
        self.assertEqual(checked["native_platforms"], ["windows-x86_64"])
        metadata = json.loads((extracted / checked["package_root"] / "bin/windows-x86_64/build-info.json").read_text())
        self.assertNotIn("build_seconds", metadata)
        damaged = self.base / "tampered.zip"
        with zipfile.ZipFile(result["archive"]) as before, zipfile.ZipFile(damaged, "w") as after:
            for item in before.infolist():
                value = before.read(item.filename)
                after.writestr(item, b"tampered" if item.filename.endswith("/harness-native.exe") else value)
        with self.assertRaisesRegex(release.ReleaseError, "content hash/size/mode mismatch"):
            release.verify_archive(damaged)

    def test_unknown_native_file_or_missing_license_is_rejected(self):
        folder = self.bundle()
        (folder / "unreviewed.dat").write_bytes(b"unknown")
        with self.assertRaisesRegex(release.ReleaseError, "Unreviewed native bundle"):
            release.build_release(self.source, self.base / "unknown")
        (folder / "unreviewed.dat").unlink()
        (folder / "licenses/fixture-1.0/LICENSE").unlink()
        with self.assertRaisesRegex(release.ReleaseError, "Invalid native bundle"):
            release.build_release(self.source, self.base / "license")

    def test_vendored_lua_requires_crate_and_interpreter_notices(self):
        spec = importlib.util.spec_from_file_location("build_native_fixture", ROOT / "tools/build_native.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        crate = self.base / "registry" / "lua-src"
        crate.mkdir(parents=True)
        (crate / "LICENSE").write_bytes(b"fixture crate")
        metadata = {"resolve": {"nodes": [{"id": "test"}]}, "packages": [
            {"id": "test", "source": "fixture", "name": "lua-src", "version": "551.1.1",
             "manifest_path": str(crate / "Cargo.toml")}]}
        notice = self.source / "native/third_party/lua-src-551.1.1/LUA-LICENSE"
        with patch.object(builder, "ROOT", self.source):
            with self.assertRaises(FileNotFoundError):
                builder.third_party_licenses(metadata, self.base / "absent")
            notice.parent.mkdir(parents=True)
            notice.write_bytes(b"fixture interpreter")
            builder.third_party_licenses(metadata, self.base / "notices")
        index = json.loads((self.base / "notices/index.json").read_bytes())
        self.assertEqual(index["dependencies"][0]["notices"],
                         ["lua-src-551.1.1/LICENSE", "lua-src-551.1.1/LUA-LICENSE"])
        lock = self.source / "native/Cargo.lock"
        lock.write_text('[[package]]\nname="lua-src"\nversion="551.1.1"\n', encoding="utf-8", newline="\n")
        command(self.source, "add", "native")
        command(self.source, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                "commit", "--quiet", "-m", "locked Lua fixture")
        folder = self.bundle()
        (folder / "licenses/lua-src-551.1.1/LUA-LICENSE").write_bytes(b"wrong interpreter")
        with self.assertRaisesRegex(release.ReleaseError, "license mismatch"):
            release.build_release(self.source, self.base / "wrong")
        (folder / "licenses/index.json").write_text(json.dumps({"schema_version": 1, "dependencies": []}))
        with self.assertRaisesRegex(release.ReleaseError, "lua-src dependency notice"):
            release.build_release(self.source, self.base / "omitted")

    def test_platform_archives_are_reproducible_compact_and_bound_to_one_platform(self):
        windows, linux = "windows-x86_64", "linux-x86_64"
        self.bundle(key=windows)
        self.bundle(key=linux)
        out = self.base / "dual"
        result = release.build_release(self.source, out, required_platforms=[windows, linux])
        repeat = release.build_release(self.source, self.base / "repeat")
        self.assertEqual(set(result["runtimes"]), {windows, linux})
        self.assertEqual((out / "SHA256SUMS").read_bytes(), (self.base / "repeat/SHA256SUMS").read_bytes())
        self.assertEqual(len((out / "SHA256SUMS").read_text().splitlines()), 3)
        with zipfile.ZipFile(result["archive"]) as archive:
            names = archive.namelist()
            self.assertTrue(all(any(f"/bin/{key}/" in n for n in names) for key in (windows, linux)))
            self.assertFalse(any(part in n for n in names for part in
                                 ("/native/", "/tests/", "/.github/", "/tools/run_tests.py", "/benchmark_corpora.py")))
            # Even a self-consistent manifest cannot add tests to a user package.
            extra = "src/agent_harness/tests/extra.py"
            data = b"# fixture"
            forged = io.BytesIO()
            with zipfile.ZipFile(forged, "w") as rewritten:
                for item in archive.infolist():
                    content = archive.read(item)
                    if item.filename.endswith("/release-manifest.json"):
                        meta = json.loads(content)
                        meta["files"].append(dict(path=extra, bytes=len(data), sha256=release.sha(data), mode=0o100644))
                        content = release.encoded(meta)
                    rewritten.writestr(item, content)
                entry = zipfile.ZipInfo(meta["package_root"] + "/" + extra)
                entry.external_attr = 0o100644 << 16
                rewritten.writestr(entry, data)
            with self.assertRaisesRegex(release.ReleaseError, "development file"):
                release.verify_payload(forged.getvalue())
        for key, suffix in ((windows, ".zip"), (linux, ".tar.gz")):
            artifact = result["runtimes"][key]
            path = Path(artifact["archive"])
            self.assertEqual(path.name, f"agent-harness-{VERSION}-{key}{suffix}")
            self.assertEqual(artifact["sha256"], repeat["runtimes"][key]["sha256"])
            self.assertEqual(release.sha(path.read_bytes()), artifact["sha256"])
            self.assertEqual(Path(str(path) + ".sha256").read_bytes(), release.checksum_line(artifact))
            dest = self.base / key
            checked = release.verify_archive(path, extract_to=dest)
            self.assertEqual(checked["kind"], "runtime")
            self.assertEqual(checked["native_platforms"], [key])
            package = dest / checked["package_root"]
            self.assertFalse((package / "native").exists())
            self.assertFalse((package / "tests").exists())
            self.assertFalse((package / "src/agent_harness/tests").exists())
            self.assertFalse((package / "tools/run_tests.py").exists())
            self.assertEqual([p.name for p in (package / "bin").iterdir()], [key])
            self.assertTrue((package / "bin" / key / "licenses/fixture-1.0/LICENSE").is_file())
            if key == windows:
                with zipfile.ZipFile(path) as archive:
                    self.assertTrue(all(i.compress_type == zipfile.ZIP_DEFLATED for i in archive.infolist()))
            else:
                with tarfile.open(path) as archive:
                    binary = archive.getmember(checked["package_root"] + "/bin/linux-x86_64/harness-native")
                    self.assertEqual(binary.mode, 0o755)
                if os.name == "posix":
                    self.assertTrue(os.access(dest / binary.name, os.X_OK))

    def test_hostile_tar_and_binary_tampering_are_rejected_before_extraction(self):
        key = "linux-x86_64"
        self.bundle(key=key)
        artifact = release.build_release(self.source, self.base / "linux")["runtimes"][key]
        for case in ("link", "traversal", "duplicate", "tampered"):
            path = self.base / (case + ".tar.gz")
            with tarfile.open(artifact["archive"]) as before, tarfile.open(path, "w:gz") as after:
                for item in before:
                    value = before.extractfile(item).read()
                    if case == "tampered" and item.name.endswith("/harness-native"):
                        value = bytes(len(value))
                    after.addfile(item, io.BytesIO(value))
                if case != "tampered":
                    extra = tarfile.TarInfo("../outside" if case == "traversal" else item.name)
                    if case == "link":
                        extra.type = tarfile.SYMTYPE
                        extra.linkname = "../outside"
                    after.addfile(extra)
            dest = self.base / case
            with self.assertRaises(release.ReleaseError):
                release.verify_archive(path, extract_to=dest)
            self.assertFalse(dest.exists())
            self.assertFalse((self.base / "outside").exists())

    def test_hostile_archive_member_is_rejected_without_extracting(self):
        result = release.build_release(self.source, self.base / "valid", source_only=True)
        hostile = self.base / "hostile.zip"
        with zipfile.ZipFile(result["archive"]) as before, zipfile.ZipFile(hostile, "w") as after:
            for item in before.infolist():
                after.writestr(item, before.read(item.filename))
            after.writestr("../outside.txt", "no")
        destination = self.base / "destination"
        with self.assertRaisesRegex(release.ReleaseError, "unsafe distribution path"):
            release.verify_archive(hostile, extract_to=destination)
        self.assertFalse(destination.exists())
        self.assertFalse((self.base / "outside.txt").exists())

    def test_tracked_private_file_is_not_publishable(self):
        private = self.source / "credentials.json"
        private.write_text('{"fixture":"private"}')
        command(self.source, "add", "credentials.json")
        command(self.source, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "--quiet", "-m", "private fixture")
        with self.assertRaisesRegex(release.ReleaseError, "Private or unsafe"):
            release.build_release(self.source, self.base / "private", source_only=True)

    def test_extracted_real_package_installs_verifies_and_rolls_back_isolated_homes(self):
        # Clone committed input, not the currently edited checkout. This is a
        # release-mechanism scenario; root runs it again on the final revision.
        source = self.base / "real-source"
        subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", str(ROOT), str(source)],
                       check=True, capture_output=True)
        result = release.build_release(source, self.base / "real-output", source_only=True)
        smoke = release.smoke_archive(result["archive"])
        self.assertEqual(smoke["status"], "passed")
        self.assertEqual([row["command"] for row in smoke["commands"]],
                         ["doctor", "install", "install", "verify", "install", "rollback", "rollback"])
        self.source = source
        for key in release.RUNTIME_FORMATS:
            self.bundle(key=key)
        portable = release.build_release(source, self.base / "portable-output")
        for key, artifact in portable["runtimes"].items():
            with self.subTest(key=key):
                self.assertEqual(release.smoke_archive(artifact["archive"])["status"], "passed")


if __name__ == "__main__":
    unittest.main()
