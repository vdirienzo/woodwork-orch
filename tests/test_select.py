#!/usr/bin/env python3
"""Tests for the selector (bin/select.py): the pool is small and the budget is shared."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ORCH = Path(__file__).resolve().parent.parent
SELECT = ORCH / "bin" / "select.py"


class SelectTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "state").mkdir()
        self.write("issues", {})
        self.write("prs", {})
        self.write("queue", [])
        self.write("policy", {"SLOTS": 1, "MAX_OPEN_PRS": 6, "MANIFEST_CAP": 65536})
        (self.dir / "deps.json").write_text(json.dumps({}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, value):
        (self.dir / "state" / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")

    def call(self, *args):
        return subprocess.run([sys.executable, str(SELECT), *args], capture_output=True,
                              text=True, cwd=str(self.dir),
                              env=dict(os.environ, ORCH_DIR=str(self.dir)))

    def test_no_state_says_none_and_exits_1(self):
        r = self.call()
        self.assertEqual(r.returncode, 1)
        self.assertIn("NONE", r.stdout)

    def test_the_cheapest_free_issue_wins(self):
        self.write("issues", {
            "10": {"number": 10, "verdict": "free", "manifest_bytes": 400},
            "11": {"number": 11, "verdict": "free", "manifest_bytes": 100},
        })
        r = self.call()
        self.assertEqual(r.returncode, 0)
        self.assertIn("#11", r.stdout)

    def test_a_bug_wins_over_an_enhancement_of_the_same_cost(self):
        self.write("issues", {
            "10": {"number": 10, "verdict": "free", "manifest_bytes": 100,
                   "labels": ["enhancement"]},
            "11": {"number": 11, "verdict": "free", "manifest_bytes": 100, "labels": ["bug"]},
        })
        r = self.call()
        self.assertIn("#11", r.stdout)

    def test_an_issue_that_does_not_fit_the_budget_is_dropped_with_the_reason(self):
        self.write("issues", {
            "10": {"number": 10, "verdict": "free", "manifest_bytes": 900},
        })
        self.write("policy", {"SLOTS": 1, "MAX_OPEN_PRS": 6, "MANIFEST_CAP": 500})
        (self.dir / "state" / "budget.json").write_text(json.dumps({"packed": 100, "cap": 500}),
                                                        encoding="utf-8")
        r = self.call()
        self.assertEqual(r.returncode, 1)
        self.assertIn("shared budget", self.call("--list").stdout)

    def test_the_bytes_taken_by_an_issue_in_flight_are_reserved(self):
        self.write("issues", {
            "10": {"number": 10, "verdict": "free", "manifest_bytes": 400},
            "20": {"number": 20, "verdict": "taken", "reads": "published", "manifest_bytes": 300},
        })
        self.write("policy", {"SLOTS": 1, "MAX_OPEN_PRS": 6, "MANIFEST_CAP": 600})
        (self.dir / "state" / "budget.json").write_text(json.dumps({"packed": 100, "cap": 600}),
                                                        encoding="utf-8")
        r = self.call()
        self.assertEqual(r.returncode, 1)  # 400 > 600 - 100 - 300
        self.assertIn("NONE", r.stdout)

    def test_too_many_open_prs_means_no_new_issue(self):
        self.write("prs", {str(n): {"number": n, "ours": True} for n in range(1, 7)})
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 1}})
        r = self.call()
        self.assertEqual(r.returncode, 1)
        self.assertIn("merge queue is the bottleneck", r.stdout)

    def test_a_queued_task_beats_a_free_issue(self):
        self.write("prs", {"377": {"number": 377, "ours": True}})
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 1}})
        self.write("queue", [{"id": "cr-377-1", "kind": "coderabbit", "pr": 377,
                              "status": "new"}])
        r = self.call()
        self.assertEqual(r.returncode, 0)
        self.assertIn("TASK cr-377-1", r.stdout)

    def test_a_task_whose_pr_is_merged_is_not_kept(self):
        self.write("queue", [{"id": "cr-9-1", "kind": "coderabbit", "pr": 9, "status": "new"}])
        r = self.call()
        self.assertEqual(r.returncode, 1)

    def test_a_dependency_blocks(self):
        self.write("issues", {"297": {"number": 297, "verdict": "free", "manifest_bytes": 1},
                             "299": {"number": 299, "verdict": "taken", "manifest_bytes": 1}})
        (self.dir / "deps.json").write_text(json.dumps({"blocked_by": {"297": [299]}}),
                                            encoding="utf-8")
        r = self.call()
        self.assertEqual(r.returncode, 1)
        self.assertIn("waits for #299", self.call("--list").stdout)

    def test_an_issue_the_maintainer_owns_is_never_picked(self):
        self.write("issues", {"125": {"number": 125, "verdict": "free", "manifest_bytes": 1}})
        (self.dir / "deps.json").write_text(json.dumps({"maintainer": {"125": "his own PR #369"}}),
                                            encoding="utf-8")
        r = self.call()
        self.assertEqual(r.returncode, 1)

    def test_a_dependency_that_is_no_longer_open_is_satisfied(self):
        # deps.json is a human ruling; the open set is the live fact (measured 2026-12-01: #360
        # merged and #359 still read as blocked).
        self.write("issues", {"297": {"number": 297, "verdict": "free", "manifest_bytes": 1}})
        (self.dir / "deps.json").write_text(json.dumps({"blocked_by": {"297": [299]}}),
                                            encoding="utf-8")
        r = self.call()
        self.assertEqual(r.returncode, 0)
        self.assertIn("#297", r.stdout)

    def test_explain_says_why_an_issue_lost(self):
        self.write("issues", {"297": {"number": 297, "verdict": "free", "manifest_bytes": 1},
                             "299": {"number": 299, "verdict": "taken", "manifest_bytes": 1}})
        (self.dir / "deps.json").write_text(json.dumps({"blocked_by": {"297": [299]}}),
                                            encoding="utf-8")
        r = self.call("--explain", "297")
        self.assertIn("DROPPED", r.stdout)
        self.assertIn("#299", r.stdout)

    def test_an_unreadable_state_is_unknown(self):
        (self.dir / "state" / "issues.json").write_text("{not json", encoding="utf-8")
        r = self.call()
        self.assertEqual(r.returncode, 6)

    def test_an_unmeasured_budget_is_unknown_not_the_whole_cap(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 999}})
        r = self.call("--list")
        self.assertIn("unknown", r.stdout)
        self.assertIn("not measured", r.stdout)

    def test_the_json_shape(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 1}})
        r = self.call("--json")
        res = json.loads(r.stdout)
        self.assertEqual(set(res), {"pick", "issues", "tasks", "room", "room_note",
                                  "open_ours", "policy"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
