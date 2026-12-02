#!/usr/bin/env python3
"""adopt.py - classify the work that already exists, so nothing is started twice.

WHY: on 2026-12-01 the machine held 12 worktrees, 9 of our open pull requests and two branches
with commits and no pull request at all. Before a selector picks an issue, the loop must know
which issues are already held, by whom, and which files two pieces of work both touch: starting a
second piece on top of the first is the one failure that costs a whole review round.

WHAT: reads one GitHub snapshot (docs/contracts.md §6) and one git read (bin/gitfacts.py, which
fetches the base first), plus the human's deps.json, and gives every open issue exactly one
verdict:

  taken         one of our open PRs closes it, or a fix/<n>-* branch exists
  maintainer    the maintainer has an open PR closing it (his work: never ours)
  blocked       a number in deps.json's blocked_by is still open
  not-work      deps.json says it is not work (an upstream ask, an issue he cannot close)
  needs-design  deps.json says it needs another design first
  needs-triage  no `accepted` label: the maintainer decides first (#353/#389)
  free          none of the above, and labelled `accepted`

and every open PR `ours`/`holds`/`stale`/`collision`/`files`/`open_findings`, every worktree its
issue/state/sha_pushed/behind, and `contested`: each file that two or more units of work touch.

**`claim.kind`** is `draft-pr` whenever one of our open pull requests holds the issue, draft or
ready: the contract's enum (`none|draft-pr|branch|maintainer`) has no other value for a pull
request, and the claim mode is `draft-pr` (§8). `branch` means a branch with no PR at all.

**The human's rulings come first.** deps.json is tracked and edited by a person, so `not_work`,
`needs_design` and `maintainer` are decided before any detection. The brief's table lists `taken`
first; on the real data the two orders disagree on exactly one issue, #261, which the fork still
carries the merged branch `fix/261-285-runner-box` for - a detection would call it taken forever.
A ruling is a decision, a leftover branch is a fact about the past (reports/m4-adopt-report.md).

**v2: work items, not slots** (docs/loop-v2.md §1.7, §7.3). Every open PR of ours is one work
record, state/work/<key>.json (found by its pr, else by its branch, else created `pr-<n>` at
`waiting`); a fix/<n>-* branch with commits, no PR and its issue open becomes `issue-<n>` at
`claimed`, parked for a human. adopt creates those records and refreshes their FACTS only (issues,
title, worktree, the fork head it read with `fork_read: true` (QA-I-40) - and `fork_expect` from
it while that is still null, B3, only when the worktree's measured head IS that fork head
(QA-I-06, work.vouchable: someone else's push the worktree lacks is a human's to vouch for) -
the heads gitfacts measured, with `on_branch`; `issue_bodies` at creation only); it never writes
the runner's fields (node, visit, parked, round, results, verdicts) after the creation, with one
exception (QA-I-05): an item at `claimed`, parked as an adopted branch or without a PR (and not a
claim's draft), whose open PR of ours adopt finds later enters the PR lane - `waiting`, the next
visit, unparked, one `adopt:pr-lane` history line; when adopt cannot tell which PR is its (two
of them, or one on another branch) it opens ONE question task instead and moves nothing. adopt
never keeps a "live" state (F21, F48), and writes slots/* only through the one-time migration of
the v1 slot files (bin/work.py migrate_v1: archived, never deleted; an unreadable one is left
and reported, M-10), which runs first, in the same transaction.
issues[] gain `work` (the open item holding it), `reads` (that item's node, "free" without one:
F49) and `manifest_bytes` (the item's positive delta in budget.json: F71; null - unknown,
never 0 - when the gate could not measure the merge-base); prs[] gain
`state: "open"` (F19), `work` and a `gate` derived from the item's fast verdict for the PR head's
tree.

**Watermarks** (F11): the versions of the snapshot and deps.json are captured BEFORE they are
read and recorded with `state.mark("adopt")` at the end of every successful run, even when
nothing else changed - that is how the engine knows adopt has seen this snapshot. One transaction
holds the reads it rewrites and every write (F34); git runs before it, never under the lock (M15).
A second run on the same inputs writes nothing but its mark. A collision is a finding, not a
failure: exit 0.

USAGE
  python3 bin/adopt.py                       # classify, write state, print
  python3 bin/adopt.py --dry-run             # classify and print, write nothing (no mark either)
  python3 bin/adopt.py --json                # the same classification as JSON
  python3 bin/adopt.py --snapshot F --gitfacts F --deps F    # fixtures (offline tests): no fetch

EXIT CODES
  0 ok (collisions, staleness and contested files are findings inside the output)
  1 deps.json is unreadable or not the shape below
  2 usage
  6 could not check: no snapshot, or the git read (or the base fetch) failed, or the state could
    not be read or written (docs/contracts.md §4)

deps.json (ORCH_DIR/deps.json, the file the engine versions)
  {"blocked_by": {"297": [299], "300": [297]},
   "not_work": {"301": "why"}, "needs_design": {"261": "why"}, "maintainer": {"125": "why"}}
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import rules  # noqa: E402  item keys (docs/loop-v2.md §3.2)
import state  # noqa: E402  the one writer of state/ (docs/contracts.md §5)
import work  # noqa: E402  work records, their measurements, the v1 migration

FIX_BRANCH = re.compile(r"^fix/(\d+)-")
CLOSING = re.compile(r"(closes|fixes|part of|refs)\s+#(\d+)", re.I)
VERDICTS = ("taken", "maintainer", "blocked", "not-work", "needs-design", "needs-triage",
            "free")
DEP_KEYS = ("blocked_by", "not_work", "needs_design", "maintainer")
USAGE = ("usage: adopt.py [--snapshot FILE] [--gitfacts FILE] [--deps FILE] [--dry-run] [--json]")


class CouldNotCheck(Exception):
    """Exit 6: the read did not happen, so there is no answer - not a red, not a green."""


class BadDeps(Exception):
    """Exit 1: the human's deps.json is broken, and that is actionable."""


# --------------------------------------------------------------------------- inputs

def load_json(path: Path, what: str) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CouldNotCheck(f"{what} is missing: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise CouldNotCheck(f"{what} cannot be read: {path}: {exc}") from exc


def load_deps(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BadDeps(f"deps file is missing: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise BadDeps(f"deps file cannot be read: {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise BadDeps("deps.json must be an object")
    unknown = set(raw) - set(DEP_KEYS)
    if unknown:
        raise BadDeps(f"deps.json has unknown keys: {sorted(unknown)}")
    deps: dict = {}
    for key in DEP_KEYS:
        value = raw.get(key) or {}
        if not isinstance(value, dict):
            raise BadDeps(f"deps.json '{key}' must be an object")
        try:
            deps[key] = {int(n): v for n, v in value.items()}
        except (TypeError, ValueError) as exc:
            raise BadDeps(f"deps.json '{key}' keys must be issue numbers") from exc
    for n, blockers in deps["blocked_by"].items():
        if not isinstance(blockers, list):
            raise BadDeps(f"blocked_by '{n}' must be a list of issue numbers")
        try:
            deps["blocked_by"][n] = [int(b) for b in blockers]
        except (TypeError, ValueError) as exc:
            raise BadDeps(f"blocked_by '{n}' must be a list of issue numbers") from exc
    return deps


def run_gitfacts() -> dict:
    """The real git read, as a child process, base fetched first (F38): a failure is exit 6,
    never an empty repo. It runs before the state transaction: no git under the lock (M15)."""
    try:
        res = subprocess.run([sys.executable, str(HERE / "gitfacts.py"), "--compact", "--fetch"],
                             capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired as exc:  # OB-9: a read that did not answer is 6, never 1
        raise CouldNotCheck(f"gitfacts.py did not answer within {exc.timeout}s") from exc
    except OSError as exc:
        raise CouldNotCheck(f"gitfacts.py could not run: {exc}") from exc
    try:
        facts = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise CouldNotCheck(f"gitfacts.py exited {res.returncode} and printed no JSON: "
                            f"{res.stderr.strip()[:400] or exc}") from exc
    if res.returncode != 0:
        raise CouldNotCheck(f"gitfacts.py exited {res.returncode}: "
                            + ("; ".join(facts.get("errors") or []) or res.stderr.strip()[:400]))
    return facts


def watermarks(snapshot_path: Path, deps_path: Path) -> dict:
    """F11: the versions of what this run consumes, captured BEFORE the reads (§1.5). The default
    paths are the ones the engine versions; a fixture path is versioned from its own bytes, so
    the mark never claims an input that was not read."""
    seen = state.inputs("adopt")
    if snapshot_path != state.root() / "state" / "snapshot.json":
        seen["snapshot"] = state.version_of("snapshot", _bytes(snapshot_path))
    if deps_path != state.root() / "deps.json":
        seen["deps"] = state.version_of("deps", _bytes(deps_path))
    return seen


def _bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def body_sha(issue: dict) -> str:
    if issue.get("body_sha256"):
        return str(issue["body_sha256"])
    return hashlib.sha256(str(issue.get("body") or "").encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- classification

def fork_owner() -> str:
    return (os.environ.get("FORK_REPO") or "vdirienzo/solidcraft-woodwork").split("/")[0]


def closing_issues(pr: dict) -> list[int]:
    found = set(int(m.group(2)) for m in CLOSING.finditer(str(pr.get("body") or "")))
    found |= {int(n) for n in pr.get("closing_issues") or []}
    return sorted(found)


def branch_files(facts: dict, branch: str | None) -> list[str]:
    if not branch:
        return []
    return list((facts.get("branches") or {}).get(branch, {}).get("files") or [])


def issues_open(snapshot: dict) -> dict[int, dict]:
    return {int(i["number"]): i for i in snapshot.get("issues") or []}


def open_prs(snapshot: dict) -> dict[int, dict]:
    return {int(p["number"]): p for p in snapshot.get("prs") or []}


def queue_findings(queue) -> dict[int, int]:
    """Open findings per PR from the triage queue (docs/contracts.md §5)."""
    counts: dict[int, int] = {}
    for task in queue if isinstance(queue, list) else []:
        if isinstance(task, dict) and task.get("pr") and task.get("status") in ("new", "taken"):
            pr = int(task["pr"])
            counts[pr] = counts.get(pr, 0) + 1
    return counts


def branch_index(facts: dict) -> dict[str, dict]:
    """Every fix/<n>-* branch that exists in the fork or as a local worktree."""
    out = {}
    for name, info in (facts.get("branches") or {}).items():
        if FIX_BRANCH.match(name) and (info.get("local") or info.get("pushed")):
            out[name] = info
    return out


def accepted(issue: dict) -> bool:
    """The upstream contract (#353/#389, AGENTS.md/CONTRIBUTING.md/woodwork-contributing): only
    an issue the maintainer labelled `accepted` may start - he decides first."""
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name.lower() == "accepted":
            return True
    return False


def classify(snapshot: dict, facts: dict, deps: dict, queue=None) -> dict:
    """The v1 classification: one verdict per open issue, the PRs, the worktrees, the contested
    files. Pure: the v2 fields of work items come from annotate()."""
    owner = fork_owner()
    open_issue = issues_open(snapshot)
    prs = open_prs(snapshot)
    branches = branch_index(facts)
    findings = queue_findings(queue)

    ours = {n: p for n, p in prs.items() if (p.get("author") or "") == owner}
    held_by_ours: dict[int, list[int]] = {}
    held_by_theirs: dict[int, list[int]] = {}
    for n, p in prs.items():
        for issue in closing_issues(p):
            (held_by_ours if n in ours else held_by_theirs).setdefault(issue, []).append(n)
    branches_of: dict[int, list[str]] = {}
    for name in branches:
        branches_of.setdefault(int(FIX_BRANCH.match(name).group(1)), []).append(name)

    issues_out: dict[str, dict] = {}
    pr_files_by_issue: dict[int, set[str]] = {}
    for issue_n, holders in list(held_by_ours.items()) + list(held_by_theirs.items()):
        for pr in holders:
            pr_files_by_issue.setdefault(issue_n, set()).update(prs[pr].get("files") or [])

    for n, issue in sorted(open_issue.items()):
        verdict, claim, held = None, {"kind": "none", "pr": None, "branch": None}, None
        if n in deps["maintainer"]:
            verdict, claim["kind"] = "maintainer", "maintainer"
            claim["pr"] = (held_by_theirs.get(n) or [None])[0]
            claim["branch"] = prs[claim["pr"]]["head"] if claim["pr"] in prs else None
        elif n in deps["not_work"]:
            verdict = "not-work"
        elif n in deps["needs_design"]:
            verdict = "needs-design"
        elif n in held_by_ours:
            verdict, claim["kind"] = "taken", "draft-pr"
            claim["pr"] = held_by_ours[n][0]
            claim["branch"] = prs[claim["pr"]]["head"]
            held = "waiting"
        elif n in held_by_theirs:
            verdict, claim["kind"] = "maintainer", "maintainer"
            claim["pr"] = held_by_theirs[n][0]
            claim["branch"] = prs[claim["pr"]]["head"]
        elif branches_of.get(n):
            verdict, claim["kind"] = "taken", "branch"
            claim["branch"] = sorted(branches_of[n])[0]
        else:
            blockers = [b for b in deps["blocked_by"].get(n, []) if b in open_issue]
            if blockers:
                verdict = "blocked"
            elif not accepted(issue):
                verdict = "needs-triage"
            else:
                verdict = "free"

        files = set(pr_files_by_issue.get(n, set()))
        if claim["branch"] and claim["kind"] == "branch":
            files |= set(branch_files(facts, claim["branch"]))
        issues_out[str(n)] = {
            "number": n,
            "title": issue.get("title") or "",
            "labels": list(issue.get("labels") or []),
            "state": issue.get("state") or "open",
            "body_sha256": body_sha(issue),
            "updated_at": issue.get("updated_at"),
            "files": sorted(files),
            "blocked_by": [b for b in deps["blocked_by"].get(n, []) if b in open_issue],
            "manifest_bytes": 0,  # annotate(): the holding item's measured delta (F71)
            "claim": claim,
            "verdict": verdict,
            "reads": "free",      # annotate(): the holding item's node (F49)
            "holds": held,
            "work": None,
        }

    prs_out: dict[str, dict] = {}
    for n, pr in sorted(prs.items()):
        head = pr.get("head")
        info = (facts.get("branches") or {}).get(head) or {}
        sha = pr.get("sha") or info.get("head")
        worktree = info.get("worktree")
        pushed = info.get("pushed")
        collision = bool(worktree and pushed and info.get("head") != pushed)
        prs_out[str(n)] = {
            "number": n,
            "title": pr.get("title") or "",
            "author": pr.get("author") or "",
            "head": head,
            "base": pr.get("base") or "",
            "draft": bool(pr.get("draft")),
            "sha": sha,
            "pushed_at": pr.get("pushed_at") or pr.get("updated_at"),
            "files": sorted(pr.get("files") or branch_files(facts, head)),
            "closing_issues": closing_issues(pr),
            "ours": n in ours,
            "open_findings": findings.get(n, 0),
            "gate": {"verdict": "unknown", "sha": sha},  # annotate(): from the item's verdict
            "holds": closing_issues(pr),
            "stale": info.get("stale"),
            "collision": collision,
            "behind": info.get("behind"),
            "local": bool(worktree),
            "state": "open",  # every entry is an open PR; one that leaves is close's (F19)
            "work": None,
        }

    published_heads = {pr.get("head") for pr in prs.values()}
    # The snapshot holds OPEN issues and OPEN pull requests only. A branch whose issue left that
    # set had its pull request merged (2026-12-01: #360 merged and `fix/359-...` still read like
    # work in flight, because the squash rewrote its commits and `ahead` stayed > 0).
    open_numbers = {str(n) for n in open_issue}
    worktrees_out = []
    for w in facts.get("worktrees") or []:
        info = (facts.get("branches") or {}).get(w.get("branch") or "") or {}
        pushed = info.get("pushed")
        collision = bool(w.get("branch") and pushed and w.get("head") != pushed)
        if collision:
            wt_state = "collision"
        elif w.get("branch") in published_heads:
            wt_state = "published"
        elif w.get("issue") is not None and str(w["issue"]) not in open_numbers:
            wt_state = "merged"
        elif w.get("branch") and (info.get("ahead") or 0) > 0:
            wt_state = "orphan"
        else:
            wt_state = "idle"
        worktrees_out.append({
            "path": w.get("path"),
            "branch": w.get("branch"),
            "issue": w.get("issue"),
            "head": w.get("head"),
            "sha_pushed": pushed,
            "behind": info.get("behind"),
            "state": wt_state,
            "dirty": w.get("dirty"),
            "dirty_files": w.get("dirty_files"),
        })
    worktrees_out.sort(key=lambda w: (w["branch"] or "~", w["path"] or ""))

    warnings = []
    for w in worktrees_out:
        if w["dirty"]:
            warnings.append(f"{w['branch'] or w['path']}: {w['dirty_files']} path(s) uncommitted - "
                            f"do not start this work again")
        if w["state"] == "collision":
            warnings.append(f"{w['branch']}: the worktree head {str(w['head'])[:7]} is not the "
                            f"fork's {str(w['sha_pushed'])[:7]} - another writer may be on it (§7.5)")
        if w["state"] == "orphan" and not w["sha_pushed"]:
            warnings.append(f"{w['branch']}: commits, no open PR, never pushed")

    contested = build_contested(prs, worktrees_out, facts, published_heads)

    counts = {
        "issues": len(issues_out),
        "prs": len(prs_out),
        "ours": len(ours),
        "worktrees": len(worktrees_out),
        "branches": len(facts.get("branches") or {}),
        "contested": len(contested),
    }
    return {
        "schema": 1,
        "snapshot": {"fetched_at": snapshot.get("fetched_at"),
                     "counts": snapshot.get("counts") or {}},
        "git": {"repo": facts.get("repo"), "base": facts.get("base"),
                "errors": facts.get("errors") or []},
        "counts": counts,
        "issues": issues_out,
        "prs": prs_out,
        "worktrees": worktrees_out,
        "contested": contested,
        "warnings": warnings,
    }


def build_contested(prs: dict, worktrees: list, facts: dict, published_heads: set) -> dict:
    """Each file two or more units of work touch: open PRs, and worktree branches with no PR."""
    branches = facts.get("branches") or {}
    units: list[tuple[str, list[str]]] = []
    for n, pr in sorted(prs.items()):
        files = list(pr.get("files") or branch_files(facts, pr.get("head")))
        if files:
            units.append((f"#{n}", sorted(set(files))))
    for w in worktrees:
        branch = w.get("branch")
        if not branch or branch in published_heads:
            continue
        files = list(branches.get(branch, {}).get("files") or [])
        if files:
            units.append((branch, sorted(set(files))))

    seen: dict[str, dict] = {}
    for unit, files in units:
        for path in files:
            entry = seen.setdefault(path, {"by": [], "prs": [], "branches": []})
            if unit.startswith("#"):
                entry["prs"].append(int(unit[1:]))
            else:
                entry["branches"].append(unit)
    out = {}
    for path, entry in sorted(seen.items()):
        if len(entry["prs"]) + len(entry["branches"]) < 2:
            continue
        out[path] = {"by": [f"#{n}" for n in sorted(entry["prs"])] + sorted(entry["branches"]),
                     "prs": sorted(entry["prs"]), "branches": sorted(entry["branches"])}
    return out


# --------------------------------------------------------------------------- work items (v2)

def _refresh_fork(rec: dict, observed, read_at: str) -> None:
    """fork_head is an observation of the fork (adopt's own ls-remote, never the snapshot): it is
    replaced only by a read taken after the recorded one (monotonic, §1.4), and only on change.
    adopt's read is a read (a failed one is exit 6 before anything is written): what it records,
    or confirms over publish's `fork_read: false` (a push whose read-back failed), says
    fork_read: true (QA-I-40)."""
    recorded = rec.get("fork_head_at")
    if isinstance(recorded, str) and recorded > read_at:
        return
    if rec.get("fork_head") != observed or rec.get("fork_read") is False:
        rec["fork_head"], rec["fork_head_at"], rec["fork_read"] = observed, read_at, True


def _local_head(rec: dict, facts: dict):
    """The head of the item's worktree in this git read (what measure_from_facts applies), when
    the worktree is on the item's branch; None when the read does not show it."""
    path = rec.get("worktree")
    for w in facts.get("worktrees") or [] if path else []:
        if isinstance(w, dict) and w.get("path") \
                and os.path.normpath(str(w["path"])) == os.path.normpath(str(path)):
            if rec.get("branch") and w.get("branch") != rec["branch"]:
                return None
            return w.get("head")
    return None


def _vouch(rec: dict, local, busy: bool) -> None:
    """B3: fork_expect is the fork head the loop vouches for (what --force-with-lease may name).
    adopt writes it only while it is null - at the creation of a record, or for one the migration
    created - and never refreshes it. QA-I-06 (C-1's residue): only when the worktree's measured
    head IS the fork head (work.vouchable, work.py vouch's rule) and nothing works on it; someone
    else's push the worktree lacks stays unvouched - fork_expect_known is False, a human vouches."""
    if rec.get("fork_expect") is None and rec.get("fork_head") and not busy \
            and work.vouchable(local, rec["fork_head"]):
        rec["fork_expect"] = rec["fork_head"]


def _refresh_worktree(rec: dict, branch: str | None, facts: dict) -> None:
    info = (facts.get("branches") or {}).get(branch or "")
    if info is not None:  # a branch git does not know at all leaves the record alone
        rec["worktree"] = info.get("worktree")


def _add_bodies(rec: dict, numbers, open_issue: dict) -> None:
    """issue_bodies records the body each issue had when the item was created (v2.1 §1.4: adopt
    writes them at creation only; brief and work.py ack-body/answer afterwards), so a later edit
    of the body is what issue_body_changed sees (F41). An existing key is never overwritten."""
    bodies = dict(rec.get("issue_bodies") or {})
    for n in numbers:
        if n is not None and int(n) in open_issue and str(n) not in bodies:
            bodies[str(n)] = body_sha(open_issue[int(n)])
    rec["issue_bodies"] = bodies


def reconcile_items(tx, cls: dict, snapshot: dict, facts: dict, at: str,
                    created: set | None = None) -> tuple[list, list]:
    """Create the work items adopt is the creator of, and refresh the facts of every open one.
    created: the keys this run's migration created (they get what a creation gets). Returns
    (names written, warnings). Never writes the runner's fields of an existing item."""
    owner = fork_owner()
    prs = open_prs(snapshot)
    open_issue = issues_open(snapshot)
    listing = (facts.get("fork") or {}).get("branches")
    fork_read = isinstance(listing, dict)  # a read without the fork listing read nothing of it
    fork = listing if fork_read else {}
    branches = facts.get("branches") or {}
    read_at = facts.get("read_at") or at
    fetched = snapshot.get("fetched_at")
    records = work.read_records(tx)
    before = {k: json.dumps(r, sort_keys=True) for k, r in records.items()}
    pr_before = {k: r.get("pr") for k, r in records.items()}
    new = set(created or ())  # created in this run: by the migration, or below
    warnings, refreshed = [], set()
    slots = work.slot_docs(tx)

    def observe(key: str, rec: dict, branch) -> None:
        if fork_read:
            _refresh_fork(rec, fork.get(branch), read_at)
            _vouch(rec, _local_head(rec, facts),
                   bool(work.busy(key, rec, slots, work.pending(tx, key))))

    for n, pr in sorted(prs.items()):
        if (pr.get("author") or "") != owner:
            continue
        head, closing = pr.get("head"), closing_issues(pr)
        key = work.find(records, pr=n) or work.find(records, branch=head)
        if key is None:
            key = rules.key_for_pr(n)
            if key in records:
                warnings.append(f"PR #{n} is open but its item {key} is closed or unreadable: "
                                "a human decides (bin/work.py show)")
                continue
            rec = work.new_record(key, created_by="adopt", now=at, pr=n, issues=closing,
                                  issue=closing[0] if closing else None, title=pr.get("title"),
                                  branch=head, worktree=(branches.get(head) or {}).get("worktree"),
                                  node="waiting")
            rec["pr_known_since"] = fetched
            records[key] = rec
            new.add(key)
        rec = records[key]
        if rec.get("pr") is None:
            rec["pr"] = n  # an issue item that got its PR keeps its key (§1.2)
        elif int(rec["pr"]) != n:
            warnings.append(f"{key} holds PR #{rec['pr']} but its branch {head} is PR #{n}")
            continue
        if rec.get("pr_known_since") is None:
            rec["pr_known_since"] = fetched
        rec["issues"] = sorted({*closing, *([rec["issue"]] if rec.get("issue") else [])})
        rec["title"] = pr.get("title")
        _refresh_worktree(rec, head, facts)
        if key in new:
            _add_bodies(rec, rec["issues"], open_issue)
        observe(key, rec, head)
        refreshed.add(key)

    for number, issue in sorted(cls["issues"].items(), key=lambda kv: int(kv[0])):
        claim = issue["claim"]
        if issue["verdict"] != "taken" or claim["kind"] != "branch":
            continue  # a ruling, a PR or no branch at all: not adopt's to create
        n, branch = int(number), claim["branch"]
        if not ((branches.get(branch) or {}).get("ahead") or 0) > 0:
            continue
        key = work.find(records, branch=branch) or work.find(records, issue=n)
        if key is None:
            key = rules.key_for_issue(n)
            if key in records:
                warnings.append(f"{branch} holds issue #{n} but its item {key} is closed or "
                                "unreadable: a human decides")
                continue
            records[key] = work.new_record(
                key, created_by="adopt", now=at, issue=n, issues=[n], title=issue["title"],
                branch=branch, worktree=(branches.get(branch) or {}).get("worktree"),
                node="claimed",
                parked={"reason": "adopted-branch", "node": None, "since": at, "wake_on": "human",
                        "task": None,
                        "detail": f"{branch} has commits and no pull request: a human decides "
                                  f"(bin/work.py resume {key} | bin/work.py close {key} "
                                  "--abandon)"})
            new.add(key)
        rec = records[key]
        if rec.get("pr") is None:
            rec["title"] = issue["title"]
        _refresh_worktree(rec, rec.get("branch"), facts)
        if key in new:
            _add_bodies(rec, [rec.get("issue"), *(rec.get("issues") or [])], open_issue)
        observe(key, rec, rec.get("branch"))
        refreshed.add(key)

    for key, rec in sorted(records.items()):  # every other open item: its branch's facts
        if key in refreshed or not work.is_open(rec) or not rec.get("branch"):
            continue
        _refresh_worktree(rec, rec["branch"], facts)
        observe(key, rec, rec["branch"])

    ours = {n: pr for n, pr in prs.items() if (pr.get("author") or "") == owner}
    moved = {}
    for key, rec in sorted(records.items()):  # QA-I-05: an item whose PR adopt finds later
        if key in new or not _waits_for_its_pr(rec, pr_before.get(key)) \
                or work.busy(key, rec, slots, work.pending(tx, key)):
            continue
        mine = sorted(n for n, pr in ours.items() if n == rec.get("pr")
                      or (rec.get("branch") and pr.get("head") == rec["branch"])
                      or (rec.get("issue") and int(rec["issue"]) in closing_issues(pr)))
        if not mine:
            continue
        if len(mine) == 1 and ours[mine[0]].get("head") == rec.get("branch") \
                and rec.get("pr") in (None, mine[0]):
            n = mine[0]
            if ours[n].get("draft") and not _adopted_branch(rec):
                continue  # the claim's own draft (`claim` without --pr): the issue lane goes on
            was = _take_pr(rec, n, at, fetched)
            _add_bodies(rec, rec["issues"] if isinstance(rec.get("issues"), list) else [],
                        open_issue)  # NR-6: a malformed record never crashes adopt
            _vouch(rec, _local_head(rec, facts), False)
            moved[key] = {"pr": n, "was": was}
            continue
        asked = _ask_which_pr(tx, key, rec, [(n, ours[n].get("head")) for n in mine], at)
        if asked:
            warnings.append(f"{key}: cannot tell which open PR of ours is its "
                            f"({', '.join(f'#{n}' for n in mine)}): question {asked}")

    written = []
    for key, rec in sorted(records.items()):
        if rec.get("unreadable") or json.dumps(rec, sort_keys=True) == before.get(key):
            continue
        if key in moved:
            tx.write(f"work/{key}", rec, "adopt:pr-lane", item=key, pr=moved[key]["pr"],
                     node=rec["node"], visit=rec["visit"], **moved[key]["was"])
        else:
            tx.write(f"work/{key}", rec, f"adopt:work/{key}", item=key, pr=rec.get("pr"))
        written.append(f"work/{key}")
    return written, warnings


def _adopted_branch(rec: dict) -> bool:
    return (rec.get("parked") or {}).get("reason") == "adopted-branch"


def _waits_for_its_pr(rec: dict, pr_before) -> bool:
    """QA-I-05: an open item at `claimed` that adopt parked as an adopted branch, or that has no
    PR yet (and no other park): its open PR of ours, found later, is the PR lane's to follow."""
    if not work.is_open(rec) or rec.get("node") != "claimed":
        return False
    return _adopted_branch(rec) or (pr_before is None and not rec.get("parked"))


def _take_pr(rec: dict, n: int, at: str, fetched) -> dict:
    """The item enters the PR lane at its rest node, as an open PR of ours is adopted (§1.7):
    `waiting`, the next visit (a runner's decision on the old one fails its compare-and-set), the
    park cleared. Returns what it was, for the history line."""
    was = {"was": rec.get("node"), "parked": (rec.get("parked") or {}).get("reason")}
    rec["pr"] = n
    if rec.get("pr_known_since") is None:
        rec["pr_known_since"] = fetched
    rec.update(node="waiting", visit=int(rec.get("visit") or 0) + 1, node_since=at, rondas={},
               next=None, parked=None)
    return was


def _ask_which_pr(tx, key: str, rec: dict, mine: list, at: str) -> str | None:
    """QA-I-05: adopt cannot decide safely (two PRs, or one on another branch): ONE question task
    for the item's visit (any status: a closed one is not asked again), nothing moved."""
    visit = int(rec.get("visit") or 0)
    queue = tx.read("queue", [])
    if not isinstance(queue, list):
        return None
    same = [t for t in queue if isinstance(t, dict) and t.get("kind") == "question"
            and t.get("subject") == key and t.get("node") == "adopt"]
    if any(t.get("visit") == visit for t in same):
        return None
    qid = rules.question_id(key, "adopt", visit, 1 + len(same))
    prs = ", ".join(f"#{n} ({head})" for n, head in mine)
    reason = (f"{key} holds {rec.get('branch')} at {rec.get('node')}, and open PRs of ours "
              f"point at it: {prs}. adopt cannot tell which one is its own: close the PR that is "
              f"not, or abandon the item (bin/work.py close {key} --abandon --note T), then "
              f"bin/work.py resume {key}")
    queue.append({"id": qid, "kind": "question", "node": "adopt", "subject": key, "visit": visit,
                  "n": 1 + len(same), "pr": rec.get("pr"), "issue": rec.get("issue"),
                  "path": None, "line": None, "created_at": at, "status": "new", "note": "",
                  "reason": reason[:500], "resume": f"python3 bin/work.py resume {key}"})
    tx.write("queue", queue, "adopt:question", item=key, question=qid)
    return qid


def _tree_of_pr_head(rec: dict, sha, facts: dict):
    published = rec.get("published") if isinstance(rec.get("published"), dict) else {}
    if sha and published.get("sha") == sha:
        return published.get("tree")
    if sha and rec.get("head") == sha:
        return rec.get("head_tree")
    for w in facts.get("worktrees") or []:
        if sha and w.get("head") == sha and w.get("tree"):
            return w["tree"]
    return None


def derived_gate(rec: dict | None, sha, facts: dict) -> dict:
    """prs[].gate: the item's fast verdict when it was given for the PR head's TREE (a verdict is
    per tree, D-d: the squash keeps the tree), else unknown for the PR's sha."""
    unknown = {"verdict": "unknown", "sha": sha}
    fast = ((rec or {}).get("verdicts") or {}).get("fast")
    if not isinstance(fast, dict) or fast.get("verdict") not in ("green", "red"):
        return unknown
    tree = _tree_of_pr_head(rec, sha, facts)
    if not tree or fast.get("tree") != tree:
        return unknown
    return {"verdict": fast["verdict"], "sha": sha, "tree": tree, "gated_sha": fast.get("sha"),
            "at": fast.get("at")}


def _manifest_bytes(entry):
    """F71: the positive delta the gate measured for the holding item - over the cap too (a red
    measurement is still reserved); 0 when the gate never measured it; None (unknown, never 0)
    when it measured a null delta because the merge-base could not be measured."""
    if entry is None:
        return 0
    delta = entry.get("delta") if isinstance(entry, dict) else None
    if isinstance(delta, (int, float)) and not isinstance(delta, bool):
        return max(0, int(delta))
    return None


def annotate(cls: dict, records: dict, budget, facts: dict) -> None:
    """The v2 fields of issues[] and prs[] (docs/loop-v2.md §1.3), from the work items."""
    open_items = {k: r for k, r in records.items() if work.is_open(r)}
    holder: dict[int, str] = {}
    for key, rec in sorted(open_items.items()):
        for n in [rec.get("issue"), *(rec.get("issues") or [])]:
            if isinstance(n, int) and not isinstance(n, bool):
                holder.setdefault(n, key)
    deltas = (budget or {}).get("items") if isinstance(budget, dict) else None
    deltas = deltas if isinstance(deltas, dict) else {}
    for number, issue in cls["issues"].items():
        key = holder.get(int(number))
        issue["work"] = key
        issue["reads"] = (open_items[key].get("node") or "free") if key else "free"
        issue["manifest_bytes"] = _manifest_bytes(deltas.get(key) if key else None)
    for number, pr in cls["prs"].items():
        key = work.find(open_items, pr=int(number))
        pr["work"] = key
        pr["gate"] = derived_gate(open_items.get(key), pr["sha"], facts)


def reconcile(tx, snapshot: dict, facts: dict, deps: dict, *, now: float | None = None) -> dict:
    """Everything adopt writes, in one transaction (tx: state's, or work.DryTx for a dry run):
    the v1 migration first (§1.7), the work items, the measured heads, then issues and prs."""
    at = work.iso(now)
    owner = fork_owner()
    ours = {n: p for n, p in open_prs(snapshot).items() if (p.get("author") or "") == owner}
    existed = set(work.read_records(tx))
    unreadable: list[str] = []  # M-10: slot files the migration leaves, and says so
    migrated = work.migrate_v1(tx, int(work.policy_value("SLOTS")),
                               {p["head"]: n for n, p in ours.items() if p.get("head")},
                               open_issues=set(issues_open(snapshot)),
                               fetched_at=snapshot.get("fetched_at"), report=unreadable,
                               now=now)
    cls = classify(snapshot, facts, deps, tx.read("queue", []))
    items, warnings = reconcile_items(tx, cls, snapshot, facts, at,
                                      created=set(work.read_records(tx)) - existed)
    measured = [f"work/{k}" for k in work.measure_from_facts(tx, facts, now=now)]
    records = work.read_records(tx)
    annotate(cls, records, tx.read("budget"), facts)
    written = list(migrated)
    for name in ("issues", "prs"):
        if tx.read(name) != cls[name]:
            tx.write(name, cls[name], f"adopt:{name}", issues=len(cls["issues"]),
                     prs=len(cls["prs"]))
            written.append(name)
    written += [n for n in items + measured if n not in written]
    cls["warnings"] += unreadable + warnings
    cls["work"] = {k: {"node": r.get("node"), "visit": r.get("visit"), "pr": r.get("pr"),
                       "branch": r.get("branch"), "parked": (r.get("parked") or {}).get("reason"),
                       "closed": (r.get("closed") or {}).get("outcome")}
                   for k, r in sorted(records.items()) if not r.get("unreadable")}
    cls["migrated"] = [n for n in migrated if n.startswith("archive/")]
    cls["written"] = written
    return cls


# --------------------------------------------------------------------------- printing

def short(sha) -> str:
    return str(sha)[:7] if sha else "-"


def render(cls: dict, written: list[str] | None) -> str:
    out = []
    snap = cls["snapshot"]
    git = cls["git"]
    counts = snap.get("counts") or {}
    base = git.get("base") or {}
    out.append(f"snapshot {snap.get('fetched_at') or '?'}  "
               f"({counts.get('issues_open', '?')} issues_open, "
               f"{counts.get('prs_open', '?')} prs_open)")
    out.append(f"git      {git.get('repo') or '?'}  {base.get('ref') or '?'} "
               f"{short(base.get('sha'))}  {cls['counts']['worktrees']} worktrees, "
               f"{cls['counts']['branches']} branches")
    for err in git.get("errors") or []:
        out.append(f"         {err}")

    histogram = {v: 0 for v in VERDICTS}
    for issue in cls["issues"].values():
        histogram[issue["verdict"]] = histogram.get(issue["verdict"], 0) + 1
    out.append("")
    out.append(f"issues    {cls['counts']['issues']}   " + "   ".join(
        f"{v} {histogram[v]}" for v in VERDICTS if histogram[v]))
    for n, issue in sorted(cls["issues"].items(), key=lambda kv: int(kv[0])):
        claim = issue["claim"]
        detail = ""
        if claim["kind"] == "branch":
            info = next((w for w in cls["worktrees"] if w["branch"] == claim["branch"]), None)
            detail = claim["branch"]
            if info:
                bits = [f"behind {info['behind']}" if info["behind"] else "up to date"]
                if info["dirty"]:
                    bits.append(f"{info['dirty_files']} uncommitted")
                detail = f"{claim['branch']}  ({', '.join(bits)})"
        elif claim["kind"] in ("draft-pr", "maintainer"):
            pr = cls["prs"].get(str(claim["pr"])) or {}
            how = "draft" if pr.get("draft") else "ready"
            detail = f"#{claim['pr']} {claim['branch']} ({pr.get('author')}, {how})"
        elif issue["verdict"] == "blocked":
            detail = f"waits for {', '.join('#' + str(b) for b in issue['blocked_by'])}"
        elif issue["verdict"] == "needs-triage":
            detail = "not accepted: the maintainer decides first"
        out.append(f"  #{n:<4} {issue['verdict']:<12} {detail}".rstrip())

    out.append("")
    out.append(f"prs       {cls['counts']['prs']}   ours {cls['counts']['ours']}   "
               f"maintainer {cls['counts']['prs'] - cls['counts']['ours']}")
    for n, pr in sorted(cls["prs"].items(), key=lambda kv: int(kv[0])):
        stale = "?" if pr["stale"] is None else ("yes" if pr["stale"] else "no")
        out.append(f"  #{n:<4} {'ours' if pr['ours'] else 'his ':<4} "
                   f"holds {str(pr['holds'] or '-')[:24]:<24} "
                   f"stale {stale:<3} collision {'yes' if pr['collision'] else 'no ':<3} "
                   f"findings {pr['open_findings']:<2} {len(pr['files']):>2} files  {pr['head']}")

    states = {s: 0 for s in ("published", "orphan", "collision", "merged", "idle")}
    for w in cls["worktrees"]:
        if w["branch"]:
            states[w["state"]] = states.get(w["state"], 0) + 1
    detached = sum(1 for w in cls["worktrees"] if not w["branch"])
    out.append("")
    out.append(f"worktrees {cls['counts']['worktrees']}   with a branch: "
               + ", ".join(f"{s} {n}" for s, n in states.items() if n)
               + f"; detached {detached}")
    for w in cls["worktrees"]:
        out.append(f"  {(w['branch'] or '(detached)'):<38} "
                   f"#{w['issue'] if w['issue'] else '-':<5} {w['state']:<10} "
                   f"behind {str(w['behind']):<3} pushed {str(w['sha_pushed'] or '-')[:7]:<8} "
                   f"head {str(w['head'] or '-')[:7]:<8} "
                   f"dirty {w['dirty_files'] if w['dirty_files'] is not None else '?'}")

    out.append("")
    if cls["contested"]:
        out.append(f"contested {len(cls['contested'])} file(s) touched by two or more units of work")
        for path, entry in cls["contested"].items():
            out.append(f"  {path}  {' '.join(entry['by'])}")
    else:
        out.append("contested 0 files")
    if cls["warnings"]:
        out.append("")
        out.append(f"warnings  {len(cls['warnings'])}")
        for warning in cls["warnings"]:
            out.append(f"  {warning}")
    items = cls.get("work") or {}
    if items:
        tally: dict[str, int] = {}
        for item in items.values():
            where = f"closed:{item['closed']}" if item.get("closed") else str(item.get("node"))
            tally[where] = tally.get(where, 0) + 1
        parked = sorted(k for k, i in items.items() if i.get("parked") and not i.get("closed"))
        out.append("")
        out.append(f"work      {len(items)} item(s): "
                   + ", ".join(f"{where} {n}" for where, n in sorted(tally.items()))
                   + (f"; parked {', '.join(parked)}" if parked else ""))
    if cls.get("migrated"):
        out.append(f"migrated  {len(cls['migrated'])} v1 slot file(s) to state/archive/slots-v1/ "
                   "(their content is also each item's legacy_slot)")
    out.append("")
    if written is None:
        out.append("dry run: nothing written")
        if cls.get("plan"):
            out.append("would write " + ", ".join(cls["plan"]))
    else:
        out.append("wrote " + (", ".join(written) + " and the adopt mark" if written
                               else "nothing (already up to date) but the adopt mark"))
    return "\n".join(out)


# --------------------------------------------------------------------------- main

def main(argv: list[str]) -> int:
    orch = state.root()
    snapshot_path = orch / "state" / "snapshot.json"
    facts_path: Path | None = None
    deps_path = orch / "deps.json"
    dry_run = as_json = False
    rest = list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--dry-run":
            dry_run = True
        elif arg == "--json":
            as_json = True
        elif arg in ("--snapshot", "--gitfacts", "--deps") and rest:
            value = Path(rest.pop(0))
            snapshot_path, facts_path, deps_path = (
                (value, facts_path, deps_path) if arg == "--snapshot" else
                (snapshot_path, value, deps_path) if arg == "--gitfacts" else
                (snapshot_path, facts_path, value))
        elif arg in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            print(USAGE, file=sys.stderr)
            return 2

    try:
        seen = watermarks(snapshot_path, deps_path)  # before anything is read (F11)
        snapshot = load_json(snapshot_path, "the snapshot")
        if facts_path is not None:
            facts = load_json(facts_path, "the gitfacts read")
        else:
            facts = run_gitfacts()
        if facts.get("errors"):
            raise CouldNotCheck("the git read failed: " + "; ".join(facts["errors"]))
        deps = load_deps(deps_path)
        if dry_run:
            plan = work.DryTx()
            cls = reconcile(plan, snapshot, facts, deps)
            cls["plan"] = [op[2] if op[0] == "archive" else op[1] for op in plan.ops]
            cls["written"] = None
        else:
            with state.transaction("adopt", snapshot=snapshot.get("fetched_at")) as tx:
                cls = reconcile(tx, snapshot, facts, deps)
                state.mark("adopt", **seen)  # also when nothing else changed (F11)
    except CouldNotCheck as exc:
        print(f"adopt: could not check: {exc}", file=sys.stderr)
        return 6
    except BadDeps as exc:
        print(f"adopt: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(cls, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render(cls, cls["written"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
