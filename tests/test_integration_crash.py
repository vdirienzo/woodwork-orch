#!/usr/bin/env python3
"""Integration: crashes, reboots and reused pids, with REAL process kills (docs/loop-v2.md §10.3;
/tmp/ww-team/spec-changes-v2.1.md, qa-integration "Crash tests" (v2.1) and v2.2 item 3).

WHY: every unit suite proves one module alone, usually with the crash simulated by hand (a step
done by the test, then "the re-run"). These tests kill real processes - the agent wrapper, the
publisher, a state transaction, the runner itself - with SIGKILL at the boundary between two of
their steps, then let the NEXT real process find what is on disk, and check that it finishes the
work exactly once: no second push, no second pull request, no node run twice, no lease held
forever, no process signalled that this loop did not start, and a stalled-looking agent that is
only frozen is never reaped.

WHAT (one class per crash surface)
  AgentWrapper  kill -9 of a bin/agent_run.py that the real runner spawned (act_spawn, the
                default spawner) while its stub agent runs: `runner.py --reap` frees the slot as
                pid-gone, counts an attempt and ends the orphans of the dead leader's group
                (F21, F33, OP-8); the next work tick does not respawn it inside RETRY_DELAY_S.
                The runner killed between lease.acquire and the spawn: the unbound lease keeps
                the item busy until bind_by, then it is reaped `unbound`.
  Reboot        a lease written on another boot: `reboot`, a node backoff, no attempt, never
                signalled (also through the monkeypatched lease.boot_id, in-process).
  PidReuse      a lease naming the test's own live `sleep` with another start time:
                `refused:not ours` for STOP (lease.py, loop_pause.sh) and `pid-reused` for the
                reaper - the sleep and its child are never stopped or killed.
  Freeze        `loop_pause.sh pause --freeze` of a real wrapper's group (wrapper, stub agent,
                the agent's child): every process stopped; the reaper leaves a frozen lease
                alone; `resume` thaws then continues, so the reaper does not take it for silent;
                a resume retried after a failed CONT extends the deadline once (N18); a frozen
                group whose leader is SIGKILLed: resume continues the orphans, the reaper ends
                them (OP-8); a group frozen while its leader holds the state lock (QA-I-41).
  Publish       publish.py on a synthetic upstream + bare fork + stateful gh stub, killed by a
                git/gh shim right after commit-tree, after the squash (the compare-and-swap),
                after the push, after `gh pr create` - in --update, --first and create mode - and
                on the claim's draft after the push, the body PATCH and `gh pr ready`: the re-run
                exits 0 with no second push, no second PR, no second ready (F05, M12, B3, Minor
                8); --update without --expect-remote is 2; after a failed --update whose push
                landed, W:fork_expect is the pushed sha (QA-I-40), and the retry converges.
  Journal       a state.transaction SIGKILLed after its journal (before any op, mid-ops, before
                the history, before the journal is dropped): the next writer replays it whole,
                its history lines once.
  RunnerKilled  the runner SIGKILLed right after its child (the real task.py take; the real
                publish.py --update) exited 0: the next tick clears the stale W:running marker
                and advances through W:next without running the node again (B1); killed while
                its child still runs: the item stays busy until the child exits (§6.3 item 3);
                a running marker of another boot is stale too.

ISOLATION (RULES.md): ORCH_DIR is a TemporaryDirectory (asserted in setUp); GH_BIN is a stub
outside the PATH; git runs on synthetic repos under the temp dir with GIT_CONFIG_GLOBAL /
GIT_CONFIG_NOSYSTEM / HOME of the test and GIT_ALLOW_PROTOCOL=file (no network); the crontab is a
file of the temp dir, CRONTAB a stub that refuses and logs (teardown fails on a call). Only
processes this test spawned (or that they spawned: the runner's wrapper, the stub agent and its
child) are ever signalled, each after its start time was checked against the one recorded when it
appeared; every one is killed on cleanup the same way.
"""
from __future__ import annotations

import calendar
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
RUNNER = BIN / "runner.py"
AGENT_RUN = BIN / "agent_run.py"
PUBLISH = BIN / "publish.py"
LEASE_PY = BIN / "lease.py"
STATE_PY = BIN / "state.py"
LOOP = BIN / "loop_pause.sh"
FIX_PROMPT = ROOT / "prompts" / "fix.md"
sys.path.insert(0, str(BIN))
import lease  # noqa: E402
import rules  # noqa: E402
import runner  # noqa: E402
import state  # noqa: E402
import work  # noqa: E402

ISO = "%Y-%m-%dT%H:%M:%SZ"
UPSTREAM = "qa-upstream/woodwork"
OWNER = "qa-owner"
FORK_REPO = f"{OWNER}/woodwork"
BRANCH = "fix/334-cutlist-scope"
TITLE = "Cut list: only Woodwork's own parts are listed as boards"
BODY = "Closes #334\n\nNo picture: the cut list is unchanged.\n"
MODEL = "qa/stub-model"
TASK = "cr-340-4756532939"
# Every variable a child of this suite reads that the developer's environment could carry.
SCRUB = {k for k, _kind, _d in rules.POLICY_KEYS} | {
    "ORCH_WRAPPER", "THAW_LOCK_WAIT_S", "ORCH_DIR", "GH_BIN", "AGENT_BIN", "UPSTREAM_REPO", "FORK_REPO", "UPSTREAM_REMOTE",
    "FORK_REMOTE", "BASE_BRANCH", "WOODWORK_REPO", "WT_DIR", "LOOP_DIR", "ORCH_CRONTAB_FILE",
    "CRONTAB", "LEASE_TTL_S", "LEASE_BIND_S", "LEASE_HEARTBEAT_S", "REAP_GRACE_S",
    "RETRY_DELAY_S", "BACKOFF_CAP_S", "ORCH_JITTER_SEED", "ORCH_LOCK_GUARD", "CARGO_TARGET_DIR",
    "LANE_BUDGET_WORK_S", "LANE_BUDGET_HEAVY_S", "LANE_MAX_STEPS_WORK", "LANE_MAX_STEPS_HEAVY",
    "LANE_MAX_STEPS_OBSERVE", "AGENT_KILL_GRACE_S", "STUB_DIR", "STUB_MODE", "HOME",
    "QA_KILL_AT", "QA_GH_KILL_AFTER", "QA_FAIL_LS_REMOTE_AFTER_PUSH"}


def iso(t: float | None = None) -> str:
    return time.strftime(ISO, time.gmtime(time.time() if t is None else t))


def epoch(text: str) -> float:
    return float(calendar.timegm(time.strptime(text, ISO)))


def stat_of(pid) -> dict | None:
    """state, pgrp, session and start time (field 22) of a process, from /proc/<pid>/stat."""
    try:
        text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        rest = text.rsplit(")", 1)[1].split()
        return {"state": rest[0], "pgrp": int(rest[2]), "session": int(rest[3]),
                "start": int(rest[19])}
    except (OSError, ValueError, IndexError, TypeError):
        return None


def start_time(pid) -> int | None:
    f = stat_of(pid)
    return f["start"] if f else None


def alive_as(pid, start) -> bool:
    """The process `pid` is the one that started at `start`, and it can still act."""
    f = stat_of(pid)
    return bool(f) and f["start"] == start and f["state"] not in ("Z", "X")


def state_as(pid, start) -> str | None:
    """Its state letter while it is that very process (None once it is gone or reused)."""
    f = stat_of(pid)
    return f["state"] if f and f["start"] == start else None


def wait_for(predicate, timeout: float = 15.0, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


# The agent CLI (AGENT_BIN) of these tests: it records its identity and its child's, starts a
# child in its group (what cargo/rustc are to a real agent), and sleeps; it never answers, so the
# run ends only by a signal. No network, no model.
STUB_AGENT = r'''#!{python}
import json, os, subprocess, sys, time
d = os.environ["STUB_DIR"]
def start(pid):
    return int(open("/proc/%d/stat" % pid).read().rsplit(")", 1)[1].split()[19])
kid = subprocess.Popen(["sleep", "60"])
info = {{"pid": os.getpid(), "start": start(os.getpid()), "kid": kid.pid,
        "kid_start": start(kid.pid)}}
with open(os.path.join(d, "agent.json.tmp"), "w", encoding="utf-8") as fh:
    json.dump(info, fh)
os.replace(os.path.join(d, "agent.json.tmp"), os.path.join(d, "agent.json"))
time.sleep(60)
'''

# The crontab of OP-5: it refuses and logs; teardown fails a test that reached it.
FAILSAFE_CRONTAB = '#!/bin/sh\necho "$*" >> "{log}"\necho "refused: $*" >&2\nexit 97\n'

# A runner tick, in a child process, that dies with SIGKILL right after the node's child exited:
# between the child's exit and the advance (B1) - no `finally` of the runner runs, as in a kill -9.
KILLED_TICK = r'''
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import runner
mark, gate = sys.argv[2], (sys.argv[3] if len(sys.argv) > 3 else "")
def executor(argv, env, timeout_s, log_path, on_start):
    if gate:   # killed WHILE the child runs: the child waits for the gate file, then becomes
        # the real node script (exec: the same pid and start time W:running recorded)
        argv = ["sh", "-c", 'while [ ! -e "$0" ]; do sleep 0.05; done; shift; exec "$@"',
                gate, "--", *argv]
        def started(pid):
            on_start(pid)
            with open(mark, "a", encoding="utf-8") as fh:
                fh.write("%s %s started\n" % (env.get("ORCH_NODE"), env.get("ORCH_SUBJECT")))
            os.kill(os.getpid(), signal.SIGKILL)
        return runner.run_subprocess(argv, env, timeout_s, log_path, started)
    rc = runner.run_subprocess(argv, env, timeout_s, log_path, on_start)
    with open(mark, "a", encoding="utf-8") as fh:
        fh.write("%s %s %s\n" % (env.get("ORCH_NODE"), env.get("ORCH_SUBJECT"), rc))
    os.kill(os.getpid(), signal.SIGKILL)
    return rc
def spawner(argv, env, log_path):
    with open(mark, "a", encoding="utf-8") as fh:
        fh.write("spawn %s %s\n" % (env.get("ORCH_NODE"), env.get("ORCH_SUBJECT")))
    os.kill(os.getpid(), signal.SIGKILL)
runner.tick("work", executor=executor, spawner=spawner)
'''

# A transaction of four ops (three writes and an archive move: a journal is written), SIGKILLed
# at one point of state.py's commit: before its first op is applied, between two ops, before its
# history lines, before the journal is removed.
KILLED_TX = r'''
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import state
point, calls = sys.argv[2], {"n": 0}
real_apply, real_history = state._apply_op, state._append_history
def die():
    os.kill(os.getpid(), signal.SIGKILL)
if point == "first-op":
    state._apply_op = lambda op: die()
elif point == "mid-ops":
    def apply(op):
        calls["n"] += 1
        if calls["n"] == 3:
            die()
        real_apply(op)
    state._apply_op = apply
elif point == "history":
    def history(records):
        if any("tx" in r for r in records):
            die()
        real_history(records)
    state._append_history = history
elif point == "unlink":
    state._unlink_journal = die
with state.transaction("qa:crash", point=point) as tx:
    tx.write("queue", [{"id": "cr-1", "kind": "coderabbit", "status": "done", "note": "new"}])
    tx.write("work/pr-340", {"key": "pr-340", "node": "take", "visit": 1})
    tx.write("slots/1", {"schema": 2, "n": 1, "state": "free", "last": None})
    tx.archive("results/L20261201T120000-pr-340-fix-abcd", "results")
print("committed")
'''

# A lease holder caught inside a state transaction - where an agent wrapper is during each of its
# heartbeats (lease.heartbeat is one transaction) - when the freeze's SIGSTOP lands: bound to its
# own identity, it enters a transaction and waits there (no sleep: the lock guard refuses one).
# A lease holder caught by `pause --freeze` inside its heartbeat: the REAL lease.heartbeat
# transaction (it holds locks/state.lock), held open at its first read until the holder is
# continued. mode "once": it then finishes the heartbeat and lets the lock go, as agent_run's
# heartbeat thread does; mode "never": it keeps the transaction - and the lock - forever.
HOLDER_FROZEN_IN_A_HEARTBEAT = r'''
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import lease, state
lid, ready, mode = sys.argv[2], sys.argv[3], sys.argv[4]
lease.bind(lid)
continued = []
signal.signal(signal.SIGCONT, lambda *_: continued.append(1))
real_find = lease._find
def find(tx, lease_id):            # inside the heartbeat's transaction: the state lock is held
    with open(ready + ".tmp", "w") as fh:
        fh.write(str(os.getpid()))
    os.replace(ready + ".tmp", ready)
    while not continued or mode == "never":
        signal.pause()             # (no sleep under the state lock: the guard refuses it)
    return real_find(tx, lease_id)
lease._find = find
lease.heartbeat(lid)
lease._find = real_find
with open(ready + ".done", "w") as fh:
    fh.write("the heartbeat committed\n")
while True:
    signal.pause()                 # the wrapper goes on, outside the lock
'''


class Base(unittest.TestCase):
    """A temp ORCH_DIR, a clean environment for every child, and a registry of the processes the
    test caused: each is killed on cleanup only while its start time is the recorded one."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="ww-crash-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        (self.tmp / "home").mkdir()
        self.gitconfig = self.tmp / "gitconfig"
        self.gitconfig.write_text("[user]\n\tname = QA\n\temail = qa@example.invalid\n"
                                  "[init]\n\tdefaultBranch = develop\n", encoding="utf-8")
        saved = {k: os.environ.get(k) for k in SCRUB}
        self.addCleanup(self._restore_env, saved)
        for key in SCRUB:
            os.environ.pop(key, None)
        # ORCH_WRAPPER: the ticks stand for the cron's - a lane wrapper started them, so the
        # runner records this environment as the policy (runner.py RN-8)
        os.environ.update(ORCH_DIR=str(self.orch), HOME=str(self.tmp / "home"),
                          GH_BIN=str(self.tmp / "no-gh-here"), UPSTREAM_REPO=UPSTREAM,
                          FORK_REPO=FORK_REPO, ORCH_WRAPPER="pipeline.sh")
        # A test that writes the orchestrator's real state is worse than no test at all.
        self.assertEqual(Path(state.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        real_ids = (lease.proc_start, lease.proc_pgid, lease.boot_id)
        self.addCleanup(self._restore_ids, real_ids)
        self._tracked: list[tuple[int, int, bool]] = []
        self._popens: list[subprocess.Popen] = []
        self.addCleanup(self._kill_tracked)
        # the crontab is a file of the temp dir; the crontab command refuses (OP-5)
        failsafe = self.tmp / "failsafe-bin"
        failsafe.mkdir()
        self.failsafe_log = self.tmp / "crontab.calls"
        (failsafe / "crontab").write_text(FAILSAFE_CRONTAB.format(log=self.failsafe_log),
                                          encoding="utf-8")
        (failsafe / "crontab").chmod(0o755)
        self.addCleanup(self._no_crontab_was_reached)
        base = {k: v for k, v in os.environ.items() if k not in SCRUB and not k.startswith("GIT_")}
        self.git_env = dict(base, HOME=str(self.tmp / "home"), GIT_CONFIG_NOSYSTEM="1",
                            GIT_CONFIG_GLOBAL=str(self.gitconfig), GIT_ALLOW_PROTOCOL="file",
                            GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="QA",
                            GIT_AUTHOR_EMAIL="qa@example.invalid", GIT_COMMITTER_NAME="QA",
                            GIT_COMMITTER_EMAIL="qa@example.invalid", LC_ALL="C", TZ="UTC")
        self.env = dict(self.git_env, ORCH_WRAPPER="pipeline.sh", ORCH_DIR=str(self.orch),
                        GH_BIN=str(self.tmp / "no-gh-here"),
                        UPSTREAM_REPO=UPSTREAM, FORK_REPO=FORK_REPO, UPSTREAM_REMOTE="origin",
                        FORK_REMOTE="fork", BASE_BRANCH="develop",
                        WOODWORK_REPO=str(self.tmp / "no-product-checkout"),
                        WT_DIR=str(self.tmp / "no-worktrees"),
                        ORCH_CRONTAB_FILE=str(self.tmp / "crontab"), CRONTAB=str(failsafe / "crontab"),
                        PATH=f"{failsafe}{os.pathsep}{base.get('PATH', '/usr/bin:/bin')}")

    @staticmethod
    def _restore_env(saved: dict) -> None:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @staticmethod
    def _restore_ids(ids) -> None:
        lease.proc_start, lease.proc_pgid, lease.boot_id = ids

    def _no_crontab_was_reached(self) -> None:
        if self.failsafe_log.exists():
            self.fail(f"a crontab command was run: {self.failsafe_log.read_text().strip()!r}")

    # -- processes ---------------------------------------------------------------------------
    def track(self, pid: int, start: int | None = None, *, group: bool = False) -> int:
        """Remember a process this test caused, with the start time that proves it is that one."""
        start = start if start is not None else start_time(pid)
        if start is not None:
            self._tracked.append((int(pid), int(start), group))
        return start

    def _kill_tracked(self) -> None:
        for pid, start, group in reversed(self._tracked):
            f = stat_of(pid)
            if not f or f["start"] != start:
                continue                       # gone, or no longer that process: never touched
            try:
                if group and f["pgrp"] == pid:
                    os.killpg(pid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for proc in self._popens:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass

    def popen(self, argv, *, env=None, cwd=None, log: Path | None = None) -> subprocess.Popen:
        """A child of this test in a session of its own (its group is the test's to kill)."""
        out = open(log, "a", encoding="utf-8") if log else subprocess.DEVNULL
        if log:
            self.addCleanup(out.close)
        proc = subprocess.Popen([str(a) for a in argv], cwd=str(cwd or self.orch),
                                env=env or self.env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT if log else subprocess.DEVNULL,
                                start_new_session=True)
        self._popens.append(proc)
        self.track(proc.pid, group=True)
        return proc

    def stranger(self) -> tuple[subprocess.Popen, int, int, int]:
        """A live process of this test that is no agent: `sh` leading its own session with a
        `sleep` child. Returns (popen, its start time, the child's pid, the child's start)."""
        ready = self.tmp / f"stranger-{len(self._popens)}.pid"
        proc = self.popen(["sh", "-c", f"sleep 60 & echo $! > {ready}.tmp && "
                                        f"mv {ready}.tmp {ready}; wait"])
        self.assertTrue(wait_for(ready.exists), "the stranger never started")
        kid = int(ready.read_text().strip())
        kid_start = self.track(kid)
        return proc, start_time(proc.pid), kid, kid_start

    def call(self, argv, *, env=None, timeout: float = 60, cwd=None, stdin=None):
        """A command of this test, run to its end; on a timeout its whole session is killed."""
        proc = subprocess.Popen([str(a) for a in argv], cwd=str(cwd or self.orch),
                                env=env or self.env, stdin=subprocess.PIPE if stdin is not None
                                else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            out, err = proc.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, err = proc.communicate()
            return subprocess.CompletedProcess(proc.args, None, out, err)
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

    def py(self, script: Path, *args, env=None, timeout: float = 60):
        return self.call([sys.executable, script, *args], env=env, timeout=timeout)

    # -- the state -----------------------------------------------------------------------------
    def history(self) -> list[dict]:
        path = self.orch / "history.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def actions(self, action: str, **match) -> list[dict]:
        return [h for h in self.history() if h.get("action") == action
                and all(h.get(k) == v for k, v in match.items())]

    def rec(self, key: str = "pr-340") -> dict:
        return state.read(f"work/{key}")

    def slot(self, n: int = 1) -> dict:
        return state.read(f"slots/{n}")

    def reap(self) -> list[dict]:
        """`runner.py --reap`: the real reaper, in a process of its own."""
        res = self.py(RUNNER, "--reap")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return [json.loads(x) for x in res.stdout.splitlines() if x.strip().startswith("{")]

    def tick(self, *extra, env=None):
        res = self.py(RUNNER, "--lane", "work", *extra, env=env)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return res

    def killed_tick(self, env=None, gate: Path | None = None) -> list[str]:
        """A work tick that SIGKILLs itself right after its first node's child exits (or at its
        first spawn; with `gate`, as soon as the child started - the child then waits for the
        gate file). Returns the lines it marked: '<node> <subject> <rc>', '… started', 'spawn …'."""
        mark = self.tmp / f"killed-tick-{time.monotonic_ns()}.txt"
        res = self.call([sys.executable, "-c", KILLED_TICK, BIN, mark,
                         *([gate] if gate else [])], env=env)
        self.assertEqual(res.returncode, -signal.SIGKILL,
                         f"the tick was not killed (it ran nothing?): {res.stdout}{res.stderr}")
        return mark.read_text(encoding="utf-8").splitlines() if mark.exists() else []

    # -- git -------------------------------------------------------------------------------------
    def g(self, cwd, *args) -> str:
        p = subprocess.run(["git", *map(str, args)], cwd=str(cwd), env=self.git_env,
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise AssertionError(f"git {' '.join(map(str, args))}: {p.stderr}")
        return p.stdout.strip()

    def commit(self, repo: Path, files: dict, subject: str) -> str:
        for rel, text in files.items():
            path = Path(repo) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.g(repo, "add", "-A")
        self.g(repo, "commit", "-q", "-m", subject)
        return self.g(repo, "rev-parse", "HEAD")


# --------------------------------------------------------------------------- an open PR's item

class ItemBase(Base):
    """pr-340 in a fix round: a real worktree on BRANCH whose `fork` remote is a bare repo, the
    round's CodeRabbit task taken, the item at `brief` with a current brief (visit 2), so the real
    engine's next step is `spawn fix` (E10) - the agent lane of the fix round."""

    def make_item(self, *, node: str = "brief", visit: int = 2, open_round: bool = True) -> dict:
        self.fork = self.tmp / "fork.git"
        self.g(self.tmp, "init", "-q", "--bare", "-b", "develop", self.fork)
        self.wt = self.tmp / "wt"
        self.g(self.tmp, "init", "-q", "-b", "develop", self.wt)
        self.commit(self.wt, {"a.txt": "one\n", ".gitignore": "target/\n"}, "base")
        self.g(self.wt, "checkout", "-qb", BRANCH)
        self.head0 = self.commit(self.wt, {"a.txt": "two\n"}, "Cut list: the PR's commit (#334)")
        self.tree0 = self.g(self.wt, "rev-parse", "HEAD^{tree}")
        self.g(self.wt, "remote", "add", "fork", self.fork)
        self.g(self.wt, "push", "-q", "fork", BRANCH)
        now = time.time()
        task = {"id": TASK, "kind": "coderabbit", "pr": 340, "issue": None, "path": "src/lib.rs",
                "line": 12, "created_at": iso(now - 7200), "body_sha256": "b" * 64,
                "source_url": f"https://github.com/{UPSTREAM}/pull/340#discussion_r1",
                "status": "taken" if open_round else "new", "note": "", "source": "inline",
                "stale": False, "legacy": False, "taken_by": "pr-340" if open_round else None,
                "taken_at": iso(now - 600) if open_round else None, "done_sha": None}
        queue = [task]
        rec = work.new_record("pr-340", created_by="adopt", now=iso(now - 7200), pr=340,
                              issue=334, branch=BRANCH, worktree=str(self.wt), node=node)
        rec.update(head=self.head0, head_tree=self.tree0, dirty=False, on_branch=True,
                   measured_at=iso(now - 300), fork_head=self.head0, fork_head_at=iso(now - 300),
                   fork_expect=self.head0, visit=visit, node_since=iso(now - 30),
                   pr_known_since=iso(now - 7200))
        if open_round:
            rec["round"] = {"n": 1, "tasks": [TASK], "taken_at": iso(now - 600),
                            "from_head": self.head0, "from_fork": self.head0, "outcomes": {},
                            "replies": {}, "closed_at": None}
            brief = self.orch / "briefs" / "work" / "pr-340" / "r1-fix.md"
            brief.parent.mkdir(parents=True, exist_ok=True)
            brief.write_text("the brief of round 1\n", encoding="utf-8")
            rec["brief"] = {"path": "briefs/work/pr-340/r1-fix.md", "at": iso(now - 60),
                            "inputs": rules.brief_inputs(rec, queue, None, {}), "answers": []}
        state.write("queue", queue, "qa:seed")
        state.write("work/pr-340", rec, "qa:seed")
        return rec

    def stub_agent(self) -> Path:
        stub = self.tmp / "agent-stub"
        stub.write_text(STUB_AGENT.format(python=sys.executable), encoding="utf-8")
        stub.chmod(0o755)
        return stub

    def agent_env(self, **extra) -> dict:
        return dict(self.env, AGENT_BIN=str(self.stub_agent()), STUB_DIR=str(self.tmp),
                    MODEL_FIX=MODEL, SLOTS="1", DISPATCH_NUDGES="0", AGENT_TURN_TIMEOUT_S="120",
                    AGENT_KILL_GRACE_S="1", **{"LEASE_HEARTBEAT_S": "30", **extra})

    def agent_info(self) -> dict:
        """The stub agent's identity and its child's (tracked for cleanup)."""
        path = self.tmp / "agent.json"
        self.assertTrue(wait_for(path.exists, 30), "the stub agent never started: "
                        + self.agent_logs())
        info = json.loads(path.read_text(encoding="utf-8"))
        self.track(info["pid"], info["start"])
        self.track(info["kid"], info["kid_start"])
        return info

    def agent_logs(self) -> str:
        logs = sorted((self.orch / "logs" / "agents").glob("*.log")) \
            if (self.orch / "logs" / "agents").exists() else []
        hand = self.tmp / "wrapper.log"
        return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in
                         [*logs, *([hand] if hand.exists() else [])])

    def bound_slot(self, n: int = 1) -> dict:
        self.assertTrue(wait_for(lambda: (self.slot(n) or {}).get("pid") is not None, 30),
                        "the wrapper never bound its lease: " + self.agent_logs())
        return self.slot(n)

    def wrapper_by_hand(self) -> dict:
        """The wrapper as the runner starts it (§6.6: setsid, the lease acquired first), spawned
        by this test: real bin/agent_run.py, the stub agent as AGENT_BIN."""
        if not hasattr(self, "wt"):
            self.make_item()
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3)
        argv = [sys.executable, AGENT_RUN, "--lease", held["lease"], "--item", "pr-340",
                "--node", "fix", "--visit", "3", "--worktree", self.wt, "--branch", BRANCH,
                "--brief", "briefs/work/pr-340/r1-fix.md", "--prompt", FIX_PROMPT,
                "--model", MODEL, "--timeout", "120", "--nudges", "0",
                "--target-dir", self.orch / "targets" / "slot-1", "--fork-remote", "fork"]
        proc = self.popen(argv, env=self.agent_env(), log=self.tmp / "wrapper.log")
        slot = self.bound_slot(held["n"])
        self.assertEqual((slot["pid"], slot["pgid"]), (proc.pid, proc.pid),
                         "the lease names the setsid wrapper that leads its group")
        info = self.agent_info()
        return {"proc": proc, "lease": held["lease"], "n": held["n"], "pid": proc.pid,
                "start": slot["pid_start"], "agent": (info["pid"], info["start"]),
                "kid": (info["kid"], info["kid_start"])}

    def group_states(self, w: dict) -> dict:
        return {"wrapper": state_as(w["pid"], w["start"]), "agent": state_as(*w["agent"]),
                "kid": state_as(*w["kid"])}

    def loop(self, *args, timeout: float = 60):
        return self.call(["bash", LOOP, *args], timeout=timeout)


class AgentWrapper(ItemBase):
    def test_a_killed_wrapper_is_reaped_pid_gone_with_an_attempt_and_its_orphans_end(self):
        """kill -9 of the wrapper the REAL runner spawned (act_spawn, spawn_detached): nothing of
        it writes a result. The reaper frees the slot as pid-gone, counts one attempt, and first
        ends what the dead leader's group left running (OP-8); the next tick waits RETRY_DELAY_S
        instead of spawning the agent again."""
        self.make_item()
        env = self.agent_env()
        out = self.tick(env=env)
        spawned = self.actions("runner:spawn", node="fix", subject="pr-340")
        self.assertEqual(len(spawned), 1, out.stdout + out.stderr)
        slot = self.bound_slot()
        wrapper, wstart = slot["pid"], slot["pid_start"]
        self.track(wrapper, wstart, group=True)
        self.assertEqual(slot["pgid"], wrapper, "setsid: the wrapper leads its group (F33)")
        self.assertEqual(slot["lease"], spawned[0]["lease"])
        self.assertEqual(slot["holder"], {"subject": "pr-340", "node": "fix", "visit": 3,
                                          "lane": "work", "kind": "agent"})
        info = self.agent_info()
        orphans = [(info["pid"], info["start"]), (info["kid"], info["kid_start"])]
        for pid, start in orphans:
            self.assertEqual(stat_of(pid)["session"], wrapper, "the agent runs in its group")
        self.assertTrue(alive_as(wrapper, wstart))
        os.kill(wrapper, signal.SIGKILL)       # the wrapper this test's tick spawned (checked)
        self.assertTrue(wait_for(lambda: not alive_as(wrapper, wstart)))
        self.assertTrue(all(alive_as(*o) for o in orphans), "the agent outlived its wrapper")

        entries = self.reap()
        self.assertEqual(len(entries), 1, entries)
        entry = entries[0]
        self.assertEqual((entry["reason"], entry["action"], entry["subject"], entry["node"]),
                         ("pid-gone", "released", "pr-340", "fix"))
        self.assertEqual(entry["orphans"], "signalled-orphans:2", "OP-8: the group's leftovers")
        self.assertTrue(wait_for(lambda: not any(alive_as(*o) for o in orphans)),
                        "the dead wrapper's agent and its child still run")
        freed = self.slot()
        self.assertEqual(freed["state"], "free")
        self.assertEqual((freed["last"]["lease"], freed["last"]["outcome"]),
                         (slot["lease"], "reaped:pid-gone"))
        att = state.read("attempts", {})["fix:pr-340"]
        self.assertEqual((att["count"], att["last_code"]), (1, 1))
        self.assertIn("pid-gone", att["last_error"])
        self.assertIn("pid-gone", self.rec()["last_error"]["message"])
        self.assertIsNone(state.read(f"results/{slot['lease']}"), "a killed wrapper wrote none")

        self.tick(env=env)                      # inside RETRY_DELAY_S: not spawned again
        self.assertEqual(len(self.actions("runner:spawn", node="fix", subject="pr-340")), 1,
                         "the agent was spawned again")
        self.assertEqual(self.slot()["state"], "free")
        last = self.actions("decide", lane="work")[-1]
        self.assertIsNone(last["node"])
        self.assertTrue(any(s[1] == "pr-340" and "retry after" in s[2] for s in last["skipped"]),
                        last)

    def test_the_runner_killed_between_the_lease_and_the_spawn_leaves_an_unbound_lease(self):
        """The runner dies after lease.acquire, before the wrapper exists: the lease is unbound.
        It keeps the item busy (no second agent) until bind_by, then the reaper frees it as
        `unbound` - nothing is left held forever. The agent never ran, so it is the runner's
        fault (the orchestrator's ruling): a node backoff on (fix, pr-340), never an attempt."""
        self.make_item()
        marks = self.killed_tick(env=self.agent_env(LEASE_BIND_S="60"))
        self.assertEqual(marks, ["spawn fix pr-340"])
        held = self.slot()
        self.assertEqual((held["state"], held["pid"]), ("leased", None))
        self.assertEqual(self.rec()["next"]["node"], "fix")
        self.tick(env=self.agent_env())         # before bind_by: busy, nothing spawned
        self.assertEqual(self.slot()["lease"], held["lease"])
        last = self.actions("decide", lane="work")[-1]
        self.assertIsNone(last["node"])
        self.assertTrue(any(s[1] == "pr-340" and "busy" in s[2] for s in last["skipped"]), last)
        # bind_by passes (time travel on the slot: a minute of waiting proves nothing more)
        state.update("slots/1", lambda s: {**s, "bind_by": iso(time.time() - 1)}, "qa:time")
        entries = self.reap()
        self.assertEqual([(e["reason"], e["action"]) for e in entries], [("unbound", "released")])
        self.assertEqual(self.slot()["state"], "free")
        self.assertNotIn("fix:pr-340", state.read("attempts", {}) or {},
                         "the runner's fault: no attempt is counted")
        entry = (state.read("backoff", {}) or {}).get("node:fix:pr-340")
        self.assertIsNotNone(entry, f"no node backoff: {state.read('backoff', {})}")
        self.assertEqual((entry["failures"], entry["last_code"]), (1, 6))


class Reboot(ItemBase):
    def test_a_lease_of_another_boot_is_reaped_as_reboot_with_a_backoff_and_no_attempt(self):
        """The machine rebooted: the slot file survived, its boot id is not this boot's. The
        reaper frees it as `reboot` - a node backoff, never an attempt (not the agent's fault) -
        and nothing is signalled, even when the recorded pid is alive now (the test's sleep)."""
        self.make_item()
        proc, start, kid, kid_start = self.stranger()
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3)
        lease.bind(held["lease"], pid=proc.pid)
        state.update("slots/1", lambda s: {**s, "boot_id": "0" * 8 + "-qa-another-boot"},
                     "qa:reboot")
        stop = self.py(LEASE_PY, "signal", "--all", "STOP")
        self.assertEqual(stop.returncode, 0, stop.stdout + stop.stderr)
        self.assertIn(": gone", stop.stdout, "a lease of another boot names nothing of ours")
        entries = self.reap()
        self.assertEqual([(e["reason"], e["action"]) for e in entries], [("reboot", "released")])
        self.assertNotIn("orphans", entries[0], "a reboot signals nothing")
        self.assertEqual(self.slot()["last"]["outcome"], "reaped:reboot")
        self.assertNotIn("fix:pr-340", state.read("attempts", {}) or {}, "no attempt")
        self.assertEqual(state.read("backoff", {})["node:fix:pr-340"]["failures"], 1)
        time.sleep(0.1)
        self.assertEqual(state_as(proc.pid, start), "S", "the live process was signalled")
        self.assertEqual(state_as(kid, kid_start), "S")

    def test_a_changed_boot_id_in_process_is_a_reboot_too(self):
        """The same, with lease.boot_id monkeypatched (the tests' identity hook, §3.1)."""
        self.make_item()
        proc, start, _kid, _ks = self.stranger()
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3)
        lease.bind(held["lease"], pid=proc.pid)
        lease.boot_id = lambda: "qa-the-next-boot"
        entries = runner.reap_all(time.time())
        self.assertEqual([(e["reason"], e["action"]) for e in entries], [("reboot", "released")])
        self.assertNotIn("fix:pr-340", state.read("attempts", {}) or {})
        self.assertEqual(state.read("backoff", {})["node:fix:pr-340"]["failures"], 1)
        self.assertTrue(alive_as(proc.pid, start))


class PidReuse(ItemBase):
    def test_a_lease_on_a_reused_pid_is_never_signalled(self):
        """The lease's pid now belongs to another live process (the test's own `sh` with a
        child): its start time differs. STOP through lease.py and through `pause --freeze` is
        `refused:not ours` (not a failure: ours is gone); the reaper frees the lease as
        pid-reused - even while frozen, which only spares a silent lease - with an attempt and
        without the orphan sweep (that is for a dead leader only). The stranger and its child are
        never stopped, never killed."""
        self.make_item()
        proc, start, kid, kid_start = self.stranger()
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3)
        lease.bind(held["lease"], pid=proc.pid)
        state.update("slots/1", lambda s: {**s, "pid_start": s["pid_start"] - 1}, "qa:reused")
        stop = self.py(LEASE_PY, "signal", "--all", "STOP")
        self.assertEqual(stop.returncode, 0, stop.stdout + stop.stderr)
        self.assertIn("refused:not ours", stop.stdout)
        frozen = self.loop("pause", "--freeze")
        self.assertEqual(frozen.returncode, 0, frozen.stdout + frozen.stderr)
        self.assertIn("refused:not ours", frozen.stdout)
        time.sleep(0.2)
        self.assertEqual((state_as(proc.pid, start), state_as(kid, kid_start)), ("S", "S"),
                         "a process behind a reused pid was stopped")
        entries = self.reap()                   # frozen: a reused pid is reaped all the same
        self.assertEqual([(e["reason"], e["action"]) for e in entries],
                         [("pid-reused", "released")])
        self.assertNotIn("orphans", entries[0], "the orphan sweep is for a dead leader only")
        self.assertEqual(self.slot()["last"]["outcome"], "reaped:pid-reused")
        self.assertEqual(state.read("attempts", {})["fix:pr-340"]["count"], 1)
        resumed = self.loop("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        time.sleep(0.2)
        self.assertEqual((state_as(proc.pid, start), state_as(kid, kid_start)), ("S", "S"),
                         "a process behind a reused pid was signalled")


class Freeze(ItemBase):
    """loop_pause.sh with a temp ORCH_DIR, a temp crontab file and the refusing crontab stub, on
    a real wrapper (bin/agent_run.py) whose stub agent has a child: the group the lease names.
    The wrapper's heartbeat period is the default 30 s, longer than any of these tests, so no
    freeze here can land inside a heartbeat's state transaction (that case is QA-I-41's test)."""

    def age(self, seconds: int) -> None:
        """Time travel: the freeze began `seconds` ago, and nothing heartbeated since (a frozen
        process cannot)."""
        marker = self.orch / "locks" / "loop-paused"
        doc = json.loads(marker.read_text(encoding="utf-8"))
        doc["paused_at"] = iso(time.time() - seconds)
        marker.write_text(json.dumps(doc) + "\n", encoding="utf-8")
        state.update("slots/1", lambda s: {**s, "heartbeat": iso(time.time() - seconds)},
                     "qa:time", quiet=True)

    def test_freeze_stops_the_whole_group_and_resume_continues_it_without_a_reap(self):
        w = self.wrapper_by_hand()
        frozen = self.loop("pause", "--freeze")
        self.assertEqual(frozen.returncode, 0, frozen.stdout + frozen.stderr)
        self.assertIn("signalled-group", frozen.stdout)
        self.assertTrue(wait_for(lambda: set(self.group_states(w).values()) == {"T"}),
                        f"not every process of the group stopped: {self.group_states(w)}")
        self.age(3600)                          # an hour frozen
        before = self.slot()
        self.assertEqual(lease.expired(before, time.time()), "no-heartbeat",
                         "what a resume without a thaw would hand the reaper")
        self.assertEqual(self.reap(), [], "frozen: a silent lease is not reaped (§6.8)")
        self.assertEqual(self.slot()["state"], "leased")
        resumed = self.loop("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertIn("thawed 1 lease(s)", resumed.stdout)
        self.assertTrue(wait_for(lambda: "T" not in self.group_states(w).values()
                                 and None not in self.group_states(w).values()),
                        f"resume left part of the group frozen: {self.group_states(w)}")
        after = self.slot()
        self.assertGreaterEqual(epoch(after["deadline"]) - epoch(before["deadline"]), 3600 - 5)
        self.assertEqual(self.reap(), [], "the thaw renewed it: not reaped as silent")
        self.assertEqual(self.slot()["state"], "leased")
        self.assertIsNone(w["proc"].poll(), "resume must not end what it continues")
        self.assertTrue((self.tmp / "crontab").exists(), "resume reinstalled the block")

    def test_a_resume_retried_after_a_failed_continue_extends_the_deadline_once(self):
        """N18 under the v2.3 resume order (CONT, then thaw, then the marker: QA-I-41). A resume
        whose CONT fails (a slot lease.py cannot read: exit 6, after it signalled the readable
        leases) stops BEFORE the thaw: no deadline moves and the loop stays paused. The retry
        continues, thaws once - the deadline moves by the pause, once - and resumes. (Written
        for the v2.2 order, thaw then CONT, this test expected the failed attempt to thaw.)"""
        w = self.wrapper_by_hand()
        self.assertEqual(self.loop("pause", "--freeze").returncode, 0)
        self.assertTrue(wait_for(lambda: set(self.group_states(w).values()) == {"T"}))
        self.age(3600)
        d0 = epoch(self.slot()["deadline"])
        (self.orch / "state" / "slots" / "2.json").write_text("{not json", encoding="utf-8")
        failed = self.loop("resume")
        self.assertEqual(failed.returncode, 6, failed.stdout + failed.stderr)
        self.assertTrue((self.orch / "locks" / "loop-paused").exists(), "it stays paused")
        self.assertEqual(epoch(self.slot()["deadline"]), d0, "a resume whose CONT failed thawed")
        (self.orch / "state" / "slots" / "2.json").unlink()
        retried = self.loop("resume")
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertFalse((self.orch / "locks" / "loop-paused").exists())
        d2 = epoch(self.slot()["deadline"])
        self.assertGreaterEqual(d2 - d0, 3600 - 5, "the retry did not thaw")
        self.assertLess(d2 - d0, 3600 + 120, "the retried resume counted the pause twice")
        self.assertTrue(wait_for(lambda: "T" not in self.group_states(w).values()))
        self.assertEqual(self.reap(), [])

    def test_a_resume_retried_after_it_thawed_counts_the_pause_once(self):
        """N18 proper, in the v2.3 order: a resume that thawed and then could not finish - here
        the marker cannot be removed (locks/ read-only), so the loop stays paused - is retried.
        The retry thaws again with the same `since`, and lease.thaw, idempotent per pause, adds
        only the seconds since the first thaw: the pause counts once."""
        if os.geteuid() == 0:
            self.skipTest("root removes files from a read-only directory")
        w = self.wrapper_by_hand()
        self.assertEqual(self.loop("pause", "--freeze").returncode, 0)
        self.assertTrue(wait_for(lambda: set(self.group_states(w).values()) == {"T"}))
        self.age(3600)
        d0 = epoch(self.slot()["deadline"])
        locks = self.orch / "locks"
        os.chmod(locks, 0o555)
        self.addCleanup(os.chmod, locks, 0o755)
        failed = self.loop("resume")
        os.chmod(locks, 0o755)
        self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        self.assertIn("cannot remove", failed.stderr)
        self.assertTrue((locks / "loop-paused").exists(), "it stays paused")
        d1 = epoch(self.slot()["deadline"])
        self.assertGreaterEqual(d1 - d0, 3600 - 5, "the first resume thawed before it failed")
        retried = self.loop("resume")
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertFalse((locks / "loop-paused").exists())
        d2 = epoch(self.slot()["deadline"])
        self.assertGreaterEqual(d2, d1)
        self.assertLess(d2 - d0, 3600 + 120, "the retried resume counted the pause twice")
        self.assertTrue(wait_for(lambda: "T" not in self.group_states(w).values()))
        self.assertEqual(self.reap(), [])

    def test_a_frozen_group_whose_leader_is_killed_is_continued_then_reaped(self):
        """OP-8: the leader dies while frozen (SIGKILL is the one signal a stopped process acts
        on). resume's CONT reaches what is left of its group; the reaper then ends it and frees
        the slot as pid-gone with an attempt."""
        w = self.wrapper_by_hand()
        self.assertEqual(self.loop("pause", "--freeze").returncode, 0)
        self.assertTrue(wait_for(lambda: set(self.group_states(w).values()) == {"T"}))
        w["proc"].kill()                        # our own child, as the OOM killer would
        w["proc"].wait(timeout=10)
        resumed = self.loop("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertIn("signalled-orphans:2", resumed.stdout)
        self.assertRegex(resumed.stdout, r"note: the leader of slot 1 is gone; its 2 orphaned")
        self.assertTrue(wait_for(lambda: state_as(*w["agent"]) not in ("T", None)
                                 and state_as(*w["kid"]) not in ("T", None)),
                        f"the orphans were left stopped: {self.group_states(w)}")
        entries = self.reap()
        self.assertEqual([(e["reason"], e["action"]) for e in entries],
                         [("pid-gone", "released")])
        self.assertEqual(entries[0]["orphans"], "signalled-orphans:2")
        self.assertTrue(wait_for(lambda: not alive_as(*w["agent"]) and not alive_as(*w["kid"])))
        self.assertEqual(self.slot()["state"], "free")
        self.assertEqual(state.read("attempts", {})["fix:pr-340"]["count"], 1)

    def frozen_in_a_heartbeat(self, mode: str):
        """A bound lease whose holder `pause --freeze` stopped inside its heartbeat transaction.
        Returns (proc, start time, ready path, paused_at)."""
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3)
        ready = self.tmp / "holder.pid"
        proc = self.popen([sys.executable, "-c", HOLDER_FROZEN_IN_A_HEARTBEAT, BIN,
                           held["lease"], ready, mode])
        self.assertTrue(wait_for(ready.exists, 20), "the holder never entered its heartbeat")
        start = start_time(proc.pid)
        frozen = self.loop("pause", "--freeze", timeout=20)
        self.assertEqual(frozen.returncode, 0, frozen.stdout + frozen.stderr)
        self.assertTrue(wait_for(lambda: state_as(proc.pid, start) == "T"),
                        "the holder was not stopped inside its transaction")
        paused_at = json.loads((self.orch / "locks" / "loop-paused").read_text())["paused_at"]
        return proc, start, ready, paused_at

    def block(self) -> str:
        path = self.tmp / "crontab"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_a_group_frozen_inside_a_state_transaction_can_still_be_resumed(self):
        """QA-I-41, fixed: `pause --freeze` SIGSTOPs a wrapper inside its heartbeat - a state
        transaction, so it keeps locks/state.lock. resume sends its CONT first (§6.11: CONT,
        thaw, marker): the wrapper finishes the heartbeat and lets the lock go, and only then
        does lease.py thaw take the lock. resume exits 0, the lease is thawed for this pause,
        the marker is removed and the crontab block reinstalled."""
        proc, start, ready, paused_at = self.frozen_in_a_heartbeat("once")
        t0 = time.monotonic()
        resumed = self.loop("resume", timeout=30)
        self.assertIsNotNone(resumed.returncode, "resume hung on the state lock")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertLess(time.monotonic() - t0, 20)
        self.assertTrue(wait_for(lambda: Path(f"{ready}.done").exists(), 10),
                        "continued, the holder never finished its heartbeat")
        self.assertNotEqual(state_as(proc.pid, start), "T", "the CONT did not land")
        slot = self.slot()
        self.assertEqual(slot["state"], "leased")
        self.assertEqual((slot.get("thaw") or {}).get("since"), paused_at,
                         f"the lease was not thawed for this pause: {slot}")
        self.assertFalse((self.orch / "locks" / "loop-paused").exists(), "the marker stayed")
        self.assertIn("# BEGIN woodwork-orch", self.block(), "the block was not reinstalled")

    def test_a_holder_that_never_releases_the_state_lock_keeps_the_loop_paused(self):
        """The safe failure of the same case: a holder that keeps locks/state.lock even once
        continued. resume's CONT lands, then lease.py thaw gives up after its bounded lock wait
        (THAW_LOCK_WAIT_S, 3 s): resume exits 6 within seconds - no deadlock - the marker stays
        and the crontab block is not reinstalled, so no tick runs against leases that were not
        thawed (a retry once the lock is free is safe: thaw is idempotent per pause)."""
        proc, start, ready, _paused_at = self.frozen_in_a_heartbeat("never")
        t0 = time.monotonic()
        resumed = self.loop("resume", timeout=30)
        elapsed = time.monotonic() - t0
        self.assertIsNotNone(resumed.returncode, "resume hung on the state lock (a deadlock)")
        self.assertEqual(resumed.returncode, 6, resumed.stdout + resumed.stderr)
        self.assertLess(elapsed, 15, f"resume took {elapsed:.1f} s: the lock wait is unbounded")
        self.assertNotEqual(state_as(proc.pid, start), "T", "the CONT (step 1) did not land")
        self.assertFalse(Path(f"{ready}.done").exists(), "the holder was meant to keep the lock")
        self.assertTrue((self.orch / "locks" / "loop-paused").exists(), "the marker was removed")
        self.assertNotIn("# BEGIN woodwork-orch", self.block(), "the block was reinstalled")


# --------------------------------------------------------------------------- the publisher

GH_STUB = r'''#!{python}
import json, os, signal, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
U, OWNER, BRANCH = {upstream!r}, {owner!r}, {branch!r}
argv = sys.argv[1:]
entry = {{"argv": argv}}
for flag in ("--input", "--body-file"):
    if flag in argv and argv.index(flag) + 1 < len(argv):
        try:
            entry[flag] = Path(argv[argv.index(flag) + 1]).read_text(encoding="utf-8")
        except OSError:
            entry[flag] = None
with open(HERE / "gh-log.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\n")
st = json.loads((HERE / "gh-state.json").read_text(encoding="utf-8"))
def save():
    (HERE / "gh-state.tmp").write_text(json.dumps(st), encoding="utf-8")
    os.replace(HERE / "gh-state.tmp", HERE / "gh-state.json")
def row(p):
    return {{"number": p["number"], "state": "open", "draft": p["draft"], "body": p["body"],
            "html_url": "https://github.com/%s/pull/%d" % (U, p["number"]),
            "head": {{"ref": BRANCH, "sha": "0" * 40, "repo": {{"owner": {{"login": OWNER}}}}}},
            "base": {{"ref": "develop"}}}}
def find(n):
    return next((p for p in st["prs"] if p["number"] == n), None)
if argv[:4] == ["api", "-X", "GET", "repos/%s/pulls" % U]:
    print(json.dumps([row(p) for p in st["prs"] if p["open"]]))
    sys.exit(0)
if argv[:2] == ["pr", "create"]:
    if any(p["open"] for p in st["prs"]):
        sys.stderr.write('a pull request for branch "%s:%s" into branch "develop" already '
                         'exists\n' % (OWNER, BRANCH))
        sys.exit(1)
    n = st["next"]
    st["next"] = n + 1
    st["prs"].append({{"number": n, "draft": "--draft" in argv, "open": True,
                      "body": entry.get("--body-file") or ""}})
    save()
    if os.environ.get("QA_GH_KILL_AFTER") == "pr-create":
        os.kill(os.getppid(), signal.SIGKILL)     # GitHub has the PR; publish never hears it
        sys.exit(0)
    print("https://github.com/%s/pull/%d" % (U, n))
    sys.exit(0)
if len(argv) >= 2 and argv[0] == "api" and argv[1].startswith("repos/%s/pulls/" % U):
    p = find(int(argv[1].rsplit("/", 1)[1]))
    print(json.dumps({{"number": p["number"], "body": p["body"], "draft": p["draft"]}}))
    sys.exit(0)
if argv[:3] == ["api", "-X", "PATCH"]:
    p = find(int(argv[3].rsplit("/", 1)[1]))
    p["body"] = json.loads(entry["--input"])["body"]
    save()
    if os.environ.get("QA_GH_KILL_AFTER") == "patch":
        os.kill(os.getppid(), signal.SIGKILL)     # the body is written; nothing after it ran
        sys.exit(0)
    print(json.dumps({{"number": p["number"]}}))
    sys.exit(0)
if argv[:2] == ["pr", "ready"]:
    find(int(argv[2]))["draft"] = False
    save()
    if os.environ.get("QA_GH_KILL_AFTER") == "ready":
        os.kill(os.getppid(), signal.SIGKILL)     # the PR is ready; S14 never ran
    sys.exit(0)
sys.stderr.write("gh stub: no rule for %s\n" % json.dumps(argv))
sys.exit(97)
'''

# git, first on the publisher's PATH only: it logs every call, and QA_KILL_AT makes it run the
# real command and then SIGKILL its parent (the publisher) - the crash right AFTER that step:
#   commit-tree  the squash commit exists, the branch has not moved (between commit-tree and
#                the compare-and-swap update-ref, M12)
#   squash       the compare-and-swap `update-ref -m … refs/heads/<branch> <new> <old>` landed
#   push         the push landed (the fork carries it), nothing after it ran
# QA_FAIL_LS_REMOTE_AFTER_PUSH: once a push landed, every ls-remote fails (the read-back of S12).
GIT_SHIM = r'''#!/bin/sh
{{ for a in "$@"; do printf '%s\037' "$a"; done; printf '\n'; }} >> '{log}'
hit=""
case "${{QA_KILL_AT:-}}" in
  commit-tree) [ "$1" = commit-tree ] && hit=1 ;;
  squash) [ "$1" = update-ref ] && [ "$2" = -m ] && hit=1 ;;
  push) [ "$1" = push ] && hit=1 ;;
esac
if [ -n "$hit" ]; then
  '{git}' "$@"
  rc=$?
  kill -9 "$PPID"
  exit $rc
fi
if [ -n "${{QA_FAIL_LS_REMOTE_AFTER_PUSH:-}}" ]; then
  if [ "$1" = ls-remote ] && [ -e '{pushed}' ]; then
    echo "fatal: qa: the fork cannot be read right now" >&2
    exit 128
  fi
  if [ "$1" = push ]; then
    '{git}' "$@"
    rc=$?
    [ $rc -eq 0 ] && : > '{pushed}'
    exit $rc
  fi
fi
exec '{git}' "$@"
'''


class PublishWorld:
    """origin.git (the upstream, develop = D0), fork.git (our fork: its update hook logs every
    ref a push moved), a clone with a linked worktree on BRANCH from origin/develop, the
    stateful gh stub (GH_BIN, outside the PATH) and the git shim (first on the publisher's PATH).

    published=True: the first publication happened - the fork carries P (C1+C2 squashed on D0),
    PR #340 is open and ready, the worktree is P plus one fix commit (a fix round, gated).
    published=False: the implementer pushed C1 (the head the loop vouches for, PG-1), no PR."""

    def __init__(self, t: Base, *, published: bool, name: str = "pub", draft_claim: bool = False):
        self.t = t
        root = self.root = t.tmp / name
        root.mkdir()
        g = t.g
        self.origin, self.fork = root / "origin.git", root / "fork.git"
        g(root, "init", "-q", "--bare", "-b", "develop", self.origin)
        g(root, "init", "-q", "--bare", "-b", "develop", self.fork)
        hook = self.fork / "hooks" / "update"
        hook.write_text(f"#!/bin/sh\nprintf '%s %s %s\\n' \"$1\" \"$2\" \"$3\" >> "
                        f"'{root / 'fork-updates.log'}'\n", encoding="utf-8")
        hook.chmod(0o755)
        seed = root / "seed"
        g(root, "init", "-q", "-b", "develop", seed)
        self.d0 = t.commit(seed, {"README.md": "Woodwork\n", "src/lib.rs": "pub fn lib() {}\n"},
                           "D0: the base")
        g(seed, "remote", "add", "origin", self.origin)
        g(seed, "push", "-q", "origin", "develop")
        self.local = root / "local"
        g(root, "clone", "-q", "-b", "develop", self.origin, self.local)
        g(self.local, "remote", "add", "fork", self.fork)
        self.wt = root / "wt"
        g(self.local, "worktree", "add", "-q", "-b", BRANCH, self.wt, "origin/develop")
        self.c1 = t.commit(self.wt, {"src/cutlist.rs": "pub fn boards() {}\n"},
                           "Cut list: only Woodwork's own parts are listed as boards (#334)")
        self.c2 = t.commit(self.wt, {"tests/cutlist.rs": "#[test]\nfn t() {}\n"},
                           "Cut list: the test for a body the user made")
        self.p = None
        prs = []
        if published:
            self.p = g(self.wt, "commit-tree", self.rev("HEAD^{tree}"), "-p", self.d0, "-m",
                       "Cut list: only Woodwork's own parts are listed as boards (#334)")
            g(self.wt, "update-ref", "HEAD", self.p, self.c2)
            g(self.wt, "push", "-q", "fork", f"{self.p}:refs/heads/{BRANCH}")
            self.fix = t.commit(self.wt, {"src/cutlist.rs": "pub fn boards() { /* fixed */ }\n"},
                                "Fix: the CodeRabbit finding")
            prs = [{"number": 340, "draft": False, "open": True, "body": BODY}]
        else:
            g(self.wt, "push", "-q", "fork", f"{self.c1}:refs/heads/{BRANCH}")
            if draft_claim:   # CLAIM_MODE=draft-pr: the claim's draft PR, with the claim's body
                prs = [{"number": 400, "draft": True, "open": True,
                        "body": "Closes #334\n\n(claimed by the loop)\n"}]
        (root / "fork-updates.log").write_text("", encoding="utf-8")
        self.body_file = root / "body.md"
        self.body_file.write_text(BODY, encoding="utf-8")
        stub = root / "gh"
        stub.mkdir()
        (stub / "gh").write_text(GH_STUB.format(python=sys.executable, upstream=UPSTREAM,
                                                owner=OWNER, branch=BRANCH), encoding="utf-8")
        (stub / "gh").chmod(0o755)
        (stub / "gh-state.json").write_text(json.dumps({"next": 401 if prs else 400,
                                                        "prs": prs}), encoding="utf-8")
        shim = root / "shim"
        shim.mkdir()
        self.git_log = root / "git.log"
        self.git_log.write_text("", encoding="utf-8")
        (shim / "git").write_text(GIT_SHIM.format(log=self.git_log, git=shutil.which("git"),
                                                  pushed=root / "pushed.flag"), encoding="utf-8")
        (shim / "git").chmod(0o755)
        self.env = dict(t.env, GH_BIN=str(stub / "gh"),
                        PATH=f"{shim}{os.pathsep}{t.env['PATH']}")

    def rev(self, spec: str, cwd=None) -> str:
        return self.t.g(cwd or self.wt, "rev-parse", "--verify", spec)

    def fork_head(self) -> str:
        out = self.t.g(self.root, "ls-remote", "--heads", self.fork, f"refs/heads/{BRANCH}")
        return out.split()[0] if out else ""

    def parents(self, sha: str) -> list[str]:
        return self.t.g(self.fork, "rev-list", "--parents", "-n", "1", sha).split()[1:]

    def tree(self, sha: str) -> str:
        return self.t.g(self.fork, "rev-parse", f"{sha}^{{tree}}")

    def fork_updates(self) -> list[str]:
        return [x for x in (self.root / "fork-updates.log").read_text().splitlines() if x]

    def gh_calls(self, *prefix) -> list[dict]:
        log = self.root / "gh" / "gh-log.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return [e for e in map(json.loads, lines) if e["argv"][:len(prefix)] == list(prefix)]

    def git_calls(self, sub: str) -> list[list[str]]:
        lines = self.git_log.read_text(encoding="utf-8").splitlines()
        return [a for a in (x.split("\x1f")[:-1] for x in lines if x) if a[:1] == [sub]]

    def mark_logs(self) -> tuple[int, int]:
        """Where the logs end now: what the next run calls is what comes after."""
        return (len(self.git_log.read_text().splitlines()),
                len(self.gh_calls()))

    def calls_since(self, mark: tuple[int, int], sub: str) -> list[list[str]]:
        lines = self.git_log.read_text(encoding="utf-8").splitlines()[mark[0]:]
        return [a for a in (x.split("\x1f")[:-1] for x in lines if x) if a[:1] == [sub]]

    def publish(self, *args, **env):
        return self.t.call([sys.executable, PUBLISH, *args], env=dict(self.env, **env),
                          cwd=self.root, timeout=120)

    def item(self, key: str, **fields) -> dict:
        now = time.time()
        rec = work.new_record(key, created_by="adopt", now=iso(now - 7200), pr=fields.pop("pr", None),
                              issue=334, branch=BRANCH, worktree=str(self.wt),
                              node=fields.pop("node", "publish-update"))
        rec.update(head=self.rev("HEAD"), head_tree=self.rev("HEAD^{tree}"), dirty=False,
                   on_branch=True, measured_at=iso(now - 300), visit=7, node_since=iso(now - 60))
        rec.update(fields)
        state.write(f"work/{key}", rec, "qa:seed")
        return rec


class Publish(Base):
    def update(self, w: PublishWorld, **env):
        return w.publish("--update", "--worktree", w.wt, "--branch", BRANCH, "--item", "pr-340",
                         "--gated-sha", w.fix, "--expect-remote", w.p, **env)

    def first(self, w: PublishWorld, **env):
        return w.publish("--first", "--worktree", w.wt, "--branch", BRANCH, "--item", "issue-334",
                         "--gated-sha", w.c2, "--title", TITLE, "--body-file", w.body_file,
                         "--expect-remote", w.c1, **env)

    def ok(self, res) -> dict:
        self.assertEqual(res.returncode, 0, f"exit {res.returncode}\n{res.stdout}\n{res.stderr}")
        return json.loads(res.stdout)

    def killed(self, res) -> None:
        self.assertEqual(res.returncode, -signal.SIGKILL,
                         f"the publisher was not killed: {res.returncode}\n{res.stderr}")

    def assert_one_publication(self, w: PublishWorld, gated: str) -> str:
        head = w.fork_head()
        self.assertEqual(len(w.fork_updates()), 1, f"pushes: {w.fork_updates()}")
        self.assertEqual(w.parents(head), [w.d0], "one commit on the merge-base")
        self.assertEqual(w.tree(head), w.rev(f"{gated}^{{tree}}"), "the gated tree")
        return head

    # -- --update: a fix round under the open PR ----------------------------------------------
    def updated_world(self) -> PublishWorld:
        w = PublishWorld(self, published=True)
        w.item("pr-340", pr=340, fork_head=w.p, fork_expect=w.p)
        return w

    def test_update_killed_between_commit_tree_and_update_ref_squashes_again_and_pushes_once(self):
        w = self.updated_world()
        self.killed(self.update(w, QA_KILL_AT="commit-tree"))
        self.assertEqual(w.rev("HEAD"), w.fix, "the branch never moved: only a dangling commit")
        self.assertEqual(w.fork_updates(), [])
        mark = w.mark_logs()
        res = self.ok(self.update(w))
        self.assertIsNone(res["resumed"], "nothing of the killed run counts: squashed once more")
        self.assertEqual(len(w.calls_since(mark, "commit-tree")), 1)
        head = self.assert_one_publication(w, w.fix)
        rec = state.read("work/pr-340")
        self.assertEqual((rec["published"]["sha"], rec["fork_expect"], rec["fork_head"]),
                         (head, head, head))

    def test_update_killed_after_the_squash_resumes_squashed_and_pushes_once(self):
        w = self.updated_world()
        self.killed(self.update(w, QA_KILL_AT="squash"))
        squashed = w.rev("HEAD")
        self.assertNotEqual(squashed, w.fix)
        self.assertEqual(w.fork_updates(), [], "killed before the push")
        mark = w.mark_logs()
        res = self.ok(self.update(w))
        self.assertEqual(res["resumed"], "squashed")
        self.assertEqual(w.calls_since(mark, "commit-tree"), [], "no second squash")
        self.assertEqual(self.assert_one_publication(w, w.fix), squashed)
        self.assertEqual(state.read("work/pr-340")["published"]["sha"], squashed)

    def test_update_killed_after_the_push_resumes_pushed_without_a_second_push(self):
        w = self.updated_world()
        self.killed(self.update(w, QA_KILL_AT="push"))
        pushed = w.fork_head()
        self.assertEqual(len(w.fork_updates()), 1)
        self.assertIsNone(state.read("work/pr-340")["published"], "killed before S14")
        mark = w.mark_logs()
        res = self.ok(self.update(w))     # --expect-remote still names the round's start
        self.assertEqual(res["resumed"], "pushed")
        self.assertEqual(w.calls_since(mark, "push"), [], "no second push")
        self.assertEqual(self.assert_one_publication(w, w.fix), pushed)
        rec = state.read("work/pr-340")
        self.assertEqual((rec["published"]["sha"], rec["fork_expect"]), (pushed, pushed))

    def test_a_failed_update_whose_push_landed_records_the_pushed_sha_as_fork_expect(self):
        # QA-I-40: --update pushes S, then the read-back of S12 (ls-remote) fails: exit 6 and a
        # partial record - but progress["p"] is set only after push() returns, and the read-back
        # raises inside push(), so W:fork_expect stays the old head (bin/publish.py _mutate,
        # push). The spec (§7.1 v2.2 partial record, spec-changes v2.2 qa item 3) wants the
        # pushed sha: the loop vouches for its own push.
        w = self.updated_world()
        res = self.update(w, QA_FAIL_LS_REMOTE_AFTER_PUSH="1")
        self.assertEqual(res.returncode, 6, res.stderr)
        pushed = w.fork_head()
        self.assertNotEqual(pushed, w.p, "the push landed")
        rec = state.read("work/pr-340")
        self.assertIsNone(rec["published"], "a publication that failed is not recorded as one")
        self.assertEqual(rec["fork_expect"], pushed, "W:fork_expect is not the pushed sha")

    def test_a_failed_update_whose_push_landed_converges_on_the_retry(self):
        """Whatever the partial record says, the retry (the same --expect-remote) finds the
        fork carrying this publication and goes on without a second push."""
        w = self.updated_world()
        self.assertEqual(self.update(w, QA_FAIL_LS_REMOTE_AFTER_PUSH="1").returncode, 6)
        pushed = w.fork_head()
        mark = w.mark_logs()
        res = self.ok(self.update(w))
        self.assertEqual(res["resumed"], "pushed")
        self.assertEqual(w.calls_since(mark, "push"), [])
        self.assertEqual(self.assert_one_publication(w, w.fix), pushed)
        self.assertEqual(state.read("work/pr-340")["fork_expect"], pushed)

    def test_an_external_push_is_never_force_pushed_over_after_a_rebase(self):
        """C-1 (v2.3; QA-I-03 of the fake world, review 2a C-1): someone else pushes X onto our
        PR's branch, and a human rebases the worktree onto the moved base, as the rebase task
        says ("do not push") - the rebased branch does not contain X. adopt observed the fork at
        X (fork_head), but nothing vouched for it: no advance writes fork_expect any more, and
        `{fork_expect}` is always W:fork_expect (M-2). So the engine's own render of
        publish-update names the loop's last push P in --expect-remote, and the REAL publish.py
        finds the fork at X instead: exit 6 "another writer", no push, X stays on the fork."""
        import workflow  # noqa: PLC0415 - the engine renders the argv the runner would run
        w = PublishWorld(self, published=True)
        other = w.root / "other"
        self.g(w.root, "clone", "-q", "-b", BRANCH, w.fork, other)
        theirs = self.commit(other, {"NOTES.md": "pushed by someone else\n"},
                             "Someone else's commit on our branch")
        self.g(other, "push", "-q", "origin", BRANCH)
        self.assertEqual(w.fork_head(), theirs)
        upstream = w.root / "upstream-clone"
        self.g(w.root, "clone", "-q", "-b", "develop", w.origin, upstream)
        self.commit(upstream, {"docs/usage.md": "The base moved.\n"}, "D1: upstream moves")
        self.g(upstream, "push", "-q", "origin", "develop")
        self.g(w.wt, "fetch", "-q", "origin")
        self.g(w.wt, "rebase", "-q", "origin/develop")       # the human's rebase, not pushed
        gated, tree = w.rev("HEAD"), w.rev("HEAD^{tree}")
        before = w.fork_updates()
        now = time.time()
        state.write("snapshot", {"fetched_at": iso(now - 60), "prs": [
            {"number": 340, "draft": False, "sha": theirs, "mergeable": True,
             "updated_at": iso(now - 600), "pushed_at": iso(now - 600)}],
            "issues": [], "pr_comments": {}}, "qa:seed")
        verdict = {"sha": gated, "tree": tree, "verdict": "green", "at": iso(now - 120)}
        rec = w.item("pr-340", pr=340, node="gate-e2e", visit=9, fork_head=theirs,
                     fork_head_at=iso(now - 90), fork_expect=w.p, pr_known_since=iso(now - 7200),
                     verdicts={"fast": {**verdict, "behind": 0, "files": ["src/cutlist.rs"],
                                        "failed": []},
                               "e2e": {**verdict, "summary": "PASS", "dirty_after": []},
                               "review": None})
        self.assertEqual(rec["fork_expect"], w.p)
        d = workflow.decide(workflow.View.load(), "work")
        self.assertEqual((d["node"], d["accion"], d["subject"]), ("publish-update", "run", "pr-340"),
                         d["why"])
        args = d["args"]
        self.assertEqual(args[args.index("--expect-remote") + 1], w.p,
                         "{fork_expect} is W:fork_expect, never the observed fork head")
        res = w.publish(*args)
        self.assertEqual(res.returncode, 6, f"{res.stdout}\n{res.stderr}")
        self.assertIn("another writer", res.stderr)
        self.assertEqual(w.fork_head(), theirs, "the other writer's commit was overwritten")
        self.assertEqual(w.fork_updates(), before, "publish pushed")
        self.assertEqual((state.read("work/pr-340") or {}).get("published"), None)

    def test_update_without_expect_remote_is_2_and_touches_nothing(self):
        """B3: every --update names the fork head the loop vouches for."""
        w = self.updated_world()
        res = w.publish("--update", "--worktree", w.wt, "--branch", BRANCH, "--item", "pr-340",
                        "--gated-sha", w.fix)
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("--expect-remote", res.stderr)
        self.assertEqual((w.git_calls("push"), w.gh_calls(), w.fork_updates()), ([], [], []))
        self.assertEqual(w.rev("HEAD"), w.fix)

    # -- --first and create: the first publication --------------------------------------------
    def first_world(self) -> PublishWorld:
        w = PublishWorld(self, published=False)
        w.item("issue-334", node="publish", fork_head=w.c1, fork_expect=w.c1)
        return w

    def assert_one_pr(self, w: PublishWorld) -> None:
        self.assertEqual(len(w.gh_calls("pr", "create")), 1, "a second PR was asked for")
        st = json.loads((w.root / "gh" / "gh-state.json").read_text())
        self.assertEqual([p["number"] for p in st["prs"]], [400])

    def test_first_killed_after_the_squash_pushes_once_and_creates_one_pr(self):
        w = self.first_world()
        self.killed(self.first(w, QA_KILL_AT="squash"))
        self.assertEqual(w.fork_head(), w.c1, "killed before the push")
        mark = w.mark_logs()
        res = self.ok(self.first(w))
        self.assertEqual((res["resumed"], res["number"]), ("squashed", 400))
        self.assertEqual(w.calls_since(mark, "commit-tree"), [])
        head = self.assert_one_publication(w, w.c2)
        self.assert_one_pr(w)
        rec = state.read("work/issue-334")
        self.assertEqual((rec["pr"], rec["published"]["mode"], rec["fork_expect"]),
                         (400, "create", head))

    def test_first_killed_after_the_push_creates_the_pr_without_a_second_push(self):
        w = self.first_world()
        self.killed(self.first(w, QA_KILL_AT="push"))
        pushed = w.fork_head()
        self.assertEqual(w.gh_calls("pr", "create"), [])
        mark = w.mark_logs()
        res = self.ok(self.first(w))
        self.assertEqual((res["resumed"], res["number"]), ("pushed", 400))
        self.assertEqual(w.calls_since(mark, "push"), [], "no second push")
        self.assertEqual(self.assert_one_publication(w, w.c2), pushed)
        self.assert_one_pr(w)

    def test_first_killed_after_gh_pr_create_never_creates_a_second_pr(self):
        """GitHub has PR #400; the publisher died before it heard the number. The re-run finds
        our ready PR (Minor 8: converge as an update, recorded `ready`), pushes nothing more and
        asks for no second PR."""
        w = self.first_world()
        self.killed(self.first(w, QA_GH_KILL_AFTER="pr-create"))
        self.assertIsNone(state.read("work/issue-334")["pr"], "killed before anything recorded")
        mark = w.mark_logs()
        res = self.ok(self.first(w))
        self.assertEqual((res["number"], res["resumed"]), (400, "readied"))
        self.assertEqual(w.calls_since(mark, "push"), [])
        self.assert_one_publication(w, w.c2)
        self.assert_one_pr(w)
        rec = state.read("work/issue-334")
        self.assertEqual((rec["pr"], rec["published"]["mode"]), (400, "ready"))

    def test_create_killed_after_gh_pr_create_reports_the_existing_pr(self):
        """The human's create mode (v1 flags, no --item): the re-run reports the PR, exit 0."""
        w = PublishWorld(self, published=False)
        args = ("--worktree", w.wt, "--branch", BRANCH, "--title", TITLE, "--body-file",
                w.body_file, "--reviewed-sha", w.c2)
        self.killed(w.publish(*args, QA_GH_KILL_AFTER="pr-create"))
        mark = w.mark_logs()
        res = self.ok(w.publish(*args))
        self.assertEqual((res["existing"], res["number"]), (True, 400))
        self.assertEqual(w.calls_since(mark, "push"), [])
        self.assert_one_publication(w, w.c2)
        self.assert_one_pr(w)


    def test_create_killed_at_each_git_step_publishes_once(self):
        """The human's create mode, without --expect-remote: the fork holds the implementer's C1,
        which this worktree accounts for (an ancestor of HEAD - after the squash, of ORIG_HEAD).
        Killed after commit-tree, after the squash and after the push: each re-run exits 0
        with one push and one PR in all."""
        for kill, resumed in (("commit-tree", None), ("squash", "squashed"), ("push", "pushed")):
            with self.subTest(kill=kill):
                w = PublishWorld(self, published=False, name=f"create-{kill}")
                args = ("--worktree", w.wt, "--branch", BRANCH, "--title", TITLE, "--body-file",
                        w.body_file, "--reviewed-sha", w.c2)
                self.killed(w.publish(*args, QA_KILL_AT=kill))
                mark = w.mark_logs()
                res = self.ok(w.publish(*args))
                self.assertEqual((res["resumed"], res["number"]), (resumed, 400))
                self.assertEqual(len(w.calls_since(mark, "push")), 0 if kill == "push" else 1)
                self.assert_one_publication(w, w.c2)
                self.assert_one_pr(w)

    def test_first_on_the_claims_draft_killed_at_each_step_readies_it_once(self):
        """--first with the claim's draft PR (CLAIM_MODE=draft-pr): push, PATCH the body, read
        it back, `gh pr ready`. Killed after the push, after the PATCH and after the ready: the
        re-run exits 0 - one push, at most one PATCH, one ready, and `published` recorded."""
        for kill, how in (("push", {"QA_KILL_AT": "push"}), ("patch", {"QA_GH_KILL_AFTER": "patch"}),
                          ("ready", {"QA_GH_KILL_AFTER": "ready"})):
            with self.subTest(kill=kill):
                w = PublishWorld(self, published=False, name=f"claim-{kill}", draft_claim=True)
                w.item("issue-334", node="publish", pr=400, fork_head=w.c1, fork_expect=w.c1)
                self.killed(self.first(w, **how))
                res = self.ok(self.first(w))
                self.assertEqual(res["number"], 400)
                self.assertEqual(res["resumed"], "readied" if kill == "ready" else "pushed")
                self.assert_one_publication(w, w.c2)
                self.assertEqual(len(w.gh_calls("api", "-X", "PATCH")), 1, "the body twice")
                self.assertEqual(len(w.gh_calls("pr", "ready")), 1, "readied twice")
                self.assertEqual(w.gh_calls("pr", "create"), [], "a claim is never created again")
                st = json.loads((w.root / "gh" / "gh-state.json").read_text())
                self.assertEqual([(p["number"], p["draft"], p["body"]) for p in st["prs"]],
                                 [(400, False, BODY)])
                rec = state.read("work/issue-334")
                self.assertEqual((rec["published"]["mode"], rec["pr"], rec["fork_expect"]),
                                 ("ready", 400, w.fork_head()))


# --------------------------------------------------------------------------- state transactions

class Journal(Base):
    def seed(self) -> None:
        state.write("queue", [{"id": "cr-1", "kind": "coderabbit", "status": "new", "note": ""}],
                    "qa:seed")
        state.write("work/pr-340", {"key": "pr-340", "node": "waiting", "visit": 0}, "qa:seed")
        state.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "Lx"}, "qa:seed")
        state.write("results/L20261201T120000-pr-340-fix-abcd",
                    {"schema": 1, "lease": "L20261201T120000-pr-340-fix-abcd", "subject": "pr-340",
                     "node": "fix", "consumed_at": iso()}, "qa:seed")

    def whole(self) -> None:
        self.assertEqual(state.read("queue")[0]["status"], "done")
        self.assertEqual(state.read("work/pr-340")["node"], "take")
        self.assertEqual(state.read("slots/1")["state"], "free")
        self.assertIsNone(state.read("results/L20261201T120000-pr-340-fix-abcd"))
        archived = self.orch / "state" / "archive" / "results" / \
            "L20261201T120000-pr-340-fix-abcd.json"
        self.assertTrue(archived.exists(), "the move was not replayed")
        self.assertFalse((self.orch / "state" / ".journal.json").exists())

    def test_a_transaction_killed_after_its_journal_is_replayed_whole_by_the_next_writer(self):
        for point in ("first-op", "mid-ops", "history", "unlink"):
            with self.subTest(point=point):
                for sub in ("state", "history.jsonl"):
                    p = self.orch / sub
                    if p.is_dir():
                        shutil.rmtree(p)
                    elif p.exists():
                        p.unlink()
                self.seed()
                res = self.call([sys.executable, "-c", KILLED_TX, BIN, point])
                self.assertEqual(res.returncode, -signal.SIGKILL, res.stdout + res.stderr)
                journal = self.orch / "state" / ".journal.json"
                self.assertTrue(journal.exists(), "the kill came after the journal")
                tx = json.loads(journal.read_text())["tx"]
                if point == "first-op":
                    self.assertEqual(state.read("queue")[0]["status"], "new",
                                     "nothing applied before the replay")
                if point == "mid-ops":   # a prefix of the transaction is on disk until the replay
                    self.assertEqual(json.loads((self.orch / "state" / "queue.json")
                                                .read_text())[0]["status"], "done")
                    self.assertEqual(json.loads((self.orch / "state" / "slots" / "1.json")
                                                .read_text())["state"], "leased")
                # the next writer: another process, through the state.py CLI
                nxt = self.call([sys.executable, STATE_PY, "set", "answers", "-"],
                               stdin=json.dumps({"ask-pr-340-v1": {"answer": None}}))
                self.assertEqual(nxt.returncode, 0, nxt.stdout + nxt.stderr)
                self.whole()
                self.assertEqual(state.read("answers"), {"ask-pr-340-v1": {"answer": None}})
                lines = [h for h in self.history() if h.get("tx") == tx]
                self.assertEqual(len(lines), 4, f"{point}: the history of the transaction "
                                                f"must appear once: {lines}")
                self.assertEqual({h["action"] for h in lines},
                                 {"qa:crash:queue", "qa:crash:work/pr-340", "qa:crash:slots/1",
                                  "qa:crash:results/L20261201T120000-pr-340-fix-abcd"})


# --------------------------------------------------------------------------- the runner itself

class RunnerKilled(ItemBase):
    """B1: the runner writes W:next before it runs a node; killed after the node's child exited
    and before the advance, the next tick must advance through W:next - never run it again."""

    def waiting_with_a_new_task(self) -> None:
        self.make_item(node="waiting", visit=0, open_round=False)
        now = time.time()
        state.write("snapshot", {"fetched_at": iso(now - 60), "prs": [
            {"number": 340, "draft": False, "sha": self.head0, "mergeable": True,
             "updated_at": iso(now - 3600), "pushed_at": iso(now - 3600)}],
            "issues": [{"number": 334, "body_sha256": "c" * 64}], "pr_comments": []}, "qa:seed")
        state.mark("triage", **state.inputs("triage"), legacy_before=iso(now - 86400 * 30))

    def node_logs(self, node: str, key: str = "pr-340") -> list[Path]:
        return sorted((self.orch / "logs" / "nodes").glob(f"*/{node}-{key}-*.log"))

    def test_killed_after_take_exited_the_next_tick_advances_without_running_it_again(self):
        self.waiting_with_a_new_task()
        marks = self.killed_tick()
        self.assertEqual(marks, ["take pr-340 0"], "the real task.py take ran and exited 0")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"]), ("waiting", 0), "killed before the advance")
        self.assertEqual((rec["next"]["node"], rec["next"]["run_visit"]), ("take", 1))
        self.assertEqual(rec["round"]["tasks"], [TASK], "take recorded its outcome")
        self.assertIsNotNone(rec["running"], "the dead runner left its marker")
        self.assertEqual(len(self.node_logs("take")), 1)
        self.tick("--max-steps", "1")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["next"], rec["running"]),
                         ("take", 1, None, None))
        self.assertEqual(len(self.node_logs("take")), 1, "take ran a second time")
        self.assertEqual(len(self.actions("take:round")), 1)
        decide = self.actions("decide", lane="work")[-1]
        self.assertEqual((decide["node"], decide["accion"], decide["subject"]),
                         ("take", "advance", "pr-340"))
        self.assertTrue(self.actions("runner:run", phase="stale-marker"),
                        "the stale W:running marker was cleared")
        self.assertEqual(state.read("attempts", {}) or {}, {}, "a crash is no attempt")
        self.assertEqual(state.read("queue")[0]["taken_by"], "pr-340")

    def test_killed_while_its_child_runs_the_item_stays_busy_until_the_child_exits(self):
        """§6.3 item 3: W:running names the CHILD, so a marker the dead runner left stays valid
        while the child lives - the next tick leaves the item alone (busy, never a second take)
        - and turns stale once it exits: then its recorded outcome advances through W:next."""
        self.waiting_with_a_new_task()
        gate = self.tmp / "let-the-child-go"
        self.assertEqual(self.killed_tick(gate=gate), ["take pr-340 started"])
        running = self.rec()["running"]
        child, child_start = running["pid"], running["pid_start"]
        self.track(child, child_start, group=True)
        self.assertTrue(alive_as(child, child_start), "the child outlived its runner")
        self.tick("--max-steps", "1")           # the child still runs: busy
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["running"]), ("waiting", 0, running))
        decide = self.actions("decide", lane="work")[-1]
        self.assertIsNone(decide["node"])
        self.assertTrue(any(x[1] == "pr-340" and "busy" in x[2] for x in decide["skipped"]),
                        decide)
        gate.write_text("go\n", encoding="utf-8")
        self.assertTrue(wait_for(lambda: not alive_as(child, child_start), 30),
                        "the real task.py take never finished")
        self.assertEqual(self.rec()["round"]["tasks"], [TASK], "take recorded its outcome")
        self.tick("--max-steps", "1")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["next"], rec["running"]),
                         ("take", 1, None, None))
        self.assertEqual(len(self.node_logs("take")), 1, "take ran a second time")
        self.assertEqual(len(self.actions("take:round")), 1)
        self.assertEqual(state.read("attempts", {}) or {}, {})

    def test_a_running_marker_of_another_boot_is_stale_and_w_next_advances(self):
        """A reboot mid-run: W:running names a process of the previous boot - here a live pid
        of this boot (the test's sleep) under the old boot's id. It is stale: cleared with no
        attempt and no signal, and the recorded outcome advances through W:next."""
        self.waiting_with_a_new_task()
        proc, start, _kid, _ks = self.stranger()
        take = self.py(BIN / "task.py", "take", "--item", "pr-340")
        self.assertEqual(take.returncode, 0, take.stdout + take.stderr)

        def crashed(rec):
            rec["next"] = {"node": "take", "edge": "E7 waiting→take", "run_visit": 1, "at": iso()}
            rec["running"] = {"node": "take", "lane": "work", "pid": proc.pid, "pid_start": start,
                              "boot_id": "qa-the-boot-before-the-reboot", "since": iso()}
            return rec
        state.update("work/pr-340", crashed, "qa:crash")
        self.tick("--max-steps", "1")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["running"]), ("take", 1, None))
        self.assertEqual(self.node_logs("take"), [], "the runner did not run take itself")
        self.assertEqual(state.read("attempts", {}) or {}, {})
        time.sleep(0.1)
        self.assertEqual(state_as(proc.pid, start), "S", "a process of a stale marker was "
                                                         "signalled")

    def test_killed_after_publish_update_exited_the_next_tick_advances_without_a_push(self):
        """The irreversible node: publish --update pushed and recorded, then the runner died
        before the advance. The next tick advances through W:next: no second publish run, no
        second push (the fork's update hook counts them)."""
        w = PublishWorld(self, published=True)
        now = time.time()
        gated, tree = w.rev("HEAD"), w.rev("HEAD^{tree}")
        state.write("snapshot", {"fetched_at": iso(now - 60), "prs": [
            {"number": 340, "draft": False, "sha": w.p, "mergeable": True,
             "updated_at": iso(now - 3600), "pushed_at": iso(now - 3600)}],
            "issues": [], "pr_comments": []}, "qa:seed")
        state.write("queue", [{"id": TASK, "kind": "coderabbit", "pr": 340, "issue": None,
                               "status": "taken", "taken_by": "pr-340", "taken_at": iso(now - 900),
                               "created_at": iso(now - 7200), "source": "inline", "legacy": False,
                               "stale": False, "note": "", "body_sha256": "b" * 64}], "qa:seed")
        verdict = {"sha": gated, "tree": tree, "verdict": "green", "at": iso(now - 120)}
        w.item("pr-340", pr=340, node="gate-e2e", visit=6, fork_head=w.p, fork_expect=w.p,
               pr_known_since=iso(now - 7200),
               round={"n": 1, "tasks": [TASK], "taken_at": iso(now - 900), "from_head": w.p,
                      "from_fork": w.p, "replies": {}, "closed_at": None,
                      "outcomes": {TASK: {"outcome": "fixed", "note": "", "by": "agent"}},
                      "fix_head": gated, "fix_tree": tree},   # the accepted fix (signal 54):
               # the worktree's head and its tree, as the runner's consume records them
               fix_in_worktree=True,
               verdicts={"fast": {**verdict, "behind": 0, "files": ["src/cutlist.rs"],
                                  "failed": []},
                         "e2e": {**verdict, "summary": "PASS", "dirty_after": []},
                         "review": None})
        marks = self.killed_tick(env=w.env)
        self.assertEqual(marks, ["publish-update pr-340 0"], self.agent_logs())
        pushed = w.fork_head()
        self.assertEqual(len(w.fork_updates()), 1)
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"]), ("gate-e2e", 6))
        self.assertEqual(rec["published"]["sha"], pushed)
        self.assertEqual(rec["next"]["node"], "publish-update")
        gh_before = len(w.gh_calls())
        self.tick("--max-steps", "1", env=w.env)
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["next"]), ("publish-update", 7, None))
        self.assertEqual(len(w.fork_updates()), 1, "a second push")
        self.assertEqual(len(w.gh_calls()), gh_before, "publish ran again (it looked up the PR)")
        self.assertEqual(len(self.actions("publish:update")), 1)
        decide = self.actions("decide", lane="work")[-1]
        self.assertEqual((decide["node"], decide["accion"]), ("publish-update", "advance"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
