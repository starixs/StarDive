"""Offline unit tests for the strict test collector. Contains no product run and no network calls."""

from copy import deepcopy
import unittest
from scripts.ci import benchmark_controls as smoke


class Verdict(unittest.TestCase):
    def setUp(self):
        nodes = smoke.PLAN["nodes"]
        self.info = dict(
            nodes=list(nodes),
            events=[[x, step, "passed"] for x in nodes for step in ("setup", "call", "teardown")],
            everyday={x.rsplit("[", 1)[1][:-1]: True for x in nodes if "::test_everyday_request_first_try[" in x},
        )

    def test_positive(self):
        self.assertEqual(smoke.audit_tests(self.info, 0)["verdict"], "PASS")

    def test_missing(self):
        self.info["nodes"].pop()
        self.assertRaises(ValueError, smoke.audit_tests, self.info, 0)

    def test_duplicate(self):
        self.info["nodes"][0] = self.info["nodes"][1]
        self.assertRaises(ValueError, smoke.audit_tests, self.info, 0)

    def test_incomplete(self):
        self.info["events"].pop()
        self.assertEqual(smoke.audit_tests(self.info, 0)["verdict"], "INVALID")

    def test_skip_or_unexpected_pass(self):
        for v in ("skipped", "xfail/xpass"):
            self.info["events"][1][2] = v
            self.assertEqual(smoke.audit_tests(self.info, 0)["verdict"], "INVALID")

    def test_wrong_despite_successful_process(self):
        self.info["events"][1][2] = "failed"
        self.assertEqual(smoke.audit_tests(self.info, 0)["verdict"], "FAIL")

    def test_no_moving_goalpost(self):
        self.info["everyday"]["press-7"] = False
        self.assertEqual(smoke.audit_tests(self.info, 0)["verdict"], "FAIL")

    def test_wrong_exit(self):
        self.assertEqual(smoke.audit_tests(self.info, 3)["verdict"], "INVALID")

    def test_malformed_json(self):
        for s in ('{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}'):
            self.assertRaises(ValueError, smoke.read_json, s)

    def test_click_mutant(self):
        data = {
            "trials": [
                {"case_id": f"C{i:02d}", "status": "passed" if i == 1 else ("invalid" if i == 6 else "miss")}
                for i in range(1, 13)
            ]
        }
        self.assertEqual(smoke.check_control("click-", data)["observed_hits"], 1)
        wrong = deepcopy(data)
        wrong["trials"][1]["status"] = "passed"
        self.assertRaises(ValueError, smoke.check_control, "click-", wrong)


if __name__ == "__main__":
    unittest.main()
