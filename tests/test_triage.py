#!/usr/bin/env python3
"""Tests for bin/triage.py - offline, fixtures only, never the real state/."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "triage"
BIN = str(ROOT / "bin")
if BIN not in sys.path:
    sys.path.insert(0, BIN)
import triage  # noqa: E402


class TriageTest(unittest.TestCase):
    def setUp(self):
        self._old_orch = os.environ.get("ORCH_DIR")
        self._old_age = os.environ.get("SNAPSHOT_MAX_AGE_MIN")
        self._tmp = tempfile.TemporaryDirectory()
        self.orch = Path(self._tmp.name)
        os.environ["ORCH_DIR"] = str(self.orch)
        os.environ.pop("SNAPSHOT_MAX_AGE_MIN", None)

    def tearDown(self):
        self._tmp.cleanup()
        if self._old_orch is None:
            os.environ.pop("ORCH_DIR", None)
        else:
            os.environ["ORCH_DIR"] = self._old_orch
        if self._old_age is None:
            os.environ.pop("SNAPSHOT_MAX_AGE_MIN", None)
        else:
            os.environ["SNAPSHOT_MAX_AGE_MIN"] = self._old_age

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

    # -- the seven rules -------------------------------------------------------------------

    def test_a_finding_ten_minutes_after_the_push_is_new_and_before_is_older(self):
        code, out, _ = self.run_triage(FIXTURES / "snapshot.json")
        self.assertEqual(code, 0)
        self.assertIn("cr-101-9001", self.ids())
        self.assertNotIn("cr-101-9002", self.ids())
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
        self.assertEqual(len(first), 7)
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
        self.assertIn("queued: 7 task(s), 7 added", out)


if __name__ == "__main__":
    unittest.main()
