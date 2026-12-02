#!/usr/bin/env python3
"""Tests for bin/runner.py - the level-triggered tick of every lane (docs/loop-v2.md §6, §7.4).

The suite never depends on the engine's progress: every tick gets an injected `decider` (§6.14),
and the rest of the engine's C4 surface the runner reads (View.load, hecho, decide_for,
load_graph) comes from FakeEngine below, passed as `engine=`. FakeEngine's graph mirrors the
§4.3 catalog (only the fields the runner reads); its `hecho` and `decide_for` are given per test.

Isolation: ORCH_DIR is a TemporaryDirectory (asserted in setUp); the real state/, crontab and
product checkout are never touched; GH_BIN points at a path that does not exist (the runner itself
calls no gh). Git is a synthetic repo under the temp dir. The only processes signalled are ones this
test spawned (sleep / python3 -c, each in its own session) and they are killed on cleanup.
Identities that must lie (reboot, a reused pid) are monkeypatched lease.proc_start / lease.boot_id.
The clock is a FakeClock passed as `clock=` / `now=`; jitter is a seeded random.Random.
"""
from __future__ import annotations

import calendar
import contextlib
import copy
import fcntl
import hashlib
import io
import json
import os
import random
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
RUNNER_PY = BIN / "runner.py"
WORK_PY = BIN / "work.py"
sys.path.insert(0, str(BIN))
import lease  # noqa: E402
import rules  # noqa: E402
import state as st  # noqa: E402
import work  # noqa: E402
import runner  # noqa: E402  the module under test

NOW = float(calendar.timegm((2026, 12, 1, 12, 0, 0)))
H0 = "c1418e0" + "0" * 33          # the round's starting head
H1 = "9d2f1aa" + "1" * 33          # a commit the fix made
T0 = "4be1" + "0" * 36
T1 = "5cf2" + "1" * 36
ENV_KEYS = tuple(k for k, _kind, _d in rules.POLICY_KEYS) + (
    "ORCH_DIR", "GH_BIN", "UPSTREAM_REPO", "FORK_REPO", "LANE_BUDGET_OBSERVE_S",
    "LANE_BUDGET_WORK_S", "LANE_BUDGET_HEAVY_S", "LANE_MAX_STEPS_OBSERVE", "LANE_MAX_STEPS_WORK",
    "LANE_MAX_STEPS_HEAVY", "REAP_GRACE_S", "BACKOFF_CAP_S", "RETRY_DELAY_S", "ORCH_JITTER_SEED",
    "LEASE_TTL_S", "LEASE_BIND_S", "ORCH_LOCK_GUARD", "ORCH_WRAPPER")


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# --------------------------------------------------------------------------- the fake engine

DEFAULTS = {"kind": "script", "script": None, "prompt": None, "args": [], "ambito": "item",
            "carril": "work", "efecto": "local", "precondiciones": [],
            "recursos": {"slot": False, "heavy": False, "github": False}, "requiere": [],
            "timeout_s": 600, "si_falla": "retry", "reintentos_max": 2,
            "si_falla_tras_reintentos": "escalate", "si_6": {"backoff": "node", "escalar_tras": 8},
            "max_rondas": None, "inicia_ronda": False, "modo": "auto", "manual": None,
            "implemented": True, "entrada": False, "terminal": False}
AGENT = {"kind": "agent", "script": "bin/agent_run.py", "efecto": "agente",
         "recursos": {"slot": True}, "si_6": {"backoff": "provider", "escalar_tras": 6},
         "max_rondas": 3}
NODES = [
    {"id": "snapshot", "ambito": "global", "carril": "observe", "efecto": "observa",
     "script": "bin/snapshot.py", "recursos": {"github": True}, "timeout_s": 900,
     "reintentos_max": 3, "si_6": {"backoff": "github", "escalar_tras": 12}},
    {"id": "adopt", "ambito": "global", "carril": "observe", "efecto": "observa",
     "script": "bin/adopt.py", "recursos": {"github": True}, "timeout_s": 900},
    {"id": "triage", "ambito": "global", "carril": "observe", "efecto": "observa",
     "script": "bin/triage.py", "timeout_s": 300},
    {"id": "select", "ambito": "global", "carril": "observe", "efecto": "observa",
     "script": "bin/select.py", "timeout_s": 120},
    {"id": "claim", "ambito": "global", "efecto": "publica", "modo": "manual",
     "recursos": {"github": True}, "manual": "Claim issue #{issue}"},
    {"id": "claimed", "kind": "reposo", "efecto": "observa", "entrada": True},
    {"id": "waiting", "kind": "reposo", "efecto": "observa", "entrada": True},
    {"id": "take", "script": "bin/task.py", "timeout_s": 60, "inicia_ronda": True,
     "max_rondas": "ROUNDS_MAX"},
    {"id": "brief", "script": "bin/brief.py", "timeout_s": 120},
    {"id": "fix", **AGENT, "prompt": "prompts/fix.md", "requiere": ["MODEL_FIX"],
     "timeout_s": 12600},
    {"id": "implement", **AGENT, "prompt": "prompts/implement.md", "modo": "manual",
     "requiere": ["MODEL_IMPLEMENT"], "timeout_s": 14400},
    {"id": "review", **AGENT, "prompt": "prompts/review.md", "modo": "manual",
     "requiere": ["MODEL_REVIEW"], "timeout_s": 7200},
    {"id": "gate", "script": "bin/gate.py", "recursos": {"github": True}, "timeout_s": 2400,
     "si_6": {"backoff": "node", "escalar_tras": 6}, "max_rondas": 10},
    {"id": "gate-e2e", "carril": "heavy", "script": "bin/gate_e2e.py",
     "recursos": {"heavy": True}, "timeout_s": 2700, "reintentos_max": 1,
     "si_6": {"backoff": "node", "escalar_tras": 4}, "max_rondas": 6},
    {"id": "rebase", "modo": "manual", "max_rondas": 3},
    {"id": "publish", "script": "bin/publish.py", "efecto": "publica",
     "recursos": {"github": True}, "si_falla": "escalate", "reintentos_max": 0,
     "si_6": {"backoff": "node", "escalar_tras": 6}},
    {"id": "publish-update", "script": "bin/publish.py", "efecto": "publica",
     "recursos": {"github": True}, "si_falla": "escalate", "reintentos_max": 0,
     "si_6": {"backoff": "node", "escalar_tras": 6}},
    {"id": "reply", "script": "bin/reply.py", "efecto": "publica", "recursos": {"github": True},
     "timeout_s": 300, "si_6": {"backoff": "github", "escalar_tras": 8}},
    {"id": "done", "script": "bin/task.py", "efecto": "observa", "timeout_s": 60},
    {"id": "ask", "modo": "manual", "efecto": "publica"},
    {"id": "close", "script": "bin/close.py", "efecto": "observa", "recursos": {"github": True},
     "timeout_s": 120, "terminal": True, "si_6": {"backoff": "github", "escalar_tras": 12}},
]
GRAPH = {"version": 2, "defaults": DEFAULTS, "nodos": NODES}


def node_def(node_id: str) -> dict:
    raw = next(n for n in NODES if n["id"] == node_id)
    out = {**DEFAULTS, **raw}
    out["recursos"] = {**DEFAULTS["recursos"], **(raw.get("recursos") or {})}
    return out


def nothing(lane: str = "work") -> dict:
    return {"schema": 1, "lane": lane, "node": None, "accion": None, "subject": None,
            "why": "nothing eligible", "skipped": [], "trace": []}


class FakeView:
    def __init__(self, now: float):
        self.now = now

    @staticmethod
    def work(key: str):
        return st.read(f"work/{key}")


class FakeEngine:
    """The engine surface the runner reads, besides the injected decider."""

    def __init__(self, *, hecho=None, decide=None, graph=None):
        self.hecho_fns = dict(hecho or {})   # node -> fn(subject) -> True | False | None
        self.decide_fn = decide              # fn(view, lane, key) -> decision | None
        self._graph = graph or GRAPH
        self.views: list[FakeView] = []

    class InvalidGraph(Exception):
        pass

    class Unreadable(Exception):
        pass

    def view(self, now):
        v = FakeView(now)
        self.views.append(v)
        return v

    def graph(self):
        return self._graph

    def hecho(self, view, node, subject):
        fn = self.hecho_fns.get(node)
        return fn(subject) if fn else False

    def decide(self, view, lane, log=False):
        return (self.decide_fn(view, lane, None) if self.decide_fn else None) or nothing(lane)

    def decide_for(self, view, lane, key):
        return (self.decide_fn(view, lane, key) if self.decide_fn else None) or nothing(lane)


class Script:
    """A decider that answers with the given decisions, in order, then `nothing`."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls: list[tuple] = []

    def __call__(self, view, lane):
        self.calls.append((view.now if hasattr(view, "now") else None, lane))
        if not self.steps:
            return nothing(lane)
        step = self.steps.pop(0)
        return step(view, lane) if callable(step) else step


def D(node, accion="run", subject="pr-340", *, lane=None, visit=None, edge="E0 test", why="test",
      args=None, timeout_s=None, script=None, manual=None, sha=None, efecto=None) -> dict:
    """A decision document of §5.7, as the engine would render it for the state on disk."""
    g = node_def(node)
    rec = st.read(f"work/{subject}") if subject and st.valid_name(f"work/{subject}") else None
    rec = rec if isinstance(rec, dict) else None
    if visit is None and rec is not None:
        visit = int(rec.get("visit") or 0)
    is_global = g["ambito"] == "global"
    run_visit = 0 if is_global else (visit + 1 if visit is not None else None)
    return {"schema": 1, "lane": lane or g["carril"], "at": iso(NOW), "node": node,
            "accion": accion, "subject": subject if (not is_global or node == "claim") else None,
            "sha": sha if sha is not None else (rec or {}).get("head"),
            "tree": (rec or {}).get("head_tree"), "visit": None if is_global else visit,
            "run_visit": run_visit, "kind": g["kind"],
            "script": script or (str(BIN / Path(g["script"]).name) if g["script"] else None),
            "prompt": None, "args": args if args is not None else ["--item", subject or "-"],
            "timeout_s": timeout_s or g["timeout_s"], "efecto": efecto or g["efecto"],
            "edge": None if is_global else edge, "why": why, "manual": manual, "skipped": [],
            "trace": []}


class FakeClock:
    def __init__(self, t: float = NOW):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


class Exec:
    """A fake executor: records the call, optionally reports a pid, applies an effect (what the
    node writes), advances the clock, returns rc."""

    def __init__(self, *rcs, effect=None, clock=None, takes=0.0, pid=None, check=None):
        self.rcs = list(rcs) or [0]
        self.effect, self.clock, self.takes, self.pid, self.check = effect, clock, takes, pid, check
        self.calls: list[dict] = []

    def __call__(self, argv, env, timeout_s, log_path, on_start):
        self.calls.append({"argv": list(argv), "env": dict(env), "timeout_s": timeout_s,
                           "log_path": Path(log_path)})
        on_start(self.pid)
        if self.check:
            self.check(self.calls[-1])
        if self.effect:
            self.effect(self.calls[-1])
        if self.clock:
            self.clock.advance(self.takes)
        return self.rcs.pop(0) if len(self.rcs) > 1 else self.rcs[0]


def must_not_run(*_a, **_k):
    raise AssertionError("nothing may run here")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for key in self._saved:
            os.environ.pop(key, None)
        self.addCleanup(self._restore)
        os.environ.update(ORCH_DIR=str(self.orch), GH_BIN=str(self.tmp / "no-gh-here"),
                          UPSTREAM_REPO="up/woodwork", FORK_REPO="me/woodwork",
                          ORCH_WRAPPER="test")   # a lane wrapper's tick (RN-8)
        self.assertEqual(Path(st.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        self.clock = FakeClock()
        self.rng = random.Random(7)
        self._real_ids = (lease.proc_start, lease.proc_pgid, lease.boot_id)
        self.addCleanup(self._unfake_ids)

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _unfake_ids(self) -> None:
        lease.proc_start, lease.proc_pgid, lease.boot_id = self._real_ids

    # -- the world -------------------------------------------------------------------------
    def item(self, key: str = "pr-340", **fields) -> dict:
        n = int(key.split("-")[1])
        rec = work.new_record(key, created_by="adopt", now=iso(NOW - 3600),
                              pr=n if key.startswith("pr-") else None,
                              issue=n if key.startswith("issue-") else fields.pop("issue", 334),
                              branch=fields.pop("branch", f"fix/{n}-thing"),
                              node=fields.pop("node", "waiting"))
        rec.update(head=H0, head_tree=T0, fork_head=H0, fork_expect=H0, dirty=False,
                   on_branch=True)
        rec.update(fields)
        st.write(f"work/{key}", rec, "test:seed")
        return rec

    def round_(self, tasks=("cr-340-111",), **fields) -> dict:
        rnd = {"n": 1, "tasks": list(tasks), "taken_at": iso(NOW - 600), "from_head": H0,
               "from_fork": H0, "outcomes": {}, "replies": {}, "closed_at": None}
        rnd.update(fields)
        return rnd

    def rec(self, key: str = "pr-340") -> dict:
        return st.read(f"work/{key}")

    def queue(self) -> list:
        return st.read("queue", []) or []

    def tasks(self, kind=None) -> dict:
        return {t["id"]: t for t in self.queue() if kind is None or t.get("kind") == kind}

    def attempts(self) -> dict:
        return st.read("attempts", {}) or {}

    def backoff(self) -> dict:
        return st.read("backoff", {}) or {}

    def history(self) -> list[dict]:
        p = self.orch / "history.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def actions(self) -> list[str]:
        return [h["action"] for h in self.history()]

    def withdrawals(self) -> int:
        """runner:withdraw transactions (one withdrawal writes the queue and the item)."""
        return len({h.get("tx") or (h["ts"], h.get("task")) for h in self.history()
                    if h["action"] == "runner:withdraw"})

    def tick(self, lane="work", *steps, engine=None, **kw):
        kw.setdefault("clock", self.clock)
        kw.setdefault("rng", self.rng)
        kw.setdefault("executor", must_not_run)
        kw.setdefault("spawner", must_not_run)
        decider = kw.pop("decider", None) or Script(*steps)
        self.decider = decider
        return runner.tick(lane, decider=decider, engine=engine or self.engine(), **kw)

    def engine(self, **hecho) -> FakeEngine:
        return FakeEngine(hecho=hecho)

    def result(self, lease_id: str, **fields) -> dict:
        doc = {"schema": 1, "lease": lease_id, "kind": "agent", "subject": "pr-340",
               "node": "fix", "visit": 3, "started_at": iso(NOW - 900), "ended_at": iso(NOW - 60),
               "exit": 0, "status": "DONE", "status_line": "status: DONE", "error": None,
               "error_kind": None, "session": "ses_1", "turns": 1, "model": "prov/m1",
               "head_before": H0, "head": H1, "tree": T1, "progress": True, "dirty": False,
               "fork_head": H0, "fork_read": True, "sha_claimed": None, "sha_mismatch": False,
               "tasks": {"cr-340-111": {"outcome": "fixed", "note": "handled"}},
               "verdict": None, "report": "reports/work/pr-340/r1-fix-v3.md",
               "log": f"logs/agents/{lease_id}.log", "consumed_at": None, "refused": None}
        doc.update(fields)
        st.write(f"results/{lease_id}", doc, "test:seed")
        return doc

    def hold(self, name: str) -> int:
        """Hold a lock file of locks/ from another open file description (a second process)."""
        path = self.orch / "locks" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd

    def lock_free(self, name: str) -> bool:
        path = self.orch / "locks" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
        finally:
            os.close(fd)

    def spawn(self, argv: list[str]) -> subprocess.Popen:
        """A process of this test, in its own session; killed on cleanup."""
        child = subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(self._kill, child)
        return child

    @staticmethod
    def _kill(child: subprocess.Popen) -> None:
        if child.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            child.wait(timeout=10)

    def dead_pid(self) -> int:
        child = subprocess.Popen(["true"])
        child.wait()
        real = lease.proc_start
        dead = child.pid
        lease.proc_start = lambda pid: None if pid == dead else real(pid)
        return dead

    # -- git helpers -------------------------------------------------------------------------
    def worktree(self) -> Path:
        wt = self.tmp / "wt"
        env = self.git_env()
        subprocess.run(["git", "init", "-q", "-b", "develop", str(wt)], check=True, env=env)
        (wt / "a.txt").write_text("one\n")
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(wt), "commit", "-qm", "base"], check=True, env=env)
        return wt

    def commit(self, wt: Path) -> str:
        (wt / "a.txt").write_text("two\n")
        subprocess.run(["git", "-C", str(wt), "commit", "-qam", "fix"], check=True,
                       env=self.git_env())
        return self.head(wt)

    def head(self, wt: Path) -> str:
        return subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True, env=self.git_env()).stdout.strip()

    @staticmethod
    def git_env() -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        return env

    def bound_lease(self, pid: int, *, subject="pr-340", node="fix", visit=3, n=1, **fields):
        """slots/<n> leased and bound to pid (a process of this test)."""
        doc = lease.acquire(subject, node, max(n, 1), 3600, visit=visit, now=NOW - 600)
        doc.update(pid=pid, pgid=lease.proc_pgid(pid), pid_start=lease.proc_start(pid),
                   boot_id=lease.boot_id(), started_at=iso(NOW - 590))
        doc.update(fields)
        st.write(f"slots/{doc['n']}", doc, "test:seed")
        return doc


# =========================================================================== locks (F22)

class Locks(Base):
    def test_a_second_tick_of_a_lane_exits_0_without_running(self):
        """F22: one tick per lane: a second one returns at once, exit 0, and decides nothing."""
        self.hold("lane-work.lock")
        out = self.tick("work", decider=must_not_run)
        self.assertEqual(out["stopped"], "lane-busy")
        self.assertEqual(out["steps"], [])
        proc = subprocess.run([sys.executable, str(RUNNER_PY), "--lane", "work"],
                              capture_output=True, text=True, timeout=60, env=dict(os.environ))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("another work tick holds the lane", proc.stdout)
        self.assertFalse((self.orch / "state").exists(), "a busy tick wrote state")

    def test_two_lanes_do_not_hold_each_other(self):
        self.hold("lane-work.lock")
        out = self.tick("observe")
        self.assertEqual(out["stopped"], "nothing-eligible")

    def test_one_decision_lock_for_every_lane(self):
        """The one decision lock (F22): a lane that cannot get it in time decides nothing."""
        self.hold("decide.lock")
        with mock.patch.object(runner, "DECIDE_LOCK_WAIT_S", 0.2):
            out = self.tick("work", decider=must_not_run)
        self.assertEqual(out["stopped"], "decision-lock")

    def test_the_decision_lock_is_held_to_decide_and_free_while_a_node_runs(self):
        self.item("pr-340", node="fix", visit=4)
        seen = {}

        def decider(view, lane):
            if "deciding" in seen:
                return nothing(lane)
            seen["deciding"] = self.lock_free("decide.lock")
            return D("gate")

        ex = Exec(0, check=lambda call: seen.update(running=self.lock_free("decide.lock")))
        self.tick("work", decider=decider, executor=ex,
                  engine=self.engine(gate=lambda s: True))
        self.assertFalse(seen["deciding"], "the decision ran without the decision lock")
        self.assertTrue(seen["running"], "the decision lock was held while the node ran")
        self.assertTrue(self.lock_free("decide.lock"))


# =========================================================================== the policy (B7)

class Policy(Base):
    def test_the_policy_is_recorded_once_per_change(self):
        self.tick("observe")
        self.assertEqual(st.read("policy"), rules.policy_from_env())
        self.assertEqual(self.actions().count("runner:policy"), 1)
        self.tick("observe")
        self.assertEqual(self.actions().count("runner:policy"), 1, "an unchanged policy was "
                                                                   "written again")
        os.environ["SLOTS"] = "2"
        self.tick("work")
        self.assertEqual(st.read("policy")["SLOTS"], 2)
        self.assertEqual(self.actions().count("runner:policy"), 2)

    def test_policy_problems_raise_one_question_and_close_it_when_fixed(self):
        os.environ["SLOTS"] = "abc"
        problems = rules.policy_problems(os.environ)
        qid = "q-policy-" + hashlib.sha256("\n".join(sorted(problems)).encode()).hexdigest()[:8]
        self.tick("observe")
        self.tick("work")
        questions = self.tasks("question")
        self.assertEqual(list(questions), [qid], "one policy question, created once")
        q = questions[qid]
        self.assertEqual((q["status"], q["node"], q["subject"]), ("new", "policy", None))
        self.assertIn("SLOTS", q["reason"])
        os.environ["SLOTS"] = "2"
        self.tick("work")
        q = self.tasks("question")[qid]
        self.assertEqual((q["status"], q["note"]), ("dismissed", "policy fixed"))
        self.tick("work")
        self.assertEqual(len(self.tasks("question")), 1)

    def test_a_policy_problem_that_comes_back_is_asked_again(self):
        """RN-7: a question dismissed "policy fixed" must not silence the same problem later."""
        os.environ["SLOTS"] = "two"
        self.tick("observe")
        os.environ["SLOTS"] = "1"
        self.tick("observe")
        os.environ["SLOTS"] = "two"
        self.tick("observe")
        qs = self.tasks("question")
        live = [t for t in qs.values() if t["status"] == "new"]
        self.assertEqual(len(qs), 2, qs)
        self.assertEqual(len(live), 1, "the problem came back: one live question again")
        self.assertTrue(live[0]["id"].endswith("-r1"), live[0]["id"])

    def test_a_tick_run_by_hand_keeps_the_recorded_policy(self):
        """RN-8: a tick started by hand (no lane wrapper: no config.env, no paths.sh) never
        rewrites policy.json, and decides on the policy the wrappers recorded."""
        recorded = dict(rules.policy_from_env(), MODEL_FIX="prov/m1", E2E_GATE="geometry-only",
                        AGENT_TURN_TIMEOUT_S=7200)
        st.write("policy", recorded, "test:cron")
        before = (self.orch / "state" / "policy.json").read_bytes()
        os.environ.pop("ORCH_WRAPPER")
        os.environ["SLOTS"] = "two"                     # the bare shell's own problem
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        spawned = []
        self.tick("work", D("fix", "spawn", args=AGENT_ARGS),
                  spawner=lambda argv, env, log: spawned.append(argv) or 424242)
        self.assertEqual((self.orch / "state" / "policy.json").read_bytes(), before)
        self.assertNotIn("runner:policy", self.actions())
        self.assertEqual(self.tasks("question"), {}, "a hand tick asks nothing of the policy")
        self.assertEqual(st.read("slots/1")["deadline"], iso(NOW + 3 * 7200 + 600),
                         "the recorded AGENT_TURN_TIMEOUT_S, not the bare default")

    def test_a_reap_or_consume_typed_by_hand_backs_off_on_the_recorded_policy(self):
        """RN-8 for the other entry points: `runner.py --reap` and `--consume` typed in a bare
        shell (no lane wrapper, no config.env) back off on the recorded policy - here a
        BACKOFF_BASE_S of 6000 s, where the bare default (60 s) could never give a delay over
        60 s."""
        st.init()
        st.write("policy", dict(rules.policy_from_env(), BACKOFF_BASE_S=6000), "test:cron")
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        self.item("pr-341", node="brief", visit=2, round=self.round_())
        lease.acquire("pr-340", "fix", 2, 3600, visit=3, now=time.time() - 600)   # never bound
        self.result("L20261201T113000-pr-341-fix-6a6a", subject="pr-341", exit=6,
                    status="ERROR", error_kind="provider", error="HTTP 529")
        bare = {k: v for k, v in os.environ.items()
                if k not in ("ORCH_WRAPPER", "BACKOFF_BASE_S")}
        bare["ORCH_JITTER_SEED"] = "7"
        for flag, key in (("--reap", "pr-340"), ("--consume", "pr-341")):
            with self.subTest(flag=flag):
                proc = subprocess.run([sys.executable, str(RUNNER_PY), flag], env=bare,
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                delay = st.read("backoff")[f"node:fix:{key}"]["delay_s"]
                self.assertGreater(delay, 60, f"{flag} backed off on the bare environment")

    def test_the_cli_run_by_hand_records_nothing(self):
        """RN-8 through the command line, as QA ran it: a wrapper's tick records the policy; the
        same command typed without the wrapper leaves it as it was."""
        cron = dict(os.environ, MODEL_FIX="prov/m1", E2E_GATE="geometry-only", ROUNDS_MAX="3")
        st.init()
        for env in (cron, {k: v for k, v in cron.items()
                           if k not in ("MODEL_FIX", "E2E_GATE", "ROUNDS_MAX", "ORCH_WRAPPER")}):
            proc = subprocess.run([sys.executable, str(RUNNER_PY), "--lane", "heavy"], env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            p = st.read("policy")
            self.assertEqual((p["MODEL_FIX"], p["E2E_GATE"], p["ROUNDS_MAX"]),
                             ("prov/m1", "geometry-only", 3))

    def test_an_unreadable_policy_is_overwritten_with_the_effective_one(self):
        """v2.2 (FD-1): the runner is the policy's writer; a torn policy.json would stop every
        tick at step 2, so it is replaced by the effective policy, reported once."""
        (self.orch / "state").mkdir()
        (self.orch / "state" / "policy.json").write_text("{torn")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = self.tick("observe")
        self.assertEqual(out["stopped"], "nothing-eligible")
        self.assertEqual(st.read("policy"), rules.policy_from_env())
        self.assertIn("policy.json", err.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.tick("observe")
        self.assertNotIn("policy.json", err.getvalue(), "reported once")

    def test_another_problem_supersedes_the_open_question(self):
        os.environ["SLOTS"] = "abc"
        self.tick("observe")
        first = list(self.tasks("question"))[0]
        os.environ.pop("SLOTS")
        os.environ["MAX_TURNS"] = "many"
        self.tick("observe")
        qs = self.tasks("question")
        self.assertEqual(len(qs), 2)
        self.assertEqual(qs[first]["status"], "dismissed")
        self.assertEqual([t["status"] for i, t in qs.items() if i != first], ["new"])


# =========================================================================== advance (§6.2)

class Advance(Base):
    def test_an_advance_moves_the_item_and_opens_the_round(self):
        self.item("pr-340", node="waiting", visit=0,
                  next={"node": "take", "edge": "E7", "run_visit": 1, "at": iso(NOW - 60)},
                  manual={"take": {"task": "x", "sha": H0, "visit": 1, "at": iso(NOW)}},
                  parked={"reason": "manual:take", "node": "take", "since": iso(NOW),
                          "wake_on": "result", "task": "x", "detail": None})
        st.write("attempts", {"take:pr-340": {"count": 1}}, "test:seed")
        out = self.tick("work", D("take", "advance", edge="E7 waiting→take"))
        self.assertEqual(out["steps"][0]["outcome"], "advanced")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["node_since"]), ("take", 1, iso(NOW)))
        self.assertEqual(rec["rondas"], {"take": 1}, "inicia_ronda opens the count")
        self.assertIsNone(rec["next"])
        self.assertNotIn("take", rec["manual"])
        self.assertIsNone(rec["parked"], "a park on its result ends with the advance")
        self.assertNotIn("take:pr-340", self.attempts())
        self.assertIn("runner:advance", self.actions())

    def test_rondas_count_entries_and_waiting_resets_them(self):
        self.item("pr-340", node="gate", visit=5, rondas={"take": 1, "fix": 1, "gate": 1})
        self.tick("work", D("brief", "advance"))
        self.assertEqual(self.rec()["rondas"], {"take": 1, "fix": 1, "gate": 1, "brief": 1})
        self.tick("work", D("brief", "advance"))
        self.assertEqual(self.rec()["rondas"]["brief"], 2)
        self.tick("work", D("waiting", "advance"))
        self.assertEqual(self.rec()["rondas"], {})

    def test_the_advance_into_rebase_leaves_fork_expect_alone(self):
        """C-1 (round 2a): at waiting, fork_head differs from fork_expect only when someone else
        pushed; vouching for it would let publish-update force-push over that push. The advance
        leaves fork_expect alone (publish's S10 then refuses: another writer)."""
        self.item("pr-340", node="waiting", visit=2, fork_head=H1, fork_expect=H0)
        self.tick("work", D("rebase", "advance"))
        self.assertEqual(self.rec()["fork_expect"], H0)
        self.item("pr-341", node="gate", visit=2, fork_head=H1, fork_expect=H0)
        self.tick("work", D("rebase", "advance", "pr-341"))
        self.assertEqual(self.rec("pr-341")["fork_expect"], H0)

    def test_the_advance_closes_the_nodes_manual_task(self):
        """v2.3, m-13 (§6.2): the advance into a node closes that node's open manual task,
        W:manual[node].task - done, "advanced": an answered ask has no result to close it. The
        task of another node, and one already closed, are left as they are."""
        ask = "man-ask-pr-340-aaaaaaa-v5"
        rebase = rules.manual_task_id("rebase", "pr-340", H0, 3)
        old = rules.manual_task_id("ask", "pr-340", H0, 2)
        self.item("pr-340", node="fix", visit=4,
                  manual={"ask": {"task": ask, "sha": H0, "visit": 5, "at": iso(NOW - 60)},
                          "rebase": {"task": rebase, "sha": H0, "visit": 3, "at": iso(NOW - 600)}},
                  parked={"reason": "manual:ask", "node": "ask", "since": iso(NOW - 60),
                          "wake_on": "answer", "task": ask, "detail": "q"})
        st.write("queue", [
            {"id": ask, "kind": "manual", "node": "ask", "subject": "pr-340", "visit": 5,
             "status": "taken", "taken_by": "humano", "note": ""},
            {"id": rebase, "kind": "manual", "node": "rebase", "subject": "pr-340", "visit": 3,
             "status": "new", "note": ""},
            {"id": old, "kind": "manual", "node": "ask", "subject": "pr-340", "visit": 2,
             "status": "dismissed", "note": "superseded"}], "test:seed")
        out = self.tick("work", D("ask", "advance"))
        self.assertEqual(out["steps"][0]["outcome"], "advanced")
        t = self.tasks("manual")
        self.assertEqual((t[ask]["status"], t[ask]["note"]), ("done", "advanced"))
        self.assertEqual((t[rebase]["status"], t[old]["status"]), ("new", "dismissed"))
        rec = self.rec()
        self.assertEqual((rec["node"], rec["parked"], sorted(rec["manual"])),
                         ("ask", None, ["rebase"]))
        # a task a human already closed keeps their status and note
        mine = "man-ask-pr-341-aaaaaaa-v5"
        self.item("pr-341", node="fix", visit=4,
                  manual={"ask": {"task": mine, "sha": H0, "visit": 5, "at": iso(NOW - 60)}})
        st.update("queue", lambda q: q + [{"id": mine, "kind": "manual", "node": "ask",
                                           "subject": "pr-341", "visit": 5,
                                           "status": "dismissed", "note": "answered on GitHub"}],
                  "test:seed")
        self.tick("work", D("ask", "advance", "pr-341"))
        t = self.tasks("manual")
        self.assertEqual((t[mine]["status"], t[mine]["note"]), ("dismissed", "answered on GitHub"))

    def test_an_advance_keeps_a_human_park(self):
        """M6: a human park and an escalation survive an advance."""
        park = {"reason": "humano", "node": None, "since": iso(NOW), "wake_on": "human",
                "task": None, "detail": "mine"}
        self.item("pr-340", node="fix", visit=3, parked=park)
        self.tick("work", D("gate", "advance"))
        self.assertEqual(self.rec()["parked"], park)

    def test_an_advance_aborts_when_a_human_moved_the_item(self):
        self.item("pr-340", node="fix", visit=3)
        decision = D("gate", "advance", visit=2)
        out = self.tick("work", decision)
        self.assertEqual(out["steps"][0]["outcome"], "aborted")
        self.assertEqual((self.rec()["node"], self.rec()["visit"]), ("fix", 3))


# =========================================================================== exit codes (§6.4)

class ExitCodes(Base):
    def test_exit_0_with_the_outcome_recorded_advances_and_clears_attempts(self):
        self.item("pr-340", node="fix", visit=4)
        st.write("attempts", {"gate:pr-340": {"count": 1}}, "test:seed")
        st.write("backoff", {"node:gate:pr-340": {"failures": 2}}, "test:seed")
        ex = Exec(0)
        out = self.tick("work", D("gate", edge="E14 fix→gate"), executor=ex,
                        engine=self.engine(gate=lambda s: True))
        self.assertEqual(out["steps"][0]["outcome"], "advanced")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"]), ("gate", 5))
        self.assertIsNone(rec["next"])
        self.assertEqual(self.attempts(), {})
        self.assertEqual(self.backoff(), {})

    def test_exit_0_without_progress_is_an_attempt(self):
        """§5.6: the outcome is not recorded and the engine would decide the same run again."""
        self.item("pr-340", node="fix", visit=4)
        decision = D("gate")
        engine = FakeEngine(decide=lambda v, lane, key: dict(decision))
        out = self.tick("work", decision, executor=Exec(0), engine=engine)
        self.assertEqual(out["steps"][0]["outcome"], "attempt")
        a = self.attempts()["gate:pr-340"]
        self.assertEqual((a["count"], a["last_code"]), (1, 0))
        self.assertEqual(a["last_error"], "exit 0 without progress")
        self.assertEqual(self.rec()["node"], "fix")

    def test_exit_0_refuted_by_a_fresh_read_is_no_attempt(self):
        """The node read fresh facts that changed the decision (close found the PR open)."""
        self.item("pr-340", node="waiting", visit=2)
        st.write("attempts", {"close:pr-340": {"count": 1}}, "test:seed")
        out = self.tick("work", D("close", edge="E1 *→close"), executor=Exec(0),
                        engine=FakeEngine(decide=lambda v, lane, key: None))
        self.assertEqual(out["steps"][0]["outcome"], "refuted")
        self.assertEqual(self.attempts(), {})
        rec = self.rec()
        self.assertIsNone(rec["next"])
        self.assertEqual((rec["node"], rec["visit"]), ("waiting", 2))

    def test_a_global_node_is_checked_with_consider(self):
        """Minor 10: for a global node "the same decision" is consider(view, node, None) still
        returning the run - not decide(), where an earlier observer could hide it."""
        class Said:
            def __init__(self, ok, accion):
                self.ok, self.accion = ok, accion

        for ok, outcome in ((True, "attempt"), (False, "refuted")):
            with self.subTest(still=ok):
                st.write("attempts", {}, "test:reset")
                engine = FakeEngine(decide=lambda v, lane, key: D("snapshot"))
                engine.consider = lambda view, node, subject, ok=ok: Said(ok, "run")
                out = self.tick("observe", D("adopt"), executor=Exec(0), engine=engine)
                self.assertEqual(out["steps"][0]["outcome"], outcome)
                if ok:
                    self.assertEqual(self.attempts()["adopt:-"]["last_error"],
                                     "exit 0 without progress")

    def test_the_advance_after_a_run_is_compare_and_set(self):
        """RN-10 (outcome-no-expected-visit): a human moved the item while its node ran; the
        node's success advances nothing (the human's move stands) - checked on the decision's
        own visit, even with W:next gone too (the one fact the fallback would read)."""
        self.item("pr-340", node="fix", visit=4)

        def human_moves(call):
            rec = self.rec()
            rec.update(node="brief", visit=5, next=None)
            st.write("work/pr-340", rec, "test:work.py move")

        out = self.tick("work", D("gate"), executor=Exec(0, effect=human_moves),
                        engine=self.engine(gate=lambda s: True))
        self.assertEqual(out["steps"][0]["outcome"], "aborted")
        self.assertEqual((self.rec()["node"], self.rec()["visit"]), ("brief", 5))

    def test_the_same_node_at_another_sha_or_visit_is_refuted(self):
        """RN-10 (still-decided-no-sha-visit): exit 0 without progress means the SAME run - the
        same sha and run_visit; the engine deciding the node anew on new facts is a refutation."""
        for changed in ({"sha": "f" * 40}, {"run_visit": 9}):
            with self.subTest(changed=changed):
                self.item("pr-340", node="fix", visit=4)
                st.write("attempts", {}, "test:reset")
                decision = D("gate")
                again = dict(decision, **changed)
                engine = FakeEngine(decide=lambda v, lane, key, again=again: dict(again))
                out = self.tick("work", decision, executor=Exec(0), engine=engine)
                self.assertEqual(out["steps"][0]["outcome"], "refuted")
                self.assertEqual(self.attempts(), {})

    def test_the_same_node_for_another_item_is_refuted(self):
        """RN-10 (still-decided-no-subject)."""
        self.item("pr-340", node="fix", visit=4)
        other = dict(D("gate"), subject="pr-341")
        engine = FakeEngine(decide=lambda v, lane, key: dict(other))
        out = self.tick("work", D("gate"), executor=Exec(0), engine=engine)
        self.assertEqual(out["steps"][0]["outcome"], "refuted")

    def test_a_successful_close_enters_close_and_clears_its_failures(self):
        """RN-4: the close run closed the item (item_closed holds): it enters close, done, and
        close's attempts, node backoff and the github backoff (close's si_6) are cleared."""
        self.item("pr-340", node="waiting", visit=4)
        st.write("attempts", {"close:pr-340": {"count": 1}}, "test:seed")
        st.write("backoff", {"github": {"failures": 5}, "node:close:pr-340": {"failures": 2}},
                 "test:seed")

        def closes(call):
            with st.transaction("test:close") as tx:
                work.close_item(tx, "pr-340", "merged", "close", "PR #340 merged")

        out = self.tick("work", D("close", edge="E1 *→close"), executor=Exec(0, effect=closes),
                        engine=self.engine(close=lambda s: bool(self.rec(s)["closed"])))
        self.assertEqual(out["steps"][0]["outcome"], "done")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["next"]), ("close", 5, None))
        self.assertEqual(rec["closed"]["outcome"], "merged")
        self.assertEqual((self.attempts(), self.backoff()), ({}, {}))

    def test_github_without_the_object_backs_off_only_the_node_and_asks_once(self):
        """RN-5: the close run recorded W:gone.missing (GitHub 404/410) and exited 6: only the
        node backs off (escalated: a human decides), never github; one question."""
        self.item("pr-340", node="waiting", visit=4)
        runs = []

        def missing(call):          # close.py stamps checked_at with its own clock: one per run
            runs.append(call)
            rec = self.rec()
            rec["gone"] = {"checked_at": iso(NOW + len(runs)), "state": None, "merged": False,
                           "merged_at": None, "closed_at": None, "missing": True, "status": 404}
            st.write("work/pr-340", rec, "test:close-missing")

        for _ in range(2):
            out = self.tick("work", D("close", edge="E1 *→close"),
                            executor=Exec(6, effect=missing))
            self.assertEqual(out["steps"][0]["outcome"], "escalated")
        self.assertEqual(sorted(self.backoff()), ["node:close:pr-340"])
        self.assertTrue(self.backoff()["node:close:pr-340"]["escalated"])
        self.assertEqual(len(self.tasks("question")), 1, "one question, not one per run")
        self.assertIsNone(self.rec()["closed"])
        self.assertIn("HTTP 404", next(iter(self.tasks("question").values()))["reason"])

    def test_a_5xx_from_close_still_backs_off_github(self):
        self.item("pr-340", node="waiting", visit=4)
        self.tick("work", D("close", edge="E1 *→close"), executor=Exec(6))
        self.assertEqual(sorted(self.backoff()), ["github", "node:close:pr-340"])

    def test_a_closed_item_never_moves_into_another_node(self):
        """RN-4's other half: a closed record moves only into its terminal node. A run that
        overlapped a human's `work.py close` records its outcome, and the item stays where the
        close left it."""
        self.item("pr-340", node="fix", visit=4)

        def human_closes(call):
            with st.transaction("test:work.py close") as tx:
                work.close_item(tx, "pr-340", "abandoned", "humano", "not needed")

        out = self.tick("work", D("gate"), executor=Exec(0, effect=human_closes),
                        engine=self.engine(gate=lambda s: True))
        self.assertEqual(out["steps"][0]["outcome"], "aborted")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["closed"]["outcome"]),
                         ("fix", 4, "abandoned"))

    def test_a_5xx_after_a_recorded_404_still_backs_off_github(self):
        """RN-5: W:gone.missing is from an earlier run (a human resumed the item); this run's
        exit 6 wrote no W:gone - a 5xx: GitHub's trouble again, not the item's."""
        self.item("pr-340", node="waiting", visit=4,
                  gone={"checked_at": iso(NOW - 900), "state": None, "merged": False,
                        "merged_at": None, "closed_at": None, "missing": True, "status": 404})
        out = self.tick("work", D("close", edge="E1 *→close"), executor=Exec(6))
        self.assertEqual(out["steps"][0]["outcome"], "backoff")
        self.assertEqual(sorted(self.backoff()), ["github", "node:close:pr-340"])
        self.assertEqual(self.tasks("question"), {})

    def test_exit_1_counts_an_attempt_with_the_retry_delay(self):
        self.item("pr-340", node="fix", visit=4)
        out = self.tick("work", D("gate"), executor=Exec(1))
        self.assertEqual(out["steps"][0]["outcome"], "attempt")
        a = self.attempts()["gate:pr-340"]
        self.assertEqual((a["count"], a["last_code"], a["visit"]), (1, 1, 4))
        self.assertEqual(a["retry_after"], iso(NOW + 240), "RETRY_DELAY_S: never in this tick")
        rec = self.rec()
        self.assertIsNone(rec["parked"])
        self.assertEqual((rec["last_error"]["node"], rec["last_error"]["code"]), ("gate", 1))
        os.environ["RETRY_DELAY_S"] = "30"
        self.tick("work", D("gate"), executor=Exec(1))
        self.assertEqual(self.attempts()["gate:pr-340"]["retry_after"], iso(NOW + 30))
        self.assertEqual(self.attempts()["gate:pr-340"]["count"], 2)

    def test_exit_1_with_its_outcome_recorded_advances(self):
        """A red verdict is an outcome: gate exits 1 and fast_current holds."""
        self.item("pr-340", node="fix", visit=4)
        st.write("attempts", {"gate:pr-340": {"count": 2}}, "test:seed")
        out = self.tick("work", D("gate"), executor=Exec(1),
                        engine=self.engine(gate=lambda s: True))
        self.assertEqual(out["steps"][0]["outcome"], "advanced")
        self.assertEqual(self.rec()["node"], "gate")
        self.assertEqual(self.attempts(), {})

    def test_attempts_exhausted_park_the_item_and_open_one_question(self):
        self.item("pr-340", node="fix", visit=4)
        for _ in range(3):            # 1 + reintentos_max (2) failed runs
            out = self.tick("work", D("gate"), executor=Exec(1))
        self.assertEqual(out["steps"][0]["outcome"], "escalated")
        self.assertEqual(self.attempts()["gate:pr-340"]["count"], 3)
        qs = self.tasks("question")
        self.assertEqual(list(qs), ["q-pr-340-gate-v4-n1"])
        q = qs["q-pr-340-gate-v4-n1"]
        self.assertEqual((q["node"], q["subject"], q["visit"], q["n"], q["status"]),
                         ("gate", "pr-340", 4, 1, "new"))
        self.assertEqual(q["resume"], "python3 bin/work.py resume pr-340")
        parked = self.rec()["parked"]
        self.assertEqual((parked["reason"], parked["wake_on"], parked["task"], parked["node"]),
                         ("escalated:gate", "human", "q-pr-340-gate-v4-n1", "gate"))

    def test_si_falla_escalate_escalates_the_first_failure(self):
        """publish: an irreversible node is never retried blindly (reintentos_max 0)."""
        self.item("pr-340", node="gate-e2e", visit=6)
        out = self.tick("work", D("publish-update"), executor=Exec(1))
        self.assertEqual(out["steps"][0]["outcome"], "escalated")
        self.assertEqual(list(self.tasks("question")), ["q-pr-340-publish-update-v6-n1"])

    def test_exit_6_grows_a_full_jitter_backoff_and_never_counts_an_attempt(self):
        self.item("pr-340", node="fix", visit=4)
        out = self.tick("work", D("gate"), executor=Exec(6))
        self.assertEqual(out["steps"][0]["outcome"], "backoff")
        replica = random.Random(7)
        delay = replica.uniform(0.0, min(3600.0, 60.0))
        b = self.backoff()["node:gate:pr-340"]
        self.assertEqual((b["failures"], b["last_code"], b["escalated"]), (1, 6, False))
        self.assertEqual(b["delay_s"], round(delay, 1))
        self.assertEqual(b["until"], iso(NOW + delay))
        self.assertEqual(b["since"], iso(NOW))
        self.assertEqual(self.attempts(), {}, "exit 6 is never an attempt")
        self.assertNotIn("github", self.backoff(), "gate backs off its own node only")

    def test_exit_2_escalates_at_once(self):
        """The runner rendered an argv the node refused: a bug, never retried."""
        self.item("pr-340", node="fix", visit=4)
        out = self.tick("work", D("gate"), executor=Exec(2))
        self.assertEqual(out["steps"][0]["outcome"], "escalated")
        self.assertEqual(self.attempts(), {})
        self.assertEqual(self.rec()["parked"]["wake_on"], "human")
        self.assertIn("exit 2", self.tasks("question")["q-pr-340-gate-v4-n1"]["reason"])

    def test_a_timeout_a_missing_script_and_a_signal_are_attempts(self):
        for rc in (124, 127, -9, 3):
            with self.subTest(rc=rc):
                self.item("pr-340", node="fix", visit=4)
                st.write("attempts", {}, "test:reset")
                out = self.tick("work", D("gate"), executor=Exec(rc))
                self.assertEqual(out["steps"][0]["outcome"], "attempt")
                self.assertEqual(self.attempts()["gate:pr-340"]["last_code"], rc)
        self.item("pr-340", node="fix", visit=4)
        out = self.tick("work", D("gate"), executor=Exec(124),
                        engine=self.engine(gate=lambda s: True))
        self.assertEqual(out["steps"][0]["outcome"], "advanced", "Minor 11: recorded is recorded")


class Backoff(Base):
    def test_backoff_delay_is_full_jitter_capped(self):
        rng = random.Random(3)
        replica = random.Random(3)
        for n in (1, 2, 3, 10):
            self.assertEqual(runner.backoff_delay(n, 60, 3600, rng),
                             replica.uniform(0.0, min(3600, 60 * 2 ** (n - 1))))
        self.assertLessEqual(max(runner.backoff_delay(20, 60, 3600, random.Random(i))
                                 for i in range(50)), 3600)

    def test_a_long_outage_never_overflows_the_delay(self):
        """A global node keeps backing off for as long as GitHub is down: thousands of failures
        must still give a delay inside the cap, never an OverflowError."""
        for n in (1100, 5000):
            self.assertLessEqual(runner.backoff_delay(n, 60, 3600, random.Random(n)), 3600)
        st.write("backoff", {"github": {"failures": 4999}, "node:snapshot:-": {"failures": 4999}},
                 "test:seed")
        out = self.tick("observe", D("snapshot"), executor=Exec(6))
        self.assertIn(out["steps"][0]["outcome"], ("backoff", "escalated"))
        self.assertEqual(self.backoff()["github"]["failures"], 5000)

    def test_exit_6_grows_the_github_backoff_with_full_jitter(self):
        """F40: a failing snapshot backs GitHub off (exponential, full jitter, capped); a success
        of a node whose si_6 is github ends it."""
        replica = random.Random(7)
        for n in (1, 2, 3):
            out = self.tick("observe", D("snapshot"), executor=Exec(6))
            self.assertEqual(out["steps"][0]["outcome"], "backoff")
            node_delay = replica.uniform(0.0, min(3600, 60 * 2 ** (n - 1)))
            github_delay = replica.uniform(0.0, min(3600, 60 * 2 ** (n - 1)))
            b = self.backoff()
            self.assertEqual(b["github"]["failures"], n)
            self.assertEqual(b["github"]["delay_s"], round(github_delay, 1))
            self.assertEqual(b["github"]["until"], iso(NOW + github_delay))
            self.assertEqual(b["node:snapshot:-"]["failures"], n)
            self.assertEqual(b["node:snapshot:-"]["delay_s"], round(node_delay, 1))
            self.assertEqual(b["github"]["since"], iso(NOW))
        self.assertEqual(self.attempts(), {})
        out = self.tick("observe", D("snapshot"), executor=Exec(0),
                        engine=self.engine(snapshot=lambda s: True))
        self.assertEqual(out["steps"][0]["outcome"], "done")
        self.assertEqual(self.backoff(), {})

    def test_gate_unknown_backs_off_without_a_round_then_escalates(self):
        """F55: gate unknown (6) never spends an attempt or a round; after escalar_tras (6) the
        item escalates."""
        self.item("pr-340", node="fix", visit=4, rondas={"fix": 1})
        for n in range(1, 7):
            out = self.tick("work", D("gate"), executor=Exec(6))
            self.assertEqual(self.backoff()["node:gate:pr-340"]["failures"], n)
        self.assertEqual(out["steps"][0]["outcome"], "escalated")
        self.assertEqual(self.attempts(), {})
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["rondas"]), ("fix", 4, {"fix": 1}))
        self.assertEqual(rec["parked"]["reason"], "escalated:gate")
        self.assertTrue(self.backoff()["node:gate:pr-340"]["escalated"])
        self.assertEqual(list(self.tasks("question")), ["q-pr-340-gate-v4-n1"])


# =========================================================================== scripts (§6.3)

NODE_SCRIPT = r'''
import json, os, sys
sys.path.insert(0, sys.argv[1])
import state
import time
for _ in range(100):   # the runner writes W:running right after the spawn
    rec = state.read("work/" + os.environ["ORCH_SUBJECT"])
    if rec.get("running"):
        break
    time.sleep(0.05)
seen = {"running": rec.get("running"), "next": rec.get("next"), "pid": os.getpid(),
        "argv": sys.argv[2:], "env": {k: os.environ.get(k) for k in
        ("ORCH_LANE", "ORCH_NODE", "ORCH_SUBJECT", "ORCH_VISIT")}}
open(os.environ["SEEN"], "w").write(json.dumps(seen))
print("the node's output")
sys.exit(int(os.environ.get("RC", "0")))
'''


class Scripts(Base):
    def test_a_script_node_runs_after_next_with_its_identity_in_running(self):
        """B1 + §6.3: W:next before the run, W:running with the CHILD's identity during it, a
        log per run, the environment the node needs; the marker is cleared after."""
        self.item("pr-340", node="fix", visit=4)
        script = self.tmp / "node.py"
        script.write_text(NODE_SCRIPT)
        seen = self.tmp / "seen.json"
        os.environ["SEEN"] = str(seen)
        self.addCleanup(os.environ.pop, "SEEN", None)
        decision = D("gate", script=str(script), args=[str(BIN), "--item", "pr-340"],
                     edge="E14 fix→gate")
        out = self.tick("work", decision, executor=runner.run_subprocess,
                        engine=self.engine(gate=lambda s: True))
        self.assertEqual(out["steps"][0]["rc"], 0)
        got = json.loads(seen.read_text())
        self.assertEqual(got["next"], {"node": "gate", "edge": "E14 fix→gate", "run_visit": 5,
                                       "at": iso(NOW)})
        running = got["running"]
        self.assertEqual((running["node"], running["lane"], running["pid"]),
                         ("gate", "work", got["pid"]))
        self.assertTrue(running["pid_start"])
        self.assertEqual(running["boot_id"], lease.boot_id())
        self.assertEqual(got["argv"], ["--item", "pr-340"])
        self.assertEqual(got["env"], {"ORCH_LANE": "work", "ORCH_NODE": "gate",
                                      "ORCH_SUBJECT": "pr-340", "ORCH_VISIT": "5"})
        rec = self.rec()
        self.assertIsNone(rec["running"])
        self.assertEqual((rec["node"], rec["visit"]), ("gate", 5))
        logs = list((self.orch / "logs" / "nodes").rglob("gate-pr-340-*.log"))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].parent.name, time.strftime("%Y-%m-%d", time.gmtime()))
        self.assertIn("the node's output", logs[0].read_text())

    def test_a_script_that_overruns_its_timeout_is_killed_with_its_group_and_is_124(self):
        self.item("pr-340", node="fix", visit=4)
        os.environ["REAP_GRACE_S"] = "1"
        pidfile = self.tmp / "grandchild.pid"
        script = self.tmp / "slow.py"
        script.write_text(textwrap.dedent(f"""
            import subprocess, sys, time
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
            open({str(pidfile)!r}, "w").write(str(child.pid))
            time.sleep(120)
        """))
        self.addCleanup(self._kill_pidfile, pidfile)
        started = time.monotonic()
        out = self.tick("work", D("gate", script=str(script), args=[], timeout_s=1),
                        executor=runner.run_subprocess)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(out["steps"][0]["rc"], 124)
        self.assertEqual(out["steps"][0]["outcome"], "attempt")
        grandchild = int(pidfile.read_text())
        for _ in range(100):
            if lease.proc_start(grandchild) is None:
                break
            time.sleep(0.05)
        self.assertIsNone(lease.proc_start(grandchild), "the group was not killed")
        self.assertIsNone(self.rec()["running"])

    def test_a_script_node_holds_no_lock_of_the_runner_or_of_cron(self):
        """OP-9 for script nodes: whatever a node leaves running must not hold the cron lock."""
        self.item("pr-340", node="fix", visit=4)
        cron = self.orch / "locks" / "cron-woodwork-pipeline.lock"
        cron.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(cron, os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.set_inheritable(fd, True)
        probe = self.tmp / "fds.json"
        script = self.tmp / "node.py"
        script.write_text("import json, os, sys\nfds = {}\n"
                          "for n in os.listdir('/proc/self/fd'):\n"
                          "    try:\n        fds[n] = os.readlink('/proc/self/fd/' + n)\n"
                          "    except OSError:\n        pass\n"
                          "open(sys.argv[1], 'w').write(json.dumps(fds))\n")
        self.tick("work", D("gate", script=str(script), args=[str(probe)]),
                  executor=runner.run_subprocess, engine=self.engine(gate=lambda s: True))
        held = {n: t for n, t in json.loads(probe.read_text()).items() if "/locks/" in t}
        self.assertEqual(held, {}, "the node inherited a lock")

    def test_a_ctrl_c_stops_the_node_like_a_timeout(self):
        """RN-1: a tick typed by hand and interrupted (Ctrl-C reaches only the runner: the node
        runs in its own session) must not leave the node running unsupervised with its claim
        cleared - the next tick would start it again (reply.py: one finding answered twice). The
        interrupt stops the node's group the way a timeout does, and the claim goes only once the
        child is reaped."""
        self.item("pr-340", node="fix", visit=4)
        os.environ["REAP_GRACE_S"] = "2"
        pidfile = self.tmp / "node.pid"
        node = self.tmp / "slow-node.py"
        node.write_text(f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
                        "time.sleep(120)\n")
        self.addCleanup(self._kill_pidfile, pidfile)
        driver = self.tmp / "ctrl-c-driver.py"
        driver.write_text(CTRL_C_DRIVER)
        decision = D("gate", script=str(node), args=[])
        tick = subprocess.Popen([sys.executable, str(driver), str(ROOT / "tests"), str(BIN),
                                 json.dumps(decision)], start_new_session=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=dict(os.environ))
        self.addCleanup(self._kill, tick)
        for _ in range(400):
            if pidfile.exists() and pidfile.read_text() and (self.rec().get("running") or {}):
                break
            time.sleep(0.05)
        pid = int(pidfile.read_text())
        self.assertEqual(self.rec()["running"]["pid"], pid)
        os.killpg(tick.pid, signal.SIGINT)              # the job's group: the node is not in it
        tick.communicate(timeout=60)
        for _ in range(100):
            if lease.proc_start(pid) is None:
                break
            time.sleep(0.05)
        self.assertIsNone(lease.proc_start(pid), "the node runs on, unsupervised")
        self.assertIsNone(self.rec()["running"], "the child is reaped: its claim goes")
        self.assertEqual(self.rec()["next"]["node"], "gate", "W:next stays for B1")

    def test_the_claim_stays_while_an_interrupted_child_still_runs(self):
        """RN-1: W:running is cleared only once the child is reaped - an executor interrupted
        while its child lives leaves the claim, so no second copy starts."""
        self.item("pr-340", node="fix", visit=4)
        child = self.spawn(["sleep", "60"])

        def interrupted(argv, env, timeout_s, log_path, on_start):
            on_start(child.pid)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.tick("work", D("gate"), executor=interrupted)
        self.assertEqual(self.rec()["running"]["pid"], child.pid)
        self.assertIsNone(child.poll())

    @staticmethod
    def _kill_pidfile(pidfile: Path) -> None:
        with contextlib.suppress(Exception):
            pid = int(pidfile.read_text())
            if lease.proc_start(pid) is not None:
                os.kill(pid, signal.SIGKILL)

    def test_a_run_decided_before_a_human_moved_the_item_is_aborted(self):
        """RN-10 (set-next-no-cas): the decision saw visit 4, a human moved the item to visit 5:
        nothing runs and W:next is not written over the human's move."""
        self.item("pr-340", node="fix", visit=4)
        decision = D("gate")
        rec = self.rec()
        rec.update(node="brief", visit=5)
        st.write("work/pr-340", rec, "test:work.py move")
        out = self.tick("work", decision, executor=must_not_run)
        self.assertEqual(out["steps"][0]["outcome"], "aborted")
        self.assertIsNone(self.rec()["next"])

    def test_a_stopped_node_that_times_out_gets_its_term(self):
        """RN-10 (kill-group-no-cont): a node stopped when its timeout comes acts on the TERM
        only once continued: the group gets TERM then CONT, and the KILL only after the grace."""
        self.item("pr-340", node="fix", visit=4)
        os.environ["REAP_GRACE_S"] = "5"
        got = self.tmp / "got-term"
        script = self.tmp / "stops-itself.py"
        script.write_text(textwrap.dedent(f"""
            import os, signal, sys, time
            def term(*_):
                open({str(got)!r}, "w").write("TERM")
                sys.exit(0)
            signal.signal(signal.SIGTERM, term)
            os.kill(os.getpid(), signal.SIGSTOP)
            time.sleep(60)
        """))
        out = self.tick("work", D("gate", script=str(script), args=[], timeout_s=1),
                        executor=runner.run_subprocess)
        self.assertEqual(out["steps"][0]["rc"], 124)
        self.assertTrue(got.exists(), "the stopped node never acted on its TERM")

    def test_the_argv_follows_the_scripts_kind(self):
        self.item("pr-340", node="fix", visit=4)
        ex = Exec(1)
        self.tick("work", D("gate", script="/x/bin/gate.py", args=["--a"]), executor=ex)
        self.tick("work", D("gate", script="/x/bin/gate_e2e_queue.sh", args=["--b"]), executor=ex)
        self.tick("work", D("gate", script="bin/gate.py", args=[]), executor=ex)
        self.assertEqual(ex.calls[0]["argv"], [sys.executable, "/x/bin/gate.py", "--a"])
        self.assertEqual(ex.calls[1]["argv"], ["bash", "/x/bin/gate_e2e_queue.sh", "--b"])
        self.assertEqual(ex.calls[2]["argv"], [sys.executable, str(self.orch / "bin/gate.py")])
        self.assertEqual(ex.calls[0]["timeout_s"], 2400)

    def test_a_global_node_marks_no_item(self):
        self.item("pr-340", node="waiting", visit=1)
        before = self.rec()
        ex = Exec(0)
        out = self.tick("observe", D("triage"), executor=ex,
                        engine=self.engine(triage=lambda s: True))
        self.assertEqual(out["steps"][0]["outcome"], "done")
        self.assertEqual(self.rec(), before)
        self.assertEqual(ex.calls[0]["env"]["ORCH_SUBJECT"], "")
        self.assertIn("triage-global-", ex.calls[0]["log_path"].name)


# =========================================================================== agents (§6.6)

AGENT_ARGS = ["--lease", "{lease}", "--item", "pr-340", "--node", "fix", "--visit", "3",
              "--worktree", "/wt", "--branch", "fix/340-thing", "--brief", "/b.md",
              "--prompt", "/p.md", "--model", "prov/m1", "--timeout", "3600", "--nudges", "2",
              "--target-dir", "{target_dir}"]


class Spawn(Base):
    def setUp(self):
        super().setUp()
        os.environ["MODEL_FIX"] = "prov/m1"
        self.item("pr-340", node="brief", visit=2, round=self.round_())

    def spawner(self, pid=424242, fail=False):
        calls = []

        def spawn(argv, env, log_path):
            calls.append({"argv": list(argv), "env": dict(env), "log_path": Path(log_path),
                          "slot": st.read("slots/1"), "next": self.rec()["next"]})
            if fail:
                raise OSError("exec format error")
            return pid
        spawn.calls = calls
        return spawn

    def test_a_spawn_writes_next_takes_a_lease_and_detaches_the_wrapper(self):
        sp = self.spawner()
        out = self.tick("work", D("fix", "spawn", args=AGENT_ARGS, edge="E10 brief→fix",
                                  script=str(BIN / "agent_run.py")), spawner=sp)
        self.assertEqual(out["steps"][0]["outcome"], "spawned")
        call = sp.calls[0]
        self.assertEqual(call["next"], {"node": "fix", "edge": "E10 brief→fix", "run_visit": 3,
                                        "at": iso(NOW)})
        slot = call["slot"]
        self.assertEqual(slot["state"], "leased")
        self.assertEqual(slot["holder"], {"subject": "pr-340", "node": "fix", "visit": 3,
                                          "lane": "work", "kind": "agent"})
        self.assertEqual(slot["deadline"], iso(NOW + 12600), "max(timeout_s, (1+2)*3600+600)")
        lease_id = slot["lease"]
        target = str(self.orch / "targets" / "slot-1")
        want = [sys.executable, str(BIN / "agent_run.py")] + \
            [a.replace("{lease}", lease_id).replace("{target_dir}", target) for a in AGENT_ARGS]
        self.assertEqual(call["argv"], want)
        self.assertEqual(call["env"]["CARGO_TARGET_DIR"], target)
        self.assertEqual(call["log_path"], self.orch / "logs" / "agents" / f"{lease_id}.log")
        spawned = [h for h in self.history() if h["action"] == "runner:spawn"]
        self.assertEqual((spawned[-1]["lease"], spawned[-1]["pid"], spawned[-1]["slot"]),
                         (lease_id, 424242, 1))
        self.assertEqual(st.read("slots/1")["state"], "leased", "the runner never waits for it")
        self.assertIsNone(self.rec()["running"], "an agent is busy by its lease, not a marker")

    def test_a_longer_turn_budget_lengthens_the_deadline(self):
        os.environ["AGENT_TURN_TIMEOUT_S"] = "7200"
        sp = self.spawner()
        self.tick("work", D("fix", "spawn", args=AGENT_ARGS), spawner=sp)
        self.assertEqual(sp.calls[0]["slot"]["deadline"], iso(NOW + 3 * 7200 + 600))

    def test_no_slot_clears_next_and_stops_the_tick(self):
        lease.acquire("pr-341", "fix", 1, 3600, visit=1, now=NOW)
        out = self.tick("work", D("fix", "spawn", args=AGENT_ARGS), spawner=must_not_run)
        self.assertEqual(out["stopped"], "no-slot")
        self.assertEqual(out["steps"][0]["outcome"], "no-slot")
        self.assertIsNone(self.rec()["next"])
        self.assertEqual(self.attempts(), {})

    def test_a_spawn_that_cannot_run_backs_off_and_counts_no_attempt(self):
        """The ruling: a spawn that fails outright (the spawner raises OSError: the binary is
        missing, the exec failed) is "could not run" - the class of a never-bound lease. The
        lease is released and W:next cleared; a backoff on (node, subject), no attempt, and no
        rc 127 recorded."""
        out = self.tick("work", D("fix", "spawn", args=AGENT_ARGS), spawner=self.spawner(fail=True))
        step = out["steps"][0]
        self.assertEqual((step["outcome"], step["rc"]), ("backoff", None))
        slot = st.read("slots/1")
        self.assertEqual((slot["state"], slot["last"]["outcome"]), ("free", "spawn-failed"))
        rec = self.rec()
        self.assertIsNone(rec["next"])
        self.assertEqual(self.attempts(), {})
        self.assertEqual(sorted(self.backoff()), ["node:fix:pr-340"])
        self.assertEqual(self.backoff()["node:fix:pr-340"]["failures"], 1)
        self.assertNotEqual(rec["last_error"]["code"], 127)
        self.assertIn("could not be spawned", rec["last_error"]["message"])

    def test_the_wrapper_is_detached_in_its_own_session_and_its_log_appended(self):
        log = self.orch / "logs" / "agents" / "L1.log"
        log.parent.mkdir(parents=True)
        log.write_text("dispatch: an earlier line\n")
        out = self.tmp / "sid"
        pid = runner.spawn_detached(
            [sys.executable, "-c", f"import os; open({str(out)!r}, 'w').write(str(os.getsid(0)));"
                                   "print('wrapper line')"], dict(os.environ), log)
        for _ in range(200):
            if out.exists() and "wrapper line" in log.read_text():
                break
            time.sleep(0.05)
        self.assertEqual(int(out.read_text()), pid, "start_new_session: the wrapper leads it")
        text = log.read_text()
        self.assertTrue(text.startswith("dispatch: an earlier line\n"), "the log was truncated")
        self.assertIn("wrapper line", text)


    def test_the_wrapper_log_is_opened_with_o_append(self):
        """The wrapper's stdout and stderr share logs/agents/<lease>.log with the turns dispatch
        appends: without O_APPEND the wrapper's offset would overwrite dispatch's lines."""
        log = self.orch / "logs" / "agents" / "L2.log"
        pid = runner.spawn_detached([sys.executable, "-c", "import time; time.sleep(2)"],
                                    dict(os.environ), log)
        self.addCleanup(lambda: os.kill(pid, signal.SIGKILL)
                        if lease.proc_start(pid) is not None else None)
        flags = {}
        for fd in ("1", "2"):
            text = Path(f"/proc/{pid}/fdinfo/{fd}").read_text()
            flags[fd] = int(next(x for x in text.splitlines()
                                 if x.startswith("flags:")).split()[1], 8)
        self.assertTrue(all(f & os.O_APPEND for f in flags.values()), flags)
        self.assertEqual(os.readlink(f"/proc/{pid}/fd/1"), str(log))

    def test_a_spawned_wrapper_holds_no_lock_of_the_runner_or_of_cron(self):
        """OP-9: `flock -n` hands its lock fd to the tick; an agent that outlives the tick must not
        hold it (nor the lane and decision locks), or every later tick of the lane is skipped."""
        cron = self.orch / "locks" / "cron-woodwork-pipeline.lock"
        cron.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(cron, os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.set_inheritable(fd, True)        # what flock(1) leaves open in bash and the runner
        probe = self.tmp / "fds.json"
        agent = self.tmp / "agent.py"
        agent.write_text("import json, os, sys\n"
                         "fds = {}\n"
                         "for n in os.listdir('/proc/self/fd'):\n"
                         "    try:\n"
                         "        fds[n] = os.readlink('/proc/self/fd/' + n)\n"
                         "    except OSError:\n"
                         "        pass\n"
                         "open(sys.argv[1], 'w').write(json.dumps(fds))\n")
        self.tick("work", D("fix", "spawn", args=[str(probe)], script=str(agent)),
                  spawner=runner.spawn_detached)
        for _ in range(200):
            if probe.exists() and probe.read_text():
                break
            time.sleep(0.05)
        held = {n: t for n, t in json.loads(probe.read_text()).items() if "/locks/" in t}
        self.assertEqual(held, {}, "the wrapper inherited a lock")


# =========================================================================== manual (§6.9)

class Manual(Base):
    def manual(self, reason="MODEL_FIX is not set (D2)", instruction="Fix round 1 by hand"):
        return {"task_id": "ignored-the-runner-counts", "instruction": instruction,
                "reason": reason, "retry": 0}

    def test_a_manual_node_creates_one_task_parks_and_resumes_on_its_result(self):
        """M17, F14's runner half: one task per step, the item parked on its result, resumed by
        the consumption of what `work.py record` wrote."""
        wt = self.worktree()
        self.item("pr-340", node="brief", visit=2, worktree=str(wt), branch="develop",
                  round=self.round_(from_head=self.head(wt)), head=self.head(wt),
                  brief={"path": "briefs/work/pr-340/r1-fix.md", "at": iso(NOW), "inputs": {}})
        st.write("queue", [{"id": "cr-340-111", "kind": "coderabbit", "pr": 340, "status": "taken",
                            "taken_by": "pr-340", "note": ""}], "test:seed")
        decision = D("fix", "manual", manual=self.manual(), edge="E10 brief→fix")
        out = self.tick("work", decision)
        self.assertEqual(out["steps"][0]["outcome"], "manual")
        tid = rules.manual_task_id("fix", "pr-340", self.head(wt), 3)
        tasks = self.tasks("manual")
        self.assertEqual(list(tasks), [tid])
        t = tasks[tid]
        self.assertEqual((t["node"], t["subject"], t["visit"], t["sha"], t["retry"], t["status"]),
                         ("fix", "pr-340", 3, self.head(wt), 0, "new"))
        self.assertEqual((t["reason"], t["instruction"]), ("MODEL_FIX is not set (D2)",
                                                           "Fix round 1 by hand"))
        self.assertIn("python3 bin/work.py record pr-340 fix --status DONE", t["record"])
        self.assertIn("--task cr-340-111=", t["record"])
        self.assertEqual(t["brief"], "briefs/work/pr-340/r1-fix.md")
        rec = self.rec()
        self.assertEqual((rec["parked"]["reason"], rec["parked"]["wake_on"], rec["parked"]["task"],
                          rec["parked"]["node"]), ("manual:fix", "result", tid, "fix"))
        self.assertEqual(rec["manual"]["fix"]["task"], tid)
        self.assertEqual(rec["manual"]["fix"]["visit"], 3)
        self.assertEqual(rec["next"]["node"], "fix")
        self.tick("work", D("fix", "manual", manual=self.manual()))
        self.assertEqual(len(self.tasks("manual")), 1, "a second decision made a second task")
        # the human: a commit, a work tick in between (B2), then the record
        new_head = self.commit(wt)
        self.tick("work")
        self.assertEqual(self.rec()["head"], new_head, "the tick re-measured the human's commit")
        proc = subprocess.run([sys.executable, str(WORK_PY), "record", "pr-340", "fix",
                               "--status", "DONE", "--task", "cr-340-111=fixed"],
                              capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.tick("work")
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"]), ("fix", 3))
        self.assertIsNone(rec["parked"])
        self.assertNotIn("fix", rec["manual"])
        self.assertIsNone(rec["next"])
        self.assertEqual((rec["results"]["fix"]["kind"], rec["results"]["fix"]["visit"],
                          rec["results"]["fix"]["status"]), ("manual", 3, "DONE"))
        self.assertEqual(rec["round"]["outcomes"]["cr-340-111"]["outcome"], "fixed")
        self.assertEqual(self.tasks("manual")[tid]["status"], "done")
        self.assertEqual(st.list_names("results/"), [])

    def test_a_refused_manual_result_keeps_the_task_open_and_says_why(self):
        """B2: refused at consumption (the item changed after the record): the task stays open
        with the reason, the item stays parked, no attempt."""
        tid = "man-fix-pr-340-c1418e0-v3"
        park = {"reason": "manual:fix", "node": "fix", "since": iso(NOW), "wake_on": "result",
                "task": tid, "detail": None}
        self.item("pr-340", node="brief", visit=2, round=self.round_(), parked=park,
                  manual={"fix": {"task": tid, "sha": H0, "visit": 3, "at": iso(NOW)}})
        st.write("queue", [{"id": tid, "kind": "manual", "node": "fix", "subject": "pr-340",
                            "visit": 3, "status": "new", "note": ""}], "test:seed")
        self.result("M20261201T115000-pr-340-fix-0a0a", kind="manual", head=H0, progress=False,
                    task=tid, session=None)
        runner.consume_results(NOW, engine=self.engine())
        archived = st.read("archive/results/M20261201T115000-pr-340-fix-0a0a")
        self.assertTrue(archived["refused"].startswith("no progress"), archived["refused"])
        self.assertEqual(archived["consumed_at"], iso(NOW))
        t = self.tasks("manual")[tid]
        self.assertEqual(t["status"], "new")
        self.assertTrue(t["note"].startswith("refused: no progress"), t["note"])
        rec = self.rec()
        self.assertEqual(rec["parked"], park)
        self.assertTrue(rec["last_error"]["message"].startswith("no progress"))
        self.assertEqual(self.attempts(), {})
        self.assertEqual(rec["results"], {})

    def test_a_cooling_provider_yields_one_live_task_and_withdraws_it_once(self):
        """M7: manual while the provider cools; withdrawn once it settled; a new failure makes a
        new task with its own id, never a dismissed one."""
        os.environ["MODEL_FIX"] = "prov/m1"
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        st.write("backoff", {"provider:prov/m1": {"failures": 3, "until": iso(NOW + 100),
                                                  "escalated": False}}, "test:seed")
        cooling = self.manual(reason="provider cooling (D2)")
        self.tick("work", D("fix", "manual", manual=cooling))
        tid = rules.manual_task_id("fix", "pr-340", H0, 3)
        self.assertEqual(self.rec()["parked"]["wake_on"], "cooldown")
        self.clock.t = NOW + 50
        self.tick("work")
        self.assertEqual(self.tasks("manual")[tid]["status"], "new", "still cooling: kept")
        self.clock.t = NOW + 100 + 60          # until + BACKOFF_BASE_S
        self.tick("work")
        t = self.tasks("manual")[tid]
        self.assertEqual((t["status"], t["note"]),
                         ("dismissed", "the node runs automatically again"))
        rec = self.rec()
        self.assertIsNone(rec["parked"])
        self.assertNotIn("fix", rec["manual"])
        self.assertIsNone(rec["next"])
        self.assertEqual(self.withdrawals(), 1)
        self.clock.t = NOW + 200
        self.tick("work")
        self.assertEqual(self.withdrawals(), 1, "withdrawn once")
        st.write("backoff", {"provider:prov/m1": {"failures": 4, "until": iso(NOW + 900),
                                                  "escalated": False}}, "test:seed")
        self.tick("work", D("fix", "manual", manual=cooling))
        live = [t for t in self.tasks("manual").values() if t["status"] in ("new", "taken")]
        self.assertEqual([t["id"] for t in live], [tid + "-r1"], "one live task, a new id")

    def test_a_withdrawal_never_clears_a_humans_park(self):
        """RN-10 (withdraw-human-park): the manual task is withdrawn (the provider settled), but
        a park a human put on the item meanwhile stays."""
        os.environ["MODEL_FIX"] = "prov/m1"
        # the task's own park, taken over by a human (wake_on human, or one M6 calls human)
        for n, wake in enumerate(("human", "hold-it")):
            with self.subTest(wake_on=wake):
                key = f"pr-{340 + n}"
                tid = rules.manual_task_id("fix", key, H0, 3)
                park = {"reason": "manual:fix", "node": "fix", "since": iso(NOW),
                        "wake_on": wake, "task": tid, "detail": "mine now"}
                self.item(key, node="brief", visit=2, round=self.round_(), parked=park,
                          manual={"fix": {"task": tid, "sha": H0, "visit": 3, "at": iso(NOW)}})
                st.write("queue", [{"id": tid, "kind": "manual", "node": "fix", "subject": key,
                                    "visit": 3, "status": "new", "note": ""}], "test:seed")
                self.tick("work")
                self.assertEqual(self.tasks()[tid]["status"], "new",
                                 "§6.9: never withdrawn while its item is human-parked")
                self.assertEqual(self.rec(key)["parked"], park)

    def test_a_recorded_answer_is_never_overwritten(self):
        """RN-10 (ask-record-overwritten): a new manual ask at a visit whose question was
        answered keeps the answer."""
        self.item("pr-340", node="fix", visit=3)
        answered = {"id": "ask-pr-340-v4", "kind": "question", "subject": "pr-340",
                    "node": "fix", "visit": 4, "source": "agent", "question": "q",
                    "answer": "yes", "answer_at": iso(NOW - 60), "consumed_at": None,
                    "task": "man-ask-pr-340-c1418e0-v4"}
        st.write("answers", {"ask-pr-340-v4": answered}, "test:seed")
        st.write("queue", [{"id": "man-ask-pr-340-c1418e0-v4", "kind": "manual", "node": "ask",
                            "subject": "pr-340", "visit": 4, "status": "done", "note": ""}],
                 "test:seed")
        decision = D("ask", "manual", manual=self.manual("modo manual (D3)", "Answer"))
        decision["question"] = {"source": "agent", "about": None, "question": "q again"}
        self.tick("work", decision)
        self.assertEqual(st.read("answers")["ask-pr-340-v4"], answered)

    def test_a_task_of_visit_30_is_no_retry_of_visit_3(self):
        """RN-10 (manual-retry-prefix), v2.2 §6.9 step 4: k counts the ids that ARE the base or
        <base>-r<j>; -v30 merely starts with -v3."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        base = rules.manual_task_id("fix", "pr-340", H0, 3)
        st.write("queue", [{"id": base + "0", "kind": "manual", "node": "fix",
                            "subject": "pr-340", "visit": 30, "status": "done", "note": ""}],
                 "test:seed")
        self.tick("work", D("fix", "manual", manual=self.manual()))
        self.assertIn(base, self.tasks("manual"))

    def test_a_taken_task_is_never_withdrawn(self):
        os.environ["MODEL_FIX"] = "prov/m1"
        tid = rules.manual_task_id("fix", "pr-340", H0, 3)
        self.item("pr-340", node="brief", visit=2, round=self.round_(),
                  parked={"reason": "manual:fix", "node": "fix", "wake_on": "result",
                          "task": tid, "since": iso(NOW), "detail": None})
        st.write("queue", [{"id": tid, "kind": "manual", "node": "fix", "subject": "pr-340",
                            "visit": 3, "status": "taken", "taken_by": "humano", "note": ""}],
                 "test:seed")
        self.tick("work")
        self.assertEqual(self.tasks()[tid]["status"], "taken")
        self.assertIsNotNone(self.rec()["parked"])

    def test_a_closed_task_never_blocks_a_new_one_and_another_visit_supersedes(self):
        """B2, M7: the id carries -r<k> when closed tasks hold the base id; an open task of
        another visit is superseded."""
        self.item("pr-340", node="brief", visit=4, round=self.round_())
        base = rules.manual_task_id("fix", "pr-340", H0, 5)
        old = rules.manual_task_id("fix", "pr-340", H0, 3)
        st.write("queue", [
            {"id": base, "kind": "manual", "node": "fix", "subject": "pr-340", "visit": 5,
             "status": "dismissed", "note": "withdrawn"},
            {"id": old, "kind": "manual", "node": "fix", "subject": "pr-340", "visit": 3,
             "status": "new", "note": ""}], "test:seed")
        self.tick("work", D("fix", "manual", manual=self.manual()))
        tasks = self.tasks("manual")
        self.assertIn(base + "-r1", tasks)
        self.assertEqual(tasks[base + "-r1"]["retry"], 1)
        self.assertEqual((tasks[old]["status"], tasks[old]["note"]),
                         ("dismissed", f"superseded by {base}-r1"))

    def test_a_claim_task_whose_issue_is_no_longer_picked_is_withdrawn(self):
        """RN-6: select now picks #381: the `new` claim task of #380 is withdrawn; a claim a
        human took is theirs."""
        st.write("selection", {"schema": 1, "pick": {"kind": "issue", "issue": 381}},
                 "test:seed")
        st.write("queue", [
            {"id": "man-claim-issue-380-none-v0", "kind": "manual", "node": "claim",
             "subject": "issue-380", "visit": 0, "issue": 380, "status": "new", "note": ""},
            {"id": "man-claim-issue-379-none-v0", "kind": "manual", "node": "claim",
             "subject": "issue-379", "visit": 0, "issue": 379, "status": "taken",
             "taken_by": "humano", "note": ""},
            {"id": "man-claim-issue-381-none-v0", "kind": "manual", "node": "claim",
             "subject": "issue-381", "visit": 0, "issue": 381, "status": "new", "note": ""}],
            "test:seed")
        self.tick("work")
        t = self.tasks("manual")
        self.assertEqual((t["man-claim-issue-380-none-v0"]["status"],
                          t["man-claim-issue-379-none-v0"]["status"],
                          t["man-claim-issue-381-none-v0"]["status"]),
                         ("dismissed", "taken", "new"))
        self.assertIn("#381", t["man-claim-issue-380-none-v0"]["note"])

    def claim_task(self, issue: int, status: str = "new") -> dict:
        return {"id": f"man-claim-issue-{issue}-none-v0", "kind": "manual", "node": "claim",
                "subject": f"issue-{issue}", "visit": 0, "issue": issue, "status": status,
                "note": "", **({"taken_by": "humano"} if status == "taken" else {})}

    def test_a_claim_task_is_never_withdrawn_mid_claim(self):
        """REG-4 (the coordinator's ruling): a human mid-claim is never interrupted - a `new`
        claim task whose issue select no longer picks is withdrawn only when no fix/<N>-* branch
        exists locally or in the fork (adopt's issues.json and prs.json, read before the
        transaction); while they cannot be read, nothing is withdrawn."""
        st.write("selection", {"schema": 1, "pick": {"kind": "issue", "issue": 381}},
                 "test:seed")
        st.write("issues", {
            "380": {"number": 380, "claim": {"kind": "branch", "pr": None,
                                             "branch": "fix/380-thing"}},
            "379": {"number": 379, "claim": {"kind": "none", "pr": None, "branch": None}},
            "378": {"number": 378, "claim": {"kind": "none", "pr": None, "branch": None}}},
            "test:adopt")
        st.write("prs", {"412": {"number": 412, "head": "fix/379-other", "state": "open"}},
                 "test:adopt")
        st.write("queue", [self.claim_task(n) for n in (380, 379, 378)], "test:seed")
        self.tick("work")
        t = self.tasks("manual")
        self.assertEqual([t[f"man-claim-issue-{n}-none-v0"]["status"] for n in (380, 379, 378)],
                         ["new", "new", "dismissed"])
        st.update("queue", lambda q: q + [self.claim_task(377)], "test:seed")
        (self.orch / "state" / "issues.json").write_text("{torn")
        self.tick("work")
        self.assertEqual(self.tasks("manual")["man-claim-issue-377-none-v0"]["status"], "new")

    def test_a_taken_claim_task_is_never_withdrawn(self):
        """§6.9: a taken task is never withdrawn - the claim withdrawal (RN-6) included."""
        st.write("selection", {"schema": 1, "pick": {"kind": "issue", "issue": 381}},
                 "test:seed")
        st.write("queue", [self.claim_task(380, "taken")], "test:seed")
        self.tick("work")
        self.assertEqual(self.tasks("manual")["man-claim-issue-380-none-v0"]["status"], "taken")

    def test_a_claim_task_is_global_and_carries_the_issue(self):
        st.write("selection", {"schema": 1, "pick": {"kind": "issue", "issue": 380}},
                 "test:seed")
        out = self.tick("work", D("claim", "manual", "issue-380",
                                  manual=self.manual("modo manual (D3)", "Claim issue #380")))
        self.assertEqual(out["steps"][0]["outcome"], "manual")
        t = self.tasks("manual")["man-claim-issue-380-none-v0"]
        self.assertEqual((t["node"], t["subject"], t["visit"], t["sha"], t["issue"], t["pr"]),
                         ("claim", "issue-380", 0, None, 380, None))
        self.assertIn("work.py claim --issue 380", t["record"])
        self.assertEqual(st.list_names("work/"), [], "the claim has no item yet")

    def test_an_answer_is_consumed_once(self):
        """F52: ask's question is recorded from a BLOCKED result; the answer wakes the item and
        its advance is taken once; a later question is a new record the old answer does not
        answer."""
        lid = "L20261201T110000-pr-340-fix-beef"
        self.item("pr-340", node="fix", visit=3, round=self.round_(),
                  results={"fix": {"lease": lid, "kind": "agent", "visit": 3,
                                   "status": "BLOCKED", "exit": 1,
                                   "file": f"state/archive/results/{lid}.json"}})
        self.result(lid, status="BLOCKED", status_line="status: BLOCKED", exit=1, tasks={})
        with st.transaction("test:archive") as tx:
            tx.archive(f"results/{lid}", "results")
        asked = D("ask", "manual", manual=self.manual("modo manual (D3)", "Answer"),
                  edge="E12 fix→ask")
        asked["question"] = {"source": "agent", "about": None,
                             "question": f"the fix step of pr-340 answered BLOCKED at visit 3 "
                                         f"(result state/archive/results/{lid}.json): what "
                                         "should it do?"}
        self.tick("work", asked)
        record = st.read("answers")["ask-pr-340-v4"]
        self.assertEqual((record["source"], record["node"], record["visit"], record["answer"]),
                         ("agent", "fix", 4, None))
        self.assertEqual(record["question"], asked["question"]["question"])
        self.assertEqual(record["question_sha256"],
                         hashlib.sha256(record["question"].encode()).hexdigest())
        tid = record["task"]
        self.assertEqual(self.rec()["parked"]["wake_on"], "answer")
        self.assertIn("work.py answer pr-340", self.tasks("manual")[tid]["record"])
        proc = subprocess.run([sys.executable, str(WORK_PY), "answer", "pr-340", "--text", "yes"],
                              capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.tick("work", D("ask", "advance", edge="E12 fix→ask"))
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"], rec["parked"]), ("ask", 4, None))
        self.tick("work", D("ask", "advance", edge="E12 fix→ask", visit=3))
        self.assertEqual(self.rec()["visit"], 4, "the advance into ask was taken twice")
        self.item("pr-340", node="fix", visit=6, round=self.round_(),
                  results={"fix": {"lease": lid, "kind": "agent", "visit": 6, "status": "BLOCKED",
                                   "file": f"state/archive/results/{lid}.json"}})
        again = D("ask", "manual", manual=self.manual("modo manual (D3)", "Answer"))
        again["question"] = dict(asked["question"], question="BLOCKED again at visit 6")
        self.tick("work", again)
        answers = st.read("answers")
        self.assertEqual(answers["ask-pr-340-v4"]["answer"], "yes")
        self.assertIsNone(answers["ask-pr-340-v7"]["answer"], "an old answer answered anew")

    def test_ask_records_the_question_the_engine_rendered(self):
        """The engine computes what ask asks ({question}, §5.5) and puts it in the decision;
        the record says the same thing as the manual task's instruction."""
        self.item("pr-340", node="waiting", visit=1)
        q = {"source": "issue-body", "about": {"334": "new-sha"},
             "question": "the body of issue #334 changed after PR #340 was published: ..."}
        d = D("ask", "manual", manual=self.manual("modo manual (D3)", "Answer: " + q["question"]),
              edge="E4 *→ask")
        d["question"] = q
        self.tick("work", d)
        r = st.read("answers")["ask-pr-340-v2"]
        self.assertEqual((r["source"], r["about"], r["question"], r["node"]),
                         ("issue-body", {"334": "new-sha"}, q["question"], "waiting"))

    def test_the_ask_instruction_never_doubles_a_stop(self):
        """Cosmetic (qa-integration): ask's template ends `{question}` with a full stop and the
        question ends with its own: the task reads "…do? Then: …", never "do?. Then: …"."""
        self.item("pr-340", node="fix", visit=3)
        rendered = ('Answer the question of pr-340 (agent): what should it do?. Then: python3 '
                    'bin/work.py answer pr-340 --text "…"')
        d = D("ask", "manual", manual=self.manual("modo manual (D3)", rendered))
        d["question"] = {"source": "agent", "about": None, "question": "what should it do?"}
        self.tick("work", d)
        (task,) = self.tasks("manual").values()
        self.assertEqual(task["instruction"], 'Answer the question of pr-340 (agent): what should '
                                              'it do? Then: python3 bin/work.py answer pr-340 '
                                              '--text "…"')
        for text, tidy in (("keep it?. Then: x", "keep it? Then: x"), ("now!. Then", "now! Then"),
                           ("Do not push.. Then: x", "Do not push. Then: x"), ("asked?.", "asked?"),
                           ("wait... Then", "wait... Then"), ("v1.2. Then", "v1.2. Then"),
                           ("Do not push. Then: x", "Do not push. Then: x")):
            self.assertEqual(runner.tidy_stops(text), tidy)

    def test_an_ask_without_the_engines_question_still_gets_a_record_to_answer(self):
        self.item("pr-340", node="waiting", visit=1)
        self.tick("work", D("ask", "manual", manual=self.manual("modo manual (D3)", "Answer")))
        r = st.read("answers")["ask-pr-340-v2"]
        self.assertEqual((r["answer"], r["source"]), (None, None))
        self.assertIn("instruction", r["question"])
        self.assertEqual(self.rec()["parked"]["wake_on"], "answer")


# =========================================================================== escalation (§6.10)

class Escalate(Base):
    def test_a_second_escalation_at_one_visit_is_n2(self):
        """M8: question ids never collide: n counts the questions of (subject, node, visit)."""
        self.item("pr-340", node="fix", visit=4)
        self.tick("work", D("gate"), executor=Exec(2))
        proc = subprocess.run([sys.executable, str(WORK_PY), "resume", "pr-340"],
                              capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.tasks("question")["q-pr-340-gate-v4-n1"]["status"], "done")
        self.tick("work", D("gate"), executor=Exec(2))
        qs = self.tasks("question")
        self.assertEqual(sorted(qs), ["q-pr-340-gate-v4-n1", "q-pr-340-gate-v4-n2"])
        self.assertEqual(self.rec()["parked"]["task"], "q-pr-340-gate-v4-n2")

    def test_a_global_node_never_parks_and_raises_one_question(self):
        """Minor 25: one question while it is open; the node goes on at BACKOFF_CAP_S."""
        for _ in range(3):
            out = self.tick("observe", D("adopt"), executor=Exec(1))
        self.assertEqual(out["steps"][0]["outcome"], "escalated")
        self.assertEqual(list(self.tasks("question")), ["q-adopt-n1"])
        q = self.tasks("question")["q-adopt-n1"]
        self.assertEqual((q["subject"], q["node"]), (None, "adopt"))
        self.assertEqual(q["resume"], "python3 bin/work.py resume --node adopt")
        self.assertEqual(st.list_names("work/"), [], "a global node parks nothing")
        self.assertEqual(self.attempts()["adopt:-"]["retry_after"], iso(NOW + 3600),
                         "observation goes on, at BACKOFF_CAP_S")
        self.tick("observe", D("adopt"), executor=Exec(1))
        self.assertEqual(list(self.tasks("question")), ["q-adopt-n1"], "not again while open")
        queue = self.queue()
        queue[0]["status"] = "done"
        st.write("queue", queue, "test:close")
        self.tick("observe", D("adopt"), executor=Exec(1))
        self.assertEqual(sorted(self.tasks("question")), ["q-adopt-n1", "q-adopt-n2"])

    def test_a_global_backoff_escalation_goes_on_at_the_cap(self):
        st.write("backoff", {"node:snapshot:-": {"failures": 11}, "github": {"failures": 11}},
                 "test:seed")
        out = self.tick("observe", D("snapshot"), executor=Exec(6))
        self.assertEqual(out["steps"][0]["outcome"], "escalated")
        b = self.backoff()["node:snapshot:-"]
        self.assertEqual((b["failures"], b["escalated"], b["until"]), (12, False, iso(NOW + 3600)))
        self.assertFalse(self.backoff()["github"].get("escalated"))
        self.assertEqual(list(self.tasks("question")), ["q-snapshot-n1"])

    def test_an_escalation_decided_before_a_human_moved_the_item_is_aborted(self):
        """RN-10 (escalate-cas-removed)."""
        self.item("pr-340", node="gate", visit=6)
        decision = D("publish-update", "escalate", why="stalled: tree_clean is False")
        rec = self.rec()
        rec.update(node="brief", visit=7)
        st.write("work/pr-340", rec, "test:work.py move")
        out = self.tick("work", decision)
        self.assertEqual(out["steps"][0]["outcome"], "aborted")
        self.assertEqual(self.tasks("question"), {})
        self.assertIsNone(self.rec()["parked"])

    def test_an_escalation_keeps_a_humans_park(self):
        """RN-10 (escalate-overwrites-human-park): a human parked the item; the question is
        added, the human's park stays theirs."""
        for n, wake in enumerate(("human", "hold-it")):     # M6: an unknown wake_on is human
            with self.subTest(wake_on=wake):
                key = f"pr-{340 + n}"
                park = {"reason": "humano", "node": None, "since": iso(NOW), "wake_on": wake,
                        "task": None, "detail": "mine"}
                self.item(key, node="fix", visit=4, parked=park)
                self.tick("work", D("gate", subject=key), executor=Exec(2))
                self.assertEqual(self.rec(key)["parked"], park)
                self.assertEqual(len([t for t in self.tasks("question").values()
                                      if t["subject"] == key]), 1)

    def test_a_capacity_wait_parks_on_capacity_and_its_question_closes_when_it_proceeds(self):
        """REG-3 (the coordinator's ruling, with the engine and the tech lead): a capacity wait
        that stalls (M-4: the engine marks its escalation capacity) is no human's problem -
        the item is parked {reason: capacity, wake_on: capacity}, with the one question that
        names the holder. When the engine reports it `woken` (the capacity is free), the runner
        unparks it, its question is done ("capacity freed") and its stall clock restarts
        (stall_from = now, stall_visit cleared: the ruling makes the wake stall_from's second
        writer), so a new wait escalates again later, once per visit."""
        holder = "man-fix-pr-340-aaaaaaa-v3"
        self.item("pr-341", node="brief", visit=2, round=self.round_(),
                  node_since=iso(NOW - 3600))
        d = D("fix", "escalate", "pr-341",
              why=f"pr-341 at brief (visit 2): E10 brief→fix holds [round_open=True]; stalled: "
                  f"no manual slot (MANUAL_SLOTS) since {iso(NOW - 3600)}: held by {holder}")
        d.update(stall=True, capacity=True)          # the engine's mark (Considered.capacity)
        out = self.tick("work", d)
        self.assertEqual(out["steps"][0]["outcome"], "escalated")
        rec = self.rec("pr-341")
        parked = rec["parked"]
        self.assertEqual((parked["reason"], parked["wake_on"], rec["stall_visit"]),
                         ("capacity", "capacity", 2))
        self.assertFalse(runner._human_park(parked), "capacity is no human's park")
        (qid,) = self.tasks("question")
        self.assertEqual(parked["task"], qid)
        self.assertIn(holder, self.tasks("question")[qid]["reason"])
        woken = dict(nothing(), woken=[{"subject": "pr-341", "node": "fix", "task": qid,
                                        "since": parked["since"],
                                        "why": "a manual slot is free (0/1 open)"}])
        self.tick("work", woken)
        q = self.tasks("question")[qid]
        self.assertEqual((q["status"], q["note"]), ("done", "capacity freed"))
        rec = self.rec("pr-341")
        self.assertEqual((rec["parked"], rec["stall_visit"], rec["stall_from"]),
                         (None, None, iso(NOW)))
        self.tick("work", woken)                 # recorded once: the park is gone
        self.assertEqual(self.tasks("question")[qid]["note"], "capacity freed")

    def test_a_wake_never_ends_a_park_the_engine_did_not_name(self):
        """The wake is a compare-and-set on the park: a human who parked the item meanwhile, or
        a capacity park of another question, is left exactly as it is."""
        human = {"reason": "humano", "node": None, "since": iso(NOW), "wake_on": "human",
                 "task": None, "detail": "mine"}
        other = {"reason": "capacity", "node": "fix", "since": iso(NOW), "wake_on": "capacity",
                 "task": "q-pr-342-fix-v2-n2", "detail": "a later wait"}
        for key, park in (("pr-341", human), ("pr-342", other)):
            with self.subTest(park=park["wake_on"]):
                self.item(key, node="brief", visit=2, round=self.round_(), parked=park,
                          stall_visit=2)
                before = self.rec(key)
                self.tick("work", dict(nothing(), woken=[{"subject": key, "node": "fix",
                                                          "task": f"q-{key}-fix-v2-n1",
                                                          "why": "free"}]))
                self.assertEqual(self.rec(key), before)

    def test_an_item_that_proceeds_while_parked_on_capacity_closes_its_question(self):
        """When it proceeds by another way (an advance), the capacity question is done too."""
        self.item("pr-342", node="brief", visit=2, round=self.round_())
        d = D("fix", "escalate", "pr-342", why="stalled: no free slot (SLOTS): held by L1")
        d.update(stall=True, capacity=True)
        self.tick("work", d)
        (qid,) = self.tasks("question")
        self.tick("work", D("fix", "advance", "pr-342"))
        q = self.tasks("question")[qid]
        self.assertEqual((q["status"], q["note"]), ("done", "capacity freed"))
        self.assertIsNone(self.rec("pr-342")["parked"])

    def test_a_stall_escalation_records_the_visit_and_a_rounds_one_does_not(self):
        """B7: a stall escalates once per visit (stall_visit); rounds_exhausted is not a stall."""
        self.item("pr-340", node="gate", visit=6)
        self.tick("work", D("publish-update", "escalate",
                            why="stalled: tree_clean is False since 2026-12-01T11:00:00Z"))
        rec = self.rec()
        self.assertEqual(rec["stall_visit"], 6)
        self.assertEqual(rec["parked"]["reason"], "escalated:publish-update")
        self.assertIn("stalled", self.tasks("question")["q-pr-340-publish-update-v6-n1"]["reason"])
        self.item("pr-341", node="brief", visit=3)
        self.tick("work", D("fix", "escalate", "pr-341", why="rounds exhausted: fix 3/3"))
        self.assertIsNone(self.rec("pr-341")["stall_visit"])
        self.assertEqual(self.rec("pr-341")["parked"]["wake_on"], "human")


# =========================================================================== consuming (§6.7)

class Consume(Base):
    LID = "L20261201T113000-pr-340-fix-7f3a"

    def setUp(self):
        super().setUp()
        self.item("pr-340", node="brief", visit=2, round=self.round_(),
                  next={"node": "fix", "edge": "E10 brief→fix", "run_visit": 3,
                        "at": iso(NOW - 900)})
        self.held = lease.acquire("pr-340", "fix", 1, 3600, visit=3, now=NOW - 900)
        self.LID = self.held["lease"]

    def test_an_accepted_result_is_recorded_released_archived_and_advanced(self):
        st.write("backoff", {"provider:prov/m1": {"failures": 2}, "node:fix:pr-340":
                             {"failures": 1}}, "test:seed")
        st.write("attempts", {"fix:pr-340": {"count": 1}}, "test:seed")
        self.result(self.LID)
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(done[0]["outcome"], "advanced")
        rec = self.rec()
        r = rec["results"]["fix"]
        self.assertEqual((r["lease"], r["kind"], r["visit"], r["status"], r["exit"], r["head"],
                          r["tree"], r["progress"], r["dirty"], r["at"], r["error"]),
                         (self.LID, "agent", 3, "DONE", 0, H1, T1, True, False, iso(NOW), None))
        self.assertEqual(r["file"], f"state/archive/results/{self.LID}.json")
        self.assertEqual(rec["round"]["outcomes"]["cr-340-111"],
                         {"outcome": "fixed", "note": "handled", "by": "agent"})
        self.assertEqual((rec["node"], rec["visit"], rec["next"]), ("fix", 3, None))
        self.assertEqual(st.read("slots/1")["state"], "free", "the lease a slot still held")
        self.assertEqual(st.list_names("results/"), [])
        archived = st.read(f"archive/results/{self.LID}")
        self.assertEqual(archived["consumed_at"], iso(NOW))
        self.assertEqual(self.attempts(), {})
        self.assertEqual(self.backoff(), {}, "a DONE result with the model ends its backoff")
        lines = [h for h in self.history() if h.get("tx") and h["action"].startswith("runner:")]
        self.assertEqual(len({h["tx"] for h in lines}), 1, "consumption and advance: one tx")

    def test_only_the_rounds_tasks_are_taken_as_outcomes(self):
        self.result(self.LID, tasks={"cr-340-111": {"outcome": "dismissed", "note": "dup"},
                                     "cr-999-1": {"outcome": "fixed", "note": ""}})
        runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(set(self.rec()["round"]["outcomes"]), {"cr-340-111"})

    def test_a_dirty_done_escalates_at_once_without_an_attempt(self):
        """B7: a DONE with uncommitted changes is refused, and only a human can clean it."""
        self.result(self.LID, dirty=True)
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(done[0]["outcome"], "escalated")
        archived = st.read(f"archive/results/{self.LID}")
        self.assertTrue(archived["refused"].startswith("dirty"))
        q = self.tasks("question")["q-pr-340-fix-v2-n1"]
        self.assertIn("commit, stash or discard", q["reason"])
        self.assertIn("work.py resume", q["reason"])
        rec = self.rec()
        self.assertEqual((rec["parked"]["wake_on"], rec["node"]), ("human", "brief"))
        self.assertEqual(self.attempts(), {})
        self.assertEqual(rec["results"], {})

    def test_a_result_of_a_closed_item_is_archived_not_applied(self):
        """M16: a closed item never moves and none of its results is applied."""
        rec = self.rec()
        rec["closed"] = {"at": iso(NOW - 60), "outcome": "merged", "by": "close", "note": ""}
        st.write("work/pr-340", rec, "test:close")
        self.result(self.LID)
        runner.consume_results(NOW, engine=self.engine())
        after = self.rec()
        self.assertEqual(after, rec)
        self.assertEqual(st.read(f"archive/results/{self.LID}")["consumed_at"], iso(NOW))
        self.assertEqual(st.list_names("results/"), [])

    def test_an_exit_6_result_backs_off_and_counts_no_attempt(self):
        self.result(self.LID, exit=6, status=None, error_kind="timeout", error="turn timeout")
        done = runner.consume_results(NOW, engine=self.engine(), rng=random.Random(7))
        self.assertEqual(done[0]["outcome"], "backoff")
        b = self.backoff()
        self.assertEqual(b["node:fix:pr-340"]["failures"], 1)
        self.assertNotIn("provider:prov/m1", b, "a timeout is not the provider's")
        self.assertEqual(self.attempts(), {})
        self.assertEqual(self.rec()["results"], {})
        self.assertEqual(self.rec()["node"], "brief")
        lid2 = "L20261201T113500-pr-340-fix-0002"
        self.result(lid2, exit=6, status=None, error_kind="provider", error="429")
        runner.consume_results(NOW, engine=self.engine(), rng=random.Random(7))
        b = self.backoff()
        self.assertEqual(b["provider:prov/m1"]["failures"], 1)
        self.assertEqual(b["node:fix:pr-340"]["failures"], 2)

    def test_an_agent_error_backs_off_the_node_not_the_provider(self):
        """v2.2, AG-3: only error_kind provider grows B:provider:<model>; agent-error is the
        node's backoff alone."""
        self.result(self.LID, exit=6, status=None, error_kind="agent-error",
                    error="APIError: something the agent said")
        done = runner.consume_results(NOW, engine=self.engine(), rng=random.Random(7))
        self.assertEqual(done[0]["outcome"], "backoff")
        self.assertEqual(set(self.backoff()), {"node:fix:pr-340"})
        self.assertEqual(self.attempts(), {})

    def test_a_stale_visit_counts_nothing_and_no_progress_counts_an_attempt(self):
        self.result(self.LID, visit=9)
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(done[0]["outcome"], "refused")
        self.assertTrue(st.read(f"archive/results/{self.LID}")["refused"].startswith("visit 9"))
        self.assertEqual(self.attempts(), {})
        lid2 = "L20261201T113500-pr-340-fix-0002"
        self.result(lid2, head=H0, progress=False)
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(done[0]["outcome"], "attempt")
        self.assertEqual(self.attempts()["fix:pr-340"]["count"], 1)
        self.assertEqual(self.rec()["node"], "brief")

    def test_a_blocked_result_is_an_outcome(self):
        self.result(self.LID, status="BLOCKED", exit=1, status_line="status: BLOCKED", tasks={})
        runner.consume_results(NOW, engine=self.engine())
        rec = self.rec()
        self.assertEqual((rec["node"], rec["results"]["fix"]["status"]), ("fix", "BLOCKED"))

    def test_a_holder_mismatch_result_escalates_at_once(self):
        """v2.2 (round-2 note 7): agent_run's exit 2 - the lease is held for another item, so the
        result is written under the HOLDER's item and nothing ran: escalate at once, no attempt."""
        self.result(self.LID, exit=2, status=None,
                    error="the lease is held for pr-340/fix visit 3, not pr-341/fix visit 3")
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(done[0]["outcome"], "escalated")
        self.assertEqual(self.rec()["parked"]["wake_on"], "human")
        self.assertEqual(self.attempts(), {})

    def test_an_accepted_fix_records_the_rounds_fix_head_and_fix_tree(self):
        """The ruling (the M-1 residue, an I8 loop the driver found): accepting an agent's done
        fix result writes round.fix_head and round.fix_tree = the result's measured head and
        tree, in the transaction that records the result - observers measure W:fix_in_worktree
        from them (the head's ancestry, or the tree: a squash is no dropped fix), and
        publish-update needs it. A manual fix's are work.py record's (one writer each); a fix
        that answered BLOCKED fixed nothing, and no other node's result touches them."""
        self.result(self.LID)
        runner.consume_results(NOW, engine=self.engine())
        self.assertEqual((self.rec()["round"]["fix_head"], self.rec()["round"]["fix_tree"]),
                         (H1, T1))
        line = [h for h in self.history() if h.get("action") == "runner:consume"
                and h.get("item") == "pr-340" and h.get("result") == self.LID]
        self.assertTrue(line, "one consume transaction recorded it")
        cases = (("pr-341", "M20261201T113100-pr-341-fix-0a0a",
                  {"kind": "manual", "session": None, "model": None}, None),
                 ("pr-342", "L20261201T113200-pr-342-fix-0b0b",
                  {"status": "BLOCKED", "status_line": "status: BLOCKED", "head": H0}, None),
                 ("pr-343", "L20261201T113300-pr-343-review-0c0c",
                  {"node": "review", "head": H0, "verdict": "green", "tasks": {}}, None))
        for key, lid, fields, want in cases:
            with self.subTest(item=key):
                self.item(key, node="brief", visit=2, round=self.round_())
                self.result(lid, subject=key, **fields)
                runner.consume_results(NOW, engine=self.engine())
                rnd = self.rec(key)["round"]
                self.assertEqual((rnd.get("fix_head"), rnd.get("fix_tree")),
                                 (want, None if want is None else T1))

    def test_a_manual_result_the_loop_did_not_ask_for_is_archived_as_stray(self):
        """Defence in depth behind NR-12: a manual result (kind manual) written straight to disk
        applies only when its (node, visit) is what the loop waits for - W:next, W:manual[node]
        or the open manual task. Anything else is archived as `stray`, applies nothing, and one
        question names it; while the queue cannot be read, it waits."""
        def manual_result(key, lid, **fields):
            self.result(lid, subject=key, kind="manual", session=None, model=None,
                        **fields)

        task = {"id": "man-fix-pr-342-aaaaaaa-v3", "kind": "manual", "node": "fix",
                "subject": "pr-342", "visit": 3, "status": "new", "note": ""}
        st.write("queue", [task], "test:seed")
        self.item("pr-341", node="brief", visit=2, round=self.round_())      # asks nothing
        self.item("pr-342", node="brief", visit=2, round=self.round_())      # its task is open
        self.item("pr-343", node="brief", visit=2, round=self.round_(),       # W:manual names it
                  manual={"fix": {"task": "man-fix-pr-343-x-v3", "sha": H0, "visit": 3,
                                  "at": iso(NOW)}})
        stray = "M20261201T113100-pr-341-fix-5a5a"
        for key, lid in (("pr-341", stray), ("pr-342", "M20261201T113200-pr-342-fix-6b6b"),
                         ("pr-343", "M20261201T113300-pr-343-fix-7c7c")):
            manual_result(key, lid)
        done = {d["subject"]: d["outcome"] for d in runner.consume_results(NOW,
                                                                           engine=self.engine())}
        self.assertEqual((done["pr-341"], done["pr-342"], done["pr-343"]),
                         ("stray", "advanced", "advanced"))
        rec = self.rec("pr-341")
        self.assertEqual((rec["node"], rec["visit"], rec["results"]), ("brief", 2, {}))
        archived = st.read(f"archive/results/{stray}")
        self.assertTrue(archived["refused"].startswith("stray"), archived["refused"])
        (q,) = [t for t in self.tasks("question").values() if t.get("result") == stray]
        self.assertEqual((q["subject"], q["node"], q["status"]), ("pr-341", "stray", "new"))
        self.assertIn(f"state/archive/results/{stray}.json", q["reason"])
        self.assertEqual(self.attempts(), {})
        # while the queue cannot be read, a result W:next and W:manual do not name waits
        self.item("pr-344", node="brief", visit=2, round=self.round_())
        manual_result("pr-344", "M20261201T113400-pr-344-fix-8d8d")
        (self.orch / "state" / "queue.json").write_text("{torn")
        with contextlib.redirect_stderr(io.StringIO()):
            done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual([d["outcome"] for d in done], ["waiting"])
        self.assertEqual(st.list_names("results/"), ["results/M20261201T113400-pr-344-fix-8d8d"])

    def test_a_fix_whose_other_tasks_a_human_dismissed_is_accepted(self):
        """NR-9: result_refusal gets the queue - a round task a human dismissed there counts as
        decided, so an agent that dismissed the others, with no new commit, did all there was
        to do: not "no progress"."""
        self.item("pr-340", node="brief", visit=2,
                  round=self.round_(tasks=["cr-340-111", "cr-340-112"]),
                  next={"node": "fix", "edge": "E10 brief→fix", "run_visit": 3,
                        "at": iso(NOW - 900)})
        st.write("queue", [
            {"id": "cr-340-111", "kind": "coderabbit", "pr": 340, "status": "taken",
             "taken_by": "pr-340", "note": ""},
            {"id": "cr-340-112", "kind": "coderabbit", "pr": 340, "status": "dismissed",
             "taken_by": None, "note": "a human: not a defect"}], "test:seed")
        self.result(self.LID, head=H0, tree=T0, progress=False,
                    tasks={"cr-340-111": {"outcome": "dismissed", "note": "not a defect"}})
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(done[0]["outcome"], "advanced")
        self.assertEqual(self.attempts(), {})
        self.assertEqual(self.rec()["node"], "fix")

    def test_a_review_verdict_is_recorded_for_its_tree(self):
        self.item("pr-341", node="implement", visit=5, head=H1, head_tree=T1,
                  manual={"review": {"task": "t", "sha": H1, "visit": 6, "at": iso(NOW)}})
        mid = "M20261201T115000-pr-341-review-0b0b"
        self.result(mid, kind="manual", subject="pr-341", node="review", visit=6, head=H1,
                    tree=T1, verdict="red", tasks={}, report="reports/work/pr-341/r0-review-v6.md")
        runner.consume_results(NOW, engine=self.engine())
        v = self.rec("pr-341")["verdicts"]["review"]
        self.assertEqual(v, {"sha": H1, "tree": T1, "verdict": "red", "at": iso(NOW),
                             "file": "reports/work/pr-341/r0-review-v6.md", "by": "manual"})
        self.assertEqual(self.rec("pr-341")["node"], "review")

    def test_an_implement_result_with_its_own_push_vouches_for_it(self):
        """PG-1 (QA's ruling): implement pushes its commit to the fork; when the accepted result
        measured fork_head == head, that head is what the loop vouches for (W:fork_expect), or
        the first publication's --expect-remote names the claim's commit and exits 6."""
        c1, c2 = "1" * 40, "2" * 40
        self.item("issue-380", node="brief", visit=1, head=c1, fork_head=c1, fork_expect=c1)
        self.result("L20261201T113600-issue-380-implement-0003", subject="issue-380",
                    node="implement", visit=2, head_before=c1, head=c2, tree=T1, fork_head=c2,
                    tasks={})
        self.item("issue-381", node="brief", visit=1, head=c1, fork_head=c1, fork_expect=c1)
        self.result("L20261201T113700-issue-381-implement-0004", subject="issue-381",
                    node="implement", visit=2, head_before=c1, head=c2, tree=T1, fork_head=c1,
                    tasks={})
        self.item("issue-382", node="brief", visit=1, head=c1, fork_head=c1, fork_expect=c1)
        self.result("L20261201T113800-issue-382-implement-0005", subject="issue-382",
                    node="implement", visit=2, head_before=c1, head=c2, tree=T1, fork_head=c2,
                    fork_read=False, tasks={})
        self.item("issue-383", node="brief", visit=1, head=c1, fork_head=c1, fork_expect=c1)
        self.result("L20261201T113900-issue-383-implement-0006", subject="issue-383",
                    node="implement", visit=2, head_before=c1, head=c2, tree=T1, fork_head=c2,
                    fork_read=None, tasks={})
        runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(self.rec("issue-380")["fork_expect"], c2)
        self.assertEqual(self.rec("issue-380")["node"], "implement")
        self.assertEqual(self.rec("issue-381")["fork_expect"], c1, "not pushed: not vouched for")
        self.assertEqual(self.rec("issue-382")["fork_expect"], c1,
                         "a fork head nobody measured (fork_read false) vouches for nothing")
        # M-2: rules.result_refusal refuses fork_read false; a result that does not say (an
        # older wrapper's) is accepted, and still vouches for nothing - only a read fork does
        self.assertEqual((self.rec("issue-383")["node"], self.rec("issue-383")["fork_expect"]),
                         ("implement", c1))

    def test_an_implement_whose_fork_was_not_read_escalates_at_once(self):
        """v2.3, M-2 (§6.7): an implement refused as "fork not read" escalates at once, like a
        dirty DONE - no attempt (re-running the agent would find nothing to do): the human looks
        at the fork, `work.py vouch`, resume. fork_expect is never set from it."""
        c1, c2 = "1" * 40, "2" * 40
        self.item("issue-382", node="brief", visit=1, head=c1, fork_head=c1, fork_expect=c1)
        self.result("L20261201T113800-issue-382-implement-0005", subject="issue-382",
                    node="implement", visit=2, head_before=c1, head=c2, tree=T1, fork_head=c2,
                    fork_read=False, tasks={})
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(done[0]["outcome"], "escalated")
        self.assertEqual(self.attempts(), {})
        q = list(self.tasks("question").values())
        self.assertEqual(len(q), 1)
        self.assertIn("work.py vouch issue-382", q[0]["reason"])
        rec = self.rec("issue-382")
        self.assertEqual((rec["node"], rec["fork_expect"], rec["parked"]["wake_on"]),
                         ("brief", c1, "human"))
        arch = st.read("archive/results/L20261201T113800-issue-382-implement-0005")
        self.assertTrue(arch["refused"].startswith("fork not read"))

    def test_a_result_waits_while_its_record_is_unreadable(self):
        """RN-2: a hand edit leaves the work record unparsable during one tick: the result is
        left pending (never archived unapplied, which would get the paid fix spawned again) and
        is applied once the record parses."""
        self.result(self.LID)
        path = self.orch / "state" / "work" / "pr-340.json"
        good = path.read_text()
        path.write_text(good.replace('"node": "brief",', '"node": "brief",,', 1))
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual([d["outcome"] for d in done], ["waiting"])
        self.assertEqual(st.list_names("results/"), [f"results/{self.LID}"], "still pending")
        self.assertIsNone(st.read(f"results/{self.LID}")["consumed_at"])
        self.assertEqual(st.list_names("archive/results/"), [])
        path.write_text(good)
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual([d["outcome"] for d in done], ["advanced"])
        self.assertEqual(self.rec()["results"]["fix"]["lease"], self.LID)

    def test_a_result_that_does_not_parse_stays_pending(self):
        """RN-2: a result file that does not parse may still be repaired (§2 item 9): it is
        reported and left where it is - the engine counts its item busy meanwhile."""
        bad = self.orch / "state" / "results" / "L20261201T113000-pr-340-fix-dead.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("{torn")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual([d["outcome"] for d in done], ["unreadable"])
        self.assertTrue(bad.exists())
        self.assertEqual(st.list_names("archive/results/"), [])
        self.assertIn("L20261201T113000-pr-340-fix-dead", err.getvalue())

    def test_an_unparsable_result_gets_one_question_until_it_parses_or_goes(self):
        """REG-1: a result file that does not parse stays pending (RN-2) and keeps its item busy
        (B5), so nothing would ever tell a human: one question names it, q-result-<lease>-n<k>,
        open while it does not parse; done once it parses again (and is consumed) or is gone."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        lid = "L20261201T113000-pr-340-fix-dead"
        bad = self.orch / "state" / "results" / f"{lid}.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("{torn")
        with contextlib.redirect_stderr(io.StringIO()):
            for _ in range(2):
                runner.consume_results(NOW, engine=self.engine())
        qs = self.tasks("question")
        self.assertEqual(list(qs), [f"q-result-{lid}-n1"])
        q = qs[f"q-result-{lid}-n1"]
        self.assertEqual((q["node"], q["subject"], q["result"], q["status"]),
                         ("result", "pr-340", lid, "new"))
        self.assertIn(f"state/results/{lid}.json", q["reason"])
        self.assertIn("closes by itself", q["resume"])
        self.result(lid, visit=3)                       # repaired: it parses, and is consumed
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual([d["outcome"] for d in done], ["advanced"])
        q = self.tasks("question")[f"q-result-{lid}-n1"]
        self.assertEqual((q["status"], q["note"]), ("done", "the result parses again"))
        gone = "L20261201T113500-pr-341-fix-0bad"
        self.item("pr-341", node="brief", visit=2, round=self.round_())
        (self.orch / "state" / "results" / f"{gone}.json").write_text("[1, 2")
        with contextlib.redirect_stderr(io.StringIO()):
            runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(self.tasks("question")[f"q-result-{gone}-n1"]["status"], "new")
        (self.orch / "state" / "results" / f"{gone}.json").unlink()     # a human removed it
        runner.consume_results(NOW, engine=self.engine())
        q = self.tasks("question")[f"q-result-{gone}-n1"]
        self.assertEqual((q["status"], q["note"]), ("done", "the result file is gone"))

    def test_a_result_of_an_item_that_does_not_exist_is_archived(self):
        self.result("L20261201T113100-pr-999-fix-0abc", subject="pr-999")
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual([d["outcome"] for d in done], ["no-item"])
        self.assertEqual(st.list_names("archive/results/"),
                         ["archive/results/L20261201T113100-pr-999-fix-0abc"])

    def test_results_are_consumed_oldest_first_and_once(self):
        self.item("pr-341", node="brief", visit=0, round=self.round_(tasks=[]))
        self.result("L2-pr-341", subject="pr-341", visit=1, ended_at=iso(NOW - 10), tasks={})
        self.result(self.LID, ended_at=iso(NOW - 20))
        done = runner.consume_results(NOW, engine=self.engine())
        self.assertEqual([d["lease"] for d in done], [self.LID, "L2-pr-341"])
        self.assertEqual(runner.consume_results(NOW, engine=self.engine()), [])

    def test_a_result_written_while_another_consumer_ran_is_applied_once(self):
        self.result(self.LID)
        real = work.measure
        calls = []

        def measure_then_race(key, **kw):
            facts = real(key, **kw)
            if not calls:
                calls.append(1)
                runner.consume_results(NOW, engine=self.engine())   # the other lane, first
            return facts

        with mock.patch.object(work, "measure", measure_then_race):
            runner.consume_results(NOW, engine=self.engine())
        rec = self.rec()
        self.assertEqual((rec["node"], rec["visit"]), ("fix", 3), "applied twice")


class Records(Base):
    def test_a_record_the_engine_flags_gets_one_question(self):
        """M-8 (round 2a): a work record the engine cannot use (it does not parse, or its shape
        is wrong) is skipped by every decision; one question names it, so it never waits in
        silence."""
        flagged = dict(nothing(), skipped=[
            {"node": None, "subject": "pr-340",
             "why": "malformed work record (node is a list, not a node id)"}])
        for _ in range(2):
            self.tick("work", flagged)
        qs = self.tasks("question")
        self.assertEqual(list(qs), ["q-pr-340-record-v0-n1"])
        q = qs["q-pr-340-record-v0-n1"]
        self.assertEqual((q["subject"], q["node"], q["status"]), ("pr-340", "record", "new"))
        self.assertIn("node is a list", q["reason"])
        self.assertEqual(q["resume"], "repair the file; this question closes by itself")

    def test_the_record_question_closes_once_the_record_reads_fine(self):
        """REG-2: the record question closes by itself - done, "the record is readable again" -
        on the first decision that considered the item and no longer flags it (the hint never
        sends a human to `work.py resume`, which would reset a healthy item). A decision that did
        not consider the item, or says nothing of what it cannot use, closes nothing."""
        bad = {"subject": "pr-340", "kind": "work", "why": "unreadable work record (not JSON)"}
        self.tick("work", dict(nothing(), malformed=[bad]))
        qid = "q-pr-340-record-v0-n1"
        self.assertEqual(self.tasks("question")[qid]["status"], "new")
        considered = [{"node": "gate", "subject": "pr-340", "why": "gate not done: tree_clean"}]
        self.tick("work", dict(nothing(), skipped=considered))   # no `malformed`: unknown
        self.tick("work", dict(nothing(), malformed=[]))          # pr-340 not considered
        self.assertEqual(self.tasks("question")[qid]["status"], "new")
        self.tick("work", dict(nothing(), malformed=[], skipped=[
            {"node": "gate", "subject": "pr-340", "why": "gate not done: tree_clean False"}]))
        q = self.tasks("question")[qid]
        self.assertEqual((q["status"], q["note"]), ("done", "the record is readable again"))


    def test_an_unreadable_slot_gets_one_question_until_it_is_readable_again(self):
        """Every decision lists in `malformed` the records and slots the engine cannot use. A
        torn slot makes every item's busy check unknown - by design, so nothing runs for anyone:
        one question names it, q-slot-<n>-n<k>, open while the decisions list the slot, closed
        once one no longer does; a slot that breaks again gets the next one."""
        torn = {"subject": "slot-2", "kind": "slot",
                "why": "slots/2 cannot be used: Expecting value: line 1 column 1 (char 0)"}
        for _ in range(2):
            self.tick("work", dict(nothing(), malformed=[torn]))
        qs = self.tasks("question")
        self.assertEqual(list(qs), ["q-slot-2-n1"])
        q = qs["q-slot-2-n1"]
        self.assertEqual((q["node"], q["subject"], q["slot"], q["status"]),
                         ("slot", None, 2, "new"))
        self.assertIn("Expecting value", q["reason"])
        self.assertIn("state/slots/2.json", q["reason"])
        self.tick("work", nothing())                     # a decision that says nothing of slots
        self.tick("work", dict(nothing(), skipped=[      # ... even one that flags a record
            {"node": None, "subject": "pr-340", "why": "unreadable work record (not JSON)"}]))
        self.assertEqual(self.tasks("question")["q-slot-2-n1"]["status"], "new")
        self.assertEqual(self.tasks("question")["q-pr-340-record-v0-n1"]["status"], "new")
        self.tick("work", dict(nothing(), malformed=[]))  # the slot is readable again
        q = self.tasks("question")["q-slot-2-n1"]
        self.assertEqual((q["status"], q["note"]), ("done", "the slot is readable again"))
        self.tick("work", dict(nothing(), malformed=[torn]))      # it breaks again
        self.assertEqual(self.tasks("question")["q-slot-2-n2"]["status"], "new")

    def test_two_lanes_that_flag_at_once_raise_one_question(self):
        """The look before the lock may be stale (another lane raised the question meanwhile):
        the transaction checks again, so a record, a slot and a result each get ONE question."""
        bad_record = {"subject": "pr-340", "kind": "work", "why": "unreadable work record"}
        torn_slot = {"subject": "slot-2", "kind": "slot", "why": "slots/2 cannot be used"}
        lid = "L20261201T113000-pr-340-fix-dead"
        (self.orch / "state" / "results").mkdir(parents=True, exist_ok=True)
        (self.orch / "state" / "results" / f"{lid}.json").write_text("{torn")
        with mock.patch.object(runner, "_open_questions", lambda: []), \
                contextlib.redirect_stderr(io.StringIO()):
            for _ in range(2):
                self.tick("work", dict(nothing(), malformed=[bad_record, torn_slot]))
                runner.consume_results(NOW, engine=self.engine())
        self.assertEqual(sorted(self.tasks("question")),
                         ["q-pr-340-record-v0-n1", f"q-result-{lid}-n1", "q-slot-2-n1"])

    def test_a_record_listed_as_malformed_gets_its_question_too(self):
        """A work record the engine lists in `malformed` (whatever the lane considered) gets the
        record question of M-8, once."""
        bad = {"subject": "pr-340", "kind": "work",
               "why": "malformed work record: node is a list, not a node id"}
        for _ in range(2):
            self.tick("observe", dict(nothing("observe"), malformed=[bad]))
        qs = self.tasks("question")
        self.assertEqual(list(qs), ["q-pr-340-record-v0-n1"])
        self.assertIn("node is a list", qs["q-pr-340-record-v0-n1"]["reason"])


class Park(Base):
    def test_a_park_with_an_unknown_wake_on_survives_a_consumed_result(self):
        """M6, the engine's rule (workflow._human_parked): only result, answer and cooldown are
        the machine's wakes; any other wake_on is a human's park - the result is recorded, the
        item does not move."""
        park = {"reason": "humano", "node": None, "since": iso(NOW - 300), "wake_on": "hold-it",
                "task": None, "detail": "mine"}
        self.item("pr-340", node="brief", visit=2, round=self.round_(), parked=park)
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3, now=NOW - 900)
        self.result(held["lease"])
        done = runner.consume_results(NOW, engine=self.engine())
        rec = self.rec()
        self.assertEqual(done[0]["outcome"], "recorded")
        self.assertEqual((rec["parked"], rec["node"], rec["visit"]), (park, "brief", 2))
        self.assertEqual((rec["next"]["node"], rec["next"]["run_visit"]), ("fix", 3))

    def test_a_human_park_survives_a_consumed_result(self):
        """M6: the result is recorded, the item does not move, and W:next will advance it after
        `work.py resume`."""
        park = {"reason": "humano", "node": None, "since": iso(NOW - 300), "wake_on": "human",
                "task": None, "detail": "mine"}
        self.item("pr-340", node="brief", visit=2, round=self.round_(), parked=park)
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3, now=NOW - 900)
        self.result(held["lease"])
        runner.consume_results(NOW, engine=self.engine())
        rec = self.rec()
        self.assertEqual(rec["parked"], park)
        self.assertEqual((rec["node"], rec["visit"]), ("brief", 2))
        self.assertEqual(rec["results"]["fix"]["visit"], 3)
        self.assertEqual((rec["next"]["node"], rec["next"]["run_visit"]), ("fix", 3))
        proc = subprocess.run([sys.executable, str(WORK_PY), "resume", "pr-340"],
                              capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        st.init()
        out = runner.tick("work", engine=runner.Engine(), clock=self.clock, rng=self.rng,
                          executor=must_not_run, spawner=must_not_run, max_steps=1)
        self.assertEqual([(s["accion"], s["node"]) for s in out["steps"]], [("advance", "fix")],
                         "the real engine's B1 rule: W:next advances it after the resume")
        self.assertEqual((self.rec()["node"], self.rec()["visit"]), ("fix", 3))


# =========================================================================== the reaper (§6.8)

class Reap(Base):
    def test_a_crashed_agent_is_reaped_and_counted(self):
        """F21: the wrapper died without a result: the slot is freed and the run is an attempt."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        doc = self.bound_lease(child.pid)
        self._kill(child)
        done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual([(d["reason"], d["action"]) for d in done], [("pid-gone", "released")])
        slot = st.read(f"slots/{doc['n']}")
        self.assertEqual((slot["state"], slot["last"]["outcome"]), ("free", "reaped:pid-gone"))
        a = self.attempts()["fix:pr-340"]
        self.assertEqual(a["count"], 1)
        self.assertIn("agent pid-gone, no result", a["last_error"])
        self.assertIn("pid-gone", self.rec()["last_error"]["message"])

    def test_two_lanes_reaping_one_lease_count_one_failure(self):
        """Minor 13: both lanes read the lease before either freed it; one failure counts."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        dead = self.dead_pid()
        self.bound_lease(dead)
        stale = lease.leases()
        runner.reap_all(NOW, engine=self.engine())
        with mock.patch.object(lease, "leases", lambda: stale):
            done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual([d["action"] for d in done], ["none"])
        self.assertEqual(self.attempts()["fix:pr-340"]["count"], 1)

    def test_a_reboot_frees_the_lease_with_a_backoff_and_no_attempt(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        self.bound_lease(os.getpid(), boot_id="boot-A")
        lease.boot_id = lambda: "boot-B"
        done = runner.reap_all(NOW, engine=self.engine(), rng=random.Random(1))
        self.assertEqual(done[0]["reason"], "reboot")
        self.assertEqual(st.read("slots/1")["state"], "free")
        self.assertEqual(self.attempts(), {})
        self.assertEqual(self.backoff()["node:fix:pr-340"]["failures"], 1)

    def test_an_unbound_lease_past_its_bind_time_is_reaped(self):
        """The ruling (qa-integration's finding): a lease never bound means the runner died
        between lease.acquire and the spawn - the agent did nothing wrong. The reaper frees it
        with a backoff on (node, subject) and counts no attempt."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        lease.acquire("pr-340", "fix", 1, 3600, visit=3, now=NOW - 600)
        done = runner.reap_all(NOW, engine=self.engine(), rng=random.Random(1))
        self.assertEqual((done[0]["reason"], done[0]["action"]), ("unbound", "released"))
        self.assertEqual(st.read("slots/1")["state"], "free")
        self.assertEqual(self.attempts(), {})
        self.assertEqual(sorted(self.backoff()), ["node:fix:pr-340"])
        self.assertEqual(self.backoff()["node:fix:pr-340"]["failures"], 1)

    def test_a_runner_that_dies_before_the_spawn_costs_a_backoff_not_an_attempt(self):
        """The same, end to end: the tick dies after lease.acquire, before its wrapper exists
        (here a Ctrl-C in the spawner); the lease it left is reaped once its bind time passed."""
        os.environ["MODEL_FIX"] = "prov/m1"
        self.item("pr-340", node="brief", visit=2, round=self.round_())

        def dies(argv, env, log_path):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.tick("work", D("fix", "spawn", args=AGENT_ARGS), spawner=dies)
        slot = st.read("slots/1")
        self.assertEqual((slot["state"], slot.get("pid")), ("leased", None))
        done = runner.reap_all(NOW + 3600, engine=self.engine(), rng=random.Random(1))
        self.assertEqual((done[0]["reason"], done[0]["action"]), ("unbound", "released"))
        self.assertEqual(self.attempts(), {})
        self.assertEqual(sorted(self.backoff()), ["node:fix:pr-340"])

    def test_a_reused_pid_is_reaped_and_never_signalled(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        self.bound_lease(child.pid, pid_start=1)
        with mock.patch.object(lease, "signal", must_not_run):
            done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual(done[0]["reason"], "pid-reused")
        self.assertIsNone(child.poll(), "a process that is not ours was signalled")
        self.assertEqual(st.read("slots/1")["state"], "free")

    def test_a_silent_agent_is_drained_with_term_then_killed_after_the_grace(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn([sys.executable, "-c", "import signal, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
        time.sleep(0.3)                         # let it install its handler
        self.bound_lease(child.pid, heartbeat=iso(NOW - 400))
        done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual((done[0]["reason"], done[0]["action"], done[0]["signal"]),
                         ("no-heartbeat", "draining", "signalled-group"))
        slot = st.read("slots/1")
        self.assertEqual((slot["state"], slot["draining_since"]), ("draining", iso(NOW)))
        self.assertIsNone(child.poll(), "it ignores TERM")
        done = runner.reap_all(NOW + 10, engine=self.engine())
        self.assertEqual(done[0]["action"], "waiting", "inside the grace nothing more is sent")
        os.environ["REAP_GRACE_S"] = "30"
        done = runner.reap_all(NOW + 31, engine=self.engine())
        self.assertEqual(done[0]["action"], "killed")
        child.wait(timeout=10)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        done = runner.reap_all(NOW + 40, engine=self.engine())
        self.assertEqual((done[0]["reason"], done[0]["action"]), ("pid-gone", "released"))
        self.assertEqual(self.attempts()["fix:pr-340"]["count"], 1)

    def reap_racing(self, held, after):
        """reap_all with `after(held)` run right after lease.expired gave the reaper its reason:
        the wrapper acts between the reaper's read and its transaction (QA r11)."""
        real = lease.expired

        def expired(doc, t, *, frozen=False):
            why = real(doc, t, frozen=frozen)
            if why and doc.get("lease") == held["lease"] and not getattr(expired, "done", False):
                expired.done = True
                after(held)
            return why

        with mock.patch.object(lease, "expired", expired):
            return runner.reap_all(NOW, engine=self.engine())

    def test_a_wrapper_that_binds_after_the_read_is_not_reaped(self):
        """RN-9 (a): an unbound lease whose wrapper binds right after the reaper's read is not
        released, and nothing is counted: its next heartbeat still finds its lease."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3, now=NOW - 120)
        done = self.reap_racing(held, lambda h: lease.bind(h["lease"], pid=child.pid))
        self.assertEqual([d["action"] for d in done], ["none"])
        self.assertEqual(st.read("slots/1")["lease"], held["lease"])
        self.assertEqual(self.attempts(), {})
        lease.heartbeat(held["lease"], now=NOW)

    def test_an_agent_that_heartbeats_after_the_read_is_not_drained(self):
        """RN-9 (b): a silent agent that heartbeats right after the reaper's read is not drained
        and gets no TERM."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        held = self.bound_lease(child.pid, heartbeat=iso(NOW - 400))
        with mock.patch.object(lease, "signal", must_not_run):
            done = self.reap_racing(held, lambda h: lease.heartbeat(h["lease"], now=NOW))
        self.assertEqual([d["action"] for d in done], ["none"])
        self.assertEqual(st.read("slots/1")["state"], "leased")
        self.assertIsNone(child.poll())

    def test_a_heartbeat_after_the_read_stops_the_drain_even_if_still_late(self):
        """RN-9: the reaper acts only if the heartbeat is the one it read - a wrapper that beat
        after the read is alive, even if that beat is still past the TTL (the next tick sees)."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        held = self.bound_lease(child.pid, heartbeat=iso(NOW - 400))
        with mock.patch.object(lease, "signal", must_not_run):
            done = self.reap_racing(held, lambda h: lease.heartbeat(h["lease"], now=NOW - 300))
        self.assertEqual([d["action"] for d in done], ["none"])
        self.assertEqual(st.read("slots/1")["state"], "leased")
        self.assertIsNone(child.poll())

    def test_a_new_lease_in_the_slot_is_never_drained(self):
        """RN-10 (reap-silent-no-recheck): the silent lease ended and a NEW lease took the slot
        between the read and the transaction: the healthy new run is not drained."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        self.item("pr-341", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        old = self.bound_lease(child.pid, heartbeat=iso(NOW - 400))

        def replaced(h):
            lease.release(h["lease"], "DONE")
            fresh = lease.acquire("pr-341", "fix", 1, 3600, visit=3, now=NOW)
            lease.bind(fresh["lease"], pid=child.pid)

        with mock.patch.object(lease, "signal", must_not_run):
            done = self.reap_racing(old, replaced)
        self.assertEqual([d["action"] for d in done], ["none"])
        slot = st.read("slots/1")
        self.assertEqual((slot["state"], slot["holder"]["subject"]), ("leased", "pr-341"))

    def test_a_draining_agent_that_ends_after_the_read_is_never_killed(self):
        """RN-9, the KILL: past the grace, the slot is read again before SIGKILL - an agent whose
        result landed (its lease released) after the reaper's read is never signalled."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        held = self.bound_lease(child.pid, heartbeat=iso(NOW - 400))
        lease.drain(held["lease"], "no-heartbeat", now=NOW - 120)
        stale = {1: st.read("slots/1")}
        lease.release(held["lease"], "DONE")
        real, reads = lease.leases, []
        with mock.patch.object(lease, "leases",
                               lambda: stale if not reads.append(1) and len(reads) == 1
                               else real()), \
                mock.patch.object(lease, "signal", must_not_run):
            done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual(done[0]["action"], "none")
        self.assertIsNone(child.poll())

    def test_the_drain_goes_through_lease_drain(self):
        """v2.2: lease.py writes draining, draining_since and drain_reason (lease.drain)."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        held = self.bound_lease(child.pid, heartbeat=iso(NOW - 400))
        calls = []
        real = lease.drain

        def spy(target, reason, **kw):
            calls.append((target, reason))
            return real(target, reason, **kw)

        with mock.patch.object(lease, "drain", spy):
            runner.reap_all(NOW, engine=self.engine())
        self.assertEqual(calls, [(held["lease"], "no-heartbeat")])
        self.assertEqual(st.read("slots/1")["drain_reason"], "no-heartbeat")

    def test_an_overdue_agent_is_drained(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        self.bound_lease(child.pid, heartbeat=iso(NOW - 10), deadline=iso(NOW - 1))
        done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual((done[0]["reason"], done[0]["action"]), ("deadline", "draining"))
        child.wait(timeout=10)
        self.assertEqual(child.returncode, -signal.SIGTERM)

    def test_a_result_left_by_a_reaped_agent_is_not_counted(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        dead = self.dead_pid()
        doc = self.bound_lease(dead)
        self.result(doc["lease"])
        runner.reap_all(NOW, engine=self.engine())
        self.assertEqual(st.read("slots/1")["state"], "free")
        self.assertEqual(self.attempts(), {})

    def frozen_orphan(self) -> tuple[subprocess.Popen, int]:
        """A wrapper of this test (its own session) with one child; the group is frozen, then
        the wrapper dies (what the OOM killer does): the child stays stopped, an orphan."""
        leader = subprocess.Popen(
            [sys.executable, "-c", "import subprocess, sys, time; "
             "k = subprocess.Popen(['sleep', '60']); print(k.pid, flush=True); time.sleep(60)"],
            start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self._kill, leader)
        kid = int(leader.stdout.readline())
        kid_start = lease.proc_start(kid)
        self.addCleanup(lambda: os.kill(kid, signal.SIGKILL)
                        if lease.proc_start(kid) == kid_start else None)
        os.killpg(leader.pid, signal.SIGSTOP)
        return leader, kid

    @staticmethod
    def state_of(pid: int):
        try:
            return lease.parse_stat(Path(f"/proc/{pid}/stat").read_text())["state"]
        except (OSError, TypeError):
            return None

    def test_a_pid_gone_lease_ends_its_orphans_before_release(self):
        """v2.2 (OP-8, round-2 note 4): a frozen group whose wrapper died stays stopped forever;
        before it frees the lease the reaper sends SIGKILL to what the group left, through
        lease.signal(slot, SIGKILL, orphans_started_before=lease.orphan_bound(slot))."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        leader, kid = self.frozen_orphan()
        doc = self.bound_lease(leader.pid, heartbeat=iso(time.time()))
        leader.kill()
        leader.wait(timeout=10)
        time.sleep(0.2)
        self.assertEqual(self.state_of(kid), "T", "the orphan is stopped")
        calls = []
        real = lease.signal

        def spy(slot, sig, **kw):
            calls.append((sig, kw, st.read(f"slots/{doc['n']}")["state"]))
            return real(slot, sig, **kw)

        with mock.patch.object(lease, "signal", spy):
            done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual(calls, [(signal.SIGKILL,
                                  {"orphans_started_before": lease.orphan_bound(doc)}, "leased")],
                         "the orphans are signalled first, while the lease is still held")
        self.assertEqual((done[0]["reason"], done[0]["action"], done[0]["orphans"]),
                         ("pid-gone", "released", "signalled-orphans:1"))
        for _ in range(100):
            if lease.proc_start(kid) is None:
                break
            time.sleep(0.05)
        self.assertIsNone(lease.proc_start(kid), "the orphan still runs")

    def test_a_process_started_after_the_bound_is_never_an_orphan(self):
        """The bound is the leader's last sign of life (heartbeat + TTL): a process that started
        later is not provably the dead wrapper's, and is left alone."""
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        leader, kid = self.frozen_orphan()
        self.bound_lease(leader.pid, heartbeat=iso(time.time() - 3600))
        leader.kill()
        leader.wait(timeout=10)
        done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual((done[0]["action"], done[0]["orphans"]), ("released", "gone"))
        time.sleep(0.2)
        self.assertEqual(self.state_of(kid), "T", "a process not proven an orphan was signalled")

    def test_a_v1_legacy_lease_ends_with_its_process_and_counts_nothing(self):
        """v2.2 (round-2 note 6): a live v1 slot became a held v1-legacy lease; it ends only as
        reboot, pid-gone or pid-reused, is released with no attempt and no result, and its item
        stays parked legacy-live. Alive, it is never reaped for silence nor signalled."""
        park = {"reason": "legacy-live", "node": None, "since": iso(NOW), "wake_on": "human",
                "task": None, "detail": "slot 1 claimed pid … in state working"}
        self.item("pr-340", node="waiting", visit=0, parked=park)
        child = self.spawn(["sleep", "60"])
        legacy = {"schema": 2, "n": 1, "state": "leased",
                  "lease": "L20261201T100000-pr-340-v1-legacy-ab12",
                  "holder": {"subject": "pr-340", "node": "v1-legacy", "visit": None,
                             "lane": "work", "kind": "v1-legacy"},
                  "pid": child.pid, "pgid": child.pid, "pid_start": lease.proc_start(child.pid),
                  "boot_id": lease.boot_id(), "acquired_at": iso(NOW - 86400),
                  "bind_by": iso(NOW - 86400), "started_at": iso(NOW - 86400),
                  "heartbeat": iso(NOW - 86400), "ttl_s": 315360000, "deadline": None,
                  "draining_since": None, "result": None, "last": None}
        st.write("slots/1", legacy, "test:seed")
        with mock.patch.object(lease, "signal", must_not_run):
            self.assertEqual(runner.reap_all(NOW, engine=self.engine()), [], "alive: kept")
        self._kill(child)
        with mock.patch.object(lease, "signal", must_not_run):
            done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual((done[0]["reason"], done[0]["action"]), ("pid-gone", "released"))
        self.assertEqual(st.read("slots/1")["state"], "free")
        self.assertEqual((self.attempts(), self.backoff()), ({}, {}))
        self.assertEqual(self.rec()["parked"], park)

    def test_while_frozen_a_silent_agent_is_not_signalled_but_a_dead_one_is_reaped(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        self.item("pr-341", node="brief", visit=2, round=self.round_())
        (self.orch / "locks").mkdir(exist_ok=True)
        (self.orch / "locks" / "loop-paused").write_text(
            json.dumps({"paused_at": iso(NOW - 60), "mode": "freeze", "by": "test"}))
        child = self.spawn(["sleep", "60"])
        self.bound_lease(child.pid, heartbeat=iso(NOW - 400))
        dead = self.dead_pid()
        self.bound_lease(dead, subject="pr-341", n=2)
        signalled = []
        real = lease.signal

        def spy(slot, sig, **kw):
            signalled.append((slot["n"], sig, kw))
            return real(slot, sig, **kw)

        with mock.patch.object(lease, "signal", spy):
            runner.reap_all(NOW, engine=self.engine())
        self.assertEqual([n for n, _sig, _kw in signalled], [2],
                         "only the dead lease's orphans were looked for; the frozen agent is left")
        self.assertEqual(st.read("slots/1")["state"], "leased")
        self.assertEqual(st.read("slots/2")["state"], "free")


# =========================================================================== the tick (§6.2)

class Tick(Base):
    def test_a_result_written_during_a_long_tick_is_consumed_before_the_next_decision(self):
        """B5: pr-341's agent finishes while pr-340's gate runs; the next decision sees it
        consumed, so the same paid fix is never spawned twice."""
        self.item("pr-340", node="fix", visit=4)
        self.item("pr-341", node="brief", visit=2, round=self.round_())
        held = lease.acquire("pr-341", "fix", 1, 3600, visit=3, now=NOW)

        def agent_finishes(call):
            with st.transaction("agent:result") as tx:
                self.result(held["lease"], subject="pr-341",
                               tasks={"cr-340-111": {"outcome": "fixed", "note": ""}})
                lease.release(held["lease"], "DONE")
            self.clock.advance(2100)

        seen = {}

        def second(view, lane):
            seen["pending"] = st.list_names("results/")
            seen["fix"] = (self.rec("pr-341")["results"].get("fix") or {}).get("visit")
            return nothing(lane)

        self.tick("work", D("gate"), second, executor=Exec(1, effect=agent_finishes),
                  budget_s=3600)
        self.assertEqual(seen["pending"], [], "the result was still pending at the decision")
        self.assertEqual(seen["fix"], 3)
        self.assertEqual(self.rec("pr-341")["node"], "fix")

    def test_the_step_budget_stops_the_tick(self):
        self.item("pr-340", node="fix", visit=4)
        steps = [D("gate", "advance") for _ in range(5)]
        for i, d in enumerate(steps):
            d["visit"] = 4 + i
        os.environ["LANE_MAX_STEPS_WORK"] = "3"
        out = self.tick("work", *steps)
        self.assertEqual((len(out["steps"]), out["stopped"]), (3, "max-steps"))
        out = self.tick("work", *steps[3:], max_steps=1)
        self.assertEqual((len(out["steps"]), out["stopped"]), (1, "max-steps"))

    def test_the_time_budget_stops_the_work_lane(self):
        self.item("pr-340", node="fix", visit=4)
        self.item("pr-341", node="fix", visit=4)
        ex = Exec(1, clock=self.clock, takes=300)
        out = self.tick("work", D("gate"), D("gate", subject="pr-341"), executor=ex)
        self.assertEqual((len(ex.calls), out["stopped"]), (1, "budget"))

    def test_a_run_that_does_not_fit_the_remaining_budget_waits_for_the_next_tick(self):
        self.item("pr-340", node="fix", visit=4)
        self.item("pr-341", node="fix", visit=4)
        ex = Exec(1, clock=self.clock, takes=30)
        out = self.tick("work", D("gate", timeout_s=60), D("gate", "run", "pr-341"), executor=ex,
                        budget_s=270)
        self.assertEqual((len(ex.calls), out["stopped"]), (1, "budget"),
                         "a 2400 s gate does not start with 240 s left")
        out = self.tick("work", D("gate", "run", "pr-341"), executor=ex, budget_s=270)
        self.assertEqual(len(ex.calls), 2, "the first step of a tick always runs")

    def test_a_tick_logs_each_step_and_one_tick_line(self):
        self.item("pr-340", node="fix", visit=4)
        self.tick("work", D("gate"), executor=Exec(1))
        log = (self.orch / "logs" / "runner-work.log").read_text().splitlines()
        self.assertTrue(any("run gate pr-340" in line and "attempt" in line for line in log), log)
        self.assertIn("stopped nothing-eligible", log[-1])
        ticks = [h for h in self.history() if h["action"] == "tick"]
        self.assertEqual((ticks[-1]["lane"], ticks[-1]["steps"], ticks[-1]["stopped"]),
                         ("work", 1, "nothing-eligible"))

    def test_an_unknown_accion_stops_the_tick_and_does_nothing(self):
        self.item("pr-340", node="waiting", visit=4)
        before = self.rec()
        out = self.tick("work", D("gate", "teleport"), executor=must_not_run)
        self.assertEqual((out["stopped"], out["steps"]), ("unknown accion 'teleport'", []))
        self.assertEqual(self.rec(), before)

    def test_a_repeated_decision_stops_the_tick(self):
        self.item("pr-340", node="fix", visit=4)
        out = self.tick("work", D("gate"), D("gate"), executor=Exec(1))
        self.assertEqual(out["stopped"], "repeated")
        self.assertEqual(self.attempts()["gate:pr-340"]["count"], 1)

    def test_stale_running_markers_of_the_lane_are_cleared_without_an_attempt(self):
        dead = self.dead_pid()
        marker = {"node": "gate", "lane": "work", "pid": dead, "pid_start": 5,
                  "boot_id": lease.boot_id(), "since": iso(NOW - 60)}
        nxt = {"node": "gate", "edge": "E14", "run_visit": 5, "at": iso(NOW - 60)}
        self.item("pr-340", node="fix", visit=4, running=marker, next=nxt)
        self.item("pr-341", node="gate", visit=4, running=dict(marker, lane="heavy",
                                                               node="gate-e2e"))
        live = dict(marker, pid=os.getpid(), pid_start=lease.proc_start(os.getpid()))
        self.item("pr-342", node="fix", visit=4, running=live)
        self.tick("work")
        self.assertIsNone(self.rec("pr-340")["running"])
        self.assertEqual(self.rec("pr-340")["next"], nxt, "W:next stays (B1)")
        self.assertIsNotNone(self.rec("pr-341")["running"], "another lane's marker")
        self.assertEqual(self.rec("pr-342")["running"], live, "a live child keeps its marker")
        self.assertEqual(self.attempts(), {})

    def test_a_marker_whose_identity_cannot_be_told_is_kept(self):
        """RN-10 (markers-clear-unknown): /proc cannot tell (identity unknown): the child may
        live, so its claim stays - clearing it would let the node run twice."""
        marker = {"node": "gate", "lane": "work", "pid": 4242, "pid_start": 5,
                  "boot_id": "b", "since": iso(NOW - 60)}
        self.item("pr-340", node="fix", visit=4, running=marker)
        with mock.patch.object(lease, "identity_matches", lambda m: None):
            self.tick("work")
        self.assertEqual(self.rec()["running"], marker)

    def test_items_are_measured_before_the_decisions(self):
        wt = self.worktree()
        head = self.head(wt)
        self.item("pr-340", node="waiting", worktree=str(wt), branch="develop", head=None,
                  head_tree=None, dirty=None, on_branch=None)
        seen = {}

        def decider(view, lane):
            seen["head"] = self.rec()["head"]
            return nothing(lane)

        self.tick("work", decider=decider)
        self.assertEqual(seen["head"], head)
        rec = self.rec()
        self.assertEqual((rec["dirty"], rec["on_branch"]), (False, True))

    def test_the_observe_lane_reaps_and_does_not_consume(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        dead = self.dead_pid()
        self.bound_lease(dead)
        self.result("L-other", subject="pr-340")
        self.tick("observe")
        self.assertEqual(st.read("slots/1")["state"], "free")
        self.assertEqual(st.list_names("results/"), ["results/L-other"])

    def test_dry_run_decides_once_and_writes_nothing(self):
        self.item("pr-340", node="fix", visit=4)
        before = sorted(p.relative_to(self.orch) for p in self.orch.rglob("*") if p.is_file()
                        and "locks" not in p.parts)
        hist = (self.orch / "history.jsonl").read_bytes()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out = self.tick("work", D("gate"), dry_run=True)
        self.assertEqual(out["stopped"], "dry-run")
        self.assertIn("gate\tpr-340\trun", buf.getvalue())
        after = sorted(p.relative_to(self.orch) for p in self.orch.rglob("*") if p.is_file()
                       and "locks" not in p.parts)
        self.assertEqual(after, before)
        self.assertEqual((self.orch / "history.jsonl").read_bytes(), hist)


class Pause(Base):
    def pause(self, mode="soft"):
        (self.orch / "locks").mkdir(exist_ok=True)
        (self.orch / "locks" / "loop-paused").write_text(
            json.dumps({"paused_at": iso(NOW - 60), "mode": mode, "by": "loop_pause.sh"}))

    def test_a_paused_work_lane_runs_no_effectful_node(self):
        """F15, D-f: while paused only `observa` nodes run, no agent is spawned and no manual
        task is created, whatever the decision says."""
        os.environ["MODEL_FIX"] = "prov/m1"
        self.item("pr-340", node="fix", visit=4)
        self.item("pr-341", node="brief", visit=2, round=self.round_())
        self.pause()
        for decision in (D("gate"), D("fix", "spawn", "pr-341", args=AGENT_ARGS),
                         D("fix", "manual", "pr-341", manual={"instruction": "x", "reason": "y"}),
                         D("gate", "escalate", why="stalled: tree_clean is False since …"),
                         D("done", "escalate", why="no edge out of reply for 1800 s")):
            with self.subTest(node=decision["node"], accion=decision["accion"]):
                before = (self.rec("pr-340"), self.rec("pr-341"), self.queue())
                out = self.tick("work", decision)
                self.assertEqual(out["stopped"], "paused")
                self.assertEqual(out["steps"][0]["outcome"], "paused")
                self.assertEqual((self.rec("pr-340"), self.rec("pr-341"), self.queue()), before)
        self.assertEqual(st.list_names("slots/"), [])
        ex = Exec(0)
        out = self.tick("work", D("done", subject="pr-341"), executor=ex,
                        engine=self.engine(done=lambda s: True))
        self.assertEqual(len(ex.calls), 1, "an observa node runs while paused")
        out = self.tick("work", D("gate", "advance"))
        self.assertEqual(out["steps"][0]["outcome"], "advanced", "items still advance")

    def test_a_relabelled_publish_is_refused_while_paused(self):
        """M-5 (round 2a): a graph edit that relabels publish, reply, close or an agent node
        `efecto: observa` must not open the pause: the role (an agent node, publish.py, reply.py,
        close.py, claim) is checked as well as the label."""
        os.environ["MODEL_FIX"] = "prov/m1"
        relabelled = copy.deepcopy(GRAPH)
        for n in relabelled["nodos"]:
            if n["id"] in ("publish", "publish-update", "reply", "close", "fix", "claim"):
                n["efecto"] = "observa"
        engine = FakeEngine(graph=relabelled)
        self.item("pr-340", node="gate-e2e", visit=6)
        self.item("pr-341", node="brief", visit=2, round=self.round_())
        self.pause()
        for decision in (D("publish", efecto="observa"), D("publish-update", efecto="observa"),
                         D("reply", efecto="observa"), D("close", efecto="observa"),
                         D("fix", "spawn", "pr-341", args=AGENT_ARGS, efecto="observa")):
            with self.subTest(node=decision["node"]):
                out = self.tick("work", decision, engine=engine, executor=must_not_run,
                                spawner=must_not_run)
                self.assertEqual((out["stopped"], out["steps"][0]["outcome"]), ("paused", "paused"))
        self.assertEqual(st.list_names("slots/"), [])

    def test_no_manual_task_is_made_while_paused_whatever_its_node(self):
        """D-f: a manual decision is refused while paused even for a node the role rule would let
        run (an `observa` script): a manual task asks a human for new work."""
        self.item("pr-340", node="waiting", visit=4)
        self.pause()
        before = (self.rec(), self.queue())
        out = self.tick("work", D("snapshot", "manual", "pr-340",
                                  manual={"instruction": "x", "reason": "y"}))
        self.assertEqual((out["stopped"], out["steps"][0]["outcome"]), ("paused", "paused"))
        self.assertIn("no manual task", out["steps"][0]["why"])
        self.assertEqual((self.rec(), self.queue()), before)

    def test_paused_the_observe_lane_still_observes(self):
        self.pause("freeze")
        ex = Exec(0)
        self.tick("observe", D("snapshot"), executor=ex, engine=self.engine(snapshot=lambda s: 1))
        self.assertEqual(len(ex.calls), 1)


# =========================================================================== the real engine

class Real(Base):
    """Ticks decided by the REAL bin/workflow.py (its decide, hecho, decide_for, consider and
    render_args, on the repo's workflow.json) over a fixture state in the temp ORCH_DIR; only the
    executor and the spawner are fakes that write what each node's row of §4.3 says it writes."""

    def setUp(self):
        super().setUp()
        import workflow  # noqa: PLC0415 - the engine, for real
        self.workflow = workflow
        st.init()
        self.engine_ = runner.Engine()

    def real_tick(self, lane, **kw):
        kw.setdefault("executor", must_not_run)
        kw.setdefault("spawner", must_not_run)
        return runner.tick(lane, engine=self.engine_, clock=self.clock, rng=self.rng, **kw)

    def snapshot(self, **extra) -> dict:
        snap = {"schema": 1, "fetched_at": iso(self.clock()), "counts": {}, "issues": [],
                "prs": [], "pr_comments": {}, "pr_reviews": {}, "issue_comments": {},
                "checks": {}}
        snap.update(extra)
        st.write("snapshot", snap, "fake:snapshot")
        return snap

    def worktree_at(self, name: str, branch: str) -> tuple[Path, str, str]:
        wt = self.tmp / name
        env = self.git_env()
        subprocess.run(["git", "init", "-q", "-b", branch, str(wt)], check=True, env=env)
        (wt / "a.txt").write_text(name + "\n")
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(wt), "commit", "-qm", "base"], check=True, env=env)

        def rev(spec):
            return subprocess.run(["git", "-C", str(wt), "rev-parse", spec], check=True,
                                  capture_output=True, text=True, env=env).stdout.strip()
        return wt, rev("HEAD"), rev("HEAD^{tree}")

    def pr_item(self, n: int, wt: Path, head: str, **fields) -> dict:
        rec = work.new_record(f"pr-{n}", created_by="adopt", now=iso(NOW - 3600), pr=n,
                              issue=None, branch=f"fix/{n}-thing", worktree=str(wt),
                              node=fields.pop("node", "waiting"))
        rec.update(fork_head=head, fork_expect=head, pr_known_since=iso(NOW - 3600),
                   title=f"PR {n}")
        rec.update(fields)
        st.write(f"work/pr-{n}", rec, "test:seed")
        return rec


class Observe(Real):
    def test_snapshot_then_adopt_triage_select_in_one_tick(self):
        """M2, with the real engine: the observe lane has no budget stop - its four observers run
        in order every tick, even when each takes longer than LANE_BUDGET_OBSERVE_S."""
        os.environ["LANE_BUDGET_OBSERVE_S"] = "30"

        def observer(call):
            script = Path(call["argv"][1]).name
            if script == "snapshot.py":
                self.snapshot()
            elif script == "adopt.py":
                st.mark("adopt", **st.inputs("adopt"))
            elif script == "triage.py":
                st.mark("triage", **st.inputs("triage"), legacy_before=iso(NOW))
            elif script == "select.py":
                st.write("selection", {"schema": 1, "at": iso(self.clock()),
                                       "inputs": st.inputs("select"),
                                       "pick": {"kind": "none", "reason": "test"},
                                       "consumed_at": None, "consumed_by": None,
                                       "consumed_note": None}, "fake:select")

        ex = Exec(0, effect=observer, clock=self.clock, takes=60)
        out = self.real_tick("observe", executor=ex)
        self.assertEqual([Path(c["argv"][1]).name for c in ex.calls],
                         ["snapshot.py", "adopt.py", "triage.py", "select.py"])
        self.assertEqual([s["outcome"] for s in out["steps"]], ["done"] * 4)
        self.assertEqual(out["stopped"], "nothing-eligible")
        decided = [h["node"] for h in self.history() if h["action"] == "decide"]
        self.assertEqual(decided, ["snapshot", "adopt", "triage", "select", None],
                         "one decide line per decision (F74)")


class WorkFixture(Real):
    """One open PR of ours at waiting with one new CodeRabbit finding, its worktree, a snapshot
    and a current triage mark: what take needs (no test of its own)."""

    def fixture(self):
        wt, head, tree = self.worktree_at("wt-340", "fix/340-thing")
        self.snapshot(prs=[{"number": 340, "title": "PR 340", "author": "me",
                            "head": "fix/340-thing", "base": "develop", "draft": False,
                            "sha": head, "pushed_at": iso(NOW - 1800),
                            "created_at": iso(NOW - 7200), "updated_at": iso(NOW - 600),
                            "mergeable": True, "files": ["a.txt"], "closing_issues": []}],
                      pr_comments={"340": [{"id": 111, "author": "coderabbitai[bot]",
                                            "created_at": iso(NOW - 900), "path": "a.txt",
                                            "line": 1, "body": "Handle the error.",
                                            "body_sha256": "b",
                                            "url": "https://example.test/340/111",
                                            "in_reply_to_id": None}]})
        st.mark("triage", **st.inputs("triage"), legacy_before=iso(NOW - 86400))
        st.write("queue", [{"id": "cr-340-111", "kind": "coderabbit", "source": "inline",
                            "pr": 340, "issue": None, "path": "a.txt", "line": 1,
                            "created_at": iso(NOW - 900), "body_sha256": "b",
                            "source_url": "https://example.test/340/111", "status": "new",
                            "note": "", "stale": False, "legacy": False, "taken_by": None,
                            "taken_at": None, "done_sha": None}], "test:seed")
        self.pr_item(340, wt, head)
        return wt, head, tree

    def node_writes(self, call):
        node, key = call["env"]["ORCH_NODE"], call["env"]["ORCH_SUBJECT"]
        rec = st.read(f"work/{key}")
        if node == "take":
            rec["round"] = {"n": 1, "tasks": ["cr-340-111"], "taken_at": iso(self.clock()),
                            "from_head": rec["head"], "from_fork": rec["fork_head"],
                            "outcomes": {}, "replies": {}, "closed_at": None}
            queue = st.read("queue")
            queue[0].update(status="taken", taken_by=key, taken_at=iso(self.clock()))
            st.write("queue", queue, "fake:take")
        elif node == "brief":
            path = "briefs/work/pr-340/r1-fix.md"
            (self.orch / path).parent.mkdir(parents=True, exist_ok=True)
            (self.orch / path).write_text("the brief\n")
            rec["brief"] = {"path": path, "at": iso(self.clock()), "answers": [],
                            "inputs": rules.brief_inputs(rec, st.read("queue"),
                                                         st.read("snapshot"),
                                                         st.read("answers", {}))}
        st.write(f"work/{key}", rec, f"fake:{node}")


class Work(WorkFixture):
    def test_a_fix_round_starts_with_the_real_engine_and_waits_for_a_human(self):
        """take -> brief -> fix: MODEL_FIX unset, so fix is a manual task (D2) whose id and
        instruction are the engine's, and the item waits parked on its result."""
        self.fixture()
        seen = {}
        real_decide = self.workflow.decide

        def spy(view, lane, log=False):
            doc = real_decide(view, lane, log=log)
            if doc.get("accion") == "manual":
                seen.update(doc)
            return doc

        with mock.patch.object(self.workflow, "decide", spy):
            out = self.real_tick("work", executor=Exec(0, effect=self.node_writes))
        self.assertEqual([(s["accion"], s["node"], s["outcome"]) for s in out["steps"]],
                         [("run", "take", "advanced"), ("run", "brief", "advanced"),
                          ("manual", "fix", "manual")])
        self.assertEqual(out["stopped"], "nothing-eligible")
        tasks = self.tasks("manual")
        self.assertEqual(list(tasks), [seen["manual"]["task_id"]],
                         "the runner's id is the engine's")
        task = tasks[seen["manual"]["task_id"]]
        self.assertEqual(task["instruction"], seen["manual"]["instruction"])
        self.assertIn("briefs/work/pr-340/r1-fix.md", task["instruction"])
        rec = self.rec()
        self.assertEqual((rec["node"], rec["parked"]["wake_on"], rec["rondas"]),
                         ("brief", "result", {"take": 1, "brief": 1}))

    def test_a_human_records_the_manual_fix_the_runner_asked_for(self):
        """NR-12 (`work.py record` accepts a result only for the step the loop waits for: W:next,
        W:manual[node] or an open manual task): the real engine and runner make the manual fix -
        W:next and W:manual[fix] written with the task, in one transaction - so the human's real
        `work.py record` of that fix is accepted, consumed, and moves the item into fix."""
        wt, head, _tree = self.fixture()
        out = self.real_tick("work", executor=Exec(0, effect=self.node_writes))
        self.assertEqual([(s["accion"], s["node"]) for s in out["steps"]][-1], ("manual", "fix"))
        (tid,) = self.tasks("manual")
        rec = self.rec()
        self.assertEqual((rec["next"]["node"], rec["next"]["run_visit"], rec["manual"]["fix"]),
                         ("fix", rec["visit"] + 1, {**rec["manual"]["fix"], "task": tid}))
        (wt / "a.txt").write_text("the error is handled\n")      # the human's fix, committed
        subprocess.run(["git", "-C", str(wt), "commit", "-qam", "handle the error"], check=True,
                       env=self.git_env())
        proc = subprocess.run([sys.executable, str(WORK_PY), "record", "pr-340", "fix",
                               "--status", "DONE", "--task", "cr-340-111=fixed"],
                              capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        done = runner.consume_results(NOW, engine=self.engine_)
        self.assertEqual([d["outcome"] for d in done], ["advanced"])
        rec = self.rec()
        self.assertEqual((rec["node"], rec["parked"], rec["round"]["outcomes"]["cr-340-111"]
                          ["outcome"]), ("fix", None, "fixed"))
        self.assertEqual(self.tasks("manual")[tid]["status"], "done")
        fixed = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], check=True,
                               capture_output=True, text=True, env=self.git_env()).stdout.strip()
        self.assertEqual(rec["round"]["fix_head"], fixed, "work.py record's, kept by consume")

    def test_the_agent_is_spawned_with_the_arguments_the_engine_renders(self):
        """MODEL_FIX set: the engine decides spawn; the argv carries the lease and the slot's
        target dir (§6.6, rendered by the engine), and the next decision finds the item busy."""
        os.environ["MODEL_FIX"] = "prov/m1"
        self.fixture()
        spawned = []

        def spawner(argv, env, log_path):
            spawned.append((argv, env))
            return 424242

        rendered = []
        real_render = self.workflow.render_args

        def render(view, node, subject, lane, *args, **kw):
            rendered.append((node, subject, lane, kw))
            return real_render(view, node, subject, lane, *args, **kw)

        with mock.patch.object(self.workflow, "render_args", render):
            out = self.real_tick("work", executor=Exec(0, effect=self.node_writes),
                                 spawner=spawner)
        self.assertEqual([s["node"] for s in out["steps"]], ["take", "brief", "fix"])
        target = str(self.orch / "targets" / "slot-1")
        self.assertIn(("fix", "pr-340", "work",
                       {"lease": st.read("slots/1")["lease"], "target_dir": target}), rendered,
                      "§6.6: the runner asks the engine to render the agent's argv")
        self.assertEqual(out["steps"][-1]["outcome"], "spawned")
        [(argv, env)] = spawned
        slot = st.read("slots/1")
        self.assertEqual(argv[1], str(BIN / "agent_run.py"))
        self.assertEqual(argv[argv.index("--lease") + 1], slot["lease"])
        self.assertEqual(argv[argv.index("--target-dir") + 1], target)
        self.assertEqual(argv[argv.index("--model") + 1], "prov/m1")
        self.assertEqual(argv[argv.index("--visit") + 1], "3")
        self.assertFalse([a for a in argv if "{" in a], "a placeholder was left unrendered")
        self.assertEqual(env["CARGO_TARGET_DIR"], target)
        out = self.real_tick("work", executor=must_not_run, spawner=must_not_run)
        self.assertEqual(out["steps"], [], "a leased item is busy: no second paid fix")

    def test_ask_records_the_engines_question_for_a_draft_idle_pr(self):
        """E2 (the 14-day draft rule): ask is manual (D3) and its record is the question the
        engine rendered - source draft-idle, about = the PR's updated_at."""
        wt, head, _tree = self.worktree_at("wt-341", "fix/341-thing")
        stale = iso(NOW - 20 * 86400)
        self.snapshot(prs=[{"number": 341, "title": "PR 341", "author": "me",
                            "head": "fix/341-thing", "base": "develop", "draft": True,
                            "sha": head, "pushed_at": stale, "created_at": stale,
                            "updated_at": stale, "mergeable": True, "files": [],
                            "closing_issues": []}])
        st.mark("triage", **st.inputs("triage"), legacy_before=iso(NOW - 86400))
        self.pr_item(341, wt, head)
        out = self.real_tick("work")
        self.assertEqual([(s["accion"], s["node"]) for s in out["steps"]], [("manual", "ask")])
        r = st.read("answers")["ask-pr-341-v1"]
        self.assertEqual((r["source"], r["about"], r["node"], r["answer"]),
                         ("draft-idle", stale, "waiting", None))
        self.assertIn("#341", r["question"])
        self.assertEqual(self.rec("pr-341")["parked"]["wake_on"], "answer")
        (task,) = [t for t in self.tasks("manual").values() if t["node"] == "ask"]
        self.assertTrue(r["question"].endswith("?"), r["question"])
        self.assertIn(r["question"] + " Then: python3 bin/work.py answer pr-341",
                      task["instruction"])
        self.assertNotIn("?.", task["instruction"])


class Closing(Real):
    def gh_stub(self, body: str, *, rc: int = 0, stderr: str = "") -> Path:
        stub = self.tmp / "bin-outside-path" / "gh"
        stub.parent.mkdir(exist_ok=True)
        stub.write_text("#!/bin/sh\n"
                        f"cat <<'JSON'\n{body}\nJSON\n"
                        + (f"echo {json.dumps(stderr)} >&2\n" if stderr else "")
                        + f"exit {rc}\n")
        stub.chmod(0o755)
        os.environ["GH_BIN"] = str(stub)
        return stub

    def test_a_successful_close_moves_the_item_and_clears_its_failures(self):
        """RN-4: close.py closes the item and exits 0 (item_closed holds): the item enters
        `close`, close's attempts and backoffs - the github one included - go, and the step is
        done, not "aborted" as if a human had moved it."""
        wt, head, _tree = self.worktree_at("wt-340", "fix/340-thing")
        self.pr_item(340, wt, head, node="waiting", visit=4)
        self.snapshot(prs=[])                                   # PR 340 left the open list
        past = iso(time.time() - 60)
        st.write("backoff", {"github": {"failures": 5, "until": past, "escalated": False},
                             "node:close:pr-340": {"failures": 2, "until": past,
                                                   "escalated": False}}, "test:seed")
        st.write("attempts", {"close:pr-340": {"count": 1, "retry_after": past}}, "test:seed")
        self.gh_stub('{"number": 340, "state": "closed", "merged": true, '
                     '"merged_at": "2026-12-01T10:00:00Z", "closed_at": "2026-12-01T10:00:00Z"}')
        out = runner.tick("work", engine=self.engine_, clock=time.time, rng=self.rng,
                          spawner=must_not_run, max_steps=1)
        self.assertEqual([(s["node"], s["rc"], s["outcome"]) for s in out["steps"]],
                         [("close", 0, "done")])
        rec = self.rec()
        self.assertEqual(rec["closed"]["outcome"], "merged")
        self.assertEqual((rec["node"], rec["visit"], rec["next"]), ("close", 5, None))
        self.assertEqual((self.attempts(), self.backoff()), ({}, {}))

    def test_a_pr_or_issue_github_does_not_have_escalates_once_and_backs_off_only_close(self):
        """RN-5 (the coordinator's ruling): a 404/410 is this item's problem, not GitHub's: W:gone
        records the object missing, one question asks a human, only close's own node backs off -
        never the github backoff every GitHub node of every item waits on - and nothing is
        concluded automatically."""
        wt, head, tree = self.worktree_at("wt-259", "fix/259-runner-pitch")
        rec = work.new_record("issue-259", created_by="migrate", now=iso(NOW - 7200),
                              issue=259, branch="fix/259-runner-pitch", worktree=str(wt),
                              node="claimed",
                              parked={"reason": "adopted-branch", "wake_on": "human",
                                      "node": None})
        rec.update(head=head, head_tree=tree, dirty=False, on_branch=True)
        st.write("work/issue-259", rec, "test:seed")
        self.snapshot(issues=[])                                # #259 left the open list
        self.gh_stub('{"message": "This issue was deleted", "status": "410"}', rc=1,
                     stderr="gh: This issue was deleted (HTTP 410)")
        for _ in range(2):
            self.real_tick("work", executor=runner.run_subprocess)
        b = self.backoff()
        self.assertEqual(sorted(b), ["node:close:issue-259"], "the github backoff grew")
        self.assertTrue(b["node:close:issue-259"]["escalated"])
        rec = self.rec("issue-259")
        self.assertEqual((rec["gone"]["missing"], rec["gone"]["status"]), (True, 410))
        self.assertIsNone(rec["closed"], "nothing concluded automatically")
        questions = self.tasks("question")
        self.assertEqual(len(questions), 1, questions)
        self.assertIn("410", next(iter(questions.values()))["reason"])

    def test_a_claim_select_no_longer_picks_is_withdrawn(self):
        """RN-6: select replaced its pick; the claim task of the old pick is withdrawn, so the
        queue never offers a claim nobody should make."""
        self.snapshot()

        def pick(n):
            st.write("selection", {"schema": 1, "at": iso(time.time()),
                                   "inputs": st.inputs("select"),
                                   "pick": {"kind": "issue", "issue": n, "cost": 0,
                                            "reason": "test"},
                                   "open_ours": 0, "room": 100, "consumed_at": None,
                                   "consumed_by": None, "consumed_note": None}, "test:select")

        for n in (380, 381):
            pick(n)
            self.real_tick("work")
        claims = {t["id"]: t for t in self.queue() if t.get("node") == "claim"}
        self.assertEqual(claims["man-claim-issue-381-none-v0"]["status"], "new")
        old = claims["man-claim-issue-380-none-v0"]
        self.assertEqual(old["status"], "dismissed")
        self.assertIn("380", old["note"])

    def test_a_record_that_does_not_parse_is_named_in_a_question(self):
        """M-8 through the real engine: it skips the unreadable record; the runner opens one
        question for it, once."""
        wt, head, _tree = self.worktree_at("wt-340", "fix/340-thing")
        self.pr_item(340, wt, head)
        path = self.orch / "state" / "work" / "pr-340.json"
        good = path.read_text()
        path.write_text("{torn")
        for _ in range(2):
            self.real_tick("work")
        qs = self.tasks("question")
        self.assertEqual(list(qs), ["q-pr-340-record-v0-n1"])
        self.assertIn("unreadable work record", qs["q-pr-340-record-v0-n1"]["reason"])
        path.write_text(good)                                    # REG-2: repaired by hand
        self.real_tick("work")
        q = self.tasks("question")["q-pr-340-record-v0-n1"]
        self.assertEqual((q["status"], q["note"]), ("done", "the record is readable again"))

    def test_a_torn_slot_is_named_in_a_question_until_it_is_repaired(self):
        """Through the real engine: a slot file that does not parse leaves every item's busy
        check unknown (M-10), so the lane stops for everyone - one question names the slot, and
        it closes on the first tick that finds the slot readable again (a human removed it)."""
        wt, head, _tree = self.worktree_at("wt-340", "fix/340-thing")
        self.pr_item(340, wt, head)
        path = self.orch / "state" / "slots" / "2.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{torn")
        for _ in range(2):
            self.real_tick("work")
        slot_qs = {k: v for k, v in self.tasks("question").items() if k.startswith("q-slot-")}
        self.assertEqual(list(slot_qs), ["q-slot-2-n1"])
        self.assertEqual(slot_qs["q-slot-2-n1"]["status"], "new")
        path.unlink()
        self.real_tick("work")
        self.assertEqual(self.tasks("question")["q-slot-2-n1"]["status"], "done")


class Heavy(Real):
    def test_one_e2e_per_tick_in_fifo_order(self):
        """F44 with the real engine: the heavy lane runs one gate-e2e per tick, the oldest
        arrival at gate first; it neither reaps nor consumes."""
        for n, age in ((340, 600), (341, 1200)):
            wt, head, tree = self.worktree_at(f"wt-{n}", f"fix/{n}-thing")
            self.pr_item(n, wt, head, node="gate", visit=5, node_since=iso(NOW - age),
                         verdicts={"fast": {"sha": head, "tree": tree, "verdict": "green",
                                            "behind": 0, "files": ["src/a.rs"]},
                                   "e2e": None, "review": None})
        lease.acquire("pr-399", "fix", 1, 3600, visit=1, now=NOW - 3600)   # unbound and late
        self.result("L-pending", subject="pr-399")

        def e2e(call):
            key = call["env"]["ORCH_SUBJECT"]
            rec = st.read(f"work/{key}")
            rec["verdicts"]["e2e"] = {"sha": rec["head"], "tree": rec["head_tree"],
                                      "verdict": "green"}
            st.write(f"work/{key}", rec, "fake:gate-e2e")

        order = []
        for _ in range(2):
            ex = Exec(0, effect=e2e)
            out = self.real_tick("heavy", executor=ex)
            self.assertEqual((len(ex.calls), out["stopped"]), (1, "max-steps"))
            self.assertEqual(Path(ex.calls[0]["argv"][1]).name, "gate_e2e.py")
            order.append(ex.calls[0]["env"]["ORCH_SUBJECT"])
        self.assertEqual(order, ["pr-341", "pr-340"])
        self.assertEqual({self.rec(k)["node"] for k in order}, {"gate-e2e"})
        self.assertEqual(st.read("slots/1")["state"], "leased", "the heavy lane reaped")
        self.assertEqual(st.list_names("results/"), ["results/L-pending"], "it consumed")


class FixRound(WorkFixture):
    """F20's runner half, decided end to end by the real engine: waiting -> take -> brief -> fix
    -> gate -> gate-e2e (the heavy lane) -> publish-update -> reply -> done -> waiting. The fake
    executor writes each node's escribe fields (§4.3); the human's fix is a commit and the real
    `work.py record`; the agent's is what agent_run writes (a result and the release)."""

    def lane_writes(self, call):
        node, key = call["env"]["ORCH_NODE"], call["env"]["ORCH_SUBJECT"]
        if node in ("take", "brief"):
            return self.node_writes(call)
        rec = st.read(f"work/{key}")
        rnd = rec["round"]
        if node in ("gate", "gate-e2e"):
            rec["verdicts"]["fast" if node == "gate" else "e2e"] = {
                "sha": rec["head"], "tree": rec["head_tree"], "verdict": "green", "behind": 0,
                "files": ["a.txt"], "at": iso(self.clock())}
        elif node == "publish-update":
            rec["published"] = {"sha": rec["head"], "tree": rec["head_tree"],
                                "at": iso(self.clock()), "pr": 340, "mode": "update"}
            rec["fork_head"] = rec["fork_expect"] = rec["head"]
        elif node == "reply":
            rnd["replies"] = {t: {"comment_id": 1, "url": "u", "at": iso(self.clock())}
                              for t in rnd["outcomes"]}
        elif node == "done":
            rnd["closed_at"] = iso(self.clock())
            queue = st.read("queue")
            queue[0].update(status="done", done_sha=rec["published"]["sha"])
            st.write("queue", queue, "fake:done")
        st.write(f"work/{key}", rec, f"fake:{node}")

    def walk(self, **kw):
        return self.real_tick("work", executor=Exec(0, effect=self.lane_writes),
                              budget_s=10_000, **kw)

    def finish(self):
        out = self.walk()
        self.assertEqual([(s["accion"], s["node"]) for s in out["steps"]], [("run", "gate")],
                         "the result was consumed before the first decision, then gate")
        self.assertEqual(self.rec()["node"], "gate")
        out = self.real_tick("heavy", executor=Exec(0, effect=self.lane_writes))
        self.assertEqual([s["node"] for s in out["steps"]], ["gate-e2e"])
        out = self.walk()
        self.assertEqual([(s["accion"], s["node"]) for s in out["steps"]],
                         [("run", "publish-update"), ("run", "reply"), ("run", "done"),
                          ("advance", "waiting")])
        rec = self.rec()
        self.assertEqual((rec["node"], rec["rondas"], rec["next"], rec["parked"]),
                         ("waiting", {}, None, None))
        self.assertEqual(rec["round"]["outcomes"]["cr-340-111"]["outcome"], "fixed")
        self.assertTrue(rec["round"]["closed_at"])
        self.assertEqual(self.tasks()["cr-340-111"]["status"], "done")
        self.assertEqual((self.attempts(), self.backoff()), ({}, {}))
        self.assertEqual(st.list_names("results/"), [])
        visits = [h["visit"] for h in self.history() if h["action"] == "runner:advance"
                  and "visit" in h]
        self.assertEqual(visits, sorted(visits), "W:visit only increases")

    def test_the_fix_round_lane_runs_end_to_end_with_a_manual_fix(self):
        wt, _head, _tree = self.fixture()
        out = self.walk()
        self.assertEqual([(s["accion"], s["node"]) for s in out["steps"]],
                         [("run", "take"), ("run", "brief"), ("manual", "fix")])
        self.commit(wt)
        self.walk()                                      # a tick between the commit and the record
        proc = subprocess.run([sys.executable, str(WORK_PY), "record", "pr-340", "fix",
                               "--status", "DONE", "--task", "cr-340-111=fixed"],
                              capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.finish()
        self.assertEqual([t["status"] for t in self.tasks("manual").values()], ["done"])

    def test_the_fix_round_lane_runs_end_to_end_with_an_agent(self):
        os.environ["MODEL_FIX"] = "prov/m1"
        wt, head, _tree = self.fixture()
        out = self.walk(spawner=lambda argv, env, log: 424242)
        self.assertEqual([(s["node"], s["outcome"]) for s in out["steps"]],
                         [("take", "advanced"), ("brief", "advanced"), ("fix", "spawned")])
        slot = st.read("slots/1")
        new_head = self.commit(wt)
        tree = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD^{tree}"], check=True,
                              capture_output=True, text=True, env=self.git_env()).stdout.strip()
        with st.transaction("agent:result"):            # agent_run: the result and the release
            st.write(f"results/{slot['lease']}", {
                "schema": 1, "lease": slot["lease"], "kind": "agent", "subject": "pr-340",
                "node": "fix", "visit": 3, "ended_at": iso(NOW), "exit": 0, "status": "DONE",
                "head_before": head, "head": new_head, "tree": tree, "progress": True,
                "dirty": False, "model": "prov/m1", "fork_head": head, "fork_read": True,
                "tasks": {"cr-340-111": {"outcome": "fixed", "note": "handled"}},
                "consumed_at": None, "refused": None}, "agent:result")
            lease.release(slot["lease"], "DONE")
        self.finish()


# =========================================================================== crash (B1)

DRIVER = r'''
import json, os, signal, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import test_runner as T
import runner
decision = json.loads(sys.argv[3])

def killing_executor(argv, env, timeout_s, log_path, on_start):
    runner.run_subprocess(argv, env, timeout_s, log_path, on_start)
    os.kill(os.getpid(), signal.SIGKILL)   # the runner dies between the child's exit and advance

runner.tick("work", decider=T.Script(decision), executor=killing_executor,
            engine=T.FakeEngine(), clock=lambda: T.NOW)
'''

CTRL_C_DRIVER = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import test_runner as T
import runner
runner.tick("work", decider=T.Script(json.loads(sys.argv[3])), executor=runner.run_subprocess,
            engine=T.FakeEngine(), clock=lambda: T.NOW)
'''

OUTCOMES = {
    "take": r'''
rec["round"] = {"n": 1, "tasks": ["cr-340-111"], "taken_at": "2026-12-01T11:59:00Z",
                "from_head": rec["head"], "from_fork": rec["fork_head"], "outcomes": {},
                "replies": {}, "closed_at": None}
''',
    "brief": r'''
import rules
path = "briefs/work/pr-340/r1-fix.md"
os.makedirs(os.path.join(os.environ["ORCH_DIR"], "briefs/work/pr-340"), exist_ok=True)
open(os.path.join(os.environ["ORCH_DIR"], path), "w").write("the brief, with the answer\n")
rec["brief"] = {"path": path, "at": "2026-12-01T11:59:00Z", "answers": ["ask-pr-340-v5"],
                "inputs": rules.brief_inputs(rec, state.read("queue", []),
                                             state.read("snapshot"), state.read("answers", {}))}
''',
    "publish-update": r'''
rec["published"] = {"sha": "9" * 40, "tree": rec["head_tree"], "at": "2026-12-01T11:59:00Z",
                    "pr": 340, "mode": "update"}
rec["fork_head"] = rec["fork_expect"] = "9" * 40
''',
}
class Crash(Base):
    def run_killed(self, step: str, edge: str, **fields) -> None:
        node = step
        self.item("pr-340", **fields)
        script = self.tmp / f"node-{node}.py"
        script.write_text("import os, sys\nsys.path.insert(0, %r)\nimport state\n"
                          "def apply(rec):\n%s\n    return rec\n"
                          "state.update('work/pr-340', apply, 'node:%s')\n"
                          % (str(BIN), textwrap.indent(OUTCOMES[node].strip(), "    "), node))
        driver = self.tmp / "driver.py"
        driver.write_text(DRIVER)
        decision = D(node, script=str(script), args=[], edge=edge)
        proc = subprocess.run([sys.executable, str(driver), str(ROOT / "tests"), str(BIN),
                               json.dumps(decision)], capture_output=True, text=True,
                              env=dict(os.environ), timeout=120)
        self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr)

    def test_runner_killed_between_child_exit_and_advance(self):
        """B1: the next tick clears the stale marker without an attempt and advances through
        W:next, without running the node again - after take (whose own run falsifies E7), after
        brief (an answered ask), after publish-update (an irreversible push)."""
        answered = {"ask-pr-340-v5": {"id": "ask-pr-340-v5", "kind": "question",
                                      "subject": "pr-340", "node": "fix", "visit": 5,
                                      "source": "agent", "question": "q", "answer": "yes",
                                      "answer_at": iso(NOW - 60), "consumed_at": None}}
        cases = (("take", "E7 waiting→take", {"node": "waiting", "visit": 0}),
                 ("brief", "E35 ask→brief", {"node": "ask", "visit": 5,
                                             "round": self.round_()}),
                 ("publish-update", "E27 gate-e2e→publish-update",
                  {"node": "gate-e2e", "visit": 8, "round": self.round_()}))
        st.init()
        st.write("answers", answered, "test:seed")
        for node, edge, fields in cases:
            with self.subTest(node=node):
                st.write("attempts", {}, "test:reset")
                self.run_killed(node, edge, **fields)
                rec = self.rec()
                self.assertEqual((rec["node"], rec["visit"]), (fields["node"], fields["visit"]),
                                 "the advance happened before the kill")
                self.assertEqual(rec["next"]["node"], node)
                self.assertEqual(rec["next"]["run_visit"], fields["visit"] + 1)
                self.assertIsNotNone(rec["running"], "the killed runner left its marker")
                self.assertFalse(lease.identity_matches(rec["running"]), "the child exited")
                out = runner.tick("work", engine=runner.Engine(), clock=self.clock,
                                  rng=self.rng, executor=must_not_run, spawner=must_not_run,
                                  max_steps=1)       # the REAL engine's B1 rule
                rec = self.rec()
                self.assertEqual((rec["node"], rec["visit"]), (node, fields["visit"] + 1))
                self.assertIsNone(rec["running"])
                self.assertIsNone(rec["next"])
                self.assertEqual(self.attempts(), {})
                self.assertEqual([s["outcome"] for s in out["steps"]], ["advanced"])


# =========================================================================== the command line

class Cli(Base):
    def run_cli(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(RUNNER_PY), *args], capture_output=True,
                              text=True, env=dict(os.environ), timeout=60)

    def test_help_and_usage(self):
        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("EXIT CODES", proc.stdout)
        for argv in ((), ("--lane", "nope"), ("--lane", "work", "--budget-s", "abc"),
                     ("--lane", "work", "--max-steps", "0"), ("--reap", "--consume"),
                     ("--slot", "1")):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv).returncode, 2)

    def test_an_unreadable_state_is_6(self):
        """A torn queue makes the decision impossible (6), but the tick reaps first: a corrupt
        concept must not keep a dead agent's slot (v2.2, FD-1)."""
        st.init()
        child = subprocess.Popen(["sleep", "30"])
        doc = self.bound_lease(child.pid)
        child.kill()
        child.wait()
        (self.orch / "state" / "queue.json").write_text("{not json")
        proc = self.run_cli("--lane", "work")
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(st.read(f"slots/{doc['n']}")["state"], "free", "the reaper ran")

    def test_an_invalid_graph_is_1_and_an_unreadable_view_is_6(self):
        for exc, code in (("InvalidGraph", 1), ("Unreadable", 6)):
            with self.subTest(exc=exc):
                engine = FakeEngine()

                def boom(view, lane, log=False, exc=exc):
                    raise getattr(FakeEngine, exc)("broken")

                engine.decide = boom
                with mock.patch.object(runner, "Engine", lambda: engine), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(runner.main(["--lane", "observe"]), code)

    def test_reap_and_consume_commands(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=3, now=NOW)
        self.result(held["lease"])
        with mock.patch.object(runner, "Engine", lambda: self.engine()), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(runner.main(["--consume"]), 0)
            self.assertEqual(runner.main(["--reap", "--slot", "1"]), 0)
        self.assertEqual(self.rec()["node"], "fix")
        self.assertIn(held["lease"], out.getvalue())


class Robust(Base):
    def test_a_lock_directory_that_cannot_be_made_is_6(self):
        (self.orch / "locks").write_text("not a directory")
        proc = subprocess.run([sys.executable, str(RUNNER_PY), "--lane", "work"],
                              capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_a_slot_unreadable_while_draining_is_never_signalled(self):
        self.item("pr-340", node="brief", visit=2, round=self.round_())
        child = self.spawn(["sleep", "60"])
        doc = self.bound_lease(child.pid, heartbeat=iso(NOW - 400))
        (self.orch / "state" / "slots" / "1.json").write_text("{torn")
        with mock.patch.object(lease, "leases", lambda: {1: doc}), \
                mock.patch.object(lease, "signal", must_not_run):
            done = runner.reap_all(NOW, engine=self.engine())
        self.assertEqual(done[0]["action"], "none")
        self.assertIsNone(child.poll())

    def test_a_manual_node_waits_for_its_result_even_when_its_provider_cools(self):
        """implement is modo manual (D3): its task is not the provider's, so it never waits on a
        cooldown (only an auto node made manual by a cooling provider does)."""
        os.environ["MODEL_IMPLEMENT"] = "prov/m2"
        self.item("issue-380", node="brief", visit=1)
        st.write("backoff", {"provider:prov/m2": {"failures": 5, "until": iso(NOW + 900)}},
                 "test:seed")
        self.tick("work", D("implement", "manual", "issue-380",
                            manual={"instruction": "x", "reason": "modo manual (D3)"}))
        self.assertEqual(self.rec("issue-380")["parked"]["wake_on"], "result")

    def test_a_node_runs_when_its_log_cannot_be_written(self):
        self.item("pr-340", node="fix", visit=4)
        (self.orch / "logs").mkdir()
        (self.orch / "logs" / "nodes").write_text("not a directory")
        script = self.tmp / "ok.py"
        script.write_text("print('fine')\n")
        with contextlib.redirect_stderr(io.StringIO()):
            out = self.tick("work", D("gate", script=str(script), args=[]),
                            executor=runner.run_subprocess,
                            engine=self.engine(gate=lambda s: True))
        self.assertEqual((out["steps"][0]["rc"], out["steps"][0]["outcome"]), (0, "advanced"))


class Wrappers(unittest.TestCase):
    LANES = {"watch.sh": "observe", "pipeline.sh": "work", "gate_e2e_queue.sh": "heavy"}

    def test_each_wrapper_execs_the_runner_for_its_lane(self):
        for name, lane in self.LANES.items():
            with self.subTest(wrapper=name):
                path = BIN / name
                self.assertEqual(path.stat().st_mode & 0o777, 0o755)
                body = [x for x in path.read_text().splitlines()
                        if x.strip() and not x.startswith("#")]
                self.assertEqual(len(body), 3, body)
                self.assertTrue(body[0].startswith("HERE="))
                self.assertEqual(body[1], '. "$HERE/paths.sh"')
                self.assertEqual(body[2], f'ORCH_WRAPPER={name} exec python3 "$HERE/runner.py" '
                                          f'--lane {lane} "$@"', "RN-8: the wrapper marks its tick")
                with tempfile.TemporaryDirectory() as orch:
                    proc = subprocess.run(["bash", str(path), "--help"], capture_output=True,
                                          text=True, timeout=60,
                                          env={"PATH": os.environ["PATH"], "HOME": orch,
                                               "ORCH_DIR": orch})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("--lane", proc.stdout)


if __name__ == "__main__":
    unittest.main()
