"""Build and verify portable ZIP and platform-specific runtime archives from clean Git.

Tracked files come from Git blobs, not platform-specific checkout line endings.
Ignored native bundles are included only after version/source/hash/license checks.
This tool neither builds native binaries nor publishes anything.
"""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MAX_FILES = 10000
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
PLATFORM = re.compile(r"(?:linux|windows|macos)-(?:x86_64|aarch64)")
RUNTIME_FORMATS = {"windows-x86_64": ".zip", "linux-x86_64": ".tar.gz"}
RUNTIME_DIRS = ("adapters/codex/", "integrations/", "policies/", "profiles/", "roles/", "schemas/",
                "skills/", "src/agent_harness/", "templates/", "workflows/")
RUNTIME_FILES = {"pyproject.toml", "setup.py", "MANIFEST.in", "README.md", "SETUP_RU.md", "LICENSE", "NOTICE", "tools/harness.py",
                 "tools/harness_mcp.py", "tools/session.py"}
DENIED_NAMES = {"auth.json", "credentials.json", "machine.json", "harness-machine.json", ".env"}
DENIED_PARTS = {".git", "__pycache__", ".venv", ".test-tmp", "private", "runs", "backups"}
SECRET_PATTERNS = (r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b",
                   r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}\b",
                   r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
                   r"https?://[^\s/@:]+:[^\s/@]+@")


class ReleaseError(ValueError):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def git(root, *args, data=None):
    result = subprocess.run(["git", *args], cwd=root, input=data, capture_output=True,
                            shell=False, timeout=60)
    if result.returncode:
        raise ReleaseError("Git candidate inspection failed: " + result.stderr.decode("utf-8", errors="replace")[:1000])
    return result.stdout


def safe_name(value):
    path = PurePosixPath(value)
    if (not value or path.is_absolute() or "\\" in value or ":" in value
            or any(part in {"", ".", ".."} or part.endswith((" ", ".")) for part in value.split("/"))
            or any(ord(char) < 32 for char in value)
            or any(part in DENIED_PARTS for part in path.parts)
            or path.name in DENIED_NAMES or path.name.startswith("credentials")
            or path.name.startswith(".env.") and path.name != ".env.example"):
        raise ReleaseError("Private or unsafe distribution path: " + value)
    return path


def regular_read(path, limit=MAX_ARCHIVE_BYTES):
    path = Path(path).absolute()
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ReleaseError("Linked distribution input is forbidden")
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise ReleaseError("Distribution input must be a bounded regular file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        opened = os.fstat(source.fileno())
        stamp = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
        if not stat.S_ISREG(opened.st_mode) or stamp(opened) != stamp(before):
            raise ReleaseError("Distribution input changed before reading")
        value = source.read(limit + 1)
        if len(value) > limit or stamp(os.fstat(source.fileno())) != stamp(before) or stamp(path.stat()) != stamp(before):
            raise ReleaseError("Distribution input changed while reading")
    return value


def tracked_blobs(root):
    """Canonical clean-HEAD content; no untracked files or checkout CRLF drift."""
    root = Path(root).resolve(strict=True)
    if git(root, "status", "--porcelain", "--untracked-files=all").strip():
        raise ReleaseError("Release source must be clean and committed; preserve edits and commit the checked candidate first")
    records, total = [], 0
    for raw in filter(None, git(root, "ls-tree", "-rlz", "--full-tree", "HEAD").split(b"\0")):
        header, name = raw.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        name = name.decode("utf-8")
        safe_name(name)
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise ReleaseError("Submodules, symlinks, or special Git entries are not portable release inputs")
        total += int(size)
        records.append((name, oid.decode(), int(size), int(mode, 8)))
    if not records or len(records) > MAX_FILES or total > MAX_SOURCE_BYTES:
        raise ReleaseError("Tracked release input exceeds source file/byte limits")
    output = git(root, "cat-file", "--batch", data=("\n".join(row[1] for row in records) + "\n").encode())
    offset, files = 0, {}
    for name, oid, size, mode in records:
        end = output.find(b"\n", offset)
        if end < 0 or output[offset:end] != (oid + " blob " + str(size)).encode():
            raise ReleaseError("Unexpected Git object stream")
        offset = end + 1
        data = output[offset:offset + size]
        if len(data) != size or output[offset + size:offset + size + 1] != b"\n":
            raise ReleaseError("Truncated Git object stream")
        files[name] = (data, mode)
        offset += size + 1
    if offset != len(output):
        raise ReleaseError("Trailing Git object stream data")
    return files


def installer_version(source, package):
    """Resolve the current package alias or a legacy literal without importing the archive."""
    versions = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None:
            versions.extend(package for alias in node.names
                            if alias.name == "__version__" and alias.asname == "VERSION")
        elif isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "VERSION"
                                                  for target in node.targets):
            versions.append(ast.literal_eval(node.value))
    if len(versions) != 1 or not isinstance(versions[0], str):
        raise ValueError("Missing or ambiguous installer version")
    return versions[0]


def version_of(files):
    try:
        project = tomllib.loads(files["pyproject.toml"][0].decode("utf-8"))["project"]["version"]
        package = re.search(r'^__version__\s*=\s*["\']([^"\']+)', files["src/agent_harness/__init__.py"][0].decode("utf-8"), re.M)[1]
        installer = installer_version(files["src/agent_harness/installation.py"][0].decode("utf-8"), package)
    except (KeyError, TypeError, ValueError, UnicodeError, SyntaxError) as error:
        raise ReleaseError("Missing or invalid canonical release version") from error
    if project != package or project != installer or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+.][A-Za-z0-9.-]+)?", project):
        raise ReleaseError("Package/project/installer release versions disagree")
    return project


def native_source_identity(files):
    entries = {name: sha(data) for name, (data, _) in sorted(files.items()) if name.startswith("native/")
               and (PurePosixPath(name).name in {"Cargo.toml", "Cargo.lock", "rust-toolchain.toml"}
                    or PurePosixPath(name).suffix in {".rs", ".scm"})}
    return source_digest(entries), entries


def source_digest(entries):
    return sha(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode())


def validate_bundle(files, key, version, fingerprint, sources=None):
    """Check source identity from the full tree or its compact manifest digest."""
    prefix = f"bin/{key}/"
    binary_name = "harness-native.exe" if key.startswith("windows-") else "harness-native"
    try:
        for path in files:
            if (path.startswith(prefix) and path not in {prefix + binary_name, prefix + "build-info.json"}
                    and not path.startswith(prefix + "licenses/")):
                raise ReleaseError("Unreviewed native bundle artifact: " + path)
        info = json.loads(files[prefix + "build-info.json"][0])
        binary, mode = files[prefix + binary_name]
        entries = info["source_files"]
        if (info.get("schema_version") != 1 or info.get("protocol_version") != 1
                or info.get("version") != version or info.get("platform") != key
                or info.get("binary") != binary_name or info.get("source_digest") != fingerprint
                or not isinstance(entries, dict) or not entries or source_digest(entries) != fingerprint
                or (sources is not None and entries != sources)
                or info.get("binary_sha256") != sha(binary) or mode != 0o100755
                or info.get("binary_bytes") != len(binary)):
            raise ReleaseError("Native bundle version/source/binary identity mismatch: " + key)
        licenses = prefix + "licenses/"
        index = json.loads(files[licenses + "index.json"][0])
        if index.get("schema_version") != 1 or not isinstance(index.get("dependencies"), list):
            raise ReleaseError("Native dependency notice index invalid")
        lua_versions = set()
        for dependency in index["dependencies"]:
            if not isinstance(dependency, dict) or not dependency.get("notices"):
                raise ReleaseError("Native dependency notice missing")
            for notice in dependency["notices"]:
                safe_name(notice)
                data = files[licenses + notice][0]
                if not data or len(data) > 4 * 1024 * 1024:
                    raise ReleaseError("Invalid native dependency notice")
            if dependency.get("name") == "lua-src":
                version_label = dependency["version"]
                lua_versions.add(version_label)
                notice = f"lua-src-{version_label}/LUA-LICENSE"
                if notice not in dependency["notices"]:
                    raise ReleaseError("Missing embedded Lua interpreter license")
                if sources is not None and files[licenses + notice][0] != files["native/third_party/" + notice][0]:
                    raise ReleaseError("Embedded Lua interpreter license mismatch")
        if "native/Cargo.lock" in files:
            locked = tomllib.loads(files["native/Cargo.lock"][0].decode("utf-8"))
            if lua_versions != {pkg["version"] for pkg in locked["package"] if pkg["name"] == "lua-src"}:
                raise ReleaseError("Missing or unexpected lua-src dependency notice")
        if "native/Cargo.lock" in entries and (
                licenses + "rust-standard-library/COPYRIGHT-library.html" not in files
                or not any(name.startswith(licenses + "rust-standard-library/licenses/") for name in files)):
            raise ReleaseError("Rust standard library notices missing")
        return info
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        if isinstance(error, ReleaseError):
            raise
        raise ReleaseError("Invalid native bundle: " + key + ": " + type(error).__name__) from error


def native_bundles(root, files, version, *, required=(), source_only=False):
    if source_only:
        if required:
            raise ReleaseError("--source-only cannot require native platforms")
        return {}, []
    native = Path(root) / "bin"
    found, additions = [], {}
    fingerprint, sources = native_source_identity(files)
    if native.is_dir():
        for directory in sorted(native.iterdir()):
            if not directory.is_dir() and not directory.is_symlink():
                continue
            key = directory.name
            if not PLATFORM.fullmatch(key):
                raise ReleaseError("Unreviewed native directory: " + key)
            if directory.is_symlink():
                raise ReleaseError("Linked native bundle is forbidden")
            binary = "harness-native.exe" if key.startswith("windows-") else "harness-native"
            for path in sorted(directory.rglob("*")):
                if path.is_dir() and not path.is_symlink():
                    continue
                internal = path.relative_to(directory).as_posix()
                if internal not in {binary, "build-info.json"} and not internal.startswith("licenses/"):
                    raise ReleaseError("Unreviewed native bundle artifact: " + internal)
                relative = path.relative_to(root).as_posix()
                safe_name(relative)
                limit = 128 * 1024 * 1024 if internal == binary else 4 * 1024 * 1024
                if internal == "build-info.json":
                    limit = 1024 * 1024
                additions[relative] = (regular_read(path, limit), 0o100755 if internal == binary else 0o100644)
            info = validate_bundle({**files, **additions}, key, version, fingerprint, sources)
            # Compilation duration is telemetry, not executable identity.
            info.pop("build_seconds", None)
            additions[f"bin/{key}/build-info.json"] = (encoded(info), 0o100644)
            found.append(key)
    if not found:
        raise ReleaseError("No verified native bundle; build one or explicitly request --source-only")
    if not set(required) <= set(found):
        raise ReleaseError("Required native platforms missing: " + ", ".join(sorted(set(required) - set(found))))
    return additions, found


def _write_once(path, data):
    path = Path(path)
    if path.is_symlink():
        raise ReleaseError("Linked release output is forbidden")
    if path.exists():
        if regular_read(path) != data:
            raise ReleaseError("Release output already exists with different bytes")
    else:
        with path.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())


def build_release(root, output_dir, *, required_platforms=(), source_only=False):
    root, output_dir = Path(root).resolve(strict=True), Path(output_dir).absolute()
    revision = git(root, "rev-parse", "HEAD").decode().strip()
    files = tracked_blobs(root)
    for name, (data, _) in files.items():
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise ReleaseError("Unreviewed binary in tracked source: " + name) from error
        if any(re.search(pattern, text) for pattern in SECRET_PATTERNS):
            raise ReleaseError("Credential-shaped content in tracked source: " + name)
    version = version_of(files)
    additions, platforms = native_bundles(root, files, version, required=required_platforms, source_only=source_only)
    files.update(additions)
    if git(root, "rev-parse", "HEAD").decode().strip() != revision:
        raise ReleaseError("Release candidate changed during packaging")
    epoch = int(git(root, "show", "-s", "--format=%ct", revision).decode().strip())
    package = "agent-harness-" + version
    output_dir.mkdir(parents=True, exist_ok=True)
    for parent in (*reversed(output_dir.parents), output_dir):
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ReleaseError("Linked release output parent is forbidden")
    base = {"schema_version": 1, "version": version, "source_revision": revision,
            "source_epoch": epoch, "package_root": package, "native_platforms": platforms,
            "kind": "source" if source_only else "portable"}
    if platforms:
        base["native_source_digest"] = native_source_identity(files)[0]
    files = distribution_files(files, platforms)
    suffix = "-source" if source_only else ("" if set(platforms) == set(RUNTIME_FORMATS) else "-portable-" + "-".join(platforms))
    full = write_archive(output_dir, package + suffix + ".zip", base, files)
    runtimes = {}
    for key in platforms:
        if key in RUNTIME_FORMATS:
            runtime = {name: item for name, item in files.items() if runtime_path(name, [key])}
            manifest = {**base, "kind": "runtime", "native_platforms": [key]}
            filename = package + "-" + key + RUNTIME_FORMATS[key]
            runtimes[key] = write_archive(output_dir, filename, manifest, runtime)
    checksums = b"".join(checksum_line(artifact) for artifact in [full, *runtimes.values()])
    _write_once(output_dir / "SHA256SUMS", checksums)
    return {"status": "built", "version": version, "source_revision": revision, **full,
            "native_platforms": platforms, "kind": base["kind"], "runtimes": runtimes,
            "reproducibility": "Git blobs, verified native bytes, fixed metadata; compressed archives require the same compressor"}


def developer_path(name):
    path = PurePosixPath(name.casefold())
    return bool(set(path.parts) & {"tests", "test", "__tests__", "fixtures", ".github", "__pycache__"}
            or path.name.startswith(("test_", "fake_")) or path.name.endswith(("_test.py", ".pyc"))
            or path.name in {"benchmark_corpora.py", "run_tests.py", "qualify_profiles.py"})


def runtime_path(name, platforms):
    """One allowlist for the Python-only, cross-platform and single-platform packages."""
    if developer_path(name):
        return False
    path = PurePosixPath(name.casefold())
    return (name in RUNTIME_FILES or name.startswith(RUNTIME_DIRS)
            or any(name.startswith(f"bin/{key}/") for key in platforms)
            or path.parent == PurePosixPath("docs") and path.suffix == ".md"
            and not path.name.startswith(("release_notes", "bench_", "task_flow_", "development", "documentation_map")))


def distribution_files(files, platforms):
    selected = {name: item for name, item in files.items() if runtime_path(name, platforms)}
    # Keep guides readable offline. Links to developer-only files become plain labels.
    for name, (data, mode) in selected.items():
        if not name.endswith(".md") or not (name.startswith(("docs/", "integrations/")) or "/" not in name):
            continue
        def local_link(match):
            target = match[2].split("#", 1)[0]
            if not target or ":" in target:
                return match[0]
            dest = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
            return match[0] if dest in selected else match[1] + " (в репозитории)"
        text = re.sub(r"!?\[([^\]\n]+)\]\(([^)\s]+)\)", local_link, data.decode("utf-8"))
        selected[name] = text.encode("utf-8"), mode
    return selected


def checksum_line(artifact):
    return (artifact["sha256"] + "  " + Path(artifact["archive"]).name + "\n").encode()


def write_archive(output_dir, filename, metadata, files):
    manifest = {**metadata, "files": [
        {"path": name, "bytes": len(data), "sha256": sha(data), "mode": mode}
        for name, (data, mode) in sorted(files.items())]}
    members = {**files, "release-manifest.json": (encoded(manifest), 0o100644)}
    epoch, package = manifest["source_epoch"], manifest["package_root"]
    stream = io.BytesIO()
    if filename.endswith(".tar.gz"):
        with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
                for name, (data, mode) in sorted(members.items()):
                    item = tarfile.TarInfo(package + "/" + name)
                    item.size, item.mode, item.mtime = len(data), stat.S_IMODE(mode), epoch
                    archive.addfile(item, io.BytesIO(data))
    else:
        compression = zipfile.ZIP_STORED if manifest["kind"] == "source" else zipfile.ZIP_DEFLATED
        date = datetime.fromtimestamp(max(epoch, 315532800), timezone.utc)
        date_tuple = (date.year, date.month, date.day, date.hour, date.minute, date.second // 2 * 2)
        with zipfile.ZipFile(stream, "w") as archive:
            for name, (data, mode) in sorted(members.items()):
                item = zipfile.ZipInfo(package + "/" + name, date_tuple)
                item.create_system = 3
                item.external_attr = mode << 16
                archive.writestr(item, data, compress_type=compression)
    payload = stream.getvalue()
    if len(payload) > MAX_ARCHIVE_BYTES:
        raise ReleaseError("Release archive exceeds byte budget")
    verify_payload(payload)
    destination = output_dir / filename
    _write_once(destination, payload)
    result = {"archive": str(destination), "sha256": sha(payload), "bytes": len(payload),
              "manifest_files": len(manifest["files"])}
    _write_once(output_dir / (filename + ".sha256"), checksum_line(result))
    return result


def archive_members(payload):
    """Read only bounded regular files. Never ask an archive library to extract."""
    if payload.startswith(b"\x1f\x8b"):
        # Bound uncompressed bytes including TAR metadata and padding. Accept
        # only literal USTAR files (no PAX overrides, sparse data or links).
        with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
            raw = compressed.read(MAX_ARCHIVE_BYTES + 1)
        if len(raw) > MAX_ARCHIVE_BYTES or len(raw) % 512:
            raise ReleaseError("Invalid TAR size")
        offset = 0
        while raw[offset:offset + 512] != bytes(512):
            item = tarfile.TarInfo.frombuf(raw[offset:offset + 512], "utf-8", "strict")
            offset += 512
            if (item.type != tarfile.REGTYPE or item.size < 0 or offset + item.size > len(raw)
                    or item.mode not in (0o644, 0o755)):
                raise ReleaseError("Linked, truncated, or invalid TAR member")
            yield item.name, raw[offset:offset + item.size], stat.S_IFREG | item.mode
            offset += (item.size + 511) // 512 * 512
        if len(raw) - offset < 1024 or any(raw[offset:]):
            raise ReleaseError("Invalid TAR trailer")
    else:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            rows = archive.infolist()
            if len(rows) > MAX_FILES or sum(row.file_size for row in rows) > MAX_ARCHIVE_BYTES:
                raise ReleaseError("Distribution member/byte budget exceeded")
            for row in rows:
                safe_name(row.orig_filename)
                if row.is_dir() or not stat.S_ISREG(row.external_attr >> 16):
                    raise ReleaseError("Linked or invalid ZIP member")
                yield row.filename, archive.read(row), row.external_attr >> 16


def verify_payload(payload, *, extract_to=None):
    members, names, roots = {}, set(), set()
    for name, data, mode in archive_members(payload):
        path = safe_name(name)
        if (len(path.parts) < 2 or name.casefold() in names or mode not in (0o100644, 0o100755)
                or len(members) >= MAX_FILES):
            raise ReleaseError("Duplicate or invalid distribution member")
        names.add(name.casefold())
        roots.add(path.parts[0])
        members[name] = (data, mode)
    if len(roots) != 1:
        raise ReleaseError("Distribution must have one package directory")
    package = next(iter(roots))
    manifest_name = package + "/release-manifest.json"
    manifest = json.loads(members[manifest_name][0])
    required = {"schema_version", "version", "source_revision", "source_epoch", "package_root", "native_platforms", "kind", "files"}
    kind = manifest["kind"]
    if kind in {"portable", "runtime"}:
        required.add("native_source_digest")
    if (set(manifest) != required or manifest["schema_version"] != 1 or manifest["package_root"] != package
            or kind not in {"source", "portable", "runtime"}):
        raise ReleaseError("Distribution manifest schema mismatch")
    expected, files = {manifest_name}, {}
    for row in manifest["files"]:
        if set(row) != {"path", "bytes", "sha256", "mode"}:
            raise ReleaseError("Distribution file schema mismatch")
        safe_name(row["path"])
        name = package + "/" + row["path"]
        if name in expected:
            raise ReleaseError("Duplicate distribution manifest entry")
        expected.add(name)
        data, mode = members[name]
        if len(data) != row["bytes"] or sha(data) != row["sha256"] or mode != row["mode"]:
            raise ReleaseError("Distribution content hash/size/mode mismatch")
        files[row["path"]] = (data, mode)
    version, platforms = manifest["version"], manifest["native_platforms"]
    if (set(members) != expected or version_of(files) != version or package != "agent-harness-" + version):
        raise ReleaseError("Distribution inventory/version mismatch")
    actual = sorted({name.split("/")[1] for name in files if name.startswith("bin/") and name.count("/") >= 2})
    if (platforms != actual or any(not PLATFORM.fullmatch(key) for key in platforms)
            or (kind == "source") != (not platforms)):
        raise ReleaseError("Distribution native platform mismatch")
    if kind == "runtime" and (len(platforms) != 1 or platforms[0] not in RUNTIME_FORMATS):
        raise ReleaseError("Invalid runtime inventory")
    if any(not runtime_path(name, platforms) for name in files):
        raise ReleaseError("Unexpected development file in distribution")
    for key in platforms:
        validate_bundle(files, key, version, manifest["native_source_digest"])
    if extract_to is not None:
        extract_verified(members, extract_to)
    return {"status": "verified", "version": version, "source_revision": manifest["source_revision"],
            "package_root": package, "native_platforms": platforms, "kind": kind, "files": len(files)}


def extract_verified(members, extract_to):
    destination = Path(extract_to).absolute()
    for parent in (*reversed(destination.parents), destination):
        if parent.exists() or parent.is_symlink():
            info = parent.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ReleaseError("Linked extraction path is forbidden")
    if destination.exists() and any(destination.iterdir()):
        raise ReleaseError("Extraction destination must be empty")
    destination.mkdir(parents=True, exist_ok=True)
    for name, (data, mode) in members.items():
        target = destination / name
        if not target.resolve().is_relative_to(destination.resolve()):
            raise ReleaseError("Unsafe distribution extraction path")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(data)
        if os.name == "posix":
            target.chmod(stat.S_IMODE(mode))


def verify_archive(archive_path, *, extract_to=None):
    return verify_payload(regular_read(archive_path), extract_to=extract_to)


def smoke_archive(archive_path):
    """Fresh isolated home install/verify/reinstall/rollback; no real model calls."""
    commands = []
    with tempfile.TemporaryDirectory(prefix="harness-release-smoke-") as directory:
        base = Path(directory)
        verified = verify_archive(archive_path, extract_to=base / "distribution")
        package = base / "distribution" / verified["package_root"]
        home, skills, state = base / "codex", base / "skills", base / "state"
        home.mkdir()
        original = ('# user-owned fixture\nmodel = "distribution-fixture"\nmodel_provider = "distribution-provider"\nmodel_reasoning_effort = "high"\n'
                    'model_auto_compact_token_limit = 500000\napproval_policy = "never"\nsandbox_mode = "read-only"\n'
                    '[agents]\nmax_concurrent_threads_per_session = 2\n'
                    '[mcp_servers.fixture]\ncommand = "fixture-command-never-executed"\n').encode()
        (home / "config.toml").write_bytes(original)
        user_instructions = b"User-owned instructions stay intact.\n"
        (home / "AGENTS.md").write_bytes(user_instructions)
        env = {**os.environ, "AGENT_HARNESS_BACKEND": "python"}
        env.pop("AGENT_HARNESS_NATIVE", None)
        def run(action, *extra, conflict=False):
            argv = [sys.executable, "-I", "-B", "-X", "utf8", str(package / "tools" / "harness.py"), action,
                    "--codex-home", str(home), "--skills-home", str(skills), "--state-dir", str(state), *extra]
            completed = subprocess.run(argv, cwd=package, env=env, capture_output=True, text=True,
                                       encoding="utf-8", timeout=90, shell=False)
            if conflict:
                if completed.returncode != 2 or json.loads(completed.stdout).get("status") != "blocked":
                    raise ReleaseError("Extracted installer did not reject a conflicting user skill")
                return
            if completed.returncode:
                raise ReleaseError("Extracted installer smoke failed: " + action + ": " + completed.stdout[-1000:] + completed.stderr[-1000:])
            value = json.loads(completed.stdout)
            commands.append({"command": action, "apply": "--apply" in extra, "exit_code": 0, "status": value.get("status", "diagnostic")})
            return value
        run("doctor")
        existing = skills / "agent-harness/SKILL.md"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"fixture user-owned skill")
        run("install", "--max-child-threads", "5", "--apply", conflict=True)
        if (existing.read_bytes() != b"fixture user-owned skill" or (home / "config.toml").read_bytes() != original
                or (home / "AGENTS.md").read_bytes() != user_instructions or (state / "active.json").exists()):
            raise ReleaseError("Extracted installer changed user files during a conflict")
        existing.unlink()
        planned = run("install", "--max-child-threads", "5")
        if planned.get("status") != "dry_run":
            raise ReleaseError("Extracted installer did not perform dry-run")
        run("install", "--max-child-threads", "5", "--apply")
        run("verify")
        for resource in (package / "skills").glob("*/SKILL.md"):
            if not (skills / resource.parent.name / "SKILL.md").is_file():
                raise ReleaseError("Extracted installer skipped a bundled skill")
        current = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
        previous = tomllib.loads(original.decode())
        if any(current.get(key) != value for key, value in previous.items() if key != "agents") or current["agents"]["max_concurrent_threads_per_session"] != 5:
            raise ReleaseError("Extracted installer changed user model/security/settings")
        if run("install", "--max-child-threads", "5", "--apply").get("status") != "unchanged":
            raise ReleaseError("Extracted installer is not idempotent")
        run("rollback")
        run("rollback", "--apply")
        if (home / "config.toml").read_bytes() != original or (home / "AGENTS.md").read_bytes() != user_instructions:
            raise ReleaseError("Extracted installer rollback failed to restore user bytes")
        if any(skills.glob("*/SKILL.md")) or (home / "harness-machine.json").exists():
            raise ReleaseError("Extracted installer rollback left managed resources")
    return {"status": "passed", "scope": "fresh isolated Codex/skills/state homes; no native model call",
            "user_skill_conflict": "blocked_without_changes", "commands": commands}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=ROOT)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--require-platform", action="append", default=[])
    parser.add_argument("--source-only", action="store_true", help="Python-only runtime without native bundles or development files")
    parser.add_argument("--skip-smoke", action="store_true", help="Build/integrity check only; extracted installer acceptance remains not_run")
    parser.add_argument("--verify", type=Path, help="Verify an existing artifact instead of building")
    args = parser.parse_args(argv)
    try:
        if args.verify:
            value = verify_archive(args.verify)
            archive = args.verify
        else:
            value = build_release(args.source_root, args.output_dir, required_platforms=args.require_platform, source_only=args.source_only)
            archive = Path(value["archive"])
        value["extracted_install_smoke"] = {"status": "not_run"} if args.skip_smoke else smoke_archive(archive)
        for runtime in value.get("runtimes", {}).values():
            runtime["extracted_install_smoke"] = ({"status": "not_run"} if args.skip_smoke
                                                   else smoke_archive(runtime["archive"]))
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, EOFError, subprocess.SubprocessError,
            tarfile.TarError, zipfile.BadZipFile) as error:
        print(json.dumps({"status": "failed", "error": str(error), "type": type(error).__name__}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
