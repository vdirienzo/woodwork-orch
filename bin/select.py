#!/usr/bin/env python3
"""select.py - what is worth an agent right now, and why.

WHY: on 2026-12-01 the pool was not "18 issues": it was 11 issues with an `in progress` label
(the label lags and most have no pull request), 6 the maintainer owns, 1 without a spec, 1 that
needs a design, and 2 that collide with open pull requests on the same files. The honest answer is
usually "no new issue: work the open pull requests".

WHAT IT DECIDES, in this order
  1. if more than MAX_OPEN_PRS of our pull requests are open: **no new issue** - a queued task
     (a CodeRabbit finding, a maintainer comment) wins, because the merge queue is the bottleneck
  2. a queued task outranks a new issue when it is a finding on a PR that is still unmerged
  3. among free issues: drop the ones whose manifest cost does not fit what is left (the cap is a
     shared, depleting budget), then prefer the cheapest, then the oldest, then a `bug`
  4. nothing eligible is a real answer: exit 1 and say what is missing

USAGE
  python3 bin/select.py             # the pick, one line, and the reason
  python3 bin/select.py --list      # every candidate with its score and why it lost
  python3 bin/select.py --explain 299
  python3 bin/select.py --json
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ORCH = Path(os.environ.get("ORCH_DIR") or Path(__file__).resolve().parent.parent)
CAP = int(os.environ.get("MANIFEST_CAP", "65536"))


def _read(name: str, default):
    p = ORCH / "state" / f"{name}.json"
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"select: cannot read {p}: {exc}", file=sys.stderr)
        raise SystemExit(6) from exc


def _deps() -> dict:
    p = ORCH / "deps.json"
    if not p.exists():
        return {"blocked_by": {}, "not_work": {}, "needs_design": {}, "maintainer": {}}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"blocked_by": {}, "not_work": {}, "needs_design": {}, "maintainer": {}}


def policy() -> dict:
    p = _read("policy", {})
    return {"SLOTS": int(p.get("SLOTS", 1)),
            "MAX_OPEN_PRS": int(p.get("MAX_OPEN_PRS", os.environ.get("MAX_OPEN_PRS", 6))),
            "MANIFEST_CAP": int(p.get("MANIFEST_CAP", CAP))}


def open_ours(prs: dict) -> list[dict]:
    return [p for p in prs.values() if p.get("ours") and p.get("state") != "merged"]


def reserved_bytes(issues: dict) -> int:
    """The manifest cost already spoken for by issues in flight."""
    taken = {"claimed", "briefed", "implementing", "reviewing", "gated", "published"}
    total = 0
    for i in issues.values():
        if i.get("reads") in taken or i.get("verdict") == "taken":
            total += int(i.get("manifest_bytes") or 0)
    return total


def classify(issue: dict, deps: dict, open_numbers: set[str]) -> tuple[str, str]:
    """free | blocked | maintainer | not-work | needs-design | taken, and why."""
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
    return (issue.get("verdict") or "free"), issue.get("why") or ""


def measured_budget() -> dict | None:
    """The packed manifest the gate last measured (bin/gate.py writes state/budget.json).
    Without it the room is UNKNOWN, and unknown is not 'the whole cap is free'."""
    p = ORCH / "state" / "budget.json"
    if not p.exists():
        return None
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or "packed" not in value:
        return None
    return value


def rank(issues: dict, prs: dict, queue: list, pol: dict, deps: dict) -> dict:
    ours = open_ours(prs)
    budget = measured_budget()
    reserved = reserved_bytes(issues)
    if budget:
        room = int(budget.get("cap", pol["MANIFEST_CAP"])) - int(budget["packed"]) - reserved
        room_note = f"packed {budget['packed']} + reserved {reserved}"
    else:
        room = None
        room_note = "not measured: run bin/gate.py, or the budget is unknown"
    tasks = [t for t in queue if t.get("status") == "new"]
    ranked = []

    open_numbers = {str(k) for k in issues}
    for issue in issues.values():
        verdict, why = classify(issue, deps, open_numbers)
        entry = {"kind": "issue", "id": issue.get("number"), "verdict": verdict, "why": why,
                 "cost": int(issue.get("manifest_bytes") or 0), "score": 0, "kept": False}
        if verdict != "free":
            entry["reason"] = why or f"verdict {verdict}"
        elif room is not None and entry["cost"] > room:
            entry["reason"] = (f"costs {entry['cost']} bytes and only {room} are free: the "
                               "manifest is a shared budget")
        elif len(ours) >= pol["MAX_OPEN_PRS"]:
            entry["reason"] = (f"{len(ours)} of our pull requests are open (MAX_OPEN_PRS="
                               f"{pol['MAX_OPEN_PRS']}): finish one before starting a new issue")
        else:
            # cheapest first, oldest as a tie-break, a bug ahead of an enhancement
            labels = [l.lower() for l in issue.get("labels") or []]
            entry["score"] = (100000 - entry["cost"] // 10
                              + (50 if "bug" in labels else 0)
                              + (issue.get("number") or 0) // 1000)
            entry["kept"] = True
        ranked.append(entry)

    task_entries = []
    for t in tasks:
        entry = {"kind": "task", "id": t.get("id"), "source": t.get("kind"),
                 "pr": t.get("pr"), "issue": t.get("issue"), "kept": True,
                 "score": 1000, "reason": "a queued task outranks a new issue"}
        if t.get("pr") and not any(p.get("number") == t["pr"] for p in ours):
            entry["kept"] = False
            entry["reason"] = f"its PR #{t['pr']} is not open any more"
        task_entries.append(entry)

    kept_tasks = sorted((e for e in task_entries if e["kept"]),
                        key=lambda e: e.get("id") or "")
    kept_issues = sorted((e for e in ranked if e["kept"]), key=lambda e: -e["score"])

    pick = None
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


def explain(res: dict, number: int) -> str:
    for e in res["issues"]:
        if str(e["id"]) == str(number):
            state = "KEPT" if e["kept"] else "DROPPED"
            return (f"#{number} {state}: verdict {e['verdict']}"
                    f"{(' (' + e['reason'] + ')') if e.get('reason') else ''}")
    return f"#{number} is not in the state: run bin/adopt.py first"


def main(argv: list[str]) -> int:
    issues = _read("issues", {})
    prs = _read("prs", {})
    queue = _read("queue", [])
    deps = _deps()
    res = rank(issues, prs, queue, policy(), deps)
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
        if i + 1 >= len(argv):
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
