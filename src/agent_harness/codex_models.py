"""Versioned Codex transport contract and bounded, no-turn model discovery."""
from __future__ import annotations

import re

from .core import HarnessError

STRICT_VERSIONS = frozenset({"codex-cli 0.167.0", "codex-cli 0.177.1"})
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max", "ultra", "persistent"})
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:+-]{0,255}")


def model_name(value):
    if not isinstance(value, str) or not _MODEL.fullmatch(value):
        raise HarnessError("Invalid explicit Codex model identity")
    return value


def model_catalog(client):
    """Project only model identifiers and the native effort/default metadata."""
    from .codex_tool_catalog import MAX_CURSOR_BYTES

    params = {"includeHidden": True, "limit": 100}
    rows, seen, ids = [], set(), set()
    for _ in range(64):
        page = client.request("model/list", dict(params))
        data = page.get("data")
        if not isinstance(data, list) or len(data) + len(rows) > 4096:
            raise HarnessError("Native model/list unavailable or exceeds bound")
        for item in data:
            if not isinstance(item, dict):
                raise HarnessError("Malformed native model/list entry")
            ident = model_name(item.get("id"))
            model = model_name(item.get("model"))
            default = item.get("defaultReasoningEffort")
            options = item.get("supportedReasoningEfforts")
            if (ident in ids or type(item.get("isDefault")) is not bool
                    or type(item.get("hidden")) is not bool
                    or not isinstance(default, str) or not 1 <= len(default) <= 64
                    or not isinstance(options, list) or len(options) > 64):
                raise HarnessError("Invalid or duplicate native model/list entry")
            ids.add(ident)
            efforts = []
            for option in options:
                effort = option.get("reasoningEffort") if isinstance(option, dict) else None
                if not isinstance(effort, str) or not 1 <= len(effort) <= 64 or effort in efforts:
                    raise HarnessError("Invalid native reasoning option")
                efforts.append(effort)
            rows.append({"id": ident, "model": model, "hidden": item["hidden"],
                         "isDefault": item["isDefault"], "defaultReasoningEffort": default,
                         "supportedReasoningEfforts": efforts})
        cursor = page.get("nextCursor")
        if cursor is None:
            return rows
        if not isinstance(cursor, str) or not cursor or len(cursor.encode()) > MAX_CURSOR_BYTES or cursor in seen:
            raise HarnessError("Invalid native model/list cursor")
        seen.add(cursor)
        params["cursor"] = cursor
    raise HarnessError("Native model/list page bound exceeded")


def validate_reroute(source, target, reason, current):
    if model_name(source) != current or model_name(target) == source:
        raise HarnessError("Native model reroute chain changed")
    if not isinstance(reason, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", reason):
        raise HarnessError("Invalid native model reroute reason")
    return target
