#!/usr/bin/env python3
"""Integration: the fake world - the REAL loop under random histories (docs/loop-v2.md §10.2).

WHY: every unit suite proves one module alone, against fakes of its neighbours. This model-based
test proves the system: the real engine (bin/workflow.py: View.load, decide, the 54 signals and the
41 edges of the real workflow.json), the real runner (runner.tick: the reaper, consumption, manual
tasks, withdrawals, escalations, backoff, the exit-code policy, W:next and the advance), the real
state.py (transactions, savepoints, journal, watermarks, the lock guard), the real lease.py
(acquire, bind, heartbeat, release, expired, thaw, pause_mode), rules.py, the real bin/task.py
(take --item, done --item) and the real bin/work.py (measure_all, apply_measure, close_item,
record, answer, resume, park) - driven through a fake world of 2-6 pull requests of ours, a fake
GitHub, fake git heads, fake agents and a fake human, with random events drawn from ONE seed.
After every decision, every write and every tick the invariants I1-I8 of §0 and the extra ones of
§10.2 (v2.1, v2.2) are asserted; once the events stop, every item must come to rest (waiting or
closed) or end parked on an OPEN question/manual task that names it (liveness, B7: a stall always
ends in a question, never in silence).

WHAT
  the world      fake git (commits and trees as hex strings, an upstream that moves, the fork's
                 refs; each commit's content - the changes it holds, by identity - is the I8 oracle:
                 a publication of a round holds the changes of the fix it accepted, whatever sha or
                 tree the loop recorded; the real work.fix_in_commit asks it its two git questions),
                 fake GitHub (open PRs, CodeRabbit findings and our replies, issue bodies,
                 mergeable, outages, merges), a fake clock ahead of the real one (bin/task.py stamps
                 taken_at with the real clock), fake processes - pids above any pid_max, a boot id -
                 behind lease.proc_start / proc_pgid / boot_id (§3.1: the tests' injection points)
  script nodes   the executor implements each node's documented contract (§4.3, §7) by writing
                 exactly its `escribe` fields through state.py: snapshot, adopt, triage, select,
                 brief, gate, gate-e2e, publish(-update), reply, close; take and done are the real
                 bin/task.py, in-process
  agent nodes    the spawner starts a fake wrapper that binds its lease, heartbeats with the fake
                 clock and finishes with agent_run's own result_doc/task_outcomes/record (the
                 result and the release in one transaction)
  the human      the real bin/work.py record (also after a tick re-measured the head: B2), answer,
                 resume, park, vouch (v2.3), and bin/task.py promote
  a v1 disk      30% of the seeds start on today's shape (§1.7): v1 slot files, one of them maybe
                 held by a live v1 process; the fake adopt runs the real work.migrate_v1
  Scenarios      deterministic histories through the same loop, one per defect the sweep found
                 (QA-I-01 ... QA-I-07, QA-I-10, QA-I-11; QA-I-12 open) and one per ruling event
                 (signal 54: a reset after the accepted fix, a squash, a squash then a crash
                 before the push, a rebase inside the round - from the fix, recorded before or
                 after a measure, or from a head that dropped it - and a cherry-pick restore);
                 Migration runs the REAL bin/adopt.py reconcile
  liveness       at the end, every item rests at `waiting` with nothing due (a take or a rebase
                 that never runs is a stall too), is closed, or is parked on an open task
                 naming it
  the events     §10.2 and M17 (see World.events): new and edited findings, edited issue bodies,
                 merges and closes (also mid-round), GitHub outages, a snapshot missing an open PR,
                 mergeable null / false, the upstream moving, agent outcomes (DONE with or without a
                 commit, all dismissed, BLOCKED, NEEDS_CONTEXT, provider and agent errors, crashes,
                 hangs, a wrapper that never binds, a failed spawn, a dirty DONE, a checkout -b),
                 reboots, pid reuse, soft and freeze pauses, the runner killed between a child's
                 exit and its advance (B1), results written during a long tick (B5), dirty trees
                 left by the e2e (a moved canary, an untracked leftover), external commits in the
                 worktree and external pushes to the fork (B3), a human park while an agent runs
                 (M6), an unknown policy value (B7), a corrupt concept (FD-1), MODEL_FIX toggled,
                 and the ruling's (signal 54): a reset after an accepted fix (to the round's start
                 or another tree: it escalates once, and the human resets to or cherry-picks the
                 fix), a squash of the round (the tree, not the ancestry: it never escalates),
                 publish-update squashed and then the machine died before its push (never
                 escalates, the retry pushes that squash)
  signals        lease.signal is replaced by a fake that acts on the fake process table only: this
                 test never signals a real process (RULES.md 5); the fake pids cannot exist
USAGE
  bash bin/test-all.sh test_integration_fake_world              # the sweep: FAKE_WORLD_SEEDS (40)
  FAKE_WORLD_SEEDS=200 bash bin/test-all.sh test_integration_fake_world
  FAKE_WORLD_SEED=17 python3 -m unittest tests.test_integration_fake_world.Replay -v
                                       # one seed, in-process, with its event log on failure
  A failure prints the seed, the invariant, and the tail of that seed's event log.
EXIT CODES
  unittest's (0 green, 1 a failure)
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import random
import re
import shutil
import signal as _signal
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))
import agent_run  # noqa: E402  result_doc, task_outcomes, record: the wrapper's own result rules
import lease  # noqa: E402
import rules  # noqa: E402
import runner  # noqa: E402
import state  # noqa: E402
import task  # noqa: E402
import work  # noqa: E402
import workflow  # noqa: E402

ISO = "%Y-%m-%dT%H:%M:%SZ"
FAKE_PID_BASE = 7_000_000      # above the kernel's largest pid_max (2**22): no real process has it
TICK_S = 300                   # the work and heavy crons are */5; observe is */15 (every 3rd tick)
CODERABBIT = "coderabbitai[bot]"
OURS = "me"
OPEN = ("new", "taken")
LIVE = ("leased", "draining")
AGENT_NODES = ("fix", "implement", "review")
DEFAULT_SEEDS = 40
CHAOS_TICKS = 110
SETTLE_TICKS = 40
ENV_KEYS = tuple(k for k, _kind, _d in rules.POLICY_KEYS) + (
    "ORCH_DIR", "GH_BIN", "UPSTREAM_REPO", "FORK_REPO", "UPSTREAM_REMOTE", "FORK_REMOTE",
    "BASE_BRANCH", "LANE_BUDGET_WORK_S", "LANE_BUDGET_HEAVY_S", "LANE_MAX_STEPS_OBSERVE",
    "LANE_MAX_STEPS_WORK", "LANE_MAX_STEPS_HEAVY", "REAP_GRACE_S", "BACKOFF_CAP_S",
    "RETRY_DELAY_S", "ORCH_JITTER_SEED", "LEASE_TTL_S", "LEASE_BIND_S", "LEASE_HEARTBEAT_S",
    "ORCH_LOCK_GUARD", "AGENT_BIN", "ORCH_WRAPPER")

# I2 (§1.4): the fields of a work record each writer may change. A write is attributed to the
# action it is logged under; "fake:*" are this world's node contracts, the rest is real code.
RUNNER_FIELDS = {"node", "visit", "node_since", "rondas", "next", "stall_visit", "fork_expect",
                 "results", "round.outcomes", "round.fix_head", "round.fix_tree",
                 "verdicts.review", "running", "manual", "parked", "last_error"}
MEASURED_FIELDS = {"head", "head_tree", "dirty", "on_branch", "measured_at"}
WRITERS = {
    "work:measure": MEASURED_FIELDS | {"fix_in_worktree"},   # the ruling: signal 54
    # an accepted manual fix, or an accepted rebase inside the round: both move the pair
    "work:record:fix_head": {"round.fix_head", "round.fix_tree", "fix_in_worktree"},
    "take:round": {"round", "fork_expect"},     # v2.3 (M-2): fork_expect = W:fork_head
    "work:vouch": {"fork_expect", "fork_head", "fork_head_at"},   # v2.3: a human's re-vouch
    "done:round": {"round.closed_at"},
    "work:close": {"closed", "parked"},
    "work:park": {"parked"},
    "work:resume": {"parked", "rondas", "rounds_base", "stall_visit", "stall_from"},
    "work:record:fork_expect": {"fork_expect"},
    "work:ack-body": {"issue_bodies"},
    "work:move": {"node", "visit", "node_since", "parked"},
    "fake:adopt": {"issues", "title", "worktree", "fork_head", "fork_head_at", "fork_expect",
                   "pr", "pr_known_since"},
    "fake:gate": {"verdicts.fast"},
    "fake:gate-e2e": {"verdicts.e2e"},
    "fake:publish": {"published", "fork_head", "fork_head_at", "fork_expect", "pr",
                     "pr_known_since"} | MEASURED_FIELDS,
    "fake:reply": {"round.replies"},
    "fake:brief": {"brief", "issue_bodies"},
    "fake:close": {"gone"},
    "fake:leftover-marker": {"running"},   # what a runner killed mid-run leaves behind (B1)
}
MIGRATE_FIELDS = {"branch", "worktree", "issue", "issues", "pr", "fork_head", "pr_known_since",
                  "parked", "legacy_slot"}     # §1.7: only the fields that are null, and the park
WRITE_ONCE = ("pr", "pr_known_since", "closed", "created_at", "created_by", "key", "kind")


def iso(t: float) -> str:
    return time.strftime(ISO, time.gmtime(t))


def epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return float(__import__("calendar").timegm(time.strptime(text, ISO)))
    except ValueError:
        return None


def flag(argv, name: str):
    argv = list(argv)
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) \
        else None


def canonical(value) -> str:
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n"


class RunnerKilled(BaseException):
    """The runner process dies (kill -9) right after a child exited, before its advance (B1). A
    BaseException: no `except Exception` of the runner may swallow it, as no code survives a
    SIGKILL."""


class Violation(AssertionError):
    """An invariant of §0 / §10.2 does not hold."""


# --------------------------------------------------------------------------- fake processes

class Procs:
    """The fake process table behind lease.proc_start / proc_pgid / boot_id (§3.1)."""

    def __init__(self):
        self.boots = 0
        self.boot = "boot-0"
        self.table: dict[int, dict] = {}
        self.next_pid = FAKE_PID_BASE
        self.next_start = 10_000

    def spawn(self, kind: str) -> int:
        pid = self.next_pid
        self.next_pid += 1
        self.next_start += 3
        self.table[pid] = {"start": self.next_start, "pgid": pid, "kind": kind, "ours": True,
                           "stopped": False}
        return pid

    def exit(self, pid) -> None:
        self.table.pop(pid, None)

    def reuse(self, pid: int) -> None:
        """The process ended and an unrelated one got the same pid (pid reuse)."""
        self.next_start += 3
        self.table[pid] = {"start": self.next_start, "pgid": pid, "kind": "unrelated",
                           "ours": False, "stopped": False}

    def reboot(self) -> None:
        self.boots += 1
        self.boot = f"boot-{self.boots}"
        self.table.clear()

    def _entry(self, pid):
        try:
            return self.table.get(int(pid))
        except (TypeError, ValueError):
            return None

    def proc_start(self, pid):
        e = self._entry(pid)
        return None if e is None else e["start"]

    def proc_pgid(self, pid):
        e = self._entry(pid)
        return None if e is None else e["pgid"]

    def boot_id(self):
        return self.boot


class SeededSecrets:
    """`secrets` for lease.py and work.py while a seed runs: lease ids and manual result ids end
    in random hex, and results with equal ended_at are consumed in name order - a seeded source
    keeps those ties, and so the whole history, the same on every replay of the seed."""

    def __init__(self, rng: random.Random):
        self.rng = rng

    def token_hex(self, nbytes: int = 16) -> str:
        return "".join(f"{self.rng.randrange(256):02x}" for _ in range(nbytes))


class Agent:
    """A fake agent wrapper (the setsid leader the lease names): its plan is drawn at spawn."""

    def __init__(self, world, pid: int, lid: str, key: str, node: str, visit: int, model,
                 plan: str, ticks: int, head_before: str):
        self.world, self.pid, self.lease, self.key, self.node, self.visit = \
            world, pid, lid, key, node, visit
        self.model, self.plan, self.ticks, self.head_before = model, plan, ticks, head_before
        self.started = world.t
        self.alive = True
        self.stopped = False


# --------------------------------------------------------------------------- the world

class World:
    """One seed: the world, its events, the node contracts, the fakes and the checks."""

    def __init__(self, seed: int, orch: Path, *, chaos_ticks: int = CHAOS_TICKS,
                 settle_ticks: int = SETTLE_TICKS, n_prs: int | None = None, **knobs):
        self.seed = seed
        self.orch = orch
        self.rng = random.Random(seed)
        self.jitter = random.Random(seed * 7919 + 1)
        self.chaos_ticks, self.settle_ticks = chaos_ticks, settle_ticks
        # the clock: ahead of the real one, in whole seconds
        self.t = float((int(time.time()) // 60) * 60 + 2 * 86400)
        self.events_on = True
        self.n_tick = 0
        self.ids = 0
        self.log: list[str] = []
        self.stats: dict[str, int] = {}
        # the seed's knobs
        self.slots = self.rng.choice([1, 1, 2])
        roll = self.rng.random()
        self.model = "prov/m1" if roll < 0.65 else ("manual" if roll < 0.8 else None)
        self.e2e_gate = self.rng.choice(["before-publish"] * 6 + ["every-push"]
                                        + ["geometry-only"] * 3)
        self.v1_disk = self.rng.random() < 0.3          # §1.7: the first ticks on a v1 disk
        for name, value in knobs.items():
            setattr(self, name, value)
        # git and GitHub
        self.commits: dict[str, dict] = {}
        self.upstream = [self.commit(None, files=(), by="base")]
        self.prs: dict[str, dict] = {}
        self.wt: dict[str, dict] = {}
        self.fork: dict[str, str] = {}
        self.comments: list[dict] = []
        self.issue_body: dict[int, str] = {}
        self.issue_open: dict[int, bool] = {}
        self.github_down = 0
        self.glitch_pr = None
        for i in range(self.rng.randint(2, 6) if n_prs is None else n_prs):
            self.new_pr(340 + 3 * i, 300 + i)
        # processes, agents, the human
        self.procs = Procs()
        self.agents: dict[int, Agent] = {}
        self.human: dict[str, dict] = {}       # key -> the human's work in progress
        self.parks: dict[str, int] = {}        # key -> the tick the human parked it
        self.paused = None                     # {"mode", "since", "until"}
        self.policy_garbled = 0
        self.corrupt = None                    # (path, original bytes, until)
        self.model_off = 0
        # what the checks remember
        self.succeeded: set = set()
        self.global_success: dict[str, tuple] = {}
        self.spawned: dict[str, tuple] = {}
        self.manual_made: dict[tuple, str] = {}
        self.tick_runs: list[tuple] = []
        self.last_decision: dict | None = None
        self.last_view = None
        self.killed: dict | None = None
        self.rc6: list[tuple] = []
        self.seen_work: set = set()
        self.seen_results: set = set()
        self.history_at = 0
        self.last_visit: dict[str, int] = {}
        self.pushes: list[dict] = []
        self.absorbed: set = set()       # external commits a human integrated into the branch
        self.vouched_external: set = set()  # external fork heads adopt vouched for at creation
        self.v1_pid = None
        self.key_map: dict[str, str] = {}
        self.force: dict[str, str] = {}   # scenarios: the next outcome of a node
        self.reset_fixes: dict[str, str] = {}   # key -> the fix a human reset away
        self.squash_crashed: dict[str, str] = {}   # key -> publish's squash the crash left
        self.fix_content: dict[str, dict] = {}   # key -> {"n": round, "content": its fix's changes}
        self.signals: list[tuple] = []

    # -- small helpers --------------------------------------------------------------------
    def now(self) -> float:
        return self.t

    def note(self, text: str) -> None:
        self.log.append(f"t{self.n_tick:03d} {iso(self.t)[11:19]} {text}")

    def count(self, name: str, n: int = 1) -> None:
        self.stats[name] = self.stats.get(name, 0) + n

    def violation(self, text: str):
        self.note(f"VIOLATION {text}")
        raise Violation(f"seed {self.seed}, tick {self.n_tick}: {text}")

    def hexid(self, kind: str) -> str:
        self.ids += 1
        return hashlib.sha1(f"{self.seed}:{kind}:{self.ids}".encode()).hexdigest()

    def commit(self, parent, *, files=(), by: str, tree: str | None = None, like=()) -> str:
        """A new commit on `parent`; `like`: the commits whose changes it carries too (a squash, a
        rebase, a cherry-pick). Its `content` - the changes it holds, by identity: the oracle of
        I8, independent of any sha or tree the loop records - is the parent's and `like`'s, plus
        a change of its own unless it reuses an existing tree (`tree`: an empty commit, a squash,
        a cherry-pick bring no new change)."""
        sha = self.hexid("commit")
        like = [like] if isinstance(like, str) else list(like)
        base = [self.commits[c] for c in (parent, *like) if c in self.commits]
        self.commits[sha] = {"parent": parent, "tree": tree or self.hexid("tree"),
                             "files": frozenset().union(*(c["files"] for c in base))
                             | frozenset(files),
                             "content": frozenset().union(*(c["content"] for c in base))
                             | (frozenset() if tree else frozenset({sha})),
                             "by": by}
        return sha

    def contains(self, head, sha) -> bool:
        """sha is head or one of its ancestors."""
        while head:
            if head == sha:
                return True
            head = (self.commits.get(head) or {}).get("parent")
        return False

    def tree(self, sha) -> str | None:
        return (self.commits.get(sha) or {}).get("tree")

    def new_pr(self, n: int, issue: int) -> None:
        key = rules.key_for_pr(n)
        branch = f"fix/{issue}-thing-{n}"
        base = len(self.upstream) - 1
        head = self.commit(self.upstream[base], files=("src/lib.rs",), by="human")
        created = iso(self.t - 5 * 86400)
        self.prs[key] = {"n": n, "key": key, "issue": issue, "branch": branch,
                         "worktree": f"/fake/worktrees/{branch.replace('/', '-')}",
                         "state": "open", "draft": False, "mergeable": True, "base": base,
                         "title": f"Fix issue {issue}", "created_at": created,
                         "updated_at": created, "pushed_at": created}
        self.wt[key] = {"head": head, "branch": branch, "dirty": None}
        self.fork[branch] = head
        self.issue_body[issue] = self.hexid("body")
        self.issue_open[issue] = True
        for _ in range(self.rng.randint(0, 2)):     # findings from before the first v2 triage
            self.new_finding(key, created_at=iso(self.t - 86400))

    def new_finding(self, key: str, created_at: str | None = None) -> None:
        pr = self.prs[key]
        cid = 4_700_000_000 + self.ids * 7 + self.rng.randint(0, 6)
        self.ids += 1
        self.comments.append({"id": cid, "pr": pr["n"], "author": CODERABBIT,
                              "created_at": created_at or iso(self.t),
                              "path": self.rng.choice(["src/lib.rs", "src/cut.rs", "docs/a.md"]),
                              "line": self.rng.randint(1, 900), "original_line": None,
                              "url": f"https://github.com/up/woodwork/pull/{pr['n']}#r{cid}",
                              "in_reply_to_id": None, "body_sha256": self.hexid("finding")})

    def world_key(self, key):
        """The world's PR for a work key: an item keeps its key (an issue-<n> item that got its
        PR keeps it, §1.2), so the lookup goes through the record's branch."""
        if key in self.prs:
            return key
        found = self.key_map.get(key)
        if found is None:
            rec = state.read(f"work/{key}") if key and rules.valid_key(str(key)) else None
            rec = rec if isinstance(rec, dict) else {}
            found = next((k for k, p in self.prs.items() if p["branch"] == rec.get("branch")
                          or (rec.get("pr") is not None and p["n"] == rec.get("pr"))), None)
            if found is not None:
                self.key_map[key] = found
        return found

    def merge_base(self, key: str) -> str:
        return self.upstream[self.prs[self.world_key(key)]["base"]]

    def behind(self, key: str) -> int:
        return len(self.upstream) - 1 - self.prs[self.world_key(key)]["base"]

    # -- the fakes behind the real modules -------------------------------------------------
    def git_measure(self, worktree, run=None, branch=None):
        """work.git_measure: the worktree as the world has it (no git)."""
        key = next((k for k, p in self.prs.items() if p["worktree"] == worktree), None)
        if key is None or not worktree:
            return {"head": None, "head_tree": None, "dirty": None, "on_branch": None}
        wt = self.wt[key]
        return {"head": wt["head"], "head_tree": self.tree(wt["head"]),
                "dirty": wt["dirty"] is not None,
                "on_branch": None if not branch else wt["branch"] == branch}

    def fix_in_commit(self, worktree, fix_head, commit="HEAD", run=None, *, fix_tree=None,
                      commit_tree=None):
        """work.fix_in_commit itself - the ruling: fix_head is an ancestor of the commit, or the
        commit's tree is round.fix_tree - with the world's commit graph answering its two git
        questions (`merge-base --is-ancestor <fix_head> <commit>`, `rev-parse --verify
        <commit>^{tree}`) instead of a repository. work.fix_in_worktree (real) asks it about
        HEAD; work.py record about the head a rebase started from. None without a worktree of
        this world."""
        key = next((k for k, p in self.prs.items() if p["worktree"] == worktree), None)
        if key is None:
            return None
        head = self.wt[key]["head"]

        def sha_of(ref):
            return head if ref == "HEAD" else ref

        def git(cmd, cwd):
            if cmd[1:3] == ["merge-base", "--is-ancestor"] and len(cmd) == 5:
                sha, of = cmd[3], sha_of(cmd[4])
                rc = 128 if sha not in self.commits or of not in self.commits \
                    else 0 if self.contains(of, sha) else 1
                return subprocess.CompletedProcess(cmd, rc, "", "")
            if cmd[1:3] == ["rev-parse", "--verify"] and len(cmd) == 4 \
                    and cmd[3].endswith("^{tree}"):
                tree = self.tree(sha_of(cmd[3][:-len("^{tree}")]))
                return subprocess.CompletedProcess(cmd, 0 if tree else 128, f"{tree or ''}\n", "")
            self.violation(f"work.fix_in_commit ran a git command this world does not answer: "
                           f"{cmd}")
        got = self.real_fix_in_commit(str(self.orch), fix_head, commit, git, fix_tree=fix_tree,
                                      commit_tree=commit_tree)
        if got is True and commit == "HEAD" and not self.contains(head, fix_head):
            self.count("fix:in-worktree-by-tree")        # a squash: the tree, not the ancestry
        return got

    def fix_changes_in(self, worktree, from_head, fix_head, commit, run=None):
        """work.fix_changes_in (QA-I-11): are the round's changes - `git diff <from_head>
        <fix_head>` - in `commit`? The world answers by content: every change fix_head holds
        that from_head does not is in the commit (an empty diff: True). None for a worktree or
        a commit this world does not know, as git cannot tell there."""
        key = next((k for k, p in self.prs.items() if p["worktree"] == worktree), None)
        if key is None:
            return None
        commit = self.wt[key]["head"] if commit == "HEAD" else commit
        if any(c not in self.commits for c in (from_head, fix_head, commit)):
            return None
        changes = self.commits[fix_head]["content"] - self.commits[from_head]["content"]
        got = changes <= self.commits[commit]["content"]
        self.count(f"fix:changes-in:{got}")
        return got

    def has_fix(self, key, rnd: dict) -> bool:
        """The world's truth for the ruling (signal 54): the open round's accepted fix is in the
        worktree - round.fix_head is HEAD or one of its ancestors, or HEAD's tree is the fix's
        tree (a squash keeps the tree and drops the ancestry)."""
        fix = rnd.get("fix_head") if isinstance(rnd, dict) else None
        wk = self.world_key(key)
        if not fix or wk is None or fix not in self.commits:
            return False
        head = self.wt[wk]["head"]
        return self.contains(head, fix) or self.tree(head) == self.tree(fix)

    def fork_measure(self, worktree, branch, run=None):
        """work.fork_measure: the fork's exact ref (no network)."""
        if self.github_down:
            return None, False
        return self.fork.get(branch), True

    def fake_signal(self, doc, sig, *, orphans_started_before=None) -> str:
        """lease.signal on the fake process table only (never a real process: RULES.md 5)."""
        pid = doc.get("pid")
        holder = doc.get("holder") or {}
        if holder.get("kind") == "v1-legacy":
            # NR-2 (the orchestrator's ruling, as lease.signal): skipped and reported, never a
            # refusal - not ours to signal
            return "skipped:v1-legacy (not ours to signal: a v1 process this loop never spawned)"
        if pid is None:
            return "refused:no pid recorded"
        entry = self.procs.table.get(pid)
        if entry is not None and entry["kind"] == "v1":
            self.violation(f"note 6: a signal ({sig}) was meant for the v1 process {pid} of a "
                           "lease that does not say v1-legacy")
        if orphans_started_before is None and sig in (_signal.SIGTERM, _signal.SIGKILL) \
                and lease.paused_frozen():
            self.violation(f"§6.11: the reaper sent {sig} to {doc.get('lease')} while the loop "
                           "is frozen (no heartbeat or deadline signalling while frozen)")
        matches = lease.identity_matches(doc)
        if matches is not True:
            entry = self.procs.table.get(pid)
            if entry is not None and not entry["ours"]:
                self.signals.append(("refused", pid, sig))
                return "refused:not ours (the pid was reused)"
            return "gone"
        entry = self.procs.table[pid]
        if not entry["ours"]:
            self.violation(f"signal {sig} reached pid {pid}, which is not ours")
        self.signals.append(("sent", pid, sig))
        agent = self.agents.get(pid)
        if sig == _signal.SIGSTOP:
            entry["stopped"] = True
            if agent:
                agent.stopped = True
        elif sig == _signal.SIGCONT:
            entry["stopped"] = False
            if agent:
                agent.stopped = False
        elif sig == _signal.SIGTERM:
            entry["stopped"] = False
            if agent:
                agent.stopped = False
                if agent.plan == "hang_hard":
                    self.note(f"agent {agent.lease} ignores TERM")
                else:
                    self.agent_end(agent, exit_code=6, error_kind="terminated",
                                   error="terminated by SIGTERM")
        elif sig == _signal.SIGKILL:
            if agent:
                self.agent_die(agent, "SIGKILL")
            self.procs.exit(pid)
        return "signalled-group"

    def wrap_write(self, orig):
        world = self

        def write(tx, name, value, action=None, *, quiet=False, **fields):
            if isinstance(name, str) and name.startswith("work/") and world.checking:
                old = tx.read(name)
                world.check_work_write(action or f"{tx.action}:{name}", name, old, value,
                                       fields)
            return orig(tx, name, value, action, quiet=quiet, **fields)
        return write

    def wrap_outcome(self, orig):
        world = self

        def apply_outcome(node_id, subject, rc, **kw):
            out = orig(node_id, subject, rc, **kw)
            if world.tick_runs and world.tick_runs[-1]["node"] == node_id \
                    and world.tick_runs[-1]["outcome"] is None:
                world.tick_runs[-1]["outcome"] = out
            return out
        return apply_outcome

    def wrap_consume(self, orig):
        world = self

        def consume_one(ctx, name, facts, now):
            doc = state.read(name)
            before = copy.deepcopy(state.read("attempts", {}) or {})
            out = orig(ctx, name, facts, now)
            if isinstance(doc, dict) and doc.get("exit") == 6:
                akey = f"{doc.get('node')}:{doc.get('subject')}"
                after = state.read("attempts", {}) or {}
                if (after.get(akey) or {}).get("count") != (before.get(akey) or {}).get("count"):
                    world.violation(f"I6: the exit-6 result {name} counted an attempt for {akey}")
            if out and out.get("outcome") in ("advanced", "recorded"):
                world.accepted(doc)
            if out:
                world.count(f"consume:{out.get('outcome')}")
                world.note(f"consumed {name.split('/')[-1][:40]} -> {out.get('outcome')}")
            return out
        return consume_one

    @contextlib.contextmanager
    def patched(self):
        """The fakes, for the duration of the seed; everything restored afterwards."""
        saved = {(lease, "proc_start"): lease.proc_start, (lease, "proc_pgid"): lease.proc_pgid,
                 (lease, "boot_id"): lease.boot_id, (lease, "signal"): lease.signal,
                 (work, "git_measure"): work.git_measure, (work, "fork_measure"): work.fork_measure,
                 (work, "fix_in_commit"): work.fix_in_commit,
                 (work, "fix_changes_in"): work.fix_changes_in,
                 (work, "iso"): work.iso, (task, "now_iso"): task.now_iso,
                 (runner, "_consume_one"): runner._consume_one,
                 (runner, "apply_outcome"): runner.apply_outcome,
                 (lease, "secrets"): lease.secrets, (work, "secrets"): work.secrets,
                 (state.Tx, "write"): state.Tx.write}
        lease.proc_start = self.procs.proc_start
        lease.proc_pgid = self.procs.proc_pgid
        lease.boot_id = self.procs.boot_id
        lease.signal = self.fake_signal
        work.git_measure = self.git_measure
        work.fork_measure = self.fork_measure
        work.fix_in_commit = self.fix_in_commit     # the real work.fix_in_worktree asks it
        work.fix_changes_in = self.fix_changes_in   # work.py record's content check (QA-I-11)
        work.iso = lambda t=None: iso(self.t if t is None else t)
        task.now_iso = lambda: iso(self.t)
        runner._consume_one = self.wrap_consume(saved[(runner, "_consume_one")])
        runner.apply_outcome = self.wrap_outcome(saved[(runner, "apply_outcome")])
        lease.secrets = work.secrets = SeededSecrets(random.Random(self.seed * 104729 + 3))
        state.Tx.write = self.wrap_write(saved[(state.Tx, "write")])
        self.real_fix_in_commit = saved[(work, "fix_in_commit")]
        self.checking = True
        try:
            yield
        finally:
            for (obj, name), value in saved.items():
                setattr(obj, name, value)

    def environment(self) -> dict:
        env = {"ORCH_DIR": str(self.orch), "GH_BIN": str(self.orch / "no-gh-here"),
               "AGENT_BIN": str(self.orch / "no-agent-here"),
               "UPSTREAM_REPO": "up/woodwork", "FORK_REPO": "me/woodwork",
               "UPSTREAM_REMOTE": "origin", "FORK_REMOTE": "fork", "BASE_BRANCH": "develop",
               "SLOTS": str(self.slots), "MANUAL_SLOTS": "1", "E2E_GATE": self.e2e_gate,
               "ORCH_LOCK_GUARD": "1",
               # the ticks are the cron's: a lane wrapper started them after paths.sh and
               # config.env, so the runner records this environment as the policy (RN-8)
               "ORCH_WRAPPER": "fake-world"}
        if self.model:
            env["MODEL_FIX"] = self.model
        return env

    # -- the node contracts (the executor) ------------------------------------------------
    def executor(self, argv, env, timeout_s, log_path, on_start):
        node, key = env.get("ORCH_NODE"), env.get("ORCH_SUBJECT") or None
        d = self.last_decision or {}
        if lease.pause_mode() is not None and \
                runner.node_def(self.graph, node).get("efecto") != "observa":
            self.violation(f"I5: {node} ({runner.node_def(self.graph, node).get('efecto')}) ran "
                           "while the loop is paused")
        if d.get("node") != node:
            self.violation(f"the executor ran {node}/{key}, the decision was "
                           f"{d.get('node')}/{d.get('subject')}")
        pid = self.procs.spawn("script")
        on_start(pid)
        marker = state.read(f"work/{key}").get("running") if key else None
        akey = f"{node}:{key or '-'}"
        count_before = ((state.read("attempts", {}) or {}).get(akey) or {}).get("count")
        try:
            if self.events_on and self.rng.random() < 0.25:
                self.finish_due_agents(mid_tick=True)            # B5: a result during a long tick
            rc = self.run_node(node, key, list(argv))
        finally:
            self.procs.exit(pid)
        self.count(f"run:{node}")
        self.count(f"rc:{node}:{rc}")
        self.note(f"ran {node} {key or '-'} rc={rc}"
                  + (f" ({self.last_cli[3][:120]})" if rc and node in ("take", "done") else ""))
        versions = None
        if key is None and self.last_view is not None and node in state.WATERMARKS:
            versions = tuple(self.last_view.versions.get(s) for s in state.WATERMARKS[node])
        self.tick_runs.append({"node": node, "key": key, "sha": d.get("sha"),
                               "run_visit": d.get("run_visit"), "versions": versions, "rc": rc,
                               "outcome": None})
        if rc == 6:
            self.rc6.append((akey, count_before))
        if key and self.events_on and self.rng.random() < 0.04:
            self.killed = {"key": key, "node": node, "marker": marker}
            self.count("event:runner-killed")
            raise RunnerKilled(f"after {node} {key} exited {rc}")
        return rc

    def run_node(self, node: str, key, argv: list) -> int:
        fn = {"snapshot": self.n_snapshot, "adopt": self.n_adopt, "triage": self.n_triage,
              "select": self.n_select, "take": self.n_take, "brief": self.n_brief,
              "gate": self.n_gate, "gate-e2e": self.n_e2e, "publish": self.n_publish,
              "publish-update": self.n_publish, "reply": self.n_reply, "done": self.n_done,
              "close": self.n_close}.get(node)
        if fn is None:
            self.violation(f"the runner ran {node}, which no script implements in this world")
        try:
            return fn(key, argv, node)
        except state.StateError as exc:
            self.note(f"{node} could not read the state: {exc}")
            return 6

    def cli(self, main, argv) -> int:
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main(list(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
        self.last_cli = (list(argv), rc, out.getvalue().strip(), err.getvalue().strip())
        return int(rc or 0)

    def n_snapshot(self, key, argv, node) -> int:
        self.t += 4
        if self.github_down:
            return 6
        prs, issues, pr_comments = [], [], {}
        for k, pr in self.prs.items():
            if pr["state"] != "open" or self.glitch_pr == k:
                continue
            prs.append({"number": pr["n"], "title": pr["title"], "author": OURS,
                        "head": pr["branch"], "head_repo": "me/woodwork", "base": "develop",
                        "draft": pr["draft"], "sha": self.fork.get(pr["branch"]),
                        "pushed_at": pr["pushed_at"], "created_at": pr["created_at"],
                        "updated_at": pr["updated_at"], "mergeable": pr["mergeable"],
                        "files": sorted(self.commits[self.wt[k]["head"]]["files"]),
                        "closing_issues": [pr["issue"]]})
            pr_comments[str(pr["n"])] = [dict(c) for c in self.comments if c["pr"] == pr["n"]]
        for n, is_open in sorted(self.issue_open.items()):
            if is_open:
                issues.append({"number": n, "title": f"issue {n}", "labels": [], "comments": 0,
                               "body_sha256": self.issue_body[n]})
        if self.glitch_pr:
            self.note(f"the snapshot misses the open {self.glitch_pr}")
            self.count("event:snapshot-glitch")
        self.glitch_pr = None
        snap = {"schema": 1, "fetched_at": iso(self.t), "counts": {}, "issues": issues,
                "prs": prs, "issue_comments": {}, "pr_comments": pr_comments, "pr_reviews": {},
                "checks": {}}
        state.write("snapshot", snap, "snapshot", fetched_at=snap["fetched_at"])
        return 0

    def n_adopt(self, key, argv, node) -> int:
        self.t += 3
        if self.github_down:
            return 6
        seen = state.inputs("adopt")                  # captured BEFORE the inputs are read
        snap = state.read("snapshot") or {}
        read_at = iso(self.t)
        facts, forks = {}, {}
        for entry in snap.get("prs") or []:          # git and ls-remote outside the lock (M15)
            k = rules.key_for_pr(entry["number"])
            pr = self.prs.get(k)
            if pr is None:
                continue
            m = self.git_measure(pr["worktree"], branch=pr["branch"])
            facts[k] = {"key": k, "worktree": pr["worktree"], **m, "measured_at": read_at}
            forks[k] = self.fork.get(pr["branch"])
        with state.transaction("fake:adopt") as tx:
            prs_by_head = {e["head"]: e["number"] for e in snap.get("prs") or []}
            open_issues = {i["number"] for i in snap.get("issues") or []}
            moved = work.migrate_v1(tx, self.slots, prs_by_head, open_issues=open_issues,
                                    fetched_at=snap.get("fetched_at"), now=self.t)
            if moved:
                self.note(f"adopt migrated the v1 slots: {len(moved)} name(s)")
                self.count("migrated")
            records = work.read_records(tx)
            prs_doc, issues_doc = {}, {}
            for entry in snap.get("prs") or []:
                n = entry["number"]
                pr = self.prs.get(rules.key_for_pr(n))
                if pr is None:
                    continue
                # the real adopt's rule: the item found by pr, else by branch, else a new pr-<n>
                k = work.find(records, pr=n) or work.find(records, branch=pr["branch"]) \
                    or rules.key_for_pr(n)
                prs_doc[str(n)] = {"number": n, "head": pr["branch"], "ours": True,
                                   "state": "open", "work": k}
                rec = tx.read(f"work/{k}")
                if rec is None:
                    rec = work.new_record(k, created_by="adopt", now=read_at, pr=n,
                                          issue=pr["issue"], issues=[pr["issue"]],
                                          title=pr["title"], branch=pr["branch"],
                                          worktree=pr["worktree"], node="waiting")
                    # the real adopt's rule (QA-I-06): it vouches only for a fork head the
                    # worktree's measured head IS (work.vouchable, work.py vouch's rule)
                    local = facts[rules.key_for_pr(n)].get("head")
                    rec.update(pr_known_since=snap.get("fetched_at"),
                               issue_bodies={str(pr["issue"]): self.issue_body[pr["issue"]]},
                               fork_head=forks[k], fork_head_at=read_at,
                               fork_expect=forks[k] if work.vouchable(local, forks[k]) else None)
                    tx.write(f"work/{k}", rec, "fake:adopt", item=k, created=True)
                    self.note(f"adopt created {k} (fork {forks[k][:7]})")
                    if rec.get("fork_expect") and self.commits[forks[k]]["by"] == "external" \
                            and not self.contains(pr_wt_head := self.wt[rules.key_for_pr(n)]
                                                  ["head"], forks[k]):
                        # QA-I-06: adopt vouches at creation for a fork head the worktree lacks
                        self.vouched_external.add(forks[k])
                        self.count("known:QA-I-06-vouched-at-creation")
                elif work.is_open(rec):
                    new = dict(rec)
                    if new.get("pr") is None:
                        new["pr"] = n          # an issue item that got its PR keeps its key
                    if new.get("pr_known_since") is None:
                        new["pr_known_since"] = snap.get("fetched_at")
                    if forks.get(k) and (rec.get("fork_head_at") or "") <= read_at:
                        new.update(fork_head=forks[k], fork_head_at=read_at)
                    if new.get("fork_expect") is None and work.vouchable(
                            facts[rules.key_for_pr(n)].get("head"), new.get("fork_head")) \
                            and not work.busy(k, new, work.slot_docs(tx), work.pending(tx, k)):
                        new["fork_expect"] = new["fork_head"]   # the same rule while null
                    if canonical(new) != canonical(rec):
                        tx.write(f"work/{k}", new, "fake:adopt", item=k)
                cur = tx.read(f"work/{k}")
                if work.is_open(cur) and not work.busy(k, cur, work.slot_docs(tx),
                                                       work.pending(tx, k)):
                    work.apply_measure(tx, k, {**facts[rules.key_for_pr(n)], "key": k},
                                       via="gitfacts")
            for n, is_open in self.issue_open.items():
                if is_open:
                    issues_doc[str(n)] = {"number": n, "reads": "free", "work": None}
            tx.update("prs", lambda _old: prs_doc, "fake:adopt", {})
            tx.update("issues", lambda _old: issues_doc, "fake:adopt", {})
            state.mark("adopt", **seen)              # also when nothing changed (F11)
        return 0

    def n_triage(self, key, argv, node) -> int:
        self.t += 1
        seen = state.inputs("triage")
        snap = state.read("snapshot") or {}
        marks = state.read("marks", {}) or {}
        legacy_before = (marks.get("triage") or {}).get("legacy_before") or snap.get("fetched_at")
        pushed = {p["number"]: p.get("pushed_at") for p in snap.get("prs") or []}
        found, answered = [], set()
        for n, comments in sorted((snap.get("pr_comments") or {}).items()):
            for c in comments:
                if c.get("author") == OURS and c.get("in_reply_to_id"):
                    answered.add(c["in_reply_to_id"])
            for c in comments:
                if c.get("author") == CODERABBIT and c.get("in_reply_to_id") is None:
                    found.append((int(n), c))

        def merge(queue):
            queue = list(queue or [])
            by_id = {t.get("id"): t for t in queue if isinstance(t, dict)}
            changed = False
            for n, c in found:
                tid = f"cr-{n}-{c['id']}"
                stale = bool(pushed.get(n)) and c["created_at"] < pushed[n] \
                    and c["id"] not in answered
                t = by_id.get(tid)
                if t is None:
                    if c["id"] in answered:
                        continue
                    legacy = c["created_at"] <= legacy_before
                    queue.append({"id": tid, "kind": "coderabbit", "pr": n, "issue": None,
                                  "path": c["path"], "line": c["line"],
                                  "created_at": c["created_at"], "body_sha256": c["body_sha256"],
                                  "source_url": c["url"], "status": "new", "note": "",
                                  "source": "inline", "stale": stale or legacy, "legacy": legacy,
                                  "taken_by": None, "taken_at": None, "done_sha": None})
                    changed = True
                elif t.get("kind") == "coderabbit" and (t.get("body_sha256") != c["body_sha256"]
                                                        or bool(t.get("stale")) != (
                                                            stale or bool(t.get("legacy")))):
                    t["body_sha256"] = c["body_sha256"]
                    t["stale"] = stale or bool(t.get("legacy"))
                    changed = True
            return queue if changed else state.UNCHANGED

        with state.transaction("fake:triage") as tx:
            tx.update("queue", merge, "fake:triage", [])
            state.mark("triage", **seen, legacy_before=legacy_before)
        return 0

    def n_select(self, key, argv, node) -> int:
        self.t += 1
        seen = state.inputs("select")
        open_ours = sum(1 for p in self.prs.values() if p["state"] == "open")

        def fn(sel):
            if isinstance(sel, dict) and sel.get("inputs") == seen \
                    and sel.get("consumed_at") is None:
                return state.UNCHANGED              # the same inputs write nothing (v2.2)
            return {"schema": 1, "at": iso(self.t), "inputs": seen,
                    "pick": {"kind": "none", "reason": f"{open_ours} of our pull requests are "
                                                       "open (MAX_OPEN_PRS=6)"},
                    "open_ours": open_ours, "room": None, "consumed_at": None,
                    "consumed_by": None, "consumed_note": None}
        state.update("selection", fn, "fake:select")
        return 0

    def n_take(self, key, argv, node) -> int:
        self.t += 1
        return self.cli(task.main, ["take", "--item", key])

    def n_done(self, key, argv, node) -> int:
        self.t += 1
        rc = self.cli(task.main, ["done", "--item", key])
        if rc == 0:
            self.count("rounds-closed")
        return rc

    def n_brief(self, key, argv, node) -> int:
        self.t += 2
        rec = state.read(f"work/{key}")
        queue = state.read("queue", []) or []
        snap = state.read("snapshot")
        answers = state.read("answers", {}) or {}
        inputs = rules.brief_inputs({**rec, "key": key}, queue, snap, answers)
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
        if rnd and rnd.get("closed_at") is None:
            rel = f"briefs/work/{key}/r{rnd.get('n')}-fix.md"
        else:
            rel = f"briefs/work/{key}/implement.md"
        path = self.orch / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# brief of {key}\ninputs: {json.dumps(inputs, sort_keys=True)}\n")
        bodies = {str(i["number"]): i["body_sha256"] for i in (snap or {}).get("issues") or []
                  if i.get("number") in ([rec.get("issue")] + list(rec.get("issues") or []))}
        with state.transaction("fake:brief", item=key) as tx:
            cur = tx.read(f"work/{key}")
            cur["brief"] = {"path": rel, "at": iso(self.t), "inputs": inputs,
                            "answers": inputs["answers"]}
            cur["issue_bodies"] = {**(cur.get("issue_bodies") or {}), **bodies}
            tx.write(f"work/{key}", cur, "fake:brief", item=key)
            got = tx.read("answers", {}) or {}
            touched = False
            for qid in inputs["answers"]:
                if isinstance(got.get(qid), dict) and got[qid].get("consumed_at") is None:
                    got[qid]["consumed_at"] = iso(self.t)
                    touched = True
            if touched:
                tx.write("answers", got, "fake:brief", item=key)
        return 0

    def _verdict(self, key: str, kind: str, doc: dict) -> None:
        rel = f"gates/{key}/{doc['sha']}/{kind}.json"
        (self.orch / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.orch / rel).write_text(json.dumps(doc, sort_keys=True))
        doc = {**doc, "file": rel}
        action = "fake:gate" if kind == "fast" else "fake:gate-e2e"

        def fn(rec):
            verdicts = dict(rec.get("verdicts") or {})
            verdicts[kind] = doc
            rec["verdicts"] = verdicts
            return rec
        with state.transaction(action, item=key) as tx:
            tx.update(f"work/{key}", fn, action, item=key, verdict=doc["verdict"])
            if kind == "fast" and doc["verdict"] in ("green", "red"):
                def budget(b):
                    b = dict(b) if isinstance(b, dict) else {"schema": 2, "cap": 65536}
                    items = dict(b.get("items") or {})
                    items[key] = {"sha": doc["sha"], "tree": doc["tree"], "packed": 62399,
                                  "merge_base_packed": 62392, "delta": 7,
                                  "measured_at": doc["at"]}
                    b.update(items=items, base_tip={"ref": "origin/develop",
                                                     "sha": self.upstream[-1], "packed": 62392,
                                                     "measured_at": doc["at"]})
                    return b
                tx.update("budget", budget, action, {}, item=key)

    def n_gate(self, key, argv, node) -> int:
        self.t += self.rng.randint(20, 90)
        if self.github_down:
            return 6            # the base fetch failed: no verdict, the previous one stands
        pr, wt = self.prs[self.world_key(key)], self.wt[self.world_key(key)]
        sha0 = wt["head"]
        expect = flag(argv, "--expect-sha")
        base = {"ref": "origin/develop", "sha": self.upstream[-1], "fetched_at": iso(self.t)}
        doc = {"sha": sha0, "tree": self.tree(sha0), "at": iso(self.t), "base": base,
               "merge_base": self.merge_base(key), "behind": self.behind(key),
               "files": sorted(self.commits[sha0]["files"]), "failed": [], "duration_s": 40}
        if (expect and expect != sha0) or wt["dirty"] or wt["branch"] != pr["branch"]:
            self._verdict(key, "fast", {**doc, "verdict": "unknown"})
            return 6
        forced = self.force.pop("gate", None)
        if forced:
            self._verdict(key, "fast", {**doc, "verdict": forced})
            return {"green": 0, "red": 1, "unknown": 6}[forced]
        roll = self.rng.random() if self.events_on else 0.5
        if self.events_on and roll < 0.03:          # the tree moves under the gate (F35, M1)
            self.external_commit(key, why="during the gate")
            self._verdict(key, "fast", {**doc, "verdict": "unknown"})
            return 6
        if self.events_on and roll < 0.05:
            return 124                               # the gate hung: the runner's timeout
        verdict = "green" if (not self.events_on or roll < 0.82) else \
            ("red" if roll < 0.95 else "unknown")
        self._verdict(key, "fast", {**doc, "verdict": verdict,
                                     "failed": ["clippy"] if verdict == "red" else []})
        return {"green": 0, "red": 1, "unknown": 6}[verdict]

    def n_e2e(self, key, argv, node) -> int:
        self.t += self.rng.randint(120, 500)
        pr, wt = self.prs[self.world_key(key)], self.wt[self.world_key(key)]
        sha0 = wt["head"]
        expect = flag(argv, "--expect-sha")
        doc = {"sha": sha0, "tree": self.tree(sha0), "at": iso(self.t), "duration_s": 300,
               "summary": "PASS", "dirty_after": []}
        if (expect and expect != sha0) or wt["dirty"] or wt["branch"] != pr["branch"]:
            self._verdict(key, "e2e", {**doc, "verdict": "unknown", "summary": "not run"})
            return 6
        roll = self.rng.random() if self.events_on else 0.5
        if self.events_on and roll < 0.03:           # build.py rewrote a tracked file (canary)
            wt["dirty"] = "tracked"
            self.count("event:canary")
            self._verdict(key, "e2e", {**doc, "verdict": "red", "summary": "canary moved",
                                       "dirty_after": ["src/generated.rs"]})
            return 1
        if self.events_on and roll < 0.05:           # an untracked leftover: unknown, not red
            wt["dirty"] = "untracked"
            self.count("event:untracked-leftover")
            self._verdict(key, "e2e", {**doc, "verdict": "unknown",
                                       "summary": "build.py left untracked files"})
            return 6
        verdict = "green" if (not self.events_on or roll < 0.88) else \
            ("red" if roll < 0.96 else "unknown")
        self._verdict(key, "e2e", {**doc, "verdict": verdict,
                                   "summary": "PASS" if verdict == "green" else "FAIL"})
        return {"green": 0, "red": 1, "unknown": 6}[verdict]

    def n_publish(self, key, argv, node) -> int:
        """publish.py --update / --first (§7.1): S1-S14 on the world, force-with-lease on the
        fork; a push names the head the loop vouches for (B3)."""
        self.t += 8
        expect = flag(argv, "--expect-remote")
        gated = flag(argv, "--gated-sha")
        if expect is None:
            self.violation(f"B3: {node} {key} was run without --expect-remote: {argv[2:]}")
        rec = state.read(f"work/{key}")
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
        want = rec.get("fork_expect")        # v2.3 (M-2): always W:fork_expect
        if expect != want:
            self.violation(f"B3/§5.5: {node} {key} --expect-remote {expect[:7]} is not "
                           f"{{fork_expect}} {str(want)[:7]}")
        if self.github_down:
            return 6                                   # S1: the fetch failed
        pr, wt = self.prs[self.world_key(key)], self.wt[self.world_key(key)]
        if wt["dirty"]:
            return 1                                   # S2
        if wt["branch"] != pr["branch"]:
            return 1                                   # S2 (M11)
        tree = self.tree(gated)
        if tree is None:
            return 6                                   # S3
        if pr["state"] != "open":
            return 6                                   # S7': no open PR to update (F03)
        verdict = (rec.get("verdicts") or {}).get("fast") or {}
        if verdict.get("tree") != tree or verdict.get("verdict") != "green" \
                or rec.get("head_tree") != tree:
            self.violation(f"I4: {node} {key} publishes tree {tree[:7]} while the fast verdict "
                           f"is {verdict.get('verdict')} for {str(verdict.get('tree'))[:7]} "
                           f"(head_tree {str(rec.get('head_tree'))[:7]})")
        m = self.merge_base(key)
        f = self.fork.get(pr["branch"])
        converged = f is not None and self.commits[f]["parent"] == m and self.tree(f) == tree
        if f is not None and expect and f.startswith(expect):
            # publish.plan_push: the lease, and converged when the fork already carries it
            lease_on, resumed = f, ("pushed" if converged else None)
        elif converged:
            lease_on, resumed = None, "pushed"         # S10: the push already happened
        else:
            self.count("publish:another-writer")
            self.note(f"publish {key}: another writer: the fork is at {str(f)[:7]}, expected "
                      f"{expect[:7]}")
            return 6
        if resumed is None and self.tree(wt["head"]) != tree:
            return 1                                   # S10'
        if resumed is None:
            head = wt["head"]
            if self.commits[head]["parent"] == m:
                s = head                               # already one commit on the merge-base
            else:
                s = self.commit(m, by="loop", tree=tree, like=head)
                wt["head"] = s                         # S11: commit-tree + update-ref (CAS)
                if self.force.get("publish") == "crash-before-push" or (
                        self.events_on and self.rng.random() < 0.03):
                    # the machine dies between S11 and S12: squashed, nothing pushed, nothing
                    # recorded; the runner (and this child with it) leaves its marker (B1)
                    if self.force.get("publish") == "crash-before-push":
                        del self.force["publish"]
                    self.killed = {"key": key, "node": node,
                                   "marker": (state.read(f"work/{key}") or {}).get("running")}
                    self.squash_crashed[key] = s
                    self.count("event:squash-crash-before-push")
                    raise RunnerKilled(f"the machine died after {node} {key} squashed into "
                                       f"{s[:7]} (S11), before its push (S12)")
            before = self.fork.get(pr["branch"])
            if before != lease_on:
                return 6                               # the lease was rejected
            if before in self.vouched_external and before not in self.absorbed:
                self.count("known:QA-I-06-overwritten")
            elif before and self.commits[before]["by"] == "external" \
                    and before not in self.absorbed:
                self.violation(f"B3: {node} {key} overwrote the external commit {before[:7]}")
            self.fork[pr["branch"]] = s                # S12
            self.pushes.append({"key": key, "sha": s, "over": before, "expect": expect})
            pr["pushed_at"] = pr["updated_at"] = iso(self.t)
            self.count("publish:pushed")
            if self.force.pop("publish", None) == "fail-after-push" or (
                    self.events_on and self.rng.random() < 0.05):   # a step after the push failed
                with state.transaction("fake:publish", item=key) as tx:
                    cur = tx.read(f"work/{key}")
                    cur.update(fork_head=s, fork_head_at=iso(self.t), fork_expect=s)
                    tx.write(f"work/{key}", cur, "fake:publish", item=key, partial=True)
                    work.apply_measure(tx, key, {"key": key, "worktree": pr["worktree"],
                                                 **self.git_measure(pr["worktree"],
                                                                    branch=pr["branch"]),
                                                 "measured_at": iso(self.t)})
                self.count("event:publish-failed-after-push")
                return 1
        else:
            s = f
            self.count("publish:converged")
        with state.transaction("fake:publish", item=key) as tx:
            cur = tx.read(f"work/{key}")
            cur.update(published={"sha": s, "tree": tree, "at": iso(self.t), "pr": pr["n"],
                                  "mode": "update" if node == "publish-update" else "ready",
                                  "base_sha": self.upstream[-1], "behind": self.behind(key),
                                  "resumed": resumed},
                       fork_head=s, fork_head_at=iso(self.t), fork_expect=s)
            tx.write(f"work/{key}", cur, "fake:publish", item=key)
            work.apply_measure(tx, key, {"key": key, "worktree": pr["worktree"],
                                         **self.git_measure(pr["worktree"], branch=pr["branch"]),
                                         "measured_at": iso(self.t)})
        if self.events_on and self.rng.random() < 0.3:   # CodeRabbit reviews the new push
            self.new_finding(key)
        return 0

    def n_reply(self, key, argv, node) -> int:
        self.t += 5
        rec = state.read(f"work/{key}")
        rnd = rec.get("round") or {}
        outcomes = rnd.get("outcomes") or {}
        pub = rec.get("published") or {}
        current = pub.get("tree") == rec.get("head_tree") and pub.get("sha") == rec.get("fork_head")
        if any(o.get("outcome") == "fixed" for o in outcomes.values()) and not current:
            return 1                       # a fixed task while the publication is not current
        replies = dict(rnd.get("replies") or {})
        pr = self.prs[self.world_key(key)]
        code = 0
        for tid, out in sorted(outcomes.items()):
            if tid in replies:
                continue
            if self.github_down:
                code = 6
                break
            cid = int(tid.rsplit("-", 1)[1])
            sha = pub.get("sha") if out.get("outcome") == "fixed" else None
            marker = f"task={tid} sha={sha or 'none'}"
            mine = next((c for c in self.comments if c.get("marker") == marker), None)
            if mine is None:
                mine = {"id": 9_000_000_000 + self.ids, "pr": pr["n"], "author": OURS,
                        "created_at": iso(self.t), "path": None, "line": None,
                        "original_line": None, "in_reply_to_id": cid, "marker": marker,
                        "url": f"https://github.com/up/woodwork/pull/{pr['n']}#r{self.ids}",
                        "body_sha256": self.hexid("reply")}
                self.ids += 1
                self.comments.append(mine)
                self.count("replies-posted")
            replies[tid] = {"comment_id": mine["id"], "url": mine["url"], "at": iso(self.t)}
            if self.events_on and self.rng.random() < 0.05:
                self.github_down = 1                   # GitHub fails mid-reply
                self.count("event:github-down-mid-reply")

        def fn(cur):
            r = dict(cur.get("round") or {})
            if r.get("n") != rnd.get("n"):
                return state.UNCHANGED
            r["replies"] = {**(r.get("replies") or {}), **replies}
            cur["round"] = r
            return cur
        state.update(f"work/{key}", fn, "fake:reply", item=key)
        return code

    def n_close(self, key, argv, node) -> int:
        self.t += 2
        if self.github_down:
            return 6
        pr = self.prs[self.world_key(key)]
        gone = {"checked_at": iso(self.t), "state": "open" if pr["state"] == "open" else "closed",
                "merged": pr["state"] == "merged",
                "merged_at": iso(self.t) if pr["state"] == "merged" else None,
                "closed_at": None if pr["state"] == "open" else iso(self.t)}
        with state.transaction("fake:close", item=key) as tx:
            cur = tx.read(f"work/{key}")
            cur["gone"] = gone
            tx.write(f"work/{key}", cur, "fake:close", item=key, state=gone["state"])
            if pr["state"] != "open":
                outcome = "merged" if pr["state"] == "merged" else "abandoned"
                work.close_item(tx, key, outcome, "close", f"PR #{pr['n']} {outcome}")
        if pr["state"] == "open":
            self.count("close:still-open")
        else:
            self.count(f"close:{pr['state']}")
        return 0

    # -- the fake agents -------------------------------------------------------------------
    def spawner(self, argv, env, log_path) -> int:
        if lease.pause_mode() is not None:
            self.violation("I5: an agent was spawned while the loop is paused")
        lid, key, node = flag(argv, "--lease"), flag(argv, "--item"), flag(argv, "--node")
        visit = int(flag(argv, "--visit"))
        slot = next((d for d in lease.leases().values() if d.get("lease") == lid), None)
        holder = (slot or {}).get("holder") or {}
        if (holder.get("subject"), holder.get("node"), holder.get("visit")) != (key, node, visit):
            self.violation(f"C9: the lease {lid} holds {holder}, the wrapper was given "
                           f"{key}/{node}/v{visit}")
        if self.events_on and self.rng.random() < 0.02:
            self.count("event:spawn-failed")
            raise OSError("fork: Resource temporarily unavailable")
        pid = self.procs.spawn("agent")
        if self.force.get("agent"):
            plan = self.force.pop("agent")
        elif self.events_on:
            plan = self.rng.choices(
                ["done", "done_nocommit", "dismiss_all", "blocked", "needs_context", "provider",
                 "agent_error", "crash", "hang", "hang_hard", "dirty", "checkout_b", "nobind",
                 "forever"],
                [55, 4, 6, 5, 2, 7, 3, 4, 3, 2, 3, 2, 1, 1])[0]
        else:
            plan = "done"
        ticks = 0 if not self.events_on else \
            (self.rng.randint(0, 2) if plan not in ("forever",) else 10_000)
        agent = Agent(self, pid, lid, key, node, visit, flag(argv, "--model"), plan, ticks,
                      self.wt[self.world_key(key)]["head"])
        self.count(f"agent:{plan}")
        self.note(f"spawned {lid} ({plan}, pid {pid})")
        self.spawned[lid] = (node, key, (self.last_decision or {}).get("sha"), visit)
        if plan == "nobind":                          # the wrapper died before binding
            self.procs.exit(pid)
            return pid
        lease.bind(lid, pid)
        self.agents[pid] = agent
        mode = lease.pause_mode()                    # Minor 14: bound after a pause began
        if mode == "stop":
            self.agent_end(agent, exit_code=6, error_kind="terminated", error="paused (stop)")
        elif mode == "freeze":
            agent.stopped = True
            self.procs.table[pid]["stopped"] = True
        return pid

    def agents_step(self) -> None:
        for agent in list(self.agents.values()):
            if not agent.alive or agent.stopped:
                continue
            if agent.plan not in ("hang", "hang_hard"):
                try:
                    lease.heartbeat(agent.lease, now=self.t)
                except lease.LeaseLost as exc:      # fencing: stop, a lease-lost result
                    self.note(f"agent {agent.lease} lost its lease: {exc}")
                    self.agent_end(agent, exit_code=6, error_kind="lease-lost", error=str(exc))
                    continue
            if agent.plan in ("hang", "hang_hard", "forever"):
                continue
            agent.ticks -= 1
            if agent.ticks < 0:
                if agent.plan == "crash":
                    self.agent_die(agent, "crashed")
                else:
                    self.agent_finish(agent)

    def finish_due_agents(self, *, mid_tick: bool) -> None:
        for agent in list(self.agents.values()):
            if agent.alive and not agent.stopped and agent.ticks <= 0 \
                    and agent.plan not in ("hang", "hang_hard", "forever", "crash"):
                if mid_tick:
                    self.count("event:result-mid-tick")
                self.agent_finish(agent)

    def agent_die(self, agent: Agent, why: str) -> None:
        agent.alive = False
        self.agents.pop(agent.pid, None)
        self.procs.exit(agent.pid)
        self.note(f"agent {agent.lease} died ({why}), no result")

    def _measure_for_result(self, key: str) -> dict:
        pr, wt = self.prs[self.world_key(key)], self.wt[self.world_key(key)]
        return {"head": wt["head"], "tree": self.tree(wt["head"]),
                "dirty": wt["dirty"] is not None, "fork_head": self.fork.get(pr["branch"]),
                "fork_read": not self.github_down}

    def agent_end(self, agent: Agent, *, exit_code: int, error_kind=None, error=None,
                  status=None, tasks=None) -> None:
        """agent_run's step 8+9: the result and the release, one transaction; then it exits."""
        m = self._measure_for_result(agent.key)
        doc = agent_run.result_doc(
            agent.lease, agent.key, agent.node, agent.visit, agent.model,
            f"logs/agents/{agent.lease}.log", started_at=iso(agent.started), ended_at=iso(self.t),
            exit=exit_code, status=status, status_line=f"status: {status}" if status else None,
            error=error, error_kind=error_kind, session="ses_fake" if status else None,
            turns=1, head_before=agent.head_before, head=m["head"], tree=m["tree"],
            progress=m["head"] != agent.head_before, dirty=m["dirty"],
            fork_head=m["fork_head"], fork_read=m["fork_read"], tasks=tasks or {})
        with contextlib.redirect_stderr(io.StringIO()):
            agent_run.record(agent.lease, doc, status or error_kind or f"exit-{exit_code}")
        agent.alive = False
        self.agents.pop(agent.pid, None)
        self.procs.exit(agent.pid)
        self.note(f"agent {agent.lease} -> {status or error_kind} (exit {exit_code})")

    def agent_finish(self, agent: Agent) -> None:
        key, plan = agent.key, agent.plan
        rec = state.read(f"work/{key}") or {}
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else {}
        ids = list(rnd.get("tasks") or []) if rnd.get("closed_at") is None else []
        wt, pr = self.wt[self.world_key(key)], self.prs[self.world_key(key)]
        lines = []
        if plan == "provider":
            return self.agent_end(agent, exit_code=6, error_kind="provider",
                                  error="429 Too Many Requests")
        if plan == "agent_error":
            return self.agent_end(agent, exit_code=6, error_kind="agent-error",
                                  error="tool call failed")
        if plan in ("blocked", "needs_context"):
            status = "BLOCKED" if plan == "blocked" else "NEEDS_CONTEXT"
            return self.agent_end(agent, exit_code=1, status=status,
                                  tasks=agent_run.task_outcomes(f"status: {status}"))
        if plan in ("done", "dirty", "checkout_b"):
            if plan == "checkout_b":
                wt["branch"] = f"{pr['branch']}-alt"     # the agent's `checkout -b` (M11)
            files = ("src/lib.rs",) if self.rng.random() < 0.7 else ("docs/a.md",)
            wt["head"] = self.commit(wt["head"], files=files, by="agent")
            if plan == "dirty":
                wt["dirty"] = "untracked"               # a DONE with an untracked leftover
            for i, tid in enumerate(ids):
                if self.events_on and i > 0 and self.rng.random() < 0.15:
                    lines.append(f"task {tid}: dismissed: does not reproduce on {wt['head'][:7]}")
                else:
                    lines.append(f"task {tid}: fixed")
        elif plan == "empty_commit":                     # `git commit --allow-empty`
            wt["head"] = self.commit(wt["head"], by="agent", tree=self.tree(wt["head"]))
            lines += [f"task {tid}: fixed" for tid in ids]
        elif plan == "dismiss_all":
            lines += [f"task {tid}: dismissed: not a bug (see the spec)" for tid in ids]
        elif plan == "done_nocommit":
            lines += [f"task {tid}: fixed." for tid in ids]
        text = "\n".join(lines + ["status: DONE"])
        self.agent_end(agent, exit_code=0, status="DONE", tasks=agent_run.task_outcomes(text))

    def accepted(self, doc: dict) -> None:
        """A consumed result advanced its item: its run is a success (I8)."""
        if not isinstance(doc, dict):
            return
        lid = doc.get("lease")
        if doc.get("kind") == "agent" and lid in self.spawned:
            if doc.get("status") in rules.DONE_OK:
                self.succeeded.add(self.spawned[lid])
        elif doc.get("kind") == "manual":
            k = (doc.get("node"), doc.get("subject"), doc.get("visit"))
            if k in self.manual_made and doc.get("status") in rules.DONE_OK:
                self.succeeded.add((k[0], k[1], self.manual_made[k], k[2]))

    # -- the fake human --------------------------------------------------------------------
    def human_step(self) -> None:
        queue = state.read("queue", []) or []
        for t in queue:
            if not isinstance(t, dict) or t.get("status") not in OPEN:
                continue
            if t.get("kind") == "manual" and self.events_on:
                self.human_manual(t)
            elif t.get("kind") == "question" and self.events_on and self.rng.random() < 0.35:
                self.human_question(t)
        for name, doc in lease.leases().items():              # §1.7: the human decides
            if (doc.get("holder") or {}).get("kind") == "v1-legacy" and doc.get("state") in LIVE:
                break
        else:
            for k in self.prs:
                rec = state.read(f"work/{k}") or {}
                if (rec.get("parked") or {}).get("reason") == "legacy-live" \
                        and not rec.get("closed") and k not in self.parks:
                    self.note(f"the v1 process is gone: human resumes {k}")
                    self.cli(work.main, ["resume", k])
        for key, since in list(self.parks.items()):          # the human's own parks end
            if not self.events_on or self.n_tick - since >= 3:
                rec = state.read(f"work/{key}") or {}
                if (rec.get("parked") or {}).get("reason") == "humano":
                    self.note(f"human resumes their park of {key}")
                    self.cli(work.main, ["resume", key])
                del self.parks[key]
        if self.events_on and self.rng.random() < 0.02:
            legacy = [t for t in queue if isinstance(t, dict) and t.get("legacy")
                      and t.get("status") == "new"]
            if legacy:
                tid = self.rng.choice(legacy)["id"]
                self.note(f"human promotes the legacy {tid}")
                self.count("event:promote")
                self.cli(task.main, ["promote", tid])

    def human_manual(self, t: dict) -> None:
        node, key = t.get("node"), t.get("subject")
        if self.world_key(key) is None:
            return
        rec = state.read(f"work/{key}") or {}
        if rec.get("closed"):
            return
        job = self.human.get(key)
        if job is None or job.get("task") != t["id"]:
            if self.rng.random() > 0.5:
                return
            job = {"task": t["id"], "node": node, "phase": "start",
                   "plan": self.rng.choices(["commit", "dismiss", "blocked", "nocommit"],
                                            [75, 10, 8, 7])[0] if node == "fix" else "commit"}
            self.human[key] = job
        wt, pr = self.wt[self.world_key(key)], self.prs[self.world_key(key)]
        if node == "ask":
            answers = state.read("answers", {}) or {}
            if not any(isinstance(q, dict) and q.get("subject") == key and q.get("answer") is None
                       for q in answers.values()):
                self.count("lingering-ask-task")        # QA-I-01: answered, the task still open
                return
            rc = self.cli(work.main, ["answer", key, "--text", "carry on as you see fit"])
            self.note(f"human answers {key}: rc={rc} {self.last_cli[3][:80]}")
            self.count(f"human:answer:{rc}")
            del self.human[key]
            return
        if job["phase"] == "start":
            if node == "rebase":
                tip = len(self.upstream) - 1
                f = self.fork.get(pr["branch"])
                like = [wt["head"]]
                if f and self.commits[f]["by"] == "external" and self.rng.random() < 0.5:
                    # a careful human pulls the other writer's commit into the rebase; the other
                    # half rebases only the worktree, as the task says, and the loop must then
                    # refuse to publish over that commit (QA-I-03 = 2a C-1: the B3 check below)
                    like.append(f)
                    self.absorbed.add(f)
                pr["base"] = tip
                wt["head"] = self.commit(self.upstream[tip], by="human", like=like)
                wt["dirty"] = None
            elif job["plan"] == "commit":
                wt["head"] = self.commit(wt["head"], files=("src/lib.rs",), by="human")
            job["phase"] = "committed"
            job["at_tick"] = self.n_tick
            if self.rng.random() < 0.6:
                return                                   # B2: a tick re-measures before the record
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else {}
        argv = ["record", key, node]
        if node == "fix":
            status = "BLOCKED" if job["plan"] == "blocked" else "DONE"
            argv += ["--status", status]
            if status == "DONE":
                for tid in rnd.get("tasks") or []:
                    argv += ["--task", f"{tid}=dismissed:not a bug" if job["plan"] == "dismiss"
                             else f"{tid}=fixed"]
        else:
            argv += ["--status", "DONE"]
        expected = self.record_expected(key, rec, node, job, t)
        rc = self.cli(work.main, argv)
        self.note(f"human records {key} {node} {job['plan']}: rc={rc} {self.last_cli[3][:100]}")
        self.count(f"human:record:{node}:{rc}")
        if expected and rc != 0:
            self.violation(f"B2: work.py record {key} {node} was refused although the human "
                           f"committed past the round's start and the item waits for it: "
                           f"{self.last_cli[3]}")
        if rc == 0 and job.get("at_tick") is not None and job["at_tick"] < self.n_tick:
            self.count("event:record-after-a-tick")
        if rc == 0 and node == "rebase":
            after = state.read(f"work/{key}") or {}
            arnd = after.get("round") if isinstance(after.get("round"), dict) else {}
            held = self.fix_content.get(key)
            if arnd.get("closed_at") is None and arnd.get("fix_head") not in (None, wt["head"]) \
                    and held and held["n"] == arnd.get("n") \
                    and held["content"] <= self.commits[wt["head"]]["content"]:
                self.count("known:QA-I-12")   # the rebase kept the fix, the record left it behind
        if rc == 0 or job["plan"] in ("nocommit",):
            if rc != 0:
                job["plan"], job["phase"] = "commit", "start"   # the human commits after all
            else:
                del self.human[key]

    def record_expected(self, key, rec, node, job, t) -> bool:
        """The case B2 promises: a clean commit past the round's start, the item parked on this
        very task, nothing pending - the record must be accepted."""
        if node != "fix" or job["plan"] != "commit":
            return False
        wt, pr = self.wt[self.world_key(key)], self.prs[self.world_key(key)]
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else {}
        manual = (rec.get("manual") or {}).get("fix") or {}
        if wt["dirty"] or wt["branch"] != pr["branch"] or rnd.get("closed_at") is not None:
            return False
        reds = {v.get("sha") for v in (rec.get("verdicts") or {}).values()
                if isinstance(v, dict) and v.get("verdict") == "red"}
        if wt["head"] in reds | {rnd.get("from_head")}:
            return False
        if manual.get("task") != t["id"] or manual.get("visit") != int(rec.get("visit") or 0) + 1:
            return False
        if (rec.get("parked") or {}).get("wake_on") != "result":
            return False
        if state.list_names("results/") or rec.get("running"):
            return False
        if any((d.get("holder") or {}).get("subject") == key and d.get("state") in LIVE
               for d in lease.leases().values()):
            return False
        return True

    def human_question(self, t: dict) -> None:
        key, node = t.get("subject"), t.get("node")
        if str(t.get("id", "")).startswith("q-policy-"):
            return                                           # the policy event fixes itself
        if key is None:
            self.note(f"human resumes the node {node}")
            self.cli(work.main, ["resume", "--node", node])
            return
        if self.world_key(key) is None:
            return
        wt, pr = self.wt[self.world_key(key)], self.prs[self.world_key(key)]
        # the human removes the cause first: a clean tree, the item's branch, the fork in sync
        wt["dirty"] = None
        wt["branch"] = pr["branch"]
        f = self.fork.get(pr["branch"])
        rec = state.read(f"work/{key}") or {}
        back = rec.get("fork_expect")
        if f and f != back and self.rng.random() < 0.5:
            # §1.8 (v2.3): look at the fork, sync the worktree with it, vouch, resume
            wt["head"] = f
            self.absorbed.add(f)
            rc = self.cli(work.main, ["vouch", key])
            self.note(f"human syncs {key} to the fork {f[:7]} and vouches: rc={rc} "
                      f"{self.last_cli[3][:80]}")
            self.count(f"human:vouch:{rc}")
        elif f and self.commits[f]["by"] == "external" and back and back in self.commits:
            self.fork[pr["branch"]] = back                   # the human restores the fork
            self.note(f"human restores the fork of {key} to {back[:7]}")
        while self.commits[wt["head"]]["by"] == "external" and wt["head"] not in self.absorbed \
                and self.commits[wt["head"]]["parent"]:
            wt["head"] = self.commits[wt["head"]]["parent"]  # drops the stray local commit only
        rec = state.read(f"work/{key}") or {}
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else {}
        fix = rnd.get("fix_head") if rnd.get("closed_at") is None else None
        if fix and fix in self.commits and not self.has_fix(key, rnd) \
                and "fix_in_worktree" in str(t.get("reason") or ""):
            if self.commits[fix]["parent"] == wt["head"] and self.rng.random() < 0.5:
                # the hint's other remedy, git cherry-pick <fix_head>: a new commit with the
                # fix's tree and not its sha - the ruling's tree rule accepts it
                wt["head"] = self.commit(wt["head"], by="human", tree=self.tree(fix), like=fix)
                self.note(f"human restores {key}'s accepted fix {fix[:7]} (cherry-picks it)")
                self.count("human:restore-fix:cherry-pick")
            else:
                wt["head"] = fix                              # git reset --hard <fix_head>
                self.note(f"human restores {key}'s accepted fix {fix[:7]} (reset to it)")
                self.count("human:restore-fix")
        rc = self.cli(work.main, ["resume", key])
        self.note(f"human resumes {key} ({t['id']}): rc={rc}")
        self.count("human:resume")

    # -- the events ------------------------------------------------------------------------
    def open_keys(self) -> list[str]:
        return [k for k, p in self.prs.items() if p["state"] == "open"]

    def reset_after_fix(self, key: str, *, target: str | None = None) -> bool:
        """The ruling's event: after a fix was accepted (round.fix_head set), a human resets the
        worktree - to the round's starting head (its tree), or to another commit off it that
        lacks the fix. Returns whether it happened."""
        rec = state.read(f"work/{key}") or {}
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else {}
        fix = rnd.get("fix_head") if rnd.get("closed_at") is None else None
        wt = self.wt.get(self.world_key(key) or "")
        if not fix or wt is None or not self.has_fix(key, rnd) \
                or rnd.get("from_head") not in self.commits:
            return False
        target = target or self.rng.choice(["start", "other"])
        if target == "start":
            wt["head"] = rnd["from_head"]                   # git reset --hard <from_head>
        else:
            wt["head"] = self.commit(rnd["from_head"], files=("src/elsewhere.rs",), by="human")
        self.reset_fixes[key] = fix
        self.note(f"a human resets {key} to {target} after its accepted fix {fix[:7]}")
        self.count(f"event:reset-after-fix-{target}")
        return True

    def squash(self, key: str) -> bool:
        """The ruling's other event: after a fix was accepted, a human squashes the round's
        commits onto the merge-base (what publish's S11 does too) - one new commit with HEAD's
        tree, so round.fix_head is no longer an ancestor of HEAD while the fix is all there (its
        tree). Never under a running node, agent or manual job of the item. Returns whether it
        happened."""
        rec = state.read(f"work/{key}") or {}
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else {}
        wk = self.world_key(key)
        if wk is None or rec.get("closed") or rec.get("running") or key in self.human \
                or rnd.get("closed_at") is not None or not self.has_fix(key, rnd):
            return False
        wt, m = self.wt[wk], self.merge_base(key)
        head = wt["head"]
        if wt["dirty"] or self.commits[head]["parent"] == m or any(
                (d.get("holder") or {}).get("subject") == key and d.get("state") in LIVE
                for d in lease.leases().values()):
            return False
        wt["head"] = self.commit(m, by="human", tree=self.tree(head), like=head)
        self.note(f"a human squashes {key} onto the merge-base: {head[:7]} -> {wt['head'][:7]} "
                  f"(tree {self.tree(head)[:7]}, the accepted fix {rnd['fix_head'][:7]})")
        self.count("event:squash")
        return True

    def external_commit(self, key: str, why: str) -> None:
        wt = self.wt[self.world_key(key)]
        wt["head"] = self.commit(wt["head"], files=("src/other.rs",), by="external")
        self.note(f"an external commit in the worktree of {key} ({why})")
        self.count("event:external-commit")

    def events(self) -> None:
        r = self.rng
        if self.github_down:
            self.github_down -= 1
        for key in self.open_keys():
            pr = self.prs[self.world_key(key)]
            if r.random() < 0.07:
                self.new_finding(key)
                self.count("event:new-finding")
            if r.random() < 0.015:
                mine = [c for c in self.comments if c["pr"] == pr["n"] and c["author"] == CODERABBIT]
                if mine:
                    r.choice(mine)["body_sha256"] = self.hexid("edit")
                    self.count("event:finding-edited")
            if r.random() < 0.008:
                self.issue_body[pr["issue"]] = self.hexid("body")
                self.count("event:issue-body-edited")
            if r.random() < 0.03:
                pr["mergeable"] = None if r.random() < 0.7 else False
                self.count(f"event:mergeable-{pr['mergeable']}")
            elif pr["mergeable"] is not True and r.random() < 0.3:
                pr["mergeable"] = True
            if r.random() < 0.004:
                pr["state"] = "merged" if r.random() < 0.7 else "closed"
                self.issue_open[pr["issue"]] = False
                self.note(f"the maintainer {pr['state']} {key}")
                self.count(f"event:{pr['state']}")
            if r.random() < 0.008:
                self.external_commit(key, why="by hand")
            if r.random() < 0.008:
                f = self.fork.get(pr["branch"])
                self.fork[pr["branch"]] = self.commit(f, files=("src/x.rs",), by="external")
                self.note(f"an external push to the fork of {key}")
                self.count("event:external-push")
            if r.random() < 0.004:
                self.wt[self.world_key(key)]["branch"] = f"{pr['branch']}-wip"
                self.count("event:checkout-b")
            if r.random() < 0.02:
                self.reset_after_fix(key)
            if r.random() < 0.03:
                self.squash(key)
            if r.random() < 0.004:
                self.wt[self.world_key(key)]["dirty"] = "untracked"
                self.count("event:untracked")
        if r.random() < 0.04:
            self.upstream.append(self.commit(self.upstream[-1], files=("src/up.rs",), by="base"))
            self.count("event:upstream-moved")
        if not self.github_down and r.random() < 0.025:
            self.github_down = r.randint(1, 8)
            self.note(f"GitHub is down for {self.github_down} tick(s)")
            self.count("event:github-down")
        if r.random() < 0.01 and self.open_keys():
            self.glitch_pr = r.choice(self.open_keys())
        if r.random() < 0.004:
            self.procs.reboot()
            for agent in list(self.agents.values()):
                agent.alive = False
            self.agents.clear()
            self.note("the machine rebooted")
            self.count("event:reboot")
        if self.v1_pid in self.procs.table and r.random() < 0.08:
            self.procs.exit(self.v1_pid)                 # the v1 agent finishes on its own
            self.note(f"the v1 process {self.v1_pid} ended")
            self.count("event:v1-process-ended")
        live = [a for a in self.agents.values() if a.alive]
        if live and r.random() < 0.02:
            agent = r.choice(live)
            agent.alive = False
            self.agents.pop(agent.pid, None)
            self.procs.reuse(agent.pid)
            self.note(f"agent {agent.lease} died and its pid {agent.pid} was reused")
            self.count("event:pid-reused")
        if live and r.random() < 0.03:
            agent = r.choice([a for a in self.agents.values() if a.alive] or live)
            if agent.key in self.prs and agent.key not in self.parks:
                rc = self.cli(work.main, ["park", agent.key, "--reason", "looking at it"])
                self.parks[agent.key] = self.n_tick
                self.note(f"human parks {agent.key} while its agent runs: rc={rc}")
                self.count("event:park-while-agent-runs")
        self.pause_events()
        if self.policy_garbled:
            self.policy_garbled -= 1
            if not self.policy_garbled:
                os.environ["E2E_GATE"] = self.e2e_gate
        elif r.random() < 0.01:
            self.policy_garbled = r.randint(1, 4)
            os.environ["E2E_GATE"] = "sometimes"
            self.count("event:policy-garbled")
        if self.corrupt is not None:
            path, raw, until = self.corrupt
            if self.n_tick >= until:
                path.write_bytes(raw)                  # the human repairs the hand edit
                self.corrupt = None
                self.note("the corrupt budget.json is repaired")
        elif r.random() < 0.006 and (self.orch / "state" / "budget.json").exists():
            path = self.orch / "state" / "budget.json"
            raw = path.read_bytes()
            path.write_text('{"schema": 2, "cap": ')    # a hand edit cut short (FD-1)
            self.corrupt = (path, raw, self.n_tick + r.randint(1, 3))
            self.note("budget.json is corrupt")
            self.count("event:corrupt-concept")
        if self.model_off:
            self.model_off -= 1
            if not self.model_off and self.model:
                os.environ["MODEL_FIX"] = self.model
        elif self.model and r.random() < 0.01:
            self.model_off = r.randint(2, 6)
            os.environ.pop("MODEL_FIX", None)
            self.count("event:model-unset")

    def pause_events(self) -> None:
        r = self.rng
        marker = self.orch / "locks" / "loop-paused"
        if self.paused is None:
            if r.random() < 0.012:
                mode = "freeze" if r.random() < 0.5 else "soft"
                self.paused = {"mode": mode, "since": iso(self.t),
                               "until": self.n_tick + r.randint(1, 4)}
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(json.dumps({"paused_at": self.paused["since"], "mode": mode,
                                              "by": "fake-world"}))
                if mode == "freeze":
                    for doc in lease.leases().values():
                        if doc.get("schema") == 2 and doc.get("state") in LIVE:
                            self.fake_signal(doc, _signal.SIGSTOP)
                self.note(f"pause --{mode}")
                self.count(f"event:pause-{mode}")
            return
        if self.n_tick >= self.paused["until"] or not self.events_on:
            if self.paused["mode"] == "freeze":       # §6.11: thaw, then CONT, then the marker
                lease.thaw(self.paused["since"], now=self.t)
                for doc in lease.leases().values():
                    if doc.get("schema") == 2 and doc.get("state") in LIVE:
                        self.fake_signal(doc, _signal.SIGCONT)
            marker.unlink()
            self.note(f"resume (from {self.paused['mode']})")
            self.paused = None

    # -- the checks --------------------------------------------------------------------------
    def diff(self, old: dict, new: dict) -> set:
        out = set()
        for k in set(old) | set(new):
            a, b = old.get(k), new.get(k)
            if canonical(a) == canonical(b):
                continue
            if k in ("round", "verdicts") and isinstance(a, dict) and isinstance(b, dict):
                for sub in set(a) | set(b):
                    if canonical(a.get(sub)) != canonical(b.get(sub)):
                        out.add(f"{k}.{sub}")
            else:
                out.add(k)
        return out

    def check_work_write(self, action: str, name: str, old, new, fields=None) -> None:
        if old is None:
            if action != "fake:adopt" and not action.startswith("migrate:"):
                self.violation(f"I2: {name} was created by {action}, not by its creator (adopt)")
            return
        if not isinstance(old, dict) or not isinstance(new, dict):
            return
        if old.get("closed"):
            # M16: a closed item never moves and none of its results is applied; the one write
            # it may still get is the runner clearing the marker of the close run itself
            changed = self.diff(old, new)
            marker_only = changed == {"running"} and (new.get("running") is None
                                                      or action == "fake:leftover-marker")
            # RN-4: the terminal node's own run closed it; entering `close` records that, once
            into_close = action.startswith("runner:") and new.get("node") == "close" \
                and old.get("node") != "close" and int(new.get("visit") or 0) == \
                int(old.get("visit") or 0) + 1 and changed <= {
                    "node", "visit", "node_since", "rondas", "next", "manual", "parked"}
            if changed and not (marker_only or into_close):
                self.violation(f"M16: the closed {name} changed ({action}: {sorted(changed)})")
            return
        if int(new.get("visit") or 0) < int(old.get("visit") or 0):
            self.violation(f"W:visit of {name} went back ({old.get('visit')} -> "
                           f"{new.get('visit')}, {action})")
        changed = self.diff(old, new)
        if not changed:
            return
        allowed = RUNNER_FIELDS if action.startswith("runner:") else MIGRATE_FIELDS \
            if action.startswith("migrate:") else WRITERS.get(action)
        if action == "runner:wake":
            # the orchestrator's ruling: stall_from has two writers, work.py resume and the
            # runner's capacity wake (REG-3: a woken item's stall clock restarts there)
            allowed = allowed | {"stall_from"}
        if allowed is None:
            self.violation(f"I2: {name} was written by an unknown writer {action}: "
                           f"{sorted(changed)}")
        bad = {f for f in changed if f not in allowed
               and not (f.startswith("round.") and "round" in allowed)}
        if bad:
            self.violation(f"I2 (§1.4): {action} wrote {sorted(bad)} of {name}")
        for f in WRITE_ONCE:
            if f in changed and old.get(f) is not None:
                self.violation(f"I2: the write-once {name}:{f} was rewritten by {action}")
        if changed & {"round.fix_head", "round.fix_tree"}:
            # the ruling: accepting a fix writes round.fix_head AND round.fix_tree, its tree (the
            # runner's consume or work.py record); an accepted rebase inside the round moves both
            rnd = new.get("round") if isinstance(new.get("round"), dict) else {}
            fix, fix_tree = rnd.get("fix_head"), rnd.get("fix_tree")
            if fix in self.commits and fix_tree != self.tree(fix):
                self.violation(f"the ruling: {action} recorded {name}:round.fix_head {fix[:7]} "
                               f"with round.fix_tree {str(fix_tree)[:7]}, not its tree "
                               f"{self.tree(fix)[:7]}")
            wt = self.wt.get(self.world_key(name.split("/", 1)[1]) or "")
            if action == "work:record:fix_head" and wt is not None and fix != wt["head"]:
                self.violation(f"the ruling: work.py record moved {name}'s accepted fix to "
                               f"{str(fix)[:7]}, not the head it measured {wt['head'][:7]}")
            key = name.split("/", 1)[1]
            if fix in self.commits and rnd.get("closed_at") is None:
                held = self.fix_content.get(key)
                if (fields or {}).get("node") == "rebase":
                    self.count("rebase:moved-the-fix")
                    lost = held["content"] - self.commits[fix]["content"] \
                        if held and held["n"] == rnd.get("n") else frozenset()
                    if lost:   # QA-I-11 (fixed): never onto a head without the fix
                        self.violation(f"I8 (the ruling, QA-I-11): the accepted rebase of {key} "
                                       f"moved round.fix_head to {fix[:7]}, a head without the "
                                       f"round's accepted fix ({len(lost)} of its changes "
                                       f"missing)")
                else:   # an accepted fix: the agent's (runner:consume), a human's (work.py record)
                    start = self.commits.get(rnd.get("from_head")) or {}
                    self.fix_content[key] = {"n": rnd.get("n"), "content": self.commits[fix][
                        "content"] - start.get("content", frozenset())}
        if "fork_expect" in changed:
            # v2.3 (C-1, M-2): never by an advance; the runner only for an accepted implement
            # (PG-1); take = the fork head it opens the round on; vouch = the measured head
            if action.startswith("runner:") and "results" not in changed:
                self.violation(f"B3/C-1: the runner moved {name}:fork_expect ({action}: "
                               f"{str(old.get('fork_expect'))[:7]} -> "
                               f"{str(new.get('fork_expect'))[:7]})")
            if action == "fake:adopt" and old.get("fork_expect") is not None:
                self.violation(f"B3: adopt refreshed {name}:fork_expect")
            if action == "take:round" and new.get("fork_expect") != old.get("fork_head"):
                self.violation(f"M-2: take set {name}:fork_expect to "
                               f"{str(new.get('fork_expect'))[:7]}, not W:fork_head")
            if action == "work:vouch":
                pr = self.prs.get(self.world_key(name.split('/', 1)[1]) or "")
                wt = self.wt.get(self.world_key(name.split('/', 1)[1]) or "")
                if pr is None or wt is None or wt["head"] != new.get("fork_expect"):
                    self.violation(f"M-2: work.py vouch vouched for {name} at a head the "
                                   "worktree is not at")

    def check_decision(self, view, lane: str, doc: dict) -> None:
        """Before every act: the invariants on the View the decision was made from."""
        pol = view.policy or {}
        slots_max = self.slots
        live = [d for d in view.slots.values() if isinstance(d, dict) and d.get("schema") == 2
                and d.get("state") in LIVE]
        if len(live) > slots_max:
            self.violation(f"I3: {len(live)} agent leases with SLOTS={slots_max}")
        manual = [t for t in view.queue if isinstance(t, dict) and t.get("kind") == "manual"
                  and t.get("status") in OPEN and t.get("node") in AGENT_NODES]
        if len(manual) > int(pol.get("MANUAL_SLOTS") or 1):
            self.violation(f"I3: {len(manual)} open manual tasks of agent nodes "
                           f"({[t['id'] for t in manual]}) with MANUAL_SLOTS=1")
        per = {}
        for d in live:
            s = (d.get("holder") or {}).get("subject")
            per[s] = per.get(s, 0) + 1
        for t in manual:
            per[t.get("subject")] = per.get(t.get("subject"), 0) + 1
        crowded = {s: n for s, n in per.items() if n > 1}
        if crowded:
            self.violation(f"I3/M3: more than one agent work for {crowded}")
        ids = [t.get("id") for t in view.queue if isinstance(t, dict)]
        if len(ids) != len(set(ids)):
            dup = sorted({i for i in ids if ids.count(i) > 1})
            self.violation(f"B2/M8: two queue rows share an id: {dup}")
        open_manual = {}
        for t in view.queue:
            if isinstance(t, dict) and t.get("kind") == "manual" and t.get("status") in OPEN:
                k = (t.get("node"), t.get("subject"), t.get("visit"))
                open_manual[k] = open_manual.get(k, 0) + 1
        if any(n > 1 for n in open_manual.values()):
            self.violation(f"B2: two open manual tasks for one (node, subject, visit): "
                           f"{open_manual}")
        prs, branches = {}, {}
        for k, w in view.work.items():
            if isinstance(w, dict) and not w.get("unreadable") and not w.get("closed"):
                if w.get("pr") is not None:
                    prs.setdefault(w["pr"], []).append(k)
                if w.get("branch"):
                    branches.setdefault(w["branch"], []).append(k)
                v = int(w.get("visit") or 0)
                if v < self.last_visit.get(k, 0):
                    self.violation(f"W:visit of {k} went back to {v}")
                self.last_visit[k] = v
        two = {p: ks for p, ks in {**prs, **branches}.items() if len(ks) > 1}
        if two:
            self.violation(f"§1.2: two open items hold one PR or branch: {two}")
        if lane == "work" and view.results and not view.errors:
            self.violation(f"B5: the work lane decided with unconsumed results "
                           f"{sorted(view.results)}")
        accion, node = doc.get("accion"), doc.get("node")
        # the marker itself, not view.paused: the check must not trust what it checks
        paused = (self.orch / "locks" / "loop-paused").exists()
        if paused and accion not in (None, "advance"):
            nd = runner.node_def(self.graph, node)
            if accion == "escalate" or nd.get("efecto") != "observa":
                self.violation(f"I5 (v2.2): while paused the engine proposed {accion} {node} "
                               f"({nd.get('efecto')}) for {doc.get('subject')}")
        if accion in ("run", "spawn", "manual"):
            nd = runner.node_def(self.graph, node)
            if nd.get("ambito") == "item":
                t = (node, doc.get("subject"), doc.get("sha"), doc.get("run_visit"))
                if t in self.succeeded:
                    self.violation(f"I8: {t} succeeded and was decided again ({accion})")
                if not re.match(r"^E\d+[bc]?\b", str(doc.get("edge") or "")):
                    self.violation(f"§5.10: the item decision {accion} {node} names no edge: "
                                   f"{doc.get('edge')!r}")
            elif node in state.WATERMARKS:
                versions = tuple(view.versions.get(s) for s in state.WATERMARKS[node])
                if self.global_success.get(node) == versions:
                    self.violation(f"I8: {node} succeeded on these inputs and was decided "
                                   "again before any of them changed")
        if accion == "manual":
            k = (node, doc.get("subject"), doc.get("run_visit"))
            self.manual_made.setdefault(k, doc.get("sha"))
        if (accion, node) in (("run", "publish-update"), ("manual", "rebase")):
            # signal 54 is a precondition of both: neither starts while the worktree lacks the
            # round's accepted fix (the ruling; for rebase, the driver's seed 20)
            w = view.work.get(doc.get("subject")) or {}
            rnd = w.get("round") if isinstance(w.get("round"), dict) else {}
            fixed = any(isinstance(o, dict) and o.get("outcome") == "fixed"
                        for o in (rnd.get("outcomes") or {}).values())
            wk = self.world_key(doc.get("subject"))
            if fixed and rnd.get("closed_at") is None and rnd.get("fix_head") and wk \
                    and not self.has_fix(doc.get("subject"), rnd):
                self.violation(f"signal 54: {node} decided for {doc.get('subject')} although "
                               f"its worktree lacks the round's accepted fix "
                               f"{rnd['fix_head'][:7]} (I8: a publication without the fix)")
            held = self.fix_content.get(doc.get("subject"))
            if fixed and rnd.get("closed_at") is None and wk and held and node == "publish-update" \
                    and held["n"] == rnd.get("n") \
                    and not held["content"] <= self.commits[self.wt[wk]["head"]]["content"]:
                self.violation(f"I8: publish-update decided for {doc.get('subject')} although "
                               f"its worktree lacks changes of the round's accepted fix (the "
                               f"recorded fix head {str(rnd.get('fix_head'))[:7]} is not them)")
        if accion == "escalate" and node in ("publish-update", "rebase") \
                and "fix_in_worktree" in str(doc.get("why") or ""):
            w = view.work.get(doc.get("subject")) or {}
            rnd = w.get("round") if isinstance(w.get("round"), dict) else {}
            if rnd.get("closed_at") is None and self.has_fix(doc.get("subject"), rnd):
                head = self.wt[self.world_key(doc.get("subject"))]["head"]
                how = "ancestry" if self.contains(head, rnd["fix_head"]) else "tree (a squash)"
                self.violation(f"the ruling (signal 54): {node} of {doc.get('subject')} "
                               f"escalated on fix_in_worktree although its worktree holds the "
                               f"accepted fix {rnd['fix_head'][:7]} by its {how}: "
                               f"{str(doc.get('why'))[:160]}")
            self.count("escalate:fix-not-in-worktree")
        if accion == "escalate" and doc.get("subject") is not None:
            same = [t["id"] for t in view.queue if isinstance(t, dict)
                    and t.get("kind") == "question" and t.get("status") in OPEN
                    and t.get("subject") == doc.get("subject") and t.get("node") == node
                    and t.get("visit") == doc.get("visit")]
            if same:
                self.violation(f"escalates once: {node} {doc.get('subject')} v{doc.get('visit')} "
                               f"is escalated again while {same} is open")
        # B1: a recorded outcome is never stranded
        for key, w in view.work.items():
            if not isinstance(w, dict) or w.get("unreadable") or w.get("closed"):
                continue
            nxt = w.get("next")
            if not isinstance(nxt, dict) or nxt.get("run_visit") != int(w.get("visit") or 0) + 1:
                continue
            target = runner.node_def(self.graph, nxt.get("node"))
            parked = w.get("parked") if isinstance(w.get("parked"), dict) else None
            if target.get("carril") != lane or (parked and parked.get("wake_on") not in
                                                ("result", "answer", "cooldown")):
                continue
            if workflow.hecho(view, nxt["node"], key) is True:
                d = workflow.decide_for(view, lane, key)
                if d.get("accion") != "advance" or d.get("node") != nxt["node"]:
                    self.violation(f"B1: {key} has W:next {nxt['node']} done and its decision "
                                   f"is {d.get('accion')} {d.get('node')} ({d.get('why')})")

    def decider(self, view, lane: str) -> dict:
        self.last_view = view
        doc = workflow.decide(view, lane, log=True)
        self.check_decision(view, lane, doc)
        self.last_decision = doc
        if doc.get("node"):
            self.note(f"decide {lane}: {doc.get('accion')} {doc.get('node')} "
                      f"{doc.get('subject') or '-'} ({str(doc.get('why'))[:110]})")
        return doc

    def after_tick(self, lane: str, out: dict | None) -> None:
        if (self.orch / "state" / ".journal.json").exists():
            self.violation("I1: a journal was left behind after a tick")
        names = set(state.list_names("work/"))
        if not self.seen_work <= names:
            self.violation(f"I7: work records disappeared: {sorted(self.seen_work - names)}")
        self.seen_work |= names
        results = set(state.list_names("results/"))
        archived = set(state.list_names("archive/results/"))
        bases = {n.split("/")[-1] for n in results} | {n.split("/")[-1] for n in archived}
        for lid in self.seen_results:
            if lid not in bases and not any(b.startswith(lid + "-") for b in bases):
                self.violation(f"I7: the result {lid} disappeared")
        self.seen_results |= {n.split("/")[-1] for n in results}
        # decide lines (§5.10, F74)
        path = self.orch / "history.jsonl"
        if path.exists():
            with open(path, "rb") as fh:
                fh.seek(self.history_at)
                chunk = fh.read()
                self.history_at += len(chunk)
            for raw in chunk.decode("utf-8", "replace").splitlines():
                try:
                    line = json.loads(raw)
                except ValueError:
                    self.violation(f"I1: history.jsonl holds a line that is not JSON: {raw[:80]}")
                if line.get("action") != "decide":
                    continue
                if line.get("node") is None and (not line.get("why") or any(
                        not (s[2] if len(s) > 2 else "") for s in line.get("skipped") or [])):
                    self.violation(f"§10.2: a decide line without a reason: {raw[:160]}")
        # I8: the runs of this tick that succeeded (their outcome, as apply_outcome said)
        for run in self.tick_runs:
            node, key, outcome, rc = run["node"], run["key"], run["outcome"], run["rc"]
            if rc == 0 and outcome in ("advanced", "done"):
                if key is not None:
                    self.succeeded.add((node, key, run["sha"], run["run_visit"]))
                elif run["versions"] is not None:
                    self.global_success[node] = run["versions"]
            if rc == 0 and outcome in ("attempt", "escalated"):
                self.violation(f"§5.6: {node} {key} exited 0 without progress ({outcome})")
            self.count(f"outcome:{outcome}")
        # I6: an exit 6 never counted an attempt
        att = state.read("attempts", {}) or {}
        for akey, before in self.rc6:
            after = (att.get(akey) or {}).get("count")
            if after is not None and after > (before or 0):
                self.violation(f"I6: exit 6 of {akey} counted an attempt ({before} -> {after})")
        self.rc6 = []
        # attempts never exceed reintentos_max + 1 without a park
        for akey, entry in att.items():
            node, _, key = akey.partition(":")
            if key in ("-", "") or not isinstance(entry, dict):
                continue
            limit = int(runner.node_def(self.graph, node).get("reintentos_max") or 0) + 1
            if int(entry.get("count") or 0) > limit:
                rec = state.read(f"work/{key}") or {}
                if not rec.get("parked") and not rec.get("closed"):
                    self.violation(f"§10.2: {akey} has {entry.get('count')} attempts "
                                   f"(> {limit}) and is not parked")

    def run_tick(self, lane: str) -> None:
        self.tick_runs = []
        self.rc6 = []
        out = None
        try:
            out = runner.tick(lane, executor=self.executor, spawner=self.spawner,
                              decider=self.decider, clock=self.now, rng=self.jitter)
        except RunnerKilled as exc:
            k = self.killed or {}
            self.note(f"the runner was killed: {exc}")
            if k.get("marker"):
                def fn(rec, marker=k["marker"]):
                    rec["running"] = marker             # what the dead runner left behind
                    return rec
                state.update(f"work/{k['key']}", fn, "fake:leftover-marker")
            self.killed = None
            self.tick_runs = []
        except workflow.Unreadable as exc:
            if self.corrupt is None:
                raise
            self.note(f"{lane} tick: unreadable (exit 6): {str(exc)[:80]}")
            self.count("tick:unreadable")
        except state.StateError as exc:
            if self.corrupt is None:
                raise
            self.note(f"{lane} tick: state error (exit 6): {str(exc)[:80]}")
            self.count("tick:unreadable")
        self.after_tick(lane, out)

    # -- the run ---------------------------------------------------------------------------
    def tick(self) -> None:
        self.n_tick += 1
        self.t += TICK_S
        if self.events_on:
            self.events()
        elif self.paused is not None:
            self.pause_events()
        self.agents_step()
        self.human_step()
        if self.n_tick % 3 == 1:
            self.run_tick("observe")
        self.run_tick("work")
        self.run_tick("heavy")

    def settle(self) -> None:
        """The events stop: GitHub answers, the agents behave, nothing new arrives."""
        self.events_on = False
        self.github_down = 0
        self.glitch_pr = None
        if self.corrupt is not None:
            path, raw, _ = self.corrupt
            path.write_bytes(raw)
            self.corrupt = None
        os.environ["E2E_GATE"] = self.e2e_gate
        self.policy_garbled = 0
        if self.model:
            os.environ["MODEL_FIX"] = self.model
        self.model_off = 0
        for pr in self.prs.values():
            if pr["mergeable"] is not True:
                pr["mergeable"] = True
        for agent in self.agents.values():      # an agent that would run for hours finishes
            if agent.plan == "forever":
                agent.plan, agent.ticks = "done", 0
        if self.v1_pid in self.procs.table:      # and so does the v1 one
            self.procs.exit(self.v1_pid)

    def liveness(self) -> list[str]:
        """B7, §10.2: every item is waiting (no round open) or closed, or parked on an OPEN
        question or manual task that names it - never stuck in silence."""
        queue = state.read("queue", []) or []
        open_tasks = {t.get("id"): t for t in queue if isinstance(t, dict)
                      and t.get("status") in OPEN and t.get("kind") in ("question", "manual")}
        stuck = []
        for key in state.list_names("work/"):
            k = key.split("/", 1)[1]
            rec = state.read(key) or {}
            if rec.get("closed"):
                continue
            rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
            at_rest = rec.get("node") == "waiting" and not (rnd and rnd.get("closed_at") is None)
            parked = rec.get("parked") if isinstance(rec.get("parked"), dict) else {}
            waits = open_tasks.get(parked.get("task"))
            named = any(t.get("subject") == k for t in open_tasks.values())
            if waits is not None and waits.get("subject") == k:
                continue
            if at_rest:
                why = self.due_at_rest(k)
                if why is None or named:
                    continue
                stuck.append(f"{k} rests at waiting with a due step that never runs and no "
                             f"question names it (B7): {why}")
                continue
            if parked.get("reason") in ("adopted-branch", "legacy-live") \
                    and parked.get("wake_on") == "human":
                # §1.7's initial positions: "a human decides" - but no question names them
                # (QA-I-05: a PR missing from the migration's snapshot stays parked so forever)
                self.count(f"liveness:{parked['reason']}")
                continue
            explain = []
            with contextlib.suppress(Exception):
                view = workflow.View.load(now=self.t)
                explain = [workflow.decide_for(view, lane, k).get("why") or ""
                           for lane in ("work", "heavy")]
                explain += [s.get("why") for lane in ("work", "heavy")
                            for s in workflow.decide_for(view, lane, k).get("skipped") or []]
            stuck.append(f"{k} at {rec.get('node')} (visit {rec.get('visit')}, parked "
                         f"{(rec.get('parked') or {}).get('reason')}): {explain}")
        return stuck

    def due_at_rest(self, key: str) -> str | None:
        """B7 at a rest node: an edge out of `waiting` holds (E6 a rebase, E7 a take) and yet the
        item does not move - why, or None when nothing is due or the wait is one the loop owns
        (a take waiting for round_capacity: M3's rule, it ends with the holder's task)."""
        view = workflow.View.load(now=self.t)
        due = [name for sig, name in (("pr_conflicts", "a rebase (E6)"), ("tasks_ready",
                                                                           "a take (E7)"))
               if workflow.evaluate(view, sig, key)[0] is True]
        if not due:
            return None
        d = workflow.decide_for(view, "work", key)
        if d.get("accion") is not None:
            return None                     # it moves: the step just had not run yet
        whys = [s.get("why") or "" for s in d.get("skipped") or []]
        if any("round_capacity" in why for why in whys):
            self.count("liveness:take-waits-for-capacity")
            return None
        return f"{' and '.join(due)} due, skipped: {whys}"

    def write_v1_slots(self) -> None:
        """Today's disk (§1.7): one v1 slot file per worktree, a branch, no lease; one may be in a
        v1 live state whose process still runs (it becomes a held v1-legacy lease)."""
        live = self.rng.random() < 0.5
        for n, (key, pr) in enumerate(sorted(self.prs.items()), start=1):
            doc = {"n": n, "state": "free", "issue": pr["issue"], "branch": pr["branch"],
                   "worktree": pr["worktree"], "target_dir": f"targets/slot-{n}",
                   "sha_pushed": self.fork[pr["branch"]], "pid": None, "node": None,
                   "turns": 0, "started_at": None, "heartbeat": None}
            if live and n == 1:
                pid = self.procs.spawn("v1")
                self.procs.table[pid]["ours"] = False     # v1 recorded no start time (§1.7)
                self.v1_pid = pid
                doc.update(state="working", pid=pid, started_at=iso(self.t - 3600))
                self.count("event:v1-live-slot")
            state.write(f"slots/{n}", doc, "fake:v1-disk")
        self.count("event:v1-disk")

    def run(self) -> dict:
        self.graph = workflow.load_graph()
        with self.patched():
            if self.v1_disk:
                self.write_v1_slots()
            for _ in range(self.chaos_ticks):
                self.tick()
            self.settle()
            self.note("--- the events stop ---")
            for _ in range(self.settle_ticks):
                self.tick()
            stuck = self.liveness()
            if stuck:
                self.violation(f"liveness: after {self.settle_ticks} quiet ticks: {stuck}")
        self.count("seeds")
        return self.stats


# --------------------------------------------------------------------------- running seeds

@contextlib.contextmanager
def seed_environment(world: World):
    saved = {k: os.environ.get(k) for k in ENV_KEYS}
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    os.environ.update(world.environment())
    try:
        if Path(state.root()).resolve() != world.orch.resolve():
            raise RuntimeError(f"ORCH_DIR is not the seed's temp dir ({state.root()}): refusing")
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def run_seed(seed: int, parent: Path, *, chaos_ticks: int = CHAOS_TICKS,
             settle_ticks: int = SETTLE_TICKS) -> dict:
    orch = parent / f"seed-{seed}"
    orch.mkdir(parents=True, exist_ok=True)
    world = World(seed, orch, chaos_ticks=chaos_ticks, settle_ticks=settle_ticks)
    started = time.monotonic()
    try:
        with seed_environment(world):
            stats = world.run()
        return {"seed": seed, "ok": True, "stats": stats,
                "seconds": round(time.monotonic() - started, 2)}
    except Exception as exc:  # noqa: BLE001 - every failure of a seed is reported with its log
        return {"seed": seed, "ok": False, "error": f"{type(exc).__name__}: {exc}",
                "trace": traceback.format_exc()[-3000:], "log": world.log[-80:],
                "stats": world.stats, "seconds": round(time.monotonic() - started, 2)}


def worker_main(argv: list[str]) -> int:
    seeds = [int(s) for s in argv[argv.index("--seeds") + 1].split(",") if s]
    parent = Path(argv[argv.index("--tmp") + 1])
    for seed in seeds:
        out = run_seed(seed, parent)
        print(json.dumps(out, sort_keys=True), flush=True)
        if out["ok"]:
            shutil.rmtree(parent / f"seed-{seed}", ignore_errors=True)
    return 0


def sweep(seeds: list[int], parent: Path, workers: int) -> list[dict]:
    chunks = [seeds[i::workers] for i in range(workers) if seeds[i::workers]]
    procs = []
    for chunk in chunks:
        env = dict(os.environ, ORCH_DIR=str(parent / "worker-orch"))
        procs.append(subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--worker", "--seeds",
             ",".join(map(str, chunk)), "--tmp", str(parent)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            start_new_session=True))
    results = []
    for proc, chunk in zip(procs, chunks):
        out, err = proc.communicate(timeout=600)
        got = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        missing = sorted(set(chunk) - {r["seed"] for r in got})
        for seed in missing:
            results.append({"seed": seed, "ok": False, "error": f"the worker died (rc "
                            f"{proc.returncode})", "log": err.splitlines()[-40:], "stats": {}})
        results += got
    return sorted(results, key=lambda r: r["seed"])


def report(failed: list[dict]) -> str:
    lines = []
    for r in failed[:5]:
        lines.append(f"\n=== seed {r['seed']}: {r.get('error')}")
        lines.append(f"replay: FAKE_WORLD_SEED={r['seed']} python3 -m unittest "
                     "tests.test_integration_fake_world.Replay -v")
        lines += [f"  {x}" for x in r.get("log") or []]
        if r.get("trace"):
            lines.append(r["trace"])
    return "\n".join(lines)


# --------------------------------------------------------------------------- the tests

class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fake-world-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        orch = os.environ.get("ORCH_DIR")
        self.assertTrue(orch and Path(orch).resolve() != ROOT.resolve(),
                        "ORCH_DIR must be a temporary directory (bin/test-all.sh sets one)")


class Catalog(Base):
    def test_the_world_runs_on_the_real_catalog(self):
        """v2.2 item 6: --validate and the fake world agree on the graph they run - the
        catalog: 21 nodes, 41 edges, 54 signals (v2.3 adds fork_unmoved, the orchestrator's
        ruling adds fix_in_worktree)."""
        graph = workflow.load_graph()
        self.assertEqual(workflow.validate(graph), [])
        self.assertEqual((len(graph["nodos"]), len(graph["aristas"]), len(graph["senales"])),
                         (21, 41, 54))
        self.assertTrue(all(e.get("id") for e in graph["aristas"]))
        scripts = {n["id"] for n in graph["nodos"] if n.get("kind") == "script" and n.get("script")}
        world_nodes = {"snapshot", "adopt", "triage", "select", "take", "brief", "gate",
                       "gate-e2e", "publish", "publish-update", "reply", "done", "close"}
        # every script node of the fix-round lane has its contract in this world; claim (manual,
        # D3) is the only other script node
        self.assertEqual(scripts - world_nodes, set())

    def test_the_writer_table_is_the_specs(self):
        """I2's table of this world agrees with workflow.json's `escritores`: every field of a
        work record the runner may change here - RUNNER_FIELDS, stall_from (its capacity wake)
        and the measured facts it applies through work.apply_measure - is one the spec lets it
        write, round.fix_tree next to round.fix_head (the ruling: the agent fix's pair, by its
        consume); the human's (work.py record) include the pair and fix_in_worktree."""
        graph = workflow.load_graph()

        def work_fields(writer):
            got = set()
            for item in graph["escritores"][writer]["escribe"]:
                if item.startswith("state/work/<key>.json:"):
                    got |= set(item.split(":", 1)[1].strip("{}").split(","))
            return got
        runner_may = work_fields("runner")
        mine = RUNNER_FIELDS | {"stall_from"} | MEASURED_FIELDS | {"fix_in_worktree"}
        self.assertEqual(sorted(mine - runner_may), [], "the runner writes what the spec omits")
        self.assertLessEqual({"round.fix_head", "round.fix_tree"}, runner_may)
        self.assertLessEqual({"round.fix_head", "round.fix_tree", "fix_in_worktree"},
                             work_fields("humano"))
        self.assertLessEqual(WRITERS["work:record:fix_head"],
                             {"round.fix_head", "round.fix_tree", "fix_in_worktree"})


class Sweep(Base):
    def test_many_seeds_keep_every_invariant_and_come_to_rest(self):
        """§10.2: FAKE_WORLD_SEEDS seeds (default 40) of 110 eventful ticks then 40 quiet ones;
        every invariant after every decision, write and tick; liveness at the end; and the
        histories really reach every node and every event (a world that never publishes proves
        nothing)."""
        n = int(os.environ.get("FAKE_WORLD_SEEDS") or DEFAULT_SEEDS)
        seeds = list(range(1, n + 1))
        workers = max(1, min(len(seeds), (os.cpu_count() or 2) - 1, 10))
        results = sweep(seeds, self.tmp, workers)
        failed = [r for r in results if not r["ok"]]
        self.assertEqual(failed, [], report(failed) if failed else "")
        total: dict[str, int] = {}
        for r in results:
            for k, v in (r.get("stats") or {}).items():
                total[k] = total.get(k, 0) + v
        self.assertEqual(total.get("seeds"), n)
        must = ["run:snapshot", "run:adopt", "run:triage", "run:select", "run:take",
                "run:brief", "run:gate", "run:publish-update", "run:reply", "run:done",
                "run:close", "rounds-closed", "publish:pushed", "replies-posted",
                "consume:advanced", "event:runner-killed", "event:result-mid-tick",
                "event:github-down", "event:pause-freeze", "event:pause-soft", "event:reboot",
                "event:pid-reused", "event:external-push", "event:external-commit",
                "event:park-while-agent-runs", "event:policy-garbled", "event:corrupt-concept",
                "event:snapshot-glitch", "event:merged", "event:canary", "run:gate-e2e",
                "migrated", "event:v1-live-slot", "event:v1-process-ended",
                "event:record-after-a-tick", "consume:escalated", "consume:attempt",
                "consume:backoff", "outcome:refuted", "event:publish-failed-after-push",
                "publish:another-writer", "human:vouch:0", "event:reset-after-fix-start",
                "event:reset-after-fix-other", "human:restore-fix",
                "human:restore-fix:cherry-pick", "event:squash", "event:squash-crash-before-push",
                "fix:in-worktree-by-tree", "rebase:moved-the-fix", "publish:converged"]
        missing = [m for m in must if not total.get(m)]
        self.assertEqual(missing, [], f"the sweep never reached {missing}; totals: "
                                      f"{json.dumps(total, sort_keys=True)}")


class Scenarios(Base):
    """Deterministic histories through the same real loop (events off: gates and agents behave
    unless a scenario forces an outcome). Each pins one defect the sweep found (QA-I-nn) or one
    event of the orchestrator's ruling on signal 54; the one still marked expectedFailure
    (QA-I-12) is open and must become a plain test once fixed (an unexpected success fails the
    suite on purpose). QA-I-01 ... QA-I-07, QA-I-10 and QA-I-11 were fixed during this run."""

    A, B = "pr-340", "pr-343"

    def make(self, n_prs: int = 1, **knobs) -> World:
        orch = self.tmp / "orch"
        orch.mkdir()
        conf = {"v1_disk": False, "slots": 1, "model": "prov/m1", "e2e_gate": "before-publish"}
        conf.update(knobs)
        w = World(0, orch, n_prs=n_prs, chaos_ticks=0, settle_ticks=0, **conf)
        w.comments.clear()                       # no finding from before the first triage
        w.events_on = False
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(seed_environment(w))
        stack.enter_context(w.patched())
        w.graph = workflow.load_graph()
        return w

    @staticmethod
    def step(w: World, *lanes, dt: int = TICK_S) -> None:
        w.t += dt
        w.n_tick += 1
        w.agents_step()
        for lane in lanes or ("observe", "work", "heavy"):
            w.run_tick(lane)

    def drive(self, w: World, until, max_ticks: int = 30) -> None:
        for i in range(max_ticks):
            if until():
                return
            self.step(w, *(("observe", "work", "heavy") if i % 3 == 0 else ("work", "heavy")))
        self.fail(f"not reached in {max_ticks} ticks:\n" + "\n".join(w.log[-40:]))

    @staticmethod
    def rec(key: str) -> dict:
        return state.read(f"work/{key}") or {}

    @staticmethod
    def tasks(**match) -> list[dict]:
        return [t for t in state.read("queue", []) or [] if isinstance(t, dict)
                and all(t.get(k) == v for k, v in match.items())]

    def record_fix(self, w: World, key: str) -> None:
        """The human's manual fix: a commit in the worktree, then work.py record (B2)."""
        wt = w.wt[w.world_key(key)]
        wt["head"] = w.commit(wt["head"], files=("src/lib.rs",), by="human")
        argv = ["record", key, "fix", "--status", "DONE"]
        for tid in (self.rec(key).get("round") or {}).get("tasks") or []:
            argv += ["--task", f"{tid}=fixed"]
        self.assertEqual(w.cli(work.main, argv), 0, w.last_cli)

    def test_a_round_runs_from_take_to_done_through_the_real_loop(self):
        """The fix-round lane of §4.4, in order, through the real engine and runner: E7 take, E8
        brief, E10 fix (an agent), E14 gate, E22 gate-e2e (heavy lane), E27 publish-update (a
        push that names round.from_fork), E31 reply, E33 done, E34 waiting."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        rec = self.rec(self.A)
        self.assertEqual((rec.get("node"), rec.get("visit")), ("waiting", 0))
        w.new_finding(self.A)
        self.drive(w, lambda: (self.rec(self.A).get("round") or {}).get("closed_at") is not None
                   and self.rec(self.A).get("node") == "waiting")
        rec = self.rec(self.A)
        edges = [h.get("edge") for h in map(json.loads, (w.orch / "history.jsonl").read_text()
                                            .splitlines()) if h.get("action") == "runner:advance"
                 and h.get("item") == self.A]
        for e in ("E7", "E8", "E10", "E14", "E22", "E27", "E31", "E33", "E34"):
            self.assertTrue(any(str(x).startswith(e + " ") for x in edges), f"{e} not in {edges}")
        self.assertEqual([p["expect"] for p in w.pushes], [rec["round"]["from_fork"]])
        self.assertEqual(rec["published"]["sha"], w.fork[w.prs[self.A]["branch"]])
        self.assertEqual([t["status"] for t in self.tasks(kind="coderabbit")], ["done"])

    def test_an_answered_ask_closes_its_manual_task(self):
        """E4 (the issue body changed after publication) parks the item on an `ask` manual task;
        work.py answer records the answer, closes the task (QA-I-01 = review 2b RN-6, fixed in
        bin/work.py during this run: an ask has no result for the runner to consume, so the task
        used to stay `new` forever), and the item goes ask -> waiting (B1, E37)."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        w.issue_body[w.prs[self.A]["issue"]] = w.hexid("body")
        self.step(w, "observe", "work", dt=900)
        asks = self.tasks(kind="manual", node="ask", subject=self.A)
        self.assertEqual([t["status"] for t in asks], ["new"])
        self.assertEqual((self.rec(self.A).get("parked") or {}).get("wake_on"), "answer")
        self.assertEqual(w.cli(work.main, ["answer", self.A, "--text", "it still answers it"]), 0)
        self.step(w, "work")
        rec = self.rec(self.A)
        self.assertEqual((rec.get("node"), rec.get("parked")), ("waiting", None))
        self.assertIn(self.tasks(id=asks[0]["id"])[0]["status"], ("done", "dismissed"))

    def test_a_round_whose_fix_is_already_published_is_closed(self):
        """QA-I-02 (= review 2a M-1, fixed during this run by rules.published_for_round and the
        tree check of rules.result_refusal): round 2's agent says `task X: fixed` with an empty
        commit (round 1's tree, already published: `git commit --allow-empty`). Before the fix,
        verdicts per tree (D-d) let gate, gate-e2e and publish-update `advance` without running,
        on round 1's verdicts and publication; reply posted "Fixed in <round 1's sha>" and
        task.py done refused forever ("nothing was published since round 2 was taken"). Now the
        empty fix is no progress, the next fix commits, and round 2 is published, replied with
        its own sha and closed."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        w.new_finding(self.A)
        self.drive(w, lambda: (self.rec(self.A).get("round") or {}).get("closed_at") is not None
                   and self.rec(self.A).get("node") == "waiting")
        w.new_finding(self.A)
        w.force["agent"] = "empty_commit"
        self.drive(w, lambda: (self.rec(self.A).get("round") or {}).get("n") == 2
                   and ((self.rec(self.A).get("round") or {}).get("closed_at") is not None
                        or bool(self.rec(self.A).get("parked"))), max_ticks=30)
        rec = self.rec(self.A)
        rnd = rec["round"]
        for tid, reply in (rnd.get("replies") or {}).items():   # no reply cites an older sha
            marker = next((c["marker"] for c in w.comments if c.get("id") ==
                           reply.get("comment_id")), "")
            cited = marker.split("sha=")[-1]
            self.assertTrue(cited == "none" or (rec["published"]["sha"] == cited
                                                and rec["published"]["at"] >= rnd["taken_at"]),
                            f"the reply to {tid} cites {cited[:7]}, published "
                            f"{rec['published']['at']} - before round 2 was taken "
                            f"{rnd['taken_at']}")
        self.assertIsNotNone(rnd.get("closed_at"), f"round 2 never closed: "
                                                   f"{rec.get('last_error')}")

    def test_a_rebase_never_vouches_for_a_fork_head_the_worktree_lacks(self):
        """QA-I-03 (= review 2a C-1, fixed during this run): another writer pushes to our PR's
        branch and GitHub reports a conflict, so E6 waiting -> rebase holds. The human does what
        the manual task says - rebase the worktree's branch onto the base, no push - and records
        it. The advance waiting->rebase used to set W:fork_expect = W:fork_head = the OTHER
        writer's commit, which the rebased branch does not contain, and publish-update then named
        it in --force-with-lease and overwrote it. The loop vouches only for heads it pushed: the
        publication now stops with "another writer"."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        pr = w.prs[self.A]
        theirs = w.commit(w.fork[pr["branch"]], files=("src/theirs.rs",), by="external")
        w.fork[pr["branch"]] = theirs
        pr["mergeable"] = False
        self.step(w, "observe", "work", dt=900)
        self.assertEqual(self.rec(self.A).get("fork_head"), theirs)
        if self.tasks(kind="manual", node="rebase", subject=self.A, status="new"):
            # the human does what the task says: rebase the worktree's branch, do not push
            w.upstream.append(w.commit(w.upstream[-1], files=("src/up.rs",), by="base"))
            wt = w.wt[self.A]
            wt["head"] = w.commit(w.upstream[-1], by="human", like=wt["head"])
            pr["base"] = len(w.upstream) - 1
            self.assertEqual(w.cli(work.main, ["record", self.A, "rebase", "--status", "DONE"]),
                             0, w.last_cli)
            self.step(w, "work")
        self.assertNotEqual(self.rec(self.A).get("fork_expect"), theirs,
                            "the loop vouches for a commit its worktree does not contain: "
                            "publish-update will name it in --force-with-lease")

    def test_a_fork_head_adopt_vouched_for_at_creation_is_never_overwritten_by_a_rebase(self):
        """QA-I-06 (C-1's residue, fixed during this run: adopt vouches only for a fork head the
        worktree's measured head IS, work.vouchable - this world's adopt follows that rule, and
        Migration::test_adopt_vouches_only_for_a_fork_head_the_worktree_is_at pins the real one).
        Someone pushes X to our PR's branch before the loop first adopts the PR, so the worktree
        lacks X. Before the fix, adopt set fork_expect = X at creation; E6 waiting -> rebase went
        on (fork_unmoved held), the human rebased the worktree as the task says, and
        publish-update named X in --force-with-lease and overwrote it. Now nothing vouches for
        X, and X survives."""
        w = self.make()
        pr = w.prs[self.A]
        theirs = w.commit(w.fork[pr["branch"]], files=("src/theirs.rs",), by="external")
        w.fork[pr["branch"]] = theirs                   # before the first adopt
        pr["mergeable"] = False
        self.step(w, "observe", "work", dt=900)
        self.assertEqual(self.rec(self.A).get("fork_head"), theirs)
        self.assertNotEqual(self.rec(self.A).get("head"), theirs)
        if self.tasks(kind="manual", node="rebase", subject=self.A, status="new"):
            w.upstream.append(w.commit(w.upstream[-1], files=("src/up.rs",), by="base"))
            wt = w.wt[self.A]
            wt["head"] = w.commit(w.upstream[-1], by="human", like=wt["head"])
            pr["base"] = len(w.upstream) - 1
            self.assertEqual(w.cli(work.main, ["record", self.A, "rebase", "--status", "DONE"]),
                             0, w.last_cli)
            pr["mergeable"] = True
            w.vouched_external.clear()                  # here the overwrite is the failure
            for i in range(8):
                self.step(w, *(("observe", "work", "heavy") if i % 3 == 0 else
                               ("work", "heavy")))
        self.assertTrue(w.contains(w.fork[pr["branch"]], theirs),
                        f"the fork no longer holds {theirs[:7]}: {w.pushes}")

    def test_an_item_with_no_head_to_vouch_for_never_rests_silently(self):
        """QA-I-07 (the engine's follow-up of QA-I-06, fixed during this run: rebase also needs
        fork_expect_known, a HUMAN_ONLY precondition): adopt vouches for nothing when the fork's
        head is not the worktree's, so the item starts with fork_expect null and fork_unmoved
        is None (unknown) - which never escalates at a rest node. At `waiting`, with a rebase
        due (E6, a conflict), the item used to be skipped "precondition fork_unmoved=None" for
        ever, with no park and no question (B7). Now, once STALL_AFTER_S has passed, a question
        names it (sync the worktree, work.py vouch, resume)."""
        w = self.make()
        pr = w.prs[self.A]
        theirs = w.commit(w.fork[pr["branch"]], files=("src/theirs.rs",), by="external")
        w.fork[pr["branch"]] = theirs           # pushed from elsewhere, before the first adopt
        pr["mergeable"] = False                 # and GitHub reports a conflict: a rebase is due
        self.step(w, "observe", "work", dt=900)
        rec = self.rec(self.A)
        self.assertEqual((rec["node"], rec["fork_expect"], rec["fork_head"]),
                         ("waiting", None, theirs))
        w.t += 1800 + 600                       # STALL_AFTER_S and then some
        for i in range(4):
            self.step(w, *(("observe", "work", "heavy") if i % 3 == 0 else ("work", "heavy")))
        named = [t for t in self.tasks(subject=self.A) if t.get("status") in OPEN]
        self.assertTrue(named or (self.rec(self.A).get("parked") or {}).get("task"),
                        f"{self.A} rests at waiting with a rebase due and nothing names it")

    def reset_after_an_accepted_fix(self, target: str) -> tuple:
        """A round whose agent fix was accepted (round.fix_head), gated green and e2e green, and
        then - before publish-update - a human resets the worktree (the ruling's event)."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        w.new_finding(self.A)
        self.drive(w, lambda: self.rec(self.A).get("node") == "gate-e2e")
        rec = self.rec(self.A)
        fix = rec["round"]["fix_head"]
        self.assertEqual((rec["round"]["outcomes"][rec["round"]["tasks"][0]]["outcome"],
                          rec.get("fix_in_worktree")), ("fixed", True))
        self.assertEqual(w.pushes, [], "nothing published yet in this round")
        self.assertTrue(w.reset_after_fix(self.A, target=target))
        return w, fix

    def assert_escalates_once_and_never_publishes(self, w: World, fix: str,
                                                  remedy: str = "reset") -> None:
        w.t += 1800 + 600                       # STALL_AFTER_S and then some
        for i in range(8):
            self.step(w, *(("observe", "work", "heavy") if i % 3 == 0 else ("work", "heavy")))
        self.assertEqual(w.pushes, [], "a publication without the accepted fix (I8)")
        questions = [t for t in self.tasks(subject=self.A, kind="question")
                     if "fix_in_worktree" in str(t.get("reason"))]
        self.assertEqual([t["status"] for t in questions], ["new"], "it escalates once")
        self.assertEqual((self.rec(self.A).get("parked") or {}).get("task"), questions[0]["id"])
        # the human restores the fix (the signal's own advice: reset to it, or cherry-pick it -
        # a new commit with the fix's tree, which the ruling's tree rule accepts) and resumes
        wt = w.wt[self.A]
        if remedy == "cherry-pick":
            self.assertEqual(w.commits[fix]["parent"], wt["head"], "back at the fix's parent")
            wt["head"] = w.commit(wt["head"], by="human", tree=w.tree(fix), like=fix)
            self.assertFalse(w.contains(wt["head"], fix))
        else:
            wt["head"] = fix
        self.assertEqual(w.cli(work.main, ["resume", self.A]), 0, w.last_cli)
        self.drive(w, lambda: (self.rec(self.A).get("round") or {}).get("closed_at") is not None,
                   max_ticks=20)
        self.assertEqual(len(w.pushes), 1)
        self.assertTrue(w.contains(fix, w.commits[w.pushes[0]["sha"]]["parent"]))
        self.assertEqual(w.tree(w.pushes[0]["sha"]), w.tree(fix), "the published tree has the fix")

    def test_a_reset_to_the_rounds_start_after_an_accepted_fix_escalates_once(self):
        """The ruling (signal 54, fix_in_worktree): a human resets the worktree to the round's
        starting head after its fix was accepted. Re-gated green on that tree, the item reaches
        publish-update - which is never decided (no publication without the fix, I8): it
        escalates once, naming fix_in_worktree; restored and resumed, the round publishes."""
        self.assert_escalates_once_and_never_publishes(*self.reset_after_an_accepted_fix("start"))

    def test_a_reset_to_another_tree_after_an_accepted_fix_escalates_once(self):
        """The same with a reset to another commit off the round's start, whose tree is neither
        the start's nor the fix's."""
        self.assert_escalates_once_and_never_publishes(*self.reset_after_an_accepted_fix("other"))

    def test_a_reset_fix_restored_by_a_cherry_pick_is_published(self):
        """The same reset to the round's start, restored with the hint's other remedy: `git
        cherry-pick <fix_head>` makes a new commit - not fix_head, nor one with it in its
        history - holding the fix's tree. The ruling's tree rule accepts it: after the one
        question, the round publishes the fix's tree."""
        self.assert_escalates_once_and_never_publishes(*self.reset_after_an_accepted_fix("start"),
                                                       remedy="cherry-pick")

    def round_at_gate_e2e(self) -> tuple:
        """A round whose agent fix was accepted - round.fix_head and round.fix_tree, its tree -
        and gated green: the item at gate-e2e, nothing published yet."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        w.new_finding(self.A)
        self.drive(w, lambda: self.rec(self.A).get("node") == "gate-e2e")
        rnd = self.rec(self.A)["round"]
        fix = rnd["fix_head"]
        self.assertEqual(rnd.get("fix_tree"), w.tree(fix), "accepting the fix wrote its tree")
        self.assertEqual(w.pushes, [], "nothing published yet in this round")
        return w, fix

    def drive_to_the_rounds_end(self, w: World) -> None:
        self.drive(w, lambda: (self.rec(self.A).get("round") or {}).get("closed_at") is not None,
                   max_ticks=20)

    def test_a_squash_after_an_accepted_fix_never_escalates(self):
        """The ruling (signal 54): after its fix was accepted, a human squashes the round onto the
        merge-base - HEAD no longer has round.fix_head in its history, but it has the fix's tree.
        fix_in_worktree measures True (the tree), publish-update is decided with no question,
        and the squash is what is published: one push, the fix's tree."""
        w, fix = self.round_at_gate_e2e()
        self.assertTrue(w.squash(self.A))
        squashed = w.wt[self.A]["head"]
        self.assertFalse(w.contains(squashed, fix))
        self.drive_to_the_rounds_end(w)
        self.assertEqual(self.tasks(subject=self.A, kind="question"), [], "nothing escalates")
        self.assertGreater(w.stats.get("fix:in-worktree-by-tree", 0), 0,
                           "work.measure found the fix by its tree")
        self.assertEqual([p["sha"] for p in w.pushes], [squashed], "the squash is published")
        self.assertEqual(w.tree(squashed), w.tree(fix))

    def test_a_publication_that_squashed_and_crashed_before_its_push_never_escalates(self):
        """The ruling's crash: publish-update squashed the round (S11) and the machine died
        before its push (S12) - nothing pushed, nothing recorded, HEAD the squash, the runner's
        marker left behind. The next tick clears the marker (no attempt, B1) and decides
        publish-update again: fix_in_worktree holds by the tree, so it pushes the squash the
        dead run made (no second squash) and nothing escalates."""
        w, fix = self.round_at_gate_e2e()
        w.force["publish"] = "crash-before-push"
        self.drive(w, lambda: self.A in w.squash_crashed, max_ticks=10)
        squashed = w.squash_crashed[self.A]
        self.assertEqual((w.pushes, w.wt[self.A]["head"]), ([], squashed), "squashed, not pushed")
        self.assertFalse(w.contains(squashed, fix))
        self.drive_to_the_rounds_end(w)
        self.assertEqual(self.tasks(subject=self.A, kind="question"), [], "nothing escalates")
        self.assertEqual([p["sha"] for p in w.pushes], [squashed],
                         "the dead run's squash is pushed, once")
        self.assertEqual(w.tree(squashed), w.tree(fix))
        self.assertGreater(w.stats.get("fix:in-worktree-by-tree", 0), 0)

    def test_an_accepted_rebase_inside_a_round_moves_its_accepted_fix(self):
        """The ruling: an accepted rebase inside a round moves round.fix_head and round.fix_tree
        to the rebased head (work.py record; rebase is manual in v2). The round's fix was
        accepted while the base moved and GitHub reports a conflict: E21 gate -> rebase. The
        human rebases - a new commit on the base tip, with neither the fix's sha in its history
        nor its tree - and records it; the gate runs again and publish-update publishes the
        rebased tree, with no question naming fix_in_worktree."""
        w, fix = self.rebase_task_inside_the_round()
        rebased = self.human_rebases(w)
        self.assertFalse(w.contains(rebased, fix) or w.tree(rebased) == w.tree(fix))
        rnd = self.rec(self.A)["round"]
        self.assertEqual((rnd.get("fix_head"), rnd.get("fix_tree")), (rebased, w.tree(rebased)),
                         "the accepted rebase moved the round's fix")
        self.assertEqual(w.stats.get("rebase:moved-the-fix"), 1)
        self.drive_to_the_rounds_end(w)
        self.assertEqual([t["id"] for t in self.tasks(subject=self.A, kind="question")
                          if "fix_in_worktree" in str(t.get("reason"))], [])
        self.assertEqual(len(w.pushes), 1)
        self.assertEqual(w.tree(w.pushes[0]["sha"]), w.tree(rebased), "the rebased tree")

    def rebase_task_inside_the_round(self) -> tuple:
        """A round whose agent fix was accepted while the base moved on and GitHub reports a
        conflict: E21 gate -> rebase, a manual task made while the worktree holds the fix."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        w.new_finding(self.A)
        self.drive(w, lambda: bool(self.rec(self.A).get("round")))
        self.assertIsNone(self.rec(self.A)["round"].get("fix_head"))
        pr = w.prs[self.A]           # while the round works on its fix: the base moves on and
        w.upstream.append(w.commit(w.upstream[-1], files=("src/up.rs",), by="base"))
        pr["mergeable"] = False      # GitHub reports a conflict
        self.step(w, "observe", dt=900)                    # and a snapshot sees it
        self.drive(w, lambda: bool(self.tasks(kind="manual", node="rebase", subject=self.A,
                                              status="new")), max_ticks=12)
        rnd = self.rec(self.A)["round"]
        self.assertIsNone(rnd.get("closed_at"), "the rebase is inside the round")
        fix = rnd["fix_head"]
        self.assertEqual(w.wt[self.A]["head"], fix, "the rebase task is made on the accepted fix")
        return w, fix

    def human_rebases(self, w: World) -> str:
        """The manual task: rebase the worktree's branch onto the base tip (a new commit on it,
        with the changes of the head it rebased), no push; then work.py record."""
        wt, pr = w.wt[self.A], w.prs[self.A]
        wt["head"] = w.commit(w.upstream[-1], by="human", like=wt["head"])
        pr["base"] = len(w.upstream) - 1
        self.assertEqual(w.cli(work.main, ["record", self.A, "rebase", "--status", "DONE"]), 0,
                         w.last_cli)
        pr["mergeable"] = True
        return wt["head"]

    def test_a_rebase_recorded_after_a_measure_still_moves_the_accepted_fix(self):
        """QA-I-12 (rule (a) of QA-I-11's fix): the usual order - the human rebases the round's
        fix onto the base tip as the task says, keeping every change of it, and a tick measures
        the worktree BEFORE the human records it (every work/heavy tick measures each item that
        is not busy, and one parked on a manual task is not). That measure reads
        W:fix_in_worktree = false: the rebased head neither descends from round.fix_head nor has
        its tree. work.py record then never asks fix_changes_in - rule (a), "the last measured
        fix_in_worktree is not false", already fails - and leaves the fix on the pre-rebase
        head. The rebased tree is gated and e2e'd, then publish-update stalls and escalates
        "the accepted fix ... is no longer in the worktree: restore it (git cherry-pick / reset
        to it)" about a fix the worktree holds; a reset undoes the rebase (and the next one
        meets the same race), a cherry-pick is empty. Expected: the accepted rebase moves the
        pair - the round's changes are in the rebased head, which (b) alone decides (or (a)
        ignores a false measured on the very head being recorded) - no question names
        fix_in_worktree, and the round publishes the rebased tree."""
        w, fix = self.rebase_task_inside_the_round()
        wt, pr = w.wt[self.A], w.prs[self.A]
        wt["head"] = w.commit(w.upstream[-1], by="human", like=wt["head"])
        pr["base"] = len(w.upstream) - 1
        rebased = wt["head"]
        self.step(w, "observe", "work", "heavy")           # a tick before the record
        self.assertIs(self.rec(self.A).get("fix_in_worktree"), False, "measured before")
        self.assertEqual(w.cli(work.main, ["record", self.A, "rebase", "--status", "DONE"]), 0,
                         w.last_cli)
        pr["mergeable"] = True
        rnd = self.rec(self.A)["round"]
        self.assertEqual((rnd.get("fix_head"), rnd.get("fix_tree")), (rebased, w.tree(rebased)),
                         "the accepted rebase moved the round's fix")
        self.drive_to_the_rounds_end(w)
        self.assertEqual([t["id"] for t in self.tasks(subject=self.A, kind="question")
                          if "fix_in_worktree" in str(t.get("reason"))], [])
        self.assertEqual(len(w.pushes), 1)
        self.assertEqual(w.tree(w.pushes[0]["sha"]), w.tree(rebased), "the rebased tree")

    def test_a_rebase_of_a_head_that_dropped_the_fix_never_moves_the_accepted_fix(self):
        """QA-I-11 (fixed: work.py record moves the fix on an accepted rebase only if the last
        measured W:fix_in_worktree is not false and work.fix_changes_in finds the round's
        changes - diff from_head..fix_head - in the REBASED head): the rebase task is made on
        the accepted fix; then the worktree is reset to the round's start (the fix dropped
        BEFORE the rebase) and the human rebases that head and records it. The record used to
        take the rebase's start from the manual task's sha and moved the fix onto the rebased
        head, which lacks its changes - from there fix_in_worktree held by ancestry and
        publish-update would have published without the fix (I8). Now the fix stays, the item
        escalates once naming fix_in_worktree, and nothing is published."""
        w, fix = self.rebase_task_inside_the_round()
        self.assertTrue(w.reset_after_fix(self.A, target="start"))   # the fix is dropped
        self.human_rebases(w)
        self.assertEqual(self.rec(self.A)["round"].get("fix_head"), fix,
                         "a rebase of a head without the fix leaves the fix where it was")
        w.t += 1800 + 600                                  # STALL_AFTER_S and then some
        for i in range(8):
            self.step(w, *(("observe", "work", "heavy") if i % 3 == 0 else ("work", "heavy")))
        self.assertEqual(w.pushes, [], "a publication without the accepted fix (I8)")
        self.assertEqual([t["status"] for t in self.tasks(subject=self.A, kind="question")
                          if "fix_in_worktree" in str(t.get("reason"))], ["new"])

    def test_a_rebase_due_after_the_fix_was_dropped_is_never_started(self):
        """The ruling (driver seed 20): fix_in_worktree is a precondition of rebase too. The
        worktree is reset to the round's start after the accepted fix, re-gated green, and THEN
        a rebase is due (E21: the base moved, GitHub reports a conflict). No rebase task is made
        on the head without the fix - nothing could move round.fix_head onto it: the item
        escalates once naming fix_in_worktree, and nothing is published without the fix (I8)."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        w.new_finding(self.A)
        self.drive(w, lambda: self.rec(self.A).get("node") == "gate-e2e")
        fix = self.rec(self.A)["round"]["fix_head"]
        self.assertTrue(w.reset_after_fix(self.A, target="start"))   # the fix is dropped
        pr = w.prs[self.A]
        w.upstream.append(w.commit(w.upstream[-1], files=("src/up.rs",), by="base"))
        pr["mergeable"] = False
        self.step(w, "observe", dt=900)
        w.t += 1800 + 600                                  # STALL_AFTER_S and then some
        for i in range(8):
            self.step(w, *(("observe", "work", "heavy") if i % 3 == 0 else ("work", "heavy")))
        self.assertEqual(self.tasks(kind="manual", node="rebase", subject=self.A), [],
                         "a rebase task on a head without the fix")
        self.assertEqual(self.rec(self.A)["round"].get("fix_head"), fix)
        self.assertEqual(w.pushes, [], "a publication without the accepted fix (I8)")
        self.assertEqual([(t["node"], t["status"]) for t in self.tasks(subject=self.A,
                                                                      kind="question")
                          if "fix_in_worktree" in str(t.get("reason"))], [("rebase", "new")])

    def test_a_retry_after_a_publication_that_failed_after_its_push_converges(self):
        """QA-I-10 (fixed by the ruling: fix_in_worktree is "fix_head is an ancestor of HEAD, or
        HEAD's tree is round.fix_tree"): publish-update squashes the round onto the merge-base
        (S11) and pushes; a later step fails (the partial record: fork_expect = the pushed sha,
        no `published`) and it escalates (si_falla escalate). The human resumes. HEAD is now that
        squash, a commit on the merge-base, so `merge-base --is-ancestor <round.fix_head> HEAD`
        is False - with ancestry alone fix_in_worktree blocked the retry and it escalated again,
        asking for a reset to the pre-squash head (and a second squash and push). The squash
        keeps the fix's tree: the retry converges (S10: the fork already holds the loop's own
        push), no second push."""
        w = self.make()
        self.step(w, "observe", "work", dt=900)
        w.new_finding(self.A)
        w.force["publish"] = "fail-after-push"
        self.drive(w, lambda: bool(self.rec(self.A).get("parked")), max_ticks=20)
        self.assertEqual(len(w.pushes), 1, "the push landed")
        self.assertEqual(w.cli(work.main, ["resume", self.A]), 0, w.last_cli)
        w.t += 1800 + 600
        self.drive(w, lambda: bool(self.rec(self.A).get("published"))
                   or bool(self.rec(self.A).get("parked")), max_ticks=10)
        rec = self.rec(self.A)
        self.assertTrue(rec.get("published"), f"the retry escalated instead: "
                                              f"{(rec.get('parked') or {}).get('detail')}")
        self.assertEqual(len(w.pushes), 1, "no second push")

    def test_a_rounds_later_fix_visit_never_waits_for_capacity_in_silence(self):
        """QA-I-04 (= review 2a M-4, fixed during this run: a capacity wait escalates after
        STALL_AFTER_S, naming the holder). M3 makes `take` wait for round_capacity "so a round
        never waits for capacity with its tasks taken" - but only take checks it. B's round is
        open and parked on an ask (not an agent task: it holds no manual slot); A takes the one
        manual slot (MANUAL_SLOTS=1); B's answer brings it back ask -> brief -> fix, skipped "no
        manual slot" with its tasks taken. That wait used to be silent forever (an edge holds,
        and manual_free is no HUMAN_ONLY precondition); now it ends in a question naming B (B7)."""
        w = self.make(n_prs=2, model=None)
        self.step(w, "observe", "work", dt=900)
        w.new_finding(self.B)
        self.step(w, "observe", "work", dt=900)
        self.assertTrue(self.tasks(kind="manual", node="fix", subject=self.B, status="new"))
        self.record_fix(w, self.B)
        w.issue_body[w.prs[self.B]["issue"]] = w.hexid("body")
        self.step(w, "observe", "work", dt=900)
        self.assertEqual((self.rec(self.B).get("parked") or {}).get("wake_on"), "answer")
        w.new_finding(self.A)
        self.step(w, "observe", "work", dt=900)            # A takes the manual slot, if it may
        self.assertEqual(w.cli(work.main, ["answer", self.B, "--text", "go on"]), 0, w.last_cli)
        self.step(w, "work")
        w.t += 1800 + 600                                  # STALL_AFTER_S and then some
        self.step(w, "work")
        self.step(w, "work")
        rec = self.rec(self.B)
        named = [t for t in self.tasks(subject=self.B) if t.get("status") in OPEN]
        self.assertTrue(named or (rec.get("parked") or {}).get("task"),
                        f"{self.B} waits at {rec.get('node')} with its round's tasks taken, and "
                        "nothing names it")


class Migration(Base):
    """The v1 migration through the REAL bin/adopt.py (reconcile: work.migrate_v1, then the work
    items) - the one place a single snapshot read decides an item's lane for good."""

    def setUp(self) -> None:
        super().setUp()
        import adopt  # noqa: PLC0415 - only these tests need it
        self.adopt = adopt
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self._env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ.update(ORCH_DIR=str(self.orch), FORK_REPO="me/woodwork",
                          UPSTREAM_REPO="up/woodwork", SLOTS="1",
                          GH_BIN=str(self.orch / "no-gh-here"))
        self.addCleanup(self._restore)
        self.assertEqual(Path(state.root()).resolve(), self.orch.resolve())

    def _restore(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    BRANCH, WT, HEAD, TREE, BASE = ("fix/301-thing-343", "/fake/wt/fix-301-thing-343",
                                    "a" * 40, "b" * 40, "c" * 40)

    def snapshot(self, with_pr: bool, at: str) -> dict:
        prs = [{"number": 343, "title": "Fix 301", "author": "me", "head": self.BRANCH,
                "head_repo": "me/woodwork", "base": "develop", "draft": False, "sha": self.HEAD,
                "pushed_at": at, "created_at": at, "updated_at": at, "mergeable": True,
                "files": ["src/lib.rs"], "closing_issues": [301], "body": "Closes #301",
                "body_sha256": "d" * 64}] if with_pr else []
        return {"schema": 1, "fetched_at": at, "counts": {}, "prs": prs,
                "issues": [{"number": 301, "title": "issue 301", "labels": [], "comments": 0,
                            "created_at": at, "updated_at": at, "body": "x",
                            "body_sha256": "e" * 64}],
                "issue_comments": {}, "pr_comments": {}, "pr_reviews": {}, "checks": {}}

    def facts(self) -> dict:
        return {"repo": "/fake/repo", "errors": [], "read_at": "2026-12-03T00:00:00Z",
                "base": {"ref": "origin/develop", "sha": self.BASE, "fetched": True,
                         "fetched_at": "2026-12-03T00:00:00Z"},
                "branches": {self.BRANCH: {"head": self.HEAD, "worktree": self.WT, "ahead": 1,
                                           "behind": 0, "files": ["src/lib.rs"], "local": True,
                                           "pushed": self.HEAD, "merge_base": self.BASE,
                                           "contains_base": True, "stale": False,
                                           "fetched": True}},
                "worktrees": [{"path": self.WT, "branch": self.BRANCH, "head": self.HEAD,
                               "tree": self.TREE, "dirty": False, "dirty_files": 0}],
                "fork": {"branches": {self.BRANCH: self.HEAD}}}

    def adopt_once(self, with_pr: bool, at: str) -> None:
        snap = self.snapshot(with_pr, at)
        state.write("snapshot", snap, "test:snapshot")
        deps = {k: {} for k in self.adopt.DEP_KEYS}
        with state.transaction("adopt") as tx:
            self.adopt.reconcile(tx, snap, self.facts(), deps)

    def test_a_v1_slot_of_an_open_pr_becomes_a_waiting_pr_item(self):
        """§1.7's table: a v1 slot whose branch heads an open PR of ours becomes `pr-<n>` at
        waiting, with the fork head adopt read as fork_expect (B3)."""
        state.write("slots/1", {"n": 1, "state": "free", "issue": 301, "branch": self.BRANCH,
                                "worktree": self.WT, "sha_pushed": self.HEAD, "pid": None},
                    "test:v1-slot")
        self.adopt_once(True, "2026-12-03T00:00:00Z")
        rec = state.read("work/pr-343")
        self.assertEqual((rec["node"], rec["pr"], rec["parked"], rec["fork_expect"]),
                         ("waiting", 343, None, self.HEAD))
        self.assertEqual(state.read("slots/1"), {"schema": 2, "n": 1, "state": "free",
                                                  "last": None})

    def test_a_pr_the_migrations_snapshot_missed_still_reaches_its_lane_or_a_question(self):
        """QA-I-05 (fixed during this run by observers): the same v1 slot, migrated while the
        snapshot misses PR #343 (the stale-snapshot case E1 and close.py are built for):
        migrate_v1 sees no PR for the branch and makes it `issue-301`, `claimed`, parked
        `adopted-branch`. When the next snapshot shows the PR, adopt used to record `pr: 343`
        and nothing else - an open PR of ours parked for a human for good, its findings never
        in a round, and no question naming it (B7). Now the item reaches its lane (waiting)."""
        state.write("slots/1", {"n": 1, "state": "free", "issue": 301, "branch": self.BRANCH,
                                "worktree": self.WT, "sha_pushed": self.HEAD, "pid": None},
                    "test:v1-slot")
        self.adopt_once(False, "2026-12-03T00:00:00Z")
        self.assertEqual(state.read("work/issue-301")["node"], "claimed")
        self.adopt_once(True, "2026-12-03T01:00:00Z")
        rec = state.read("work/issue-301")
        self.assertEqual(rec["pr"], 343)
        asked = [t for t in state.read("queue", []) or [] if t.get("subject") == "issue-301"
                 and t.get("status") in OPEN]
        self.assertTrue(rec["node"] == "waiting" and rec.get("parked") is None or asked,
                        f"issue-301 holds open PR #343 and stays {rec['node']}, parked "
                        f"{(rec.get('parked') or {}).get('reason')}, with no question")


    def test_adopt_vouches_only_for_a_fork_head_the_worktree_is_at(self):
        """QA-I-06, the real adopt: an item created while the fork's head X is not the worktree's
        head (someone pushed X from elsewhere) records fork_head = X and vouches for nothing
        (fork_expect null: a publication waits for a human's `work.py vouch`); the same read
        once the worktree is at the fork head vouches for it (B3, C-1, M-2)."""
        theirs = "f" * 40
        facts = self.facts()
        facts["fork"]["branches"][self.BRANCH] = theirs          # pushed from elsewhere
        snap = self.snapshot(True, "2026-12-03T00:00:00Z")
        snap["prs"][0]["sha"] = theirs
        state.write("snapshot", snap, "test:snapshot")
        deps = {k: {} for k in self.adopt.DEP_KEYS}
        with state.transaction("adopt") as tx:
            self.adopt.reconcile(tx, snap, facts, deps)
        rec = state.read("work/pr-343")
        self.assertEqual((rec["fork_head"], rec["head"]), (theirs, self.HEAD))
        self.assertIsNone(rec["fork_expect"], "adopt vouched for a head the worktree lacks")
        facts["worktrees"][0]["head"] = facts["branches"][self.BRANCH]["head"] = theirs
        with state.transaction("adopt") as tx:                    # the human synced the worktree
            self.adopt.reconcile(tx, snap, facts, deps)
        self.assertEqual(state.read("work/pr-343")["fork_expect"], theirs)


class Replay(Base):
    def test_one_seed_in_process(self):
        """FAKE_WORLD_SEED=<n>: that seed in this process (pdb-able), its log on failure."""
        seed = int(os.environ.get("FAKE_WORLD_SEED") or 1)
        out = run_seed(seed, self.tmp)
        if not out["ok"]:
            self.fail(report([out]))
        self.assertTrue(out["stats"].get("run:snapshot"))


if __name__ == "__main__":
    if "--worker" in sys.argv:
        sys.exit(worker_main(sys.argv[1:]))
    unittest.main()
