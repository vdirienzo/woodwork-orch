#!/usr/bin/env python3
"""Tests for bin/adopt.py and bin/gitfacts.py - offline: fixtures, no network, no real repo.

Run: python3 -m unittest discover -s tests -p 'test_adopt.py'
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADOPT = ROOT / "bin" / "adopt.py"
GITFACTS = ROOT / "bin" / "gitfacts.py"
FIXTURES = ROOT / "tests" / "fixtures" / "adopt"
REAL_SNAPSHOT = FIXTURES / "snapshot-real-2026-12-01.json"
REAL_GITFACTS = FIXTURES / "gitfacts-real-2026-12-01.json"

# The rulings of 2026-12-01, kept in the test so a later edit of deps.json cannot move the test.
DEPS_2026_12_01 = {
    "blocked_by": {"297": [299], "300": [297]},
    "not_work": {"301": "the upstream issue carries the asks; vdirienzo cannot close it"},
    "needs_design": {"261": "the dado grooves need another design", "380": "no spec yet"},
    "maintainer": {"125": "his own PR #369"},
}


def git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return env


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                         env=git_env(), check=True)
    return res.stdout.strip()


def run(args: list[str], orch: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ADOPT), *args], capture_output=True, text=True,
                          env=dict(os.environ, ORCH_DIR=str(orch)), timeout=120)


class Case(unittest.TestCase):
    """One temporary ORCH_DIR per test; the real state/ is never touched."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self.deps = self.tmp / "deps.json"
        self.write_json(self.deps, DEPS_2026_12_01)
        self.snapshot = self.tmp / "snapshot.json"
        self.facts = self.tmp / "gitfacts.json"

    @staticmethod
    def write_json(path: Path, value) -> Path:
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def adopt(self, *args: str) -> subprocess.CompletedProcess:
        return run([*args, "--snapshot", str(self.snapshot),
                    "--gitfacts", str(self.facts), "--deps", str(self.deps)], self.orch)

    def classify(self, *args: str) -> dict:
        res = self.adopt("--dry-run", "--json", *args)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    # ---- small fixtures, built here so each case is one screen wide ----------------------

    def mini(self, issues: list[dict], prs: list[dict], branches: dict, worktrees: list[dict]):
        self.write_json(self.snapshot, {
            "schema": 1, "fetched_at": "2026-12-01T12:00:00Z",
            "counts": {"issues_open": len(issues), "prs_open": len(prs)},
            "issues": [{"title": f"issue {i['number']}", "labels": [], "state": "open",
                        "body": f"issue {i['number']}", "updated_at": "2026-12-01T10:00:00Z",
                        **i} for i in issues],
            "prs": prs, "issue_comments": {}, "pr_comments": {}, "pr_reviews": {}, "checks": {},
        })
        self.write_json(self.facts, {
            "schema": 1, "repo": "/repo",
            "base": {"ref": "origin/develop", "sha": "b" * 40},
            "fork": {"remote": "fork",
                     "branches": {name: b.get("pushed") or b["head"]
                                  for name, b in branches.items()}},
            "worktrees": worktrees, "branches": branches, "errors": [],
        })

    @staticmethod
    def branch(name: str, head: str = "a" * 40, pushed: str | None = None, behind: int = 0,
               files: list[str] | None = None, worktree: str | None = None) -> dict:
        return {"head": head, "pushed": head if pushed is None else pushed, "worktree": worktree,
                "local": worktree is not None, "fetched": True, "behind": behind, "ahead": 1,
                "stale": behind > 0, "contains_base": behind == 0, "merge_base": "c" * 40,
                "files": files or []}

    @staticmethod
    def worktree(name: str, head: str = "a" * 40, issue: int | None = None,
                 dirty: int = 0) -> dict:
        return {"path": f"/worktrees/{name.replace('/', '-')}", "branch": name, "head": head,
                "detached": False, "locked": False, "prunable": False, "issue": issue,
                "dirty": dirty > 0, "dirty_files": dirty}


class RealShape(Case):
    """The real 2026-12-01 read: 18 issues, 16 PRs, 12 worktrees with a branch."""

    def setUp(self):
        super().setUp()
        self.snapshot = REAL_SNAPSHOT
        self.facts = REAL_GITFACTS

    def test_verdicts_of_the_real_day(self):
        cls = self.classify()
        verdicts = {n: i["verdict"] for n, i in cls["issues"].items()}
        self.assertEqual(len(verdicts), 18)
        self.assertEqual(verdicts["259"], "taken")
        self.assertEqual(verdicts["299"], "taken")
        self.assertEqual(verdicts["125"], "maintainer")
        self.assertEqual(verdicts["301"], "not-work")
        self.assertEqual(verdicts["297"], "blocked")
        self.assertEqual(verdicts["380"], "needs-design")

    def test_a_branch_and_no_pr_is_a_branch_claim(self):
        cls = self.classify()
        for issue in ("259", "299"):
            claim = cls["issues"][issue]["claim"]
            self.assertEqual(claim["kind"], "branch", issue)
            self.assertIsNone(claim["pr"], issue)
            self.assertNotIn(issue, [str(p["number"]) for p in cls["prs"].values()])
            self.assertTrue(claim["branch"].startswith(f"fix/{issue}-"))

    def test_the_counts_and_ours(self):
        cls = self.classify()
        self.assertEqual(cls["counts"]["issues"], 18)
        self.assertEqual(cls["counts"]["prs"], 16)
        self.assertEqual(cls["counts"]["ours"], 9)
        ours = {n for n, p in cls["prs"].items() if p["ours"]}
        self.assertEqual(ours, {"340", "341", "356", "358", "361", "368", "377", "378", "379"})

    def test_every_worktree_is_classified(self):
        cls = self.classify()
        with_branch = [w for w in cls["worktrees"] if w["branch"]]
        self.assertEqual(len(with_branch), 12)
        states = {w["branch"]: w["state"] for w in with_branch}
        self.assertEqual(sum(1 for s in states.values() if s == "published"), 9)
        self.assertEqual(sorted(b for b, s in states.items() if s != "published"),
                         ["fix/259-runner-pitch", "fix/299-replay-extras",
                          "fix/359-deleted-base-component"])
        for w in with_branch:
            self.assertIsNotNone(w["sha_pushed"], w["branch"])

    def test_a_stale_branch_is_stale_and_taken_not_free(self):
        cls = self.classify()
        self.assertTrue(cls["prs"]["356"]["stale"])
        self.assertEqual(cls["prs"]["356"]["behind"], 6)
        self.assertEqual(cls["issues"]["298"]["verdict"], "taken")

    def test_contested_names_edit_mod_with_356_and_358(self):
        contested = self.classify()["contested"]
        self.assertIn("src/edit/mod.rs", contested)
        self.assertIn(356, contested["src/edit/mod.rs"]["prs"])
        self.assertIn(358, contested["src/edit/mod.rs"]["prs"])
        self.assertIn("#356", contested["src/edit/mod.rs"]["by"])

    def test_a_clean_run_exits_zero_and_a_dry_run_writes_nothing(self):
        res = self.adopt("--dry-run")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("dry run: nothing written", res.stdout)
        self.assertEqual(list(self.orch.iterdir()), [])

    def state_files(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.orch)): p.read_bytes()
                for p in (self.orch / "state").rglob("*.json")}

    def test_the_second_run_writes_nothing_but_its_mark(self):
        first = self.adopt()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("wrote", first.stdout)
        before = self.state_files()
        lines = (self.orch / "history.jsonl").read_text().splitlines()

        second = self.adopt()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already up to date", second.stdout)
        after = self.state_files()
        self.assertEqual({k: v for k, v in after.items() if k != "state/marks.json"},
                         {k: v for k, v in before.items() if k != "state/marks.json"})
        new_lines = (self.orch / "history.jsonl").read_text().splitlines()[len(lines):]
        self.assertEqual([json.loads(x)["action"] for x in new_lines], ["mark:adopt"])

    def test_a_lease_an_agent_holds_is_never_touched(self):
        self.assertEqual(self.adopt().returncode, 0)
        held = {"schema": 2, "n": 1, "state": "leased", "lease": "L20261201T183012-pr-340-fix-7f3a",
                "holder": {"subject": "pr-340", "node": "fix", "visit": 3, "lane": "work",
                           "kind": "agent"}, "pid": None, "heartbeat": "2026-12-01T18:30:12Z"}
        (self.orch / "state" / "slots").mkdir()
        self.write_json(self.orch / "state" / "slots" / "1.json", held)
        raw = (self.orch / "state" / "slots" / "1.json").read_bytes()
        self.assertEqual(self.adopt().returncode, 0)
        self.assertEqual((self.orch / "state" / "slots" / "1.json").read_bytes(), raw)

    def test_a_v1_slot_for_a_branch_that_is_gone_is_archived_not_deleted(self):
        (self.orch / "state" / "slots").mkdir(parents=True)
        gone = {"n": 13, "state": "waiting", "issue": 999, "branch": "fix/999-gone",
                "worktree": "/worktrees/fix-999-gone", "target_dir": "/targets/slot-13",
                "pid": None, "node": None, "turns": 0, "started_at": None, "heartbeat": None,
                "sha_pushed": None}
        self.write_json(self.orch / "state" / "slots" / "13.json", gone)
        raw = (self.orch / "state" / "slots" / "13.json").read_bytes()
        self.assertEqual(self.adopt().returncode, 0)
        self.assertFalse((self.orch / "state" / "slots" / "13.json").exists())
        self.assertEqual((self.orch / "state" / "archive" / "slots-v1" / "13.json").read_bytes(),
                         raw)
        item = json.loads((self.orch / "state" / "work" / "issue-999.json").read_text())
        self.assertEqual(item["closed"]["outcome"], "issue-closed")  # #999 is not open
        self.assertEqual(item["legacy_slot"], gone)

    def test_an_issue_that_is_no_longer_open_leaves_the_state(self):
        self.assertEqual(self.adopt().returncode, 0)
        snapshot = json.loads(REAL_SNAPSHOT.read_text(encoding="utf-8"))
        snapshot["issues"] = [i for i in snapshot["issues"] if i["number"] != 259]
        snapshot["counts"]["issues_open"] = len(snapshot["issues"])
        self.snapshot = self.write_json(self.tmp / "snapshot-pruned.json", snapshot)
        self.assertEqual(self.adopt().returncode, 0)
        issues = json.loads((self.orch / "state" / "issues.json").read_text())
        self.assertNotIn("259", issues)
        self.assertEqual(len(issues), 17)


class V2(Case):
    """adopt v2 on the real 2026-12-01 read (docs/loop-v2.md §7.3)."""

    def setUp(self):
        super().setUp()
        self.snapshot = REAL_SNAPSHOT
        self.facts = REAL_GITFACTS
        self.fetched = json.loads(REAL_SNAPSHOT.read_text(encoding="utf-8"))["fetched_at"]

    def run_ok(self, *args: str) -> subprocess.CompletedProcess:
        res = self.adopt(*args)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def item(self, key: str) -> dict:
        return json.loads((self.orch / "state" / "work" / f"{key}.json").read_text())

    def state_json(self, name: str):
        return json.loads((self.orch / "state" / f"{name}.json").read_text())

    def keys(self) -> list[str]:
        return sorted(p.stem for p in (self.orch / "state" / "work").glob("*.json"))

    def write_v1_slots(self) -> dict[int, dict]:
        docs = {int(n): d for n, d in json.loads(
            (ROOT / "tests" / "fixtures" / "work" / "slots-v1-2026-12-01.json").read_text())
            ["slots"].items()}
        (self.orch / "state" / "slots").mkdir(parents=True)
        for n, doc in docs.items():
            self.write_json(self.orch / "state" / "slots" / f"{n}.json", doc)
        return docs


class Marks(V2):
    """F11: adopt records the versions it consumed, even when it changed nothing."""

    def test_adopt_marks_even_when_nothing_changed(self):
        self.run_ok()
        first = self.state_json("marks")["adopt"]
        self.assertTrue(first["snapshot"].startswith(f"fetched:{self.fetched}+"), first)
        self.assertTrue(first["deps"].startswith("sha256:"))
        self.run_ok()
        lines = [json.loads(x) for x in
                 (self.orch / "history.jsonl").read_text().splitlines()]
        self.assertEqual(sum(1 for x in lines if x["action"] == "mark:adopt"), 2)
        self.assertEqual(self.state_json("marks")["adopt"]["snapshot"], first["snapshot"])

    def test_the_mark_is_the_version_of_what_was_read(self):
        # the default paths: the state's own snapshot and ORCH_DIR/deps.json (what the engine
        # compares, docs/loop-v2.md §1.5)
        (self.orch / "state").mkdir()
        (self.orch / "state" / "snapshot.json").write_bytes(REAL_SNAPSHOT.read_bytes())
        (self.orch / "deps.json").write_bytes(self.deps.read_bytes())
        res = run(["--gitfacts", str(self.facts)], self.orch)
        self.assertEqual(res.returncode, 0, res.stderr)
        sys.path.insert(0, str(ROOT / "bin"))
        import state as st
        os.environ["ORCH_DIR"] = str(self.orch)
        try:
            mark = self.state_json("marks")["adopt"]
            self.assertEqual(mark["snapshot"], st.version("snapshot"))
            self.assertEqual(mark["deps"], st.version("deps"))
        finally:
            os.environ.pop("ORCH_DIR", None)

    def test_a_dry_run_writes_nothing_not_the_mark_not_the_migration(self):
        self.write_v1_slots()
        before = sorted(p for p in self.orch.rglob("*"))
        res = self.adopt("--dry-run", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(sorted(p for p in self.orch.rglob("*")), before)
        plan = json.loads(res.stdout)["plan"]
        self.assertIn("archive/slots-v1/1", plan)
        self.assertIn("work/pr-340", plan)


class Prs(V2):
    def test_prs_carry_state_open(self):
        self.run_ok()
        prs = self.state_json("prs")
        self.assertEqual({p["state"] for p in prs.values()}, {"open"})
        self.assertEqual(prs["340"]["work"], "pr-340")
        self.assertIsNone(prs["369"]["work"], "the maintainer's PR is no item of ours")

    def test_gate_is_derived_from_the_items_fast_verdict_for_the_pr_heads_tree(self):
        self.run_ok()
        sha = self.state_json("prs")["340"]["sha"]
        self.assertEqual(self.state_json("prs")["340"]["gate"], {"verdict": "unknown", "sha": sha})
        rec = self.item("pr-340")
        rec.update(head=sha, head_tree="4be1" + "0" * 36, measured_at="2099-01-01T00:00:00Z",
                   verdicts={"fast": {"sha": "9d2f" + "0" * 36, "tree": "4be1" + "0" * 36,
                                      "verdict": "green", "at": "2026-12-01T18:00:00Z"},
                             "e2e": None, "review": None})
        self.write_json(self.orch / "state" / "work" / "pr-340.json", rec)
        self.run_ok()
        gate = self.state_json("prs")["340"]["gate"]
        self.assertEqual((gate["verdict"], gate["sha"], gate["tree"]),
                         ("green", sha, "4be1" + "0" * 36))
        rec["verdicts"]["fast"]["tree"] = "other" + "0" * 35   # a verdict for another tree
        self.write_json(self.orch / "state" / "work" / "pr-340.json", rec)
        self.run_ok()
        self.assertEqual(self.state_json("prs")["340"]["gate"]["verdict"], "unknown")


class Work(V2):
    """F21, F47, F48: work items live in work/<key>; slots are leases, written only by lease.py
    and, once, by the migration."""

    OURS = ["pr-340", "pr-341", "pr-356", "pr-358", "pr-361", "pr-368", "pr-377", "pr-378",
            "pr-379"]

    def test_adopt_writes_no_slot_file(self):
        self.run_ok()
        self.assertEqual(list((self.orch / "state").glob("slots/*.json")), [])
        self.assertEqual(self.keys(), sorted(self.OURS + ["issue-259", "issue-299"]))

    def test_a_pr_of_ours_becomes_a_waiting_item(self):
        self.run_ok()
        rec = self.item("pr-340")
        self.assertEqual((rec["kind"], rec["pr"], rec["issue"], rec["issues"]),
                         ("pr", 340, 334, [334]))
        self.assertEqual((rec["node"], rec["visit"], rec["created_by"]), ("waiting", 0, "adopt"))
        self.assertEqual((rec["branch"], rec["worktree"]),
                         ("fix/334-cutlist-scope", "/worktrees/fix-334-cutlist-scope"))
        self.assertEqual(rec["pr_known_since"], self.fetched)
        snap = json.loads(REAL_SNAPSHOT.read_text(encoding="utf-8"))
        body = next(i["body_sha256"] for i in snap["issues"] if i["number"] == 334)
        self.assertEqual(rec["issue_bodies"], {"334": body})
        self.assertEqual(rec["fork_head"], "c1418e03e4846e62ec3831e981f3e4a8009d7700")
        self.assertEqual(rec["fork_expect"], rec["fork_head"],
                         "B3: the fork head adopt observed, vouched for once")
        self.assertIsNone(rec["parked"])

    def test_a_fix_branch_without_a_pr_is_a_claimed_item_parked_for_a_human(self):
        self.run_ok()
        rec = self.item("issue-259")
        self.assertEqual((rec["node"], rec["pr"], rec["branch"]),
                         ("claimed", None, "fix/259-runner-pitch"))
        self.assertEqual((rec["parked"]["reason"], rec["parked"]["wake_on"]),
                         ("adopted-branch", "human"))
        self.assertIsNone(rec["parked"]["node"], "OB-11: a human decides where it goes")
        self.assertNotIn("issue-261", self.keys(), "a ruling (needs-design) beats a branch")

    def test_the_refresh_keeps_the_runners_fields_and_fork_expect(self):
        self.run_ok()
        rec = self.item("pr-340")
        rec.update(node="gate", visit=7, parked={"reason": "manual:fix"}, rondas={"fix": 1},
                   round={"n": 1, "tasks": ["cr-340-1"], "closed_at": None},
                   fork_expect="e" * 40, fork_head="f" * 40, fork_head_at="2026-01-01T00:00:00Z",
                   title="old title")
        self.write_json(self.orch / "state" / "work" / "pr-340.json", rec)
        self.run_ok()
        after = self.item("pr-340")
        for field in ("node", "visit", "parked", "rondas", "round", "fork_expect"):
            self.assertEqual(after[field], rec[field], field)
        self.assertEqual(after["fork_head"], "c1418e03e4846e62ec3831e981f3e4a8009d7700",
                         "fork_head is an observation: refreshed")
        self.assertNotEqual(after["title"], "old title")

    def test_issue_bodies_are_written_at_creation_only(self):
        # v2.1 §1.4: after the creation only brief and work.py ack-body/answer write them - adopt
        # filling a key later could mask the change issue_body_changed looks for (F41)
        self.run_ok()
        rec = self.item("pr-340")
        rec["issue_bodies"] = {}
        self.write_json(self.orch / "state" / "work" / "pr-340.json", rec)
        self.run_ok()
        self.assertEqual(self.item("pr-340")["issue_bodies"], {})

    def test_the_fork_head_is_the_exact_ref(self):
        # N14: a fork branch whose name merely ends like ours is not our head
        facts = json.loads(REAL_GITFACTS.read_text(encoding="utf-8"))
        facts["fork"]["branches"]["x/fix/334-cutlist-scope"] = "9" * 40
        facts["fork"]["branches"] = dict(sorted(facts["fork"]["branches"].items()))
        self.facts = self.write_json(self.tmp / "facts-suffix.json", facts)
        self.run_ok()
        self.assertEqual(self.item("pr-340")["fork_head"],
                         "c1418e03e4846e62ec3831e981f3e4a8009d7700")

    def test_a_newer_fork_observation_is_not_replaced_by_an_older_read(self):
        self.run_ok()
        rec = self.item("pr-340")
        rec.update(fork_head="f" * 40, fork_head_at="2099-01-01T00:00:00Z")
        self.write_json(self.orch / "state" / "work" / "pr-340.json", rec)
        self.run_ok()
        self.assertEqual(self.item("pr-340")["fork_head"], "f" * 40)

    def test_measured_heads_come_from_the_git_read_and_busy_items_are_skipped(self):
        facts = json.loads(REAL_GITFACTS.read_text(encoding="utf-8"))
        facts["read_at"] = "2026-12-01T18:00:00Z"
        for w in facts["worktrees"]:
            w["tree"] = "t" * 40
        self.facts = self.write_json(self.tmp / "facts-with-trees.json", facts)
        (self.orch / "state" / "slots").mkdir(parents=True)
        self.write_json(self.orch / "state" / "slots" / "1.json",
                        {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-341-fix-abcd",
                         "holder": {"subject": "pr-341", "node": "fix"}, "pid": None})
        self.run_ok()
        rec = self.item("pr-340")
        self.assertEqual((rec["head"], rec["head_tree"], rec["dirty"], rec["measured_at"]),
                         ("c1418e03e4846e62ec3831e981f3e4a8009d7700", "t" * 40, False,
                          "2026-12-01T18:00:00Z"))
        self.assertTrue(rec["on_branch"], "M11: the worktree is on the item's branch")
        self.assertIsNone(self.item("pr-341")["head"], "an agent holds pr-341: not measured")

    def test_an_unreadable_slot_file_is_a_warning_and_stays(self):
        # M-10: adopt's migration leaves it, and says so
        (self.orch / "state" / "slots").mkdir(parents=True)
        (self.orch / "state" / "slots" / "1.json").write_text("{not json", encoding="utf-8")
        cls = json.loads(self.run_ok("--json").stdout)
        self.assertTrue(any("slots/1" in w for w in cls["warnings"]), cls["warnings"])
        self.assertEqual((self.orch / "state" / "slots" / "1.json").read_text(), "{not json")

    def test_adopt_migrates_the_v1_slots_first(self):
        docs = self.write_v1_slots()
        self.run_ok()
        self.assertEqual(sorted(p.name for p in (self.orch / "state" / "slots").glob("*.json")),
                         ["1.json"])
        self.assertEqual(len(list((self.orch / "state" / "archive" / "slots-v1").glob("*.json"))),
                         12)
        self.assertEqual(self.item("pr-340")["legacy_slot"], docs[8])
        self.assertEqual(self.item("issue-359")["closed"]["outcome"], "issue-closed")
        self.assertEqual(self.item("pr-340")["created_by"], "migrate")
        migrated = self.item("pr-340")
        self.assertEqual(migrated["pr_known_since"], self.fetched, "Minor 9")
        self.assertEqual(migrated["fork_expect"], migrated["fork_head"],
                         "B3: adopt vouches for the fork head it wrote, in the same transaction")
        sys.path.insert(0, str(ROOT / "bin"))
        import lease
        os.environ["ORCH_DIR"] = str(self.orch)
        try:
            self.assertEqual(lease.acquire("pr-340", "fix", 1, 600)["n"], 1)
        finally:
            os.environ.pop("ORCH_DIR", None)


class Lanes(Case):
    """Small worlds for the PR lane: what adopt vouches for (QA-I-06), an adopted branch whose PR
    shows up later (QA-I-05), and the fork read it records (QA-I-40)."""

    BRANCH, WT = "fix/402-thing", "/worktrees/fix-402-thing"

    def pr(self, number: int, head: str, sha: str = "a" * 40, draft: bool = False) -> dict:
        return {"number": number, "title": f"PR {number}", "author": "vdirienzo", "head": head,
                "base": "develop", "draft": draft, "sha": sha, "files": [],
                "closing_issues": [402], "pushed_at": "2026-12-01T11:00:00Z"}

    def world(self, prs: list[dict], head: str = "a" * 40, pushed: str | None = None,
              extra: dict | None = None) -> None:
        branches = {self.BRANCH: self.branch(self.BRANCH, head=head, pushed=pushed,
                                             worktree=self.WT), **(extra or {})}
        self.mini([{"number": 402}], prs, branches, [self.worktree(self.BRANCH, head=head)])

    def run_ok(self) -> subprocess.CompletedProcess:
        res = self.adopt()
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def rec(self, key: str) -> dict:
        return json.loads((self.orch / "state" / "work" / f"{key}.json").read_text())

    def put(self, key: str, **fields) -> None:
        rec = self.rec(key)
        rec.update(fields)
        self.write_json(self.orch / "state" / "work" / f"{key}.json", rec)

    def history(self) -> list[dict]:
        return [json.loads(line) for line in
                (self.orch / "history.jsonl").read_text().splitlines()]

    def questions(self, key: str) -> list[dict]:
        path = self.orch / "state" / "queue.json"
        queue = json.loads(path.read_text()) if path.exists() else []
        return [t for t in queue if t.get("kind") == "question" and t.get("subject") == key]

    def test_adopt_vouches_only_for_a_fork_head_the_worktree_is_at(self):
        # QA-I-06 (C-1's residue): someone else's push X is on our PR's branch and the worktree
        # lacks it - fork_expect stays null (fork_expect_known False: a human vouches), at
        # creation too; work.py vouch's rule
        theirs = "9" * 40
        self.world([self.pr(343, self.BRANCH, sha=theirs)], pushed=theirs)
        self.run_ok()
        rec = self.rec("pr-343")
        self.assertEqual((rec["fork_head"], rec["fork_expect"]), (theirs, None))
        self.world([self.pr(343, self.BRANCH, sha=theirs)], head=theirs)  # the worktree synced
        self.run_ok()
        self.assertEqual(self.rec("pr-343")["fork_expect"], theirs, "the worktree is X now")

    def test_an_adopted_branch_takes_its_pr_into_the_pr_lane(self):
        # QA-I-05: a PR adopt did not see when it adopted the branch (or the migration's
        # snapshot missed) shows up: the item leaves `claimed` for `waiting`, unparked
        self.world([])
        self.run_ok()
        rec = self.rec("issue-402")
        self.assertEqual((rec["node"], rec["parked"]["reason"]), ("claimed", "adopted-branch"))
        self.world([self.pr(510, self.BRANCH)])
        lines = len(self.history())
        self.run_ok()
        rec = self.rec("issue-402")
        self.assertEqual((rec["node"], rec["visit"], rec["parked"], rec["pr"], rec["fork_expect"]),
                         ("waiting", 1, None, 510, "a" * 40))
        moved = [h for h in self.history()[lines:] if h.get("action") == "adopt:pr-lane"]
        self.assertEqual([(h.get("item"), h.get("pr")) for h in moved], [("issue-402", 510)])
        self.assertEqual(self.questions("issue-402"), [])
        lines = len(self.history())
        self.run_ok()
        self.assertEqual([h["action"] for h in self.history()[lines:]], ["mark:adopt"],
                         "the next run has nothing left to do")

    def test_a_claims_draft_pr_stays_in_the_issue_lane(self):
        # the claim's own draft (`claim` run without --pr): recorded, and the item is briefed
        # as claimed items are - the PR lane would skip the implementation
        self.world([])
        self.run_ok()
        self.put("issue-402", parked=None)
        self.world([self.pr(510, self.BRANCH, draft=True)])
        self.run_ok()
        rec = self.rec("issue-402")
        self.assertEqual((rec["node"], rec["pr"]), ("claimed", 510))

    def test_two_prs_for_an_adopted_branch_are_one_question(self):
        # QA-I-05: adopt cannot tell which PR is the item's - nothing moves, one question
        other = "fix/402-other"
        self.world([])
        self.run_ok()
        self.world([self.pr(510, self.BRANCH), self.pr(511, other, sha="b" * 40)],
                   extra={other: self.branch(other, head="b" * 40)})
        self.run_ok()
        rec = self.rec("issue-402")
        self.assertEqual((rec["node"], rec["visit"], rec["parked"]["reason"]),
                         ("claimed", 0, "adopted-branch"))
        (question,) = self.questions("issue-402")
        self.assertEqual((question["node"], question["status"]), ("adopt", "new"))
        self.assertIn("#511", question["reason"])
        self.run_ok()
        self.assertEqual(len(self.questions("issue-402")), 1, "one question, not one per run")

    def test_adopts_own_fork_read_is_a_read(self):
        # QA-I-40: publish records fork_read false when its read-back failed; adopt's own read
        # (a failed one is exit 6: nothing written) says true again, unless a newer one stands
        self.world([self.pr(343, self.BRANCH)])
        self.run_ok()
        self.assertTrue(self.rec("pr-343")["fork_read"])
        self.put("pr-343", fork_read=False, fork_head_at="2000-01-01T00:00:00Z")
        facts = json.loads(self.facts.read_text())
        self.write_json(self.facts, {**facts, "errors": ["git ls-remote --heads fork failed"]})
        self.assertEqual(self.adopt().returncode, 6)
        self.assertIs(self.rec("pr-343")["fork_read"], False, "a failed read changes nothing")
        self.write_json(self.facts, facts)
        self.run_ok()
        self.assertIs(self.rec("pr-343")["fork_read"], True)
        self.put("pr-343", fork_read=False, fork_head_at="2099-01-01T00:00:00Z")
        self.run_ok()
        self.assertIs(self.rec("pr-343")["fork_read"], False, "a newer observation stands")


class Issues(V2):
    def test_reads_is_the_items_node(self):
        self.run_ok()
        issues = self.state_json("issues")
        self.assertEqual((issues["334"]["work"], issues["334"]["reads"]), ("pr-340", "waiting"))
        self.assertEqual((issues["259"]["work"], issues["259"]["reads"]), ("issue-259", "claimed"))
        self.assertEqual((issues["380"]["work"], issues["380"]["reads"]), (None, "free"))
        rec = self.item("pr-340")
        rec["node"] = "gate"
        self.write_json(self.orch / "state" / "work" / "pr-340.json", rec)
        self.run_ok()
        self.assertEqual(self.state_json("issues")["334"]["reads"], "gate")

    def test_manifest_bytes_is_the_items_positive_delta(self):
        (self.orch / "state").mkdir()
        self.write_json(self.orch / "state" / "budget.json", {
            "schema": 2, "cap": 65536, "base_tip": {"packed": 62392},
            "items": {"pr-340": {"delta": 7}, "pr-341": {"delta": -12}}})
        self.run_ok()
        issues = self.state_json("issues")
        self.assertEqual(issues["334"]["manifest_bytes"], 7)
        self.assertEqual(issues["335"]["manifest_bytes"], 0, "a negative delta reserves nothing")
        self.assertEqual(issues["380"]["manifest_bytes"], 0)


class Unknown(V2):
    """publish-gate phase B: a null delta (the merge-base could not be measured) is unknown."""

    def test_a_null_delta_is_an_unknown_manifest_never_0(self):
        (self.orch / "state").mkdir()
        self.write_json(self.orch / "state" / "budget.json", {
            "schema": 2, "cap": 65536, "base_tip": {"packed": 62392},
            "items": {"pr-340": {"packed": 62399, "merge_base_packed": None, "delta": None},
                      "pr-341": {"packed": 66000, "merge_base_packed": 62392, "delta": 3608}}})
        self.run_ok()
        issues = self.state_json("issues")
        self.assertIsNone(issues["334"]["manifest_bytes"], "unknown, never 0")
        self.assertEqual(issues["335"]["manifest_bytes"], 3608, "an over-cap delta stays")
        self.assertEqual(issues["346"]["manifest_bytes"], 0, "an item the gate never measured")


class Locking(V2):
    """F34: adopt reads what it rewrites under the lock, after its slow git read."""

    def test_a_runner_write_during_the_git_read_is_kept(self):
        self.run_ok()
        sys.path.insert(0, str(ROOT / "bin"))
        import adopt
        import state as st
        facts = json.loads(REAL_GITFACTS.read_text(encoding="utf-8"))
        saved = os.environ.get("ORCH_DIR")
        os.environ["ORCH_DIR"] = str(self.orch)

        def gitfacts_while_the_runner_moves_the_item():
            rec = st.read("work/pr-340")
            rec.update(node="gate", visit=rec["visit"] + 1)
            st.write("work/pr-340", rec, "runner:advance")  # another writer, mid-adopt
            return facts
        try:
            with unittest.mock.patch.object(adopt, "run_gitfacts",
                                            gitfacts_while_the_runner_moves_the_item):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = adopt.main(["--snapshot", str(self.snapshot), "--deps", str(self.deps)])
        finally:
            if saved is None:
                os.environ.pop("ORCH_DIR", None)
            else:
                os.environ["ORCH_DIR"] = saved
        self.assertEqual(code, 0)
        rec = self.item("pr-340")
        self.assertEqual((rec["node"], rec["visit"]), ("gate", 1))
        self.assertEqual(self.state_json("issues")["334"]["reads"], "gate")


class Rules(Case):
    def issue(self, number: int, **extra) -> dict:
        return {"number": number, "title": f"issue {number}", "labels": [], **extra}

    def test_a_draft_pr_of_ours_is_taken_not_free(self):
        self.mini(
            [self.issue(400)],
            [{"number": 500, "title": "the claim", "author": "vdirienzo",
              "head": "fix/400-thing", "base": "develop", "draft": True, "sha": "a" * 40,
              "files": ["src/a.rs"], "closing_issues": [400],
              "pushed_at": "2026-12-01T11:00:00Z"}],
            {"fix/400-thing": self.branch("fix/400-thing", worktree="/worktrees/fix-400-thing")},
            [self.worktree("fix/400-thing", issue=400)])
        cls = self.classify()
        self.assertEqual(cls["issues"]["400"]["verdict"], "taken")
        self.assertEqual(cls["issues"]["400"]["claim"],
                         {"kind": "draft-pr", "pr": 500, "branch": "fix/400-thing"})
        self.assertEqual(cls["issues"]["400"]["holds"], "waiting")
        self.assertTrue(cls["prs"]["500"]["draft"])
        self.assertTrue(cls["prs"]["500"]["ours"])
        self.assertEqual(cls["prs"]["500"]["holds"], [400])

    def test_a_branch_behind_develop_is_stale_not_free(self):
        self.mini([self.issue(401)],
                  [],
                  {"fix/401-old": self.branch("fix/401-old", behind=7,
                                              files=["src/b.rs"],
                                              worktree="/worktrees/fix-401-old")},
                  [self.worktree("fix/401-old", issue=401)])
        cls = self.classify()
        self.assertEqual(cls["issues"]["401"]["verdict"], "taken")
        self.assertEqual(cls["worktrees"][0]["state"], "orphan")
        self.assertEqual(cls["worktrees"][0]["behind"], 7)

    def test_a_local_head_that_differs_from_the_fork_is_a_collision_and_not_a_failure(self):
        self.mini(
            [self.issue(402)],
            [{"number": 502, "title": "t", "author": "vdirienzo", "head": "fix/402-x",
              "base": "develop", "draft": False, "sha": "d" * 40, "files": ["src/c.rs"],
              "closing_issues": [402], "pushed_at": "2026-12-01T11:00:00Z"}],
            {"fix/402-x": self.branch("fix/402-x", head="a" * 40, pushed="d" * 40,
                                      worktree="/worktrees/fix-402-x")},
            [self.worktree("fix/402-x", head="a" * 40, issue=402)])
        res = self.adopt("--json")
        self.assertEqual(res.returncode, 0, res.stderr)  # a finding, not a failure
        cls = json.loads(res.stdout)
        self.assertEqual(cls["worktrees"][0]["state"], "collision")
        self.assertTrue(cls["prs"]["502"]["collision"])
        self.assertTrue(any("another writer" in w for w in cls["warnings"]))

    def test_a_ruling_beats_a_leftover_branch(self):
        self.write_json(self.deps, {**DEPS_2026_12_01,
                                    "needs_design": {"403": "needs another design"}})
        self.mini([self.issue(403)], [],
                  {"fix/403-merged": self.branch("fix/403-merged",
                                                 worktree="/worktrees/fix/403-merged")},
                  [self.worktree("fix/403-merged", issue=403)])
        self.assertEqual(self.classify()["issues"]["403"]["verdict"], "needs-design")

    def test_blocked_until_the_blocker_closes(self):
        self.write_json(self.deps, {**DEPS_2026_12_01, "blocked_by": {"410": [411]}})
        self.mini([self.issue(410), self.issue(411)], [], {}, [])
        cls = self.classify()
        self.assertEqual(cls["issues"]["410"]["verdict"], "blocked")
        self.assertEqual(cls["issues"]["410"]["blocked_by"], [411])

        self.mini([self.issue(410, labels=["accepted"])], [], {}, [])  # 411 is gone: closed
        cls = self.classify()
        self.assertEqual(cls["issues"]["410"]["verdict"], "free")
        self.assertEqual(cls["issues"]["410"]["blocked_by"], [])

    def test_an_issue_no_one_holds_is_free(self):
        self.mini([self.issue(420, labels=["accepted"])], [], {}, [])
        self.assertEqual(self.classify()["issues"]["420"]["verdict"], "free")

    def test_an_unaccepted_issue_is_needs_triage_not_free(self):
        # upstream (#353/#389): only an issue labelled `accepted` may start - the maintainer
        # decides first; #385/#386 carry enhancement, needs-triage and no accepted label
        self.mini([self.issue(421, labels=["enhancement", "needs-triage"])], [], {}, [])
        cls = self.classify()
        self.assertEqual(cls["issues"]["421"]["verdict"], "needs-triage")
        self.assertEqual(cls["issues"]["421"]["claim"]["kind"], "none")

    def test_a_deps_ruling_is_above_the_accepted_gate(self):
        self.write_json(self.deps, {**DEPS_2026_12_01,
                                    "needs_design": {"422": "no spec yet"}})
        self.mini([self.issue(422, labels=["enhancement"])], [], {}, [])
        self.assertEqual(self.classify()["issues"]["422"]["verdict"], "needs-design")

    def test_an_unaccepted_issue_a_branch_holds_is_still_taken(self):
        self.mini([self.issue(423, labels=["enhancement"])], [],
                  {"fix/423-work": self.branch("fix/423-work",
                                               worktree="/worktrees/fix/423-work")},
                  [self.worktree("fix/423-work", issue=423)])
        self.assertEqual(self.classify()["issues"]["423"]["verdict"], "taken")

    def test_two_branches_on_one_file_are_contested(self):
        self.mini([self.issue(430), self.issue(431)], [],
                  {"fix/430-a": self.branch("fix/430-a", head="1" * 40, files=["src/shared.rs"],
                                            worktree="/worktrees/fix-430-a"),
                   "fix/431-b": self.branch("fix/431-b", head="2" * 40, files=["src/shared.rs"],
                                            worktree="/worktrees/fix-431-b")},
                  [self.worktree("fix/430-a", head="1" * 40, issue=430),
                   self.worktree("fix/431-b", head="2" * 40, issue=431)])
        contested = self.classify()["contested"]
        self.assertEqual(contested["src/shared.rs"]["branches"], ["fix/430-a", "fix/431-b"])

    def test_findings_come_from_the_queue_when_it_exists(self):
        self.mini([self.issue(440)],
                  [{"number": 540, "title": "t", "author": "vdirienzo", "head": "fix/440-x",
                    "base": "develop", "draft": False, "sha": "e" * 40, "files": [],
                    "closing_issues": [440], "pushed_at": "2026-12-01T11:00:00Z"}],
                  {}, [])
        (self.orch / "state").mkdir()
        self.write_json(self.orch / "state" / "queue.json", [
            {"id": "cr-540-1", "kind": "coderabbit", "pr": 540, "status": "new"},
            {"id": "cr-540-2", "kind": "coderabbit", "pr": 540, "status": "done"},
            {"id": "mt-540-3", "kind": "maintainer", "pr": 540, "status": "taken"},
        ])
        self.assertEqual(self.classify()["prs"]["540"]["open_findings"], 2)


class Inputs(Case):
    def test_a_missing_snapshot_exits_6(self):
        res = run(["--dry-run"], self.orch)
        self.assertEqual(res.returncode, 6)
        self.assertIn("could not check", res.stderr)
        self.assertFalse((self.orch / "state").exists())

    def test_a_failed_git_read_exits_6(self):
        self.write_json(self.snapshot, {"issues": [], "prs": []})
        self.write_json(self.facts, {"errors": ["git ls-remote --heads fork failed"],
                                     "worktrees": [], "branches": [], "fork": {"branches": {}}})
        res = self.adopt()
        self.assertEqual(res.returncode, 6)
        self.assertIn("git ls-remote", res.stderr)

    def test_a_broken_deps_file_exits_1(self):
        self.write_json(self.snapshot, {"issues": [], "prs": []})
        self.write_json(self.facts, {"errors": [], "worktrees": [], "branches": {},
                                     "fork": {"branches": {}}})
        self.write_json(self.deps, {"blocked_by": {"297": "not a list"}})
        res = self.adopt()
        self.assertEqual(res.returncode, 1)
        self.assertIn("blocked_by", res.stderr)

    def test_deps_json_is_read_under_orch_dir(self):
        # Minor 26: the file the watermark hashes (ORCH_DIR/deps.json), not bin/../deps.json
        snap, facts = REAL_SNAPSHOT, REAL_GITFACTS
        res = run(["--dry-run", "--snapshot", str(snap), "--gitfacts", str(facts)], self.orch)
        self.assertEqual(res.returncode, 1, "no ORCH_DIR/deps.json: the repo's copy is not used")
        self.assertIn(str(self.orch / "deps.json"), res.stderr)
        self.write_json(self.orch / "deps.json", {**DEPS_2026_12_01,
                                                  "not_work": {"380": "decided here"}})
        res = run(["--dry-run", "--json", "--snapshot", str(snap), "--gitfacts", str(facts)],
                  self.orch)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["issues"]["380"]["verdict"], "not-work")

    def test_a_gitfacts_timeout_is_6(self):
        # OB-9: a git read that does not answer is could-not-check, never an attempt (exit 1)
        sys.path.insert(0, str(ROOT / "bin"))
        import adopt
        (self.orch / "state").mkdir()
        self.write_json(self.orch / "state" / "snapshot.json",
                        {"schema": 1, "fetched_at": "2026-12-01T18:00:00Z", "issues": [],
                         "prs": []})
        self.write_json(self.orch / "deps.json", {})
        os.environ["ORCH_DIR"] = str(self.orch)
        try:
            for raised in (subprocess.TimeoutExpired(["gitfacts.py"], 600),
                           OSError("no python3")):
                with unittest.mock.patch.object(adopt.subprocess, "run", side_effect=raised), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(adopt.main([]), 6, raised)
                self.assertIn("could not check", err.getvalue())
        finally:
            os.environ.pop("ORCH_DIR", None)

    def test_bad_usage_exits_2(self):
        self.assertEqual(run(["--nope"], self.orch).returncode, 2)

    def test_the_shipped_deps_json_is_the_documented_shape(self):
        deps = json.loads((ROOT / "deps.json").read_text(encoding="utf-8"))
        self.assertEqual(set(deps), {"blocked_by", "not_work", "needs_design", "maintainer"})
        self.assertEqual(deps["blocked_by"], {"297": [299], "300": [297]})
        self.assertIn("301", deps["not_work"])
        self.assertEqual(sorted(deps["needs_design"]), ["261", "380"])
        self.assertIn("125", deps["maintainer"])


class GitFacts(unittest.TestCase):
    """gitfacts.py against a throwaway repo with a local bare 'fork': no network, no real repo."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.fork = self.tmp / "fork.git"
        subprocess.run(["git", "init", "-q", "-b", "develop", str(self.repo)], check=True,
                       env=git_env())
        subprocess.run(["git", "init", "--bare", "-q", str(self.fork)], check=True, env=git_env())
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.rs").write_text("one\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        subprocess.run(["git", "remote", "add", "fork", str(self.fork)], cwd=self.repo,
                       check=True, env=git_env())
        (self.repo / "src" / "b.rs").write_text("two\n")
        git(self.repo, "checkout", "-qb", "fix/7-thing")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "the fix")
        subprocess.run(["git", "push", "-q", "fork", "fix/7-thing"], cwd=self.repo, check=True,
                       env=git_env())
        git(self.repo, "checkout", "-q", "develop")
        git(self.repo, "worktree", "add", "-q", "-b", "fix/8-other",
            str(self.repo / ".worktrees" / "fix-8-other"))
        (self.repo / ".worktrees" / "fix-8-other" / "scratch.txt").write_text("wip\n")

    def gitfacts(self, *args: str) -> dict:
        res = subprocess.run([sys.executable, str(GITFACTS), "--repo", str(self.repo), *args],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_worktrees_branches_and_dirt(self):
        facts = self.gitfacts("--base-ref", "develop")
        self.assertEqual(facts["errors"], [])
        paths = {Path(w["path"]).name: w for w in facts["worktrees"]}
        self.assertEqual(set(paths), {"fix-8-other"})  # the checkout is not under WT_DIR
        self.assertEqual(paths["fix-8-other"]["branch"], "fix/8-other")
        self.assertTrue(paths["fix-8-other"]["dirty"])
        self.assertEqual(paths["fix-8-other"]["dirty_files"], 1)
        self.assertEqual(paths["fix-8-other"]["issue"], 8)

    def test_a_pushed_branch_has_its_head_its_files_and_its_distance(self):
        facts = self.gitfacts("--base-ref", "develop")
        branch = facts["branches"]["fix/7-thing"]
        self.assertTrue(branch["local"])
        self.assertIsNone(branch["worktree"])
        self.assertTrue(branch["fetched"])
        self.assertEqual(branch["pushed"], branch["head"])
        self.assertEqual(branch["behind"], 0)
        self.assertEqual(branch["ahead"], 1)
        self.assertFalse(branch["stale"])
        self.assertEqual(branch["files"], ["src/b.rs"])

    def test_a_branch_behind_the_base_is_stale(self):
        (self.repo / "src" / "c.rs").write_text("three\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "develop moves")
        facts = self.gitfacts("--base-ref", "develop")
        branch = facts["branches"]["fix/7-thing"]
        self.assertEqual(branch["behind"], 1)
        self.assertTrue(branch["stale"])
        self.assertFalse(branch["contains_base"])

    def test_no_repo_exits_6(self):
        res = subprocess.run([sys.executable, str(GITFACTS), "--repo", str(self.tmp / "nope")],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 6)
        self.assertIn("not a directory", res.stderr)


class Gitfacts(unittest.TestCase):
    """F38, N10: the base is the UPSTREAM remote's branch, fetched on demand, its age visible.

    A bare `upstream.git` plays GitHub's upstream; the checkout is a clone of it (remote `origin`)
    whose develop moves on after the clone, plus a bare `fork.git`. Every remote is a local path:
    no network."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.upstream = self.tmp / "upstream.git"
        self.fork = self.tmp / "fork.git"
        self.repo = self.tmp / "repo"
        seed = self.tmp / "seed"
        subprocess.run(["git", "init", "-q", "-b", "develop", str(seed)], check=True, env=git_env())
        (seed / "a.txt").write_text("one\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "base")
        subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(self.upstream)], check=True,
                       env=git_env())
        subprocess.run(["git", "init", "--bare", "-q", str(self.fork)], check=True, env=git_env())
        subprocess.run(["git", "clone", "-q", str(self.upstream), str(self.repo)], check=True,
                       env=git_env())
        git(self.repo, "remote", "add", "fork", str(self.fork))
        self.old_tip = git(self.repo, "rev-parse", "origin/develop")
        # the upstream moves on after the clone: the local origin/develop is now behind it
        (seed / "b.txt").write_text("two\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "upstream moves")
        git(seed, "push", "-q", str(self.upstream), "develop")
        self.new_tip = git(seed, "rev-parse", "HEAD")
        git(self.repo, "worktree", "add", "-q", "-b", "fix/9-wt",
            str(self.repo / ".worktrees" / "fix-9-wt"))

    def gitfacts(self, *args: str, expect: int = 0, **env) -> tuple[dict, str]:
        # ORCH_DIR is always a temp dir here: the fetch lock lives under it (never the real locks/)
        env.setdefault("ORCH_DIR", str(self.tmp / "orch-default"))
        res = subprocess.run([sys.executable, str(GITFACTS), "--repo", str(self.repo), *args],
                             capture_output=True, text=True, timeout=120,
                             env=dict({k: v for k, v in os.environ.items()
                                       if k not in ("UPSTREAM_REMOTE", "BASE_BRANCH", "WT_DIR")},
                                      **env))
        self.assertEqual(res.returncode, expect, res.stderr)
        return json.loads(res.stdout), res.stderr

    def test_fetch_records_fetched_at(self):
        before, _ = self.gitfacts()
        self.assertEqual(before["base"]["sha"], self.old_tip)  # only as fresh as the last fetch
        self.assertFalse(before["base"]["fetched"])
        facts, _ = self.gitfacts("--fetch")
        self.assertEqual(facts["base"]["ref"], "origin/develop")
        self.assertTrue(facts["base"]["fetched"])
        self.assertEqual(facts["base"]["sha"], self.new_tip)
        self.assertRegex(facts["base"]["fetched_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertRegex(facts["read_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(facts["errors"], [])

    def test_a_failed_fetch_is_6(self):
        git(self.repo, "remote", "add", "gone", str(self.tmp / "missing.git"))
        facts, err = self.gitfacts("--fetch", expect=6, UPSTREAM_REMOTE="gone")
        self.assertFalse(facts["base"]["fetched"])
        self.assertTrue(any("fetch" in e for e in facts["errors"]), facts["errors"])
        self.assertIn("fetch", err)

    def test_the_base_ref_follows_upstream_remote(self):
        git(self.repo, "remote", "add", "upstream", str(self.upstream))
        git(self.repo, "fetch", "-q", "upstream")
        facts, _ = self.gitfacts(UPSTREAM_REMOTE="upstream")
        self.assertEqual(facts["base"]["ref"], "upstream/develop")
        self.assertEqual(facts["base"]["sha"], self.new_tip)
        self.assertEqual(facts["errors"], [])

    def test_the_fetch_holds_the_fetch_lock(self):
        # Minor 22: adopt/gitfacts, gate and publish share one ref store: one fetch at a time
        import fcntl
        orch = self.tmp / "orch"
        (orch / "locks").mkdir(parents=True)
        with open(orch / "locks" / "git-fetch.lock", "a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            facts, err = self.gitfacts("--fetch", expect=6, ORCH_DIR=str(orch),
                                       FETCH_TIMEOUT_S="1")
            self.assertTrue(any("git-fetch.lock" in e for e in facts["errors"]), facts["errors"])
            self.assertFalse(facts["base"]["fetched"])
        facts, _ = self.gitfacts("--fetch", ORCH_DIR=str(orch))
        self.assertTrue(facts["base"]["fetched"])

    def test_a_git_call_that_times_out_is_6(self):
        # OB-9: a hung `git ls-remote` (any git call, not only the fetch) is an error, exit 6
        sys.path.insert(0, str(ROOT / "bin"))
        import gitfacts
        real = gitfacts.git

        def hung(repo, *args, timeout=120):
            if args[:1] == ("ls-remote",):
                raise subprocess.TimeoutExpired(["git", *args], timeout)
            return real(repo, *args, timeout=timeout)
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.object(gitfacts, "git", hung), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gitfacts.main(["--repo", str(self.repo), "--compact"])
        self.assertEqual(code, 6)
        self.assertTrue(any("ls-remote" in e for e in json.loads(out.getvalue())["errors"]))

    def test_adopt_runs_the_real_gitfacts_outside_the_lock(self):
        # OB-13: adopt's own path - gitfacts.py --compact --fetch as a child, before the
        # transaction (M15) - against synthetic remotes; a child's 6 propagates
        orch = self.tmp / "orch-real"
        (orch / "state").mkdir(parents=True)
        (orch / "state" / "snapshot.json").write_text(json.dumps(
            {"schema": 1, "fetched_at": "2026-12-01T18:00:00Z", "issues": [], "prs": []}))
        (orch / "deps.json").write_text("{}")
        env = dict(os.environ, ORCH_DIR=str(orch), WOODWORK_REPO=str(self.repo),
                   WT_DIR=str(self.repo / ".worktrees"), UPSTREAM_REMOTE="origin",
                   FORK_REMOTE="fork", BASE_BRANCH="develop", ORCH_LOCK_GUARD="1")
        res = subprocess.run([sys.executable, str(ADOPT)], capture_output=True, text=True,
                             env=env, timeout=300)
        self.assertEqual(res.returncode, 0, res.stderr)
        mark = json.loads((orch / "state" / "marks.json").read_text())["adopt"]
        self.assertTrue(mark["snapshot"].startswith("fetched:2026-12-01T18:00:00Z+"), mark)
        broken = subprocess.run([sys.executable, str(ADOPT)], capture_output=True, text=True,
                                env=dict(env, UPSTREAM_REMOTE="nowhere"), timeout=300)
        self.assertEqual(broken.returncode, 6, "the fetch failed: the child's 6 propagates")

    def test_a_detached_worktree_has_no_branch(self):
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "worktree", "add", "-q", "--detach",
            str(self.repo / ".worktrees" / "detached"), head)
        facts, _ = self.gitfacts()
        detached = next(w for w in facts["worktrees"] if w["path"].endswith("detached"))
        self.assertIsNone(detached["branch"])
        self.assertTrue(detached["detached"])
        self.assertFalse(detached["dirty"])

    def test_a_worktree_carries_its_tree(self):
        facts, _ = self.gitfacts()
        (wt,) = facts["worktrees"]
        self.assertEqual(wt["branch"], "fix/9-wt")
        self.assertEqual(wt["tree"], git(Path(wt["path"]), "rev-parse", "HEAD^{tree}"))


if __name__ == "__main__":
    unittest.main()
