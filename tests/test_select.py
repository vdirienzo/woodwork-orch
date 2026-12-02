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


class Base(unittest.TestCase):
    """The temp ORCH_DIR and the helpers; no test of its own."""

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

    def item(self, key, issue=None, pr=None, closed=None, **extra):
        (self.dir / "state" / "work").mkdir(exist_ok=True)
        rec = {"schema": 1, "key": key, "kind": key.split("-")[0], "pr": pr, "issue": issue,
               "issues": [issue] if issue else [], "node": "waiting", "visit": 0,
               "closed": closed, **extra}
        (self.dir / "state" / "work" / f"{key}.json").write_text(json.dumps(rec),
                                                                 encoding="utf-8")

    def selection(self):
        return json.loads((self.dir / "state" / "selection.json").read_text())

    def call(self, *args):
        return subprocess.run([sys.executable, str(SELECT), *args], capture_output=True,
                              text=True, cwd=str(self.dir),
                              env=dict(os.environ, ORCH_DIR=str(self.dir)))



class SelectTest(Base):
    def test_no_state_says_none_and_exits_1(self):
        r = self.call()
        self.assertEqual(r.returncode, 1)
        self.assertIn("NONE", r.stdout)

    def test_the_cheapest_free_issue_wins(self):
        self.write("issues", {
            "10": {"number": 10, "verdict": "free", "manifest_bytes": 400,
                   "labels": ["accepted"]},
            "11": {"number": 11, "verdict": "free", "manifest_bytes": 100,
                   "labels": ["accepted"]},
        })
        r = self.call()
        self.assertEqual(r.returncode, 0)
        self.assertIn("#11", r.stdout)

    def test_a_bug_wins_over_an_enhancement_of_the_same_cost(self):
        self.write("issues", {
            "10": {"number": 10, "verdict": "free", "manifest_bytes": 100,
                   "labels": ["enhancement", "accepted"]},
            "11": {"number": 11, "verdict": "free", "manifest_bytes": 100,
                   "labels": ["bug", "accepted"]},
        })
        r = self.call()
        self.assertIn("#11", r.stdout)

    def test_an_unaccepted_issue_is_needs_triage_not_free(self):
        # upstream (#353/#389): only an issue labelled `accepted` may start - the maintainer
        # decides first. #385/#386 carry enhancement, needs-triage and no accepted label.
        self.write("issues", {
            "385": {"number": 385, "verdict": "free", "manifest_bytes": 1,
                    "labels": ["enhancement", "needs-triage"]},
        })
        r = self.call()
        self.assertEqual(r.returncode, 1)
        self.assertIn("NONE", r.stdout)
        listed = self.call("--list").stdout
        self.assertIn("needs-triage", listed)
        self.assertIn("maintainer decides first", listed)

    def test_an_accepted_issue_is_still_selected(self):
        self.write("issues", {
            "392": {"number": 392, "verdict": "free", "manifest_bytes": 1,
                    "labels": ["bug", "accepted"]},
        })
        r = self.call()
        self.assertEqual(r.returncode, 0)
        self.assertIn("#392", r.stdout)

    def test_an_issue_that_does_not_fit_the_budget_is_dropped_with_the_reason(self):
        self.write("issues", {
            "10": {"number": 10, "verdict": "free", "manifest_bytes": 900,
                   "labels": ["accepted"]},
        })
        self.write("policy", {"SLOTS": 1, "MAX_OPEN_PRS": 6, "MANIFEST_CAP": 500})
        self.write("budget", {"schema": 2, "cap": 500, "base_tip": {"packed": 100}, "items": {}})
        r = self.call()
        self.assertEqual(r.returncode, 1)
        self.assertIn("shared budget", self.call("--list").stdout)

    def test_the_bytes_taken_by_an_issue_in_flight_are_reserved(self):
        self.write("issues", {
            "10": {"number": 10, "verdict": "free", "manifest_bytes": 400,
                   "labels": ["accepted"]},
            "20": {"number": 20, "verdict": "taken", "reads": "waiting", "manifest_bytes": 300,
                   "work": "pr-120"},
        })
        self.write("policy", {"SLOTS": 1, "MAX_OPEN_PRS": 6, "MANIFEST_CAP": 600})
        self.item("pr-120", issue=20)
        self.write("budget", {"schema": 2, "cap": 600, "base_tip": {"packed": 100},
                              "items": {"pr-120": {"delta": 300}}})
        r = self.call()
        self.assertEqual(r.returncode, 1)  # 400 > 600 - 100 - 300
        self.assertIn("NONE", r.stdout)

    def test_too_many_open_prs_means_no_new_issue(self):
        self.write("prs", {str(n): {"number": n, "ours": True} for n in range(1, 7)})
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 1,
                                    "labels": ["accepted"]}})
        r = self.call()
        self.assertEqual(r.returncode, 1)
        self.assertIn("merge queue is the bottleneck", r.stdout)

    def test_a_queued_task_beats_a_free_issue(self):
        self.write("prs", {"377": {"number": 377, "ours": True}})
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 1,
                                    "labels": ["accepted"]}})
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
        self.write("issues", {"297": {"number": 297, "verdict": "free", "manifest_bytes": 1,
                                      "labels": ["accepted"]}})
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
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 999,
                                    "labels": ["accepted"]}})
        r = self.call("--list")
        self.assertIn("unknown", r.stdout)
        self.assertIn("not measured", r.stdout)

    def test_the_json_shape(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 1,
                                    "labels": ["accepted"]}})
        r = self.call("--json")
        res = json.loads(r.stdout)
        self.assertEqual(set(res), {"pick", "issues", "tasks", "room", "room_note",
                                  "open_ours", "policy"})


sys.path.insert(0, str(ORCH / "bin"))
import state as st  # noqa: E402


class Write(Base):
    """F13, D-c: the node writes `selection` - a NEW issue or none, and what it was computed from."""

    def inputs(self) -> dict:
        os.environ["ORCH_DIR"] = str(self.dir)
        try:
            return st.inputs("select")
        finally:
            os.environ.pop("ORCH_DIR", None)

    def test_write_records_the_pick_and_its_inputs(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 0,
                                    "labels": ["accepted"]}})
        r = self.call("--write")
        self.assertEqual(r.returncode, 0, r.stderr)
        sel = self.selection()
        self.assertEqual(sel["schema"], 1)
        self.assertEqual(sel["pick"]["kind"], "issue")
        self.assertEqual(sel["pick"]["issue"], 10)
        self.assertEqual(sel["inputs"], self.inputs())
        self.assertEqual(set(sel["inputs"]),
                         {"issues", "prs", "budget", "policy", "deps", "work:issues"})
        self.assertEqual((sel["consumed_at"], sel["consumed_by"], sel["consumed_note"]),
                         (None, None, None))
        self.assertEqual(sel["open_ours"], 0)
        self.assertRegex(sel["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_write_picks_new_issues_only_and_exits_0_whatever_the_pick(self):
        self.write("prs", {"377": {"number": 377, "ours": True}})
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 1,
                                    "labels": ["accepted"]}})
        self.write("queue", [{"id": "cr-377-1", "kind": "coderabbit", "pr": 377,
                              "status": "new"}])
        self.assertIn("TASK cr-377-1", self.call().stdout, "the human view is v1's")
        self.assertEqual(self.call("--write").returncode, 0)
        self.assertEqual(self.selection()["pick"]["issue"], 10, "a task is the item's (take)")
        self.write("prs", {str(n): {"number": n, "ours": True} for n in range(1, 7)})
        self.assertEqual(self.call("--write").returncode, 0)
        pick = self.selection()["pick"]
        self.assertEqual(pick, {"kind": "none",
                                "reason": "6 of our pull requests are open (MAX_OPEN_PRS=6)"})

    def test_an_issue_an_open_item_holds_is_not_a_candidate(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 0,
                                     "labels": ["accepted"]},
                              "11": {"number": 11, "verdict": "free", "manifest_bytes": 5,
                                     "labels": ["accepted"]}})
        self.item("issue-10", issue=10)
        # a closed item holds nothing; keyed pr-111, it leaves issue-11 free for a claim
        self.item("pr-111", pr=111, issue=11, closed={"outcome": "abandoned"})
        self.assertEqual(self.call("--write").returncode, 0)
        self.assertEqual(self.selection()["pick"]["issue"], 11)
        self.assertIn("held by issue-10", self.call("--list").stdout)

    def test_an_issue_whose_issue_item_was_closed_is_not_offered(self):
        # OB-10: a closed work/issue-N keeps its key, so `work.py claim` could never record #N
        # again - select must not offer it, and says why
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 0,
                                     "labels": ["accepted"]},
                              "11": {"number": 11, "verdict": "free", "manifest_bytes": 5,
                                     "labels": ["accepted"]}})
        self.item("issue-10", issue=10, closed={"outcome": "abandoned", "by": "humano"})
        self.assertEqual(self.call("--write").returncode, 0)
        self.assertEqual(self.selection()["pick"]["issue"], 11)
        self.assertIn("issue-10 was closed (abandoned)", self.call("--list").stdout)

    def test_the_same_inputs_write_nothing_and_a_consumed_selection_is_redone(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 0,
                                    "labels": ["accepted"]}})
        self.assertEqual(self.call("--write").returncode, 0)
        before = (self.dir / "state" / "selection.json").read_bytes()
        lines = (self.dir / "history.jsonl").read_text().splitlines()
        self.assertEqual(self.call("--write").returncode, 0)
        self.assertEqual((self.dir / "state" / "selection.json").read_bytes(), before)
        self.assertEqual((self.dir / "history.jsonl").read_text().splitlines(), lines)
        sel = self.selection()
        sel.update(consumed_at="2026-12-01T19:00:00Z", consumed_by="humano",
                   consumed_note="claimed #10 as issue-10")
        self.write("selection", sel)  # what work.py claim leaves: consumed, kept, not cleared
        self.assertEqual(self.call("--write").returncode, 0)
        self.assertIsNone(self.selection()["consumed_at"], "a new pick resets consumed_*")

    def test_an_unreadable_input_is_6_and_writes_nothing(self):
        (self.dir / "state" / "prs.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.call("--write").returncode, 6)
        self.assertFalse((self.dir / "state" / "selection.json").exists())


class Order(Base):
    def test_tasks_by_oldest_push_then_created_at(self):
        self.write("prs", {"377": {"number": 377, "ours": True, "pushed_at": "2026-12-01T16:00:00Z"},
                           "340": {"number": 340, "ours": True, "pushed_at": "2026-12-01T15:00:00Z"}})
        self.write("queue", [
            {"id": "cr-377-1", "kind": "coderabbit", "pr": 377, "status": "new",
             "created_at": "2026-12-01T16:10:00Z"},
            {"id": "cr-340-9", "kind": "coderabbit", "pr": 340, "status": "new",
             "created_at": "2026-12-01T15:20:00Z"},
            {"id": "cr-340-2", "kind": "coderabbit", "pr": 340, "status": "new",
             "created_at": "2026-12-01T15:30:00Z"},
            {"id": "cr-340-1", "kind": "coderabbit", "pr": 340, "status": "new",
             "created_at": "2026-12-01T15:40:00Z", "stale": True}])
        r = self.call()
        self.assertIn("TASK cr-340-9", r.stdout, "the PR pushed longest ago, its oldest task")
        listed = [line.split()[2] for line in self.call("--list").stdout.splitlines()
                  if " task " in line]
        self.assertEqual(listed, ["cr-340-9", "cr-340-2", "cr-377-1", "cr-340-1"])


class Room(Base):
    def test_room_reserves_positive_deltas_of_open_items(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 0,
                                    "labels": ["accepted"]}})
        self.item("pr-340", pr=340)
        self.item("pr-341", pr=341)
        self.item("pr-300", pr=300, closed={"outcome": "merged"})
        self.write("budget", {"schema": 2, "cap": 65536,
                              "base_tip": {"ref": "origin/develop", "packed": 62392},
                              "items": {"pr-340": {"delta": 7}, "pr-341": {"delta": -12},
                                        "pr-300": {"delta": 500}},
                              "packed": 62399})
        res = json.loads(self.call("--json").stdout)
        self.assertEqual(res["room"], 65536 - 62392 - 7)
        self.assertEqual(self.call("--write").returncode, 0)
        self.assertEqual(self.selection()["room"], 65536 - 62392 - 7)

    def test_room_uses_the_base_tip_not_the_last_branch(self):
        # v1 read `packed` - the size of whichever branch was gated last - as the base (N1)
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 0,
                                    "labels": ["accepted"]}})
        self.write("budget", {"packed": 62399, "sha": "193a30a", "cap": 65536})
        res = json.loads(self.call("--json").stdout)
        self.assertIsNone(res["room"], "no base_tip: the room is unknown")
        self.write("budget", {"schema": 2, "cap": 65536, "packed": 64000,
                              "base_tip": {"packed": 62392}, "items": {}})
        self.assertEqual(json.loads(self.call("--json").stdout)["room"], 65536 - 62392)


class Unknown(Base):
    """publish-gate phase B: budget.items[K].delta is null when the merge-base could not be
    measured, and the budget is written for an over-cap (red) measurement too."""

    BUDGET = {"schema": 2, "cap": 65536, "base_tip": {"ref": "origin/develop", "packed": 62392}}

    def test_a_null_delta_makes_the_room_unknown_never_0(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 5000,
                                    "labels": ["accepted"]}})
        self.item("pr-340", pr=340)
        self.item("pr-341", pr=341)
        self.write("budget", dict(self.BUDGET, items={
            "pr-340": {"packed": 62399, "merge_base_packed": None, "delta": None},
            "pr-341": {"packed": 62399, "merge_base_packed": 62392, "delta": 7}}))
        res = json.loads(self.call("--json").stdout)
        self.assertIsNone(res["room"], "a null delta is unknown, never 0")
        self.assertIn("pr-340", res["room_note"])
        # unknown never drops an issue (as v1 with an unknown room): counting the null as 0 would
        # leave 3137 bytes and drop this 5000-byte issue
        self.assertIn("ISSUE #10", self.call().stdout)
        self.assertEqual(self.call("--write").returncode, 0)
        self.assertIsNone(self.selection()["room"])
        self.assertEqual(self.selection()["pick"]["issue"], 10)

    def test_an_over_cap_delta_stays_reserved(self):
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 1,
                                    "labels": ["accepted"]}})
        self.item("pr-340", pr=340)
        self.item("pr-300", pr=300, closed={"outcome": "merged"})
        self.write("budget", dict(self.BUDGET, items={
            "pr-340": {"packed": 66000, "merge_base_packed": 62392, "delta": 3608},
            "pr-300": {"packed": 62399, "merge_base_packed": None, "delta": None}}))
        res = json.loads(self.call("--json").stdout)
        self.assertEqual(res["room"], 65536 - 62392 - 3608, "red, and still reserved; a closed "
                                                            "item's unknown does not count")
        self.assertEqual(self.call().returncode, 1)
        self.assertIn("shared budget", self.call("--list").stdout)


class Rule(Base):
    RULE = "no new issue when open_ours >= MAX_OPEN_PRS"

    def test_the_max_open_prs_rule_is_said_once(self):
        doc = SELECT.read_text(encoding="utf-8").split('"""')[1]
        self.assertIn(self.RULE, doc)
        self.assertNotIn("more than MAX_OPEN_PRS", doc)
        self.assertIn(self.RULE, (ORCH / "config.env.example").read_text(encoding="utf-8"))
        self.write("issues", {"10": {"number": 10, "verdict": "free", "manifest_bytes": 0,
                                    "labels": ["accepted"]}})
        self.write("prs", {str(n): {"number": n, "ours": True} for n in range(1, 6)})
        self.assertIn("ISSUE #10", self.call().stdout, "5 open < 6: a new issue may start")
        self.write("prs", {str(n): {"number": n, "ours": True} for n in range(1, 7)})
        self.assertEqual(self.call().returncode, 1, "6 open >= 6: no new issue")


if __name__ == "__main__":
    unittest.main(verbosity=2)
