#!/usr/bin/env python3
"""work.py - one record per unit of work, and the human's pen for everything the loop waits on.

WHY: v1 kept one slot file per worktree (F47: twelve slot files with SLOTS=1, orphans never removed)
and a "live" slot state nobody checked (F21: a crashed agent held its slot forever). In v2 a unit of
work - an open pull request of ours, a claimed issue, an adopted branch - is ONE record,
state/work/<key>.json, that lives as long as the work; a slot is only an agent lease (bin/lease.py).
This module is the library that creates, finds, measures and closes those records (adopt, the runner
and close import it), the migration of the v1 slot files, and the command line a human uses when
the loop waits for one (docs/loop-v2.md §1.8): a manual result, an answer, a claim, a resume.

Rules this file keeps (docs/loop-v2.md §1.4, §1.7, §7.3):
  * every write goes through bin/state.py; a read-modify-write is one transaction (F34);
  * nothing here runs git, gh or a sleep while it holds the state lock (M15): measure() reads git
    with no lock and returns facts, apply_measure() writes them inside the caller's transaction;
  * a measurement replaces a recorded one only when it is newer, and only when a value changed;
    it includes `fix_in_worktree` - is the open round's accepted fix still in the worktree:
    `round.fix_head` an ancestor of HEAD, or HEAD's tree `round.fix_tree` (a squash, a crashed
    squash; M-1's residue) - applied only while the round still has the fix it was measured
    against; an accepted manual fix writes fix_head/fix_tree, an accepted rebase inside the
    round moves them only when the round's changes apply in reverse to the rebased head
    (QA-I-11, QA-I-12: fix_changes_in alone decides), and a round task a human gave up counts
    as decided (NR-9);
  * the migration deletes nothing: each v1 slot file is MOVED to state/archive/slots-v1/ and its
    content is also kept in the work record (`legacy_slot`); a v1 pid is never signalled, and a
    live one keeps its slot as a held `v1-legacy` lease, so it counts against SLOTS (I3); a slot
    file that does not parse is left where it is and reported, never rewritten as free (M-10);
  * `move` and `resume` dismiss the item's `new` manual tasks ("superseded: ...", RN-3) and leave
    a `taken` one open, named in their output (REG-4: a human is mid-work on it); `answer`
    closes the answered ask task (RN-6); `vouch` re-vouches for a fork moved outside the loop -
    a human's decision, only when the worktree is the fork head (M-2), never while a round is
    open (NR-4) nor for an item without a branch (NR-13); `move <key> --node waiting` abandons an
    open round (its tasks go back to the queue, W:round.abandoned);
  * `record` refuses a result for a step the loop is not waiting for (NR-12): W:next names that
    (node, visit), or the runner's manual task for it is open;
  * `record` checks on an unlocked view, measures git with no lock, then runs every check again
    inside its transaction - busy, a pending result, the facts it measured against,
    rules.result_refusal (OB-1); `claim --pr P` takes over the item adopt made for P (OB-3);
  * a key never changes, and an item is closed once (`closed` is write-once).

USAGE
  python3 bin/work.py list [--json] [--all]          # a capacity park reads "(automatic: ...)"
  python3 bin/work.py show <key> [--json]
  python3 bin/work.py record <key> <node> --status DONE|DONE_WITH_CONCERNS|BLOCKED|NEEDS_CONTEXT
                 [--verdict green|red] [--task <id>=fixed|dismissed:<reason>]... [--note T] [--sha S]
  python3 bin/work.py answer <key> --text T
  python3 bin/work.py ack-body <key>
  python3 bin/work.py claim --check --issue N [--pr P]          # before the draft PR is opened
  python3 bin/work.py claim --issue N --branch B --worktree W [--pr P] [--no-check]
  python3 bin/work.py vouch <key>                     # fork_expect := the fork head, when the
                                                      # worktree is that head (M-2), no round open
  python3 bin/work.py park <key> --reason T
  python3 bin/work.py resume <key> | --node <id>
  python3 bin/work.py move <key> --node <id> --why T [--visit V]   # waiting: abandons a round
  python3 bin/work.py close <key> --abandon --note T
  python3 bin/work.py migrate [--dry-run]

LIBRARY (docs/loop-v2.md §7.3)
  new_record, read_records, find, busy, measure, apply_measure, measure_all, measure_from_facts,
  open_fix, open_fix_head, fix_in_commit, fix_in_worktree, fix_changes_in, vouchable,
  park_label, auto_park, migrate_v1, close_item, DryTx

ENVIRONMENT
  ORCH_DIR; GH_BIN, UPSTREAM_REPO, FORK_REPO (claim); SLOTS (migrate), MAX_OPEN_PRS (claim): the
  environment wins, then state/policy.json, then the default of bin/rules.py

EXIT CODES
  0 done   1 refused (unknown item or node, a check failed, a refused result)   2 usage
  6 the state, git, the fork or GitHub could not be read (or written) - also a record refused as
    "fork not read" (M-2): record again once the fork can be read
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import lease  # noqa: E402  agent leases (slots/<n>)
import rules  # noqa: E402  keys, belongs, the shared rules
import state  # noqa: E402  the one writer of state/

SCHEMA = 1
ISO = "%Y-%m-%dT%H:%M:%SZ"
V1_LIVE = ("preparing", "working", "reviewing", "gating", "publishing", "closing")
LIVE = ("leased", "draining")
# The item nodes of workflow.json v2 (§4.3); `move` also accepts any node the graph file names.
ITEM_NODES = ("claimed", "waiting", "take", "brief", "fix", "implement", "review", "gate",
              "gate-e2e", "rebase", "publish", "publish-update", "reply", "done", "ask", "close")
RECORDABLE = ("fix", "implement", "review", "rebase")   # the nodes a human records (§1.8)
STATUSES = ("DONE", "DONE_WITH_CONCERNS", "BLOCKED", "NEEDS_CONTEXT")
CLOSE_OUTCOMES = ("merged", "abandoned", "issue-closed")
OPEN_TASK = ("new", "taken")
MEASURED = ("head", "head_tree", "dirty", "on_branch")  # written together, with measured_at
FIX_BRANCH = re.compile(r"^fix/(\d+)-")
# A v1 process cannot heartbeat: its held lease ends with the process (pid-gone, pid-reused) or
# the boot, never by silence or a deadline - which would make the reaper SIGTERM a pid §1.7 says
# is never proven ours.
V1_LEGACY_TTL_S = 10 * 365 * 86400
CLOSING = re.compile(r"(?i)\b(?:closes|fixes|part\s+of|refs)\s+#(\d+)")  # pr-checks' grammar


class Refused(Exception):
    """Exit 1: the request is understood and refused (unknown item, a check that failed)."""


class Usage(Exception):
    """Exit 2."""


class CouldNotCheck(Exception):
    """Exit 6: the state or GitHub could not be read - never a refusal, never a success."""


# --------------------------------------------------------------------------- small helpers

def iso(t: float | None = None) -> str:
    return time.strftime(ISO, time.gmtime(time.time() if t is None else t))


def _canonical(value) -> str:
    """docs/loop-v2.md §2 (4): the one serialisation, so equal values compare equal as bytes."""
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n"


def _natural(name: str) -> list:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name)]


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def kind_of(key: str) -> str:
    return "pr" if key.startswith("pr-") else "issue" if key.startswith("issue-") else "branch"


def is_open(rec) -> bool:
    return isinstance(rec, dict) and not rec.get("unreadable") and not rec.get("closed")


def policy_value(name: str):
    """The environment wins (the runner's children inherit it), then the recorded policy, then the
    default of bin/rules.py - the same order for every knob this file reads."""
    raw = os.environ.get(name)
    if raw is not None and raw.strip():
        return rules.policy_from_env({name: raw})[name]
    pol = state.read("policy", {})
    if isinstance(pol, dict) and pol.get(name) is not None:
        return pol[name]
    return rules.policy_from_env({})[name]


def new_record(key: str, *, created_by: str, now: str, pr=None, issue=None, issues=None,
               title=None, branch=None, worktree=None, node: str = "waiting", parked=None,
               closed=None) -> dict:
    """A work record with every field of §1.3 (absent fields of older records read as null)."""
    if not rules.valid_key(key):
        raise ValueError(f"{key!r} is not a work item key")
    held = sorted({int(n) for n in (issues or ([issue] if issue is not None else []))})
    return {"schema": SCHEMA, "key": key, "kind": kind_of(key), "pr": pr, "issue": issue,
            "issues": held, "title": title, "branch": branch, "worktree": worktree,
            "created_at": now, "created_by": created_by, "pr_known_since": None,
            "issue_bodies": {}, "fork_head": None, "fork_head_at": None, "fork_expect": None,
            "head": None, "head_tree": None, "dirty": None, "on_branch": None, "measured_at": None,
            "node": node, "visit": 0, "node_since": now, "rondas": {}, "rounds_base": 0,
            "next": None, "stall_visit": None, "stall_from": None, "round": None,
            "brief": None, "results": {}, "verdicts": {"fast": None, "e2e": None, "review": None},
            "published": None, "running": None, "parked": parked, "manual": {}, "gone": None,
            "closed": closed, "last_error": None, "legacy_slot": None}


# --------------------------------------------------------------------------- reading

class DryTx:
    """The transaction API over the files as they are: no lock, nothing applied, nothing created.

    Two uses: the read-only commands (a view needs no lock: every file is replaced atomically),
    and the dry runs, which call the same code as the real run and show what it would write."""

    def __init__(self):
        self._pending: dict[str, tuple[str, str | None]] = {}
        self.ops: list[tuple] = []

    @staticmethod
    def _path(name: str) -> Path:
        return state.root() / "state" / f"{name}.json"

    def read(self, name: str, default=None, *, raw: bool = False):
        if not state.valid_name(name):
            raise state.StateUsage(f"'{name}' is not a name state.py accepts")
        if name in self._pending:
            kind, text = self._pending[name]
            if kind == "gone":
                return None if raw else copy.deepcopy(default)
            return text if raw else json.loads(text)
        try:
            data = self._path(name).read_bytes()
        except FileNotFoundError:
            return None if raw else copy.deepcopy(default)
        except OSError as exc:
            raise state.StateError(f"cannot read {self._path(name)}: {exc}") from exc
        text = data.decode("utf-8", errors="surrogateescape")
        if raw:
            return text
        try:
            return json.loads(text)
        except ValueError as exc:
            raise state.StateError(f"cannot read {self._path(name)}: {exc}") from exc

    def write(self, name: str, value, action=None, *, quiet=False, **fields) -> None:
        self._pending[name] = ("text", _canonical(value))
        self.ops.append(("write", name))

    def update(self, name: str, fn, action=None, default=None, *, quiet=False, **fields):
        old = self.read(name, default)
        new = fn(copy.deepcopy(old))
        if new is state.UNCHANGED or _canonical(new) == _canonical(old):
            return old
        self.write(name, new, action)
        return new

    def archive(self, name: str, group: str, action=None, *, quiet=False, **fields) -> str:
        text = self.read(name, raw=True)
        if text is None:
            raise state.StateUsage(f"{name} does not exist: nothing to archive")
        target = f"archive/{group}/{name.split('/', 1)[1]}"
        there = self.read(target, raw=True)
        if there is not None and there != text:
            digest = hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()
            target = f"{target}-{digest[:8]}"
        self._pending[name] = ("gone", None)
        self._pending[target] = ("text", text)
        self.ops.append(("archive", name, target))
        return target

    def delete(self, name: str, action=None, *, quiet=False, **fields) -> bool:
        if self.read(name, raw=True) is None:
            return False
        self._pending[name] = ("gone", None)
        self.ops.append(("delete", name))
        return True

    def names(self, prefix: str) -> list[str]:
        found = set(state.list_names(prefix))
        for name, (kind, _) in self._pending.items():
            if name.startswith(prefix) and "/" not in name[len(prefix):]:
                (found.add if kind == "text" else found.discard)(name)
        return sorted(found, key=_natural)

    def history(self, action: str, **fields) -> None:
        return None


def _read_rec(tx, name: str):
    """One record: None when absent, {"unreadable": True, ...} when it does not parse - a corrupt
    record is reported, never fatal for the others (§1.6)."""
    text = tx.read(name, raw=True)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError as exc:
        return {"unreadable": True, "error": str(exc)}
    return value if isinstance(value, dict) else {"unreadable": True, "error": "not an object"}


def read_records(tx) -> dict[str, dict]:
    """Every work record, by key (tx: a state transaction, or DryTx() for an unlocked view)."""
    out = {}
    for name in tx.names("work/"):
        rec = _read_rec(tx, name)
        if rec is not None:
            out[name.split("/", 1)[1]] = rec
    return out


def slot_docs(tx) -> dict[int, dict]:
    out = {}
    for name in tx.names("slots/"):
        text = tx.read(name, raw=True)
        try:
            doc = json.loads(text) if text is not None else None
        except ValueError:
            doc = None
        out[int(name.split("/")[1])] = doc if isinstance(doc, dict) else {"state": "unreadable"}
    return out


def find(work: dict, *, pr=None, branch=None, issue=None) -> str | None:
    """The OPEN item with that pr, else that branch, else holding that issue (one open item per pr
    and per branch, §1.2). Closed and unreadable records are never found."""
    items = sorted((k, r) for k, r in (work or {}).items() if is_open(r))
    if pr is not None:
        for key, rec in items:
            if _int(rec.get("pr")) == _int(pr):
                return key
    if branch:
        for key, rec in items:
            if rec.get("branch") == branch:
                return key
    if issue is not None:
        for key, rec in items:
            held = {_int(n) for n in (rec.get("issues") or [])} | {_int(rec.get("issue"))}
            if _int(issue) in held:
                return key
    return None


def pending(tx, key: str) -> list[str]:
    """The results/<id> of the item that wait to be consumed (B5: they make the item busy)."""
    out = []
    for name in tx.names("results/"):
        doc = _read_rec(tx, name) or {}
        if doc.get("subject") == key and doc.get("consumed_at") is None:
            out.append(name)
    return out


def busy(key: str, rec: dict, slots: dict, results: list[str] | None = None) -> str | None:
    """Why the item is busy (a lease holds it, a script node runs for it, or - when the caller
    passes pending(tx, key) - a result of it waits to be consumed: B5), or None."""
    if results:
        return f"{results[0]} waits to be consumed by the runner"
    for n, doc in sorted(slots.items()):
        if doc.get("schema") == 2 and doc.get("state") in LIVE \
                and (doc.get("holder") or {}).get("subject") == key:
            return f"slot {n} holds it (lease {doc.get('lease')}, " \
                   f"{(doc.get('holder') or {}).get('node')})"
    running = rec.get("running") if isinstance(rec, dict) else None
    if isinstance(running, dict) and running and lease.identity_matches(running) is not False:
        return f"{running.get('node')} runs for it since {running.get('since')}"
    return None


# --------------------------------------------------------------------------- measuring (M15)

def _run_git(argv: list[str], cwd: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env=env, timeout=120)


def git_measure(worktree: str | None, run=None, branch: str | None = None) -> dict | None:
    """{"head", "head_tree", "dirty", "on_branch"} of a worktree. dirty is rules.DIRTY_ARGV's
    answer (M13: the one definition); on_branch says HEAD is `branch` (M11), None when no branch
    is recorded. A worktree that is gone measures nulls (a fact); a git that fails in an existing
    directory measures None (unknown: write nothing)."""
    if not worktree or not Path(worktree).is_dir():
        return {"head": None, "head_tree": None, "dirty": None, "on_branch": None}
    run = run or _run_git
    try:
        head = run(["git", "rev-parse", "--verify", "HEAD"], str(worktree))
        tree = run(["git", "rev-parse", "--verify", "HEAD^{tree}"], str(worktree))
        status = run(list(rules.DIRTY_ARGV), str(worktree))
        current = run(["git", "symbolic-ref", "--short", "-q", "HEAD"], str(worktree))
    except (OSError, subprocess.SubprocessError):
        return None
    if head.returncode or tree.returncode or status.returncode or current.returncode not in (0, 1):
        return None
    porcelain = rules.parse_porcelain(status.stdout)
    on_branch = None
    if branch:  # rc 1: a detached HEAD is on no branch
        on_branch = current.returncode == 0 and current.stdout.strip() == branch
    return {"head": head.stdout.strip() or None, "head_tree": tree.stdout.strip() or None,
            "dirty": bool(porcelain["tracked"] or porcelain["untracked"]), "on_branch": on_branch}


def open_fix(rec) -> tuple[str | None, str | None]:
    """(round.fix_head, round.fix_tree) of the item's OPEN round - the head of its accepted fix
    and that head's tree - else (None, None)."""
    rnd = rec.get("round") if isinstance(rec, dict) and isinstance(rec.get("round"), dict) else None
    if not rnd or rnd.get("closed_at") is not None or not isinstance(rnd.get("fix_head"), str) \
            or not rnd["fix_head"]:
        return None, None
    tree = rnd.get("fix_tree")
    return rnd["fix_head"], tree if isinstance(tree, str) and tree else None


def open_fix_head(rec) -> str | None:
    """round.fix_head of the item's OPEN round, else None."""
    return open_fix(rec)[0]


def fix_in_commit(worktree: str | None, fix_head: str | None, commit: str | None = "HEAD",
                  run=None, *, fix_tree: str | None = None,
                  commit_tree: str | None = None) -> bool | None:
    """Is the round's accepted fix in `commit` (M-1's residue)? True when `git merge-base
    --is-ancestor <fix_head> <commit>` succeeds OR the commit's tree is the fix's tree (publish's
    squash, even one that crashed before its push, keeps the tree and loses the ancestry). False
    only when both are definitely false (a human reset to another tree); None when either cannot
    be told (no fix head, no fix tree, an unknown commit, no repository). No lock is held (M15)."""
    if not fix_head or not commit or not worktree or not Path(worktree).is_dir():
        return None
    run = run or _run_git
    try:
        res = run(["git", "merge-base", "--is-ancestor", fix_head, commit], str(worktree))
        ancestor = {0: True, 1: False}.get(res.returncode)
        if ancestor is not True and fix_tree and not commit_tree:
            tree = run(["git", "rev-parse", "--verify", f"{commit}^{{tree}}"], str(worktree))
            commit_tree = tree.stdout.strip() if tree.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None
    same_tree = (commit_tree == fix_tree) if fix_tree and commit_tree else None
    if ancestor is True or same_tree is True:
        return True
    if ancestor is False and same_tree is False:
        return False
    return None


def _git_bytes(argv: list[str], cwd: str, env: dict | None = None,
               input: bytes | None = None) -> subprocess.CompletedProcess:
    """git with bytes in and out (a patch is not text), extra environment allowed."""
    full = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
    full.update(GIT_TERMINAL_PROMPT="0", **(env or {}))
    return subprocess.run(argv, cwd=cwd, input=input, capture_output=True, env=full, timeout=120)


def fix_changes_in(worktree: str | None, from_head: str | None, fix_head: str | None,
                   commit: str | None, run=None) -> bool | None:
    """QA-I-11: are the round's changes - `git diff <from_head> <fix_head>` - present in `commit`?
    The diff must apply in REVERSE to the commit's tree: `git read-tree <commit>` into a
    temporary index (GIT_INDEX_FILE, never the worktree's), then `git apply --cached --check -R`.
    True: every change is there (an empty diff has nothing to lose); False: git says the reverse
    does not apply (a change is missing, or its surrounding lines changed); None: git cannot tell
    (a commit it does not know, no repository). No lock is held (M15); nothing is written."""
    if not (worktree and from_head and fix_head and commit) or not Path(worktree).is_dir():
        return None
    run = run or _git_bytes
    try:
        with tempfile.TemporaryDirectory(prefix="work-fix-") as tmp:
            index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            diff = run(["git", "diff", "--binary", "--full-index", from_head, fix_head],
                       str(worktree))
            if diff.returncode != 0:
                return None
            if not diff.stdout.strip():
                return True
            if run(["git", "read-tree", commit], str(worktree), env=index).returncode != 0:
                return None
            check = run(["git", "apply", "--cached", "--check", "-R", "--whitespace=nowarn"],
                        str(worktree), env=index, input=diff.stdout)
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: True, 1: False}.get(check.returncode)


def fix_in_worktree(worktree: str | None, fix_head: str | None, run=None, *,
                    fix_tree: str | None = None, head_tree: str | None = None) -> bool | None:
    """fix_in_commit for the worktree's HEAD: W:fix_in_worktree, measured with the other facts."""
    return fix_in_commit(worktree, fix_head, "HEAD", run, fix_tree=fix_tree,
                         commit_tree=head_tree)


def fork_measure(worktree: str | None, branch: str | None, run=None) -> tuple[str | None, bool]:
    """(the fork's sha of exactly refs/heads/<branch>, read) - `git ls-remote --heads
    <FORK_REMOTE> refs/heads/<branch>` in the worktree, the exact ref (N14: ls-remote's pattern
    also answers refs/heads/x/<branch>). (None, True): the branch is not on the fork; (None,
    False): the fork could not be read. No lock is held: it may be the network."""
    if not worktree or not branch or not Path(worktree).is_dir():
        return None, False
    ref = f"refs/heads/{branch}"
    try:
        res = (run or _run_git)(["git", "ls-remote", "--heads",
                                 os.environ.get("FORK_REMOTE") or "fork", ref], str(worktree))
    except (OSError, subprocess.SubprocessError):
        return None, False
    if res.returncode != 0:
        return None, False
    for line in res.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name.strip() == ref and sha.strip():
            return sha.strip(), True
    return None, True


def measure(key: str, *, run=None, now: float | None = None) -> dict | None:
    """Measure an item's worktree with NO lock held (M15). Returns the facts apply_measure takes -
    {"key", "worktree", "head", "head_tree", "dirty", "on_branch", "fix_head", "fix_in_worktree",
    "measured_at"} - or None (no such open item, or git could not tell). fix_in_worktree is about
    `fix_head`, the open round's fix head when it was measured (None: no open round, no fix head,
    or git cannot tell). measured_at is taken BEFORE git runs: a measurement is never newer than
    the moment it began."""
    at = iso(now)
    rec = _read_rec(DryTx(), f"work/{key}")
    if not is_open(rec):
        return None
    got = git_measure(rec.get("worktree"), run, rec.get("branch"))
    if got is None:
        return None
    fix_head, fix_tree = open_fix(rec)
    fix = fix_in_worktree(rec.get("worktree"), fix_head, run, fix_tree=fix_tree,
                          head_tree=got.get("head_tree")) if got.get("head") else None
    return {"key": key, "worktree": rec.get("worktree"), **got, "fix_head": fix_head,
            "fix_tree": fix_tree, "fix_in_worktree": fix, "measured_at": at}


def _apply(rec: dict, facts: dict) -> bool:
    """Monotonic and only on change: an older measurement never replaces a newer one (§1.4).
    fix_in_worktree goes with the other facts when the measurement has it (adopt's gitfacts read
    does not) and it is about the fix head the open round still has - a record that named another
    fix head since makes it a fact about the wrong commit."""
    recorded = rec.get("measured_at")
    if isinstance(recorded, str) and recorded > str(facts.get("measured_at") or ""):
        return False
    keys = list(MEASURED)
    if "fix_in_worktree" in facts \
            and (facts.get("fix_head"), facts.get("fix_tree")) == open_fix(rec):
        keys.append("fix_in_worktree")
    if all(rec.get(k) == facts.get(k) for k in keys):
        return False
    for k in (*keys, "measured_at"):
        rec[k] = facts.get(k)
    return True


def apply_measure(tx, key: str, facts: dict | None, *, via: str = "git") -> bool:
    """Write measure()'s facts inside the caller's transaction. True when the record changed."""
    if not facts:
        return False
    name = f"work/{key}"
    rec = _read_rec(tx, name)
    if not is_open(rec) or rec.get("worktree") != facts.get("worktree"):
        return False  # gone, closed, or moved to another worktree since: measure again later
    if not _apply(rec, facts):
        return False
    tx.write(name, rec, "work:measure", item=key, head=facts.get("head"), via=via)
    return True


def measure_all(*, skip_busy: bool = True, run=None, now: float | None = None) -> list[str]:
    """Measure every open item with a worktree (git with no lock), then apply in ONE transaction.
    An item an agent or a script holds is skipped: its head is moving. Returns the keys written."""
    view = DryTx()
    slots = slot_docs(view)
    measured = []
    for key, rec in sorted(read_records(view).items()):
        if not is_open(rec) or not rec.get("worktree"):
            continue
        if skip_busy and busy(key, rec, slots):
            continue
        facts = measure(key, run=run, now=now)
        if facts is not None:
            measured.append(facts)
    if not measured:
        return []
    changed = []
    with state.transaction("work:measure") as tx:
        slots = slot_docs(tx)
        for facts in measured:
            rec = _read_rec(tx, f"work/{facts['key']}")
            if skip_busy and is_open(rec) and busy(facts["key"], rec, slots):
                continue
            if apply_measure(tx, facts["key"], facts):
                changed.append(facts["key"])
    return changed


def measure_from_facts(tx, facts: dict, *, now: float | None = None) -> list[str]:
    """adopt's path: the measurements of a gitfacts read (worktrees[].head/tree/dirty, taken at
    read_at), applied inside adopt's transaction, no git run. An item whose worktree is not in the
    read, a read without trees (an old gitfacts), an unreadable status, or a busy item: skipped."""
    at = facts.get("read_at") or iso(now)
    by_path = {os.path.normpath(str(w["path"])): w for w in facts.get("worktrees") or []
               if isinstance(w, dict) and w.get("path")}
    slots = slot_docs(tx)
    changed = []
    for key, rec in sorted(read_records(tx).items()):
        if not is_open(rec) or not rec.get("worktree"):
            continue
        w = by_path.get(os.path.normpath(str(rec["worktree"])))
        if w is None or "tree" not in w or w.get("dirty") is None or busy(key, rec, slots):
            continue
        on_branch = (w.get("branch") == rec["branch"]) if rec.get("branch") else None
        if apply_measure(tx, key, {"key": key, "worktree": rec["worktree"], "head": w.get("head"),
                                   "head_tree": w.get("tree"), "dirty": bool(w.get("dirty")),
                                   "on_branch": on_branch, "measured_at": at}, via="gitfacts"):
            changed.append(key)
    return changed


# --------------------------------------------------------------------------- the migration (§1.7)

def _open_issues_from(tx) -> set[int] | None:
    """Which issues are open: the snapshot's list, else adopt's issues.json; None when neither
    exists (then nothing is closed on a guess)."""
    text = tx.read("snapshot", raw=True)
    if text is not None:
        try:
            snap = json.loads(text)
            return {int(i["number"]) for i in snap.get("issues") or []}
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
    text = tx.read("issues", raw=True)
    if text is not None:
        try:
            return {int(k) for k in json.loads(text)}
        except (ValueError, TypeError, AttributeError):
            pass
    return None


def _snapshot_fetched_at(tx) -> str | None:
    text = tx.read("snapshot", raw=True)
    try:
        value = json.loads(text) if text is not None else None
    except ValueError:
        return None
    return value.get("fetched_at") if isinstance(value, dict) else None


def _legacy_key(records: dict, branch: str, old: dict, prs_by_head: dict) -> str:
    key = find(records, branch=branch)
    if key:
        return key
    if prs_by_head.get(branch) is not None:
        return rules.key_for_pr(prs_by_head[branch])
    issue = _int(old.get("issue"))
    match = FIX_BRANCH.match(branch)
    if issue is None and match:
        issue = int(match.group(1))
    if issue is not None:
        return rules.key_for_issue(issue)
    return rules.key_for_branch(branch)


def migrate_v1(tx, slots_max: int, prs_by_head: dict | None = None, *,
               open_issues: set | None = None, fetched_at: str | None = None,
               report: list | None = None, now: float | None = None) -> list[str]:
    """Move every v1 slot file (no "schema": 2) out of slots/: its branch becomes (or fills) a work
    record, its bytes move to archive/slots-v1/<n>.json, and slots 1..slots_max become free leases
    - except a live v1 slot, which becomes a held `v1-legacy` lease (round-2 note 6).
    Runs inside the caller's transaction (adopt's, or work.py migrate's). Idempotent: a second run
    finds no v1 file and writes nothing. Returns the names written or moved.

    prs_by_head: {branch: number} of OUR open PRs; open_issues: the open issue numbers (None: read
    the snapshot or issues.json; unknown: never closed); fetched_at: the snapshot's, for the
    pr_known_since of a PR item (Minor 9; None: read the state's snapshot). fork_expect is left
    null: adopt sets it, in the same transaction, from the fork head it writes (B3). A slot file
    that does not parse is left as it is - it may be a lease whose holder we cannot see (M-10) -
    and one line goes to `report`; lease.acquire refuses while it exists."""
    at = iso(now)
    prs_by_head = dict(prs_by_head or {})
    if open_issues is None:
        open_issues = _open_issues_from(tx)
    if fetched_at is None:
        fetched_at = _snapshot_fetched_at(tx)
    records = read_records(tx)
    touched: list[str] = []
    for name in tx.names("slots/"):
        n = int(name.split("/")[1])
        text = tx.read(name, raw=True)
        if text is None:
            continue
        try:
            old = json.loads(text)
        except ValueError:
            old = None
        if not isinstance(old, dict):  # M-10: never archived, never rewritten as free
            if report is not None:
                report.append(f"slots/{n} cannot be read: left as it is (it may hold a lease); "
                              "lease.acquire refuses while it exists - look at it, then fix or "
                              "remove it by hand")
            continue
        if old.get("schema") == 2:
            continue  # a lease, not a v1 slot
        branch = old.get("branch") if isinstance(old.get("branch"), str) else None
        try:
            key = _legacy_key(records, branch, old, prs_by_head) if branch else None
        except ValueError:
            key = None  # a branch no key can be made of: its bytes still go to the archive
        live = _live_pid(old)
        held = _legacy_lease(n, key or f"v1-slot-{n}", live, old, at, now) \
            if live is not None else None
        if key:
            rec = records.get(key)
            before = _canonical(rec) if rec is not None else None
            if rec is None:
                rec = _migrated_record(n, key, branch, old, prs_by_head, open_issues, at)
            _fill_from_slot(rec, branch, old, prs_by_head, fetched_at)
            _park_if_live(rec, n, old, at, held)
            if rec.get("legacy_slot") is None:
                rec["legacy_slot"] = old
            if _canonical(rec) != before:
                tx.write(f"work/{key}", rec, f"migrate:work/{key}", slot=n, key=key)
                touched.append(f"work/{key}")
            records[key] = rec
        touched.append(tx.archive(name, "slots-v1", f"migrate:slots/{n}", slot=n))
        if held is not None:  # a live v1 agent keeps its place: it counts against SLOTS (I3)
            tx.write(name, held, f"migrate:slots/{n}", slot=n, lease=held["lease"],
                     pid=held["pid"])
            touched.append(name)
        elif n <= int(slots_max):
            tx.write(name, {"schema": 2, "n": n, "state": "free", "last": None},
                     f"migrate:slots/{n}", slot=n, lease="free")
            touched.append(name)
    return touched


def _live_pid(old: dict) -> int | None:
    """The pid of a v1 slot in a live v1 state whose process exists, else None."""
    pid = old.get("pid")
    if old.get("state") not in V1_LIVE or not isinstance(pid, int) or isinstance(pid, bool) \
            or pid <= 1:
        return None
    return pid if lease.proc_start(pid) is not None else None


def _legacy_lease(n: int, subject: str, pid: int, old: dict, at: str, now) -> dict:
    """The HELD v2 lease a live v1 slot becomes (round-2 note 6): holder kind `v1-legacy`, the v1
    pid's identity as /proc gives it now (pid, pgid, start time, boot), so the usual reaper rules
    see the process end (pid-gone, pid-reused) or the boot (reboot) and free the slot. There is no
    deadline and a heartbeat TTL no v1 process can outlive: a v1 process never heartbeats, and
    silence must not get it signalled (§1.7). lease.py gives the kind its semantics."""
    t = time.time() if now is None else now
    lease_id = f"L{time.strftime('%Y%m%dT%H%M%S', time.gmtime(t))}-{subject}-v1-legacy-" \
               f"{secrets.token_hex(2)}"
    return {"schema": 2, "n": n, "state": "leased", "lease": lease_id,
            "holder": {"subject": subject, "node": "v1-legacy", "visit": None, "lane": "work",
                       "kind": "v1-legacy"},
            "pid": pid, "pgid": lease.proc_pgid(pid), "pid_start": lease.proc_start(pid),
            "boot_id": lease.boot_id(), "acquired_at": at, "bind_by": at,
            "started_at": old.get("started_at") or at, "heartbeat": at,
            "ttl_s": V1_LEGACY_TTL_S, "deadline": None, "draining_since": None, "result": None,
            "last": None}


def _migrated_record(n: int, key: str, branch: str, old: dict, prs_by_head: dict, open_issues,
                     at: str) -> dict:
    """The initial position of a migrated item (§1.7): an open PR of ours waits; an open issue
    without one is claimed and parked for a human; an issue no longer open is closed."""
    pr = prs_by_head.get(branch) if kind_of(key) == "pr" else None
    issue = _int(old.get("issue"))
    if issue is None and FIX_BRANCH.match(branch):
        issue = int(FIX_BRANCH.match(branch).group(1))
    rec = new_record(key, created_by="migrate", now=at, pr=pr, issue=issue, branch=branch,
                     worktree=old.get("worktree"), node="waiting")
    if pr is not None:
        pass  # an open PR of ours: it waits
    elif issue is not None and open_issues is not None and issue not in open_issues:
        rec["node"] = "close"
        rec["closed"] = {"at": at, "outcome": "issue-closed", "by": "migrate",
                         "note": f"v1 slot {n}: issue #{issue} is no longer open"}
    else:
        rec["node"] = "claimed"
        rec["parked"] = {"reason": "adopted-branch", "node": None, "since": at, "wake_on": "human",
                         "task": None,
                         "detail": f"v1 slot {n}: {branch} has no open pull request of ours; "
                                   f"a human decides (work.py resume {key} | "
                                   f"work.py close {key} --abandon)"}
    return rec


def _fill_from_slot(rec: dict, branch: str, old: dict, prs_by_head: dict, fetched_at) -> None:
    """Fill only the fields that are null (§1.7): an existing record is never overwritten."""
    issue = _int(old.get("issue"))
    for field, value in (("branch", branch), ("worktree", old.get("worktree")),
                         ("issue", issue), ("pr", prs_by_head.get(branch)),
                         ("fork_head", old.get("sha_pushed"))):
        if rec.get(field) is None and value is not None:
            rec[field] = value
    if rec.get("pr") is not None and rec.get("pr_known_since") is None and fetched_at:
        rec["pr_known_since"] = fetched_at  # Minor 9: the snapshot that showed the PR open
    if issue is not None and issue not in (rec.get("issues") or []):
        rec["issues"] = sorted({*(rec.get("issues") or []), issue})


def _park_if_live(rec: dict, n: int, old: dict, at: str, held: dict | None) -> None:
    """A v1 slot in a live v1 state whose pid exists is never signalled - v1 recorded no start
    time, so the process cannot be proven ours - and its item waits for a human; the slot is
    held for it meanwhile (`held`, its v1-legacy lease)."""
    if held is None or rec.get("closed"):
        return
    if rec.get("parked") is None or (rec.get("parked") or {}).get("reason") == "adopted-branch":
        rec["parked"] = {"reason": "legacy-live", "node": None, "since": at, "wake_on": "human",
                         "task": None,
                         "detail": f"slot {n} claimed pid {held['pid']} in state "
                                   f"{old.get('state')}; held as lease {held['lease']}"}


# --------------------------------------------------------------------------- closing (M16)

def close_item(tx, key: str, outcome: str, by: str, note: str = "", *,
               now: float | None = None) -> dict:
    """Close an item, once: `closed` is write-once. In the same transaction: the item's lease is
    released in the state only (no signal: a live holder fences itself at its next heartbeat), its
    open manual, question and round tasks and its new CodeRabbit tasks are dismissed with
    "PR #n <outcome>" (its manual and question tasks with "item closed (<outcome>)", §7.4), and
    `parked` is cleared. Nothing is deleted (D4). Used by work.py close and
    by the runner's close.py. Returns {"closed", "released": [lease ids], "dismissed": [task ids]}."""
    if outcome not in CLOSE_OUTCOMES:
        raise ValueError(f"close: outcome {outcome!r} is not one of {', '.join(CLOSE_OUTCOMES)}")
    name = f"work/{key}"
    rec = _read_rec(tx, name)
    if rec is None:
        raise Refused(f"no work item {key}")
    if rec.get("unreadable"):
        raise CouldNotCheck(f"{name} cannot be read: {rec.get('error')}")
    done = {"closed": rec.get("closed"), "released": [], "dismissed": []}
    if rec.get("closed"):
        return done
    queue = tx.read("queue", [])  # FD-3: everything is read and checked before the first write,
    if not isinstance(queue, list):  # so a caller that catches commits no half close
        raise CouldNotCheck("state/queue.json is not a list of tasks")
    at = iso(now)
    rec["closed"] = {"at": at, "outcome": outcome, "by": by, "note": note or ""}
    rec["parked"] = None
    tx.write(name, rec, "work:close", item=key, outcome=outcome, by=by)
    done["closed"] = rec["closed"]
    for _n, doc in sorted(slot_docs(tx).items()):
        if doc.get("schema") == 2 and doc.get("state") in LIVE \
                and (doc.get("holder") or {}).get("subject") == key and doc.get("lease"):
            if lease.release(doc["lease"], f"item closed ({outcome})") is not None:
                done["released"].append(doc["lease"])
    what = f"PR #{rec['pr']}" if rec.get("pr") is not None else \
        f"issue #{rec['issue']}" if rec.get("issue") is not None else key
    reason = f"{what} {outcome}"           # a round task, a CodeRabbit task (§7.4)
    own = f"item closed ({outcome})"       # a manual or question task of the item
    for task in queue:
        if not isinstance(task, dict) or task.get("status") not in OPEN_TASK:
            continue
        if task.get("kind") in ("manual", "question") and task.get("subject") == key:
            note = own
        elif (task.get("status") == "taken" and task.get("taken_by") == key) \
                or (task.get("kind") == "coderabbit" and task.get("status") == "new"
                    and rules.belongs(task, rec)):
            note = reason
        else:
            continue
        task.update(status="dismissed", note=note)
        done["dismissed"].append(task.get("id"))
    if done["dismissed"]:
        tx.write("queue", queue, "work:close:queue", item=key, dismissed=done["dismissed"])
    return done


# --------------------------------------------------------------------------- the queue, for humans

def _open_tasks(queue, kind: str, *, node=None, subject=None) -> list[dict]:
    return [t for t in queue or [] if isinstance(t, dict) and t.get("kind") == kind
            and t.get("status") in OPEN_TASK and (node is None or t.get("node") == node)
            and (subject is None or t.get("subject") == subject)]


def _close_tasks(tx, tasks: list[dict], status: str, note: str, action: str, **fields) -> list:
    """Close the given open tasks (by id) inside tx. Returns their ids."""
    ids = {t.get("id") for t in tasks}
    if not ids:
        return []

    def fn(queue):
        if not isinstance(queue, list):
            raise CouldNotCheck("state/queue.json is not a list of tasks")
        for task in queue:
            if isinstance(task, dict) and task.get("id") in ids and task.get("status") in OPEN_TASK:
                task.update(status=status, note=note)
        return queue

    tx.update("queue", fn, action, [], **fields)
    return sorted(ids)


# --------------------------------------------------------------------------- the command line

def _need(tx, key: str, *, open_only: bool = True) -> dict:
    rec = _read_rec(tx, f"work/{key}")
    if rec is None:
        raise Refused(f"no work item {key} (bin/work.py list --all)")
    if rec.get("unreadable"):
        raise CouldNotCheck(f"state/work/{key}.json cannot be read: {rec.get('error')}")
    if open_only and rec.get("closed"):
        raise Refused(f"{key} is closed ({rec['closed'].get('outcome')}): nothing to do")
    return rec


def _verdict_word(rec: dict, kind: str) -> str:
    v = (rec.get("verdicts") or {}).get(kind)
    if not isinstance(v, dict) or not v.get("verdict"):
        return "-"
    current = v.get("tree") is not None and v.get("tree") == rec.get("head_tree")
    return v["verdict"] if current else f"{v['verdict']}(old)"


AUTO_WAKES = ("capacity",)  # REG-3: a park that ends by itself (a slot frees): no human acts


def auto_park(parked) -> bool:
    """A park that ends by itself (AUTO_WAKES), not one that waits on a human."""
    return isinstance(parked, dict) and parked.get("wake_on") in AUTO_WAKES


def park_label(parked) -> str:
    """How the views name a park: its reason, plus "(automatic: <wake>)" when it ends by itself
    (REG-3's capacity wait); every other park waits on a human (resume, answer, record)."""
    if not isinstance(parked, dict) or not parked:
        return "-"
    reason = str(parked.get("reason") or "parked")
    return f"{reason} (automatic: {parked['wake_on']})" if auto_park(parked) else reason


def _line(key: str, rec: dict) -> str:
    if rec.get("unreadable"):
        return f"{key:<16}unreadable  {rec.get('error') or ''}".rstrip()
    closed = rec.get("closed")
    tail = f"closed:{closed.get('outcome')}" if closed else park_label(rec.get("parked"))
    return (f"{key:<16}{str(rec.get('node') or '?'):<15}{str(rec.get('visit') or 0):<6}"
            f"{str(rec.get('head') or '-')[:7]:<9}{_verdict_word(rec, 'fast'):<12}"
            f"{_verdict_word(rec, 'e2e'):<12}{tail}")


def cmd_list(args) -> int:
    recs = read_records(DryTx())
    shown = {k: r for k, r in recs.items() if args.all or r.get("unreadable") or not r.get("closed")}
    if args.json:
        print(json.dumps(shown, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if not shown:
        print("no work items" + ("" if args.all else " open (--all shows the closed ones)"))
        return 0
    print(f"{'key':<16}{'node':<15}{'visit':<6}{'head':<9}{'fast':<12}{'e2e':<12}parked")
    for key in sorted(shown, key=_natural):
        print(_line(key, shown[key]))
    return 0


def cmd_show(args) -> int:
    view = DryTx()
    rec = _need(view, args.key, open_only=False)
    if args.json:
        print(json.dumps(rec, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    print(_line(args.key, rec))
    for field in ("kind", "pr", "issue", "issues", "title", "branch", "worktree", "head",
                  "head_tree", "dirty", "on_branch", "measured_at", "fix_in_worktree",
                  "fork_head", "fork_expect",
                  "node_since", "rondas", "rounds_base", "round", "next", "parked", "manual",
                  "published", "running", "stall_visit", "last_error", "closed"):
        value = rec.get(field)
        if value not in (None, {}, []):
            print(f"  {field:<13}{json.dumps(value, ensure_ascii=False, sort_keys=True)}")
    for kind in ("fast", "e2e", "review"):
        v = (rec.get("verdicts") or {}).get(kind)
        if v:
            print(f"  verdict {kind:<5}{v.get('verdict')} tree {str(v.get('tree'))[:12]} "
                  f"sha {str(v.get('sha'))[:7]} at {v.get('at')}")
    queue = view.read("queue", []) or []
    for task in queue:
        if isinstance(task, dict) and (task.get("subject") == args.key
                                       or task.get("taken_by") == args.key
                                       or (task.get("kind") in ("coderabbit", "maintainer")
                                           and rules.belongs(task, rec))):
            print(f"  task {task.get('id')}  {task.get('kind')}  {task.get('status')}"
                  + (f"  {task.get('note')}" if task.get("note") else ""))
    for n, doc in sorted(slot_docs(view).items()):
        if (doc.get("holder") or {}).get("subject") == args.key:
            print(f"  lease slot {n} {doc.get('lease')} {doc.get('state')}")
    return 0


def _parse_tasks(values: list[str]) -> dict[str, dict]:
    tasks = {}
    for raw in values or []:
        tid, sep, outcome = raw.partition("=")
        if not sep or not tid:
            raise Usage(f"--task {raw!r}: expected <id>=fixed or <id>=dismissed:<reason>")
        if outcome == "fixed":
            tasks[tid] = {"outcome": "fixed", "note": ""}
        elif outcome.startswith("dismissed:") and outcome[len("dismissed:"):].strip():
            tasks[tid] = {"outcome": "dismissed", "note": outcome[len("dismissed:"):].strip()}
        else:
            raise Usage(f"--task {raw!r}: a dismissal needs its reason (<id>=dismissed:<why>)")
    return tasks


def cmd_record(args) -> int:
    key, node, status = args.key, args.node, args.status
    if node not in RECORDABLE:
        raise Refused(f"{node!r} is not a node a human records ({', '.join(RECORDABLE)})")
    tasks = _parse_tasks(args.task)
    if node == "review" and status in rules.DONE_OK and not args.verdict:
        raise Usage("a review that is done needs --verdict green|red")
    if node != "review" and args.verdict:
        raise Usage("--verdict is for a review")
    if tasks and node != "fix":
        raise Usage("--task is for a fix round")
    view = DryTx()
    rec = _need(view, key)
    rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
    round_open = bool(rnd) and rnd.get("closed_at") is None
    round_tasks = list((rnd or {}).get("tasks") or []) if round_open else []
    if node == "fix":
        if not round_open:
            raise Refused(f"{key} has no open fix round")
        alien = sorted(set(tasks) - set(round_tasks))
        if alien:
            raise Refused(f"not tasks of round {rnd.get('n')}: {', '.join(alien)}")
        # NR-9: a round task the item no longer holds (a human dismissed, closed or took it)
        # is decided already - the queue says so, as rules.result_refusal reads it
        by_hand = _given_up_tasks(view.read("queue", []) or [], key)
        missing = [t for t in round_tasks if t not in tasks and t not in by_hand]
        if status in rules.DONE_OK and missing:
            raise Usage(f"every task of the round needs an outcome; missing: {', '.join(missing)}")
    queue = view.read("queue", []) or []
    manual = (_open_tasks(queue, "manual", node=node, subject=key) or [None])[-1]
    visit = int(rec.get("visit") or 0) + 1
    _record_checks(view, key, node, rec, visit)

    started = iso()
    fork_head, fork_read = fork_measure(rec.get("worktree"), rec.get("branch"))
    m = git_measure(rec.get("worktree"), branch=rec.get("branch"))
    if m is None:
        raise CouldNotCheck(f"git could not read the worktree {rec.get('worktree')}")
    if m["head"] is None:
        raise Refused(f"the worktree {rec.get('worktree')} is missing: nothing to measure")
    # progress against the head the step STARTED from (B2), never the last measured head: the
    # round's from_head for a fix, else the head the manual task was created on (W:manual[node])
    started_on = ((rec.get("manual") or {}).get(node) or {}).get("sha") or (manual or {}).get("sha")
    head_before = (rnd or {}).get("from_head") if node == "fix" else started_on
    progress = None if not head_before else m["head"] != head_before
    fix_head, _fix_tree = open_fix(rec)
    # QA-I-11, QA-I-12 (the orchestrator's rulings): an accepted rebase moves the round's fix
    # only if the round's changes (diff from_head..fix_head) apply in reverse to the REBASED
    # head - what was actually rebased, not the head the task was made on. The content check
    # alone decides: a measure taken after a correct rebase reads fix_in_worktree false (the
    # fix's sha is no ancestor any more, the tree changed), so that fact is not asked. False,
    # or git cannot tell (None): the rebase is recorded and the fix stays; fix_in_worktree then
    # reads false or unknown and the engine escalates. Git runs here, outside the lock.
    rebase_keeps_fix = fix_changes_in(rec.get("worktree"), (rnd or {}).get("from_head"),
                                      fix_head, m["head"]) is True \
        if node == "rebase" and status in rules.DONE_OK and fix_head else False
    # Minor 21, OB-8: the human writes the path the brief names; an accepted result files it
    # under the visit - -v<visit>, then -v<visit>-2, -3 ... - by rules.report_path, agent_run's
    # rule too: nothing is ever overwritten, an earlier attempt of the same visit included
    directory = state.root() / "reports" / "work" / key
    written = rules.report_path(directory, (rnd or {}).get("n"), node)
    filed = rules.report_path(directory, (rnd or {}).get("n"), node, visit, Path.exists)
    report = filed if written.is_file() else None
    lease_id = f"M{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{key}-{node}-" \
               f"{secrets.token_hex(2)}"
    result = {"schema": 1, "lease": lease_id, "kind": "manual", "subject": key, "node": node,
              "visit": visit, "started_at": (manual or {}).get("created_at") or started,
              "ended_at": iso(), "exit": 0 if status in rules.DONE_OK else 1, "status": status,
              "status_line": f"status: {status}", "error": None, "error_kind": None,
              "session": None, "turns": 0, "model": None, "head_before": head_before,
              "head": m["head"], "tree": m["head_tree"], "progress": progress,
              "dirty": m["dirty"], "fork_head": fork_head, "fork_read": fork_read,
              "sha_claimed": args.sha, "sha_mismatch": False, "tasks": tasks,
              "verdict": args.verdict, "report": str(report.relative_to(state.root()))
              if report is not None else None, "log": None, "consumed_at": None, "refused": None,
              "note": args.note or "", "task": (manual or {}).get("id")}
    why = None
    if args.sha and not m["head"].startswith(args.sha):
        why = f"HEAD is {m['head'][:7]}, not {args.sha}"
    # the ONE acceptance rule (B2): what the runner would refuse to apply is not written. The
    # manual task stays open (only the runner closes it) and the human gets the reason.
    why = why or rules.result_refusal(node, result, rec, queue=queue)
    if why:
        raise _refusal(why, f" (the task {manual['id']} stays open)" if manual else "")
    with state.transaction("work:record", subject=key, node=node) as tx:
        # OB-1: the checks above read an unlocked view and git ran meanwhile; every one runs
        # again here, under the lock, on the record as it is now (all pure: M15 allows them)
        now_rec = _need(tx, key)
        if _facts(now_rec, node) != _facts(rec, node):
            raise Refused(f"{key} changed while its worktree was measured (visit, round, manual "
                          "task or worktree): look again (bin/work.py show)")
        _record_checks(tx, key, node, now_rec, visit)
        why = rules.result_refusal(node, result, now_rec, queue=tx.read("queue", []) or [])
        if why:
            raise _refusal(why)
        if report is not None:  # accepted: file the report under its visit (a rename)
            os.rename(written, filed)
        tx.write(f"results/{lease_id}", result, "work:record", subject=key, node=node,
                 status=status, visit=visit)
        rnd_now = now_rec.get("round") if isinstance(now_rec.get("round"), dict) else None
        moves_fix = node == "rebase" and open_fix_head(now_rec) is not None \
            and rebase_keeps_fix
        if status in rules.DONE_OK and rnd_now and (node == "fix" or moves_fix):
            # M-1's residue (I8): the head of the round's accepted fix and its tree, which
            # work.measure checks are still in the worktree; an accepted rebase inside the round
            # moves them to the rebased head (rebase is manual in v2: this is its one writer)
            # only when its content check held (rebase_keeps_fix; the round it ran on is the
            # one under the lock: _facts above).
            # The old fact is about another fix until the next measure.
            rnd_now.update(fix_head=m["head"], fix_tree=m["head_tree"])
            now_rec["fix_in_worktree"] = None
            tx.write(f"work/{key}", now_rec, "work:record:fix_head", item=key, node=node,
                     fix_head=m["head"], fix_tree=m["head_tree"])
        if node == "implement" and fork_read and fork_head and fork_head == m["head"] \
                and now_rec.get("fork_expect") != fork_head:
            # PG-1: the head the human pushed is the one the loop vouches for from now on
            now_rec["fork_expect"] = fork_head
            tx.write(f"work/{key}", now_rec, "work:record:fork_expect", item=key,
                     fork_expect=fork_head)
    print(f"recorded results/{lease_id}: {key} {node} {status} at {m['head'][:7]}"
          + ("" if manual else " (no open manual task: the loop's next step is this one)"))
    return 0


def _refusal(why: str, tail: str = "") -> Exception:
    """A refused result is exit 1, but "fork not read" is an unknown, not a no (v2.3, M-2): exit
    6 - record again once the fork can be read; PG-1 is never skipped silently."""
    if why.startswith("fork not read"):
        return CouldNotCheck(f"{why} (git ls-remote failed): record again once the fork can be "
                             f"read{tail}")
    return Refused(f"refused: {why}{tail}")


def _given_up_tasks(queue, key: str) -> set[str]:
    """NR-9: the ids of the tasks the item `key` no longer holds in the queue (rules' one
    definition, the same set rules.result_refusal counts as decided)."""
    return {str(t.get("id")) for t in queue or []
            if isinstance(t, dict) and rules._given_up(t, key)}


def _facts(rec: dict, node: str) -> tuple:
    """What record's checks rely on: they must still hold under the lock (OB-1)."""
    return (rec.get("visit"), rec.get("worktree"), rec.get("branch"),
            json.dumps(rec.get("round"), sort_keys=True),
            json.dumps((rec.get("manual") or {}).get(node), sort_keys=True))


def _record_checks(tx, key: str, node: str, rec: dict, visit: int) -> None:
    """Busy (a lease, W:running, a result waiting to be consumed: Minor 30, B5) and one result
    per visit - on the unlocked view first, then again inside the transaction (OB-1)."""
    results = pending(tx, key)
    for name in results:
        other = _read_rec(tx, name) or {}
        if other.get("node") == node and other.get("visit") == visit:
            raise Refused(f"already recorded for visit {visit}: {name} (the runner consumes it)")
    why_busy = busy(key, rec, slot_docs(tx), results)
    if why_busy:
        raise Refused(f"{key} is busy ({why_busy}): record once it is free (Minor 30)")
    if not _waits_for(tx, key, node, rec, visit):
        nxt = rec.get("next") if isinstance(rec.get("next"), dict) else {}
        step = f"{nxt.get('node')} v{nxt.get('run_visit')}" if nxt.get("node") else "none"
        raise Refused(f"{key} is at {rec.get('node')} v{rec.get('visit') or 0}: the loop is not "
                      f"waiting for {node} at visit {visit} (its next step: {step}; no manual "
                      f"task for it) - a record now would be applied wherever the item is "
                      f"(NR-12): bin/work.py show {key}")


def _waits_for(tx, key: str, node: str, rec: dict, visit: int) -> bool:
    """NR-12: the loop waits for exactly this (node, visit) - W:next names it (the runner's
    decision, B1), or the runner's manual task for that visit is open (W:manual, the queue)."""
    nxt = rec.get("next")
    if isinstance(nxt, dict) and nxt.get("node") == node and nxt.get("run_visit") == visit:
        return True
    manual = rec.get("manual") if isinstance(rec.get("manual"), dict) else {}
    if isinstance(manual.get(node), dict) and manual[node].get("visit") == visit:
        return True
    return any(t.get("visit") == visit
               for t in _open_tasks(tx.read("queue", []) or [], "manual", node=node, subject=key))


def _ack_bodies(tx, rec: dict) -> bool:
    """W:issue_bodies := the snapshot's body shas of the item's open issues. True when changed."""
    text = tx.read("snapshot", raw=True)
    if text is None:
        raise CouldNotCheck("no snapshot: the bodies cannot be read (bin/snapshot.py)")
    try:
        snap = json.loads(text)
    except ValueError as exc:
        raise CouldNotCheck(f"the snapshot cannot be read: {exc}") from exc
    shas = {int(i["number"]): i.get("body_sha256") for i in snap.get("issues") or []
            if isinstance(i, dict) and i.get("number") is not None}
    held = {_int(n) for n in (rec.get("issues") or [])} | {_int(rec.get("issue"))}
    bodies = dict(rec.get("issue_bodies") or {})
    for n in sorted(x for x in held if x is not None and shas.get(x)):
        bodies[str(n)] = shas[n]
    if bodies == (rec.get("issue_bodies") or {}):
        return False
    rec["issue_bodies"] = bodies
    return True


def cmd_answer(args) -> int:
    with state.transaction("work:answer", subject=args.key) as tx:
        rec = _need(tx, args.key)
        answers = tx.read("answers", {})
        if not isinstance(answers, dict):
            raise CouldNotCheck("state/answers.json is not an object")
        prefix = f"ask-{args.key}-v"  # rules.ask_id(key, visit)
        waiting = sorted(((int(q.get("visit") or _int(qid[len(prefix):]) or 0),
                           q.get("asked_at") or "", qid)
                          for qid, q in answers.items()
                          if isinstance(q, dict) and q.get("answer") is None
                          and (qid.startswith(prefix) or q.get("subject") == args.key)))
        if not waiting:
            raise Refused(f"{args.key} has no open question")
        qid = waiting[-1][2]
        question = answers[qid]
        question.update(answer=args.text, answer_at=iso())
        tx.write("answers", answers, "work:answer", subject=args.key, question=qid)
        # RN-6: the queue stops asking - the ask's own task, else the item's open ask tasks
        asks = _open_tasks(tx.read("queue", []) or [], "manual", node="ask", subject=args.key)
        if question.get("task"):
            asks = [t for t in asks if t.get("id") == question["task"]]
        closed = _close_tasks(tx, asks, "done", f"answered ({qid}, bin/work.py answer)",
                              "work:answer:task", item=args.key, question=qid)
        if question.get("source") == "issue-body" and _ack_bodies(tx, rec):
            tx.write(f"work/{args.key}", rec, "work:ack-body", item=args.key)
    print(f"answered {qid}" + (f"; closed {', '.join(closed)}" if closed else ""))
    return 0


def cmd_ack_body(args) -> int:
    with state.transaction("work:ack-body", item=args.key) as tx:
        rec = _need(tx, args.key)
        if not _ack_bodies(tx, rec):
            print(f"{args.key}: the bodies were already acknowledged")
            return 0
        tx.write(f"work/{args.key}", rec, "work:ack-body", item=args.key)
    print(f"{args.key}: issue bodies acknowledged")
    return 0


def _gh_json(*args: str):
    gh = os.environ.get("GH_BIN") or "gh"
    try:
        res = subprocess.run([gh, "api", *args], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CouldNotCheck(f"gh api {' '.join(args)}: {exc}") from exc
    if res.returncode != 0:
        why = (res.stderr or res.stdout).strip().splitlines()
        raise CouldNotCheck(f"gh api {' '.join(args)} failed ({res.returncode}): "
                            f"{why[-1] if why else ''}")
    try:
        return json.loads(res.stdout)
    except ValueError as exc:
        raise CouldNotCheck(f"gh api {' '.join(args)} did not return JSON: {exc}") from exc


def _label_names(doc: dict) -> list[str]:
    """The lower-cased label names of a GitHub issue: the REST API's objects, or plain strings."""
    out = []
    for label in doc.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name.strip():
            out.append(name.strip().lower())
    return out


def claim_check(issue: int, pr: int | None, branch: str | None = None) -> dict:
    """F56: right before a claim becomes visible, GitHub is read again: the issue is open, carries
    the maintainer's `accepted` label (#353/#389), no other pull request holds it, and fewer than
    MAX_OPEN_PRS of ours are open. `pr` is the claim's own draft (M14): it counts against neither.
    Returns {"title", "body_sha256"}."""
    upstream = os.environ.get("UPSTREAM_REPO") or "TomasDJo/solidcraft-woodwork"
    owner = (os.environ.get("FORK_REPO") or "vdirienzo/solidcraft-woodwork").split("/")[0]
    doc = _gh_json(f"repos/{upstream}/issues/{issue}")
    if not isinstance(doc, dict):
        raise CouldNotCheck(f"issue #{issue}: the reply is not an object")
    if "pull_request" in doc:
        raise Refused(f"#{issue} is a pull request, not an issue")
    if doc.get("state") != "open":
        raise Refused(f"issue #{issue} is {doc.get('state')}: nothing to claim")
    if "accepted" not in _label_names(doc):
        raise Refused(f"issue #{issue} is not accepted: only an issue labelled `accepted` may "
                      "be claimed (the maintainer decides first)")
    pulls = _gh_json("-X", "GET", f"repos/{upstream}/pulls", "-f", "state=open",
                     "-f", "per_page=100")
    if not isinstance(pulls, list):
        raise CouldNotCheck("the open pull requests: the reply is not a list")
    if len(pulls) >= 100:
        raise CouldNotCheck("100 or more open pull requests: one page cannot prove none holds "
                            f"#{issue}")
    others = [p for p in pulls if isinstance(p, dict) and _int(p.get("number")) != pr]
    holders = [p.get("number") for p in others
               if issue in {int(n) for n in CLOSING.findall(str(p.get("body") or ""))}]
    if holders:
        raise Refused(f"issue #{issue} is held by PR #{holders[0]}")
    ours = [p for p in others if ((p.get("user") or {}).get("login") or "") == owner]
    cap = int(policy_value("MAX_OPEN_PRS"))
    if len(ours) >= cap:
        raise Refused(f"{len(ours)} of our pull requests are open (MAX_OPEN_PRS={cap}): "
                      "no new issue")
    if pr is not None:
        own = next((p for p in pulls if isinstance(p, dict) and _int(p.get("number")) == pr), None)
        if own is None:
            raise Refused(f"PR #{pr} is not open")
        if ((own.get("user") or {}).get("login") or "") != owner:
            raise Refused(f"PR #{pr} is not ours")
        head = (own.get("head") or {}).get("ref")
        if branch and head != branch:  # OB-5: --pr names the claim's own draft, nothing else
            raise Refused(f"PR #{pr} is on {head}, not {branch}: check --pr")
    body = doc.get("body") or ""
    return {"title": doc.get("title") or "",
            "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}


def _claim_target(tx, issue: int, pr: int | None, branch: str) -> tuple[str, str]:
    """(the key the claim writes, "new" | "takeover"). OB-3 (the coordinator's ruling): with
    --pr P, the open item that already holds P - adopt's pr-P, seen before the claim was recorded
    - is taken over, its key kept: one open item per PR (§1.2, OB-5). Two open items holding P
    (legacy data) is could-not-check: a human sorts it out."""
    recs = read_records(tx)
    holders = sorted(k for k, r in recs.items() if pr is not None and is_open(r)
                     and _int(r.get("pr")) == pr)
    if len(holders) > 1:
        raise CouldNotCheck(f"PR #{pr} is held by {', '.join(holders)}: one open item per PR "
                            "(§1.2) - a human decides which one stays")
    if holders:
        key, rec = holders[0], recs[holders[0]]
        if rec.get("branch") and rec["branch"] != branch:
            raise Refused(f"PR #{pr} is {key}'s, on {rec['branch']}, not {branch}: check --pr")
        for other in (find(recs, issue=issue), find(recs, branch=branch)):
            if other and other != key:
                raise Refused(f"issue #{issue} or {branch} is already held by {other}")
        return key, "takeover"
    key = rules.key_for_issue(issue)
    if key in recs:
        closed = (recs[key].get("closed") or {}).get("outcome")
        raise Refused(f"issue #{issue} already has the item {key}"
                      + (f" (closed: {closed}; a re-claim needs a new key - a spec decision)"
                         if closed else ""))
    holder = find(recs, branch=branch, issue=issue)
    if holder:
        raise Refused(f"issue #{issue} or {branch} is already held by {holder}")
    return key, "new"


def cmd_claim(args) -> int:
    issue, pr = args.issue, args.pr
    if args.check:
        if args.no_check:
            raise Usage("--check and --no-check exclude each other")
        claim_check(issue, pr)
        print(f"issue #{issue} can be claimed")
        return 0
    if not args.branch or not args.worktree:
        raise Usage("a claim needs --branch and --worktree (or --check alone)")
    worktree = str(Path(args.worktree).expanduser().resolve())
    if not Path(worktree).is_dir():
        raise Refused(f"the worktree {worktree} does not exist")
    _claim_target(DryTx(), issue, pr, args.branch)  # refuse before GitHub is read
    facts = {"title": None, "body_sha256": None}
    if not args.no_check:
        facts = claim_check(issue, pr, branch=args.branch)
    else:
        snap = DryTx().read("snapshot", {}) or {}
        for entry in snap.get("issues") or []:
            if isinstance(entry, dict) and entry.get("number") == issue:
                facts = {"title": entry.get("title"), "body_sha256": entry.get("body_sha256")}
    at = iso()
    with state.transaction("work:claim", issue=issue) as tx:
        key, how = _claim_target(tx, issue, pr, args.branch)
        if how == "new":
            rec = new_record(key, created_by="humano", now=at, issue=issue, issues=[issue],
                             title=facts["title"], branch=args.branch, worktree=worktree,
                             node="claimed")
            if facts["body_sha256"]:
                rec["issue_bodies"] = {str(issue): facts["body_sha256"]}
            if pr is not None:
                rec["pr"], rec["pr_known_since"] = pr, at
            tx.write(f"work/{key}", rec, "work:claim", item=key, issue=issue, pr=pr)
        else:
            rec = _need(tx, key)
            before = _canonical(rec)
            rec["issue"] = issue
            rec["issues"] = sorted({*(rec.get("issues") or []), issue})
            if facts["body_sha256"] and str(issue) not in (rec.get("issue_bodies") or {}):
                rec["issue_bodies"] = {**(rec.get("issue_bodies") or {}),
                                       str(issue): facts["body_sha256"]}
            if rec.get("node") == "waiting" and int(rec.get("visit") or 0) == 0 \
                    and not rec.get("results") and rec.get("round") is None:
                # the draft PR adopt saw first: the item is the claim's, and its lane is the
                # new-issue lane (claimed -> brief -> implement)
                rec.update(node="claimed", visit=1, node_since=at)
            if _canonical(rec) != before:
                tx.write(f"work/{key}", rec, "work:claim", item=key, issue=issue, pr=pr,
                         takeover=True)
        sel = tx.read("selection")
        if isinstance(sel, dict) and sel.get("consumed_at") is None:
            picked = (sel.get("pick") or {}).get("issue")
            sel.update(consumed_at=at, consumed_by="humano",
                       consumed_note=f"claimed #{issue} as {key}"
                       + ("" if picked == issue else f" (the selection picked #{picked})"))
            tx.write("selection", sel, "work:claim:selection", item=key)
        queue = tx.read("queue", []) or []
        base = rules.manual_task_id("claim", f"issue-{issue}", None, 0)  # man-claim-issue-<N>-none-v0
        claim_tasks = [t for t in _open_tasks(queue, "manual")
                       if (t.get("node") == "claim" and t.get("subject") == f"issue-{issue}")
                       or str(t.get("id") or "") == base
                       or str(t.get("id") or "").startswith(base + "-r")]
        _close_tasks(tx, claim_tasks, "done", f"claimed as {key}", "work:claim:task", item=key)
    print(f"claimed issue #{issue} as {key} ({args.branch}, {worktree})"
          + (" - the item adopt made for PR #%d" % pr if how == "takeover" else ""))
    return 0


def _supersede_manual(tx, key: str, note: str) -> tuple[list[str], list[str]]:
    """RN-3: the item's `new` manual tasks can never be recorded once a human moved or resumed
    it, and an open one fills MANUAL_SLOTS for every item: dismissed with the note, as the
    runner's supersede (§6.9 step 3) would. REG-4: a `taken` one is a human's, mid-work - it is
    left open and named. W:manual is the runner's (§1.4): left as it is (the runner closes a task
    through it only while the task is open). Returns (dismissed ids, ids left open)."""
    mine = _open_tasks(tx.read("queue", []) or [], "manual", subject=key)
    left = sorted(t.get("id") for t in mine if t.get("status") != "new")
    return (_close_tasks(tx, [t for t in mine if t.get("status") == "new"], "dismissed", note,
                         "work:supersede", item=key), left)


def _left_open(left: list[str]) -> str:
    return "".join(f"\ntask {tid} is taken by a human: left open" for tid in left)


def vouchable(head, fork_head) -> bool:
    """M-2, QA-I-06: the one rule for vouching for a fork head (W:fork_expect) from a read - the
    worktree's measured head IS that head, so the worktree contains it and a --force-with-lease
    on it loses nothing. work.py vouch and adopt both ask it; someone else's push the worktree
    lacks is never vouched for (C-1)."""
    return bool(head) and head == fork_head


def _vouch_refusal(key: str, rec: dict) -> None:
    """What vouch refuses before it reads anything: no branch (NR-13: a fact, exit 1), and an
    open round (NR-4, the orchestrator's ruling: syncing with the fork mid-round either pushes
    ungated code or drops the round's fix)."""
    if not rec.get("branch"):
        raise Refused(f"{key} has no branch: nothing on the fork to vouch for")
    rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
    if rnd and rnd.get("closed_at") is None:
        raise Refused(f"{key}: a round is open (round {rnd.get('n')}): abandon it with "
                      f"bin/work.py move {key} --node waiting --why T first (its tasks go back "
                      "to the queue), then sync the worktree with the fork and vouch")


def cmd_vouch(args) -> int:
    """M-2: fork_expect := the fork head, only when the worktree IS the fork head - the human
    synced it and accepts the fork's content, so a lease on it can lose nothing. Its own read
    also sets fork_head / fork_head_at (v2.3); a human decision only, never an advance (C-1)."""
    view = DryTx()
    rec = _need(view, args.key)
    _vouch_refusal(args.key, rec)
    why = busy(args.key, rec, slot_docs(view), pending(view, args.key))
    if why:
        raise Refused(f"{args.key} is busy ({why}): vouch once it is free")
    m = git_measure(rec.get("worktree"), branch=rec.get("branch"))
    if m is None:
        raise CouldNotCheck(f"git could not read the worktree {rec.get('worktree')}")
    if m["head"] is None:
        raise Refused(f"the worktree {rec.get('worktree')} is missing")
    if m.get("on_branch") is False:
        raise Refused(f"the worktree is not on {rec.get('branch')}: check it out first")
    read_at = iso()  # captured before the read: a later observation wins (monotonic, §1.4)
    fork_head, fork_read = fork_measure(rec.get("worktree"), rec.get("branch"))
    if not fork_read:
        raise CouldNotCheck("the fork could not be read (git ls-remote): try again")
    if fork_head is None:
        raise Refused(f"{rec.get('branch')} is not on the fork: nothing to vouch for")
    if not vouchable(m["head"], fork_head):
        raise Refused(f"the worktree is at {m['head'][:7]}, the fork at {fork_head[:7]}: make them "
                      "equal first (pull, or push what is yours), then vouch")
    with state.transaction("work:vouch", item=args.key) as tx:
        now_rec = _need(tx, args.key)
        if (now_rec.get("worktree"), now_rec.get("branch")) != (rec.get("worktree"),
                                                              rec.get("branch")):
            raise Refused(f"{args.key} changed meanwhile: look again")
        _vouch_refusal(args.key, now_rec)
        why = busy(args.key, now_rec, slot_docs(tx), pending(tx, args.key))
        if why:
            raise Refused(f"{args.key} is busy ({why}): vouch once it is free")
        seen, seen_at = now_rec.get("fork_head"), now_rec.get("fork_head_at")
        if seen != fork_head and isinstance(seen_at, str) and seen_at > read_at:
            raise Refused(f"the fork was read again meanwhile ({seen_at}: "
                          f"{str(seen)[:7] if seen else 'absent'}): look again")
        if now_rec.get("fork_expect") == fork_head and seen == fork_head:
            print(f"{args.key}: the loop already vouches for {fork_head[:7]}")
            return 0
        was = now_rec.get("fork_expect")
        now_rec["fork_expect"] = fork_head
        if seen != fork_head:
            now_rec["fork_head"], now_rec["fork_head_at"] = fork_head, read_at
        tx.write(f"work/{args.key}", now_rec, "work:vouch", item=args.key, fork_expect=fork_head,
                 was=was)
    print(f"{args.key}: the loop vouches for the fork head {fork_head[:7]} (it was "
          f"{str(was)[:7] if was else 'none'})")
    return 0


def cmd_park(args) -> int:
    with state.transaction("work:park", item=args.key) as tx:
        rec = _need(tx, args.key)
        before = (rec.get("parked") or {}).get("reason")
        rec["parked"] = {"reason": "humano", "node": None, "since": iso(), "wake_on": "human",
                         "task": None, "detail": args.reason}
        tx.write(f"work/{args.key}", rec, "work:park", item=args.key, why=args.reason)
    print(f"{args.key} parked" + (f" (it was parked: {before})" if before else ""))
    return 0


def cmd_resume(args) -> int:
    if bool(args.key) == bool(args.node):
        raise Usage("resume <key> | resume --node <id>")
    superseded: list = []
    left: list = []
    with state.transaction("work:resume", item=args.key, node=args.node) as tx:
        if args.key:
            rec = _need(tx, args.key)
            base = int(((rec.get("round") or {}) if isinstance(rec.get("round"), dict) else {})
                       .get("n") or 0)
            # note 5 (v2.2): stall_visit cleared and the stall clock restarted (stall_from), so a
            # stall whose cause survives the resume escalates again after STALL_AFTER_S
            rec.update(parked=None, rondas={}, rounds_base=base, stall_visit=None,
                       stall_from=iso())
            note = f"superseded: resumed by humano (v{rec.get('visit') or 0})"
            superseded, left = _supersede_manual(tx, args.key, note)
            tx.write(f"work/{args.key}", rec, "work:resume", item=args.key, rounds_base=base,
                     superseded=superseded)
            drop_attempt = lambda k: k.endswith(f":{args.key}")  # noqa: E731
            drop_backoff = lambda k: k.startswith("node:") and k.endswith(f":{args.key}")  # noqa: E731
            questions = _open_tasks(tx.read("queue", []), "question", subject=args.key)
        else:
            drop_attempt = lambda k: k == f"{args.node}:-"  # noqa: E731
            drop_backoff = lambda k: k == f"node:{args.node}:-"  # noqa: E731
            questions = [t for t in _open_tasks(tx.read("queue", []), "question", node=args.node)
                         if t.get("subject") in (None, "-")]
        for name, drop in (("attempts", drop_attempt), ("backoff", drop_backoff)):
            tx.update(name, lambda d, drop=drop: {k: v for k, v in (d or {}).items()
                                                  if not drop(k)}
                      if isinstance(d, dict) else d, f"work:resume:{name}", {})
        closed = _close_tasks(tx, questions, "done", "resumed by humano", "work:resume:task",
                              item=args.key, node=args.node)
    print(f"resumed {args.key or 'node ' + args.node}"
          + (f"; closed {', '.join(closed)}" if closed else "")
          + (f"; superseded {', '.join(superseded)}" if superseded else "") + _left_open(left))
    return 0


def _known_nodes() -> set[str]:
    nodes = set(ITEM_NODES)
    try:
        graph = json.loads((state.root() / "workflow.json").read_text(encoding="utf-8"))
        nodes |= {n["id"] for n in graph.get("nodos") or [] if isinstance(n, dict) and n.get("id")}
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return nodes


def _abandon_round(tx, key: str, rnd: dict, why: str) -> list[str]:
    """NR-4: an item a human moves back to `waiting` leaves its open round. The round is closed as
    abandoned (W:round.closed_at, W:round.abandoned) and the tasks the item still holds go back to
    the queue as `new` - never closed as fixed: no reply, no done, no fix dropped silently.
    Returns the released task ids."""
    at = iso()
    note = f"round {rnd.get('n')} abandoned: {why} (bin/work.py move {key} --node waiting)"
    ids, released = set(rnd.get("tasks") or []), []

    def fn(queue):
        if not isinstance(queue, list):
            raise CouldNotCheck("state/queue.json is not a list of tasks")
        for task in queue:
            if isinstance(task, dict) and task.get("id") in ids and task.get("status") == "taken" \
                    and task.get("taken_by") == key:
                task.update(status="new", taken_by=None, taken_at=None, note=note)
                released.append(task["id"])
        return queue if released else state.UNCHANGED

    tx.update("queue", fn, "work:abandon-round", [], item=key, round=rnd.get("n"))
    rnd["closed_at"] = at
    rnd["abandoned"] = {"at": at, "by": "humano", "why": why}
    return sorted(released)


def cmd_move(args) -> int:
    if args.node not in _known_nodes():
        raise Refused(f"{args.node!r} is not a node of the graph")
    with state.transaction("work:move", item=args.key) as tx:
        rec = _need(tx, args.key)
        why_busy = busy(args.key, rec, slot_docs(tx), pending(tx, args.key))  # OB-4, B5
        if why_busy:
            raise Refused(f"{args.key} is busy: {why_busy}")
        visit = int(rec.get("visit") or 0)
        if args.visit is not None and args.visit != visit:
            raise Refused(f"{args.key} is at visit {visit}, not {args.visit}: look again")
        superseded, left = _supersede_manual(tx, args.key, f"superseded: moved to {args.node} "
                                                           f"v{visit + 1}")
        rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
        released = None
        if args.node == "waiting" and rnd and rnd.get("closed_at") is None:
            released = _abandon_round(tx, args.key, rnd, args.why)
        rec.update(node=args.node, visit=visit + 1, node_since=iso(), parked=None)
        tx.write(f"work/{args.key}", rec, "work:move", item=args.key, node=args.node,
                 visit=visit + 1, why=args.why, superseded=superseded,
                 abandoned_round=(rnd or {}).get("n") if released is not None else None)
    print(f"{args.key} moved to {args.node} (visit {visit + 1})"
          + (f"; round {rnd.get('n')} abandoned, back in the queue: "
             f"{', '.join(released) or 'nothing'}" if released is not None else "")
          + (f"; superseded {', '.join(superseded)}" if superseded else "") + _left_open(left))
    return 0


def cmd_close(args) -> int:
    if not args.abandon:
        raise Usage("close needs --abandon (merged and closed PRs are closed by the loop)")
    with state.transaction("work:close", item=args.key) as tx:
        rec = _need(tx, args.key, open_only=False)
        if rec.get("closed"):
            raise Refused(f"{args.key} is already closed ({rec['closed'].get('outcome')})")
        done = close_item(tx, args.key, "abandoned", "humano", args.note)
    print(f"{args.key} abandoned" + (f"; released {', '.join(done['released'])}"
                                     if done["released"] else "")
          + (f"; dismissed {', '.join(done['dismissed'])}" if done["dismissed"] else ""))
    print("nothing was deleted: the worktree, the branch and targets/ are a human's to remove")
    return 0


def cmd_migrate(args) -> int:
    slots_max = int(policy_value("SLOTS"))
    prs = state.read("prs", {}) or {}
    ours = [p for p in prs.values() if isinstance(p, dict) and p.get("ours") and p.get("head")]
    prs_by_head = {p["head"]: int(p["number"]) for p in ours if p.get("number") is not None}
    report: list[str] = []
    if args.dry_run:
        names = migrate_v1(DryTx(), slots_max, prs_by_head, report=report)
    else:
        with state.transaction("migrate") as tx:
            names = migrate_v1(tx, slots_max, prs_by_head, report=report)
    for line in report:
        print(f"warning: {line}")
    if not names:
        print("no v1 slot file: nothing to migrate")
    for name in names:
        print(("would write " if args.dry_run else "wrote ") + name)
    if args.dry_run:
        print("dry run: nothing written")
    return 0


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="work.py", description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__[__doc__.index("USAGE"):])
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("list")
    p.add_argument("--json", action="store_true")
    p.add_argument("--all", action="store_true")
    p = sub.add_parser("show")
    p.add_argument("key")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("record")
    p.add_argument("key")
    p.add_argument("node")
    p.add_argument("--status", required=True, choices=STATUSES)
    p.add_argument("--verdict", choices=("green", "red"))
    p.add_argument("--task", action="append", default=[])
    p.add_argument("--note")
    p.add_argument("--sha")
    p = sub.add_parser("answer")
    p.add_argument("key")
    p.add_argument("--text", required=True)
    p = sub.add_parser("ack-body")
    p.add_argument("key")
    p = sub.add_parser("claim")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--branch")
    p.add_argument("--worktree")
    p.add_argument("--pr", type=int)
    p.add_argument("--check", action="store_true")
    p.add_argument("--no-check", action="store_true")
    p = sub.add_parser("vouch")
    p.add_argument("key")
    p = sub.add_parser("park")
    p.add_argument("key")
    p.add_argument("--reason", required=True)
    p = sub.add_parser("resume")
    p.add_argument("key", nargs="?")
    p.add_argument("--node")
    p = sub.add_parser("move")
    p.add_argument("key")
    p.add_argument("--node", required=True)
    p.add_argument("--why", required=True)
    p.add_argument("--visit", type=int)
    p = sub.add_parser("close")
    p.add_argument("key")
    p.add_argument("--abandon", action="store_true")
    p.add_argument("--note", required=True)
    p = sub.add_parser("migrate")
    p.add_argument("--dry-run", action="store_true")
    return ap


COMMANDS = {"list": cmd_list, "show": cmd_show, "record": cmd_record, "answer": cmd_answer,
            "ack-body": cmd_ack_body, "claim": cmd_claim, "vouch": cmd_vouch, "park": cmd_park,
            "resume": cmd_resume,
            "move": cmd_move, "close": cmd_close, "migrate": cmd_migrate}


def main(argv: list[str]) -> int:
    ap = _parser()
    args = ap.parse_args(argv)  # a usage error exits 2, --help exits 0
    if not args.cmd:
        ap.print_usage(sys.stderr)
        return 2
    if getattr(args, "key", None) and not rules.valid_key(args.key):
        print(f"work: {args.key!r} is not a work item key", file=sys.stderr)
        return 2
    try:
        return COMMANDS[args.cmd](args)
    except Usage as exc:
        print(f"work: {exc}", file=sys.stderr)
        return 2
    except Refused as exc:
        print(f"work: {exc}", file=sys.stderr)
        return 1
    except CouldNotCheck as exc:
        print(f"work: could not check: {exc}", file=sys.stderr)
        return 6


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
