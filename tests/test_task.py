#!/usr/bin/env python3
"""Tests for the queue by hand (bin/task.py): a task is closed with a reason, never silently."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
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


sys.path.insert(0, str(ORCH / "bin"))
import state as st  # noqa: E402


class V2(unittest.TestCase):
    """The fix-round lane's two nodes (take, done: §7.3) and the human's verbs, in a temp ORCH_DIR."""

    HEAD = "c1418e03e4846e62ec3831e981f3e4a8009d7700"
    FORK = "c1418e03e4846e62ec3831e981f3e4a8009d7700"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self._saved = {k: os.environ.get(k) for k in ("ORCH_DIR", "ROUND_TASKS_MAX")}
        for key in self._saved:
            os.environ.pop(key, None)
        os.environ["ORCH_DIR"] = str(self.dir)
        self.addCleanup(self._restore)
        self.assertEqual(Path(st.root()).resolve(), self.dir.resolve())

    def _restore(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def call(self, *args, **env):
        return subprocess.run([sys.executable, str(TASK), *args], capture_output=True, text=True,
                              env=dict(os.environ, ORCH_DIR=str(self.dir), **env), timeout=60)

    def task(self, tid, kind="coderabbit", pr=340, **extra):
        return {"id": tid, "kind": kind, "pr": pr, "issue": None, "path": "src/lib.rs",
                "line": 1, "created_at": "2026-12-01T15:30:46Z", "body_sha256": "x",
                "source_url": f"https://example.test/{tid}", "status": "new", "note": "",
                "stale": False, "legacy": False, "taken_by": None, "taken_at": None,
                "done_sha": None, **extra}

    def item(self, key="pr-340", **extra):
        rec = {"schema": 1, "key": key, "kind": "pr", "pr": 340, "issue": 334, "issues": [334],
               "head": self.HEAD, "fork_head": self.FORK, "fork_expect": self.FORK,
               "node": "waiting", "visit": 0, "round": None, "published": None, "closed": None,
               **extra}
        st.write(f"work/{key}", rec, "test:seed")
        return rec

    def queue(self):
        return {t["id"]: t for t in json.loads((self.dir / "state" / "queue.json").read_text())}

    def rec(self, key="pr-340"):
        return json.loads((self.dir / "state" / "work" / f"{key}.json").read_text())


class Round(V2):
    def test_take_opens_a_round_with_the_items_new_coderabbit_tasks(self):
        self.item()
        st.write("queue", [self.task("cr-340-3", created_at="2026-12-01T16:00:00Z"),
                           self.task("cr-340-1"), self.task("cr-340-2", stale=True),
                           self.task("cr-341-1", pr=341), self.task("cr-340-4", status="done")],
                 "test:seed")
        res = self.call("take", "--item", "pr-340")
        self.assertEqual(res.returncode, 0, res.stderr)
        rnd = self.rec()["round"]
        self.assertEqual(rnd["n"], 1)
        self.assertEqual(rnd["tasks"], ["cr-340-1", "cr-340-3", "cr-340-2"],
                         "rules.task_order: fresh before stale, then the oldest")
        self.assertEqual((rnd["from_head"], rnd["from_fork"]), (self.HEAD, self.FORK))
        self.assertEqual((rnd["outcomes"], rnd["replies"], rnd["closed_at"]), ({}, {}, None))
        q = self.queue()
        for tid in rnd["tasks"]:
            self.assertEqual((q[tid]["status"], q[tid]["taken_by"]), ("taken", "pr-340"))
            self.assertEqual(q[tid]["taken_at"], rnd["taken_at"])
        self.assertEqual(q["cr-341-1"]["status"], "new")
        lines = (self.dir / "history.jsonl").read_text().splitlines()
        again = self.call("take", "--item", "pr-340")
        self.assertEqual(again.returncode, 0, "an open round: nothing to do")
        self.assertEqual((self.dir / "history.jsonl").read_text().splitlines(), lines)

    def test_take_leaves_maintainer_tasks_for_a_human(self):
        self.item()
        st.write("queue", [self.task("mt-340-1", kind="maintainer"),
                           self.task("cr-340-2", legacy=True, stale=True)], "test:seed")
        res = self.call("take", "--item", "pr-340")
        self.assertEqual(res.returncode, 1, "Q2 and B6: nothing a round may take")
        self.assertEqual({t["status"] for t in self.queue().values()}, {"new"})
        self.assertIsNone(self.rec()["round"])

    def test_a_round_takes_at_most_round_tasks_max(self):
        self.item()
        st.write("queue", [self.task(f"cr-340-{n}") for n in range(1, 6)], "test:seed")
        self.assertEqual(self.call("take", "--item", "pr-340", ROUND_TASKS_MAX="2").returncode, 0)
        self.assertEqual(self.rec()["round"]["tasks"], ["cr-340-1", "cr-340-2"])
        st.write("policy", {"ROUND_TASKS_MAX": 3}, "test:seed")  # the recorded policy, no env
        self.item(round=None)
        st.write("queue", [self.task(f"cr-340-{n}") for n in range(1, 6)], "test:seed")
        self.assertEqual(self.call("take", "--item", "pr-340").returncode, 0)
        self.assertEqual(len(self.rec()["round"]["tasks"]), 3)

    def test_take_without_a_measured_head_is_1(self):
        # OB-12: a round without from_head would switch B2's no-progress check off
        self.item(head=None)
        st.write("queue", [self.task("cr-340-1")], "test:seed")
        res = self.call("take", "--item", "pr-340")
        self.assertEqual(res.returncode, 1)
        self.assertIn("measured head", res.stderr)
        self.assertIsNone(self.rec()["round"])
        self.assertEqual(self.queue()["cr-340-1"]["status"], "new")

    def test_take_refuses_an_unknown_or_closed_item(self):
        st.write("queue", [self.task("cr-340-1")], "test:seed")
        self.assertEqual(self.call("take", "--item", "pr-340").returncode, 1)
        self.item(closed={"outcome": "merged"})
        self.assertEqual(self.call("take", "--item", "pr-340").returncode, 1)

    def closing(self, outcomes, published, head_tree="t"):
        self.item(round={"n": 2, "tasks": ["cr-340-1", "cr-340-2", "cr-340-3"],
                         "taken_at": "2026-12-01T19:02:11Z", "from_head": "a" * 40,
                         "from_fork": self.FORK, "outcomes": outcomes, "replies": {},
                         "closed_at": None},
                  published=published, head_tree=head_tree)
        st.write("queue", [self.task(t, status="taken", taken_by="pr-340",
                                     taken_at="2026-12-01T19:02:11Z")
                           for t in ("cr-340-1", "cr-340-2", "cr-340-3")], "test:seed")

    def test_done_closes_the_round(self):
        self.closing({"cr-340-1": {"outcome": "fixed", "note": "", "by": "agent"},
                      "cr-340-2": {"outcome": "dismissed", "note": "does not reproduce",
                                   "by": "agent"},
                      "cr-340-3": {"outcome": "fixed", "note": "and a test", "by": "agent"}},
                     {"sha": "193a30a" + "0" * 33, "tree": "t", "at": "2026-12-01T19:40:00Z",
                      "pr": 340, "mode": "update"})
        res = self.call("done", "--item", "pr-340")
        self.assertEqual(res.returncode, 0, res.stderr)
        q = self.queue()
        self.assertEqual((q["cr-340-1"]["status"], q["cr-340-1"]["note"],
                          q["cr-340-1"]["done_sha"]), ("done", "fixed in 193a30a", "193a30a" + "0" * 33))
        self.assertEqual((q["cr-340-2"]["status"], q["cr-340-2"]["note"]),
                         ("dismissed", "does not reproduce"))
        self.assertEqual(q["cr-340-3"]["note"], "fixed in 193a30a: and a test")
        self.assertIsNotNone(self.rec()["round"]["closed_at"])
        lines = (self.dir / "history.jsonl").read_text().splitlines()
        self.assertEqual(self.call("done", "--item", "pr-340").returncode, 0, "a closed round")
        self.assertEqual((self.dir / "history.jsonl").read_text().splitlines(), lines)

    def test_done_releases_unaddressed_tasks(self):
        self.closing({"cr-340-1": {"outcome": "dismissed", "note": "dup", "by": "agent"}}, None)
        res = self.call("done", "--item", "pr-340")
        self.assertEqual(res.returncode, 0, res.stderr)
        q = self.queue()
        for tid in ("cr-340-2", "cr-340-3"):
            self.assertEqual((q[tid]["status"], q[tid]["taken_by"], q[tid]["taken_at"]),
                             ("new", None, None))
            self.assertEqual(q[tid]["note"], "not addressed in round 2")

    def test_a_fixed_task_needs_this_rounds_publication_of_the_current_tree(self):
        # M-1 (rules.published_for_round): made after the round was taken AND of the tree the
        # item has now - a tree that moved since (a revert, another commit) was not published
        fixed = {"cr-340-1": {"outcome": "fixed", "note": "", "by": "agent"}}
        published = {"sha": "b" * 40, "tree": "t-old", "at": "2026-12-01T19:40:00Z"}
        self.closing(fixed, published, head_tree="t-new")
        res = self.call("done", "--item", "pr-340")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(self.queue()["cr-340-1"]["status"], "taken")
        self.assertIsNone(self.rec()["round"]["closed_at"])
        self.closing(fixed, published, head_tree="t-old")
        self.assertEqual(self.call("done", "--item", "pr-340").returncode, 0)
        self.assertEqual(self.queue()["cr-340-1"]["done_sha"], "b" * 40)

    def test_take_refuses_when_the_fork_moved_since_the_decision(self):
        # NR-1: take re-checks, inside its transaction, what the engine checked when it decided:
        # the measured head, W:fork_head and W:fork_expect all equal - else exit 1, nothing
        # taken; it never vouches (fork_expect is never written to another value)
        theirs = "e" * 40
        for moved in ({"fork_head": theirs}, {"fork_expect": theirs}, {"fork_expect": None},
                      {"head": theirs}):
            self.item(**moved)
            st.write("queue", [self.task("cr-340-1")], "test:seed")
            before = (self.rec(), self.queue())
            res = self.call("take", "--item", "pr-340")
            self.assertEqual(res.returncode, 1, moved)
            self.assertIn("nothing taken", res.stderr)
            self.assertEqual((self.rec(), self.queue()), before, f"{moved}: nothing changed")
        self.item()
        self.assertEqual(self.call("take", "--item", "pr-340").returncode, 0)
        rec = self.rec()
        self.assertEqual((rec["fork_expect"], rec["round"]["from_fork"]), (self.FORK, self.FORK))

    def test_take_records_the_tree_the_round_started_from(self):
        # M-1 (v2.3): a fix that returns the branch to this tree is no progress (rules)
        self.item(head_tree="f" * 40)
        st.write("queue", [self.task("cr-340-1")], "test:seed")
        self.assertEqual(self.call("take", "--item", "pr-340").returncode, 0)
        self.assertEqual(self.rec()["round"]["from_tree"], "f" * 40)

    def test_a_fixed_task_needs_a_publication_made_after_the_round_was_taken(self):
        fixed = {"cr-340-1": {"outcome": "fixed", "note": "", "by": "agent"}}
        self.closing(fixed, {"sha": "b" * 40, "at": "2026-12-01T18:00:00Z"})  # an older push
        self.assertEqual(self.call("done", "--item", "pr-340").returncode, 1)
        self.assertEqual(self.queue()["cr-340-1"]["status"], "taken")
        self.assertIsNone(self.rec()["round"]["closed_at"])


class Human(V2):
    def test_take_by_a_human_records_humano_and_release_gives_it_back(self):
        st.write("queue", [self.task("cr-340-1"), self.task("cr-340-2", status="taken",
                                                            taken_by="pr-340")], "test:seed")
        self.assertEqual(self.call("take", "cr-340-1").returncode, 0)
        task = self.queue()["cr-340-1"]
        self.assertEqual((task["status"], task["taken_by"]), ("taken", "humano"))
        self.assertRegex(task["taken_at"], r"^\d{4}-")
        self.assertEqual(self.call("take", "cr-340-2").returncode, 1, "a round holds it")
        self.assertEqual(self.call("release", "cr-340-1").returncode, 0)
        task = self.queue()["cr-340-1"]
        self.assertEqual((task["status"], task["taken_by"], task["taken_at"]), ("new", None, None))
        self.assertEqual(self.call("release", "cr-340-1").returncode, 1, "not taken")

    def test_list_shows_the_new_fields_and_filters_by_kind(self):
        st.write("queue", [self.task("cr-340-1", stale=True, status="taken", taken_by="pr-340",
                                     source="inline"),
                           self.task("mt-340-2", kind="maintainer"),
                           {"id": "man-fix-pr-340-c1418e0-v3", "kind": "manual", "node": "fix",
                            "subject": "pr-340", "status": "new", "pr": 340}], "test:seed")
        out = self.call("list").stdout
        self.assertRegex(out, r"cr-340-1\s+taken.*inline.*stale.*by pr-340")
        self.assertIn("man-fix-pr-340-c1418e0-v3", out)
        only = self.call("list", "--kind", "maintainer").stdout
        self.assertIn("mt-340-2", only)
        self.assertNotIn("cr-340-1", only)

    def test_a_stale_manual_task_can_be_dismissed_a_current_one_cannot(self):
        # RN-3: the item moved past the task's visit: nothing will ever record it
        self.item(node="brief", visit=3)
        st.write("queue", [
            {"id": "man-fix-pr-340-c1418e0-v3", "kind": "manual", "node": "fix",
             "subject": "pr-340", "visit": 3, "status": "new", "note": ""},
            {"id": "man-fix-pr-340-c1418e0-v4", "kind": "manual", "node": "fix",
             "subject": "pr-340", "visit": 4, "status": "new", "note": ""}], "test:seed")
        stale = self.call("dismiss", "man-fix-pr-340-c1418e0-v3", "--note", "the item moved")
        self.assertEqual(stale.returncode, 0, stale.stderr)
        current = self.call("dismiss", "man-fix-pr-340-c1418e0-v4", "--note", "no")
        self.assertEqual(current.returncode, 1, "the item still waits on it")
        q = self.queue()
        self.assertEqual((q["man-fix-pr-340-c1418e0-v3"]["status"],
                          q["man-fix-pr-340-c1418e0-v4"]["status"]), ("dismissed", "new"))
        self.assertEqual(self.call("done", "man-fix-pr-340-c1418e0-v4").returncode, 1)

    def test_a_manual_task_is_closed_by_the_runner_not_by_hand(self):
        st.write("queue", [{"id": "man-fix-pr-340-c1418e0-v3", "kind": "manual", "node": "fix",
                            "subject": "pr-340", "status": "new", "note": "",
                            "record": "python3 bin/work.py record pr-340 fix --status DONE"}],
                 "test:seed")
        for verb in (("done", "man-fix-pr-340-c1418e0-v3"),
                     ("dismiss", "man-fix-pr-340-c1418e0-v3", "--note", "no")):
            res = self.call(*verb)
            self.assertEqual(res.returncode, 1, verb)
            self.assertIn("work.py", res.stderr)
        self.assertEqual(self.queue()["man-fix-pr-340-c1418e0-v3"]["status"], "new")


class Promote(V2):
    """B6: a legacy task is for a human until promoted; then a round may take it."""

    def test_promote_clears_legacy_and_list_legacy_shows_them(self):
        st.write("queue", [self.task("cr-340-1", legacy=True, stale=True),
                           self.task("cr-340-2"),
                           {k: v for k, v in self.task("cr-340-3").items() if k != "legacy"}],
                 "test:seed")
        listed = self.call("list", "--legacy")
        self.assertIn("cr-340-1", listed.stdout)
        self.assertNotIn("cr-340-2", listed.stdout)
        self.assertIn("1 task(s)", listed.stdout)
        res = self.call("promote", "cr-340-1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(self.queue()["cr-340-1"]["legacy"])
        actions = [json.loads(x)["action"] for x in
                   (self.dir / "history.jsonl").read_text().splitlines()]
        self.assertIn("task:promote", actions)
        before = (self.dir / "state" / "queue.json").read_bytes()
        lines = (self.dir / "history.jsonl").read_text().splitlines()
        for tid in ("cr-340-1", "cr-340-2", "cr-340-3"):   # not legacy (any more): no change
            self.assertEqual(self.call("promote", tid).returncode, 0, tid)
        self.assertEqual((self.dir / "state" / "queue.json").read_bytes(), before)
        self.assertEqual((self.dir / "history.jsonl").read_text().splitlines(), lines)
        self.assertNotIn("legacy", self.queue()["cr-340-3"])
        self.assertEqual(self.call("promote", "nope").returncode, 1)
        self.assertEqual(self.call("list", "--legacy").stdout.strip(), "0 task(s)")


class Locking(V2):
    """F34: every status change is a read-modify-write under the state lock."""

    def test_a_done_during_triage_is_not_lost(self):
        import contextlib
        import io
        import unittest.mock
        import triage
        fixture = ORCH / "tests" / "fixtures" / "triage" / "snapshot.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(triage.main(["--snapshot", str(fixture)]), 0)
        # the next snapshot brings one more finding, so this triage run has something to write
        snap = json.loads(fixture.read_text(encoding="utf-8"))
        snap["issue_comments"]["101"].append({
            "id": 9202, "author": "coderabbitai[bot]", "created_at": "2026-12-01T12:45:00Z",
            "body": "One more finding.", "body_sha256": "dummy",
            "url": "https://example.test/101/9202"})
        newer = self.dir / "snapshot-2.json"
        newer.write_text(json.dumps(snap), encoding="utf-8")
        real = triage.state.transaction

        @contextlib.contextmanager
        def a_human_closes_a_task_first(action="tx", **fields):
            # OB-6 (QA's probe): the `done` lands after any unlocked read, right before triage
            # takes the lock - only a queue read UNDER the lock sees it
            if action == "triage":
                done = self.call("done", "cr-101-9001", "--note", "fixed by hand")
                self.assertEqual(done.returncode, 0, done.stderr)
            with real(action, **fields) as tx:
                yield tx
        with unittest.mock.patch.object(triage.state, "transaction", a_human_closes_a_task_first), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(triage.main(["--snapshot", str(newer)]), 0)
        queue = self.queue()
        self.assertIn("cr-101-9202", queue, "triage wrote its merge")
        task = queue["cr-101-9001"]
        self.assertEqual((task["status"], task["note"]), ("done", "fixed by hand"))

    def test_two_humans_closing_two_tasks_lose_nothing(self):
        st.write("queue", [self.task("cr-340-1"), self.task("cr-340-2")], "test:seed")
        env = dict(os.environ, ORCH_DIR=str(self.dir))
        # the test itself holds the lock while the two humans start: the M15 guard is for the
        # loop's code, so it is switched off for this block only
        with unittest.mock.patch.dict(os.environ, {"ORCH_LOCK_GUARD": "0"}), \
                st.transaction("test:hold-the-lock"):
            procs = [subprocess.Popen([sys.executable, str(TASK), "done", tid, "--note", "x"],
                                      env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
                     for tid in ("cr-340-1", "cr-340-2")]
            time.sleep(0.5)  # both have started and wait for the lock
        self.assertEqual([p.wait(timeout=30) for p in procs], [0, 0])
        self.assertEqual({t["status"] for t in self.queue().values()}, {"done"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
