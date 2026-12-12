"""Four bounded engineering queries, rg first with explicit version bindings."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from .context import _path, _read, _root
from .core import HarnessError, canonical, digest, snapshot, _git
from .execution_ledger import repository_identity, safe_private, sanitized
from .file_io import read_regular_file

SOURCE_EXTENSIONS = {".py", ".pyi", ".rs", ".js", ".ts", ".tsx", ".jsx", ".c", ".h", ".cpp", ".hpp", ".go", ".java", ".cs"}


def _source(root, name, *, max_bytes=262144, skips=None):
    sanitized(name)
    path = _path(root, name)
    def skipped(reason):
        if skips is not None:
            skips.append({"path": name, "reason": reason})
        return None
    try:
        data, _ = _read(path, max_bytes, root=root, name=name)
    except (OSError, HarnessError):
        return skipped("source_read_unavailable")
    if data is None:
        return skipped("source_byte_bound")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return skipped("source_encoding_unavailable")
    try:
        sanitized(text)
    except HarnessError:
        # Never pass the rejected text (or the exception detail) to the caller.
        return skipped("source_safety_filter")
    return text, hashlib.sha256(data).hexdigest()


def _files(root, inventory=None, *, skips=None):
    """Use the same snapshot inventory, including tracked files now ignored."""
    tree = inventory if inventory is not None else snapshot({"cwd": str(root), "scope": {"exclude": []}})
    names = []
    for name, entry in tree["files"].items():
        name.encode("utf-8", errors="strict")
        if entry.get("kind") == "file" and Path(name).suffix.lower() in SOURCE_EXTENSIONS:
            try:
                sanitized(name)
                _path(root, name)
            except (HarnessError, OSError):
                if skips is None:
                    raise
                skips.append({"path": "<withheld>", "reason": "path_filter"})
                continue
            names.append(name)
    return sorted(names)[:4096], len(names) > 4096, "snapshot_inventory"


def _matches(root, names, tokens, truncations, source_for):
    """One bounded search per file batch, with per-identifier match caps."""
    tokens = list(dict.fromkeys(tokens))
    if not tokens or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", t) for t in tokens):
        raise HarnessError("Symbol lookup requires a bounded identifier")
    hits = {token: [] for token in tokens}

    def record(name, line, matched):
        for token in matched:
            if len(hits[token]) < 8192:
                hits[token].append((name, line))
            elif "global_match_cap" not in truncations:
                truncations.append("global_match_cap")

    rg = shutil.which("rg")
    if rg:
        patterns = [arg for token in tokens for arg in ("-e", token)]
        for start in range(0, len(names), 64):
            batch = names[start:start + 64]
            process = subprocess.run([rg, "--no-config", "--json", "-n", "-F", "-w", *patterns, "--", *batch],
                                     cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            if process.returncode not in {0, 1}:
                raise HarnessError("rg symbol query failed")
            if len(process.stdout) > 4 * 1024 * 1024:
                raise HarnessError("rg result exceeds bounded query budget; narrow scope")
            for raw in process.stdout.splitlines():
                row = json.loads(raw)
                if row.get("type") == "match":
                    data = row["data"]
                    name = data["path"]["text"].replace("\\", "/")
                    if name not in batch:
                        raise HarnessError("rg returned a path outside the source inventory")
                    record(name, data["line_number"], {m["match"]["text"] for m in data["submatches"]})
    else:
        pattern = re.compile(r"\b(?:" + "|".join(tokens) + r")\b")
        for name in names:
            source = source_for(name, remember=False)
            if source:
                for index, line in enumerate(source[0].split("\n"), 1):
                    record(name, index, set(pattern.findall(line)))
    return hits


def query_repository(root, mode, *, revision=None, target=None, changed=(), symbol=None,
                     path=None, trace_file=None, max_bytes=8192, offset=0, use_lsp=False, lsp_server=None, cursor=None):
    if mode not in {"related-tests", "trace-to-code", "change-impact", "symbol-context"}:
        raise HarnessError("Unknown engineering repository query")
    if type(max_bytes) is not int or not 2048 <= max_bytes <= 65536 or type(offset) is not int or offset < 0:
        raise HarnessError("Repository query bounds require 2048..65536 bytes and nonnegative offset")
    root = _root(root)
    sanitized([target, *changed, symbol, path])
    head = _git(root, "rev-parse", "HEAD")
    actual_revision = os.fsdecode(head).strip() if head else "directory"
    if revision:
        expected = _git(root, "rev-parse", "--verify", revision + "^{commit}") if head else None
        if not expected or os.fsdecode(expected).strip() != actual_revision:
            raise HarnessError("Requested revision is not the current checkout; use its isolated worktree")
    tree = snapshot({"cwd": str(root), "scope": {"exclude": []}})
    skipped_sources = []
    names, partial, method = _files(root, tree, skips=skipped_sources)
    rows, consulted, lsp_status = [], {}, "not_requested"
    truncations = ["source_inventory_cap"] if partial else []
    if skipped_sources:
        truncations.append("path_filter")
        partial = True
    inventory_digest = digest({name: tree["files"][name] for name in names})

    def source_for(name, *, remember=True):
        if name not in consulted:
            source = _source(root, name, skips=skipped_sources)
            if source is None:
                truncations.append(skipped_sources[-1]["reason"])
            if not remember:
                return source
            consulted[name] = source
        return consulted[name]

    def add(name, line, rank, reason, *, selected_symbol=None, end_line=None, confidence="heuristic"):
        if len(rows) >= 8192:
            truncations.append("global_row_cap")
            return
        source = source_for(name)
        if not source:
            truncations.append("source_unavailable_or_size_cap")
            return
        lines = source[0].split("\n")
        if not 1 <= line <= max(1, len(lines)):
            return
        rows.append({"file": name, "line": line, "end_line": end_line or line,
            "symbol": selected_symbol, "rank": rank, "reason": reason,
            "sha256": source[1], "confidence": confidence, "column_encoding": "unicode_code_point", "snippet": lines[line - 1][:512] if lines else "",
            "link": {"path": name, "line": line, "revision": actual_revision, "snapshot_id": tree["digest"]}})

    if mode == "trace-to-code":
        if not trace_file:
            raise HarnessError("trace-to-code requires trace_file")
        text = read_regular_file(safe_private(trace_file), max_bytes=1024 * 1024).decode("utf-8")
        sanitized(text)
        frames = re.findall(r'(?:File\s+["\']([^"\']+)["\'],\s*line\s+(\d+)|([\w./\\:-]+\.(?:py|rs|js|ts|tsx|cpp|c|go|java)):(\d+))', text)
        if len(frames) > 256:
            truncations.append("trace_frame_cap")
        for frame in frames[:256]:
            raw_name, number = (frame[0], frame[1]) if frame[0] else (frame[2], frame[3])
            candidate = Path(raw_name)
            if candidate.is_absolute():
                try:
                    name = candidate.resolve().relative_to(root).as_posix()
                except ValueError:
                    continue
            else:
                name = raw_name.replace("\\", "/")
            try:
                _path(root, name)
                if (root / name).is_file():
                    add(name, int(number), 100, "stack frame path and line")
            except (HarnessError, OSError):
                continue
    elif mode == "symbol-context":
        if not symbol or not path:
            raise HarnessError("symbol-context requires symbol and path")
        selected = source_for(path)
        if not selected:
            raise HarnessError("Selected symbol source is unavailable or too large")
        consulted[path] = selected
        if use_lsp:
            try:
                from .lsp import query
                symbols = query(root, path, operation="symbols", server=lsp_server, timeout=10, max_bytes=max_bytes)
                if symbols.get("source", {}).get("sha256") != selected[1]:
                    raise HarnessError("LSP source binding is stale")
                for item in symbols.get("items", []):
                    if item.get("name") == symbol:
                        name = item["path"]
                        source = source_for(name)
                        if not source or source[1] != item["sha256"]:
                            raise HarnessError("LSP definition binding is stale")
                        selected_range = item["range"]
                        add(name, selected_range["start"]["line"], 120, "LSP symbol definition bound to source digest",
                            selected_symbol=symbol, end_line=selected_range["end"]["line"], confidence="semantic")
                lsp_status = "observed"
            except (HarnessError, OSError, ValueError, subprocess.TimeoutExpired):
                lsp_status = "unavailable_or_stale_fallback"
        pattern = re.compile(r"\b(?:def|class|fn|struct|enum|function|interface|trait)\s+" + re.escape(symbol) + r"\b")
        for line, text in enumerate(selected[0].split("\n"), 1):
            if pattern.search(text):
                add(path, line, 100, "direct definition syntax", selected_symbol=symbol)
        for name, line in _matches(root, names, [symbol], truncations, source_for)[symbol]:
            add(name, line, 50, "identifier occurrence; semantic reference not guaranteed", selected_symbol=symbol)
    else:
        targets = [target] if mode == "related-tests" else list(changed)
        if not targets or any(not value for value in targets):
            raise HarnessError("Query requires target or changed paths")
        for target_name in targets:
            _path(root, target_name)
            stem = Path(target_name).stem
            tests = [n for n in names if re.search(r"(?:^|/)(?:tests?|__tests__)(?:/|_)|(?:_test|\.test|\.spec)\.", n) or Path(n).stem.startswith("test_")]
            for name in tests:
                if stem in Path(name).stem:
                    add(name, 1, 90, "test filename corresponds to changed module")
            tokens = [stem] if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", stem) else []
            if mode == "change-impact" and (root / target_name).exists():
                source = source_for(target_name)
                if source:
                    definitions = re.findall(r"\b(?:def|class|fn|struct|function)\s+([A-Za-z_]\w*)", source[0])
                    if len(definitions) > 16:
                        truncations.append("changed_symbol_cap")
                    for token in definitions[:16]:
                        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", token):
                            tokens.append(token)
                        else:
                            truncations.append("unsupported_identifier")
            if tokens:
                hits = _matches(root, tests if mode == "related-tests" else names, tokens, truncations, source_for)
                for idx, token in enumerate(tokens):
                    for name, line in hits[token]:
                        if name != target_name:
                            if idx == 0 and token == stem:
                                add(name, line, 80, "module/import identifier occurrence")
                            else:
                                add(name, line, 60, "changed module symbol occurrence", selected_symbol=token)
    # Re-read bindings after query to reject stale line references.
    for name, source in consulted.items():
        if source and _source(root, name) != source:
            raise HarnessError("Source changed during repository query; repeat on current snapshot")
    after = snapshot({"cwd": str(root), "scope": {"exclude": []}})
    if tree["digest"] != after["digest"]:
        raise HarnessError("Repository changed during query; links are stale")
    unique = {(r["file"], r["line"], r["reason"]): r for r in rows}
    ranked = sorted(unique.values(), key=lambda r: (-r["rank"], r["file"], r["line"]))
    query = {"target": target, "changed": list(changed), "symbol": symbol, "path": path,
             "use_lsp": use_lsp, "trace_digest": hashlib.sha256(text.encode()).hexdigest() if mode == "trace-to-code" else None}
    binding = digest({"snapshot": tree["digest"], "inventory": inventory_digest,
                      "query": query, "engine": "repomap-query-v2", "ordered_rows": ranked})
    if cursor is not None:
        if (not isinstance(cursor, dict) or set(cursor) != {"binding", "position"}
                or cursor["binding"] != binding or type(cursor["position"]) is not int
                or not 0 <= cursor["position"] <= len(ranked)):
            raise HarnessError("STALE_CURSOR: query, inventory or ordered results changed")
        offset = cursor["position"]
    if offset > len(ranked):
        raise HarnessError("Invalid query offset")
    reasons = sorted(set(truncations))
    skipped_sources = sorted({(row["path"], row["reason"]) for row in skipped_sources})
    result = {"schema_version": 2, "mode": mode, "query": query,
        "repository_identity": repository_identity(root), "revision": actual_revision,
        "snapshot_id": tree["digest"], "method": method, "results": [],
        "total_results": None if reasons else len(ranked), "observed_results": len(ranked),
        "offset": offset, "next_page": None, "next_cursor": None,
        "inventory_scope": "snapshot_source_extensions", "inventory_digest": inventory_digest,
        "inventory_complete": not partial, "complete_inventory": not partial,
        "results_complete": not reasons, "truncated": bool(reasons), "truncation_reasons": reasons,
        "skipped_sources": [{"path": name, "reason": reason} for name, reason in skipped_sources[:8]],
        "skipped_source_count": len(skipped_sources), "skipped_sources_omitted": max(0, len(skipped_sources) - 8),
        "resume_supported": True, "terminal_diagnostic": "query_must_be_narrowed" if reasons else None,
        "analysis_kind": "heuristic", "lsp_status": lsp_status,
        "limitations": ["lexical and syntactic ranking; dynamic imports and semantic references may be missing"]}
    # Cursor fields are present during sizing; changing next_page to an integer
    # after selection cannot silently exceed the accepted transport bound.
    for index in range(offset, len(ranked)):
        result["results"].append(ranked[index])
        result["next_page"] = index + 1 if index + 1 < len(ranked) else None
        result["next_cursor"] = {"binding": binding, "position": index + 1} if index + 1 < len(ranked) else None
        if len(canonical(result)) + 2 > max_bytes:
            result["results"].pop()
            result["next_page"] = index
            result["next_cursor"] = {"binding": binding, "position": index}
            break
    if not result["results"] and offset < len(ranked):
        raise HarnessError("BUDGET_TOO_SMALL: a query row and continuation exceed budget")
    if len(canonical(result)) + 2 > max_bytes:
        raise HarnessError("BUDGET_TOO_SMALL: repository query envelope exceeds budget")
    return result


def dispatch(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("related-tests", "trace-to-code", "change-impact", "symbol-context"))
    parser.add_argument("--root", required=True)
    parser.add_argument("--revision")
    parser.add_argument("--target")
    parser.add_argument("--changed", action="append", default=[])
    parser.add_argument("--symbol")
    parser.add_argument("--path")
    parser.add_argument("--trace-file")
    parser.add_argument("--max-bytes", type=int, default=8192)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--cursor", type=json.loads)
    parser.add_argument("--use-lsp", action="store_true")
    parser.add_argument("--lsp-server", nargs="+")
    args = vars(parser.parse_args(argv))
    try:
        value = query_repository(**args)
    except (HarnessError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        import sys
        print(json.dumps({"error": str(error) if isinstance(error, HarnessError) else "Query input unavailable",
                          "type": type(error).__name__}), file=sys.stderr)
        return 2
    from .output import write_json
    write_json(value, max_bytes=args["max_bytes"])
    return 0


def impact_dispatch(argv):
    """Emit a compact change summary without source snippets."""
    import sys
    from .impact import analyze
    from .output import write_json

    parser = argparse.ArgumentParser(description=impact_dispatch.__doc__)
    parser.add_argument("--root", required=True)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--changed", action="append", default=[], help="Explicit relative path (repeatable)")
    choice.add_argument("--since", help="Base Git commit, defaults to HEAD")
    choice.add_argument("--clear-cache", action="store_true", help="Remove this checkout's impact index")
    parser.add_argument("--cache-dir", help="Optional private directory outside the checkout")
    parser.add_argument("--max-bytes", type=int, default=4096)
    args = vars(parser.parse_args(argv))
    try:
        value = analyze(**args)
        write_json(value, max_bytes=args["max_bytes"])
        return 0
    except (OSError, ValueError, HarnessError, ImportError) as error:
        print(json.dumps({"error": str(error) if isinstance(error, HarnessError) else "Impact input unavailable",
                          "type": type(error).__name__}), file=sys.stderr)
        return 2
