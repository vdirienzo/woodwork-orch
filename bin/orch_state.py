#!/usr/bin/env python3
"""orch_state.py - the orchestrator's state, by part, for a human and for scripts.

WHY: "what is going on?" is asked twice - by a human at a terminal and by every script of the
loop - and the two must see the same truth. So this view is derived from the artifact that
bin/state.py rebuilds out of state/ (docs/contracts.md §5): it never reads the stale state.json
and never prints a number it did not take from a file. When state/ is empty it says so instead of
printing an empty table that reads like "nothing to do".

WHAT: one view per question. The summary answers "is anything wrong?" - the loop running or
paused, the agent leases, the work items per node, the parked ones (a park that ends by itself -
REG-3's `wake_on: capacity` - is shown as automatic, not as waiting on a human), the active backoffs, what
waits for a human (open manual tasks and questions) and the legacy tasks from before v2; slots / prs / issues / issue N / queue /
work / item K answer "what is this one doing?"; marks answer "has each observer seen the inputs
on disk?"; history answers "what happened last?". --json gives the same data as one JSON
document, for a script. Slots are agent leases (docs/loop-v2.md §1.3); a v1 slot file is shown
as it is and flagged: bin/work.py migrate (adopt runs it).

The view is built by state.merge(), the one function that knows how state/ becomes the artifact,
and that call also rebuilds state.json on the way. So a read-only ORCH_DIR exits 6 instead of
answering from the state.json already on disk: a view that silently serves an older artifact is
exactly how a stale state gets believed.

USAGE
  python3 bin/orch_state.py                  # the summary
  python3 bin/orch_state.py slots            # the agent leases (and any v1 slot file)
  python3 bin/orch_state.py work             # one line per work item: node, visit, head, verdicts
  python3 bin/orch_state.py item pr-340      # everything known about one work item
  python3 bin/orch_state.py marks            # what each observer consumed, and if it is current
  python3 bin/orch_state.py backoff          # the backoffs, active or over
  python3 bin/orch_state.py prs              # our pull requests, with the gate's verdict
  python3 bin/orch_state.py issues           # every issue, with its verdict and its reads state
  python3 bin/orch_state.py issue 299        # everything known about one issue
  python3 bin/orch_state.py queue            # what a human or a bot asked for
  python3 bin/orch_state.py history [n]      # the last n actions (default 20)
  python3 bin/orch_state.py --json [view]    # the same, as JSON (also: view --json)

EXIT CODES
  0 ok   1 what was asked for is not in the state   2 usage   6 the state could not be read
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import lease  # noqa: E402  identity_matches: is a lease's holder alive
import rules  # noqa: E402  valid_key
import state  # noqa: E402  the one writer and merger of the state; never state.json directly
import work as worklib  # noqa: E402  park_label / auto_park: a park that ends by itself (REG-3)

EMPTY_HINT = "no state yet: run bin/snapshot.py and bin/adopt.py"
VIEWS = ("summary", "slots", "prs", "issues", "issue", "queue", "history", "work", "item",
         "marks", "backoff")
LIVE = ("leased", "draining")


class Unreadable(Exception):
    """The state exists but cannot be read: exit 6, never a green and never a red."""


# -- small readers -----------------------------------------------------------------------------
def _d(value, default: str = "-") -> str:
    return default if value is None or value == "" else str(value)


def _short(value, size: int = 12) -> str:
    text = _d(value)
    return text if len(text) <= size else text[:size] + "..."


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _joined(values, sep: str = ", ") -> str:
    if not values:
        return "-"
    if isinstance(values, (list, tuple)):
        return sep.join(str(v) for v in values) or "-"
    return str(values)


def _tally(values) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for value in values:
        key = _d(value, "none")
        counts[key] = counts.get(key, 0) + 1
    return sorted(counts.items())


def _sort_key(number) -> tuple[int, object]:
    text = str(number)
    return (0, int(text)) if text.isdigit() else (1, text)


def _verdict(entry, key: str) -> str:
    """The verdict of an issue, or the gate's verdict of a PR, tolerating an unreadable entry."""
    if not isinstance(entry, dict):
        return "unreadable"
    if key == "gate":
        return _d((entry.get("gate") or {}).get("verdict"), "unknown")
    return _d(entry.get("verdict"), "none")


def _load() -> dict | None:
    """The merged artifact, rebuilt from state/. None when nothing has ever been recorded."""
    directory = state.root() / "state"
    if not directory.exists():
        return None
    if not directory.is_dir():
        raise Unreadable(f"{directory} is not a directory")
    try:
        return state.merge()
    except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
        raise Unreadable(str(exc)) from exc


def _is_empty(merged: dict) -> bool:
    return not any(merged.get(key) for key in ("issues", "prs", "slots", "queue", "answers",
                                               "work", "marks", "backoff"))


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _is_lease(slot) -> bool:
    return isinstance(slot, dict) and slot.get("schema") == 2


def _alive(slot: dict) -> str:
    match = lease.identity_matches(slot)
    return {True: "alive", False: "gone", None: "unbound"}[match]


def _paused() -> dict | None:
    marker = state.root() / "locks" / "loop-paused"
    if not marker.exists():
        return None
    try:
        value = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"mode": "unreadable"}
    return value if isinstance(value, dict) else {"mode": "unreadable"}


def _active(entry, now: str) -> bool:
    if not isinstance(entry, dict):
        return False
    return bool(entry.get("escalated")) or str(entry.get("until") or "") > now


def _verdict_word(rec: dict, kind: str) -> str:
    v = (rec.get("verdicts") or {}).get(kind)
    if not isinstance(v, dict) or not v.get("verdict"):
        return "-"
    current = v.get("tree") is not None and v.get("tree") == rec.get("head_tree")
    return v["verdict"] if current else f"{v['verdict']}(old)"


def _item_tasks(merged: dict, key: str, rec: dict) -> list[dict]:
    out = []
    for task in merged.get("queue") or []:
        if not isinstance(task, dict):
            continue
        if task.get("subject") == key or task.get("taken_by") == key or \
                (task.get("kind") in ("coderabbit", "maintainer") and rules.belongs(task, rec)):
            out.append(task)
    return out


# -- the summary -------------------------------------------------------------------------------
def _slot_line(number, slot: dict) -> str:
    if _is_lease(slot):
        holder = slot.get("holder") or {}
        if slot.get("state") not in LIVE:
            return f"#{number}  {_d(slot.get('state'), '?'):<10} (a free lease)"
        return (f"#{number}  {_d(slot.get('state'), '?'):<10} {_d(slot.get('lease'))}  "
                f"{_d(holder.get('subject'))}/{_d(holder.get('node'))}  "
                f"pid {_d(slot.get('pid'))} {_alive(slot)}")
    return (f"#{number}  {_d(slot.get('state'), '?'):<10} "
            f"issue {_d(slot.get('issue')):<5} {_d(slot.get('branch')):<26} "
            f"node {_d(slot.get('node')):<10} turns {_int(slot.get('turns'))}  "
            f"pid {_d(slot.get('pid'))}")


def render_summary(merged: dict) -> list[str]:
    policy = merged.get("policy") or {}
    issues = merged.get("issues") or {}
    prs = merged.get("prs") or {}
    slots = merged.get("slots") or {}
    queue = merged.get("queue") or []
    answers = merged.get("answers") or {}
    ours = [pr for pr in prs.values() if pr.get("ours")]
    findings = sum(_int(pr.get("open_findings")) for pr in prs.values())
    pending = sum(1 for task in queue if task.get("status") == "new")
    asking = [a for a in answers.values() if not a.get("answer")]

    lines = [f"orch          {state.root()}",
             f"rebuilt       {_d(merged.get('rebuilt_at'))}  "
             f"snapshot {_d(merged.get('snapshot_at'), 'none')}",
             "policy        " + "  ".join(f"{key}={_d(policy.get(key), '?')}"
                                          for key in ("SLOTS", "MAX_OPEN_PRS", "E2E_GATE",
                                                      "CLAIM_MODE")),
             f"slots         {len(slots)}"]
    for number, slot in sorted(slots.items(), key=lambda kv: _sort_key(kv[0])):
        if isinstance(slot, dict):
            lines.append("              " + _slot_line(number, slot))
    lines.append(f"issues        {len(issues)}"
                 + "".join(f"  {name} {count}" for name, count in
                           _tally(_verdict(issue, "verdict") for issue in issues.values())))
    lines.append(f"prs           {len(prs)}  ours {len(ours)}  findings {findings}"
                 + "".join(f"  gate {name} {count}" for name, count in
                           _tally(_verdict(pr, "gate") for pr in prs.values())))
    lines.append(f"queue         {len(queue)} tasks, {pending} new")
    lines.append(f"asking        {len(asking)} parked question(s)")
    lines.extend(_summary_v2(merged))
    return lines


def _summary_v2(merged: dict) -> list[str]:
    """The v2 lines: the loop, the leases, the items, the backoffs, what waits for a human."""
    now = _now_iso()
    policy = merged.get("policy") or {}
    paused = _paused()
    lines = [f"loop          " + ("running" if paused is None else
                                  f"paused ({_d(paused.get('mode'), '?')}) since "
                                  f"{_d(paused.get('paused_at'), '?')}")]
    slots = merged.get("slots") or {}
    held = [s for s in slots.values() if _is_lease(s) and s.get("state") in LIVE]
    v1 = [n for n, s in slots.items() if isinstance(s, dict) and not _is_lease(s)
          and s.get("state") != "unreadable"]
    who = ", ".join(f"{(s.get('holder') or {}).get('subject')}/{(s.get('holder') or {}).get('node')}"
                    for s in held)
    lines.append(f"leases        {len(held)}/{_d(policy.get('SLOTS'), '?')} held"
                 + (f": {who}" if who else "")
                 + (f"; {len(v1)} v1 slot file(s): run bin/work.py migrate" if v1 else ""))
    work = merged.get("work") or {}
    open_items = {k: r for k, r in work.items() if isinstance(r, dict) and not r.get("closed")
                  and not r.get("unreadable")}
    nodes = _tally(r.get("node") for r in open_items.values())
    parked = sorted(k for k, r in open_items.items() if r.get("parked")
                    and not worklib.auto_park(r.get("parked")))  # what waits on a human
    auto: dict = {}  # REG-3: what waits for capacity, and ends by itself
    for k, r in sorted(open_items.items()):
        if worklib.auto_park(r.get("parked")):
            auto.setdefault(r["parked"]["wake_on"], []).append(k)
    running = sorted(k for k, r in open_items.items() if r.get("running"))
    closed = sum(1 for r in work.values() if isinstance(r, dict) and r.get("closed"))
    unreadable = sum(1 for r in work.values() if not isinstance(r, dict) or r.get("unreadable"))
    lines.append(f"work          {len(open_items)} open"
                 + (": " + ", ".join(f"{n} {c}" for n, c in nodes) if nodes else "")
                 + (f"; parked {', '.join(parked)}" if parked else "")
                 + "".join(f"; waiting for {wake} (automatic) {', '.join(keys)}"
                           for wake, keys in sorted(auto.items()))
                 + (f"; running {', '.join(running)}" if running else "")
                 + (f"; {closed} closed" if closed else "")
                 + (f"; {unreadable} unreadable" if unreadable else ""))
    backoff = merged.get("backoff") or {}
    active = sorted(k for k, v in backoff.items() if _active(v, now))
    lines.append(f"backoff       {len(active)} active" + (f": {', '.join(active)}" if active else ""))
    queue = [t for t in merged.get("queue") or [] if isinstance(t, dict)
             and t.get("status") in ("new", "taken")]
    manual = sum(1 for t in queue if t.get("kind") == "manual")
    questions = sum(1 for t in queue if t.get("kind") == "question")
    lines.append(f"human         {manual} manual task(s), {questions} question(s) open")
    legacy = sum(1 for t in queue if t.get("legacy") is True)
    lines.append(f"legacy        {legacy} task(s) from before v2, for a human "
                 "(bin/task.py list --legacy; promote <id> lets a round take one)")
    return lines


# -- the parts ---------------------------------------------------------------------------------
def render_slots(merged: dict) -> list[str]:
    slots = merged.get("slots") or {}
    if not slots:
        return ["no slots: no agent has taken one (state/slots/ is empty)"]
    lines = [f"{'slot':<5}{'state':<11}{'issue':<7}{'branch':<26}{'node':<12}{'turns':<7}"
             f"{'pid':<8}heartbeat"]
    for number, slot in sorted(slots.items(), key=lambda kv: _sort_key(kv[0])):
        if not isinstance(slot, dict):
            slot = {"state": "unreadable"}
        if _is_lease(slot):  # an agent lease (docs/loop-v2.md §1.3)
            holder = slot.get("holder") or {}
            if slot.get("state") in LIVE:
                lines.append(f"{number:<5}{_d(slot.get('state'), '?'):<11}{_d(slot.get('lease'))}  "
                             f"{_d(holder.get('subject'))}/{_d(holder.get('node'))}  "
                             f"pid {_d(slot.get('pid'))} {_alive(slot)}  "
                             f"heartbeat {_d(slot.get('heartbeat'))}  "
                             f"deadline {_d(slot.get('deadline'))}")
            else:
                last = slot.get("last") or {}
                lines.append(f"{number:<5}{_d(slot.get('state'), '?'):<11}"
                             + (f"last {_d(last.get('lease'))} ({_d(last.get('outcome'))} at "
                                f"{_d(last.get('released_at'))})" if last else "never leased"))
            continue
        flag = "" if slot.get("state") == "unreadable" else "  v1 slot file: run bin/work.py migrate"
        lines.append(f"{number:<5}{_d(slot.get('state'), '?'):<11}{_d(slot.get('issue')):<7}"
                     f"{_d(slot.get('branch')):<26}{_d(slot.get('node')):<12}"
                     f"{_int(slot.get('turns')):<7}{_d(slot.get('pid')):<8}"
                     f"{_d(slot.get('heartbeat'))}{flag}")
    return lines


def render_work(merged: dict) -> list[str]:
    work = merged.get("work") or {}
    if not work:
        return ["no work items (bin/adopt.py creates them)"]
    lines = [f"{'key':<16}{'node':<15}{'visit':<7}{'head':<9}{'fast':<12}{'e2e':<12}parked"]
    for key in sorted(work, key=lambda k: [int(p) if p.isdigit() else p
                                           for p in k.replace("-", " ").split()]):
        rec = work[key]
        if not isinstance(rec, dict) or rec.get("unreadable"):
            lines.append(f"{key:<16}unreadable")
            continue
        closed = rec.get("closed")
        tail = f"closed:{_d(closed.get('outcome'))}" if isinstance(closed, dict) and closed \
            else worklib.park_label(rec.get("parked"))
        lines.append(f"{key:<16}{_d(rec.get('node'), '?'):<15}{_int(rec.get('visit')):<7}"
                     f"{_d(rec.get('head'))[:7]:<9}{_verdict_word(rec, 'fast'):<12}"
                     f"{_verdict_word(rec, 'e2e'):<12}{tail}")
    return lines


def item_data(merged: dict, key: str) -> dict:
    rec = (merged.get("work") or {}).get(key)
    if not isinstance(rec, dict):
        raise LookupError(key)
    held = next((dict(s, n=int(n)) for n, s in (merged.get("slots") or {}).items()
                 if _is_lease(s) and (s.get("holder") or {}).get("subject") == key), None)
    return {"record": rec, "tasks": _item_tasks(merged, key, rec), "lease": held,
            "attempts": {k: v for k, v in (merged.get("attempts") or {}).items()
                         if k.endswith(f":{key}")},
            "backoff": {k: v for k, v in (merged.get("backoff") or {}).items()
                        if k.endswith(f":{key}")}}


def render_item(merged: dict, key: str) -> list[str]:
    data = item_data(merged, key)
    rec = data["record"]
    if rec.get("unreadable"):
        return [f"item {key}  unreadable: {_d(rec.get('error'))}"]
    lines = [f"item {key}  {_d(rec.get('title'))}"]
    for label in ("node", "visit", "node_since", "pr", "issue", "issues", "branch", "worktree",
                  "head", "head_tree", "dirty", "on_branch", "measured_at", "fork_head",
                  "fork_expect", "rondas", "rounds_base", "round", "next", "parked", "running",
                  "stall_visit", "published", "last_error", "closed"):
        value = rec.get(label)
        if value not in (None, {}, []):
            text = value if isinstance(value, (str, int, float, bool)) else \
                json.dumps(value, ensure_ascii=False, sort_keys=True)
            lines.append(f"{label:<14}{text}")
    for kind in ("fast", "e2e", "review"):
        lines.append(f"{'verdict ' + kind:<14}{_verdict_word(rec, kind)}")
    for node, result in sorted((rec.get("results") or {}).items()):
        if isinstance(result, dict):
            lines.append(f"{'result':<14}{node} visit {_d(result.get('visit'))} "
                         f"{_d(result.get('status'))} ({_d(result.get('kind'))})")
    for task in data["tasks"]:
        lines.append(f"{'task':<14}{_d(task.get('id'))}  {_d(task.get('kind'))}  "
                     f"{_d(task.get('status'))}  {_d(task.get('note'), '')}".rstrip())
    if data["lease"]:
        held = data["lease"]
        lines.append(f"{'lease':<14}slot {held['n']} {_d(held.get('lease'))} "
                     f"{_d(held.get('state'))} pid {_d(held.get('pid'))}")
    for name in ("attempts", "backoff"):
        for k, v in sorted(data[name].items()):
            lines.append(f"{name:<14}{k} {json.dumps(v, ensure_ascii=False, sort_keys=True)}")
    return lines


def marks_data(merged: dict) -> dict:
    out = {}
    for node, mark in sorted((merged.get("marks") or {}).items()):
        if not isinstance(mark, dict):
            continue
        sources = state.WATERMARKS.get(node, ())
        out[node] = dict(mark, current={src: mark.get(src) == state.version(src)
                                        for src in sources})
    sel = merged.get("selection")
    if isinstance(sel, dict) and sel:
        inputs = sel.get("inputs") or {}
        out["selection"] = {"at": sel.get("at"), "pick": sel.get("pick"),
                            "consumed_at": sel.get("consumed_at"),
                            "current": {src: inputs.get(src) == state.version(src)
                                        for src in state.WATERMARKS["select"]}}
    return out


def render_marks(merged: dict) -> list[str]:
    data = marks_data(merged)
    if not data:
        return ["no marks: no observer has run yet"]
    lines = []
    for node, mark in data.items():
        words = "  ".join(f"{src} {'current' if ok else 'stale'}"
                          for src, ok in mark["current"].items())
        extra = ""
        if node == "selection":
            pick = mark.get("pick") or {}
            extra = f"  pick {_d(pick.get('kind'))}" + (f" #{pick['issue']}" if pick.get("issue")
                                                       else "") \
                + (f"  consumed {mark['consumed_at']}" if mark.get("consumed_at") else "")
        lines.append(f"{node:<10}at {_d(mark.get('at'))}  {words}{extra}")
    return lines


def render_backoff(merged: dict) -> list[str]:
    backoff = merged.get("backoff") or {}
    if not backoff:
        return ["no backoff"]
    now = _now_iso()
    lines = []
    for key, entry in sorted(backoff.items()):
        if not isinstance(entry, dict):
            lines.append(f"{key:<24}unreadable")
            continue
        if entry.get("escalated"):
            when = "escalated (until a human runs bin/work.py resume)"
        elif _active(entry, now):
            when = f"active until {_d(entry.get('until'))}"
        else:
            when = f"over since {_d(entry.get('until'))}"
        lines.append(f"{key:<24}failures {_int(entry.get('failures'))}  {when}"
                     + (f"  last: {str(entry.get('last_error'))[:80]}"
                        if entry.get("last_error") else ""))
    return lines


def render_prs(merged: dict) -> list[str]:
    prs = merged.get("prs") or {}
    if not prs:
        return ["no pull requests in the state"]
    lines = []
    for number, pr in sorted(prs.items(), key=lambda kv: _sort_key(kv[0])):
        if not isinstance(pr, dict):
            lines.append(f"#{number}  unreadable")
            continue
        gate = _d((pr.get("gate") or {}).get("verdict"), "unknown")
        side = "ours" if pr.get("ours") else "theirs"
        lines.append(f"#{number}  {gate:<8}{side:<7}"
                     f"findings {_int(pr.get('open_findings'))}  "
                     f"{_d(pr.get('head'))} -> {_d(pr.get('base'))}  "
                     f"closes {_joined(pr.get('closing_issues'), ',')}  "
                     f"{_d(pr.get('title'))}")
    return lines


def render_issues(merged: dict) -> list[str]:
    issues = merged.get("issues") or {}
    if not issues:
        return ["no issues in the state"]
    lines = []
    for number, issue in sorted(issues.items(), key=lambda kv: _sort_key(kv[0])):
        if not isinstance(issue, dict):
            lines.append(f"#{number}  unreadable")
            continue
        labels = issue.get("labels") or []
        label_text = f"[{', '.join(str(label) for label in labels)}]  " if labels else ""
        lines.append(f"#{number}  {_d(issue.get('state'), '?'):<6} "
                     f"verdict={_d(issue.get('verdict'))}  reads={_d(issue.get('reads'))}  "
                     f"{label_text}"
                     f"blocked_by {_joined(issue.get('blocked_by'), ',')}  "
                     f"files {len(issue.get('files') or [])}  {_d(issue.get('title'))}")
    return lines


def _related_prs(merged: dict, number: int, issue: dict) -> list[dict]:
    prs = merged.get("prs") or {}
    claim = issue.get("claim") or {}
    found = []
    for key, pr in prs.items():
        if not isinstance(pr, dict):
            continue
        if number in (pr.get("closing_issues") or []) or claim.get("pr") == _int(key):
            found.append(pr)
    return sorted(found, key=lambda pr: _sort_key(pr.get("number")))


def render_issue(merged: dict, number: int) -> list[str]:
    issues = merged.get("issues") or {}
    issue = issues.get(str(number))
    if not isinstance(issue, dict):
        raise LookupError(number)
    claim = issue.get("claim") or {}
    claim_text = _d(claim.get("kind"), "none")
    if claim.get("pr") or claim.get("branch"):
        claim_text += (f" (pr #{_d(claim.get('pr'))}, branch {_d(claim.get('branch'))})"
                       if claim.get("pr") else f" (branch {_d(claim.get('branch'))})")
    lines = [f"issue #{number}  {_d(issue.get('title'))}"]
    for label, value in (("state", _d(issue.get("state"))),
                         ("verdict", _d(issue.get("verdict"))),
                         ("reads", _d(issue.get("reads"))),
                         ("labels", _joined(issue.get("labels"), ", ")),
                         ("files", _joined(issue.get("files"), ", ")),
                         ("blocked_by", _joined(issue.get("blocked_by"), ", ")),
                         ("manifest", "unknown (the merge-base was not measured)"
                          if "manifest_bytes" in issue and issue["manifest_bytes"] is None
                          else f"{_int(issue.get('manifest_bytes'))} bytes"),
                         ("claim", claim_text),
                         ("updated_at", _d(issue.get("updated_at"))),
                         ("body_sha256", _short(issue.get("body_sha256")))):
        lines.append(f"{label:<12}{value}")

    slots = merged.get("slots") or {}
    for slot_number, slot in sorted(slots.items(), key=lambda kv: _sort_key(kv[0])):
        if isinstance(slot, dict) and _int(slot.get("issue")) == number:
            lines.append(f"{'slot':<12}#{slot_number}  {_d(slot.get('state'))}  "
                         f"node {_d(slot.get('node'))}  turns {_int(slot.get('turns'))}  "
                         f"pid {_d(slot.get('pid'))}")

    for pr in _related_prs(merged, number, issue):
        lines.append(f"{'pr':<12}#{_d(pr.get('number'))}  "
                     f"{_d((pr.get('gate') or {}).get('verdict'), 'unknown')}  "
                     f"{'ours' if pr.get('ours') else 'theirs'}  {_d(pr.get('head'))}  "
                     f"closes {_joined(pr.get('closing_issues'), ',')}")
    for task in merged.get("queue") or []:
        if isinstance(task, dict) and _int(task.get("issue")) == number:
            lines.append(f"{'queue':<12}{_d(task.get('id'))}  {_d(task.get('kind'))}  "
                         f"{_d(task.get('status'))}  {_d(task.get('path'))}")
    return lines


def render_queue(merged: dict) -> list[str]:
    queue = merged.get("queue") or []
    if not queue:
        return ["queue is empty"]
    lines = []
    for task in queue:
        if not isinstance(task, dict):
            lines.append(f"unreadable task: {task!r}")
            continue
        where = (f"pr {_d(task.get('pr'))}" if task.get("pr")
                 else f"issue {_d(task.get('issue'))}" if task.get("issue") else "-")
        target = _d(task.get("path"))
        if task.get("line"):
            target += f":{_d(task.get('line'))}"
        lines.append(f"{_d(task.get('status'), '?'):<9}{_d(task.get('id')):<14}"
                     f"{_d(task.get('kind')):<12}{where:<12}{target:<28} {_d(task.get('note'), '')}")
    return lines


def history_records(limit: int) -> list[dict]:
    path = state.root() / "history.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    except OSError as exc:
        raise Unreadable(str(exc)) from exc
    if limit > 0:
        lines = lines[-limit:]
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except ValueError:
            records.append({"ts": "-", "action": "unreadable history line"})
    return records


def render_history(records: list[dict]) -> list[str]:
    if not records:
        return ["no history yet"]
    lines = []
    for record in records:
        extra = {key: value for key, value in record.items() if key not in ("ts", "action")}
        lines.append(f"{_d(record.get('ts'))}  {_d(record.get('action'))}"
                     + (f"  {json.dumps(extra, ensure_ascii=False, sort_keys=True)}" if extra else ""))
    return lines


# -- entry point -------------------------------------------------------------------------------
def _usage(stream) -> None:
    print(__doc__, file=stream)


def _parse(argv: list[str]) -> tuple[str, list[str]]:
    """Validate the command line before anything is read: usage errors never touch the state."""
    args = [arg for arg in argv if arg != "--json"]
    view = args[0] if args else "summary"
    rest = args[1:]
    if view not in VIEWS:
        raise SystemExit(2)
    if view == "issue":
        if len(rest) != 1 or not rest[0].lstrip("#").isdigit():
            raise SystemExit(2)
        rest = [str(int(rest[0].lstrip("#")))]
    elif view == "item":
        if len(rest) != 1 or not rules.valid_key(rest[0]):
            raise SystemExit(2)
    elif view == "history":
        if len(rest) > 1 or (rest and not rest[0].lstrip("-").isdigit()):
            raise SystemExit(2)
        rest = [str(int(rest[0]))] if rest else ["20"]
    elif rest:
        raise SystemExit(2)
    return view, rest


def main(argv: list[str]) -> int:
    if any(arg in ("-h", "--help") for arg in argv):
        _usage(sys.stdout)
        return 0
    want_json = "--json" in argv
    try:
        view, rest = _parse(argv)
    except SystemExit as exc:
        if exc.code == 2:
            _usage(sys.stderr)
        return int(exc.code or 0)

    try:
        merged = _load()
        if merged is None:
            merged = {}
        if _is_empty(merged) and not (state.root() / "history.jsonl").exists():
            if want_json:
                print(json.dumps({"schema": 1, "note": EMPTY_HINT}, ensure_ascii=False, indent=2))
            else:
                print(EMPTY_HINT)
            return 1 if view in ("issue", "item") else 0
        if view == "summary":
            value = dict(merged)
            if _is_empty(merged):
                value["note"] = EMPTY_HINT
            return _out(value, render_summary(merged), want_json)
        if view == "slots":
            return _out(merged.get("slots") or {}, render_slots(merged), want_json)
        if view == "prs":
            return _out(merged.get("prs") or {}, render_prs(merged), want_json)
        if view == "issues":
            return _out(merged.get("issues") or {}, render_issues(merged), want_json)
        if view == "queue":
            return _out(merged.get("queue") or [], render_queue(merged), want_json)
        if view == "history":
            records = history_records(int(rest[0]))
            return _out(records, render_history(records), want_json)
        if view == "work":
            return _out(merged.get("work") or {}, render_work(merged), want_json)
        if view == "marks":
            return _out(marks_data(merged), render_marks(merged), want_json)
        if view == "backoff":
            return _out(merged.get("backoff") or {}, render_backoff(merged), want_json)
        if view == "item":
            try:
                return _out(item_data(merged, rest[0]), render_item(merged, rest[0]), want_json)
            except LookupError:
                print(f"orch_state: no work item {rest[0]} in the state", file=sys.stderr)
                return 1
        if view == "issue":
            number = int(rest[0])
            try:
                lines = render_issue(merged, number)
            except LookupError:
                print(f"orch_state: no issue #{number} in the state", file=sys.stderr)
                return 1
            return _out((merged.get("issues") or {})[str(number)], lines, want_json)
    except Unreadable as exc:
        print(f"orch_state: cannot read the state: {exc}", file=sys.stderr)
        return 6
    return 2


def _out(value, lines: list[str], want_json: bool) -> int:
    if want_json:
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str))
    else:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
