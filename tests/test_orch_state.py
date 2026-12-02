"""Tests for bin/orch_state.py - the state, by part, for a human and for scripts.

Every test points ORCH_DIR at a TemporaryDirectory: the real state of this machine is never read
and never written. The fixtures are written through bin/state.py, the one writer.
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
ORCH_STATE_PY = ROOT / "bin" / "orch_state.py"

sys.path.insert(0, str(ROOT / "bin"))
import state as st  # noqa: E402  the writer; the fixtures go through it on purpose

EMPTY_HINT = "no state yet: run bin/snapshot.py and bin/adopt.py"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self._saved = {k: os.environ.get(k) for k in ("ORCH_DIR", "WT_DIR", "LOOP_DIR")}
        for key in self._saved:
            os.environ.pop(key, None)
        os.environ["ORCH_DIR"] = str(self.orch)
        os.environ["WT_DIR"] = str(self.tmp / "wt")
        self.addCleanup(self._restore)
        self.assertEqual(Path(st.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- helpers ---------------------------------------------------------------------------
    def run_state(self, *args: str) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["ORCH_DIR"] = str(self.orch)
        self.assertTrue(ORCH_STATE_PY.exists(), f"{ORCH_STATE_PY} must exist")
        return subprocess.run([sys.executable, str(ORCH_STATE_PY), *args],
                              capture_output=True, text=True, env=env, timeout=60)

    def seed(self) -> None:
        st.write("policy", {"SLOTS": 1, "MAX_OPEN_PRS": 6, "E2E_GATE": "before-publish",
                            "CLAIM_MODE": "draft-pr"}, "set:policy")
        st.write("issues", {
            "299": {"number": 299, "title": "Edit and Apply settings: replay end panels, fillers "
                                           "and connector bolts",
                    "labels": ["in progress"], "state": "open", "body_sha256": "a" * 64,
                    "updated_at": "2026-11-30T10:00:00Z",
                    "files": ["src/edit/mod.rs", "src/lib.rs"], "blocked_by": [356, 358],
                    "manifest_bytes": 0,
                    "claim": {"kind": "draft-pr", "pr": 377, "branch": "fix/299-replay-extras"},
                    "verdict": "free", "reads": "free"},
            "305": {"number": 305, "title": "Joinery: by visibility", "labels": [],
                    "state": "open", "body_sha256": "b" * 64,
                    "updated_at": "2026-11-29T10:00:00Z", "files": ["src/joint/mod.rs"],
                    "blocked_by": [], "manifest_bytes": 198,
                    "claim": {"kind": "none", "pr": None, "branch": None},
                    "verdict": "taken", "reads": "claimed"},
        }, "set:issues")
        st.write("prs", {
            "377": {"number": 377, "title": "Cabinet: back rails and bottom rails",
                    "author": "vdirienzo", "head": "fix/306-304-rails", "base": "develop",
                    "draft": False, "sha": "de43cbc1234", "pushed_at": "2026-12-01T09:00:00Z",
                    "files": ["src/cabinet/mod.rs"], "closing_issues": [306, 304], "ours": True,
                    "open_findings": 0, "gate": {"verdict": "green", "sha": "de43cbc1234"},
                    "holds": [304, 306]},
            "379": {"number": 379, "title": "Settings: the finger width", "author": "vdirienzo",
                    "head": "fix/379-finger", "base": "develop", "draft": True,
                    "sha": "05ba41199", "pushed_at": "2026-12-01T10:00:00Z", "files": [],
                    "closing_issues": [379], "ours": True, "open_findings": 3,
                    "gate": {"verdict": "red", "sha": "05ba41199"}, "holds": []},
        }, "set:prs")
        st.write("queue", [
            {"id": "cr-379-2", "kind": "coderabbit", "pr": 379, "issue": None,
             "path": "src/settings/mod.rs", "line": 12, "created_at": "2026-12-01T10:00:00Z",
             "body_sha256": "c" * 64, "source_url": "https://github.com/x/379#c1",
             "status": "new", "note": ""},
            {"id": "m-377-1", "kind": "maintainer", "pr": 377, "issue": None, "path": None,
             "line": None, "created_at": "2026-12-01T09:30:00Z", "body_sha256": "d" * 64,
             "source_url": "https://github.com/x/377#c2", "status": "done", "note": "answered"},
            {"id": "i-299-1", "kind": "question", "pr": None, "issue": 299, "path": None,
             "line": None, "created_at": "2026-12-01T08:30:00Z", "body_sha256": "f" * 64,
             "source_url": "https://github.com/x/299#c3", "status": "done",
             "note": "asked on the issue"},
        ], "set:queue")
        st.write("answers", {"q-377-1": {"id": "q-377-1", "kind": "question", "pr": 377,
                                         "asked_at": "2026-12-01T09:00:00Z",
                                         "question_sha256": "e" * 64, "answer": None,
                                         "answer_at": None}}, "set:answers")
        st.write("slots/1", {"n": 1, "state": "working", "issue": 299,
                             "branch": "fix/299-replay-extras", "node": "implement", "turns": 7,
                             "pid": 4321, "worktree": str(self.tmp / "wt" / "fix-299"),
                             "started_at": "2026-12-01T08:00:00Z",
                             "heartbeat": "2026-12-01T12:00:00Z"}, "set:slot")


class TestEmpty(Base):
    def test_no_state_dir_says_no_state_yet(self) -> None:
        proc = self.run_state()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(EMPTY_HINT, proc.stdout)

    def test_an_empty_state_dir_says_no_state_yet(self) -> None:
        (self.orch / "state").mkdir()
        proc = self.run_state()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(EMPTY_HINT, proc.stdout)
        self.assertEqual([p.name for p in (self.orch / "state").iterdir()], [])

    def test_every_view_survives_an_empty_state(self) -> None:
        for view in ("slots", "prs", "issues", "queue", "history"):
            proc = self.run_state(view)
            self.assertEqual(proc.returncode, 0, f"{view}: {proc.stderr}")
            self.assertIn(EMPTY_HINT, proc.stdout, view)

    def test_json_of_an_empty_state_is_valid_json_with_the_hint(self) -> None:
        proc = self.run_state("--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        value = json.loads(proc.stdout)
        self.assertEqual(value["schema"], 1)
        self.assertEqual(value["note"], EMPTY_HINT)


class TestReads(Base):
    def setUp(self) -> None:
        super().setUp()
        self.seed()

    def test_the_summary_counts_what_the_state_holds(self) -> None:
        proc = self.run_state()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertRegex(out, r"(?m)^orch\s+\S")
        self.assertRegex(out, r"(?m)^slots\s+1\b")
        self.assertRegex(out, r"(?m)^issues\s+2\b")
        self.assertRegex(out, r"(?m)^prs\s+2\b")
        self.assertRegex(out, r"(?m)^queue\s+3 tasks, 1 new")
        self.assertIn("1 parked question", out)
        self.assertIn("#1", out)
        self.assertIn("pid 4321", out)
        self.assertIn("fix/299-replay-extras", out)

    def test_slots_lists_the_slot_and_its_pid(self) -> None:
        proc = self.run_state("slots")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"(?m)^1\s+working\s+299")
        self.assertIn("4321", proc.stdout)
        self.assertIn("implement", proc.stdout)

    def test_prs_shows_the_gate_verdict_of_each(self) -> None:
        proc = self.run_state("prs")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertRegex(out, r"(?m)^#377\s+green\s+ours")
        self.assertRegex(out, r"(?m)^#379\s+red\s+ours")
        self.assertIn("Cabinet: back rails and bottom rails", out)
        self.assertIn("306,304", out)

    def test_issues_shows_verdict_and_reads(self) -> None:
        proc = self.run_state("issues")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertRegex(out, r"(?m)^#299\s+open\s+verdict=free\s+reads=free")
        self.assertRegex(out, r"(?m)^#305\s+open\s+verdict=taken\s+reads=claimed")
        self.assertIn("blocked_by 356,358", out)

    def test_issue_n_is_everything_known_about_one(self) -> None:
        proc = self.run_state("issue", "299")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        self.assertIn("issue #299", out)
        self.assertIn("src/edit/mod.rs", out)
        self.assertRegex(out, r"(?m)^blocked_by\s+356, 358")
        self.assertIn("draft-pr", out)
        self.assertIn("#377", out, "the PR that closes it belongs in the view")
        self.assertIn("i-299-1", out, "a queued task on the issue belongs in the view")
        self.assertIn("4321", out, "the slot holding the issue belongs in the view")

    def test_an_unknown_manifest_is_shown_unknown_not_0(self) -> None:
        issues = json.loads((self.orch / "state" / "issues.json").read_text())
        issues["299"]["manifest_bytes"] = None  # a null delta: the merge-base was not measured
        st.write("issues", issues, "set:issues")
        out = self.run_state("issue", "299").stdout
        self.assertRegex(out, r"(?m)^manifest\s+unknown")
        self.assertNotRegex(out, r"(?m)^manifest\s+0 bytes")

    def test_an_unknown_issue_is_a_real_failure_not_a_usage_error(self) -> None:
        proc = self.run_state("issue", "999")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("999", proc.stderr + proc.stdout)

    def test_queue_shows_the_tasks_and_their_status(self) -> None:
        proc = self.run_state("queue")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"new\s+cr-379-2")
        self.assertIn("m-377-1", proc.stdout)

    def test_history_shows_the_last_n_actions(self) -> None:
        proc = self.run_state("history")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 6, "six writes, six lines")
        self.assertIn("set:issues", proc.stdout)
        one = self.run_state("history", "1")
        self.assertEqual(len(one.stdout.splitlines()), 1)
        self.assertIn("set:slot", one.stdout, "the last write is the slot")

    def test_json_gives_each_view_as_data(self) -> None:
        every = json.loads(self.run_state("--json").stdout)
        self.assertEqual(set(every["issues"]), {"299", "305"})
        self.assertEqual(every["slots"]["1"]["pid"], 4321)

        prs = json.loads(self.run_state("prs", "--json").stdout)
        self.assertEqual(prs["379"]["gate"]["verdict"], "red")

        issues = json.loads(self.run_state("issues", "--json").stdout)
        self.assertEqual(issues["299"]["verdict"], "free")

        one = json.loads(self.run_state("issue", "305", "--json").stdout)
        self.assertEqual(one["manifest_bytes"], 198)

        slots = json.loads(self.run_state("slots", "--json").stdout)
        self.assertEqual(slots["1"]["node"], "implement")

        queue = json.loads(self.run_state("queue", "--json").stdout)
        self.assertEqual(queue[0]["id"], "cr-379-2")

        history = json.loads(self.run_state("history", "2", "--json").stdout)
        self.assertEqual(len(history), 2)
        self.assertIn("action", history[-1])

    def test_json_can_come_before_the_view(self) -> None:
        proc = self.run_state("--json", "prs")
        self.assertEqual(json.loads(proc.stdout)["377"]["ours"], True)


class TestRefusals(Base):
    def test_usage_errors_exit_2(self) -> None:
        self.assertEqual(self.run_state("nope").returncode, 2)
        self.assertEqual(self.run_state("issue").returncode, 2)
        self.assertEqual(self.run_state("issue", "abc").returncode, 2)
        self.assertEqual(self.run_state("history", "abc").returncode, 2)

    def test_help_exits_zero(self) -> None:
        for flag in ("--help", "-h"):
            proc = self.run_state(flag)
            self.assertEqual(proc.returncode, 0, flag)
            self.assertIn("orch_state.py", proc.stdout)

    def test_a_corrupt_concept_is_exit_6_not_a_traceback(self) -> None:
        (self.orch / "state").mkdir(exist_ok=True)
        (self.orch / "state" / "issues.json").write_text("{not json", encoding="utf-8")
        proc = self.run_state()
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertIn("cannot read", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_a_state_path_that_is_a_file_is_exit_6(self) -> None:
        (self.orch / "state").write_text("", encoding="utf-8")
        proc = self.run_state()
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertIn("cannot read", proc.stderr)

    def test_it_never_reads_state_json_directly(self) -> None:
        """A stale artifact must not be believed: the merge is rebuilt from state/."""
        (self.orch / "state").mkdir()
        (self.orch / "state.json").write_text(json.dumps(
            {"schema": 1, "issues": {"9999": {"number": 9999, "title": "not real"}}}),
            encoding="utf-8")
        proc = self.run_state()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(EMPTY_HINT, proc.stdout)
        self.assertNotIn("9999", proc.stdout)
        self.assertNotIn("9999", (self.orch / "state.json").read_text(encoding="utf-8"))


class V2(Base):
    """The v2 views (docs/loop-v2.md §7.3): work items, one item, marks, backoffs, leases."""

    def seed_v2(self) -> None:
        st.write("policy", {"SLOTS": 1, "MAX_OPEN_PRS": 6, "E2E_GATE": "before-publish",
                            "CLAIM_MODE": "draft-pr"}, "set:policy")
        st.write("snapshot", {"schema": 1, "fetched_at": "2026-12-01T18:10:01Z", "issues": [],
                              "prs": []}, "snapshot")
        st.write("work/pr-340", {
            "schema": 1, "key": "pr-340", "kind": "pr", "pr": 340, "issue": 334, "issues": [334],
            "title": "Cut list: only Woodwork's own parts", "branch": "fix/334-cutlist-scope",
            "worktree": "/wt/fix-334", "head": "9d2f1aa" + "0" * 33, "head_tree": "t1",
            "dirty": False, "fork_head": "c1418e0" + "0" * 33, "node": "gate", "visit": 4,
            "node_since": "2026-12-01T19:00:00Z", "rondas": {"fix": 1},
            "round": {"n": 1, "tasks": ["cr-340-1"], "closed_at": None},
            "verdicts": {"fast": {"tree": "t1", "verdict": "green", "sha": "9d2f1aa"},
                         "e2e": {"tree": "t0", "verdict": "red", "sha": "c1418e0"},
                         "review": None},
            "parked": None, "closed": None}, "test:seed")
        st.write("work/issue-259", {
            "schema": 1, "key": "issue-259", "kind": "issue", "pr": None, "issue": 259,
            "issues": [259], "branch": "fix/259-runner-pitch", "head": None, "node": "claimed",
            "visit": 0, "parked": {"reason": "adopted-branch", "wake_on": "human"},
            "closed": None}, "test:seed")
        st.write("work/issue-359", {
            "schema": 1, "key": "issue-359", "kind": "issue", "issue": 359, "node": "close",
            "visit": 0, "closed": {"outcome": "issue-closed", "by": "migrate"}}, "test:seed")
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased",
                             "lease": "L20261201T183012-pr-340-fix-7f3a",
                             "holder": {"subject": "pr-340", "node": "fix", "visit": 3},
                             "pid": None, "heartbeat": "2026-12-01T18:30:12Z",
                             "deadline": "2026-12-01T22:00:00Z"}, "set:slot")
        st.write("slots/2", {"n": 2, "state": "idle", "issue": 262,
                             "branch": "fix/262-sled-drawer", "pid": None}, "set:slot")
        st.write("marks", {"triage": {"snapshot": st.version("snapshot"),  # QA-I-60's format
                                      "at": "2026-12-01T18:12:41Z"},
                           "adopt": {"snapshot": "fetched:2026-12-01T17:00:00Z",
                                     "deps": "absent", "at": "2026-12-01T17:01:00Z"}},
                 "test:seed")
        st.write("backoff", {"github": {"failures": 3, "until": "2099-01-01T00:00:00Z",
                                        "last_error": "gh api 502", "escalated": False},
                             "node:adopt:-": {"failures": 9, "until": None, "escalated": True,
                                              "last_error": "boom"},
                             "node:gate:pr-1": {"failures": 1, "until": "2000-01-01T00:00:00Z",
                                                "escalated": False}}, "test:seed")
        st.write("queue", [
            {"id": "cr-340-1", "kind": "coderabbit", "pr": 340, "status": "taken",
             "taken_by": "pr-340"},
            {"id": "man-fix-pr-340-c1418e0-v3", "kind": "manual", "node": "fix",
             "subject": "pr-340", "status": "new"},
            {"id": "q-pr-340-gate-v4", "kind": "question", "node": "gate", "subject": "pr-340",
             "status": "new"},
            {"id": "q-pr-9-gate-v1", "kind": "question", "subject": "pr-9", "status": "done"}],
            "set:queue")
        st.write("attempts", {"gate:pr-340": {"count": 1, "last_code": 1}}, "test:seed")

    def test_the_work_view_is_one_line_per_item(self) -> None:
        self.seed_v2()
        proc = self.run_state("work")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"(?m)^pr-340\s+gate\s+4\s+9d2f1aa\s+green\s+red\(old\)\s+-")
        self.assertRegex(proc.stdout, r"(?m)^issue-259\s+claimed\s+0\s+-\s+-\s+-\s+adopted-branch")
        self.assertRegex(proc.stdout, r"(?m)^issue-359\s+close.*closed:issue-closed")
        data = json.loads(self.run_state("work", "--json").stdout)
        self.assertEqual(set(data), {"pr-340", "issue-259", "issue-359"})

    def test_the_item_view_is_everything_about_one_item(self) -> None:
        self.seed_v2()
        proc = self.run_state("item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        for text in ("pr-340", "fix/334-cutlist-scope", "gate", "cr-340-1",
                     "man-fix-pr-340-c1418e0-v3", "q-pr-340-gate-v4",
                     "L20261201T183012-pr-340-fix-7f3a", "gate:pr-340"):
            self.assertIn(text, out)
        data = json.loads(self.run_state("item", "pr-340", "--json").stdout)
        self.assertEqual(data["record"]["key"], "pr-340")
        self.assertEqual({t["id"] for t in data["tasks"]},
                         {"cr-340-1", "man-fix-pr-340-c1418e0-v3", "q-pr-340-gate-v4"})
        self.assertEqual(data["lease"]["n"], 1)
        self.assertEqual(self.run_state("item", "pr-999").returncode, 1)
        self.assertEqual(self.run_state("item").returncode, 2)
        self.assertEqual(self.run_state("item", "Not A Key").returncode, 2)

    def test_a_capacity_park_is_automatic_not_a_human_park(self) -> None:
        # REG-3's park (wake_on capacity) ends when a slot frees: no human is waited for
        self.seed_v2()
        rec = st.read("work/pr-340")
        rec["parked"] = {"reason": "escalated:fix", "node": "fix", "wake_on": "capacity",
                         "since": "2026-12-01T19:30:00Z", "task": None, "detail": "no slot"}
        st.write("work/pr-340", rec, "test:seed")
        out = self.run_state().stdout
        self.assertRegex(out, r"(?m)^work\s+2 open: claimed 1, gate 1; parked issue-259; "
                              r"waiting for capacity \(automatic\) pr-340; 1 closed")
        self.assertRegex(self.run_state("work").stdout,
                         r"(?m)^pr-340\s.*escalated:fix \(automatic: capacity\)$")

    def test_marks_say_whether_each_input_is_current(self) -> None:
        self.seed_v2()
        proc = self.run_state("marks")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"(?m)^triage\s.*snapshot current")
        self.assertRegex(proc.stdout, r"(?m)^adopt\s.*snapshot stale")
        data = json.loads(self.run_state("marks", "--json").stdout)
        self.assertEqual(data["triage"]["current"], {"snapshot": True})
        self.assertFalse(data["adopt"]["current"]["snapshot"])

    def test_backoff_shows_the_active_ones(self) -> None:
        self.seed_v2()
        out = self.run_state("backoff").stdout
        self.assertRegex(out, r"(?m)^github\s+failures 3\s+active until 2099-01-01T00:00:00Z")
        self.assertRegex(out, r"(?m)^node:adopt:-\s+failures 9\s+escalated")
        self.assertRegex(out, r"(?m)^node:gate:pr-1\s+failures 1\s+over")

    def test_slots_shows_leases_and_flags_v1_files(self) -> None:
        self.seed_v2()
        out = self.run_state("slots").stdout
        self.assertRegex(out, r"(?m)^1\s+leased\s+L20261201T183012-pr-340-fix-7f3a\s+pr-340/fix")
        self.assertRegex(out, r"(?m)^2\s+idle\s+262.*v1 slot file: run bin/work.py migrate")

    def test_the_summary_adds_the_loop_the_leases_the_items_and_what_waits_for_a_human(self) -> None:
        self.seed_v2()
        (self.orch / "locks").mkdir(exist_ok=True)
        (self.orch / "locks" / "loop-paused").write_text(
            json.dumps({"paused_at": "2026-12-01T19:00:00Z", "mode": "freeze", "by": "x"}))
        out = self.run_state().stdout
        self.assertRegex(out, r"(?m)^loop\s+paused \(freeze\) since 2026-12-01T19:00:00Z")
        self.assertRegex(out, r"(?m)^leases\s+1/1 held: pr-340/fix; 1 v1 slot file")
        self.assertRegex(out, r"(?m)^work\s+2 open: claimed 1, gate 1; parked issue-259; 1 closed")
        self.assertRegex(out, r"(?m)^backoff\s+2 active: github, node:adopt:-")
        self.assertRegex(out, r"(?m)^human\s+1 manual task\(s\), 1 question\(s\) open")
        (self.orch / "locks" / "loop-paused").unlink()
        self.assertRegex(self.run_state().stdout, r"(?m)^loop\s+running")

    def test_the_summary_counts_the_legacy_tasks(self) -> None:
        self.seed_v2()
        queue = json.loads((self.orch / "state" / "queue.json").read_text())
        queue += [{"id": f"cr-9-{n}", "kind": "coderabbit", "pr": 9, "status": "new",
                   "legacy": True, "stale": True} for n in range(3)]
        queue.append({"id": "cr-9-9", "kind": "coderabbit", "pr": 9, "status": "dismissed",
                      "legacy": True})
        st.write("queue", queue, "set:queue")
        out = self.run_state().stdout
        self.assertRegex(out, r"(?m)^legacy\s+3 task\(s\) from before v2")

    def test_the_v2_views_survive_an_empty_state(self) -> None:
        for view in ("work", "marks", "backoff"):
            proc = self.run_state(view)
            self.assertEqual(proc.returncode, 0, f"{view}: {proc.stderr}")
            self.assertIn(EMPTY_HINT, proc.stdout, view)


if __name__ == "__main__":
    unittest.main()
