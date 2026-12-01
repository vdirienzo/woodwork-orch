#!/usr/bin/env python3
"""workflow.py - the declared graph: validate it, and say which node is eligible now.

WHY: the other orchestrator's real defect was not "no framework": it was that the flow lived in
49 scripts and in the head of whoever ran it, so nobody could answer "what is next" or "where did
this get stuck". The declaration is the deliverable (docs/plan.md).

WHAT: workflow.json names the nodes, what each reads and writes, its preconditions and what to do
on failure; the edges carry the condition of the jump. This script validates that declaration and,
against the state on disk, prints the one node that is eligible now and why.

USAGE
  python3 bin/workflow.py --validate       # the graph is a graph; exit 1 if not
  python3 bin/workflow.py --signals        # the vocabulary
  python3 bin/workflow.py --next           # the eligible node, or why there is none
  python3 bin/workflow.py --node implement # one node, in full
  python3 bin/workflow.py --graph          # the edges, as text

EXIT CODES
  0 an eligible node (or a valid graph)   1 not valid, or nothing eligible
  2 usage                                 6 the state could not be read
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORCH = Path(os.environ.get("ORCH_DIR") or HERE.parent)
GRAPH = ORCH / "workflow.json"
REQUIRED = ("version", "senales", "nodos", "flujo", "estado")


def load(path: Path = GRAPH) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"workflow: cannot read {path}: {exc}", file=sys.stderr)
        raise SystemExit(6) from exc


def used_signals(g: dict) -> dict[str, list[str]]:
    """Every signal a node or an edge mentions, with where it was mentioned."""
    used: dict[str, list[str]] = {}
    for n in g.get("nodos", []):
        for s in n.get("precondiciones", []) or []:
            used.setdefault(s, []).append(f"nodo {n.get('id')} precondicion")
        for s in ("cuando",):
            for x in n.get(s, []) or []:
                used.setdefault(x, []).append(f"nodo {n.get('id')} {s}")
    for e in g.get("flujo", {}).get("aristas", []):
        for s in (e.get("si"), e.get("si_no")):
            if s:
                used.setdefault(s, []).append(f"arista {e.get('de')}->{e.get('a')}")
    return used


def validate(g: dict, orch: Path = ORCH) -> list[str]:
    """Every error found. An empty list means the declaration holds."""
    errs: list[str] = []
    for key in REQUIRED:
        if key not in g:
            errs.append(f"missing top-level key '{key}'")
    if errs:
        return errs
    ids = [n.get("id") for n in g["nodos"]]
    if len(ids) != len(set(ids)):
        errs.append("duplicate node id")
    for n in g["nodos"]:
        if not n.get("id"):
            errs.append("a node has no id")
            continue
        if n.get("kind") not in ("script", "agent"):
            errs.append(f"{n['id']}: kind must be script or agent")
        if n.get("kind") == "script":
            if not n.get("script"):
                errs.append(f"{n['id']}: a script node needs a script")
            elif n.get("implemented") and not (orch / n["script"]).exists():
                errs.append(f"{n['id']}: {n['script']} does not exist")
        for f in ("precondiciones", "reads", "writes"):
            if f not in n:
                errs.append(f"{n['id']}: missing '{f}'")
        if "si_falla" not in n:
            errs.append(f"{n['id']}: missing 'si_falla'")
    order = g["flujo"].get("orden", [])
    if sorted(order) != sorted(ids):
        errs.append("flujo.orden and nodos disagree: "
                    f"only in order {sorted(set(order) - set(ids))}, "
                    f"only in nodes {sorted(set(ids) - set(order))}")
    known = set(g.get("senales", []))
    for sig, where in used_signals(g).items():
        if sig not in known:
            errs.append(f"signal '{sig}' is used ({where[0]}) but not declared")
    for e in g["flujo"].get("aristas", []):
        if e.get("de") not in ids:
            errs.append(f"edge from unknown node '{e.get('de')}'")
        if e.get("a") not in ids:
            errs.append(f"edge to unknown node '{e.get('a')}'")
    # every node must be reachable from the first node of the order
    if order:
        edges: dict[str, set[str]] = {}
        for e in g["flujo"].get("aristas", []):
            edges.setdefault(e.get("de"), set()).add(e.get("a"))
        seen, stack = set(), [order[0]]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(edges.get(cur, ()))
        unreachable = sorted(ids_set - seen) if (ids_set := set(ids)) else []
        if unreachable:
            errs.append(f"nodes unreachable from {order[0]}: {unreachable}")
    crons = orch / "bin" / "crons.txt"
    if crons.exists():
        register = _register(crons)
        for n in g["nodos"]:
            job = n.get("cron_job")
            if job and job not in register:
                errs.append(f"{n['id']}: cron job '{job}' is not in bin/crons.txt")
    return errs


def _register(path: Path) -> set[str]:
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if parts:
            names.add(parts[0])
    return names


# --- the signals, evaluated against the state on disk ----------------------------------------

LIVE = ("preparing", "working", "reviewing", "gating", "publishing", "closing")


def _now() -> float:
    return time.time()


def _age_min(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (_now() - when.timestamp()) / 60.0


def _read(name: str, default):
    p = ORCH / "state" / f"{name}.json"
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print(f"workflow: cannot read {p}", file=sys.stderr)
        raise SystemExit(6) from exc


def _last_action(name: str) -> float | None:
    p = ORCH / "history.jsonl"
    if not p.exists():
        return None
    newest = None
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("action") == name:
            newest = _age_min(rec.get("ts"))
    return newest


def _staler_than_state(snap_age: float | None) -> bool:
    """True when the snapshot was fetched after state.json was rebuilt: adopt must run again."""
    p = ORCH / "state.json"
    if snap_age is None or not p.exists():
        return False
    try:
        rebuilt = json.loads(p.read_text(encoding="utf-8")).get("rebuilt_at")
    except (OSError, json.JSONDecodeError):
        return True
    rebuilt_age = _age_min(rebuilt)
    return rebuilt_age is None or snap_age < rebuilt_age


def _staler_than_action(snap_age: float | None, action: str) -> bool:
    if snap_age is None:
        return False
    last = _last_action(action)
    return last is None or snap_age < last


def _slots() -> dict:
    d = ORCH / "state" / "slots"
    out = {}
    if d.is_dir():
        for p in d.glob("*.json"):
            try:
                out[p.stem] = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                out[p.stem] = {"state": "unreadable"}
    return out


def evaluate(name: str) -> tuple[bool | None, str]:
    """(True|False|None, why). None means 'this signal cannot be evaluated yet' — and an
    unevaluable precondition never makes a node eligible."""
    snap_age = _age_min(_read("snapshot", {}).get("fetched_at"))
    max_age = int(os.environ.get("SNAPSHOT_MAX_AGE_MIN", "15"))
    slots = _slots()
    queue = _read("queue", [])
    issues = _read("issues", {})
    prs = _read("prs", {})
    answers = _read("answers", {})
    policy = _read("policy", {})

    def any_slot(field: str, value) -> bool:
        return any(s.get(field) == value for s in slots.values())

    table = {
        "paused": (lambda: (ORCH / "locks" / "loop-paused").exists(), "locks/loop-paused"),
        "snapshot_stale": (lambda: snap_age is None or snap_age > max_age,
                           f"snapshot {snap_age if snap_age is None else round(snap_age)} min old"),
        "snapshot_fresh_or_forced": (lambda: snap_age is not None and snap_age <= max_age,
                                     "a snapshot younger than SNAPSHOT_MAX_AGE_MIN"),
        "tasks_new": (lambda: any(t.get("status") == "new" for t in queue),
                      f"{sum(1 for t in queue if t.get('status') == 'new')} new task(s)"),
        "issues_free": (lambda: any(i.get("verdict") == "free" for i in issues.values()),
                        "an issue classified free"),
        # `waiting` is a parked issue, not an agent: it must not eat the slot (contracts §5).
        "slot_idle": (lambda: sum(1 for s in slots.values()
                                  if s.get("state") in LIVE) < int(policy.get("SLOTS", 1)),
                      f"{policy.get('SLOTS', 1)} slot(s) allowed"),
        "question_answered": (lambda: any(v.get("answer") for v in answers.values()),
                              "a parked question has an answer"),
        "pr_open_ours": (lambda: any(p.get("ours") and p.get("state") != "merged"
                                     for p in prs.values()), "one of our PRs is open"),
        "pr_merged": (lambda: any(p.get("merged") for p in prs.values()),
                      "a tracked PR is merged"),
        "state_stale": (lambda: _staler_than_state(snap_age), "the snapshot is newer than state/"),
        "triage_stale": (lambda: _staler_than_action(snap_age, "triage"),
                         "the snapshot is newer than the last triage"),
        "behind_develop": (lambda: any_slot("behind", True), "a slot is behind develop"),
        "review_red": (lambda: any_slot("review", "red"), "a slot's review is red"),
        "review_green": (lambda: any_slot("review", "green"), "a slot's review is green"),
        "gate_red": (lambda: any_slot("gate", "red"), "a slot's fast gate is red"),
        "gate_green": (lambda: any_slot("gate", "green"), "a slot's fast gate is green"),
        "gate_unknown": (lambda: any_slot("gate", "unknown"), "a slot's gate could not run"),
        "e2e_green": (lambda: any_slot("e2e", "green"), "a slot's e2e is green"),
        "claim_ours": (lambda: any_slot("claim", "ours"), "a slot holds a claim of ours"),
        "issue_briefed": (lambda: any_slot("briefed", True), "a slot has its brief"),
        "branch_pushed": (lambda: any_slot("pushed", True), "a slot pushed its branch"),
        "slot_working": (lambda: any_slot("state", "working"), "a slot is working"),
        "tree_matches_review": (lambda: any_slot("tree_matches_review", True),
                                "the tree equals the reviewed sha"),
        "e2e_gate_enabled": (lambda: policy.get("E2E_GATE", "before-publish") != "never",
                            "policy E2E_GATE"),
        "blocked_on_a_human": (lambda: any(not v.get("answer") for v in answers.values()),
                               "a parked question has no answer"),
    }
    if name not in table:
        return None, f"signal '{name}' has no evaluator yet"
    fn, why = table[name]
    try:
        return bool(fn()), why
    except SystemExit:
        raise
    except Exception as exc:  # a signal that cannot be computed is unknown, never false
        return None, f"evaluating {name}: {exc}"


def next_node(g: dict) -> tuple[dict | None, list[tuple[str, bool | None, str]]]:
    seen = []
    for node_id in g["flujo"]["orden"]:
        node = next(n for n in g["nodos"] if n["id"] == node_id)
        results = [(s, *evaluate(s)) for s in node.get("precondiciones", [])]
        seen.append((node_id, all(r[1] is True for r in results),
                     "; ".join(f"{s}={v}" for s, v, _ in results) or "no precondition"))
        if all(r[1] is True for r in results):
            return node, seen
    return None, seen


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    g = load()
    if argv[0] == "--validate":
        errs = validate(g)
        for e in errs:
            print(f"ERROR {e}")
        if errs:
            return 1
        print(f"OK {len(g['nodos'])} nodes, {len(g['flujo'].get('aristas', []))} edges, "
              f"{len(g['senales'])} signals")
        return 0
    if argv[0] == "--signals":
        for s in g["senales"]:
            print(s)
        return 0
    if argv[0] == "--graph":
        for e in g["flujo"].get("aristas", []):
            cond = e.get("si") or ""
            alt = f" | else {e['si_no']}" if e.get("si_no") else ""
            print(f"{e['de']:>10} -> {e['a']:<10} if {cond}{alt}")
        return 0
    if argv[0] == "--node":
        if len(argv) < 2:
            return 2
        node = next((n for n in g["nodos"] if n["id"] == argv[1]), None)
        if not node:
            print(f"no node '{argv[1]}'", file=sys.stderr)
            return 1
        print(json.dumps(node, ensure_ascii=False, indent=2))
        return 0
    if argv[0] == "--next":
        errs = validate(g)
        if errs:
            for e in errs:
                print(f"ERROR {e}", file=sys.stderr)
            print("the graph is not valid: refusing to propose a node", file=sys.stderr)
            return 1
        node, seen = next_node(g)
        if node is None:
            for node_id, ok, why in seen:
                print(f"  - {node_id:<12} {why}")
            print("NOTHING ELIGIBLE")
            return 1
        if not node.get("implemented"):
            print(f"ELIGIBLE BUT NOT IMPLEMENTED: {node['id']} — {why_of(node)}")
            return 1
        print(f"{node['id']}\t{node.get('script') or 'agent'}\t{why_of(node)}")
        return 0
    print(__doc__)
    return 2


def why_of(node: dict) -> str:
    return node.get("titulo", "")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
