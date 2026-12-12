"""Read-only, allowlisted configuration inventory; never an effective-config resolver."""
from __future__ import annotations

from pathlib import Path
import re
import tomllib

from .file_io import read_regular_file
from .validation import _json_report


STRING_SETTINGS = (
    "model", "model_provider", "model_reasoning_effort", "model_reasoning_summary",
    "model_verbosity", "service_tier", "profile",
)
INTEGER_SETTINGS = (
    "model_context_window", "model_auto_compact_token_limit", "tool_output_token_limit",
)
AGENT_DEFAULTS = ("default_subagent_model", "default_subagent_reasoning_effort")
SUSPECT_VALUE = re.compile(r"(?i)(?:\bBearer\s|\bsk-[A-Za-z0-9]|https?://[^/\s]+@|(?:api[_-]?key|password|secret)\s*[=:])")


def _text(value: str) -> str:
    return "<redacted>" if len(value) > 200 or "\n" in value or SUSPECT_VALUE.search(value) else value


_INSTRUCTION_FLAGS = {
    "opus_reference": re.compile(r"\bopus\b", re.I),
    "sonnet_reference": re.compile(r"\bsonnet\b", re.I),
    "codex_disabled": re.compile(
        r"\bcodex\b[\s*—:,-]*(?:не (?:использовать|используй|применять)|запрещ[её]н|disabled)"
        r"|(?:не (?:использовать|используй|применять)|(?:do not|never) use)\s+[*`]*codex\b", re.I),
}


def instruction_diagnostics(sources: list[Path], start: str, end: str) -> dict:
    """Report locations only. Mentions are review hints, never authorization to rewrite."""
    rows = []
    seen = {}
    blocks = 0
    for path in dict.fromkeys(sources):
        row = {"source": str(path), "findings": []}
        rows.append(row)
        try:
            data = read_regular_file(path, max_bytes=1024 * 1024, missing_ok=True)
            if data is None:
                row["status"] = "missing"
                continue
            text = data.decode("utf-8-sig")
        except (OSError, ValueError):
            row["status"] = "unreadable"
            continue
        row["status"] = "read"
        count = text.count(start)
        blocks += count
        if count != text.count(end) or (count and text.find(end) < text.find(start)):
            row["findings"].append({"code": "invalid_harness_markers"})
        if count > 1:
            row["findings"].append({"code": "duplicate_harness_blocks"})
        for number, line in enumerate(text.splitlines(), 1):
            if len(row["findings"]) >= 50:
                row["truncated"] = True
                break
            normalized = " ".join(line.casefold().split())
            if len(normalized) >= 32 and any(c.isalpha() for c in normalized):
                if normalized in seen:
                    row["findings"].append({"code": "repeated_instruction_line", "line": number,
                                            "first": seen[normalized]})
                else:
                    seen[normalized] = {"source": str(path), "line": number}
            plain = line.replace("**", "").replace("`", "")
            for flag, pattern in _INSTRUCTION_FLAGS.items():
                if pattern.search(plain):
                    row["findings"].append({"code": flag, "line": number})
    return {"scope": "selected_files_only", "heuristic": True, "files": rows,
            "multiple_harness_blocks": blocks > 1}


def _settings(data: dict, strings: tuple = STRING_SETTINGS, integers: tuple = INTEGER_SETTINGS) -> tuple[dict, list[str]]:
    values = {}
    invalid = []
    for key in (*strings, *integers):
        if key not in data:
            continue
        value = data[key]
        valid = isinstance(value, str) if key in strings else isinstance(value, int) and not isinstance(value, bool)
        if not valid:
            invalid.append(key)
        else:
            values[key] = _text(value) if isinstance(value, str) else value
    return values, invalid


def _source(path: Path, kind: str, data: dict | None = None, name: str | None = None, *, cache: dict | None = None, inspect_agents: bool = True, table: str = "") -> dict:
    result = {"source": str(path), "source_kind": kind, "status": "read", "settings": {}}
    if name is not None:
        result["name"] = _text(name)
    if kind == "agent_role_file":
        result.update(file_stem=path.stem, declared_name=None, name=None)
    if data is None:
        try:
            key = str(path.resolve())
            if cache is not None and key in cache:
                data, error_type = cache[key]
            else:
                try:
                    data, error_type = tomllib.loads(path.read_text(encoding="utf-8-sig")), None
                except (OSError, ValueError) as error:
                    data, error_type = None, type(error).__name__
                if cache is not None:
                    cache[key] = data, error_type
            if error_type:
                result.update(status="unreadable", error_type=error_type)
                return result
        except (OSError, ValueError, RuntimeError) as error:
            # TOML errors or arbitrary instruction text must not become a way
            # to print user config contents into the diagnostic report.
            result.update(status="unreadable", error_type=type(error).__name__)
            return result
    result["settings"], invalid = _settings(data)
    warnings = []
    if kind == "agent_role_file":
        declared = data.get("name")
        if isinstance(declared, str) and declared.strip():
            result["declared_name"] = result["name"] = _text(declared)
        else:
            warnings.append("missing_or_invalid_declared_role_name")
    if inspect_agents and "agents" in data:
        agents = data["agents"]
        if not isinstance(agents, dict):
            invalid.append("agents")
        else:
            defaults, bad_defaults = _settings(agents, AGENT_DEFAULTS, ())
            result["agent_defaults"] = defaults
            invalid.extend("agents." + field for field in bad_defaults)
            refs = []
            for role, values in sorted(agents.items()):
                if not isinstance(values, dict) or "config_file" not in values:
                    continue
                ref = {"role_name": _text(role), "declaring_source": str(path), "declaring_table": (table + "." if table else "") + "agents." + _text(role)}
                filename = values["config_file"]
                if not isinstance(filename, str) or not filename.strip() or _text(filename) != filename:
                    ref.update(status="invalid_config_file", error_type="invalid_or_redacted_path")
                else:
                    ref["config_file"] = filename
                    target = Path(filename)
                    if not target.is_absolute():
                        target = path.parent / target
                    ref["configuration"] = _source(target, "agent_role_config", cache=cache, inspect_agents=False)
                refs.append(ref)
            if refs:
                result["agent_role_references"] = refs
    if invalid:
        result["invalid_setting_types"] = invalid
    window = result["settings"].get("model_context_window")
    threshold = result["settings"].get("model_auto_compact_token_limit")
    if isinstance(window, int) and window <= 0:
        warnings.append("non_positive_declared_context_window")
    if result["settings"].get("tool_output_token_limit", 1) <= 0:
        warnings.append("non_positive_tool_output_limit")
    if isinstance(threshold, int) and isinstance(window, int) and threshold >= window:
        warnings.append("compaction_threshold_at_or_above_declared_context_window")
    if isinstance(threshold, int) and threshold <= 0:
        warnings.append("non_positive_compaction_threshold_runtime_semantics_not_inferred")
    if warnings:
        result["warnings"] = warnings
    return result


def _catalog(home: Path) -> tuple[dict, dict]:
    """Untrusted local hints only. Never return templates, instructions or raw model rows."""
    summary = {"source": "models_cache.json", "runtime_verified": False}
    try:
        raw = read_regular_file(home / "models_cache.json", max_bytes=4 * 1024 * 1024, missing_ok=True)
        if raw is None:
            return {**summary, "status": "missing"}, {}
        data = _json_report(raw)
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            raise ValueError
        catalog = {}
        for row in models:
            slug = row.get("slug") if isinstance(row, dict) else None
            if not isinstance(slug, str) or not slug.strip() or slug in catalog:
                raise ValueError
            levels = row.get("supported_reasoning_levels")
            efforts = set()
            if isinstance(levels, list):
                for item in levels:
                    level = item.get("effort") if isinstance(item, dict) else item
                    if not isinstance(level, str) or not level:
                        efforts.clear()
                        break
                    efforts.add(level)
            maximum = row.get("max_context_window") or row.get("context_window")
            if type(maximum) is not int or maximum <= 0:
                maximum = None
            catalog[slug] = efforts, maximum
    except (OSError, ValueError, RecursionError):
        return {**summary, "status": "unreadable_or_invalid"}, {}
    return {**summary, "status": "read", "model_count": len(catalog)}, catalog


def _compatibility(settings, catalog, *, child=False):
    model = settings.get("default_subagent_model" if child else "model")
    effort = settings.get("default_subagent_reasoning_effort" if child else "model_reasoning_effort")
    if not model or model == "<redacted>":
        return {"status": "model_unspecified_or_redacted"}
    if model not in catalog:
        return {"status": "model_not_in_cache" if catalog else "catalog_unavailable"}
    efforts, maximum = catalog[model]
    warnings = []
    if effort and effort != "<redacted>" and efforts and effort not in efforts:
        warnings.append("reasoning_effort_not_in_cached_levels")
    window = settings.get("model_context_window")
    threshold = settings.get("model_auto_compact_token_limit")
    if maximum and window and window > maximum:
        warnings.append("context_window_exceeds_cached_limit")
    if maximum and threshold and threshold >= maximum:
        warnings.append("compaction_threshold_at_or_above_cached_limit")
    return {"status": "cached_model_found", "warnings": warnings,
            "effort_checked": bool(effort and effort != "<redacted>" and efforts),
            "cached_context_limit": maximum}


def model_configuration(home: Path, base_config: dict) -> dict:
    """Inventory sources without guessing precedence, selected profile, or CLI overrides."""
    cache = {}
    profiles = [
        _source(path, "profile_file", name=path.name.removesuffix(".config.toml"), cache=cache)
        for path in sorted(home.glob("*.config.toml")) if path.is_file()
    ]
    roles = [
        _source(path, "agent_role_file", cache=cache, inspect_agents=False)
        for path in sorted((home / "agents").glob("*.toml")) if path.is_file()
    ]
    # Older configs can still contain inline profiles. Report their explicit
    # values with an origin, without claiming this client loads that format.
    inline_profiles = []
    inline = base_config.get("profiles", {})
    if isinstance(inline, dict):
        for name, values in sorted(inline.items()):
            if isinstance(values, dict):
                row = _source(home / "config.toml", "inline_profile_table", values, name, cache=cache, table="profiles." + _text(name))
                row["table"] = "profiles." + _text(name)
                inline_profiles.append(row)
    names = {}
    for role in roles:
        name = role.get("declared_name")
        if name and name != "<redacted>":
            names.setdefault(name, []).append(role["source"])
    base = _source(home / "config.toml", "base_config", base_config, cache=cache)
    summary, catalog = _catalog(home)
    for source in [base, *profiles, *inline_profiles, *roles]:
        source["compatibility"] = _compatibility(source["settings"], catalog)
        if source.get("agent_defaults"):
            source["agent_defaults_compatibility"] = _compatibility(source["agent_defaults"], catalog, child=True)
        for ref in source.get("agent_role_references", []):
            if "configuration" in ref:
                role = ref["configuration"]
                role["compatibility"] = _compatibility(role["settings"], catalog)
    return {
        "observation": "files_only",
        "effective_runtime": "unknown_until_client_probe",
        "base": base,
        "model_catalog": summary,
        "profile_files": profiles,
        "inline_profile_tables": inline_profiles,
        "agent_role_files": roles,
        "declared_role_name_collisions": [{"name": name, "sources": paths} for name, paths in sorted(names.items()) if len(paths) > 1],
        "role_settings": "Declared fields only; support and ignored overrides depend on the observed client, not file presence",
        "profile_selection": "not_observed; a configured name is not proof of the active --profile",
        "inheritance": "Missing role/profile fields inherit or use runtime defaults; this report does not resolve them",
        "limits": "Cache may be stale or provider-specific. CLI/session/project/managed overrides and actual model limits are not observed",
    }
