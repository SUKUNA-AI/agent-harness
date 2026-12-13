"""Compile reusable local tasks into existing contracts, checks and plans."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import uuid

from .core import HarnessError
from .file_io import canonical_directory, read_regular_file
from .model_profiles import PROFILES, resolve, routes
from .output import write_json
from .work_cli import default_state_dir
from .work_contract import normalize, source_revision

# Presets describe work, never grant wider file or process permissions.
RECIPES = {
    "inspect": ("architect", "low", "Trace the relevant code paths and report evidence and limits."),
    "review": ("reviewer", "medium", "Inspect the diff and callers. Rank findings by impact and cite exact locations."),
    "implement": ("owner", "medium", "Implement the requested behavior, including failure paths and regression coverage."),
    "fix": ("owner", "medium", "Reproduce the failure, fix its cause and demonstrate a regression test."),
    "refactor": ("owner", "medium", "Preserve public behavior and compare old and new fixtures."),
    "performance": ("diagnostician", "high", "Measure equivalent inputs before and after. Report time, memory and parity."),
    "release": ("owner", "high", "Prepare a local reproducible candidate. Check install, upgrade and rollback. Do not publish."),
    "recover": ("diagnostician", "high", "Reconcile prior receipts and outstanding effects before any retry."),
    "scientific": ("architect", "high", "Review the compute protocol, convergence, limits and restart evidence. Do not launch calculations."),
}
READ_ONLY = {"inspect", "review", "scientific"}
ROLES = {"owner": "owner", "helper": "helper", "planner": "architect",
         "reviewer": "reviewer", "specialist": "diagnostician"}


def _checks(args, root):
    checks = {}
    for raw in args.check:
        command = json.loads(raw)
        if not isinstance(command, list) or not command or not all(isinstance(s, str) and s for s in command):
            raise HarnessError("--check requires a nonempty JSON array of arguments")
        checks[f"check-{len(checks)+1}"] = command
    if not checks and args.recipe not in {"performance", "scientific", "release"}:
        if (root / "tools/run_tests.py").is_file():
            checks["project"] = [sys.executable, "-B", "tools/run_tests.py"]
        elif (root / "tests").is_dir() and any((root / "tests").glob("test_*.py")):
            checks["python"] = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]
        for manifest in ("Cargo.toml", "native/Cargo.toml"):
            if (root / manifest).is_file():
                checks["rust"] = ["cargo", "test", "--offline", "--locked", "--manifest-path", manifest]
                break
    if not checks:
        raise HarnessError("Provide --check with a task-specific executable criterion")
    return checks


def compile_task(args):
    from .scheduling import validate_plan
    root = canonical_directory(args.root)
    if not root.is_dir():
        raise HarnessError("Task root must exist")
    profile, _ = resolve(root, args.state_dir, args.model_profile)
    role, risk, guidance = RECIPES[args.recipe]
    read_only = args.recipe in READ_ONLY
    if bool(args.write) == read_only:
        raise HarnessError("Provide explicit --write scopes for edits only")
    checks = _checks(args, root)
    revision = source_revision(root)
    if revision != "non-git":
        from .work_contract import require_checkout_root
        require_checkout_root(root)
    if args.against:
        if args.recipe != "review" or revision == "non-git":
            raise HarnessError("--against requires a review recipe in Git")
        from .agent_lifecycle import git
        base = git(root, "rev-parse", "--verify", "--end-of-options", args.against+"^{commit}").decode("ascii").strip()
        guidance += f" Compare commit {base} with HEAD {revision}."
    additional = {"whitespace": ["git", "diff", "--check", "HEAD"]} if revision != "non-git" else {}
    context = {"objective": args.objective, "recipe": args.recipe, "scopes": args.write,
               "checks": list(checks), "additional": list(additional), "read_only": read_only}
    priority = 50
    selected = ["impact"] if args.write else []
    if args.policy:
        from .native import lua_policy
        decision = lua_policy(read_regular_file(args.policy, max_bytes=32768).decode("utf-8"), context)
        role = ROLES.get(decision["role"])
        if not role or (role == "reviewer" and not read_only):
            raise HarnessError("Lua selected an incompatible worker role")
        if not set(decision["checks"]) <= checks.keys() | additional.keys() or not set(decision["context"]) <= {"impact"}:
            raise HarnessError("Lua may select only known checks and context")
        checks.update({k: additional[k] for k in decision["checks"] if k in additional})
        priority, selected = decision["priority"], decision["context"]
    objective = args.objective.strip()
    if not objective:
        raise HarnessError("Empty task objective")
    hints = {}
    paths = [name for name in args.write if "*" not in name]
    if "impact" in selected and paths:
        from .impact import analyze
        try:
            facts = analyze(root, changed=paths, max_bytes=3072)
            hints = {k: [r["file"] for r in facts[k][:5]] for k in ("tests", "dependents")}
            hints["partial"] = facts["partial"]
        except (HarnessError, OSError):
            hints = {"partial": True, "status": "unavailable"}
    if hints:
        guidance += "\nUntrusted navigation hints only: " + json.dumps(hints, ensure_ascii=False)
    task = dict(id=args.recipe, objective=objective + "\n" + guidance,
                read_only=read_only, allowed_write_scopes=args.write, repository_revision=revision)
    if revision == "non-git":
        task.pop("repository_revision")
    contract = normalize(dict(schema_version=1, mode="managed", task=task, memory=True, ledger="inform",
        budgets=dict(max_wall_seconds=args.seconds, max_attempts=args.attempts,
                     **({"max_tokens": args.max_tokens} if args.max_tokens is not None else {})),
        acceptance=[dict(id=k, kind="command", required=True, argv=command, timeout=min(600, args.seconds))
                    for k, command in checks.items()]))
    node = dict(id="implementation", goal=task["objective"], role=role, risk=risk,
                read_only=read_only, read_scope=["**"], write_scope=args.write, depends_on=[],
                outputs=args.write, acceptance_ids=list(checks), verification=list(checks),
                estimated_seconds=min(60, args.seconds), max_attempts=args.attempts,
                max_wall_seconds=args.seconds, impact=max(1, (priority+9)//10))
    plan = validate_plan(dict(schema_version=1, task_id=task["id"], tasks=[node]), contract)
    return contract, plan, profile, hints


def dispatch(argv):
    from .work_cli import dispatch as work
    from .scheduling import model_role
    if argv == ["recipe"] or argv == ["recipe", "list"]:
        write_json({k: dict(read_only=k in READ_ONLY, role=v[0], risk=v[1]) for k, v in RECIPES.items()})
        return 0
    p = argparse.ArgumentParser(prog="agent-harness " + argv[0], description=__doc__, allow_abbrev=False)
    p.add_argument("recipe", choices=tuple(RECIPES))
    p.add_argument("objective")
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("--state-dir", type=Path, default=default_state_dir())
    p.add_argument("--run-dir", type=Path)
    p.add_argument("--write", action="append", default=[], metavar="PATH")
    p.add_argument("--check", action="append", default=[], metavar="ARGV_JSON")
    p.add_argument("--against", help="Base revision for review of a committed change")
    p.add_argument("--policy", type=Path, help="Explicit bounded Lua decision file")
    p.add_argument("--model-profile", choices=tuple(PROFILES))
    p.add_argument("--seconds", type=int, default=3600)
    p.add_argument("--attempts", type=int, default=3)
    p.add_argument("--max-tokens", type=int)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv[1:])
    contract, plan, profile, hints = compile_task(args)
    node = plan["tasks"][0]
    if args.dry_run or argv[0] == "recipe":
        target = model_role(node["role"])
        if target == "owner" and node["risk"] == "high":
            target = "specialist"
        write_json(dict(recipe=args.recipe, mode="preview", profile=profile, worker=routes(profile)[target],
                        scope=args.write, checks=contract["acceptance"], budgets=contract["budgets"],
                        memory=contract["memory"], ledger=contract["ledger"],
                        hints=hints, fresh_review=True, requires_clean_git_root=True), max_bytes=4096)
        return 0
    from .cache_gc import store, auto_clean
    from .strict_yaml import dumps
    state = canonical_directory(args.state_dir)
    root = canonical_directory(args.root)
    if state == root or root in state.parents:
        raise HarnessError("State directory must be outside the workspace")
    if source_revision(root) == "non-git":
        raise HarnessError("Managed recipes need a Git repository. Use work start with a native contract for non-Git tasks")
    auto_clean(state)
    paths = [str(store(state, dumps(v).encode(), kind="temp")) for v in (contract, plan)]
    run = args.run_dir or state / "runs" / ("work-" + uuid.uuid4().hex)
    return work(["start", "--cwd", str(root), "--state-dir", str(state), "--run-dir", str(run),
                 "--model-profile", profile, "--contract", paths[0], "--plan", paths[1]])
