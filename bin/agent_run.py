#!/usr/bin/env python3
"""agent_run.py - the detached wrapper of one agent run: it holds the lease, runs the dispatch,
measures what the agent left behind, and writes the one result the runner consumes.

WHY: v1 trusted the agent's words for the commit (F30: the first hex-looking token, so the
CodeRabbit comment `cr-340-4756532939` became the "sha" 4756532939) and kept a LIVE slot without
ever checking its pid (F21). Here the head is MEASURED with git and the text's sha is only a
cross-check; the lease names this process (pid + start time + boot id) as the setsid group leader
the runner spawned (F33) and is renewed by a heartbeat; and every run ends with a result file,
also a run the reaper stops (SIGTERM: `terminated`) or one whose lease is gone (`lease-lost`).

WHAT (docs/loop-v2.md §7.2, the v2.1 rules)
  1. lease.bind: not ours (or gone) → exit 6, nothing runs. Then lease.pause_mode() (Minor 14):
     stop → a `terminated` result, nothing runs; freeze → it waits, polling the marker, until the
     freeze is over (AG-5: no self-STOP, so a resume can never be missed). The lease's holder
     must be this item, node and visit, else a result with exit 2 (the runner rendered a wrong
     argv: it escalates); a usage error whose --lease binds is recorded the same way (AG-10).
  2. a heartbeat thread (LEASE_HEARTBEAT_S). LeaseLost → stop the agent's group and fence the
     run: no further turn is paid for, and the result is `lease-lost` (exit 6).
  3. SIGTERM: the handler only raises Terminated - it never writes state, because a write from a
     handler that interrupted an open transaction would join it and be discarded with it. The
     unwinding path stops the group, writes `terminated` (exit 6) in a fresh transaction, releases.
     Once the agent has finished, a TERM is HELD (AG-1): its work is done and must not be thrown
     away, so the measure goes on (NR-21: the fork read is not cut short, an implement DONE needs
     it) and the TERM is honoured once the result and the release are committed. The held window
     is bounded (NR-22): every git call of the measure is watched, and once the TERM has waited
     REAP_GRACE_S - 5 s the measure stops and the run records `terminated` with what it measured,
     before the reaper's KILL would leave no result at all.
  4. head_before; 5. dispatch.dispatch (CARGO_TARGET_DIR, the log logs/agents/<lease>.log, the
     lease as the session title; a turn running when the lease is lost stops within a poll,
     AG-11); 6. stop what the agent left running, THEN measure: head, tree, dirty
     (rules.DIRTY_ARGV, M13), the branch it is on (another one is no DONE: AG-2), the fork's head
     (ls-remote of exactly refs/heads/<branch>), progress, sha_mismatch;
  7. the task outcomes (fix; none in a result that could not be judged) and the review
     verdict, read from the agent's text; the report
     (Minor 21): the agent writes reports/work/<K>/r<n>-<node>.md, the path the brief names, and
     the run files it as r<n>-<node>-v<visit>.md; a file found there BEFORE the run is renamed
     r<n>-<node>-orphan-<UTC time>.md first, so it is never this run's. Nothing is deleted;
     every name is rules.report_path's;
  8.+9. one transaction: results/<lease> and the release of the lease (outcome: status or kind).
  Nothing slow runs under the state lock (M15): git and the group stop come before the write.
  The group is stopped only when this process leads its session (the runner starts it with
  setsid); run by hand, it signals nothing but the agent dispatch started.

USAGE
  python3 bin/agent_run.py --lease L --item K --node fix|implement|review --visit V \
      --worktree W --branch B --brief P --prompt P [--model M] [--timeout S] [--nudges N] \
      [--target-dir D] [--fork-remote FORK_REMOTE]

ENVIRONMENT
  ORCH_DIR, LEASE_HEARTBEAT_S (30), AGENT_KILL_GRACE_S (20), FORK_REMOTE (fork),
  FETCH_TIMEOUT_S (120, the ls-remote), REAP_GRACE_S (30, the reaper's TERM-to-KILL time, which
  bounds a held TERM), and what bin/dispatch.py reads

EXIT CODES
  0 the agent left DONE / DONE_WITH_CONCERNS   1 BLOCKED / NEEDS_CONTEXT   2 usage, or a lease
  held for another item   6 could not judge (no lease, a provider or agent error, a timeout, a
  lost lease, SIGTERM, a worktree that cannot be measured)
"""
from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import dispatch  # noqa: E402  the turns
import lease  # noqa: E402  bind, heartbeat, release
import rules  # noqa: E402  DIRTY_ARGV, parse_porcelain, valid_key, GIT_NAME_RE
import state  # noqa: E402  the one writer of state/

AGENT_NODES = ("fix", "implement", "review")
LEASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,126}$")   # it names results/<lease>
# docs/loop-v2.md §7.2 step 7, plus one optional trailing period (v2.1); the last line of a task
# wins. Anchored as before: a bullet, or anything after the period, is no task line.
TASK_LINE = re.compile(
    r"(?im)^\s*task\s+(\S+)\s*:\s*(fixed|dismissed)(?:\s*:\s*(.+?))?\s*\.?\s*$")
VERDICT_LINE = re.compile(r"VERDICT:\s*spec\s*(✅|❌)\s*,\s*quality\s*(approved|not approved)",
                          re.IGNORECASE)
REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")   # they would point git elsewhere
PAUSE_POLL_S = 1.0        # how often a frozen loop is looked at again (AG-5)
HELD_MARGIN_S = 5.0       # a held TERM is answered this long before the reaper's KILL (NR-22)


class Terminated(BaseException):
    """SIGTERM. Raised by the handler in the main thread; a BaseException, so no `except
    Exception` on the way swallows it."""


class Fenced(BaseException):
    """The lease is no longer ours: no further turn, and the result says lease-lost."""


class Cut(Exception):
    """A watched git call was stopped: a held TERM has waited as long as it safely can."""


class Usage(SystemExit):
    """Exit 2, with argparse's message (AG-10 records it when the lease binds)."""

    def __init__(self, message: str):
        super().__init__(2)
        self.message = message


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise Usage(message)


class _NoLease(Exception):
    pass


class _Tolerant(argparse.ArgumentParser):
    """The pre-parse of an argv that may not parse: it never prints and never exits."""

    def error(self, message):
        raise _NoLease(message)


def lease_of(argv: list[str]) -> str | None:
    """The --lease of an argv, read the way the strict parser reads it (`--lease L`,
    `--lease=L`, an abbreviation such as `--lea L`), whatever else the argv holds or lacks
    (AG-10). None when there is none, or when it cannot name a result file."""
    pre = _Tolerant(add_help=False)
    pre.add_argument("--lease")
    try:
        known, _ = pre.parse_known_args(argv)
    except _NoLease:
        return None
    value = known.lease
    return value if isinstance(value, str) and LEASE_ID.match(value) else None


def iso(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def log(message: str) -> None:
    print(f"agent_run: {iso()} {message}", file=sys.stderr, flush=True)


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _on_sigterm(signum, frame):
    raise Terminated()


def _install(sig: int, handler):
    """signal.signal, or None when this is not the main thread (it cannot install a handler)."""
    try:
        return signal.signal(sig, handler)
    except ValueError:
        return None


def _stop_group_if_leader(grace: float, leader: bool | None = None) -> list[int]:
    """Stop every other process of this process's group - only when it leads its session: then
    the group is the agent's. A wrapper run by hand leads nothing and signals nothing here."""
    if leader is None:
        leader = os.getsid(0) == os.getpid()
    return dispatch.stop_group(grace) if leader else []


# -- reading the agent's text --------------------------------------------------------------------

def task_outcomes(text: str) -> dict:
    """{task id: {"outcome", "note"}} from the `task <id>: fixed|dismissed: <reason>` lines; the
    last line of a task wins. A dismissal without its reason is no outcome: the reply would have
    nothing to say, so the task goes back to the queue rather than out with an empty answer."""
    out: dict[str, dict] = {}
    for m in TASK_LINE.finditer(text or ""):
        tid, outcome, note = m.group(1), m.group(2).lower(), (m.group(3) or "").strip()
        if not note.strip(". "):
            note = ""                    # "dismissed: ." gives no reason
        if outcome == "dismissed" and not note:
            log(f"task {tid}: a dismissal without a reason is ignored")
            out.pop(tid, None)
            continue
        out[tid] = {"outcome": outcome, "note": note}
    return out


def review_verdict(text: str) -> str | None:
    """green iff the last VERDICT line says spec ✅ and quality approved; red otherwise; None
    when the review wrote no VERDICT line."""
    found = list(VERDICT_LINE.finditer(text or ""))
    if not found:
        return None
    spec, quality = found[-1].group(1), found[-1].group(2).lower()
    return "green" if spec == "✅" and quality == "approved" else "red"


# -- git (never under the state lock, M15) -------------------------------------------------------

def _git(argv: list[str], cwd, timeout: float = 60.0, stop=None) -> tuple[int, str]:
    """(exit code, stdout); (124, "") on its own timeout. With `stop`, the command is watched and
    killed as soon as stop() says so - then Cut is raised (NR-22: a held TERM has waited long
    enough); a stop() already true at the start runs nothing."""
    env = {k: v for k, v in os.environ.items() if k not in REPO_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if stop is None:
        try:
            p = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, env=env,
                               timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, str(exc)
        return p.returncode, p.stdout
    if stop():
        raise Cut(" ".join(argv[:3]))
    with tempfile.TemporaryFile() as out:     # a file, not a pipe: nothing can hold it open
        try:
            proc = subprocess.Popen(argv, cwd=str(cwd), stdout=out, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, env=env)
        except OSError as exc:
            return 127, str(exc)
        deadline = time.monotonic() + timeout
        while True:
            try:
                rc = proc.wait(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                cut = stop()
                if cut or time.monotonic() > deadline:
                    proc.kill()
                    proc.wait()
                    if cut:
                        raise Cut(" ".join(argv[:3]))
                    return 124, ""
        out.seek(0)
        return rc, out.read().decode("utf-8", errors="replace")


def head_of(worktree) -> str | None:
    rc, out = _git(["git", "rev-parse", "--verify", "HEAD"], worktree)
    return out.strip() or None if rc == 0 else None


def branch_of(worktree, stop=None) -> str | None:
    rc, out = _git(["git", "symbolic-ref", "--short", "-q", "HEAD"], worktree, stop=stop)
    return out.strip() or None if rc == 0 else None


def measure(worktree, branch: str, fork_remote: str, stop=None) -> dict:
    """What the agent left: head, tree, dirty, the branch it is on, and the fork's head of the
    branch. `error` says why the worktree itself could not be read (then head, tree and dirty are
    None). With `stop`, every git call is watched: once stop() says so the measure ends there,
    `cut` is True and the fields measured so far are kept (NR-22)."""
    got = {"head": None, "tree": None, "dirty": None, "fork_head": None, "fork_read": False,
           "error": None, "missing": False, "branch": None, "cut": False}
    if not Path(worktree).is_dir():
        got.update(error=f"the worktree {worktree} is gone", missing=True)
        return got
    try:
        rc1, head = _git(["git", "rev-parse", "--verify", "HEAD"], worktree, stop=stop)
        rc2, tree = _git(["git", "rev-parse", "--verify", "HEAD^{tree}"], worktree, stop=stop)
        if rc1 or rc2 or not head.strip():
            got["error"] = f"git could not read the worktree {worktree}"
        else:
            got.update(head=head.strip(), tree=tree.strip())
        rc3, porcelain = _git(list(rules.DIRTY_ARGV), worktree, stop=stop)
        if rc3:
            got["error"] = f"git could not read the worktree {worktree}"
        elif not got["error"]:
            changes = rules.parse_porcelain(porcelain)
            got["dirty"] = bool(changes["tracked"] or changes["untracked"])
        if got["error"]:
            got.update(head=None, tree=None, dirty=None)
        else:
            got["branch"] = branch_of(worktree, stop=stop)
        timeout = _env_seconds("FETCH_TIMEOUT_S", 120.0)
        ref = f"refs/heads/{branch}"
        rc4, listed = _git(["git", "ls-remote", "--heads", fork_remote, ref], worktree, timeout,
                           stop)
        if rc4 == 0:
            got["fork_read"] = True
            for line in listed.splitlines():
                sha, _, name = line.partition("\t")
                if name.strip() == ref:
                    got["fork_head"] = sha.strip() or None
    except Cut:
        got["cut"] = True
    return got


# -- the heartbeat -------------------------------------------------------------------------------

class Heartbeat(threading.Thread):
    """lease.heartbeat every `period` seconds; LeaseLost calls on_lost once and ends the thread.
    Any other failure (a state that cannot be written: a StateError is a SystemExit) is logged and
    the next beat tries again - the reaper is the judge of a silence that lasts."""

    def __init__(self, lease_id: str, period: float, on_lost):
        super().__init__(name="heartbeat", daemon=True)
        self.lease_id, self.period, self.on_lost = lease_id, period, on_lost
        self.halt = threading.Event()

    def run(self) -> None:
        while not self.halt.wait(self.period):
            try:
                lease.heartbeat(self.lease_id)
            except lease.LeaseLost as exc:
                if not self.halt.is_set():
                    self.on_lost(str(exc))
                return
            except BaseException as exc:  # noqa: BLE001  see the docstring
                log(f"heartbeat failed ({exc}): the next one tries again")

    def stop(self) -> None:
        self.halt.set()
        if self.is_alive() and self is not threading.current_thread():
            self.join(timeout=self.period + 10)


# -- one run -------------------------------------------------------------------------------------

def result_doc(lease_id: str, subject, node, visit, model, log_rel: str, **fields) -> dict:
    """A results/<lease> document of §1.3 (v2.1), exit 6 and nulls unless told otherwise."""
    doc = {"schema": 1, "lease": lease_id, "kind": "agent", "subject": subject, "node": node,
           "visit": visit, "started_at": iso(), "ended_at": iso(), "exit": 6, "status": None,
           "status_line": None, "error": None, "error_kind": None, "session": None, "turns": 0,
           "model": model, "head_before": None, "head": None, "tree": None, "progress": None,
           "dirty": None, "fork_head": None, "fork_read": False, "sha_claimed": None,
           "sha_mismatch": False, "tasks": {}, "verdict": None, "report": None, "log": log_rel,
           "consumed_at": None, "refused": None}
    doc.update(fields)
    return doc


def record(lease_id: str, doc: dict, outcome: str) -> None:
    """One transaction: the result (unless one is already recorded: write-once) and the release.
    Only state reads and writes happen inside it (M15)."""
    name = f"results/{lease_id}"
    with state.transaction("agent:result", lease=lease_id) as tx:
        if tx.read(name, raw=True) is None:
            tx.write(name, doc, "agent:result", subject=doc["subject"], node=doc["node"],
                     status=doc["status"], exit=doc["exit"], error_kind=doc["error_kind"])
        else:
            log(f"{name} is already recorded: it stands")
        lease.release(lease_id, outcome)          # joins this transaction


def record_usage(lease_id: str | None, message: str) -> None:
    """AG-10: a usage error whose lease is ours to bind is a result with exit 2 ("usage: …"; the
    runner escalates at once, §6.4) under the lease's own holder, and the lease is released. No
    lease id, or a lease that is not ours: nothing is written (exit 2 and stderr only)."""
    if not lease_id:
        return
    try:
        slot = lease.bind(lease_id)
    except lease.LeaseLost:
        return
    holder = slot.get("holder") or {}
    doc = result_doc(lease_id, holder.get("subject"), holder.get("node"), holder.get("visit"),
                     None, f"logs/agents/{lease_id}.log", exit=2,
                     error=f"usage: {message}"[:500])
    record(lease_id, doc, "usage")
    log(f"usage error recorded as exit 2 for {lease_id}: {message}")


class Run:
    def __init__(self, a: argparse.Namespace, dispatcher=None, runner=None,
                 leader: bool | None = None):
        self.a, self.dispatcher, self.runner, self.leader = a, dispatcher, runner, leader
        self.root = state.root()
        self.grace = _env_seconds("AGENT_KILL_GRACE_S", 20.0)
        self.log_rel = f"logs/agents/{a.lease}.log"
        self.bound = False
        self.started = None
        self.head_before = None
        self.beat: Heartbeat | None = None
        self.lost = threading.Event()
        self.lost_why = ""
        self.term_held = False
        self.term_at: float | None = None
        self.held_budget = max(1.0, _env_seconds("REAP_GRACE_S", 30.0) - HELD_MARGIN_S)

    # the result -----------------------------------------------------------------------------
    def result(self, **fields) -> dict:
        a = self.a
        doc = result_doc(a.lease, a.item, a.node, a.visit, a.model, self.log_rel,
                         started_at=self.started or iso(), head_before=self.head_before)
        doc.update(fields)              # may name another subject/node/visit (a holder mismatch)
        return doc

    def finish(self, doc: dict) -> int:
        """The result and the release, in one transaction; then nothing of this run outlives it:
        what is still running in the group (a git whose ls-remote was cut short leaves its ssh
        behind) is stopped. A TERM held since the agent finished is honoured that way too."""
        self.stop_heartbeat()
        outcome = doc.get("status") or doc.get("error_kind") or f"exit-{doc['exit']}"
        record(self.a.lease, doc, outcome)
        log(f"result {outcome}, exit {doc['exit']}")
        if self.term_held:
            log("the TERM held since the agent finished is honoured now")
        left = _stop_group_if_leader(min(self.grace, 2.0), self.leader)
        if left:
            log(f"stopped what the run left running: pids {left}")
        return int(doc["exit"])

    def hold_term(self) -> None:
        """AG-1: the agent has finished; from now until its result is committed a TERM is held
        (a flag and its time), never raised: the work is done and is not thrown away."""
        def held(signum, frame):
            if not self.term_held:
                self.term_held, self.term_at = True, time.monotonic()
        _install(signal.SIGTERM, held)

    def held_left(self) -> float | None:
        """Seconds a held TERM can still wait before the run must answer it; None: none held."""
        if self.term_at is None:
            return None
        return self.held_budget - (time.monotonic() - self.term_at)

    def held_overrun(self) -> bool:
        left = self.held_left()
        return left is not None and left <= 0

    # the heartbeat and the fence ---------------------------------------------------------------
    def on_lost(self, why: str) -> None:
        self.lost_why = why
        self.lost.set()
        log(f"the lease is lost ({why}): the agent's group is stopped, the run is fenced")
        _stop_group_if_leader(self.grace, self.leader)

    def stop_heartbeat(self) -> None:
        if self.beat is not None:
            self.beat.stop()

    def fence(self) -> None:
        if self.lost.is_set():
            raise Fenced(self.lost_why)

    def guarded(self):
        """The runner dispatch calls for each turn, fenced before and after: once the lease is
        lost no turn starts (no nudge is paid for), and a turn already running stops within a
        poll (AG-11: dispatch's abort), its output never judged."""
        def run(argv, cwd, timeout):
            self.fence()
            if self.runner is not None:
                out = self.runner(argv, cwd, timeout)
            else:
                out = dispatch._run(argv, cwd, timeout, leader=self.leader, abort=self.lost.is_set)
            self.fence()
            return out
        return run

    # the steps -------------------------------------------------------------------------------
    def main(self) -> int:
        a = self.a
        try:
            slot = lease.bind(a.lease)
        except lease.LeaseLost as exc:
            log(f"cannot bind {a.lease}: {exc}: nothing runs")
            return 6
        self.bound, self.started = True, iso()
        mode = lease.pause_mode()
        if mode == "freeze":
            log("the loop is frozen: nothing runs until the resume")
            while mode == "freeze":                  # AG-5: polled, never a self-STOP
                time.sleep(PAUSE_POLL_S)
                mode = lease.pause_mode()
        if mode == "stop":
            return self.finish(self.result(error="the loop is paused (stop): nothing ran",
                                           error_kind="terminated"))
        self.beat = Heartbeat(a.lease, _env_seconds("LEASE_HEARTBEAT_S", 30.0), self.on_lost)
        self.beat.start()
        try:
            return self.steps(slot)
        except Fenced:
            _stop_group_if_leader(self.grace, self.leader)
            return self.finish(self.result(error=f"the lease is lost: {self.lost_why}",
                                           error_kind="lease-lost"))
        except Exception as exc:  # noqa: BLE001  a bug must still free the slot with a result
            log("crashed:\n" + traceback.format_exc())
            _stop_group_if_leader(self.grace, self.leader)
            return self.finish(self.result(error=f"agent_run crashed: {exc!r}"[:500],
                                           error_kind="crash"))

    def steps(self, slot: dict) -> int:
        a = self.a
        holder = slot.get("holder") or {}
        if holder.get("subject") != a.item or holder.get("node") != a.node or \
                holder.get("visit") not in (None, a.visit):
            return self.finish(self.result(
                subject=holder.get("subject") or a.item, node=holder.get("node") or a.node,
                visit=holder.get("visit") or a.visit, exit=2,
                error=f"the lease is held for {holder.get('subject')}/{holder.get('node')} "
                      f"visit {holder.get('visit')}, not {a.item}/{a.node} visit {a.visit}"))
        if state.read(f"results/{a.lease}") is not None:
            log(f"results/{a.lease} is already recorded: nothing runs")
            self.stop_heartbeat()
            return 6
        worktree = Path(a.worktree)
        brief, prompt = self.path(a.brief), self.path(a.prompt)
        for what, path, ok in (("the worktree", worktree, worktree.is_dir()),
                               ("the brief", brief, brief.is_file()),
                               ("the prompt", prompt, prompt.is_file())):
            if not ok:
                return self.finish(self.result(error=f"{what} {path} is not found",
                                               error_kind="not-found"))
        on = branch_of(worktree)
        if on != a.branch:
            return self.finish(self.result(
                error=f"the worktree is on {on or 'a detached HEAD'}, not {a.branch}: nothing ran"))
        self.head_before = head_of(worktree)
        if self.head_before is None:
            return self.finish(self.result(error=f"git could not read HEAD in {worktree}"))
        if a.target_dir:
            os.environ["CARGO_TARGET_DIR"] = a.target_dir
        self.adopt_orphan()
        t = (self.dispatcher or dispatch.dispatch)(
            slot.get("n"), a.item, worktree, brief, prompt, a.model, timeout=a.timeout,
            runner=self.guarded(), log=self.root / self.log_rel, nudges=a.nudges, title=a.lease)
        self.hold_term()                                 # AG-1: the agent has finished
        left = self.held_left()                          # leftovers, before the measure
        grace = self.grace if left is None else max(0.5, min(self.grace, left))
        _stop_group_if_leader(grace, self.leader)
        self.fence()
        m = measure(worktree, a.branch, a.fork_remote, stop=self.held_overrun)
        self.fence()                                     # ls-remote may have taken a while
        return self.finish(self.from_turn(t, m, self.file_report()))

    def from_turn(self, t, m: dict, report: str | None) -> dict:
        a = self.a
        code, status, error, kind = t.code, t.verdict, t.error, t.error_kind
        if m.get("cut"):                                 # NR-22: the held TERM could not wait
            code, status, kind = 6, None, "terminated"
            error = (f"terminated (SIGTERM) while the run was measured: the agent said "
                     f"{t.verdict}; what was measured within REAP_GRACE_S is kept")
        elif m["error"] and code != 6:
            code, status, kind = 6, None, ("not-found" if m["missing"] else None)
            error = f"the agent said {t.verdict}, but {m['error']}"
        elif m["branch"] != a.branch and code != 6:     # AG-2: M11 broken by the agent
            code, status, kind = 6, None, None
            error = (f"the agent said {t.verdict}, but it left the worktree on "
                     f"{m['branch'] or 'a detached HEAD'}, not {a.branch}")
        head = m["head"]
        known = head is not None and self.head_before is not None
        return self.result(
            exit=code, status=status if code != 6 else None, status_line=t.status_line,
            error=error, error_kind=kind, session=t.session, turns=t.turns,
            head=head, tree=m["tree"], dirty=m["dirty"], fork_head=m["fork_head"],
            fork_read=m["fork_read"], progress=(head != self.head_before) if known else None,
            sha_claimed=t.sha_claimed,
            sha_mismatch=bool(t.sha_claimed and head and not head.startswith(t.sha_claimed)),
            tasks=task_outcomes(t.text) if a.node == "fix" and code != 6 else {},
            verdict=review_verdict(t.text) if a.node == "review" and code != 6 else None,
            report=report)

    def terminated(self) -> int:
        """SIGTERM's unwinding path: stop the group, write `terminated`, release (exit 6)."""
        if not self.bound:
            log("terminated before the lease was bound: nothing to record")
            return 6
        self.stop_heartbeat()
        _stop_group_if_leader(self.grace, self.leader)
        return self.finish(self.result(error="terminated (SIGTERM): the run was stopped",
                                       error_kind="terminated"))

    # helpers ---------------------------------------------------------------------------------
    def path(self, value: str) -> Path:
        p = Path(value)
        return p if p.is_absolute() else self.root / p

    def report_dir(self) -> Path:
        return self.root / "reports" / "work" / self.a.item

    def report_round(self) -> int:
        """W:round.n (0 without a round): the r<n> of the report's name."""
        rec = state.read(f"work/{self.a.item}") or {}
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else {}
        n = rnd.get("n")
        return n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0

    def adopt_orphan(self) -> None:
        """A report already at the brief's path before the run is a crashed run's: renamed to
        its orphan name, so it is never attributed to this run (nothing is deleted). Every name
        is rules.report_path's (v2.2: one copy of the rule)."""
        base, n = self.report_dir(), self.report_round()
        base.mkdir(parents=True, exist_ok=True)
        found = rules.report_path(base, n, self.a.node)
        if found.is_file():
            target = rules.report_path(base, n, self.a.node, exists=Path.exists,
                                       orphan_at=time.time())
            os.rename(found, target)
            log(f"{found.name} was there before the run: kept as {target.name}")

    def file_report(self) -> str | None:
        """Right after the run: the report the agent wrote, filed under its visit (the next free
        -v<V>, -v<V>-2 ... name: nothing is overwritten). Its path, relative to ORCH_DIR."""
        base, n = self.report_dir(), self.report_round()
        written = rules.report_path(base, n, self.a.node)
        if not written.is_file():
            return None
        target = rules.report_path(base, n, self.a.node, self.a.visit, exists=Path.exists)
        os.rename(written, target)
        return str(target.relative_to(self.root))


# -- the command line ----------------------------------------------------------------------------

def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = Parser(prog="agent_run.py",
                                 description="The detached wrapper of one agent run (the runner "
                                             "spawns it with setsid; docs/loop-v2.md §7.2).")
    ap.add_argument("--lease", required=True)
    ap.add_argument("--item", required=True)
    ap.add_argument("--node", required=True, choices=AGENT_NODES)
    ap.add_argument("--visit", required=True, type=int)
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--brief", required=True)
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--model", default=None)
    ap.add_argument("--timeout", type=int, default=None, help="seconds per turn")
    ap.add_argument("--nudges", type=int, default=None)
    ap.add_argument("--target-dir", default=None)
    ap.add_argument("--fork-remote", default=os.environ.get("FORK_REMOTE") or "fork")
    a = ap.parse_args(argv)
    if not LEASE_ID.match(a.lease):
        ap.error(f"--lease {a.lease!r} cannot name a result file")
    if not rules.valid_key(a.item):
        ap.error(f"--item {a.item!r} is not an item key")
    if a.visit < 1:
        ap.error("--visit is at least 1")
    for flag, value in (("--branch", a.branch), ("--fork-remote", a.fork_remote)):
        if not rules.GIT_NAME_RE.match(value) or ".." in value:
            ap.error(f"{flag} {value!r} is not a safe git name")
    if "/" in a.fork_remote:
        ap.error(f"--fork-remote {a.fork_remote!r} is a remote name, not a path")
    if a.timeout is not None and a.timeout < 1:
        ap.error("--timeout is at least 1 second")
    if a.nudges is not None and a.nudges < 0:
        ap.error("--nudges is at least 0")
    a.model = a.model or None
    return a


def main(argv: list[str], *, dispatcher=None, runner=None, leader: bool | None = None) -> int:
    """`dispatcher` replaces dispatch.dispatch, `runner` the agent process, `leader` the "do we
    lead our session" test (tests)."""
    lease_id = lease_of(argv)          # before the strict parse: an argv that fails it still names it
    try:
        a = parse_args(argv)
    except Usage as exc:
        record_usage(lease_id, exc.message)
        raise
    run = Run(a, dispatcher, runner, leader)
    previous = _install(signal.SIGTERM, _on_sigterm)
    try:
        try:
            return run.main()
        except Terminated:
            _install(signal.SIGTERM, signal.SIG_IGN)   # a second TERM must not cut the cleanup
            return run.terminated()
    finally:
        run.stop_heartbeat()
        if previous is not None:
            _install(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
