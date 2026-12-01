#!/usr/bin/env python3
"""Tests for the queue by hand (bin/task.py): a task is closed with a reason, never silently."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ORCH = Path(__file__).resolve().parent.parent
TASK = ORCH / "bin" / "task.py"


class TaskTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "state").mkdir()
        self.queue = [
            {"id": "cr-340-1", "kind": "coderabbit", "pr": 340, "status": "new",
             "path": "src/lib.rs", "line": 2218},
            {"id": "mt-299-2", "kind": "maintainer", "issue": 299, "status": "new"},
        ]
        self.write(self.queue)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, queue):
        (self.dir / "state" / "queue.json").write_text(json.dumps(queue), encoding="utf-8")

    def read(self):
        return json.loads((self.dir / "state" / "queue.json").read_text())

    def call(self, *args):
        return subprocess.run([sys.executable, str(TASK), *args], capture_output=True,
                              text=True, env=dict(os.environ, ORCH_DIR=str(self.dir)))

    def test_list_shows_every_task_and_the_count(self):
        r = self.call("list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cr-340-1", r.stdout)
        self.assertIn("src/lib.rs:2218", r.stdout)
        self.assertIn("2 task(s)", r.stdout)

    def test_list_new_filters(self):
        self.queue[1]["status"] = "done"
        self.write(self.queue)
        r = self.call("list", "--new")
        self.assertIn("cr-340-1", r.stdout)
        self.assertNotIn("mt-299-2", r.stdout)

    def test_done_records_the_status_and_the_note(self):
        r = self.call("done", "cr-340-1", "--note", "fixed in 193a30a")
        self.assertEqual(r.returncode, 0, r.stderr)
        task = {t["id"]: t for t in self.read()}["cr-340-1"]
        self.assertEqual(task["status"], "done")
        self.assertIn("193a30a", task["note"])

    def test_a_dismissal_without_a_reason_is_refused(self):
        r = self.call("dismiss", "cr-340-1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("needs --note", r.stderr)
        self.assertEqual({t["id"]: t for t in self.read()}["cr-340-1"]["status"], "new")

    def test_a_dismissal_with_a_reason_is_recorded(self):
        r = self.call("dismiss", "cr-340-1", "--note", "does not reproduce: the guard exists")
        self.assertEqual(r.returncode, 0, r.stderr)
        task = {t["id"]: t for t in self.read()}["cr-340-1"]
        self.assertEqual(task["status"], "dismissed")
        self.assertIn("does not reproduce", task["note"])

    def test_an_unknown_id_is_not_a_silent_success(self):
        r = self.call("done", "nope")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no task", r.stderr)

    def test_an_unreadable_queue_is_unknown_not_empty(self):
        (self.dir / "state" / "queue.json").write_text("{not json", encoding="utf-8")
        r = self.call("list")
        self.assertEqual(r.returncode, 6)
        self.assertNotIn("0 task(s)", r.stdout)

    def test_show_prints_one_task(self):
        r = self.call("show", "mt-299-2")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["issue"], 299)

    def test_usage_is_exit_2(self):
        self.assertEqual(self.call().returncode, 2)
        self.assertEqual(self.call("take").returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
