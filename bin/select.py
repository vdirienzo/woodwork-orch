#!/usr/bin/env python3
"""select.py - whether a NEW issue may start, which one, and why.

WHY: on 2026-12-01 the pool was not "18 issues": it was 11 issues with an `in progress` label
(the label lags and most have no pull request), 6 the maintainer owns, 1 without a spec, 1 that
needs a design, and 2 that collide with open pull requests on the same files. The honest answer is
usually "no new issue: work the open pull requests".

WHAT IT DECIDES, in this order
  1. the rule, said once: no new issue when open_ours >= MAX_OPEN_PRS (open_ours: our pull
     requests still open) - the merge queue is the bottleneck, the open ones are worked instead
  2. an issue an open work item already holds is no candidate (state/work/: one item per issue)
  3. among free issues: drop the ones whose manifest cost does not fit the room left, then prefer
     the cheapest (a `bug` counts as 500 bytes cheaper), then the oldest. The room is shared and
     depleting:
     cap - base_tip.packed - the positive delta every open item's gate measured (F71, N1; an
     over-cap measurement is reserved too); without a measured base tip, or while an open item's
     delta is null (its merge-base could not be measured), it is UNKNOWN - never 0, and never
     "the whole cap is free": an unknown room drops no issue (v1)
  4. nothing eligible is a real answer: the human forms exit 1 and say what is missing

  --write is the `select` node (F13, docs/loop-v2.md §1.3): it records state/selection.json - the
  pick (a NEW issue, or none: a task belongs to its item, which takes it itself, D-c), the room,
  open_ours, and the input versions it was computed from, captured BEFORE the reads
  (state.inputs("select")). The engine calls the selection current while those versions are the
  disk's and nobody consumed it; `work.py claim` consumes it (consumed_*, kept, never cleared), and
  the next --write replaces a consumed or stale one. The same inputs write nothing. Exit 0 whatever
  the pick.

  The human forms keep v1's output: they also name the queued task that is worth a look first -
  tasks in rules.task_order (F70: the PR pushed longest ago, then the oldest task; stale last).

USAGE
  python3 bin/select.py             # the pick, one line, and the reason
  python3 bin/select.py --list      # every candidate with its score and why it lost
  python3 bin/select.py --explain 299
  python3 bin/select.py --json
  python3 bin/select.py --write     # the node: record state/selection.json

EXIT CODES
  0 a pick (the human forms) / recorded (--write)   1 nothing eligible (the human forms)
  2 usage   6 the state could not be read or written
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import rules  # noqa: E402  task_order (F70)
import state  # noqa: E402  the one writer of state/
import work  # noqa: E402  the work records (which issues are held)

CAP = int(os.environ.get("MANIFEST_CAP", "65536"))
NO_DEPS = {"blocked_by": {}, "not_work": {}, "needs_design": {}, "maintainer": {}}


def _read(name: str, default):
    """A concept as it is on disk (no lock: a file is replaced atomically); unreadable is 6."""
    return state.read(name, default)


def _deps() -> dict:
    p = state.root() / "deps.json"
    if not p.exists():
        return dict(NO_DEPS)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return dict(NO_DEPS)


def policy(p: dict | None = None) -> dict:
    p = p if isinstance(p, dict) else (_read("policy", {}) or {})
    return {"SLOTS": int(p.get("SLOTS", 1)),
            "MAX_OPEN_PRS": int(p.get("MAX_OPEN_PRS", os.environ.get("MAX_OPEN_PRS", 6))),
            "MANIFEST_CAP": int(p.get("MANIFEST_CAP", CAP))}


def open_ours(prs: dict) -> list[dict]:
    return [p for p in prs.values() if isinstance(p, dict) and p.get("ours")
            and p.get("state") not in ("merged", "closed")]


def closed_issue_items(records: dict) -> dict[int, str]:
    """{issue number: outcome} of every work/issue-<n> record that is closed. Its key never
    changes, so `work.py claim` can never record #n again: select must not offer it (OB-10)."""
    out = {}
    for key, rec in records.items():
        if key.startswith("issue-") and isinstance(rec, dict) and rec.get("closed") \
                and key[len("issue-"):].isdigit():
            out[int(key[len("issue-"):])] = (rec.get("closed") or {}).get("outcome") or "closed"
    return out


def held(records: dict) -> dict[int, str]:
    """{issue number: the key of the open item holding it}."""
    out: dict[int, str] = {}
    for key, rec in sorted(records.items()):
        if not work.is_open(rec):
            continue
        for n in [rec.get("issue"), *(rec.get("issues") or [])]:
            if isinstance(n, int) and not isinstance(n, bool):
                out.setdefault(n, key)
    return out


def room_of(budget, pol: dict, records: dict) -> tuple[int | None, str]:
    """F71, N1: cap - base_tip.packed - sum of the positive deltas of the OPEN items."""
    tip = budget.get("base_tip") if isinstance(budget, dict) else None
    packed = tip.get("packed") if isinstance(tip, dict) else None
    if not isinstance(packed, int) or isinstance(packed, bool):
        return None, ("not measured: no base_tip in state/budget.json (bin/gate.py measures it), "
                      "so the room is unknown")
    cap = int(budget.get("cap") or pol["MANIFEST_CAP"])
    items = budget.get("items") if isinstance(budget.get("items"), dict) else {}
    reserved, counted, unknown = 0, 0, []
    for key, entry in sorted(items.items()):
        if not work.is_open(records.get(key)):
            continue  # a closed item's bytes are the base's now
        delta = entry.get("delta") if isinstance(entry, dict) else None
        if isinstance(delta, (int, float)) and not isinstance(delta, bool):
            reserved += max(0, int(delta))  # an over-cap (red) measurement is reserved too
            counted += 1
        else:
            unknown.append(key)  # a null delta: the merge-base could not be measured
    if unknown:
        return None, (f"unknown: the delta of {', '.join(unknown)} was not measured (its "
                      "merge-base), and an unknown is never 0")
    return cap - packed - reserved, (f"cap {cap} - base tip {packed} - reserved {reserved} "
                                     f"for {counted} open item(s)")


def accepted(issue: dict) -> bool:
    """The upstream contract (#353/#389, AGENTS.md/CONTRIBUTING.md/woodwork-contributing): only
    an issue the maintainer labelled `accepted` may start - he decides first."""
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name.lower() == "accepted":
            return True
    return False


def classify(issue: dict, deps: dict, open_numbers: set[str]) -> tuple[str, str]:
    """free | blocked | maintainer | not-work | needs-design | needs-triage | taken, and why."""
    n = str(issue.get("number"))
    if n in deps.get("not_work", {}):
        return "not-work", deps["not_work"][n]
    if n in deps.get("needs_design", {}):
        return "needs-design", deps["needs_design"][n]
    if n in deps.get("maintainer", {}):
        return "maintainer", deps["maintainer"][n]
    # A blocker that is no longer open (merged or closed) is satisfied: deps.json is a human
    # ruling, not a live fact (measured 2026-12-01: #360 merged and #359 stayed "blocked").
    blocked = [b for b in deps.get("blocked_by", {}).get(n, []) if str(b) in open_numbers]
    if blocked:
        return "blocked", f"waits for {', '.join('#' + str(b) for b in blocked)}"
    verdict = issue.get("verdict") or "free"
    # A free issue needs the maintainer's `accepted` label. An issue an open item already holds
    # (taken) is unaffected: the gate is about starting, not about work in flight.
    if verdict == "free" and not accepted(issue):
        return "needs-triage", "no accepted label: the maintainer decides first"
    return verdict, issue.get("why") or ""


def rank(issues: dict, prs: dict, queue: list, pol: dict, deps: dict, records: dict | None = None,
         budget=None) -> dict:
    records = records or {}
    ours = open_ours(prs)
    holders = held(records)
    dead_ends = closed_issue_items(records)
    room, room_note = room_of(budget, pol, records)
    ranked = []

    open_numbers = {str(k) for k in issues}
    for issue in issues.values():
        verdict, why = classify(issue, deps, open_numbers)
        entry = {"kind": "issue", "id": issue.get("number"), "verdict": verdict, "why": why,
                 "cost": int(issue.get("manifest_bytes") or 0), "score": 0, "kept": False}
        holder = holders.get(issue.get("number")) if isinstance(issue.get("number"), int) else None
        if verdict != "free":
            entry["reason"] = why or f"verdict {verdict}"
        elif holder:
            entry["reason"] = f"held by {holder}: one item per issue"
        elif issue.get("number") in dead_ends:
            entry["reason"] = (f"issue-{issue['number']} was closed ({dead_ends[issue['number']]}): "
                               "work.py claim cannot record it again (a new key is a spec "
                               "decision); a human decides")
        elif room is not None and entry["cost"] > room:
            entry["reason"] = (f"costs {entry['cost']} bytes and only {room} are free: the "
                               "manifest is a shared budget")
        elif len(ours) >= pol["MAX_OPEN_PRS"]:
            entry["reason"] = (f"{len(ours)} of our pull requests are open (MAX_OPEN_PRS="
                               f"{pol['MAX_OPEN_PRS']}): finish one before starting a new issue")
        else:
            # cheapest first, a bug ahead of an enhancement (v1's score); among equals the sort
            # is stable over issues.json, which adopt writes oldest first
            labels = [str(label).lower() for label in issue.get("labels") or []]
            entry["score"] = (100000 - entry["cost"] // 10
                              + (50 if "bug" in labels else 0)
                              + (issue.get("number") or 0) // 1000)
            entry["kept"] = True
        ranked.append(entry)

    pushed = {p.get("number"): p.get("pushed_at") for p in ours}
    task_entries = []
    for t in sorted((t for t in queue if isinstance(t, dict) and t.get("status") == "new"),
                    key=lambda t: rules.task_order(t, pushed.get(t.get("pr")))):
        entry = {"kind": "task", "id": t.get("id"), "source": t.get("kind"),
                 "pr": t.get("pr"), "issue": t.get("issue"), "kept": True,
                 "score": 1000, "reason": "a queued task outranks a new issue"}
        if t.get("pr") and t["pr"] not in pushed:
            entry["kept"] = False
            entry["reason"] = f"its PR #{t['pr']} is not open any more"
        task_entries.append(entry)

    kept_tasks = [e for e in task_entries if e["kept"]]
    kept_issues = sorted((e for e in ranked if e["kept"]), key=lambda e: -e["score"])

    if len(ours) >= pol["MAX_OPEN_PRS"]:
        reason = (f"{len(ours)} of our pull requests are open (MAX_OPEN_PRS="
                  f"{pol['MAX_OPEN_PRS']}): the merge queue is the bottleneck")
        if kept_tasks:
            pick = kept_tasks[0]
            pick["reason"] = reason + "; this task is on one of them"
        else:
            pick = {"kind": "none", "reason": reason + "; and the queue is empty"}
    elif kept_tasks:
        pick = kept_tasks[0]
    elif kept_issues:
        pick = kept_issues[0]
    else:
        pick = {"kind": "none", "reason": "no free issue and an empty queue: the pool is the "
                                          "filter, not the repo (docs/known-limits.md)"}
    return {"pick": pick, "issues": ranked, "tasks": task_entries, "room": room,
            "room_note": room_note, "open_ours": len(ours), "policy": pol}


def issue_pick(res: dict) -> dict:
    """The node's pick: a NEW issue or none, never a task (D-c)."""
    pol = res["policy"]
    if res["open_ours"] >= pol["MAX_OPEN_PRS"]:
        return {"kind": "none", "reason": f"{res['open_ours']} of our pull requests are open "
                                          f"(MAX_OPEN_PRS={pol['MAX_OPEN_PRS']})"}
    kept = sorted((e for e in res["issues"] if e["kept"]), key=lambda e: -e["score"])
    if not kept:
        return {"kind": "none", "reason": "no free issue: the pool is the filter, not the repo "
                                          "(docs/known-limits.md)"}
    best = kept[0]
    return {"kind": "issue", "issue": best["id"], "cost": best["cost"],
            "reason": f"the cheapest free issue ({best['cost']} bytes)"
                      + (f"; room {res['room']}" if res["room"] is not None else
                         "; the room is unknown")}


def load() -> dict:
    return {"issues": _read("issues", {}) or {}, "prs": _read("prs", {}) or {},
            "queue": _read("queue", []) or [], "policy": policy(), "deps": _deps(),
            "records": work.read_records(work.DryTx()), "budget": _read("budget", None)}


def compute(data: dict) -> dict:
    return rank(data["issues"], data["prs"], data["queue"], data["policy"], data["deps"],
                data["records"], data["budget"])


def write_selection() -> int:
    seen = state.inputs("select")  # BEFORE the reads: a run can only over-trigger (§1.5)
    res = compute(load())
    pick = issue_pick(res)
    selection = {"schema": 1, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "inputs": seen, "pick": pick, "open_ours": res["open_ours"], "room": res["room"],
                 "consumed_at": None, "consumed_by": None, "consumed_note": None}

    def fn(old):
        if isinstance(old, dict) and old.get("schema") == 1 and old.get("consumed_at") is None \
                and all(old.get(k) == selection[k] for k in ("inputs", "pick", "open_ours", "room")):
            return state.UNCHANGED  # the same inputs, the same answer: nothing to write
        return selection

    state.update("selection", fn, "select", None, pick=pick["kind"], issue=pick.get("issue"))
    print(f"selection: {pick['kind']}" + (f" #{pick['issue']}" if pick.get("issue") else "")
          + f" - {pick['reason']}")
    return 0


def explain(res: dict, number: int) -> str:
    for e in res["issues"]:
        if str(e["id"]) == str(number):
            verdict = "KEPT" if e["kept"] else "DROPPED"
            return (f"#{number} {verdict}: verdict {e['verdict']}"
                    f"{(' (' + e['reason'] + ')') if e.get('reason') else ''}")
    return f"#{number} is not in the state: run bin/adopt.py first"


def main(argv: list[str]) -> int:
    if any(a in ("-h", "--help") for a in argv):
        print(__doc__)
        return 0
    if "--write" in argv:
        return write_selection()
    res = compute(load())
    if "--json" in argv:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["pick"]["kind"] != "none" else 1
    if "--list" in argv:
        for e in sorted(res["issues"], key=lambda e: (e["kept"], e["score"]), reverse=True):
            mark = "KEEP" if e["kept"] else "    "
            print(f"{mark} #{e['id']:<5} {e['verdict']:<12} {e['cost']:>5} B  {e.get('reason','')}")
        for e in res["tasks"]:
            mark = "KEEP" if e["kept"] else "    "
            print(f"{mark} task {e['id']:<14} pr {e['pr']}  {e.get('reason','')}")
        room = res["room"] if res["room"] is not None else "unknown"
        print(f"room {room} bytes ({res['room_note']}), {res['open_ours']} of ours open")
        return 0
    if "--explain" in argv:
        i = argv.index("--explain")
        if i + 1 >= len(argv) or not argv[i + 1].isdigit():
            return 2
        print(explain(res, int(argv[i + 1])))
        return 0
    pick = res["pick"]
    if pick["kind"] == "none":
        print(f"NONE: {pick['reason']}")
        return 1
    if pick["kind"] == "issue":
        print(f"ISSUE #{pick['id']}: {pick.get('reason') or pick.get('why')}")
    else:
        print(f"TASK {pick['id']}: {pick.get('reason') or pick.get('why')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
