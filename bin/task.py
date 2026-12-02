#!/usr/bin/env python3
"""task.py - the queue, by hand and for the fix-round lane: take, done, dismiss, release, promote.

WHY: a queue nobody can close fills with work already done, and the loop then keeps offering it.
`done` needs the sha that closed it; `dismissed` needs the reason (the repository's rule: a
finding that does not reproduce is dismissed **with the reason**, never silently). Every status
change is a read-modify-write under the state lock (F34: a `done` written while triage merged its
read of the queue used to be lost, and the task was offered again).

WHAT
  the human's verbs   list, show, take <id>, done <id>, dismiss <id>, release <id>, promote <id>
  the lane's nodes    take --item K: open a fix round of the item's new CodeRabbit tasks, all at
                      once and at most ROUND_TASKS_MAX (Q3) - never a maintainer task (Q2) and
                      never a legacy one (B6): those stay for a human; the round records
                      from_head, from_fork, from_tree (M-1); it refuses unless the measured
                      head, W:fork_head and W:fork_expect are equal, and never vouches (NR-1);
                      done --item K: close the round - a fixed task is done with the sha that
                      was published, only while rules.published_for_round holds (M-1), a
                      dismissed one with its reason, the rest released (F21)
  A manual task is closed by the runner when its result is recorded (bin/work.py record), never
  by hand here (docs/loop-v2.md §6.9) - except `dismiss` of one whose item has moved past its
  visit, which nothing could ever record (RN-3).

USAGE
  python3 bin/task.py list [--new] [--kind K] [--legacy]
  python3 bin/task.py show <id>
  python3 bin/task.py take <id>                     # a human takes it (taken_by "humano")
  python3 bin/task.py take --item <key>             # the take node
  python3 bin/task.py done <id> [--note "fixed in 193a30a"]
  python3 bin/task.py done --item <key>             # the done node
  python3 bin/task.py dismiss <id> --note "does not reproduce: ..."
  python3 bin/task.py release <id>                  # taken -> new
  python3 bin/task.py promote <id>                  # a legacy task may enter rounds again

ENVIRONMENT
  ROUND_TASKS_MAX (8): the environment, else state/policy.json, else the default; ORCH_DIR

EXIT CODES
  0 done (also: nothing to do for an open/closed round)   1 no such task or item, a bad status,
  nothing to take, a fixed task without a publication   2 usage   6 the state could not be read
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import rules  # noqa: E402  tasks_ready_for, task_order (Q2, F70)
import state  # noqa: E402  the one writer of state/
import work  # noqa: E402  work records, the policy lookup

STATUSES = ("new", "taken", "done", "dismissed")
OPEN = ("new", "taken")


class Refused(Exception):
    """Exit 1."""


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _check(queue) -> list:
    if not isinstance(queue, list):
        raise state.StateError("state/queue.json is not a list of tasks")
    return queue


def read_queue() -> list:
    """The queue, unlocked (a view): an unreadable one is exit 6, never an empty list."""
    return _check(state.read("queue", []))


def find(queue: list, task_id: str) -> dict | None:
    return next((t for t in queue if isinstance(t, dict) and str(t.get("id")) == task_id), None)


def change(task_id: str, verb: str, fn) -> dict:
    """One status change: fn(task, tx) mutates the task or raises Refused; read and write happen
    under ONE lock (F34), and fn may read what else it needs (the task's item) in the same cut.
    Returns the task as written."""
    with state.transaction(f"task:{verb}", id=task_id) as tx:
        queue = _check(tx.read("queue", []))
        task = find(queue, task_id)
        if task is None:
            raise Refused(f"no task '{task_id}'")
        before = json.dumps(task, sort_keys=True)
        fn(task, tx)
        if json.dumps(task, sort_keys=True) != before:
            tx.write("queue", queue, f"task:{verb}", id=task_id)
        return dict(task)


def _stale(task: dict, tx) -> str | None:
    """Why a manual task can never be recorded any more (RN-3) - its item moved past the task's
    visit, or is closed - or None while the item still waits on it (or nothing can tell)."""
    subject, visit = task.get("subject"), task.get("visit")
    if not isinstance(subject, str) or not rules.valid_key(subject) \
            or isinstance(visit, bool) or not isinstance(visit, int):
        return None
    rec = work._read_rec(tx, f"work/{subject}")
    if not isinstance(rec, dict) or rec.get("unreadable"):
        return None  # e.g. a claim's issue-N: no item yet, the task is current
    if rec.get("closed"):
        return f"{subject} is closed"
    if int(rec.get("visit") or 0) >= visit:
        return f"{subject} moved past visit {visit} (it is at {rec.get('node')} v{rec.get('visit')})"
    return None


def _not_manual(task: dict, tx=None, *, dismissing: bool = False) -> None:
    """A manual task is closed by the runner - except a stale one, which a human may dismiss."""
    if task.get("kind") == "manual" and dismissing and tx is not None and _stale(task, tx):
        return
    if task.get("kind") == "manual":
        raise Refused(f"{task['id']} is a manual task: the runner closes it when its result is "
                      f"recorded ({task.get('record') or 'bin/work.py record ...'}); to set the "
                      f"item aside: bin/work.py park {task.get('subject') or '<key>'}")


def set_status(task_id: str, status: str, note: str | None) -> int:
    if status not in STATUSES:
        print(f"task: '{status}' is not one of {', '.join(STATUSES)}", file=sys.stderr)
        return 2

    def fn(task, tx):
        if status in ("done", "dismissed"):  # taking one is fine: a taken manual task is never
            _not_manual(task, tx, dismissing=status == "dismissed")  # withdrawn (§6.9)
        if status == "dismissed" and not note and not task.get("note"):
            raise SystemExit(2)
        if status == "taken":
            holder = task.get("taken_by")
            if task.get("status") == "taken" and holder and holder != "humano":
                raise Refused(f"{task_id} is taken by {holder}: release it first")
            task.update(taken_by="humano", taken_at=now_iso())
        task["status"] = status
        if note:
            task["note"] = note

    try:
        change(task_id, {"taken": "take", "done": "done", "dismissed": "dismiss"}[status], fn)
    except SystemExit as exc:
        if exc.code == 2:
            print("task: a dismissal needs --note (why it does not apply)", file=sys.stderr)
            return 2
        raise
    print(f"{task_id} {status}" + (f" — {note}" if note else ""))
    return 0


def release(task_id: str) -> int:
    def fn(task, tx):
        if task.get("status") != "taken":
            raise Refused(f"{task_id} is {task.get('status')}, not taken: nothing to release")
        task.update(status="new", taken_by=None, taken_at=None)

    change(task_id, "release", fn)
    print(f"{task_id} released (new)")
    return 0


def promote(task_id: str) -> int:
    """B6: legacy: false, so a round may take it. A task that is not legacy: 0, no change."""
    held = {}

    def fn(task, tx):
        held["was"] = task.get("legacy") is True
        if held["was"]:
            task["legacy"] = False

    task = change(task_id, "promote", fn)
    if not held["was"]:
        print(f"{task_id} is not legacy: nothing to promote")
        return 0
    print(f"{task_id} promoted: it may enter a fix round" + ("" if task.get("status") == "new"
                                                            else f" ({task.get('status')})"))
    return 0


# --------------------------------------------------------------------------- the lane's nodes

def _item(tx, key: str) -> dict:
    rec = work._read_rec(tx, f"work/{key}")
    if rec is None:
        raise Refused(f"no work item {key}")
    if rec.get("unreadable"):
        raise state.StateError(f"state/work/{key}.json cannot be read: {rec.get('error')}")
    if rec.get("closed"):
        raise Refused(f"{key} is closed ({rec['closed'].get('outcome')})")
    return rec




def _short(sha) -> str:
    return str(sha)[:7] if sha else "none"


def take_item(key: str) -> int:
    limit = int(work.policy_value("ROUND_TASKS_MAX"))
    with state.transaction("take", item=key) as tx:
        rec = _item(tx, key)
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
        if rnd and rnd.get("closed_at") is None:
            print(f"{key}: round {rnd.get('n')} is open ({len(rnd.get('tasks') or [])} task(s)): "
                  "nothing to take")
            return 0
        if not rec.get("head"):
            raise Refused(f"{key}: no measured head - a round must know where it starts")
        head, fork, vouched = rec.get("head"), rec.get("fork_head"), rec.get("fork_expect")
        if not (head == fork == vouched):
            # NR-1: the engine checked head_in_sync and fork_unmoved when it DECIDED; a push
            # recorded since (or a hand-run take) must not open a round - its publication would
            # force-push over a commit the worktree lacks. take never vouches.
            raise Refused(f"{key}: the fork moved since the decision - the worktree is at "
                          f"{_short(head)}, the fork at {_short(fork)}, the loop vouches for "
                          f"{_short(vouched)}: nothing taken (look at the fork, sync, then "
                          f"bin/work.py vouch {key})")
        queue = _check(tx.read("queue", []))
        # the one rule (rules.py): new CodeRabbit tasks of the item, never a maintainer (Q2)
        # or legacy (B6) one, in task_order; at most ROUND_TASKS_MAX of them (Q3)
        tasks = [t["id"] for t in rules.tasks_ready_for(rec, queue)[:max(1, limit)]]
        if not tasks:
            raise Refused(f"{key}: no new CodeRabbit task to take (maintainer and legacy tasks "
                          "stay for a human)")
        at = now_iso()
        for task in queue:
            if isinstance(task, dict) and task.get("id") in tasks:
                task.update(status="taken", taken_by=key, taken_at=at)
        tx.write("queue", queue, "take:queue", item=key, tasks=tasks)
        number = int((rnd or {}).get("n") or 0) + 1
        rec["round"] = {"n": number, "tasks": tasks, "taken_at": at, "from_head": rec.get("head"),
                        "from_fork": rec.get("fork_head"), "from_tree": rec.get("head_tree"),
                        "outcomes": {}, "replies": {}, "closed_at": None}
        tx.write(f"work/{key}", rec, "take:round", item=key, round=number)
    print(f"{key}: round {number} takes {', '.join(tasks)}")
    return 0


def done_item(key: str) -> int:
    with state.transaction("done", item=key) as tx:
        rec = _item(tx, key)
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
        if not rnd or rnd.get("closed_at") is not None:
            print(f"{key}: no open round: nothing to close")
            return 0
        outcomes = rnd.get("outcomes") or {}
        published = rec.get("published") if isinstance(rec.get("published"), dict) else {}
        sha = published.get("sha")
        fixed = [t for t in rnd.get("tasks") or [] if (outcomes.get(t) or {}).get("outcome") == "fixed"]
        # M-1: the one rule the engine and reply.py use too; None (a time or the tree unknown)
        # is not True either
        if fixed and not (sha and rules.published_for_round(rec) is True):
            raise Refused(f"{key}: {', '.join(fixed)} fixed, but the tree the item has was not "
                          f"published since round {rnd.get('n')} was taken: no sha to close "
                          "them with")
        queue = _check(tx.read("queue", []))
        closed, skipped = [], []
        for task in queue:
            if not isinstance(task, dict) or task.get("id") not in (rnd.get("tasks") or []):
                continue
            if task.get("status") != "taken" or task.get("taken_by") != key:
                skipped.append(task["id"])  # a human changed it meanwhile: theirs
                continue
            out = outcomes.get(task["id"]) or {}
            note = (out.get("note") or "").strip()
            if out.get("outcome") == "fixed":
                task.update(status="done", done_sha=sha,
                            note=f"fixed in {sha[:7]}" + (f": {note}" if note else ""))
            elif out.get("outcome") == "dismissed":
                task.update(status="dismissed",
                            note=note or f"dismissed in round {rnd.get('n')} (no reason given)")
            else:
                task.update(status="new", taken_by=None, taken_at=None,
                            note=f"not addressed in round {rnd.get('n')}")
            closed.append(task["id"])
        if closed:
            tx.write("queue", queue, "done:queue", item=key, tasks=closed)
        rnd["closed_at"] = now_iso()
        tx.write(f"work/{key}", rec, "done:round", item=key, round=rnd.get("n"))
    print(f"{key}: round {rnd.get('n')} closed ({len(closed)} task(s))"
          + (f"; left as a human set them: {', '.join(skipped)}" if skipped else ""))
    return 0


# --------------------------------------------------------------------------- the command line

def _line(t: dict) -> str:
    where = t.get("path") or ""
    if t.get("line"):
        where += f":{t['line']}"
    flags = [str(t["source"])] if t.get("source") else []
    flags += [f for f, on in (("stale", t.get("stale")), ("legacy", t.get("legacy"))) if on]
    if t.get("taken_by"):
        flags.append(f"by {t['taken_by']}")
    if t.get("kind") in ("manual", "question"):
        where = where or f"{t.get('node') or '-'} {t.get('subject') or '-'}"
    return (f"{str(t.get('id')):<24} {str(t.get('status')):<9} pr {str(t.get('pr') or '-'):<5} "
            f"{str(t.get('kind')):<11} {where:<32} {' '.join(flags)}").rstrip()


def _option(rest: list[str], name: str) -> str | None:
    if name not in rest:
        return None
    i = rest.index(name)
    if i + 1 >= len(rest):
        raise SystemExit(2)
    value = rest[i + 1]
    del rest[i:i + 2]
    return value


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], list(argv[1:])
    if cmd in ("-h", "--help"):
        print(__doc__)
        return 0
    try:
        if cmd == "list":
            kind = _option(rest, "--kind")
            queue = read_queue()
            if "--new" in rest:
                queue = [t for t in queue if t.get("status") == "new"]
            if "--legacy" in rest:
                queue = [t for t in queue if t.get("legacy")]
            if kind:
                queue = [t for t in queue if t.get("kind") == kind]
            for t in queue:
                print(_line(t))
            print(f"{len(queue)} task(s)")
            return 0
        if cmd == "show":
            if len(rest) != 1:
                return 2
            task = find(read_queue(), rest[0])
            if task is None:
                raise Refused(f"no task '{rest[0]}'")
            print(json.dumps(task, ensure_ascii=False, indent=2))
            return 0
        if cmd in ("take", "done") and rest[:1] == ["--item"]:
            if len(rest) != 2 or not rules.valid_key(rest[1]):
                return 2
            return (take_item if cmd == "take" else done_item)(rest[1])
        if cmd in ("take", "done", "dismiss"):
            if not rest:
                return 2
            note = None
            if "--note" in rest:
                i = rest.index("--note")
                note = " ".join(rest[i + 1:]) if i + 1 < len(rest) else None
                rest = rest[:i]
            if len(rest) != 1:
                return 2
            status = {"take": "taken", "done": "done", "dismiss": "dismissed"}[cmd]
            return set_status(rest[0], status, note)
        if cmd in ("release", "promote"):
            if len(rest) != 1:
                return 2
            return (release if cmd == "release" else promote)(rest[0])
    except Refused as exc:
        print(f"task: {exc}", file=sys.stderr)
        return 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
