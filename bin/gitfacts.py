#!/usr/bin/env python3
"""gitfacts.py - the local git reads, isolated and testable.

WHY: adoption (bin/adopt.py) has to answer four questions with git, and every one of them is a
place where a wrong read silently duplicates work: which worktrees exist and which of them are
dirty, which branch heads the fork has, whether a branch is behind the base, and which files a
branch touches. Keeping the reads here means adopt.py is pure logic over a JSON document and the
reads have names, a schema and their own test.

WHAT: prints one JSON document (docs/contracts.md §2 for the variables, §5 for the shapes):

  {"schema": 1, "repo": "…", "base": {"ref": "origin/develop", "sha": "…"},
   "fork": {"remote": "fork", "branches": {"fix/259-runner-pitch": "caa69a1…"}},
   "worktrees": [{"path": "…", "branch": "fix/…"|null, "head": "…", "detached": false,
                  "dirty": false, "dirty_files": 0, "issue": 259}],
   "branches": {"fix/…": {"head": "…", "pushed": "…"|null, "worktree": "…"|null,
                          "local": true, "fetched": true, "behind": 6, "ahead": 1,
                          "stale": true, "contains_base": false, "files": ["src/…"],
                          "merge_base": "…"}},
   "errors": []}

`behind` is the number of commits of the base that the branch does not have (the left side of
`base...head`), `ahead` the branch's own commits: a branch `behind` 0 contains the base. `stale`
is `behind > 0`, which is the same answer as `git merge-base --is-ancestor <base> <head>`, and
both are read so a disagreement would show. A fork branch whose commit is not fetched locally
cannot be compared: `fetched` is false and `behind`/`stale`/`files` are null - unknown, never zero
(docs/contracts.md §4).

USAGE
  python3 bin/gitfacts.py                      # the real repo, indented JSON
  python3 bin/gitfacts.py --compact            # one line
  python3 bin/gitfacts.py --repo DIR --wt-dir DIR --remote fork --base-ref origin/develop

EXIT CODES
  0 ok   2 usage   6 the read failed (no repo, no worktree list, no fork listing)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_REPO = os.environ.get("WOODWORK_REPO") or os.path.expanduser("~/Projects/solidcraft-woodwork")
DEFAULT_REMOTE = os.environ.get("FORK_REMOTE") or "fork"
DEFAULT_BASE = os.environ.get("BASE_BRANCH") or "develop"
ISSUE = re.compile(r"^fix/(\d+)-")

USAGE = "usage: gitfacts.py [--repo DIR] [--wt-dir DIR] [--remote NAME] [--base-ref REF] " \
        "[--compact]"


def git(repo: str | Path, *args: str) -> subprocess.CompletedProcess:
    """One git call, no shell, never interactive (a credential prompt would hang the loop)."""
    env = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env=env, timeout=120)


def parse_worktrees(text: str) -> list[dict]:
    """`git worktree list --porcelain`: blank-line separated records of `key value` lines."""
    records: list[dict] = []
    cur: dict = {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                records.append(cur)
                cur = {}
            continue
        key, _, value = line.partition(" ")
        cur[key] = value if value else True
    if cur:
        records.append(cur)

    out = []
    for rec in records:
        branch = rec.get("branch")
        if isinstance(branch, str) and branch.startswith("refs/heads/"):
            branch = branch[len("refs/heads/"):]
        elif not isinstance(branch, str):
            branch = None
        match = ISSUE.match(branch) if branch else None
        out.append({
            "path": str(rec.get("worktree") or ""),
            "branch": branch,
            "head": rec.get("HEAD") if isinstance(rec.get("HEAD"), str) else None,
            "detached": branch is None,
            "locked": "locked" in rec,
            "prunable": "prunable" in rec,
            "issue": int(match.group(1)) if match else None,
        })
    return out


def parse_remote_heads(text: str) -> dict[str, str]:
    """`git ls-remote --heads <remote>`: `<sha>\\trefs/heads/<name>`."""
    heads = {}
    for line in text.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.startswith("refs/heads/") and sha:
            heads[ref[len("refs/heads/"):]] = sha
    return heads


def dirty_files(repo: str | Path) -> int | None:
    """How many paths `git status` reports; None when the worktree cannot be read."""
    res = git(repo, "status", "--porcelain", "--untracked-files=normal")
    if res.returncode != 0:
        return None
    return len([ln for ln in res.stdout.splitlines() if ln.strip()])


def branch_facts(repo: str, head: str | None, base_sha: str | None) -> dict:
    """behind/ahead/stale/merge_base/files of one commit against the base; null when unknown."""
    facts = {"fetched": False, "behind": None, "ahead": None, "stale": None,
             "contains_base": None, "merge_base": None, "files": None}
    if not head:
        return facts
    if git(repo, "cat-file", "-e", head + "^{commit}").returncode != 0:
        return facts  # not fetched: unknown, not zero
    facts["fetched"] = True
    if not base_sha:
        return facts
    counts = git(repo, "rev-list", "--count", "--left-right", f"{base_sha}...{head}")
    if counts.returncode == 0:
        left, right = counts.stdout.split()
        facts["behind"], facts["ahead"] = int(left), int(right)
        facts["stale"] = facts["behind"] > 0
        facts["contains_base"] = git(repo, "merge-base", "--is-ancestor",
                                     base_sha, head).returncode == 0
    mb = git(repo, "merge-base", base_sha, head)
    if mb.returncode == 0 and mb.stdout.strip():
        facts["merge_base"] = mb.stdout.strip()
        diff = git(repo, "diff", "--name-only", facts["merge_base"], head)
        if diff.returncode == 0:
            facts["files"] = sorted({ln for ln in diff.stdout.splitlines() if ln.strip()})
    return facts


def collect(repo: str, wt_dir: str | None, remote: str, base_ref: str) -> dict:
    out: dict = {"schema": 1, "repo": repo, "base": {"ref": base_ref, "sha": None},
                 "fork": {"remote": remote, "branches": {}}, "worktrees": [], "branches": {},
                 "errors": []}
    if not Path(repo).is_dir():
        out["errors"].append(f"{repo} is not a directory")
        return out

    base = git(repo, "rev-parse", "--verify", "--quiet", base_ref)
    base_sha = base.stdout.strip() if base.returncode == 0 else None
    if base_sha is None:
        out["errors"].append(f"{base_ref} does not resolve in {repo}")
    out["base"]["sha"] = base_sha

    listing = git(repo, "worktree", "list", "--porcelain")
    if listing.returncode != 0:
        out["errors"].append(f"git worktree list failed: {listing.stderr.strip()}")
        return out
    every = parse_worktrees(listing.stdout)

    heads = git(repo, "ls-remote", "--heads", remote)
    if heads.returncode != 0:
        out["errors"].append(f"git ls-remote --heads {remote} failed: {heads.stderr.strip()}")
        fork: dict[str, str] = {}
    else:
        fork = parse_remote_heads(heads.stdout)
    out["fork"]["branches"] = dict(sorted(fork.items()))

    worktrees = every
    if wt_dir:
        where = Path(wt_dir).expanduser().resolve()
        worktrees = [w for w in every if Path(w["path"]).resolve().is_relative_to(where)]
    for w in worktrees:
        w["dirty_files"] = dirty_files(w["path"])
        w["dirty"] = None if w["dirty_files"] is None else w["dirty_files"] > 0
    out["worktrees"] = worktrees

    local = {w["branch"]: w for w in every if w["branch"]}
    for name in sorted(set(fork) | set(local)):
        wt = local.get(name)
        head = wt["head"] if wt else fork.get(name)
        exists = git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0
        out["branches"][name] = {
            "head": head,
            "pushed": fork.get(name),
            "worktree": wt["path"] if wt else None,
            "local": exists,
            **branch_facts(repo, head, base_sha),
        }
    return out


def main(argv: list[str]) -> int:
    repo = DEFAULT_REPO
    wt_dir: str | None = None
    remote, base_ref, compact = DEFAULT_REMOTE, "origin/" + DEFAULT_BASE, False
    options = {"--repo": None, "--wt-dir": None, "--remote": None, "--base-ref": None}
    rest = list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--compact":
            compact = True
        elif arg in ("-h", "--help"):
            print(__doc__)
            return 0
        elif arg in options and rest:
            options[arg] = rest.pop(0)
        else:
            print(USAGE, file=sys.stderr)
            return 2
    repo = options["--repo"] or repo
    wt_dir = options["--wt-dir"] or os.environ.get("WT_DIR") or str(Path(repo) / ".worktrees")
    remote = options["--remote"] or remote
    base_ref = options["--base-ref"] or base_ref

    facts = collect(repo, wt_dir, remote, base_ref)
    print(json.dumps(facts, ensure_ascii=False,
                     **({} if compact else {"indent": 2, "sort_keys": True})))
    for err in facts["errors"]:
        print(f"gitfacts: {err}", file=sys.stderr)
    return 6 if facts["errors"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
