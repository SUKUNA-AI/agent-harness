"""Per-invocation Codex policy. Never rewrite a user's Codex configuration."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time
import uuid

from .core import HarnessError
from .file_io import canonical_directory, read_regular_file
from .supervisor_store import atomic_write

ASTRA, SOL = "gpt-6.3-astra", "gpt-6.2-sol"
ROLES = ("coordinator", "planner", "owner", "helper", "reviewer", "specialist")
PROFILES = {
    "balanced": ((ASTRA, "high"), (ASTRA, "high"), (SOL, "high"), (SOL, "medium"), (ASTRA, "high"), (ASTRA, "xhigh")),
    "quality": ((ASTRA, "xhigh"), (ASTRA, "xhigh"), (ASTRA, "high"), (SOL, "medium"), (ASTRA, "xhigh"), (ASTRA, "max")),
    "economy": ((SOL, "medium"), (SOL, "high"), (SOL, "medium"), (SOL, "low"), (SOL, "high"), (SOL, "xhigh")),
}


def routes(profile):
    if profile not in PROFILES:
        raise HarnessError("Unknown Codex model profile")
    return {role: dict(model=model, effort=effort)
            for role, (model, effort) in zip(ROLES, PROFILES[profile], strict=True)}


EXTERNAL = "explicit_external_backend"


def review_profile(supervisor):
    value = (supervisor.state or {}).get("environment", {}).get("model_profile")
    return value if value == EXTERNAL else active(supervisor)


def active(supervisor):
    value = (supervisor.state or {}).get("environment", {}).get("model_profile")
    return value if value in PROFILES else None


def route(supervisor, adapter, role, *, risk="normal", effort=None):
    profile = active(supervisor)
    if not profile:
        return adapter, effort
    if role not in ROLES or not callable(getattr(adapter, "with_model", None)):
        raise HarnessError("No compatible Codex model route for " + str(role))
    if role == "owner" and risk == "high":
        role = "specialist"
    selection = routes(profile)[role]
    adapter = adapter.with_model(selection["model"])
    adapter.harness_route = (supervisor.path, profile, role)
    return adapter, selection["effort"]


def observe(adapter, options, result):
    binding = getattr(adapter, "harness_route", None)
    if not binding:
        return
    path, profile, role = binding
    usage = result.get("usage") or {}
    record = dict(profile=profile, role=role, requested=adapter.requested_model,
                  effective=result.get("effective_model"), effort=options.get("reasoning_effort"),
                  status=result.get("status"), reroutes=len(result.get("model_reroutes") or ()),
                  usage={k: usage.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens")})
    atomic_write(path / "model-usage" / f"{time.time_ns()}-{uuid.uuid4().hex}.json",
                 json.dumps(record, separators=(",", ":")).encode(), exclusive=True)


def _paths(root, state):
    base = canonical_directory(state) / "model-profiles"
    from .execution_ledger import repository_identity
    root = canonical_directory(root)
    key = repository_identity(root, require_git=any((p / ".git").exists() for p in (root, *root.parents)))
    return base / (key + ".json"), base / "default.json"


def resolve(root, state, explicit=None):
    if explicit is not None:
        routes(explicit)
        return explicit, "command"
    for path, scope in zip(_paths(root, state), ("project", "global"), strict=True):
        raw = read_regular_file(path, max_bytes=1024, missing_ok=True)
        if raw is not None:
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get("profile") not in PROFILES:
                raise HarnessError("Invalid saved model profile")
            return value["profile"], scope
    return "balanced", "default"


def probe(adapter, profile, root):
    available = {m["model"]: m["supportedReasoningEfforts"] for m in adapter.list_models(root=root)}
    missing = {f"{m}/{e}" for m, e in PROFILES[profile] if e not in available.get(m, ())}
    if missing:
        raise HarnessError("Unavailable Codex model/effort: " + ", ".join(sorted(missing)))


def dispatch(argv):
    from .work_cli import default_state_dir
    from .output import write_json
    p = argparse.ArgumentParser(prog="agent-harness " + argv[0])
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("--state-dir", type=Path, default=default_state_dir())
    if argv[0] == "usage":
        p.add_argument("--run-dir", type=Path)
        args = p.parse_args(argv[1:])
        if not args.run_dir:
            from .native_observability import usage
            result = usage(args.root, args.state_dir)
        else:
            from .supervisor import Supervisor
            supervisor = Supervisor(args.run_dir, state_dir=args.state_dir if "--state-dir" in argv else None)
            supervisor.load()
            files = sorted((supervisor.path / "model-usage").glob("*.json"))
            from collections import deque
            from .core import canonical
            recent = deque(maxlen=10)
            reroutes = unknown = 0
            for file in files:
                row = json.loads(read_regular_file(file, max_bytes=4096))
                recent.append(row)
                reroutes += row["reroutes"]
                unknown += row["effective"] is None
            accounting = supervisor.receipts().reconcile_usage()
            metrics = supervisor.state["metrics"]
            cached = [c["payload"].get("cached_input_tokens") for c in accounting["completions"].values()
                      if c["payload"]["dispatch_state"] != "not_dispatched_proven"]
            identified = metrics.get("model_invocations") == len(files) and not unknown
            charged = metrics.get("coverage_status") == "complete" and not metrics.get("missing_usage_turns")
            cached_total = sum(cached) if cached and all(type(n) is int for n in cached) else None
            result = dict(profile=active(supervisor), observed=len(files), calls=list(recent),
                          reroutes=reroutes, effective_unknown=unknown,
                          complete=identified and charged, usage_complete=charged, model_identity_complete=identified,
                          totals={k: metrics.get(k) for k in ("input_tokens", "cached_input_tokens",
                              "output_tokens", "model_invocations", "missing_usage_turns", "cost")})
            result["totals"]["cached_input_tokens"] = cached_total
            while len(canonical(result)) > 3970 and result["calls"]:
                result["calls"].pop(0)
            result["omitted"] = len(files) - len(result["calls"])
    else:
        p.add_argument("choice", nargs="?", choices=(*PROFILES, "status", "explain"), default="status")
        p.add_argument("--global", dest="all_projects", action="store_true")
        p.add_argument("--probe", action="store_true", help="Verify model/list without starting a turn")
        args = p.parse_args(argv[1:])
        if args.choice in PROFILES:
            target = _paths(args.root, args.state_dir)[int(args.all_projects)]
            if args.probe:
                from .codex_execution import CodexAdapter
                probe(CodexAdapter(), args.choice, args.root)
            atomic_write(target, json.dumps({"profile": args.choice}).encode())
        profile, scope = resolve(args.root, args.state_dir)
        if args.choice not in PROFILES and args.probe:
            from .codex_execution import CodexAdapter
            probe(CodexAdapter(), profile, args.root)
        result = dict(profile=profile, scope=scope, routes=routes(profile), applies_to="new_work",
                      resume_override="--model-profile", server_reroute="continue_and_record")
        if args.choice in PROFILES:
            result["saved"] = args.choice
    write_json(result)
    return 0
