#!/usr/bin/env python3
"""dispatch.py - the turns of one agent run: the first one, then the warm nudges that cost less than a re-run.

WHY: `opencode run` ends when the model writes text without calling a tool, so a turn can finish
with "let me instrument that" and no commit, no status, no push. The other orchestrator lost slots
that way and its fix is this one: read the run for a verdict, and if there is none, nudge the SAME
(warm) session instead of paying for a cold one, a bounded number of times (DISPATCH_NUDGES, F24).

AND A TRAP THAT COSTS MORE: `opencode run` can **exit 0 when the provider answered with an
error**: the quota error of 2026-12-01 came back as a JSON event with `"type":"error"` and exit
code 0. So the verdict is read from the stream, never from the exit code, and an error event ends
the run at once: a second call against an empty account is a second bill for nothing (F23). A
turn that left no session id has nothing warm to nudge, and a cold session would start from
"finish the work" with no brief (F23): that is the end too. An error event is a `provider` error
when it reads like the provider's side (quota, credit, billing, payment, an inactive account;
rate limits, auth, forbidden; 5xx and overloaded; a model it does not know; a request that timed
out or a connection that broke; a status code only as an HTTP status, never a bare number): those
cool the provider down and, repeated, switch the node to manual (D2). A bad request (400, invalid
request, a malformed tool call) is the item's own, unless it names quota, billing, credit or an
unknown model (NR-10), and so are opencode's own failures (unknown, aborted, a tool's): those are
`agent-error`. Both end the run at once.

A TURN IS MEASURED IN RUNNING TIME: `pause --freeze` stops the agent's whole process group, this
process included. Time the agent spends stopped is not spent from its turn, so a resume goes on
with the time that was left instead of killing the agent on the spot.

WHAT
  build_argv(model, title=None, session=None)  the argv built from parts, never filtered (F32,
                    F77): --title on the first turn, --session on a nudge; one_turn appends the
                    message
  parse_stream(out) (text, session, error, error_kind); a "type":"error" event is "provider"
                    or "agent-error" (error_kind(text))
  status_of(text)   the verdict of the LAST anchored `status: X` line (F31)
  claimed_sha(text) the sha the agent claims: its last anchored `commit <sha>` line (digits
                    alone count there: QA-I-08), else the last sha-looking token of the free text
                    that is not part of an id (F30: `cr-340-4756532939` is a CodeRabbit comment,
                    not a commit). A cross-check only: agent_run.py measures the head
  dispatch(...)     -> Turn (ok, code, verdict, text, error, session, error_kind, turns,
                    sha_claimed, status_line); Turn.sha is v1's name for sha_claimed
  _run(...)         the default runner: the turn's timeout counts running time only. On a
                    timeout, a dispatcher that leads its session (under agent_run.py, which the
                    runner starts with setsid) stops every OTHER process of its group: TERM, then
                    KILL after AGENT_KILL_GRACE_S; otherwise only the direct child, as v1 did
  stop_group(grace) that group stop, for agent_run.py too

ENVIRONMENT
  AGENT_BIN (opencode)   DISPATCH_NUDGES (2)   AGENT_TURN_TIMEOUT_S (3600)   AGENT_KILL_GRACE_S (20)
  MODEL_IMPLEMENT (the default of --model)

USAGE
  python3 bin/dispatch.py --slot 1 --issue 299 --worktree ../solidcraft-woodwork/.worktrees/fix-299 \
      --brief briefs/299.md --prompt prompts/implement.md [--model m] [--nudges 2] \
      [--timeout 3600] [--dry-run]
  --turn-cap N is the deprecated spelling of --nudges N-1.

EXIT CODES
  0 the agent left a verdict (DONE / DONE_WITH_CONCERNS)   1 a real failure (BLOCKED, NEEDS_CONTEXT)
  2 usage   6 the run could not be judged (a provider or agent error, a timeout, a crash, no
  agent binary, no verdict after the nudges, or none and no session to nudge)
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import lease  # noqa: E402  parse_stat: the one reader of /proc/<pid>/stat
import rules  # noqa: E402  DONE_OK: the one definition of a good verdict

ORCH = Path(os.environ.get("ORCH_DIR") or Path(__file__).resolve().parent.parent)

# docs/loop-v2.md §7.2, verbatim. A status is a line of its own, and the agent's last one wins.
STATUS_LINE = re.compile(r"(?im)^\s*status:\s*(DONE_WITH_CONCERNS|DONE|NEEDS_CONTEXT|BLOCKED)\s*$")
# The final message's `commit <sha>` line names a commit explicitly, so any hex counts there, digits
# alone included (QA-I-08: (10/16)^7 = 3.7% of abbreviated shas have no letter a-f).
COMMIT_LINE = re.compile(r"(?im)^\s*commit\s+([0-9a-f]{7,40})\s*$")
# In free text a sha must hold a letter a-f and not be glued to a word or a dash (F30).
CLAIMED_SHA = re.compile(r"(?<![\w-])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w-])")
GOOD = rules.DONE_OK
# A provider failure, read from the error's text (v2.1, AG-3; NR-10). Any other error event is
# opencode's own or the item's. Words that also live in ordinary prose match whole words only
# ("author"); a status code counts only as an HTTP status (HTTP_STATUS), never a bare number
# ("cut at 500 lines", "after 429 steps").
MODEL_UNKNOWN = (r"model[\s_-]?not[\s_-]?found|\bmodel\b[^.]{0,80}\bnot found\b|unknown model"
                 r"|no such model")
PROVIDER_ERROR = re.compile("|".join((
    r"quota|credit|billing|\bpayment\b",                               # money
    r"\baccount\b[^.]{0,40}\b(?:not active|inactive|disabled|suspended|deactivated)\b",
    r"rate[\s_-]?limit|too many requests|usage[\s_-]?limit|token[\s_-]?plan",
    r"\bforbidden\b|\bauth(?:entication|orization)?\b|\bunauthori[sz]ed\b",
    r"overload|service unavailable|internal server error|bad gateway|gateway time-?out",
    MODEL_UNKNOWN,
    r"request timed? ?out|request timeout|\bECONN(?:RESET|REFUSED|ABORTED)\b|\bETIMEDOUT\b",
    r"\bENOTFOUND\b|\bEAI_AGAIN\b|socket hang up|connection (?:reset|refused|closed)",
    r"fetch failed|network error")), re.IGNORECASE)
# 429/402/401/403/5xx as an HTTP status: its reason phrase (Title Case) or JSON after it, or
# HTTP / status / Error right before it. Case-sensitive on purpose: "429 steps" is no status.
_CODE = r"(?:4(?:29|02|01|03)|5\d\d)"
HTTP_STATUS = re.compile(rf"\b{_CODE}\b(?=\s*(?:\{{|[A-Z][a-z]))"
                         rf"|\b(?:HTTP(?:/[\d.]+)?|[Ss]tatus(?: [Cc]ode)?|Error)[\s:=]*{_CODE}\b")
# A request the provider rejected as bad is the item's problem (NR-10)...
BAD_REQUEST = re.compile(r"\b400\b|bad request|invalid[\s_-]?request|malformed", re.IGNORECASE)
# ...unless it names the money or the model, which are the same for every item on that model.
STILL_PROVIDER = re.compile(r"quota|billing|credit|" + MODEL_UNKNOWN, re.IGNORECASE)
ABORT = object()          # _wait_running: the caller's abort() said stop
STOPPED = ("T", "t")      # stopped by a signal, or by a tracer
STALL = 5                 # a gap of more than STALL polls: this process itself was not running
STATUSES = "status: DONE, status: DONE_WITH_CONCERNS, status: NEEDS_CONTEXT or status: BLOCKED"
DEAD = ("Z", "X")         # zombie, dead: /proc still lists them, they cannot act
SAFE_ISSUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")   # it names the log file and the title


@dataclass
class Turn:
    ok: bool
    code: int
    verdict: str | None
    text: str
    error: str | None
    session: str | None
    error_kind: str | None = None     # provider|agent-error|timeout|crash|not-found|no-verdict
    turns: int = 0                    # calls made: the first turn plus the nudges
    sha_claimed: str | None = None    # what the text says was committed: a cross-check only
    status_line: str | None = None    # the line the verdict was read from

    @property
    def sha(self) -> str | None:
        """v1's name, kept as an alias of sha_claimed (§7.2)."""
        return self.sha_claimed


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    """An integer knob. Unset, empty or unreadable is its default, as the v1 policy did."""
    try:
        value = int(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return value if value >= minimum else default


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip())
    except ValueError:
        return default
    return value if value >= 0 else default


# -- the argv and the messages -------------------------------------------------------------------

def build_argv(model: str | None, title: str | None = None, session: str | None = None) -> list[str]:
    """The argv of one turn, from parts (F32, F77); `one_turn` appends the message.

    The first turn names a new session (`--title`); a nudge continues one (`--session`). Both at
    once is a caller's bug: opencode ignores the title of a resumed session.
    """
    if title and session:
        raise ValueError("build_argv: --title is for the first turn, --session for a nudge")
    argv = [os.environ.get("AGENT_BIN") or "opencode", "run", "--standalone", "--auto",
            "--format", "json", "--archived"]
    if session:
        argv += ["--session", session]
    elif title:
        argv += ["--title", title]
    if model:
        argv += ["-m", model]
    return argv


def first_message(brief: Path, prompt: Path) -> str:
    # implement.md and review.md do not spell the status line: this message does, for every node.
    return (f"Your role and your rules are in {prompt}: read it first. Then read {brief} and do "
            f"exactly what it says. Nobody can answer a question during this run: when a decision "
            f"is not yours to take, say which one and end with status: NEEDS_CONTEXT. End with the "
            f"final message {prompt} asks for; its last line is the status line, alone and "
            f"unformatted: {STATUSES}.")


def nudge_message(prompt: Path) -> str:
    return (f"Your turn ended without a status line. Do not explain and do not start over: finish "
            f"the work in this session, then write the final message {prompt} asks for. Its last "
            f"line is the status line, alone and unformatted ({STATUSES}); a reason goes on the "
            f"lines before it.")


# -- reading a turn ------------------------------------------------------------------------------

def _events(out: str):
    """Every JSON object line of the stream; anything else (a warning, a crash dump) is skipped."""
    for line in (out or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            yield ev


def _error_text(err) -> str:
    if isinstance(err, dict):
        data = err.get("data") if isinstance(err.get("data"), dict) else {}
        message = err.get("message") or data.get("message")
        if isinstance(message, str) and message.strip():
            kind = err.get("type") or err.get("name")
            text = f"{kind}: {message}" if isinstance(kind, str) and kind else message
            return text.strip()[:500]
        return json.dumps(err, ensure_ascii=False)[:500]
    if isinstance(err, str) and err.strip():
        return err.strip()[:500]
    return "an error event without a message"


def error_kind(text: str) -> str:
    """"provider" when an error's text names a provider failure, else "agent-error". A bad
    request is "agent-error" unless it names quota, billing, credit or an unknown model."""
    text = text or ""
    if BAD_REQUEST.search(text) and not STILL_PROVIDER.search(text):
        return "agent-error"
    return "provider" if PROVIDER_ERROR.search(text) or HTTP_STATUS.search(text) else "agent-error"


def parse_stream(out: str) -> tuple[str, str | None, str | None, str | None]:
    """(the text the agent wrote, the session id, the first error, its kind).

    Each text part keeps its own lines (joined with a newline, so a status line that opens a
    part is still a line). The session id is the last non-empty one: opencode writes
    `"sessionID": ""` for an error that came before any session. A `"type":"error"` event means
    the turn cannot be judged; its kind is "provider" when any error event reads like a provider
    failure, else "agent-error". `error` is the first error's text.
    """
    texts, session, error, kind = [], None, None, None
    for ev in _events(out):
        part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        sid = ev.get("sessionID")
        if isinstance(sid, str) and sid:
            session = sid
        if ev.get("type") == "error":
            text = _error_text(ev.get("error"))
            error = error if error is not None else text
            if kind != "provider":
                kind = error_kind(text)
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif ev.get("type") in ("text", "message") and isinstance(ev.get("text"), str):
            texts.append(ev["text"])
    return "\n".join(texts).strip(), session, error, kind


def _last_status(text: str) -> tuple[str | None, str | None]:
    found = list(STATUS_LINE.finditer(text or ""))
    if not found:
        return None, None
    return found[-1].group(1).upper(), found[-1].group(0).strip()


def status_of(text: str) -> str | None:
    """The verdict of the LAST anchored status line (F31), or None."""
    return _last_status(text)[0]


def claimed_sha(text: str) -> str | None:
    """The sha the agent claims, or None. A cross-check, never the truth (the head is measured).

    First the last anchored `commit <sha>` line of the text (what prompts/fix.md asks for; digits
    alone count, QA-I-08); without one, the last sha-looking token of the free text (F30)."""
    lines = COMMIT_LINE.findall(text or "")
    if lines:
        return lines[-1].lower()
    found = CLAIMED_SHA.findall(text or "")
    return found[-1] if found else None


def _tail(out: str, n: int = 300) -> str:
    return (out or "").strip()[-n:]


# -- running a turn ------------------------------------------------------------------------------

def one_turn(argv: list[str], message: str, cwd: Path, timeout: float,
             runner=None) -> tuple[int, str]:
    run = runner or _run
    return run(argv + [message], cwd, timeout)


def _read(fh) -> str:
    fh.seek(0)
    return fh.read().decode("utf-8", errors="replace")


def _wait_running(proc, timeout: float, poll: float, abort=None):
    """proc's exit code; None once it has RUN for `timeout` seconds; ABORT as soon as `abort()`
    says so (agent_run: the lease is lost - AG-11, the turn ends within a poll).

    Every look (about one per `poll` seconds) adds the time since the last look, except while the
    child is stopped (state T or t), and except after a gap far longer than the poll: then this
    process was not running either (a freeze stops the wrapper's whole group), and the freeze is
    not the agent's time. A resume therefore goes on with the time that was left.
    """
    used, last = 0.0, time.monotonic()
    while True:
        try:
            return proc.wait(timeout=max(min(poll, timeout - used), 0.01))
        except subprocess.TimeoutExpired:
            pass
        if abort is not None and abort():
            return ABORT
        now = time.monotonic()
        gap, last = now - last, now
        st = proc_stat(proc.pid)
        if not (st and st["state"] in STOPPED) and gap <= STALL * poll:
            used += gap
        if used >= timeout:
            return None


def _run(argv, cwd, timeout, *, leader: bool | None = None, grace: float | None = None,
         poll: float = 1.0, abort=None):
    """One process: (exit code, stdout + stderr). 127 not found, 126 cannot run, 124 timed out
    (or stopped because `abort()` said so: its output says "aborted").

    The output goes to anonymous temp files, not pipes: a grandchild holding a pipe open cannot
    hang the turn, and a turn that timed out keeps what it wrote. stdin is /dev/null because
    `opencode run` reads a stdin that is not a TTY. The timeout counts running time only
    (_wait_running). `leader` (default: do we lead our session?) picks how far a timeout reaches;
    `grace` defaults to AGENT_KILL_GRACE_S.
    """
    grace = _env_seconds("AGENT_KILL_GRACE_S", 20.0) if grace is None else grace
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=err)
        except (FileNotFoundError, NotADirectoryError):
            missing = cwd if not Path(cwd).is_dir() else argv[0]
            return 127, f"{missing}: not found\n"
        except OSError as exc:
            return 126, f"{argv[0]}: {exc.strerror or exc}\n"
        try:
            rc = _wait_running(proc, timeout, poll, abort)
        except BaseException:
            _stop(proc, leader, grace)   # Ctrl-C, or agent_run's Terminated: leave nothing running
            raise
        if rc is None or rc is ABORT:
            _stop(proc, leader, grace)
        stdout, stderr = _read(out), _read(err)
    if stdout and not stdout.endswith("\n"):
        stdout += "\n"                   # a cut last line must not swallow stderr's first one
    if rc is ABORT:
        return 124, f"{stdout}{stderr}{argv[0]}: stopped: aborted by the caller\n"
    if rc is None:
        return 124, f"{stdout}{stderr}{argv[0]}: timed out after {timeout}s\n"
    return rc, stdout + stderr


def _stop(proc, leader: bool | None, grace: float) -> None:
    if leader is None:
        leader = os.getsid(0) == os.getpid()
    if leader:
        stop_group(grace, child=proc)
    else:
        stop_child(proc, grace)


def stop_child(proc, grace: float) -> None:
    """v1's reach: the direct child only, TERM, then KILL after `grace` seconds."""
    proc.terminate()                     # Popen never signals a child it already reaped
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=max(grace, 1.0))


# -- the process group (only when this process leads its session) --------------------------------

def proc_stat(pid: int) -> dict | None:
    """/proc/<pid>/stat as lease.parse_stat reads it, or None (gone, or not readable)."""
    try:
        return lease.parse_stat(Path(f"/proc/{pid}/stat").read_text(encoding="utf-8",
                                                                     errors="replace"))
    except OSError:
        return None


def _member(pid: int, start: int, pgid: int) -> bool:
    """Still the same live process (same start time) of group `pgid`; a zombie cannot act."""
    st = proc_stat(pid)
    return bool(st) and st["pgrp"] == pgid and st["starttime"] == start and st["state"] not in DEAD


def group_members(pgid: int, exclude: int) -> list[tuple[int, int]]:
    """(pid, start time) of every live process of group `pgid` but `exclude`, read from /proc."""
    found = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return found
    for name in names:
        if not name.isdigit() or int(name) == exclude:
            continue
        st = proc_stat(int(name))
        if st and st["pgrp"] == pgid and st["state"] not in DEAD:
            found.append((int(name), st["starttime"]))
    return found


def _signal_member(pid: int, start: int, pgid: int, sig: int) -> bool:
    """Signal `pid` only while it is still that process of that group. The pidfd is opened BEFORE
    the check, so a pid reused after the check is never the one signalled (§0); without pidfd
    support the start-time check stands alone (D5)."""
    fd = None
    try:
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return False
        except (AttributeError, OSError):
            fd = None
        if not _member(pid, start, pgid):
            return False
        if fd is not None:
            signal.pidfd_send_signal(fd, sig)
        else:
            os.kill(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    finally:
        if fd is not None:
            os.close(fd)


def stop_group(grace: float, child=None) -> list[int]:
    """TERM every other process of this process's group; KILL what is left after `grace` seconds.

    Call it only from a process that leads its session (agent_run.py, started with setsid): then
    the group is the agent's and nobody else's. `child` (a Popen) is reaped on the way. Returns
    the pids that got the TERM.
    """
    me, pgid = os.getpid(), os.getpgid(0)
    termed = []
    for pid, start in group_members(pgid, me):
        if _signal_member(pid, start, pgid, signal.SIGTERM):
            _signal_member(pid, start, pgid, signal.SIGCONT)   # a stopped process takes its TERM
            termed.append((pid, start))
    deadline = time.monotonic() + grace
    pending = list(termed)
    while pending and time.monotonic() < deadline:
        if child is not None:
            child.poll()
        pending = [(p, s) for p, s in pending if _member(p, s, pgid)]
        if pending:
            time.sleep(0.05)
    for pid, start in group_members(pgid, me):   # the stubborn, and whatever forked since the TERM
        _signal_member(pid, start, pgid, signal.SIGKILL)
    settle = time.monotonic() + 2.0
    while time.monotonic() < settle:
        if child is not None:
            child.poll()
        if not group_members(pgid, me):
            break
        time.sleep(0.02)
    if child is not None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=1.0)
    return [pid for pid, _ in termed]


# -- the dispatch --------------------------------------------------------------------------------

def _nudges(nudges: int | None, turn_cap: int | None) -> int:
    if nudges is not None and turn_cap is not None:
        raise ValueError("dispatch: give nudges or the deprecated turn_cap, not both")
    if turn_cap is not None:
        if turn_cap < 1:
            raise ValueError("dispatch: turn_cap counts the first turn: it is at least 1")
        return turn_cap - 1
    if nudges is None:
        return _env_int("DISPATCH_NUDGES", 2)
    if nudges < 0:
        raise ValueError("dispatch: nudges is at least 0")
    return nudges


def _log_turn(log, turn: int, rc: int, argv: list[str], out: str) -> None:
    if not log:
        return
    try:
        log = Path(log)
        log.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(f"--- turn {turn} rc={rc} {stamp} {shlex.join(argv)} ---\n{out}\n")
    except OSError as exc:               # a log that cannot be written must not lose the verdict
        print(f"dispatch: cannot write {log}: {exc}", file=sys.stderr)


def _judge(turn: int, last: bool, rc: int, out: str, text: str, error: str | None,
           kind: str | None, session: str | None, timeout: float):
    """How this turn ends the dispatch, as (code, status, status_line, error, error_kind), or None
    for "nudge the same session". The order is the cost order: a turn that cannot be judged is
    never paid for twice."""
    if kind in ("provider", "agent-error"):
        return 6, None, None, error, kind                              # F23: no second paid call
    if rc == 127:
        return 6, None, None, _tail(out) or "the agent was not found", "not-found"
    if rc == 124:
        return 6, None, None, f"turn {turn} timed out after {timeout}s", "timeout"
    if rc != 0 and next(_events(out), None) is None:
        return 6, None, None, f"turn {turn} exited {rc} with no event: {_tail(out)}", "crash"
    status, line = _last_status(text)
    if status:
        return (0 if status in GOOD else 1), status, line, None, None
    if not session:                                                     # F23: no cold nudge
        return (6, None, None, f"turn {turn} left no status line and no session id: nothing "
                "warm to nudge", "no-verdict")
    if last:
        return 6, None, None, f"no status line after {turn} turn(s)", "no-verdict"
    return None


def dispatch(slot, issue, worktree, brief, prompt, model=None, turn_cap=None, timeout=None,
             runner=None, log=None, *, nudges=None, title=None) -> Turn:
    """The first turn, then at most `nudges` nudges of the same session; the Turn says how it ended.

    `slot` stays for v1's signature. `nudges` defaults to DISPATCH_NUDGES (`turn_cap` is the
    deprecated count of turns, = nudges + 1), `timeout` (seconds per turn) to
    AGENT_TURN_TIMEOUT_S, `title` to issue-<issue>. `runner(argv, cwd, timeout) -> (rc, output)`
    replaces the process (tests).
    """
    nudges = _nudges(nudges, turn_cap)
    if timeout is None:
        timeout = _env_int("AGENT_TURN_TIMEOUT_S", 3600, minimum=1)
    brief, prompt, worktree = Path(brief), Path(prompt), Path(worktree)
    texts, session = [], None
    for turn in range(1, nudges + 2):
        if turn == 1:
            argv = build_argv(model, title=title or f"issue-{issue}")
            message = first_message(brief, prompt)
        else:
            argv, message = build_argv(model, session=session), nudge_message(prompt)
        rc, out = one_turn(argv, message, worktree, timeout, runner)
        _log_turn(log, turn, rc, argv + [message], out)
        text, sid, error, kind = parse_stream(out)
        session = sid or session
        if text:
            texts.append(text)
        end = _judge(turn, turn > nudges, rc, out, text, error, kind, session, timeout)
        if end is not None:
            code, status, line, error, kind = end
            joined = "\n".join(texts)
            return Turn(code == 0, code, status, joined, error, session, error_kind=kind,
                        turns=turn, sha_claimed=claimed_sha(joined), status_line=line)
    raise AssertionError("unreachable: the last turn always ends the dispatch")


# -- the command line ----------------------------------------------------------------------------

def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="dispatch.py",
                                 description="One agent run: the first turn, then at most "
                                             "--nudges nudges of the same session.")
    ap.add_argument("--slot", required=True, type=int)
    ap.add_argument("--issue", required=True, help="names the session title and the log")
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--brief", required=True)
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--model", default=os.environ.get("MODEL_IMPLEMENT") or None)
    ap.add_argument("--nudges", type=int, default=None,
                    help="nudge turns after the first one (default DISPATCH_NUDGES, 2)")
    ap.add_argument("--turn-cap", type=int, default=None,
                    help="deprecated: the turns in all, = nudges + 1")
    ap.add_argument("--timeout", type=int, default=None,
                    help="seconds per turn (default AGENT_TURN_TIMEOUT_S, 3600)")
    ap.add_argument("--dry-run", action="store_true", help="print the first turn's command only")
    a = ap.parse_args(argv)
    if a.nudges is not None and a.turn_cap is not None:
        ap.error("--nudges and --turn-cap together: use --nudges")
    if a.nudges is not None and a.nudges < 0:
        ap.error("--nudges is at least 0")
    if a.turn_cap is not None:
        if a.turn_cap < 1:
            ap.error("--turn-cap counts the first turn: it is at least 1")
        print("dispatch: --turn-cap is deprecated: use --nudges (a turn cap of N is N-1 nudges)",
              file=sys.stderr)
        a.nudges = a.turn_cap - 1
    if a.nudges is None:
        a.nudges = _env_int("DISPATCH_NUDGES", 2)
    if a.timeout is None:
        a.timeout = _env_int("AGENT_TURN_TIMEOUT_S", 3600, minimum=1)
    elif a.timeout < 1:
        ap.error("--timeout is at least 1 second")
    if not SAFE_ISSUE.match(a.issue):
        ap.error(f"--issue {a.issue!r}: letters, digits, '.', '_' and '-' only")
    for flag, path, is_dir in (("--worktree", a.worktree, True), ("--brief", a.brief, False),
                               ("--prompt", a.prompt, False)):
        if not (Path(path).is_dir() if is_dir else Path(path).is_file()):
            ap.error(f"{flag} {path}: no such {'directory' if is_dir else 'file'}")
    return a


def main(argv: list[str]) -> int:
    a = parse_args(argv)
    worktree, brief, prompt = (Path(p).resolve() for p in (a.worktree, a.brief, a.prompt))
    if a.dry_run:
        print(shlex.join(build_argv(a.model, title=f"issue-{a.issue}")
                         + [first_message(brief, prompt)]))
        return 0
    log = ORCH / "logs" / f"{a.issue}-turn.log"
    t = dispatch(a.slot, a.issue, worktree, brief, prompt, a.model, timeout=a.timeout, log=log,
                 nudges=a.nudges)
    if t.code == 6:
        print(f"dispatch: the run could not be judged ({t.error_kind}): {t.error}", file=sys.stderr)
    print(json.dumps({"ok": t.ok, "code": t.code, "verdict": t.verdict,
                      "status_line": t.status_line, "sha": t.sha, "sha_claimed": t.sha_claimed,
                      "session": t.session, "error": t.error, "error_kind": t.error_kind,
                      "turns": t.turns}, ensure_ascii=False))
    return t.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
