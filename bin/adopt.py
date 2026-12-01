#!/usr/bin/env python3
"""adopt.py - classify the work that already exists, so nothing is started twice.

WHY: on 2026-12-01 the machine held 12 worktrees, 9 of our open pull requests and two branches
with commits and no pull request at all. Before a selector picks an issue, the loop must know
which issues are already held, by whom, and which files two pieces of work both touch: starting a
second piece on top of the first is the one failure that costs a whole review round.

WHAT: reads one GitHub snapshot (docs/contracts.md §6) and one git read (bin/gitfacts.py), plus
the human's deps.json, and gives every open issue exactly one verdict:

  taken         one of our open PRs closes it, or a fix/<n>-* branch exists
  maintainer    the maintainer has an open PR closing it (his work: never ours)
  blocked       a number in deps.json's blocked_by is still open
  not-work      deps.json says it is not work (an upstream ask, an issue he cannot close)
  needs-design  deps.json says it needs another design first
  free          none of the above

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

Writes go through bin/state.py only (`issues`, `prs`, `slots/<n>`), and only when the value
changed, so a second run leaves state.json and history.jsonl byte-identical (§7) and a slot an
agent already holds is never reset. A collision is a finding, not a failure: exit 0.

USAGE
  python3 bin/adopt.py                       # classify, write state, print
  python3 bin/adopt.py --dry-run             # classify and print, write nothing
  python3 bin/adopt.py --json                # the same classification as JSON
  python3 bin/adopt.py --snapshot F --gitfacts F --deps F    # fixtures (offline tests)

EXIT CODES
  0 ok (collisions, staleness and contested files are findings inside the output)
  1 deps.json is unreadable or not the shape below
  2 usage
  6 could not check: no snapshot, or the git read failed (docs/contracts.md §4)

deps.json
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import state  # noqa: E402  the one writer of state/ (docs/contracts.md §5)

HERE = Path(__file__).resolve().parent
DEFAULT_DEPS = HERE.parent / "deps.json"
FIX_BRANCH = re.compile(r"^fix/(\d+)-")
CLOSING = re.compile(r"(closes|fixes|part of|refs)\s+#(\d+)", re.I)
LIVE = ("preparing", "working", "reviewing", "gating", "publishing", "closing")
VERDICTS = ("taken", "maintainer", "blocked", "not-work", "needs-design", "free")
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
    """The real git read, as a child process: a failure is exit 6, never an empty repo."""
    res = subprocess.run([sys.executable, str(HERE / "gitfacts.py"), "--compact"],
                         capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise CouldNotCheck(f"gitfacts.py exited {res.returncode}: {res.stderr.strip()[:400]}")
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise CouldNotCheck(f"gitfacts.py printed no JSON: {exc}") from exc


def body_sha(issue: dict) -> str:
    if issue.get("body_sha256"):
        return str(issue["body_sha256"])
    return hashlib.sha256(str(issue.get("body") or "").encode("utf-8")).hexdigest()


def read_state(name: str, default):
    """A read that does not create state/ - a dry run must leave the disk alone."""
    path = state.root() / "state" / f"{name}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return default


# --------------------------------------------------------------------------- classification

def fork_owner(facts: dict) -> str:
    return (os.environ.get("FORK_REPO") or "vdirienzo/solidcraft-woodwork").split("/")[0]


def closing_issues(pr: dict) -> list[int]:
    found = set(int(m.group(2)) for m in CLOSING.finditer(str(pr.get("body") or "")))
    found |= {int(n) for n in pr.get("closing_issues") or []}
    return sorted(found)


def branch_files(facts: dict, branch: str | None) -> list[str]:
    if not branch:
        return []
    return list(facts["branches"].get(branch, {}).get("files") or [])


def issues_open(snapshot: dict) -> dict[int, dict]:
    return {int(i["number"]): i for i in snapshot.get("issues") or []}


def open_prs(snapshot: dict) -> dict[int, dict]:
    return {int(p["number"]): p for p in snapshot.get("prs") or []}


def queue_findings(orch: Path) -> dict[int, int]:
    """Open findings per PR from the triage queue, when it exists (docs/contracts.md §5)."""
    try:
        tasks = json.loads((orch / "state" / "queue.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    counts: dict[int, int] = {}
    for task in tasks if isinstance(tasks, list) else []:
        if task.get("pr") and task.get("status") in ("new", "taken"):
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


def classify(snapshot: dict, facts: dict, deps: dict, orch: Path) -> dict:
    owner = fork_owner(facts)
    open_issue = issues_open(snapshot)
    prs = open_prs(snapshot)
    branches = branch_index(facts)
    findings = queue_findings(orch)
    old_issues = read_state("issues", {}) or {}
    old_prs = read_state("prs", {}) or {}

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
            verdict = "blocked" if blockers else "free"

        files = set(pr_files_by_issue.get(n, set()))
        if claim["branch"] and claim["kind"] == "branch":
            files |= set(branch_files(facts, claim["branch"]))
        old = old_issues.get(str(n), {})
        issues_out[str(n)] = {
            "number": n,
            "title": issue.get("title") or "",
            "labels": list(issue.get("labels") or []),
            "state": issue.get("state") or "open",
            "body_sha256": body_sha(issue),
            "updated_at": issue.get("updated_at"),
            "files": sorted(files),
            "blocked_by": [b for b in deps["blocked_by"].get(n, []) if b in open_issue],
            "manifest_bytes": 0,  # the reservation is M8's; adoption measures no manifest
            "claim": claim,
            "verdict": verdict,
            "reads": old.get("reads") or "free",
            "holds": held,
        }

    prs_out: dict[str, dict] = {}
    for n, pr in sorted(prs.items()):
        head = pr.get("head")
        info = (facts.get("branches") or {}).get(head) or {}
        old = old_prs.get(str(n), {})
        sha = pr.get("sha") or info.get("head")
        gate = old.get("gate") if isinstance(old.get("gate"), dict) else {}
        if gate.get("sha") != sha or gate.get("verdict") not in ("green", "red", "unknown"):
            gate = {"verdict": "unknown", "sha": sha}  # a verdict is per sha (§7.3)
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
            "gate": gate,
            "holds": closing_issues(pr),
            "stale": info.get("stale"),
            "collision": collision,
            "behind": info.get("behind"),
            "local": bool(worktree),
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

    live = {w["branch"] for w in worktrees_out if w.get("branch")}
    for n, slot in sorted(existing_slots(orch).items()):
        branch = slot.get("branch")
        if branch and branch not in live:
            warnings.append(f"slot-{n} holds {branch}, which has no worktree any more - its state "
                            f"is {slot.get('state')!r}; check it before the number is reused")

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


# --------------------------------------------------------------------------- state

def changed(name: str, value) -> bool:
    return read_state(name, None) != value


def existing_slots(orch: Path) -> dict[int, dict]:
    """The slots on disk, by number. A slot file that cannot be read is not a slot."""
    slots: dict[int, dict] = {}
    slots_dir = orch / "state" / "slots"
    if not slots_dir.is_dir():
        return slots
    for path in sorted(slots_dir.glob("*.json")):
        if not path.stem.isdigit():
            continue
        try:
            slots[int(path.stem)] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
    return slots


def slot_plan(cls: dict, orch: Path) -> dict[int, dict]:
    """One slot per branch with work in flight; a slot an agent holds keeps its state (§5)."""
    wanted = [w for w in cls["worktrees"] if w.get("branch")
              and w["state"] not in ("idle", "merged")]
    wanted.sort(key=lambda w: w["branch"])
    existing = existing_slots(orch)

    number_of: dict[str, int] = {}
    for n, slot in sorted(existing.items()):
        branch = slot.get("branch")
        if branch in {w["branch"] for w in wanted} and branch not in number_of:
            number_of[branch] = n
    taken = set(number_of.values())
    free = 1
    for w in wanted:
        if w["branch"] in number_of:
            continue
        while free in taken:
            free += 1
        number_of[w["branch"]] = free
        taken.add(free)

    # "working" is the state of a slot THIS orchestrator is running an agent in (liveness is a
    # pid in the worktree, contracts §5). A branch somebody else is building on is `waiting`:
    # adoption must never claim an agent of ours that does not exist (measured 2026-12-01: three
    # worktrees were mid-build in another session).
    computed_state = {"published": "idle", "orphan": "waiting", "collision": "waiting",
                      "merged": "idle"}
    plan = {}
    for w in wanted:
        n = number_of[w["branch"]]
        old = existing.get(n) if existing.get(n, {}).get("branch") == w["branch"] else {}
        slot = dict(old)
        slot.update({
            "n": n,
            "state": old.get("state") if old.get("state") in LIVE
            else computed_state.get(w["state"], "idle"),
            "issue": w["issue"],
            "branch": w["branch"],
            "worktree": w["path"],
            "target_dir": str(orch / "targets" / f"slot-{n}"),
            "sha_pushed": w["sha_pushed"],
        })
        slot.setdefault("pid", None)
        slot.setdefault("node", None)
        slot.setdefault("turns", 0)
        slot.setdefault("started_at", None)
        slot.setdefault("heartbeat", None)
        plan[n] = slot
    return plan


def apply(cls: dict, orch: Path) -> list[str]:
    written = []
    for name in ("issues", "prs"):
        if changed(name, cls[name]):
            state.write(name, cls[name], f"adopt:{name}",
                        issues=len(cls["issues"]), prs=len(cls["prs"]))
            written.append(name)
    slots = slot_plan(cls, orch)
    for n in sorted(slots):
        if changed(f"slots/{n}", slots[n]):
            state.write(f"slots/{n}", slots[n], f"adopt:slots/{n}", issue=slots[n]["issue"])
            written.append(f"slots/{n}")
    return written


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
    out.append("")
    if written is None:
        out.append("dry run: nothing written")
    else:
        out.append("wrote " + (", ".join(written) if written else "nothing (already up to date)"))
    return "\n".join(out)


# --------------------------------------------------------------------------- main

def main(argv: list[str]) -> int:
    orch = state.root()
    snapshot_path = orch / "state" / "snapshot.json"
    facts_path: Path | None = None
    deps_path = DEFAULT_DEPS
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
        snapshot = load_json(snapshot_path, "the snapshot")
        if facts_path is not None:
            facts = load_json(facts_path, "the gitfacts read")
        else:
            facts = run_gitfacts()
        if facts.get("errors"):
            raise CouldNotCheck("the git read failed: " + "; ".join(facts["errors"]))
        deps = load_deps(deps_path)
        cls = classify(snapshot, facts, deps, orch)
    except CouldNotCheck as exc:
        print(f"adopt: could not check: {exc}", file=sys.stderr)
        return 6
    except BadDeps as exc:
        print(f"adopt: {exc}", file=sys.stderr)
        return 1

    written = None if dry_run else apply(cls, orch)
    if as_json:
        payload = dict(cls)
        payload["written"] = written
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render(cls, written))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
