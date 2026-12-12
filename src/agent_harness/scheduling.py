"""Validated task DAG and bounded critical-path scheduling; no model runtime."""
from __future__ import annotations

from queue import SimpleQueue

from .core import HarnessError, IDENTIFIER, digest
from .agent_lifecycle import MAX_CONCURRENT_REVIEWERS, MAX_MANAGED_MODEL_SLOTS
from .orchestration import _path, _overlap, _within


def worker_effort(node):
    """Select bounded per-invocation effort without changing the parent model."""
    requested = node.get("reasoning_effort")
    allowed = {"high", "ultra"} if node["role"] == "reviewer" else {"medium", "high"}
    if requested is not None:
        if requested not in allowed:
            raise HarnessError("Managed node reasoning effort is incompatible with its role")
        return requested
    if node["role"] == "reviewer":
        return "ultra" if node["risk"] == "high" else "high"
    return "high" if node["risk"] == "high" else "medium"


def model_role(role):
    return {"diagnostician": "specialist", "architect": "planner", "integrator": "coordinator",
            "worker": "owner"}.get(role, role)


def plan_risk(plan):
    return "high" if any(node["risk"] == "high" for node in (plan or {}).get("tasks", ())) else "normal"


def plan_reviewer_effort(plan):
    """Mandatory plan/final reviewers inherit the highest frozen task risk."""
    return worker_effort({"role": "reviewer", "risk": plan_risk(plan)})


def reviewer_route(supervisor, plan, backend, *, effort=None):
    if backend != "codex":
        return None, None
    from .model_profiles import route
    return route(supervisor, supervisor._adapter(), "reviewer", risk=plan_risk(plan),
                 effort=effort or plan_reviewer_effort(plan))


def validate_plan(plan, contract):
    from .strict_yaml import validate
    from .work_contract import AGENT_PLAN_TOOLING_SCHEMA, validate_execution_selection
    tasks = plan.get("tasks") if isinstance(plan, dict) else None
    node_selection = isinstance(tasks, list) and any(isinstance(node, dict) and "execution" in node for node in tasks)
    if isinstance(plan, dict) and (node_selection or contract.get("tooling_schema_version") == 1):
        plan.setdefault("tooling_schema_version", 1)
    extended = isinstance(plan, dict) and ("tooling_schema_version" in plan or (
        isinstance(tasks, list) and any(isinstance(n, dict) and n.get("role") == "helper" for n in tasks)))
    validate(plan, AGENT_PLAN_TOOLING_SCHEMA if extended else "agent-plan.schema.json")
    nodes = plan["tasks"]
    by_id = {node["id"]: node for node in nodes}
    if len(by_id) != len(nodes):
        raise HarnessError("Duplicate plan task IDs")
    criteria = {item["id"] for item in contract["acceptance"]}
    scopes = contract["task"]["allowed_write_scopes"]
    budget = contract["budgets"]
    verified = contract["schema_version"] == 2
    if plan["schema_version"] != contract["schema_version"]:
        raise HarnessError("Plan/mission version barrier: legacy integration is not verified task flow")
    if verified:
        if plan["mission_digest"] != digest(contract["mission"]):
            raise HarnessError("Plan belongs to a different mission generation")
        requirements = {r["id"] for r in contract["mission"]["requirements"]}
        mapped = {r for node in nodes for r in node["requirement_ids"]}
        from .completion_eligibility import rows
        mandatory = {r["id"] for r in rows(contract, plan, {}) if r["required"]}
        if not mapped <= requirements or not mandatory <= mapped:
            raise HarnessError("MISSION_COVERAGE_INCOMPLETE: mandatory requirement missing from task mapping")
        node_checks = {c["id"] for c in contract["node_checks"]}
    for node in nodes:
        if "execution" in node:
            validate_execution_selection(node["execution"])
        worker_effort(node)
        if not IDENTIFIER.fullmatch(node["id"]):
            raise HarnessError("Invalid task ID")
        if verified and any(not set(node["checks"][phase]) <= node_checks for phase in ("local", "integration")):
            raise HarnessError("Unknown frozen node check definition")
        if node["id"] in node["depends_on"] or not set(node["depends_on"]) <= by_id.keys():
            raise HarnessError("Unknown or self dependency")
        if not set(node["acceptance_ids"]) <= criteria or not node["acceptance_ids"]:
            raise HarnessError("Unknown or empty acceptance IDs")
        for scope in node["read_scope"] + node["write_scope"]:
            _path(scope)
        if any(not any(_within(scope, allowed) for allowed in scopes) for scope in node["write_scope"]):
            raise HarnessError("Task write scope exceeds authorized contract")
        if node["role"] == "reviewer" and not node["read_only"]:
            raise HarnessError("Reviewer must be read-only")
        if node["read_only"] and node["write_scope"]:
            raise HarnessError("Read-only task cannot claim write scopes")
        if not node["read_only"] and (contract["task"]["read_only"] or not node["write_scope"]):
            raise HarnessError("Writable worker needs a nonempty scope authorized by a writable parent")
        for output in node["outputs"]:
            _path(output)
            permitted = node["read_scope"] if node["read_only"] else node["write_scope"]
            if not any(_within(output, scope) for scope in permitted):
                raise HarnessError("Planned output is outside the node's authorized scope")
        if node["max_attempts"] > budget["max_attempts"] or node["max_wall_seconds"] > budget["max_wall_seconds"]:
            raise HarnessError("Plan exceeds original attempt/deadline budget")
    order, visiting, done = [], set(), set()
    def visit(name):
        if name in visiting:
            raise HarnessError("Cyclic task DAG")
        if name in done:
            return
        visiting.add(name)
        for dependency in by_id[name]["depends_on"]:
            visit(dependency)
        visiting.remove(name)
        done.add(name)
        order.append(name)
    for name in by_id:
        visit(name)
    ancestors = {}
    for name in order:
        ancestors[name] = set(by_id[name]["depends_on"])
        for dependency in by_id[name]["depends_on"]:
            ancestors[name].update(ancestors[dependency])
    for i, left in enumerate(nodes):
        for right in nodes[i + 1:]:
            if left["id"] in ancestors[right["id"]] or right["id"] in ancestors[left["id"]]:
                continue
            if any(_overlap(_path(a), _path(b)) for a in left["write_scope"] for b in right["write_scope"]):
                raise HarnessError("Concurrent tasks have overlapping write scopes")
    return plan


class Scheduler:
    def __init__(self, plan, contract, *, spawn_cost_seconds=2.0):
        self.plan = validate_plan(plan, contract)
        self.nodes = {node["id"]: node for node in plan["tasks"]}
        self.cap = contract["budgets"]["max_concurrent_managed_agents"]
        self.token_limited = contract["budgets"].get("max_tokens") is not None
        self.spawn_default = self.spawn_cost = spawn_cost_seconds
        self.spawn_measurements = 0
        self.observed = {}

    def paths(self, completed=()):
        completed = set(completed)
        children = {name: [] for name in self.nodes}
        for name, node in self.nodes.items():
            for parent in node["depends_on"]:
                children[parent].append(name)
        memo = {}
        def remaining(name):
            if name in memo:
                return memo[name]
            duration = 0 if name in completed else self.observed.get(name, self.nodes[name]["estimated_seconds"])
            successors = [remaining(child) for child in children[name]]
            tail = max(successors, key=lambda value: value[0], default=(0, []))
            memo[name] = (duration + tail[0], ([name] if duration else []) + tail[1])
            return memo[name]
        for name in self.nodes:
            remaining(name)
        return memo

    def observe_spawns(self, metrics):
        count = metrics.get("spawn_measurements", 0)
        self.spawn_measurements = count
        self.spawn_cost = metrics["spawn_seconds"] / count if count else self.spawn_default

    def conflicts(self, name, other, *, include_snapshot=True):
        """Whole-repo readers can run on isolated snapshots, with ordered merge."""
        left, right = self.nodes[name], self.nodes[other]
        return any(_overlap(_path(write), _path(read))
                   for writer, reader in ((left, right), (right, left))
                   for write in writer["write_scope"] for read in reader["read_scope"]
                   if include_snapshot or _path(read) != "**")

    def next(self, completed=(), active=(), blocked=(), *, other_leases=(), cpu_count=None):
        completed, active, blocked = set(completed), set(active), set(blocked)
        remaining = self.paths(completed)
        ready = [name for name, node in self.nodes.items()
                 if name not in completed | active | blocked and set(node["depends_on"]) <= completed]
        ready.sort(key=lambda name: (-remaining[name][0], -self.nodes[name]["impact"], name))
        # Inventory is an advisory bound. At saturation one waiter can still
        # obtain a lease under the authoritative OS lock and absolute deadline.
        limits = {"contract": self.cap, "global_slots": max(1, MAX_MANAGED_MODEL_SLOTS - len(other_leases))}
        if cpu_count:
            limits["cpu"] = cpu_count
        if self.token_limited:
            limits["token_budget"] = 1
        cap = min(limits.values())
        selected, deferred = [], {}
        reviewers = sum(self.nodes[name]["role"] == "reviewer" for name in active)
        review_cap = max(1, MAX_CONCURRENT_REVIEWERS - sum(r["role"] == "reviewer" for r in other_leases))
        for name in ready:
            running = active.union(selected)
            if len(running) >= cap:
                deferred[name] = "capacity"
            elif self.nodes[name]["role"] == "reviewer" and reviewers >= review_cap:
                deferred[name] = "reviewer_capacity"
            elif any(self.conflicts(name, other, include_snapshot=False) for other in running):
                deferred[name] = "input_conflict"
            elif running and self.nodes[name]["estimated_seconds"] <= self.spawn_cost:
                deferred[name] = "spawn_cost"
            else:
                selected.append(name)
                reviewers += self.nodes[name]["role"] == "reviewer"
        critical = max(remaining.values(), key=lambda value: value[0], default=(0, []))
        durations = [self.nodes[n]["estimated_seconds"] for n in selected]
        saving = sum(durations) - max(durations, default=0) - self.spawn_cost * max(0, len(durations) - 1)
        return {"ready": ready, "selected": selected, "active": sorted(active), "cap": cap,
                "limits": limits, "reviewer_cap": review_cap, "deferred": deferred, "blocked": sorted(blocked),
                "spawn_cost_seconds": self.spawn_cost, "spawn_measurements": self.spawn_measurements,
                "spawn_cost_source": "run_mean" if self.spawn_measurements else "default",
                "critical_path": critical[1], "estimated_remaining_seconds": critical[0],
                "estimate_kind": "heuristic", "spawn_reason": "independent ready scopes prioritized by remaining critical path",
                "expected_benefit_seconds": max(0.0, saving)}

    def observe_duration(self, task_id, seconds):
        if task_id not in self.nodes or not isinstance(seconds, (int, float)) or seconds < 0:
            raise HarnessError("Invalid observed task duration")
        self.observed[task_id] = seconds


class ReadyQueue:
    """The controller alone mutates pending and integrates returned results.

    A worker publishes its intent before signalling admission. Until then,
    changing a verified predecessor's acceptance would invalidate the pending
    input vector. Only the admission boundary is protected, not the model turn.
    """

    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.pending = {}
        self.admitting = set()
        self.events = SimpleQueue()

    def submit(self, pool, name, worker, *args):
        if name in self.pending:
            raise HarnessError("Duplicate managed dispatch: " + name)
        if self.scheduler.nodes[name]["depends_on"]:
            self.admitting.add(name)
        future = pool.submit(worker, *args, lambda: self.events.put(name))
        self.pending[name] = future
        future.add_done_callback(lambda _: self.events.put(name))

    def take(self, exclusive=None):
        """Return one eligible result, respecting input order on read conflicts."""
        while True:
            if not self.admitting:
                earlier = []
                for name, future in self.pending.items():
                    eligible = (name == exclusive if exclusive else
                                not any(self.scheduler.conflicts(name, old) for old in earlier))
                    if future.done() and eligible:
                        del self.pending[name]
                        return name, future
                    earlier.append(name)
            self.admitting.discard(self.events.get())
