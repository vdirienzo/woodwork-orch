#!/usr/bin/env python3
"""Tests for the engine: bin/workflow.py and workflow.json v2 (docs/loop-v2.md §4, §5).

WHY: v1's engine never made progress. It livelocked on staleness it could not see (F11-F13),
walked an order and ignored its edges (F16), ignored the pause (F15), read fields nobody writes
(F17), mixed the verdicts of different slots (F18), and a corrupt state file was a NameError
(F10). Every test here pins one rule of spec v2.1 - the class and method names are the ones §9
lists - and the validator has to FAIL on a broken graph: a validator that only ever passes
protects nothing.

HOW: every test gets its own ORCH_DIR (a temporary directory) holding a copy of the real
workflow.json and an empty stub of every script, prompt and lane wrapper it names (the graph's
relative paths are resolved against the directory that holds it), and builds the state through
bin/state.py with bin/work.py's record shape. Nothing here reads the real state, runs git or
touches the network.
"""
from __future__ import annotations

import calendar
import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
BIN = REPO / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))
import lease  # noqa: E402
import rules  # noqa: E402
import state  # noqa: E402
import work  # noqa: E402
import workflow  # noqa: E402

REAL_GRAPH = REPO / "workflow.json"
WORKFLOW = BIN / "workflow.py"
# Files the ownership map (§8.1) gives to other owners: the real graph may name them before they land.
OWNED_ELSEWHERE = {"bin/runner.py", "bin/watch.sh", "bin/pipeline.sh", "bin/gate_e2e_queue.sh",
                   "bin/reply.py", "bin/close.py", "bin/gate_e2e.py"}
LANES = ("observe", "work", "heavy")
RUNS = ("run", "spawn", "manual")
ISO = "%Y-%m-%dT%H:%M:%SZ"


def ep(text: str) -> float:
    return float(calendar.timegm(time.strptime(text, ISO)))


def iso(t: float) -> str:
    return time.strftime(ISO, time.gmtime(t))


NOW_ISO = "2026-12-01T19:00:00Z"
NOW = ep(NOW_ISO)
FETCHED = "2026-12-01T18:55:00Z"   # five minutes old: fresh (< 840 s) and recent (< 60 min)
KNOWN = "2026-12-01T12:00:00Z"     # the items were created, and their PRs first seen, then
SINCE = "2026-12-01T18:58:00Z"     # node_since two minutes ago: not stalled
LONG_AGO = "2026-12-01T18:00:00Z"  # an hour ago: stalled (STALL_AFTER_S 1800)
H0, H1, H2, H3 = "c0" * 20, "d1" * 20, "e2" * 20, "f3" * 20   # commits
T0, T1, T2, T3 = "70" * 20, "71" * 20, "72" * 20, "73" * 20   # their trees
BODY0, BODY1 = "b0" * 32, "b1" * 32                            # issue body sha256s

# --------------------------------------------------------------------------- watching the disk

_OPENED: list | None = None


def _audit(event, args):  # PEP 578: every file opened (or directory listed) while recording
    if _OPENED is not None and event in ("open", "os.listdir", "os.scandir"):
        _OPENED.append((event, str(args[0]) if args else ""))


sys.addaudithook(_audit)


@contextlib.contextmanager
def recording_opens():
    global _OPENED
    seen: list = []
    _OPENED = seen
    try:
        yield seen
    finally:
        _OPENED = None


# --------------------------------------------------------------------------- the code tree

def named_files(raw: dict) -> set[str]:
    files = set()
    for node in raw.get("nodos", []):
        for key in ("script", "prompt"):
            if isinstance(node, dict) and node.get(key):
                files.add(node[key])
    for lane in (raw.get("carriles") or {}).values():
        if isinstance(lane, dict) and lane.get("script"):
            files.add(lane["script"])
    return files


def write_graph(orch: Path, raw: dict) -> None:
    """A new inode every time (temp + rename), so the engine's per-process cache sees the change."""
    tmp = orch / "workflow.json.tmp"
    tmp.write_text(json.dumps(raw, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, orch / "workflow.json")


def install_tree(orch: Path, raw: dict) -> None:
    for rel in named_files(raw):
        path = orch / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("# a stub: the engine only checks that it exists\n", encoding="utf-8")
    (orch / "bin").mkdir(exist_ok=True)
    shutil.copy(BIN / "crons.txt", orch / "bin" / "crons.txt")
    write_graph(orch, raw)


def node_of(raw: dict, nid: str) -> dict:
    return next(n for n in raw["nodos"] if n["id"] == nid)


def signal_of(raw: dict, sid: str) -> dict:
    return next(s for s in raw["senales"] if s["id"] == sid)


def edge_of(raw: dict, eid: str) -> dict:
    return next(e for e in raw["aristas"] if e["id"] == eid)


# --------------------------------------------------------------------------- state builders

def spr(n: int, sha: str = H0, *, draft: bool = False, mergeable=True, updated_at: str = KNOWN,
        pushed_at: str = KNOWN) -> dict:
    """One open PR of the snapshot (contracts §6)."""
    return {"number": n, "sha": sha, "draft": draft, "mergeable": mergeable,
            "updated_at": updated_at, "pushed_at": pushed_at, "author": "vdirienzo",
            "head": f"fix/{n}-x", "base": "develop", "head_repo": "vdirienzo/solidcraft-woodwork",
            "title": f"PR {n}", "closing_issues": [], "created_at": KNOWN, "files": ["src/lib.rs"],
            "body": "", "body_sha256": "00" * 32}


def sissue(n: int, body_sha: str = BODY0) -> dict:
    return {"number": n, "title": f"issue {n}", "body": "", "body_sha256": body_sha,
            "labels": [], "comments": 0, "created_at": KNOWN, "updated_at": KNOWN}


def pr_record(n: int = 340, *, node: str = "waiting", visit: int = 1, head: str = H0,
              tree: str = T0, **fields) -> dict:
    """An item adopt created for an open PR of ours, measured, in sync with the fork."""
    rec = work.new_record(f"pr-{n}", created_by="adopt", now=KNOWN, pr=n, issue=n - 6,
                          issues=[n - 6], title=f"PR {n}", branch=f"fix/{n}-x",
                          worktree=f"/wt/fix-{n}", node=node)
    rec.update(visit=visit, node_since=SINCE, pr_known_since=KNOWN, head=head, head_tree=tree,
               dirty=False, on_branch=True, measured_at=SINCE, fork_head=head, fork_head_at=SINCE,
               fork_expect=head)
    rec.update(fields)
    if "fork_expect" not in fields:   # the loop vouches for the fork head it last saw (B3, M-2)
        rec["fork_expect"] = rec["fork_head"]
    return rec


def issue_record(n: int = 380, *, node: str = "claimed", visit: int = 1, head: str = H0,
                 tree: str = T0, **fields) -> dict:
    """An item work.py claim created for a NEW issue: no PR, nothing pushed yet."""
    rec = work.new_record(f"issue-{n}", created_by="humano", now=KNOWN, issue=n, issues=[n],
                          title=f"issue {n}", branch=f"fix/{n}-x", worktree=f"/wt/fix-{n}",
                          node=node)
    rec.update(visit=visit, node_since=SINCE, head=head, head_tree=tree, dirty=False,
               on_branch=True, measured_at=SINCE, issue_bodies={str(n): BODY0})
    rec.update(fields)
    return rec


def fast(tree: str, verdict: str = "green", *, behind: int = 0, files=("src/lib.rs",),
         sha: str = H1) -> dict:
    return {"sha": sha, "tree": tree, "verdict": verdict, "at": SINCE,
            "file": f"gates/x/{sha}/fast.json",
            "base": {"ref": "origin/develop", "sha": "ba" * 20, "fetched_at": SINCE},
            "merge_base": "ba" * 20, "behind": behind, "files": list(files), "failed": [],
            "duration_s": 31}


def e2e(tree: str, verdict: str = "green", sha: str = H1) -> dict:
    return {"sha": sha, "tree": tree, "verdict": verdict, "at": SINCE,
            "file": f"gates/x/{sha}/e2e.json", "duration_s": 600, "summary": "PASS",
            "dirty_after": []}


def verdicts(fast_v=None, e2e_v=None, review=None) -> dict:
    return {"fast": fast_v, "e2e": e2e_v, "review": review}


def outcome(visit: int, status: str = "DONE", *, head: str = H1, tree: str = T1,
            progress: bool = True, kind: str = "agent") -> dict:
    """W:results[node], as the runner records a consumed result (§6.7)."""
    return {"lease": f"L20261201T180000-x-{visit}", "kind": kind, "visit": visit,
            "status": status, "exit": 0 if status in rules.DONE_OK else 1, "head": head,
            "tree": tree, "progress": progress, "dirty": False, "at": SINCE,
            "file": "state/archive/results/L.json", "error": None}


def task(tid: str, pr: int = 340, *, status: str = "new", kind: str = "coderabbit",
         legacy: bool = False, stale: bool = False, created_at: str = KNOWN,
         taken_by=None) -> dict:
    return {"id": tid, "kind": kind, "pr": pr, "issue": None, "path": "src/lib.rs", "line": 7,
            "created_at": created_at, "body_sha256": "ab" * 32,
            "source_url": "https://example.invalid/c", "status": status, "note": "",
            "source": "inline", "stale": stale, "legacy": legacy, "taken_by": taken_by,
            "taken_at": None, "done_sha": None}


def manual_task(tid: str, node: str, subject: str, visit: int, *, status: str = "new") -> dict:
    return {"id": tid, "kind": "manual", "node": node, "subject": subject, "visit": visit,
            "sha": None, "retry": 0, "pr": None, "issue": None, "path": None, "line": None,
            "created_at": SINCE, "status": status, "note": "", "reason": "test",
            "instruction": "x", "brief": None, "record": "x"}


def a_round(n: int = 1, tasks=("cr-340-1",), *, from_head: str = H0, from_fork: str = H0,
            outcomes=None, replies=None, closed_at=None) -> dict:
    return {"n": n, "tasks": list(tasks), "taken_at": SINCE, "from_head": from_head,
            "from_fork": from_fork, "outcomes": dict(outcomes or {}), "replies": dict(replies or {}),
            "closed_at": closed_at}


def leased(n: int, subject: str, node: str = "fix") -> dict:
    lid = f"L20261201T185500-{subject}-{node}-ab12"
    return {"schema": 2, "n": n, "state": "leased", "lease": lid,
            "holder": {"subject": subject, "node": node, "visit": 4, "lane": "work", "kind": "agent"},
            "pid": None, "pgid": None, "pid_start": None, "boot_id": None, "acquired_at": SINCE,
            "bind_by": SINCE, "started_at": None, "heartbeat": SINCE, "ttl_s": 180,
            "deadline": "2026-12-01T22:00:00Z", "draining_since": None,
            "result": f"results/{lid}", "last": None}


class Engine(unittest.TestCase):
    """A temporary ORCH_DIR with the real graph, and the builders of a world."""

    maxDiff = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ww-engine-")
        self.addCleanup(tmp.cleanup)
        self.orch = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"ORCH_DIR": str(self.orch)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(state.root(), self.orch)
        self.raw = json.loads(REAL_GRAPH.read_text(encoding="utf-8"))
        install_tree(self.orch, self.raw)
        self.set_policy()

    # -- writers of the world (through state.py, the way the owners write it)
    def set_policy(self, **over):
        state.write("policy", {**rules.policy_from_env({}), **over})

    def put_snapshot(self, prs=(), issues=(), fetched: str = FETCHED):
        state.write("snapshot", {"schema": 1, "fetched_at": fetched, "counts": {},
                                 "prs": list(prs), "issues": list(issues), "pr_comments": [],
                                 "pr_reviews": [], "issue_comments": [], "checks": []})

    def mark(self, *nodes):
        for node in nodes:
            state.mark(node, **state.inputs(node))

    def put(self, *recs):
        for rec in recs:
            state.write(f"work/{rec['key']}", rec)

    def edit(self, key: str, **fields):
        state.update(f"work/{key}", lambda r: {**r, **fields}, "test:edit")

    def get(self, key: str) -> dict:
        return state.read(f"work/{key}")

    def put_queue(self, *tasks):
        state.write("queue", list(tasks))

    def write_selection(self, pick=None):
        state.write("selection", {"schema": 1, "at": SINCE, "inputs": state.inputs("select"),
                                  "pick": pick or {"kind": "none", "reason": "test"},
                                  "open_ours": 9, "room": 0, "consumed_at": None,
                                  "consumed_by": None, "consumed_note": None})

    def pause(self, text: str | None = None):
        (self.orch / "locks").mkdir(exist_ok=True)
        (self.orch / "locks" / "loop-paused").write_text(
            text if text is not None else json.dumps({"paused_at": SINCE, "mode": "soft",
                                                      "by": "test"}), encoding="utf-8")

    def pr_body(self, key: str):
        path = self.orch / "reports" / "work" / key / "pr-body.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Closes #380\n\nThe body.\n", encoding="utf-8")

    def briefed(self, rec: dict, queue=(), answers=None) -> dict:
        """W:brief as brief.py records it (C11): rules.brief_inputs, and the file it wrote."""
        inputs = rules.brief_inputs(rec, list(queue), state.read("snapshot"), answers or {})
        rnd = rec.get("round") or {}
        name = f"r{rnd.get('n')}-fix.md" if rnd and rnd.get("closed_at") is None else "implement.md"
        rel = f"briefs/work/{rec['key']}/{name}"
        path = self.orch / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# the brief\n", encoding="utf-8")
        rec["brief"] = {"path": rel, "at": SINCE, "inputs": inputs, "answers": []}
        return rec

    def world(self, *recs, tasks=(), prs=None, issues=None, fetched: str = FETCHED,
              mark: bool = True):
        """A fresh snapshot that shows the items' PRs open and their issues, the queue, the
        items, and adopt and triage current."""
        if prs is None:
            prs = [spr(r["pr"], r.get("fork_head") or H0) for r in recs if r.get("pr") is not None]
        if issues is None:
            issues = [sissue(r["issue"], (r.get("issue_bodies") or {}).get(str(r["issue"]), BODY0))
                      for r in recs if r.get("issue") is not None]
        self.put_snapshot(prs=prs, issues=issues, fetched=fetched)
        if tasks:
            self.put_queue(*tasks)
        self.put(*recs)
        if mark:
            self.mark("adopt", "triage")

    # -- the engine
    def view(self, now: float = NOW):
        return workflow.View.load(now=now)

    def decide(self, lane: str = "work", now: float = NOW) -> dict:
        return workflow.decide(self.view(now), lane)

    def value(self, signal: str, key=None, now: float = NOW):
        return workflow.evaluate(self.view(now), signal, key)[0]

    def regraph(self, mutate) -> dict:
        raw = copy.deepcopy(self.raw)
        mutate(raw)
        write_graph(self.orch, raw)
        return raw

    def skipped(self, doc: dict, subject=None, node=None) -> list[str]:
        return [s["why"] for s in doc["skipped"]
                if (subject is None or s["subject"] == subject) and (node is None or s["node"] == node)]

    def run_cli(self, *args, env=None) -> subprocess.CompletedProcess:
        e = {**os.environ, "ORCH_DIR": str(self.orch), **(env or {})}
        return subprocess.run([sys.executable, str(WORKFLOW), *args], capture_output=True,
                              text=True, env=e, cwd=str(self.orch), timeout=60)

    def history(self, action: str = "decide") -> list[dict]:
        path = self.orch / "history.jsonl"
        if not path.exists():
            return []
        lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [x for x in lines if x.get("action") == action]

    # -- typical items
    def at_fix_done(self, n: int = 340, **fields) -> dict:
        """An item whose fix is recorded (visit 4, a new commit): its next node is gate."""
        return pr_record(n, node="fix", visit=4, head=H1, tree=T1, fork_head=H0, fork_expect=H0,
                         round=a_round(tasks=(f"cr-{n}-1",)), results={"fix": outcome(4)},
                         **fields)

    def at_gate_green(self, n: int = 340, *, behind: int = 0, files=("src/lib.rs",),
                      **fields) -> dict:
        """An item at gate whose fast verdict for its tree is green (visit 5)."""
        base = dict(node="gate", visit=5, head=H1, tree=T1, fork_head=H0, fork_expect=H0,
                    round=a_round(tasks=(f"cr-{n}-1",)), results={"fix": outcome(4)},
                    verdicts=verdicts(fast(T1, behind=behind, files=files)))
        base.update(fields)
        return pr_record(n, **base)


# =========================================================================== the validator

class Validate(Engine):
    """§5.9: every check, each with a graph that must be refused (F50, F17, F54, B4)."""

    def errors(self, mutate=None, orch=None) -> list[str]:
        raw = copy.deepcopy(self.raw)
        if mutate:
            mutate(raw)
        write_graph(self.orch, raw)  # the stubs are the real graph's: a renamed file is missing
        return workflow.validate(workflow.load_graph(self.orch / "workflow.json"),
                                 orch or self.orch)

    def assertCheck(self, errs: list[str], check: int, *words: str):
        hits = [e for e in errs if e.startswith(f"check {check}:") and all(w in e for w in words)]
        self.assertTrue(hits, f"no 'check {check}:' error naming {words} in {errs}")

    def test_the_real_graph_validates(self):
        self.assertEqual(self.errors(), [])
        g = workflow.load_graph(REAL_GRAPH)
        self.assertEqual((len(g["senales"]), len(g["nodos"]), len(g["aristas"])), (54, 21, 41))
        self.assertEqual({s["id"] for s in g["senales"]}, set(workflow.EVALUATORS))
        gate = next(n for n in g["nodos"] if n["id"] == "gate")
        self.assertEqual((gate["si_falla"], gate["recursos"]["slot"], gate["ambito"]),
                         ("retry", False, "item"))  # defaults applied
        take = next(n for n in g["nodos"] if n["id"] == "take")   # NR-1: take vouches for no fork
        self.assertFalse([e for e in take["escribe"] if "fork_expect" in e], take["escribe"])
        self.assertFalse([s["id"] for s in g["senales"] if "fork_expect" in " ".join(s["lee"])
                          and "take" in s["escrito_por"]])

    def test_the_real_graph_names_only_files_that_exist_or_are_owned_elsewhere(self):
        errs = workflow.validate(workflow.load_graph(REAL_GRAPH), REPO)
        for e in errs:
            self.assertIn("does not exist", e)
            self.assertTrue(any(f in e for f in OWNED_ELSEWHERE), e)

    def test_a_missing_top_level_key_and_a_wrong_version(self):  # check 1
        errs = self.errors(lambda g: (g.pop("escritores"), g.update(version=1)))
        self.assertCheck(errs, 1, "escritores")
        self.assertCheck(errs, 1, "version")

    def test_duplicate_node_signal_and_edge_ids(self):  # check 2
        def mutate(g):
            g["nodos"].append(copy.deepcopy(node_of(g, "snapshot")))
            g["senales"].append(copy.deepcopy(signal_of(g, "snapshot_present")))
            g["aristas"].append(copy.deepcopy(edge_of(g, "E1")))
        errs = self.errors(mutate)
        self.assertCheck(errs, 2, "snapshot")
        self.assertCheck(errs, 2, "snapshot_present")
        self.assertCheck(errs, 2, "E1")

    def test_a_node_field_with_an_invalid_value(self):  # check 3
        def mutate(g):
            node_of(g, "gate")["timeout_s"] = 0
            node_of(g, "take")["efecto"] = "loud"
            node_of(g, "fix")["max_rondas"] = "NOT_A_POLICY_KEY"
            node_of(g, "done")["precondicion"] = ["round_open"]   # a typo is no field
            node_of(g, "brief")["args"] = ["--item", "{kye}"]      # nor a misspelt placeholder
            node_of(g, "reply")["reintentos_max"] = -1
        errs = self.errors(mutate)
        self.assertCheck(errs, 3, "gate", "timeout_s")
        self.assertCheck(errs, 3, "take", "efecto")
        self.assertCheck(errs, 3, "fix", "max_rondas")
        self.assertCheck(errs, 3, "done", "precondicion")
        self.assertCheck(errs, 3, "brief", "{kye}")
        self.assertCheck(errs, 3, "reply", "reintentos_max")

    def test_a_missing_script_a_wrong_agent_script_and_a_manual_node_without_text(self):  # 4
        def mutate(g):
            node_of(g, "gate")["script"] = "bin/no-such-gate.py"
            node_of(g, "fix")["script"] = "bin/dispatch.py"
            node_of(g, "review")["prompt"] = "prompts/no-such-review.md"
            node_of(g, "rebase")["manual"] = None
        errs = self.errors(mutate)
        self.assertCheck(errs, 4, "gate", "bin/no-such-gate.py")
        self.assertCheck(errs, 4, "fix", "bin/agent_run.py")
        self.assertCheck(errs, 4, "review", "prompts/no-such-review.md")
        self.assertCheck(errs, 4, "rebase", "manual")

    def test_a_signal_without_evaluator(self):  # check 5 (F50a)
        errs = self.errors(lambda g: g["senales"].append(
            {"id": "moon_full", "ambito": "global", "lee": ["state/policy.json:SLOTS"],
             "escrito_por": ["runner"], "doc": "no code computes it", "niega": None}))
        self.assertCheck(errs, 5, "moon_full")

    def test_an_evaluator_without_signal(self):  # check 5 (F50a)
        with mock.patch.dict(workflow.EVALUATORS, {"ghost_signal": lambda *a: (True, "")}):
            errs = self.errors()
        self.assertCheck(errs, 5, "ghost_signal")

    def test_a_signal_used_but_not_declared_or_of_the_wrong_scope(self):  # check 6
        def mutate(g):
            edge_of(g, "E7")["si"] = "tasks_waiting"                   # not declared
            node_of(g, "snapshot")["precondiciones"] = ["tree_clean"]  # an item signal, a global node
            signal_of(g, "fast_stale")["niega"] = "snapshot_fresh"     # niega across scopes
        errs = self.errors(mutate)
        self.assertCheck(errs, 6, "tasks_waiting")
        self.assertCheck(errs, 6, "snapshot", "tree_clean")
        self.assertCheck(errs, 6, "fast_stale", "snapshot_fresh")

    def test_a_signal_without_writer(self):  # check 7 (F50b)
        errs = self.errors(lambda g: signal_of(g, "tasks_ready").update(escrito_por=[]))
        self.assertCheck(errs, 7, "tasks_ready", "escrito_por")
        errs = self.errors(lambda g: signal_of(g, "tasks_ready").update(
            escrito_por=["triage", "the-wind"]))
        self.assertCheck(errs, 7, "tasks_ready", "the-wind")

    def test_a_signal_read_from_a_field_nobody_writes_is_refused(self):  # check 7 (F17)
        # v1's gate_green read the slot field `gate`, which no node wrote
        errs = self.errors(lambda g: signal_of(g, "fast_green").update(
            lee=["state/work/<key>.json:gate"]))
        self.assertCheck(errs, 7, "fast_green", "state/work/<key>.json:gate")
        # a writer of the file that does not write that field does not cover it
        errs = self.errors(lambda g: signal_of(g, "round_closed").update(
            lee=["state/work/<key>.json:{round.closed_at,verdicts.fast}"]))
        self.assertCheck(errs, 7, "round_closed", "verdicts.fast")
        self.assertFalse([e for e in errs if "round_closed" in e and "round.closed_at" in e])

    def test_an_engine_gate_read_from_a_field_nobody_writes_is_refused(self):  # check 7, F17
        self.assertIn("state/work/<key>.json:{node_since,stall_from,stall_visit,visit}",
                      workflow.GATE_READS["stalled"])
        self.assertEqual(set(workflow.GATE_READS), set(workflow.ENGINE_GATES))
        self.assertEqual(self.errors(), [])   # every gate read has a writer
        with mock.patch.dict(workflow.GATE_READS, {"stalled": ("locks/stall-clock:since",)}):
            errs = self.errors()
        self.assertCheck(errs, 7, "engine gate stalled", "locks/stall-clock:since")

    def test_a_sink(self):  # check 8 (F50c, F54): v1's rebase had no way out
        errs = self.errors(lambda g: g["aristas"].remove(edge_of(g, "E29")))
        self.assertCheck(errs, 8, "rebase", "sink")

    def test_a_terminal_node_with_an_out_edge_and_an_unreachable_node(self):  # check 8
        def mutate(g):
            g["aristas"].append({"id": "E99", "de": "close", "a": "waiting", "doc": "x"})
            g["aristas"] = [e for e in g["aristas"] if e["a"] != "review"]
        errs = self.errors(mutate)
        self.assertCheck(errs, 8, "close", "terminal")
        self.assertCheck(errs, 8, "review", "unreachable")

    def test_retry_without_reintentos_max(self):  # check 9 (F50d)
        errs = self.errors(lambda g: node_of(g, "gate").update(reintentos_max=0))
        self.assertCheck(errs, 9, "gate", "reintentos_max")
        errs = self.errors(lambda g: node_of(g, "brief").update(si_falla_tras_reintentos=None))
        self.assertCheck(errs, 9, "brief", "si_falla_tras_reintentos")

    def test_a_lane_script_that_does_not_exist(self):  # check 10 (F50e)
        errs = self.errors(lambda g: g["carriles"]["heavy"].update(script="bin/no_such_queue.sh"))
        self.assertCheck(errs, 10, "heavy", "bin/no_such_queue.sh")

    def test_a_lane_not_in_crons(self):  # check 10 (F50e, C18)
        errs = self.errors(lambda g: g["carriles"]["work"].update(cron="woodwork-wave"))
        self.assertCheck(errs, 10, "work", "woodwork-wave")
        # registered, but running another script
        (self.orch / "bin" / "crons.txt").write_text(
            '# the register\nwoodwork-watch     "*/15 * * * *"   bin/watch.sh\n'
            'woodwork-pipeline  "*/5 * * * *"    bin/wave.sh\n'
            'woodwork-gate-e2e  "*/5 * * * *"    bin/gate_e2e_queue.sh\n', encoding="utf-8")
        self.assertCheck(self.errors(), 10, "work", "bin/wave.sh")
        (self.orch / "bin" / "crons.txt").unlink()
        self.assertCheck(self.errors(), 10, "crons.txt")

    def test_a_node_in_an_undeclared_lane(self):  # check 10
        self.assertCheck(self.errors(lambda g: node_of(g, "done").update(carril="fast")),
                         10, "done", "fast")

    def test_an_edge_to_an_unknown_node_and_an_unknown_excepto(self):  # check 11
        def mutate(g):
            g["aristas"].append({"id": "E98", "de": "done", "a": "nowhere", "doc": "x"})
            edge_of(g, "E1")["excepto"] = ["close", "limbo"]
            g["aristas"].append({"id": "E97", "de": "waiting", "a": "snapshot", "doc": "x"})
        errs = self.errors(mutate)
        self.assertCheck(errs, 11, "nowhere")
        self.assertCheck(errs, 11, "limbo")
        self.assertCheck(errs, 11, "E97", "snapshot")  # edges move items between item nodes

    def test_a_node_without_hecho_si_and_a_rest_node_with_one(self):  # check 12
        def mutate(g):
            node_of(g, "reply")["hecho_si"] = []
            node_of(g, "waiting")["hecho_si"] = ["round_closed"]
        errs = self.errors(mutate)
        self.assertCheck(errs, 12, "reply")
        self.assertCheck(errs, 12, "waiting")

    def test_a_self_edge_its_run_does_not_falsify(self):  # check 13
        self.assertCheck(self.errors(lambda g: edge_of(g, "E9").update(si="issue_body_changed")),
                         13, "E9")

    def test_heavy_and_slot_resources(self):  # check 14 (F48)
        def mutate(g):
            node_of(g, "gate-e2e")["recursos"] = {"heavy": False}
            node_of(g, "fix")["recursos"] = {"slot": False}
            node_of(g, "gate")["recursos"] = {"github": True, "slot": True}
        errs = self.errors(mutate)
        self.assertCheck(errs, 14, "gate-e2e", "heavy")
        self.assertCheck(errs, 14, "fix", "slot")
        self.assertCheck(errs, 14, "gate", "slot")

    def test_requiere_names_an_unknown_policy_key(self):  # check 15
        self.assertCheck(self.errors(lambda g: node_of(g, "fix").update(requiere=["MODEL_FIXER"])),
                         15, "fix", "MODEL_FIXER")

    def test_an_unbounded_cycle(self):  # check 16 (B4)
        def mutate(g):
            node_of(g, "rebase")["max_rondas"] = None
            node_of(g, "gate")["max_rondas"] = None
        self.assertCheck(self.errors(mutate), 16, "gate", "rebase")
        # gate's own bound is enough for check 16 (every cycle through rebase also goes through
        # gate); the node contract still pins rebase's own (v2.3, check 17)
        errs = self.errors(lambda g: node_of(g, "rebase").update(max_rondas=None))
        self.assertEqual([e for e in errs if not e.startswith("check 17:")], [])
        self.assertCheck(errs, 17, "rebase", "max_rondas")

    def test_efecto_is_pinned_by_role(self):  # M-5, check 17
        for nid, wrong in (("publish", "observa"), ("publish-update", "local"),
                           ("reply", "observa"),
                           ("close", "observa"), ("claim", "local"), ("fix", "observa"),
                           ("implement", "local"), ("review", "publica"), ("gate", "observa")):
            with self.subTest(node=nid, efecto=wrong):
                errs = self.errors(lambda g, nid=nid, wrong=wrong:
                                   node_of(g, nid).update(efecto=wrong))
                self.assertCheck(errs, 17, nid, "efecto")

    def test_the_node_contract(self):  # M-7: one case per row of QA's "survives" table
        def drop(nid, sig):
            return lambda g: node_of(g, nid)["precondiciones"].remove(sig)

        def unless(eid, sig):
            return lambda g: edge_of(g, eid)["si_no"].remove(sig)
        cases = {
            "publish efecto observa": (lambda g: node_of(g, "publish").update(efecto="observa"),
                                       17, "publish"),
            "reply without recursos.github": (lambda g: node_of(g, "reply")["recursos"].update(
                github=False), 17, "reply"),
            "take without head_in_sync": (drop("take", "head_in_sync"), 17, "take"),
            "the heavy lane wired to the work lane's job": (lambda g: g["carriles"]["heavy"].update(
                script="bin/pipeline.sh", cron="woodwork-pipeline"), 17, "heavy"),
            "fast_green written by the runner only": (lambda g: signal_of(g, "fast_green").update(
                escrito_por=["runner"]), 7, "fast_green"),
            "e2e_green written by the runner only": (lambda g: signal_of(g, "e2e_green").update(
                escrito_por=["runner"]), 7, "e2e_green"),
            "item_closed reads closd": (lambda g: signal_of(g, "item_closed").update(
                lee=["state/work/<key>.json:closd"]), 7, "closd"),
            "tasks_ready reads nothing": (lambda g: signal_of(g, "tasks_ready").update(lee=[]),
                                          7, "tasks_ready"),
            "publish-update without e2e_ok": (drop("publish-update", "e2e_ok"), 17,
                                              "publish-update"),
            "publish without pr_body_present": (drop("publish", "pr_body_present"), 17, "publish"),
            "publish without fast_green": (drop("publish", "fast_green"), 17, "publish"),
            "publish-update without fast_green": (drop("publish-update", "fast_green"), 17,
                                                  "publish-update"),
            "publish-update without fix_in_worktree": (drop("publish-update", "fix_in_worktree"),
                                                       17, "publish-update"),
            "rebase without fix_in_worktree": (drop("rebase", "fix_in_worktree"), 17, "rebase"),
            "fix without tree_clean": (drop("fix", "tree_clean"), 17, "fix"),
            "reply without round_open": (drop("reply", "round_open"), 17, "reply"),
            "E22 without si_no rebase_required": (unless("E22", "rebase_required"), 17, "E22"),
            "E23 without si_no rebase_required": (unless("E23", "rebase_required"), 17, "E23"),
            "E27 without si_no rebase_required": (unless("E27", "rebase_required"), 17, "E27"),
            "E24 without si_no pr_published": (unless("E24", "pr_published"), 17, "E24"),
            # NR-8: the edges §5.9 pins, as §4.4 writes them
            "E21 unconditional": (lambda g: edge_of(g, "E21").update(si_todas=[]), 17, "E21"),
            "E31 pointed at done": (lambda g: edge_of(g, "E31").update(a="done"), 17, "E31"),
            "E27 on fast_green": (lambda g: edge_of(g, "E27").update(
                si_todas=["fast_green", "pr_published"]), 17, "E27"),
            "E36 without si_no round_open": (unless("E36", "round_open"), 17, "E36"),
            # NR-7: only take opens rounds
            "gate opens rounds": (lambda g: node_of(g, "gate").update(inicia_ronda=True), 17,
                                  "inicia_ronda"),
            # NR-8, QA's final pass: EVERY edge is pinned as §4.4 writes it - a condition
            # removed, a condition swapped, an excepto changed, a target moved
            "E7 unconditional": (lambda g: edge_of(g, "E7").pop("si"), 17, "E7"),
            "E3 without si_no pr_published": (unless("E3", "pr_published"), 17, "E3"),
            "E18 on review_green": (lambda g: edge_of(g, "E18").update(si="review_green"), 17,
                                    "E18"),
            "E12 on fix_done": (lambda g: edge_of(g, "E12").update(si="fix_done"), 17, "E12"),
            "E4 si_todas swapped": (lambda g: edge_of(g, "E4").update(
                si_todas=["issue_body_changed", "pr_open"]), 17, "E4"),
            "E1 excepto without close": (lambda g: edge_of(g, "E1").update(excepto=[]), 17,
                                         "E1"),
            "E16 pointed at gate": (lambda g: edge_of(g, "E16").update(a="gate"), 17, "E16"),
        }
        for name, (mutate, check, word) in cases.items():
            with self.subTest(name):
                self.assertCheck(self.errors(mutate), check, word)

    def test_a_wrong_typed_field_is_an_error_line_not_a_traceback(self):  # m-4
        cases = {
            "an edge's a is an object": lambda g: edge_of(g, "E5").update(a={"node": "brief"}),
            "an edge's de is a list": lambda g: edge_of(g, "E5").update(de=["claimed"]),
            "a node's carril is a list": lambda g: node_of(g, "done").update(carril=["work"]),
            "a niega is a list": lambda g: signal_of(g, "fast_stale").update(
                niega=["fast_current"]),
            "si is a list": lambda g: edge_of(g, "E7").update(si=["tasks_ready"]),
            "excepto is a string": lambda g: edge_of(g, "E2").update(excepto="ask"),
            "precondiciones is a string": lambda g: node_of(g, "done").update(
                precondiciones="round_open"),
            "escrito_por is a string": lambda g: signal_of(g, "triage_current").update(
                escrito_por="triage"),
            "lee holds a number": lambda g: signal_of(g, "tasks_ready").update(lee=[7]),
            "an id is a number": lambda g: node_of(g, "reply").update(id=5),
            "recursos is a list": lambda g: node_of(g, "gate").update(recursos=["github"]),
            "si_6 is a string": lambda g: node_of(g, "gate").update(si_6="node"),
            "a node is a string": lambda g: g["nodos"].append("gate"),
            "a lane is a list": lambda g: g["carriles"].update(work=["bin/pipeline.sh"]),
            "senales is an object": lambda g: g.update(senales={"x": 1}),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                errs = self.errors(mutate)   # never raises
                self.assertTrue(errs)
                self.assertEqual([e for e in errs if not e.startswith("check ")], [])
        raw = copy.deepcopy(self.raw)
        edge_of(raw, "E5")["a"] = {"node": "brief"}
        node_of(raw, "done")["carril"] = ["work"]
        signal_of(raw, "tasks_ready")["lee"] = [7]
        write_graph(self.orch, raw)
        for args, rc in ((("--validate",), 1), (("--next",), 1), (("--signals",), 0),
                         (("--signals", "--json"), 0), (("--graph",), 0), (("--node", "done"), 0)):
            r = self.run_cli(*args)
            self.assertEqual(r.returncode, rc, f"{args}: {r.stdout[-300:]} {r.stderr[-300:]}")
            self.assertNotIn("Traceback", r.stdout + r.stderr, args)

    def test_check_7_is_one_directional_and_humanos_wildcard_covers_nothing(self):  # m-7
        errs = self.errors(lambda g: signal_of(g, "fast_green").update(escrito_por=["runner"]))
        self.assertCheck(errs, 7, "fast_green", "verdicts.fast")   # verdicts.review is no cover
        errs = self.errors(lambda g: signal_of(g, "item_closed").update(
            lee=["state/work/<key>.json:closd"]))
        self.assertCheck(errs, 7, "item_closed", "closd")   # humano's work:* covers no typo
        errs = self.errors(lambda g: signal_of(g, "round_closed").update(
            lee=["state/work/<key>.json:round"]))
        self.assertCheck(errs, 7, "round_closed", ":round")   # round.closed_at does not cover round
        errs = self.errors(lambda g: signal_of(g, "tasks_ready").update(lee=[]))
        self.assertCheck(errs, 7, "tasks_ready", "lee")

    def test_an_input_it_cannot_read_is_6_not_invalid(self):  # m-8
        for target in (self.orch / "bin" / "crons.txt", self.orch / "prompts"):
            with self.subTest(str(target.relative_to(self.orch))):
                mode = target.stat().st_mode
                os.chmod(target, 0)
                try:
                    if os.access(target, os.R_OK):
                        self.skipTest("running as a user that ignores file modes")
                    r = self.run_cli("--validate")
                    self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
                    self.assertNotIn("Traceback", r.stderr)
                    self.assertEqual(self.run_cli("--next", "--json").returncode, 6)
                finally:
                    os.chmod(target, mode)

    def test_the_cron_register_is_read_with_the_shared_parser(self):  # m-9
        base = (BIN / "crons.txt").read_text(encoding="utf-8")
        pipeline = next(line for line in base.splitlines() if line.startswith("woodwork-pipeline"))
        for name, text in {
                "a job registered twice": base + "\n" + pipeline + "\n",
                "a four-field schedule": base.replace(pipeline, pipeline.replace(
                    '"*/5 * * * *"', '"*/5 * * *"')),
                "a trailing comment": base.replace(pipeline,
                                                   pipeline + "  # the work lane")}.items():
            with self.subTest(name):
                (self.orch / "bin" / "crons.txt").write_text(text, encoding="utf-8")
                self.assertCheck(self.errors(), 10, "crons.txt")

    def test_loose_schema_is_refused(self):  # m-10
        def placeholder(g):
            args = node_of(g, "publish-update")["args"]
            args[args.index("{fork_expect}")] = "{fork-expect}"
        cases = {
            "an unknown top-level key": (lambda g: g.update(nodes=[]), 1, "nodes"),
            "an edge id outside §4.4": (lambda g: edge_of(g, "E7").update(id="E7a"), 11, "E7a"),
            "a fourth lane": (lambda g: g["carriles"].update(
                fast={"script": "bin/watch.sh", "cron": "woodwork-report", "doc": "x"}), 10,
                "fast"),
            "an absolute script": (lambda g: node_of(g, "gate").update(script="/bin/true"), 4,
                                   "/bin/true"),
            "a .. script": (lambda g: node_of(g, "gate").update(script="prompts/../bin/gate.py"),
                            4, ".."),
            "waiting without entrada": (lambda g: node_of(g, "waiting").update(entrada=False), 17,
                                        "waiting"),
            "a token with spaces": (lambda g: node_of(g, "gate")["args"].append("{ key }"), 3,
                                    "{ key }"),
            "a hyphenated placeholder": (placeholder, 3, "{fork-expect}"),
        }
        for name, (mutate, check, word) in cases.items():
            with self.subTest(name):
                self.assertCheck(self.errors(mutate), check, word)
        # a duplicate JSON key: JSON keeps the last one silently (it dropped fork_expect_known)
        text = json.dumps(self.raw, indent=1)
        old = '"precondiciones": [\n    "fast_green",\n    "e2e_ok",\n    "pr_open"'
        self.assertIn(old, text)
        text = text.replace(old, '"precondiciones": ["fast_green"],\n   ' + old, 1)
        (self.orch / "workflow.json").write_text(text, encoding="utf-8")
        errs = workflow.validate(workflow.load_graph(self.orch / "workflow.json"), self.orch)
        self.assertCheck(errs, 2, "precondiciones")

    def test_the_ids_the_engine_names_must_exist(self):  # m-12
        def rename(g):
            node_of(g, "fix")["id"] = "fixer"
            for e in g["aristas"]:
                e["de"] = "fixer" if e["de"] == "fix" else e["de"]
                e["a"] = "fixer" if e["a"] == "fix" else e["a"]
            for sig in g["senales"]:
                sig["escrito_por"] = ["fixer" if w == "fix" else w for w in sig["escrito_por"]]
        self.assertCheck(self.errors(rename), 17, "fix")

    def test_only_max_rondas_bounds_a_cycle(self):  # m-6
        self.assertCheck(self.errors(lambda g: node_of(g, "take").update(max_rondas=None)), 16,
                         "take", "max_rondas")

    def test_the_validate_cli_and_its_exit_codes(self):
        r = self.run_cli("--validate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK 21 nodes, 41 edges, 54 signals", r.stdout)
        raw = copy.deepcopy(self.raw)
        raw["aristas"].remove(edge_of(raw, "E29"))
        node_of(raw, "gate")["timeout_s"] = -5
        write_graph(self.orch, raw)
        r = self.run_cli("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("check 8:", r.stdout)
        self.assertIn("check 3:", r.stdout)   # every error printed, not the first one
        (self.orch / "workflow.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.run_cli("--validate").returncode, 6)
        self.assertEqual(self.run_cli("--validate", "--bogus").returncode, 2)
        self.assertEqual(self.run_cli("--help").returncode, 0)


# =========================================================================== exit codes

class Exit(Engine):

    def test_an_unreadable_state_file_is_6_without_a_traceback(self):  # F10 [R]
        (self.orch / "state" / "queue.json").write_text("{half a file", encoding="utf-8")
        for args in (("--next",), ("--next", "--json"), ("--next", "--lane", "work", "--json"),
                     ("--explain", "pr-340"), ("--eval", "snapshot_fresh")):
            r = self.run_cli(*args)
            self.assertEqual(r.returncode, 6, f"{args}: {r.stdout} {r.stderr}")
            self.assertNotIn("Traceback", r.stderr)
            self.assertNotIn("NameError", r.stderr)
            self.assertIn("queue.json", r.stderr)
        view = workflow.View.load(now=NOW)   # the View names the error; decide refuses on it
        self.assertTrue(any("queue.json" in e for e in view.errors))
        with self.assertRaises(workflow.Unreadable):
            workflow.decide(view, "work")
        # a state directory that cannot be listed is unreadable too, never a traceback
        (self.orch / "state" / "queue.json").write_text("[]", encoding="utf-8")
        (self.orch / "state" / "work").mkdir(exist_ok=True)
        os.chmod(self.orch / "state" / "work", 0)
        try:
            if os.access(self.orch / "state" / "work", os.R_OK):
                self.skipTest("running as a user that ignores file modes")
            r = self.run_cli("--next", "--json")
            self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            with self.assertRaises(workflow.Unreadable), \
                    contextlib.redirect_stderr(io.StringIO()):   # StateError prints its reason
                workflow.View.load(now=NOW)
        finally:
            os.chmod(self.orch / "state" / "work", 0o700)

    def test_next_json_exit_codes(self):  # F59
        r = self.run_cli("--next", "--json", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        doc = json.loads(r.stdout)
        self.assertEqual((doc["node"], doc["accion"], doc["lane"]), ("snapshot", "run", "observe"))
        # everything current: the node is null and the exit is still 0
        self.put_snapshot()
        self.mark("adopt", "triage")
        self.write_selection()
        r = self.run_cli("--next", "--json", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        doc = json.loads(r.stdout)
        self.assertEqual((doc["node"], doc["accion"], doc["subject"], doc["why"]),
                         (None, None, None, "nothing eligible"))
        for lane in LANES:
            r = self.run_cli("--next", "--lane", lane, "--json", "--now", NOW_ISO)
            self.assertEqual((r.returncode, json.loads(r.stdout)["lane"]), (0, lane))
        # an invalid graph: 1, and nothing is proposed
        raw = copy.deepcopy(self.raw)
        raw["aristas"].remove(edge_of(raw, "E29"))
        write_graph(self.orch, raw)
        r = self.run_cli("--next", "--json", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.strip(), "")
        self.assertIn("check 8", r.stderr)
        # unreadable state: 6
        write_graph(self.orch, self.raw)
        (self.orch / "state" / "answers.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.run_cli("--next", "--json", "--now", NOW_ISO).returncode, 6)
        # usage: 2
        self.assertEqual(self.run_cli("--next", "--lane", "sideways").returncode, 2)
        self.assertEqual(self.run_cli("--next", "--now", "yesterday").returncode, 2)
        self.assertEqual(self.run_cli().returncode, 2)


# =========================================================================== the View

class View(Engine):

    def rich_world(self):
        """Two PR items and an issue item; a lease, a running marker, a pending result, briefs, a
        PR body, answers, backoffs: every kind of input a decision reads."""
        tasks = [task("cr-340-1"), task("cr-341-1", pr=341, status="taken", taken_by="pr-341")]
        a = pr_record(340, node="waiting")
        b = self.briefed(pr_record(341, node="brief", visit=3, round=a_round(tasks=("cr-341-1",))),
                         tasks)
        c = issue_record(380, node="gate", visit=5, head=H1, tree=T1,
                         verdicts=verdicts(fast(T1)), running={
                             "node": "gate", "lane": "work", "pid": 2 ** 22 + 7, "pid_start": 1,
                             "boot_id": "x", "since": SINCE})
        self.world(a, b, c, tasks=tasks)
        self.pr_body("issue-380")
        state.write("slots/1", leased(1, "pr-356"))
        state.write("results/L20261201T185900-pr-358-fix-cd34",
                    {"schema": 1, "lease": "L20261201T185900-pr-358-fix-cd34", "kind": "agent",
                     "subject": "pr-358", "node": "fix", "visit": 2, "status": "DONE",
                     "consumed_at": None, "refused": None})
        state.write("answers", {"ask-pr-340-v1": {"id": "ask-pr-340-v1", "subject": "pr-340",
                                                  "answer": None, "visit": 1}})
        state.write("backoff", {"node:gate:issue-380": {"failures": 1, "until": iso(NOW + 60),
                                                        "escalated": False}})
        self.write_selection()

    def test_one_read_many_per_decision_and_no_other_read(self):  # F58
        self.rich_world()
        calls = []
        real = state.read_many

        def counting(*args, **kwargs):
            calls.append((args, kwargs))
            return real(*args, **kwargs)

        with mock.patch.object(state, "read_many", counting):
            view = workflow.View.load(now=NOW)
        self.assertEqual(len(calls), 1)
        (names, *_), kwargs = calls[0]
        self.assertTrue(set(state.CONCEPTS) | {"snapshot"} <= set(names))
        self.assertEqual(set(kwargs.get("prefixes") or calls[0][0][1]),
                         {"work/", "slots/", "results/"})
        for lane in LANES:
            workflow.decide(view, lane)   # warm up (lazy imports open files)
        touched = []

        def forbidden(name):
            def fn(*args, **kwargs):
                touched.append(name)
                raise AssertionError(f"decide called {name}")
            return fn

        with recording_opens() as opened, \
                mock.patch.object(state, "read_many", forbidden("state.read_many")), \
                mock.patch.object(state, "read", forbidden("state.read")), \
                mock.patch.object(state, "version", forbidden("state.version")), \
                mock.patch.object(state, "inputs", forbidden("state.inputs")), \
                mock.patch.object(state, "list_names", forbidden("state.list_names")), \
                mock.patch.object(lease, "identity_matches", forbidden("lease.identity_matches")), \
                mock.patch.object(lease, "proc_start", forbidden("lease.proc_start")), \
                mock.patch.object(lease, "boot_id", forbidden("lease.boot_id")):
            for lane in LANES:
                workflow.decide(view, lane)
            for key in view.work:
                for signal in workflow.EVALUATORS:
                    workflow.evaluate(view, signal, key)
        self.assertEqual(opened, [])
        self.assertEqual(touched, [])

    def test_staleness_reads_no_history(self):  # F72
        self.rich_world()
        with open(self.orch / "history.jsonl", "a", encoding="utf-8") as fh:
            fh.write('{"ts": "2026-12-01T00:00:00Z", "action": "triage"}\n' * 20000)
            fh.write("not json at all\n")
        with recording_opens() as opened:
            view = workflow.View.load(now=NOW)
            docs = {lane: workflow.decide(view, lane) for lane in LANES}
        self.assertFalse([p for _, p in opened if p.endswith("history.jsonl")], opened)
        self.assertIsNone(docs["observe"]["node"])  # every observer is current by its marks

    def test_one_now_per_view(self):  # F73
        self.rich_world()
        view = workflow.View.load(now=NOW)
        self.assertEqual((view.now, view.now_iso), (NOW, NOW_ISO))
        clock = []
        with mock.patch.object(time, "time", lambda: clock.append(1) or NOW + 999):
            docs = [workflow.decide(view, lane) for lane in LANES]
        self.assertEqual(clock, [])
        self.assertEqual({d["at"] for d in docs}, {NOW_ISO})
        self.assertEqual(workflow.decide(view, "work"), workflow.decide(view, "work"))
        # the M2 boundary is exact: 840 s old is stale, 839 s fresh
        self.put_snapshot(fetched=iso(NOW - 840))
        self.assertIs(self.value("snapshot_fresh"), False)
        self.put_snapshot(fetched=iso(NOW - 839))
        self.assertIs(self.value("snapshot_fresh"), True)

    def test_a_malformed_record_is_skipped_not_fatal(self):  # M-8
        self.world(self.at_fix_done(340), pr_record(341))
        self.assertEqual(self.decide("work")["subject"], "pr-340")
        good = self.get("pr-341")
        cases = {"node a list": {"node": ["waiting"]}, "node a number": {"node": 5},
                 "next a string": {"next": "take"},
                 "next.node a list": {"next": {"node": ["take"], "run_visit": 1}},
                 "parked.node a list": {"parked": {"reason": "x", "wake_on": "result",
                                                   "node": ["take"]}},
                 "round a string": {"round": "r1"}, "results a list": {"results": []},
                 "verdicts a string": {"verdicts": "green"}, "manual a list": {"manual": []},
                 "visit a string": {"visit": "3"}}
        for name, bad in cases.items():
            with self.subTest(name):
                self.put({**good, **bad})
                for lane in LANES:
                    workflow.decide(self.view(), lane)   # never raises
                d = self.decide("work")
                self.assertEqual((d["node"], d["subject"]), ("gate", "pr-340"))   # the others go on
                self.assertIn("pr-341", [m["subject"] for m in d["malformed"]])   # runner's flag
                only = workflow.decide_for(self.view(), "work", "pr-341")
                self.assertTrue(only["skipped"][0]["why"].startswith("malformed work record"),
                                only["skipped"])
        self.put(good)
        (self.orch / "state" / "work" / "pr-341.json").write_text("[1, 2]", encoding="utf-8")
        state.write("slots/1", {"schema": 2, "n": 1, "state": "leased",
                                "lease": "L20261201T181000-pr-340-fix-ab12", "holder": "pr-340"})
        for lane in LANES:
            workflow.decide(self.view(), lane)
        d = self.decide("work")
        self.assertEqual({m["subject"] for m in d["malformed"]}, {"pr-341", "slot-1"})
        r = self.run_cli("--next", "--lane", "work", "--json", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_every_field_the_view_computes_on_is_shape_checked(self):  # NR-6
        self.world(self.at_fix_done(340), pr_record(341))
        good = self.get("pr-341")
        cases = {"issues a number": {"issues": 5}, "issues a string": {"issues": "380"},
                 "head a number": {"head": 7}, "brief a string": {"brief": "b.md"},
                 "brief.path a list": {"brief": {"path": ["b.md"]}},
                 "running a string": {"running": "gate"}, "pr a list": {"pr": [341]},
                 "stall_visit a string": {"stall_visit": "3"},
                 "node_since a number": {"node_since": 17},
                 "fix_in_worktree a string": {"fix_in_worktree": "yes"}}
        for name, bad in cases.items():
            with self.subTest(name):
                self.put({**good, **bad})
                for lane in LANES:
                    workflow.decide(self.view(), lane)   # never a traceback
                d = self.decide("work")
                self.assertEqual((d["node"], d["subject"]), ("gate", "pr-340"))
                self.assertIn(("pr-341", "work"),
                              [(m["subject"], m["kind"]) for m in d["malformed"]], d["malformed"])
        r = self.run_cli("--next", "--lane", "work", "--json", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_an_engine_error_is_reported_as_one_not_as_a_malformed_record(self):  # NR-19
        import runner
        self.world(self.at_fix_done(340), pr_record(341))
        real = workflow._busy

        def busy(view, key, w):
            if key == "pr-341":
                raise KeyError("a bug in the engine")
            return real(view, key, w)
        with mock.patch.object(workflow, "_busy", busy), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            d = self.decide("work")
            only = workflow.decide_for(self.view(), "work", "pr-341")
        self.assertEqual((d["node"], d["subject"]), ("gate", "pr-340"))   # the others go on
        mine = [m for m in only["malformed"] if m["subject"] == "pr-341"]
        self.assertEqual([m["kind"] for m in mine], ["engine"], only["malformed"])
        self.assertIn("KeyError", mine[0]["traceback"])
        self.assertTrue(only["skipped"][0]["why"].startswith("engine error"), only["skipped"])
        self.assertNotIn("malformed work record", json.dumps(d["skipped"]))
        self.assertEqual(runner.flag_records(only, NOW), [])   # nobody repairs a healthy record
        self.assertIn("engine error", err.getvalue())
        self.assertIn("Traceback", err.getvalue())   # loud, with its traceback

    def test_a_corrupt_work_record_is_skipped_with_its_reason(self):  # §1.6
        self.world(pr_record(341))
        (self.orch / "state" / "work" / "pr-340.json").write_text("{torn", encoding="utf-8")
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340") if "unreadable" in w], d["skipped"])
        self.put_queue(task("cr-341-1", pr=341))   # one corrupt item never blocks the others
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"]), ("take", "pr-341"))


# =========================================================================== watermarks

class Watermarks(Engine):

    def test_adopt_is_due_after_a_new_snapshot_and_done_after_its_mark(self):  # F11 [R]
        self.put_snapshot()
        d = self.decide("observe")
        self.assertEqual((d["node"], d["accion"]), ("adopt", "run"))   # no mark yet
        self.mark("adopt")
        d = self.decide("observe")
        self.assertEqual(d["node"], "triage")
        self.assertTrue([w for w in self.skipped(d, node="adopt") if w.startswith("done")])
        # v1 compared the snapshot's clock with state.json's rebuilt_at, which every write
        # refreshes: after a snapshot adopt was never due again. v2 compares versions.
        self.put_snapshot(fetched="2026-12-01T18:57:00Z")
        self.assertEqual(self.decide("observe")["node"], "adopt")
        self.mark("adopt")
        (self.orch / "deps.json").write_text('{"not_work": {"1": "x"}}', encoding="utf-8")
        self.assertEqual(self.decide("observe")["node"], "adopt")   # deps.json is an input too
        self.mark("adopt")
        self.assertNotEqual(self.decide("observe")["node"], "adopt")

    def test_a_snapshot_fetched_before_triage_is_still_due(self):  # F12 [R]
        self.put_snapshot()
        seen = state.inputs("triage")                            # triage captures first...
        self.put_snapshot(fetched="2026-12-01T18:56:00Z")       # ...a snapshot lands meanwhile...
        state.mark("triage", **seen)                            # ...and it marks what it read
        self.mark("adopt")
        d = self.decide("observe")
        self.assertEqual((d["node"], d["accion"]), ("triage", "run"))
        self.assertIs(self.value("triage_current"), False)

    def test_a_no_op_triage_does_not_make_triage_eligible_again(self):  # F12 [R]
        self.put_snapshot()
        self.mark("adopt")
        self.assertEqual(self.decide("observe")["node"], "triage")
        queue = state.read("queue", [])
        self.mark("triage")   # triage ran, queued nothing, and marked anyway (F12)
        self.assertEqual(state.read("queue", []), queue)
        d = self.decide("observe")
        self.assertEqual(d["node"], "select")
        self.assertTrue([w for w in self.skipped(d, node="triage") if w.startswith("done")])

    def test_select_is_done_until_an_input_changes(self):  # F13 [R]
        self.put_snapshot()
        self.mark("adopt", "triage")
        self.assertEqual(self.decide("observe")["node"], "select")
        self.write_selection()                       # select ran: the pick and its inputs
        self.assertIsNone(self.decide("observe")["node"])
        state.write("prs", {"340": {"number": 340, "ours": True}})   # an input changed
        self.assertEqual(self.decide("observe")["node"], "select")
        self.write_selection()
        self.assertIsNone(self.decide("observe")["node"])
        state.update("selection", lambda s: {**s, "consumed_at": NOW_ISO, "consumed_by": "humano"},
                     "test")                         # a human consumed it: a new pick is due
        self.assertEqual(self.decide("observe")["node"], "select")
        self.write_selection()
        self.put(pr_record(340))                     # an item now holds issue 334: work:issues
        self.assertEqual(self.decide("observe")["node"], "select")

    def test_the_first_ticks_on_todays_disk(self):  # §1.7: v1 slot files, no marks, no work/
        for n in range(1, 13):
            state.write(f"slots/{n}", {"n": n, "branch": f"fix/{n}-x", "state": "idle",
                                       "issue": n, "pid": None, "sha_pushed": H0})
        self.assertEqual(self.decide("observe")["node"], "snapshot")
        self.put_snapshot()
        self.assertEqual(self.decide("observe")["node"], "adopt")
        self.mark("adopt")   # a mark without the migration: the v1 files keep adopt due
        d = self.decide("observe")
        self.assertEqual(d["node"], "adopt")
        self.assertIs(self.value("legacy_slots"), True)
        d = self.decide("work")
        self.assertIsNone(d["node"])   # no item, and nothing takes the v1 slot


# =========================================================================== modes

class Modes(Engine):

    def test_unimplemented_is_skipped_and_reported_exit_0(self):  # F14 [R]
        self.regraph(lambda g: node_of(g, "gate").update(implemented=False))
        self.world(self.at_fix_done())
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertIn("not implemented", self.skipped(d, "pr-340", "gate"))
        r = self.run_cli("--next", "--lane", "work", "--json", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(json.loads(r.stdout)["node"])
        r = self.run_cli("--next", "--lane", "work", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("NOTHING ELIGIBLE", r.stdout)
        self.assertIn("not implemented", r.stdout)

    def test_a_manual_node_yields_a_manual_decision(self):  # F14, D2
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        rec = self.briefed(pr_record(node="brief", visit=3, round=a_round()), tasks)
        self.world(rec, tasks=tasks)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["subject"], d["run_visit"]),
                         ("fix", "manual", "pr-340", 4))
        self.assertEqual(d["manual"]["reason"], "MODEL_FIX is not set (D2)")
        self.assertEqual(d["manual"]["task_id"], rules.manual_task_id("fix", "pr-340", H0, 4))
        self.assertEqual(d["manual"]["retry"], 0)
        self.assertIn("python3 bin/work.py record pr-340 fix", d["manual"]["instruction"])
        self.assertIn("Fix round 1 of PR #340", d["manual"]["instruction"])
        self.assertEqual(d["edge"], "E10 brief→fix")
        self.set_policy(MODEL_FIX="manual")         # the ops note: the literal manual
        self.assertEqual(self.decide("work")["manual"]["reason"], "MODEL_FIX=manual")
        self.set_policy(MODEL_FIX="prov/model")
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("fix", "spawn"))
        self.set_policy()
        base = rules.manual_task_id("fix", "pr-340", H0, 4)
        self.put_queue(*tasks, manual_task(base, "fix", "pr-340", 4, status="done"),
                       manual_task(base + "0", "fix", "pr-340", 40, status="done"))
        d = self.decide("work")   # a closed task holds the id: -r1 (B2, M7), v40 is no retry
        self.assertEqual((d["manual"]["task_id"], d["manual"]["retry"]), (base + "-r1", 1))

    def test_a_cooling_provider_makes_an_agent_node_manual(self):  # D2, M7
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        self.world(self.briefed(pr_record(node="brief", visit=3, round=a_round()), tasks),
                   tasks=tasks)
        self.set_policy(MODEL_FIX="prov/model")
        state.write("backoff", {"provider:prov/model": {"failures": 3, "until": iso(NOW + 300),
                                                         "escalated": False}})
        d = self.decide("work")
        self.assertEqual((d["accion"], d["manual"]["reason"]),
                         ("manual", "provider prov/model cooling (D2)"))
        state.write("backoff", {"provider:prov/model": {"failures": 2, "until": iso(NOW + 300),
                                                         "escalated": False}})
        self.assertEqual(self.decide("work")["accion"], "spawn")   # 2 < PROVIDER_MANUAL_AFTER

    def test_claim_needs_a_selected_issue(self):  # F56
        self.put_snapshot()
        self.mark("adopt", "triage")
        self.write_selection()
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, node="claim")
                         if w.startswith("precondition selection_picks_issue=False")])
        self.write_selection({"kind": "issue", "issue": 380, "cost": 0, "reason": "cheapest"})
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["subject"], d["run_visit"]),
                         ("claim", "manual", "issue-380", 0))
        self.assertEqual(d["manual"]["task_id"], "man-claim-issue-380-none-v0")
        self.assertIn("python3 bin/work.py claim --check --issue 380", d["manual"]["instruction"])
        self.put_queue(manual_task("man-claim-issue-380-none-v0", "claim", "issue-380", 0))
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertIn("waiting for manual task man-claim-issue-380-none-v0",
                      self.skipped(d, node="claim"))
        state.update("selection", lambda s: {**s, "consumed_at": NOW_ISO}, "test")
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, node="claim") if w.startswith("done")])

    def test_an_unimplemented_or_manual_node_never_blocks_another_item(self):  # F14 [R]
        self.regraph(lambda g: node_of(g, "gate").update(implemented=False))
        self.world(self.at_fix_done(340), pr_record(341), tasks=[task("cr-341-1", pr=341)])
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"]), ("take", "pr-341"))
        self.assertIn("not implemented", self.skipped(d, "pr-340"))
        # a manual node waiting for its human does not block the next item either
        write_graph(self.orch, self.raw)
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        rec = self.briefed(pr_record(340, node="brief", visit=3, round=a_round()), tasks)
        self.world(rec, self.at_fix_done(341), tasks=tasks
                   + [manual_task(rules.manual_task_id("fix", "pr-340", H0, 4), "fix", "pr-340", 4)])
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"]), ("gate", "pr-341"))
        self.assertTrue([w for w in self.skipped(d, "pr-340") if "waiting for manual task" in w])


# =========================================================================== pause

class Pause(Engine):

    def test_paused_only_observa_nodes_are_eligible(self):  # F15 [R]
        replied = a_round(tasks=("cr-341-1",), outcomes={"cr-341-1": {"outcome": "fixed"}},
                          replies={"cr-341-1": {"comment_id": 1, "url": "u", "at": SINCE}})
        self.world(self.at_fix_done(340), pr_record(341, node="reply", visit=8, round=replied))
        self.pause()
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"], d["accion"]), ("done", "pr-341", "run"))
        self.assertTrue([w for w in self.skipped(d, "pr-340", "gate") if w.startswith("paused")])
        self.edit("pr-341", round={**replied, "closed_at": SINCE}, node="done", visit=9)
        d = self.decide("work")   # an advance is bookkeeping: it goes on while paused
        self.assertEqual((d["node"], d["subject"], d["accion"]), ("waiting", "pr-341", "advance"))
        self.edit("pr-341", node="waiting", visit=10)   # the runner advanced it
        self.put_snapshot(fetched="2026-12-01T18:30:00Z", prs=[spr(340), spr(341), spr(356)])
        self.assertEqual(self.decide("observe")["node"], "snapshot")   # observa still runs
        # no manual task is created while paused (D-f)
        tasks = [task("cr-356-1", pr=356, status="taken", taken_by="pr-356")]
        self.put(self.briefed(pr_record(356, node="brief", visit=3,
                                        round=a_round(tasks=("cr-356-1",))), tasks))
        self.put_queue(*tasks)
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, "pr-356", "fix") if w.startswith("paused")])
        self.pause("not json")   # an unreadable marker is a pause too (the safe side)
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, "pr-340", "gate") if w.startswith("paused")])
        (self.orch / "locks" / "loop-paused").unlink()
        self.assertEqual(self.decide("work")["node"], "gate")

    def test_publish_publish_update_and_reply_are_never_decided_while_paused(self):  # M-5
        rec1 = issue_record(node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H1,
                            fork_expect=H1, results={"implement": outcome(2, kind="manual")},
                            verdicts=verdicts(fast(T1), e2e(T1)))
        rec2 = pr_record(341, node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H0,
                         round=a_round(tasks=("cr-341-1",)), verdicts=verdicts(fast(T1), e2e(T1)))
        rec3 = pr_record(356, node="publish-update", visit=7, head=H2, tree=T1,
                         round=a_round(tasks=("cr-356-1",),
                                       outcomes={"cr-356-1": {"outcome": "fixed", "note": ""}}),
                         published={"sha": H2, "tree": T1, "at": NOW_ISO, "pr": 356,
                                    "mode": "update"})
        rec4 = pr_record(358, node="waiting")   # merged: gone from the snapshot
        rec5 = pr_record(361, node="waiting")   # GitHub cannot merge it: E6, a manual rebase
        self.world(rec1, rec2, rec3, rec4, rec5,
                   prs=[spr(341, H0), spr(356, H2), spr(361, H0, mergeable=False)])
        self.pr_body("issue-380")
        expect = {"issue-380": "publish", "pr-341": "publish-update", "pr-356": "reply",
                  "pr-358": "close", "pr-361": "rebase"}
        view = self.view()
        for key, node in expect.items():
            self.assertEqual(workflow.decide_for(view, "work", key)["node"], node, key)
        self.pause()
        view = self.view()
        for key in expect:
            d = workflow.decide_for(view, "work", key)
            self.assertIsNone(d["node"], key)
            self.assertTrue(d["skipped"][0]["why"].startswith("paused"), d["skipped"])
        # whatever the labels say: relabelled observa (a graph the validator refuses), the role
        # still refuses, and a manual node still makes no manual task (D-f)
        raw = copy.deepcopy(self.raw)
        for nid in ("publish", "publish-update", "reply", "close", "rebase", "fix", "claim"):
            node_of(raw, nid)["efecto"] = "observa"
        write_graph(self.orch, raw)
        graph = workflow.load_graph(self.orch / "workflow.json")
        self.assertTrue([e for e in workflow.validate(graph, self.orch)
                         if e.startswith("check 17:")])
        view = workflow.View.load(now=NOW, graph=graph)
        for key in expect:
            d = workflow.decide_for(view, "work", key)
            self.assertIsNone(d["node"], d["why"])
            self.assertTrue(d["skipped"][0]["why"].startswith("paused"), d["skipped"])

    def test_a_stall_waits_for_the_resume_while_paused(self):  # §6.11: no escalation while paused
        self.set_policy(E2E_GATE="geometry-only")
        self.world(self.at_gate_green(files=("docs/x.md",), dirty=True, node_since=LONG_AGO),
                   pr_record(341, node="gate", visit=5, head=H1, tree=T1,
                             verdicts=verdicts(fast(T1, "red")), node_since=LONG_AGO))
        self.write_selection()
        self.pause()
        for lane in LANES:
            self.assertIsNone(self.decide(lane)["node"])
        (self.orch / "locks" / "loop-paused").unlink()
        d = self.decide("work")
        self.assertEqual((d["accion"], d.get("stall")), ("escalate", True))


# =========================================================================== edges

class Edges(Engine):

    def test_the_items_node_and_its_edges_choose_the_next_node(self):  # F16
        rec = self.at_fix_done()
        self.world(rec)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("gate", "run", "E14 fix→gate"))
        self.assertIn("E14 fix→gate holds [fix_done=True]", d["why"])
        self.edit("pr-340", node="take")          # the same facts at another node
        d = self.decide("work")
        self.assertEqual((d["node"], d["edge"]), ("brief", "E8 take→brief"))
        self.edit("pr-340", node="waiting")       # at rest, no task: no edge holds
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340")
                         if w.startswith("at waiting: no edge holds")])

    def test_the_first_edge_that_holds_decides_even_when_its_target_waits(self):  # §4.1
        rec = issue_record(node="gate", visit=5, head=H1, tree=T1, fork_head=H0, fork_expect=H0,
                           verdicts=verdicts(fast(T1, behind=3)))
        rebase_task = manual_task(rules.manual_task_id("rebase", "issue-380", H1, 6), "rebase",
                                  "issue-380", 6)
        self.world(rec, tasks=[rebase_task])
        d = self.decide("work")   # E21 (rebase) holds and waits: E22 is never considered
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "issue-380", "rebase")
                         if w.startswith("waiting for manual task")])
        self.assertIsNone(self.decide("heavy")["node"])

    def test_a_changed_issue_body_goes_to_brief_before_and_to_ask_after_publication(self):  # F41
        rec = issue_record(node="review", visit=3)
        self.world(rec, issues=[sissue(380, BODY1)])
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("brief", "run", "E3 *→brief"))
        pr = pr_record(340, node="waiting", issue_bodies={"334": BODY0})
        self.world(pr, issues=[sissue(334, BODY1), sissue(380)], prs=[spr(340)])
        d = workflow.decide_for(self.view(), "work", "pr-340")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("ask", "manual", "E4 *→ask"))
        self.assertEqual(d["question"]["source"], "issue-body")
        self.assertEqual(d["question"]["about"], {"334": BODY1})
        self.assertIn("issue-body", d["manual"]["instruction"])
        # the question ends with its own "?": the template adds no stop after it ("?." never)
        self.assertIn("does the PR still answer it? Then: python3 bin/work.py answer pr-340",
                      d["manual"]["instruction"])
        self.assertNotIn("?.", d["manual"]["instruction"])

    def test_an_unknown_e2e_policy_never_routes(self):  # F43
        self.set_policy(E2E_GATE="never")
        self.world(self.at_gate_green())
        self.assertIsNone(self.value("e2e_required", "pr-340"))
        for lane in ("work", "heavy"):
            d = self.decide(lane)
            self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(self.decide("work"), "pr-340")
                         if "e2e_required=None" in w])
        self.edit("pr-340", node_since=LONG_AGO)   # a wait longer than STALL_AFTER_S escalates
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["subject"]), ("gate", "escalate", "pr-340"))

    def test_a_fix_round_goes_through_gate_e2e_by_default(self):  # F43, Q1
        self.world(self.at_gate_green())
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertIn("next is gate-e2e (lane heavy)", self.skipped(d, "pr-340"))
        d = self.decide("heavy")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("gate-e2e", "run", "E22 gate→gate-e2e"))
        self.assertIn(str(self.orch / "targets" / "lane-heavy"), d["args"])
        self.set_policy(E2E_GATE="geometry-only")
        self.edit("pr-340", verdicts=verdicts(fast(T1, files=("docs/usage.md",))))
        d = self.decide("work")
        self.assertEqual((d["node"], d["edge"]), ("publish-update", "E23 gate→publish-update"))

    def test_a_draft_idle_14_days_goes_to_ask(self):  # F51
        idle = iso(NOW - 15 * 86400)
        self.world(pr_record(377), prs=[spr(377, draft=True, updated_at=idle)])
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("ask", "manual", "E2 *→ask"))
        self.assertEqual(d["question"], {"source": "draft-idle", "about": idle,
                                         "question": d["question"]["question"]})
        self.put_snapshot(prs=[spr(377, draft=True, updated_at=iso(NOW - 13 * 86400))])
        self.mark("adopt", "triage")
        self.assertIsNone(self.decide("work")["node"])
        self.put_snapshot(prs=[spr(377, draft=True, updated_at=idle)])
        self.mark("adopt", "triage")
        state.write("answers", {"ask-pr-377-v1": {"id": "ask-pr-377-v1", "subject": "pr-377",
                                                  "source": "draft-idle", "about": idle,
                                                  "answer": "keep it", "visit": 1}})
        self.assertIsNone(self.decide("work")["node"])   # this updated_at is acknowledged

    def test_ask_needs_a_blocked_result(self):  # F52
        rec = pr_record(node="fix", visit=4, round=a_round(),
                        results={"fix": outcome(4, "BLOCKED", head=H0)})
        self.world(rec)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("ask", "manual", "E12 fix→ask"))
        self.assertEqual(d["question"]["source"], "agent")
        self.assertIn("BLOCKED", d["question"]["question"])
        self.edit("pr-340", results={"fix": outcome(4, head=H1)}, head=H1, head_tree=T1)
        self.assertEqual(self.decide("work")["node"], "gate")
        # an open record in answers.json alone (v1's blocked_on_a_human) never asks
        self.world(pr_record(341))
        state.write("answers", {"ask-pr-341-v2": {"id": "ask-pr-341-v2", "subject": "pr-341",
                                                  "answer": None, "visit": 2}})
        self.assertIsNone(workflow.decide_for(self.view(), "work", "pr-341")["node"])

    def test_rebase_goes_back_to_gate(self):  # F54
        rec = pr_record(node="rebase", visit=6, head=H2, tree=T2, fork_head=H0,
                        verdicts=verdicts(fast(T1, behind=4)), results={"rebase": outcome(6, head=H2)})
        self.world(rec)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("gate", "run", "E29 rebase→gate"))
        self.world(pr_record(341), prs=[spr(341, mergeable=False)])   # E6 waiting→rebase
        d = workflow.decide_for(self.view(), "work", "pr-341")
        self.assertEqual((d["node"], d["accion"], d["edge"]),
                         ("rebase", "manual", "E6 waiting→rebase"))
        self.assertIn("onto origin/develop", d["manual"]["instruction"])

    def test_a_rebased_branch_that_contains_the_base_goes_on_to_publish(self):  # B4
        self.set_policy(E2E_GATE="geometry-only")
        rec = issue_record(node="gate", visit=7, head=H2, tree=T2, fork_head=H1, fork_expect=H1,
                           verdicts=verdicts(fast(T2, behind=0, files=("docs/x.md",), sha=H2)))
        self.world(rec)
        self.pr_body("issue-380")
        self.assertIs(self.value("rebase_required", "issue-380"), False)
        d = self.decide("work")
        self.assertEqual((d["node"], d["edge"]), ("publish", "E24 gate→publish"))
        # a published PR whose snapshot still says "conflicts" but which contains the base
        rec = self.at_gate_green(341, behind=0, files=("docs/x.md",))
        self.world(rec, prs=[spr(341, mergeable=False)])
        self.assertIs(self.value("pr_conflicts", "pr-341"), True)
        self.assertIs(self.value("rebase_required", "pr-341"), False)
        d = workflow.decide_for(self.view(), "work", "pr-341")
        self.assertEqual(d["node"], "publish-update")

    def test_no_pr_and_not_behind_is_not_a_rebase(self):  # B4
        rec = issue_record(node="gate", visit=5, head=H1, tree=T1, fork_head=H0, fork_expect=H0,
                           verdicts=verdicts(fast(T1)))
        self.world(rec)
        self.assertIs(self.value("pr_conflicts", "issue-380"), False)
        self.assertIs(self.value("rebase_required", "issue-380"), False)
        self.assertEqual(self.decide("heavy")["node"], "gate-e2e")
        self.edit("issue-380", verdicts=verdicts(fast(T1, behind=2)))   # a first publication behind
        self.assertIs(self.value("rebase_required", "issue-380"), True)
        d = self.decide("work")
        self.assertEqual((d["node"], d["edge"]), ("rebase", "E21 gate→rebase"))

    def test_a_tree_that_moves_at_gate_is_gated_again(self):  # M1
        rec = self.at_gate_green(head=H2, tree=T2)   # verdict for T1, the tree is now T2
        self.world(rec)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("gate", "run", "E20b gate→gate"))
        self.assertIn(H2, d["args"])
        self.edit("pr-340", node="gate-e2e", visit=6)   # it moved while waiting for the heavy lane
        d = self.decide("work")
        self.assertEqual((d["node"], d["edge"]), ("gate", "E25b gate-e2e→gate"))

    def test_a_failed_first_publication_is_not_decided_again_in_a_loop(self):  # Note 8
        # no round: a round never takes the first-publication lane (M-3, v2.3)
        rec = pr_record(377, node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H0,
                        verdicts=verdicts(fast(T1), e2e(T1)))
        self.world(rec, prs=[spr(377, draft=True)])
        self.pr_body("pr-377")
        d = self.decide("work")   # our draft (the claim): the first publication readies it
        self.assertEqual((d["node"], d["accion"], d["edge"]),
                         ("publish", "run", "E28 gate-e2e→publish"))
        publish = workflow.load_graph(self.orch / "workflow.json")
        node = next(n for n in publish["nodos"] if n["id"] == "publish")
        self.assertEqual((node["si_falla"], node["reintentos_max"]), ("escalate", 0))
        # publish --first converged onto a ready PR whose body differs: exit 1, the runner
        # escalates at the first failure (si_falla escalate) and parks the item for a human
        self.edit("pr-377", next={"node": "publish", "edge": d["edge"], "run_visit": 7, "at": NOW_ISO},
                  parked={"reason": "escalated:publish", "node": "publish", "since": NOW_ISO,
                          "wake_on": "human", "task": "q-pr-377-publish-v6-n1", "detail": "body"},
                  last_error={"node": "publish", "code": 1, "at": NOW_ISO, "message": "body differs"})
        state.write("attempts", {"publish:pr-377": {"count": 1, "last_code": 1, "at": NOW_ISO,
                                                   "visit": 7, "retry_after": iso(NOW + 240)}})
        self.put_snapshot(prs=[spr(377, draft=False)], fetched="2026-12-01T18:59:00Z")
        self.mark("adopt", "triage")
        for later in (NOW, NOW + 600, NOW + 7200):
            d = self.decide("work", now=later)
            self.assertIsNone(d["node"], d["why"])
            self.assertTrue([w for w in self.skipped(d, "pr-377") if w.startswith("parked:")])
        # after a resume the PR is published (ready): the edges route to publish-update, never
        # to a second publish --first
        self.edit("pr-377", parked=None)
        state.write("attempts", {})
        d = self.decide("work")
        self.assertEqual((d["node"], d["edge"]), ("publish-update", "E27 gate-e2e→publish-update"))

    def test_a_round_never_takes_the_new_issue_lane(self):  # M-3
        rnd = {**a_round(2, from_head=H0, from_fork=H0,
                         outcomes={"cr-340-1": {"outcome": "fixed", "note": "", "by": "agent"}}),
               "fix_head": H1}
        rec = pr_record(node="gate-e2e", visit=9, head=H1, tree=T1, fork_head=H0, fork_expect=H0,
                        published={"sha": H0, "tree": T0, "at": LONG_AGO, "pr": 340,
                                   "mode": "update"},
                        round=rnd, results={"fix": outcome(7)}, fix_in_worktree=True,
                        verdicts=verdicts(fast(T1), e2e(T1)))
        self.world(rec, tasks=[task("cr-340-1", status="taken", taken_by="pr-340")])
        self.pr_body("pr-340")
        self.assertEqual(self.decide("work")["edge"], "E27 gate-e2e→publish-update")
        self.put_snapshot(prs=[])   # one snapshot misses the open PR
        self.assertEqual(self.decide("work")["edge"], "E1 *→close")
        self.edit("pr-340", gone={"checked_at": iso(NOW - 1), "state": "open", "merged": False,
                                  "merged_at": None, "closed_at": None})   # close.py refuted it
        for lane in LANES:
            d = self.decide(lane)
            self.assertNotIn(d["node"], ("publish", "implement"), d["why"])
        self.put_snapshot(prs=[spr(340, H0, draft=True)])   # even a draft: never publish --first
        self.mark("adopt", "triage")
        for lane in LANES:
            self.assertNotEqual(self.decide(lane)["node"], "publish")
        graph = workflow.load_graph(self.orch / "workflow.json")
        for e in graph["aristas"]:
            if e["id"] in ("E11", "E20c", "E24", "E25c", "E28", "E36"):
                self.assertIn("round_open", e.get("si_no") or [], e["id"])

    def test_a_merged_pr_closes_even_a_parked_item(self):  # E1
        rec = pr_record(node="waiting", parked={"reason": "humano", "node": None, "since": SINCE,
                                                "wake_on": "human", "task": None, "detail": "x"})
        self.world(rec)
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340") if w.startswith("parked: humano")])
        self.world(rec, prs=[])   # merged: it left the open list in a newer snapshot
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("close", "run", "E1 *→close"))


# =========================================================================== subjects

class Subjects(Engine):

    def verdicts_of_others(self):
        a = pr_record(340, node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H0,
                      round=a_round(), verdicts=verdicts(fast(T1), e2e(T0)))   # e2e of another tree
        b = pr_record(341, node="gate-e2e", visit=6, head=H2, tree=T2, fork_head=H0,
                      round=a_round(tasks=("cr-341-1",)),
                      verdicts=verdicts(fast(T3, sha=H3), e2e(T2, sha=H2)))   # fast of another tree
        return a, b

    def test_one_subject_and_one_sha_for_every_precondition(self):  # F18 [R]
        a, _ = self.verdicts_of_others()
        c = pr_record(356, node="gate-e2e", visit=6, head=H3, tree=T3, fork_head=H0,
                      round=a_round(tasks=("cr-356-1",)),
                      verdicts=verdicts(fast(T3, sha=H3), e2e(T3, sha=H3)))
        self.world(a, c)
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, "pr-340") if "no edge holds" in w])
        self.assertEqual((d["node"], d["subject"], d["sha"], d["tree"]),
                         ("publish-update", "pr-356", H3, T3))
        self.assertEqual(d["args"][d["args"].index("--gated-sha") + 1], H3)
        self.assertTrue(d["trace"])
        self.assertEqual({t["subject"] for t in d["trace"]} - {None}, {"pr-356"})

    def test_publish_is_never_decided_from_verdicts_of_different_trees_or_items(self):  # F18 [R]
        self.world(*self.verdicts_of_others())
        for lane in LANES:
            d = self.decide(lane)
            self.assertNotIn(d["node"], ("publish", "publish-update"), d["why"])
        self.assertIs(self.value("e2e_green", "pr-340"), False)
        self.assertIs(self.value("fast_green", "pr-341"), False)


# =========================================================================== signals

class Signals(Engine):

    def test_item_gone_needs_a_snapshot_newer_than_the_item(self):  # F19
        rec = pr_record(pr_known_since=FETCHED)
        self.world(rec, prs=[])
        self.assertIs(self.value("item_gone", "pr-340"), False)   # the item is as new as the read
        self.put_snapshot(prs=[], fetched="2026-12-01T18:56:00Z")
        self.assertIs(self.value("item_gone", "pr-340"), True)
        self.edit("pr-340", gone={"checked_at": "2026-12-01T18:57:00Z", "state": "open",
                                  "merged": False, "merged_at": None, "closed_at": None})
        self.assertIs(self.value("item_gone", "pr-340"), False)   # close saw it open after that
        (self.orch / "state" / "snapshot.json").unlink()
        self.assertIsNone(self.value("item_gone", "pr-340"))
        self.world(issue_record(380), issues=[])
        self.assertIs(self.value("item_gone", "issue-380"), True)
        rec = work.new_record("branch-x", created_by="migrate", now=KNOWN, branch="x")
        self.put(rec)
        self.assertIs(self.value("item_gone", "branch-x"), False)

    def test_a_publication_from_before_the_round_is_not_current(self):  # M-1
        self.set_policy(E2E_GATE="geometry-only")
        fixed = a_round(from_head=H0, from_fork=H0,
                        outcomes={"cr-340-1": {"outcome": "fixed", "note": "", "by": "agent"}})
        old = {"sha": H0, "tree": T0, "at": LONG_AGO, "pr": 340, "mode": "update"}
        rec = pr_record(node="gate", visit=6, head=H0, tree=T0, fork_head=H0, fork_expect=H0,
                        published=old, round={**fixed, "fix_head": H1}, fix_in_worktree=False,
                        results={"fix": outcome(4, head=H1, tree=T1)},
                        verdicts=verdicts(fast(T0, files=("docs/x.md",), sha=H0)))
        self.world(rec, tasks=[task("cr-340-1", status="taken", taken_by="pr-340")])
        self.assertIs(self.value("published_current", "pr-340"), False)
        d = self.decide("work")   # the tree went back to the published one: the fix is gone, so
        self.assertIsNone(d["node"], d["why"])   # publish-update never converges on it (option B)
        self.assertTrue([w for w in self.skipped(d, "pr-340", "publish-update")
                         if w.startswith("precondition fix_in_worktree=False")], d["skipped"])
        self.edit("pr-340", published={**old, "at": NOW_ISO},   # published in this round
                  fix_in_worktree=True)
        self.assertIs(self.value("published_current", "pr-340"), True)
        self.assertEqual(self.decide("work")["accion"], "advance")
        self.edit("pr-340", published=old, round={**fixed, "closed_at": SINCE})   # no round open
        self.assertIs(self.value("published_current", "pr-340"), True)
        # the M-1 residue (rules.published_for_round): made in the round, of its starting tree
        self.edit("pr-340", published={**old, "at": NOW_ISO},
                  round={**fixed, "from_tree": T0, "fix_head": H1})
        view = self.view()
        value, why = workflow.evaluate(view, "published_current", "pr-340")
        self.assertIs(value, False)
        self.assertIn("the round's starting tree", why)
        self.assertNotIn("before round", why)

    def test_a_record_in_the_snapshots_own_second_is_newer(self):  # QA-I-81
        # one tie rule for both signals: a record made at or after the snapshot's fetched_at is
        # newer than it (one-second resolution: the read may have started before the write)
        created = {"sha": H0, "tree": T0, "at": FETCHED, "pr": 400, "mode": "create"}
        self.world(issue_record(node="waiting", pr=400, pr_known_since=FETCHED,
                                published=created), prs=[])
        self.assertIs(self.value("item_gone", "issue-380"), False)
        self.assertIs(self.value("pr_published", "issue-380"), True)
        before = "2026-12-01T18:54:59Z"   # one second older than the snapshot: its word holds
        self.edit("issue-380", pr_known_since=before, published={**created, "at": before})
        self.assertIs(self.value("item_gone", "issue-380"), True)
        self.assertIs(self.value("pr_published", "issue-380"), False)

    def test_pr_open_trusts_a_close_check_newer_than_the_snapshot(self):  # M-3, m-5
        self.world(pr_record(), prs=[])
        self.assertIs(self.value("pr_open", "pr-340"), False)
        gone = {"checked_at": iso(NOW - 1), "state": "open", "merged": False, "merged_at": None,
                "closed_at": None}
        self.edit("pr-340", gone=gone)
        self.assertIs(self.value("pr_open", "pr-340"), True)
        self.assertIsNone(self.value("pr_published", "pr-340"))   # draft or not: the snapshot's
        self.edit("pr-340", gone={**gone, "checked_at": "2026-12-01T18:00:00Z"})   # older
        self.assertIs(self.value("pr_open", "pr-340"), False)
        snap = state.read("snapshot")
        for broken in ({"340": {}}, None):   # a snapshot whose prs is not a list is unknown
            snap["prs"] = broken
            state.write("snapshot", snap)
            self.assertIsNone(self.value("pr_open", "pr-340"))
            self.assertIsNone(self.value("item_gone", "pr-340"))
            self.assertNotEqual(self.decide("work")["node"], "close")
        self.world(issue_record(380))
        snap = state.read("snapshot")
        snap["issues"] = {"380": {}}
        state.write("snapshot", snap)
        self.assertIsNone(self.value("item_gone", "issue-380"))

    def test_worktree_present_needs_on_branch(self):  # M11
        self.world(pr_record())
        self.assertIs(self.value("worktree_present", "pr-340"), True)
        self.edit("pr-340", on_branch=False)   # an agent's checkout -b
        self.assertIs(self.value("worktree_present", "pr-340"), False)
        self.edit("pr-340", on_branch=None)
        self.assertIsNone(self.value("worktree_present", "pr-340"))
        self.edit("pr-340", on_branch=True, head=None)
        self.assertIs(self.value("worktree_present", "pr-340"), False)
        self.edit("pr-340", head=H0, worktree=None)
        self.assertIs(self.value("worktree_present", "pr-340"), False)

    def test_an_evaluator_that_raises_is_unknown_never_false(self):  # §5.2
        self.world(pr_record())

        def boom(*args):
            raise KeyError("no such field")
        with mock.patch.dict(workflow.EVALUATORS, {"tree_clean": boom}):
            value, detail = workflow.evaluate(self.view(), "tree_clean", "pr-340")
        self.assertIsNone(value)
        self.assertIn("KeyError", detail)

    def test_kleene_three_valued_logic(self):  # §5.2
        self.assertIs(workflow.and3(True, None), None)
        self.assertIs(workflow.and3(False, None), False)
        self.assertIs(workflow.and3(), True)
        self.assertIs(workflow.or3(True, None), True)
        self.assertIs(workflow.or3(False, None), None)
        self.assertIs(workflow.not3(None), None)
        self.assertIs(workflow.not3(False), True)

    def test_every_signal_evaluates_without_raising(self):
        bare = work.new_record("pr-1", created_by="adopt", now=KNOWN, pr=1)
        rich = self.at_gate_green(published={"sha": H1, "tree": T1, "at": SINCE, "pr": 340,
                                             "mode": "update"})
        self.world(rich)
        self.put(bare)
        view = self.view()
        for key in ("pr-1", "pr-340"):
            for signal in workflow.EVALUATORS:
                value, detail = workflow.evaluate(view, signal, key)
                self.assertIn(value, (True, False, None))
                self.assertNotIn("Error", detail, f"{signal}({key}): {detail}")
        self.assertEqual(workflow.evaluate(view, "no_such_signal")[0], None)


# =========================================================================== preconditions

class Preconditions(Engine):

    def test_publish_update_waits_while_fork_expect_is_unknown(self):  # B3
        rec = pr_record(node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H0, fork_expect=None,
                        verdicts=verdicts(fast(T1), e2e(T1)))
        self.world(rec)
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "publish-update")
                         if w.startswith("precondition fork_expect_known=False")])
        self.edit("pr-340", node_since=LONG_AGO)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("publish-update", "escalate"))
        self.assertIn("fork_expect_known", d["why"])
        self.edit("pr-340", node_since=SINCE, fork_expect=H0)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("publish-update", "run"))
        self.assertEqual(d["args"][-2:], ["--expect-remote", H0])

    def test_publish_first_waits_while_fork_expect_is_unknown_after_an_implement(self):  # PG-1
        rec = issue_record(node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H1,
                           fork_expect=None, results={"implement": outcome(2, kind="manual")},
                           verdicts=verdicts(fast(T1), e2e(T1)))
        self.world(rec)
        self.pr_body("issue-380")
        d = self.decide("work")   # E28 chose publish; it is not decided without a fork head to vouch for
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "issue-380", "publish")
                         if w.startswith("precondition fork_expect_known=False")], d["skipped"])
        self.edit("issue-380", node_since=LONG_AGO)   # and it does not wait in silence (B7)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d.get("stall")), ("publish", "escalate", True))
        self.edit("issue-380", node_since=SINCE, fork_expect=H1)   # the runner vouched for the push
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]),
                         ("publish", "run", "E28 gate-e2e→publish"))
        self.assertEqual(d["args"][-2:], ["--expect-remote", H1])   # always passed

    def test_a_moved_fork_stops_rebase_and_take_and_escalates(self):  # C-1
        x = "e" * 40   # someone else's push onto our PR branch
        rec = pr_record(node="waiting", visit=1, head=H0, tree=T0, fork_head=x, fork_expect=H0,
                        published={"sha": H0, "tree": T0, "at": SINCE, "pr": 340, "mode": "update"})
        self.world(rec, prs=[spr(340, x, mergeable=False)], tasks=[task("cr-340-1")])
        self.assertIs(self.value("fork_unmoved", "pr-340"), False)
        self.assertIs(self.value("pr_conflicts", "pr-340"), True)
        d = self.decide("work")   # E6 holds, and the rebase is not decided: nobody vouched for x
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "rebase")
                         if w.startswith("precondition fork_unmoved=False")], d["skipped"])
        self.edit("pr-340", node_since=LONG_AGO)
        d = self.decide("work")   # it escalates instead
        self.assertEqual((d["node"], d["accion"], d.get("stall")), ("rebase", "escalate", True))
        self.assertIn("fork_unmoved is False", d["why"])
        # take: the worktree pulled x (so the head is in sync), but the loop never vouched for it
        self.world(pr_record(341, head=x, fork_head=x, fork_expect=H0), prs=[spr(341, x)],
                   tasks=[task("cr-341-1", pr=341)])
        d = workflow.decide_for(self.view(), "work", "pr-341")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-341", "take")
                         if w.startswith("precondition fork_unmoved=False")], d["skipped"])
        self.edit("pr-341", fork_expect=x)   # work.py vouch: the head equals the fork head
        self.assertEqual(workflow.decide_for(self.view(), "work", "pr-341")["node"], "take")

    def test_a_fork_nobody_vouched_for_asks_once_for_work_py_vouch(self):  # QA-I-06, B7
        """adopt left fork_expect null: someone else's push X is on the fork and the worktree
        lacks it. A rebase (or a take) is due at waiting: after STALL_AFTER_S exactly one
        question names `work.py vouch <key>`; once the human synced the worktree and vouched,
        the item proceeds. Before, fork_unmoved was None there and nothing ever asked."""
        import runner   # its real escalation: the question task, the park, stall_visit
        x = "e" * 40
        for due, prs, tasks, node in (("rebase", [spr(340, x, mergeable=False)], (), "rebase"),
                                      ("take", [spr(340, x)], (task("cr-340-1"),), "take")):
            with self.subTest(due):
                self.world(pr_record(node="waiting", visit=1, head=H0, tree=T0, fork_head=x,
                                     fork_expect=None, node_since=SINCE), prs=prs, tasks=tasks)
                state.write("queue", list(tasks))
                self.assertIs(self.value("fork_expect_known", "pr-340"), False)
                d = self.decide("work")   # a fresh wait is a wait
                self.assertIsNone(d["node"], d["why"])
                self.assertTrue([w for w in self.skipped(d, "pr-340", node)
                                 if w.startswith("precondition fork_expect_known=False")],
                                d["skipped"])
                self.edit("pr-340", node_since=LONG_AGO)
                d = self.decide("work")
                self.assertEqual((d["node"], d["accion"], d.get("stall")),
                                 (node, "escalate", True), d["why"])
                self.assertIn("python3 bin/work.py vouch pr-340", d["why"])
                dlock = runner.DecisionLock()
                self.assertTrue(dlock.acquire(5))
                runner.act_escalate(runner.Ctx("work", clock=lambda: NOW), d, dlock)
                for later in (NOW, NOW + 3600):   # parked for a human: no second question
                    self.assertIsNone(self.decide("work", now=later)["node"])
                questions = [q for q in state.read("queue") if q.get("kind") == "question"]
                self.assertEqual(len(questions), 1, questions)
                self.assertIn("python3 bin/work.py vouch pr-340", questions[0]["reason"])
                # the human pulls X into the worktree (the runner measures it), vouches, resumes
                self.edit("pr-340", head=x, head_tree=T1)
                rec = self.get("pr-340")
                with mock.patch.object(work, "git_measure", return_value={
                        "head": x, "head_tree": T1, "dirty": False, "on_branch": True}), \
                        mock.patch.object(work, "fork_measure", return_value=(x, True)), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(work.cmd_vouch(mock.Mock(key="pr-340")), 0)
                    self.assertEqual(work.cmd_resume(mock.Mock(key="pr-340", node=None)), 0)
                self.assertEqual(self.get("pr-340")["fork_expect"], x)
                self.assertEqual(rec["worktree"], self.get("pr-340")["worktree"])
                d = self.decide("work")
                self.assertEqual((d["node"], d["accion"]),
                                 (node, "manual" if node == "rebase" else "run"), d["why"])

    def test_publish_update_needs_the_accepted_fix_in_the_worktree(self):  # M-1, NR-4, I8
        """QA's reset scenario (option B): P was published before the round, the round opened
        from P, the fix S (H1, tree T1) was accepted - then a human reset the worktree, to the
        round's starting tree or to any other one. gate re-gates the tree green, but
        publish-update is never decided (it would converge without progress, I8, and reply
        would cite a sha without the fix): it waits, then asks once, naming S."""
        self.set_policy(E2E_GATE="geometry-only")
        x, tx = "e" * 40, "f" * 40
        fixed = {**a_round(from_head=H0, from_fork=H0,
                           outcomes={"cr-340-1": {"outcome": "fixed", "note": "", "by": "agent"}}),
                 "from_tree": T0, "fix_head": H1, "fix_tree": T1}
        old = {"sha": H0, "tree": T0, "at": LONG_AGO, "pr": 340, "mode": "update"}
        for case, head, tree in (("reset to the round's starting tree", H0, T0),
                                 ("reset to another tree", x, tx)):
            with self.subTest(case):
                self.world(pr_record(node="gate", visit=6, head=head, tree=tree, fork_head=H0,
                                     fork_expect=H0, published=old, round=fixed,
                                     results={"fix": outcome(4, head=H1, tree=T1)},
                                     fix_in_worktree=False, node_since=SINCE,
                                     verdicts=verdicts(fast(tree, files=("docs/x.md",),
                                                            sha=head))),
                           tasks=[task("cr-340-1", status="taken", taken_by="pr-340")])
                self.assertIs(self.value("fix_in_worktree", "pr-340"), False)
                d = self.decide("work")
                self.assertIsNone(d["node"], d["why"])
                self.assertTrue([w for w in self.skipped(d, "pr-340", "publish-update")
                                 if w.startswith("precondition fix_in_worktree=False")],
                                d["skipped"])
                self.edit("pr-340", node_since=LONG_AGO)
                d = self.decide("work")
                self.assertEqual((d["node"], d["accion"], d.get("stall")),
                                 ("publish-update", "escalate", True), d["why"])
                self.assertIn("the accepted fix d1d1d1d is no longer in the worktree", d["why"])
                self.assertIn("python3 bin/work.py move pr-340 --node waiting --why", d["why"])
        # the next measure has not run yet: it waits (no question at once)
        self.edit("pr-340", fix_in_worktree=None, node_since=SINCE, stall_visit=None)
        self.assertIsNone(self.value("fix_in_worktree", "pr-340"))
        d = self.decide("work")
        self.assertIsNone(d["node"], d["why"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "publish-update")
                         if w.startswith("precondition fix_in_worktree=None")], d["skipped"])
        # the fix restored (cherry-picked onto the worktree, measured in it): it publishes
        self.edit("pr-340", head=H2, head_tree=T2, fix_in_worktree=True,
                  verdicts=verdicts(fast(T2, files=("docs/x.md",), sha=H2)))
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("publish-update", "run"), d["why"])
        # an accepted rebase inside the round moves both: fix_head is no ancestor of the rebased
        # head, but its tree is round.fix_tree, so observers measure true - and it publishes
        r = "ab" * 20
        self.edit("pr-340", head=r, head_tree=T1, fix_in_worktree=True,
                  verdicts=verdicts(fast(T1, files=("docs/x.md",), sha=r)))
        self.assertIs(self.value("fix_in_worktree", "pr-340"), True)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("publish-update", "run"), d["why"])
        # with no fixed task the rule does not apply: a rebase-only update, all dismissed
        dismissed = {**fixed, "outcomes": {"cr-340-1": {"outcome": "dismissed", "note": "n/a"}}}
        self.edit("pr-340", round=dismissed, fix_in_worktree=False)
        self.assertIs(self.value("fix_in_worktree", "pr-340"), True)
        self.edit("pr-340", round=None, fix_in_worktree=None)
        self.assertIs(self.value("fix_in_worktree", "pr-340"), True)
        # a fix accepted before round.fix_head was recorded (a round in flight at the upgrade):
        # nothing to measure, so the round is not wedged by it - but a worktree back at the
        # round's starting tree visibly lost the fix
        legacy = {k: v for k, v in fixed.items() if k != "fix_head"}
        self.edit("pr-340", round=legacy, fix_in_worktree=None)
        self.assertIs(self.value("fix_in_worktree", "pr-340"), True)
        self.edit("pr-340", head=H0, head_tree=T0)
        self.assertIs(self.value("fix_in_worktree", "pr-340"), False)

    def test_a_rebase_never_launders_a_dropped_fix(self):  # driver seed 20, M-1
        """The fix S (H1, tree T1) is accepted; a human resets the worktree to P (H0, the round's
        starting tree T0); a rebase would be due (behind the base, and GitHub cannot merge). A
        recorded rebase would move round.fix_head onto a head without the fix, and reply would
        post "Fixed in" it: so rebase needs the fix in the worktree too. It escalates once,
        naming S, and is never decided."""
        fixed = {**a_round(from_head=H0, from_fork=H0,
                           outcomes={"cr-340-1": {"outcome": "fixed", "note": "", "by": "agent"}}),
                 "from_tree": T0, "fix_head": H1, "fix_tree": T1}
        self.world(pr_record(node="gate", visit=6, head=H0, tree=T0, fork_head=H0,
                             fork_expect=H0, round=fixed, fix_in_worktree=False,
                             published={"sha": H0, "tree": T0, "at": LONG_AGO, "pr": 340,
                                        "mode": "update"},
                             results={"fix": outcome(4, head=H1, tree=T1)}, node_since=SINCE,
                             verdicts=verdicts(fast(T0, behind=3, sha=H0))),
                   prs=[spr(340, H0, mergeable=False)],
                   tasks=[task("cr-340-1", status="taken", taken_by="pr-340")])
        self.assertIs(self.value("rebase_required", "pr-340"), True)   # E21 holds
        d = self.decide("work")
        self.assertIsNone(d["node"], d["why"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "rebase")
                         if w.startswith("precondition fix_in_worktree=False")], d["skipped"])
        self.edit("pr-340", node_since=LONG_AGO)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d.get("stall")), ("rebase", "escalate", True),
                         d["why"])
        self.assertIn("the accepted fix d1d1d1d is no longer in the worktree", d["why"])
        # the runner's escalation (stall_visit, a human park): no second question, no rebase
        self.edit("pr-340", stall_visit=6, parked={
            "reason": "escalated:rebase", "node": "rebase", "since": NOW_ISO, "wake_on": "human",
            "task": "q-pr-340-rebase-v6-n1", "detail": d["why"]})
        for later in (NOW, NOW + 86400):
            d = self.decide("work", now=later)
            self.assertIsNone(d["node"], d["why"])
        # resumed with the fix still gone: it waits again, never a rebase
        self.edit("pr-340", parked=None, stall_visit=None, stall_from=NOW_ISO)
        d = self.decide("work", now=NOW + 60)
        self.assertIsNone(d["node"], d["why"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "rebase")
                         if w.startswith("precondition fix_in_worktree=False")], d["skipped"])
        self.edit("pr-340", fix_in_worktree=None)   # not measured yet: it waits
        self.assertIsNone(self.decide("work", now=NOW + 60)["node"])
        # the fix restored on the worktree (measured in it): the rebase goes ahead
        self.edit("pr-340", head=H2, head_tree=T2, fix_in_worktree=True,
                  verdicts=verdicts(fast(T2, behind=3, sha=H2)))
        self.assertEqual(self.decide("work", now=NOW + 60)["node"], "rebase")

    def test_a_failed_fork_read_waits_for_the_next_one(self):  # NR-20
        """fork_expect null and fork_head null (adopt's fork read failed): unknown, not False -
        at waiting it waits for the next read, and that read lets take go."""
        self.world(pr_record(node="waiting", visit=1, fork_head=None, fork_expect=None,
                             node_since=LONG_AGO), prs=[spr(340)], tasks=[task("cr-340-1")])
        self.assertIsNone(self.value("fork_expect_known", "pr-340"))
        for later in (NOW, NOW + 86400):
            d = self.decide("work", now=later)
            self.assertIsNone(d["node"], d["why"])
            self.assertTrue([w for w in self.skipped(d, "pr-340", "take")
                             if w.startswith("precondition fork_expect_known=None")],
                            d["skipped"])
        self.edit("pr-340", fork_head=H0, fork_expect=H0)   # the next read, vouchable
        self.assertEqual(self.decide("work")["node"], "take")

    def test_take_waits_for_head_in_sync_and_escalates(self):  # M-6
        x = "99" * 20   # the fork holds a commit the worktree lacks (and the loop vouched for it)
        self.world(pr_record(head=H0, fork_head=x, fork_expect=x), prs=[spr(340, x)],
                   tasks=[task("cr-340-1")])
        self.assertIs(self.value("fork_unmoved", "pr-340"), True)   # only head_in_sync stops it
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "take")
                         if w.startswith("precondition head_in_sync=False")], d["skipped"])
        self.edit("pr-340", node_since=LONG_AGO)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d.get("stall")), ("take", "escalate", True))
        self.assertIn("head_in_sync is False", d["why"])
        self.edit("pr-340", fork_head=None)   # unknown at a rest node: it waits, it never escalates
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "take")
                         if w.startswith("precondition head_in_sync=None")], d["skipped"])
        self.edit("pr-340", fork_head=H0, fork_expect=H0)
        self.assertEqual(self.decide("work")["node"], "take")

    def test_take_waits_for_triage_current(self):  # B6
        self.world(pr_record(), tasks=[task("cr-340-1")])
        self.put_snapshot(prs=[spr(340)], fetched="2026-12-01T18:56:00Z")
        self.mark("adopt")   # adopt saw the new snapshot; triage did not yet
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "take")
                         if w.startswith("precondition triage_current=False")])
        self.mark("triage")
        self.assertEqual(self.decide("work")["node"], "take")
        self.put_queue(task("cr-340-1", legacy=True, stale=True))   # B6: legacy never starts one
        self.assertIsNone(self.decide("work")["node"])


# =========================================================================== rendering

class Render(Engine):

    def test_fork_expect_is_always_w_fork_expect(self):  # B3, M-2
        rec = pr_record(node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H3, fork_expect=H2,
                        round=a_round(from_fork=H0), verdicts=verdicts(fast(T1), e2e(T1)))
        self.world(rec)
        args = workflow.render_args(self.view(), "publish-update", "pr-340", "work")
        self.assertEqual(args[args.index("--expect-remote") + 1], H2)
        self.assertNotIn(H0, args)   # never round.from_fork
        self.assertNotIn(H3, args)   # never the last observation
        self.edit("pr-340", fork_expect=None)   # a round's from_fork vouches for nothing
        self.assertIs(self.value("fork_expect_known", "pr-340"), False)
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "publish-update")
                         if w.startswith("precondition fork_expect_known=False")], d["skipped"])
        # a second publication inside one round names the round's first push (S14 recorded it)
        p1 = "aa" * 20
        self.set_policy(E2E_GATE="geometry-only")
        rec = pr_record(341, node="gate", visit=9, head=H2, tree=T2, fork_head=p1, fork_expect=p1,
                        round=a_round(tasks=("cr-341-1",), from_head=H0, from_fork=H0),
                        published={"sha": p1, "tree": T1, "at": SINCE, "pr": 341, "mode": "update"},
                        results={"fix": outcome(8, head=H2, tree=T2)},
                        verdicts=verdicts(fast(T2, files=("docs/x.md",), sha=H2)))
        self.world(rec, prs=[spr(341, p1)])
        d = workflow.decide_for(self.view(), "work", "pr-341")
        self.assertEqual((d["node"], d["accion"]), ("publish-update", "run"), d["why"])
        self.assertEqual(d["args"][d["args"].index("--expect-remote") + 1], p1)

    def test_a_null_placeholder_drops_its_flag(self):  # §5.5
        rec = issue_record(node="gate-e2e", visit=6, head=H1, tree=T1, title=None,
                           verdicts=verdicts(fast(T1), e2e(T1)))
        self.world(rec)
        self.pr_body("issue-380")
        args = workflow.render_args(self.view(), "publish", "issue-380", "work")
        self.assertNotIn("--expect-remote", args)   # --first takes the S10 rule without it
        self.assertNotIn("--title", args)
        self.assertEqual(args[:2], ["--first", "--worktree"])
        self.assertEqual(args[args.index("--body-file") + 1],
                         str(self.orch / "reports" / "work" / "issue-380" / "pr-body.md"))
        self.edit("issue-380", fork_expect=H0, title="Cut list")
        args = workflow.render_args(self.view(), "publish", "issue-380", "work")
        self.assertEqual(args[-2:], ["--expect-remote", H0])
        self.assertEqual(args[args.index("--title") + 1], "Cut list")


class Args(Engine):

    def test_target_dir_per_lane_and_per_slot(self):  # F39
        tasks = [task("cr-341-1", pr=341, status="taken", taken_by="pr-341")]
        self.world(self.at_fix_done(340), self.at_gate_green(356),
                   self.briefed(pr_record(341, node="brief", visit=3,
                                          round=a_round(tasks=("cr-341-1",))), tasks),
                   tasks=tasks)
        view = self.view()
        args = workflow.render_args(view, "gate", "pr-340", "work")
        self.assertEqual(args[args.index("--target-dir") + 1], str(self.orch / "targets" / "lane-work"))
        args = workflow.render_args(view, "gate-e2e", "pr-356", "heavy")
        self.assertEqual(args[args.index("--target-dir") + 1], str(self.orch / "targets" / "lane-heavy"))
        args = workflow.render_args(view, "fix", "pr-341", "work")
        self.assertEqual(args[args.index("--target-dir") + 1], "{target_dir}")   # after acquire
        self.assertEqual(args[args.index("--lease") + 1], "{lease}")
        args = workflow.render_args(view, "fix", "pr-341", "work", slot=2, lease="L1")
        self.assertEqual(args[args.index("--target-dir") + 1], str(self.orch / "targets" / "slot-2"))
        self.assertEqual(args[args.index("--lease") + 1], "L1")
        args = workflow.render_args(view, "fix", "pr-341", "work", lease="L1",
                                    target_dir="/elsewhere/slot-9")   # the §6.6 call
        self.assertEqual(args[args.index("--target-dir") + 1], "/elsewhere/slot-9")

    def test_the_decision_carries_absolute_paths_and_the_agent_argv(self):  # §5.5, §5.7, C5
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        self.set_policy(MODEL_FIX="prov/model")
        rec = self.briefed(pr_record(node="brief", visit=3, round=a_round()), tasks)
        self.world(rec, tasks=tasks)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["kind"], d["efecto"]),
                         ("fix", "spawn", "agent", "agente"))
        self.assertEqual(d["script"], str(self.orch / "bin" / "agent_run.py"))
        self.assertEqual(d["prompt"], str(self.orch / "prompts" / "fix.md"))
        a = d["args"]
        self.assertEqual(a[a.index("--visit") + 1], "4")
        self.assertEqual(a[a.index("--model") + 1], "prov/model")
        self.assertEqual(a[a.index("--prompt") + 1], d["prompt"])
        self.assertEqual(a[a.index("--brief") + 1], str(self.orch / rec["brief"]["path"]))
        self.assertEqual(a[a.index("--worktree") + 1], "/wt/fix-340")
        self.assertEqual(a[a.index("--timeout") + 1], "3600")
        self.assertEqual(a[a.index("--nudges") + 1], "2")
        self.assertEqual(d["timeout_s"], 12600)
        for key in ("schema", "lane", "at", "node", "accion", "subject", "sha", "tree", "visit",
                    "run_visit", "kind", "script", "prompt", "args", "timeout_s", "efecto", "edge",
                    "why", "manual", "skipped", "trace"):
            self.assertIn(key, d)


# =========================================================================== gates

class Backoff(Engine):

    def test_github_nodes_wait_local_nodes_go_on(self):  # F40
        state.write("backoff", {"github": {"failures": 3, "until": iso(NOW + 600), "delay_s": 211,
                                           "since": SINCE, "last_code": 6, "last_error": "502",
                                           "escalated": False}})
        self.world(self.at_fix_done(340), pr_record(341), tasks=[task("cr-341-1", pr=341)],
                   fetched="2026-12-01T18:30:00Z", mark=False)
        d = self.decide("observe")   # snapshot and adopt need GitHub; triage does not
        self.assertEqual(d["node"], "triage")
        self.assertTrue([w for w in self.skipped(d, node="snapshot") if w.startswith("github backoff")])
        self.assertTrue([w for w in self.skipped(d, node="adopt") if w.startswith("github backoff")])
        self.mark("triage")
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"]), ("take", "pr-341"))
        self.assertTrue([w for w in self.skipped(d, "pr-340", "gate") if w.startswith("github backoff")])
        state.write("backoff", {"github": {"failures": 3, "until": iso(NOW - 1), "escalated": False}})
        self.assertEqual(self.decide("observe")["node"], "snapshot")
        state.write("backoff", {"github": {"failures": 12, "until": None, "escalated": True}})
        self.assertNotEqual(self.decide("observe")["node"], "snapshot")   # until a human resumes

    def test_a_node_backoff_and_a_retry_delay_hold_one_node_of_one_item(self):  # §4.2 gates
        self.world(self.at_fix_done(340), self.at_fix_done(341))
        state.write("backoff", {"node:gate:pr-340": {"failures": 2, "until": iso(NOW + 120),
                                                     "escalated": False}})
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"]), ("gate", "pr-341"))
        self.assertTrue([w for w in self.skipped(d, "pr-340") if w.startswith("backoff")])
        state.write("backoff", {})
        state.write("attempts", {"gate:pr-340": {"count": 1, "last_code": 1, "at": SINCE,
                                                 "visit": 5, "retry_after": iso(NOW + 100)}})
        d = self.decide("work")
        self.assertEqual(d["subject"], "pr-341")
        state.write("attempts", {"gate:pr-340": {"count": 1, "retry_after": iso(NOW - 100)}})
        self.assertEqual(self.decide("work")["subject"], "pr-340")
        # a global node's escalation keeps it running at the cap, never parked (Minor 25)
        state.write("backoff", {"node:snapshot:-": {"failures": 13, "until": iso(NOW - 5),
                                                    "escalated": True}})
        self.put_snapshot(fetched="2026-12-01T18:30:00Z", prs=[spr(340), spr(341)])
        self.assertEqual(self.decide("observe")["node"], "snapshot")


class Resources(Engine):

    def test_a_script_node_needs_no_slot(self):  # F48
        state.write("slots/1", leased(1, "pr-999"))
        self.world(self.at_fix_done())
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("gate", "run"))

    def brief_ready(self, n: int = 340) -> tuple[dict, list]:
        tasks = [task(f"cr-{n}-1", pr=n, status="taken", taken_by=f"pr-{n}")]
        return self.briefed(pr_record(n, node="brief", visit=3,
                                      round=a_round(tasks=(f"cr-{n}-1",))), tasks), tasks

    def test_an_agent_node_needs_a_free_slot(self):  # F57
        self.set_policy(MODEL_FIX="prov/model")
        rec, tasks = self.brief_ready()
        self.world(rec, tasks=tasks)
        state.write("slots/1", leased(1, "pr-999"))
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "fix") if w.startswith("no free slot")])
        state.write("slots/1", {"schema": 2, "n": 1, "state": "free", "last": None})
        self.assertEqual(self.decide("work")["accion"], "spawn")
        state.write("slots/1", {"n": 1, "branch": "fix/1-x", "state": "idle"})   # a v1 file
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, "pr-340", "fix") if "v1 slot" in w])

    def test_a_v1_legacy_lease_counts_as_a_leased_slot(self):  # v2.2, round-2 note 6
        self.set_policy(MODEL_FIX="prov/model")
        rec, tasks = self.brief_ready()
        self.world(rec, pr_record(341), tasks=tasks + [task("cr-341-1", pr=341)])
        legacy = {**leased(1, "issue-259", "v1-legacy"), "deadline": None, "result": None,
                  "holder": {"subject": "issue-259", "node": "v1-legacy", "visit": None,
                             "lane": "work", "kind": "v1-legacy"}}
        state.write("slots/1", legacy)
        self.assertIs(self.value("legacy_slots"), False)   # a v2 lease, not a v1 file
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, "pr-340", "fix") if w.startswith("no free slot")])
        self.assertIs(self.value("round_capacity"), False)   # the round's fix could not run
        self.assertTrue([w for w in self.skipped(d, "pr-341", "take")
                         if w.startswith("precondition round_capacity=False")])

    def test_a_manual_task_left_at_an_old_visit_does_not_hold_the_manual_slot(self):  # RN-3
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340"),
                 task("cr-341-1", pr=341, status="taken", taken_by="pr-341")]
        stale = rules.manual_task_id("fix", "pr-340", H0, 3)
        # pr-340 waited on its manual fix of visit 3; a human's work.py move took it to brief,
        # visit 3
        rec340 = self.briefed(pr_record(node="brief", visit=3, round=a_round(),
                                        manual={"fix": {"task": stale, "sha": H0, "visit": 3,
                                                        "at": SINCE}}), tasks)
        rec341 = self.briefed(pr_record(341, node="brief", visit=3,
                                        round=a_round(tasks=("cr-341-1",))), tasks)
        self.world(rec340, rec341, tasks=tasks + [manual_task(stale, "fix", "pr-340", 3)])
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"], d["accion"], d["run_visit"]),
                         ("fix", "pr-340", "manual", 4), d["why"])
        # the runner supersedes the stale task (§6.9 step 3); the new one holds the slot
        new = rules.manual_task_id("fix", "pr-340", H0, 4)
        self.put_queue(*tasks, manual_task(stale, "fix", "pr-340", 3, status="dismissed"),
                       manual_task(new, "fix", "pr-340", 4))
        self.edit("pr-340", next={"node": "fix", "edge": "E10 brief→fix", "run_visit": 4,
                                  "at": NOW_ISO},
                  parked={"reason": "manual:fix", "node": "fix", "since": NOW_ISO,
                          "wake_on": "result", "task": new},
                  manual={"fix": {"task": new, "sha": H0, "visit": 4, "at": NOW_ISO}})
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-341", "fix")
                         if w.startswith("no manual slot") and new in w], d["skipped"])
        # a step tried and refuted at the same visit (a close that found the PR open) rewrites
        # W:next: the task is still the item's next step, and it still holds the slot
        self.edit("pr-340", next={"node": "close", "edge": "E1 *→close", "run_visit": 4,
                                  "at": NOW_ISO})
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, "pr-341", "fix")
                         if w.startswith("no manual slot") and new in w], d["skipped"])

    def test_a_manual_implement_task_does_not_block_an_automatic_fix(self):  # M3
        self.set_policy(MODEL_FIX="prov/model")
        rec, tasks = self.brief_ready()
        held = rules.manual_task_id("implement", "issue-380", H0, 2)
        implement = manual_task(held, "implement", "issue-380", 2)
        waits = issue_record(380, node="brief", visit=1,   # issue-380 waits on it (RN-3)
                             next={"node": "implement", "edge": "E11 brief→implement",
                                   "run_visit": 2, "at": SINCE},
                             parked={"reason": "manual:implement", "node": "implement",
                                     "since": SINCE, "wake_on": "result", "task": held})
        self.world(rec, waits, issue_record(381, node="brief", visit=1),
                   tasks=tasks + [implement])
        self.edit("issue-381", brief=self.briefed(self.get("issue-381"))["brief"])
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"], d["accion"]), ("fix", "pr-340", "spawn"))
        self.assertIs(self.value("round_capacity"), True)
        # the manual slot is the human's: another manual agent task waits for it
        d = workflow.decide_for(self.view(), "work", "issue-381")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "issue-381", "implement")
                         if w.startswith("no manual slot")], d["skipped"])


class Rounds(Engine):

    def test_max_rondas_escalates(self):  # F53
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        rec = self.briefed(pr_record(node="brief", visit=9, round=a_round(),
                                     rondas={"take": 1, "brief": 3, "fix": 3, "gate": 2}), tasks)
        self.world(rec, tasks=tasks)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("fix", "escalate"))
        self.assertIn("rondas[fix] = 3 >= max_rondas 3", d["why"])
        self.edit("pr-340", rondas={"take": 1, "brief": 2, "fix": 2})
        self.assertEqual(self.decide("work")["accion"], "manual")

    def test_resume_grants_rounds_max_more_rounds(self):  # M4
        rec = pr_record(round=a_round(n=6, closed_at=SINCE), rounds_base=0)
        self.world(rec, tasks=[task("cr-340-7")])
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("take", "escalate"))
        self.assertIn("ROUNDS_MAX", d["why"])
        self.edit("pr-340", rounds_base=6)   # work.py resume
        self.assertEqual(self.decide("work")["accion"], "run")


class Ask(Engine):

    def test_an_unrelated_answer_does_not_answer_this_question(self):  # M5
        rec = pr_record(node="fix", visit=4, round=a_round(),
                        results={"fix": outcome(4, "NEEDS_CONTEXT", head=H0)})
        self.world(rec)

        def answers(**ids):
            state.write("answers", {qid: {"id": qid, "subject": qid.split("-v")[0][4:],
                                          "answer": text, "visit": int(qid.rsplit("v", 1)[1])}
                                    for qid, text in ids.items()})
        answers(**{"ask-pr-340-v3": "an old answer", "ask-pr-341-v5": "another item's"})
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["run_visit"]), ("ask", "manual", 5))
        self.assertIs(self.value("ask_result", "pr-340"), False)
        answers(**{"ask-pr-340-v5": "yes, go on"})
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("ask", "advance"))
        self.edit("pr-340", node="ask", visit=5)
        d = self.decide("work")
        self.assertEqual((d["node"], d["edge"]), ("brief", "E35 ask→brief"))


# =========================================================================== B1, B5, B7

class Advance(Engine):

    def test_a_lost_advance_after_take_is_recovered(self):  # B1
        rec = pr_record(node="waiting", visit=1, round=a_round(),
                        next={"node": "take", "edge": "E7 waiting→take", "run_visit": 2,
                              "at": SINCE})
        self.world(rec, tasks=[task("cr-340-1", status="taken", taken_by="pr-340")])
        self.assertIs(self.value("tasks_ready", "pr-340"), False)   # take falsified its own edge
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["subject"], d["run_visit"], d["edge"]),
                         ("take", "advance", "pr-340", 2, "E7 waiting→take"))

    def test_an_answer_that_falsifies_its_edge_still_visits_ask(self):  # B1
        idle = iso(NOW - 15 * 86400)
        rec = pr_record(377, node="waiting", visit=1,
                        next={"node": "ask", "edge": "E2 *→ask", "run_visit": 2, "at": SINCE},
                        parked={"reason": "manual:ask", "node": "ask", "since": SINCE,
                                "wake_on": "answer", "task": "man-ask-pr-377-c0c0c0c-v2"})
        self.world(rec, prs=[spr(377, draft=True, updated_at=idle)])
        state.write("answers", {"ask-pr-377-v2": {"id": "ask-pr-377-v2", "subject": "pr-377",
                                                  "source": "draft-idle", "about": idle,
                                                  "answer": "keep the draft", "visit": 2}})
        self.assertIs(self.value("draft_idle", "pr-377"), False)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["run_visit"]), ("ask", "advance", 2))

    def test_a_next_whose_outcome_is_not_recorded_is_ignored(self):  # B1
        rec = self.at_fix_done(next={"node": "gate", "edge": "E14 fix→gate", "run_visit": 5,
                                     "at": SINCE})
        self.world(rec)
        self.assertEqual(self.decide("work")["accion"], "run")
        self.edit("pr-340", verdicts=verdicts(fast(T1)), visit=7,
                  next={"node": "gate", "edge": "E14", "run_visit": 5, "at": SINCE})
        d = self.decide("work")   # a next of another visit is stale: the edges decide
        self.assertNotEqual(d["accion"], "advance")

    def test_a_human_park_waits_even_with_a_recorded_outcome(self):  # M6
        rec = self.at_fix_done(verdicts=verdicts(fast(T1)),
                               next={"node": "gate", "edge": "E14", "run_visit": 5, "at": SINCE},
                               parked={"reason": "humano", "node": None, "since": SINCE,
                                       "wake_on": "human", "task": None, "detail": "hands off"})
        self.world(rec)
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340") if w.startswith("parked: humano")])
        self.edit("pr-340", parked=None)   # work.py resume: then W:next advances it
        self.assertEqual(self.decide("work")["accion"], "advance")


class Lanes(Engine):

    def test_an_answered_ask_is_never_stepped_over_by_the_heavy_lane(self):  # NR-5
        """QA's FW-10: W:next is a manual ask (work lane) whose answer is in; the heavy lane
        must not run gate-e2e at that visit - the answer goes to the brief first."""
        self.set_policy(E2E_GATE="before-publish", MODEL_FIX="prov/model")
        tid = rules.manual_task_id("ask", "pr-340", H1, 7)
        qid = rules.ask_id("pr-340", 7)
        rec = pr_record(node="gate", visit=6, head=H1, tree=T1, fork_head=H0, fork_expect=H0,
                        published={"sha": H0, "tree": T0, "at": LONG_AGO, "pr": 340,
                                   "mode": "update"},
                        round=a_round(), results={"fix": outcome(4)}, verdicts=verdicts(fast(T1)),
                        next={"node": "ask", "edge": "E4", "run_visit": 7, "at": SINCE},
                        parked={"reason": "manual:ask", "node": "ask", "since": SINCE,
                                "wake_on": "answer", "task": tid},
                        manual={"ask": {"task": tid, "sha": H1, "visit": 7, "at": SINCE}})
        self.world(rec, tasks=[task("cr-340-1", status="taken", taken_by="pr-340"),
                               manual_task(tid, "ask", "pr-340", 7)])
        state.write("answers", {qid: {"id": qid, "subject": "pr-340", "node": "ask", "visit": 7,
                                      "source": "issue-body", "about": {}, "question": "q",
                                      "answer": "keep going", "answer_at": SINCE}})
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["run_visit"]), ("ask", "advance", 7))
        d = self.decide("heavy")
        self.assertIsNone(d["node"], d["why"])
        self.assertTrue([w for w in self.skipped(d, "pr-340")
                         if "W:next ask" in w and "lane work" in w], d["skipped"])


class Busy(Engine):

    def test_an_unconsumed_result_makes_the_item_busy(self):  # B5
        self.world(self.at_fix_done())
        rid = "L20261201T185900-pr-340-gate-ab12"
        state.write(f"results/{rid}", {"schema": 1, "lease": rid, "kind": "agent",
                                       "subject": "pr-340", "node": "fix", "visit": 4,
                                       "status": "DONE", "consumed_at": None, "refused": None})
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertIn(f"busy: result {rid} not consumed", self.skipped(d, "pr-340"))
        state.write(f"results/{rid}", {"schema": 1, "lease": rid, "kind": "agent",
                                       "subject": "pr-340", "node": "fix", "visit": 4,
                                       "status": "DONE", "consumed_at": NOW_ISO, "refused": None})
        self.assertEqual(self.decide("work")["node"], "gate")

    def test_an_unreadable_slot_makes_every_item_busy_unknown(self):  # M-10
        self.set_policy(MODEL_FIX="prov/model", SLOTS=2)
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        self.world(self.briefed(pr_record(node="brief", visit=3, round=a_round()), tasks),
                   self.at_fix_done(341), tasks=tasks)
        state.write("slots/1", leased(1, "pr-340"))
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"]), ("gate", "pr-341"))   # pr-340 holds a lease
        (self.orch / "state" / "slots" / "1.json").write_text('{"schema": 2, "n": 1, "state": "lea',
                                                               encoding="utf-8")
        for lane in ("work", "heavy"):   # its holder is unknown: no step starts for anyone
            d = self.decide(lane)
            self.assertIsNone(d["node"], d["why"])
            for key in ("pr-340", "pr-341"):
                self.assertTrue([w for w in self.skipped(d, key)
                                 if w.startswith("busy unknown") and "slots/1" in w], d["skipped"])
        self.assertIsNone(self.value("legacy_slots"))   # a torn v2 lease is no v1 file to migrate
        self.assertIsNone(self.value("round_capacity"))
        # nor is it adopt's to migrate: adopt is not due for it (or it would run every observe
        # tick, and triage and select behind it never would)
        self.assertIs(self.value("adopt_current"), True)
        self.assertNotEqual(self.decide("observe")["node"], "adopt")

    def test_a_lease_or_a_live_running_marker_makes_it_busy_a_dead_one_does_not(self):  # B5
        self.world(self.at_fix_done())
        state.write("slots/1", leased(1, "pr-340", "fix"))
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, "pr-340") if w.startswith("busy: lease")])
        state.write("slots/1", {"schema": 2, "n": 1, "state": "free", "last": None})
        me = lease.identity()
        self.edit("pr-340", running={"node": "gate", "lane": "work", "since": SINCE, **me})
        d = self.decide("work")
        self.assertTrue([w for w in self.skipped(d, "pr-340") if w.startswith("busy: gate running")])
        self.edit("pr-340", running={"node": "gate", "lane": "work", "since": SINCE,
                                     **me, "pid_start": (me["pid_start"] or 0) + 1})
        self.assertEqual(self.decide("work")["node"], "gate")   # a reused pid is not ours


class Stall(Engine):

    def test_a_human_only_precondition_escalates_once(self):  # B7
        self.set_policy(E2E_GATE="geometry-only")
        rec = self.at_gate_green(files=("docs/x.md",), dirty=True)
        self.world(rec)
        d = self.decide("work")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-340", "publish-update")
                         if w.startswith("precondition tree_clean=False")])
        self.edit("pr-340", node_since=LONG_AGO)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["subject"], d.get("stall")),
                         ("publish-update", "escalate", "pr-340", True))
        self.assertIn("stalled: tree_clean is False", d["why"])
        self.edit("pr-340", stall_visit=5)   # the runner recorded it: once per visit
        self.assertIsNone(self.decide("work")["node"])
        self.edit("pr-340", stall_visit=None, dirty=None, node_since=SINCE)   # unknown, not stalled
        self.assertIsNone(self.decide("work")["node"])

    def test_a_stall_that_survives_a_resume_escalates_again(self):  # note 5, v2.2 stall_from
        self.set_policy(E2E_GATE="geometry-only")
        self.world(self.at_gate_green(files=("docs/x.md",), dirty=True, node_since=LONG_AGO))
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"]), ("publish-update", "escalate"))
        escalated = {"reason": "escalated:publish-update", "node": "publish-update",
                     "since": NOW_ISO, "wake_on": "human", "task": "q-pr-340-publish-update-v5-n1",
                     "detail": d["why"]}
        self.edit("pr-340", stall_visit=5, parked=escalated)   # the runner's escalation (§6.10)
        self.assertIsNone(self.decide("work")["node"])
        # work.py resume at the same visit: parked and stall_visit cleared, stall_from = now
        self.edit("pr-340", parked=None, stall_visit=None, rondas={}, stall_from=NOW_ISO)
        limit = rules.policy_from_env({})["STALL_AFTER_S"]
        for later in (NOW, NOW + limit - 1):   # not at once: the stall clock restarts at the resume
            d = self.decide("work", now=later)
            self.assertIsNone(d["node"], d["why"])
            self.assertTrue([w for w in self.skipped(d, "pr-340", "publish-update")
                             if w.startswith("precondition tree_clean=False")])
        d = self.decide("work", now=NOW + limit)   # and not never: the cause survived the resume
        self.assertEqual((d["node"], d["accion"], d.get("stall")), ("publish-update", "escalate", True))
        self.assertIn(f"since {NOW_ISO}", d["why"])
        self.edit("pr-340", stall_visit=5)   # escalated again: once per visit
        self.assertIsNone(self.decide("work", now=NOW + limit)["node"])
        # a resume at an earlier visit does not hold the clock back: node_since is later
        self.edit("pr-340", stall_visit=None, stall_from=LONG_AGO, node_since=NOW_ISO)
        self.assertIsNone(self.decide("work", now=NOW + 60)["node"])
        self.assertEqual(self.decide("work", now=NOW + limit)["accion"], "escalate")

    def test_a_capacity_wait_escalates_naming_the_holder(self):  # M-4
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340"),
                 task("cr-341-1", pr=341, status="taken", taken_by="pr-341")]
        hold = rules.manual_task_id("fix", "pr-341", H0, 4)
        rec340 = self.briefed(pr_record(node="brief", visit=3, round=a_round(),
                                        node_since=LONG_AGO), tasks)
        rec341 = pr_record(341, node="brief", visit=3, round=a_round(tasks=("cr-341-1",)),
                           next={"node": "fix", "edge": "E10 brief→fix", "run_visit": 4,
                                 "at": SINCE},
                           parked={"reason": "manual:fix", "node": "fix", "since": SINCE,
                                   "wake_on": "result", "task": hold},
                           manual={"fix": {"task": hold, "sha": H0, "visit": 4, "at": SINCE}})
        self.world(rec340, rec341, tasks=tasks + [manual_task(hold, "fix", "pr-341", 4)])
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"], d["accion"], d.get("stall")),
                         ("fix", "pr-340", "escalate", True), d["why"])
        self.assertIn(hold, d["why"])
        self.edit("pr-340", stall_visit=3)   # once per visit
        self.assertIsNone(self.decide("work")["node"])
        # an agent lease holds the only slot: the same, naming the lease
        self.set_policy(MODEL_FIX="prov/model")
        self.put_queue(*tasks)
        self.edit("pr-341", parked=None, manual={}, next=None)
        state.write("slots/1", leased(1, "pr-341", "fix"))
        self.edit("pr-340", stall_visit=None)
        d = self.decide("work")
        self.assertEqual((d["node"], d["subject"], d["accion"]), ("fix", "pr-340", "escalate"))
        self.assertIn(leased(1, "pr-341")["lease"], d["why"])
        self.edit("pr-340", node_since=SINCE)   # a fresh wait is a wait
        self.assertIsNone(self.decide("work")["node"])
        self.edit("pr-340", node_since=LONG_AGO)
        self.pause()   # and never while paused
        self.assertIsNone(self.decide("work")["node"])

    def holding_the_manual_slot(self, *waiting: int):
        """pr-340 holds the one manual slot (its fix task, visit 4); each waiting PR is at brief,
        its round briefed, waiting for a manual fix (MODEL_FIX unset, MANUAL_SLOTS=1)."""
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")] + [
            task(f"cr-{n}-1", pr=n, status="taken", taken_by=f"pr-{n}") for n in waiting]
        hold = rules.manual_task_id("fix", "pr-340", H0, 4)
        rec340 = self.briefed(pr_record(node="brief", visit=3, round=a_round(),
                                        next={"node": "fix", "edge": "E10 brief→fix",
                                              "run_visit": 4, "at": SINCE},
                                        parked={"reason": "manual:fix", "node": "fix",
                                                "since": SINCE, "wake_on": "result",
                                                "task": hold},
                                        manual={"fix": {"task": hold, "sha": H0, "visit": 4,
                                                        "at": SINCE}}), tasks)
        recs = [self.briefed(pr_record(n, node="brief", visit=3,
                                       round=a_round(tasks=(f"cr-{n}-1",))), tasks)
                for n in waiting]
        self.world(rec340, *recs, tasks=tasks + [manual_task(hold, "fix", "pr-340", 4)])
        return tasks, hold

    def park_on_capacity(self, key: str, d: dict, at: float) -> dict:
        """The runner's escalation of a capacity wait (§6.10, REG-3 ruling): one question, the
        item parked wake_on capacity - no human park - and stall_visit."""
        q = {"id": rules.question_id(key, "fix", 3, 1), "kind": "question", "node": "fix",
             "subject": key, "visit": 3, "n": 1, "status": "new", "reason": d["why"],
             "created_at": iso(at), "resume": f"python3 bin/work.py resume {key}"}
        state.update("queue", lambda queue: queue + [q], "test:escalate", [])
        self.edit(key, stall_visit=3, parked={"reason": "escalated:fix", "node": "fix",
                                              "since": iso(at), "wake_on": "capacity",
                                              "task": q["id"], "detail": d["why"]})
        return q

    def test_a_capacity_wait_wakes_by_itself_when_the_slot_frees(self):  # REG-3
        """Two items need the one manual slot: the second waits, escalates once, is parked
        wake_on capacity, and proceeds by itself - same visit, no work.py resume - when the
        first one's task closes. The runner records the wake (it unparks the item, closes the
        question, restarts the stall clock): a new wait can escalate again later, once."""
        tasks, hold = self.holding_the_manual_slot(341)
        limit = rules.policy_from_env({})["STALL_AFTER_S"]
        d = self.decide("work")
        self.assertIsNone(d["node"], d["why"])   # a fresh wait is a wait
        self.assertTrue([w for w in self.skipped(d, "pr-341", "fix")
                         if w.startswith("no manual slot") and hold in w], d["skipped"])
        t1 = NOW + limit
        d = self.decide("work", now=t1)
        self.assertEqual((d["node"], d["subject"], d["accion"], d.get("stall"), d.get("capacity")),
                         ("fix", "pr-341", "escalate", True, True), d["why"])
        self.assertIn(hold, d["why"])
        q = self.park_on_capacity("pr-341", d, t1)
        self.assertFalse(workflow._human_parked(self.get("pr-341")))   # capacity: no human park
        for later in (t1, t1 + 3600):   # escalated once: parked while the slot is held
            d = self.decide("work", now=later)
            self.assertIsNone(d["node"], d["why"])
            self.assertTrue([w for w in self.skipped(d, "pr-341")
                             if w.startswith("parked: escalated:fix") and "capacity" in w],
                            d["skipped"])
            self.assertEqual(d["woken"], [])
        # pr-340's fix is recorded and consumed: its task closes, it advances into fix
        self.put_queue(*tasks, manual_task(hold, "fix", "pr-340", 4, status="done"),
                       {**q, "status": "new"})
        self.edit("pr-340", node="fix", visit=4, next=None, parked=None, manual={},
                  results={"fix": outcome(4, kind="manual")})
        t2 = t1 + 3700
        d = workflow.decide_for(self.view(t2), "work", "pr-341")
        self.assertEqual((d["node"], d["accion"], d["subject"], d["visit"], d["run_visit"]),
                         ("fix", "manual", "pr-341", 3, 4), d["why"])
        self.assertEqual([(x["subject"], x["task"]) for x in d["woken"]], [("pr-341", q["id"])])
        self.assertEqual(self.get("pr-341")["parked"]["wake_on"], "capacity")   # nobody resumed
        # the runner records the wake; a new wait (here a dirty tree) escalates again, later, once
        self.edit("pr-341", parked=None, stall_visit=None, stall_from=iso(t2), dirty=True)
        d = workflow.decide_for(self.view(t2 + 60), "work", "pr-341")
        self.assertIsNone(d["node"], d["why"])
        d = workflow.decide_for(self.view(t2 + limit), "work", "pr-341")
        self.assertEqual((d["node"], d["accion"], d.get("stall"), d.get("capacity")),
                         ("fix", "escalate", True, None), d["why"])
        self.assertIn("tree_clean is False", d["why"])

    def test_one_free_manual_slot_wakes_one_capacity_wait(self):  # REG-3: no churn
        tasks, hold = self.holding_the_manual_slot(341, 342)
        t1 = NOW + rules.policy_from_env({})["STALL_AFTER_S"]
        for key in ("pr-341", "pr-342"):
            d = workflow.decide_for(self.view(t1), "work", key)
            self.assertEqual((d["accion"], d.get("capacity")), ("escalate", True), d["why"])
            self.park_on_capacity(key, d, t1)
        self.put_queue(*tasks, manual_task(hold, "fix", "pr-340", 4, status="done"),
                       *[q for q in state.read("queue") if q.get("kind") == "question"])
        self.edit("pr-340", node="fix", visit=4, next=None, parked=None, manual={},
                  results={"fix": outcome(4, kind="manual")})
        d = workflow.decide_for(self.view(t1 + 600), "work", "pr-341")
        self.assertEqual((d["node"], d["subject"], d["accion"]), ("fix", "pr-341", "manual"))
        self.assertEqual([x["subject"] for x in d["woken"]], ["pr-341"])   # one slot, one wake
        d = workflow.decide_for(self.view(t1 + 600), "work", "pr-342")
        self.assertIsNone(d["node"], d["why"])
        self.assertTrue(d["skipped"][0]["why"].startswith("parked: escalated:fix"), d["skipped"])
        self.assertIn("wakes an item ahead of it first", d["skipped"][0]["why"])

    def test_a_none_human_only_precondition_escalates_once(self):  # m-1
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        rec = self.briefed(pr_record(node="brief", visit=3, node_since=LONG_AGO, dirty=None,
                                     round=a_round()), tasks)
        self.world(rec, tasks=tasks)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d.get("stall")), ("fix", "escalate", True))
        self.assertIn("could not measure tree_clean", d["why"])
        self.edit("pr-340", stall_visit=3)
        self.assertIsNone(self.decide("work")["node"])   # once per visit
        # at a rest node an unknown waits: an item resting at waiting is not stuck (the loop
        # vouched for H0 earlier; this time the fork could not be read)
        self.world(pr_record(341, node_since=LONG_AGO, fork_head=None, fork_expect=H0),
                   prs=[spr(341)], tasks=[task("cr-341-1", pr=341)])
        d = workflow.decide_for(self.view(), "work", "pr-341")
        self.assertIsNone(d["node"])
        self.assertTrue([w for w in self.skipped(d, "pr-341", "take")
                         if w.startswith("precondition head_in_sync=None")], d["skipped"])

    def test_no_edge_holding_escalates_once_and_a_rest_node_never_does(self):  # B7, Minor 19
        rec = pr_record(node="gate", visit=5, head=H1, tree=T1, verdicts=verdicts(fast(T1, "red")),
                        node_since=LONG_AGO)   # red, published, no round: no edge (E20c)
        self.world(rec)
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d.get("stall")), ("gate", "escalate", True))
        self.assertIn("no edge out of gate", d["why"])
        self.assertIsNone(self.decide("heavy")["node"])   # once, in the lane of its node
        self.world(pr_record(341, node="waiting", node_since="2026-11-20T00:00:00Z"))
        d = workflow.decide_for(self.view(), "work", "pr-341")
        self.assertIsNone(d["node"])   # at rest for days is no stall


class Log(Engine):

    def test_a_decide_line_per_logged_decision(self):  # F74
        recs = [pr_record(400 + i, node_since=SINCE) for i in range(14)]
        self.world(self.at_fix_done(), *recs)
        before = len(self.history())
        d = workflow.decide(self.view(), "work", log=True)
        lines = self.history()
        self.assertEqual(len(lines), before + 1)
        line = lines[-1]
        self.assertEqual((line["lane"], line["node"], line["subject"], line["sha"], line["accion"],
                          line["edge"]), ("work", "gate", "pr-340", H1[:7], "run", "E14"))
        self.assertLessEqual(len(line["why"]), 200)
        self.assertEqual(line["why"], d["why"][:200])
        workflow.decide(self.view(), "work")   # not logged
        self.assertEqual(len(self.history()), before + 1)
        self.edit("pr-340", verdicts=verdicts(fast(T1)), node="gate", visit=5)
        self.set_policy(E2E_GATE="never")
        d = workflow.decide(self.view(), "work", log=True)
        line = self.history()[-1]
        self.assertEqual((line["node"], line["accion"], line["why"]), (None, None, "nothing eligible"))
        self.assertEqual(line["skipped_n"], len(d["skipped"]))
        self.assertEqual(line["skipped_n"], 16)   # claim, 15 items
        self.assertEqual(len(line["skipped"]), 12)
        for node, subject, why in line["skipped"]:
            self.assertLessEqual(len(why), 80)
        n = len(self.history())
        self.assertEqual(self.run_cli("--next", "--lane", "work", "--now", NOW_ISO).returncode, 0)
        self.assertEqual(len(self.history()), n)
        self.assertEqual(self.run_cli("--next", "--lane", "work", "--log", "--now", NOW_ISO)
                         .returncode, 0)
        self.assertEqual(len(self.history()), n + 1)
        self.assertEqual(self.history()[-1]["at"], NOW_ISO)   # m-11: never looks real


# =========================================================================== I8: progress

class Progress(Engine):
    """I8 (§5.6): for every node of the real catalog, a world where it is decided, the fields its
    successful run writes (only those: the table of §5.6), and the proof that the same (node,
    subject, sha, run_visit) is never decided again - the item advances instead."""

    def test_every_node_of_the_real_catalog_has_a_progress_test(self):
        tested = {name[len("test_progress_"):].replace("_", "-") for name in dir(self)
                  if name.startswith("test_progress_")}
        self.assertEqual(tested, {n["id"] for n in self.raw["nodos"]})

    def check(self, lane: str, node: str, subject, succeed):
        d = self.decide(lane)
        self.assertEqual((d["node"], d["subject"]), (node, subject), d["why"])
        self.assertIn(d["accion"], RUNS, d["why"])
        step = (d["node"], d["subject"], d["sha"], d["run_visit"])
        item = subject in self.view().work
        if item:   # the runner's bookkeeping before it acts (B1)
            self.edit(subject, next={"node": d["node"], "edge": d["edge"],
                                     "run_visit": d["run_visit"], "at": NOW_ISO})
        succeed(d)
        for again_lane in LANES:
            again = self.decide(again_lane)
            self.assertFalse(again["accion"] in RUNS and (again["node"], again["subject"],
                                                          again["sha"], again["run_visit"]) == step,
                             f"{node} decided again in {again_lane}: {again['why']}")
        view = self.view()
        self.assertIs(workflow.hecho(view, node, subject), True)
        if item and not (view.work[subject] or {}).get("closed"):
            after = workflow.decide_for(view, lane, subject)
            self.assertEqual((after["accion"], after["node"], after["run_visit"]),
                             ("advance", node, d["run_visit"]), after["why"])
        elif not item:
            self.assertFalse(workflow.consider(view, node).ok)

    def test_progress_snapshot(self):
        self.put_snapshot(fetched="2026-12-01T18:30:00Z")
        self.check("observe", "snapshot", None, lambda d: self.put_snapshot(fetched=NOW_ISO))

    def test_progress_adopt(self):
        self.put_snapshot()
        self.check("observe", "adopt", None, lambda d: self.mark("adopt"))

    def test_progress_triage(self):
        self.put_snapshot()
        self.mark("adopt")
        self.check("observe", "triage", None, lambda d: self.mark("triage"))

    def test_progress_select(self):
        self.put_snapshot()
        self.mark("adopt", "triage")
        self.check("observe", "select", None, lambda d: self.write_selection())

    def test_progress_claim(self):
        self.put_snapshot()
        self.mark("adopt", "triage")
        self.write_selection({"kind": "issue", "issue": 380, "cost": 0, "reason": "t"})
        self.check("work", "claim", "issue-380", lambda d: state.update(
            "selection", lambda s: {**s, "consumed_at": NOW_ISO, "consumed_by": "humano"}, "t"))

    def test_progress_claimed(self):
        # an entry node: items are created there (work.py claim, adopt), never decided into it
        self.assertFalse([e for e in self.raw["aristas"] if e["a"] == "claimed"])
        self.world(issue_record(380, node="claimed", visit=0))
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]), ("brief", "run", "E5 claimed→brief"))

    def test_progress_waiting(self):
        # a rest node: the decision is the advance itself; once applied it is not decided again
        self.world(pr_record(node="done", visit=8, round=a_round(closed_at=SINCE)))
        d = self.decide("work")
        self.assertEqual((d["node"], d["accion"], d["edge"]),
                         ("waiting", "advance", "E34 done→waiting"))
        self.edit("pr-340", node="waiting", visit=9, node_since=NOW_ISO, rondas={}, next=None)
        again = self.decide("work")
        self.assertFalse(again["node"] == "waiting" and again["run_visit"] == d["run_visit"])

    def test_progress_take(self):
        self.world(pr_record(node="waiting", visit=1), tasks=[task("cr-340-1")])

        def ok(d):
            self.put_queue(task("cr-340-1", status="taken", taken_by="pr-340"))
            self.edit("pr-340", round=a_round(n=1, from_head=H0, from_fork=H0))
        self.check("work", "take", "pr-340", ok)

    def test_progress_brief(self):
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        self.world(pr_record(node="take", visit=2, round=a_round()), tasks=tasks)

        def ok(d):
            rec = self.briefed(self.get("pr-340"), tasks)
            self.edit("pr-340", brief=rec["brief"])
        self.check("work", "brief", "pr-340", ok)

    def test_progress_fix(self):
        self.set_policy(MODEL_FIX="prov/model")
        tasks = [task("cr-340-1", status="taken", taken_by="pr-340")]
        self.world(self.briefed(pr_record(node="brief", visit=3, round=a_round()), tasks),
                   tasks=tasks)

        def ok(d):  # the runner consumed the result: W:results.fix and the round's outcomes
            rnd = self.get("pr-340")["round"]
            self.edit("pr-340", results={"fix": outcome(4)},
                      round={**rnd, "outcomes": {"cr-340-1": {"outcome": "fixed", "note": ""}}})
        self.check("work", "fix", "pr-340", ok)

    def test_progress_implement(self):
        self.put_snapshot(issues=[sissue(380)])
        self.world(self.briefed(issue_record(node="brief", visit=1)))
        self.check("work", "implement", "issue-380",
                   lambda d: self.edit("issue-380", results={"implement": outcome(2, kind="manual")}))

    def test_progress_review(self):
        self.world(issue_record(node="implement", visit=2, head=H1, tree=T1,
                                results={"implement": outcome(2)}))
        self.check("work", "review", "issue-380", lambda d: self.edit(
            "issue-380", verdicts=verdicts(review={"sha": H1, "tree": T1, "verdict": "green",
                                                   "at": NOW_ISO, "file": None, "by": "manual"})))

    def test_progress_gate(self):
        self.world(self.at_fix_done())
        self.check("work", "gate", "pr-340",
                   lambda d: self.edit("pr-340", verdicts=verdicts(fast(T1, sha=H1))))

    def test_progress_gate_e2e(self):
        self.world(self.at_gate_green())
        self.check("heavy", "gate-e2e", "pr-340",
                   lambda d: self.edit("pr-340", verdicts=verdicts(fast(T1), e2e(T1))))

    def test_progress_rebase(self):
        self.world(issue_record(node="gate", visit=5, head=H1, tree=T1, fork_head=H0,
                                fork_expect=H0, verdicts=verdicts(fast(T1, behind=3))))
        self.check("work", "rebase", "issue-380", lambda d: self.edit(
            "issue-380", results={"rebase": outcome(6, head=H2, kind="manual")}))

    def test_progress_publish(self):
        self.world(issue_record(node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H1,
                                fork_expect=H1, verdicts=verdicts(fast(T1), e2e(T1))))
        self.pr_body("issue-380")

        def ok(d):
            self.edit("issue-380", published={"sha": H1, "tree": T1, "at": NOW_ISO, "pr": 401,
                                              "mode": "create", "base_sha": "ba" * 20, "behind": 0,
                                              "resumed": None},
                      pr=401, pr_known_since=NOW_ISO, fork_head=H1, fork_head_at=NOW_ISO,
                      fork_expect=H1)
        self.check("work", "publish", "issue-380", ok)

    def test_progress_publish_update(self):
        self.world(pr_record(node="gate-e2e", visit=6, head=H1, tree=T1, fork_head=H0,
                             round=a_round(), verdicts=verdicts(fast(T1), e2e(T1))))

        def ok(d):  # the squash keeps the tree; the fork now holds the pushed commit
            self.edit("pr-340", published={"sha": H2, "tree": T1, "at": NOW_ISO, "pr": 340,
                                           "mode": "update", "base_sha": "ba" * 20, "behind": 0,
                                           "resumed": None},
                      fork_head=H2, fork_head_at=NOW_ISO, fork_expect=H2, head=H2, head_tree=T1)
        self.check("work", "publish-update", "pr-340", ok)

    def test_progress_reply(self):
        rnd = a_round(outcomes={"cr-340-1": {"outcome": "fixed", "note": ""}})
        self.world(pr_record(node="publish-update", visit=7, head=H2, tree=T1, round=rnd,
                             published={"sha": H2, "tree": T1, "at": SINCE, "pr": 340,
                                        "mode": "update"}))
        self.check("work", "reply", "pr-340", lambda d: self.edit(
            "pr-340", round={**rnd, "replies": {"cr-340-1": {"comment_id": 1, "url": "u",
                                                             "at": NOW_ISO}}}))

    def test_progress_done(self):
        rnd = a_round(outcomes={"cr-340-1": {"outcome": "fixed", "note": ""}},
                      replies={"cr-340-1": {"comment_id": 1, "url": "u", "at": SINCE}})
        self.world(pr_record(node="reply", visit=8, round=rnd),
                   tasks=[task("cr-340-1", status="taken", taken_by="pr-340")])

        def ok(d):
            self.put_queue({**task("cr-340-1", status="done"), "done_sha": H2})
            self.edit("pr-340", round={**rnd, "closed_at": NOW_ISO})
        self.check("work", "done", "pr-340", ok)

    def test_progress_ask(self):
        self.world(pr_record(node="fix", visit=4, round=a_round(),
                             results={"fix": outcome(4, "BLOCKED", head=H0)}))
        self.check("work", "ask", "pr-340", lambda d: state.write("answers", {
            "ask-pr-340-v5": {"id": "ask-pr-340-v5", "subject": "pr-340", "node": "fix",
                              "visit": 5, "source": "agent", "answer": "do X",
                              "answer_at": NOW_ISO}}))

    def test_progress_close(self):
        self.world(pr_record(node="waiting"), prs=[])
        self.check("work", "close", "pr-340", lambda d: self.edit(
            "pr-340", gone={"checked_at": NOW_ISO, "state": "closed", "merged": True,
                            "merged_at": NOW_ISO, "closed_at": NOW_ISO},
            closed={"at": NOW_ISO, "outcome": "merged", "by": "close", "note": ""}))


# =========================================================================== the CLI

class Cli(Engine):

    def test_help_usage_and_the_text_form(self):
        r = self.run_cli("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("--next", r.stdout)
        r = self.run_cli("--next", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        first = r.stdout.splitlines()[0].split("\t")
        self.assertEqual(first[:3], ["snapshot", "-", "run"])

    def test_signals_graph_node_explain_eval(self):
        r = self.run_cli("--signals", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(json.loads(r.stdout)), 54)
        r = self.run_cli("--graph")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("E20b", r.stdout)
        self.assertIn("fast_stale", r.stdout)
        r = self.run_cli("--node", "gate")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["si_falla_tras_reintentos"], "escalate")
        self.assertEqual(self.run_cli("--node", "nope").returncode, 1)
        self.world(self.at_fix_done())
        r = self.run_cli("--eval", "fix_done", "--subject", "pr-340", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("True\t"), r.stdout)
        self.assertEqual(self.run_cli("--eval", "no_such_signal").returncode, 1)
        self.assertEqual(self.run_cli("--eval", "fix_done", "--subject", "pr-999").returncode, 1)
        r = self.run_cli("--explain", "pr-340", "--now", NOW_ISO)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("E14", r.stdout)
        self.assertIn("stall clock", r.stdout)
        self.assertIn("gate", r.stdout)
        self.assertEqual(self.run_cli("--explain", "pr-999").returncode, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
