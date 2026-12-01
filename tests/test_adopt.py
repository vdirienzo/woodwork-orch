#!/usr/bin/env python3
"""Tests for bin/adopt.py and bin/gitfacts.py - offline: fixtures, no network, no real repo.

Run: python3 -m unittest discover -s tests -p 'test_adopt.py'
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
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

    def test_the_second_run_changes_nothing_on_disk(self):
        first = self.adopt()
        self.assertEqual(first.returncode, 0, first.stderr)
        state = (self.orch / "state.json").read_bytes()
        history = (self.orch / "history.jsonl").read_bytes()
        slots = sorted(p.name for p in (self.orch / "state" / "slots").glob("*.json"))
        # 11 of the 12 worktrees: fix/359 had its pull request merged (#360), so its branch is
        # merged work, not work in flight (2026-12-01, measured).
        self.assertEqual(len(slots), 11)
        self.assertIn("wrote", first.stdout)

        second = self.adopt()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((self.orch / "state.json").read_bytes(), state)
        self.assertEqual((self.orch / "history.jsonl").read_bytes(), history)
        self.assertEqual(sorted(p.name for p in (self.orch / "state" / "slots").glob("*.json")),
                         slots)
        self.assertIn("already up to date", second.stdout)

    def test_a_slot_an_agent_holds_is_not_reset(self):
        self.assertEqual(self.adopt().returncode, 0)
        slot = json.loads((self.orch / "state" / "slots" / "1.json").read_text())
        slot.update(state="reviewing", node="review", turns=4)
        self.write_json(self.orch / "state" / "slots" / "1.json", slot)
        self.assertEqual(self.adopt().returncode, 0)
        after = json.loads((self.orch / "state" / "slots" / "1.json").read_text())
        self.assertEqual(after["state"], "reviewing")
        self.assertEqual(after["node"], "review")
        self.assertEqual(after["turns"], 4)
        self.assertEqual(after["branch"], slot["branch"])

    def test_a_slot_for_a_branch_that_is_gone_is_reported_not_pruned(self):
        self.assertEqual(self.adopt().returncode, 0)
        gone = {"n": 13, "state": "waiting", "issue": 999, "branch": "fix/999-gone",
                "worktree": "/worktrees/fix-999-gone", "target_dir": "/targets/slot-13",
                "pid": None, "node": None, "turns": 0, "started_at": None, "heartbeat": None,
                "sha_pushed": None}
        self.write_json(self.orch / "state" / "slots" / "13.json", gone)
        cls = json.loads(self.adopt("--json").stdout)
        self.assertTrue(any("slot-13" in w for w in cls["warnings"]), cls["warnings"])
        self.assertEqual(json.loads((self.orch / "state" / "slots" / "13.json").read_text()), gone)
        first = json.loads((self.orch / "state" / "slots" / "1.json").read_text())
        self.assertEqual(first["branch"], "fix/259-runner-pitch")
        self.assertEqual(first["state"], "waiting")  # an orphan is not an agent of ours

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

        self.mini([self.issue(410)], [], {}, [])  # 411 is gone: closed
        cls = self.classify()
        self.assertEqual(cls["issues"]["410"]["verdict"], "free")
        self.assertEqual(cls["issues"]["410"]["blocked_by"], [])

    def test_an_issue_no_one_holds_is_free(self):
        self.mini([self.issue(420)], [], {}, [])
        self.assertEqual(self.classify()["issues"]["420"]["verdict"], "free")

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


if __name__ == "__main__":
    unittest.main()
