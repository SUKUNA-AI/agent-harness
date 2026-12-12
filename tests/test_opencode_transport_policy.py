"""Trusted HTTP observer composition preserves the original native boundary."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_harness.core import HarnessError
from agent_harness.opencode_execution import OpenCodeAdapter
from agent_harness.opencode_qualification import (
    GUARD_SOURCE, _verify_read_context, read_context_manifest,
    transport_guard_manifest, verify_qualification_evidence, _write_owned,
)
import test_opencode_qualification as proof_helpers


class TransportPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.module = self.base / "observer.mjs"
        self.module.write_text("export default {async setup(ctx){}};\n")
        self.descriptor = {"module_path": str(self.module),
            "sha256": hashlib.sha256(self.module.read_bytes()).hexdigest()}
        env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}}
        self.adapter = OpenCodeAdapter(sys.executable, environment=env).with_tool_config({
            "default_agent": "controlled", "agents": {"controlled": {"mode": "primary"}},
            "permissions": [], "policies": [], "mcp": {"servers": {}}}, root=self.base)

    def test_transport_keeps_tool_permissions_and_exact_provider_policy(self):
        config = {"model": "provider/model", "providers": {"provider": {
            "settings": {"apiKey": "SDK_GATE_REQUIRED_INVALID"},
            "body": {"provider": {"only": ["endpoint"], "allow_fallbacks": False}}}}}
        bound = self.adapter.with_transport_policy(config, guard_module=self.descriptor)
        self.assertEqual(bound.tool_config["permissions"], self.adapter.tool_config["permissions"])
        self.assertEqual(bound.tool_config["providers"], config["providers"])
        self.assertEqual(bound.transport_guard, self.descriptor)
        self.assertIsNone(bound._native_qualification)
        self.assertNotIn("plugins", bound.tool_config)
        self.assertNotIn("providers", self.adapter.tool_config)

    def test_policy_cannot_add_plugins_tools_permissions_or_literal_credentials(self):
        for config in ({"plugins": []}, {"permissions": []}, {"mcp": {}}, {"agents": {}},
                       {"providers": {"p": {"settings": {"apiKey": "actual-secret"}}}}):
            with self.subTest(config=config), self.assertRaises(HarnessError):
                self.adapter.with_transport_policy(config, guard_module=self.descriptor)

    def test_guard_hash_drift_and_relative_or_unknown_descriptor_fields_fail(self):
        for d in ({**self.descriptor, "extra": True}, {**self.descriptor, "module_path": "observer.mjs"},
                  {**self.descriptor, "sha256": "0" * 64}, None):
            with self.subTest(d=d), self.assertRaises((HarnessError, OSError)):
                self.adapter.with_transport_policy({}, guard_module=d)
        self.module.write_text("export default {};\n")
        with self.assertRaisesRegex(HarnessError, "source changed"):
            transport_guard_manifest(self.descriptor)

    def test_proof_requires_the_exact_fifth_artifact_spec_and_identity(self):
        helper = proof_helpers.OpenCodeQualificationTests()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        ref, proof = helper.fixture_proof()
        spec_path = Path(proof["spec_path"])
        spec = json.loads(spec_path.read_bytes())
        spec["transport_guard"] = self.descriptor
        spec_path.write_text(json.dumps(spec))
        proof["transport_guard"] = self.descriptor
        proof["identity"]["transport_guard"] = self.descriptor
        for item in proof["artifacts"]:
            if item["path"] == str(spec_path):
                item["sha256"] = hashlib.sha256(spec_path.read_bytes()).hexdigest()
        proof["artifacts"].append({"path": str(self.module), "sha256": self.descriptor["sha256"]})
        Path(ref["path"]).unlink()
        ref = _write_owned(ref["path"], proof)
        verify_qualification_evidence(ref, root=helper.root, role="reviewer")
        self.module.write_text("export default {async setup(){throw Error('changed')}};\n")
        with self.assertRaisesRegex(HarnessError, "source changed"):
            verify_qualification_evidence(ref, root=helper.root, role="reviewer")

    @unittest.skipUnless(shutil.which("node"), "Node is an optional native diagnostic dependency")
    def test_actual_guard_accepts_native_file_identity_and_rejects_wrong_inode(self):
        outside = self.base / "outside.txt"
        outside.write_text("pinned evidence")
        manifest = read_context_manifest([outside])
        self.assertIsInstance(manifest[0]["device"], str)
        # Full Python revalidation is retained, including upper device bits.
        changed = [{**manifest[0], "device": str(int(manifest[0]["device"]) + (1 << 32))}]
        with self.assertRaisesRegex(HarnessError, "source identity changed"):
            _verify_read_context(changed)
        guard = self.base / "guard.mjs"
        guard.write_text(GUARD_SOURCE, encoding="utf-8")
        spec_path = self.base / "spec.json"
        spec = {"root": str(self.base), "allowed_tools": [], "read_context": manifest,
            "phase": "qualification", "agent": "controlled", "proof_id": "fixture",
            "role": "reviewer", "marker": "fixture", "runtime_dir": str(self.base),
            "probe_path": str(self.base / "probe.jsonl"), "readiness_timeout_ms": 1000,
            "guard_source_path": str(guard), "guard_source_digest": hashlib.sha256(guard.read_bytes()).hexdigest()}
        script = self.base / "check.mjs"
        script.write_text('''import guard from './guard.mjs';
const hooks={};const ctx={location:{directory:process.env.PWD},session:{hook:async(k,v)=>hooks[k]=v},
tool:{hook:async()=>{}},permission:{hook:async()=>{}},mcp:{list:async()=>[]}};
try{await guard.setup(ctx);await hooks.context({agent:'controlled',tools:{},model:{},messages:[],sessionID:'s'})}
catch(e){console.log(JSON.stringify({error:e.message}))}
''', encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}}
        env.update(PWD=str(self.base), HARNESS_OPENCODE_GUARD_SPEC=str(spec_path))
        for wrong in (False, True):
            spec["read_context"] = [{**manifest[0], "inode": str(int(manifest[0]["inode"]) + int(wrong))}]
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            result = subprocess.run([shutil.which("node"), str(script)], cwd=self.base,
                env=env, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            value = json.loads(result.stdout)
            self.assertEqual(value["error"], "HARNESS_GUARD_READ_CONTEXT_DRIFT" if wrong
                else "HARNESS_QUALIFICATION_ABORT_BEFORE_MODEL")


if __name__ == "__main__":
    unittest.main()
