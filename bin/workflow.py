#!/usr/bin/env python3
"""workflow.py - the engine: the declared graph, and which node runs next for which work item.

WHY: v1's engine never made progress. Its staleness signals compared clocks that every write
refreshes, or scanned the history for lines a no-op run never writes, so adopt was never due after
a snapshot and triage was due forever (F11, F12); it walked a fixed order and ignored its own edges
(F16) and the pause marker (F15); eight signals read slot fields nobody writes (F17), and "any
slot" aggregates let publish combine the verdicts of three slots (F18); an unreadable state file
was a NameError (F10), and exit 1 meant three different things (F59). v2 decides the way a
Kubernetes controller reconciles: a pure function of ONE consistent read of the state (a View),
per work item, along that item's edges, with watermarks compared by equality (observedGeneration),
three-valued signals (an unknown never makes a node eligible and never routes an item), and an
outcome already recorded advances the item instead of running the node again (I8, Temporal).

WHAT (docs/loop-v2.md §4, §5)
  load_graph, validate     workflow.json v2, defaults applied, and the 17 checks of §5.9 (F50,
                           F17, F54, B4; check 17 the node contract, v2.3); every error is
                           "check <n>: ...", a wrong-typed field too (m-4)
  View.load                one state.read_many, one read of the pause marker and of deps.json,
                           one stat per brief / PR-body path, one /proc identity per lease and
                           running marker: everything a decision reads, read once (F58, F73);
                           a work record or a slot file whose shape it cannot use is unreadable
                           (M-8), skipped per item and listed in the document's "malformed"
  evaluate, EVALUATORS     the 54 graph signals of §4.2, three-valued (Kleene), memoized per View
  hecho, consider          a node's outcome is recorded / whether a node runs for a subject now
  decide, decide_for       §5.4: the global nodes of the lane in file order, then the items by
                           priority: W:next first (B1), busy (B5), parked, the first edge that
                           holds, the target's gates, the stall rule (B7); log=True appends one
                           `decide` history line (F74) whose `at` is the decision's clock (m-11)
  render_args              the argv the runner executes, exactly (§5.5, C5)

  The graph is $ORCH_DIR/workflow.json, or the repo's own when ORCH_DIR holds none (a test's
  temporary ORCH_DIR). Its relative paths - scripts, prompts, lane wrappers, bin/crons.txt - are
  resolved against the directory that holds it, so in production they are under ORCH_DIR; the
  runtime paths ({brief}, {pr_body}, {target_dir}) are always under ORCH_DIR.

  The read-only verbs (--next, --eval, --explain) read through state.read_many, which takes the
  shared lock - creating locks/state.lock when it is missing - and replays a pending journal (a
  crashed writer's transaction) before it reads: the only write they can cause (m-3, §2).

USAGE
  python3 bin/workflow.py --validate
  python3 bin/workflow.py --signals [--json]
  python3 bin/workflow.py --graph
  python3 bin/workflow.py --node <id>
  python3 bin/workflow.py --next [--lane observe|work|heavy] [--json] [--now ISO] [--log]
  python3 bin/workflow.py --explain <key> [--lane L] [--now ISO]
  python3 bin/workflow.py --eval <signal> [--subject <key>] [--now ISO]

EXIT CODES
  --next                   0 it evaluated (the node may be null)   1 the graph is invalid
                           2 usage   6 the state could not be read
  --validate               0 valid   1 invalid (every error printed)   2 usage
                           6 workflow.json, bin/crons.txt or a prompt cannot be read (m-8)
  --explain --eval --node  0 printed   1 unknown key, signal or node   2 usage   6 unreadable
  --signals --graph        0 printed   6 workflow.json cannot be read
"""
from __future__ import annotations

import argparse
import calendar
import contextlib
import copy
import json
import os
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import lease  # noqa: E402  identities and expiry of the leases (read once, at load)
import rules  # noqa: E402  the pure rules several owners share
import state  # noqa: E402  the one reader of state/ (read_many)

ISO = "%Y-%m-%dT%H:%M:%SZ"
LANES = ("observe", "work", "heavy")   # the order --next tries them in without --lane

# --------------------------------------------------------------------------- the schema (§4.1)

TOP_KEYS = ("version", "name", "description", "carriles", "escritores", "defaults", "senales",
            "nodos", "aristas")
NODE_FIELDS = ("id", "titulo", "kind", "script", "prompt", "args", "ambito", "carril", "efecto",
               "precondiciones", "hecho_si", "recursos", "requiere", "timeout_s", "si_falla",
               "reintentos_max", "si_falla_tras_reintentos", "si_6", "max_rondas",
               "inicia_ronda", "modo", "manual", "implemented", "entrada", "terminal", "lee",
               "escribe")
SIGNAL_FIELDS = ("id", "ambito", "lee", "escrito_por", "doc", "niega")
EDGE_FIELDS = ("id", "de", "a", "si", "si_todas", "si_no", "excepto", "doc")
LANE_FIELDS = ("script", "cron", "doc")
KINDS = ("script", "agent", "reposo")
AMBITOS = ("global", "item")
EFECTOS = ("observa", "local", "agente", "publica")
SI_FALLA = ("retry", "escalate")
BACKOFFS = ("node", "github", "provider")
MODOS = ("auto", "manual")
RECURSOS = ("slot", "heavy", "github")
WRITERS = ("runner", "humano")
AGENT_SCRIPT = "bin/agent_run.py"
CRONS = "bin/crons.txt"
HEAVY = "heavy"
CLAIM = "claim"   # the global node whose subject is the selection's issue (§5.3)
PLACEHOLDERS = frozenset({
    "key", "node", "worktree", "branch", "pr", "issue", "title", "sha", "sha7", "tree", "visit",
    "run_visit", "round", "fork_head", "gated_sha", "fork_expect", "brief", "prompt", "pr_body",
    "model", "turn_timeout_s", "nudges", "target_dir", "base_ref", "question", "question_source",
    "lease"})
NODE_ID = re.compile(r"^[a-z][a-z0-9-]*$")
PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_]+)\}")
TOKEN = re.compile(r"\{([^{}]*)\}")   # any {…} token: each one must be a §5.5 placeholder (m-10)
# §4.4's edge ids (m-10): the decide line, --explain and the runner's W:next name them
EDGE_IDS = frozenset([f"E{n}" for n in range(1, 38)] + ["E20b", "E20c", "E25b", "E25c"])

# --------------------------------------------------------------------- the engine's rules (§5.4)

# Preconditions only a human can make true again: False past STALL_AFTER_S escalates (B7, B3);
# so does one that stays None at a node that is not at rest (m-1: "could not measure").
HUMAN_ONLY = ("tree_clean", "head_in_sync", "worktree_present", "pr_body_present",
              "fork_expect_known", "fork_unmoved", "fix_in_worktree")
# The parks the loop itself ends (M6; REG-3 added capacity, a capacity wait's escalation woken
# when the capacity is free): rules.MACHINE_WAKES, asked through rules.human_parked.
MACHINE_WAKES = rules.MACHINE_WAKES
# Not graph signals (cut O2): constants of this file, each named in the skip reason it causes.
ENGINE_GATES = ("paused", "paused_freeze", "github_backoff", "slot_free", "manual_free",
                "item_busy", "item_parked", "node_backoff", "provider_cooling",
                "rounds_exhausted", "stalled")
# What each gate reads, in the grammar of a signal's lee: check 7 proves a declared writer writes
# it (F17), as for the graph's signals. The stall clock restarts at stall_from (v2.2, note 5).
GATE_READS = {
    "paused": ("locks/loop-paused:exists",),
    "paused_freeze": ("locks/loop-paused:mode",),
    "github_backoff": ("state/backoff.json:github",),
    "slot_free": ("state/slots/<n>.json:{schema,state,lease}", "state/policy.json:SLOTS"),
    "manual_free": ("state/queue.json:{id,kind,status,node,subject,visit}",
                    "state/work/<key>.json:{visit,closed}", "state/policy.json:MANUAL_SLOTS"),
    "item_busy": ("state/slots/<n>.json:{schema,state,holder}", "state/work/<key>.json:running",
                  "state/results/<lease>.json:{subject,consumed_at}"),
    "item_parked": ("state/work/<key>.json:parked", "state/answers.json:*",
                    "state/backoff.json:*", "state/queue.json:{id,kind,status,node,subject,visit}",
                    "state/slots/<n>.json:{schema,state,lease}",
                    "state/policy.json:{MANUAL_SLOTS,SLOTS}"),
    "node_backoff": ("state/backoff.json:*", "state/attempts.json:*"),
    "provider_cooling": ("state/backoff.json:*", "state/policy.json:PROVIDER_MANUAL_AFTER"),
    "rounds_exhausted": ("state/work/<key>.json:{rondas,round,rounds_base}",),
    "stalled": ("state/work/<key>.json:{node_since,stall_from,stall_visit,visit}",
                "state/policy.json:STALL_AFTER_S"),
}
LIVE = ("leased", "draining")
OPEN_TASK = ("new", "taken")
BLOCKED = frozenset({"BLOCKED", "NEEDS_CONTEXT"})
RUNS = ("run", "spawn", "manual")
POLICY = {key: (kind, default) for key, kind, default in rules.POLICY_KEYS}


class Unreadable(Exception):
    """Exit 6: the state or the graph file could not be read. Never a decision on a guess."""

    code = 6

    def __init__(self, errors):
        self.errors = [errors] if isinstance(errors, str) else [str(e) for e in errors]
        super().__init__("; ".join(self.errors))


class InvalidGraph(Exception):
    """Exit 1: workflow.json is not a valid v2 graph; nothing is decided from it."""

    code = 1

    def __init__(self, errors):
        self.errors = [errors] if isinstance(errors, str) else [str(e) for e in errors]
        super().__init__("; ".join(self.errors))


# --------------------------------------------------------------------------- small helpers

def _epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(text, ISO)))
    except ValueError:
        return None


def _iso(t: float) -> str:
    return time.strftime(ISO, time.gmtime(t))


def _isint(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _intv(value) -> int | None:
    if _isint(value):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def _strs(value) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _s7(sha) -> str:
    return sha[:7] if isinstance(sha, str) and sha else "?"


def _word(value) -> str:
    return "True" if value is True else "False" if value is False else "None"


def and3(*values):
    """Kleene's AND: False dominates, then unknown."""
    if any(v is False for v in values):
        return False
    if any(v is None for v in values):
        return None
    return True


def or3(*values):
    """Kleene's OR: True dominates, then unknown."""
    if any(v is True for v in values):
        return True
    if any(v is None for v in values):
        return None
    return False


def not3(value):
    return None if value is None else not value


# --------------------------------------------------------------------------- the graph

def graph_path() -> Path:
    own = state.root() / "workflow.json"
    return own if own.exists() else CODE / "workflow.json"


def _with_defaults(node: dict, defaults: dict) -> dict:
    """defaults fills every field a node omits; recursos and si_6 are merged key by key."""
    eff = copy.deepcopy(defaults)
    eff.update(copy.deepcopy(node))
    for key in ("recursos", "si_6"):
        if isinstance(defaults.get(key), dict) and isinstance(node.get(key), dict):
            eff[key] = {**copy.deepcopy(defaults[key]), **copy.deepcopy(node[key])}
    return eff


def load_graph(path=None) -> dict:
    """The graph as written, with defaults applied to every node. Unreadable (exit 6) when the
    file cannot be read or parsed; validate() says whether it is a valid graph. A key written
    twice in one object is recorded for check 2: JSON keeps the last one silently (m-10)."""
    path = Path(path) if path is not None else graph_path()
    dups: list[str] = []

    def pairs(items):
        seen, twice = {}, []
        for k, v in items:
            if k in seen:
                twice.append(k)
            seen[k] = v
        for k in twice:
            where = f" in the object of id {seen['id']!r}" \
                if isinstance(seen.get("id"), str) else ""
            dups.append(f"'{k}'{where}")
        return seen

    try:
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise Unreadable(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise InvalidGraph([f"check 1: {path} is not a JSON object"])
    graph = copy.deepcopy(raw)
    graph["_dups"] = dups
    defaults = raw.get("defaults") if isinstance(raw.get("defaults"), dict) else {}
    if isinstance(raw.get("nodos"), list):
        graph["nodos"] = [_with_defaults(n, defaults) if isinstance(n, dict) else n
                          for n in raw["nodos"]]
    graph["_path"], graph["_base"] = str(path), str(path.parent)
    return graph


def _ix(graph: dict) -> dict:
    """The lookups a decision uses, built once per (validated) graph object."""
    ix = graph.get("_ix")
    if ix is None:
        by_from: dict[str, list] = {}
        for e in graph["aristas"]:
            if e["de"] != "*":
                by_from.setdefault(e["de"], []).append(e)
        ix = {"nodes": {n["id"]: n for n in graph["nodos"]},
              "signals": {s["id"]: s for s in graph["senales"]},
              "order": [n["id"] for n in graph["nodos"]],
              "star": [e for e in graph["aristas"] if e["de"] == "*"],
              "from": by_from,
              "lanes": [lane for lane in LANES if lane in graph["carriles"]]
              + [lane for lane in graph["carriles"] if lane not in LANES]}
        graph["_ix"] = ix
    return ix


_GRAPHS: dict = {}


def _validated_graph(path=None) -> dict:
    """Loaded and validated once per process and per file identity (a stat per call)."""
    path = Path(path) if path is not None else graph_path()
    try:
        st = path.stat()
    except OSError as exc:
        raise Unreadable(f"cannot read {path}: {exc}") from exc
    key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
    graph = _GRAPHS.get(key)
    if graph is None:
        graph = load_graph(path)
        errors = validate(graph)
        if errors:
            raise InvalidGraph(errors)
        _ix(graph)
        if len(_GRAPHS) > 32:
            _GRAPHS.clear()
        _GRAPHS[key] = graph
    return graph


# --------------------------------------------------------------------------- validation (§5.9)

# The node contract (§5.9, check 17; v2.3 M-7, M-5, m-12): what each node of the catalog must be.
# kind, efecto, carril, script, requiere and the recursos that are true are pinned exactly; "pre"
# is a floor of preconditions; the other keys are contract columns. An agent's prompt is pinned.
_AGENT = "bin/agent_run.py"
CONTRACT = {
    "snapshot": {"kind": "script", "efecto": "observa", "carril": "observe",
                 "script": "bin/snapshot.py", "recursos": {"github"}, "args": ["--refresh"]},
    "adopt": {"kind": "script", "efecto": "observa", "carril": "observe", "script": "bin/adopt.py",
              "recursos": {"github"}, "pre": {"snapshot_present"}},
    "triage": {"kind": "script", "efecto": "observa", "carril": "observe",
               "script": "bin/triage.py", "pre": {"snapshot_recent"}},
    "select": {"kind": "script", "efecto": "observa", "carril": "observe",
               "script": "bin/select.py", "args": ["--write"], "pre": {"adopt_current"}},
    "claim": {"kind": "script", "modo": "manual", "efecto": "publica", "carril": "work",
              "script": None, "recursos": {"github"}, "manual": True},
    "claimed": {"kind": "reposo", "efecto": "observa", "carril": "work", "script": None,
                "entrada": True},
    "waiting": {"kind": "reposo", "efecto": "observa", "carril": "work", "script": None,
                "entrada": True},
    "take": {"kind": "script", "efecto": "local", "carril": "work", "script": "bin/task.py",
             "pre": {"tasks_ready", "triage_current", "worktree_present", "fork_expect_known",
                     "head_in_sync", "fork_unmoved", "round_capacity"}, "inicia_ronda": True,
             "max_rondas": True},
    "brief": {"kind": "script", "efecto": "local", "carril": "work", "script": "bin/brief.py",
              "pre": {"worktree_present"}},
    "fix": {"kind": "agent", "modo": "auto", "efecto": "agente", "carril": "work",
            "script": _AGENT, "prompt": "prompts/fix.md", "requiere": ["MODEL_FIX"],
            "recursos": {"slot"}, "pre": {"round_open", "worktree_present", "tree_clean"}},
    "implement": {"kind": "agent", "modo": "manual", "efecto": "agente", "carril": "work",
                  "script": _AGENT, "prompt": "prompts/implement.md",
                  "requiere": ["MODEL_IMPLEMENT"], "recursos": {"slot"},
                  "pre": {"worktree_present", "tree_clean"}},
    "review": {"kind": "agent", "modo": "manual", "efecto": "agente", "carril": "work",
               "script": _AGENT, "prompt": "prompts/review.md", "requiere": ["MODEL_REVIEW"],
               "recursos": {"slot"}, "pre": {"worktree_present", "tree_clean"}},
    "gate": {"kind": "script", "efecto": "local", "carril": "work", "script": "bin/gate.py",
             "recursos": {"github"}, "pre": {"worktree_present", "tree_clean"},
             "max_rondas": True},
    "gate-e2e": {"kind": "script", "efecto": "local", "carril": "heavy",
                 "script": "bin/gate_e2e.py", "recursos": {"heavy"},
                 "pre": {"fast_green", "worktree_present", "tree_clean"}, "max_rondas": True},
    "rebase": {"kind": "script", "modo": "manual", "efecto": "local", "carril": "work",
               "script": None, "pre": {"worktree_present", "fix_in_worktree", "fork_expect_known",
                                       "fork_unmoved"}, "max_rondas": True},
    "publish": {"kind": "script", "efecto": "publica", "carril": "work",
                "script": "bin/publish.py", "recursos": {"github"},
                "pre": {"fast_green", "e2e_ok", "pr_body_present", "tree_clean",
                        "fork_expect_known"}, "pair": True, "si_falla": "escalate",
                "reintentos_max": 0, "hecho_si": ["published_current"]},
    "publish-update": {"kind": "script", "efecto": "publica", "carril": "work",
                       "script": "bin/publish.py", "recursos": {"github"},
                       "pre": {"fast_green", "e2e_ok", "pr_open", "tree_clean",
                               "fix_in_worktree", "fork_expect_known"}, "pair": True,
                       "si_falla": "escalate",
                       "reintentos_max": 0, "hecho_si": ["published_current"]},
    "reply": {"kind": "script", "efecto": "publica", "carril": "work", "script": "bin/reply.py",
              "recursos": {"github"}, "pre": {"round_open"}},
    "done": {"kind": "script", "efecto": "observa", "carril": "work", "script": "bin/task.py",
             "pre": {"round_open"}},
    "ask": {"kind": "script", "modo": "manual", "efecto": "publica", "carril": "work",
            "script": None, "manual": True},
    "close": {"kind": "script", "efecto": "publica", "carril": "work", "script": "bin/close.py",
              "recursos": {"github"}, "terminal": True},
}
# The node ids this file (and the runner's lanes) name in code (m-12): they must exist.
ENGINE_NODES = ("claim", "fix", "take", "waiting", "claimed", "close", "ask", "gate", "gate-e2e",
                "publish", "publish-update", "reply", "done")
# Edge contracts (QA round 2a, M-7's "survives" rows on edges, M-3): what an edge into these
# targets must test - (literals that must be in si/si_todas, literals that must be in si_no).
EDGE_CONTRACT = {
    "publish": (set(), {"pr_published", "rebase_required", "round_open"}),
    "publish-update": ({"pr_published"}, {"rebase_required"}),
    "gate-e2e": (set(), {"rebase_required"}),
    "implement": (set(), {"round_open", "pr_published"}),
}
# brief from these nodes is either the fix-round lane (round_open required) or the new-issue lane
# (round_open and pr_published excluded): never both, never neither (M-3).
LANE_SPLIT_INTO_BRIEF = ("gate", "gate-e2e", "ask")
# NR-8 (QA's final pass): check 17 pins EVERY edge as §4.4 writes it - (de, a, si, si_todas,
# si_no, excepto). The graph is declared in the spec: changing an edge means changing both.
PINNED_EDGES = {
    "E1": ("*", "close", "item_gone", set(), set(), {"close"}),
    "E2": ("*", "ask", "draft_idle", set(), set(), {"ask", "close"}),
    "E3": ("*", "brief", "issue_body_changed", set(), {"pr_published"}, {"ask", "brief", "close"}),
    "E4": ("*", "ask", None, {"issue_body_changed", "pr_published"}, set(), {"ask", "close"}),
    "E5": ("claimed", "brief", None, set(), set(), set()),
    "E6": ("waiting", "rebase", "pr_conflicts", set(), set(), set()),
    "E7": ("waiting", "take", "tasks_ready", set(), set(), set()),
    "E8": ("take", "brief", None, set(), set(), set()),
    "E9": ("brief", "brief", "brief_stale", set(), set(), set()),
    "E10": ("brief", "fix", None, {"brief_current", "round_open"}, set(), set()),
    "E11": ("brief", "implement", "brief_current", set(), {"pr_published", "round_open"}, set()),
    "E12": ("fix", "ask", "agent_blocked", set(), set(), set()),
    "E13": ("fix", "reply", "round_all_dismissed", set(), set(), set()),
    "E14": ("fix", "gate", "fix_done", set(), set(), set()),
    "E15": ("implement", "ask", "agent_blocked", set(), set(), set()),
    "E16": ("implement", "review", "implement_done", set(), set(), set()),
    "E17": ("review", "ask", "agent_blocked", set(), set(), set()),
    "E18": ("review", "brief", "review_red", set(), set(), set()),
    "E19": ("review", "gate", "review_green", set(), set(), set()),
    "E20b": ("gate", "gate", "fast_stale", set(), set(), set()),
    "E20": ("gate", "brief", None, {"fast_red", "round_open"}, set(), set()),
    "E20c": ("gate", "brief", "fast_red", set(), {"pr_published", "round_open"}, set()),
    "E21": ("gate", "rebase", None, {"fast_green", "rebase_required"}, set(), set()),
    "E22": ("gate", "gate-e2e", None, {"e2e_required", "fast_green"}, {"rebase_required"}, set()),
    "E23": ("gate", "publish-update", None,
             {"fast_green", "pr_published"}, {"e2e_required", "rebase_required"}, set()),
    "E24": ("gate", "publish", "fast_green",
             set(), {"e2e_required", "pr_published", "rebase_required", "round_open"}, set()),
    "E25b": ("gate-e2e", "gate", None, set(), {"fast_current"}, set()),
    "E25": ("gate-e2e", "brief", None, {"e2e_red", "round_open"}, set(), set()),
    "E25c": ("gate-e2e", "brief", "e2e_red", set(), {"pr_published", "round_open"}, set()),
    "E26": ("gate-e2e", "rebase", None, {"e2e_green", "rebase_required"}, set(), set()),
    "E27": ("gate-e2e", "publish-update", None,
             {"e2e_green", "pr_published"}, {"rebase_required"}, set()),
    "E28": ("gate-e2e", "publish", "e2e_green",
             set(), {"pr_published", "rebase_required", "round_open"}, set()),
    "E29": ("rebase", "gate", None, set(), set(), set()),
    "E30": ("publish", "waiting", None, set(), set(), set()),
    "E31": ("publish-update", "reply", "round_open", set(), set(), set()),
    "E32": ("publish-update", "waiting", None, set(), {"round_open"}, set()),
    "E33": ("reply", "done", None, set(), set(), set()),
    "E34": ("done", "waiting", None, set(), set(), set()),
    "E35": ("ask", "brief", None, {"question_answered", "round_open"}, set(), set()),
    "E36": ("ask", "brief", "question_answered", set(), {"pr_published", "round_open"}, set()),
    "E37": ("ask", "waiting", None, {"pr_published", "question_answered"}, {"round_open"}, set()),
}


def _edge_spec(de, a, si, si_todas, si_no, excepto=frozenset()) -> str:
    parts = [f"si {si}"] if si else []
    parts += [f"si_todas [{', '.join(sorted(si_todas))}]"] if si_todas else []
    parts += [f"si_no [{', '.join(sorted(si_no))}]"] if si_no else []
    parts += [f"excepto [{', '.join(sorted(excepto))}]"] if excepto else []
    return f"{de}→{a}" + (f" {'; '.join(parts)}" if parts else " always")


def _s(value) -> bool:
    return isinstance(value, str)


def _ref(text) -> tuple[str, list[str]]:
    """'<file>:<field>', '<file>:{a,b}', '<file>:*', '<file>:exists' (no ':' means every field)."""
    path, sep, rest = str(text).partition(":")
    rest = rest.strip()
    if not sep or not rest:
        return path, ["*"]
    if rest.startswith("{") and rest.endswith("}"):
        return path, [f.strip() for f in rest[1:-1].split(",") if f.strip()] or ["*"]
    return path, [rest]


def _norm(path: str) -> str:
    return re.sub(r"<[^<>/]*>", "<>", path)   # <key>, <n>, <lease>, <sha> match any value


def _file_match(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    if a == b:
        return True
    return any(y.endswith("/*") and x.startswith(y[:-1]) for x, y in ((a, b), (b, a)))


def _covers(read: str, written: str) -> bool:
    """m-7: a written field covers a read one when it is that field, every field, or a dotted
    prefix of it - one direction only (verdicts.review never covers a read of verdicts)."""
    return written in (read, "*") or read.startswith(written + ".")


def _written(escribe: list, *, humano: bool) -> list:
    """(path, fields) a writer declares; humano's wildcard covers nothing (m-7: a typo hides)."""
    out = []
    for entry in escribe:
        path, fields = _ref(entry)
        if humano:
            fields = [f for f in fields if f != "*"]
        if fields:
            out.append((path, fields))
    return out


def _uncovered(entry, written: list) -> list[str]:
    path, fields = _ref(entry)
    return [f for f in fields
            if not any(_file_match(path, wpath) and any(_covers(f, g) for g in wf)
                       for wpath, wf in written)]


def _crons(path: Path) -> dict[str, str]:
    """bin/crons.txt through rules.parse_cron_register, the reader install_crontab.sh uses too
    (m-9). FileNotFoundError and ValueError are the caller's errors; any other OSError means the
    file could not be read: Unreadable (m-8)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(f"cannot read {path}: {exc}") from exc
    return {name: script for name, _when, script in rules.parse_cron_register(text)}


def _is_file(path: Path) -> bool:
    """True / False; a path that cannot be examined (a permission) is Unreadable (m-8)."""
    try:
        return path.stat().st_mode & 0o170000 == 0o100000
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise Unreadable(f"cannot examine {path}: {exc}") from exc


def _relative(path) -> bool:
    return _s(path) and bool(path) and not path.startswith("/") and ".." not in path.split("/")


def _literals(edge: dict) -> list[str]:
    out = [edge["si"]] if _s(edge.get("si")) else []
    for key in ("si_todas", "si_no"):
        value = edge.get(key)
        out += [x for x in value if _s(x)] if isinstance(value, list) else []
    return out


def _strs_of(value) -> list:
    return [x for x in value if _s(x)] if isinstance(value, list) else []


def _sccs(nodes: list, adj: dict) -> list[list]:
    """Tarjan's strongly connected components (the graph has a few dozen nodes)."""
    index, low, on, stack, out, counter = {}, {}, set(), [], [], [0]

    def visit(v):
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on.add(v)
        for w in adj.get(v, ()):
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            out.append(comp)

    for v in nodes:
        if v not in index:
            visit(v)
    return out


def _a_cycle(comp: list, adj: dict) -> list:
    """The shortest cycle through the first node of a component, for the error message."""
    inside, start = set(comp), sorted(comp)[0]
    prev, queue = {start: None}, [start]
    while queue:
        x = queue.pop(0)
        for y in adj.get(x, ()):
            if y not in inside:
                continue
            if y == start:
                path = [x]
                while prev[path[-1]] is not None:
                    path.append(prev[path[-1]])
                return list(reversed(path)) + [start]
            if y not in prev:
                prev[y] = x
                queue.append(y)
    return sorted(comp)


def _check_node(n: dict, err) -> None:
    """Check 3: every field of §4.1 has a valid value (and a wrong type is an error, m-4)."""
    nid = n.get("id")
    name = nid if _s(nid) else repr(nid)
    if not _s(nid) or not NODE_ID.match(nid):
        err(3, f"node {name}: id must match {NODE_ID.pattern}")
    for key in n:
        if key not in NODE_FIELDS:
            err(3, f"node {name}: '{key}' is not a node field (§4.1)")
    for key in NODE_FIELDS:
        if key not in n:
            err(3, f"node {name}: '{key}' is missing (and defaults has none)")
    for key, values in (("kind", KINDS), ("ambito", AMBITOS), ("efecto", EFECTOS),
                        ("si_falla", SI_FALLA), ("modo", MODOS)):
        if key in n and n[key] not in values:
            err(3, f"node {name}: {key} {n[key]!r} is not one of {', '.join(values)}")
    if not _s(n.get("titulo")) or not n.get("titulo"):
        err(3, f"node {name}: titulo must be a non-empty string")
    for key in ("script", "prompt", "manual"):
        if n.get(key) is not None and not _s(n[key]):
            err(3, f"node {name}: {key} must be a string or null")
    for key in ("args", "precondiciones", "hecho_si", "requiere", "lee", "escribe"):
        if key in n and not _strs(n[key]):
            err(3, f"node {name}: {key} must be a list of strings")
    if "carril" in n and not _s(n["carril"]):
        err(3, f"node {name}: carril must be a lane name")
    res = n.get("recursos")
    if "recursos" in n and (not isinstance(res, dict) or any(
            k not in RECURSOS or not isinstance(v, bool) for k, v in res.items())):
        err(3, f"node {name}: recursos must map slot, heavy, github to booleans")
    for key in ("inicia_ronda", "implemented", "entrada", "terminal"):
        if key in n and not isinstance(n[key], bool):
            err(3, f"node {name}: {key} must be true or false")
    if "timeout_s" in n and not (_isint(n["timeout_s"]) and n["timeout_s"] > 0):
        err(3, f"node {name}: timeout_s must be an integer > 0 (is {n['timeout_s']!r})")
    if "reintentos_max" in n and not (_isint(n["reintentos_max"]) and n["reintentos_max"] >= 0):
        err(3, f"node {name}: reintentos_max must be an integer >= 0 (is {n['reintentos_max']!r})")
    if n.get("si_falla_tras_reintentos") not in ("escalate", None):
        err(3, f"node {name}: si_falla_tras_reintentos must be escalate")
    s6 = n.get("si_6")
    if "si_6" in n and (not isinstance(s6, dict) or s6.get("backoff") not in BACKOFFS
                        or set(s6) - {"backoff", "escalar_tras"}
                        or not (s6.get("escalar_tras") is None
                                or (_isint(s6.get("escalar_tras")) and s6["escalar_tras"] >= 1))):
        err(3, f"node {name}: si_6 must be "
               "{{backoff: node|github|provider, escalar_tras: int|null}}")
    m = n.get("max_rondas")
    if m is not None and not ((_isint(m) and m >= 1)
                              or (_s(m) and POLICY.get(m, ("",))[0] == "int")):
        err(3, f"node {name}: max_rondas {m!r} must be an integer >= 1, an integer policy key "
               "or null")
    if n.get("ambito") == "global" and (n.get("entrada") or n.get("terminal")):
        err(3, f"node {name}: a global node is never an item's entrada or terminal")
    texts = list(n["args"]) if _strs(n.get("args")) else []
    if _s(n.get("manual")):
        texts.append(n["manual"])
    for text in texts:
        for token in TOKEN.findall(text):
            if token not in PLACEHOLDERS:
                err(3, f"node {name}: {{{token}}} is not a §5.5 placeholder")


def _check_files(n: dict, base: Path, err) -> None:
    """Check 4: what runs exists, inside the tree; what can run manual says what to do."""
    name, kind, script, prompt = n.get("id"), n.get("kind"), n.get("script"), n.get("prompt")
    manual = n.get("manual")
    if (n.get("modo") == "manual" or kind == "agent") and not (_s(manual) and manual.strip()):
        why = "modo manual" if n.get("modo") == "manual" \
            else "an agent node runs manual without its model (D2)"
        err(4, f"node {name}: it can run manual ({why}) and has no manual text")
    for key, value in (("script", script), ("prompt", prompt)):
        if _s(value) and not _relative(value):
            err(4, f"node {name}: {key} {value} must be a path relative to the tree, without '..' "
                   "(m-10)")
    if kind == "reposo":
        if script or prompt:
            err(4, f"node {name}: a reposo node runs nothing (script and prompt must be null)")
        return
    if kind == "agent":
        if script != AGENT_SCRIPT:
            err(4, f"node {name}: an agent node's script must be {AGENT_SCRIPT} (is {script!r})")
        if not _s(prompt) or not prompt:
            err(4, f"node {name}: an agent node needs a prompt")
        elif _relative(prompt) and not _is_file(base / prompt):
            err(4, f"node {name}: the prompt {prompt} does not exist")
    elif prompt is not None:
        err(4, f"node {name}: only an agent node has a prompt")
    if script is None:
        if n.get("modo") != "manual":
            err(4, f"node {name}: a script node needs a script (or modo manual and a manual text)")
        return
    if _relative(script) and n.get("implemented") is not False and not _is_file(base / script):
        err(4, f"node {name}: {script} does not exist")


def _check_contract(nodes: list, node_ix: dict, edges: list, lanes: dict, err) -> None:
    """Check 17 (v2.3, M-7, M-5, m-12): the node-contract table, the roles of the pause, one cron
    job and one wrapper per lane, the node ids the code names, and the edge contracts."""
    for nid, want in CONTRACT.items():
        n = node_ix.get(nid)
        if n is None:
            err(17, f"node {nid} of the node-contract table is missing")
            continue
        for key in ("kind", "efecto", "carril", "script", "prompt", "modo"):
            if key in want and n.get(key) != want[key]:
                err(17, f"node {nid}: {key} must be {want[key]!r} (is {n.get(key)!r})")
        if n.get("requiere") != want.get("requiere", []):
            err(17, f"node {nid}: requiere must be {want.get('requiere', [])} "
                    f"(is {n.get('requiere')!r})")
        res = n.get("recursos") if isinstance(n.get("recursos"), dict) else {}
        marked = {k for k, v in res.items() if v is True}
        if marked != want.get("recursos", set()):
            err(17, f"node {nid}: recursos must be exactly {sorted(want.get('recursos', set()))} "
                    f"(is {sorted(marked)})")
        pre = set(_strs_of(n.get("precondiciones")))
        missing = sorted(want.get("pre", set()) - pre)
        if missing:
            err(17, f"node {nid}: preconditions must include {', '.join(missing)}")
        if "args" in want and n.get("args") != want["args"]:
            err(17, f"node {nid}: args must be {want['args']} (is {n.get('args')!r})")
        if want.get("pair"):
            args = n.get("args") if isinstance(n.get("args"), list) else []
            if not any(args[i:i + 2] == ["--expect-remote", "{fork_expect}"]
                       for i in range(len(args))):
                err(17, f"node {nid}: args must hold the adjacent pair "
                        "'--expect-remote', '{fork_expect}' (B3)")
        for key in ("si_falla", "reintentos_max", "hecho_si"):
            if key in want and n.get(key) != want[key]:
                err(17, f"node {nid}: {key} must be {want[key]!r} (is {n.get(key)!r})")
        for key in ("inicia_ronda", "entrada", "terminal"):
            if want.get(key) and n.get(key) is not True:
                err(17, f"node {nid}: {key} must be true")
        if want.get("max_rondas") and n.get("max_rondas") is None:
            err(17, f"node {nid}: max_rondas must be set")
        if want.get("manual") and not (_s(n.get("manual")) and n["manual"].strip()):
            err(17, f"node {nid}: it needs its manual text")
    for n in nodes:   # the roles of the pause (M-5), for every node, in or out of the table
        nid, efecto, script = n.get("id"), n.get("efecto"), n.get("script")
        if n.get("inicia_ronda") is True and nid != "take":   # NR-7
            err(17, f"node {nid}: inicia_ronda is take's alone - every entry of {nid} would open "
                    "a round, so its loop would never be bounded (NR-7)")
        if n.get("kind") == "agent" and efecto != "agente":
            err(17, f"node {nid}: an agent node's efecto is agente (is {efecto!r}, M-5)")
        writes_github = (_s(script) and os.path.basename(script) in rules.GITHUB_WRITING_SCRIPTS) \
            or nid in rules.GITHUB_WRITING_NODES
        if writes_github and efecto != "publica":
            err(17, f"node {nid}: it writes to GitHub or ends an item: efecto publica (is "
                    f"{efecto!r}, M-5)")
    for nid in ENGINE_NODES:
        if nid not in node_ix:
            err(17, f"node {nid} is named by the engine's code and must exist (m-12)")
    seen_cron, seen_script = {}, {}
    for lane, cfg in lanes.items():
        if not isinstance(cfg, dict):
            continue
        for key, seen in (("cron", seen_cron), ("script", seen_script)):
            value = cfg.get(key)
            if _s(value):
                if value in seen:
                    err(17, f"lanes {seen[value]} and {lane} share the {key} {value}: each lane "
                            "has its own cron job and its own wrapper")
                seen.setdefault(value, lane)
    by_id = {e.get("id"): e for e in edges if _s(e.get("id"))}
    for eid, want in PINNED_EDGES.items():   # NR-8
        e = by_id.get(eid)
        if e is None:
            err(17, f"edge {eid} is pinned by check 17 and missing: {_edge_spec(*want)} (§4.4)")
            continue
        got = (e.get("de"), e.get("a"), e.get("si") if _s(e.get("si")) else None,
               set(_strs_of(e.get("si_todas"))), set(_strs_of(e.get("si_no"))),
               set(_strs_of(e.get("excepto"))))
        if got != want or (e.get("si") is not None and not _s(e.get("si"))):
            err(17, f"edge {eid} must be {_edge_spec(*want)} as §4.4 writes it, not "
                    f"{_edge_spec(*(_txt(x) if i < 2 else x for i, x in enumerate(got)))} (NR-8)")
    for e in edges:
        a = e.get("a")
        if not _s(a):
            continue
        si = {e["si"]} if _s(e.get("si")) else set()
        si |= set(_strs_of(e.get("si_todas")))
        si_no = set(_strs_of(e.get("si_no")))
        if a in EDGE_CONTRACT:
            need, exclude = EDGE_CONTRACT[a]
            for sig in sorted(need - si):
                err(17, f"edge {e.get('id')}: an edge into {a} requires {sig} (si/si_todas)")
            for sig in sorted(exclude - si_no):
                err(17, f"edge {e.get('id')}: an edge into {a} excludes {sig} (si_no)")
        if a == "brief" and e.get("de") in LANE_SPLIT_INTO_BRIEF and "round_open" not in si:
            for sig in sorted({"round_open", "pr_published"} - si_no):
                err(17, f"edge {e.get('id')}: a new-issue-lane edge into brief excludes {sig} "
                        "(si_no, M-3)")


def validate(graph: dict, orch=None) -> list[str]:
    """Every error of §5.9, each "check <n>: ...". An empty list: the graph holds. orch: the
    directory the graph's relative paths are resolved against (default: the graph's own). An
    input that cannot be read (bin/crons.txt, a prompt) is Unreadable, never an error (m-8); a
    field of the wrong type is an error, never a traceback (m-4)."""
    errs: list[str] = []

    def err(check: int, message: str) -> None:
        errs.append(f"check {check}: {message}")

    base = Path(orch) if orch is not None else Path(graph.get("_base") or state.root())
    # 1 -- the top level
    for key in TOP_KEYS:
        if key not in graph:
            err(1, f"missing top-level key '{key}'")
    for key in graph:
        if _s(key) and not key.startswith("_") and key not in TOP_KEYS:
            err(1, f"unknown top-level key '{key}' (m-10)")
    if "version" in graph and graph.get("version") != 2:
        err(1, f"version is {graph.get('version')!r}, not 2")
    for key in ("flujo", "orden"):
        if key in graph:
            err(1, f"'{key}' is gone in v2: the order is nodos, the transitions aristas")

    def a_list(key: str) -> list:
        value = graph.get(key)
        if key in graph and not isinstance(value, list):
            err(1, f"{key} must be a list")
        return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []

    def a_dict(key: str) -> dict:
        value = graph.get(key)
        if key in graph and not isinstance(value, dict):
            err(1, f"{key} must be an object")
        return value if isinstance(value, dict) else {}

    nodes, signals, edges = a_list("nodos"), a_list("senales"), a_list("aristas")
    lanes, writers_cfg = a_dict("carriles"), a_dict("escritores")
    a_dict("defaults")
    for key, items in (("nodos", nodes), ("senales", signals), ("aristas", edges)):
        if isinstance(graph.get(key), list) and len(items) != len(graph[key]):
            err(3, f"{key}: every entry must be an object")
    # 2 -- unique ids, and no key written twice in one object
    for what, items in (("node", nodes), ("signal", signals), ("edge", edges)):
        ids = [x.get("id") for x in items if _s(x.get("id"))]
        for dup in sorted({i for i in ids if ids.count(i) > 1}):
            err(2, f"{what} id '{dup}' is not unique")
    for where in graph.get("_dups") or []:
        err(2, f"duplicate JSON key {where}: JSON keeps the last one silently (m-10)")
    node_ix = {n["id"]: n for n in nodes if _s(n.get("id"))}
    sig_ix = {s["id"]: s for s in signals if _s(s.get("id"))}
    item_ids = [nid for nid, n in node_ix.items() if n.get("ambito") == "item"]
    # 3, 4 -- the nodes' fields and files
    for n in nodes:
        _check_node(n, err)
        _check_files(n, base, err)
    # 5 -- (F50a) a signal has an evaluator, an evaluator a signal
    for sid in sig_ix:
        if sid not in EVALUATORS:
            err(5, f"signal '{sid}' has no evaluator in workflow.EVALUATORS (F50a)")
    for sid in EVALUATORS:
        if sid not in sig_ix:
            err(5, f"evaluator '{sid}' is not a declared signal (F50a)")
    # 6 -- signals used are declared, of a compatible ambito
    for s in signals:
        sid = s.get("id")
        if not _s(sid):
            err(6, f"a signal has no id ({sid!r})")
        if s.get("ambito") not in AMBITOS:
            err(6, f"signal {sid}: ambito {s.get('ambito')!r} is not global or item")
        for key in s:
            if key not in SIGNAL_FIELDS:
                err(6, f"signal {sid}: '{key}' is not a signal field (§4.1)")
        neg = s.get("niega")
        if neg is not None:
            other = sig_ix.get(neg) if _s(neg) else None
            if not _s(neg):
                err(6, f"signal {sid}: niega must be one signal id or null (is {neg!r})")
            elif other is None:
                err(6, f"signal {sid}: niega '{neg}' is not a declared signal")
            elif other.get("ambito") != s.get("ambito"):
                err(6, f"signal {sid}: niega '{neg}', which is {other.get('ambito')} while {sid} "
                       f"is {s.get('ambito')}")
            elif other.get("niega"):
                err(6, f"signal {sid}: niega '{neg}', itself a negation")

    def used(sig, where: str, scope) -> None:
        decl = sig_ix.get(sig) if _s(sig) else None
        if decl is None:
            err(6, f"{where}: signal {sig!r} is not declared")
        elif scope == "global" and decl.get("ambito") != "global":
            err(6, f"{where}: '{sig}' is an item signal and the node is global")

    for n in nodes:
        for key in ("precondiciones", "hecho_si"):
            for sig in _strs_of(n.get(key)):
                used(sig, f"node {n.get('id')} {key}", n.get("ambito"))
    for e in edges:
        for sig in _literals(e):
            used(sig, f"edge {e.get('id')}", "item")
    # 7 -- (F50b, F17, m-7) every signal has writers, and they write every field it reads
    escribe = {}
    for w in WRITERS:
        cfg = writers_cfg.get(w)
        if not isinstance(cfg, dict) or not _strs(cfg.get("escribe")):
            err(7, f"escritores.{w}.escribe must be a list of '<file>:<field>' strings")
            escribe[w] = []
        else:
            escribe[w] = _written(cfg["escribe"], humano=w == "humano")
    for nid, n in node_ix.items():
        escribe[nid] = _written(n["escribe"], humano=False) if _strs(n.get("escribe")) else []
    for s in signals:
        sid, writers, lee = s.get("id"), s.get("escrito_por"), s.get("lee")
        if not _strs(writers) or not writers:
            err(7, f"signal {sid}: escrito_por is empty: nobody writes what it reads (F50b)")
            continue
        for w in writers:
            if w not in escribe:
                err(7, f"signal {sid}: escrito_por names '{w}', which is no node, runner or humano")
        if not _strs(lee):
            err(7, f"signal {sid}: lee must be a list of '<file>:<field>' strings")
            continue
        if not lee and not s.get("niega"):
            err(7, f"signal {sid}: lee is empty: a signal that is not a negation reads something "
                   "(m-7)")
        written = [ref for w in writers for ref in escribe.get(w, [])]
        for entry in lee:
            missing = _uncovered(entry, written)
            if missing:
                err(7, f"signal {sid} reads {_ref(entry)[0]}:{','.join(missing)}, which none of "
                       f"its writers ({', '.join(writers)}) writes (F17)")
    anyone = [ref for refs in escribe.values() for ref in refs]
    for gate, reads in GATE_READS.items():   # the engine's own gates (cut O2) read what is written
        for entry in reads:
            missing = _uncovered(entry, anyone)
            if missing:
                err(7, f"engine gate {gate} reads {_ref(entry)[0]}:{','.join(missing)}, which no "
                       "node, runner or humano writes (F17)")
    # 8 -- (F50c, F54) no sink, terminal is terminal, every item node reachable
    terminal = {nid for nid in item_ids if node_ix[nid].get("terminal") is True}
    explicit = [e for e in edges if e.get("de") != "*"]
    star = [e for e in edges if e.get("de") == "*"]
    for nid in item_ids:
        outs = [e for e in explicit if e.get("de") == nid]
        if nid in terminal:
            if outs:
                err(8, f"node {nid} is terminal and has out-edges: "
                       f"{', '.join(str(e.get('id')) for e in outs)}")
        elif not [e for e in outs if e.get("a") != nid]:
            err(8, f"node {nid} is a sink: no out-edge (self-edges and * edges do not count; "
                   "F50c, F54)")
    entries = [nid for nid in item_ids if node_ix[nid].get("entrada") is True]
    if item_ids and not entries:
        err(8, "no item node is an entrada: no item could ever be placed")
    succ: dict = {nid: set() for nid in item_ids}
    for e in explicit:
        if _s(e.get("de")) and e["de"] in succ and _s(e.get("a")):
            succ[e["de"]].add(e["a"])
    for e in star:
        excepto = set(_strs_of(e.get("excepto")))
        for nid in item_ids:
            if _s(e.get("a")) and nid != e["a"] and nid not in excepto and nid not in terminal:
                succ[nid].add(e["a"])
    seen, todo = set(), list(entries)
    while todo:
        x = todo.pop()
        if x not in seen:
            seen.add(x)
            todo.extend(succ.get(x, ()))
    for nid in item_ids:
        if nid not in seen and entries:
            err(8, f"node {nid} is unreachable from the entrada nodes ({', '.join(entries)})")
    # 9 -- (F50d) a retry has retries and an end
    for n in nodes:
        if n.get("si_falla") == "retry":
            r = n.get("reintentos_max")
            if not (_isint(r) and r >= 1):
                err(9, f"node {n.get('id')}: si_falla retry needs reintentos_max >= 1 (is {r!r}, "
                       "F50d)")
            if not n.get("si_falla_tras_reintentos"):
                err(9, f"node {n.get('id')}: si_falla retry needs si_falla_tras_reintentos (F50d)")
    # 10 -- (F50e, C18, m-9) every lane has its wrapper and its cron job; three lanes at most
    register = None
    try:
        register = _crons(base / CRONS)
    except (FileNotFoundError, NotADirectoryError):
        err(10, f"{CRONS} does not exist: no lane job is registered")
    except ValueError as exc:
        err(10, f"{CRONS} is refused by the register's reader: {exc} (m-9)")
    for lane, cfg in lanes.items():
        if lane not in LANES:
            err(10, f"lane {lane}: not one of {', '.join(LANES)} (m-10: the runner has three)")
        if not isinstance(cfg, dict):
            err(10, f"lane {lane}: not an object")
            continue
        for key in cfg:
            if key not in LANE_FIELDS:
                err(10, f"lane {lane}: '{key}' is not a lane field")
        script, cron = cfg.get("script"), cfg.get("cron")
        if not _s(script) or not script:
            err(10, f"lane {lane}: no script")
        elif not _relative(script):
            err(10, f"lane {lane}: {script} must be relative to the tree, without '..'")
        elif not _is_file(base / script):
            err(10, f"lane {lane}: {script} does not exist")
        if not _s(cron) or not cron:
            err(10, f"lane {lane}: no cron job")
        elif register is not None:
            if cron not in register:
                err(10, f"lane {lane}: cron job '{cron}' is not registered in {CRONS} (F50e)")
            elif _s(script) and register[cron] != script:
                err(10, f"lane {lane}: cron job '{cron}' runs {register[cron]}, not {script}")
    for n in nodes:
        carril = n.get("carril")
        if not _s(carril) or carril not in lanes:
            err(10, f"node {n.get('id')}: carril {carril!r} is not a declared lane "
                    f"({', '.join(lanes)})")
    # 11 -- edges between known item nodes, named as in §4.4
    for e in edges:
        eid = e.get("id")
        if not _s(eid) or not eid:
            err(11, f"an edge from {e.get('de')!r} to {e.get('a')!r} has no id")
        elif eid not in EDGE_IDS:
            err(11, f"edge id {eid!r} is not one of §4.4's (m-10: the decide line and --explain "
                    "name them)")
        for key in e:
            if key not in EDGE_FIELDS:
                err(11, f"edge {eid}: '{key}' is not an edge field")
        de, a = e.get("de"), e.get("a")
        if not _s(de) or (de != "*" and de not in node_ix):
            err(11, f"edge {eid}: from unknown node {de!r}")
        if not _s(a) or a not in node_ix:
            err(11, f"edge {eid}: to unknown node {a!r}")
        for end, nid in (("from", de), ("to", a)):
            if _s(nid) and nid in node_ix and node_ix[nid].get("ambito") != "item":
                err(11, f"edge {eid}: {end} {nid}, a global node (edges move items)")
        excepto = e.get("excepto") or []
        if not _strs(excepto):
            err(11, f"edge {eid}: excepto must be a list of node ids")
        else:
            for x in excepto:
                if x not in node_ix:
                    err(11, f"edge {eid}: excepto names unknown node {x!r}")
            if excepto and de != "*":
                err(11, f"edge {eid}: excepto applies to a * edge only")
        if e.get("si") is not None and not _s(e.get("si")):
            err(11, f"edge {eid}: si must be one signal")
        for key in ("si_todas", "si_no"):
            if key in e and not _strs(e[key]):
                err(11, f"edge {eid}: {key} must be a list of signals")
    # 12 -- what a run records
    for n in nodes:
        hecho_si = n.get("hecho_si") or []
        if n.get("kind") == "reposo":
            if hecho_si:
                err(12, f"node {n.get('id')}: a reposo node's hecho_si must be [] (entering it is "
                        "the transition)")
        elif not hecho_si:
            err(12, f"node {n.get('id')}: hecho_si is empty: the progress property (I8) needs the "
                    "outcome a run records")
    # 13 -- a self-edge is falsified by the run it causes
    for e in edges:
        de = e.get("de")
        if not _s(de) or de == "*" or de != e.get("a") or de not in node_ix:
            continue
        decl = sig_ix.get(e.get("si")) if _s(e.get("si")) else None
        hecho_si = _strs_of(node_ix[de].get("hecho_si"))
        if decl is None or decl.get("niega") not in hecho_si:
            err(13, f"edge {e.get('id')}: the self-edge {de}→{de} needs an 'si' whose niega is "
                    f"one of {de}'s hecho_si ({', '.join(hecho_si)}), so its run falsifies it")
    # 14 -- resources
    for n in nodes:
        res = n.get("recursos") if isinstance(n.get("recursos"), dict) else {}
        if (res.get("heavy") is True) != (n.get("carril") == HEAVY):
            err(14, f"node {n.get('id')}: recursos.heavy and carril {n.get('carril')!r} disagree "
                    "(heavy ⇔ carril heavy)")
        if n.get("kind") == "agent" and res.get("slot") is not True:
            err(14, f"node {n.get('id')}: an agent node needs recursos.slot (a lease, F57)")
        if res.get("slot") is True and n.get("kind") != "agent":
            err(14, f"node {n.get('id')}: recursos.slot is for agent nodes only (F48)")
    # 15 -- requiere names policy keys; an agent's first one is its model
    for n in nodes:
        requiere = _strs_of(n.get("requiere"))
        for key in requiere:
            if key not in POLICY:
                err(15, f"node {n.get('id')}: requiere names {key!r}, which is not a policy key "
                        "(§1.3)")
        if n.get("kind") == "agent" and not (requiere and requiere[0].startswith("MODEL_")):
            err(15, f"node {n.get('id')}: an agent node's requiere[0] is its MODEL_* key (D2: "
                    "without it, it spawns with no model)")
    # 16 -- (B4, m-6) every cycle is bounded by a max_rondas; a round opener has its own
    for nid in item_ids:
        if node_ix[nid].get("inicia_ronda") is True and node_ix[nid].get("max_rondas") is None:
            err(16, f"node {nid}: it opens rounds (inicia_ronda) and needs max_rondas, or rounds "
                    "per item are unbounded (m-6)")
    bounded = {nid for nid in item_ids if node_ix[nid].get("max_rondas") is not None}
    free = [nid for nid in item_ids if nid not in bounded]
    adj = {nid: sorted({e["a"] for e in explicit if e.get("de") == nid and _s(e.get("a"))
                        and e["a"] != nid and e["a"] in free}) for nid in free}
    for comp in _sccs(free, adj):
        if len(comp) > 1:
            err(16, f"the cycle {' → '.join(_a_cycle(comp, adj))} has no node with max_rondas "
                    f"(B4); its nodes: {', '.join(sorted(comp))}")
    # 17 -- the node contract (v2.3)
    _check_contract(nodes, node_ix, edges, lanes, err)
    return errs


# --------------------------------------------------------------------------- the View (§5.1)

@dataclass(frozen=True)
class View:
    """Everything one decision reads, read once (F58) with one clock (F73)."""

    now: float
    now_iso: str
    graph: dict
    policy: dict
    snapshot: dict | None
    issues: dict
    prs: dict
    queue: list
    answers: dict
    marks: dict
    selection: dict | None
    attempts: dict
    backoff: dict
    budget: dict | None
    work: dict
    slots: dict
    results: dict
    paused: dict | None
    versions: dict
    files: dict
    alive: dict
    errors: list
    orch: str = ""
    pause_mode: str | None = None
    snapshot_error: str | None = None
    expired: dict = field(default_factory=dict)
    malformed: list = field(default_factory=list)   # M-8: the records and slots it cannot use
    memo: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def load(cls, *, now: float | None = None, orch=None, graph: dict | None = None) -> "View":
        """One View. orch: read that ORCH_DIR's state (tests); graph: an already validated graph."""
        with _at_orch(orch):
            return _load_view(now, graph)


@contextlib.contextmanager
def _at_orch(orch):
    if orch is None:
        yield
        return
    old = os.environ.get("ORCH_DIR")
    os.environ["ORCH_DIR"] = str(orch)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("ORCH_DIR", None)
        else:
            os.environ["ORCH_DIR"] = old


def _read_marker(root: Path) -> tuple[dict | None, str | None]:
    """locks/loop-paused: its JSON and mode; one that cannot be read is a pause, and frozen."""
    path = root / "locks" / "loop-paused"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeDecodeError):
        return {}, "freeze"
    try:
        doc = json.loads(text)
    except ValueError:
        return {}, "freeze"
    if not isinstance(doc, dict):
        return {}, "freeze"
    return doc, str(doc.get("mode") or "soft")


def _stat_files(root: Path, work: dict) -> dict[str, bool]:
    """One stat per brief and PR-body path: the file exists and is not empty."""
    files = {}
    for key, rec in work.items():
        if not isinstance(rec, dict) or rec.get("unreadable"):
            continue
        paths = [f"reports/work/{key}/pr-body.md"]
        brief = rec.get("brief")
        if isinstance(brief, dict) and isinstance(brief.get("path"), str) and brief["path"]:
            paths.append(brief["path"])
        for rel in paths:
            path = Path(rel) if Path(rel).is_absolute() else root / rel
            try:
                files[rel] = path.stat().st_size > 0
            except OSError:
                files[rel] = False
    return files


def _identities(slots: dict, work: dict, now: float, mode) -> tuple[dict, dict]:
    """One /proc identity per lease and running marker (lease.identity_matches), and the reaper's
    view of every lease (lease.expired): read here, never while deciding."""
    alive, expired = {}, {}
    frozen = mode in ("freeze", "stop")
    for _n, doc in sorted(slots.items()):
        if isinstance(doc, dict) and doc.get("schema") == 2 and doc.get("state") in LIVE \
                and isinstance(doc.get("lease"), str) and doc["lease"]:
            try:
                alive[f"lease:{doc['lease']}"] = lease.identity_matches(doc)
                expired[doc["lease"]] = lease.expired(doc, now, frozen=frozen)
            except Exception as exc:  # a garbled lease is not ours to judge: unknown
                alive[f"lease:{doc['lease']}"] = None
                expired[doc["lease"]] = f"unknown: {exc}"
    for key, rec in sorted(work.items()):
        running = rec.get("running") if isinstance(rec, dict) else None
        if isinstance(running, dict) and running:
            try:
                alive[f"running:{key}"] = lease.identity_matches(running)
            except Exception:
                alive[f"running:{key}"] = None
    return alive, expired


_RESULT_ID = re.compile(r"^[LM]\d{8}T\d{6}-(?P<rest>.+)-[0-9a-f]{4}$")


def _subject_of(rid: str, graph: dict) -> str | None:
    """The subject a result id names (L<ts>-<subject>-<node>-<hex4>): an unreadable result still
    makes its item busy (B5)."""
    m = _RESULT_ID.match(rid)
    if not m:
        return None
    rest = m.group("rest")
    for nid in sorted((n.get("id") for n in graph.get("nodos") or [] if isinstance(n, dict)),
                      key=lambda x: -len(str(x))):
        if isinstance(nid, str) and rest.endswith("-" + nid):
            return rest[:-len(nid) - 1]
    return None


def _a(value) -> str:
    """'a list', 'an int': the type of a malformed field, for a human."""
    name = type(value).__name__
    return f"{'an' if name[:1] in 'aeiou' else 'a'} {name}"


def _work_shape(rec: dict) -> str | None:
    """M-8: the first field of a parsed work record whose type the engine cannot use, or None.
    node, next.node and parked.node are node ids (parked.node may be null: a human park); next,
    parked, round, results, verdicts and manual are objects (or null); visit is an integer."""
    node = rec.get("node")
    if node is not None and not isinstance(node, str):
        return f"node is {_a(node)}, not a node id"
    for name in ("next", "parked", "round", "results", "verdicts", "manual"):
        value = rec.get(name)
        if value is not None and not isinstance(value, dict):
            return f"{name} is {_a(value)}, not an object"
    for name in ("next", "parked"):
        value = rec.get(name)
        inner = value.get("node") if isinstance(value, dict) else None
        if inner is not None and not isinstance(inner, str):
            return f"{name}.node is {_a(inner)}, not a node id"
    for name in ("brief", "running", "published", "gone", "rondas", "issue_bodies"):
        value = rec.get(name)
        if value is not None and not isinstance(value, dict):
            return f"{name} is {_a(value)}, not an object"
    brief = rec.get("brief")
    path = brief.get("path") if isinstance(brief, dict) else None
    if path is not None and not isinstance(path, str):
        return f"brief.path is {_a(path)}, not a path"
    for name in ("visit", "stall_visit", "rounds_base"):
        value = rec.get(name)
        if value is not None and not _isint(value):
            return f"{name} is {_a(value)}, not an integer"
    for name in ("head", "head_tree", "fork_head", "fork_expect", "worktree", "branch",
                 "node_since", "stall_from"):
        value = rec.get(name)
        if value is not None and not isinstance(value, str):
            return f"{name} is {_a(value)}, not a string"
    for name in ("pr", "issue"):
        value = rec.get(name)
        if value is not None and _intv(value) is None:
            return f"{name} is {_a(value)}, not a number"
    issues = rec.get("issues")
    if issues is not None and not (isinstance(issues, list)
                                   and all(_intv(n) is not None for n in issues)):
        return f"issues is {_a(issues)}, not a list of issue numbers"
    measured = rec.get("fix_in_worktree")
    if measured is not None and not isinstance(measured, bool):
        return f"fix_in_worktree is {_a(measured)}, not true, false or null"
    return None


def _slot_shape(doc) -> str | None:
    """M-8, M-10: why a slot file cannot be used (its holder is then unknown), or None. A v1 file
    (no schema 2) is adopt's to migrate, not malformed."""
    if isinstance(doc, state.Corrupt):
        return f"it cannot be read: {doc.error}"
    if not isinstance(doc, dict):
        return "it is not a JSON object"
    if doc.get("schema") != 2:
        return None
    holder = doc.get("holder")
    if holder is not None and not isinstance(holder, dict):
        return f"holder is {_a(holder)}, not an object"
    if doc.get("state") in LIVE and not isinstance(holder, dict):
        return f"a {doc.get('state')} lease without a holder"
    if doc.get("state") in LIVE and not (isinstance(doc.get("lease"), str) and doc["lease"]):
        return f"a {doc.get('state')} lease without a lease id"
    return None


def _load_view(now, graph) -> View:
    g = graph if graph is not None else _validated_graph()
    t = time.time() if now is None else float(now)
    root = state.root()
    try:
        cut = state.read_many(state.CONCEPTS + ("snapshot",),
                              prefixes=("work/", "slots/", "results/"))
    except state.StateError as exc:
        raise Unreadable(str(exc)) from exc
    except OSError as exc:
        raise Unreadable(f"cannot read the state under {root}: {exc}") from exc
    errors: list[str] = []

    def concept(name: str, kind: type, default):
        value = cut.get(name, (None, "absent"))[0]
        if isinstance(value, state.Corrupt):
            errors.append(f"state/{name}.json cannot be read: {value.error}")
            return copy.deepcopy(default)
        if value is None:
            return copy.deepcopy(default)
        if not isinstance(value, kind):
            errors.append(f"state/{name}.json is not a JSON {'object' if kind is dict else 'list'}")
            return copy.deepcopy(default)
        return value

    snap_value, snap_version = cut.get("snapshot", (None, "absent"))
    snapshot, snapshot_error = None, None
    if isinstance(snap_value, state.Corrupt):   # not fatal: the snapshot node re-reads GitHub
        snapshot_error = f"state/snapshot.json cannot be read: {snap_value.error}"
    elif isinstance(snap_value, dict):
        snapshot = snap_value
    elif snap_value is not None:
        snapshot_error = "state/snapshot.json is not a JSON object"
    work, parsed, slots, results, malformed = {}, {}, {}, {}, []
    for name, (value, _version) in sorted(cut.items()):
        if name.startswith("work/"):
            key = name[len("work/"):]
            if isinstance(value, dict):
                parsed[key] = value
                why = None if value.get("closed") else _work_shape(value)
                work[key] = value if why is None else {"unreadable": True, "malformed": True,
                                                       "error": why}
                why = why and f"malformed work record: {why}"
            else:
                error = value.error if isinstance(value, state.Corrupt) else "not a JSON object"
                work[key] = {"unreadable": True, "error": error}
                why = f"unreadable work record ({error})"
            if why:
                malformed.append({"subject": key, "kind": "work", "why": why})
        elif name.startswith("slots/"):
            suffix = name[len("slots/"):]
            why = _slot_shape(value) if suffix.isdigit() else "its name is not slots/<n>"
            if why is None:
                slots[int(suffix)] = value
            else:
                if suffix.isdigit():
                    slots[int(suffix)] = {"state": "unreadable", "error": why}
                malformed.append({"subject": f"slot-{suffix}", "kind": "slot",
                                  "why": f"slots/{suffix} cannot be used: {why}"})
        elif name.startswith("results/"):
            rid = name[len("results/"):]
            if isinstance(value, dict):
                if value.get("consumed_at") is None:
                    results[rid] = value
            else:
                results[rid] = {"unreadable": True, "subject": _subject_of(rid, g)}
    versions = {name: cut[name][1] for name in state.CONCEPTS if name in cut}
    versions["snapshot"] = snap_version
    try:
        deps = (root / "deps.json").read_bytes()
    except FileNotFoundError:
        deps = None
    except OSError as exc:
        errors.append(f"deps.json cannot be read: {exc}")
        deps = None
    versions["deps"] = state.version_of("deps", deps)
    # what state.inputs() computes from the files: the parsed records, malformed or not (state
    # skips a malformed issues field, NR-6); a version it cannot compute leaves select due
    try:
        versions["work:issues"] = state.version_of("work:issues", value=parsed)
    except (TypeError, ValueError, AttributeError) as exc:
        versions["work:issues"] = f"unknown: {exc}"
    paused, mode = _read_marker(root)
    alive, expired = _identities(slots, work, t, mode)
    return View(now=t, now_iso=_iso(t), graph=g, policy=concept("policy", dict, {}),
                snapshot=snapshot, issues=concept("issues", dict, {}),
                prs=concept("prs", dict, {}), queue=concept("queue", list, []),
                answers=concept("answers", dict, {}), marks=concept("marks", dict, {}),
                selection=concept("selection", dict, None),
                attempts=concept("attempts", dict, {}), backoff=concept("backoff", dict, {}),
                budget=concept("budget", dict, None), work=work, slots=slots, results=results,
                paused=paused, versions=versions, files=_stat_files(root, work), alive=alive,
                errors=errors, orch=str(root), pause_mode=mode, snapshot_error=snapshot_error,
                expired=expired, malformed=malformed)


# --------------------------------------------------------------------------- reading a View

def _num(raw, kind: str, default):
    if isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        return int(raw) if kind == "int" else raw
    try:
        text = str(raw).strip()
        return int(text) if kind == "int" else (int(text) if text.isdigit() else float(text))
    except ValueError:
        return default


def _policy(view: View) -> dict:
    """The recorded policy (§1.3) with rules' defaults for what an older file lacks."""
    pol = view.memo.get("__policy__")
    if pol is None:
        recorded = view.policy if isinstance(view.policy, dict) else {}
        pol = dict(recorded)
        for key, (kind, default) in POLICY.items():
            raw = recorded.get(key)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                pol[key] = default
            elif kind in ("int", "num"):
                pol[key] = _num(raw, kind, default)
        if pol.get("MODEL_FIX") is None:
            pol["MODEL_FIX"] = pol.get("MODEL_IMPLEMENT")
        view.memo["__policy__"] = pol
    return pol


def _p(view: View, key: str):
    return _policy(view).get(key)


def _snap(view: View) -> dict:
    """The snapshot indexed once: open PRs and open issues by number, fetched_at as epoch."""
    s = view.memo.get("__snap__")
    if s is None:
        snap = view.snapshot if isinstance(view.snapshot, dict) else None
        prs, issues, listed = {}, {}, {}
        for key, out in (("prs", prs), ("issues", issues)):
            entries = (snap or {}).get(key)
            listed[key] = isinstance(entries, list)   # m-5: not a list is unknown, never empty
            for entry in entries if listed[key] else []:
                if isinstance(entry, dict) and _intv(entry.get("number")) is not None:
                    out[_intv(entry["number"])] = entry
        s = {"snap": snap, "fetched_at": (snap or {}).get("fetched_at"),
             "fetched": _epoch((snap or {}).get("fetched_at")), "prs": prs, "issues": issues,
             "prs_ok": listed["prs"], "issues_ok": listed["issues"]}
        view.memo["__snap__"] = s
    return s


def _visit(w: dict) -> int:
    return w.get("visit") if _isint(w.get("visit")) else 0


def _round(w: dict) -> dict | None:
    rnd = w.get("round")
    return rnd if isinstance(rnd, dict) and rnd else None


def _round_is_open(w: dict) -> bool:
    rnd = _round(w)
    return rnd is not None and rnd.get("closed_at") is None


def _result(w: dict, node) -> dict | None:
    results = w.get("results") if isinstance(w.get("results"), dict) else {}
    res = results.get(node)
    return res if isinstance(res, dict) else None


def _verdict(w: dict, kind: str) -> dict | None:
    verdicts = w.get("verdicts") if isinstance(w.get("verdicts"), dict) else {}
    v = verdicts.get(kind)
    return v if isinstance(v, dict) else None


def _parked(w: dict) -> dict | None:
    p = w.get("parked")
    return p if isinstance(p, dict) and p else None


def _human_parked(w: dict) -> bool:
    """Only a resume ends a human park and an escalation (M6); an unknown wake_on is one. A
    capacity wait's escalation is no human park (REG-3): the free capacity ends it."""
    return rules.human_parked(_parked(w))


class _Run:
    """One evaluation pass over a View. Signal values are memoized on the View (they are a pure
    function of it); the candidate being considered collects the trace of what it read."""

    def __init__(self, view: View):
        self.view = view
        self.ix = _ix(view.graph)
        self.trace: list[dict] = []
        self._seen: set = set()

    def begin(self) -> None:
        self.trace, self._seen = [], set()

    def value(self, sig: str, key=None, w=None) -> tuple:
        decl = self.ix["signals"].get(sig)
        if decl is None:
            return None, f"signal {sig} is not declared"
        if decl.get("ambito") == "global":
            key, w = None, None
        elif w is None and key is not None:
            w = self.view.work.get(key)
        memo_key = ("signal", sig, key)
        hit = self.view.memo.get(memo_key)
        if hit is None:
            hit = self._compute(sig, decl, key, w)
            self.view.memo[memo_key] = hit
        if (sig, key) not in self._seen:
            self._seen.add((sig, key))
            self.trace.append({"signal": sig, "subject": key, "value": hit[0], "detail": hit[1]})
        return hit

    def _compute(self, sig: str, decl: dict, key, w) -> tuple:
        if decl.get("niega"):
            v, d = self.value(decl["niega"], key, w)
            return not3(v), f"not {decl['niega']}: {d}"
        if decl.get("ambito") == "item":
            if not isinstance(w, dict):
                return None, f"{sig} is an item signal: it needs an item ({key} is not one)"
            if w.get("unreadable"):
                return None, f"the work record of {key} cannot be read"
        fn = EVALUATORS.get(sig)
        if fn is None:
            return None, f"signal {sig} has no evaluator"
        try:
            v, d = fn(self, key, w)
        except Exception as exc:  # an evaluator that raises is unknown, never False (§5.2)
            return None, f"{type(exc).__name__}: {exc}"
        return (None if v is None else bool(v)), str(d)

    def hecho(self, node: dict, key=None, w=None) -> tuple:
        sigs = node.get("hecho_si") or []
        if not sigs:
            return True, "a rest node: entering it is the transition"
        got = [(s, *self.value(s, key, w)) for s in sigs]
        return and3(*(v for _, v, _ in got)), "; ".join(f"{s}={_word(v)}: {d}" for s, v, d in got)


# --------------------------------------------------------------------------- the signals (§4.2)

def _snapshot_present(r: _Run, key, w):
    s = _snap(r.view)
    if s["snap"] is None:
        return False, r.view.snapshot_error or "no snapshot (state/snapshot.json)"
    if s["fetched"] is None:
        return False, f"the snapshot's fetched_at {s['fetched_at']!r} does not parse"
    return True, f"fetched {s['fetched_at']}"


def _snapshot_age(r: _Run, limit_key: str, limit_s, strict: bool):
    present, why = r.value("snapshot_present")
    if present is not True:
        return False, why
    s = _snap(r.view)
    age = r.view.now - s["fetched"]
    ok = (0 <= age < limit_s) if strict else (age <= limit_s)
    return ok, (f"fetched {s['fetched_at']}, {int(age)} s ago ({'within' if ok else 'beyond'} "
                f"{int(limit_s)} s: {limit_key}={_p(r.view, limit_key)})")


def _snapshot_fresh(r: _Run, key, w):
    # M2: < 60*MAX - 60, so the read of the previous tick is always stale: one read per tick
    return _snapshot_age(r, "SNAPSHOT_MAX_AGE_MIN",
                         60 * float(_p(r.view, "SNAPSHOT_MAX_AGE_MIN")) - 60, True)


def _snapshot_recent(r: _Run, key, w):
    return _snapshot_age(r, "TRIAGE_MAX_AGE_MIN", 60 * float(_p(r.view, "TRIAGE_MAX_AGE_MIN")),
                         False)


def _torn_slots(view: View) -> list[int]:
    """M-10: the slot files that cannot be used (unparseable, or malformed: M-8)."""
    return sorted(n for n, doc in view.slots.items() if doc.get("state") == "unreadable")


def _legacy_slots(r: _Run, key, w):
    torn = _torn_slots(r.view)
    v1 = sorted(n for n, doc in r.view.slots.items()
                if doc.get("schema") != 2 and n not in torn)
    if v1:
        return True, (f"slot file(s) {', '.join(map(str, v1))} without schema 2 (v1 slots: adopt "
                      "migrates them, §1.7)")
    if torn:   # M-10: it may be a torn v2 lease, never a v1 file to migrate
        return None, f"slots/{torn[0]} cannot be read: a v1 file or a torn lease (M-10)"
    return False, "every slot file is a v2 lease"


def _short(version) -> str:
    text = str(version)
    return text if text.startswith(("fetched:", "absent")) else text[:19] + "…"


def _marks_current(r: _Run, node: str):
    mark = r.view.marks.get(node) if isinstance(r.view.marks, dict) else None
    if not isinstance(mark, dict):
        return False, f"no marks.{node}: it has not run in v2"
    sources = state.WATERMARKS[node]
    stale = [src for src in sources if mark.get(src) != r.view.versions.get(src)]
    if stale:
        return False, "; ".join(f"marks.{node}.{src} {_short(mark.get(src))} != "
                                f"{_short(r.view.versions.get(src))}" for src in stale)
    return True, "; ".join(f"marks.{node}.{src} == {_short(r.view.versions.get(src))}"
                           for src in sources)


def _adopt_current(r: _Run, key, w):
    """Signal 5. An unreadable slot (legacy_slots None) is nothing adopt can migrate -
    migrate_v1 leaves it in place (M-10) - so it does not make adopt due: adopt would run every
    tick, and triage and select behind it never would."""
    current, why = _marks_current(r, "adopt")
    legacy, lwhy = r.value("legacy_slots")
    if current is True and legacy is True:
        return False, lwhy
    if current is True and legacy is None:
        return True, f"{why}; {lwhy}: not adopt's to migrate"
    return current, why


def _triage_current(r: _Run, key, w):
    return _marks_current(r, "triage")   # legacy_before is no watermark source (B6)


def _selection_current(r: _Run, key, w):
    sel = r.view.selection
    if not isinstance(sel, dict):
        return False, "no selection: select has not run"
    got = sel.get("inputs") if isinstance(sel.get("inputs"), dict) else {}
    stale = [src for src in state.WATERMARKS["select"] if got.get(src) != r.view.versions.get(src)]
    if stale:
        return False, f"selection.inputs differ from the state: {', '.join(stale)}"
    if sel.get("consumed_at") is not None:
        return False, f"consumed at {sel['consumed_at']} by {sel.get('consumed_by')}"
    return True, f"the selection of {sel.get('at')} is current and not consumed"


def _selection_picks_issue(r: _Run, key, w):
    current, why = r.value("selection_current")
    sel = r.view.selection if isinstance(r.view.selection, dict) else {}
    pick = sel.get("pick") if isinstance(sel.get("pick"), dict) else {}
    picks = pick.get("kind") == "issue" and _intv(pick.get("issue")) is not None
    what = f"it picks issue #{pick.get('issue')}" if picks else \
        f"it picks {pick.get('kind') or 'nothing'}" \
        + (f": {pick.get('reason')}" if pick.get("reason") else "")
    return and3(current, picks), what if current else why


def _claim_done(r: _Run, key, w):
    sel = r.view.selection
    at = sel.get("consumed_at") if isinstance(sel, dict) else None
    if at is not None:
        return True, f"consumed at {at} by {sel.get('consumed_by')}"
    return False, "the selection is not consumed" if isinstance(sel, dict) else "no selection"


def _newer(t, s: dict) -> bool:
    """QA-I-81, the one tie rule: a record whose time is at or after the snapshot's fetched_at is
    newer than the snapshot. Times have one-second resolution, so in a tie the snapshot's read
    may have started before the record was written, and the record wins: pr_published
    (W:published.at), item_gone (pr_known_since, created_at), pr_open and item_gone
    (W:gone.checked_at) all use this."""
    return t is not None and s["fetched"] is not None and t >= s["fetched"]


def _left(s: dict, since_text, what: str, field_name: str):
    since = _epoch(since_text)
    if since is None:
        return None, f"{what}, and {field_name} is unknown"
    if not _newer(since, s):
        return True, f"{what} of {s['fetched_at']}, after {field_name} {since_text}"
    return False, f"{what} of {s['fetched_at']}, not newer than {field_name} {since_text}"


def _open_by_close(s: dict, w: dict) -> str | None:
    """M-3: close.py re-read GitHub after the snapshot and found the item open (W:gone)."""
    gone = w.get("gone")
    if not isinstance(gone, dict) or gone.get("state") != "open":
        return None
    if not _newer(_epoch(gone.get("checked_at")), s):
        return None
    return f"close found it open at {gone['checked_at']}, after the snapshot of {s['fetched_at']}"


def _item_gone(r: _Run, key, w):
    s = _snap(r.view)
    if s["snap"] is None or s["fetched"] is None:
        return None, "no snapshot to compare with"
    refuted = _open_by_close(s, w)
    if refuted:
        return False, refuted
    pr = _intv(w.get("pr"))
    if pr is not None:
        if not s["prs_ok"]:
            return None, "the snapshot's prs is not a list (m-5)"
        if pr in s["prs"]:
            return False, f"PR #{pr} is open in the snapshot of {s['fetched_at']}"
        return _left(s, w.get("pr_known_since"), f"PR #{pr} is not in the open list",
                     "pr_known_since")
    issue = _intv(w.get("issue"))
    if issue is not None:
        if not s["issues_ok"]:
            return None, "the snapshot's issues is not a list (m-5)"
        if issue in s["issues"]:
            return False, f"issue #{issue} is open in the snapshot"
        return _left(s, w.get("created_at"), f"issue #{issue} is not in the open list",
                     "created_at")
    return False, "no PR and no issue: nothing can leave GitHub's open list"


def _item_closed(r: _Run, key, w):
    closed = w.get("closed")
    if closed:
        return True, f"closed ({closed.get('outcome') if isinstance(closed, dict) else closed})"
    return False, "open"


def _worktree_present(r: _Run, key, w):
    wt = w.get("worktree")
    if not wt:
        return False, "no worktree recorded"
    if not w.get("head"):
        return False, f"{wt}: no head measured (gone, or never measured)"
    on = w.get("on_branch")
    if on is True:
        return True, f"{wt} on {w.get('branch')} at {_s7(w.get('head'))}"
    if on is False:
        return False, f"HEAD of {wt} is not {w.get('branch')} (M11)"
    return None, f"{wt}: on_branch was not measured"


def _tree_clean(r: _Run, key, w):
    dirty = w.get("dirty")
    if dirty is False:
        return True, f"clean at {_s7(w.get('head'))} (measured {w.get('measured_at')})"
    if dirty is True:
        return False, (f"uncommitted changes in {w.get('worktree')} "
                       f"(measured {w.get('measured_at')})")
    return None, "the worktree was not measured"


def _head_in_sync(r: _Run, key, w):
    head, fork = w.get("head"), w.get("fork_head")
    if not head or not fork:
        return None, f"head {_s7(head)} / fork {_s7(fork)}: one is unknown"
    if head == fork:
        return True, f"head == fork {_s7(head)}"
    return False, f"head {_s7(head)} ≠ fork {_s7(fork)}"


def _pr_open(r: _Run, key, w):
    pr = _intv(w.get("pr"))
    if pr is None:
        return False, "no PR"
    s = _snap(r.view)
    if s["snap"] is None:
        return None, "no snapshot"
    refuted = _open_by_close(s, w)
    if refuted:   # M-3: a snapshot that missed an open PR never makes it look closed
        return True, f"PR #{pr}: {refuted}"
    if not s["prs_ok"]:
        return None, "the snapshot's prs is not a list (m-5)"
    if pr in s["prs"]:
        return True, f"PR #{pr} is open"
    return False, f"PR #{pr} is not in the snapshot's open list"


def _pr_published(r: _Run, key, w):
    s = _snap(r.view)
    opened, why = r.value("pr_open", key, w)
    pr = _intv(w.get("pr"))
    draft = s["prs"].get(pr, {}).get("draft") if opened is True else None
    visible = and3(opened, None if not isinstance(draft, bool) else not draft)
    pub = w.get("published") if isinstance(w.get("published"), dict) else {}
    ours = False
    if pub.get("mode") in ("create", "ready"):   # at or after the snapshot: ours (QA-I-81)
        ours = s["snap"] is None or _newer(_epoch(pub.get("at")), s)
    value = or3(visible, ours)
    if ours:
        return value, (f"published ({pub.get('mode')}) at {pub.get('at')}, not before the "
                       "snapshot")
    if opened is True:
        return value, f"PR #{pr} is open and {'a draft' if draft else 'ready'}" \
            if isinstance(draft, bool) else f"PR #{pr} is open; draft unknown"
    return value, why


def _pr_conflicts(r: _Run, key, w):
    pr = _intv(w.get("pr"))
    if pr is None:
        return False, "no PR: nothing to conflict with (B4)"
    s = _snap(r.view)
    if s["snap"] is None:
        return None, "no snapshot"
    if not s["prs_ok"]:
        return None, "the snapshot's prs is not a list (m-5)"
    entry = s["prs"].get(pr)
    if entry is None:
        return None, f"PR #{pr} is not in the snapshot"
    fork = w.get("fork_head")
    if not fork or entry.get("sha") != fork:
        return None, f"the snapshot saw {_s7(entry.get('sha'))}, the fork head is {_s7(fork)}"
    merge = entry.get("mergeable")
    if merge is False:
        return True, f"GitHub cannot merge {_s7(fork)} (mergeable false)"
    if merge is True:
        return False, f"mergeable at {_s7(fork)}"
    return None, "mergeable is null: GitHub has not computed it"


def _draft_idle(r: _Run, key, w):
    pr = _intv(w.get("pr"))
    if pr is None:
        return False, "no PR"
    s = _snap(r.view)
    if s["snap"] is None:
        return None, "no snapshot"
    if not s["prs_ok"]:
        return None, "the snapshot's prs is not a list (m-5)"
    entry = s["prs"].get(pr)
    if entry is None:
        return False, f"PR #{pr} is not open"
    if entry.get("draft") is not True:
        return False, f"PR #{pr} is not a draft"
    updated = entry.get("updated_at")
    t = _epoch(updated)
    if t is None:
        return None, f"PR #{pr}: updated_at {updated!r} does not parse"
    days = float(_p(r.view, "CLAIM_IDLE_DAYS"))
    idle = (r.view.now - t) / 86400
    if idle < days:
        return False, f"draft PR #{pr} moved {idle:.1f} days ago (< CLAIM_IDLE_DAYS {days:g})"
    for qid, q in sorted(r.view.answers.items()):
        if isinstance(q, dict) and q.get("subject") == key and q.get("source") == "draft-idle" \
                and q.get("about") == updated and q.get("answer") not in (None, ""):
            return False, f"{qid} acknowledged this draft, idle since {updated}"
    return True, f"draft PR #{pr} idle since {updated} ({idle:.1f} days >= {days:g})"


def _issue_changes(r: _Run, w) -> tuple[dict, list]:
    s = _snap(r.view)
    bodies = w.get("issue_bodies") if isinstance(w.get("issue_bodies"), dict) else {}
    changed, unknown = {}, []
    for n, sha in sorted(bodies.items()):
        entry = s["issues"].get(_intv(n))
        if entry is None:
            continue   # no longer open: close and the brief say what that means
        now_sha = entry.get("body_sha256")
        if not now_sha:
            unknown.append(str(n))
        elif now_sha != sha:
            changed[str(n)] = now_sha
    return changed, unknown


def _issue_body_changed(r: _Run, key, w):
    if not (isinstance(w.get("issue_bodies"), dict) and w["issue_bodies"]):
        return False, "no issue body recorded"
    if _snap(r.view)["snap"] is None:
        return None, "no snapshot"
    if not _snap(r.view)["issues_ok"]:
        return None, "the snapshot's issues is not a list (m-5)"
    changed, unknown = _issue_changes(r, w)
    if changed:
        return True, "the body of " + ", ".join(f"#{n}" for n in changed) + " changed"
    if unknown:
        return None, f"the snapshot has no body sha for #{', #'.join(unknown)}"
    return False, "every open issue's body is the one recorded"


def _pr_body_present(r: _Run, key, w):
    rel = f"reports/work/{key}/pr-body.md"
    if r.view.files.get(rel):
        return True, f"{rel} exists"
    return False, f"{rel} is missing or empty"


def _tasks_ready(r: _Run, key, w):
    ready = rules.tasks_ready_for(w, r.view.queue)
    if ready:
        ids = [t.get("id") for t in ready]
        return True, f"{len(ids)} task(s): {', '.join(ids[:4])}" + (" …" if len(ids) > 4 else "")
    return False, "no new, non-legacy CodeRabbit task of this item"


def _round_capacity(r: _Run, key, w):
    fix = r.ix["nodes"].get("fix")
    if fix is None:
        return None, "the graph has no fix node"
    mode, why = _effective_mode(r.view, fix)
    if mode == "auto":
        ok, detail = _slot_capacity(r.view)
        return ok, f"fix runs automatically: {detail}"
    ok, detail = _manual_capacity(r.view)
    return ok, f"fix runs manual ({why}): {detail}"


def _round_open(r: _Run, key, w):
    rnd = _round(w)
    if rnd is None:
        return False, "no round"
    if rnd.get("closed_at") is None:
        return True, f"round {rnd.get('n')} open since {rnd.get('taken_at')}"
    return False, f"round {rnd.get('n')} closed at {rnd.get('closed_at')}"


def _round_closed(r: _Run, key, w):
    rnd = _round(w)
    if rnd is None:
        return False, "no round"
    if rnd.get("closed_at") is not None:
        return True, f"round {rnd.get('n')} closed at {rnd['closed_at']}"
    return False, f"round {rnd.get('n')} is open"


def _brief_current(r: _Run, key, w):
    brief = w.get("brief") if isinstance(w.get("brief"), dict) else None
    if brief is None or brief.get("inputs") is None:
        return False, "no brief"
    if not _round_is_open(w) and _snap(r.view)["snap"] is None:
        return None, "an issue's brief needs the snapshot's body: no snapshot"
    item = w if w.get("key") == key else {**w, "key": key}
    want = rules.brief_inputs(item, r.view.queue, r.view.snapshot, r.view.answers)
    got = brief.get("inputs")
    if got != want:
        diff = sorted(k for k in set(want) | set(got) if got.get(k) != want.get(k)) \
            if isinstance(got, dict) else ["inputs"]
        return False, f"the brief's inputs differ: {', '.join(diff)}"
    path = brief.get("path")
    if not path or not r.view.files.get(str(path)):
        return False, f"the brief {path} is missing"
    return True, f"{path} is current"


def _pending(node: str, statuses: frozenset):
    """hecho_si of a producer node: its result carries the visit the item will have (visit+1)."""
    def fn(r: _Run, key, w):
        res, want = _result(w, node), _visit(w) + 1
        if res is None:
            return False, f"no {node} result"
        if res.get("visit") != want:
            return False, f"results.{node} is of visit {res.get('visit')}, not {want}"
        if res.get("status") not in statuses:
            return False, f"results.{node} of visit {want}: {res.get('status')}"
        return True, f"results.{node} of visit {want}: {res.get('status')}"
    return fn


def _current_result(w: dict, node: str):
    res, v = _result(w, node), _visit(w)
    if res is None or res.get("visit") != v:
        return None, f"no {node} result of visit {v}"
    return res, ""


def _fix_done(r: _Run, key, w):
    res, why = _current_result(w, "fix")
    if res is None:
        return False, why
    if res.get("status") not in rules.DONE_OK:
        return False, f"results.fix of visit {_visit(w)}: {res.get('status')}"
    start, head = (_round(w) or {}).get("from_head"), w.get("head")
    if not head or not start:
        return None, f"head {_s7(head)} / round.from_head {_s7(start)}: unknown"
    if head != start:
        return True, (f"results.fix of visit {_visit(w)} {res['status']}, head {_s7(head)} "
                      "≠ from "
                      f"{_s7(start)}")
    return False, f"results.fix {res['status']}, but the head is still {_s7(start)}"


def _round_all_dismissed(r: _Run, key, w):
    res, why = _current_result(w, "fix")
    if res is None or res.get("status") not in rules.DONE_OK:
        return False, why or f"results.fix: {res.get('status')}"
    rnd = _round(w)
    if rnd is None:
        return False, "no round"
    head, start = w.get("head"), rnd.get("from_head")
    if not head or not start:
        return None, "head or round.from_head unknown"
    if head != start:
        return False, f"the head moved ({_s7(start)} → {_s7(head)})"
    tasks = list(rnd.get("tasks") or [])
    outcomes = rnd.get("outcomes") if isinstance(rnd.get("outcomes"), dict) else {}
    if not tasks:
        return False, "the round has no task"
    if all(isinstance(outcomes.get(t), dict) and outcomes[t].get("outcome") == "dismissed"
           for t in tasks):
        return True, f"every task of round {rnd.get('n')} is dismissed"
    return False, "not every task of the round is dismissed"


def _agent_blocked(r: _Run, key, w):
    here = w.get("node")
    node = r.ix["nodes"].get(here)
    if not node or node.get("kind") != "agent":
        return False, f"{here} is no agent node"
    res, why = _current_result(w, here)
    if res is None:
        return False, why
    if res.get("status") in BLOCKED:
        return True, f"results.{here} of visit {_visit(w)}: {res['status']}"
    return False, f"results.{here} of visit {_visit(w)}: {res.get('status')}"


def _implement_done(r: _Run, key, w):
    res, why = _current_result(w, "implement")
    if res is None:
        return False, why
    if res.get("status") not in rules.DONE_OK:
        return False, f"results.implement: {res.get('status')}"
    progress = res.get("progress")
    detail = f"results.implement of visit {_visit(w)} {res['status']}, progress {progress}"
    return (progress if isinstance(progress, bool) else None), detail


def _review_colour(colour: str):
    def fn(r: _Run, key, w):
        tree, v = w.get("head_tree"), _verdict(w, "review")
        if not tree:
            return None, "head_tree not measured"
        if v is None:
            return False, "no review verdict"
        if v.get("tree") != tree:
            return False, f"the review is of tree {_s7(v.get('tree'))}, the tree is {_s7(tree)}"
        return v.get("verdict") == colour, f"review {v.get('verdict')} for tree {_s7(tree)}"
    return fn


def _review_finished(r: _Run, key, w):
    tree, v = w.get("head_tree"), _verdict(w, "review")
    verdict = None if not tree else (v is not None and v.get("tree") == tree
                                     and v.get("verdict") in ("green", "red"))
    res = _result(w, "review")
    blocked = res is not None and res.get("visit") == _visit(w) + 1 \
        and res.get("status") in BLOCKED
    value = or3(verdict, blocked)
    if blocked:
        return value, f"results.review of visit {_visit(w) + 1}: {res.get('status')}"
    if verdict:
        return value, f"review {v.get('verdict')} for tree {_s7(tree)}"
    return value, "no review verdict for this tree" if tree else "head_tree not measured"


def _asked(offset: int):
    """ask_result (pending, +1) and question_answered (current, +0): this visit's question (M5)."""
    def fn(r: _Run, key, w):
        qid = rules.ask_id(key, _visit(w) + offset)
        q = r.view.answers.get(qid)
        if isinstance(q, dict) and q.get("answer") not in (None, ""):
            return True, f"{qid} answered at {q.get('answer_at')}"
        return False, f"{qid} is not answered" if isinstance(q, dict) else f"no question {qid}"
    return fn


def _verdict_current(kind: str):
    def fn(r: _Run, key, w):
        tree, v = w.get("head_tree"), _verdict(w, kind)
        if not tree:
            return None, "head_tree not measured"
        if v is None:
            return False, f"no {kind} verdict"
        if v.get("tree") != tree:
            return False, (f"the {kind} verdict is of tree {_s7(v.get('tree'))}, "
                           f"the tree is {_s7(tree)}")
        if v.get("verdict") not in ("green", "red"):
            return False, f"{kind} {v.get('verdict')} for tree {_s7(tree)}: no verdict"
        return True, f"{kind} {v['verdict']} for tree {_s7(tree)} (at {_s7(v.get('sha'))})"
    return fn


def _verdict_colour(kind: str, colour: str):
    def fn(r: _Run, key, w):
        current, why = r.value(f"{kind}_current", key, w)
        if current is not True:
            return current, why
        return _verdict(w, kind).get("verdict") == colour, why
    return fn


def _behind_base(r: _Run, key, w):
    current, why = r.value("fast_current", key, w)
    if current is not True:
        return None, f"no current fast verdict ({why})"
    behind = _verdict(w, "fast").get("behind")
    if not _isint(behind):
        return None, "the fast verdict did not measure behind"
    return behind > 0, f"{behind} commit(s) behind the fetched base"


def _rebase_required(r: _Run, key, w):
    behind = r.value("behind_base", key, w)[0]
    published = r.value("pr_published", key, w)[0]
    conflicts = r.value("pr_conflicts", key, w)[0]
    return and3(behind, or3(not3(published), conflicts)), \
        (f"behind_base={_word(behind)}, pr_published={_word(published)}, "
         f"pr_conflicts={_word(conflicts)} (B4)")


def _e2e_required(r: _Run, key, w):
    current = r.value("fast_current", key, w)[0]
    files = _verdict(w, "fast").get("files") if current is True else None
    files = files if isinstance(files, list) else None
    gate = _p(r.view, "E2E_GATE")
    value = rules.e2e_required(gate, files, True, _p(r.view, "E2E_GEOMETRY_PATHS"))
    if value is None:
        return None, (f"E2E_GATE={gate!r} with " + ("no current fast verdict" if files is None
                                                    else f"{len(files)} file(s)")
                      + ": unknown (F43)")
    return value, f"E2E_GATE={gate}" + ("" if files is None else f", {len(files)} file(s)")


def _e2e_ok(r: _Run, key, w):
    required, why = r.value("e2e_required", key, w)
    if required is False:
        return True, f"no e2e required ({why})"
    if required is None:
        return None, why
    green, gwhy = r.value("e2e_green", key, w)
    return green, f"e2e required: {gwhy}"


def _published_current(r: _Run, key, w):
    pub = w.get("published") if isinstance(w.get("published"), dict) else None
    if pub is None:
        return False, "nothing published"
    tree, fork = w.get("head_tree"), w.get("fork_head")
    if not tree or not fork:
        return None, "head_tree or fork_head unknown"
    if pub.get("tree") != tree:
        return False, f"the publication is of tree {_s7(pub.get('tree'))}, the tree is {_s7(tree)}"
    if pub.get("sha") != fork:
        return False, f"published {_s7(pub.get('sha'))}, the fork head is {_s7(fork)}"
    if _round_is_open(w):   # M-1: the one rule reply.py and task.py done use too
        mine = rules.published_for_round(w)
        if mine is not True:
            return mine, f"{_why_not_this_round(w, pub)} (rules.published_for_round)"
        return True, (f"published {_s7(pub['sha'])} ({pub.get('mode')}) in round "
                      f"{_round(w).get('n')}: the tree and the fork head")
    return True, f"published {_s7(pub['sha'])} ({pub.get('mode')}): the tree and the fork head"


def _why_not_this_round(w: dict, pub: dict) -> str:
    """Why the publication is not this round's (published_for_round False or None), in words."""
    rnd = _round(w) or {}
    head = f"published {_s7(pub.get('sha'))} at {pub.get('at')}"
    taken, at = _epoch(rnd.get("taken_at")), _epoch(pub.get("at"))
    if taken is None or at is None:
        return f"{head}: its time or round {rnd.get('n')}'s taken_at is unknown"
    if at < taken:
        return f"{head}, before round {rnd.get('n')} taken at {rnd.get('taken_at')}"
    start = rnd.get("from_tree")
    if start and pub.get("tree") == start:   # the M-1 residue: the accepted fix was discarded
        return (f"{head}, in round {rnd.get('n')}, but of the round's starting tree "
                f"{_s7(start)}: the accepted fix is not in it")
    return f"{head}, in round {rnd.get('n')}, but of tree {_s7(pub.get('tree'))}"


def _replied(r: _Run, key, w):
    opened, why = r.value("round_open", key, w)
    if opened is not True:
        return opened, why
    rnd = _round(w)
    outcomes = rnd.get("outcomes") if isinstance(rnd.get("outcomes"), dict) else {}
    replies = rnd.get("replies") if isinstance(rnd.get("replies"), dict) else {}
    todo = sorted(t for t in outcomes if t not in replies)
    if todo:
        return False, f"no reply yet for {', '.join(todo)}"
    return True, f"every task with an outcome has its reply ({len(replies)})"


def _sha(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _vouch_hint(key, w) -> str:
    """What a human does about a fork the loop does not vouch for (QA-I-06): the question names
    it, because only a human may vouch (C-1)."""
    if _sha(w.get("fork_head")) is None:
        return (f"no fork head is known: push the branch if the fork has none (adopt then "
                f"records it), else sync the worktree with it and run "
                f"python3 bin/work.py vouch {key}")
    return (f"look at the fork's {_s7(w.get('fork_head'))}, sync the worktree with it, then "
            f"python3 bin/work.py vouch {key}")


def _fork_expect_known(r: _Run, key, w):
    """Signal 52 (M-2): W:fork_expect only - round.from_fork vouches for nothing. A precondition
    of the publications and, before fork_unmoved, of rebase and take: False is human-only, so a
    fork nobody vouched for escalates with the way out instead of waiting forever (QA-I-06)."""
    fe = _sha(w.get("fork_expect"))
    if fe is not None:
        return True, f"fork_expect {_s7(fe)}"
    if _sha(w.get("fork_head")) is None:   # NR-20: a failed read; the next one decides
        return None, ("neither fork_expect nor fork_head is known: the fork could not be read, "
                      f"or it has no branch yet - {_vouch_hint(key, w)}")
    return False, f"the loop vouches for no fork head (B3): {_vouch_hint(key, w)}"


def _fork_unmoved(r: _Run, key, w):
    """Signal 53 (C-1): the fork is where the loop last vouched it to be. A fork someone else
    moved stops rebase and take (HUMAN_ONLY): only `work.py vouch` re-vouches, never an advance."""
    head, expect = _sha(w.get("fork_head")), _sha(w.get("fork_expect"))
    if head is None or expect is None:
        return None, f"fork_head {_s7(head)} / fork_expect {_s7(expect)}: one is unknown"
    if head == expect:
        return True, f"the fork is at {_s7(head)}, the head the loop vouched for"
    return False, (f"the fork moved to {_s7(head)}; the loop vouched for {_s7(expect)}: "
                   f"{_vouch_hint(key, w)}")


def _fix_in_worktree(r: _Run, key, w):
    """Signal 54 (M-1, NR-4, I8; option B): while a task of the open round is fixed, the accepted
    fix (round.fix_head) is in the worktree - W:fix_in_worktree, which work.measure measures as
    `merge-base --is-ancestor <fix_head> HEAD` (or HEAD's tree is round.fix_tree). A
    precondition (HUMAN_ONLY) of publish-update and of rebase: a reset that dropped the fix - to
    the round's starting tree or to any other - never converges into a publication without it
    (I8) nor into a reply that cites it, and no recorded rebase moves round.fix_head onto a head
    without it (driver seed 20). With no fixed task it does
    not apply (True); a fix accepted before round.fix_head was recorded is checked by its tree
    only (False when the worktree is back at round.from_tree); an unmeasured worktree
    (W:fix_in_worktree null) waits for the next measure (None)."""
    rnd = _round(w)
    if rnd is None or rnd.get("closed_at") is not None:
        return True, "no open round: no accepted fix to keep"
    outcomes = rnd.get("outcomes") if isinstance(rnd.get("outcomes"), dict) else {}
    if not any(isinstance(o, dict) and o.get("outcome") == "fixed" for o in outcomes.values()):
        return True, "no task of the round is fixed: no accepted fix to keep"
    fix = _sha(rnd.get("fix_head"))
    abandon = f"or abandon the round with python3 bin/work.py move {key} --node waiting --why …"
    if fix is None:   # accepted before round.fix_head was recorded: nothing to measure it by
        start = _sha(rnd.get("from_tree"))
        if start is not None and w.get("head_tree") == start:   # but its loss is visible
            return False, (f"the worktree is back at the round's starting tree {_s7(start)}: the "
                           f"accepted fix is no longer in it: restore it, {abandon}")
        return True, ("the round's accepted fix has no recorded head (round.fix_head, a round "
                      "from before it was recorded): not checked")
    measured = w.get("fix_in_worktree")
    if measured is True:
        return True, f"the accepted fix {_s7(fix)} is in the worktree"
    if measured is False:
        return False, (f"the accepted fix {_s7(fix)} is no longer in the worktree: restore it "
                       f"(git cherry-pick / reset to it), {abandon}")
    return None, (f"the worktree is not measured against the accepted fix {_s7(fix)} yet: it "
                  "waits for the next measure")


def _not(of: str):
    def fn(r: _Run, key, w):
        v, why = r.value(of, key, w)
        return not3(v), f"not {of}: {why}"
    return fn


EVALUATORS = {
    "snapshot_present": _snapshot_present, "snapshot_fresh": _snapshot_fresh,
    "snapshot_recent": _snapshot_recent, "legacy_slots": _legacy_slots,
    "adopt_current": _adopt_current, "triage_current": _triage_current,
    "selection_current": _selection_current, "selection_picks_issue": _selection_picks_issue,
    "claim_done": _claim_done, "item_gone": _item_gone, "item_closed": _item_closed,
    "worktree_present": _worktree_present, "tree_clean": _tree_clean,
    "head_in_sync": _head_in_sync, "pr_open": _pr_open, "pr_published": _pr_published,
    "pr_conflicts": _pr_conflicts, "draft_idle": _draft_idle,
    "issue_body_changed": _issue_body_changed, "pr_body_present": _pr_body_present,
    "tasks_ready": _tasks_ready, "round_capacity": _round_capacity, "round_open": _round_open,
    "round_closed": _round_closed, "brief_current": _brief_current,
    "brief_stale": _not("brief_current"),
    "fix_result": _pending("fix", rules.TERMINAL), "fix_done": _fix_done,
    "round_all_dismissed": _round_all_dismissed, "agent_blocked": _agent_blocked,
    "implement_result": _pending("implement", rules.TERMINAL), "implement_done": _implement_done,
    "review_finished": _review_finished, "review_green": _review_colour("green"),
    "review_red": _review_colour("red"), "rebase_result": _pending("rebase", rules.DONE_OK),
    "ask_result": _asked(1), "question_answered": _asked(0),
    "fast_current": _verdict_current("fast"), "fast_stale": _not("fast_current"),
    "fast_green": _verdict_colour("fast", "green"), "fast_red": _verdict_colour("fast", "red"),
    "behind_base": _behind_base, "rebase_required": _rebase_required,
    "e2e_required": _e2e_required, "e2e_current": _verdict_current("e2e"),
    "e2e_green": _verdict_colour("e2e", "green"), "e2e_red": _verdict_colour("e2e", "red"),
    "e2e_ok": _e2e_ok, "published_current": _published_current, "replied": _replied,
    "fork_expect_known": _fork_expect_known, "fork_unmoved": _fork_unmoved,
    "fix_in_worktree": _fix_in_worktree,
}


# ---------------------------------------------------------------------- the gates (§4.2, §5.4)

def _slot_capacity(view: View) -> tuple:
    """slot_free, (value, detail): what lease.acquire would grant now."""
    return _slot_state(view)[:2]


def _slot_state(view: View) -> tuple:
    """slot_free with the leases that hold the slots (M-4 names them): (value, detail, leases).
    It refuses a v1 file in 1..SLOTS; an unreadable slot file makes it unknown (M-10:
    lease.acquire raises SlotUnreadable while one exists)."""
    slots_max = int(_p(view, "SLOTS"))
    torn = _torn_slots(view)
    leases = [str(doc.get("lease")) for _n, doc in sorted(view.slots.items())
              if doc.get("schema") == 2 and doc.get("state") in LIVE]
    v1 = [n for n, doc in sorted(view.slots.items())
          if doc.get("schema") != 2 and n not in torn and n <= slots_max]
    if torn:
        return None, f"slots/{torn[0]} cannot be read: its holder is unknown (M-10)", leases
    if v1:
        return False, f"slots/{v1[0]} is a v1 slot file (adopt migrates it, §1.7)", leases
    if len(leases) >= slots_max:
        return False, (f"no free slot ({len(leases)}/{slots_max} leased: "
                       f"{', '.join(leases[:4])})"), leases
    if not any(n not in view.slots or (view.slots[n].get("schema") == 2
                                       and view.slots[n].get("state") == "free")
               for n in range(1, slots_max + 1)):
        return False, f"no free slot among 1..{slots_max}", leases
    return True, f"{len(leases)}/{slots_max} slot(s) leased", leases


def _holds_manual_slot(view: View, t: dict) -> bool:
    """RN-3: an open manual task holds the manual slot while its item is open and still at the
    visit it was made for (t.visit == W:visit + 1). A task its item has moved past - a work.py
    move, an advance - holds nothing, nor does one of a closed or unknown item; the task of an
    item that cannot be read still holds it (unknown is never free). W:next is no test: a step
    tried and refuted at the same visit (a close that found the PR open) rewrites it, and the
    task is still the item's next step."""
    w = view.work.get(t.get("subject")) if isinstance(t.get("subject"), str) else None
    if not isinstance(w, dict):
        return False                 # no such item: nothing waits on it
    if w.get("unreadable"):
        return True
    if w.get("closed"):
        return False
    return t.get("visit") == _visit(w) + 1


def _manual_capacity(view: View) -> tuple:
    """manual_free (M3), (value, detail): a manual slot is free."""
    return _manual_state(view)[:2]


def _manual_state(view: View) -> tuple:
    """manual_free with the task ids that hold the slots (M-4 names them): the manual tasks of
    agent nodes that hold a manual slot (RN-3) < MANUAL_SLOTS, apart from SLOTS -
    (value, detail, task ids)."""
    agents = {n["id"] for n in view.graph["nodos"] if n.get("kind") == "agent"}
    live, stale = [], []
    for t in view.queue:
        if isinstance(t, dict) and t.get("kind") == "manual" and t.get("status") in OPEN_TASK \
                and isinstance(t.get("node"), str) and t["node"] in agents:
            (live if _holds_manual_slot(view, t) else stale).append(str(t.get("id")))
    cap = int(_p(view, "MANUAL_SLOTS"))
    detail = (f"{len(live)}/{cap} manual task(s) of agent nodes open"
              + (f": {', '.join(live[:3])}" if live else "")
              + (f" ({len(stale)} left at an old visit hold none: {', '.join(stale[:3])})"
                 if stale else ""))
    return len(live) < cap, detail, live


def _live_backoff(entry, now: float) -> str | None:
    """A backoff holds while its until is ahead, or when it is escalated with no until (until a
    human resumes). An escalated entry whose until passed lets the node try again: a global
    node's escalation keeps it running at the cap (Minor 25)."""
    if not isinstance(entry, dict):
        return None
    until = entry.get("until")
    t = _epoch(until)
    if t is not None and t > now:
        return f"until {until} ({entry.get('failures')} failure(s))"
    if entry.get("escalated") and until is None:
        return f"escalated, until a human runs work.py resume ({entry.get('failures')} failure(s))"
    return None


def _node_backoff(view: View, nid: str, key) -> str | None:
    k = key or "-"
    live = _live_backoff(view.backoff.get(f"node:{nid}:{k}"), view.now)
    if live:
        return f"backoff {live} (node_backoff)"
    att = view.attempts.get(f"{nid}:{k}")
    if isinstance(att, dict):
        t = _epoch(att.get("retry_after"))
        if t is not None and t > view.now:
            return (f"backoff: retry after {att['retry_after']} (attempt {att.get('count')}"
                    + (f": {att.get('last_error')}" if att.get("last_error") else "")
                    + ", node_backoff)")
    return None


def _model(view: View, node: dict) -> str | None:
    req = node.get("requiere") or []
    return rules.agent_model(_policy(view), req[0]) if req else None


def _effective_mode(view: View, node: dict) -> tuple[str, str]:
    """manual: modo manual (D3), a MODEL_* unset or the literal manual (D2, the ops note), or a
    cooling provider (M7). Else auto."""
    if node.get("modo") == "manual":
        return "manual", "modo manual (D3)"
    pol = _policy(view)
    for key in node.get("requiere") or []:
        if key.startswith("MODEL_"):
            if rules.agent_model(pol, key) is None:
                raw = pol.get(key)
                if raw is not None and str(raw).strip().lower() == rules.MANUAL_MODEL:
                    return "manual", f"{key}=manual"
                return "manual", f"{key} is not set (D2)"
        elif pol.get(key) in (None, ""):
            return "manual", f"{key} is not set (D2)"
    if (node.get("si_6") or {}).get("backoff") == "provider":
        model = _model(view, node)
        if model and rules.provider_cooling(view.backoff.get(f"provider:{model}"), pol, view.now):
            return "manual", f"provider {model} cooling (D2)"
    return "auto", "automatic"


def _open_manual(view: View, nid: str, subject, run_visit) -> dict | None:
    for t in view.queue:
        if isinstance(t, dict) and t.get("kind") == "manual" and t.get("status") in OPEN_TASK \
                and t.get("node") == nid and t.get("subject") == subject \
                and t.get("visit") == run_visit:
            return t
    return None


def _manual_id(view: View, nid: str, subject, sha, run_visit) -> tuple[str, int]:
    """rules.manual_task_id with k = the tasks that hold the base id or one of its -r<k> (B2,
    M7). A prefix match alone would count -v30 as a retry of -v3."""
    base = rules.manual_task_id(nid, subject, sha, run_visit)
    k = sum(1 for t in view.queue if isinstance(t, dict) and isinstance(t.get("id"), str)
            and (t["id"] == base or t["id"].startswith(base + "-r")))
    return rules.manual_task_id(nid, subject, sha, run_visit, retry=k), k


def _busy(view: View, key: str, w: dict) -> str | None:
    """item_busy (B5): a lease holds it, a running marker is not known dead, or a result of it
    is not consumed yet."""
    for n, doc in sorted(view.slots.items()):
        if doc.get("schema") == 2 and doc.get("state") in LIVE \
                and isinstance(doc.get("holder"), dict) and doc["holder"].get("subject") == key:
            return f"busy: lease {doc.get('lease')} ({doc['holder'].get('node')}) holds slot {n}"
    torn = _torn_slots(view)
    if torn:   # M-10: its holder is unknown, so it may be this item: no step starts for anyone
        return (f"busy unknown: slots/{torn[0]} cannot be read, and its holder may be {key} "
                "(M-10: repair the slot file)")
    running = w.get("running")
    if isinstance(running, dict) and running and view.alive.get(f"running:{key}") is not False:
        return (f"busy: {running.get('node')} running since {running.get('since')} "
                f"(pid {running.get('pid')})")
    for rid in sorted(view.results):
        if isinstance(view.results[rid], dict) and view.results[rid].get("subject") == key:
            return f"busy: result {rid} not consumed"
    return None


def _wake(run: _Run, key: str, w: dict, parked: dict) -> tuple[bool, str]:
    """M6: result → the parked node's outcome is recorded; answer → ask_result; cooldown → the
    provider settled (rules.provider_withdrawable); human (or anything else) → never."""
    how = parked.get("wake_on")
    node = run.ix["nodes"].get(parked.get("node"))
    if how == "result":
        if node is None:
            return False, f"parked.node {parked.get('node')!r} is no node"
        done, why = run.hecho(node, key, w)
        return done is True, f"{node['id']}: {why}"
    if how == "answer":
        done, why = run.value("ask_result", key, w)
        return done is True, why
    if how == "cooldown":
        model = _model(run.view, node) if node else None
        settled = rules.provider_withdrawable(run.view.backoff.get(f"provider:{model}"),
                                              _policy(run.view), run.view.now)
        return settled, f"provider {model} {'settled' if settled else 'still cooling'}"
    if how == "capacity":   # REG-3: the free capacity ends it, no human step
        wakes = _capacity_wakes(run.view)
        if key in wakes:
            return True, wakes[key]
        if node is None:
            return False, f"parked.node {parked.get('node')!r} is no node"
        need = _capacity_need(run.view, node)
        free, detail = _manual_capacity(run.view) if need == "manual" \
            else _slot_capacity(run.view)
        what = "a manual slot" if need == "manual" else "a slot"
        return False, (f"the free {what.split(' ', 1)[1]} wakes an item ahead of it first"
                       if free is True else f"waits for {what}: {detail}")
    return False, "a human ends it: work.py resume"


def _capacity_need(view: View, node: dict) -> str | None:
    """The capacity an agent step of node needs now: "manual" (a manual slot, when it runs
    manual), "slot" (a lease, when it spawns), or None."""
    mode, _ = _effective_mode(view, node)
    if mode == "manual":
        return "manual" if node.get("kind") == "agent" else None
    return "slot" if (node.get("recursos") or {}).get("slot") else None


def _capacity_wakes(view: View) -> dict:
    """REG-3: the capacity escalations (parked wake_on capacity) that the free capacity wakes
    now, {key: why} - in the work lane's priority order and no more than it can serve, so one
    free slot never wakes two waiters only one of them can use. The runner records each wake
    (the document's "woken"): it unparks the item, closes its question and restarts the stall
    clock, so a new wait escalates again later, once per visit."""
    got = view.memo.get("__wakes__")
    if got is not None:
        return got
    ix = _ix(view.graph)
    waiting = []
    for key, w in view.work.items():
        p = _parked(w) if isinstance(w, dict) and not w.get("unreadable") \
            and not w.get("closed") else None
        if p is not None and p.get("wake_on") == "capacity":
            waiting.append((_work_priority(view, key, w), key, p))
    free_manual, mwhy, live = _manual_state(view)
    free_slot, swhy, leases = _slot_state(view)
    slots_max = int(_p(view, "SLOTS"))
    open_slots = sum(1 for n in range(1, slots_max + 1) if n not in view.slots or (
        view.slots[n].get("schema") == 2 and view.slots[n].get("state") == "free"))
    room = {"manual": int(_p(view, "MANUAL_SLOTS")) - len(live) if free_manual is True else 0,
            "slot": min(open_slots, slots_max - len(leases)) if free_slot is True else 0}
    whys = {"manual": f"a manual slot is free ({mwhy})", "slot": f"a slot is free ({swhy})"}
    out: dict = {}
    for _order, key, p in sorted(waiting, key=lambda x: (x[0], x[1])):
        node = ix["nodes"].get(p.get("node")) if isinstance(p.get("node"), str) else None
        if node is None:
            continue
        need = _capacity_need(view, node)
        if need is None:
            out[key] = f"{node['id']} needs no capacity now"
        elif room[need] > 0:
            room[need] -= 1
            out[key] = whys[need]
    view.memo["__wakes__"] = out
    return out


def _woken(view: View) -> list:
    """The document's "woken" (REG-3): each capacity wait the free capacity ends now."""
    out = []
    for key, why in _capacity_wakes(view).items():
        p = _parked(view.work[key]) or {}
        out.append({"subject": key, "node": p.get("node"), "task": p.get("task"),
                    "since": p.get("since"), "why": why})
    return out


def _stall_clock(w: dict) -> tuple[float | None, str | None]:
    """Where the stall clock starts: max(node_since, stall_from) - work.py resume sets stall_from,
    so a cause that survives a resume at the same visit escalates again after STALL_AFTER_S, not
    at once and not never (v2.2)."""
    best = None, None
    for name in ("node_since", "stall_from"):
        t = _epoch(w.get(name))
        if t is not None and (best[0] is None or t > best[0]):
            best = t, w[name]
    return best


def _stalled(view: View, w: dict) -> tuple[bool, str]:
    """B7: no progress at this visit for STALL_AFTER_S, and not escalated at this visit yet."""
    start, since = _stall_clock(w)
    if start is None:
        return False, "node_since unknown"
    age, limit = view.now - start, float(_p(view, "STALL_AFTER_S"))
    if age < limit:
        return False, f"{int(age)} s at visit {_visit(w)} since {since}"
    if w.get("stall_visit") == w.get("visit"):
        return False, f"already escalated at visit {w.get('visit')}"
    return True, f"{int(age)} s at visit {_visit(w)} since {since} (STALL_AFTER_S {int(limit)})"


def _rounds_exhausted(view: View, node: dict, w) -> tuple[bool, str]:
    """F53, M4: entries of the node in this round; for a round-opening node, rounds since the
    last resume (rounds_base)."""
    m = node.get("max_rondas")
    if m is None or not isinstance(w, dict):
        return False, ""
    limit = int(_p(view, m)) if isinstance(m, str) else int(m)
    source = f" ({m})" if isinstance(m, str) else ""
    if node.get("inicia_ronda"):
        n = _intv((_round(w) or {}).get("n")) or 0
        base = _intv(w.get("rounds_base")) or 0
        return n - base >= limit, (f"round.n {n} - rounds_base {base} = {n - base} >= "
                                   f"max_rondas {limit}{source}")
    rondas = w.get("rondas") if isinstance(w.get("rondas"), dict) else {}
    used = _intv(rondas.get(node["id"])) or 0
    return used >= limit, f"rondas[{node['id']}] = {used} >= max_rondas {limit}{source}"


# --------------------------------------------------------------------------- deciding (§5.4)

@dataclass
class Considered:
    """What consider() concluded for one node and subject: ok with an accion, or a skip."""

    ok: bool
    node: str | None
    subject: str | None
    accion: str | None = None      # run | spawn | manual | advance | escalate
    why: str = ""                  # the decision's reason, or why it was skipped
    edge: dict | None = None
    literals: str = ""             # the holding edge's literals, as text
    reason: str | None = None      # manual: effective_mode's reason
    stall: bool = False            # an escalation of the stall rule (the runner sets stall_visit)
    next_edge: str | None = None   # B1: the edge W:next recorded
    capacity: bool = False         # escalate: a capacity wait - the runner parks it on the
    #                                capacity (wake_on capacity, REG-3), no human park


def _step(view: View, node: dict, key, w) -> dict:
    """The subject, visit, run_visit, sha and tree of running node for key (§5.3, §5.4)."""
    if isinstance(w, dict) and not w.get("unreadable"):
        v = _visit(w)
        return {"subject": key, "visit": v, "run_visit": v + 1, "sha": w.get("head"),
                "tree": w.get("head_tree")}
    if node.get("id") == CLAIM:
        sel = view.selection if isinstance(view.selection, dict) else {}
        pick = sel.get("pick") if isinstance(sel.get("pick"), dict) else {}
        issue = _intv(pick.get("issue")) if pick.get("kind") == "issue" else None
        return {"subject": rules.key_for_issue(issue) if issue is not None else None, "visit": 0,
                "run_visit": 0, "sha": None, "tree": None}
    return {"subject": None, "visit": None, "run_visit": None, "sha": None, "tree": None}


def _consider(run: _Run, node: dict, key, w, edge=None) -> Considered:
    view, nid = run.view, node["id"]
    step = _step(view, node, key, w)
    subject = step["subject"]

    def skip(why: str) -> Considered:
        return Considered(False, nid, subject, why=why, edge=edge)

    def ok(accion: str, why: str, **extra) -> Considered:
        return Considered(True, nid, subject, accion=accion, why=why, edge=edge, **extra)

    def stalled() -> bool:
        """B7 for a wait at a working node: an item resting at a reposo node is not stuck, and
        while paused (§6.11) a stall waits for the resume instead of parking every item."""
        return w is not None and view.paused is None and not _at_rest(run, w) \
            and _stalled(view, w)[0]

    done, done_why = run.hecho(node, key, w)
    if done is True:   # the outcome is recorded: advance, never run it again (I8)
        return ok("advance", f"{nid} done ({done_why})") if w is not None \
            else skip(f"done: {done_why}")
    for p in node.get("precondiciones") or []:
        value, why = run.value(p, key, w)
        if value is not True:
            # B7: only a human can restore a HUMAN_ONLY precondition - False at any node (a
            # moved fork at waiting, C-1), unknown only at a working node (m-1)
            if w is not None and p in HUMAN_ONLY and view.paused is None \
                    and (value is False or not _at_rest(run, w)) and _stalled(view, w)[0]:
                what = f"{p} is False" if value is False else f"could not measure {p}"
                return ok("escalate", f"stalled: {what} since {_stall_clock(w)[1]} ({why})",
                          stall=True)
            return skip(f"precondition {p}={_word(value)}: {why}")
    refusal = rules.pause_refusal(node) if view.paused is not None else None
    if refusal:   # F15, M-5: by role (an agent, a GitHub-writing script, claim), then by label
        return skip(f"paused ({view.pause_mode}): {refusal}")
    if node.get("implemented") is False:   # F14: skipped and reported, never a block
        return skip("not implemented")
    exhausted, ewhy = _rounds_exhausted(view, node, w)
    if exhausted:
        if view.paused is not None:   # §6.11: no escalation while paused
            return skip(f"paused ({view.pause_mode}): rounds exhausted ({ewhy}); it escalates "
                        "after the resume")
        return ok("escalate", f"rounds exhausted: {ewhy}")
    if nid == CLAIM and subject is None:
        return skip("the selection names no issue")
    task = _open_manual(view, nid, subject, step["run_visit"])
    if task:   # one agent work per subject (M3), whatever mode the node is in now
        return skip(f"waiting for manual task {task.get('id')}")
    mode, reason = _effective_mode(view, node)
    if mode == "manual":
        if view.paused is not None:   # D-f: a manual task asks a human for new work
            return skip(f"paused ({view.pause_mode}): no manual task while paused (D-f)")
        if node.get("kind") == "agent":
            free, fwhy, holders = _manual_state(view)
            if not free:
                if stalled():   # M-4: a round never waits silently with its tasks taken
                    return ok("escalate", f"stalled: no manual slot (MANUAL_SLOTS) since "
                                          f"{_stall_clock(w)[1]}: held by "
                                          f"{', '.join(holders) or 'nothing readable'}",
                              stall=True, capacity=True)
                return skip(f"no manual slot (MANUAL_SLOTS): {fwhy} (manual_free)")
        return ok("manual", f"{nid} not done ({done_why}); manual: {reason}", reason=reason)
    backoff = _node_backoff(view, nid, subject if w is not None else None)
    if backoff:
        return skip(backoff)
    res = node.get("recursos") or {}
    if res.get("github"):
        live = _live_backoff(view.backoff.get("github"), view.now)
        if live:
            return skip(f"github backoff {live}")
    if res.get("slot"):
        free, fwhy, holders = _slot_state(view)
        if free is not True:
            if free is False and stalled():   # M-4
                return ok("escalate", f"stalled: no free slot (SLOTS) since "
                                      f"{_stall_clock(w)[1]}: held by "
                                      f"{', '.join(holders) or fwhy}", stall=True,
                          capacity=True)
            return skip(f"{fwhy} (slot_free)")
    return ok("spawn" if node.get("kind") == "agent" else "run", f"{nid} not done ({done_why})")


def _at_rest(run: _Run, w: dict) -> bool:
    """The item rests at a reposo node (waiting, claimed): a wait there is no stall."""
    here = w.get("node") if isinstance(w, dict) else None
    return isinstance(here, str) and (run.ix["nodes"].get(here) or {}).get("kind") == "reposo"


def _literal(sig: str, value, want: bool) -> str:
    return f"{sig}={_word(value)}" + ("" if want else " (si_no)")


def _holds(run: _Run, edge: dict, key, w) -> tuple[bool, list]:
    """si True, every si_todas True, every si_no False: an unknown never routes (§5.2)."""
    lits = []
    if isinstance(edge.get("si"), str):
        lits.append((edge["si"], run.value(edge["si"], key, w)[0], True))
    for sig in edge.get("si_todas") or []:
        lits.append((sig, run.value(sig, key, w)[0], True))
    for sig in edge.get("si_no") or []:
        lits.append((sig, run.value(sig, key, w)[0], False))
    return all((v is True) if want else (v is False) for _, v, want in lits), lits


def _first_edge(run: _Run, key, w, *, terminal_only: bool = False):
    """The '*' edges (minus excepto, the target, a terminal node), then the node's own, in file
    order: the first that holds decides (§4.1). terminal_only: a parked item still closes (E1)."""
    here = w.get("node")
    node = run.ix["nodes"][here]
    tried = []
    for e in run.ix["star"]:
        target = run.ix["nodes"].get(e["a"])
        if here == e["a"] or here in (e.get("excepto") or []) or node.get("terminal"):
            continue
        if terminal_only and not (target and target.get("terminal")):
            continue
        holds, lits = _holds(run, e, key, w)
        tried.append((e, lits))
        if holds:
            return e, tried
    if terminal_only:
        return None, tried
    for e in run.ix["from"].get(here, []):
        holds, lits = _holds(run, e, key, w)
        tried.append((e, lits))
        if holds:
            return e, tried
    return None, tried


def _edge_text(edge: dict) -> str:
    return f"{edge['id']} {edge['de']}→{edge['a']}"


def _failing(tried: list) -> str:
    parts = []
    for e, lits in tried:
        bad = [_literal(s, v, want) for s, v, want in lits
               if (want and v is not True) or (not want and v is not False)]
        parts.append(f"{e['id']} {', '.join(bad)}" if bad else e["id"])
    return "; ".join(parts) or "no edge out of this node"


def _item(run: _Run, lane: str, key: str, w) -> Considered:
    """One item, §5.4's loop body: W:next, busy, parked, the first edge, the target's gates."""
    view, ix = run.view, run.ix
    if not isinstance(w, dict) or w.get("unreadable"):
        error = w.get("error") if isinstance(w, dict) else None
        if isinstance(w, dict) and w.get("malformed"):   # M-8: one record never stops the lane
            return Considered(False, None, key, why=f"malformed work record: {error}")
        return Considered(False, None, key, why=f"unreadable work record ({error or 'not JSON'})")
    here = w.get("node")
    node_here = ix["nodes"].get(here)
    if node_here is None or node_here.get("ambito") != "item":
        return Considered(False, here, key, why=f"at {here!r}: not an item node of the graph")
    visit = _visit(w)
    nxt = w.get("next")
    if isinstance(nxt, dict) and nxt.get("run_visit") == visit + 1 \
            and nxt.get("node") in ix["nodes"]:
        target = ix["nodes"][nxt["node"]]
        if target.get("ambito") == "item":
            done, why = run.hecho(target, key, w)
            if done is True and not _human_parked(w):   # B1: a recorded outcome is never stranded
                if target.get("carril") != lane:   # NR-5: and no other lane steps over it
                    return Considered(False, target["id"], key,
                                      why=f"W:next {target['id']} (run_visit {visit + 1}) is "
                                          f"done: its advance is lane {target.get('carril')}'s "
                                          "(NR-5)")
                return Considered(True, target["id"], key, accion="advance",
                                  why=f"W:next {target['id']} (run_visit {visit + 1}) is done "
                                      f"({why}): advance (B1)",
                                  next_edge=nxt.get("edge"))
    busy = _busy(view, key, w)
    if busy:
        return Considered(False, here, key, why=busy)
    parked = _parked(w)
    woke, wake_why = (True, "") if parked is None else _wake(run, key, w, parked)
    if parked is not None and not woke:
        edge, tried = _first_edge(run, key, w, terminal_only=True)
        if edge is None:
            detail = f" ({parked.get('detail')})" if parked.get("detail") else ""
            return Considered(False, here, key, why=f"parked: {parked.get('reason')}{detail}; "
                                                    f"wakes on {parked.get('wake_on')}: {wake_why}")
    else:
        edge, tried = _first_edge(run, key, w)
    if edge is None:
        failing = _failing(tried)
        if node_here.get("kind") != "reposo" and node_here.get("carril") == lane \
                and view.paused is None:
            stalled, swhy = _stalled(view, w)
            if stalled:   # B7, Minor 19: a resting item is not stuck; a working one is
                return Considered(True, here, key, accion="escalate",
                                  why=f"no edge out of {here} for {swhy}: {failing}", stall=True)
        return Considered(False, here, key, why=f"at {here}: no edge holds ({failing})")
    target = ix["nodes"][edge["a"]]
    if target.get("carril") != lane:
        return Considered(False, target["id"], key,
                          why=f"next is {target['id']} (lane {target.get('carril')})", edge=edge)
    result = _consider(run, target, key, w, edge)
    result.literals = ", ".join(_literal(s, v, want) for s, v, want in tried[-1][1])
    return result


def _work_priority(view: View, key: str, w: dict) -> tuple:
    """§5.3: in flight first, fresh tasks before stale, the PR pushed longest ago, the oldest
    task. A record it cannot order sorts last (M-8: deciding it reports why)."""
    try:
        return _priority(view, key, w)
    except Exception:   # noqa: BLE001 - one record never stops the lane
        return (1, 1, "9999", "9999", key)


def _priority(view: View, key: str, w: dict) -> tuple:
    node = _ix(view.graph)["nodes"].get(w.get("node")) or {}
    try:
        ready = rules.tasks_ready_for(w, view.queue)
    except (TypeError, ValueError):
        ready = []
    pr = _intv(w.get("pr"))
    pushed = _snap(view)["prs"].get(pr, {}).get("pushed_at") if pr is not None else None
    oldest = min((t["created_at"] for t in ready if isinstance(t.get("created_at"), str)),
                 default=None)
    resting = node.get("kind") == "reposo" and not _round_is_open(w)
    return (1 if resting else 0, 1 if all(t.get("stale") for t in ready) else 0,
            str(pushed or "9999"), str(oldest or "9999"), key)


def _items(view: View, lane: str) -> list:
    """The open items, in the lane's order; a lane without item nodes has none (observe)."""
    ix = _ix(view.graph)
    if not any(n.get("ambito") == "item" and n.get("carril") == lane for n in ix["nodes"].values()):
        return []
    found = [(k, w) for k, w in view.work.items()
             if not isinstance(w, dict) or w.get("unreadable") or not w.get("closed")]

    def order(kw):
        k, w = kw
        if not isinstance(w, dict) or w.get("unreadable"):
            return (1, (), k)
        if lane == HEAVY:   # the e2e queue of F44: oldest arrival first (D-b)
            return (0, (str(w.get("node_since") or "9999"),), k)
        return (0, _work_priority(view, k, w), k)
    return sorted(found, key=order)


def _q_agent(run: _Run, key, w) -> dict | None:
    if run.value("agent_blocked", key, w)[0] is not True:
        return None
    here = w.get("node")
    res = _result(w, here) or {}
    return {"source": "agent", "about": None,
            "question": (f"the {here} step of {key} answered {res.get('status')} at visit "
                         f"{res.get('visit')} (result {res.get('file') or res.get('lease')}): "
                         "what should it do?")}


def _q_draft(run: _Run, key, w) -> dict | None:
    if run.value("draft_idle", key, w)[0] is not True:
        return None
    pr = _intv(w.get("pr"))
    updated = _snap(run.view)["prs"][pr].get("updated_at")
    return {"source": "draft-idle", "about": updated,
            "question": (f"our draft PR #{pr} has not moved since {updated} (CLAIM_IDLE_DAYS="
                         f"{_p(run.view, 'CLAIM_IDLE_DAYS')}): keep it, ready it, or close it?")}


def _q_body(run: _Run, key, w) -> dict | None:
    if run.value("issue_body_changed", key, w)[0] is not True:
        return None
    changed, _ = _issue_changes(run, w)
    issues = ", ".join(f"#{n}" for n in changed)
    return {"source": "issue-body", "about": changed,
            "question": (f"the body of issue {issues} changed after PR #{w.get('pr')} was "
                         "published: does the PR still answer it?")}


def _question(run: _Run, key, w, edge=None) -> dict | None:
    """What ask asks (§5.5 {question}): from the edge that chose ask, else in edge order."""
    if not isinstance(w, dict):
        return None
    sigs = _literals(edge) if isinstance(edge, dict) else []
    builders = [b for s, b in (("draft_idle", _q_draft), ("issue_body_changed", _q_body),
                               ("agent_blocked", _q_agent)) if s in sigs] \
        or [_q_draft, _q_body, _q_agent]
    for build in builders:
        q = build(run, key, w)
        if q:
            return q
    return None


def _abs_code(view: View, rel) -> str | None:
    """A script or prompt: relative to the graph's directory (ORCH_DIR in production)."""
    if not rel:
        return None
    path = Path(rel)
    return str(path if path.is_absolute() else Path(view.graph.get("_base") or view.orch) / path)


def _abs_state(view: View, rel: str) -> str:
    """A runtime path (a brief, a PR body, a target dir): under ORCH_DIR."""
    path = Path(rel)
    return str(path if path.is_absolute() else Path(view.orch) / path)


def _placeholders(view: View, node: dict, subject, lane: str, *, slot=None, lease=None,
                  target_dir=None, question=None) -> dict:
    """§5.5. A key that is absent stays in place ({lease}, an agent's {target_dir})."""
    pol = _policy(view)
    w = view.work.get(subject) if isinstance(subject, str) else None
    w = w if isinstance(w, dict) and not w.get("unreadable") else None
    values = {"key": subject, "node": node["id"]}
    if w is not None:
        v, rnd = _visit(w), _round(w)
        brief = w.get("brief") if isinstance(w.get("brief"), dict) else {}
        head = w.get("head")
        values.update(
            worktree=w.get("worktree"), branch=w.get("branch"), pr=w.get("pr"),
            issue=w.get("issue"), title=w.get("title"), sha=head,
            sha7=head[:7] if isinstance(head, str) and head else None, tree=w.get("head_tree"),
            visit=v, run_visit=v + 1, round=(rnd or {}).get("n"), fork_head=w.get("fork_head"),
            gated_sha=(_verdict(w, "fast") or {}).get("sha"),
            # B3, M-2: what --force-with-lease may name is the head the loop vouches for -
            # never round.from_fork, never the last observation
            fork_expect=_sha(w.get("fork_expect")),
            brief=_abs_state(view, brief["path"]) if isinstance(brief.get("path"), str)
            and brief["path"] else None,
            pr_body=_abs_state(view, f"reports/work/{subject}/pr-body.md"))
    if node["id"] == CLAIM:
        sel = view.selection if isinstance(view.selection, dict) else {}
        pick = sel.get("pick") if isinstance(sel.get("pick"), dict) else {}
        values["issue"] = pick.get("issue")
    values["prompt"] = _abs_code(view, node.get("prompt"))
    values["model"] = _model(view, node)
    values["turn_timeout_s"] = pol.get("AGENT_TURN_TIMEOUT_S")
    values["nudges"] = pol.get("DISPATCH_NUDGES")
    if target_dir:
        values["target_dir"] = str(target_dir)
    elif slot is not None:
        values["target_dir"] = str(Path(view.orch) / "targets" / f"slot-{int(slot)}")
    elif node.get("kind") != "agent":   # D-a: scripts per lane; an agent's after acquire (F39)
        values["target_dir"] = str(Path(view.orch) / "targets" / f"lane-{lane}")
    values["base_ref"] = (f"{os.environ.get('UPSTREAM_REMOTE') or 'origin'}/"
                          f"{os.environ.get('BASE_BRANCH') or 'develop'}")
    if lease:
        values["lease"] = str(lease)
    if question is None and node["id"] == "ask" and w is not None:
        question = _question(_Run(view), subject, w)
    if question:
        values["question"], values["question_source"] = question["question"], question["source"]
    return values


def _fill(text: str, values: dict, null: str = "") -> str:
    def one(m):
        name = m.group(1)
        if name not in values:
            return m.group(0)
        value = values[name]
        return null if value is None or value == "" else str(value)
    return PLACEHOLDER.sub(one, text)


def render_args(view: View, node_id: str, subject, lane: str, slot=None, lease=None, *,
                target_dir=None) -> list[str]:
    """The node's argv after the script (§5.5): an element that is exactly one placeholder
    rendering to null or "" is removed, with the --flag before it. target_dir (the §6.6 call)
    or slot fills an agent's {target_dir}; lease fills {lease}; else both stay in place."""
    node = _ix(view.graph)["nodes"].get(node_id)
    if node is None:
        raise KeyError(f"no node {node_id!r} in the graph")
    values = _placeholders(view, node, subject, lane, slot=slot, lease=lease,
                           target_dir=target_dir)
    out: list[str] = []
    for arg in node.get("args") or []:
        whole = PLACEHOLDER.fullmatch(arg)
        if whole and whole.group(1) in values:
            value = values[whole.group(1)]
            if value is None or value == "":
                if out and out[-1].startswith("--"):
                    out.pop()
                continue
            out.append(str(value))
        else:
            out.append(_fill(arg, values))
    return out


def render_manual(view: View, node_id: str, subject, lane: str = "work", *,
                  question=None) -> str | None:
    """The manual task's instruction: the node's manual text, rendered (an unknown value is ?)."""
    node = _ix(view.graph)["nodes"].get(node_id)
    if node is None or not node.get("manual"):
        return None
    return _fill(node["manual"], _placeholders(view, node, subject, lane, question=question),
                 null="?")


def _doc(view: View, lane, c: Considered | None, skipped: list, trace: list,
         run: _Run | None = None) -> dict:
    """The --next --json document of §5.7."""
    head = {"schema": 1, "lane": lane, "at": view.now_iso}
    if c is None:
        return {**head, "node": None, "accion": None, "subject": None, "sha": None, "tree": None,
                "visit": None, "run_visit": None, "kind": None, "script": None, "prompt": None,
                "args": [], "timeout_s": None, "efecto": None, "edge": None,
                "why": "nothing eligible", "manual": None, "skipped": skipped, "trace": [],
                "malformed": list(view.malformed), "woken": _woken(view)}
    node = _ix(view.graph)["nodes"][c.node]
    w = view.work.get(c.subject) if node.get("ambito") == "item" else None
    step = _step(view, node, c.subject, w)
    edge_text = _edge_text(c.edge) if c.edge else c.next_edge
    args = render_args(view, node["id"], c.subject, lane) if c.accion in ("run", "spawn") else []
    manual = question = None
    if c.accion == "manual":
        if node["id"] == "ask":
            question = _question(run or _Run(view), c.subject, w, c.edge)
        task_id, retry = _manual_id(view, node["id"], step["subject"], step["sha"],
                                    step["run_visit"])
        manual = {"task_id": task_id, "retry": retry, "reason": c.reason,
                  "instruction": render_manual(view, node["id"], c.subject, lane,
                                               question=question)}
    if isinstance(w, dict):
        where = f"{c.subject} at {w.get('node')} (visit {_visit(w)})"
        why = f"{where}: {edge_text} holds [{c.literals}]; {c.why}" if c.edge \
            else f"{where}: {c.why}"
    else:
        why = f"{node['id']}: {c.why}"
    doc = {**head, "node": node["id"], "accion": c.accion, "subject": step["subject"],
           "sha": step["sha"], "tree": step["tree"], "visit": step["visit"],
           "run_visit": step["run_visit"], "kind": node.get("kind"),
           "script": _abs_code(view, node.get("script")),
           "prompt": _abs_code(view, node.get("prompt")),
           "args": args, "timeout_s": node.get("timeout_s"), "efecto": node.get("efecto"),
           "edge": edge_text, "why": why, "manual": manual, "skipped": skipped, "trace": trace,
           "malformed": list(view.malformed), "woken": _woken(view)}
    if question is not None:
        doc["question"] = question
    if c.stall:
        doc["stall"] = True
    if c.capacity:
        doc["capacity"] = True
    return doc


def _skip(c: Considered) -> dict:
    return {"node": c.node, "subject": c.subject, "why": c.why}


def _log(doc: dict) -> None:
    """§5.10: one `decide` line (why ≤ 200 chars, ≤ 12 skipped triples of ≤ 80 chars)."""
    skipped = doc.get("skipped") or []
    state.append_history(
        "decide", at=doc["at"], lane=doc["lane"], node=doc["node"], subject=doc["subject"],
        sha=(doc["sha"] or "")[:7] or None, accion=doc["accion"],
        edge=(doc["edge"] or "").split(" ")[0] or None, why=(doc["why"] or "")[:200],
        skipped=[[s.get("node"), s.get("subject"), (s.get("why") or "")[:80]]
                 for s in skipped[:12]],
        skipped_n=len(skipped))


def decide(view: View, lane: str, *, log: bool = False) -> dict:
    """§5.4: the first global node of the lane that can run, else the first item (by priority)
    whose step can be taken; the document of §5.7. log=True: one `decide` history line."""
    if view.errors:
        raise Unreadable(view.errors)
    ix = _ix(view.graph)
    if lane not in ix["lanes"]:
        raise ValueError(f"unknown lane {lane!r} (one of {', '.join(ix['lanes'])})")
    run = _Run(view)
    skipped, doc = [], None
    for nid in ix["order"]:
        node = ix["nodes"][nid]
        if node.get("ambito") != "global" or node.get("carril") != lane:
            continue
        run.begin()
        c = _consider(run, node, None, None)
        if c.ok:
            doc = _doc(view, lane, c, skipped, list(run.trace), run)
            break
        skipped.append(_skip(c))
    items, flagged = _items(view, lane), []
    for key, w in items if doc is None else []:
        run.begin()
        c, doc = _attempt(run, lane, key, w, skipped, flagged)
        if doc is not None:
            break
        skipped.append(_skip(c))
    if doc is None:
        doc = _doc(view, lane, None, skipped, [])
    # M-8: every record the lane cannot use is in skipped, even behind the one decided, so the
    # runner raises its question (runner.flag_records) whatever else the lane does
    listed = {s.get("subject") for s in skipped if str(s.get("why")).startswith(RECORD_SKIPS)}
    for key, w in items:
        if key not in listed and (not isinstance(w, dict) or w.get("unreadable")):
            skipped.append(_skip(_item(run, lane, key, w)))
    doc["malformed"] = doc["malformed"] + flagged
    if log:
        _log(doc)
    return doc


RECORD_SKIPS = ("unreadable work record", "malformed work record")


def _attempt(run: _Run, lane: str, key: str, w, skipped: list, flagged: list) -> tuple:
    """One item, and its document when it is decided. A record whose shape no load check caught
    and that makes deciding fail is skipped as malformed (M-8): one record never stops the
    lane."""
    try:
        c = _item(run, lane, key, w)
        return c, (_doc(run.view, lane, c, skipped, list(run.trace), run) if c.ok else None)
    except Unreadable:
        raise
    except Exception as exc:   # noqa: BLE001 - NR-19: an engine bug, never "repair the record"
        why = f"engine error deciding {key}: {type(exc).__name__}: {exc}"
        trace = traceback.format_exc(limit=8)
        flagged.append({"subject": key, "kind": "engine", "why": why, "traceback": trace})
        print(f"workflow: {why} (the item is skipped; this is a bug in bin/workflow.py)\n{trace}",
              file=sys.stderr, end="")
        return Considered(False, None, key, why=why), None


def decide_for(view: View, lane: str, key: str) -> dict:
    """decide() for one item only (the runner's progress check, §6.4)."""
    if view.errors:
        raise Unreadable(view.errors)
    w = view.work.get(key)
    if w is None:
        return _doc(view, lane, None, [{"node": None, "subject": key, "why": "no such item"}], [])
    if isinstance(w, dict) and w.get("closed") and not w.get("unreadable"):
        return _doc(view, lane, None, [{"node": w.get("node"), "subject": key, "why": "closed"}],
                    [])
    run, flagged = _Run(view), []
    c, doc = _attempt(run, lane, key, w, [], flagged)
    doc = doc if doc is not None else _doc(view, lane, None, [_skip(c)], [])
    doc["malformed"] = doc["malformed"] + flagged
    return doc


def evaluate(view: View, signal: str, subject=None) -> tuple:
    """(value, detail) of one signal for a subject (an item key, or None for a global one)."""
    run = _Run(view)
    if signal not in run.ix["signals"]:
        return None, f"signal {signal!r} is not declared"
    return run.value(signal, subject, view.work.get(subject) if subject is not None else None)


def hecho(view: View, node_id: str, subject=None):
    """True when the node's outcome for the subject's current inputs is recorded (§4.1)."""
    run = _Run(view)
    node = run.ix["nodes"].get(node_id)
    if node is None:
        return None
    if node.get("ambito") == "global":
        return run.hecho(node)[0]
    key = subject.get("key") if isinstance(subject, dict) else subject
    w = view.work.get(key) if key is not None else None
    if not isinstance(w, dict) or w.get("unreadable"):
        return None
    return run.hecho(node, key, w)[0]


def consider(view: View, node_id: str, subject=None, edge=None) -> Considered:
    """Whether node_id runs for subject now (§5.4 consider): the runner's progress check of a
    global node is consider(view, node, None) (Minor 10)."""
    run = _Run(view)
    node = run.ix["nodes"][node_id]
    if node.get("ambito") == "global":
        return _consider(run, node, None, None)
    key = subject.get("key") if isinstance(subject, dict) else subject
    return _consider(run, node, key, view.work.get(key), edge)


# --------------------------------------------------------------------------- the command line

def _explain(view: View, key: str, lane=None) -> list[str]:
    run = _Run(view)
    w = view.work[key]
    if not isinstance(w, dict) or w.get("unreadable"):
        return [f"{key}: the work record cannot be read ({(w or {}).get('error')})"]
    lines = [f"{key}: at {w.get('node')} (visit {w.get('visit')}, since {w.get('node_since')}) "
             f"head {_s7(w.get('head'))} tree {_s7(w.get('head_tree'))}"
             + (f" CLOSED {w['closed']}" if w.get("closed") else "")]
    for label, value in (("next", w.get("next")), ("parked", _parked(w)),
                         ("busy", _busy(view, key, w)), ("running", w.get("running"))):
        if value:
            lines.append(f"  {label}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}"
                         if not isinstance(value, str) else f"  {label}: {value}")
    stalled, swhy = _stalled(view, w)
    lines.append(f"  stall clock: {'STALLED, ' if stalled else ''}{swhy} "
                 f"(node_since {w.get('node_since')}, stall_from {w.get('stall_from')}, "
                 f"stall_visit {w.get('stall_visit')})")
    lines.append("signals:")
    for sid in run.ix["signals"]:
        value, why = run.value(sid, key, w)
        lines.append(f"  {sid:<22} {_word(value):<5} {why}")
    here = w.get("node")
    if here in run.ix["nodes"]:
        lines.append(f"edges tried from {here}, in order:")
        _, tried = _first_edge(run, key, w)
        for e, lits in tried:
            holds = all((v is True) if want else (v is False) for _, v, want in lits)
            lines.append(f"  {_edge_text(e):<30} {'HOLDS' if holds else '-':<6} "
                         + (", ".join(_literal(s, v, want) for s, v, want in lits) or "always"))
    for one in [lane] if lane else run.ix["lanes"]:
        d = decide_for(view, one, key)
        lines.append(f"decision ({one}): " + (f"{d['node']} {d['accion']}: {d['why']}" if d["node"]
                                              else f"none: {d['skipped'][0]['why']}"))
    return lines


def _print_text(doc: dict) -> None:
    if doc["node"]:
        print(f"{doc['node']}\t{doc['subject'] or '-'}\t{doc['accion']}\t{doc['why']}")
    else:
        print("NOTHING ELIGIBLE")
    for s in doc["skipped"]:
        print(f"  - {s.get('node') or '-'}\t{s.get('subject') or '-'}\t{s.get('why')}")


def _cmd_next(lane, as_json: bool, now, log: bool) -> int:
    graph = _validated_graph()
    lanes = _ix(graph)["lanes"]
    if lane is not None and lane not in lanes:
        print(f"workflow: unknown lane {lane!r} (one of {', '.join(lanes)})", file=sys.stderr)
        return 2
    view = View.load(now=now, graph=graph)
    if lane is not None:
        doc = decide(view, lane, log=log)
    else:
        docs = []
        for one in lanes:
            docs.append(decide(view, one))
            if docs[-1]["node"]:
                break
        doc = docs[-1] if docs[-1]["node"] else {
            **docs[-1], "lane": None,
            "skipped": [{**s, "lane": d["lane"]} for d in docs for s in d["skipped"]]}
        if log:
            _log(doc)
    if as_json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    else:
        _print_text(doc)
    return 0


def _cmd_validate() -> int:
    path = graph_path()
    try:
        graph = load_graph(path)
    except InvalidGraph as exc:
        for e in exc.errors:
            print(f"ERROR {e}")
        return 1
    errors = validate(graph)
    for e in errors:
        print(f"ERROR {e}")
    if errors:
        print(f"INVALID: {len(errors)} error(s) in {path}")
        return 1
    print(f"OK {len(graph['nodos'])} nodes, {len(graph['aristas'])} edges, "
          f"{len(graph['senales'])} signals ({path})")
    return 0


def _txt(value) -> str:
    """A field as text whatever its type (m-4: the listing commands show a broken graph)."""
    if isinstance(value, (list, tuple)):
        return ", ".join(_txt(x) for x in value) or "-"
    return "-" if value is None else str(value)


def _listed(graph: dict, key: str) -> list:
    value = graph.get(key)
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _cmd_signals(as_json: bool) -> int:
    graph = load_graph()
    rows = [{k: s.get(k) for k in ("id", "ambito", "lee", "escrito_por", "doc", "niega")}
            for s in _listed(graph, "senales")]
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
        return 0
    for s in rows:
        print(f"{_txt(s['id']):<22} {_txt(s['ambito']):<6} {_txt(s['doc'])}")
        print(f"{'':<22} lee {_txt(s['lee'])}; escrito_por {_txt(s['escrito_por'])}")
    return 0


def _cmd_graph() -> int:
    graph = load_graph()
    for e in _listed(graph, "aristas"):
        cond = []
        for key in ("si", "si_todas", "si_no", "excepto"):
            if e.get(key):
                text = _txt(e[key])
                cond.append(f"{key} {text}" if key == "si" else f"{key} [{text}]")
        print(f"{_txt(e.get('id')):<5} {_txt(e.get('de')):>14} -> {_txt(e.get('a')):<15} "
              f"{'; '.join(cond) or 'always'}")
    return 0


def _cmd_node(node_id: str) -> int:
    graph = load_graph()
    node = next((n for n in _listed(graph, "nodos") if n.get("id") == node_id), None)
    if node is None:
        print(f"workflow: no node {node_id!r}", file=sys.stderr)
        return 1
    print(json.dumps(node, ensure_ascii=False, indent=2, default=str))
    return 0


def _cmd_explain(key: str, lane, now) -> int:
    graph = _validated_graph()
    if lane is not None and lane not in _ix(graph)["lanes"]:
        print(f"workflow: unknown lane {lane!r}", file=sys.stderr)
        return 2
    view = View.load(now=now, graph=graph)
    if view.errors:
        raise Unreadable(view.errors)
    if key not in view.work:
        print(f"workflow: no work item {key!r} (python3 bin/work.py list --all)", file=sys.stderr)
        return 1
    print("\n".join(_explain(view, key, lane)))
    return 0


def _cmd_eval(signal: str, subject, now) -> int:
    graph = _validated_graph()
    decl = _ix(graph)["signals"].get(signal)
    if decl is None:
        print(f"workflow: no signal {signal!r} (python3 bin/workflow.py --signals)",
              file=sys.stderr)
        return 1
    view = View.load(now=now, graph=graph)
    if view.errors:
        raise Unreadable(view.errors)
    if subject is not None and subject not in view.work:
        print(f"workflow: no work item {subject!r}", file=sys.stderr)
        return 1
    if decl.get("ambito") == "item" and subject is None:
        print(f"workflow: {signal} is an item signal: --subject <key>", file=sys.stderr)
        return 2
    value, why = evaluate(view, signal, subject)
    print(f"{_word(value)}\t{why}")
    return 0


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="workflow.py", description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__[__doc__.index("USAGE"):])
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--validate", action="store_true", help="the 17 checks of §5.9")
    what.add_argument("--signals", action="store_true", help="the vocabulary")
    what.add_argument("--graph", action="store_true", help="the edges, as text")
    what.add_argument("--node", metavar="ID", help="one node, defaults applied")
    what.add_argument("--next", action="store_true", help="what runs next, and why")
    what.add_argument("--explain", metavar="KEY", help="every signal and edge of one item")
    what.add_argument("--eval", metavar="SIGNAL", help="one signal's value")
    ap.add_argument("--lane", help="observe | work | heavy (default: each, in that order)")
    ap.add_argument("--json", action="store_true", help="--next, --signals: JSON")
    ap.add_argument("--now", metavar="ISO", help="decide at this UTC time (YYYY-MM-DDTHH:MM:SSZ)")
    ap.add_argument("--log", action="store_true", help="--next: append the decide history line")
    ap.add_argument("--subject", metavar="KEY", help="--eval: the item")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:   # argparse: 2 on a usage error, 0 for --help
        return int(exc.code or 0)
    now = None
    if args.now is not None:
        now = _epoch(args.now)
        if now is None:
            print("workflow: --now must be YYYY-MM-DDTHH:MM:SSZ (UTC)", file=sys.stderr)
            return 2
    try:
        if args.validate:
            return _cmd_validate()
        if args.signals:
            return _cmd_signals(args.json)
        if args.graph:
            return _cmd_graph()
        if args.node:
            return _cmd_node(args.node)
        if args.next:
            return _cmd_next(args.lane, args.json, now, args.log)
        if args.explain:
            return _cmd_explain(args.explain, args.lane, now)
        return _cmd_eval(args.eval, args.subject, now)
    except Unreadable as exc:
        print(f"workflow: could not read: {exc}", file=sys.stderr)
        return 6
    except InvalidGraph as exc:
        for e in exc.errors:
            print(f"ERROR {e}", file=sys.stderr)
        print("workflow: the graph is not valid: refusing to decide "
              "(python3 bin/workflow.py --validate)", file=sys.stderr)
        return 1
    except state.StateUsage:
        return 2
    except state.StateError:   # its message was printed when it was raised
        return 6


if __name__ == "__main__":
    sys.exit(main())
