#!/usr/bin/env python3
"""runner.py - the loop: one level-triggered tick of a lane, under locks, with leases, backoff
and pause.

WHY: v1 had no runner. Cron registered scripts that did not exist and the loop was a human (F20,
F21): nobody reaped a crashed agent, nothing consumed an agent's result, nobody backed off when
GitHub was down (F40), and two cron jobs could decide at once (F22). The runner is the controller of
docs/loop-v2.md §6: every step re-reads the state from disk, asks the engine (bin/workflow.py, the
C4 API of §5) what to do with it, acts, and records the outcome; a crash at any instant leaves a
state the next tick resumes from (W:next, B1). It never decides by itself which node is next: it
only executes what the engine decided, and applies the exit-code policy of §6.4 to the result.

WHAT (docs/loop-v2.md §6, §7.4)
  the tick        1 the lane lock; 2 the effective policy (and one question while it has problems,
                  B7, asked again if they come back) - a tick no lane wrapper started (RN-8)
                  writes and asks nothing and decides on the recorded policy; 3 stale W:running
                  markers of the lane cleared (no attempt, W:next kept, B1); 4 observe/work: the
                  reaper (§6.8); 5 work: the results consumed (§6.7) and the
                  manual tasks of nodes that run automatically again withdrawn (§6.9, M7) - and
                  `new` claim tasks select no longer picks, unless a fix/<N>-* branch exists
                  (RN-6, REG-4); never a taken task, nor one whose item a human parked; 6
                  work/heavy: every item that is not busy measured with no lock (M15); 7 the loop:
                  [work: consume again (B5)] -> under the ONE decision lock: View.load -> decide ->
                  the act's claim; then the act -> the exit-code policy. It stops at the step
                  budget, at the time budget (work and heavy only, M2), when nothing is eligible,
                  while paused on an effectful decision, or on a decision repeated in one tick.
                  A work record the engine skips or lists as malformed gets one question (M-8),
                  and so does a malformed slot (q-slot-<n>-n<k>); both close by themselves once
                  it reads fine (REG-2). The capacity waits a decision reports `woken` are
                  unparked, their questions done and their stall clocks restarted (REG-3).
  the acts        advance (one transaction, compare-and-set on W:visit; it closes the node's
                  open manual task, m-13), run a script node
                  (W:next, then W:running with the child's identity, a timeout that kills its
                  group - and so does any interruption, Ctrl-C included, before the claim goes:
                  RN-1), spawn an agent (W:next, lease.acquire, a detached setsid wrapper whose
                  log is opened O_APPEND and which inherits no descriptor but 0-2: never the
                  cron flock, OP-9), manual (one task per step, the item parked), escalate (one
                  question, the item parked; a global node never parks).
  the reaper      a lease whose holder is gone is freed (an attempt; a backoff, no attempt,
                  after a reboot or for a lease never bound - the runner died before its spawn,
                  the class of a spawn that could not run at all);
                  one alive but silent or overdue is drained (lease.drain): TERM, then KILL
                  after REAP_GRACE_S; each act re-reads the slot in its transaction and acts only
                  on the lease, state and heartbeat it read (RN-9);
                  before a dead wrapper's lease is freed, what its group left (stopped forever
                  after a freeze) gets SIGKILL through lease.signal(..., orphans_started_before=
                  lease.orphan_bound(slot)) - the group and session of the lease's pgid, started
                  before the leader's last sign of life (OP-8); a v1-legacy lease ends only with
                  its process, counting nothing (round-2 note 6).
  consumption     one transaction per result (one that does not parse, or whose record cannot
                  be read, stays pending: RN-2; one that does not parse gets one question,
                  q-result-<lease>-n<k>, until it parses or is gone: REG-1): refused results
                  are archived with the reason (a
                  manual one keeps its task open, B2; a dirty DONE escalates, B7, and so does
                  an implement whose fork was not read, M-2), an accepted one is recorded and
                  advances its item; an accepted agent fix that is done records its head and
                  tree as round.fix_head and round.fix_tree (observers measure
                  W:fix_in_worktree from them); the refusal rule sees the queue (NR-9); an accepted
                  implement whose measured fork head (fork_read) is its head makes that head
                  the one the loop vouches for (PG-1). The runner
                  rewrites a policy.json it cannot read (FD-1).
  the policy      0 advances, or is refuted, or is "exit 0 without progress"; 1 (and 124, 127, a
                  signal, anything else) is an attempt with RETRY_DELAY_S unless its outcome is
                  recorded; 6 is a full-jitter backoff (node, github, provider), never an attempt;
                  2 escalates at once. A close whose GitHub object is gone (W:gone.missing,
                  RN-5) backs off only its node and asks a human once. A capacity wait (M-4)
                  parks the item on the capacity (wake_on capacity: not a human park, REG-3).
  pause           while locks/loop-paused exists no agent, GitHub writer or claim runs whatever
                  its efecto label (rules.pause_refusal, M-5), no manual task is created and no
                  escalation is raised; advances, consumption and the reaper go on (F15, D-f).
  The runner needs the engine for View.load, decide, decide_for, hecho and load_graph; it is
  imported when first used, and every entry point takes `engine=` (and `decider=`, `executor=`,
  `spawner=`, `clock=`, `rng=`, §6.14) so the tests never depend on it.

USAGE
  python3 bin/runner.py --lane observe|work|heavy [--budget-s S] [--max-steps N] [--dry-run]
  python3 bin/runner.py --reap [--slot N]
  python3 bin/runner.py --consume

ENVIRONMENT
  ORCH_DIR; ORCH_WRAPPER (set by bin/watch.sh, bin/pipeline.sh, bin/gate_e2e_queue.sh: only then
  is the environment the policy, RN-8); the policy (rules.POLICY_KEYS: SLOTS, MODEL_*,
  DISPATCH_NUDGES, AGENT_TURN_TIMEOUT_S, BACKOFF_BASE_S, ...); LANE_BUDGET_WORK_S (270),
  LANE_BUDGET_HEAVY_S (60) - LANE_BUDGET_OBSERVE_S is ignored (M2); LANE_MAX_STEPS_OBSERVE (10),
  LANE_MAX_STEPS_WORK (25), LANE_MAX_STEPS_HEAVY (1);
  REAP_GRACE_S (30), BACKOFF_CAP_S (3600), RETRY_DELAY_S (240), ORCH_JITTER_SEED (tests)

EXIT CODES
  0 the tick ran (or another tick held the lane)   1 the graph is invalid   2 usage
  6 the state could not be read or written, or the engine could not evaluate
"""
from __future__ import annotations

import argparse
import calendar
import contextlib
import fcntl
import hashlib
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import lease  # noqa: E402  agent leases: acquire, release, expired, signal
import rules  # noqa: E402  the shared rules (ids, refusal, providers, policy)
import state  # noqa: E402  the one writer of state/
import work  # noqa: E402  measure / apply_measure (M15)

LANES = ("observe", "work", "heavy")
ISO = "%Y-%m-%dT%H:%M:%SZ"
OPEN = ("new", "taken")
LIVE = ("leased", "draining")
GONE_REASONS = ("reboot", "pid-gone", "pid-reused", "unbound")
SILENT_REASONS = ("no-heartbeat", "deadline")
MAX_STEPS = {"observe": 10, "work": 25, "heavy": 1}
BUDGET_S = {"work": 270.0, "heavy": 60.0}       # the observe lane has no budget stop (M2)
# The one decision lock (F22): View.load -> decide -> the act's claim, one lane at a time, so two
# lanes never act on one item from two views of the disk. Held for seconds, never across a run.
DECIDE_LOCK = "decide.lock"
DECIDE_LOCK_WAIT_S = 60.0
STALL_PREFIXES = ("stalled", "no edge out of")
# §4.1 defaults: what a node omits (the engine's load_graph applies them too; a graph read without
# them must mean the same thing).
NODE_DEFAULTS = {"kind": "script", "script": None, "prompt": None, "args": [], "ambito": "item",
                 "carril": "work", "efecto": "local", "precondiciones": [],
                 "recursos": {"slot": False, "heavy": False, "github": False}, "requiere": [],
                 "timeout_s": 600, "si_falla": "retry", "reintentos_max": 2,
                 "si_falla_tras_reintentos": "escalate",
                 "si_6": {"backoff": "node", "escalar_tras": 8}, "max_rondas": None,
                 "inicia_ronda": False, "modo": "auto", "manual": None, "implemented": True,
                 "entrada": False, "terminal": False}


class EngineMissing(Exception):
    """bin/workflow.py cannot be imported or lacks the C4 API (exit 6: nothing could be decided)."""


class _Never(Exception):
    """An exception class nothing raises: the stand-in for an engine error the engine lacks."""


# --------------------------------------------------------------------------- small helpers

def iso(t: float | None = None) -> str:
    return time.strftime(ISO, time.gmtime(time.time() if t is None else t))


def epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(text, ISO)))
    except ValueError:
        return None


def knob(name: str, default: float, *, minimum: float = 0.0) -> float:
    """A number from the environment; unset, unparsable or below minimum is the default."""
    raw = (os.environ.get(name) or "").strip()
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        return float(default)
    return value if value >= minimum else float(default)


def default_rng() -> random.Random:
    """ORCH_JITTER_SEED (tests) makes the jitter deterministic; else the system's randomness."""
    seed = os.environ.get("ORCH_JITTER_SEED")
    if seed is None or not seed.strip():
        return random.SystemRandom()
    try:
        return random.Random(int(seed))
    except ValueError:
        return random.Random(seed)


def say(message: str) -> None:
    print(f"runner: {message}", flush=True)


def orch() -> Path:
    return state.root()


def _abs(path) -> str:
    p = Path(str(path))
    return str(p if p.is_absolute() else orch() / p)


def _short(text, n: int = 300) -> str:
    text = str(text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def log_line(lane: str, text: str) -> None:
    """logs/runner-<lane>.log: one text line per step (§6.13). A log that cannot be written costs
    a line on stderr, never the tick."""
    path = orch() / "logs" / f"runner-{lane}.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{iso()} {lane} {text}\n")
    except OSError as exc:
        print(f"runner: cannot write {path}: {exc}", file=sys.stderr)


# --------------------------------------------------------------------------- the engine (C4)

class Engine:
    """bin/workflow.py's C4 API (docs/loop-v2.md §5.11), imported the first time it is used: the
    engine may land after the runner, and a tick that holds no lane imports nothing."""

    def __init__(self, module=None):
        self._module = module

    @property
    def module(self):
        if self._module is None:
            try:
                import workflow  # noqa: PLC0415 - lazily, see the class docstring
            except Exception as exc:  # noqa: BLE001 - a broken engine is exit 6, not a traceback
                raise EngineMissing(f"bin/workflow.py cannot be imported: {exc!r}") from exc
            self._module = workflow
        return self._module

    def _api(self, name: str):
        found = getattr(self.module, name, None)
        if found is None:
            raise EngineMissing(f"bin/workflow.py has no {name}: it is not the v2 engine "
                                "(docs/loop-v2.md §5.11)")
        return found

    @property
    def InvalidGraph(self):  # noqa: N802 - the engine's exception names
        return getattr(self.module, "InvalidGraph", _Never)

    @property
    def Unreadable(self):  # noqa: N802
        return getattr(self.module, "Unreadable", _Never)

    def view(self, now):
        return self._api("View").load(now=now)

    def decide(self, view, lane, log=False):
        return self._api("decide")(view, lane, log=log)

    def decide_for(self, view, lane, key):
        return self._api("decide_for")(view, lane, key)

    def hecho(self, view, node, subject):
        return self._api("hecho")(view, node, subject)

    def graph(self):
        return self._api("load_graph")()

    def consider(self, view, node, subject=None):
        """The engine's consider (Minor 10), or None when this engine has none."""
        found = getattr(self.module, "consider", None)
        return found(view, node, subject) if found is not None else None

    def render_args(self, view, node, subject, lane, *, lease=None, target_dir=None):
        """§6.6's render (lease and the slot's target dir), or None when this engine has none."""
        found = getattr(self.module, "render_args", None)
        if found is None:
            return None
        return found(view, node, subject, lane, lease=lease, target_dir=target_dir)


def node_def(graph: dict, node_id: str) -> dict:
    """The node with every field: the graph's defaults, then §4.1's for what both omit."""
    graph = graph if isinstance(graph, dict) else {}
    defaults = {**NODE_DEFAULTS, **(graph.get("defaults") or {})}
    found = next((n for n in graph.get("nodos") or []
                  if isinstance(n, dict) and n.get("id") == node_id), None)
    out = {**defaults, **(found or {}), "id": node_id}
    for field in ("recursos", "si_6"):
        out[field] = {**NODE_DEFAULTS[field], **(defaults.get(field) or {}),
                      **((found or {}).get(field) or {})}
    if found is None:
        out["_unknown"] = True
    return out


class Ctx:
    """What one tick (or one standalone call) works with: the engine, the clock, the jitter, the
    executor and spawner, the graph (read once), the policy recorded at step 2."""

    def __init__(self, lane: str = "work", *, engine=None, clock=None, rng=None, executor=None,
                 spawner=None, decider=None, dry_run: bool = False):
        self.lane = lane
        self.engine = engine if engine is not None else Engine()
        self.clock = clock or time.time
        self.rng = rng if rng is not None else default_rng()
        self.executor = executor or run_subprocess
        self.spawner = spawner or spawn_detached
        self.decider = decider or (lambda view, ln: self.engine.decide(view, ln,
                                                                         log=not dry_run))
        self.dry_run = dry_run
        self.policy: dict | None = None
        self.view = None              # the View the current decision was made from
        self._graph = None

    def now(self) -> float:
        return float(self.clock())

    def graph(self) -> dict:
        if self._graph is None:
            self._graph = self.engine.graph()
        return self._graph

    def node(self, node_id: str) -> dict:
        return node_def(self.graph(), node_id)

    def pol(self) -> dict:
        if self.policy is None:
            self.policy = rules.policy_from_env() if wrapped() else recorded_policy()
        return self.policy


# --------------------------------------------------------------------------- reading the state

def _rec(tx, key) -> dict | None:
    """A work record inside a transaction: None when absent, {"unreadable": True} when corrupt."""
    if not key or not rules.valid_key(str(key)):
        return None
    text = tx.read(f"work/{key}", raw=True)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return {"unreadable": True}
    return value if isinstance(value, dict) else {"unreadable": True}


def _records() -> dict[str, dict]:
    """Every readable work record, from one consistent cut (a corrupt one is skipped, §1.6)."""
    out = {}
    for name, (value, _version) in state.read_many(prefixes=("work/",)).items():
        if isinstance(value, dict):
            out[name.split("/", 1)[1]] = value
    return out


def _is_open(rec) -> bool:
    return isinstance(rec, dict) and not rec.get("unreadable") and not rec.get("closed")


MACHINE_WAKES = rules.MACHINE_WAKES   # result, answer, cooldown, capacity: the loop's own wakes


def _human_park(parked) -> bool:
    """M6, the one rule (rules.human_parked, which the engine asks too): only a resume ends a
    human park or an escalation - and a wake_on the loop does not know is a human's too."""
    return rules.human_parked(parked)


def _queue_or_none(tx) -> list | None:
    """The queue for a rule that only gains from it (NR-9): None when it cannot be read."""
    try:
        queue = tx.read("queue", [])
    except state.StateError:
        return None
    return queue if isinstance(queue, list) else None


def _queue(tx) -> list:
    queue = tx.read("queue", [])
    if not isinstance(queue, list):
        raise state.StateError("state/queue.json is not a list of tasks")
    return queue


# --------------------------------------------------------------------------- locks

@contextlib.contextmanager
def lane_lock(lane: str):
    """locks/lane-<lane>.lock for the whole tick, non-blocking: yields False when another tick of
    the lane holds it (F22). The descriptor is not inherited by children (O_CLOEXEC): an agent
    the tick spawned must never hold the lane."""
    path = orch() / "locks" / f"lane-{lane}.lock"
    fd = _open_lock(path)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _open_lock(path: Path) -> int:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    except OSError as exc:
        raise state.StateError(f"cannot open the lock {path}: {exc}") from exc


class DecisionLock:
    """locks/decide.lock: one decision at a time across the lanes. Released by the act as soon as
    its claim is on disk (W:running, a lease, a park), never held while a node runs."""

    def __init__(self):
        self.fd: int | None = None

    def acquire(self, wait_s: float) -> bool:
        fd = _open_lock(orch() / "locks" / DECIDE_LOCK)
        deadline = time.monotonic() + max(0.0, float(wait_s))
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(0.05)   # never under the state lock: this is no transaction

    def release(self) -> None:
        if self.fd is not None:
            fd, self.fd = self.fd, None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


# --------------------------------------------------------------------------- step 2: the policy

WRAPPER_ENV = "ORCH_WRAPPER"   # set by the lane wrappers (watch.sh, pipeline.sh, gate_e2e_queue.sh)


def wrapped() -> bool:
    """RN-8: a lane wrapper started this process, after paths.sh and config.env: its
    environment is the machine's policy. A tick typed by hand carries a bare shell's."""
    return bool(os.environ.get(WRAPPER_ENV))


def recorded_policy() -> dict:
    """The policy the wrappers recorded (state/policy.json); the environment's when there is none
    or it cannot be read - used, never written, by a tick started by hand."""
    try:
        pol = state.read("policy")
    except state.StateError:
        pol = None
    return dict(pol) if isinstance(pol, dict) and pol else rules.policy_from_env()


def record_policy(ctx: Ctx, now: float) -> dict:
    """state/policy.json := the effective policy, written only when it changed; one question
    while rules.policy_problems is not empty, dismissed once it is (B7). A tick a lane wrapper
    did not start (RN-8) records nothing and asks nothing: it decides on the recorded policy."""
    if not wrapped():
        ctx.policy = recorded_policy()
        print(f"runner: started without a lane wrapper ({WRAPPER_ENV} unset): the recorded "
              "policy is used and not rewritten (run bin/watch.sh, bin/pipeline.sh or "
              "bin/gate_e2e_queue.sh to tick with this machine's config.env)", file=sys.stderr)
        return ctx.policy
    pol = rules.policy_from_env()
    try:
        state.update("policy", lambda _old: pol, "runner:policy")
    except state.StateError as exc:
        # v2.2 (FD-1): the runner is the policy's writer: a torn file would stop every tick here
        print(f"runner: state/policy.json cannot be read ({exc}): the effective policy is "
              "written over it", file=sys.stderr)
        state.write("policy", pol, "runner:policy", repaired=True)
    ctx.policy = pol
    try:
        _policy_question(rules.policy_problems(os.environ), now)
    except state.StateError as exc:
        # an unreadable queue: no question this tick - the reaper and consume must still run
        print(f"runner: the policy question waits: {exc}", file=sys.stderr)
    return pol


def _policy_question(problems: list[str], now: float) -> None:
    base = None
    if problems:
        digest = hashlib.sha256("\n".join(sorted(problems)).encode("utf-8")).hexdigest()
        base = f"q-policy-{digest[:8]}"
    mine = re.compile(rf"^{re.escape(base)}(-r\d+)?$") if base else None

    def fn(queue):
        if not isinstance(queue, list):
            raise state.StateError("state/queue.json is not a list of tasks")
        changed = False
        for task in queue:
            if isinstance(task, dict) and task.get("kind") == "question" \
                    and str(task.get("id", "")).startswith("q-policy-") \
                    and task.get("status") in OPEN \
                    and not (mine and mine.match(str(task.get("id")))):
                task.update(status="dismissed",
                            note="policy fixed" if base is None else f"superseded by {base}")
                changed = True
        held = [t for t in queue if isinstance(t, dict) and mine and mine.match(str(t.get("id")))]
        if base and not any(t.get("status") in OPEN for t in held):
            # RN-7: a closed question of the same problems (it was fixed, it came back) never
            # silences it: the next one carries -r<k>
            qid = f"{base}-r{len(held)}" if held else base
            queue.append({"id": qid, "kind": "question", "node": "policy", "subject": None,
                          "visit": None, "n": 1, "pr": None, "issue": None, "path": None,
                          "line": None, "created_at": iso(now), "status": "new", "note": "",
                          "reason": "; ".join(problems),
                          "resume": "fix the environment (config.env, docs/loop-v2.md §7.6): "
                                    "the next tick dismisses this question"})
            changed = True
        return queue if changed else state.UNCHANGED

    state.update("queue", fn, "runner:policy", [], question=base)


# --------------------------------------------------------------------------- step 3: markers

def clear_stale_markers(lane: str, now: float) -> list[str]:
    """W:running markers of this lane whose child is gone (pid gone or reused, another boot):
    cleared, no attempt. W:next stays: the next decision advances the item if the node recorded
    its outcome before the runner died (B1)."""
    stale = [(key, rec["running"]) for key, rec in sorted(_records().items())
             if isinstance(rec.get("running"), dict) and rec["running"].get("lane") == lane
             and lease.identity_matches(rec["running"]) is False]
    cleared = []
    for key, marker in stale:
        def fn(rec, marker=marker):
            if not isinstance(rec, dict) or rec.get("running") != marker:
                return state.UNCHANGED
            rec["running"] = None
            return rec
        state.update(f"work/{key}", fn, "runner:run", item=key, node=marker.get("node"),
                     pid=marker.get("pid"), phase="stale-marker")
        cleared.append(key)
    return cleared


# --------------------------------------------------------------------------- attempts, backoff

def backoff_delay(failures: int, base_s: float, cap_s: float, rng) -> float:
    """AWS "full jitter": U(0, min(cap, base * 2^(n-1))). The exponent is bounded: after a long
    outage 2^(n-1) would not fit a float, and the cap is long reached anyway."""
    exponent = min(max(1, int(failures)) - 1, 64)
    return rng.uniform(0.0, min(float(cap_s), float(base_s) * 2.0 ** exponent))


def _grown(entry, now: float, code, error, rng, base: float, cap: float) -> dict:
    e = dict(entry) if isinstance(entry, dict) else {}
    failures = int(e.get("failures") or 0) + 1
    delay = backoff_delay(failures, base, cap, rng)
    e.update(failures=failures, until=iso(now + delay), delay_s=round(delay, 1),
             since=e.get("since") or iso(now), last_code=code, last_error=_short(error),
             escalated=bool(e.get("escalated")))
    return e


def _last_error(tx, key, node: str, code, message: str, now: float) -> None:
    rec = _rec(tx, key)
    if not _is_open(rec):
        return
    rec["last_error"] = {"node": node, "code": code, "at": iso(now), "message": _short(message)}
    tx.write(f"work/{key}", rec, "runner:attempt", item=key, node=node, code=code)


def _attempt(tx, ctx: Ctx, node: str, key, code, error: str, now: float) -> str:
    """An attempt (rc 1, and every code that is not 0, 2 or 6): count it, wait RETRY_DELAY_S,
    escalate once it is exhausted (or at once with si_falla: escalate). "attempt"|"escalated"."""
    nd = ctx.node(node)
    akey = f"{node}:{key or '-'}"
    rec = _rec(tx, key)
    visit = rec.get("visit") if _is_open(rec) else None
    retry = knob("RETRY_DELAY_S", 240.0)

    def fn(att):
        att = dict(att) if isinstance(att, dict) else {}
        old = att.get(akey) if isinstance(att.get(akey), dict) else {}
        att[akey] = {"count": int(old.get("count") or 0) + 1, "last_code": code,
                     "last_error": _short(error), "at": iso(now), "visit": visit,
                     "retry_after": iso(now + retry)}
        return att

    att = tx.update("attempts", fn, "runner:attempt", {}, node=node, subject=key, code=code)
    count = int(att[akey]["count"])
    if key:
        _last_error(tx, key, node, code, error, now)
    limit = int(nd.get("reintentos_max") or 0)
    if nd.get("si_falla") == "escalate" or count > limit:
        if nd.get("ambito") == "global":
            cap = knob("BACKOFF_CAP_S", 3600.0, minimum=1.0)
            tx.update("attempts", lambda a: {**a, akey: {**a[akey], "retry_after":
                                                          iso(now + cap)}},
                      "runner:attempt", {}, node=node, subject=key)
        why = (f"{node} failed {count} time(s) (reintentos_max {limit}"
               + (", si_falla escalate" if nd.get("si_falla") == "escalate" else "")
               + f"): {_short(error, 200)}")
        _escalate(tx, ctx, node, key, why, now, code=code)
        return "escalated"
    return "attempt"


def _grow_backoff(tx, ctx: Ctx, node: str, key, code, error: str, now: float, *,
                  provider: str | None = None, kinds: tuple | None = None) -> str:
    """Exit 6 (§6.5): grow node:<node>:<subject>, and github / provider:<model> as the node's
    si_6 says; never an attempt. si_6.escalar_tras reached: an item escalates (its node backoff
    marked escalated), a global node raises its question and goes on at BACKOFF_CAP_S."""
    nd = ctx.node(node)
    si6 = nd.get("si_6") or {}
    kind = si6.get("backoff") or "node"
    base = float(ctx.pol().get("BACKOFF_BASE_S") or 60)
    cap = knob("BACKOFF_CAP_S", 3600.0, minimum=1.0)
    names = [f"node:{node}:{key or '-'}"]
    if kinds is None or "github" in kinds:
        if kind == "github":
            names.append("github")
    if provider and kind == "provider" and (kinds is None or "provider" in kinds):
        names.append(f"provider:{provider}")

    def fn(b):
        b = dict(b) if isinstance(b, dict) else {}
        for name in names:
            b[name] = _grown(b.get(name), now, code, error, ctx.rng, base, cap)
        return b

    b = tx.update("backoff", fn, "runner:backoff", {}, node=node, subject=key, code=code,
                  keys=names)
    failures = int(b[names[0]]["failures"])
    if key:
        _last_error(tx, key, node, code, error, now)
    limit = si6.get("escalar_tras")
    if limit is None or failures < int(limit):
        return "backoff"
    is_global = nd.get("ambito") == "global"

    def mark(b):
        b = dict(b)
        entry = dict(b[names[0]])
        if is_global:   # Minor 25: observation never stops, it slows to the cap
            entry.update(until=iso(now + cap), delay_s=round(cap, 1), escalated=False)
        else:
            entry.update(until=None, escalated=True)
        b[names[0]] = entry
        return b

    tx.update("backoff", mark, "runner:backoff", {}, node=node, subject=key, escalated=True)
    _escalate(tx, ctx, node, key, f"{node} could not check {failures} time(s) "
                                  f"(si_6.escalar_tras {limit}): {_short(error, 200)}", now,
              code=code)
    return "escalated"


def _clear_success(tx, node: str, key, *, github: bool = False, provider: str | None = None):
    """The node produced its outcome: its attempts and node backoff go (and github / the
    provider when the policy says so)."""
    akey = f"{node}:{key or '-'}"
    drop = {f"node:{node}:{key or '-'}"} | ({"github"} if github else set()) \
        | ({f"provider:{provider}"} if provider else set())

    def fa(att):
        if not isinstance(att, dict) or akey not in att:
            return state.UNCHANGED
        return {k: v for k, v in att.items() if k != akey}

    def fb(b):
        if not isinstance(b, dict) or not drop & set(b):
            return state.UNCHANGED
        return {k: v for k, v in b.items() if k not in drop}

    tx.update("attempts", fa, "runner:attempt", {}, node=node, subject=key, cleared=True)
    tx.update("backoff", fb, "runner:backoff", {}, node=node, subject=key, cleared=sorted(drop))


# --------------------------------------------------------------------------- escalation (§6.10)

def _escalate(tx, ctx: Ctx, node: str, key, reason: str, now: float, *, stall: bool = False,
              code=None, once: bool = False, capacity: bool = False) -> str | None:
    """One question task; an item is parked for a human (`work.py resume`), a global node never
    is (Minor 25: no second question while one is open). A capacity wait (REG-3) parks on the
    capacity instead: no human's park - the engine wakes it, and its question is done when the
    item proceeds (_capacity_freed). Returns the question id, or None."""
    nd = ctx.node(node)
    queue = _queue(tx)
    if nd.get("ambito") == "global" or not key:
        subject = None if nd.get("ambito") == "global" else key
        mine = [t for t in queue if isinstance(t, dict) and t.get("kind") == "question"
                and t.get("subject") in (subject, "-" if subject is None else subject)
                and t.get("node") == node]
        if any(t.get("status") in OPEN for t in mine):
            return None
        qid = rules.question_id(subject, node, 0, 1 + len(mine))
        queue.append({"id": qid, "kind": "question", "node": node, "subject": subject,
                      "visit": None, "n": 1 + len(mine), "pr": None, "issue": None, "path": None,
                      "line": None, "created_at": iso(now), "status": "new", "note": "",
                      "reason": _short(reason, 500),
                      "resume": f"python3 bin/work.py resume --node {node}"})
        tx.write("queue", queue, "runner:escalate", node=node, question=qid)
        return qid
    rec = _rec(tx, key)
    if not _is_open(rec):
        return None
    visit = int(rec.get("visit") or 0)
    if once and any(isinstance(t, dict) and t.get("kind") == "question"
                    and t.get("subject") == key and t.get("node") == node
                    and t.get("status") in OPEN for t in queue):
        return None                  # one question at a time for this cause
    n = 1 + sum(1 for t in queue if isinstance(t, dict) and t.get("kind") == "question"
                and t.get("subject") == key and t.get("node") == node
                and t.get("visit") == visit)
    qid = rules.question_id(key, node, visit, n)
    queue.append({"id": qid, "kind": "question", "node": node, "subject": key, "visit": visit,
                  "n": n, "pr": rec.get("pr"), "issue": rec.get("issue"), "path": None,
                  "line": None, "created_at": iso(now), "status": "new", "note": "",
                  "reason": _short(reason, 500),
                  "resume": ("nothing to resume: the item goes on by itself once the capacity "
                             "frees (finish or dismiss what holds it); this question then closes")
                  if capacity else f"python3 bin/work.py resume {key}"})
    tx.write("queue", queue, "runner:escalate", item=key, node=node, question=qid)
    parked = rec.get("parked") if isinstance(rec.get("parked"), dict) else None
    if not _human_park(parked):              # a human's park (M6) stays theirs
        rec["parked"] = ({"reason": "capacity", "node": node, "since": iso(now),
                          "wake_on": "capacity", "task": qid, "detail": _short(reason, 500)}
                         if capacity else
                         {"reason": f"escalated:{node}", "node": node, "since": iso(now),
                          "wake_on": "human", "task": qid, "detail": _short(reason, 500)})
    if stall:
        rec["stall_visit"] = visit
    if code is not None:
        rec["last_error"] = {"node": node, "code": code, "at": iso(now),
                             "message": _short(reason)}
    tx.write(f"work/{key}", rec, "runner:park", item=key, node=node, question=qid)
    return qid


def wake_capacity(d, now: float) -> list[str]:
    """REG-3, the engine's contract (§5.4): every decision lists in `woken` the capacity waits the
    free capacity ends now. The runner records each wake: the item is unparked, its question is
    done ("capacity freed") and its stall clock restarts (stall_from = now, stall_visit cleared;
    the ruling: the wake is stall_from's second writer, §1.4), so a new wait escalates again
    later, once per visit. Only the park the engine named - a human may have parked or resumed
    the item since."""
    woken = d.get("woken") if isinstance(d, dict) and isinstance(d.get("woken"), list) else []
    done = []
    for w in woken:
        key = w.get("subject") if isinstance(w, dict) else None
        if not key or not rules.valid_key(str(key)):
            continue
        try:
            with state.transaction("runner:wake", item=key) as tx:
                rec = _rec(tx, key)
                parked = rec.get("parked") if _is_open(rec) else None
                if not isinstance(parked, dict) or parked.get("wake_on") != "capacity" \
                        or (w.get("task") and parked.get("task") != w.get("task")):
                    continue
                _capacity_freed(tx, key, rec)
                rec.update(stall_from=iso(now), stall_visit=None)    # the clock restarts
                tx.write(f"work/{key}", rec, "runner:wake", item=key, node=parked.get("node"),
                         question=parked.get("task"), why=_short(w.get("why"), 200))
                done.append(key)
        except state.StateError as exc:
            print(f"runner: the wake of {key} waits: {exc}", file=sys.stderr)
    return done


def _capacity_freed(tx, key: str, rec: dict) -> bool:
    """REG-3: an item parked on capacity proceeds (the engine woke it): the park ends, in rec
    (the caller writes it), and its question is done ("capacity freed")."""
    parked = rec.get("parked") if isinstance(rec.get("parked"), dict) else None
    if not parked or parked.get("wake_on") != "capacity":
        return False
    rec["parked"] = None
    qid = parked.get("task")

    def fn(queue):
        hit = False
        for t in queue if isinstance(queue, list) else []:
            if isinstance(t, dict) and t.get("id") == qid and t.get("status") in OPEN:
                t.update(status="done", note="capacity freed")
                hit = True
        return queue if hit else state.UNCHANGED

    if qid:
        tx.update("queue", fn, "runner:escalate", [], item=key, question=qid)
    return True


# --------------------------------------------------------------------------- the advance (§6.2)

def _advance_tx(tx, ctx: Ctx, key: str, node: str, edge, expected_visit, now: float) -> str:
    """The transition into `node`, inside tx: compare-and-set on W:visit. "advanced"|"aborted"."""
    rec = _rec(tx, key)
    nd = ctx.node(node)
    # RN-4: the terminal node's own run closed the item (close.py): entering it is the record of
    # that, the one move a closed item makes
    closing = bool(nd.get("terminal")) and isinstance(rec, dict) \
        and not rec.get("unreadable") and bool(rec.get("closed"))
    if not (_is_open(rec) or closing):
        return "aborted"
    visit = int(rec.get("visit") or 0)
    if expected_visit is not None and visit != int(expected_visit):
        return "aborted"     # a human moved the item since the decision
    before = rec.get("node")
    rec.update(node=node, visit=visit + 1, node_since=iso(now), next=None)
    if nd.get("inicia_ronda"):
        rec["rondas"] = {node: 1}
    elif node == "waiting":
        rec["rondas"] = {}
    else:
        rondas = dict(rec.get("rondas") or {})
        rondas[node] = int(rondas.get(node) or 0) + 1
        rec["rondas"] = rondas
    manual = dict(rec.get("manual") or {})
    entry = manual.pop(node, None)
    rec["manual"] = manual
    _capacity_freed(tx, key, rec)     # REG-3: its question is done too
    parked = rec.get("parked") if isinstance(rec.get("parked"), dict) else None
    if parked and not _human_park(parked):
        rec["parked"] = None          # M6: a human park and an escalation survive
    # C-1 (round 2a): no advance writes fork_expect. At waiting, fork_head differs from it only
    # when someone else pushed; publish's S10 must then refuse (another writer), not push over it
    tx.write(f"work/{key}", rec, "runner:advance", item=key, node=node, came_from=before,
             visit=visit + 1, edge=edge)
    tid = entry.get("task") if isinstance(entry, dict) else None
    if tid:
        _close_manual_task(tx, tid, key, node)
    _clear_success(tx, node, key)
    return "advanced"


def _close_manual_task(tx, tid: str, key: str, node: str) -> None:
    """v2.3, m-13: the node's manual task, if still open, is done once its item advances into
    the node (an answered ask has no result whose consumption would close it)."""
    def fn(queue):
        hit = False
        for t in queue if isinstance(queue, list) else []:
            if isinstance(t, dict) and t.get("id") == tid and t.get("status") in OPEN:
                t.update(status="done", note="advanced")
                hit = True
        return queue if hit else state.UNCHANGED

    tx.update("queue", fn, "runner:advance", [], task=tid, item=key, node=node)


def advance(ctx: Ctx, key: str, node: str, edge, expected_visit, now: float) -> str:
    with state.transaction("runner:advance", item=key, node=node) as tx:
        return _advance_tx(tx, ctx, key, node, edge, expected_visit, now)


# --------------------------------------------------------------------------- the exit-code policy

def _still_decided(ctx: Ctx, view, lane: str, node: str, key, decision: dict | None) -> bool:
    """Would the engine decide this very run again (§5.6)? Then exit 0 proved no progress. For a
    global node that is consider(view, node, None) (Minor 10), when the engine has it: decide()
    could answer an earlier observer and hide the repeat."""
    if key is None:
        consider = getattr(ctx.engine, "consider", None)
        said = consider(view, node, None) if consider is not None else None
        if said is not None:
            get = said.get if isinstance(said, dict) else (lambda k: getattr(said, k, None))
            return bool(get("ok")) and get("accion") in ("run", "spawn")
    other = ctx.engine.decide(view, lane, log=False) if key is None \
        else ctx.engine.decide_for(view, lane, key)
    if not isinstance(other, dict) or other.get("node") != node \
            or other.get("accion") not in ("run", "spawn"):
        return False
    if key is not None and other.get("subject") != key:
        return False
    for field in ("sha", "run_visit"):
        if decision and decision.get(field) is not None and other.get(field) is not None \
                and decision[field] != other[field]:
            return False
    return True


def _found_missing(before, after) -> dict | None:
    """RN-5: this run recorded that GitHub has no such pull request or issue (close.py: W:gone
    with missing true, new since the run started) - the item's problem, never GitHub's."""
    gone = after.get("gone") if isinstance(after, dict) else None
    if not (isinstance(gone, dict) and gone.get("missing") is True):
        return None
    was = before.get("gone") if isinstance(before, dict) else None
    return gone if gone != was else None


def apply_outcome(node_id: str, subject, rc: int, *, error=None, error_kind=None, now=None,
                  rng=None, decision: dict | None = None, lane: str | None = None, engine=None,
                  ctx: Ctx | None = None, before: dict | None = None) -> str:
    """§6.4 for one finished run of node_id for subject. Returns advanced | done | aborted |
    refuted | attempt | backoff | escalated."""
    nd_lane = lane or (decision or {}).get("lane")
    ctx = ctx or Ctx(nd_lane or "work", engine=engine, rng=rng)
    now = ctx.now() if now is None else float(now)
    nd = ctx.node(node_id)
    lane = nd_lane or nd.get("carril") or ctx.lane
    is_global = nd.get("ambito") == "global"
    key = None if is_global else subject
    view = ctx.engine.view(now)
    hecho = ctx.engine.hecho(view, node_id, key) is True
    rec = state.read(f"work/{key}") if key else None
    rec = rec if isinstance(rec, dict) else {}
    nxt = rec.get("next") if isinstance(rec.get("next"), dict) else {}
    edge = (decision or {}).get("edge") or (nxt.get("edge") if nxt.get("node") == node_id
                                            else None)
    expected = (decision or {}).get("visit")
    if expected is None and nxt.get("node") == node_id and nxt.get("run_visit") is not None:
        expected = int(nxt["run_visit"]) - 1
    message = _short(error) if error else f"exit {rc}"
    github = (nd.get("si_6") or {}).get("backoff") == "github"

    if rc == 0 and hecho:
        with state.transaction("runner:advance", node=node_id, subject=key) as tx:
            if is_global:
                _clear_success(tx, node_id, None, github=github)
                return "done"
            moved = _advance_tx(tx, ctx, key, node_id, edge, expected, now)
            if moved == "advanced":
                _clear_success(tx, node_id, key, github=github)
                if rec.get("closed") or (_rec(tx, key) or {}).get("closed"):
                    return "done"        # RN-4: close closed it, and the item rests in close
            return moved
    if rc == 0:
        if not _still_decided(ctx, view, lane, node_id, key, decision):
            with state.transaction("runner:refuted", node=node_id, subject=key) as tx:
                if key:
                    _clear_next_tx(tx, key, node_id, "runner:refuted")
                _clear_success(tx, node_id, key)
                tx.history("runner:refuted", node=node_id, subject=key,
                           why="exit 0, its outcome not recorded and the decision changed")
            return "refuted"
        rc, message = 1, "exit 0 without progress"
        code = 0
    else:
        code = rc
    with state.transaction("runner:outcome", node=node_id, subject=key, rc=code) as tx:
        if rc == 6:
            missing = _found_missing(before, rec) if key else None
            if missing is not None:
                return _missing(tx, ctx, node_id, key, rec, missing, message, now)
            model = rules.agent_model(ctx.pol(), nd["requiere"][0]) \
                if error_kind == "provider" and nd.get("requiere") else None
            return _grow_backoff(tx, ctx, node_id, key, 6, message, now, provider=model)
        if rc == 2:
            _escalate(tx, ctx, node_id, key, f"{node_id} exited 2 (exit 2: it refused the argv "
                                             f"the runner rendered: a bug): {message}", now,
                      code=2)
            return "escalated"
        if hecho:      # 1, 124, 127, a signal, anything else: an outcome recorded is an outcome
            if is_global:
                _clear_success(tx, node_id, None)
                return "done"
            moved = _advance_tx(tx, ctx, key, node_id, edge, expected, now)
            return moved
        return _attempt(tx, ctx, node_id, key, code, message, now)


def _missing(tx, ctx: Ctx, node: str, key: str, rec: dict, gone: dict, message: str,
             now: float) -> str:
    """RN-5 (the coordinator's ruling): only the node backs off - never the github backoff every
    GitHub node of every item waits on - and one question asks a human; nothing is concluded."""
    what = f"PR #{rec.get('pr')}" if rec.get("pr") is not None else f"issue #{rec.get('issue')}"
    _grow_backoff(tx, ctx, node, key, 6, message, now, kinds=("node",))

    def mark(b):
        b = dict(b)
        b[f"node:{node}:{key}"] = {**b[f"node:{node}:{key}"], "until": None, "escalated": True}
        return b

    tx.update("backoff", mark, "runner:backoff", {}, node=node, subject=key, escalated=True)
    _escalate(tx, ctx, node, key,
              f"GitHub has no {what} (HTTP {gone.get('status')}): nothing is concluded - a human "
              f"decides: python3 bin/work.py close {key} --abandon --note '…', or repair the "
              f"record, then python3 bin/work.py resume {key}", now, code=6, once=True)
    return "escalated"


# --------------------------------------------------------------------------- W:next, W:running

def _next_doc(d: dict, now: float) -> dict:
    return {"node": d.get("node"), "edge": d.get("edge"), "run_visit": d.get("run_visit"),
            "at": iso(now)}


def _set_next(key: str, d: dict, now: float, action: str) -> bool:
    """W:next before a run, a spawn or a manual task (B1), compare-and-set on W:visit."""
    with state.transaction(action, item=key, node=d.get("node")) as tx:
        rec = _rec(tx, key)
        if not _is_open(rec):
            return False
        if d.get("visit") is not None and int(rec.get("visit") or 0) != int(d["visit"]):
            return False
        rec["next"] = _next_doc(d, now)
        _capacity_freed(tx, key, rec)     # REG-3: it proceeds
        tx.write(f"work/{key}", rec, action, item=key, node=d.get("node"), phase="next",
                 run_visit=d.get("run_visit"))
    return True


def _clear_next_tx(tx, key: str, node: str, action: str) -> None:
    rec = _rec(tx, key)
    if _is_open(rec) and isinstance(rec.get("next"), dict) and rec["next"].get("node") == node:
        rec["next"] = None
        tx.write(f"work/{key}", rec, action, item=key, node=node, phase="next-cleared")


def _set_running(key: str, node: str, lane: str, pid: int, now: float) -> dict:
    ident = lease.identity(pid)          # /proc, read before the transaction
    marker = {"node": node, "lane": lane, "pid": pid, "pid_start": ident.get("pid_start"),
              "boot_id": ident.get("boot_id"), "since": iso(now)}

    def fn(rec):
        if not _is_open(rec):
            return state.UNCHANGED
        rec["running"] = marker
        return rec

    state.update(f"work/{key}", fn, "runner:run", item=key, node=node, pid=pid,
                 phase="running")
    return marker


def _clear_running(key: str, pid: int) -> None:
    def fn(rec):
        running = rec.get("running") if isinstance(rec, dict) else None
        if not isinstance(running, dict) or running.get("pid") != pid:
            return state.UNCHANGED
        rec["running"] = None
        return rec

    state.update(f"work/{key}", fn, "runner:run", item=key, pid=pid, phase="cleared")


# --------------------------------------------------------------------------- the default children

def _kill_group(child: subprocess.Popen, grace: float) -> None:
    """TERM the child's group (it leads it: start_new_session), CONT so a stopped member acts on
    it, KILL what is left after the grace, then reap. The pid cannot be reused before it is
    reaped; a second interrupt during the grace still ends in the KILL."""
    try:
        for sig in (signal.SIGTERM, signal.SIGCONT):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(child.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=max(0.0, grace))
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def run_subprocess(argv, env, timeout_s, log_path, on_start) -> int:
    """The default executor (§6.3): its own session (so its group can be killed), cwd ORCH_DIR,
    stdout and stderr to the node's log; on timeout the group gets TERM, then KILL after
    REAP_GRACE_S, and the code is 124."""
    log_path = Path(log_path)
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(log_path, "ab")
    except OSError as exc:      # the node still runs; only its output is lost
        print(f"runner: cannot open {log_path}: {exc}: the node's output is discarded",
              file=sys.stderr)
        log = open(os.devnull, "ab")
    with log:
        try:
            child = subprocess.Popen(list(argv), cwd=str(orch()), env=env,
                                     stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     close_fds=True)
        except OSError as exc:
            log.write(f"runner: cannot start {argv[0]}: {exc}\n".encode())
            on_start(None)
            return 127
        try:
            on_start(child.pid)
        except BaseException:
            _kill_group(child, 0)
            raise
        try:
            return child.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            log.write(f"runner: timeout after {timeout_s}s: TERM, then KILL\n".encode())
            log.flush()
            _kill_group(child, knob("REAP_GRACE_S", 30.0))
            return 124
        except BaseException as exc:
            # RN-1: a Ctrl-C on a hand-typed tick (the node, in its own session, never got it),
            # or any error: the node must not run on unsupervised - its group is stopped the
            # way a timeout stops it, and only then does the interrupt go on
            with contextlib.suppress(Exception):
                log.write(f"runner: interrupted ({type(exc).__name__}): TERM, then KILL\n"
                          .encode())
                log.flush()
            _kill_group(child, knob("REAP_GRACE_S", 30.0))
            raise


def spawn_detached(argv, env, log_path) -> int:
    """The default spawner (§6.6): the agent wrapper in its own session (setsid: it leads the
    group the leases name, F33), stdin closed, its log opened for APPENDING (dispatch appends to
    the same file). The runner never waits for it."""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o644)
    try:
        # close_fds: the cron flock fd the tick inherited (OP-9), the lane and decision locks
        # and every other descriptor stay with the runner; the wrapper gets 0, 1 and 2 only
        child = subprocess.Popen(list(argv), cwd=str(orch()), env=env,
                                 stdin=subprocess.DEVNULL, stdout=fd, stderr=fd,
                                 start_new_session=True, close_fds=True)
    finally:
        os.close(fd)
    return child.pid


# --------------------------------------------------------------------------- the acts

def _step(d: dict, outcome: str, *, rc=None, started: float | None = None, now=None,
          why: str | None = None) -> dict:
    return {"accion": d.get("accion"), "node": d.get("node"), "subject": d.get("subject"),
            "sha": d.get("sha"), "rc": rc, "outcome": outcome,
            "duration_s": round((now or 0) - (started or now or 0), 1) if started else 0.0,
            "why": why if why is not None else _short(d.get("why"), 200)}


def act_advance(ctx: Ctx, d: dict, dlock: DecisionLock) -> dict:
    now = ctx.now()
    key = d.get("subject")
    if not key or ctx.node(d["node"]).get("ambito") == "global":
        dlock.release()
        return _step(d, "done", why="a global node has nothing to advance")
    try:
        outcome = advance(ctx, key, d["node"], d.get("edge"), d.get("visit"), now)
    finally:
        dlock.release()
    return _step(d, outcome)


def act_run(ctx: Ctx, d: dict, dlock: DecisionLock) -> dict:
    """A script node (§6.3)."""
    now = ctx.now()
    node = d["node"]
    nd = ctx.node(node)
    key = None if nd.get("ambito") == "global" else d.get("subject")
    if key and not _set_next(key, d, now, "runner:run"):
        dlock.release()
        return _step(d, "aborted", why="the item moved or closed since the decision")
    script = _abs(d.get("script") or nd.get("script") or "")
    args = [str(a) for a in d.get("args") or []]
    if script.endswith(".py"):
        argv = [sys.executable, script, *args]
    elif script.endswith(".sh"):
        argv = ["bash", script, *args]
    else:
        argv = [script, *args]
    run_visit = d.get("run_visit")
    env = dict(os.environ, ORCH_LANE=ctx.lane, ORCH_NODE=node, ORCH_SUBJECT=key or "",
               ORCH_VISIT="" if run_visit is None else str(run_visit))
    stamp = time.gmtime()
    log_path = (orch() / "logs" / "nodes" / time.strftime("%Y-%m-%d", stamp)
                / f"{node}-{key or 'global'}-{time.strftime('%H%M%S', stamp)}.log")
    timeout_s = d.get("timeout_s") or nd.get("timeout_s") or 600
    child = {"pid": None}

    def on_start(pid):
        child["pid"] = pid
        try:
            if pid and key:
                child["marker"] = _set_running(key, node, ctx.lane, pid, ctx.now())
        finally:
            dlock.release()       # the claim is on disk: the other lanes may decide again

    before = state.read(f"work/{key}") if key else None
    started = ctx.now()
    try:
        rc = ctx.executor(argv, env, timeout_s, log_path, on_start)
    except BaseException:
        dlock.release()
        # RN-1: the claim goes only once the child is reaped. A child that may still live keeps
        # its item busy; the stale-marker step clears the claim once it has gone (B1)
        if key and child["pid"] and lease.identity_matches(child.get("marker") or {}) is False:
            _clear_running(key, child["pid"])
        raise
    dlock.release()
    if key and child["pid"]:
        _clear_running(key, child["pid"])     # the executor returned: its child is reaped
    outcome = apply_outcome(node, key, rc, decision=d, lane=ctx.lane, ctx=ctx, before=before,
                            error=f"{node} exited {rc} (log {log_path.relative_to(orch())})")
    return _step(d, outcome, rc=rc, started=started, now=ctx.now())


def act_spawn(ctx: Ctx, d: dict, dlock: DecisionLock) -> dict:
    """An agent node (§6.6): W:next, a lease, the detached wrapper; the runner never waits."""
    now = ctx.now()
    node, key = d["node"], d.get("subject")
    nd = ctx.node(node)
    try:
        if not key or not _set_next(key, d, now, "runner:spawn"):
            return _step(d, "aborted", why="the item moved or closed since the decision")
        pol = ctx.pol()
        timeout = max(int(d.get("timeout_s") or nd.get("timeout_s") or 600),
                      (1 + int(pol.get("DISPATCH_NUDGES") or 0))
                      * int(pol.get("AGENT_TURN_TIMEOUT_S") or 3600) + 600)
        try:
            held = lease.acquire(key, node, int(pol.get("SLOTS") or 1), timeout,
                                 visit=d.get("run_visit"), lane="work", kind="agent", now=now)
        except lease.NoSlot as exc:
            with state.transaction("runner:spawn", item=key, node=node) as tx:
                _clear_next_tx(tx, key, node, "runner:spawn")
                tx.history("runner:spawn", item=key, node=node, outcome="no-slot",
                           why=exc.reason)
            return _step(d, "no-slot", why=exc.reason)
        lid, n = held["lease"], held["n"]
        target = str(orch() / "targets" / f"slot-{n}")
        args = _agent_args(ctx, d, key, lid, target)
        argv = [sys.executable, _abs(d.get("script") or nd.get("script")
                                     or "bin/agent_run.py"), *args]
        env = dict(os.environ, CARGO_TARGET_DIR=target, ORCH_LANE=ctx.lane, ORCH_NODE=node,
                   ORCH_SUBJECT=key, ORCH_VISIT=str(d.get("run_visit")))
        log_path = orch() / "logs" / "agents" / f"{lid}.log"
        try:
            pid = ctx.spawner(argv, env, log_path)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            # the ruling: "could not run" (a missing binary, a failed exec) - the class of a
            # never-bound lease (RUNNER_FAULTS): a backoff on (node, subject), never an attempt
            with state.transaction("runner:spawn", item=key, node=node, lease=lid) as tx:
                lease.release(lid, "spawn-failed")
                _clear_next_tx(tx, key, node, "runner:spawn")
                outcome = _grow_backoff(tx, ctx, node, key, 6, f"the wrapper could not be "
                                                               f"spawned: {exc}", now,
                                        kinds=("node",))
            return _step(d, outcome, why=f"spawn failed: {exc}")
        state.append_history("runner:spawn", node=node, subject=key, lease=lid, slot=n, pid=pid)
        return _step(d, "spawned", why=f"lease {lid} in slot {n}, pid {pid}")
    finally:
        dlock.release()


def _agent_args(ctx: Ctx, d: dict, key: str, lid: str, target: str) -> list[str]:
    """§6.6: workflow.render_args(view, node, subject, "work", lease=, target_dir=) on the view
    the decision was made from - the engine renders, the runner executes. An engine without it
    (the tests' fakes): the decision's args, whose {lease} and {target_dir} the engine leaves in
    place for the runner (§5.5)."""
    render = getattr(ctx.engine, "render_args", None)
    if render is not None and ctx.view is not None:
        try:
            rendered = render(ctx.view, d["node"], key, "work", lease=lid, target_dir=target)
        except Exception as exc:  # noqa: BLE001 - the decision's own args are the same render
            print(f"runner: render_args failed ({exc!r}): the decision's args are used",
                  file=sys.stderr)
            rendered = None
        if rendered is not None:
            return [str(a) for a in rendered]
    return [str(a).replace("{lease}", lid).replace("{target_dir}", target)
            for a in d.get("args") or []]


def _task_record(node: str, key: str, rec: dict | None, issue=None) -> str:
    if node == "claim":
        return (f"python3 bin/work.py claim --issue {issue} --branch <branch> --worktree <path> "
                "[--pr <n>]")
    if node == "ask":
        return f'python3 bin/work.py answer {key} --text "…"'
    cmd = f"python3 bin/work.py record {key} {node} --status DONE"
    if node == "fix":
        rnd = (rec or {}).get("round") if isinstance((rec or {}).get("round"), dict) else {}
        cmd += "".join(f" --task {t}=fixed|dismissed:<reason>" for t in rnd.get("tasks") or [])
    elif node == "review":
        cmd += " --verdict green|red"
    return cmd


def _ask_record(rec: dict, d: dict, run_visit: int, tid: str, now: float) -> dict:
    """The question ask records (§6.9 step 6): the one the engine asked - its decision carries
    {source, about, question}, the text it rendered into the task's instruction, so the record
    and the task say the same thing. A decision without it (an engine that named none) still
    gets a record a human can answer, or the item could never wake (ask_result)."""
    key = rec["key"]
    given = d.get("question") if isinstance(d.get("question"), dict) else {}
    source = given.get("source") if given.get("source") in ("agent", "draft-idle",
                                                             "issue-body") else None
    question = str(given.get("question") or "the engine named no question: see the manual "
                   "task's instruction")
    return {"id": rules.ask_id(key, run_visit), "kind": "question", "subject": key,
            "node": rec.get("node") if source == "agent" else "waiting", "visit": run_visit,
            "pr": rec.get("pr"), "source": source, "about": given.get("about"),
            "asked_at": iso(now), "question": question,
            "question_sha256": hashlib.sha256(question.encode("utf-8")).hexdigest(),
            "answer": None, "answer_at": None, "consumed_at": None, "task": tid}


DOUBLED_STOP = re.compile(r"([?!])\.(?=\s|$)|(?<!\.)(\.)\.(?=\s|$)")


def tidy_stops(text: str) -> str:
    """One stop where a template puts "." after a value that ends its own sentence: ask's
    "{question}. Then: …" with "what should it do?" reads "do? Then: …", never "do?. Then:"
    (nor ".."). An ellipsis and a version number stay as they are."""
    return DOUBLED_STOP.sub(lambda m: m.group(1) or m.group(2), text)


def _cooling(ctx: Ctx, nd: dict, backoff: dict, now: float) -> bool:
    model = rules.agent_model(ctx.pol(), (nd.get("requiere") or [None])[0] or "") \
        if nd.get("requiere") else None
    return bool(model) and (nd.get("si_6") or {}).get("backoff") == "provider" \
        and rules.provider_cooling((backoff or {}).get(f"provider:{model}"), ctx.pol(), now)


def act_manual(ctx: Ctx, d: dict, dlock: DecisionLock) -> dict:
    """A manual step (§6.9): one task per (node, subject, visit), the item parked on its wake."""
    now = ctx.now()
    node = d["node"]
    nd = ctx.node(node)
    is_global = nd.get("ambito") == "global"
    m = d.get("manual") if isinstance(d.get("manual"), dict) else {}
    reason = str(m.get("reason") or "manual")
    instruction = tidy_stops(str(m.get("instruction")
                                 or f"run {node} for {d.get('subject')} by hand, then record "
                                    "it (bin/work.py)"))
    issue = None
    if is_global:
        sel = state.read("selection", {}) or {}
        issue = ((sel.get("pick") or {}) if isinstance(sel, dict) else {}).get("issue")
        subject = d.get("subject") or (rules.key_for_issue(issue) if issue is not None else None)
        if issue is None and subject and str(subject).startswith("issue-"):
            issue = int(str(subject).split("-", 1)[1])
        key, run_visit, sha = None, 0, None
    else:
        subject = key = d.get("subject")
        run_visit = int(d.get("run_visit") or 0)
        sha = d.get("sha")
    try:
        with state.transaction("runner:manual", node=node, subject=subject) as tx:
            rec = _rec(tx, key) if key else None
            if key:
                if not _is_open(rec) or (d.get("visit") is not None
                                         and int(rec.get("visit") or 0) != int(d["visit"])):
                    return _step(d, "aborted", why="the item moved or closed since the decision")
                sha = sha if sha is not None else rec.get("head")
                rec["next"] = _next_doc(d, now)
                _capacity_freed(tx, key, rec)     # REG-3: it proceeds
            queue = _queue(tx)
            mine = [t for t in queue if isinstance(t, dict) and t.get("kind") == "manual"
                    and t.get("node") == node and t.get("subject") == subject]
            live = next((t for t in mine if t.get("status") in OPEN
                         and t.get("visit") == run_visit), None)
            if live is not None:
                if key:
                    tx.write(f"work/{key}", rec, "runner:manual", item=key, node=node,
                             phase="next")
                return _step(d, "exists", why=f"waiting for manual task {live.get('id')}")
            base = rules.manual_task_id(node, subject, sha, run_visit)
            same = re.compile(rf"^{re.escape(base)}(-r\d+)?$")
            k = sum(1 for t in queue if isinstance(t, dict) and same.match(str(t.get("id"))))
            tid = rules.manual_task_id(node, subject, sha, run_visit, retry=k)
            for t in mine:
                if t.get("status") in OPEN:
                    t.update(status="dismissed", note=f"superseded by {tid}")
            brief = (rec or {}).get("brief") if isinstance((rec or {}).get("brief"), dict) else {}
            queue.append({"id": tid, "kind": "manual", "node": node, "subject": subject,
                          "visit": run_visit, "sha": sha, "retry": k,
                          "pr": (rec or {}).get("pr"),
                          "issue": issue if is_global else (rec or {}).get("issue"),
                          "path": None, "line": None, "created_at": iso(now), "status": "new",
                          "note": "", "reason": reason, "instruction": instruction,
                          "brief": brief.get("path"),
                          "record": _task_record(node, subject, rec, issue)})
            tx.write("queue", queue, "runner:manual", node=node, subject=subject, task=tid)
            if node == "ask" and key:
                answers = tx.read("answers", {})
                answers = answers if isinstance(answers, dict) else {}
                aid = rules.ask_id(key, run_visit)
                if aid not in answers:       # an answer already given is never overwritten
                    answers[aid] = _ask_record(rec, d, run_visit, tid, now)
                    tx.write("answers", answers, "runner:manual", item=key, question=aid)
            if key:
                backoff = tx.read("backoff", {}) or {}
                cooled = nd.get("modo") == "auto" and ("cooling" in reason.lower()
                                                        or _cooling(ctx, nd, backoff, now))
                wake = "answer" if node == "ask" else "cooldown" if cooled else "result"
                rec["parked"] = {"reason": f"manual:{node}", "node": node, "since": iso(now),
                                 "wake_on": wake, "task": tid, "detail": reason}
                manual = dict(rec.get("manual") or {})
                manual[node] = {"task": tid, "sha": sha, "visit": run_visit, "at": iso(now)}
                rec["manual"] = manual
                tx.write(f"work/{key}", rec, "runner:park", item=key, node=node, task=tid,
                         wake_on=wake)
        return _step(d, "manual", why=f"{tid}: {reason}")
    finally:
        dlock.release()


def act_escalate(ctx: Ctx, d: dict, dlock: DecisionLock) -> dict:
    now = ctx.now()
    node = d["node"]
    nd = ctx.node(node)
    key = None if nd.get("ambito") == "global" else d.get("subject")
    why = str(d.get("why") or f"{node}: escalated by the engine")
    stall = d.get("stall") is True or why.startswith(STALL_PREFIXES)
    # REG-3: M-4's capacity wait, as the engine marks it (capacity: true; wake_on in its draft)
    capacity = d.get("capacity") is True or d.get("wake_on") == "capacity"
    try:
        with state.transaction("runner:escalate", node=node, subject=key) as tx:
            if key:
                rec = _rec(tx, key)
                if not _is_open(rec) or (d.get("visit") is not None
                                         and int(rec.get("visit") or 0) != int(d["visit"])):
                    return _step(d, "aborted", why="the item moved or closed since the decision")
            qid = _escalate(tx, ctx, node, key, why, now, stall=stall, capacity=capacity)
        return _step(d, "escalated", why=f"{qid or 'an open question'}: {_short(why, 160)}")
    finally:
        dlock.release()


ACTS = {"advance": act_advance, "run": act_run, "spawn": act_spawn, "manual": act_manual,
        "escalate": act_escalate}


def paused_refusal(ctx: Ctx, d: dict) -> str | None:
    """F15, D-f: while paused only observa nodes run and items advance - what the engine
    proposes then. No agent spawns, no manual task is made (it would ask a human for new work)
    and no escalation is raised: whatever else a decision says is refused here too."""
    mode = lease.pause_mode()
    if mode is None or d.get("accion") == "advance":
        return None
    if d.get("accion") == "manual":
        return f"paused ({mode}): no manual task while paused (D-f)"
    if d.get("accion") == "escalate":
        return f"paused ({mode}): no escalation while paused (it waits for the resume)"
    # M-5 (round 2a): the one rule (rules.pause_refusal: an agent node, a GitHub-writing script
    # or the claim by role, any efecto but observa) asked of two facts - the graph's node and
    # the decision's own account of it - so a relabelled node cannot open the pause
    told = {"id": d.get("node"), "kind": d.get("kind"), "script": d.get("script"),
            "efecto": d.get("efecto")}
    for node in (ctx.node(d.get("node")), told):
        why = rules.pause_refusal(node)
        if why:
            return f"paused ({mode}): {d.get('node')}: {why}"
    return None


# --------------------------------------------------------------------------- the reaper (§6.8)

def reap_all(now=None, *, engine=None, rng=None, slot: int | None = None,
             ctx: Ctx | None = None) -> list[dict]:
    """Every leased or draining slot whose lease expired: freed when nothing of ours runs any more
    (an attempt, or a backoff after a reboot), drained with TERM then KILL when its holder is
    alive but silent or overdue. Also while paused - only the signalling waits (frozen)."""
    ctx = ctx or Ctx("work", engine=engine, rng=rng)
    now = ctx.now() if now is None else float(now)
    frozen = lease.paused_frozen()
    grace = knob("REAP_GRACE_S", 30.0)
    out = []
    for n, doc in sorted(lease.leases().items()):
        if slot is not None and n != slot:
            continue
        if doc.get("schema") != 2 or doc.get("state") not in LIVE:
            continue
        reason = lease.expired(doc, now, frozen=frozen)
        if reason is None:
            continue
        holder = doc.get("holder") or {}
        entry = {"slot": n, "lease": doc.get("lease"), "subject": holder.get("subject"),
                 "node": holder.get("node"), "reason": reason, "action": "none"}
        if reason in GONE_REASONS:
            if reason == "pid-gone" and holder.get("kind") != "v1-legacy":
                # OP-8: what the dead wrapper's group left (stopped forever after a freeze) ends
                # first, while the lease still names the group - outside the state lock
                entry["orphans"] = lease.signal(
                    doc, signal.SIGKILL, orphans_started_before=lease.orphan_bound(doc))
            entry["action"] = _reap_gone(ctx, doc, reason, now, frozen)
        elif reason in SILENT_REASONS:
            entry.update(_reap_silent(doc, reason, now, grace, frozen))
        out.append(entry)
    return out


def _as_read(tx, doc: dict, reason: str, now: float, frozen: bool) -> dict | None:
    """RN-9: the slot as it is now, inside the reaper's transaction - the same lease, state,
    heartbeat and bound process as the read the reason came from, and lease.expired still gives
    that reason (it reads /proc, no subprocess: allowed under the lock). Else None: the wrapper
    bound, heartbeated or ended meanwhile, and the reaper acts on nothing."""
    text = tx.read(f"slots/{doc.get('n')}", raw=True)
    try:
        current = json.loads(text) if text else None
    except ValueError:
        return None
    if not isinstance(current, dict):
        return None
    for field in ("lease", "state", "heartbeat", "pid", "pid_start", "boot_id"):
        if current.get(field) != doc.get(field):
            return None
    return current if lease.expired(current, now, frozen=frozen) == reason else None


# The reasons a lease ends that are no fault of its agent: a backoff on (node, subject), never an
# attempt. A lease never bound means the runner died between lease.acquire and the spawn (the
# ruling on qa-integration's finding): the agent never ran.
RUNNER_FAULTS = {
    "reboot": "agent reboot: the machine rebooted",
    "unbound": "lease {lease} was never bound: the runner died between lease.acquire and the "
               "spawn (the agent never ran)",
}


def _reap_gone(ctx: Ctx, doc: dict, reason: str, now: float, frozen: bool = False) -> str:
    lid = doc.get("lease")
    holder = doc.get("holder") or {}
    node, key = holder.get("node"), holder.get("subject")
    with state.transaction("runner:reap", slot=doc.get("n"), lease=lid, reason=reason) as tx:
        if _as_read(tx, doc, reason, now, frozen) is None:
            return "none"     # RN-9: it bound, beat or ended since the read
        if lease.release(lid, f"reaped:{reason}") is None:
            return "none"     # Minor 13: another lane reaped it first
        if holder.get("kind") == "v1-legacy":
            # round-2 note 6: a v1 process ended (or the machine rebooted); it was never this
            # loop's run, so nothing is counted, and its item stays parked legacy-live
            tx.history("runner:reap", slot=doc.get("n"), lease=lid, reason=reason, subject=key,
                       node=node, legacy=True)
            return "released"
        if tx.read(f"results/{lid}", raw=True) is not None \
                or tx.read(f"archive/results/{lid}", raw=True) is not None:
            return "released"   # its result says what happened: consume_results applies it
        if node and key and rules.valid_key(str(key)):
            if reason in RUNNER_FAULTS:   # not the agent's fault: a backoff, never an attempt
                _grow_backoff(tx, ctx, node, key, 6, RUNNER_FAULTS[reason].format(lease=lid),
                              now, kinds=("node",))
            else:
                _attempt(tx, ctx, node, key, 1, f"agent {reason}, no result (lease {lid})", now)
        tx.history("runner:reap", slot=doc.get("n"), lease=lid, reason=reason, subject=key,
                   node=node)
    return "released"


def _reap_silent(doc: dict, reason: str, now: float, grace: float, frozen: bool = False) -> dict:
    lid = doc.get("lease")
    if doc.get("state") == "leased":
        with state.transaction("runner:reap", slot=doc.get("n"), lease=lid, reason=reason) as tx:
            if _as_read(tx, doc, reason, now, frozen) is None:
                return {"action": "none"}      # RN-9: it heartbeat (or ended) since the read
            # v2.2: lease.py writes draining, draining_since and drain_reason (a savepoint)
            if lease.drain(lid, reason, now=now) is None:
                return {"action": "none"}
        return {"action": "draining", "signal": lease.signal(doc, signal.SIGTERM)}
    since = epoch(doc.get("draining_since"))
    if since is not None and now - since > grace:
        current = lease.leases().get(doc.get("n")) or {}
        if current.get("lease") != lid or current.get("state") != "draining":
            return {"action": "none"}          # released (its result written) or replaced
        return {"action": "killed", "signal": lease.signal(doc, signal.SIGKILL)}
    return {"action": "waiting"}


# --------------------------------------------------------------------------- consuming (§6.7)

def _measure_for(key, now: float):
    """work.measure, with no lock (M15), for an item that has a worktree."""
    if not key or not rules.valid_key(str(key)):
        return None
    try:
        rec = state.read(f"work/{key}")
    except state.StateError:
        return None
    if not isinstance(rec, dict) or not rec.get("worktree"):
        return None
    return work.measure(key, now=now)


def consume_results(now=None, *, engine=None, rng=None, ctx: Ctx | None = None) -> list[dict]:
    """Every pending result, oldest ended_at first: measured with no lock, then ONE transaction
    applies it, archives it and advances its item (B1)."""
    ctx = ctx or Ctx("work", engine=engine, rng=rng)
    now = ctx.now() if now is None else float(now)
    pending = state.read_many(prefixes=("results/",))
    order = sorted(pending, key=lambda name: (
        str((pending[name][0] or {}).get("ended_at") or "9999")
        if isinstance(pending[name][0], dict) else "9999", name))
    out, unparsable = [], {}
    for name in order:
        value = pending[name][0]
        key = value.get("subject") if isinstance(value, dict) else None
        facts = _measure_for(key, now)
        done = _consume_one(ctx, name, facts, now)
        if done is not None:
            out.append(done)
            if done.get("outcome") == "unreadable":
                unparsable[done["lease"]] = (value.error if isinstance(value, state.Corrupt)
                                             else "not a JSON object")
    flag_results(ctx, unparsable, now)
    return out


RESULT_ID = re.compile(r"^[LM]\d{8}T\d{6}-(?P<rest>.+)-[0-9a-f]{4}$")   # lease.acquire's ids


def _result_subject(ctx: Ctx, lid: str) -> str | None:
    """The item a result id names (L<ts>-<subject>-<node>-<hex4>), as the engine reads it."""
    m = RESULT_ID.match(lid)
    if not m:
        return None
    rest = m.group("rest")
    try:
        ids = [n.get("id") for n in ctx.graph().get("nodos") or [] if isinstance(n, dict)]
    except Exception:  # noqa: BLE001 - the question still names the file
        return None
    for nid in sorted((i for i in ids if isinstance(i, str)), key=len, reverse=True):
        if rest.endswith("-" + nid) and rules.valid_key(rest[:-len(nid) - 1]):
            return rest[:-len(nid) - 1]
    return None


def flag_results(ctx: Ctx, unparsable: dict, now: float) -> list[str]:
    """REG-1: a result file that does not parse stays pending (RN-2: it may be repaired) and its
    item busy (B5) - a busy item never stalls, so nothing else would ever tell a human. One
    question per such file, q-result-<lease>-n<k>, open while it does not parse; done once it
    parses again (it is then consumed) or is gone."""
    open_q = [t for t in _open_questions() if t.get("node") == "result"]
    open_lids = {t.get("result") for t in open_q}
    if not (set(unparsable) - open_lids or open_lids - set(unparsable)):
        return []                    # nothing to raise, nothing to close: no lock taken
    raised: list[str] = []
    try:
        with state.transaction("runner:escalate", results=sorted(unparsable)) as tx:
            queue = _queue(tx)
            changed = False
            for t in queue:
                if isinstance(t, dict) and t.get("kind") == "question" \
                        and t.get("node") == "result" and t.get("status") in OPEN \
                        and t.get("result") not in unparsable:
                    lid = t.get("result")
                    here = tx.read(f"results/{lid}", raw=True) is not None \
                        or tx.read(f"archive/results/{lid}", raw=True) is not None
                    t.update(status="done", note="the result parses again" if here
                             else "the result file is gone")
                    changed = True
            for lid, why in sorted(unparsable.items()):
                mine = [t for t in queue if isinstance(t, dict) and t.get("kind") == "question"
                        and t.get("node") == "result" and t.get("result") == lid]
                if any(t.get("status") in OPEN for t in mine):
                    continue
                key = _result_subject(ctx, lid)
                qid = f"q-result-{lid}-n{1 + len(mine)}"
                queue.append({"id": qid, "kind": "question", "node": "result", "subject": key,
                              "result": lid, "visit": None, "n": 1 + len(mine), "pr": None,
                              "issue": None, "path": f"state/results/{lid}.json", "line": None,
                              "created_at": iso(now), "status": "new", "note": "",
                              "reason": _short(
                                  f"state/results/{lid}.json does not parse ({why}): it stays "
                                  f"pending, and {key or 'its item'} is busy until it does (B5) "
                                  "- nothing runs for it. Repair the file by hand (the agent's "
                                  f"log: logs/agents/{lid}.log), or remove it to drop the "
                                  "result (its node then runs again)", 500),
                              "resume": "repair or remove the file: this question closes by "
                                        "itself"})
                raised.append(qid)
                changed = True
            if changed:
                tx.write("queue", queue, "runner:escalate", results=sorted(unparsable),
                         questions=raised)
    except state.StateError as exc:
        print(f"runner: the result question waits: {exc}", file=sys.stderr)
    return raised


def _awaited(tx, key: str, node, rec: dict, visit) -> bool | None:
    """NR-12's rule (work.py record keeps the same one): the loop waits for exactly this (node,
    visit) - W:next names it, W:manual[node] is for that visit, or the runner's manual task for
    it is open. None: neither W field names it and the queue cannot be read (unknown)."""
    nxt = rec.get("next") if isinstance(rec.get("next"), dict) else {}
    if nxt.get("node") == node and nxt.get("run_visit") == visit:
        return True
    manual = rec.get("manual") if isinstance(rec.get("manual"), dict) else {}
    if isinstance(manual.get(node), dict) and manual[node].get("visit") == visit:
        return True
    queue = _queue_or_none(tx)
    if queue is None:
        return None
    return any(isinstance(t, dict) and t.get("kind") == "manual" and t.get("node") == node
               and t.get("subject") == key and t.get("visit") == visit
               and t.get("status") in OPEN for t in queue)


def _stray_question(tx, key: str, rec: dict, r: dict, lid: str, now: float) -> str:
    """One question for a stray manual result (archived, nothing applied): q-stray-<lease>."""
    queue = _queue(tx)
    qid = f"q-stray-{lid}"
    if any(isinstance(t, dict) and t.get("id") == qid for t in queue):
        return qid
    nxt = rec.get("next") if isinstance(rec.get("next"), dict) else {}
    waits = f"{nxt.get('node')} at visit {nxt.get('run_visit')}" if nxt.get("node") else "no step"
    queue.append({"id": qid, "kind": "question", "node": "stray", "subject": key,
                  "result": lid, "visit": r.get("visit"), "n": 1, "pr": rec.get("pr"),
                  "issue": rec.get("issue"), "path": f"state/archive/results/{lid}.json",
                  "line": None, "created_at": iso(now), "status": "new", "note": "",
                  "reason": _short(f"a manual result for {r.get('node')} at visit "
                                   f"{r.get('visit')} was written outside work.py record, for a "
                                   f"step the loop is not waiting for ({key} waits for {waits}): "
                                   f"it is archived as stray, nothing was applied - "
                                   f"state/archive/results/{lid}.json", 500),
                  "resume": "nothing to resume: record the step with python3 bin/work.py record "
                            "when the loop asks for it, then python3 bin/task.py dismiss "
                            f"{qid} --note ..."})
    tx.write("queue", queue, "runner:consume", item=key, question=qid, result=lid)
    return qid


def _finish(tx, name: str, r: dict, now: float, refused: str | None) -> str:
    """consumed_at (and refused), then the move to archive/results/ (results are write-once:
    only RESULT_MUTABLE changes). Returns the archive name."""
    doc = dict(r)
    doc["consumed_at"] = iso(now)
    if refused is not None:
        doc["refused"] = refused
    tx.write(name, doc, "runner:consume", result=name, refused=refused)
    return tx.archive(name, "results", "runner:consume", result=name)


def _consume_one(ctx: Ctx, name: str, facts, now: float) -> dict | None:
    lid = name.split("/", 1)[1]
    with state.transaction("runner:consume", lease=lid) as tx:
        text = tx.read(name, raw=True)
        if text is None:
            return None              # another lane consumed it meanwhile
        try:
            r = json.loads(text)
        except ValueError:
            r = None
        if not isinstance(r, dict):
            # RN-2: a result that does not parse may still be repaired (§2 item 9): it stays
            # pending - the engine counts its item busy meanwhile - and is reported
            print(f"runner: {name} does not parse: left pending until it is repaired",
                  file=sys.stderr)
            return {"lease": lid, "subject": None, "node": None, "outcome": "unreadable"}
        key, node = r.get("subject"), r.get("node")
        entry = {"lease": lid, "subject": key, "node": node, "outcome": None}
        lease.release(lid, str(r.get("status") or r.get("error_kind") or "consumed"))
        rec = _rec(tx, key)
        if rec is None:              # no such item: nothing could ever apply it
            _finish(tx, name, r, now, None)
            entry["outcome"] = "no-item"
            return entry
        if rec.get("unreadable"):
            # RN-2: never archive a result unapplied because its record cannot be read now (a
            # hand edit): it waits, and applies once the record parses - or the paid fix would
            # be spawned again
            print(f"runner: {name} waits: state/work/{key}.json cannot be read", file=sys.stderr)
            entry["outcome"] = "waiting"
            return entry
        if rec.get("closed"):        # M16: a closed item never moves; its result is archived
            _finish(tx, name, r, now, None)
            entry["outcome"] = "closed"
            return entry
        if r.get("kind") == "manual":
            # defence in depth behind NR-12: a manual result written straight to disk applies
            # only to the step the loop waits for (agent results pass the lease and visit checks)
            awaited = _awaited(tx, key, node, rec, r.get("visit"))
            if awaited is None:
                print(f"runner: {name} waits: state/queue.json cannot be read, and neither "
                      f"W:next nor W:manual names {node} at visit {r.get('visit')}",
                      file=sys.stderr)
                entry["outcome"] = "waiting"
                return entry
            if not awaited:
                _finish(tx, name, r, now, f"stray: the loop was not waiting for {node} at visit "
                                          f"{r.get('visit')} (no W:next, W:manual or open manual "
                                          "task names it)")
                _stray_question(tx, key, rec, r, lid, now)
                entry["outcome"] = "stray"
                return entry
        work.apply_measure(tx, key, facts)
        rec = _rec(tx, key)
        if r.get("exit") == 6:
            _finish(tx, name, r, now, None)
            provider = r.get("model") if r.get("error_kind") == "provider" else None
            entry["outcome"] = _grow_backoff(tx, ctx, node, key, 6,
                                             f"{node} result {lid}: {r.get('error_kind')}: "
                                             f"{r.get('error') or ''}", now, provider=provider)
            return entry
        if r.get("exit") == 2:
            _finish(tx, name, r, now, None)
            _escalate(tx, ctx, node, key, f"{node} result {lid} exited 2 (a usage error the "
                                          f"runner caused): {r.get('error') or ''}", now, code=2)
            entry["outcome"] = "escalated"
            return entry
        why = rules.result_refusal(node, r, rec, queue=_queue_or_none(tx))   # NR-9
        if why is None and node == "review" and r.get("status") in rules.DONE_OK \
                and r.get("verdict") not in ("green", "red"):
            why = "a finished review without a VERDICT line (green or red)"
        if why:
            _finish(tx, name, r, now, why)
            entry["outcome"] = _refused(tx, ctx, r, rec, why, now)
            return entry
        entry["outcome"] = _accepted(tx, ctx, name, r, rec, now)
        return entry


def _refused(tx, ctx: Ctx, r: dict, rec: dict, why: str, now: float) -> str:
    key, node = r["subject"], r["node"]
    if r.get("kind") == "manual":     # B2: the task stays open and says why; no attempt
        tid = r.get("task") or ((rec.get("manual") or {}).get(node) or {}).get("task")

        def fn(queue):
            hit = False
            for t in queue if isinstance(queue, list) else []:
                if isinstance(t, dict) and t.get("id") == tid and t.get("status") in OPEN:
                    t["note"] = _short(f"refused: {why}", 400)
                    hit = True
            return queue if hit else state.UNCHANGED
        if tid:
            tx.update("queue", fn, "runner:consume", [], task=tid, refused=why)
        rec = _rec(tx, key)
        rec["last_error"] = {"node": node, "code": None, "at": iso(now), "message": _short(why)}
        tx.write(f"work/{key}", rec, "runner:consume", item=key, refused=why)
        return "refused"
    if why.startswith("dirty"):        # B7: only a human can clean the worktree
        _escalate(tx, ctx, node, key,
                  f"{node} reported {r.get('status')} with uncommitted changes in "
                  f"{rec.get('worktree') or 'the worktree'}: commit, stash or discard them, "
                  f"then python3 bin/work.py resume {key}", now, code=1)
        return "escalated"
    if why.startswith("fork not read"):
        # v2.3, M-2 (§6.7): re-running the agent would find nothing to do - only a human can
        # tell whose the fork head is: at once, no attempt
        _escalate(tx, ctx, node, key,
                  f"{node} reported {r.get('status')}, but the fork head could not be read, so "
                  f"its push cannot be vouched for: look at the fork, sync the worktree with it, "
                  f"then python3 bin/work.py vouch {key} and python3 bin/work.py resume {key}",
                  now, code=1)
        return "escalated"
    if why.startswith("visit "):       # a stale visit: it says nothing about this step
        return "refused"
    return _attempt(tx, ctx, node, key, 1, f"result {r.get('lease')} refused: {why}", now)


def _accepted(tx, ctx: Ctx, name: str, r: dict, rec: dict, now: float) -> str:
    key, node = r["subject"], r["node"]
    archived = _finish(tx, name, r, now, None)
    rec = _rec(tx, key)
    results = dict(rec.get("results") or {})
    old = results.get(node) if isinstance(results.get(node), dict) else None
    if not (old and int(old.get("visit") or 0) > int(r.get("visit") or 0)):
        results[node] = {"lease": r.get("lease"), "kind": r.get("kind"), "visit": r.get("visit"),
                         "status": r.get("status"), "exit": r.get("exit"), "head": r.get("head"),
                         "tree": r.get("tree"), "progress": r.get("progress"),
                         "dirty": r.get("dirty"), "at": iso(now),
                         "file": f"state/{archived}.json", "error": r.get("error")}
    rec["results"] = results
    rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
    if node == "fix" and rnd is not None:
        outcomes = dict(rnd.get("outcomes") or {})
        for tid, out in (r.get("tasks") or {}).items():
            if tid in (rnd.get("tasks") or []) and isinstance(out, dict):
                outcomes[tid] = {"outcome": out.get("outcome"), "note": out.get("note") or "",
                                 "by": r.get("kind")}
        rnd["outcomes"] = outcomes
        if r.get("kind") == "agent" and r.get("status") in rules.DONE_OK and r.get("head") \
                and rnd.get("closed_at") is None:
            # the ruling (M-1 residue, the driver's I8 loop): the head and tree the agent's fix
            # produced, in the transaction that records it; observers measure W:fix_in_worktree
            # from them (ancestry of fix_head, or the tree: a squash is no dropped fix) and
            # publish-update needs it. A manual fix's are work.py record's (it measured them)
            rnd["fix_head"] = r["head"]
            rnd["fix_tree"] = r.get("tree")
    if node == "implement" and r.get("status") in rules.DONE_OK and r.get("head") \
            and r.get("fork_read") and r.get("fork_head") == r.get("head"):
        rec["fork_expect"] = r["head"]     # PG-1: implement pushed it; the loop vouches for it
    if node == "review" and r.get("status") in rules.DONE_OK \
            and r.get("verdict") in ("green", "red"):
        verdicts = dict(rec.get("verdicts") or {})
        verdicts["review"] = {"sha": r.get("head"), "tree": r.get("tree"),
                              "verdict": r.get("verdict"), "at": iso(now),
                              "file": r.get("report"), "by": r.get("kind")}
        rec["verdicts"] = verdicts
    nxt = rec.get("next") if isinstance(rec.get("next"), dict) else None
    edge = nxt.get("edge") if nxt and nxt.get("node") == node else None
    parked = rec.get("parked") if isinstance(rec.get("parked"), dict) else None
    human = _human_park(parked)
    if human and not (nxt and nxt.get("node") == node):   # W:next advances it after the resume
        rec["next"] = {"node": node, "edge": edge, "run_visit": r.get("visit"), "at": iso(now)}
    tx.write(f"work/{key}", rec, "runner:consume", item=key, node=node, result=r.get("lease"),
             status=r.get("status"))
    tid = r.get("task") or ((rec.get("manual") or {}).get(node) or {}).get("task")
    if r.get("kind") == "manual" and tid:
        def done(queue):
            hit = False
            for t in queue if isinstance(queue, list) else []:
                if isinstance(t, dict) and t.get("id") == tid and t.get("status") in OPEN:
                    t.update(status="done", note=f"recorded in {r.get('lease')}")
                    hit = True
            return queue if hit else state.UNCHANGED
        tx.update("queue", done, "runner:consume", [], task=tid)
    model = r.get("model") if r.get("status") in rules.DONE_OK else None
    _clear_success(tx, node, key, provider=model)
    if human:
        return "recorded"
    return _advance_tx(tx, ctx, key, node, edge, int(r.get("visit") or 0) - 1, now)


# --------------------------------------------------------------------------- withdrawal (§6.9)

def withdraw_manual(ctx: Ctx, now: float) -> list[str]:
    """A `new` manual task of an agent node is dismissed - and its item unparked - once the node
    runs automatically again and the provider settled (M7, Minor 16). A taken task stays."""
    pol = ctx.pol()
    queue = state.read("queue", []) or []
    backoff = state.read("backoff", {}) or {}
    candidates = []
    for t in queue if isinstance(queue, list) else []:
        if not (isinstance(t, dict) and t.get("kind") == "manual" and t.get("status") == "new"
                and t.get("node")):
            continue
        nd = ctx.node(t["node"])
        if nd.get("kind") != "agent" or nd.get("modo") != "auto" or not nd.get("requiere"):
            continue
        model = rules.agent_model(pol, nd["requiere"][0])
        if model is None:
            continue
        entry = backoff.get(f"provider:{model}") if isinstance(backoff, dict) else None
        if (nd.get("si_6") or {}).get("backoff") == "provider" \
                and rules.provider_cooling(entry, pol, now):
            continue
        if rules.provider_withdrawable(entry, pol, now):
            candidates.append(t)
    withdrawn = _withdraw_claims(queue, now)
    for t in candidates:
        tid, node, key = t["id"], t["node"], t.get("subject")
        with state.transaction("runner:withdraw", task=tid) as tx:
            q = _queue(tx)
            hit = next((x for x in q if isinstance(x, dict) and x.get("id") == tid
                        and x.get("status") == "new"), None)
            if hit is None:
                continue
            rec = _rec(tx, key)
            if _is_open(rec) and _human_park(rec.get("parked")):
                continue        # §6.9 (v2.3 final): never while a human holds the item
            hit.update(status="dismissed", note="the node runs automatically again")
            tx.write("queue", q, "runner:withdraw", task=tid, node=node, item=key)
            if _is_open(rec):
                parked = rec.get("parked") if isinstance(rec.get("parked"), dict) else None
                if parked and (parked.get("task") == tid or parked.get("reason") ==
                               f"manual:{node}"):
                    rec["parked"] = None      # its own park (a human's never gets here)
                manual = dict(rec.get("manual") or {})
                manual.pop(node, None)
                rec["manual"] = manual
                if isinstance(rec.get("next"), dict) and rec["next"].get("node") == node:
                    rec["next"] = None
                tx.write(f"work/{key}", rec, "runner:withdraw", task=tid, node=node, item=key)
        withdrawn.append(tid)
    return withdrawn


FIX_BRANCH = re.compile(r"^fix/(\d+)-")


def _claims_under_way() -> set[int] | None:
    """REG-4: the issues a claim is under way for - a fix/<N>-* branch exists locally or in the
    fork (adopt's issues.json claim, from gitfacts) or an open PR's head is one (prs.json). Read
    with no lock, before the queue's transaction (M15). None: they cannot be read."""
    try:
        issues = state.read("issues", {}) or {}
        prs = state.read("prs", {}) or {}
    except state.StateError:
        return None
    out: set[int] = set()
    for n, entry in (issues.items() if isinstance(issues, dict) else []):
        claim = entry.get("claim") if isinstance(entry, dict) else None
        if isinstance(claim, dict) and (claim.get("branch") or claim.get("kind") in
                                        ("branch", "draft-pr")):
            with contextlib.suppress(TypeError, ValueError):
                out.add(int(entry.get("number") or n))
    for pr in (prs.values() if isinstance(prs, dict) else []):
        hit = FIX_BRANCH.match(str((pr or {}).get("head") or "")) if isinstance(pr, dict) else None
        if hit:
            out.add(int(hit.group(1)))
    return out


def _withdraw_claims(queue, now: float) -> list[str]:
    """RN-6: a claim task whose issue select no longer picks is withdrawn - the queue must not
    offer a claim nobody should make (select replaced its pick, or picks nothing). REG-4: never
    while a claim of that issue is under way (a human between M14's steps), and only a `new`
    task (§6.9: a taken one is never withdrawn), checked in the transaction."""
    try:
        sel = state.read("selection")
    except state.StateError:
        return []                    # unknown: never withdraw on a guess
    pick = sel.get("pick") if isinstance(sel, dict) and isinstance(sel.get("pick"), dict) else {}
    picked = pick.get("issue") if pick.get("kind") == "issue" else None
    candidates = [t for t in queue if isinstance(t, dict) and t.get("kind") == "manual"
                  and t.get("node") == "claim" and t.get("issue") != picked]
    if not candidates:
        return []
    under_way = _claims_under_way()
    if under_way is None:
        return []                    # unknown: never withdraw on a guess
    stale = [t["id"] for t in candidates if t.get("issue") not in under_way]
    if not stale:
        return []
    withdrawn: list[str] = []

    def fn(q):
        withdrawn.clear()
        for t in q if isinstance(q, list) else []:
            if isinstance(t, dict) and t.get("id") in stale and t.get("status") == "new":
                t.update(status="dismissed",
                         note=f"select no longer picks #{t.get('issue')}"
                              + (f" (it picks #{picked})" if picked is not None else ""))
                withdrawn.append(t["id"])
        return q if withdrawn else state.UNCHANGED

    state.update("queue", fn, "runner:withdraw", [], tasks=stale)
    return withdrawn


# --------------------------------------------------------------------------- the tick (§6.2)

def tick(lane: str, *, budget_s=None, max_steps=None, executor=None, spawner=None, decider=None,
         clock=time.time, rng=None, dry_run: bool = False, engine=None) -> dict:
    """One tick of a lane. Returns {"lane", "steps": [...], "stopped", "duration_s"}."""
    if lane not in LANES:
        raise ValueError(f"lane {lane!r} is not one of {', '.join(LANES)}")
    ctx = Ctx(lane, engine=engine, clock=clock, rng=rng, executor=executor, spawner=spawner,
              decider=decider, dry_run=dry_run)
    out = {"lane": lane, "steps": [], "stopped": None, "duration_s": 0.0}
    with lane_lock(lane) as held:
        if not held:
            say(f"another {lane} tick holds the lane")
            out["stopped"] = "lane-busy"
            return out
        if dry_run:
            return _dry_run(ctx, out)
        started = ctx.now()
        try:
            _loop(ctx, out, budget_s, max_steps, started)
        finally:
            out["duration_s"] = round(ctx.now() - started, 1)
            _summary(lane, out)
    return out


def _summary(lane: str, out: dict) -> None:
    log_line(lane, f"tick steps={len(out['steps'])} stopped {out['stopped']} "
                   f"{out['duration_s']}s")
    try:
        state.append_history("tick", lane=lane, steps=len(out["steps"]),
                             stopped=out["stopped"], duration_s=out["duration_s"])
    except state.StateError:
        pass   # the tick's own failure is what the caller reports


def _dry_run(ctx: Ctx, out: dict) -> dict:
    view = ctx.engine.view(ctx.now())
    d = ctx.decider(view, ctx.lane) or {}
    if d.get("node") is None:
        print("NOTHING ELIGIBLE")
    else:
        print(f"{d.get('node')}\t{d.get('subject') or '-'}\t{d.get('accion')}\t{d.get('why')}")
    for s in d.get("skipped") or []:
        if isinstance(s, dict):
            print(f"  skipped {s.get('node')}\t{s.get('subject') or '-'}\t{s.get('why')}")
    out["stopped"] = "dry-run"
    return out


def _loop(ctx: Ctx, out: dict, budget_s, max_steps, started: float) -> None:
    lane = ctx.lane
    now = ctx.now()
    record_policy(ctx, now)                                   # 2
    clear_stale_markers(lane, now)                            # 3
    if lane in ("observe", "work"):
        reap_all(now, ctx=ctx)                                # 4
    if lane == "work":
        consume_results(now, ctx=ctx)                         # 5
        withdraw_manual(ctx, now)
    if lane in ("work", "heavy"):
        work.measure_all(skip_busy=True, now=now)             # 6 (git with no lock, M15)
    limit = int(max_steps or knob(f"LANE_MAX_STEPS_{lane.upper()}", MAX_STEPS[lane],
                                  minimum=1))
    budget = float(budget_s or knob(f"LANE_BUDGET_{lane.upper()}_S", BUDGET_S.get(lane, 0),
                                    minimum=1)) if lane != "observe" else None
    seen: set = set()
    while True:                                               # 7
        if len(out["steps"]) >= limit:
            out["stopped"] = "max-steps"
            return
        if budget is not None and ctx.now() - started >= budget:
            out["stopped"] = "budget"
            return
        if lane == "work":
            consume_results(ctx.now(), ctx=ctx)               # B5: before every View.load
        dlock = DecisionLock()
        if not dlock.acquire(DECIDE_LOCK_WAIT_S):
            out["stopped"] = "decision-lock"
            return
        try:
            view = ctx.view = ctx.engine.view(ctx.now())
            d = ctx.decider(view, lane)
            flag_records(d, ctx.now())
            wake_capacity(d, ctx.now())
            if not isinstance(d, dict) or d.get("node") is None:
                out["stopped"] = "nothing-eligible"
                return
            signature = (d.get("accion"), d.get("node"), d.get("subject"), d.get("run_visit"),
                         d.get("visit"))
            if signature in seen:      # the engine proposed what this tick just did: a bug
                log_line(lane, f"stop: {d.get('accion')} {d.get('node')} "
                               f"{d.get('subject') or '-'} was decided twice in one tick")
                out["stopped"] = "repeated"
                return
            seen.add(signature)
            timeout = d.get("timeout_s") or ctx.node(d["node"]).get("timeout_s") or 0
            if budget is not None and d.get("accion") == "run" and out["steps"] \
                    and budget - (ctx.now() - started) < float(timeout):
                out["stopped"] = "budget"
                return
            refusal = paused_refusal(ctx, d)
            if refusal:
                step = _step(d, "paused", why=refusal)
                out["steps"].append(step)
                _log_step(lane, step)
                out["stopped"] = "paused"
                return
            act = ACTS.get(d.get("accion"))
            if act is None:
                out["stopped"] = f"unknown accion {d.get('accion')!r}"
                return
            step = act(ctx, d, dlock)
        finally:
            dlock.release()
        out["steps"].append(step)
        _log_step(lane, step)
        if step["outcome"] == "no-slot":
            out["stopped"] = "no-slot"
            return


RECORD_FLAGS = ("unreadable work record", "malformed work record")
SLOT_SUBJECT = re.compile(r"^slot-([A-Za-z0-9_-]+)$")     # the engine's malformed[].subject


def _is_slot_question(t) -> bool:
    return isinstance(t, dict) and t.get("kind") == "question" and t.get("node") == "slot"


def _open_questions() -> list[dict]:
    """A lock-free look (M15) at the open questions: what a decision may raise or close."""
    try:
        queue = state.read("queue", []) or []
    except state.StateError:
        return []
    return [t for t in (queue if isinstance(queue, list) else []) if isinstance(t, dict)
            and t.get("kind") == "question" and t.get("status") in OPEN]


def flag_records(d, now: float) -> list[str]:
    """M-8 (round 2a): a work record the engine skips as unreadable or malformed would wait in
    silence forever (no node runs for it, so nothing stalls): one question names it - one while
    it is open. Every decision also lists in `malformed` what the engine cannot use: a record
    there gets the same question, and a SLOT there (a torn or malformed lease file: its holder is
    unknown, so every item's busy check is unknown and nothing runs for anyone, M-10) gets one of
    its own, q-slot-<n>-n<k>. Both close by themselves (REG-2): a slot's on the first decision
    that no longer lists it, a record's on the first that considered the item (it decided it or
    skipped it for another reason) and no longer flags it - never on a decision that did not
    look at the item, so a record flagged only while deciding does not flap."""
    if not isinstance(d, dict):
        return []
    flagged = {}
    considered = {str(d["subject"])} if d.get("subject") else set()
    for s in d.get("skipped") or []:
        if not isinstance(s, dict) or not s.get("subject"):
            continue
        considered.add(str(s["subject"]))
        if str(s.get("why") or "").startswith(RECORD_FLAGS) and rules.valid_key(str(s["subject"])):
            flagged.setdefault(s["subject"], s["why"])
    listed = d.get("malformed") if isinstance(d.get("malformed"), list) else None
    slots = {}
    for m in listed or []:
        if not isinstance(m, dict):
            continue
        if m.get("kind") == "work" and rules.valid_key(str(m.get("subject") or "")):
            flagged.setdefault(m["subject"], str(m.get("why") or "malformed work record"))
        elif m.get("kind") == "slot":
            hit = SLOT_SUBJECT.match(str(m.get("subject") or ""))
            if hit:
                n = int(hit.group(1)) if hit.group(1).isdigit() else hit.group(1)
                slots.setdefault(n, str(m.get("why") or "it cannot be used"))
    readable = (considered - set(flagged)) if listed is not None else set()
    open_q = _open_questions()
    open_records = {t.get("subject") for t in open_q if t.get("node") == "record"}
    open_slots = {t.get("slot") for t in open_q if _is_slot_question(t)}
    if not (set(flagged) - open_records or set(slots) - open_slots or open_records & readable
            or (listed is not None and open_slots - set(slots))):
        return []                    # nothing to raise, nothing to close: no lock taken
    raised = []

    def fn(queue):
        if not isinstance(queue, list):
            raise state.StateError("state/queue.json is not a list of tasks")
        raised.clear()
        changed = False
        for t in queue:
            if isinstance(t, dict) and t.get("kind") == "question" and t.get("node") == "record" \
                    and t.get("status") in OPEN and t.get("subject") in readable:
                t.update(status="done", note="the record is readable again")
                changed = True
        for key, why in sorted(flagged.items()):
            mine = [t for t in queue if isinstance(t, dict) and t.get("kind") == "question"
                    and t.get("subject") == key and t.get("node") == "record"]
            if any(t.get("status") in OPEN for t in mine):
                continue
            qid = rules.question_id(key, "record", 0, 1 + len(mine))
            queue.append({"id": qid, "kind": "question", "node": "record", "subject": key,
                          "visit": 0, "n": 1 + len(mine), "pr": None, "issue": None,
                          "path": f"state/work/{key}.json", "line": None,
                          "created_at": iso(now), "status": "new", "note": "",
                          "reason": _short(f"state/work/{key}.json cannot be used: {why}. "
                                           "Repair it by hand", 500),
                          "resume": "repair the file; this question closes by itself"})
            raised.append(qid)
            changed = True
        if listed is not None:
            for t in queue:
                if _is_slot_question(t) and t.get("status") in OPEN and t.get("slot") not in slots:
                    t.update(status="done", note="the slot is readable again")
                    changed = True
        for n, why in sorted(slots.items(), key=lambda kv: str(kv[0])):
            mine = [t for t in queue if _is_slot_question(t) and t.get("slot") == n]
            if any(t.get("status") in OPEN for t in mine):
                continue
            qid = f"q-slot-{n}-n{1 + len(mine)}"
            queue.append({"id": qid, "kind": "question", "node": "slot", "subject": None,
                          "slot": n, "visit": None, "n": 1 + len(mine), "pr": None,
                          "issue": None, "path": f"state/slots/{n}.json", "line": None,
                          "created_at": iso(now), "status": "new", "note": "",
                          "reason": _short(f"{why} (state/slots/{n}.json): its holder is "
                                           "unknown, so every item's busy check is unknown and "
                                           "no agent is spawned for anyone (M-10). Repair or "
                                           "remove it by hand - check first that no agent of "
                                           "its lease still runs (python3 bin/lease.py list)",
                                           500),
                          "resume": "repair or remove the slot file: the first tick that finds "
                                    "it readable closes this question"})
            raised.append(qid)
            changed = True
        return queue if changed else state.UNCHANGED

    try:
        state.update("queue", fn, "runner:escalate", [], records=sorted(flagged),
                     slots=sorted(str(n) for n in slots))
    except state.StateError as exc:
        print(f"runner: the record question waits: {exc}", file=sys.stderr)
    return raised


def _log_step(lane: str, step: dict) -> None:
    log_line(lane, f"{step['accion']} {step['node']} {step['subject'] or '-'} "
                   f"{str(step['sha'] or '-')[:7]} rc={'-' if step['rc'] is None else step['rc']} "
                   f"{step['outcome']} {step['duration_s']}s {step['why'] or ''}".rstrip())


# --------------------------------------------------------------------------- the command line

def _positive(kind):
    def parse(text):
        try:
            value = kind(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{text!r} is not a number") from exc
        if value <= 0:
            raise argparse.ArgumentTypeError(f"{text!r} is not positive")
        return value
    return parse


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="runner.py", description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__[__doc__.index("USAGE"):])
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--lane", choices=LANES, help="run one tick of this lane")
    what.add_argument("--reap", action="store_true", help="reap the expired leases, then exit")
    what.add_argument("--consume", action="store_true", help="consume the pending results")
    ap.add_argument("--budget-s", type=_positive(float), help="this tick's time budget")
    ap.add_argument("--max-steps", type=_positive(int), help="this tick's step budget")
    ap.add_argument("--dry-run", action="store_true",
                    help="decide once and print it: no write, no decide line")
    ap.add_argument("--slot", type=_positive(int), help="with --reap: only this slot")
    args = ap.parse_args(argv)  # a usage error exits 2, --help exits 0
    if args.slot is not None and not args.reap:
        ap.error("--slot goes with --reap")
    if not args.lane and (args.budget_s or args.max_steps or args.dry_run):
        ap.error("--budget-s, --max-steps and --dry-run go with --lane")
    return args


def _classify(engine, exc: BaseException) -> int | None:
    """The engine's own errors: InvalidGraph is 1, Unreadable is 6 (§5.8)."""
    try:
        if isinstance(exc, engine.InvalidGraph):
            return 1
        if isinstance(exc, engine.Unreadable):
            return 6
    except Exception:  # noqa: BLE001 - an engine that cannot even be asked: not its error
        return None
    return None


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    engine = Engine()
    try:
        if args.reap:
            for entry in reap_all(engine=engine, slot=args.slot):
                print(json.dumps(entry, sort_keys=True))
            return 0
        if args.consume:
            for entry in consume_results(engine=engine):
                print(json.dumps(entry, sort_keys=True))
            return 0
        out = tick(args.lane, budget_s=args.budget_s, max_steps=args.max_steps,
                   dry_run=args.dry_run, engine=engine)
        if out["stopped"] not in ("lane-busy", "dry-run"):
            say(f"{args.lane}: {len(out['steps'])} step(s), stopped {out['stopped']} "
                f"({out['duration_s']}s)")
        return 0
    except state.StateError:
        return 6
    except EngineMissing as exc:
        print(f"runner: could not decide: {exc}", file=sys.stderr)
        return 6
    except Exception as exc:  # noqa: BLE001 - the engine's errors are exit codes, the rest raise
        code = _classify(engine, exc)
        if code is None:
            raise
        print(f"runner: {'the graph is invalid' if code == 1 else 'could not read'}: {exc}",
              file=sys.stderr)
        return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
