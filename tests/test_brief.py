#!/usr/bin/env python3
"""Tests for the brief (bin/brief.py, docs/loop-v2.md §7.2, §3.2; F41, F42; v2.1 M9, Q2, B6).

Every test has its own ORCH_DIR (asserted in setUp) seeded through bin/state.py with an item, a
queue, a snapshot, answers and prs shaped like the real ones. brief.py runs no git, no network
and no subprocess; nothing here touches the real state.
"""
from __future__ import annotations

import ast
import contextlib
import datetime
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BRIEF_PY = ROOT / "bin" / "brief.py"
sys.path.insert(0, str(ROOT / "bin"))
import brief  # noqa: E402  the module under test
import rules  # noqa: E402
import state  # noqa: E402


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# CodeRabbit's bodies carry fences (four backticks too), HTML and emoji: they must survive as is.
INLINE = ("_⚠️ Potential issue_\n\n**`cutlist::hardware` reads the whole `design[\"timeline\"]`"
          "**, so a handle of a body the user made is still counted as a `Knob`.\n\n"
          "```suggestion\nlet ours = owned(design);\n```\n\n<details>\n<summary>🤖 Prompt for AI "
          "Agents</summary>\n\n````\nIn src/lib.rs around line 2218, filter the timeline.\n"
          "````\n\n</details>")
REVIEW = ("**Actionable comments posted: 1**\n\n<details>\n<summary>Outside diff range comments "
          "(1)</summary>\n\nsrc/cutlist/mod.rs (1)\n\n`42-48`: the screws are counted twice.\n"
          "</details>")
CONVERSATION = "The walkthrough missed one: `Hardware` should keep its CSV header."
ISSUE_BODY = "## Problem\n\nThe cut list counts a user's own handle.\n\n```\nKnob 2\n```\n"

QUEUE = [
    {"id": "cr-340-4756532939", "kind": "coderabbit", "pr": 340, "issue": None,
     "path": "src/lib.rs", "line": 2218, "created_at": "2026-12-01T15:30:46Z",
     "body_sha256": sha(INLINE), "source_url": "https://github.com/o/r/pull/340#discussion_r4756532939",
     "status": "taken", "note": "", "source": "inline", "stale": False, "taken_by": "pr-340"},
    {"id": "crrev-340-3561", "kind": "coderabbit", "pr": 340, "issue": None, "path": None,
     "line": None, "created_at": "2026-12-01T15:31:00Z", "body_sha256": sha(REVIEW),
     "source_url": "https://github.com/o/r/pull/340#pullrequestreview-3561", "status": "taken",
     "note": "", "stale": True, "taken_by": "pr-340"},
    {"id": "cr-340-9001", "kind": "coderabbit", "pr": 340, "issue": None, "path": None,
     "line": None, "created_at": "2026-12-01T15:32:00Z", "body_sha256": sha(CONVERSATION),
     "source_url": "https://github.com/o/r/pull/340#issuecomment-9001", "status": "taken",
     "note": "", "taken_by": "pr-340"},
    {"id": "mt-340-77", "kind": "maintainer", "pr": 340, "issue": None, "path": None,
     "line": None, "created_at": "2026-12-01T16:00:00Z", "body_sha256": sha("please rename"),
     "source_url": "https://github.com/o/r/pull/340#issuecomment-77", "status": "new", "note": ""},
]
SNAPSHOT = {
    "schema": 1, "fetched_at": "2026-12-01T18:10:01Z", "counts": {"issues_open": 2, "prs_open": 1},
    "prs": [{"number": 340, "title": "Cut list: only Woodwork's own parts are listed",
             "author": "vdirienzo", "head": "fix/334-cutlist-scope", "base": "develop",
             "draft": False, "sha": "c1418e03e4846e62ec3831e981f3e4a8009d7700",
             "files": ["src/lib.rs", "src/cutlist/mod.rs", "tests/test_cutlist.py"],
             "closing_issues": [334]}],
    "issues": [{"number": 334, "title": "The cut list counts the user's handle",
                "body": ISSUE_BODY, "body_sha256": sha(ISSUE_BODY)},
               {"number": 380, "title": "Torsion Box top option", "body": ISSUE_BODY + "x",
                "body_sha256": sha(ISSUE_BODY + "x")}],
    "pr_comments": {"340": [{"id": 4756532939, "author": "coderabbitai[bot]", "path": "src/lib.rs",
                             "line": 2218, "body": INLINE, "body_sha256": sha(INLINE),
                             "url": "https://github.com/o/r/pull/340#discussion_r4756532939",
                             "created_at": "2026-12-01T15:30:46Z"}]},
    "pr_reviews": {"340": [{"id": 3561, "author": "coderabbitai[bot]", "state": "COMMENTED",
                            "body": REVIEW, "body_sha256": sha(REVIEW),
                            "url": "https://github.com/o/r/pull/340#pullrequestreview-3561",
                            "submitted_at": "2026-12-01T15:31:00Z"}]},
    "issue_comments": {"340": [{"id": 9001, "author": "coderabbitai[bot]", "body": CONVERSATION,
                                "body_sha256": sha(CONVERSATION),
                                "url": "https://github.com/o/r/pull/340#issuecomment-9001",
                                "created_at": "2026-12-01T15:32:00Z"},
                               {"id": 77, "author": "TomasDJo", "body": "please rename",
                                "url": "https://github.com/o/r/pull/340#issuecomment-77",
                                "created_at": "2026-12-01T16:00:00Z"}]},
    "checks": {},
}
ANSWERS = {
    "ask-pr-340-v2": {"id": "ask-pr-340-v2", "kind": "question", "subject": "pr-340",
                      "node": "fix", "visit": 2, "question": "Keep the CSV header `Hardware`?",
                      "answer": "Yes: the header is public, keep it.",
                      "answer_at": "2026-12-01T17:00:00Z", "consumed_at": None},
    "ask-pr-340-v9": {"id": "ask-pr-340-v9", "kind": "question", "subject": "pr-340",
                      "node": "fix", "visit": 9, "question": "Not answered yet?", "answer": None,
                      "answer_at": None, "consumed_at": None},
    "ask-pr-999-v1": {"id": "ask-pr-999-v1", "kind": "question", "subject": "pr-999",
                      "node": "fix", "visit": 1, "question": "Another item", "answer": "no",
                      "answer_at": "2026-12-01T17:00:00Z", "consumed_at": None},
}
PRS = {"340": {"number": 340, "title": "Cut list: only Woodwork's own parts are listed",
               "head": "fix/334-cutlist-scope", "base": "develop",
               "files": ["src/lib.rs", "src/cutlist/mod.rs", "tests/test_cutlist.py"],
               "ours": True}}


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self._saved = os.environ.get("ORCH_DIR")
        os.environ["ORCH_DIR"] = str(self.orch)
        self.addCleanup(self._restore)
        # A test that writes the orchestrator's real state is worse than no test at all.
        self.assertEqual(Path(state.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        self.wt = self.tmp / "wt"
        self.item = {"schema": 1, "key": "pr-340", "kind": "pr", "pr": 340, "issue": 334,
                     "issues": [334], "title": "Cut list: only Woodwork's own parts are listed",
                     "branch": "fix/334-cutlist-scope", "worktree": str(self.wt),
                     "node": "brief", "visit": 2,
                     "round": {"n": 1, "tasks": ["cr-340-4756532939", "crrev-340-3561"],
                               "taken_at": "2026-12-01T19:02:11Z", "from_head": "c1418e0",
                               "outcomes": {}, "closed_at": None},
                     "verdicts": {"fast": None, "e2e": None, "review": None}}
        self.seed()

    def _restore(self) -> None:
        if self._saved is None:
            os.environ.pop("ORCH_DIR", None)
        else:
            os.environ["ORCH_DIR"] = self._saved

    def seed(self, **over) -> None:
        values = {"work/pr-340": self.item, "queue": QUEUE, "snapshot": SNAPSHOT,
                  "answers": ANSWERS, "prs": PRS}
        values.update(over)
        for name, value in values.items():
            state.write(name, json.loads(json.dumps(value)), "test:seed")

    def run_brief(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = brief.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def path(self, name: str = "r1-fix.md", key: str = "pr-340") -> Path:
        return self.orch / "briefs" / "work" / key / name

    def text(self, **kw) -> str:
        return self.path(**kw).read_text(encoding="utf-8")

    def inputs(self, key: str = "pr-340") -> dict:
        return rules.brief_inputs(state.read(f"work/{key}"), state.read("queue"),
                                  state.read("snapshot"), state.read("answers"))


class Record(Base):
    def test_the_brief_records_its_inputs(self):
        # F41 + contract C11: W:brief.inputs is what rules.brief_inputs says of the same state.
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 0, err)
        rec = state.read("work/pr-340")["brief"]
        self.assertEqual(rec["path"], "briefs/work/pr-340/r1-fix.md")
        self.assertTrue(self.path().is_file())
        self.assertEqual(rec["inputs"], self.inputs())
        self.assertEqual(rec["inputs"]["round"], 1)
        self.assertEqual(rec["inputs"]["answers"], ["ask-pr-340-v2"])
        self.assertEqual(rec["answers"], ["ask-pr-340-v2"])

    def test_the_header_names_the_digest_of_the_inputs(self):
        self.run_brief("--item", "pr-340")
        canonical = json.dumps(self.inputs(), sort_keys=True, ensure_ascii=False,
                               separators=(",", ":"))
        self.assertIn("inputs: sha256:" + sha(canonical), self.text())

    def test_the_embedded_answers_are_consumed_and_only_those(self):
        self.run_brief("--item", "pr-340")
        answers = state.read("answers")
        self.assertIsNotNone(answers["ask-pr-340-v2"]["consumed_at"])
        self.assertIsNone(answers["ask-pr-340-v9"]["consumed_at"])
        self.assertIsNone(answers["ask-pr-999-v1"]["consumed_at"])
        text = self.text()
        self.assertIn("Keep the CSV header `Hardware`?", text)
        self.assertIn("Yes: the header is public, keep it.", text)
        self.assertNotIn("Not answered yet?", text)
        self.assertNotIn("Another item", text)

    def test_an_issue_brief_records_the_body_sha(self):
        rec = {k: v for k, v in self.item.items() if k != "round"}
        rec.update(key="issue-380", kind="issue", pr=None, issue=380, issues=[380])
        self.seed(**{"work/issue-380": rec})
        code, _, err = self.run_brief("--item", "issue-380")
        self.assertEqual(code, 0, err)
        after = state.read("work/issue-380")
        self.assertEqual(after["brief"]["path"], "briefs/work/issue-380/implement.md")
        self.assertEqual(after["issue_bodies"]["380"], sha(ISSUE_BODY + "x"))
        self.assertEqual(after["brief"]["inputs"], self.inputs("issue-380"))
        text = self.text(name="implement.md", key="issue-380")
        self.assertIn("Torsion Box top option", text)
        self.assertIn(ISSUE_BODY + "x", text)
        self.assertIn(str(self.orch / "reports" / "work" / "issue-380" / "r0-implement.md"), text)

    def test_issue_bodies_are_recorded_in_both_lanes(self):
        # Minor 20: a fix brief embeds an issue whose body changed since the item recorded it,
        # verbatim, says so, and records the new sha (E3 must not fire again at every node).
        item = json.loads(json.dumps(self.item))
        item["issue_bodies"] = {"334": "0" * 64}
        self.seed(**{"work/pr-340": item})
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 0, err)
        self.assertEqual(state.read("work/pr-340")["issue_bodies"], {"334": sha(ISSUE_BODY)})
        text = self.text()
        self.assertIn(ISSUE_BODY, text)
        self.assertIn("changed since", text.split(ISSUE_BODY, 1)[0].rsplit("\n## ", 1)[1])
        # the issue lane records the issue it embeds, too
        rec = {k: v for k, v in self.item.items() if k != "round"}
        rec.update(key="issue-380", kind="issue", pr=None, issue=380, issues=[380])
        self.seed(**{"work/issue-380": rec})
        self.run_brief("--item", "issue-380")
        self.assertEqual(state.read("work/issue-380")["issue_bodies"], {"380": sha(ISSUE_BODY + "x")})

    def test_an_unchanged_issue_body_stays_out_of_a_fix_brief(self):
        item = json.loads(json.dumps(self.item))
        item["issue_bodies"] = {"334": sha(ISSUE_BODY)}
        self.seed(**{"work/pr-340": item})
        self.run_brief("--item", "pr-340")
        self.assertNotIn(ISSUE_BODY, self.text())
        self.assertEqual(state.read("work/pr-340")["issue_bodies"], {"334": sha(ISSUE_BODY)})

    def test_a_second_run_on_the_same_inputs_writes_nothing(self):
        self.run_brief("--item", "pr-340")
        lines = (self.orch / "history.jsonl").read_text().splitlines()
        mtime = self.path().stat().st_mtime_ns
        code, _, _ = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 0)
        self.assertEqual((self.orch / "history.jsonl").read_text().splitlines(), lines)
        self.assertEqual(self.path().stat().st_mtime_ns, mtime)

    def test_a_changed_body_makes_a_new_brief(self):
        self.run_brief("--item", "pr-340")
        old = state.read("work/pr-340")["brief"]["inputs"]
        queue = json.loads(json.dumps(QUEUE))
        queue[0]["body_sha256"] = sha(INLINE + " (edited)")
        snap = json.loads(json.dumps(SNAPSHOT))
        snap["pr_comments"]["340"][0]["body"] = INLINE + " (edited)"
        self.seed(queue=queue, snapshot=snap, **{"work/pr-340": state.read("work/pr-340")})
        code, _, _ = self.run_brief("--item", "pr-340")
        rec = state.read("work/pr-340")["brief"]
        self.assertEqual(code, 0)
        self.assertNotEqual(rec["inputs"], old)
        self.assertEqual(rec["inputs"], self.inputs())
        self.assertIn(INLINE + " (edited)", self.text())

    def test_the_report_path_comes_from_rules_report_path(self):
        # v2.2: the brief names rules.report_path's first form, the one with no visit.
        real, calls = rules.report_path, []

        def spy(*a, **kw):
            calls.append((a, kw))
            return real(*a, **kw)
        with mock.patch.object(rules, "report_path", spy):
            self.run_brief("--item", "pr-340")
        self.assertEqual(len(calls), 1)
        a, kw = calls[0]
        self.assertEqual((Path(a[0]), a[1], a[2], len(a), kw), (self.orch / "reports" / "work" /
                                                                "pr-340", 1, "fix", 3, {}))
        self.assertIn(str(real(self.orch / "reports" / "work" / "pr-340", 1, "fix")), self.text())

    def test_out_writes_there_and_records_it(self):
        target = self.orch / "briefs" / "elsewhere.md"
        code, _, _ = self.run_brief("--item", "pr-340", "--out", str(target))
        self.assertEqual(code, 0)
        self.assertTrue(target.is_file())
        self.assertEqual(state.read("work/pr-340")["brief"]["path"], "briefs/elsewhere.md")

    def test_dry_run_prints_and_writes_nothing(self):
        before = (self.orch / "history.jsonl").read_text()
        code, out, _ = self.run_brief("--item", "pr-340", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(INLINE, out)
        self.assertFalse(self.path().exists())
        self.assertEqual((self.orch / "history.jsonl").read_text(), before)
        self.assertIsNone(state.read("answers")["ask-pr-340-v2"]["consumed_at"])


class Determinism(Base):
    def test_same_inputs_same_bytes(self):
        # F42 + AG-4: same inputs, same bytes, with EVERY clock moved 400 days between the two
        # generations: time.time/gmtime/localtime/strftime and datetime's now/utcnow/today.
        self.run_brief("--item", "pr-340")
        first = self.path().read_bytes()
        self.path().unlink()
        with shifted_clocks(86400 * 400):
            self.run_brief("--item", "pr-340")
        self.assertEqual(self.path().read_bytes(), first)

    def test_the_bodies_are_verbatim_inside_a_fence_they_cannot_close(self):
        self.run_brief("--item", "pr-340")
        text = self.text()
        self.assertIn(INLINE, text)
        self.assertIn(REVIEW, text)
        before = text.split(INLINE, 1)[0].rstrip("\n").splitlines()[-1]
        self.assertTrue(before.startswith("`````"), before)    # longer than the body's ````


def shifted_clocks(seconds: float):
    """Every clock of time and datetime, `seconds` ahead (a context manager)."""
    real_time, real_gmtime, real_localtime, real_strftime = (time.time, time.gmtime,
                                                             time.localtime, time.strftime)
    shift = datetime.timedelta(seconds=seconds)
    real_datetime, real_date = datetime.datetime, datetime.date   # the patch replaces them

    class Later(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.now(tz) + shift

        @classmethod
        def utcnow(cls):
            return real_datetime.now(datetime.timezone.utc).replace(tzinfo=None) + shift

        @classmethod
        def today(cls):
            return real_datetime.today() + shift

    class LaterDate(real_date):
        @classmethod
        def today(cls):
            return real_date.today() + shift

    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch("time.time", lambda: real_time() + seconds))
    stack.enter_context(mock.patch("time.gmtime", lambda t=None: real_gmtime(
        real_time() + seconds if t is None else t)))
    stack.enter_context(mock.patch("time.localtime", lambda t=None: real_localtime(
        real_time() + seconds if t is None else t)))
    stack.enter_context(mock.patch("time.strftime", lambda fmt, t=None: real_strftime(
        fmt, real_localtime(real_time() + seconds) if t is None else t)))
    stack.enter_context(mock.patch("datetime.datetime", Later))
    stack.enter_context(mock.patch("datetime.date", LaterDate))
    return stack


class Clock(unittest.TestCase):
    def test_brief_reads_the_clock_in_one_place_only(self):
        # AG-4: the content cannot depend on a clock brief.py never reads. The one clock read is
        # _stamp() (W:brief.at, consumed_at), called by record() only; no datetime at all.
        tree = ast.parse(BRIEF_PY.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertNotIn((node.module or "").split(".")[0], ("time", "datetime",
                                                                     "calendar"))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in ("datetime", "calendar"):
                        self.fail(f"brief.py imports {alias.name}")
                    if top == "time":
                        self.assertIsNone(alias.asname)
        functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef,
                                                                  ast.AsyncFunctionDef))]
        readers = sorted(f.name for f in functions
                         if any(isinstance(n, ast.Name) and n.id == "time" for n in ast.walk(f)))
        self.assertEqual(readers, ["_stamp"])
        callers = sorted(f.name for f in functions for n in ast.walk(f)
                         if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_stamp")
        self.assertEqual(callers, ["record"])
        module_level = [n for n in tree.body if not isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom))]
        for stmt in module_level:
            self.assertFalse(any(isinstance(n, ast.Name) and n.id == "time"
                                 for n in ast.walk(stmt)), ast.dump(stmt)[:120])


class Findings(Base):
    def test_a_finding_is_looked_up_by_its_source(self):
        # M9: inline -> pr_comments, review -> pr_reviews, conversation -> issue_comments. The
        # review task has no `source` (a v1 task): crrev- says review.
        item = json.loads(json.dumps(self.item))
        item["round"]["tasks"] = ["cr-340-4756532939", "crrev-340-3561", "cr-340-9001"]
        self.seed(**{"work/pr-340": item})
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 0, err)
        text = self.text()
        for body in (INLINE, REVIEW, CONVERSATION):
            self.assertIn(body, text)
        self.assertIn("src/lib.rs:2218", text)
        self.assertIn("https://github.com/o/r/pull/340#pullrequestreview-3561", text)

    def test_the_source_field_wins_over_the_id(self):
        queue = json.loads(json.dumps(QUEUE))
        queue[2]["source"] = "review"            # triage says review, the id alone would not
        snap = json.loads(json.dumps(SNAPSHOT))
        snap["pr_reviews"]["340"].append({"id": 9001, "author": "coderabbitai[bot]",
                                          "body": "the review body 9001", "url": "u"})
        item = json.loads(json.dumps(self.item))
        item["round"]["tasks"] = ["cr-340-9001"]
        self.seed(queue=queue, snapshot=snap, **{"work/pr-340": item})
        self.run_brief("--item", "pr-340")
        text = self.text()
        self.assertIn("the review body 9001", text)
        self.assertNotIn(CONVERSATION, text)

    def test_a_missing_body_is_6_and_writes_nothing(self):
        # the snapshot was fetched before the finding was posted: it cannot know it (exit 6)
        snap = json.loads(json.dumps(SNAPSHOT))
        snap["fetched_at"] = "2026-12-01T15:00:00Z"
        snap["pr_reviews"]["340"] = []
        self.seed(snapshot=snap)
        before = (self.orch / "history.jsonl").read_text()
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 6)
        self.assertIn("crrev-340-3561", err)
        self.assertFalse(self.path().exists())
        self.assertEqual((self.orch / "history.jsonl").read_text(), before)

    def test_a_dismissed_task_needs_no_body(self):
        # AG-7: the human dismissed a finding that vanished; the round goes on with the rest.
        queue = json.loads(json.dumps(QUEUE))
        queue[1].update(status="dismissed", note="deleted on GitHub", taken_by=None)
        snap = json.loads(json.dumps(SNAPSHOT))
        snap["fetched_at"] = "2026-12-01T15:00:00Z"        # it cannot even tell it is gone
        snap["pr_reviews"]["340"] = []
        self.seed(queue=queue, snapshot=snap)
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 0, err)
        tail = self.text().split("## Your final message", 1)[1]
        self.assertIn("cr-340-4756532939", tail)
        self.assertNotIn("crrev-340-3561", tail)

    def test_a_finding_deleted_on_github_gets_a_placeholder(self):
        # AG-7: a snapshot fetched after the finding was posted no longer has it: it was deleted.
        snap = json.loads(json.dumps(SNAPSHOT))
        snap["pr_reviews"]["340"] = []
        self.seed(snapshot=snap)
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 0, err)
        text = self.text()
        section = text.split("crrev-340-3561", 1)[1].split("\n### ", 1)[0]
        self.assertIn("no longer on GitHub", section)
        self.assertIn("crrev-340-3561", text.split("## Your final message", 1)[1])

    def test_a_task_the_queue_does_not_hold_is_6(self):
        item = json.loads(json.dumps(self.item))
        item["round"]["tasks"].append("cr-340-555")
        self.seed(**{"work/pr-340": item})
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 6)
        self.assertIn("cr-340-555", err)

    def test_a_maintainer_or_legacy_task_never_reaches_the_agent(self):
        # Q2 and B6: a round holds new CodeRabbit tasks only; one that slipped in stays out.
        queue = json.loads(json.dumps(QUEUE))
        queue[2]["legacy"] = True
        item = json.loads(json.dumps(self.item))
        item["round"]["tasks"] = ["cr-340-4756532939", "mt-340-77", "cr-340-9001"]
        self.seed(queue=queue, **{"work/pr-340": item})
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 0, err)
        text = self.text()
        self.assertIn(INLINE, text)
        self.assertNotIn("please rename", text)
        self.assertNotIn(CONVERSATION, text)
        tail = text.split("## Your final message", 1)[1]
        self.assertIn("cr-340-4756532939", tail)
        self.assertNotIn("mt-340-77", tail)
        self.assertNotIn("cr-340-9001", tail)

    def test_the_pr_the_area_docs_the_report_and_the_task_order(self):
        self.run_brief("--item", "pr-340")
        text = self.text()
        self.assertIn("#340", text)
        self.assertIn("fix/334-cutlist-scope", text)
        self.assertIn("docs/dev/cutlist.md", text)
        self.assertIn("docs/dev/known-limits.md", text)
        self.assertNotIn("docs/dev/lib.md", text)
        self.assertIn(str(self.orch / "reports" / "work" / "pr-340" / "r1-fix.md"), text)
        tail = text.split("## Your final message", 1)[1]
        self.assertLess(tail.index("cr-340-4756532939"), tail.index("crrev-340-3561"))
        for rule in ("never push", "never rebase", "pull request", "GitHub"):
            self.assertIn(rule, text.lower() if rule.islower() else text)

    def test_the_rules_forbid_checking_out_another_branch(self):
        # M11, in both lanes
        rec = {k: v for k, v in self.item.items() if k != "round"}
        rec.update(key="issue-380", kind="issue", pr=None, issue=380, issues=[380])
        self.seed(**{"work/issue-380": rec})
        self.run_brief("--item", "pr-340")
        self.run_brief("--item", "issue-380")
        for text in (self.text(), self.text(name="implement.md", key="issue-380")):
            section = text.split("## The rules", 1)[1].split("\n## ", 1)[0]
            self.assertIn("git checkout", section)
            self.assertIn("git switch", section)

    def test_the_last_red_verdict_is_in_the_brief(self):
        gate = self.orch / "gates" / "pr-340" / ("9" * 40) / "fast.json"
        gate.parent.mkdir(parents=True)
        gate.write_text(json.dumps({"verdict": "red", "checks": [
            {"id": "fmt", "check": "cargo fmt", "status": "ok", "detail": "clean", "excerpt": []},
            {"id": "clippy", "check": "clippy", "status": "red", "detail": "exit 101",
             "excerpt": ["error: unused variable: `x`", "  --> src/lib.rs:12:9"]}]}))
        item = json.loads(json.dumps(self.item))
        item["verdicts"]["fast"] = {"sha": "9" * 40, "tree": "8" * 40, "verdict": "red",
                                    "file": f"gates/pr-340/{'9' * 40}/fast.json",
                                    "failed": ["clippy"]}
        self.seed(**{"work/pr-340": item})
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 0, err)
        text = self.text()
        self.assertIn("error: unused variable: `x`", text)
        self.assertIn("exit 101", text)
        section = text.split("## The last red verdicts", 1)[1].split("\n## ", 1)[0]
        self.assertIn("clippy", section)
        self.assertNotIn("clean", section)             # a check that passed is not an excerpt
        self.assertEqual(state.read("work/pr-340")["brief"]["inputs"]["red"]["fast"], "9" * 40)


class ReadingList(Base):
    def section(self, **kw) -> str:
        return self.text(**kw).split("## Read first", 1)[1].split("\n## ", 1)[0]

    def test_a_fix_brief_names_the_product_contract_and_skills_before_the_area_docs(self):
        # The product worktree carries AGENTS.md, CONTRIBUTING.md and the skills; the brief must
        # point at them, and at the fix-round skill, before the area docs
        # (reports/skills-comparison-2026-12-02.md, "Gap table" skills row).
        self.run_brief("--item", "pr-340")
        section = self.section()
        expected = ["AGENTS.md", "CONTRIBUTING.md",
                    ".agents/skills/woodwork-contributing/SKILL.md",
                    ".agents/skills/woodwork-tests/SKILL.md",
                    ".agents/skills/woodwork-review-loop/SKILL.md",
                    ".agents/skills/woodwork-screenshots/SKILL.md",
                    "docs/dev/cutlist.md"]
        positions = [section.index(p) for p in expected]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("product worktree", section)
        self.assertIn("never run scripts/pr_shots.py --upload raw", section)

    def test_an_issue_brief_names_the_contract_and_the_screenshots_skill_for_a_visible_change(self):
        # Before a pull request exists the issue's Where section names the files: a src/ change is
        # visible, so the screenshots skill is on the list; the fix-round skill is not.
        rec = {k: v for k, v in self.item.items() if k != "round"}
        rec.update(key="issue-380", kind="issue", pr=None, issue=380, issues=[380])
        body = ISSUE_BODY + "\nWhere\n\nsrc/cutlist/mod.rs\n"
        snap = json.loads(json.dumps(SNAPSHOT))
        snap["issues"][1]["body"] = body
        snap["issues"][1]["body_sha256"] = sha(body)
        self.seed(snapshot=snap, **{"work/issue-380": rec})
        code, _, err = self.run_brief("--item", "issue-380")
        self.assertEqual(code, 0, err)
        section = self.section(name="implement.md", key="issue-380")
        for path in ("AGENTS.md", "CONTRIBUTING.md",
                     ".agents/skills/woodwork-contributing/SKILL.md",
                     ".agents/skills/woodwork-tests/SKILL.md",
                     ".agents/skills/woodwork-screenshots/SKILL.md"):
            self.assertIn(path, section)
        self.assertNotIn("woodwork-review-loop", section)

    def test_a_text_only_issue_brief_omits_the_screenshots_skill(self):
        rec = {k: v for k, v in self.item.items() if k != "round"}
        rec.update(key="issue-380", kind="issue", pr=None, issue=380, issues=[380])
        self.seed(**{"work/issue-380": rec})
        code, _, err = self.run_brief("--item", "issue-380")
        self.assertEqual(code, 0, err)
        section = self.section(name="implement.md", key="issue-380")
        self.assertIn("AGENTS.md", section)
        self.assertNotIn("woodwork-screenshots", section)
        self.assertNotIn("woodwork-review-loop", section)

    def test_a_fix_brief_without_src_or_plugin_json_omits_the_screenshots_skill(self):
        files = ["docs/usage.md", "tests/test_cutlist.py"]
        prs = json.loads(json.dumps(PRS))
        prs["340"]["files"] = files
        snap = json.loads(json.dumps(SNAPSHOT))
        snap["prs"][0]["files"] = files
        queue = json.loads(json.dumps(QUEUE))
        for task in queue:
            task["path"] = "docs/usage.md" if task["id"] == "cr-340-4756532939" else None
            task["line"] = None
        self.seed(queue=queue, prs=prs, snapshot=snap)
        self.run_brief("--item", "pr-340")
        self.assertNotIn("woodwork-screenshots", self.section())


class Exits(Base):
    def test_no_open_round_and_no_issue_is_1(self):
        rec = {k: v for k, v in self.item.items() if k != "round"}
        rec.update(key="branch-x", kind="branch", pr=None, issue=None, issues=[])
        self.seed(**{"work/branch-x": rec})
        code, _, _ = self.run_brief("--item", "branch-x")
        self.assertEqual(code, 1)
        self.assertFalse((self.orch / "briefs" / "work" / "branch-x").exists())

    def test_an_unknown_item_is_1(self):
        self.assertEqual(self.run_brief("--item", "pr-999")[0], 1)

    def test_usage(self):
        self.assertEqual(self.run_brief("--item", "Not A Key")[0], 2)
        self.assertEqual(self.run_brief()[0], 2)
        code, out, _ = self.run_brief("--help")
        self.assertEqual(code, 0)
        self.assertIn("--item", out)

    def test_an_unreadable_state_is_6(self):
        (self.orch / "state" / "queue.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.run_brief("--item", "pr-340")[0], 6)
        self.assertFalse(self.path().exists())

    def test_a_brief_that_cannot_be_written_is_6(self):
        # AG-8: briefs/ cannot be written (permissions, a full disk): could not do it, not a red.
        folder = self.path().parent
        folder.mkdir(parents=True)
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        code, _, err = self.run_brief("--item", "pr-340")
        self.assertEqual(code, 6)
        self.assertIn("cannot write", err)
        self.assertNotIn("Traceback", err)
        self.assertIsNone(state.read("work/pr-340").get("brief"))

    def test_an_issue_brief_without_its_issue_in_the_snapshot_is_6(self):
        rec = {k: v for k, v in self.item.items() if k != "round"}
        rec.update(key="issue-404", kind="issue", pr=None, issue=404, issues=[404])
        self.seed(**{"work/issue-404": rec})
        self.assertEqual(self.run_brief("--item", "issue-404")[0], 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
