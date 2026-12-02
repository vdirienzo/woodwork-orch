#!/usr/bin/env python3
"""rules.py - the pure rules that several owners of the loop share, written once.

WHY: the contracts' first lesson is that a rule living in two scripts stops being a rule and becomes
a rumour. The engine decides from these rules and the observers, the agents and the publisher act
on them; if each kept its own copy, "which tasks start a round" or "is the e2e required" would have
two answers the day one copy is edited. So each rule is a pure function here: no disk, no network,
no clock unless it is passed in (docs/loop-v2.md §3.2).

WHAT
  keys        key_for_pr / key_for_issue / key_for_branch, valid_key: the names of work items
  tasks       belongs, task_order (F70), tasks_ready_for (Q2: only CodeRabbit findings start rounds)
  e2e         geometry_globs, e2e_required (F43 + Q1: before-publish gates every push the
              maintainer sees)
  briefs      fix_body_sha, brief_inputs (F41/F42: what a brief summarised, compared by equality)
  results     result_refusal (B2: the one acceptance rule for an agent's or a human's result)
  ids         manual_task_id (with a retry suffix), question_id (with an escalation count), ask_id
  providers   provider_cooling, provider_withdrawable (M7: one definition each)
  git         fetch_argv (F38: the one fetch of the base), FETCH_LOCK, DIRTY_ARGV and
              parse_porcelain (M13: one definition of a dirty tree), task_source (M9)
  policy      POLICY_KEYS, policy_from_env, policy_problems (B7), agent_model (MODEL_*=manual)

USAGE
  import rules                      # a library; it has no command line
EXIT CODES
  none: nothing here exits. A bad argument raises ValueError.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shlex
import time
from pathlib import Path
from typing import Iterable, Mapping

# --------------------------------------------------------------------------- statuses and kinds

TERMINAL = frozenset({"DONE", "DONE_WITH_CONCERNS", "BLOCKED", "NEEDS_CONTEXT"})
DONE_OK = frozenset({"DONE", "DONE_WITH_CONCERNS"})
# Q2 (orchestrator, 2026-12-01): only CodeRabbit findings enter automatic rounds. A maintainer
# comment (mt-*) stays for a human: the runner never takes it and never answers the maintainer.
TASK_KINDS_FOR_ROUNDS = ("coderabbit",)
DEFAULT_GEOMETRY_PATHS = "src/*,plugin.json,tests/*,build.py,examples/*"
# M13: the one definition of "the worktree is dirty" (untracked files count; ignored ones do not).
# Run it with cwd = the worktree, or insert ["-C", worktree] after "git".
DIRTY_ARGV = ["git", "status", "--porcelain", "--untracked-files=normal"]
# Minor 22: every run of fetch_argv holds this flock (relative to ORCH_DIR), so adopt, the gate and
# the publisher never fetch into the shared ref store at the same time ("cannot lock ref").
FETCH_LOCK = "locks/git-fetch.lock"
HEAVY_LOCK = "locks/heavy-build"  # publish-gate: the one e2e build at a time (gate_e2e.py, §6.12)
MANUAL_MODEL = "manual"  # MODEL_<X>=manual forces that agent node manual (D2)

# --------------------------------------------------------------------------- keys

KEY_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}[a-z0-9]$")
SLUG_MAX = 56  # "branch-" + 56 = 63 chars, inside the work/<key> name rule of state.py


def key_for_pr(n) -> str:
    return f"pr-{int(n)}"


def key_for_issue(n) -> str:
    return f"issue-{int(n)}"


def key_for_branch(branch: str) -> str:
    """branch-<slug>: lower case, every other char a '-', squeezed, trimmed, at most 56 chars."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(branch or "").lower()).strip("-")
    slug = slug[:SLUG_MAX].rstrip("-")
    if not slug:
        raise ValueError(f"branch {branch!r} has nothing a key can be made of")
    return f"branch-{slug}"


def valid_key(key: str) -> bool:
    return isinstance(key, str) and bool(KEY_RE.match(key))


# --------------------------------------------------------------------------- tasks

def _task_number(value) -> int | None:
    """An issue or PR number: an int (never a bool), or a string of digits; anything else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def belongs(task: Mapping, item: Mapping) -> bool:
    """A task with a pr belongs to that pr's item; a task on an issue, to the item holding it.
    Never raises (M-9, round 2a): a malformed task or item - a pr of "#999", a list, missing
    fields - belongs nowhere, so one bad task cannot block every item's round."""
    if not isinstance(task, Mapping) or not isinstance(item, Mapping):
        return False
    if task.get("pr") is not None:
        pr, mine = _task_number(task.get("pr")), _task_number(item.get("pr"))
        return pr is not None and mine is not None and pr == mine
    issue = _task_number(task.get("issue"))
    if issue is None:
        return False
    issues = item.get("issues") if isinstance(item.get("issues"), (list, tuple)) else []
    held = {n for n in (_task_number(x) for x in [item.get("issue"), *issues]) if n is not None}
    return issue in held


def task_order(task: Mapping, pushed_at: str | None) -> tuple:
    """F70: fresh before stale, then the PR pushed longest ago, then the oldest task, then the id.

    An unknown push date or creation date sorts last ("9999"): unknown is not "oldest"."""
    return (bool(task.get("stale")), pushed_at or "9999", task.get("created_at") or "9999",
            str(task.get("id") or ""))


def tasks_ready_for(item: Mapping, queue: Iterable[Mapping]) -> list[dict]:
    """The tasks a fix round of this item would take, in the order it takes them: new, a kind of
    TASK_KINDS_FOR_ROUNDS, the item's, and not legacy (B6: a finding from before the first v2
    triage is for a human until `task.py promote` clears `legacy`)."""
    ready = [dict(t) for t in queue or []
             if isinstance(t, Mapping) and t.get("status") == "new"
             and t.get("kind") in TASK_KINDS_FOR_ROUNDS and not t.get("legacy")
             and belongs(t, item)]
    return sorted(ready, key=lambda t: task_order(t, None))


def published_for_round(item: Mapping) -> bool | None:
    """M-1 (round 2a), the one rule for "this round's fix is published": a round is open, and
    W:published was made at or after round.taken_at for the tree the item now has
    (published.tree == head_tree). The engine (signal 50 while a round is open), reply.py (before
    any "Fixed in <sha>") and task.py done all use it. False: no open round, nothing published,
    an older publication or another tree, or - while a task's outcome is `fixed` - a publication
    of the round's starting tree (round.from_tree: the fix was discarded after it was accepted).
    None: a time or the tree is unknown."""
    rnd = item.get("round") if isinstance(item, Mapping) else None
    if not isinstance(rnd, Mapping) or rnd.get("closed_at") is not None:
        return False
    published = item.get("published")
    if not isinstance(published, Mapping):
        return False
    tree, published_tree = item.get("head_tree"), published.get("tree")
    taken, at = _epoch(rnd.get("taken_at")), _epoch(published.get("at"))
    if not tree or taken is None or at is None:
        return None
    outcomes = rnd.get("outcomes") if isinstance(rnd.get("outcomes"), Mapping) else {}
    fixed = any(isinstance(o, Mapping) and o.get("outcome") == "fixed" for o in outcomes.values())
    if fixed and rnd.get("from_tree") and published_tree == rnd.get("from_tree"):
        # M-1 residue: the fix was accepted, then discarded (`git reset --hard P`); a publication
        # that converged onto the round's starting tree carries no fix to cite
        return False
    return at >= taken and published_tree == tree


# The one human-park rule (M6, v2.3; REG-3 added capacity): the parks the loop itself ends. Any
# other wake_on - human, missing, unknown - is a human's, and only work.py resume ends it.
MACHINE_WAKES = ("result", "answer", "cooldown", "capacity")


def human_parked(parked) -> bool:
    """True when `parked` (W:parked) is a human park: a non-empty park whose wake_on is not one of
    MACHINE_WAKES. The engine's wake, and the runner's escalate, withdraw, consume and advance all
    ask this, so a result never advances an item a human set aside. Not parked (None, empty) is
    False."""
    return isinstance(parked, Mapping) and bool(parked) \
        and parked.get("wake_on") not in MACHINE_WAKES


# M-5 (round 2a): the roles a pause stops whatever their efecto label says - two independent
# facts (the label and the role) must agree before anything acts while paused.
GITHUB_WRITING_SCRIPTS = ("publish.py", "reply.py", "close.py")
GITHUB_WRITING_NODES = ("claim",)       # manual, no script: the human opens the draft PR


def pause_refusal(node: Mapping) -> str | None:
    """Why `node` must not run while the loop is paused, or None (it may): an agent node, a node
    whose script writes to GitHub (or closes an item) or the claim, and any node whose efecto is
    not observa. The engine's pause gate and the runner's re-check both ask this."""
    if not isinstance(node, Mapping):
        return "not a node"
    if node.get("kind") == "agent":
        return "an agent node (efecto agente by role)"
    script = node.get("script")
    if isinstance(script, str) and os.path.basename(script) in GITHUB_WRITING_SCRIPTS:
        return f"{os.path.basename(script)} writes to GitHub or ends an item (efecto publica by role)"
    if node.get("id") in GITHUB_WRITING_NODES:
        return f"{node.get('id')} writes to GitHub (efecto publica by role)"
    if node.get("efecto") not in (None, "observa") and node.get("kind") != "reposo":
        return f"efecto {node.get('efecto')}"
    return None


CRON_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def parse_cron_register(text: str) -> list[tuple[str, str, str]]:
    """m-9 (round 2a), the one reader of bin/crons.txt (the validator's check 10 and
    install_crontab.sh): one job per line, <name> "<five cron fields>" <script>; blank lines and
    lines starting with # are skipped. ValueError("crons.txt:<n>: ...") for a line that is not a
    job, a name outside [a-z0-9][a-z0-9-]*, a name registered twice, a schedule without exactly
    five fields (a trailing comment adds fields), a script that is absolute, climbs out with ..
    or holds a % (cron turns it into a newline), an unbalanced quote, or no job at all."""
    jobs: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for number, raw in enumerate(str(text).splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            raise ValueError(f"crons.txt:{number}: {exc}") from exc
        if len(tokens) == 3:
            name, schedule, script = tokens
        else:
            parts = line.split()
            if len(parts) < 3:
                raise ValueError(f'crons.txt:{number}: expected <name> "<schedule>" <script>')
            name, script, schedule = parts[0], parts[-1], " ".join(parts[1:-1])
        if not CRON_NAME_RE.match(name):
            raise ValueError(f"crons.txt:{number}: a job name is lower case, digits and '-': {name!r}")
        if name in seen:
            raise ValueError(f"crons.txt:{number}: the job {name!r} is registered twice")
        seen.add(name)
        fields = schedule.split()
        if len(fields) != 5:
            raise ValueError(f"crons.txt:{number}: a cron schedule has five fields, {schedule!r} "
                             f"has {len(fields)}")
        if script.startswith("/") or ".." in script.split("/"):
            raise ValueError(f"crons.txt:{number}: the script must be relative to ORCH_DIR: {script!r}")
        if "%" in script:
            raise ValueError(f"crons.txt:{number}: cron turns a % into a newline: {script!r}")
        jobs.append((name, " ".join(fields), script))
    if not jobs:
        raise ValueError("crons.txt registers no job")
    return jobs


def task_source(task: Mapping) -> str:
    """inline | review | conversation (M9). Triage writes `source`; a task queued before it did
    is inferred: crrev-* is a review body, a task with a path is inline, the rest conversation."""
    source = task.get("source")
    if source in ("inline", "review", "conversation"):
        return source
    if str(task.get("id") or "").startswith("crrev-"):
        return "review"
    return "inline" if task.get("path") else "conversation"


# --------------------------------------------------------------------------- reports

REPORT_NODE_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def report_path(directory, round_n, node: str, visit: int | None = None, exists=None, *,
                orphan_at: float | None = None) -> Path:
    """Minor 21, the one report-naming rule (agent_run.py and `work.py record` file reports with
    it; brief.py names the first form):
      no visit, no orphan_at -> <dir>/r<n>-<node>.md, the path the brief names (the agent or the
                                human writes it there)
      visit V                -> <dir>/r<n>-<node>-v<V>.md, else -v<V>-2.md, -v<V>-3.md ...
      orphan_at T            -> <dir>/r<n>-<node>-orphan-<UTC %Y%m%dT%H%M%S of T>.md, else -2 ...
    The first name that `exists(path)` does not claim (exists None: the first, unchecked), so a
    report is never overwritten. round_n None (no round) is r0. Pure: `exists` and the time are
    the caller's."""
    if not isinstance(node, str) or not REPORT_NODE_RE.match(node):
        raise ValueError(f"report_path: node {node!r}")
    n = 0 if round_n is None else round_n
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError(f"report_path: round {round_n!r}")
    if visit is not None and (isinstance(visit, bool) or not isinstance(visit, int) or visit < 0):
        raise ValueError(f"report_path: visit {visit!r}")
    if visit is not None and orphan_at is not None:
        raise ValueError("report_path: a visit's name or an orphan's, not both")
    base, stem = Path(directory), f"r{n}-{node}"
    if visit is None and orphan_at is None:
        return base / f"{stem}.md"
    if visit is not None:
        stem = f"{stem}-v{visit}"
    else:
        stem = f"{stem}-orphan-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(float(orphan_at)))}"
    target, k = base / f"{stem}.md", 1
    while exists is not None and exists(target):
        k += 1
        target = base / f"{stem}-{k}.md"
    return target


# --------------------------------------------------------------------------- the e2e gate

def geometry_globs(value: str | None = None) -> tuple[str, ...]:
    """E2E_GEOMETRY_PATHS: comma-separated fnmatch globs; empty or None is the default."""
    text = value if value and str(value).strip() else DEFAULT_GEOMETRY_PATHS
    return tuple(g.strip() for g in str(text).split(",") if g.strip())


def e2e_required(policy_value: str | None, files: list[str] | None, visible: bool | None,
                 geometry: str | None = None) -> bool | None:
    """Is the full e2e required before this push? True / False / None (unknown).

    visible: the push lands on a PR the maintainer sees (the first ready publication, or a push to
    a non-draft PR) - False for a push to a draft.
      before-publish  the e2e before every push the maintainer sees, fix rounds included (Q1)
      every-push      also before a push to a draft PR
      geometry-only   only when the diff touches E2E_GEOMETRY_PATHS ('*' crosses '/')
      anything else   unknown: it never routes an item and is never a green (F43)
    """
    if policy_value == "every-push":
        return True
    if policy_value == "before-publish":
        return None if visible is None else bool(visible)
    if policy_value == "geometry-only":
        if files is None:
            return None
        globs = geometry_globs(geometry)
        return any(fnmatch.fnmatchcase(str(f), g) for f in files for g in globs)
    return None


# --------------------------------------------------------------------------- briefs

def fix_body_sha(task_ids: Iterable[str], queue: Iterable[Mapping]) -> str:
    """One digest of the bodies a fix round was briefed on, independent of their order."""
    shas = {str(t.get("id")): str(t.get("body_sha256") or "") for t in queue or []
            if isinstance(t, Mapping)}
    text = "\n".join(f"{tid}:{shas.get(str(tid), '')}" for tid in sorted(str(x) for x in task_ids))
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def brief_inputs(item: Mapping, queue: Iterable[Mapping], snapshot: Mapping | None,
                 answers: Mapping | None) -> dict:
    """What a brief of this item summarises. brief.py records it; the engine compares it (F41)."""
    rnd = item.get("round") if isinstance(item.get("round"), Mapping) else None
    open_round = bool(rnd) and rnd.get("closed_at") is None
    if open_round:
        number, body = rnd.get("n"), fix_body_sha(rnd.get("tasks") or [], queue)
    else:
        number, body = None, None
        issue = item.get("issue")
        for entry in (snapshot or {}).get("issues") or []:
            if isinstance(entry, Mapping) and issue is not None and entry.get("number") == issue:
                body = entry.get("body_sha256")
                break
    verdicts = item.get("verdicts") if isinstance(item.get("verdicts"), Mapping) else {}
    red = {}
    for kind in ("fast", "e2e", "review"):
        v = verdicts.get(kind)
        red[kind] = v.get("sha") if isinstance(v, Mapping) and v.get("verdict") == "red" else None
    key = item.get("key")
    answered = sorted(qid for qid, q in (answers or {}).items()
                      if isinstance(q, Mapping) and q.get("subject") == key
                      and q.get("answer") is not None)
    return {"round": number, "body": body, "red": red, "answers": answered}


# --------------------------------------------------------------------------- results

def _red_shas(item: Mapping) -> set[str]:
    verdicts = item.get("verdicts") if isinstance(item.get("verdicts"), Mapping) else {}
    return {v.get("sha") for k in ("fast", "e2e")
            for v in [verdicts.get(k)] if isinstance(v, Mapping) and v.get("verdict") == "red"
            and v.get("sha")}


def _baseline(node: str, result: Mapping, item: Mapping) -> str | None:
    """Where the branch stood when this step began: the agent's own head_before, else the head the
    manual task was created on (W:manual[node].sha). Never W:head, which a tick may already have
    re-measured onto the human's commit (B2)."""
    if result.get("kind") == "agent" and result.get("head_before"):
        return result.get("head_before")
    manual = item.get("manual") if isinstance(item.get("manual"), Mapping) else {}
    entry = manual.get(node) if isinstance(manual.get(node), Mapping) else {}
    return entry.get("sha")


def _from_keywords(node, status, dirty, progress, outcomes, round_tasks) -> tuple[dict, dict]:
    """The keyword form some callers wrote before v2.1 was published, translated onto the one rule:
    `progress` (head moved since the step began, None = unknown) becomes two heads. Deprecated:
    call result_refusal(node, result, item)."""
    before = "0" * 40
    after = "1" * 40 if progress is True else before
    item = {"visit": 0, "verdicts": {}, "manual": {node: {"sha": before}},
            "round": {"tasks": list(round_tasks or []), "from_head": before, "outcomes": {},
                      "closed_at": None}}
    result = {"visit": 1, "status": status, "dirty": bool(dirty), "head": after, "kind": "manual",
              "tasks": dict(outcomes or {}), "_synthetic": True}
    return result, item


def _given_up(task: Mapping, key) -> bool:
    """NR-9: the queue says the item `key` no longer holds this round task - closed (done,
    dismissed), given back (new), or taken by someone else (a human's take: taken_by "humano").
    A task taken with no holder named, or with no item key to compare, is still the item's; so
    is any status nobody defined."""
    status = task.get("status")
    if status in ("new", "done", "dismissed"):
        return True
    if status == "taken":
        holder = task.get("taken_by")
        return bool(holder) and bool(key) and holder != key
    return False


def result_refusal(node: str, result, item: Mapping | None = None, *, dirty=None, progress=None,
                   outcomes=None, round_tasks=None, queue=None) -> str | None:
    """Why this result of `node` cannot be accepted for `item`, or None (B2). work.py refuses to
    record such a result; the runner refuses to apply it. The checks, in order:
      the visit must be W:visit + 1; the status must be an outcome (rebase: DONE_OK only);
      BLOCKED / NEEDS_CONTEXT is then accepted whatever the tree (refusing it would lose the
      question; a dirty tree is caught later by the stall rule); a DONE_OK result needs a measured
      head and dirtiness (FD-2: unknown is neither progress nor clean) and a clean tree; a DONE_OK fix must move the branch past the round's start and past any red verdict,
      unless every round task is dismissed; a DONE_OK implement or rebase must move it past its
      baseline; a review must not move it at all, and must carry its verdict (green or red).
    queue (NR-9): the queue, when the caller has it - a round task the item no longer holds there
    (`_given_up`: dismissed or done by a human, given back, taken over by a human; task.py writes
    the queue only) counts as decided like an agent's dismissal. W:round.outcomes is never
    touched for it, so reply.py never posts "Not changed" on a finding a human dismissed.
    The contract is result_refusal(node, result, item, queue=…). The deprecated keyword form
    result_refusal(node, status, dirty=…, progress=…, outcomes=…, round_tasks=…) is translated onto
    the same rule (no visit and no red-verdict check: it carries neither)."""
    if item is None or not isinstance(result, Mapping):
        result, item = _from_keywords(node, result, dirty, progress, outcomes, round_tasks)
    want = int(item.get("visit") or 0) + 1
    if result.get("visit") != want:
        return f"visit {result.get('visit')} is not W:visit+1 ({want})"
    status = result.get("status")
    if status not in TERMINAL:
        return f"status {status!r} is not an outcome"
    if node == "rebase" and status not in DONE_OK:
        return f"{status} is not an outcome of rebase (park the item or abandon it)"
    if status not in DONE_OK:
        return None  # BLOCKED / NEEDS_CONTEXT are outcomes: the item goes to ask
    if not result.get("head") or not isinstance(result.get("dirty"), bool):
        return ("not measured: a done result needs the measured head and a clean or dirty "
                "worktree (unknown is neither progress nor clean)")
    if result.get("dirty"):
        return "dirty: uncommitted changes (commit, stash or discard them first)"
    head = result.get("head")
    at = "" if result.get("_synthetic") else f" (head {str(head)[:7]})"
    if node == "fix":
        rnd = item.get("round") if isinstance(item.get("round"), Mapping) else {}
        tasks = list(rnd.get("tasks") or [])
        outcomes = {**(rnd.get("outcomes") or {}), **(result.get("tasks") or {})}
        key = item.get("key")
        by_hand = {str(q.get("id")) for q in queue or []
                   if isinstance(q, Mapping) and _given_up(q, key)}
        all_dismissed = bool(tasks) and all(
            (isinstance(outcomes.get(t), Mapping) and outcomes[t].get("outcome") == "dismissed")
            or str(t) in by_hand for t in tasks)
        stuck = {s for s in (rnd.get("from_head"), *_red_shas(item)) if s}
        if head in stuck and not all_dismissed:
            return ("no progress: no new commit since the round started or was gated red"
                    f"{at}, and not every task is dismissed")
        if rnd.get("from_tree") and result.get("tree") == rnd.get("from_tree") \
                and not all_dismissed:  # M-1 (round 2a): a revert is a new sha, not a fix
            return ("no progress: the tree is the round's starting tree (a revert is no fix)"
                    f"{at}, and not every task is dismissed")
        return None
    base = _baseline(node, result, item)
    if node == "review":
        if base and head != base:
            return f"a review must not change the branch{at}"
        if not result.get("_synthetic") and result.get("verdict") not in ("green", "red"):
            return "no verdict: a review that is done needs its VERDICT line (green or red)"
        return None
    if node == "rebase" and base and head == base:
        return f"no progress: the branch did not move{at}"
    if node == "implement" and head in ({base} | _red_shas(item)) - {None}:
        return f"no progress: no new commit since the step started{at}"
    if node == "implement" and result.get("fork_read") is False:
        # M-2 (round 2a): an implementer who pushed is vouched for (PG-1) only from a fork read;
        # without one the record is made again later, never accepted without the vouch
        return "fork not read: the fork head could not be read, so the push cannot be vouched for"
    return None


# --------------------------------------------------------------------------- ids

def manual_task_id(node: str, subject: str, sha: str | None, visit: int, retry: int = 0) -> str:
    """man-<node>-<subject>-<sha7|none>-v<visit>[-r<retry>]. The runner passes retry = how many
    tasks (any status) whose id IS the base id or <base>-r<j> - not a prefix match: -v30 is not a
    retry of -v3 - so a closed task never blocks a new one."""
    base = f"man-{node}-{subject}-{(sha or '')[:7] or 'none'}-v{int(visit)}"
    return f"{base}-r{int(retry)}" if retry else base


def question_id(subject: str | None, node: str, visit: int, n: int = 1,
                now: float | None = None) -> str:
    """q-<subject>-<node>-v<visit>-n<n>, or q-<node>-n<n> for a global node. n = 1 + the number of
    question tasks the queue already holds for the same (subject, node[, visit]) (M8). `now` is
    accepted for v2.0 callers and ignored."""
    if subject is None:
        return f"q-{node}-n{int(n)}"
    return f"q-{subject}-{node}-v{int(visit)}-n{int(n)}"


def ask_id(subject: str, visit: int) -> str:
    return f"ask-{subject}-v{int(visit)}"


# --------------------------------------------------------------------------- providers

def _epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        import calendar
        return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None


def provider_cooling(entry: Mapping | None, policy: Mapping, now: float) -> bool:
    """M7, the one definition (effective_mode, the D2 manual switch, every report): a provider is
    cooling when B:provider:<model> holds at least PROVIDER_MANUAL_AFTER failures and its backoff
    is live (until > now) or escalated."""
    if not entry:
        return False
    if int(entry.get("failures") or 0) < int(policy.get("PROVIDER_MANUAL_AFTER") or 3):
        return False
    if entry.get("escalated"):
        return True
    until = _epoch(entry.get("until"))
    return until is not None and until > now


def provider_withdrawable(entry: Mapping | None, policy: Mapping, now: float) -> bool:
    """The manual task a cooling provider caused may be withdrawn: the provider recovered (its
    entry is gone after a DONE_OK result with that model) or its until passed at least
    BACKOFF_BASE_S ago. Never while it is escalated."""
    if not entry:
        return True
    if entry.get("escalated"):
        return False
    until = _epoch(entry.get("until"))
    return until is None or now >= until + float(policy.get("BACKOFF_BASE_S") or 60)


# --------------------------------------------------------------------------- git

GIT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def fetch_argv(remote: str, branch: str) -> list[str]:
    """F38: the one fetch of the base. Run it with GIT_TERMINAL_PROMPT=0 and FETCH_TIMEOUT_S; a
    non-zero exit or a timeout is exit 6 for the caller (the base is unknown, not stale-but-fine)."""
    for what, value in (("remote", remote), ("branch", branch)):
        if not isinstance(value, str) or not GIT_NAME_RE.match(value) or ".." in value \
                or value.endswith((".", "/", ".lock")):
            raise ValueError(f"unsafe {what} name: {value!r}")
    if "/" in remote:
        raise ValueError(f"unsafe remote name: {remote!r}")
    return ["git", "fetch", "--quiet", "--no-tags", remote,
            f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"]


def parse_porcelain(text: str) -> dict:
    """The output of DIRTY_ARGV split into tracked changes and untracked files (a rename keeps its
    new path). The tree is dirty when either list is not empty."""
    tracked, untracked = [], []
    for line in (text or "").splitlines():
        if len(line) < 4:
            continue
        path = line[3:]
        if line.startswith("??"):
            untracked.append(path)
        else:
            tracked.append(path.split(" -> ", 1)[1] if " -> " in path else path)
    return {"tracked": tracked, "untracked": untracked}


# --------------------------------------------------------------------------- policy

# (key, kind, default). kind: int | num (int or float) | str | opt (unset is None).
POLICY_KEYS = (
    ("SLOTS", "int", 1), ("MAX_OPEN_PRS", "int", 6), ("MAX_TURNS", "int", 40),
    ("MANIFEST_CAP", "int", 65536), ("E2E_GATE", "str", "before-publish"),
    ("CLAIM_MODE", "str", "draft-pr"), ("MODEL_IMPLEMENT", "opt", None),
    ("MODEL_REVIEW", "opt", None), ("MODEL_TRIAGE", "opt", None), ("MODEL_FIX", "opt", None),
    ("DISPATCH_NUDGES", "int", 2), ("AGENT_TURN_TIMEOUT_S", "int", 3600),
    ("ROUND_TASKS_MAX", "int", 8), ("ROUNDS_MAX", "int", 6), ("CLAIM_IDLE_DAYS", "int", 14),
    ("SNAPSHOT_MAX_AGE_MIN", "num", 15), ("PROVIDER_MANUAL_AFTER", "int", 3),
    ("E2E_TEST_JOBS", "int", 2), ("E2E_GEOMETRY_PATHS", "str", DEFAULT_GEOMETRY_PATHS),
    ("MANUAL_SLOTS", "int", 1), ("STALL_AFTER_S", "int", 1800),
    ("TRIAGE_MAX_AGE_MIN", "num", 60), ("BACKOFF_BASE_S", "int", 60),
)
POLICY_ENUMS = {"E2E_GATE": ("before-publish", "every-push", "geometry-only"),
                "CLAIM_MODE": ("draft-pr", "local")}
# The smallest value that makes sense; below it is a problem (the default is NOT substituted:
# the loop must not run on a guess).
POLICY_MINIMUMS = {"SLOTS": 1, "MAX_OPEN_PRS": 0, "MAX_TURNS": 1, "MANIFEST_CAP": 1,
                   "DISPATCH_NUDGES": 0, "AGENT_TURN_TIMEOUT_S": 1, "ROUND_TASKS_MAX": 1,
                   "ROUNDS_MAX": 1, "CLAIM_IDLE_DAYS": 1, "SNAPSHOT_MAX_AGE_MIN": 1,
                   "PROVIDER_MANUAL_AFTER": 1, "E2E_TEST_JOBS": 1, "MANUAL_SLOTS": 1,
                   "STALL_AFTER_S": 1, "TRIAGE_MAX_AGE_MIN": 1, "BACKOFF_BASE_S": 1}


def _number(text: str, kind: str):
    text = text.strip()
    try:
        return int(text)
    except ValueError:
        if kind == "num":
            return float(text)  # ValueError propagates: the caller keeps the default
        raise


def policy_from_env(env: Mapping[str, str] | None = None) -> dict:
    """The effective policy (docs/loop-v2.md §1.3): every key, with its default when unset or when
    the value is not a number (as v1 did). MODEL_FIX defaults to MODEL_IMPLEMENT."""
    env = os.environ if env is None else env
    out: dict = {}
    for key, kind, default in POLICY_KEYS:
        raw = env.get(key)
        if raw is None or str(raw).strip() == "":
            out[key] = default
        elif kind in ("int", "num"):
            try:
                out[key] = _number(str(raw), kind)
            except ValueError:
                out[key] = default
        else:
            out[key] = str(raw).strip()
    if out["MODEL_FIX"] is None:
        out["MODEL_FIX"] = out["MODEL_IMPLEMENT"]
    return out


def policy_problems(env: Mapping[str, str] | None = None) -> list[str]:
    """B7: what in the raw environment (or a recorded policy) the loop cannot run on. One line per
    problem: a value that is not a number (policy_from_env would silently use the default), a
    number below its minimum, an enum value nobody defined. The runner raises one question task
    while the list is not empty."""
    env = os.environ if env is None else env
    problems = []
    for key, kind, default in POLICY_KEYS:
        raw = env.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        text = str(raw).strip()
        if kind in ("int", "num"):
            try:
                value = _number(text, kind)
            except ValueError:
                problems.append(f"{key}={text!r} is not a number: the default {default} is used")
                continue
            if key in POLICY_MINIMUMS and value < POLICY_MINIMUMS[key]:
                problems.append(f"{key}={text!r} is below its minimum {POLICY_MINIMUMS[key]}")
        elif key in POLICY_ENUMS and text not in POLICY_ENUMS[key]:
            problems.append(f"{key}={text!r} is not one of {', '.join(POLICY_ENUMS[key])}")
    return problems


def agent_model(policy: Mapping, key: str) -> str | None:
    """The model an agent node runs on, or None when it must run manual (D2): its MODEL_* key is
    unset or the literal `manual` (the ops note: MODEL_FIX=manual while implement has a model)."""
    value = policy.get(key)
    if value is None or str(value).strip() == "" or str(value).strip().lower() == MANUAL_MODEL:
        return None
    return str(value).strip()
