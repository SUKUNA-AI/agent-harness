"""Short local change analysis. Heuristics only, never test or acceptance evidence."""
from __future__ import annotations

import ast
from contextlib import ExitStack
import hashlib
from functools import partial
from itertools import groupby
from types import SimpleNamespace
import json
import os
from pathlib import Path
import re
import warnings

from .context import _path, _root
from .core import HarnessError, _git, canonical, digest
from .file_io import FileReadError, ParentDirectory, _read_regular_file, hash_regular_siblings
from . import native
from .execution_ledger import sanitized
from .impact_cache import locked_cache
from .repomap_queries import SOURCE_EXTENSIONS

MAX_TOTAL = 64 * 1024 * 1024
MAX_FACTS = 250000
MAX_TARGETS = 128
MAX_LOCAL = 4096
MAX_DELTA = 4096
TEST = re.compile(r"(?:^|/)(?:tests?|__tests__)(?:/|_)|(?:_test|\.test|\.spec)\.")
PARTIAL = {"syntax_fallback", "file_fact_cap"}
IDENTIFIER = re.compile(r"\b[A-Za-z_]\w{0,127}\b")
DEFINITION = re.compile(r"\b(?:def|class|fn|struct|function|trait|enum|interface|func)\s+([A-Za-z_]\w*)")
IMPORT = re.compile(r"(?:^|\s)(?:import|use|mod|from|require|#include)\b")


def _identifier(name):
    # Avoid storing any source identifiers, string literals or snippets.
    return hashlib.sha256(name.encode()).hexdigest()[:32]


def _family(name):
    extension = Path(name).suffix.lower()
    for family in ((".py", ".pyi"), (".js", ".jsx", ".ts", ".tsx"), (".c", ".h", ".cpp", ".hpp")):
        if extension in family:
            return family[0]
    return extension


def _module(name):
    path = Path(name)
    return path.parent.name if path.stem == "__init__" else path.stem


def _extract(name, text):
    imports, definitions, refs, reasons = {}, {}, {}, set()

    def add(group, token, line):
        if len(group) < MAX_LOCAL:
            group.setdefault(_identifier(token), line)
        else:
            reasons.add("file_fact_cap")

    tree = None
    if Path(name).suffix.lower() in {".py", ".pyi"}:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            reasons.add("syntax_fallback")
    if tree is not None:
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                add(definitions, node.name, node.lineno)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                add(imports, node.module.split(".")[-1], node.lineno)
            if isinstance(node, (ast.ImportFrom, ast.Import)):
                for alias in node.names:
                    add(imports, alias.name.split(".")[-1], alias.lineno)
            elif isinstance(node, (ast.Name, ast.Attribute)):
                add(refs, node.id if isinstance(node, ast.Name) else node.attr, node.lineno)
    else:
        for line, value in enumerate(text.split("\n"), 1):
            for token in DEFINITION.findall(value):
                add(definitions, token, line)
            group = imports if IMPORT.search(value) else refs
            for token in IDENTIFIER.findall(value):
                add(group, token, line)
    return [imports, definitions, refs, sorted(reasons)]


_HASH = re.compile(r"[a-f0-9]{32}")


def _decode(payload, lines):
    if payload is None:
        return None
    try:
        record = json.loads(payload)
        if (isinstance(record, list) and len(record) == 4 and isinstance(record[3], list)
                and len(record[3]) <= len(PARTIAL) and set(record[3]) <= PARTIAL
                and all(isinstance(group, dict) and len(group) <= MAX_LOCAL and all(
                    _HASH.fullmatch(key) and type(line) is int and 1 <= line <= lines
                    for key, line in group.items()) for group in record[:3])):
            return record
    except (TypeError, ValueError, RecursionError):
        pass
    return None


def _source_bytes(paths, files, reasons, load):
    if not load:
        # Select before dispatch. Never hide a native refusal by retrying.
        names = sorted(paths, key=lambda n: str(paths[n][0].parent))
        inputs = [paths[name][0] for name in names]
        mode = native._mode()
        if mode == "native" or (mode == "auto" and os.name != "nt"):
            rows = native.hash_files(inputs, max_bytes=262144)
        else:
            if mode == "auto":
                native.find_binary()  # Still verify the installed binary.
            rows = []
            for _, group in groupby(inputs, key=lambda path: str(path.parent)):
                rows.extend(hash_regular_siblings(list(group), max_bytes=262144))
        for name, row in zip(names, rows, strict=True):
            if Path(row["path"]) != paths[name][0] or row["bytes"] != paths[name][1]:
                raise HarnessError("Source changed during impact analysis")
            files[name] = row["sha256"]
        return {}
    # Reuse the pinned ancestor chain for adjacent siblings. A leaf still
    # requires two reads and identity checks, independent of its timestamps.
    sources = {}
    for _, siblings in groupby(sorted(paths.items()), key=lambda pair: pair[1][0].parent):
        with ExitStack() as stack:
            parent = None
            for name, (path, size) in siblings:
                if parent is None:
                    parent = stack.enter_context(ParentDirectory(path))
                leaf = SimpleNamespace(open=partial(parent.open, name=path.name), check=parent.check)
                try:
                    data = _read_regular_file(path, max_bytes=size, parent=leaf)
                except (FileReadError, OSError):
                    files[name] = "unavailable"
                    reasons.add("source_read_unavailable")
                    continue
                files[name] = hashlib.sha256(data).hexdigest()
                sources[name] = data
    return sources


def _source_inventory(root, selected, reasons, *, load):
    """Fingerprint exactly the inputs used by impact; never a full acceptance snapshot."""
    git = _git(root, "rev-parse", "--show-toplevel", "HEAD")
    head = None
    if git:
        location, _, revision = git.rstrip(b"\n").rpartition(b"\n")
        head = revision.decode("ascii")
    else:
        location = (_git(root, "rev-parse", "--show-toplevel") or b"").rstrip(b"\n")
    if location and Path(os.fsdecode(location)).resolve() == root:
        raw = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
        if raw is None:
            raise HarnessError("Git inventory unavailable")
        paths = {name for name in raw.decode("utf-8").split("\0") if name}
        kind = "git"
    else:
        if (root / ".git").exists() or (root / ".git").is_symlink():
            raise HarnessError("Git inventory unavailable; cannot safely apply ignore rules")

        def fail(error):
            raise HarnessError("Directory inventory unavailable") from error

        paths = set()
        for directory, dirs, files in os.walk(root, onerror=fail, followlinks=False):
            retained = []
            for item in dirs:
                if item == ".git":
                    continue
                path = Path(directory) / item
                if path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400:
                    reasons.add("path_filter")
                else:
                    retained.append(item)
            dirs[:] = retained
            paths.update((Path(directory) / f).relative_to(root).as_posix() for f in files if f != ".git")
        kind, head = "directory", None
    names = sorted((name for name in paths if Path(name).suffix.lower() in SOURCE_EXTENSIONS),
                   key=lambda n: (n not in selected, n))
    if len(names) > 4096:
        reasons.add("source_inventory_cap")
    total = 0
    files, pending = {}, {}
    try:
        sanitized(names[:4096])
        safe_names = True
    except HarnessError:
        safe_names = False
    for name in names[:4096]:
        try:
            if not safe_names:
                sanitized(name)
            path = _path(root, name)
            info = path.lstat()
        except FileNotFoundError:
            files[name] = "missing"
            continue
        except (HarnessError, OSError):
            reasons.add("path_filter")
            files[name] = "withheld"
            continue
        if info.st_size > 262144:
            reasons.add("source_byte_bound")
            files[name] = "oversize"
            continue
        total += info.st_size
        if total > MAX_TOTAL:
            reasons.add("total_source_byte_cap")
            break
        pending[name] = (path, info.st_size)
    sources = _source_bytes(pending, files, reasons, load)
    with ParentDirectory(root / ".impact-root-binding") as parent:
        identity = parent.physical_identity()
    return {"root": identity, "kind": kind, "head": head, "names": digest(names), "files": files}, sources


def _inventory(tree, sources, cache, stats, reasons):
    count = 0
    facts = {}
    for name, data in sources.items():
        try:
            text = data.decode("utf-8")
            sanitized(text)
        except UnicodeDecodeError:
            reasons.add("source_encoding_unavailable")
            continue
        except HarnessError:
            reasons.add("source_safety_filter")
            continue
        sha = tree["files"][name]
        record = None
        if cache is not None:
            key = cache.key(name, sha)
            record = _decode(cache.get(key), text.count("\n") + 1)
        if record is None:
            stats["parsed"] += 1
            record = _extract(name, text)
            if cache is not None:
                cache.put(key, canonical(record))
        else:
            stats["hits"] += 1
        count += sum(map(len, record[:3]))
        if count > MAX_FACTS:
            reasons.add("fact_cap")
            break
        facts[name] = record[:3]
        reasons.update(record[3])
    return facts


def _git_delta(root, revision):
    raw = _git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--name-status", "-z", revision, "--")
    others = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if raw is None or others is None:
        raise HarnessError("Git change inventory unavailable")
    fields = raw.decode("utf-8").split("\0")
    if fields[-1] or len(fields) % 2 != 1:
        raise HarnessError("Invalid Git change inventory")
    statuses = {"A": "added", "D": "deleted", "M": "modified", "T": "type_changed", "U": "unmerged"}
    delta = {name: statuses.get(status, "other") for status, name in zip(fields[::2], fields[1::2])}
    delta.update({name: "untracked" for name in others.decode("utf-8").split("\0") if name})
    return delta


def _changes(root, tree, changed, since):
    if changed:
        if since is not None:
            raise HarnessError("Choose either --changed or --since")
        for name in changed:
            sanitized(name)
            _path(root, name)
        return None, dict.fromkeys(changed, "selected")
    if tree["kind"] != "git":
        raise HarnessError("Use --changed outside a Git checkout root")
    since = "HEAD" if since is None else since
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./~^-]{0,255}", since):
        raise HarnessError("Use a bounded Git commit reference")
    raw = _git(root, "rev-parse", "--verify", "--end-of-options", since + "^{commit}")
    if not raw or not re.fullmatch(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})", raw.strip()):
        raise HarnessError("Cannot resolve --since to a commit; use --changed for explicit files")
    base = raw.strip().decode("ascii")
    return base, _git_delta(root, base)


def _rank(facts, targets):
    """Use direct edges in both directions and one extra import hop for tests."""
    rows = {kind: {} for kind in ("tests", "dependents", "dependencies")}

    def offer(kind, name, line, rank, reason, via):
        candidate = (-rank, via, line, reason)
        if name not in rows[kind] or candidate < rows[kind][name]:
            rows[kind][name] = candidate

    modules, definitions = {}, {}
    for name in sorted(targets):
        modules.setdefault(_family(name), {})[_identifier(_module(name))] = name
    for name in sorted(targets & facts.keys()):
        for token in facts[name][1]:
            definitions.setdefault(_family(name), {}).setdefault(token, name)
    direct = {}
    test_patterns = [(target, re.compile(r"(?:^|[_.-])" + re.escape(_module(target)) + r"(?:$|[_.-])"))
                     for target in sorted(targets) if _module(target)]
    test_files = []
    for name, (imports, _, refs) in facts.items():
        is_test = bool(TEST.search(name))
        if is_test:
            test_files.append(name)
        if name in targets:
            if is_test:
                offer("tests", name, 1, 120, "changed_test", name)
            continue
        kind = "tests" if is_test else "dependents"
        family = _family(name)
        local, symbols = modules.get(family, {}), definitions.get(family, {})
        for token in imports.keys() & local.keys():
            offer(kind, name, imports[token], 110, "import_name", local[token])
            direct.setdefault(family, {})[_identifier(_module(name))] = name
        for group in (imports, refs):
            for token in group.keys() & symbols.keys():
                offer(kind, name, group[token], 70, "symbol_name", symbols[token])
        if is_test:
            stem = Path(name).stem
            for target, pattern in test_patterns:
                if pattern.search(stem):
                    offer("tests", name, 1, 90, "filename", target)
    for name in test_files:
        local = direct.get(_family(name), {})
        for token in facts[name][0].keys() & local.keys():
            offer("tests", name, facts[name][0][token], 80, "indirect_import", local[token])
    imported = {}
    for target in sorted(targets & facts.keys()):
        for token in facts[target][0]:
            imported.setdefault((_family(target), token), target)
    for name in facts.keys() - targets:
        token = (_family(name), _identifier(_module(name)))
        if token in imported:
            offer("dependencies", name, 1, 100, "imported_by_target", imported[token])
    return {kind: [{"file": name, "line": line, "reason": reason, "via": via}
                   for name, (_, via, line, reason) in sorted(items.items(), key=lambda pair: (pair[1][0], pair[0]))]
            for kind, items in rows.items()}


def _bounded(result, groups, reasons, limit):
    result.update({kind: [] for kind in groups})
    result["observed"] = {kind: len(items) for kind, items in groups.items()}
    result.update(partial=True, reasons=sorted(reasons | {"output_byte_cap"}))
    remaining = limit - len(canonical(result)) - 2
    # Round-robin to preserve examples of each kind even with large deltas.
    truncated = False
    for index in range(max(map(len, groups.values()))):
        for kind, items in groups.items():
            if index < len(items):
                size = len(canonical(items[index])) + bool(result[kind])
                if size <= remaining:
                    result[kind].append(items[index])
                    remaining -= size
                else:
                    truncated = True
    if not truncated:
        result.update(partial=bool(reasons), reasons=sorted(reasons))
    if len(canonical(result)) + 2 > limit:
        raise HarnessError("BUDGET_TOO_SMALL: impact envelope exceeds budget")
    return result


def analyze(root, *, changed=(), since=None, cache_dir=None, max_bytes=4096, clear_cache=False):
    if type(max_bytes) is not int or not 2048 <= max_bytes <= 65536:
        raise HarnessError("Impact budget must be 2048..65536 bytes")
    root = _root(root)
    if clear_cache:
        if not cache_dir or changed or since is not None:
            raise HarnessError("Use --clear-cache with only --root and --cache-dir")
        with locked_cache(root, cache_dir, clear=True) as cleared:
            return {"schema_version": 1, "mode": "clear_impact_cache", "cleared": cleared}
    reasons = set()
    if len(changed) > MAX_TARGETS:
        raise HarnessError("Too many explicit targets; narrow the query")
    tree, sources = _source_inventory(root, changed, reasons, load=True)
    base, changes = _changes(root, tree, changed, since)
    delta, targets = [], set()
    if len(changes) > MAX_DELTA:
        reasons.add("delta_cap")
    for name in sorted(changes)[:MAX_DELTA]:
        try:
            sanitized(name)
            _path(root, name)
        except (HarnessError, OSError):
            reasons.add("path_filter")
            continue
        delta.append({"file": name, "status": changes[name]})
        if Path(name).suffix.lower() in SOURCE_EXTENSIONS:
            if len(targets) < MAX_TARGETS:
                targets.add(name)
            else:
                reasons.add("target_cap")
        else:
            reasons.add("unsupported_target")
    stats = {"status": "disabled", "hits": 0, "parsed": 0}
    with ExitStack() as stack:
        cache = None
        if cache_dir is not None:
            cache = stack.enter_context(locked_cache(root, cache_dir))
            stats["status"] = "enabled"
        if cache is not None:
            cache.prune({cache.key(name, tree["files"][name]) for name in sources})
        facts = _inventory(tree, sources, cache, stats, reasons)
        for target in targets - facts.keys():
            if changes[target] != "deleted":
                reasons.add("target_unavailable")
        groups = {"delta": delta, **_rank(facts, targets)}
        if base and changes != _git_delta(root, base):
            raise HarnessError("Change inventory is stale; repeat the query")
        after, _ = _source_inventory(root, changed, reasons, load=False)
        if tree != after:
            raise HarnessError("Repository changed during impact analysis")
    result = {"schema_version": 1, "mode": "impact", "analysis_kind": "heuristic",
              "snapshot_scope": "impact_sources_v1", "snapshot_id": digest([tree, base, changes]),
              "revision": tree["head"],
              "since": base, "cache": stats,
              "limitations": ["Name matching may miss dynamic imports or confuse same-named modules."]}
    return _bounded(result, groups, reasons, max_bytes)
