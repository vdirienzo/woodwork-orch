#!/usr/bin/env python3
"""Tests for the agent wrapper (bin/agent_run.py, docs/loop-v2.md §7.2, §6.6, §3.1).

Findings: F30 (the result carries the MEASURED head, the text's sha is a cross-check), F21 (a
heartbeat, and a result for every run), F33 (the wrapper leads its own group), and the v2.1
rules: M13 (dirty is rules.DIRTY_ARGV), M15 (nothing slow under the state lock: the audit hook of
bin/state.py would raise), the SIGTERM rule (the handler raises; the unwinding path writes).

Every test has its own ORCH_DIR (asserted in setUp), a synthetic worktree whose `fork` remote is a
bare repo under the temp dir, and a lease taken through the real bin/lease.py. The agent is a
runner injected into the real dispatch (in-process tests, `leader=False`: no group signal), or a
stub AGENT_BIN script run by a bin/agent_run.py started in a session of its own (the process
tests, which kill only the pids they recorded, after checking their start time). No network, no
real agent, no real state.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
AGENT_RUN = ROOT / "bin" / "agent_run.py"
sys.path.insert(0, str(ROOT / "bin"))
import agent_run  # noqa: E402  the module under test
import lease  # noqa: E402
import rules  # noqa: E402
import state  # noqa: E402

KNOBS = ("ORCH_DIR", "AGENT_BIN", "DISPATCH_NUDGES", "AGENT_TURN_TIMEOUT_S", "AGENT_KILL_GRACE_S",
         "LEASE_HEARTBEAT_S", "LEASE_TTL_S", "LEASE_BIND_S", "FORK_REMOTE", "CARGO_TARGET_DIR",
         "MODEL_IMPLEMENT", "MODEL_FIX", "FETCH_TIMEOUT_S", "SLOTS", "STUB_MODE", "STUB_DIR",
         "GIT_SSH_COMMAND")
BRANCH = "fix/340-thing"


def git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return env


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env=git_env(), check=True).stdout.strip()


def events(*objs) -> str:
    return "\n".join(json.dumps(o) for o in objs) + "\n"


def text_ev(text: str, session: str = "ses_a") -> dict:
    return {"type": "text", "timestamp": 1764611640000, "sessionID": session,
            "part": {"id": "prt_1", "sessionID": session, "messageID": "msg_1", "type": "text",
                     "text": text}}


def says(text: str, session: str = "ses_a"):
    """A turn of the fake agent: it only writes `text`."""
    return lambda cwd: (0, events(text_ev(text, session)))


def commits_then_says(text: str):
    """A turn that commits a change first; `{sha}` in text becomes the new short head."""
    def turn(cwd: Path):
        (cwd / "fix.txt").write_text("the fix\n", encoding="utf-8")
        git(cwd, "add", "-A")
        git(cwd, "commit", "-qm", "Cut list: the fix (cr-340-1)")
        return 0, events(text_ev(text.format(sha=git(cwd, "rev-parse", "--short=7", "HEAD"))))
    return turn


def start_time(pid: int) -> int | None:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def alive(pid: int) -> bool:
    try:
        st = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return st not in ("Z", "X")


def proc_state(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return None


def wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        saved = {k: os.environ.get(k) for k in KNOBS}
        for key in KNOBS:
            os.environ.pop(key, None)
        self.addCleanup(self._restore, saved)
        os.environ["ORCH_DIR"] = str(self.orch)
        os.environ["LEASE_HEARTBEAT_S"] = "0.05"
        # A test that writes the orchestrator's real state is worse than no test at all.
        self.assertEqual(Path(state.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        # the fork (a bare repo) and the PR's worktree, its branch pushed there
        self.fork = self.tmp / "fork.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "develop", str(self.fork)],
                       check=True, env=git_env())
        self.wt = self.tmp / "wt"
        subprocess.run(["git", "init", "-q", "-b", "develop", str(self.wt)], check=True,
                       env=git_env())
        (self.wt / "a.txt").write_text("one\n", encoding="utf-8")
        (self.wt / ".gitignore").write_text("target/\n", encoding="utf-8")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "base")
        git(self.wt, "checkout", "-qb", BRANCH)
        (self.wt / "a.txt").write_text("two\n", encoding="utf-8")
        git(self.wt, "commit", "-qam", "Cut list: the PR's own commit (#334)")
        git(self.wt, "remote", "add", "fork", str(self.fork))
        git(self.wt, "push", "-q", "fork", BRANCH)
        self.head0 = git(self.wt, "rev-parse", "HEAD")
        # the item, its brief, the prompt, and the lease the runner acquired
        self.record = {"schema": 1, "key": "pr-340", "kind": "pr", "pr": 340, "issue": 334,
                       "branch": BRANCH, "worktree": str(self.wt), "node": "brief", "visit": 2,
                       "round": {"n": 1, "tasks": ["cr-340-1", "cr-340-2"],
                                 "from_head": self.head0, "closed_at": None}}
        state.write("work/pr-340", self.record, "test:seed")
        self.brief = self.orch / "briefs" / "work" / "pr-340" / "r1-fix.md"
        self.brief.parent.mkdir(parents=True)
        self.brief.write_text("the brief\n", encoding="utf-8")
        self.prompt = self.tmp / "fix.md"
        self.prompt.write_text("the prompt\n", encoding="utf-8")
        self.L = lease.acquire("pr-340", "fix", 1, 3600, visit=3)["lease"]

    @staticmethod
    def _restore(saved: dict) -> None:
        for key, value in saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value

    def args(self, **over) -> list[str]:
        a = {"--lease": self.L, "--item": "pr-340", "--node": "fix", "--visit": "3",
             "--worktree": str(self.wt), "--branch": BRANCH,
             "--brief": "briefs/work/pr-340/r1-fix.md", "--prompt": str(self.prompt),
             "--model": "prov/model", "--timeout": "60", "--nudges": "1",
             "--target-dir": str(self.orch / "targets" / "slot-1"), "--fork-remote": "fork"}
        a.update(over)
        return [x for k, v in a.items() if v is not None for x in (k, v)]

    def agent(self, *turns):
        """A runner for the real dispatch: turn i answers call i; one call too many fails."""
        left, calls = list(turns), []

        def run(argv, cwd, timeout):
            calls.append(list(argv))
            if not left:
                raise AssertionError(f"call {len(calls)} was not expected")
            return left.pop(0)(Path(cwd))

        return run, calls

    def main(self, argv=None, runner=None, **kw) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                code = agent_run.main(self.args() if argv is None else argv, runner=runner,
                                      leader=False, **kw)
            except SystemExit as exc:     # a usage error
                code = exc.code
        return code, err.getvalue()

    def pause(self, mode: str | None) -> None:
        """locks/loop-paused as loop_pause.sh writes it (mode None: a marker that names none)."""
        marker = self.orch / "locks" / "loop-paused"
        marker.parent.mkdir(parents=True, exist_ok=True)
        doc = {"paused_at": "2026-12-01T00:00:00Z", "by": "test"}
        if mode is not None:
            doc["mode"] = mode
        marker.write_text(json.dumps(doc), encoding="utf-8")

    def reports(self) -> Path:
        path = self.orch / "reports" / "work" / "pr-340"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def stub(self) -> Path:
        stub = self.tmp / "agent"
        stub.write_text(STUB.format(python=sys.executable), encoding="utf-8")
        stub.chmod(0o755)
        return stub

    def slow_fork(self, seconds: float) -> dict:
        """The fork's remote becomes ssh://qa.invalid, answered by a local GIT_SSH_COMMAND stub
        that records its pid, touches in-ls-remote, sleeps, and fails (no network)."""
        git(self.wt, "remote", "set-url", "fork", "ssh://qa.invalid/fork.git")
        ssh = self.tmp / "ssh-stub"
        # git runs it twice (a `-G` probe, then the connection); each one records its pid and
        # start time, then BECOMES the sleep (exec), so a recorded pid is the whole stub
        ssh.write_text(f"#!/bin/sh\necho \"$$ $(cut -d' ' -f22 /proc/$$/stat)\" >> "
                       f"{self.tmp / 'ssh.pids'}\ntouch {self.tmp / 'in-ls-remote'}\n"
                       f"exec sleep {seconds}\n", encoding="utf-8")
        ssh.chmod(0o755)
        self.addCleanup(self.kill_ssh_stubs)
        return {"GIT_SSH_COMMAND": str(ssh)}

    def served_fork(self, delay: float) -> dict:
        """The fork's remote becomes ssh://qa.invalid, answered by a GIT_SSH_COMMAND stub that
        refuses git's -G probe, touches in-ls-remote, waits `delay` seconds and then serves the
        real bare fork (git upload-pack): a slow fork read that succeeds."""
        git(self.wt, "remote", "set-url", "fork", "ssh://qa.invalid/fork.git")
        ssh = self.tmp / "ssh-stub"
        ssh.write_text(f"#!/bin/sh\ncase \"$1\" in -G) exit 255;; esac\n"
                       f"echo \"$$ $(cut -d' ' -f22 /proc/$$/stat)\" >> {self.tmp / 'ssh.pids'}\n"
                       f"touch {self.tmp / 'in-ls-remote'}\nsleep {delay}\n"
                       f"exec git upload-pack {self.fork}\n", encoding="utf-8")
        ssh.chmod(0o755)
        self.addCleanup(self.kill_ssh_stubs)
        return {"GIT_SSH_COMMAND": str(ssh)}

    def ssh_stubs(self) -> list[tuple[int, int]]:
        path = self.tmp / "ssh.pids"
        lines = path.read_text(encoding="utf-8").split("\n") if path.exists() else []
        return [(int(a), int(b)) for a, b in (ln.split() for ln in lines if ln.strip())]

    def kill_ssh_stubs(self) -> None:
        for pid, start in self.ssh_stubs():      # only while it is still that very process
            if start_time(pid) == start:
                os.kill(pid, signal.SIGKILL)

    def spawn(self, mode: str, argv: list[str] | None = None, **extra) -> subprocess.Popen:
        env = dict(os.environ, AGENT_BIN=str(self.stub()), STUB_MODE=mode, STUB_DIR=str(self.tmp),
                   AGENT_KILL_GRACE_S="1", LEASE_HEARTBEAT_S="0.2", **extra)
        log = open(self.tmp / "wrapper.log", "w", encoding="utf-8")
        self.addCleanup(log.close)
        proc = subprocess.Popen([sys.executable, str(AGENT_RUN), *(argv or self.args())],
                                cwd=str(self.orch), env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)

        def reap():
            if proc.poll() is None:           # our own child
                proc.kill()
                proc.wait(timeout=10)
        self.addCleanup(reap)
        return proc

    def track(self, pidfile: Path) -> int:
        """The pid a stub recorded; killed on cleanup only while it is still that process."""
        self.assertTrue(wait_for(pidfile.exists), f"{pidfile} never appeared")
        pid = int(pidfile.read_text(encoding="utf-8"))
        start = start_time(pid)

        def kill():
            if start is not None and start_time(pid) == start:
                os.kill(pid, signal.SIGKILL)
        self.addCleanup(kill)
        return pid

    def log(self) -> str:
        return (self.tmp / "wrapper.log").read_text(encoding="utf-8")

    def result(self, lease_id: str | None = None) -> dict | None:
        return state.read(f"results/{lease_id or self.L}")

    def slot(self, n: int = 1) -> dict:
        return state.read(f"slots/{n}")


class Result(Base):
    def test_the_result_carries_the_measured_head(self):
        # F30: the text claims a sha (and a CodeRabbit id that looks like one); the result holds
        # what git says the head IS, and flags the claim that does not match it.
        run, calls = self.agent(commits_then_says(
            "Fixed cr-340-4756532939, commit deadbee\ntask cr-340-1: fixed\n"
            "task cr-340-2: dismissed: docs/dev/cutlist.md defines it\nstatus: DONE"))
        code, _ = self.main(runner=run)
        head = git(self.wt, "rev-parse", "HEAD")
        r = self.result()
        self.assertEqual(code, 0)
        self.assertEqual(r["head"], head)
        self.assertEqual(r["tree"], git(self.wt, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(r["head_before"], self.head0)
        self.assertTrue(r["progress"])
        self.assertFalse(r["dirty"])
        self.assertEqual(r["sha_claimed"], "deadbee")
        self.assertTrue(r["sha_mismatch"])
        self.assertEqual((r["status"], r["exit"], r["kind"], r["subject"], r["node"], r["visit"]),
                         ("DONE", 0, "agent", "pr-340", "fix", 3))
        self.assertEqual(len(calls), 1)

    def test_a_claim_that_matches_the_head_is_no_mismatch(self):
        run, _ = self.agent(commits_then_says("commit {sha}\ntask cr-340-1: fixed\n"
                                              "task cr-340-2: fixed\nstatus: DONE"))
        self.main(runner=run)
        r = self.result()
        self.assertEqual(r["sha_claimed"], r["head"][:7])
        self.assertFalse(r["sha_mismatch"])

    def test_an_all_digit_head_claimed_on_the_commit_line_is_no_mismatch(self):
        # QA-I-08, made deterministic: the 3.7% case on every run. The measured head is all digits
        # and the agent claims it on its commit line.
        head = "9879302" + "1" * 33
        real = agent_run.measure

        def measured(*args, **kw):
            return {**real(*args, **kw), "head": head}
        run, _ = self.agent(says("commit 9879302\ntask cr-340-1: fixed\ntask cr-340-2: fixed\n"
                                 "status: DONE"))
        with mock.patch.object(agent_run, "measure", measured):
            self.main(runner=run)
        r = self.result()
        self.assertEqual((r["head"], r["sha_claimed"], r["sha_mismatch"]), (head, "9879302", False))

    def test_the_result_has_the_keys_of_section_1_3(self):
        run, _ = self.agent(says("status: DONE"))
        self.main(runner=run)
        self.assertEqual(set(self.result()), {
            "schema", "lease", "kind", "subject", "node", "visit", "started_at", "ended_at",
            "exit", "status", "status_line", "error", "error_kind", "session", "turns", "model",
            "head_before", "head", "tree", "progress", "dirty", "fork_head", "fork_read",
            "sha_claimed", "sha_mismatch", "tasks", "verdict", "report", "log", "consumed_at",
            "refused"})
        self.assertIsNone(self.result()["refused"])

    def test_a_branch_switched_by_the_agent_is_6(self):
        # AG-2 (M11 broken by the agent): a DONE committed on another branch is not this item's.
        def elsewhere(cwd):
            git(cwd, "checkout", "-qb", "scratch/other")
            (cwd / "fix.txt").write_text("the fix\n", encoding="utf-8")
            git(cwd, "add", "-A")
            git(cwd, "commit", "-qm", "fix on the wrong branch")
            return 0, events(text_ev("task cr-340-1: fixed\ntask cr-340-2: fixed\nstatus: DONE"))
        run, _ = self.agent(elsewhere)
        code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual((code, r["exit"], r["status"], r["tasks"]), (6, 6, None, {}))
        self.assertIn("scratch/other", r["error"])

    def test_an_untracked_file_is_dirty(self):
        # M13: rules.DIRTY_ARGV, untracked files count.
        def scratch(cwd):
            (cwd / "notes.txt").write_text("scratch\n", encoding="utf-8")
            return 0, events(text_ev("status: DONE"))
        run, _ = self.agent(scratch)
        self.main(runner=run)
        self.assertTrue(self.result()["dirty"])

    def test_an_ignored_file_is_not_dirty(self):
        def build(cwd):
            (cwd / "target").mkdir()
            (cwd / "target" / "out.bin").write_text("x", encoding="utf-8")
            return 0, events(text_ev("status: DONE"))
        run, _ = self.agent(build)
        self.main(runner=run)
        self.assertFalse(self.result()["dirty"])

    def test_the_fork_head_is_read_from_the_fork(self):
        # the agent committed and did not push: the fork still holds the PR's head
        run, _ = self.agent(commits_then_says("status: DONE"))
        self.main(runner=run)
        r = self.result()
        self.assertTrue(r["fork_read"])
        self.assertEqual(r["fork_head"], self.head0)
        self.assertNotEqual(r["head"], r["fork_head"])

    def test_the_fork_head_is_exactly_the_branch_ref(self):
        # N14: ls-remote matches a suffix, so refs/heads/a/<branch> could answer for <branch>.
        for prefix in ("a/", "z/"):
            git(self.wt, "branch", prefix + BRANCH, "develop")
            git(self.wt, "push", "-q", "fork", prefix + BRANCH)
        run, _ = self.agent(says("status: DONE"))
        self.main(runner=run)
        self.assertEqual(self.result()["fork_head"], self.head0)

    def test_a_fork_that_cannot_be_read_is_fork_read_false(self):
        git(self.wt, "remote", "set-url", "fork", str(self.tmp / "no-such-fork.git"))
        run, _ = self.agent(says("status: DONE"))
        code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual(code, 0)
        self.assertEqual((r["fork_read"], r["fork_head"]), (False, None))

    def test_a_trailing_period_after_fixed_is_read(self):
        table = [
            ("task cr-340-1: fixed.", {"cr-340-1": {"outcome": "fixed", "note": ""}}),
            ("task cr-340-1: dismissed: docs/dev/cutlist.md defines it.",
             {"cr-340-1": {"outcome": "dismissed", "note": "docs/dev/cutlist.md defines it"}}),
            ("  task cr-340-1:  fixed .  ", {"cr-340-1": {"outcome": "fixed", "note": ""}}),
            ("task cr-340-1: dismissed: the cap is 1.5 mm.",
             {"cr-340-1": {"outcome": "dismissed", "note": "the cap is 1.5 mm"}}),
            ("task cr-340-1: dismissed: .", {}),          # a period is no reason
            ("task cr-340-1: fixed..", {}),               # strict otherwise
            ("task cr-340-1: fixedly", {}),
            ("- task cr-340-1: fixed.", {}),
        ]
        for text, want in table:
            with self.subTest(text=text):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(agent_run.task_outcomes(text), want)

    def test_task_outcomes_are_read_from_the_final_text(self):
        run, _ = self.agent(says(
            "task cr-340-1: dismissed: first thought\n"
            "summary\n"
            "  task cr-340-1: fixed\n"
            "task cr-340-2: dismissed: docs/dev/cutlist.md (Hardware) defines this name\n"
            "task cr-340-9: dismissed\n"
            "status: DONE"))
        self.main(runner=run)
        self.assertEqual(self.result()["tasks"], {
            "cr-340-1": {"outcome": "fixed", "note": ""},
            "cr-340-2": {"outcome": "dismissed",
                         "note": "docs/dev/cutlist.md (Hardware) defines this name"}})

    def test_the_review_verdict(self):
        table = [("VERDICT: spec ✅, quality approved", "green"),
                 ("VERDICT: spec ❌, quality approved", "red"),
                 ("`VERDICT: spec ✅, quality not approved`", "red"),
                 ("no verdict line", None)]
        for i, (line, want) in enumerate(table):
            with self.subTest(line=line):
                lease.release(self.L, "test")
                lid = lease.acquire("pr-340", "review", 1, 3600, visit=3 + i)["lease"]
                run, _ = self.agent(says(f"{line}\nstatus: DONE"))
                self.main(self.args(**{"--lease": lid, "--node": "review",
                                       "--visit": str(3 + i)}), runner=run)
                self.assertEqual(self.result(lid)["verdict"], want)
                self.L = lid

    def test_the_report_path_carries_the_visit(self):
        # Minor 21: the agent writes the path the brief names; the run files it under its visit,
        # so the second fix of a round never overwrites the first one's report.
        def writes(cwd):
            (self.reports() / "r1-fix.md").write_text("the report\n", encoding="utf-8")
            return 0, events(text_ev("status: DONE"))
        run, _ = self.agent(writes)
        self.main(runner=run)
        base = self.reports()
        self.assertEqual(self.result()["report"], "reports/work/pr-340/r1-fix-v3.md")
        self.assertEqual((base / "r1-fix-v3.md").read_text(encoding="utf-8"), "the report\n")
        self.assertFalse((base / "r1-fix.md").exists())

    def test_an_orphan_report_is_never_attributed_to_the_run(self):
        base = self.reports()
        (base / "r1-fix.md").write_text("a crashed run's report\n", encoding="utf-8")
        run, _ = self.agent(says("status: DONE"))           # this run writes no report
        self.main(runner=run)
        self.assertIsNone(self.result()["report"])
        orphans = sorted(p.name for p in base.glob("r1-fix-orphan-*.md"))
        self.assertEqual(len(orphans), 1, orphans)
        self.assertRegex(orphans[0], r"^r1-fix-orphan-\d{8}T\d{6}\.md$")
        self.assertEqual((base / orphans[0]).read_text(encoding="utf-8"),
                         "a crashed run's report\n")
        self.assertFalse((base / "r1-fix.md").exists())    # moved, nothing deleted

    def test_every_report_name_comes_from_rules_report_path(self):
        # v2.2: the brief's name, the visit's name and the orphan's name are rules.report_path's.
        real, calls = rules.report_path, []

        def spy(*a, **kw):
            calls.append((a, kw))
            return real(*a, **kw)

        base = self.reports()
        (base / "r1-fix.md").write_text("a crashed run's report\n", encoding="utf-8")

        def writes(cwd):
            (base / "r1-fix.md").write_text("the report\n", encoding="utf-8")
            return 0, events(text_ev("status: DONE"))
        run, _ = self.agent(writes)
        with mock.patch.object(rules, "report_path", spy):
            self.main(runner=run)
        forms = set()
        for a, kw in calls:
            self.assertEqual((Path(a[0]), a[1], a[2]), (base, 1, "fix"))
            visit = a[3] if len(a) > 3 else kw.get("visit")
            forms.add("orphan" if kw.get("orphan_at") is not None else
                      "visit" if visit is not None else "brief")
        self.assertEqual(forms, {"brief", "visit", "orphan"})
        self.assertEqual(self.result()["report"], "reports/work/pr-340/r1-fix-v3.md")

    def test_a_report_of_the_same_visit_is_never_overwritten(self):
        # a retry of the same visit (after a backoff) files its report beside the first one's
        base = self.reports()
        (base / "r1-fix-v3.md").write_text("the first attempt\n", encoding="utf-8")

        def writes(cwd):
            (base / "r1-fix.md").write_text("the second attempt\n", encoding="utf-8")
            return 0, events(text_ev("status: DONE"))
        run, _ = self.agent(writes)
        self.main(runner=run)
        self.assertEqual(self.result()["report"], "reports/work/pr-340/r1-fix-v3-2.md")
        self.assertEqual((base / "r1-fix-v3.md").read_text(encoding="utf-8"),
                         "the first attempt\n")
        self.assertEqual((base / "r1-fix-v3-2.md").read_text(encoding="utf-8"),
                         "the second attempt\n")

    def test_no_report_is_null(self):
        run, _ = self.agent(says("status: DONE"))
        self.main(runner=run)
        self.assertIsNone(self.result()["report"])

    def test_the_exit_is_the_turn_code(self):
        table = [("status: DONE", 0, "DONE"), ("status: BLOCKED", 1, "BLOCKED"),
                 ("still thinking", 6, None)]
        for i, (text, want_code, want_status) in enumerate(table):
            with self.subTest(text=text):
                if i:
                    lease.release(self.L, "test")
                    self.L = lease.acquire("pr-340", "fix", 1, 3600, visit=3 + i)["lease"]
                run, _ = self.agent(says(text), says(text))
                code, _ = self.main(self.args(**{"--visit": str(3 + i)}), runner=run)
                r = self.result()
                self.assertEqual((code, r["exit"], r["status"]), (want_code, want_code,
                                                                  want_status))

    def test_a_provider_error_is_6_with_its_kind(self):
        run, calls = self.agent(lambda cwd: (0, events(
            {"type": "error", "sessionID": "", "error": {"type": "provider.quota",
                                                         "message": "no credits"}})))
        code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual((code, r["exit"], r["status"], r["error_kind"]), (6, 6, None, "provider"))
        self.assertEqual(len(calls), 1)

    def test_the_result_and_the_release_are_one_transaction(self):
        run, _ = self.agent(says("status: DONE"))
        self.main(runner=run)
        slot = self.slot()
        self.assertEqual(slot["state"], "free")
        self.assertEqual((slot["last"]["lease"], slot["last"]["outcome"]), (self.L, "DONE"))
        lines = [json.loads(x) for x in (self.orch / "history.jsonl").read_text().splitlines()]
        wrote = [x for x in lines if x.get("action") == "agent:result"]
        freed = [x for x in lines if x.get("action") == "lease:release"]
        self.assertEqual(len(wrote), 1)
        self.assertEqual(len(freed), 1)
        self.assertIsNotNone(wrote[0].get("tx"))
        self.assertEqual(wrote[0].get("tx"), freed[0].get("tx"))

    def test_the_agent_gets_the_target_dir_and_an_absolute_brief(self):
        seen = {}

        def look(cwd):
            seen["target"] = os.environ.get("CARGO_TARGET_DIR")
            return 0, events(text_ev("status: DONE"))

        run, calls = self.agent(look)
        self.main(runner=run)
        self.assertEqual(seen["target"], str(self.orch / "targets" / "slot-1"))
        self.assertIn(str(self.brief), calls[0][-1])
        self.assertIn("--title", calls[0])
        self.assertEqual(calls[0][calls[0].index("--title") + 1], self.L)
        self.assertEqual(calls[0][calls[0].index("-m") + 1], "prov/model")


class Prompt(unittest.TestCase):
    """The final message prompts/fix.md shows is the one the wrapper reads (contract C10)."""

    def test_the_example_of_fix_md_gives_one_outcome_per_task(self):
        blocks, block = [], None
        for line in (ROOT / "prompts" / "fix.md").read_text(encoding="utf-8").splitlines():
            if line.startswith("```"):
                if block is None:
                    block = []
                else:
                    blocks.append("\n".join(block))
                    block = None
            elif block is not None:
                block.append(line)
        example = next(b for b in blocks if "status:" in b)
        self.assertEqual(agent_run.task_outcomes(example), {
            "cr-123-1000000001": {"outcome": "fixed", "note": ""},
            "cr-123-1000000002": {"outcome": "dismissed", "note":
                                  "docs/dev/cutlist.md (Hardware) defines this name; renaming it "
                                  "breaks the CSV header"}})


class Wording(unittest.TestCase):
    def test_fix_md_forbids_another_branch_and_a_dirty_tree(self):
        # v2.1 (M11, B7/M13): never check out or switch to another branch; no untracked leftover;
        # the report goes to the path the brief names.
        text = (ROOT / "prompts" / "fix.md").read_text(encoding="utf-8")
        for words in ("git checkout", "git switch", "untracked", "the path the brief names"):
            self.assertIn(words, text)


class Start(Base):
    def test_bound_during_a_freeze_it_waits_for_the_resume(self):
        # Minor 14 + AG-5: bound while the loop is frozen, it runs nothing until the freeze is
        # over. It waits instead of stopping itself, so a resume that lands between its read of
        # the marker and a self-STOP cannot be lost: no CONT is needed at all.
        self.pause("freeze")
        proc = self.spawn("done")
        self.assertTrue(wait_for(lambda: (self.slot() or {}).get("pid") == proc.pid), self.log())
        time.sleep(0.3)
        self.assertFalse((self.tmp / "agent.pid").exists())     # nothing ran
        self.assertNotEqual(proc_state(proc.pid), "T")           # waiting, not stopped
        (self.orch / "locks" / "loop-paused").unlink()          # the resume removes the marker
        try:
            code = proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.fail("the wrapper never went on after the resume: " + self.log())
        self.assertEqual(code, 0, self.log())
        self.assertEqual(self.result()["status"], "DONE")

    def test_an_unreadable_marker_keeps_it_waiting_until_it_is_gone(self):
        # v2.2 (AG-6): a marker present but unreadable is still a freeze; once it is gone (even
        # mid-read) the loop is not paused, and the run goes on.
        marker = self.orch / "locks" / "loop-paused"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("{half a marker", encoding="utf-8")
        seen = {}

        def look(cwd):
            seen["marker"] = marker.exists()
            return 0, events(text_ev("status: DONE"))
        threading.Timer(0.3, marker.unlink).start()
        run, calls = self.agent(look)
        with mock.patch.object(agent_run, "PAUSE_POLL_S", 0.05):
            code, _ = self.main(runner=run)
        self.assertEqual((code, len(calls), seen.get("marker")), (0, 1, False))

    def test_a_stop_while_it_waits_out_a_freeze_is_terminated(self):
        self.pause("freeze")
        threading.Timer(0.3, self.pause, args=("stop",)).start()
        run, calls = self.agent(says("status: DONE"))
        with mock.patch.object(agent_run, "_freeze", lambda *a, **k: None, create=True), \
                mock.patch.object(agent_run, "PAUSE_POLL_S", 0.05, create=True):
            code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual((code, r["status"], r["error_kind"]), (6, None, "terminated"))
        self.assertEqual(calls, [])

    def test_bound_during_a_stop_it_records_terminated_and_runs_nothing(self):
        self.pause("stop")
        run, calls = self.agent()
        code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual((code, r["exit"], r["status"], r["error_kind"]), (6, 6, None, "terminated"))
        self.assertEqual(calls, [])
        self.assertEqual(self.slot()["state"], "free")

    def test_a_soft_pause_goes_on(self):
        for mode in ("soft", None):
            with self.subTest(mode=mode):
                if mode is None:
                    lease.release(self.L, "test")
                    self.L = lease.acquire("pr-340", "fix", 1, 3600, visit=4)["lease"]
                self.pause(mode)
                run, _ = self.agent(says("status: DONE"))
                code, _ = self.main(self.args(**{"--visit": "3" if mode else "4"}), runner=run)
                self.assertEqual((code, self.result()["status"]), (0, "DONE"))

    def test_a_lease_that_cannot_be_bound_runs_nothing(self):
        run, calls = self.agent()
        code, err = self.main(self.args(**{"--lease": "L20261201T000000-pr-340-fix-0000"}),
                              runner=run)
        self.assertEqual(code, 6)
        self.assertEqual(calls, [])
        self.assertEqual(state.list_names("results/"), [])
        self.assertIn("bind", err)

    def test_a_lease_held_for_another_item_is_refused_with_exit_2(self):
        other = lease.acquire("pr-341", "fix", 2, 3600, visit=3)["lease"]   # only the item differs
        run, calls = self.agent()
        code, _ = self.main(self.args(**{"--lease": other}), runner=run)
        self.assertEqual(code, 2)
        self.assertEqual(calls, [])
        r = self.result(other)
        self.assertEqual((r["exit"], r["subject"], r["node"], r["visit"], r["status"]),
                         (2, "pr-341", "fix", 3, None))
        self.assertIn("pr-340", r["error"])
        self.assertEqual(self.slot(2)["state"], "free")

    def test_a_recorded_result_runs_nothing_and_is_kept(self):
        kept = {"schema": 1, "lease": self.L, "status": "DONE", "exit": 0, "consumed_at": None}
        state.write(f"results/{self.L}", kept, "test:seed")
        run, calls = self.agent()
        code, _ = self.main(runner=run)
        self.assertEqual(code, 6)
        self.assertEqual(calls, [])
        self.assertEqual(self.result(), kept)

    def test_a_missing_brief_is_6_without_a_run(self):
        self.brief.unlink()
        run, calls = self.agent()
        code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual((code, r["exit"], r["error_kind"]), (6, 6, "not-found"))
        self.assertEqual(calls, [])
        self.assertEqual(self.slot()["state"], "free")

    def test_a_missing_worktree_is_6_without_a_run(self):
        run, calls = self.agent()
        code, _ = self.main(self.args(**{"--worktree": str(self.tmp / "gone")}), runner=run)
        self.assertEqual((code, self.result()["error_kind"]), (6, "not-found"))
        self.assertEqual(calls, [])

    def test_a_worktree_on_another_branch_is_6_without_a_run(self):
        git(self.wt, "checkout", "-q", "develop")
        run, calls = self.agent()
        code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual((code, r["exit"], r["status"]), (6, 6, None))
        self.assertIn(BRANCH, r["error"])
        self.assertEqual(calls, [])

    def test_a_usage_error_with_a_lease_that_binds_records_exit_2(self):
        # AG-10: the runner rendered a wrong argv; without a result it would see an unbound
        # reap (an attempt) instead of rc 2's escalation.
        for i, over in enumerate(({"--visit": "0"}, {"--node": "gate"}, {"--item": "Not A Key"})):
            with self.subTest(over=over):
                if i:
                    self.L = lease.acquire("pr-340", "fix", 1, 3600, visit=3)["lease"]
                run, calls = self.agent()
                with contextlib.redirect_stdout(io.StringIO()):
                    code, _ = self.main(self.args(**over), runner=run)
                r = self.result()
                self.assertEqual((code, r["exit"], r["status"], r["subject"], r["node"]),
                                 (2, 2, None, "pr-340", "fix"))
                self.assertIn(next(iter(over)), r["error"])
                self.assertEqual(calls, [])
                self.assertEqual(self.slot()["state"], "free")

    def test_a_usage_error_before_bind_with_an_abbreviated_lease_records_exit_2(self):
        # AG-10, the pre-bind case: --lease is read the way argparse reads it (here argparse's
        # own abbreviation) before the strict parse fails, so the runner escalates at once.
        run, calls = self.agent()
        code, err = self.main(["--lea", self.L, "--item", "pr-340"], runner=run)
        r = self.result()
        self.assertEqual(code, 2)
        self.assertIsNotNone(r, err)
        self.assertEqual((r["exit"], r["status"], r["subject"], r["node"]), (2, None, "pr-340",
                                                                         "fix"))
        self.assertTrue(r["error"].startswith("usage: "), r["error"])
        self.assertEqual(calls, [])
        self.assertEqual(self.slot()["state"], "free")

    def test_an_argv_that_does_not_parse_records_exit_2_through_the_cli(self):
        # the runner's real path: bin/agent_run.py, an argv that does not parse, a lease id in it
        p = subprocess.run([sys.executable, str(AGENT_RUN), f"--lease={self.L}", "--bogus"],
                           cwd=str(self.orch), capture_output=True, text=True, timeout=60,
                           env=dict(os.environ))
        r = self.result()
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual((r["exit"], r["subject"]), (2, "pr-340"))
        self.assertTrue(r["error"].startswith("usage: "), r["error"])
        self.assertIn("required", r["error"])          # argparse names what is missing first
        self.assertEqual(self.slot()["state"], "free")

    def test_an_argv_without_a_lease_id_is_2_and_records_nothing(self):
        for argv in (["--item", "pr-340", "--lease"], ["--item", "pr-340"],
                     ["--lease", "../escape", "--item", "pr-340"]):
            with self.subTest(argv=argv):
                code, err = self.main(argv, runner=self.agent()[0])
                self.assertEqual(code, 2)
                self.assertIn("error:", err)
        self.assertEqual(state.list_names("results/"), [])
        self.assertEqual(self.slot()["state"], "leased")

    def test_usage(self):
        for argv in (["--help"], [], self.args(**{"--lease": "../escape"}),
                     self.args(**{"--lease": "L20261201T000000-pr-340-fix-0000", "--visit": "0"})):
            with self.subTest(argv=argv[:4]):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        agent_run.main(argv, runner=self.agent()[0], leader=False)
                self.assertEqual(cm.exception.code, 0 if argv == ["--help"] else 2)
        self.assertEqual(state.list_names("results/"), [])
        self.assertEqual(self.slot()["state"], "leased")


class Fencing(Base):
    def test_a_lost_lease_stops_the_run_before_another_paid_call(self):
        # The reaper starts ending the lease while the agent works: the heartbeat sees it, the
        # group is stopped, and the turn that comes back is the last one (no nudge).
        tripped = threading.Event()
        real = agent_run._stop_group_if_leader

        def stop(*a, **kw):
            tripped.set()
            return real(*a, **kw)

        def reaped(cwd):
            state.update("slots/1", lambda d: {**d, "state": "draining",
                                               "draining_since": "2026-12-01T00:00:00Z"},
                         "test:reaper")
            self.assertTrue(tripped.wait(10), "the heartbeat never saw the lost lease")
            return 0, events(text_ev("still working"))   # no verdict and a session

        run, calls = self.agent(reaped, says("status: DONE"))
        with mock.patch.object(agent_run, "_stop_group_if_leader", stop):
            code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual(len(calls), 1)
        self.assertEqual((code, r["exit"], r["status"], r["error_kind"]), (6, 6, None, "lease-lost"))
        self.assertEqual(self.slot()["state"], "free")

    def test_a_lease_lost_during_the_last_turn_is_still_lease_lost(self):
        # The turn even ends with a verdict: after the lease is gone, no DONE is recorded.
        tripped = threading.Event()
        real = agent_run._stop_group_if_leader

        def stop(*a, **kw):
            tripped.set()
            return real(*a, **kw)

        def reaped(cwd):
            state.update("slots/1", lambda d: {**d, "state": "draining",
                                               "draining_since": "2026-12-01T00:00:00Z"},
                         "test:reaper")
            self.assertTrue(tripped.wait(10), "the heartbeat never saw the lost lease")
            return 0, events(text_ev("status: DONE"))

        run, _ = self.agent(reaped)
        with mock.patch.object(agent_run, "_stop_group_if_leader", stop):
            code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual((code, r["status"], r["error_kind"]), (6, None, "lease-lost"))

    def test_a_lease_lost_while_the_worktree_is_measured_is_lease_lost(self):
        # ls-remote can take seconds: a loss noticed meanwhile still fences the result.
        real = agent_run.measure

        def slow_measure(*a, **kw):
            got = real(*a, **kw)
            run_obj.on_lost("no slot holds it")          # what the heartbeat thread would do
            return got

        run_obj = None
        real_run = agent_run.Run

        def capture(*a, **kw):
            nonlocal run_obj
            run_obj = real_run(*a, **kw)
            return run_obj

        run, _ = self.agent(says("status: DONE"))
        with mock.patch.object(agent_run, "measure", slow_measure), \
                mock.patch.object(agent_run, "Run", capture):
            code, _ = self.main(runner=run)
        self.assertEqual((code, self.result()["error_kind"]), (6, "lease-lost"))

    def test_a_heartbeat_that_cannot_write_is_not_a_lost_lease(self):
        real, beats = lease.heartbeat, {"n": 0}

        def flaky(lease_id, **kw):
            beats["n"] += 1
            if beats["n"] == 1:
                raise state.StateError("cannot write slots/1: disk full")
            return real(lease_id, **kw)

        def slow(cwd):
            self.assertTrue(wait_for(lambda: beats["n"] >= 3), "no heartbeat after the failure")
            return 0, events(text_ev("status: DONE"))

        run, _ = self.agent(slow)
        with mock.patch.object(lease, "heartbeat", flaky):
            code, _ = self.main(runner=run)
        self.assertEqual((code, self.result()["status"]), (0, "DONE"))

    def test_a_term_held_after_an_implement_finishes_the_fork_read(self):
        # NR-21: a TERM held after the agent finished must not leave an implement DONE with
        # fork_read false (rules.result_refusal refuses that and the runner escalates).
        previous = signal.signal(signal.SIGTERM, lambda *a: None)   # a safety net for the test
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        state.write("work/pr-340", {k: v for k, v in self.record.items() if k != "round"},
                    "test:seed")
        lease.release(self.L, "test")
        self.L = lease.acquire("pr-340", "implement", 1, 3600, visit=3)["lease"]
        os.environ.update(self.served_fork(2))

        def term_in_the_fork_read():
            if wait_for(lambda: (self.tmp / "in-ls-remote").exists(), 30):
                os.kill(os.getpid(), signal.SIGTERM)      # this test's own process
        threading.Thread(target=term_in_the_fork_read, daemon=True).start()
        run, _ = self.agent(commits_then_says("commit {sha}\nstatus: DONE"))
        code, _ = self.main(self.args(**{"--node": "implement"}), runner=run)
        r = self.result()
        self.assertEqual((code, r["status"], r["fork_read"], r["fork_head"]),
                         (0, "DONE", True, self.head0))
        self.assertIsNone(rules.result_refusal("implement", r, state.read("work/pr-340")))

    def test_a_term_inside_the_result_transaction_keeps_the_done(self):
        # AG-1: a real TERM to this process while the DONE is being written.
        previous = signal.signal(signal.SIGTERM, lambda *a: None)   # a safety net for the test
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        real = lease.release

        def release(lease_id, outcome):
            os.kill(os.getpid(), signal.SIGTERM)          # this test's own process
            return real(lease_id, outcome)

        run, _ = self.agent(commits_then_says("task cr-340-1: fixed\ntask cr-340-2: fixed\n"
                                              "status: DONE"))
        with mock.patch.object(lease, "release", release):
            code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual((code, r["status"], r["exit"]), (0, "DONE", 0))
        self.assertEqual(r["head"], git(self.wt, "rev-parse", "HEAD"))

    def test_a_turn_running_when_the_lease_is_lost_is_cut_short(self):
        # AG-11: the lease is lost while the agent's process runs; the turn stops within a poll
        # instead of running on (and being paid for) until it ends by itself.
        os.environ.update(AGENT_BIN=str(self.stub()), STUB_MODE="sleep", STUB_DIR=str(self.tmp))

        def reap():
            self.assertTrue(wait_for(lambda: (self.tmp / "agent.pid").exists()))
            state.update("slots/1", lambda d: {**d, "state": "draining",
                                               "draining_since": "2026-12-01T00:00:00Z"},
                         "test:reaper")
        threading.Thread(target=reap, daemon=True).start()
        started = time.monotonic()
        code, _ = self.main()
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((code, self.result()["error_kind"]), (6, "lease-lost"))
        agent = int((self.tmp / "agent.pid").read_text(encoding="utf-8"))
        self.assertTrue(wait_for(lambda: not alive(agent)), "the agent outlived its turn")

    def test_the_sigterm_handler_only_raises(self):
        def tree():
            return {str(p): p.read_bytes() for p in self.orch.rglob("*") if p.is_file()}
        before = tree()
        with self.assertRaises(agent_run.Terminated):
            agent_run._on_sigterm(signal.SIGTERM, None)
        self.assertEqual(tree(), before)

    def test_a_terminate_inside_an_open_transaction_still_records_terminated(self):
        # The v2.1 rule: a state write from the handler would join the transaction it interrupted
        # and be discarded with it. So the handler only raises, and the unwinding path writes.
        def interrupted(cwd):
            with state.transaction("test:inside") as tx:
                tx.write("work/pr-340", {**self.record, "title": "half"}, "test:half")
                raise agent_run.Terminated()      # what the handler raises, mid-transaction
        run, _ = self.agent(interrupted)
        code, _ = self.main(runner=run)
        r = self.result()
        self.assertEqual(code, 6)
        self.assertNotEqual(state.read("work/pr-340").get("title"), "half")
        self.assertEqual((r["exit"], r["status"], r["error_kind"]), (6, None, "terminated"))
        self.assertEqual(self.slot()["state"], "free")


# The stub agent of the process tests (AGENT_BIN). STUB_MODE: sleep | leftover.
STUB = '''#!{python}
import json, os, subprocess, sys, time
mode, tmp = os.environ["STUB_MODE"], os.environ["STUB_DIR"]

def emit(ev):
    print(json.dumps(ev), flush=True)

def record(name, pid):
    with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
        fh.write(str(pid))

if mode == "sleep":
    record("agent.pid", os.getpid())
    emit({{"type": "step_start", "sessionID": "ses_p", "part": {{"type": "step-start"}}}})
    time.sleep(30)
elif mode == "done":
    record("agent.pid", os.getpid())
    emit({{"type": "text", "sessionID": "ses_p", "part": {{"type": "text",
          "text": "task cr-340-1: fixed\\ntask cr-340-2: fixed\\nstatus: DONE"}}}})
elif mode == "commit-done":
    with open("fix.txt", "w", encoding="utf-8") as fh:
        fh.write("the fix\\n")
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "fix"],
                   check=True)
    emit({{"type": "text", "sessionID": "ses_p", "part": {{"type": "text",
          "text": "task cr-340-1: fixed\\ntask cr-340-2: fixed\\nstatus: DONE"}}}})
elif mode == "leftover":
    late = os.path.join(os.getcwd(), "late.txt")
    child = subprocess.Popen([sys.executable, "-c",
                              "import sys, time; time.sleep(0.5); open(sys.argv[1], 'w').write('x')",
                              late])
    record("leftover.pid", child.pid)
    emit({{"type": "text", "sessionID": "ses_p", "part": {{"type": "text",
          "text": "task cr-340-1: fixed\\ntask cr-340-2: fixed\\nstatus: DONE"}}}})
'''


class Process(Base):
    """bin/agent_run.py as the runner starts it: its own session, a stub agent."""

    def test_sigterm_records_terminated_and_stops_the_agent(self):
        proc = self.spawn("sleep")
        agent = self.track(self.tmp / "agent.pid")
        os.kill(proc.pid, signal.SIGTERM)           # our own child, as the reaper would
        self.assertEqual(proc.wait(timeout=30), 6, self.log())
        r = self.result()
        self.assertEqual((r["exit"], r["status"], r["error_kind"]), (6, None, "terminated"))
        self.assertEqual(self.slot()["state"], "free")
        self.assertTrue(wait_for(lambda: not alive(agent)), "the agent outlived its wrapper")

    def test_a_term_after_the_dispatch_keeps_the_done_result(self):
        # AG-1: the agent committed and said DONE; the TERM lands while the wrapper reads the
        # fork (ls-remote). It is held until the result is recorded, and it cuts the ls-remote
        # short, so the run still ends long before the reaper's KILL (REAP_GRACE_S).
        # NR-21: the held TERM does not cut the fork read short; it is honoured after the commit.
        proc = self.spawn("commit-done", **self.served_fork(2))
        self.assertTrue(wait_for(lambda: (self.tmp / "in-ls-remote").exists(), 30), self.log())
        started = time.monotonic()
        os.kill(proc.pid, signal.SIGTERM)                 # our own child, as `pause --stop` would
        self.assertEqual(proc.wait(timeout=30), 0, self.log())
        self.assertLess(time.monotonic() - started, 10)
        r = self.result()
        self.assertEqual((r["status"], r["exit"], r["error_kind"]), ("DONE", 0, None))
        self.assertEqual(r["head"], git(self.wt, "rev-parse", "HEAD"))
        self.assertNotEqual(r["head"], self.head0)
        self.assertEqual(set(r["tasks"]), {"cr-340-1", "cr-340-2"})
        self.assertEqual((r["fork_read"], r["fork_head"]), (True, self.head0))
        self.assertTrue(self.ssh_stubs())
        self.assertTrue(wait_for(lambda: not any(alive(p) for p, _ in self.ssh_stubs())),
                        "the ls-remote outlived the run")

    def test_a_held_term_never_outlasts_the_reapers_grace(self):
        # NR-22: `git status` hangs (a huge tree, a stuck disk) after a TERM was held: the wrapper
        # answers within REAP_GRACE_S anyway, with `terminated` and what it had measured, before
        # the reaper's KILL would leave no result at all.
        shim = self.tmp / "shim"
        shim.mkdir()
        real = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
        (shim / "git").write_text(
            "#!/bin/sh\nfor a in \"$@\"; do\n  if [ \"$a\" = status ]; then\n"
            f"    echo \"$$ $(cut -d' ' -f22 /proc/$$/stat)\" >> {self.tmp / 'ssh.pids'}\n"
            f"    touch {self.tmp / 'in-status'}; exec sleep 20\n  fi\ndone\nexec {real} \"$@\"\n",
            encoding="utf-8")
        (shim / "git").chmod(0o755)
        self.addCleanup(self.kill_ssh_stubs)
        proc = self.spawn("done", REAP_GRACE_S="8", PATH=f"{shim}:{os.environ['PATH']}")
        self.assertTrue(wait_for(lambda: (self.tmp / "in-status").exists(), 30), self.log())
        started = time.monotonic()
        os.kill(proc.pid, signal.SIGTERM)                 # the reaper's deadline TERM
        code = proc.wait(timeout=60)
        self.assertLess(time.monotonic() - started, 8, self.log())
        r = self.result()
        self.assertEqual((code, r["exit"], r["status"], r["error_kind"]), (6, 6, None, "terminated"))
        self.assertEqual((r["head"], r["dirty"]), (self.head0, None))   # what was measured

    def test_nothing_the_run_started_outlives_it(self):
        # the ls-remote overruns FETCH_TIMEOUT_S: git is killed, and its ssh, still in the
        # wrapper's group, goes with the run (the wrapper sweeps its group once the result is in)
        proc = self.spawn("done", FETCH_TIMEOUT_S="1", **self.slow_fork(30))
        self.assertEqual(proc.wait(timeout=30), 0, self.log())
        r = self.result()
        self.assertEqual((r["status"], r["fork_read"]), ("DONE", False))
        self.assertTrue(self.ssh_stubs())
        self.assertTrue(wait_for(lambda: not any(alive(p) for p, _ in self.ssh_stubs()), 5),
                        "an ssh of the run's ls-remote outlived it")

    def test_the_lease_names_the_wrapper_that_leads_its_group(self):
        proc = self.spawn("sleep")
        self.track(self.tmp / "agent.pid")
        self.assertTrue(wait_for(lambda: self.slot().get("pid") == proc.pid), self.log())
        slot = self.slot()
        self.assertEqual((slot["pid"], slot["pgid"]), (proc.pid, proc.pid))
        os.kill(proc.pid, signal.SIGTERM)
        proc.wait(timeout=30)

    def test_what_the_agent_left_running_is_stopped_before_the_measure(self):
        # AG-9: the leftover writes 0.5 s after it starts and the ls-remote takes 2 s: stopping
        # it after the measure (instead of before) would let it write during the measure.
        proc = self.spawn("leftover", **self.slow_fork(2))
        self.assertEqual(proc.wait(timeout=30), 0, self.log())
        leftover = self.track(self.tmp / "leftover.pid")
        r = self.result()
        self.assertEqual(r["status"], "DONE")
        self.assertFalse(r["dirty"])
        self.assertFalse(alive(leftover), "a process of the agent outlived the run")
        self.assertFalse((self.wt / "late.txt").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
