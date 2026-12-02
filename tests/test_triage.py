#!/usr/bin/env python3
"""Tests for bin/triage.py - offline, fixtures only, never the real state/."""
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "triage"
BIN = str(ROOT / "bin")
if BIN not in sys.path:
    sys.path.insert(0, BIN)
import state as st  # noqa: E402
import triage  # noqa: E402

TASK_PY = ROOT / "bin" / "task.py"
ENV_KEYS = ("ORCH_DIR", "SNAPSHOT_MAX_AGE_MIN", "TRIAGE_MAX_AGE_MIN", "FORK_REPO", "UPSTREAM_REPO")


class Base(unittest.TestCase):
    """The temp ORCH_DIR and the helpers; no test of its own."""

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        self._tmp = tempfile.TemporaryDirectory()
        self.orch = Path(self._tmp.name)
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["ORCH_DIR"] = str(self.orch)
        self.assertEqual(Path(st.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")

    def tearDown(self):
        self._tmp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- helpers ---------------------------------------------------------------------------

    def run_triage(self, snapshot=None, dry_run=False, max_age=None):
        argv = []
        if snapshot is not None:
            argv += ["--snapshot", str(snapshot)]
        if dry_run:
            argv.append("--dry-run")
        if max_age is not None:
            argv += ["--max-age-min", str(max_age)]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = triage.main(argv)
        return code, out.getvalue(), err.getvalue()

    def queue(self):
        path = self.orch / "state" / "queue.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def ids(self):
        return {task["id"] for task in self.queue()}

    def fresh_snapshot(self, **overrides):
        snapshot = json.loads((FIXTURES / "snapshot.json").read_text(encoding="utf-8"))
        snapshot.update(overrides)
        path = self.orch / "snapshot.json"
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        return path



class TriageTest(Base):
    # -- the seven rules -------------------------------------------------------------------

    def test_a_finding_ten_minutes_after_the_push_is_new_and_before_is_older(self):
        code, out, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertEqual(code, 0)
        self.assertIn("cr-101-9001", self.ids())
        # F46: older than the last push and not answered is queued, flagged stale, never dropped
        self.assertIn("cr-101-9002", self.ids())
        lines = out.splitlines()
        new_line = next(line for line in lines if "src/a.rs:10" in line)
        old_line = next(line for line in lines if "src/a.rs:20" in line)
        self.assertIn("NEW", new_line)
        self.assertIn("+10 min", new_line)
        self.assertIn("older", old_line)
        self.assertIn("-10 min", old_line)

    def test_the_same_text_as_a_review_body_is_found_too(self):
        code, out, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertEqual(code, 0)
        self.assertIn("crrev-101-9101", self.ids())
        self.assertIn("review", out)

    def test_a_finding_we_answered_is_not_queued(self):
        code, out, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertEqual(code, 0)
        self.assertNotIn("cr-102-9003", self.ids())
        self.assertNotIn("crrev-102-9102", self.ids())
        self.assertIn("answered", out)
        self.assertIn("verdict: 0 new, 2 answered, 0 older", out)

    def test_a_changes_requested_review_is_queued_even_with_a_short_body(self):
        code, _, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertEqual(code, 0)
        self.assertIn("crrev-103-9103", self.ids())

    def test_a_maintainer_comment_is_a_task_and_a_bot_comment_is_not(self):
        code, _, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertEqual(code, 0)
        tasks = {task["id"]: task for task in self.queue()}
        self.assertIn("mt-104-9501", tasks)
        self.assertEqual(tasks["mt-104-9501"]["kind"], "maintainer")
        self.assertEqual(tasks["mt-104-9501"]["pr"], 104)
        self.assertIn("mt-104-9503", tasks)
        self.assertIn("mt-300-9601", tasks)
        self.assertEqual(tasks["mt-300-9601"]["issue"], 300)
        # The bot review on the same pull request is not a maintainer task.
        self.assertNotIn("mt-104-9504", tasks)
        # An issue without a branch of ours, and the maintainer's own issue, are not ours.
        self.assertNotIn("mt-301-9701", tasks)
        self.assertNotIn("mt-302-9901", tasks)

    def test_running_twice_does_not_duplicate_and_keeps_status_and_note(self):
        self.run_triage(FIXTURES / "snapshot.json")
        first = self.queue()
        self.assertEqual(len(first), 8)
        dismissed = dict(first[0], status="dismissed", note="checked by a human")
        first[0] = dismissed
        unrelated = {"id": "old-1", "kind": "question", "status": "taken", "note": "keep me"}
        first.append(unrelated)
        (self.orch / "state" / "queue.json").write_text(
            json.dumps(first), encoding="utf-8")

        code, _, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertEqual(code, 0)
        second = self.queue()
        self.assertEqual(len(second), len(first))
        by_id = {task["id"]: task for task in second}
        self.assertEqual(by_id[dismissed["id"]]["status"], "dismissed")
        self.assertEqual(by_id[dismissed["id"]]["note"], "checked by a human")
        self.assertIn("old-1", by_id)

    def test_a_snapshot_61_minutes_old_exits_6_and_writes_nothing(self):
        fetched = (datetime.now(timezone.utc) - timedelta(minutes=61)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        snapshot = self.fresh_snapshot(fetched_at=fetched)
        code, _, err = self.run_triage(snapshot)
        self.assertEqual(code, 6)
        self.assertIn("stale", err)
        self.assertFalse((self.orch / "state").exists())

    def test_a_missing_snapshot_exits_6(self):
        code, _, err = self.run_triage(self.orch / "nope.json")
        self.assertEqual(code, 6)
        self.assertIn("no snapshot", err)
        self.assertFalse((self.orch / "state").exists())

    # -- the rest of the contract ----------------------------------------------------------

    def test_dry_run_prints_and_writes_nothing(self):
        code, out, _ = self.run_triage(FIXTURES / "snapshot.json", dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("dry run: nothing written", out)
        self.assertFalse((self.orch / "state").exists())

    def test_ids_are_stable_and_have_the_documented_shape(self):
        self.run_triage(FIXTURES / "snapshot.json")
        ids = self.ids()
        self.assertIn("cr-101-9001", ids)
        self.assertIn("crrev-101-9101", ids)
        self.assertIn("mt-104-9501", ids)
        self.assertIn("mt-300-9601", ids)
        for task_id in ids:
            self.assertRegex(task_id, r"^(cr|crrev|mt)-\d+-\d+$")

    def test_new_tasks_carry_the_contract_fields(self):
        self.run_triage(FIXTURES / "snapshot.json")
        task = next(t for t in self.queue() if t["id"] == "cr-101-9001")
        self.assertEqual(task["kind"], "coderabbit")
        self.assertEqual(task["pr"], 101)
        self.assertIsNone(task["issue"])
        self.assertEqual(task["path"], "src/a.rs")
        self.assertEqual(task["line"], 10)
        self.assertEqual(task["created_at"], "2026-12-01T12:10:00Z")
        self.assertEqual(len(task["body_sha256"]), 64)
        self.assertEqual(task["source_url"], "https://example.test/101/9001")
        self.assertEqual(task["status"], "new")

    def test_the_report_groups_pull_requests_newest_push_first(self):
        _, out, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertLess(out.index("PR #102"), out.index("PR #101"))
        self.assertLess(out.index("PR #101"), out.index("PR #104"))
        self.assertIn("ISSUE #300", out)
        self.assertNotIn("ISSUE #301", out)

    def test_every_group_ends_with_a_verdict(self):
        _, out, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertIn("verdict: 3 new, 0 answered, 1 older", out)  # PR #101
        self.assertIn("verdict: 1 new, 0 answered, 0 older", out)  # PR #103
        self.assertIn("findings:   4 new, 2 answered, 1 older", out)
        self.assertIn("maintainer: 3 new, 0 answered", out)
        self.assertIn("queued: 8 task(s), 8 added", out)


NOW = datetime.now(timezone.utc)


def stamp(minutes: float) -> str:
    """An ISO time `minutes` from now (negative: in the past)."""
    return (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


class V2(Base):
    """One PR of ours (#500, pushed 12:00), built per test (docs/loop-v2.md §7.3)."""

    PUSH = "2026-12-01T12:00:00Z"

    def snap(self, inline=(), reviews=(), conversation=(), *, fetched=None, author="vdirienzo",
             extra_prs=()):
        return {"schema": 1, "fetched_at": fetched or stamp(-1),
                "counts": {"issues_open": 0, "prs_open": 1 + len(extra_prs)}, "issues": [],
                "prs": [{"number": 500, "title": "t", "author": author, "head": "fix/50-x",
                         "sha": "a" * 40, "pushed_at": self.PUSH, "closing_issues": [],
                         "draft": False}, *extra_prs],
                "pr_comments": {"500": list(inline)}, "pr_reviews": {"500": list(reviews)},
                "issue_comments": {"500": list(conversation)}, "checks": {}}

    @staticmethod
    def comment(cid, author, at, body="a finding", path=None, line=None, reply_to="absent"):
        c = {"id": cid, "author": author, "created_at": at, "body": body,
             "body_sha256": "x", "url": f"https://example.test/500/{cid}"}
        if path is not None:
            c.update(path=path, line=line, original_line=line)
        if reply_to != "absent":
            c["in_reply_to_id"] = reply_to
        return c

    @staticmethod
    def review(rid, author, at, body, state="COMMENTED"):
        return {"id": rid, "author": author, "submitted_at": at, "state": state, "body": body,
                "body_sha256": "x", "url": f"https://example.test/500/r{rid}"}

    def write(self, doc, name="snap.json") -> Path:
        path = self.orch / name
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def triage_ok(self, doc):
        code, out, err = self.run_triage(self.write(doc))
        self.assertEqual(code, 0, err)
        return out

    def not_first_run(self):
        """A v2 triage ran before (with a cutoff in the past): nothing below is legacy (B6)."""
        st.write("marks", {"triage": {"snapshot": "fetched:2000-01-01T00:00:00Z",
                                      "at": "2000-01-01T00:00:00Z",
                                      "legacy_before": "2000-01-01T00:00:00Z"}}, "test:seed")

    def tasks(self) -> dict:
        return {t["id"]: t for t in self.queue()}

    def marks_lines(self) -> int:
        hist = self.orch / "history.jsonl"
        lines = hist.read_text().splitlines() if hist.exists() else []
        return sum(1 for x in lines if json.loads(x)["action"] == "mark:triage")


class Marks(V2):
    """F12: the watermark is recorded on every successful run, even when nothing changed."""

    def test_triage_marks_when_the_queue_is_unchanged(self):
        st.write("snapshot", json.loads((FIXTURES / "snapshot.json").read_text()), "snapshot")
        self.assertEqual(self.run_triage()[0], 0)
        queue = (self.orch / "state" / "queue.json").read_bytes()
        self.assertEqual(self.marks_lines(), 1)
        self.assertEqual(self.run_triage()[0], 0)
        self.assertEqual((self.orch / "state" / "queue.json").read_bytes(), queue)
        self.assertEqual(self.marks_lines(), 2, "a run that changed nothing still marks")
        mark = json.loads((self.orch / "state" / "marks.json").read_text())["triage"]
        self.assertEqual(mark["snapshot"], st.version("snapshot"))
        self.assertTrue(mark["snapshot"].startswith("fetched:2099-12-31T23:59:59Z+"), mark)

    def test_the_watermark_is_captured_before_the_snapshot_is_read(self):
        old = json.loads((FIXTURES / "snapshot.json").read_text())
        st.write("snapshot", old, "snapshot")
        real = triage._load_snapshot

        def a_new_snapshot_lands_mid_run(path, max_age):
            st.write("snapshot", dict(old, fetched_at="2099-12-31T23:59:58Z"), "snapshot")
            return real(path, max_age)
        with unittest.mock.patch.object(triage, "_load_snapshot", a_new_snapshot_lands_mid_run):
            self.assertEqual(self.run_triage()[0], 0)
        mark = json.loads((self.orch / "state" / "marks.json").read_text())["triage"]
        # it read the new snapshot but marks the old version: it runs once more (never less)
        self.assertTrue(mark["snapshot"].startswith("fetched:2099-12-31T23:59:59Z+"), mark)
        self.assertNotEqual(mark["snapshot"], st.version("snapshot"))

    def test_a_dry_run_or_a_failed_run_marks_nothing(self):
        self.run_triage(FIXTURES / "snapshot.json", dry_run=True)
        self.run_triage(self.orch / "nope.json")
        self.assertFalse((self.orch / "state" / "marks.json").exists())


class Answered(V2):
    """F45: an answer is an answer in the finding's own thread, or an explicit reference."""

    def setUp(self):
        super().setUp()
        self.not_first_run()

    def test_an_inline_reply_answers_only_its_thread(self):
        self.triage_ok(self.snap(inline=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/a.rs", line=10,
                         reply_to=None),
            self.comment(2, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/a.rs", line=30,
                         reply_to=None),
            self.comment(3, "vdirienzo", "2026-12-01T12:20:00Z", "Fixed in abc1234.",
                         path="src/a.rs", line=10, reply_to=1)]))
        self.assertNotIn("cr-500-1", self.ids())
        self.assertIn("cr-500-2", self.ids(), "a reply in another thread on the same file")

    def test_without_the_field_the_same_path_and_line_answer(self):
        self.triage_ok(self.snap(inline=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/a.rs", line=10),
            self.comment(2, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/a.rs", line=30),
            self.comment(3, "vdirienzo", "2026-12-01T12:20:00Z", "Fixed.", path="src/a.rs",
                         line=10)]))
        self.assertNotIn("cr-500-1", self.ids())
        self.assertIn("cr-500-2", self.ids())

    def test_a_review_finding_needs_an_explicit_reference(self):
        quoted = "Outside the diff: src/lib.rs:12 leaks the handle on error."
        self.triage_ok(self.snap(
            reviews=[self.review(61, "coderabbitai[bot]", "2026-12-01T12:10:00Z",
                                 f"{quoted}\nMore words."),
                     self.review(62, "coderabbitai[bot]", "2026-12-01T12:10:00Z",
                                 "Another outside-diff finding nobody answered.")],
            conversation=[
                self.comment(71, "coderabbitai[bot]", "2026-12-01T12:10:00Z", "Finding seventy-one."),
                self.comment(72, "coderabbitai[bot]", "2026-12-01T12:10:00Z", "Finding seventy-two."),
                self.comment(80, "vdirienzo", "2026-12-01T12:30:00Z", f"> {quoted}\n\nFixed."),
                self.comment(81, "vdirienzo", "2026-12-01T12:31:00Z", "On 72: done."),
                self.comment(82, "vdirienzo", "2026-12-01T12:32:00Z", "Thanks for the review!")]))
        ids = self.ids()
        self.assertNotIn("crrev-500-61", ids, "a quoted line of its body is a reference")
        self.assertIn("crrev-500-62", ids, "a later comment of ours is not an answer by itself")
        self.assertIn("cr-500-71", ids)
        self.assertNotIn("cr-500-72", ids, "its decimal id is a reference")

    def test_a_reply_in_the_reply_py_shape_is_an_answer(self):
        # C19: reply.py quotes the finding's first line, gives its URL, and carries its marker
        finding = self.review(61, "coderabbitai[bot]", "2026-12-01T12:10:00Z",
                              "**Actionable comments posted: 1**\nThe body of the finding.")
        reply = self.comment(90, "vdirienzo", "2026-12-01T12:40:00Z",
                             "> **Actionable comments posted: 1**\nhttps://example.test/500/r61\n\n"
                             "Not changed: the guard exists.\n\n"
                             "<!-- woodwork-orch reply task=crrev-500-61 sha=none -->")
        self.triage_ok(self.snap(reviews=[finding], conversation=[reply]))
        self.assertNotIn("crrev-500-61", self.ids())

    def test_a_quote_shared_by_two_findings_answers_neither(self):
        # OB-2: real bodies share boilerplate lines; a quote names a finding only when exactly
        # one finding holds it (the URL, the id and reply.py's marker stay explicit references)
        shared = "**Actionable comments posted: 1**"
        reply = self.comment(90, "vdirienzo", "2026-12-01T12:40:00Z",
                             f"> {shared}\nhttps://example.test/500/r61\n\n"
                             "Not changed: the guard exists.\n\n"
                             "<!-- woodwork-orch reply task=crrev-500-61 sha=none -->")
        self.triage_ok(self.snap(
            reviews=[self.review(61, "coderabbitai[bot]", "2026-12-01T12:10:00Z",
                                 f"{shared}\nThe guard leaks."),
                     self.review(62, "coderabbitai[bot]", "2026-12-01T12:10:00Z",
                                 f"{shared}\nA panel is lost on rebuild.")],
            conversation=[reply]))
        self.assertNotIn("crrev-500-61", self.ids(), "its URL is in the reply")
        self.assertIn("crrev-500-62", self.ids(), "a shared quote answers nobody")

    def test_a_markup_line_is_never_a_quote(self):
        # OB-2 on two real CodeRabbit reviews of #340: every body starts with the same marker
        raw = json.loads((ROOT / "tests" / "fixtures" / "snapshot_raw" / "pulls" / "340" /
                          "reviews.json").read_text(encoding="utf-8"))
        a, b = [r for r in raw if "coderabbit" in r["user"]["login"] and r.get("body")][:2]
        first = a["body"].splitlines()[0]
        self.assertEqual(first, "<!-- coderabbit-ai-generated:v1 -->")
        unique_b = next(line for line in b["body"].splitlines()
                        if len(line.strip()) >= 40 and line not in a["body"]
                        and not line.strip().startswith("<"))

        def rev(r, at):
            return {"id": r["id"], "author": r["user"]["login"], "submitted_at": at,
                    "state": r["state"], "url": r["html_url"], "body": r["body"]}
        markup_quote = self.comment(1, "vdirienzo", "2026-12-01T13:00:00Z",
                                    f"> {first}\n>\n> ```\n\nFixed in abc1234.")
        self.triage_ok(self.snap(reviews=[rev(a, "2026-12-01T12:10:00Z"),
                                          rev(b, "2026-12-01T12:20:00Z")],
                                 conversation=[markup_quote]))
        self.assertEqual(self.ids(), {f"crrev-500-{a['id']}", f"crrev-500-{b['id']}"},
                         "a marker, an empty quote and a fence answer nothing")
        # v2.2: a line of punctuation only (a table rule) is markup too, even when one body holds it
        rule = "| --- | --- | --- | --- |"
        b_ruled = dict(b, body=b["body"] + "\n" + rule)
        st.write("queue", [], "test:reset")
        self.triage_ok(self.snap(reviews=[rev(a, "2026-12-01T12:10:00Z"),
                                          rev(b_ruled, "2026-12-01T12:20:00Z")],
                                 conversation=[self.comment(1, "vdirienzo", "2026-12-01T13:00:00Z",
                                                            f"> {rule}\n\nFixed.")]))
        self.assertIn(f"crrev-500-{b['id']}", self.ids(), "punctuation is no quote")
        st.write("queue", [], "test:reset")
        line_quote = self.comment(1, "vdirienzo", "2026-12-01T13:00:00Z",
                                  f"> {unique_b.strip()}\n\nFixed in abc1234.")
        self.triage_ok(self.snap(reviews=[rev(a, "2026-12-01T12:10:00Z"),
                                          rev(b, "2026-12-01T12:20:00Z")],
                                 conversation=[line_quote]))
        self.assertEqual(self.ids(), {f"crrev-500-{a['id']}"},
                         "the first line only one finding holds answers that finding")

    def test_a_maintainer_comment_is_answered_in_its_conversation_only(self):
        # OB-7 (§7.3): an inline reply to CodeRabbit does not answer the maintainer's question
        self.triage_ok(self.snap(
            inline=[self.comment(7001, "coderabbitai[bot]", "2026-12-01T12:10:00Z",
                                 path="src/lib.rs", line=12, reply_to=None),
                    self.comment(7002, "vdirienzo", "2026-12-01T12:30:00Z", "Fixed.",
                                 path="src/lib.rs", line=12, reply_to=7001)],
            conversation=[self.comment(8001, "TomasDJo", "2026-12-01T12:15:00Z",
                                       "Why does the sled need its own runner?")]))
        self.assertIn("mt-500-8001", self.ids())
        os.environ.pop("SNAPSHOT_MAX_AGE_MIN", None)
        answered = self.snap(conversation=[
            self.comment(8001, "TomasDJo", "2026-12-01T12:15:00Z", "Why its own runner?"),
            self.comment(8003, "vdirienzo", "2026-12-01T12:40:00Z", "Because the rails ...")])
        st.write("queue", [], "test:reset")
        self.triage_ok(answered)
        self.assertNotIn("mt-500-8001", self.ids(), "a later comment in the conversation")

    def test_coderabbits_replies_in_a_thread_are_not_new_findings(self):
        out = self.triage_ok(self.snap(inline=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/a.rs", line=10,
                         reply_to=None),
            self.comment(2, "vdirienzo", "2026-12-01T12:20:00Z", "Fixed in abc1234.",
                         path="src/a.rs", line=10, reply_to=1),
            self.comment(3, "coderabbitai[bot]", "2026-12-01T12:30:00Z",
                         "@vdirienzo Thanks, that addresses the finding.", path="src/a.rs",
                         line=10, reply_to=1)]))
        self.assertEqual(self.ids(), set(), "an acknowledgement in the thread is not work")
        self.assertIn("reply", out)


class Stale(V2):
    def setUp(self):
        super().setUp()
        self.not_first_run()

    def test_an_older_unanswered_finding_is_queued_stale(self):
        self.triage_ok(self.snap(inline=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T11:50:00Z", path="src/a.rs", line=1),
            self.comment(2, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/b.rs", line=2)]))
        tasks = self.tasks()
        self.assertEqual((tasks["cr-500-1"]["status"], tasks["cr-500-1"]["stale"]), ("new", True))
        self.assertEqual((tasks["cr-500-2"]["status"], tasks["cr-500-2"]["stale"]), ("new", False))
        for task in tasks.values():
            self.assertEqual((task["taken_by"], task["taken_at"], task["done_sha"]),
                             (None, None, None))
            self.assertFalse(task["legacy"])

    def test_an_existing_task_keeps_its_status_note_and_holder(self):
        manual = {"id": "man-fix-pr-500-aaaaaaa-v3", "kind": "manual", "node": "fix",
                  "subject": "pr-500", "status": "new", "note": "", "stale": False}
        question = {"id": "q-pr-500-gate-v4", "kind": "question", "subject": "pr-500",
                    "status": "new", "note": ""}
        st.write("queue", [
            {"id": "cr-500-1", "kind": "coderabbit", "pr": 500, "status": "taken",
             "note": "in round 1", "taken_by": "pr-500", "taken_at": "2026-12-01T12:15:00Z",
             "done_sha": None, "stale": True, "legacy": False, "body_sha256": "old",
             "source": "inline"}, manual, question], "test:seed")
        self.triage_ok(self.snap(inline=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z", "edited body",
                         path="src/a.rs", line=1)]))
        task = self.tasks()["cr-500-1"]
        self.assertEqual((task["status"], task["note"], task["taken_by"], task["taken_at"]),
                         ("taken", "in round 1", "pr-500", "2026-12-01T12:15:00Z"))
        self.assertEqual(task["body_sha256"], triage._sha256("edited body"), "the body is fresh")
        self.assertFalse(task["stale"], "stale is recomputed")
        self.assertEqual(self.tasks()["man-fix-pr-500-aaaaaaa-v3"], manual)
        self.assertEqual(self.tasks()["q-pr-500-gate-v4"], question)


class Age(V2):
    def test_triage_max_age_has_its_own_name(self):
        doc = self.snap(fetched=stamp(-30))
        os.environ["SNAPSHOT_MAX_AGE_MIN"] = "15"   # the snapshot node's knob, not triage's
        code, _, err = self.run_triage(self.write(doc))
        self.assertEqual(code, 0, err)
        os.environ["TRIAGE_MAX_AGE_MIN"] = "10"
        code, _, err = self.run_triage(self.write(doc))
        self.assertEqual(code, 6)
        self.assertIn("stale", err)
        os.environ["TRIAGE_MAX_AGE_MIN"] = "x"
        self.assertEqual(self.run_triage(self.write(doc))[0], 2)


class Owners(V2):
    def test_owners_come_from_the_repo_variables(self):
        os.environ["FORK_REPO"] = "alice/solidcraft-woodwork"
        os.environ["UPSTREAM_REPO"] = "bob/solidcraft-woodwork"
        self.not_first_run()
        other = {"number": 501, "title": "t", "author": "vdirienzo", "head": "fix/51-y",
                 "sha": "b" * 40, "pushed_at": self.PUSH, "closing_issues": [], "draft": False}
        doc = self.snap(author="alice", extra_prs=[other], conversation=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z"),
            self.comment(2, "bob", "2026-12-01T12:20:00Z", "Could you rename it?"),
            self.comment(3, "TomasDJo", "2026-12-01T12:21:00Z", "Not the maintainer here.")])
        doc["issue_comments"]["501"] = [self.comment(9, "coderabbitai[bot]",
                                                     "2026-12-01T12:10:00Z")]
        self.triage_ok(doc)
        self.assertEqual(self.ids(), {"cr-500-1", "mt-500-2"})


class Legacy(V2):
    """B6: what v1 left behind is queued, flagged legacy, and never starts a round."""

    def take(self, key="pr-500") -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(TASK_PY), "take", "--item", key],
                              capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, ORCH_DIR=str(self.orch)))

    def test_pre_v2_findings_are_queued_legacy_and_never_taken(self):
        rec = {"schema": 1, "key": "pr-500", "kind": "pr", "pr": 500, "issue": None, "issues": [],
               "head": "a" * 40, "fork_head": "a" * 40, "fork_expect": "a" * 40,  # NR-1: in sync
               "node": "waiting", "visit": 0, "round": None, "closed": None}
        st.write("work/pr-500", rec, "test:seed")
        first = self.snap(fetched=stamp(-1), inline=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/a.rs", line=1)])
        self.triage_ok(first)   # the first v2 run: no marks.triage
        mark = json.loads((self.orch / "state" / "marks.json").read_text())["triage"]
        self.assertEqual(mark["legacy_before"], first["fetched_at"])
        task = self.tasks()["cr-500-1"]
        self.assertEqual((task["legacy"], task["stale"], task["status"]), (True, True, "new"))
        self.assertEqual(self.take().returncode, 1, "legacy tasks never enter a round")
        self.assertEqual(self.tasks()["cr-500-1"]["status"], "new")

        later = self.snap(fetched=stamp(2), inline=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/a.rs", line=1),
            self.comment(2, "coderabbitai[bot]", stamp(1), path="src/b.rs", line=2)])
        self.triage_ok(later)
        tasks = self.tasks()
        self.assertTrue(tasks["cr-500-1"]["legacy"])
        self.assertFalse(tasks["cr-500-2"]["legacy"])
        self.assertEqual(self.take().returncode, 0)
        tasks = self.tasks()
        self.assertEqual((tasks["cr-500-2"]["status"], tasks["cr-500-1"]["status"]),
                         ("taken", "new"))

        promote = subprocess.run([sys.executable, str(TASK_PY), "promote", "cr-500-1"],
                                 capture_output=True, text=True, timeout=60,
                                 env=dict(os.environ, ORCH_DIR=str(self.orch)))
        self.assertEqual(promote.returncode, 0, promote.stderr)
        self.triage_ok(later)
        self.assertFalse(self.tasks()["cr-500-1"]["legacy"], "a promotion sticks")

    def test_after_the_first_run_legacy_is_written_at_creation_only(self):
        # a later run never flags a task already in the queue (v2.1 §1.4): only its new ones
        st.write("marks", {"triage": {"snapshot": "fetched:x", "at": "2026-12-01T00:00:00Z",
                                      "legacy_before": "2026-12-01T12:00:00Z"}}, "test:seed")
        st.write("queue", [{"id": "cr-500-7", "kind": "coderabbit", "pr": 500, "status": "new",
                            "created_at": "2026-12-01T11:00:00Z", "path": "src/z.rs",
                            "line": 7, "note": ""}], "test:seed")
        doc = self.snap(fetched="2026-12-01T12:30:00Z", inline=[
            self.comment(7, "coderabbitai[bot]", "2026-12-01T11:00:00Z", path="src/z.rs", line=7),
            self.comment(8, "coderabbitai[bot]", "2026-12-01T12:00:00Z", path="src/z.rs", line=8),
            self.comment(9, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/z.rs", line=9)])
        code, _, err = self.run_triage(self.write(doc), max_age=10 ** 9)
        self.assertEqual(code, 0, err)
        tasks = self.tasks()
        self.assertNotIn("legacy", tasks["cr-500-7"])
        self.assertTrue(tasks["cr-500-8"]["legacy"], "created_at <= legacy_before is legacy")
        self.assertFalse(tasks["cr-500-9"]["legacy"])
        lines = (self.orch / "history.jsonl").read_text()
        self.assertNotIn("triage:legacy", lines, "not the first v2 run")

    def test_a_mark_without_legacy_before_is_the_first_v2_run(self):
        st.write("marks", {"triage": {"snapshot": "fetched:x", "at": "2026-12-01T00:00:00Z"}},
                 "test:seed")
        st.write("queue", [{"id": "cr-500-7", "kind": "coderabbit", "pr": 500, "status": "new",
                            "created_at": "2026-12-01T11:00:00Z", "path": "src/z.rs",
                            "line": 7, "note": ""}], "test:seed")
        doc = self.snap(fetched="2026-12-01T12:10:00Z", inline=[
            self.comment(8, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/z.rs", line=8)])
        code, _, err = self.run_triage(self.write(doc), max_age=10 ** 9)
        self.assertEqual(code, 0, err)
        mark = json.loads((self.orch / "state" / "marks.json").read_text())["triage"]
        self.assertEqual(mark["legacy_before"], "2026-12-01T12:10:00Z")
        tasks = self.tasks()
        self.assertEqual((tasks["cr-500-7"]["legacy"], tasks["cr-500-7"]["stale"]), (True, True))
        self.assertTrue(tasks["cr-500-8"]["legacy"], "the cutoff is inclusive")

    def test_the_first_v2_run_marks_every_v1_new_coderabbit_task_legacy(self):
        """B6's intent: activating v2 starts no automatic round, and no public reply, on a finding
        from before v2 - so the first v2 run also flags the v1 queue. The fixture is today's
        state/queue.json, copied read-only: 15 coderabbit `new`, 8 maintainer `new`, 1 `done`."""
        import rules
        v1 = json.loads((FIXTURES / "queue-2026-12-01.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted((t["kind"], t["status"]) for t in v1).count(("coderabbit", "new")),
                         15)
        st.write("queue", v1, "test:seed")
        snapshot = json.loads((ROOT / "tests" / "fixtures" / "adopt" /
                               "snapshot-real-2026-12-01.json").read_text(encoding="utf-8"))
        path = self.write(snapshot, "snapshot-real.json")  # its PRs, no comment: no new task
        code, out, err = self.run_triage(path, max_age=10 ** 9)
        self.assertEqual(code, 0, err)
        after = {t["id"]: t for t in self.queue()}
        self.assertEqual(set(after), {t["id"] for t in v1}, "nothing is added or dropped")
        for task in v1:
            got = after[task["id"]]
            with_source = dict(task, source=rules.task_source(task))  # M9: on every task
            if task["kind"] == "coderabbit" and task["status"] == "new" and "legacy" not in task:
                self.assertEqual(got, dict(with_source, legacy=True, stale=True), task["id"])
            else:  # the maintainer's and the done one: nothing but their source
                self.assertEqual(got, with_source, f"{task['id']} ({task['kind']} {task['status']})")
        lines = [json.loads(x) for x in (self.orch / "history.jsonl").read_text().splitlines()]
        flagged = [x for x in lines if x["action"] == "triage:legacy"]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["tasks"], 15)
        self.assertEqual(flagged[0]["tx"], next(x["tx"] for x in lines if x["action"] == "triage"),
                         "the same transaction as that run's queue write")
        self.assertIn("15", out)
        prs = sorted({t["pr"] for t in v1 if t.get("pr")})
        items = {n: {"key": f"pr-{n}", "pr": n, "issues": []} for n in prs}
        for item in items.values():
            self.assertEqual(rules.tasks_ready_for(item, self.queue()), [], item["key"])

        queue = (self.orch / "state" / "queue.json").read_bytes()
        code, _, err = self.run_triage(path, max_age=10 ** 9)
        self.assertEqual(code, 0, err)
        self.assertEqual((self.orch / "state" / "queue.json").read_bytes(), queue,
                         "a second triage changes nothing")
        lines = [json.loads(x) for x in (self.orch / "history.jsonl").read_text().splitlines()]
        self.assertEqual(sum(1 for x in lines if x["action"] == "triage:legacy"), 1)

        promote = subprocess.run([sys.executable, str(TASK_PY), "promote", "cr-361-4756465622"],
                                 capture_output=True, text=True, timeout=60,
                                 env=dict(os.environ, ORCH_DIR=str(self.orch)))
        self.assertEqual(promote.returncode, 0, promote.stderr)
        ready = {n: [t["id"] for t in rules.tasks_ready_for(item, self.queue())]
                 for n, item in items.items()}
        self.assertEqual({n: ids for n, ids in ready.items() if ids},
                         {361: ["cr-361-4756465622"]}, "exactly the promoted one is ready")

    def test_the_first_run_flags_only_v1_tasks_without_the_field(self):
        # a task with a `legacy` field (here: one a human promoted early) is not v1's to flag
        st.write("queue", [
            {"id": "cr-500-1", "kind": "coderabbit", "pr": 500, "status": "new",
             "created_at": "2026-12-01T11:00:00Z", "note": "", "legacy": False},
            {"id": "cr-500-2", "kind": "coderabbit", "pr": 500, "status": "new",
             "created_at": "2026-12-01T11:00:00Z", "note": ""},
            {"id": "cr-500-3", "kind": "coderabbit", "pr": 500, "status": "taken",
             "taken_by": "humano", "created_at": "2026-12-01T11:00:00Z", "note": ""}],
            "test:seed")
        self.triage_ok(self.snap())  # the snapshot lists none of them: flagged all the same
        tasks = self.tasks()
        self.assertIs(tasks["cr-500-1"]["legacy"], False)
        self.assertEqual((tasks["cr-500-2"]["legacy"], tasks["cr-500-2"]["stale"]), (True, True))
        self.assertNotIn("legacy", tasks["cr-500-3"], "a task a human took keeps its state")

    def test_the_walkthrough_comment_is_not_a_finding(self):
        self.not_first_run()
        walkthrough = ("<!-- coderabbit-ai-generated:v1 -->\n\n<!-- This is an auto-generated "
                       "comment: summarize by coderabbit.ai -->\n## Walkthrough\n...")
        self.triage_ok(self.snap(conversation=[
            self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z", walkthrough),
            self.comment(2, "coderabbitai[bot]", "2026-12-01T12:10:00Z", "A real finding.")]))
        self.assertEqual(self.ids(), {"cr-500-2"})


class Source(V2):
    """M9: every task says which of the three sources it came from."""

    def test_every_task_carries_its_source(self):
        self.not_first_run()
        st.write("queue", [
            {"id": "crrev-9-1", "kind": "coderabbit", "pr": 9, "status": "done", "path": None},
            {"id": "cr-9-2", "kind": "coderabbit", "pr": 9, "status": "new", "path": "src/a.rs"},
            {"id": "cr-9-3", "kind": "coderabbit", "pr": 9, "status": "new", "path": None},
            {"id": "mt-9-4", "kind": "maintainer", "pr": 9, "status": "new", "path": None}],
            "test:seed")
        self.triage_ok(self.snap(
            inline=[self.comment(1, "coderabbitai[bot]", "2026-12-01T12:10:00Z", path="src/a.rs",
                                 line=1),
                    self.comment(5, "TomasDJo", "2026-12-01T12:10:00Z", path="src/a.rs", line=4)],
            reviews=[self.review(2, "coderabbitai[bot]", "2026-12-01T12:10:00Z", "body")],
            conversation=[self.comment(3, "coderabbitai[bot]", "2026-12-01T12:10:00Z")]))
        source = {tid: t["source"] for tid, t in self.tasks().items()}
        self.assertEqual(source, {"cr-500-1": "inline", "mt-500-5": "inline",
                                  "crrev-500-2": "review", "cr-500-3": "conversation",
                                  "crrev-9-1": "review", "cr-9-2": "inline",
                                  "cr-9-3": "conversation", "mt-9-4": "conversation"},
                         "every task gets it; a v1 one the value rules.task_source infers")


if __name__ == "__main__":
    unittest.main()
