"""Fresh read-only review of an exact managed candidate, with durable recovery."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
from typing import Any, TypedDict, cast

from .agent_lifecycle import (GlobalSlots, guard_invocations, invocation_timeout, post_invocation_guard,
                              completion_inputs, InvocationUnresolved, git)
from .codex_execution import MAX_EVENT_BYTES, MAX_LOG_BYTES
from .core import HarnessError, digest
from .file_io import read_regular_file
from .strict_yaml import loads, validate
from .supervisor_store import atomic_write
from .task_packets import compile_packet, preflight, invoke, schema_file
from .scheduling import plan_risk, plan_reviewer_effort, reviewer_route


class ReceiptRecord(TypedDict):
    """Validated journal record; retry diagnostics never enter this collection."""
    record_id: str
    record_type: str
    plan_digest: str | None
    invocation_id: str | None
    attempt_id: str
    payload: dict[str, Any]


class FailureHistoryEntry(TypedDict):
    category: str
    signature: str
    repairable: bool
    detail: str
    snapshot_id: str


class InvalidRawVerdict(ValueError):
    """A persisted response violates the bounded reviewer output protocol."""
    def __init__(self, reason):
        super().__init__("Invalid final-review raw verdict: " + reason)


def _readonly_context(supervisor, run, schema, candidate):
    """Explicit frozen review inputs; never expose the private run directory."""
    attempt = Path(run.attempt_dir())
    files = [attempt / name for name in ("candidate.json", "baseline.json", "toolchains.json")]
    checks = attempt / "checks"
    if checks.exists():
        files.extend(sorted(p for p in checks.rglob("*")
            if (p.is_file() or p.is_symlink()) and all(not part.startswith(".") for part in p.relative_to(checks).parts)))
    files.append(Path(schema))
    directory = attempt / "review-context"
    directory.mkdir(mode=0o700, exist_ok=True)
    if supervisor.state["revision"] == "non-git":
        from .core import changed_paths, read_json
        baseline = read_json(run.path / "origin-baseline.json")
        difference = json.dumps({"format": "snapshot_changes", "changes": [
            {"path": path, "before": baseline["files"].get(path), "after": candidate["files"].get(path)}
            for path in changed_paths(baseline, candidate)]}, sort_keys=True).encode()
    else:
        difference = git(supervisor.state["cwd"], "diff", "--no-ext-diff", "--no-textconv", "--binary",
            supervisor.state["revision"], "--")
    if len(difference) > 4 * 1024 * 1024:
        raise HarnessError("Read-only combined diff exceeds review context bound")
    diff_path = directory / "combined.diff"
    if diff_path.exists():
        if read_regular_file(diff_path, max_bytes=4 * 1024 * 1024) != difference:
            raise HarnessError("Frozen combined review diff changed")
    else:
        atomic_write(diff_path, difference, exclusive=True)
    files.append(diff_path)
    if len(files) > 127:
        raise HarnessError("Read-only review context exceeds file count bound")
    entries, size = [], 0
    for path in files:
        raw = read_regular_file(path, max_bytes=4 * 1024 * 1024)
        size += len(raw)
        if size > 16 * 1024 * 1024:
            raise HarnessError("Read-only review context exceeds total byte bound")
        entries.append({"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)})
    manifest = {"schema_version": 1, "candidate_digest": candidate["digest"],
        "base_revision": supervisor.state["revision"], "files": entries, "combined_diff": str(diff_path)}
    manifest_path = directory / "manifest.json"
    data = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if manifest_path.exists():
        if read_regular_file(manifest_path, max_bytes=4 * 1024 * 1024) != data:
            raise HarnessError("Frozen read-only review context changed")
    else:
        atomic_write(manifest_path, data, exclusive=True)
    return [*files, manifest_path], {"manifest": str(manifest_path), "files": entries, "combined_diff": str(diff_path)}


def _raw_verdict(raw, schema="managed-review.schema.json"):
    if not isinstance(raw, bytes) or len(raw) > MAX_LOG_BYTES:
        raise InvalidRawVerdict("event stream exceeds byte limit or is not bytes")
    message = None
    for line in raw.splitlines():
        if not line:
            continue
        if len(line) > MAX_EVENT_BYTES:
            raise InvalidRawVerdict("event exceeds byte limit")
        try:
            event = json.loads(line)
        except (ValueError, RecursionError) as error:
            raise InvalidRawVerdict("event is not valid bounded JSON") from error
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise InvalidRawVerdict("event must be an object with a text type")
        if event["type"] != "item.completed":
            continue
        item = event.get("item")
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise InvalidRawVerdict("completed item must be an object with a text type")
        if item["type"] == "agent_message":
            if not isinstance(item.get("text"), str):
                raise InvalidRawVerdict("agent message text must be a string")
            message = item["text"]
    if message is None:
        raise InvalidRawVerdict("completed stream has no agent message verdict")
    try:
        verdict = loads(message)
        if not isinstance(verdict, dict):
            raise InvalidRawVerdict("structured verdict must be an object")
        validate(verdict, schema)
        return verdict
    except InvalidRawVerdict:
        raise
    except ValueError as error:
        raise InvalidRawVerdict("structured verdict fails schema validation") from error


def _review_binding(supervisor):
    from .completion_eligibility import policy
    pinned = policy(supervisor)
    if pinned is None:
        return None
    path = supervisor.store.path("context/required-" + pinned["review_schema_digest"] + ".schema.json")
    checksum = hashlib.sha256(read_regular_file(path)).hexdigest()
    if checksum != pinned["review_schema_digest"]:
        raise HarnessError("Frozen final-review schema integrity conflict")
    return {"policy_digest": digest(pinned), "schema_digest": checksum, "schema_path": str(path), "review_version": 3}


def _bound_schema(binding):
    if hashlib.sha256(read_regular_file(binding["schema_path"])).hexdigest() != binding["schema_digest"]:
        raise HarnessError("Pinned final-review schema integrity conflict")
    return binding["schema_path"]


def _coverage_payload(supervisor, candidate_digest, verdict):
    from .verified_flow import mission_digest
    binding = _review_binding(supervisor)
    value = {"candidate_digest": candidate_digest, "mission_digest": mission_digest(supervisor),
        "coverage": [{"id": row["id"], "status": row["status"] if row["status"] in {"accepted", "deferred"} else "blocked",
            "evidence_ids": row["evidence_ids"], **({"reason": row["reason"]} if binding else {})} for row in verdict["requirements"]]}
    if binding:
        value["review_binding"] = binding
    return value


def _publish_verdict_record(receipts, receipt_index, intent, completion, candidate_digest, kind, payload):
    """Stable publication bytes across the completion/coverage/review boundary."""
    node = "@coverage" if kind == "coverage" else "@review"
    record = receipts.envelope(kind, node, intent["attempt_id"], intent["invocation_id"])
    record["record_id"] = kind + "-" + digest([intent["invocation_id"], candidate_digest, kind])
    # The derivation belongs to the exact persisted completion, including its
    # publication time/generation, rather than the time of a recovery attempt.
    record["created_at"] = completion["created_at"]
    record["generation"] = completion["generation"]
    record["payload"] = payload
    record["input_refs"] = list(intent["input_refs"])
    existing = receipt_index.get(record["record_id"])
    legacy = receipt_index.get(intent["invocation_id"] + "-" + kind)
    if legacy is not None:
        # A prior version could stop after coverage and before review. Keep its
        # immutable bytes/ID, but only after the caller has validated the exact
        # raw verdict and the full candidate/invocation subject matches.
        subject = ("record_type", "project_id", "run_id", "task_id", "plan_digest", "node_id",
            "attempt_id", "invocation_id", "producer_id", "producer_kind", "execution_owner", "input_refs", "payload")
        if existing is not None or any(legacy[key] != record[key] for key in subject):
            raise HarnessError("Final " + kind + " legacy replay integrity conflict")
        return receipts.publish(legacy)
    if existing is not None and {k: v for k, v in existing.items() if k != "payload_digest"} != record:
        raise HarnessError("Final " + kind + " replay integrity conflict")
    return receipts.publish(record)


def _self_review(supervisor, run, candidate_digest, plan_digest, *, publish=False):
    """Controller checks on the final bytes, separately from the fresh reviewer."""
    from .model_profiles import review_profile
    profile = review_profile(supervisor)
    if not profile:
        return None
    from .core import changed_paths, read_json, scope_errors
    from .runner import validate_artifacts
    state = run.state()
    contract = run.contract(state)
    current = run.assert_current(state, contract)
    baseline = read_json(run.path / "origin-baseline.json")
    if current["digest"] != candidate_digest or scope_errors(contract, baseline, current):
        raise HarnessError("SELF_REVIEW: candidate, inputs or write scope changed")
    checks = {}
    for check in supervisor.contract["acceptance"]:
        if check["kind"] != "command" or not check["required"]:
            continue
        result = read_json(run.attempt_dir(state) / "checks" / check["id"] / "result.json")
        if (result["check_id"] != check["id"] or result["status"] != "passed"
                or result["candidate_digest"] != candidate_digest or validate_artifacts(run, result)):
            raise HarnessError("SELF_REVIEW: missing, failed or stale check " + check["id"])
        checks[check["id"]] = digest(result)
    changed = changed_paths(baseline, current)
    event = {"kind": "self_review", "schema_version": 1, "verdict": "passed",
             "run_id": supervisor.state["run_id"], "profile": profile, "plan_digest": plan_digest,
             "candidate_digest": candidate_digest, "baseline_digest": baseline["digest"],
             "contract_digest": supervisor.state["contract_digest"], "attempt": state["current_attempt"],
             "changed_paths_digest": digest(changed), "changed_count": len(changed), "required_checks": checks}
    if not any(row["payload"] == event for row in supervisor.store.events()):
        if not publish:
            raise HarnessError("SELF_REVIEW: fresh candidate evidence missing")
        supervisor.store.append_event(event)
    return digest(event)


def _inline_checks(supervisor, run, candidate_digest):
    """Project verified check facts into read-only sessions without widening filesystem access."""
    from .core import read_json
    from .runner import validate_artifacts
    checks = []
    for definition in supervisor.contract["acceptance"]:
        if definition["kind"] != "command" or not definition["required"]:
            continue
        key = definition["id"]
        result = read_json(run.attempt_dir() / "checks" / key / "result.json")
        if (result["check_id"] != key or result["candidate_digest"] != candidate_digest
                or result["status"] != "passed" or validate_artifacts(run, result)):
            raise HarnessError("Stale reviewer evidence for " + key)
        checks.append(dict(id=key, status=result["status"], exit_code=result["exit_code"],
            expected_exit=result["expected_exit"], receipt=digest(result), artifacts=[
                dict(bytes=item["size"], sha256=item["sha256"]) for item in result.get("artifacts", [])]))
    return {"base_revision": supervisor.state["revision"], "candidate_digest": candidate_digest,
            "verified_checks": checks, "artifacts_verified": True}


def _review_plan(supervisor):
    path = supervisor.state["plan_path"]
    if path:
        plan = supervisor.store.read(path, "agent-plan.tooling.v1.schema.json")
        return plan, digest(plan)
    if supervisor.contract["mode"] != "native":
        raise HarnessError("Managed final review requires a frozen plan")
    return None, None


def evidence_errors(supervisor, candidate_digest):
    """Validate the final reviewer subject and raw artifact without model work."""
    records = supervisor.receipts().records()
    plan, plan_digest = _review_plan(supervisor)
    reviews = [r for r in records if r["plan_digest"] == plan_digest and r["record_type"] == "review" and r["payload"]["candidate_digest"] == candidate_digest and r["payload"]["verdict"] == "approved"]
    if not reviews:
        return ["final-review receipt missing"]
    try:
        from .model_profiles import review_profile
        if review_profile(supervisor):
            ref = _self_review(supervisor, supervisor._core(), candidate_digest, plan_digest)
            if ref not in reviews[-1]["input_refs"]:
                return ["SELF_REVIEW: independent review does not cover this attempt"]
        binding = _review_binding(supervisor)
    except (HarnessError, OSError, ValueError, KeyError) as error:
        return [str(error)]
    if binding and (reviews[-1]["schema_version"] != 2 or reviews[-1]["payload"].get("review_binding") != binding):
        return ["final-review policy/schema subject mismatch"]
    try:
        errors = _record_errors(records, reviews[-1], strict=supervisor.contract["schema_version"] == 2, supervisor=supervisor)
    except InvalidRawVerdict as error:
        return [str(error)]
    if binding:
        proofs = [r for r in records if r["record_type"] == "coverage" and r["invocation_id"] == reviews[-1]["invocation_id"]]
        if len(proofs) != 1:
            return errors + ["final original-mission coverage receipt missing or ambiguous"]
        if not errors:
            completion = next(r for r in records if r["record_id"] == reviews[-1]["payload"]["completion_ref"])
            try:
                artifact = completion["payload"]["logs"]
                raw = read_regular_file(artifact["stdout"])
                if hashlib.sha256(raw).hexdigest() != artifact["stdout_digest"]:
                    return ["final-review artifact integrity conflict"]
                verdict = _raw_verdict(raw, _bound_schema(binding))
                from .completion_eligibility import validate_review
                validate_review(supervisor.plan_progress()["requirements"], verdict)
                if proofs[0]["schema_version"] != 2 or proofs[0]["payload"] != _coverage_payload(supervisor, candidate_digest, verdict):
                    errors.append("final coverage differs from current policy/raw verdict")
            except (HarnessError, OSError, ValueError) as error:
                errors.append(str(error))
        return errors
    if supervisor.contract["schema_version"] == 2:
        from .verified_flow import mission_digest
        proofs = [r for r in records if r["record_type"] == "coverage" and r["invocation_id"] == reviews[-1]["invocation_id"]]
        expected = {r["id"] for r in supervisor.contract["mission"]["requirements"]}
        if len(proofs) != 1:
            errors.append("final original-mission coverage receipt missing or ambiguous")
        else:
            value = proofs[0]["payload"]
            rows = value["coverage"]
            ids = [r["id"] for r in rows]
            current = {r["id"]: set(r["evidence_ids"]) for r in supervisor.plan_progress().get("requirements") or []}
            if (value["candidate_digest"] != candidate_digest or value["mission_digest"] != mission_digest(supervisor)
                    or len(ids) != len(set(ids)) or set(ids) != expected
                    or any(r["status"] != "accepted" or not r["evidence_ids"] or not set(r["evidence_ids"]) <= current.get(r["id"], set()) for r in rows)):
                errors.append("final coverage does not match the current mission/frontier")
            if not errors:
                completion = next(r for r in records if r["record_id"] == reviews[-1]["payload"]["completion_ref"])
                try:
                    artifact = completion["payload"]["logs"]
                    raw = read_regular_file(artifact["stdout"])
                    if hashlib.sha256(raw).hexdigest() != artifact["stdout_digest"]:
                        errors.append("final-review artifact integrity conflict")
                    elif value != _coverage_payload(supervisor, candidate_digest, _raw_verdict(raw)):
                        errors.append("final coverage differs from the raw reviewer verdict")
                except InvalidRawVerdict as error:
                    errors.append(str(error))
                except (OSError, ValueError, TypeError, KeyError):
                    errors.append("final-review artifact unavailable")
    return errors


def _validate_subject(supervisor, verdict, binding):
    """The same verdict rules apply to publication, replay and status."""
    if binding:
        from .completion_eligibility import validate_review
        validate_review(supervisor.plan_progress()["requirements"], verdict)
    elif supervisor.contract["schema_version"] == 1:
        if (verdict["schema_version"] != 1 or set(verdict) != {"schema_version", "verdict", "findings"}
                or verdict["verdict"] == "approved" and verdict["findings"]):
            raise InvalidRawVerdict("expected v1 and no findings on approval")
    else:
        expected = {r["id"] for r in supervisor.contract["mission"]["requirements"]}
        rows = verdict.get("requirements", [])
        actual = [r["id"] for r in rows]
        if verdict["schema_version"] != 2 or len(actual) != len(set(actual)) or set(actual) != expected:
            raise HarnessError("Final review requirement coverage is missing or ambiguous")
        proof = supervisor.plan_progress().get("requirements") or []
        if supervisor.contract["mode"] == "native":
            proven = {r["id"]: r for r in proof}
            if len(proven) != len(proof) or set(proven) != expected:
                raise InvalidRawVerdict("native requirement evidence is incomplete")
            for row in rows:
                source = proven[row["id"]]
                if row["status"] == "accepted" and (source["status"] != "accepted"
                        or set(row["evidence_ids"]) != set(source["evidence_ids"])):
                    raise InvalidRawVerdict("native approval must cite all passed checks for the requirement")
        allowed = {row["id"]: set(row["evidence_ids"]) for row in proof}
        if any(not row["evidence_ids"] or not set(row["evidence_ids"]) <= allowed.get(row["id"], set()) for row in rows if row["status"] == "accepted"):
            raise HarnessError("Final review cites unknown or empty coverage evidence")
        if verdict["verdict"] == "approved" and (verdict["findings"] or verdict["unrepresented_requirements"]
                or any(r["status"] != "accepted" for r in rows)):
            raise HarnessError("Original mission coverage does not permit final approval")


def _independent(supervisor, records, completion):
    from .model_profiles import review_profile
    if supervisor is None or not review_profile(supervisor):
        return True
    thread = completion["payload"].get("thread_id")
    return bool(thread) and all(row["payload"].get("thread_id") != thread
        for row in records if row["record_type"] == "completion" and row["node_id"] != "@review")


def _record_errors(records, record, *, strict=False, supervisor=None):
    """Integrity of a known verdict is independent of whether it approves."""
    by_id = {r["record_id"]: r for r in records}
    completion = by_id.get(record["payload"]["completion_ref"])
    if completion is None or completion["record_type"] != "completion" or completion["invocation_id"] != record["invocation_id"]:
        return ["final-review completion subject mismatch"]
    if not _independent(supervisor, records, completion):
        return ["reviewer session identity missing or shared with a worker"]
    intent = by_id.get(completion["payload"]["intent_ref"])
    if (intent is None or intent["record_type"] != "invocation_intent" or intent["node_id"] != "@review"
            or intent["invocation_id"] != record["invocation_id"]
            or intent["payload"]["candidate_digest"] != record["payload"]["candidate_digest"]
            or any(record[key] != completion[key] or completion[key] != intent[key] for key in ("plan_digest", "attempt_id"))
            or completion["payload"]["outcome"] != "completed"):
        return ["final-review invocation/candidate subject mismatch"]
    if record["schema_version"] != completion["schema_version"] or completion["schema_version"] != intent["schema_version"]:
        return ["final-review receipt version subject mismatch"]
    binding = intent["payload"].get("review_binding")
    if binding and (record["schema_version"] != 2 or record["payload"].get("review_binding") != binding):
        return ["final-review policy/schema subject mismatch"]
    try:
        if (record["input_refs"] != intent["input_refs"]
                or completion["input_refs"] != completion_inputs(intent, completion, supervisor)):
            return ["final-review invocation inputs differ"]
    except (HarnessError, OSError, ValueError, KeyError, TypeError):
        return ["final-review catalog unavailable or changed"]
    if strict:
        try:
            post_invocation_guard(intent, completion, {"intents": {intent["invocation_id"]: intent},
                "completions": {completion["invocation_id"]: completion}})
        except InvocationUnresolved as error:
            return [str(error)]
    try:
        artifact = completion["payload"]["logs"]
        raw = read_regular_file(artifact["stdout"])
        if hashlib.sha256(raw).hexdigest() != artifact["stdout_digest"]:
            return ["final-review artifact integrity conflict"]
        verdict = _raw_verdict(raw, _bound_schema(binding) if binding else "managed-review.schema.json")
        if supervisor is not None:
            _validate_subject(supervisor, verdict, binding)
        if verdict is None or any(record["payload"][key] != verdict[key] for key in ("verdict", "findings")):
            return ["final-review receipt differs from the raw reviewer verdict"]
        return []
    except InvalidRawVerdict:
        raise
    except (HarnessError, OSError, ValueError, TypeError, KeyError):
        return ["final-review artifact unavailable"]


def reopen_failed_reviewer(supervisor, accounting, hypothesis):
    """Bind one explicit retry to the last two stopped reviews of this candidate."""
    from .failure_policy import classify
    intents = list(accounting["intents"].values())
    if not intents or intents[-1]["node_id"] != "@review":
        return None
    latest = accounting["completions"].get(intents[-1]["invocation_id"])
    if latest and latest["payload"]["outcome"] == "completed":
        return None  # A changes_requested verdict belongs to root repair.
    state = supervisor.state
    reviews = [row for row in intents if row["node_id"] == "@review"]
    if not (supervisor.needs_review and state["core_run"] and state["candidate_digest"]
            and 2 <= len(reviews) < state["max_attempts"]):
        raise HarnessError("Explicit reviewer retry needs a frozen candidate and remaining review budget")
    run = supervisor._core()
    candidate = run.assert_current(run.state(), run.contract())["digest"]
    _, plan_digest = _review_plan(supervisor)
    self_ref = _self_review(supervisor, run, candidate, plan_digest)
    binding = _review_binding(supervisor)
    signatures = set()
    for intent in reviews[-2:]:
        record = accounting["completions"].get(intent["invocation_id"])
        if (not record or candidate != state["candidate_digest"] or intent["plan_digest"] != plan_digest
                or intent["payload"]["candidate_digest"] != candidate
                or intent["payload"]["contract_digest"] != state["contract_digest"]
                or intent["payload"].get("review_binding") != binding
                or self_ref and self_ref not in intent["input_refs"]
                or post_invocation_guard(intent, record, accounting, supervisor=supervisor) != "failed"
                or record["payload"]["dispatch_state"] != "finished_observed"):
            raise HarnessError("Explicit review retry lacks exact failed invocations for the current candidate")
        failure = classify(supervisor.receipts().result(record))
        if not failure["repairable"]:
            raise HarnessError("Final reviewer failure is not repairable")
        signatures.add(failure["signature"])
    if len(signatures) != 1:
        raise HarnessError("Final reviewer failure signatures differ")
    from .runner import redact
    return reviews[-1]["invocation_id"], redact(hypothesis)[:2048]


def review_candidate(supervisor, run, candidate):
    receipts = supervisor.receipts()
    accounting = receipts.reconcile_usage()
    try:
        guard_invocations(supervisor, accounting=accounting)
    except InvocationUnresolved as error:
        supervisor.transition("UNKNOWN_OUTCOME", str(error))
        return None
    receipt_records = cast(list[ReceiptRecord], accounting["records"])
    receipt_index = {record["record_id"]: record for record in receipt_records}
    binding = _review_binding(supervisor)
    plan, plan_digest = _review_plan(supervisor)
    try:
        self_ref = _self_review(supervisor, run, candidate["digest"], plan_digest, publish=True)
    except (HarnessError, OSError, ValueError, KeyError) as error:
        supervisor.transition("BLOCKED_AMBIGUOUS", "SELF_REVIEW: " + str(error))
        return None
    cached = [r for r in receipt_records if r["plan_digest"] == plan_digest and r["record_type"] == "review" and r["payload"]["candidate_digest"] == candidate["digest"]]
    if self_ref:
        cached = [r for r in cached if self_ref in r["input_refs"]]
    if binding:
        if any(r["schema_version"] == 2 and r["payload"].get("review_binding") != binding for r in cached):
            raise HarnessError("Final-review policy/schema subject mismatch")
        cached = [r for r in cached if r["schema_version"] == 2 and r["payload"].get("review_binding") == binding]
    if cached:
        errors = _record_errors(receipt_records, cached[-1], strict=supervisor.contract["schema_version"] == 2, supervisor=supervisor)
        if not errors and supervisor.contract["schema_version"] == 2:
            errors = evidence_errors(supervisor, candidate["digest"]) if cached[-1]["payload"]["verdict"] == "approved" else []
        if errors:
            raise HarnessError("; ".join(errors))
        return cached[-1]["payload"]
    all_intents = [r for r in accounting["intents"].values() if r["node_id"] == "@review"]
    intents = [r for r in all_intents if r["plan_digest"] == plan_digest]
    matching = [r for r in intents if r["payload"]["candidate_digest"] == candidate["digest"]
        and (not self_ref or self_ref in r["input_refs"])
        and (r["payload"].get("review_binding") == binding if binding else r["schema_version"] == 1)]
    matching_completions = cast(list[ReceiptRecord], [accounting["completions"][r["invocation_id"]]
        for r in matching if r["invocation_id"] in accounting["completions"]])
    unresolved = [r for r in intents if r["invocation_id"] not in accounting["completions"]]
    if unresolved:
        supervisor.transition("UNKNOWN_OUTCOME", "UNKNOWN_OUTCOME: final reviewer may have dispatched; no blind retry")
        return None
    prior_failure = None
    if matching:
        last = matching_completions[-1]
        payload = last["payload"]
        if payload["outcome"] != "completed":
            if payload["dispatch_state"] == "not_dispatched_proven":
                target = "TIMED_OUT" if payload["outcome"] == "timed_out" else "BLOCKED_AMBIGUOUS"
                supervisor.transition(target, "NOT_DISPATCHED: reviewer refused locally")
                return None
            if payload["outcome"] == "unknown" or payload["process_tree_stopped"] is not True:
                supervisor.transition("UNKNOWN_OUTCOME", "Final reviewer outcome/cleanup uncertain")
                return None
            from .failure_policy import classify, repair_decision
            prior_failure = classify(receipts.result(last))
            failure_history = cast(list[FailureHistoryEntry], [dict(classify(receipts.result(c)), snapshot_id=candidate["digest"])
                for c in matching_completions[:-1]])
            decision = repair_decision(failure_history, prior_failure, candidate["digest"],
                attempts=len(all_intents), max_attempts=supervisor.state["max_attempts"])
            retry = getattr(supervisor, "_reopen_review", None)
            if retry and retry[0] == last["invocation_id"] and decision["status"] == "NO_PROGRESS":
                prior_failure = dict(prior_failure, hypothesis=retry[1])
                supervisor._reopen_review = None
            elif decision["action"] != "repair":
                if decision["status"] == "NO_PROGRESS":
                    supervisor.transition("FAILED_REPAIRABLE", "Repeated known reviewer failure without new progress")
                supervisor.transition(decision["status"], "Known reviewer failure: " + decision["reason"])
                return None
            supervisor.state["metrics"]["repair_attempts"] += 1
            matching = []  # A fresh read-only attempt, never replay an unknown writer.
    if matching:
        intent = matching[-1]
        completion = accounting["completions"][intent["invocation_id"]]
    else:
        if len(all_intents) >= supervisor.state["max_attempts"]:
            supervisor.transition("FAILED_TERMINAL", "Original final-review attempt budget exhausted")
            return None
        if not supervisor._model_budget_ok(for_spawn=True):
            return None
        tool_ref = None
        backend = supervisor.contract.get("review_execution", {}).get("backend", "codex")
        review_adapter, effort = reviewer_route(supervisor, plan, backend, effort=plan_reviewer_effort(plan))
        if binding:
            schema = Path(_bound_schema(binding))
        else:
            schema = supervisor.store.path("plans/final-review-schema.json")
            data = read_regular_file(schema_file(supervisor, "managed-review.schema.json", supervisor.contract["schema_version"]))
            if schema.exists():
                if read_regular_file(schema) != data:
                    raise HarnessError("Final-review output schema integrity conflict")
            else:
                atomic_write(schema, data, exclusive=True)
        # Both qualified native clients receive only source plus these exact
        # frozen evidence files; neither reviewer gains the private run store.
        tooling_selected = ("review_execution" in supervisor.contract or "execution" in supervisor.contract
                or any("execution" in row for row in (plan or {}).get("tasks", ())))
        context_paths, read_context = (_readonly_context(supervisor, run, schema, candidate)
            if tooling_selected and backend in {"codex", "opencode"} else (None, None))
        if tooling_selected:
            from .execution import prepare as prepare_execution, selection
            try:
                review_adapter, tool_ref = prepare_execution(supervisor, selection(supervisor.contract, review=True),
                    root=supervisor.state["cwd"], role="reviewer", node_id="@review", risk=plan_risk(plan),
                    attempt_id="review-" + str(len(all_intents) + 1),
                    **({"read_context": context_paths} if context_paths else {}))
            except HarnessError as error:
                supervisor.transition("BLOCKED_ENVIRONMENT", str(error))
                return None
        if backend == "codex" and not review_adapter.capabilities().get("output_schema"):
            supervisor.transition("BLOCKED_ENVIRONMENT", "Fresh final review needs structured output capability")
            return None
        # This is a fresh session: the integrator's exact thread remains intact
        # for bounded repairs by the same combined-candidate owner.
        from .model_profiles import review_profile
        inline = bool(review_profile(supervisor) and not read_context)
        evidence = _inline_checks(supervisor, run, candidate["digest"]) if inline else str(run.attempt_dir())
        prompt = compile_packet(supervisor, "HARNESS_FINAL_REVIEW\nReview the final frozen candidate read-only. "
            "Independently inspect every final code change, however small, including the last repair. "
            "Self-review your findings and evidence before returning the verdict. "
            "Compare the ORIGINAL mission against all requirements, outputs, combined diff and evidence. "
            "Approval requires an empty findings array. "
            "Do not edit, spawn, change settings, commit or publish. Return only structured schema output. "
            "Use changes_requested for defects and blocked for missing evidence. Read every required part. "
            + ("Read raw evidence using only the exact read_context.files paths; directory scans are denied. "
               "Use the supervisor check outputs without rerunning commands. Return one JSON object without code fences. " if read_context else "")
            + ("The supervisor has verified the check receipts and hashed the output artifacts. "
               "The inline verified_checks and workspace files are the review inputs. Private logs are outside this sandbox. "
               "Inspect the code and tests in this checkout, including untracked files. Do not request private logs. "
               "Run read-only checks here if more evidence is needed. " if inline else ""), {
                "goal": supervisor.contract["task"]["objective"], "task": supervisor.contract["task"],
                "mission": supervisor.contract.get("mission"),
                "plan": plan,
                "acceptance": supervisor.contract["acceptance"], "candidate_digest": candidate["digest"],
                "verified_evidence" if inline else "raw_evidence": evidence,
                **({"read_context": read_context} if read_context else {}),
                "coverage": supervisor.plan_progress().get("requirements"),
                "prior_reviewer_failure": prior_failure,
                "completion_policy": binding,
                "required_verdict_version": 3 if binding else 2 if supervisor.contract["schema_version"] == 2 else 1})
        review_options = dict(read_only=True, write_authorized=False, native_children=False,
                              output_schema=str(schema), reasoning_effort=effort)
        if backend == "codex" and supervisor.state["revision"] == "non-git":
            review_options["allow_non_git"] = True
        preflight(review_adapter, prompt, **review_options)
        with GlobalSlots(supervisor.state_dir).acquire(supervisor.state["run_id"], "@review", "reviewer",
                cancel_file=supervisor.path / "cancel.yaml", timeout=min(60, supervisor.remaining())) as slot:
            if tool_ref:
                # Qualification preceded the slot wait. Recheck its immutable
                # inputs before publishing an invocation that could dispatch.
                from .execution import revalidate, selection
                from .task_packets import NotDispatched
                try:
                    preflight(review_adapter, prompt, **review_options)
                    revalidate(review_adapter, review_adapter.binding,
                        selection(supervisor.contract, review=True))
                except (HarnessError, OSError, ValueError) as error:
                    slot.complete()
                    raise NotDispatched(str(error)) from error
            intent = receipts.intent("@review", "review-" + str(len(all_intents) + 1), checkout=supervisor.state["cwd"],
                owner=slot.value["lease_id"], candidate_digest=candidate["digest"], review_binding=binding,
                input_refs=[r for r in (self_ref, tool_ref and tool_ref["digest"]) if r], tool_provenance=tool_ref)
            start = time.monotonic()
            result = invoke(review_adapter, prompt, slot=slot, cwd=supervisor.state["cwd"], **review_options,
                timeout=invocation_timeout(supervisor, "reviewer"),
                deadline=supervisor.state["deadline"], cancel_file=supervisor.path / "cancel.yaml",
                on_process=lambda value: (slot.bind(value), supervisor._on_process(value)),
                log_dir=supervisor.path / "codex" / ("review-" + str(len(all_intents) + 1)))
            result["slot_wait_ms"] = slot.wait_seconds * 1000
            try:
                completion = receipts.completion(intent, result, duration_ms=(time.monotonic() - start) * 1000)
                guard_invocations(supervisor, node_ids={"@review"})
            except (HarnessError, ValueError) as error:
                supervisor.transition("UNKNOWN_OUTCOME", str(error))
                return None
            if result.get("process_tree_stopped") is True or supervisor.contract["schema_version"] == 1 and result.get("process_tree_stopped") is not False:
                slot.complete(result)
        supervisor.state.update(process_identity=None, process_status=result["status"])
        receipts.reconcile_usage()
        supervisor._save("Fresh final-review completion persisted before gate")
        if (completion["payload"]["outcome"] != "completed"
                and completion["payload"]["dispatch_state"] != "not_dispatched_proven"
                and completion["payload"]["process_tree_stopped"] is True
                and completion["payload"]["outcome"] != "unknown"):
            return review_candidate(supervisor, run, candidate)
    if not supervisor._model_budget_ok():
        return None
    if completion["payload"]["dispatch_state"] == "not_dispatched_proven":
        target = "TIMED_OUT" if completion["payload"]["outcome"] == "timed_out" else "BLOCKED_AMBIGUOUS"
        from .runner import redact
        detail = redact(completion["payload"].get("error") or "reviewer refused before process creation")
        supervisor.transition(target, "NOT_DISPATCHED: " + detail[:512] + " (receipt " + completion["record_id"] + ")")
        return None
    if (completion["payload"]["outcome"] != "completed" or completion["payload"]["process_tree_stopped"] is False
            or supervisor.contract["schema_version"] == 2 and completion["payload"]["process_tree_stopped"] is not True):
        supervisor.transition("UNKNOWN_OUTCOME", "Final reviewer has no confirmed successful response")
        return None
    if not _independent(supervisor, receipt_records, completion):
        supervisor.transition("BLOCKED_AMBIGUOUS", "Missing or non-independent reviewer session")
        return None
    artifact = completion["payload"]["logs"]
    if artifact["stdout"] is None:
        supervisor.transition("BLOCKED_AMBIGUOUS", "Fresh reviewer has no structured verdict artifact")
        return None
    path = Path(artifact["stdout"])
    if supervisor.path not in path.absolute().parents:
        raise HarnessError("Review artifact escaped owned run")
    raw = read_regular_file(path)
    if hashlib.sha256(raw).hexdigest() != artifact["stdout_digest"]:
        raise HarnessError("Review completion artifact integrity conflict")
    verdict = _raw_verdict(raw, _bound_schema(binding) if binding else "managed-review.schema.json")
    _validate_subject(supervisor, verdict, binding)
    if completion["input_refs"] != completion_inputs(intent, completion, supervisor):
        raise InvalidRawVerdict("unexpected completion inputs")
    run.assert_current(run.state(), run.contract())  # A read-only promise is insufficient.
    if supervisor.contract["schema_version"] == 2:
        _publish_verdict_record(receipts, receipt_index, intent, completion, candidate["digest"], "coverage",
            _coverage_payload(supervisor, candidate["digest"], verdict))
    record = _publish_verdict_record(receipts, receipt_index, intent, completion, candidate["digest"], "review",
        {"completion_ref": completion["record_id"], "candidate_digest": candidate["digest"],
            "verdict": verdict["verdict"], "findings": verdict["findings"], **({"review_binding": binding} if binding else {})})
    return record["payload"]
