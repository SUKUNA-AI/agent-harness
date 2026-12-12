"""Six isolated native code tasks. Dry-run unless --live is explicitly supplied.

Use a new private directory outside the package. A live matrix can consume up
to 30 ChatGPT Codex invocations including repairs and independent reviews.
The ceiling covers supervisor calls, not internal API requests or tokens.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from agent_harness.core import digest
from agent_harness.execution_receipts import build_digest
from agent_harness.strict_yaml import dump

PROFILES = ("balanced", "quality", "economy")
CAP = 5
TEST = [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", ".", "-p", "test_contract.py", "-v"]
TASKS = {
    "bug": (
        "Fix overlap in spans.py for integer half-open intervals [start, end). "
        "Touching, empty and reversed intervals never overlap. Preserve symmetry.",
        {"spans.py": "def overlap(a, b):\n    return max(a[0], b[0]) <= min(a[1], b[1])\n"},
        """import unittest
from spans import overlap


class Spans(unittest.TestCase):
    def test_overlap(self):
        for a, b, expected in [
            ((0, 3), (3, 5), False), ((1, 1), (0, 2), False),
            ((2, 1), (0, 4), False), ((-3, 0), (-1, 3), True),
            ((0, 2), (0, 2), True), ((4, 8), (0, 3), False),
        ]:
            for pair in ((a, b), (b, a)):
                with self.subTest(pair=pair):
                    self.assertIs(overlap(*pair), expected)
"""),
    "multi": (
        "In labels.py add unique_labels(values) returning a list of non-empty stripped "
        "strings in first-seen order, keeping the first spelling and deduplicating by "
        "casefold. Accept one-shot iterables. Update report.py to use that function "
        "and join with ', ', returning '-' for no labels.",
        {"labels.py": '"""Label processing."""\n',
         "report.py": "def render(values):\n    return ', '.join(values)\n"},
        """import unittest
import labels
from report import render


class Labels(unittest.TestCase):
    def test_iterator(self):
        self.assertEqual(labels.unique_labels(iter([' a ', '', 'A', 'b', ' a'])), ['a', 'b'])

    def test_render(self):
        self.assertEqual(render(iter(['Straße ', 'strasse', ' B ', 'b'])), 'Straße, B')
        self.assertEqual(render([' ', '']), '-')
        self.assertEqual(render([]), '-')
"""),
}


def save(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
        stream.write("\n")


def environment():
    # Keep host auth discovery, Python and shell paths. Do not pass keys,
    # remote endpoints, nested session identity or the caller's Git variables.
    keep = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMDATA", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "USERNAME", "USER",
            "TMP", "TEMP", "TMPDIR", "LANG", "CODEX_HOME", "PSMODULEPATH", "HOMEDRIVE", "HOMEPATH"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, PYTHONDONTWRITEBYTECODE="1")
    return env


def prepare(folder, task):
    goal, files, tests = TASKS[task]
    source = folder / "source"
    source.mkdir(parents=True)
    for name, content in {**files, "test_contract.py": tests}.items():
        (source / name).write_text(content, encoding="utf-8", newline="\n")
    env = dict(environment(), GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")

    def git(*args):
        return subprocess.run(["git", "-c", "core.hooksPath=" + str(folder / "no-hooks"), *args],
                              cwd=source, env=env, check=True, capture_output=True, timeout=30).stdout

    git("init", "--quiet", "--template=", "-b", "fixture")
    git("add", "--", *files, "test_contract.py")
    git("-c", "user.name=Harness Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", task)
    revision = git("rev-parse", "HEAD").decode("ascii").strip()
    contract = {"schema_version": 1, "mode": "native",
                "task": {"id": task, "repository_revision": revision, "allowed_write_scopes": list(files),
                         "objective": goal + " Only use local source and tests. Do not delegate, use the network "
                         "or launch other model clients. Run tests without bytecode and self-review the changes."},
                "budgets": {"max_attempts": 2, "turn_timeout_seconds": 300, "max_wall_seconds": 900},
                "acceptance": [{"id": "contract", "kind": "command", "required": True, "argv": TEST, "timeout": 30}]}
    dump(folder / "contract.yaml", contract, exclusive=True)
    before = subprocess.run(TEST, cwd=source, env=env, capture_output=True, timeout=30)
    (folder / "baseline.log").write_bytes(before.stdout + before.stderr)
    expected = b"AssertionError" if task == "bug" else b"AttributeError"
    if before.returncode != 1 or expected not in before.stderr or git("status", "--porcelain"):
        raise RuntimeError("Unexpected baseline for " + task)
    return dict(revision=revision, contract_digest=digest(contract), baseline_exit=before.returncode)


def client_flags(settings):
    if (settings.get("model_provider", "openai") != "openai" or "openai" in settings.get("model_providers", {})
            or settings.get("forced_login_method", "chatgpt") != "chatgpt" or settings.get("openai_base_url")
            or settings.get("chatgpt_base_url") or settings.get("profile")):
        raise RuntimeError("Requires the built-in ChatGPT provider and no endpoint overrides")
    overrides = ['forced_login_method="chatgpt"', 'web_search="disabled"', "agents.enabled=false",
                 "sandbox_workspace_write.network_access=false", "sandbox_workspace_write.writable_roots=[]"]
    overrides.extend(f"features.{key}=false" for key in
                     ("multi_agent", "multi_agent_v2", "plugins", "apps", "memories", "remote_plugin"))
    for name in settings.get("mcp_servers", {}):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            raise RuntimeError("Unsupported MCP server id")
        overrides.append("mcp_servers." + name + ".enabled=false")
    return [arg for value in overrides for arg in ("-c", value)]


def login(binary, folder):
    config = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    settings = tomllib.loads(config.read_text(encoding="utf-8-sig")) if config.exists() else {}
    flags = client_flags(settings)
    result = subprocess.run([binary, "login", "status"], cwd=folder, env=environment(),
                            capture_output=True, timeout=20)
    lines = (result.stdout + b"\n" + result.stderr).lower().splitlines()
    if result.returncode or not any(line.strip().startswith(b"logged in using chatgpt") for line in lines):
        raise RuntimeError("ChatGPT login not confirmed")
    return flags


def reserve(folder, request):
    for index in range(1, CAP + 1):
        try:
            save(folder / f"call-{index}.json", request)
            return
        except FileExistsError:
            continue
    raise RuntimeError("Codex invocation cap exhausted")


def discovery(command):
    # Forward catalog RPCs only. In particular turn/start cannot bypass reserve().
    with subprocess.Popen(command, stdin=subprocess.PIPE) as proc:
        try:
            for line in sys.stdin.buffer:
                if json.loads(line).get("method") not in {"initialize", "initialized", "model/list"}:
                    raise RuntimeError("Only read-only model discovery is allowed")
                proc.stdin.write(line)
                proc.stdin.flush()
        finally:
            proc.stdin.close()
        return proc.wait()


def gateway(folder, binary, profile, argv):
    """The supervisor's --codex adapter. Never persist argv, prompts or login output."""
    if os.environ.pop("HARNESS_QUALIFICATION_TRIAL", None) != str(folder):
        raise RuntimeError("Qualification gateway is only active during its trial")
    if argv in (["--version"], ["exec", "--help"], ["exec", "resume", "--help"]):
        return subprocess.call([binary, *argv])
    flags = login(binary, folder)
    if Path.cwd().resolve() != folder / "source":
        raise RuntimeError("Unexpected Codex working directory")
    args = list(argv)
    options = []
    while args[:1] == ["-c"] and len(args) > 1:
        options.append(args[1])
        del args[:2]
    if args == ["app-server", "--stdio"]:
        if not all(re.fullmatch(r"(agents|features|tools|web_search|mcp_servers\.[\w-]+\.enabled)=.+", v)
                   for v in options):
            raise RuntimeError("Unexpected discovery settings")
        return discovery([binary, *flags, *argv])
    if args[:1] != ["exec"] or not all(re.fullmatch(
            r'(agents\.enabled=false|features\.multi_agent_v2=false|model_reasoning_effort="\w+"|sandbox_mode="[\w-]+")',
            v) for v in options):
        raise RuntimeError("Unexpected Codex invocation")
    args.pop(0)
    if args[:1] == ["resume"] and len(args) > 1 and re.fullmatch(r"[\w-]+", args[1]):
        del args[:2]
    if (args[:1] != ["--model"] or args[2:3] != ["--json"]
            or not (len(args) == 4 or len(args) == 6 and args[3] == "--output-schema")
            or args[-1].startswith("-")):
        raise RuntimeError("Unexpected Codex exec options")
    model = args[1]
    if model not in {"gpt-6.2-sol", "gpt-6.3-astra"} or (profile == "economy" and model != "gpt-6.2-sol"):
        raise RuntimeError("Incompatible requested model")
    config = tomllib.loads("\n".join(options))
    sandbox = config.get("sandbox_mode")
    if sandbox not in {"workspace-write", "read-only"}:
        raise RuntimeError("Bounded Codex sandbox required")
    reserve(folder, dict(requested=model, effort=config.get("model_reasoning_effort"), sandbox=sandbox))
    return subprocess.call([binary, *flags, *argv])


def command(folder, name, args):
    argv = [sys.executable, "-I", "-B", str(ROOT / "tools/harness.py"), *args]
    env = environment()
    if name == "start":
        env["HARNESS_QUALIFICATION_TRIAL"] = str(folder)
    result = subprocess.run(argv, cwd=folder / "source", env=env, capture_output=True)
    save(folder / (name + "-command.json"), dict(argv=argv, exit=result.returncode))
    (folder / (name + ".stdout")).write_bytes(result.stdout)
    (folder / (name + ".stderr")).write_bytes(result.stderr)
    return result.returncode, json.loads(result.stdout or b"{}")


def verified_review(folder, profile):
    # work status --verify-evidence has already checked the raw artifacts in
    # the fixture environment. Do not re-snapshot with caller Git settings.
    from agent_harness.supervisor import Supervisor

    supervisor = Supervisor(folder / "run", state_dir=folder / "state")
    supervisor.load()
    candidate = supervisor.state["candidate_digest"]
    records = supervisor.receipts().records()
    sessions = {node: {row["payload"]["thread_id"] for row in records
                       if row["record_type"] == "completion" and row["node_id"] == node}
                for node in ("@root", "@review")}
    approved = [row for row in records if row["record_type"] == "review"
                and row["payload"]["candidate_digest"] == candidate and row["payload"]["verdict"] == "approved"]
    checks = [e["payload"] for e in supervisor.store.events() if e["payload"].get("kind") == "self_review"
              and e["payload"].get("candidate_digest") == candidate and e["payload"].get("profile") == profile
              and e["payload"].get("verdict") == "passed"]
    if not (candidate and approved and checks and digest(checks[-1]) in approved[-1]["input_refs"]
            and supervisor.state["plan_path"] is None and supervisor.contract["mode"] == "native"
            and all(ids and all(ids) for ids in sessions.values())
            and sessions["@root"].isdisjoint(sessions["@review"])):
        raise RuntimeError("Independent review, self-review or candidate verification failed")
    return dict(candidate=candidate, self_review=digest(checks[-1]), review=approved[-1]["record_id"],
                sessions={node: sorted(ids) for node, ids in sessions.items()})


def validate_usage(profile, usage, requests, metrics, routes):
    calls = usage["calls"]
    if not (usage["profile"] == profile and 2 <= len(calls) <= CAP
            and len(calls) == len(requests) == metrics["model_invocations"] == metrics["model_turns"]
            and calls[0]["role"] == "coordinator" and calls[-1]["role"] == "reviewer"
            and metrics["usage_status"] == "reported" and metrics["coverage_status"] == "complete"):
        raise RuntimeError("Incomplete invocation or token accounting")
    for row, request in zip(calls, requests, strict=True):
        role = row["role"]
        if role not in {"coordinator", "reviewer"}:
            raise RuntimeError("Unexpected role in native execution")
        route = routes[role]
        sandbox = "read-only" if role == "reviewer" else "workspace-write"
        if not (row["profile"] == profile and row["requested"] == request["requested"] == route["model"]
                and row["effort"] == request["effort"] == route["effort"] and request["sandbox"] == sandbox):
            raise RuntimeError("Requested model, sandbox or effort mismatch")
    for key in ("input_tokens", "output_tokens"):
        counts = [row["usage"][key] for row in calls]
        if not all(type(n) is int and n >= 0 for n in counts) or sum(counts) != metrics[key]:
            raise RuntimeError("Usage does not match supervisor receipts")


def live_task(folder, profile, binary):
    from agent_harness.model_profiles import routes

    wrapper = folder / "gateway.py"
    wrapper.write_text(
        "from pathlib import Path\nimport sys\n"
        f"sys.path.insert(0, {str(ROOT / 'tools')!r})\n"
        "from qualify_profiles import gateway\n"
        f"raise SystemExit(gateway(Path(__file__).parent, {binary!r}, {profile!r}, sys.argv[1:]))\n",
        encoding="utf-8")
    paths = ["--run-dir", str(folder / "run"), "--state-dir", str(folder / "state")]
    code, started = command(folder, "start", ["work", "start", *paths, "--format", "json",
        "--contract", str(folder / "contract.yaml"), "--cwd", str(folder / "source"),
        "--model-profile", profile, "--codex", str(wrapper)])
    if not (folder / "run/state.yaml").is_file():
        raise RuntimeError("No supervisor state, see start.stderr")
    check, result = command(folder, "status", ["work", "status", *paths, "--format", "json", "--verify-evidence"])
    measured, usage = command(folder, "usage", ["usage", *paths])
    if not (code == check == measured == 0 and result["status"] == started["status"] == "ACCEPTED"
            and result["evidence_current"] is True and not result["unresolved_invocations"]
            and result["verification_mode"] == "core_gate_with_fresh_review"
            and result["required_passed"] == result["required_total"] == 1):
        raise RuntimeError("Task did not reach verified acceptance")
    requests = [json.loads(p.read_bytes()) for p in sorted(folder.glob("call-*.json"))]
    metrics = result["metrics"]
    validate_usage(profile, usage, requests, metrics, routes(profile))
    return dict(status="verified", **verified_review(folder, profile), calls=usage["calls"],
                codex_version=result["environment"]["codex_version"], reroutes=usage["reroutes"],
                totals={key: metrics[key] for key in ("input_tokens", "output_tokens", "model_invocations",
                                                       "model_turns", "observable_codex_tool_calls", "total_tasks",
                                                       "time_to_acceptance_seconds", "cost")})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output-dir", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Prepare fixtures only (default)")
    mode.add_argument("--live", action="store_true", help="Run the real ChatGPT Codex matrix")
    args = parser.parse_args(argv)
    out = args.output_dir.resolve()
    if out.is_relative_to(ROOT) or out.exists():
        parser.error("Use a new private directory outside the package")
    out.mkdir(mode=0o700, parents=True)
    rows = []
    summary = dict(live=args.live, status="NOT_RUN", per_task_cap=CAP, max_invocations=CAP * len(PROFILES) * len(TASKS),
                   python=sys.version, harness_build_digest=build_digest(),
                   script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), tasks=rows)
    for profile in PROFILES:
        for task in TASKS:
            folder = out / profile / task
            rows.append(dict(profile=profile, task=task, status="NOT_RUN", **prepare(folder, task)))
    save(out / "matrix.json", summary)
    if args.live:
        binary = shutil.which("codex")
        if not binary:
            raise RuntimeError("Codex missing")
        login(binary, out)
        for row in rows:
            folder = out / row["profile"] / row["task"]
            try:
                if build_digest() != summary["harness_build_digest"]:
                    raise RuntimeError("Harness changed during qualification")
                row.update(live_task(folder, row["profile"], binary))
                if build_digest() != summary["harness_build_digest"]:
                    raise RuntimeError("Harness changed during qualification")
            except (RuntimeError, ValueError, OSError, TypeError, KeyError) as error:
                row.update(status="unverified", error=type(error).__name__)
                if type(error) is RuntimeError:
                    row["reason"] = str(error)
            row["reserved_invocations"] = len(list(folder.glob("call-*.json")))
            save(folder / "result.json", row)
            if row["status"] != "verified":
                break  # Do not retry an uncertain call or spend on a broken integration.
        summary["status"] = "verified" if all(row["status"] == "verified" for row in rows) else "unverified"
        summary["reserved_invocations"] = sum(row.get("reserved_invocations", 0) for row in rows)
        save(out / "summary.json", summary)
    print(json.dumps({"directory": str(out), "status": summary["status"], "tasks": len(rows),
                      "reserved_invocations": summary.get("reserved_invocations", 0)}))
    return int(summary["status"] == "unverified")


if __name__ == "__main__":
    raise SystemExit(main())
