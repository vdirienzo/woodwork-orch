#!/usr/bin/env python3
"""gitfacts.py - the local git reads, isolated and testable.

WHY: adoption (bin/adopt.py) has to answer four questions with git, and every one of them is a
place where a wrong read silently duplicates work: which worktrees exist and which of them are
dirty, which branch heads the fork has, whether a branch is behind the base, and which files a
branch touches. Keeping the reads here means adopt.py is pure logic over a JSON document and the
reads have names, a schema and their own test.

The base is only as fresh as the last fetch (F38: nothing in v1 fetched, and `behind` was a
number about a develop 14 commits old). `--fetch` fetches the upstream's base branch first, with
the one fetch the loop knows (bin/rules.py fetch_argv); a fetch that fails is exit 6, never a
quietly stale base. The base ref is `$UPSTREAM_REMOTE/$BASE_BRANCH`, not a literal `origin/`
(N10: contracts §2, every value from a variable with a default).

WHAT: prints one JSON document (docs/contracts.md §2 for the variables, §5 for the shapes):

  {"schema": 1, "repo": "…", "read_at": "2026-12-01T18:10:01Z",
   "base": {"ref": "origin/develop", "sha": "…", "fetched": true, "fetched_at": "…"},
   "fork": {"remote": "fork", "branches": {"fix/259-runner-pitch": "caa69a1…"}},
   "worktrees": [{"path": "…", "branch": "fix/…"|null, "head": "…", "tree": "…",
                  "detached": false, "dirty": false, "dirty_files": 0, "issue": 259}],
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

`read_at` is when the reads started (before the fetch): a measurement is never newer than the
moment it began, so a writer comparing it with a recorded `*_at` stays on the safe side.
`base.fetched_at` is the moment this run's fetch succeeded; without `--fetch` it is the mtime of
the repo's FETCH_HEAD (the last fetch of any remote, a best effort), or null. `worktrees[].tree` is
`HEAD^{tree}`: a verdict is per tree (docs/loop-v2.md D-d), so the tree is measured with the head.

USAGE
  python3 bin/gitfacts.py                      # the real repo, indented JSON
  python3 bin/gitfacts.py --compact --fetch    # what adopt runs: fetch the base, one line
  python3 bin/gitfacts.py --repo DIR --wt-dir DIR --remote fork --base-ref origin/develop

ENVIRONMENT
  WOODWORK_REPO, WT_DIR, FORK_REMOTE (fork), UPSTREAM_REMOTE (origin), BASE_BRANCH (develop),
  FETCH_TIMEOUT_S (120: the wait for $ORCH_DIR/locks/git-fetch.lock and the fetch, together)

EXIT CODES
  0 ok   2 usage   6 the read failed (no repo, no worktree list, no fork listing, a failed fetch)
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rules  # noqa: E402  the one fetch of the base (F38)

DEFAULT_REPO = os.environ.get("WOODWORK_REPO") or os.path.expanduser("~/Projects/solidcraft-woodwork")
ISSUE = re.compile(r"^fix/(\d+)-")

USAGE = "usage: gitfacts.py [--repo DIR] [--wt-dir DIR] [--remote NAME] [--base-ref REF] " \
        "[--fetch] [--compact]"


def _env(name: str, default: str) -> str:
    """Read at call time, not import time: a caller (or a test) sets the variable first."""
    return os.environ.get(name) or default


def _iso(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def git(repo: str | Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    """One git call, no shell, never interactive (a credential prompt would hang the loop). A call
    that does not answer, or a git that cannot run, is a failed call (rc 124 / 127), so every
    caller treats it as unknown and the run exits 6 (OB-9) - never a traceback, never exit 1."""
    env = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
    env["GIT_TERMINAL_PROMPT"] = "0"
    argv = ["git", "-C", str(repo), *args]
    try:
        return subprocess.run(argv, capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout:g}s")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def _fetch_lock_path() -> Path:
    orch = os.environ.get("ORCH_DIR") or os.path.expanduser("~/Projects/woodwork-orch")
    return Path(orch) / rules.FETCH_LOCK


def fetch_base(repo: str, remote: str, branch: str) -> str | None:
    """F38: the one fetch of the base (rules.fetch_argv), under flock(rules.FETCH_LOCK) - adopt,
    gate and publish fetch into one ref store through the worktrees (Minor 22). The wait for the
    lock and the fetch share FETCH_TIMEOUT_S. None when it worked, else why not."""
    try:
        argv = rules.fetch_argv(remote, branch)
    except ValueError as exc:
        return f"cannot fetch the base: {exc}"
    try:
        timeout = float(os.environ.get("FETCH_TIMEOUT_S") or 120)
    except ValueError:
        timeout = 120.0
    deadline = time.monotonic() + timeout
    path = _fetch_lock_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = open(path, "a+")
    except OSError as exc:
        return f"cannot open {path}: {exc}"
    with lock:
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return f"another fetch holds {path} for more than {timeout:g}s"
                time.sleep(0.1)
        try:
            res = git(repo, *argv[1:], timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            return f"git fetch {remote} {branch} did not finish within {timeout:g}s"
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    if res.returncode != 0:
        why = (res.stderr or res.stdout).strip().splitlines()
        return f"git fetch {remote} {branch} failed ({res.returncode}): {why[-1] if why else ''}"
    return None


def last_fetch_at(repo: str) -> str | None:
    """When the repo last fetched anything (FETCH_HEAD's mtime): the base's age, a best effort."""
    res = git(repo, "rev-parse", "--git-path", "FETCH_HEAD")
    if res.returncode != 0 or not res.stdout.strip():
        return None
    path = Path(res.stdout.strip())
    if not path.is_absolute():
        path = Path(repo) / path
    try:
        return _iso(path.stat().st_mtime)
    except OSError:
        return None


def tree_of(repo: str | Path, rev: str = "HEAD") -> str | None:
    res = git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}")
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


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
    """How many paths rules.DIRTY_ARGV reports (M13: the one definition of a dirty worktree);
    None when the worktree cannot be read."""
    res = git(repo, *rules.DIRTY_ARGV[1:])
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


def collect(repo: str, wt_dir: str | None, remote: str, base_ref: str,
            fetch: tuple[str, str] | None = None) -> dict:
    """fetch: (upstream remote, base branch) to fetch before the reads, or None."""
    out: dict = {"schema": 1, "repo": repo, "read_at": _iso(),
                 "base": {"ref": base_ref, "sha": None, "fetched": False, "fetched_at": None},
                 "fork": {"remote": remote, "branches": {}}, "worktrees": [], "branches": {},
                 "errors": []}
    if not Path(repo).is_dir():
        out["errors"].append(f"{repo} is not a directory")
        return out

    if fetch is not None:
        why = fetch_base(repo, *fetch)
        if why is None:
            out["base"]["fetched"], out["base"]["fetched_at"] = True, _iso()
        else:
            out["errors"].append(why)  # the reads still run, but the run is 6: the base is stale
    if out["base"]["fetched_at"] is None:
        out["base"]["fetched_at"] = last_fetch_at(repo)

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
        w["tree"] = tree_of(w["path"]) if w["head"] else None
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
    repo = os.environ.get("WOODWORK_REPO") or DEFAULT_REPO
    wt_dir: str | None = None
    upstream, base_branch = _env("UPSTREAM_REMOTE", "origin"), _env("BASE_BRANCH", "develop")
    remote, base_ref = _env("FORK_REMOTE", "fork"), f"{upstream}/{base_branch}"
    compact = fetch = False
    options = {"--repo": None, "--wt-dir": None, "--remote": None, "--base-ref": None}
    rest = list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--compact":
            compact = True
        elif arg == "--fetch":
            fetch = True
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

    try:
        facts = collect(repo, wt_dir, remote, base_ref,
                        fetch=(upstream, base_branch) if fetch else None)
    except (subprocess.TimeoutExpired, OSError) as exc:  # OB-9: could not check, exit 6
        facts = {"schema": 1, "repo": repo, "errors": [f"the git read failed: {exc}"]}
    print(json.dumps(facts, ensure_ascii=False,
                     **({} if compact else {"indent": 2, "sort_keys": True})))
    for err in facts["errors"]:
        print(f"gitfacts: {err}", file=sys.stderr)
    return 6 if facts["errors"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
