"""Regression tests for local native hooks, cache recovery and work commands."""
from argparse import Namespace
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_harness import cache_gc, installation, recipes, work_cli
from agent_harness.codex_qualification import hook_identity
from agent_harness.core import HarnessError
import test_install


class HookAuthorityTests(unittest.TestCase):
    setUp = test_install.InstallerTests.setUp

    def install(self, *, event_hooks):
        library = self.package / "src" / "agent_harness"
        library.mkdir(parents=True)
        (library / "__init__.py").write_bytes(b"# Installation test package\n")
        planned = installation.plan(
            self.package, self.home, self.skills, self.state, self.overlay,
            event_hooks=event_hooks,
        )
        installation.apply_plan(planned, self.state, self.package)
        self.source = self.home / "hooks.json"
        self.original_hooks = self.source.read_bytes()
        self.inventory = []
        for event, groups in json.loads(self.original_hooks)["hooks"].items():
            native_name = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
            group = groups[0]
            command = group["hooks"][0]
            self.inventory.append({
                "key": f"{self.source}:{native_name}:0:0",
                "eventName": event[0].lower() + event[1:],
                "handlerType": "command",
                "command": command["command"],
                "enabled": True,
                "trustStatus": "trusted",
                "async": False,
                "matcher": group.get("matcher"),
                "timeoutSec": 3 if event == "SessionEnd" else 30,
                "additionalContextLimit": command.get("additionalContextLimit"),
                "source": "user",
                "sourcePath": str(self.source),
                "currentHash": "sha256:" + "a" * 64,
            })

    def observe(self, hooks):
        def request(method, params):
            self.assertEqual("hooks/list", method)
            self.assertEqual({"cwds": [str(self.base)]}, params)
            return {"data": [{"cwd": str(self.base), "errors": [], "hooks": hooks}]}

        return hook_identity(Namespace(environment={"CODEX_HOME": str(self.home)}),
                             Namespace(request=request), self.base)

    def test_owner_approved_session_and_events(self):
        self.install(event_hooks=True)
        self.inventory[-1]["trustStatus"] = "managed"
        result = self.observe(self.inventory)
        self.assertEqual({name[0].lower() + name[1:]
                          for name in ("SessionStart", *installation.EVENT_HOOKS)},
                         {item["event"] for item in result})
        self.assertEqual({str(self.home / "agent-harness-hook.py"),
                          str(self.home / "agent-harness-event-hook.py")},
                         {item["launcher"] for item in result})
        self.assertEqual(result, self.observe(self.inventory[::-1]))

    def test_inventory_rejects_noninstalled_authority(self):
        self.install(event_hooks=True)
        row = next(item for item in self.inventory if item["eventName"] == "preModelRequest")
        for changes in (
            {"eventName": "preToolUse"}, {"eventName": "postModelRequest"},
            {"command": row["command"] + " --extra"}, {"trustStatus": "untrusted"},
            {"source": "project"},
            {"sourcePath": str(self.base / "alternate-hooks.json")},
            {"key": f"{self.source}:pre_model_request:0:1"},
            {"timeoutSec": 45}, {"async": True}, {"handlerType": "prompt"},
            {"currentHash": "sha256:malformed"}, {"enabled": "true"},
        ):
            with self.subTest(changes=changes), self.assertRaises(HarnessError):
                self.observe([{**row, **changes}])
        with self.assertRaises(HarnessError):
            self.observe([row, deepcopy(row)])

    def test_source_and_launchers_must_match_active_install(self):
        self.install(event_hooks=True)
        for modify in ("duplicate", "changed-matcher", "missing-event", "unexpected-launcher-group"):
            document = json.loads(self.original_hooks)
            groups = document["hooks"]["PreModelRequest"]
            if modify == "duplicate":
                groups.append(deepcopy(groups[0]))
            elif modify == "changed-matcher":
                groups[0]["matcher"] = ".*"
            elif modify == "missing-event":
                groups.clear()
            else:
                groups[0]["hooks"][0]["command"] += " --debug"
            self.source.write_bytes(installation.canonical(document))
            with self.subTest(modify=modify), self.assertRaises(HarnessError):
                self.observe(self.inventory)
        self.source.write_bytes(self.original_hooks)
        launcher = self.home / "agent-harness-event-hook.py"
        original_launcher = launcher.read_bytes()
        launcher.write_bytes(original_launcher + b"# changed\n")
        with self.assertRaises(HarnessError):
            self.observe(self.inventory)
        launcher.write_bytes(original_launcher)
        (self.state / "active.json").unlink()
        with self.assertRaises(HarnessError):
            self.observe(self.inventory)

    def test_session_only_rejects_injected_event_even_with_exact_launcher(self):
        self.install(event_hooks=False)
        result = self.observe(self.inventory)
        self.assertEqual(["sessionStart"], [entry["event"] for entry in result])
        launcher, raw, handler = installation.hook_payload(self.package, self.home, event=True)
        launcher.write_bytes(raw)
        doc = json.loads(self.original_hooks)
        doc["hooks"]["PreModelRequest"] = [handler]
        self.source.write_bytes(installation.canonical(doc))
        injected = {**self.inventory[0], "eventName": "preModelRequest",
                    "command": handler["hooks"][0]["command"],
                    "key": f"{self.source}:pre_model_request:0:0",
                    "matcher": None, "additionalContextLimit": None}
        with self.assertRaises(HarnessError):
            self.observe([*self.inventory, injected])


class LocalCLIRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()

    def test_legacy_marker_and_files_are_preserved(self):
        legacy = self.base / "cache" / "harness-v1"
        legacy.mkdir(parents=True)
        marker = legacy / "owner.lock"
        marker.touch()
        data = legacy / "legacy-file"
        data.write_bytes(b"v1")
        current = cache_gc.store(self.base, b"v2")
        self.assertEqual("harness-v2", current.parent.name)
        self.assertEqual("ok", cache_gc.clean(self.base, apply=True)["status"])
        self.assertEqual({"owner.lock": b"", "legacy-file": b"v1"},
                         {p.name: p.read_bytes() for p in legacy.iterdir()})

    def test_kernel_lock_releases_after_process_death(self):
        first = cache_gc.store(self.base, b"first")
        anchor = first.parent / "owner.guard"
        anchor_before = anchor.stat()
        body = """
import sys
sys.path.insert(0, sys.argv[1])
from agent_harness.cache_gc import _exclusive
from agent_harness.file_io import ParentDirectory
with ParentDirectory(sys.argv[2]) as parent, _exclusive(parent):
    print("locked", flush=True)
    sys.stdin.read()
"""
        source = Path(__file__).resolve().parents[1] / "src"
        with subprocess.Popen([sys.executable, "-c", body, str(source), str(anchor)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as process:
            try:
                self.assertEqual("locked", process.stdout.readline().strip())
                with patch.object(cache_gc, "_LOCK_TIMEOUT", 0.02):
                    self.assertEqual("busy", cache_gc.clean(self.base, apply=True)["status"])
                    with self.assertRaisesRegex(HarnessError, "cache is busy"):
                        cache_gc.store(self.base, b"second")
            finally:
                process.kill()
                process.communicate(timeout=10)
        self.assertEqual(b"second", cache_gc.store(self.base, b"second").read_bytes())
        self.assertTrue(os.path.samestat(anchor_before, anchor.stat()))

    def test_preview_exposes_generated_memory_and_ledger(self):
        for command in ("task", "recipe"):
            output = StringIO()
            with self.subTest(command=command), redirect_stdout(output):
                status = recipes.dispatch([
                    command, "review", "Review behavior", "--root", str(self.base),
                    "--state-dir", str(self.base / "private"),
                    "--check", json.dumps([sys.executable, "--version"]), "--dry-run",
                ])
            self.assertEqual(0, status)
            result = json.loads(output.getvalue())
            self.assertIs(result["memory"], True)
            self.assertEqual("inform", result["ledger"])
        self.assertFalse((self.base / "private").exists())

    def watch(self, supervisor):
        (self.base / "state.yaml").touch()
        output = StringIO()
        with patch("agent_harness.supervisor.Supervisor", return_value=supervisor):
            with redirect_stdout(output):
                code = work_cli.dispatch([
                    "watch", "--run-dir", str(self.base), "--state-dir", str(self.base),
                    "--timeout", "0.5", "--interval", "60", "--format", "json",
                ])
        return code, output.getvalue().splitlines()

    def test_watch_sleep_is_limited_by_deadline(self):
        clock = Namespace(monotonic=Mock(side_effect=[10, 10, 10.1, 10.5]), sleep=Mock())
        supervisor = Mock()
        supervisor.status.return_value = {"generation": 1, "status": "RUNNING"}
        with patch.object(work_cli, "time", clock):
            code, lines = self.watch(supervisor)
        self.assertEqual(1, code)
        self.assertEqual("RUNNING", json.loads(lines[0])["status"])
        self.assertAlmostEqual(0.4, clock.sleep.call_args.args[0])

    def test_watch_prints_and_exits_for_reconciliation_states(self):
        for status in ("UNKNOWN_OUTCOME", "RECOVERY_REQUIRED"):
            clock = Namespace(monotonic=Mock(side_effect=[10, 10, 10, 10.1]), sleep=Mock())
            supervisor = Mock()
            supervisor.status.side_effect = [
                {"generation": 1, "status": "RUNNING"}, {"generation": 1, "status": status},
            ]
            with self.subTest(status=status), patch.object(work_cli, "time", clock):
                code, lines = self.watch(supervisor)
                self.assertEqual(1, code)
                self.assertEqual(["RUNNING", status], [json.loads(row)["status"] for row in lines])
                self.assertEqual(1, clock.sleep.call_count)
