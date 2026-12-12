"""Compact recorded run views. No dispatch, repair, resume or fresh acceptance."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from . import presentation as view
from .core import HarnessError, digest
from .file_io import ParentDirectory, read_regular_file
from .output import write_json, write_utf8


def _items(rows):
    return {"total": len(rows), "items": rows[:view.MAX_ITEMS], "omitted": max(0, len(rows) - view.MAX_ITEMS)}


def _identity(state):
    return {key: view._identifier(state[key]) for key in ("run_id", "task_id")}


def _frame(state):
    core = "current_attempt" in state
    return {**_identity(state), "status": view._status(state["status"]) if core else state["status"],
            "version": state["checkpoints"] if core else state["generation"],
            "attempt": view._identifier(state["current_attempt"]) if core else state["attempts_used"],
            "contract_digest": view._sha(state["contract_digest"]),
            "candidate_digest": view._sha(state.get("candidate_digest")),
            "checks": {view._identifier(c["id"]): c["status"] for c in state.get("acceptance", [])},
            "owners": {view._identifier(key): view._status(owner.get("status"))
                       for key, owner in state.get("owners", {}).items()}}


def _core(run, action, since, against, offset):
    state = view._state(view._json(run, "state.json"))
    contract = view._contract(run, state)
    current = _frame(state)
    version = current["version"]
    if type(version) is not int or not 0 <= version <= 1_000_000:
        raise HarnessError("Invalid checkpoint version")
    checks = view._checks(run, state, contract, max_items=view.MAX_CHECKS)
    rows = []
    for index, check in enumerate(contract["checks"]):
        status = checks["items"][index]["recorded_status"] if index < checks["inspected"] else "not_inspected"
        expected = "passed" if check["kind"] == "command" else "satisfied"
        if status in {"passed", "satisfied"} and (status != expected or not current["candidate_digest"]):
            status = "unconfirmed"
        rows.append(dict(id=check["id"], status=status, required=check["required"]))
    blockers = []
    if any(v.get("status") not in {"confirmed", "failed"} for v in state.get("operations", {}).values()):
        blockers.append("reconcile_operations")
    if any(v.get("needs_native_reconciliation") for v in state.get("owners", {}).values()):
        blockers.append("reconcile_native_owners")
    if any(v.get("status") == "running" for v in state.get("processes", {}).values()):
        blockers.append("inspect_running_processes")
    events, previous = [], None
    if action in {"diff", "replay"} and not against:
        start = offset + (since if since is not None else (version if action == "diff" else 0))
        if start > version or (action == "diff" and not start):
            raise HarnessError("No matching checkpoint")
        stop = start + 1 if action == "diff" else min(version, start + view.MAX_ITEMS) + 1
        for number in range(start if action == "diff" else start + 1, stop):
            record = view._checkpoint_record(run, number)
            saved, bound = record["state"], record["contract"]
            if (_identity(saved) != _identity(state) or _identity(bound) != _identity(state)
                    or saved["contract_digest"] != digest(bound) or saved["current_attempt"] != bound["attempt_id"]):
                raise HarnessError("Foreign checkpoint")
            previous = _frame(saved)
            events.append(dict(version=number, kind="checkpoint", status=previous["status"],
                               attempt=previous["attempt"], digest=record["digest"]))
    if view._json(run, "state.json") != state:
        raise HarnessError("Run changed during inspection")
    return dict(mode="core", current=current, checks=rows, blockers=blockers, previous=previous, events=events,
                event_count=version - (since or 0), goal=contract["goal"], root=contract.get("cwd"),
                requirements=[], review="unknown", reason=state.get("attempt_reason"), state_dir=None)


def _automatic_check(store, state, contract, plan_digest):
    """Match the recorded controller check to the current core verification attempt.

    Core generations can advance independently of model attempts. Never follow
    an arbitrary core_run path or re-run the controller's workspace checks.
    """
    generation = contract.get("mission", {}).get("generation", 1)
    directory = store.root / ("verification" if generation == 1 else f"verification-mission-{generation}")
    if not state["core_run"] or Path(state["core_run"]) != directory or not state["candidate_digest"]:
        return None
    run = SimpleNamespace(path=directory)
    try:
        core = view._state(view._json(run, "state.json"))
        if _identity(core) != _identity(state) or core.get("candidate_digest") != state["candidate_digest"]:
            return None
        attempt = core["current_attempt"]
        required = {}
        for check in contract["acceptance"]:
            if check["kind"] != "command" or not check["required"]:
                continue
            key = view._identifier(check["id"])
            result = view._json(run, f"attempts/{attempt}/checks/{key}/result.json", view.MAX_RESULT_BYTES)
            if (result.get("status") != "passed" or result.get("attempt_id") != attempt
                    or result.get("check_id") != key or result.get("candidate_digest") != state["candidate_digest"]
                    or result.get("contract_digest") != core["contract_digest"] or _identity(result) != _identity(core)
                    or result.get("digest") != digest({k: v for k, v in result.items() if k != "digest"})):
                return None
            required[key] = digest(result)
        if core != view._json(run, "state.json"):
            return None
    except (OSError, HarnessError, ValueError, KeyError, TypeError):
        return None
    expected = dict(kind="self_review", schema_version=1, verdict="passed", run_id=state["run_id"],
                    profile=state["environment"]["model_profile"], plan_digest=plan_digest,
                    candidate_digest=state["candidate_digest"], contract_digest=state["contract_digest"],
                    attempt=attempt, required_checks=required)
    for row in reversed(store.rows):
        event = row["payload"]
        if (type(event.get("schema_version")) is int and type(event.get("changed_count")) is int
                and event["changed_count"] >= 0 and view._sha(event.get("baseline_digest"))
                and view._sha(event.get("changed_paths_digest"))
                and event == dict(expected, baseline_digest=event["baseline_digest"],
                                  changed_paths_digest=event["changed_paths_digest"], changed_count=event["changed_count"])):
            return digest(event)
    return None


def _review(records, state, plan_digest, self_ref):
    if not state["candidate_digest"] or not (plan_digest or self_ref):
        return "unknown"
    index = {r["record_id"]: r for r in records}
    for record in reversed(records):
        payload = record["payload"]
        if record["node_id"] != "@review" or record["plan_digest"] != plan_digest:
            continue
        if record["record_type"] == "invocation_intent" and payload["candidate_digest"] == state["candidate_digest"]:
            return "unknown"  # Newer review has not published a verdict.
        if record["record_type"] != "review" or payload["candidate_digest"] != state["candidate_digest"]:
            continue
        completion = index.get(payload["completion_ref"])
        if not completion or completion["record_type"] != "completion" or completion["payload"]["outcome"] != "completed":
            return "unknown"
        intent = index.get(completion["payload"]["intent_ref"])
        if (not intent or intent["record_type"] != "invocation_intent"
                or intent["payload"]["candidate_digest"] != state["candidate_digest"]
                or any(intent[k] != completion[k] or completion[k] != record[k] for k in
                       ("schema_version", "invocation_id", "node_id", "attempt_id", "plan_digest"))
                or intent["payload"].get("contract_digest") != state["contract_digest"]
                or self_ref and any(self_ref not in row["input_refs"] for row in (intent, completion, record))
                or intent["payload"].get("review_binding") != payload.get("review_binding")):
            return "unknown"
        return payload["verdict"]
    return "unknown"


def _managed(run, action, since, against, offset):
    from .execution_receipts import ExecutionReceipts
    from .plan_quality import RUNTIME_STATE_SCHEMA
    from .supervisor_store import SupervisorStore, MAX_JOURNAL_BYTES

    class RecordedJournal(SupervisorStore):
        # A regular snapshot lease writes to disk. Instead capture one immutable
        # prefix, validate all projections against it, then reject a changed head.
        def _snapshot(self, *, writing=False):
            if writing:
                raise HarnessError("Read-only journal")
            return nullcontext()

        def _validate_journal(self, stamp, raw):
            self.raw = raw
            self.rows = super()._validate_journal(stamp, raw)
            return self.rows

        def events(self):
            return self.rows

    store = RecordedJournal(run.path, RUNTIME_STATE_SCHEMA, create=False)
    observed = store.recover(read_only=True)
    state = observed["state"]
    if not state:
        raise HarnessError("No committed supervisor checkpoint")
    contract = store.read(state.get("contract_path", "contract.yaml"), "work-contract.tooling.v1.schema.json")
    if digest(contract) != state["contract_digest"] or state["task_id"] != contract["task"]["id"]:
        raise HarnessError("Work contract/state binding mismatch")
    receipts = ExecutionReceipts(SimpleNamespace(store=store, state=state, mutex=nullcontext())).records()
    plan = store.read(state["plan_path"], "agent-plan.tooling.v1.schema.json") if state["plan_path"] else None
    current = _frame(state)
    blockers = []
    if observed["recovery_required"] or observed.get("projection_stale") or state.get("migration", {}).get("status") == "pending":
        blockers.append("inspect_recovery")
    if state["process_identity"] is not None:
        blockers.append("inspect_running_processes")
    if [(r["id"], r["required"]) for r in state["acceptance"]] != [(r["id"], r["required"]) for r in contract["acceptance"]]:
        raise HarnessError("Acceptance checks differ from contract")
    checks = []
    for check in state["acceptance"]:
        status = check["status"]
        if status == "passed" and (not current["candidate_digest"] or check["evidence_id"] != check["id"] + ":" + current["candidate_digest"]):
            status = "unconfirmed"
        checks.append(dict(id=view._identifier(check["id"]), status=status, required=check["required"]))
    start = since if since is not None else (current["version"] - 1 if action == "diff" else 0)
    if start > current["version"] or (action == "diff" and not against and start < 1):
        raise HarnessError("No matching generation")
    previous, events, generation = None, [], 0
    recording = not start
    for event in store.rows:
        payload = event["payload"]
        kind = view._identifier(payload["kind"])
        row = dict(sequence=event["sequence"], kind=kind)
        if kind == "checkpoint":
            generation += 1
            saved = payload["state"]
            if saved["generation"] != generation or _identity(saved) != _identity(state):
                raise HarnessError("Invalid journal subject")
            if generation == start:
                previous = _frame(saved)
            row.update(status=saved["status"], version=generation)
        elif kind == "execution_receipt":
            row["type"] = payload["receipt"]["record_type"]
        if action == "replay" and recording:
            events.append(row)
        if generation == start:
            recording = True
    plan_digest = digest(plan) if plan else None
    from .model_profiles import review_profile
    profiled = bool(review_profile(SimpleNamespace(state=state)))
    self_ref = _automatic_check(store, state, contract, plan_digest) if profiled else None
    verdict = "unknown"
    if (plan_digest or contract["mode"] == "native") and (not profiled or self_ref):
        verdict = _review(receipts, state, plan_digest, self_ref)
    if (store.path("recovery-required.yaml").exists() != observed["recovery_required"]
            or read_regular_file(store.path("journal/events.jsonl"), max_bytes=MAX_JOURNAL_BYTES) != store.raw):
        raise HarnessError("Journal changed during inspection")
    return dict(mode="work", current=current, checks=checks, blockers=blockers, previous=previous,
                events=events[offset:], event_count=len(events), root=state["source_cwd"], state_dir=state["state_dir"],
                goal=contract["task"]["objective"], requirements=contract.get("mission", {}).get("requirements", []),
                review=verdict, self_ref=self_ref, reason=state["reason"])


def _load(directory, action, since=None, against=None, offset=0):
    run = SimpleNamespace(path=Path(directory).absolute())
    with ParentDirectory(run.path / "state.json") as parent:
        core = (run.path / "state.json").exists()
        managed = (run.path / "state.yaml").exists() or (run.path / "journal/events.jsonl").exists()
        if core == managed:
            raise HarnessError("Expected exactly one run format")
        value = (_core if core else _managed)(run, action, since, against, offset)
        parent.check()
        return value


def _next(status, blockers, candidate, pending, review):
    if blockers:
        return blockers[0]
    if status in {"UNKNOWN_OUTCOME", "RECOVERY_REQUIRED", "CANCEL_REQUESTED"}:
        return "reconcile_outcome"
    if status in {"ACCEPTED", "accepted", "integrated"}:
        return "verify_evidence"
    if status.startswith("BLOCKED") or status in {"blocked", "unknown"}:
        return "inspect_blocker"
    if status in {"CANCELLED", "cancelled", "TIMED_OUT", "NO_PROGRESS", "FAILED_TERMINAL"}:
        return "inspect_terminal_outcome"
    if status in {"failed", "FAILED_REPAIRABLE"}:
        return "inspect_failure"
    if status in {"EXECUTING", "PLANNING", "PREFLIGHT", "FREEZING", "REPAIRING", "VERIFYING", "running"}:
        return "observe_progress"
    if not candidate:
        return "inspect_scope_and_candidate"
    if pending:
        return "inspect_required_checks"
    if review != "approved":
        return "inspect_review_evidence"
    return "verify_evidence"


def inspect_run(directory, action="next", *, since=None, against=None, offset=0, max_bytes=4096, root=None, state_dir=None):
    view._budget(max_bytes)
    if (action not in {"inspect", "next", "review", "explain", "diff", "replay"}
            or type(offset) is not int or offset < 0 or (offset and action != "replay")
            or against is not None and (action != "diff" or not against or since is not None)
            or since is not None and (action not in {"replay", "diff"} or type(since) is not int or since < 0)):
        raise HarnessError("Invalid checkpoint")
    data = _load(directory, action, since, against, offset)
    for name, requested in (("root", root), ("state_dir", state_dir)):
        if requested and (not data[name] or Path(data[name]) != Path(requested).absolute()):
            raise HarnessError("Requested identity differs from recorded run")
    current = data["current"]
    checks = data["checks"]
    pending = [row for row in checks if row["required"] and row["status"] not in {"passed", "satisfied"}]
    blockers = data["blockers"]
    next_step = _next(current["status"], blockers, current["candidate_digest"], pending, data["review"])
    result = dict(schema_version=1, mode=data["mode"], view=action, evidence_freshness="not_checked",
                  acceptance="not_evaluated", next=next_step, blockers=blockers, required_unconfirmed=len(pending),
                  **{k: v for k, v in current.items() if k not in {"checks", "owners"}})
    if action == "diff":
        previous = _load(against, "inspect")["current"] if against else data["previous"]
        changes = []
        for field in sorted(current):
            if field in {"checks", "owners"}:
                for key in sorted(previous[field].keys() | current[field].keys()):
                    old, new = previous[field].get(key), current[field].get(key)
                    if old != new:
                        changes.append(dict(field=field, id=key, before=old, after=new))
            elif previous[field] != current[field]:
                changes.append(dict(field=field, before=previous[field], after=current[field]))
        result["changes"] = _items(changes)
    elif action == "replay":
        history = _items(data["events"])
        if offset > data["event_count"]:
            raise HarnessError("Replay offset exceeds event count")
        history.update(total=data["event_count"], offset=offset,
                       omitted=data["event_count"] - offset - len(history["items"]))
        result.update(history=history, source="checkpoints" if data["mode"] == "core" else "journal",
                      since=since or 0, executed=False)
    else:
        selected = pending if action == "next" else sorted(checks, key=lambda row: not row["required"] or row["status"] in {"passed", "satisfied"})
        result["checks"] = dict(**_items(selected), counts=dict(Counter(row["status"] for row in checks)))
        if action in {"inspect", "review", "explain"}:
            result["review"] = dict(self_review="passed" if data.get("self_ref") else "unknown",
                                    self_review_kind="automatic_check",
                                    self_review_source="recorded" if data.get("self_ref") else "unknown",
                                    recorded_independent_verdict=data["review"],
                                    independent_source="recorded" if data["review"] != "unknown" else "unknown",
                                    evidence_freshness="not_checked", artifact_validation="not_checked")
        if action == "review":
            result["self_review_checklist"] = ["scope_and_intent", "candidate_and_regressions", "remaining_risks"]
        if action == "explain":
            result["decision"] = {"recorded_state": current["status"], "candidate_recorded": bool(current["candidate_digest"]),
                                  "requires_fresh_verification": True}
        if action in {"inspect", "explain"}:
            result["goal"] = view._text(data["goal"])
            result["reason"] = view._text(data["reason"])
            requirements = data["requirements"]
            if requirements:
                result["requirements"] = _items([dict(id=r["id"], required=r["required"], text=view._text(r["text"], 192),
                                                      linked_checks=len(r["acceptance_ids"])) for r in requirements])
            else:
                result["requirements"] = {"source": "checks", "total": len(checks)}
            result["owners"] = _items([dict(id=k, status=v) for k, v in current["owners"].items()])
    return view._fit(result, max_bytes)


def dispatch(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("next", "inspect", "explain", "review", "diff", "replay", "clean"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("--max-bytes", type=int, default=4096)
        command.add_argument("--format", choices=("json", "text"), default="json")
        command.add_argument("--state-dir")
        if name == "clean":
            command.add_argument("--dry-run", action="store_true", help="Describe eligible entries without deleting")
            command.add_argument("--cache", action="store_true", help="Remove only expired or excess owned disposable entries")
            command.add_argument("--report", action="store_true", help="Include per-kind counts and bytes")
            continue
        command.add_argument("--root", help="Require matching recorded source directory")
        command.add_argument("--run-dir", required=True)
        if name in {"replay", "diff"}:
            group = command.add_mutually_exclusive_group()
            group.add_argument("--since", type=int, help="Checkpoint number, exclusive for replay")
            if name == "replay":
                command.add_argument("--offset", type=int, default=0, help="Skip events following --since")
            if name == "diff":
                group.add_argument("--against", help="Use another run directory as the earlier state")
    args = parser.parse_args(argv)
    try:
        view._budget(args.max_bytes)
        if args.action == "clean":
            from .cache_gc import clean
            from .work_cli import default_state_dir
            value = clean(args.state_dir or default_state_dir(), apply=args.cache and not args.dry_run, details=args.report)
        else:
            value = inspect_run(args.run_dir, args.action, since=getattr(args, "since", None),
                                against=getattr(args, "against", None), offset=getattr(args, "offset", 0),
                                max_bytes=args.max_bytes,
                                root=args.root, state_dir=args.state_dir)
        if args.format == "text":
            write_utf8("".join(f"{key} = {json.dumps(item, ensure_ascii=False, separators=(',', ':'))}\n"
                               for key, item in value.items()))
        else:
            write_json(value, max_bytes=args.max_bytes)
        return int(args.action == "clean" and value["status"] != "ok")
    except (OSError, HarnessError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        write_json({"error": "Operation unavailable. Check run identity, integrity, bounds or cache ownership."},
                   stream=sys.stderr)
        return 2
