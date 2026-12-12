"""Credential filtering still covers both serialized and original field text."""
from __future__ import annotations

import json
import re
import unittest

from agent_harness.core import HarnessError
from agent_harness.execution_ledger import sanitized


class ImpactSafetyTests(unittest.TestCase):
    def test_unicode_case_pairs_match_preoptimization_policy(self):
        old = re.compile(r'(?i)(?:authorization|api[_-]?key|password|access[_-]?token)\s*[=:]\s*["\w-]')
        names = ("AUTHORIZATION", "Authorization", "APİ_Key", "Apı-Key", "apıkey",
                 "paſſword", "Password", "acceſs_ToKen", "ACCESS-TOKEN", "accessTOKEN",
                 "аuthorization", "passw0rd", "pAss-word", "api.key", "access token")
        for name in names:
            for ending in ("=A", "\t:\nЯ", "=\u00a0-", ' : "x"', ":\\", "=", "==", ":😃"):
                text = "sample " + name + ending
                expected = any(old.search(s) for s in (text, json.dumps(text, ensure_ascii=False)))
                with self.subTest(text=text):
                    if expected:
                        with self.assertRaisesRegex(HarnessError, "Credential-shaped"):
                            sanitized(text)
                    else:
                        self.assertEqual(text, sanitized(text))

    def test_escaped_fields_and_original_string_both_checked(self):
        # The JSON string form escapes the quote, the decoded field does not.
        with self.assertRaisesRegex(HarnessError, "Credential-shaped"):
            sanitized({"label": 'APİ_KEY="x"'})
        # The colon and value only become adjacent on serialization.
        with self.assertRaisesRegex(HarnessError, "Credential-shaped"):
            sanitized("password:")
        with self.assertRaisesRegex(HarnessError, "Possible credential"):
            sanitized("ghp_" + "Z" * 36)
