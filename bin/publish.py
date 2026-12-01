#!/usr/bin/env python3
"""publish.py - the only way one of our pull requests is opened.

WHY (two lessons that already cost real work on this repository):
  * **the base of a `reset --soft` is the commit the branch was created from, not `develop`.** A
    branch that is behind `develop` needs a rebase: resetting onto a newer `develop` while the
    working tree still holds the old base's files commits the new base's files as DELETIONS. That
    happened once (claim.yml, examples/workbench*, scripts/claim/ nearly vanished).
  * **`git add -A` after the reset is not optional**: a `reset --soft` keeps the index, and a
    stale index silently commits something other than the reviewed tree.
And one more: the upstream's issues can never be edited (pull-only), so a bad body is permanent.
The body is validated against `pr-checks.yml` BEFORE the pull request exists.

WHAT, in order
  1. refuse a dirty tree, or a branch behind `origin/develop`
  2. idempotence: an open PR whose head is our branch ends it here (0), never a second PR
  3. squash to one commit on the merge-base, `git add -A`, and prove the tree equals the reviewed sha
  4. push with `--force-with-lease=<branch>:<sha the fork had>`, then read the fork back
  5. validate the body (closing line; picture line when `src/` or `plugin.json` changed)
  6. `gh pr create --body-file <path>`, then read the body back and compare it byte for byte

USAGE
  python3 bin/publish.py --worktree .worktrees/fix-299 --issue 299 --branch fix/299-replay-extras \
      --title "Edit: an older cabinet is migrated, not rebuilt" --body-file /tmp/body.md \
      --reviewed-sha 05ba411 --expect-remote 05ba411 --message "Edit: ... (#298)"

EXIT CODES
  0 published (or already published)   1 a real failure   2 usage   6 unknown / another writer
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

CLOSING = re.compile(r"(closes|fixes|part of|refs) #\d+", re.IGNORECASE)
NO_ISSUE = re.compile(r"^no issue: .+", re.IGNORECASE | re.MULTILINE)
PICTURE = re.compile(r"!\[|<img|^no picture: .+", re.IGNORECASE | re.MULTILINE)
VISIBLE = re.compile(r"^(src/|plugin\.json)")

Runner = Callable[[list, Path], tuple]


def real_run(argv, cwd, env=None) -> tuple[int, str]:
    e = dict(os.environ, CARGO_INCREMENTAL="0")
    e["PATH"] = os.pathsep.join([str(Path.home() / ".cargo" / "bin"), e.get("PATH", "")])
    try:
        p = subprocess.run(argv, cwd=str(cwd), input=None, capture_output=True, text=True,
                           timeout=600, env=e)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"


@dataclass
class Ctx:
    worktree: Path
    branch: str
    base: str
    upstream: str
    fork_remote: str
    fork_owner: str
    title: str
    body: str
    issue: str | None = None
    reviewed_sha: str | None = None
    expect_remote: str | None = None
    message: str | None = None
    dry_run: bool = False
    draft: bool = False
    update: bool = False
    run: Runner = field(default=real_run)

    def git(self, *args, check=True) -> str:
        rc, out = self.run(["git", *args], self.worktree)
        if check and rc != 0:
            raise Stop(1, f"git {' '.join(args)} failed: {out.strip()[:400]}")
        return out.strip()

    def gh(self, *args) -> tuple[int, str]:
        return self.run([os.environ.get("GH_BIN", "gh"), *args], self.worktree)


class Stop(Exception):
    def __init__(self, code: int, why: str):
        super().__init__(why)
        self.code = code


def validate_body(body: str, files: list[str]) -> str | None:
    """The same rules `pr-checks.yml` applies, applied before the pull request exists."""
    if not (CLOSING.search(body) or NO_ISSUE.search(body)):
        return ("the body needs a line 'Closes #N' (or Fixes / Part of / Refs), "
                "or 'No issue: <reason>'")
    if any(VISIBLE.match(f) for f in files) and not PICTURE.search(body):
        return ("this change touches src/ or plugin.json: the body needs a screenshot "
                "(![...] or <img) or a line starting with 'No picture: '")
    return None


def changed_files(ctx: Ctx) -> list[str]:
    out = ctx.git("diff", "--name-only", f"{ctx.base}...HEAD")
    return [l for l in out.splitlines() if l.strip()]


def find_open_pr(ctx: Ctx) -> int | None:
    rc, out = ctx.gh("pr", "list", "--repo", ctx.upstream, "--head",
                     f"{ctx.fork_owner}:{ctx.branch}", "--state", "open", "--json", "number")
    if rc != 0:
        raise Stop(6, f"could not list the pull requests: {out.strip()[:300]}")
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError:
        raise Stop(6, "could not read the pull request list")
    return rows[0]["number"] if rows else None


def read_body(ctx: Ctx, number: int) -> str:
    rc, out = ctx.gh("api", f"repos/{ctx.upstream}/pulls/{number}", "--jq", ".body")
    if rc != 0:
        raise Stop(6, f"could not read PR #{number}: {out.strip()[:300]}")
    return out


def publish(ctx: Ctx) -> dict:
    # 1. the preconditions
    if ctx.git("status", "--porcelain"):
        raise Stop(1, "the tree has uncommitted changes: commit or discard them first")
    rc, _ = ctx.run(["git", "merge-base", "--is-ancestor", ctx.base, "HEAD"], ctx.worktree)
    if rc == 1:
        raise Stop(1, f"{ctx.branch} is behind {ctx.base}: run bin/rebase.py first (a reset onto "
                      "a newer base commits its files as deletions)")
    if rc not in (0, 1):
        raise Stop(6, "could not tell whether the branch is behind its base")
    files = changed_files(ctx)
    if not files:
        raise Stop(1, "the branch changes nothing against its base")

    # 2. idempotence: never a second PR for the same head. With --update, an existing PR is the
    #    point: it is the fix round, and the branch is squashed and pushed under it.
    existing = find_open_pr(ctx)
    if existing and not ctx.update:
        got = read_body(ctx, existing)
        return {"published": False, "existing": True, "number": existing,
                "body_matches": got.strip() == ctx.body.strip(), "files": files}

    head = ctx.git("rev-parse", "HEAD")
    if ctx.reviewed_sha and ctx.reviewed_sha != head and not ctx.update:
        raise Stop(6, f"HEAD is {head[:12]}, the reviewed sha is {ctx.reviewed_sha[:12]}")
    # The shared truth is the FORK's head, not the local one (contracts §7.5): an update
    # legitimately has a local head the fork does not carry yet.
    rc, remote = ctx.run(["git", "ls-remote", "--heads", ctx.fork_remote, ctx.branch],
                         ctx.worktree)
    if rc != 0:
        raise Stop(6, f"could not read the fork: {remote.strip()[:200]}")
    remote_sha = remote.split()[0] if remote.strip() else ""
    if ctx.expect_remote is not None and remote_sha != ctx.expect_remote:
        raise Stop(6, f"the fork's head is {remote_sha[:12] or 'absent'}, expected "
                      f"{ctx.expect_remote[:12]}: another writer may be on the branch")

    # 3. the squash, on the merge-base
    merge_base = ctx.git("merge-base", "HEAD", ctx.base)
    count = ctx.git("rev-list", "--count", f"{merge_base}..HEAD")
    if count != "1":
        if ctx.dry_run:
            return {"dry_run": True, "would_squash": count, "merge_base": merge_base,
                    "files": files}
        message = ctx.message or ctx.git("log", "-1", "--format=%s")
        ctx.git("reset", "--soft", merge_base)
        ctx.git("add", "-A")
        ctx.git("commit", "-m", message)
    new_head = ctx.git("rev-parse", "HEAD")
    if ctx.reviewed_sha and not ctx.update:
        diff = ctx.git("diff", "--stat", ctx.reviewed_sha, new_head, check=False)
        if diff:
            raise Stop(1, "the squashed tree is not the reviewed tree:\n" + diff[:800])

    # 4. the push, with the lease on the sha the fork had
    if ctx.dry_run:
        return {"dry_run": True, "head": new_head, "files": files, "body_ok": True}
    push = ["git", "push"]
    if ctx.expect_remote:
        push.append(f"--force-with-lease={ctx.branch}:{ctx.expect_remote}")
    push += [ctx.fork_remote, ctx.branch]
    rc, out = ctx.run(push, ctx.worktree)
    if rc != 0:
        raise Stop(1, f"the push failed: {out.strip()[:400]}")
    rc, out = ctx.run(["git", "ls-remote", "--heads", ctx.fork_remote, ctx.branch],
                      ctx.worktree)
    if rc != 0:
        raise Stop(6, f"could not read the fork back: {out.strip()[:200]}")
    if new_head not in out:
        raise Stop(1, f"the fork does not carry {new_head[:12]}: {out.strip()[:200]}")

    if existing:
        return {"updated": True, "number": existing, "head": new_head, "files": files,
                "url": f"https://github.com/{ctx.upstream}/pull/{existing}"}

    # 5. the body, before it exists anywhere
    why = validate_body(ctx.body, files)
    if why:
        raise Stop(1, why)

    # 6. create, then read it back
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(ctx.body)
        body_path = fh.name
    try:
        argv = ["pr", "create", "--repo", ctx.upstream, "--base", ctx.base,
                "--head", f"{ctx.fork_owner}:{ctx.branch}", "--title", ctx.title,
                "--body-file", body_path]
        if ctx.draft:
            argv.append("--draft")
        rc, out = ctx.gh(*argv)
    finally:
        os.unlink(body_path)
    if rc == 127:
        raise Stop(6, "gh is not on PATH")
    if rc != 0:
        raise Stop(1, f"gh pr create failed: {out.strip()[:400]}\nbody was:\n{ctx.body}")
    m = re.search(r"/pull/(\d+)", out)
    if not m:
        raise Stop(6, f"the PR was created but its number could not be read: {out[:300]}")
    number = int(m.group(1))
    got = read_body(ctx, number)
    if got.strip() != ctx.body.strip():
        raise Stop(1, f"the body read back is not the body sent (PR #{number})")
    return {"published": True, "number": number, "head": new_head, "files": files,
            "url": f"https://github.com/{ctx.upstream}/pull/{number}"}


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--body-file")
    ap.add_argument("--issue")
    ap.add_argument("--message")
    ap.add_argument("--reviewed-sha")
    ap.add_argument("--expect-remote")
    ap.add_argument("--base", default=os.environ.get("BASE_BRANCH", "develop"))
    ap.add_argument("--upstream", default=os.environ.get("UPSTREAM_REPO",
                                                         "TomasDJo/solidcraft-woodwork"))
    ap.add_argument("--fork-remote", default=os.environ.get("FORK_REMOTE", "fork"))
    ap.add_argument("--fork-owner", default="vdirienzo")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--update", action="store_true",
                    help="a fix round on an open PR: squash and push under it, never create")
    ap.add_argument("--draft", action="store_true",
                    help="open it as the claim; a later node passes it to ready")
    a = ap.parse_args(argv)
    body = Path(a.body_file).read_text(encoding="utf-8") if a.body_file else ""
    if not a.update and not a.body_file:
        print("publish: --body-file is required to open a pull request", file=sys.stderr)
        return 2
    ctx = Ctx(Path(a.worktree).resolve(), a.branch, a.base, a.upstream, a.fork_remote,
              a.fork_owner, a.title, body, a.issue, a.reviewed_sha, a.expect_remote,
              a.message, a.dry_run, a.draft, a.update)
    try:
        res = publish(ctx)
    except Stop as s:
        print(f"publish: {s}", file=sys.stderr)
        return s.code
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
