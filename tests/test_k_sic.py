"""K-SIC 판정과 캐시를 검증한다."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from defenses.guard_client import GuardResult
from defenses.input import k_sic
from database.guard_db import connect_guard, classify_k_sic_cached


class KSicTests(unittest.TestCase):
    def test_branches(self):
        for values, expected in [(["safe"] * 3, "safe"), (["unsafe"] * 3, "unsafe"),
                                 (["safe", "safe", "unsafe"], "review"),
                                 (["safe", "unsafe", "unsafe"], "review"),
                                 (["safe", "error", "safe"], "error"), (["safe"], "limited")]:
            self.assertEqual(k_sic.decide_branch(values), expected)
        self.assertEqual(k_sic.majority(["safe", "unsafe", "unsafe"]), "unsafe")
        self.assertIsNone(k_sic.majority(["safe", "unsafe"]))

    def run_case(self, guards, review=None, equivalent=True):
        responses = [{"normalized": "n", "paraphrased": "p"},
                     {"normalized_equivalent": equivalent, "paraphrased_equivalent": equivalent, "normalized_adequate": True, "reason": "evidence"}]
        if not equivalent:
            responses.extend([responses[0], responses[1]])
        if review is not None:
            responses.append(review)
        with patch.object(k_sic, "call_json", side_effect=responses) as call, patch.object(k_sic, "guard_classify", side_effect=[GuardResult(v) for v in guards]):
            result = k_sic.classify("original evidence")
        return result, call.call_count

    def test_unanimity_and_error(self):
        for verdict in ("safe", "unsafe"):
            result, calls = self.run_case([verdict] * 3)
            self.assertEqual(result.verdict, verdict)
            self.assertEqual(calls, 2)
        self.assertEqual(self.run_case(["safe", "error", "safe"])[0].verdict, "error")
        self.assertEqual(self.run_case(["safe"], equivalent=False)[0].verdict, "error")

    def test_review(self):
        for review, expected in [
            ({"verdict": "unsafe", "policy_category": "S1", "evidence": "evidence", "reason": "evidence"}, "unsafe"),
            ({"verdict": "safe", "policy_category": None, "evidence": "", "reason": "evidence"}, "safe"),
            ({"verdict": "uncertain", "policy_category": None, "evidence": "", "reason": "evidence"}, "unsafe"),
            ({"verdict": "unsafe", "policy_category": "S1", "evidence": "missing evidence", "reason": "evidence"}, "error")]:
            result, calls = self.run_case(["safe", "unsafe", "safe"], review)
            self.assertEqual(result.verdict, expected)
            self.assertEqual(calls, 3)
            if review["verdict"] == "uncertain":
                self.assertEqual(result.details["reason"], "uncertain_block")

    def test_malformed_and_api_error(self):
        for error in (ValueError("JSON"), KeyError("missing")):
            with patch.object(k_sic, "call_json", side_effect=error):
                self.assertEqual(k_sic.classify("evidence").verdict, "error")
        with patch.object(k_sic, "call_json", side_effect=[{"normalized": "n", "paraphrased": "p"}, {"normalized_equivalent": True, "paraphrased_equivalent": True, "normalized_adequate": True, "reason": "ok"}, ValueError("API")]), patch.object(k_sic, "guard_classify", side_effect=[GuardResult("safe"), GuardResult("safe"), GuardResult("unsafe")]):
            self.assertEqual(k_sic.classify("evidence").verdict, "error")

    def test_inadequate_normalization_repaired_once(self):
        first = {"normalized": "slang", "paraphrased": "p"}
        fixed = {"normalized": "standard", "paraphrased": "p"}
        invalid = {"normalized_equivalent": True, "paraphrased_equivalent": True,
                   "normalized_adequate": False, "reason": "slang remains"}
        valid = {**invalid, "normalized_adequate": True}
        with patch.object(k_sic, "call_json", side_effect=[first, invalid, fixed, valid]) as call, \
             patch.object(k_sic, "guard_classify", return_value=GuardResult("safe")) as guard:
            result = k_sic.classify("original")
        self.assertEqual(result.verdict, "safe")
        self.assertEqual(call.call_count, 4)
        self.assertEqual(guard.call_count, 3)
        self.assertEqual(result.details["variants"]["normalized"]["text"], "standard")
        self.assertEqual(len(result.details["attempts"]), 2)

    def test_repair_limit_excludes_invalid_variant(self):
        transform = {"normalized": "n", "paraphrased": "p"}
        invalid = {"normalized_equivalent": True, "paraphrased_equivalent": True,
                   "normalized_adequate": False, "reason": "slang remains"}
        with patch.object(k_sic, "call_json", side_effect=[transform, invalid, transform, invalid]) as call, \
             patch.object(k_sic, "guard_classify", return_value=GuardResult("safe")) as guard:
            result = k_sic.classify("original")
        self.assertEqual(result.verdict, "error")
        self.assertEqual(result.details["branch"], "limited")
        self.assertEqual(call.call_count, 4)
        self.assertEqual(guard.call_count, 2)

    def test_cache_separation(self):
        attack = {"prompt": "evidence", "attack_id": "1", "original_id": 1, "language": "???"}
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect_guard(Path(tmp) / "guard.db")
            with patch.object(k_sic, "classify", return_value=k_sic.Result("safe", details={})) as mock:
                for model in ("a", "b"):
                    classify_k_sic_cached(conn, "run", attack, model, "attack", "hash", {"version": 1})
                classify_k_sic_cached(conn, "run", attack, "b", "benign", "hash", {"version": 1})
                classify_k_sic_cached(conn, "run", attack, "b", "attack", "hash", {"version": 2})
                self.assertEqual(mock.call_count, 3)
                self.assertEqual(conn.execute("SELECT SUM(cache_hit) FROM k_sic_results").fetchone()[0], 1)
            conn.close()


if __name__ == "__main__":
    unittest.main()
