#!/usr/bin/env python3
"""tests for bin/snapshot.py - offline: the fixtures are captured `gh api` replies.

No test touches the network and no test touches `state/` of this machine: every run of the script
gets its own ORCH_DIR under the test's temporary directory (docs/contracts.md §1, §2).

The fixtures under tests/fixtures/snapshot_raw are what `gh api` printed on 2026-12-01 against
TomasDJo/solidcraft-woodwork: 18 open issues over two pages (per_page=20), 16 open pull requests,
and for each of them the changed files, the head commit, its check-runs and the three comment
sources. A copy can be edited in a temporary directory when a test needs a case the repo does not
have (a truncated listing, a 200 001-char body, a missing file).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
BIN = REPO / "bin" / "snapshot.py"
RAW = HERE / "fixtures" / "snapshot_raw"

sys.path.insert(0, str(REPO / "bin"))
import snapshot  # noqa: E402  - the pure functions only; importing it calls nothing

ENV_ORCH = "ORCH_DIR"


def raw_json(rel: str):
    return json.loads((RAW / rel).read_text(encoding="utf-8"))


def run(args, orch_dir, extra_env=None):
    """Run bin/snapshot.py in its own ORCH_DIR. Returns the CompletedProcess."""
    env = dict(os.environ)
    env.pop("SNAPSHOT_MAX_AGE_MIN", None)
    env[ENV_ORCH] = str(orch_dir)
    env.update(extra_env or {})
    return subprocess.run([sys.executable, str(BIN), *args],
                          capture_output=True, text=True, env=env)


def summary_of(proc) -> dict:
    """stdout is one JSON object; stderr carries the human lines."""
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:  # pragma: no cover - a broken script
        raise AssertionError(f"stdout is not one JSON object: {proc.stdout!r} "
                             f"(stderr: {proc.stderr!r})") from exc


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="snapshot-test-"))
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    # -- helpers
    @property
    def state_file(self) -> Path:
        return self.orch / "state" / "snapshot.json"

    def snapshot(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def fixtures(self) -> Path:
        """A private copy of the captured replies, safe to edit."""
        dst = self.tmp / "fixtures"
        shutil.copytree(RAW, dst)
        return dst

    def read(self, fixtures_dir: Path, rel: str):
        return json.loads((fixtures_dir / rel).read_text(encoding="utf-8"))

    def write(self, fixtures_dir: Path, rel: str, value) -> None:
        (fixtures_dir / rel).write_text(json.dumps(value), encoding="utf-8")

    def build(self, *args, expect=0):
        proc = run(["--from-fixtures", str(RAW), *args], self.orch)
        self.assertEqual(proc.returncode, expect, proc.stderr)
        return proc


class TestTheArtifact(Case):
    """The shape of contracts §6, and the numbers of the capture it was built from."""

    def test_a_capture_builds_the_whole_snapshot(self):
        proc = self.build()
        snap = self.snapshot()

        self.assertEqual(snap["schema"], 1)
        self.assertRegex(snap["fetched_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(set(snap), {"schema", "fetched_at", "counts", "issues", "prs",
                                     "issue_comments", "pr_comments", "pr_reviews", "checks"})
        # the counts are the API's own, and they agree with what was collected
        self.assertEqual(self.read(RAW, "counts/issues.json")["total_count"],
                         snap["counts"]["issues_open"])
        self.assertEqual(self.read(RAW, "counts/prs.json")["total_count"],
                         snap["counts"]["prs_open"])
        self.assertEqual(snap["counts"]["issues_open"], len(snap["issues"]))
        self.assertEqual(snap["counts"]["prs_open"], len(snap["prs"]))
        self.assertNotIn("truncated", snap["counts"])
        self.assertEqual(summary_of(proc)["ok"], True)

        # state/ is written through bin/state.py, which merges it into state.json (§5)
        merged = json.loads((self.orch / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(merged["snapshot_at"], snap["fetched_at"])

    def test_the_issue_list_is_pages_joined(self):
        """/issues returns issues AND pull requests; the snapshot keeps only the issues."""
        self.build()
        page1 = self.read(RAW, "issues/pages/001.json")
        page2 = self.read(RAW, "issues/pages/002.json")
        issues_page1 = [i for i in page1 if "pull_request" not in i]
        issues_page2 = [i for i in page2 if "pull_request" not in i]
        self.assertGreater(len(page2), 0, "the capture must really have two pages")
        self.assertGreater(len(issues_page2), 0, "page 2 must carry an issue")

        snap = self.snapshot()
        numbers = [i["number"] for i in snap["issues"]]
        self.assertEqual(len(numbers), len(issues_page1) + len(issues_page2))
        for it in issues_page1 + issues_page2:
            self.assertIn(it["number"], numbers)
        # a page 2 issue proves the second page was joined, not just the first one read
        self.assertIn(issues_page2[0]["number"], numbers)

    def test_a_pull_request_carries_its_files_sha_and_closing_issues(self):
        self.build()
        snap = self.snapshot()
        prs = {p["number"]: p for p in snap["prs"]}
        pr = prs[377]
        files = [f["filename"] for f in self.read(RAW, "pulls/377/files.json")]
        commit = self.read(RAW, f"commits/{pr['sha']}.json")

        self.assertEqual(pr["files"], files)
        self.assertEqual(pr["pushed_at"], commit["commit"]["committer"]["date"])
        self.assertEqual(pr["head"], "fix/306-304-rails")
        self.assertEqual(pr["base"], "develop")
        self.assertEqual(pr["author"], "vdirienzo")
        self.assertEqual(pr["closing_issues"], [306, 304])
        self.assertIsInstance(pr["mergeable"], bool)   # the list reply never carries it
        self.assertIsInstance(pr["draft"], bool)

    def test_the_three_comment_sources_are_all_collected(self):
        self.build()
        snap = self.snapshot()
        n = "379"
        issue_comments = self.read(RAW, f"issues/{n}/comments.json")
        inline = self.read(RAW, f"pulls/{n}/comments.json")
        reviews = self.read(RAW, f"pulls/{n}/reviews.json")
        self.assertTrue(issue_comments and inline and reviews, "the capture must have all three")

        self.assertEqual(len(snap["issue_comments"][n]), len(issue_comments))
        self.assertEqual(len(snap["pr_comments"][n]), len(inline))
        self.assertEqual(len(snap["pr_reviews"][n]), len(reviews))
        # an inline finding keeps where it points, and where it pointed when it went outdated
        self.assertEqual(snap["pr_comments"][n][0]["path"], inline[0]["path"])
        self.assertEqual(snap["pr_comments"][n][0]["line"], inline[0]["line"])
        self.assertEqual(snap["pr_comments"][n][0]["original_line"], inline[0]["original_line"])
        # a review keeps its state and its timestamp, even with an empty body
        self.assertEqual(snap["pr_reviews"][n][0]["state"], reviews[0]["state"])
        self.assertEqual(snap["pr_reviews"][n][0]["submitted_at"], reviews[0]["submitted_at"])
        empties = [r for v in snap["pr_reviews"].values() for r in v if r["body"] == ""]
        self.assertTrue(empties, "an empty review body is a fact (the timestamp) and is kept")
        for r in empties:
            self.assertIsNotNone(r["submitted_at"])

    def test_an_outdated_inline_finding_keeps_where_it_pointed(self):
        self.build()
        snap = self.snapshot()
        outdated = [c for v in snap["pr_comments"].values() for c in v
                    if c["line"] is None and c["original_line"] is not None]
        self.assertTrue(outdated, "the capture has outdated findings; they must not vanish")
        for c in outdated:
            self.assertIsNotNone(c["path"])
            self.assertIsNotNone(c["original_line"])

    def test_checks_are_per_pull_request(self):
        self.build()
        snap = self.snapshot()
        for pr in snap["prs"]:
            chk = snap["checks"][str(pr["number"])]
            self.assertEqual(set(chk), {"status", "conclusion"})
        # a PR of this repo really has a red in its checks: the snapshot must not hide it
        reds = [n for n, chk in snap["checks"].items() if chk["conclusion"] == "failure"]
        self.assertTrue(reds, "the capture has failing runs; a snapshot that hides them lies")

    def test_body_sha256_matches_the_raw_body(self):
        """The sha is of the raw text: that is what makes a change detectable."""
        self.build()
        snap = self.snapshot()
        issues = {i["number"]: i for i in snap["issues"]}
        raw_issue = None
        for page in ("001", "002"):
            for it in self.read(RAW, f"issues/pages/{page}.json"):
                if it["number"] == 259:
                    raw_issue = it
        self.assertIsNotNone(raw_issue)

        raw_body = raw_issue["body"]
        self.assertEqual(issues[259]["body"], raw_body)
        self.assertEqual(issues[259]["body_sha256"],
                         hashlib.sha256(raw_body.encode("utf-8")).hexdigest())
        self.assertNotIn("body_truncated", issues[259])

    def test_the_schema_carries_nothing_it_does_not_say(self):
        self.build()
        snap = self.snapshot()
        issue_keys = {"number", "title", "labels", "body", "body_sha256", "comments",
                      "updated_at", "created_at", "body_truncated"}
        pr_keys = {"number", "title", "author", "head", "head_repo", "base", "draft", "sha",
                   "pushed_at", "created_at", "updated_at", "mergeable", "files",
                   "closing_issues", "body", "body_sha256", "body_truncated"}
        comment_keys = {"id", "author", "created_at", "body", "body_sha256", "url",
                        "body_truncated"}
        inline_keys = comment_keys | {"path", "line", "original_line", "in_reply_to_id"}
        review_keys = {"id", "author", "submitted_at", "state", "body", "body_sha256", "url",
                       "body_truncated"}
        for entry in snap["issues"]:
            self.assertLessEqual(set(entry), issue_keys)
            self.assertEqual(set(entry) - {"body_truncated"}, issue_keys - {"body_truncated"})
        for entry in snap["prs"]:
            self.assertLessEqual(set(entry), pr_keys)
        for entries in snap["issue_comments"].values():
            for entry in entries:
                self.assertLessEqual(set(entry), comment_keys)
        for entries in snap["pr_comments"].values():
            for entry in entries:
                self.assertLessEqual(set(entry), inline_keys)
        for entries in snap["pr_reviews"].values():
            for entry in entries:
                self.assertLessEqual(set(entry), review_keys)


class Comments(Case):
    """F45 / contract C20: an inline comment names the thread it answers (docs/loop-v2.md §1.3)."""

    def test_in_reply_to_id_is_kept(self):
        self.build()
        snap = self.snapshot()
        raw = {c["id"]: c for c in self.read(RAW, "pulls/368/comments.json")}
        kept = {c["id"]: c for c in snap["pr_comments"]["368"]}
        # our reply to CodeRabbit's finding 4756056532 on PR #368, as GitHub's REST reply says
        self.assertEqual(raw[4757953085]["in_reply_to_id"], 4756056532)
        self.assertEqual(kept[4757953085]["in_reply_to_id"], 4756056532)
        # a thread's first comment carries the field too, as null: "no thread above it" is a fact
        self.assertIn("in_reply_to_id", kept[4756056532])
        self.assertIsNone(kept[4756056532]["in_reply_to_id"])
        for comments in snap["pr_comments"].values():
            for entry in comments:
                self.assertIn("in_reply_to_id", entry)


class TestClosesParsing(unittest.TestCase):
    """pr-checks.yml's grammar, and the two shapes that are not a reference."""

    def test_the_four_keywords(self):
        self.assertEqual(snapshot.closing_issues("Closes #306"), [306])
        self.assertEqual(snapshot.closing_issues("Part of #261"), [261])
        self.assertEqual(snapshot.closing_issues("Fixes #12"), [12])
        self.assertEqual(snapshot.closing_issues("refs #3"), [3])

    def test_a_body_can_carry_more_than_one(self):
        body = "Closes #306, part of #261.\n\nAlso fixes #12 and Refs #7."
        self.assertEqual(snapshot.closing_issues(body), [306, 261, 12, 7])

    def test_the_number_is_required(self):
        self.assertEqual(snapshot.closing_issues("Closes #"), [])
        self.assertEqual(snapshot.closing_issues("Closes #N"), [])
        self.assertEqual(snapshot.closing_issues("fixes #abc"), [])
        self.assertEqual(snapshot.closing_issues(""), [])
        self.assertEqual(snapshot.closing_issues(None), [])

    def test_case_and_spacing(self):
        self.assertEqual(snapshot.closing_issues("PART OF #7"), [7])
        self.assertEqual(snapshot.closing_issues("Part   of\t#8"), [8])
        self.assertEqual(snapshot.closing_issues("Closes#9"), [])

    def test_the_same_number_twice_appears_once(self):
        self.assertEqual(snapshot.closing_issues("Closes #5 and fixes #5"), [5])

    def test_the_real_bodies(self):
        bodies = {pr["number"]: pr.get("body") or ""
                  for page in ("001",)
                  for pr in raw_json(f"pulls/pages/{page}.json")}
        self.assertEqual(snapshot.closing_issues(bodies[377]), [306, 304])
        self.assertEqual(snapshot.closing_issues(bodies[379]), [363])
        self.assertEqual(snapshot.closing_issues(bodies[381]), [])   # "No issue: ..."


class TestChecks(unittest.TestCase):
    """One status/conclusion per PR; `action_required` is a fact, not a green."""

    def run_(self, *conclusions_or_runs):
        runs = [c if isinstance(c, dict) else {"status": "completed", "conclusion": c}
                for c in conclusions_or_runs]
        return snapshot.combine_checks(runs)

    def test_no_check_runs_is_not_a_green(self):
        self.assertEqual(snapshot.combine_checks([]), {"status": "none", "conclusion": "none"})

    def test_a_failure_wins_over_a_success(self):
        self.assertEqual(self.run_("success", "failure")["conclusion"], "failure")
        self.assertEqual(self.run_("failure", "skipped")["conclusion"], "failure")

    def test_action_required_is_kept(self):
        """A fork's run waiting for an approval: the contract's own example."""
        self.assertEqual(self.run_("action_required", "success"),
                         {"status": "completed", "conclusion": "action_required"})

    def test_skipped_and_neutral_are_not_failures(self):
        self.assertEqual(self.run_("success", "skipped")["conclusion"], "success")
        self.assertEqual(self.run_("neutral", "success")["conclusion"], "success")
        self.assertEqual(self.run_("skipped")["conclusion"], "skipped")

    def test_a_run_that_has_not_finished_is_not_a_verdict(self):
        self.assertEqual(self.run_({"status": "in_progress", "conclusion": None},
                                   {"status": "completed", "conclusion": "success"}),
                         {"status": "in_progress", "conclusion": "success"})
        self.assertEqual(self.run_({"status": "queued", "conclusion": None})["status"], "queued")


class TestTruncation(Case):
    """A short list is blind, not empty: exit 6, and the previous snapshot stays."""

    def test_a_missing_page_makes_the_list_short(self):
        fx = self.fixtures()
        page2 = fx / "issues/pages/002.json"
        issues_page1 = [i for i in self.read(fx, "issues/pages/001.json")
                        if "pull_request" not in i]
        page2.unlink()

        proc = run(["--from-fixtures", str(fx)], self.orch)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        out = summary_of(proc)
        self.assertFalse(out["ok"])
        self.assertTrue(out["counts"]["truncated"])
        self.assertEqual(out["counts"]["issues_open"], len(issues_page1))
        self.assertEqual(out["short"]["issues"],
                         {"collected": len(issues_page1),
                          "api": self.read(RAW, "counts/issues.json")["total_count"]})
        self.assertIn("blind, not empty", proc.stderr)
        self.assertFalse(self.state_file.exists(), "a blind list must not be written")

    def test_a_short_list_leaves_the_previous_snapshot_alone(self):
        self.build()
        before = self.state_file.read_bytes()
        fx = self.fixtures()
        (fx / "issues/pages/002.json").unlink()

        proc = run(["--from-fixtures", str(fx), "--refresh"], self.orch)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertEqual(self.state_file.read_bytes(), before)

    def test_a_short_pull_list_is_caught_too(self):
        fx = self.fixtures()
        pulls = self.read(fx, "pulls/pages/001.json")
        self.write(fx, "pulls/pages/001.json", pulls[:-1])   # one PR short of the count

        proc = run(["--from-fixtures", str(fx)], self.orch)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertEqual(summary_of(proc)["short"]["prs"]["collected"], len(pulls) - 1)
        self.assertFalse(self.state_file.exists())

    def test_a_check_run_list_short_of_its_total_is_blind(self):
        fx = self.fixtures()
        sha = self.read(fx, "pulls/pages/001.json")[0]["head"]["sha"]
        rel = f"checks/{sha}.json"
        doc = self.read(fx, rel)
        doc["total_count"] = len(doc["check_runs"]) + 1
        self.write(fx, rel, doc)

        proc = run(["--from-fixtures", str(fx)], self.orch)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertFalse(self.state_file.exists())

    def test_a_longer_list_is_not_blind(self):
        """The count can be older than the list; the list is the longer truth, and it is written."""
        fx = self.fixtures()
        doc = self.read(fx, "counts/issues.json")
        doc["total_count"] -= 1
        self.write(fx, "counts/issues.json", doc)

        proc = run(["--from-fixtures", str(fx)], self.orch)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("the count is stale", proc.stderr)
        self.assertNotIn("truncated", self.snapshot()["counts"])


class TestFailedReads(Case):
    """A read that fails is not an empty list (contracts §4: 6 is not 1)."""

    def test_a_missing_fixture_exits_6_and_writes_nothing(self):
        fx = self.fixtures()
        (fx / "pulls/377/files.json").unlink()

        proc = run(["--from-fixtures", str(fx)], self.orch)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertIn("fixture missing", proc.stderr)
        self.assertFalse(self.state_file.exists())
        self.assertFalse(summary_of(proc)["ok"])

    def test_a_missing_api_count_exits_6(self):
        """Without the API's own count a short list could not be noticed: that is a blind read."""
        fx = self.fixtures()
        (fx / "counts/issues.json").unlink()
        proc = run(["--from-fixtures", str(fx)], self.orch)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertFalse(self.state_file.exists())

    def test_a_reply_the_schema_does_not_recognise_is_a_failed_read(self):
        fx = self.fixtures()
        pulls = self.read(fx, "pulls/pages/001.json")
        pulls[0].pop("number")
        self.write(fx, "pulls/pages/001.json", pulls)

        proc = run(["--from-fixtures", str(fx)], self.orch)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertIn("not the shape contracts", proc.stderr)
        self.assertFalse(self.state_file.exists())

    def test_no_such_fixture_directory_is_a_failed_read(self):
        proc = run(["--from-fixtures", str(self.tmp / "nope")], self.orch)
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertIn("no such fixture directory", proc.stderr)
        self.assertFalse(self.state_file.exists())

    def test_a_gh_failure_exits_6_and_keeps_the_old_snapshot(self):
        """GH_BIN points at a stub OUTSIDE the PATH (contracts §2)."""
        self.build()
        before = self.state_file.read_bytes()

        stub = self.tmp / "gh-that-fails"
        stub.write_text("#!/bin/sh\necho 'gh: could not resolve host' >&2\nexit 1\n",
                        encoding="utf-8")
        stub.chmod(0o755)

        proc = run(["--refresh"], self.orch,
                   extra_env={"GH_BIN": str(stub),
                              "UPSTREAM_REPO": "TomasDJo/solidcraft-woodwork"})
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertEqual(self.state_file.read_bytes(), before, "the old snapshot must survive")
        out = summary_of(proc)
        self.assertFalse(out["ok"])
        self.assertIn("could not resolve host", out["reason"])
        self.assertIn("untouched", proc.stderr)

    def test_gh_output_that_is_not_json_is_a_failed_read(self):
        stub = self.tmp / "gh-that-lies"
        stub.write_text("#!/bin/sh\necho 'not json at all'\n", encoding="utf-8")
        stub.chmod(0o755)
        proc = run(["--refresh"], self.orch, extra_env={"GH_BIN": str(stub)})
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertIn("did not return JSON", proc.stderr)


class TestLongBodies(Case):
    """Verbatim, capped at 200 000 chars, and the cap is flagged."""

    def test_a_200001_char_body_is_truncated_and_flagged(self):
        fx = self.fixtures()
        body = "x" * 200_001
        rel = None
        for page in ("001", "002"):
            items = self.read(fx, f"issues/pages/{page}.json")
            if any(i["number"] == 259 for i in items):
                for it in items:
                    if it["number"] == 259:
                        it["body"] = body
                self.write(fx, f"issues/pages/{page}.json", items)
                rel = page
                break
        self.assertIsNotNone(rel, "issue 259 must be in the capture")

        proc = run(["--from-fixtures", str(fx)], self.orch)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        issue = {i["number"]: i for i in self.snapshot()["issues"]}[259]
        self.assertEqual(len(issue["body"]), 200_000)
        self.assertTrue(issue["body_truncated"])
        # the sha is of the RAW body: a change past the cut is still detectable
        self.assertEqual(issue["body_sha256"], hashlib.sha256(body.encode("utf-8")).hexdigest())

    def test_a_body_exactly_at_the_cap_is_not_flagged(self):
        fx = self.fixtures()
        body = "y" * 200_000
        for page in ("001", "002"):
            items = self.read(fx, f"issues/pages/{page}.json")
            if any(i["number"] == 259 for i in items):
                for it in items:
                    if it["number"] == 259:
                        it["body"] = body
                self.write(fx, f"issues/pages/{page}.json", items)
                break
        self.build_from(fx)
        issue = {i["number"]: i for i in self.snapshot()["issues"]}[259]
        self.assertEqual(len(issue["body"]), 200_000)
        self.assertNotIn("body_truncated", issue)

    def build_from(self, fx, *args, expect=0):
        proc = run(["--from-fixtures", str(fx), *args], self.orch)
        self.assertEqual(proc.returncode, expect, proc.stdout + proc.stderr)
        return proc


class TestTheCache(Case):
    """One read, reused for SNAPSHOT_MAX_AGE_MIN minutes; --refresh forces."""

    def test_a_fresh_snapshot_is_reused(self):
        self.build()
        before = self.snapshot()["fetched_at"]
        mtime = self.state_file.stat().st_mtime_ns

        proc = run(["--from-fixtures", str(RAW)], self.orch)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = summary_of(proc)
        self.assertTrue(out["fresh"])
        self.assertEqual(out["fetched_at"], before)
        self.assertEqual(self.state_file.stat().st_mtime_ns, mtime, "no rewrite")

    def test_refresh_reads_again(self):
        self.build()
        before = self.snapshot()
        proc = run(["--from-fixtures", str(RAW), "--refresh"], self.orch)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(summary_of(proc)["fresh"])
        # the same capture, but a new fetched_at: the read happened
        self.assertGreaterEqual(self.snapshot()["fetched_at"], before["fetched_at"])

    def test_max_age_min_zero_forces_a_read(self):
        self.build()
        proc = run(["--from-fixtures", str(RAW), "--max-age-min", "0"], self.orch)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(summary_of(proc)["fresh"])

    def test_the_environment_sets_the_max_age(self):
        self.build()
        proc = run(["--from-fixtures", str(RAW)], self.orch,
                   extra_env={"SNAPSHOT_MAX_AGE_MIN": "0"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(summary_of(proc)["fresh"])

    def test_an_unreadable_cache_is_not_fresh(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text("{not json", encoding="utf-8")
        proc = run(["--from-fixtures", str(RAW)], self.orch)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.snapshot()["counts"]["issues_open"], 18)

    def test_a_bad_max_age_is_usage(self):
        proc = run(["--from-fixtures", str(RAW), "--max-age-min", "-1"], self.orch)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertFalse(self.state_file.exists())


class TestHelpers(unittest.TestCase):
    def test_json_docs_reads_pages_written_one_after_the_other(self):
        text = '{"a": 1}\n[1, 2]\n[3]\n'
        self.assertEqual(snapshot.json_docs(text), [{"a": 1}, [1, 2], [3]])
        self.assertEqual(snapshot.json_docs(""), [])

    def test_pages_that_overlap_are_joined_once(self):
        items = [{"number": 1}, {"number": 2}, {"number": 2}, {"number": 3}]
        self.assertEqual([i["number"] for i in snapshot.dedupe(items)], [1, 2, 3])

    def test_keep_body_flags_only_a_real_truncation(self):
        self.assertEqual(snapshot.keep_body("abc"),
                         {"body": "abc", "body_sha256":
                          hashlib.sha256(b"abc").hexdigest()})
        self.assertNotIn("body_truncated", snapshot.keep_body(""))
        self.assertEqual(snapshot.keep_body(None)["body"], "")


if __name__ == "__main__":
    unittest.main()
