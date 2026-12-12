"""Regress asynchronous native agent registration without admitting a fallback."""
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_harness.core import HarnessError
from agent_harness.opencode_execution import OBSERVED_VERSIONS
from agent_harness.opencode_qualification import _wait_primary_agent


class AgentReadinessTests(unittest.TestCase):
    def test_waits_for_exact_primary_after_empty_and_builtin_catalogs(self):
        target = {"id": "controlled", "mode": "primary"}
        class Server:
            def __init__(self):
                self.calls = 0
            def data(self, method, route):
                assert (method, route) == ("GET", "/api/agent")
                self.calls += 1
                return [[], [{"id": "build", "mode": "primary"}], [target]][self.calls - 1]
        server = Server()
        with patch("agent_harness.opencode_qualification.time.sleep"):
            self.assertEqual(_wait_primary_agent(server, "controlled", time.monotonic() + 2), [target])
        self.assertEqual(server.calls, 3)

    def test_wrong_mode_or_builtin_never_becomes_the_controlled_agent(self):
        class Server:
            def data(self, method, route):
                return [{"id": "controlled", "mode": "subagent"}, {"id": "build", "mode": "primary"}]
        with self.assertRaisesRegex(HarnessError, "deadline exhausted"):
            _wait_primary_agent(Server(), "controlled", time.monotonic() + .015)

    def test_malformed_catalog_is_rejected_instead_of_retried(self):
        for value in (None, {}, ["controlled"], [None]):
            class Server:
                def data(self, method, route):
                    return value
            with self.subTest(value=value), self.assertRaisesRegex(HarnessError, "Invalid native agent catalog"):
                _wait_primary_agent(Server(), "controlled", time.monotonic() + 1)

    def test_expired_deadline_does_not_query_or_dispatch(self):
        class Server:
            def data(self, method, route):
                raise AssertionError("must not query after deadline")
        with self.assertRaisesRegex(HarnessError, "deadline exhausted"):
            _wait_primary_agent(Server(), "controlled", time.monotonic() - 1)

    def test_only_explicitly_observed_versions_are_admitted(self):
        self.assertEqual(OBSERVED_VERSIONS, frozenset({"2.2.5", "2.2.7"}))
        for value in ("2.2.6", "2.2.8", "2.3.0", "2.2.7-fake"):
            self.assertNotIn(value, OBSERVED_VERSIONS)


if __name__ == "__main__":
    unittest.main()
