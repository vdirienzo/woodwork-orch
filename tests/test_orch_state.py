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


if __name__ == "__main__":
    unittest.main()
