#!/usr/bin/env python3
"""publish.py - the only way one of our pull requests is opened, readied or updated.

WHY (every rule below already cost real work here; the ids are reports/loop-graph-audit.md's)
  * The base is the FETCHED upstream ref `<base-remote>/<base>`, resolved to one sha (F01).
    `--base develop` is the GitHub base NAME; used as a git ref it meant the LOCAL develop, 14
    commits behind on this machine, and v1 squashed upstream's commits into ours. Nothing else in
    bin/ fetches, so this script fetches first; a fetch that fails is "could not check" (6).
  * A branch behind its base is rebased before its first visible publication: a squash onto a
    newer base while the tree still holds the old base's files commits them as DELETIONS (claim.yml,
    examples/workbench*, scripts/claim/ nearly vanished once). A fix round (--update) squashes on
    the branch's OWN merge-base, which is safe, so it is accepted and `behind` is reported (D1).
  * The squash is a compare-and-swap (M12): `commit-tree <gated tree> -p <merge-base>`, then
    `update-ref refs/heads/<branch> <new> <old>`. No `reset --soft`, no `add -A`: a stale index or
    an untracked file can never enter the commit, no hook runs, and a kill at any instant leaves
    either the old branch or the squashed one, never a half-reset worktree (F05, F06).
  * Trees, not commit shas, decide whether a re-run already did a step (F05): a fork that carries
    one commit on the merge-base with the gated tree means the push happened.
  * The upstream's issues can never be edited (pull-only): a bad body is permanent. It is validated
    against pr-checks.yml BEFORE any squash, push or pull request (F04).
  * Idempotent by head (contracts §7.2): the open PR is found through REST by `head.ref` AND
    `head.repo.owner.login` - `gh pr list --head owner:branch` never matched anything (F02).
    `--update` with no open PR stops before anything moves: v1 opened a second PR (F03).
  * A fix round's lease is on the fork head the loop vouches for (`--expect-remote`, required with
    --update: B3), never on a value read a second ago. Without one (create, --first) the fork's
    head is replaced only when this worktree accounts for it. The push sends the verified sha,
    not whatever HEAD is by then, and the fork is read back.

WHAT, in order (docs/loop-v2.md §7.1; a step's failure code is in brackets)
  S0  --item: its work record exists [6], is open, of this branch and worktree [1] - an outcome
      that could not be recorded would be repeated blindly, so nothing moves without one
  S1  fetch the base under rules.FETCH_LOCK [6]; base_sha = <base-remote>/<base> [6]
  S2  the tree is clean (rules.DIRTY_ARGV) [1] and the worktree is on --branch (M11) [1]
  S3  T = the gated tree (--gated-sha) or HEAD's [6]
  S4  behind? create refuses [1]; --first/--ready refuse once the lookup says it is the first
      visible publication [1]; --update accepts and reports `behind` (D1)
  S5  files = what the branch changed (base_sha...HEAD); none [1]
  S6  create/--first/--ready: the body passes pr-checks [1]
  S7  the open PR of <fork-owner>:<branch> (REST) [6 if unreadable or ambiguous]; create + found:
      report it (0); --update + none: [6]; --first + draft: the ready path; --first + ready:
      the first publication already happened, converge as an update (recorded `ready`, Minor 8)
      - unless its body is not the reviewed body: the loop never edits a visible PR's body, a
      human decides [1, before anything moves]; a work record naming another PR [6]
  S8  F = the fork's head [6]                       S9  M = merge-base(HEAD, base_sha) [1]
  S10 convergence: F is one commit on M with tree T: the push happened, go to S13; F is not
      what --expect-remote names: another writer [6]
  S10' HEAD's tree is T [1]                         S11 squash to one commit on M (M12) [1/6]
  S12 push <sha>:refs/heads/<branch> with the lease [6 lease / 1 other]; read the fork back [1]
  S13 update: done. ready: PATCH the body, read it back [1], `gh pr ready` [6].
      create: `gh pr create --body-file`; "already exists" is looked up [0]; read back [1]
  S14 --item: ONE state.update of work/<K> (published, fork_head, fork_expect = P, the local
      head/head_tree/dirty/on_branch/measured_at, pr if null), every fact measured before it
      opened (M15) [6]. P is the fork's commit: the sha pushed, or F when it converged. A failure
      after something moved still records what is true (the pushed sha, the PR), not `published`.

USAGE
  # a fix round under the open PR (what the runner's publish-update node runs)
  python3 bin/publish.py --update --worktree W --branch fix/334-cutlist-scope --item pr-340 \
      --gated-sha 9d2f1aa --expect-remote c1418e03e4846e62ec3831e981f3e4a8009d7700
  # the graph's first publication: create the PR, or ready the draft claim
  python3 bin/publish.py --first --worktree W --branch B --item K --gated-sha S --title T \
      --body-file P [--expect-remote <the fork head the loop vouches for>]
  # by hand (v1): open a PR (reported, never duplicated, when one is open); --draft for a claim
  python3 bin/publish.py --worktree W --branch B --title T --body-file P --reviewed-sha S
  --dry-run stops before the squash and prints the plan; --no-fetch uses the last fetched base.
  Defaults: --base $BASE_BRANCH (develop), --base-remote $UPSTREAM_REMOTE (origin), --upstream
  $UPSTREAM_REPO, --fork-remote $FORK_REMOTE (fork), --fork-owner = the owner of $FORK_REPO.

EXIT CODES
  0 published, readied, updated, or already so       1 a real failure (see the message)
  2 usage                                            6 could not check / another writer /
                                                       no open PR to update / ambiguous lookup
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rules  # noqa: E402

CLOSING = re.compile(r"(closes|fixes|part of|refs) #\d+", re.IGNORECASE)
NO_ISSUE = re.compile(r"^no issue: .+", re.IGNORECASE | re.MULTILINE)
PICTURE = re.compile(r"!\[|<img|^no picture: .+", re.IGNORECASE | re.MULTILINE)
VISIBLE = re.compile(r"^(src/|plugin\.json)")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
SHA_ARG = re.compile(r"^[0-9a-f]{7,40}$")
REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
DEFAULT_UPSTREAM = "TomasDJo/solidcraft-woodwork"
DEFAULT_FORK_REPO = "vdirienzo/solidcraft-woodwork"
# How far a run got before it found the rest already done (a re-run after a crash, F05).
RESUMED_RANK = {None: 0, "squashed": 1, "pushed": 2, "created": 3, "readied": 3}

# run(argv, cwd, env=None, timeout=...) -> (rc, stdout, stderr)
Runner = Callable[..., tuple]


def real_run(argv, cwd, env=None, timeout=600) -> tuple[int, str, str]:
    """One process. stdout and stderr stay apart: a warning on stderr must never corrupt a sha or
    the JSON a decision is made from. A cron job never waits on a password prompt."""
    e = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if env:
        e.update(env)
    try:
        p = subprocess.run(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, capture_output=True,
                           encoding="utf-8", errors="replace", timeout=timeout, env=e)
        return p.returncode, p.stdout or "", p.stderr or ""
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not found"
    except OSError as exc:  # the cwd is not a directory, or cannot be entered (PG-4)
        return 126, "", f"{argv[0]}: cannot run in {cwd}: {exc}"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} {argv[1] if len(argv) > 1 else ''}: timed out after {timeout}s"


def _orch_dir() -> Path:
    # The same rule as state.root(): ORCH_DIR, else the default checkout.
    return Path(os.environ.get("ORCH_DIR") or os.path.expanduser("~/Projects/woodwork-orch"))


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


class Stop(Exception):
    """The run ends here, with this exit code (contracts §4)."""

    def __init__(self, code: int, why: str):
        super().__init__(why)
        self.code = code


class Usage(Exception):
    """Exit 2: the arguments, before anything runs."""


@dataclass
class Ctx:
    worktree: Path
    branch: str
    base: str                       # the GitHub base NAME (develop), F01
    upstream: str                   # owner/name of the upstream
    fork_remote: str
    fork_owner: str
    title: str = ""
    body: str = ""
    issue: str | None = None        # v1 flag, informative only
    gated_sha: str | None = None    # --gated-sha (v1: --reviewed-sha)
    expect_remote: str | None = None
    message: str | None = None
    dry_run: bool = False
    draft: bool = False
    update: bool = False
    run: Runner = field(default=real_run)
    first: bool = False
    ready: bool = False
    base_remote: str = "origin"
    fetch: bool = True
    item: str | None = None
    fetch_timeout: int = 120
    push_timeout: int = 600
    gh_timeout: int = 120
    gh_bin: str = field(default_factory=lambda: os.environ.get("GH_BIN") or "gh")
    orch_dir: Path = field(default_factory=_orch_dir)

    @property
    def mode(self) -> str:
        """create (no flag) | first | update | ready (--update --ready)."""
        if self.first:
            return "first"
        if self.update:
            return "ready" if self.ready else "update"
        return "create"

    @property
    def base_ref(self) -> str:
        return f"{self.base_remote}/{self.base}"

    @property
    def head_name(self) -> str:
        return f"{self.fork_owner}:{self.branch}"

    def git(self, *args, timeout=600) -> tuple[int, str, str]:
        return self.run(["git", *args], self.worktree, env=None, timeout=timeout)

    def out(self, *args, code: int, what: str) -> str:
        """stdout of a git command that must succeed, else Stop(code)."""
        rc, out, err = self.git(*args)
        if rc != 0:
            raise Stop(code, f"{what}: `git {' '.join(args)}` exited {rc}: {_short(err or out)}")
        return out

    def try_rev(self, spec: str) -> str | None:
        rc, out, _ = self.git("rev-parse", "--verify", "--quiet", spec)
        sha = out.strip()
        return sha if rc == 0 and HEX40.match(sha) else None

    def rev(self, spec: str, *, code: int = 6, what: str = "") -> str:
        sha = self.try_rev(spec)
        if sha is None:
            raise Stop(code, f"{what or spec}: `git rev-parse --verify {spec}` found no object")
        return sha

    def parents(self, sha: str) -> list[str] | None:
        rc, out, _ = self.git("rev-list", "--parents", "-n", "1", sha)
        parts = out.split()
        return parts[1:] if rc == 0 and parts and parts[0] == sha else None

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.git("merge-base", "--is-ancestor", a, b)[0] == 0

    def gh(self, *args) -> tuple[int, str, str]:
        return self.run([self.gh_bin, *args], self.worktree, env=None, timeout=self.gh_timeout)


def _short(text: str, n: int = 400) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n] + " …"


def _later(a, b):
    """The furthest of two `resumed` marks."""
    return b if RESUMED_RANK.get(b, 0) > RESUMED_RANK.get(a, 0) else a


def _same_body(a, b) -> bool:
    """The body read back equals the body sent, up to line endings and surrounding blank space
    (what v1 compared): a literal `@path`, a truncation or another text never passes."""
    def norm(s):
        return (s or "").replace("\r\n", "\n").strip()
    return norm(a) == norm(b)


def validate_body(body: str, files: list[str]) -> str | None:
    """The same rules `pr-checks.yml` applies, applied before the pull request exists."""
    if not (CLOSING.search(body) or NO_ISSUE.search(body)):
        return ("the body needs a line 'Closes #N' (or Fixes / Part of / Refs), "
                "or 'No issue: <reason>'")
    if any(VISIBLE.match(f) for f in files) and not PICTURE.search(body):
        return ("this change touches src/ or plugin.json: the body needs a screenshot "
                "(![...] or <img) or a line starting with 'No picture: '")
    return None


# --- S1: the base ------------------------------------------------------------------------------

def _flock_wait(fd: int, wait_s: float) -> bool:
    """flock(LOCK_EX), waiting at most wait_s (flock(2) has no timeout of its own)."""
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)


def fetch_base(ctx: Ctx) -> str:
    """S1 (F01, F38): one fetch of the base, under rules.FETCH_LOCK so that adopt, the gate and the
    publisher never fetch into the shared ref store at once; then the base as ONE sha."""
    if ctx.fetch:
        argv = rules.fetch_argv(ctx.base_remote, ctx.base)
        lock = ctx.orch_dir / rules.FETCH_LOCK
        try:
            lock.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o660)
        except OSError as exc:
            raise Stop(6, f"[S1] the fetch lock {lock} cannot be opened: {exc}")
        try:
            if not _flock_wait(fd, ctx.fetch_timeout):
                raise Stop(6, f"[S1] another fetch held {lock} for {ctx.fetch_timeout}s")
            rc, out, err = ctx.run(argv, ctx.worktree, env={"GIT_TERMINAL_PROMPT": "0"},
                                   timeout=ctx.fetch_timeout)
        finally:
            os.close(fd)  # closing the descriptor releases the flock
        if rc != 0:
            raise Stop(6, f"[S1] the base could not be fetched (`{' '.join(argv)}` exited {rc}): "
                          f"{_short(err or out)}")
    return ctx.rev(f"refs/remotes/{ctx.base_ref}^{{commit}}", code=6,
                   what=f"[S1] the base {ctx.base_ref}")


# --- S2..S5: the facts of the worktree ------------------------------------------------------------

def clean_head(ctx: Ctx) -> str:
    """S2: a clean tree (M13: rules.DIRTY_ARGV, untracked files count) on --branch (M11)."""
    rc, out, err = ctx.run(list(rules.DIRTY_ARGV), ctx.worktree, env=None, timeout=600)
    if rc != 0:
        raise Stop(6, f"[S2] `{' '.join(rules.DIRTY_ARGV)}` exited {rc}: {_short(err or out)}")
    if out.strip():
        raise Stop(1, "[S2] the tree has uncommitted changes or untracked files: commit or "
                      "discard them first (nothing was done):\n" + _short(out, 600))
    rc, out, _ = ctx.git("symbolic-ref", "--short", "HEAD")
    current = out.strip() if rc == 0 else ""
    if current != ctx.branch:
        raise Stop(1, f"[S2] the worktree has {current or 'a detached HEAD'} checked out, not "
                      f"{ctx.branch}: publishing it would push another line of work under "
                      f"{ctx.branch}'s name (nothing was done)")
    return ctx.rev("HEAD^{commit}", code=6, what="[S2] HEAD")


def gated_tree(ctx: Ctx, head: str) -> tuple[str, str | None]:
    """S3: the tree that was gated, and the gated commit when it is one."""
    if ctx.gated_sha:
        tree = ctx.rev(f"{ctx.gated_sha}^{{tree}}", code=6,
                       what=f"[S3] the gated sha {ctx.gated_sha}")
        return tree, ctx.try_rev(f"{ctx.gated_sha}^{{commit}}")
    return ctx.rev(f"{head}^{{tree}}", code=6, what="[S3] HEAD's tree"), None


def behind_of(ctx: Ctx, base_sha: str, head: str) -> int:
    """S4: how many commits of the base the branch lacks (0: up to date)."""
    rc, out, err = ctx.git("merge-base", "--is-ancestor", base_sha, head)
    if rc == 0:
        return 0
    if rc != 1:
        raise Stop(6, f"[S4] could not tell whether {ctx.branch} is behind {ctx.base_ref} "
                      f"(exit {rc}): {_short(err or out)}")
    n = ctx.out("rev-list", "--count", f"{head}..{base_sha}", code=6, what="[S4] behind").strip()
    if not n.isdigit():
        raise Stop(6, f"[S4] unreadable commit count {n!r}")
    return max(1, int(n))


def refuse_behind(ctx: Ctx, behind: int) -> Stop:
    return Stop(1, f"[S4] {ctx.branch} is behind {ctx.base_ref} by {behind} commit(s): rebase "
                   "first - a squash onto a newer base commits the old base's files as "
                   "deletions. Only a fix round (--update) publishes a branch behind its base "
                   "(nothing was done)")


def changed_files(ctx: Ctx, base_sha: str, head: str) -> list[str]:
    """S5: what THIS branch changed: the diff from the merge-base (`...`), NUL-separated so that
    no path is quoted or mangled."""
    out = ctx.out("diff", "--name-only", "-z", "--no-renames", f"{base_sha}...{head}", code=6,
                  what="[S5] the files of the branch")
    files = [f for f in out.split("\0") if f]
    if not files:
        raise Stop(1, f"[S5] {ctx.branch} changes nothing against {ctx.base_ref}")
    return files


# --- S7: the open pull request ----------------------------------------------------------------------

def _login(row) -> str | None:
    head = row.get("head") if isinstance(row, dict) else None
    repo = head.get("repo") if isinstance(head, dict) else None
    owner = repo.get("owner") if isinstance(repo, dict) else None
    login = owner.get("login") if isinstance(owner, dict) else None
    return login if isinstance(login, str) else None


def rows_for(rows, branch: str, owner: str) -> list[dict]:
    """F02: the rows whose head is <owner>:<branch>. A login is compared without case (two GitHub
    accounts never differ only by case); a branch name is compared exactly."""
    out = []
    for row in rows or []:
        if not isinstance(row, dict) or row.get("state", "open") != "open":
            continue
        head = row.get("head") if isinstance(row.get("head"), dict) else {}
        login = _login(row)
        if head.get("ref") == branch and login is not None and login.lower() == owner.lower():
            out.append(row)
    return out


def find_open_pr(ctx: Ctx) -> dict | None:
    """S7: (number, head sha, draft, base, body) of the open PR whose head is ours, or None."""
    rc, out, err = ctx.gh("api", "-X", "GET", f"repos/{ctx.upstream}/pulls",
                          "-f", f"head={ctx.head_name}", "-f", "state=open", "-f", "per_page=100")
    if rc != 0:
        raise Stop(6, f"[S7] the open pull requests of {ctx.upstream} could not be read "
                      f"(gh exited {rc}): {_short(err or out)}")
    try:
        rows = json.loads(out)
    except ValueError:
        raise Stop(6, f"[S7] the pull request lookup is not JSON: {_short(out, 200)}")
    if not isinstance(rows, list):
        raise Stop(6, f"[S7] the pull request lookup is not a list: {_short(out, 200)}")
    mine = rows_for(rows, ctx.branch, ctx.fork_owner)
    if len(mine) > 1:
        numbers = ", ".join(f"#{r.get('number')}" for r in mine)
        raise Stop(6, f"[S7] {len(mine)} open pull requests have the head {ctx.head_name}: "
                      f"{numbers}; a human decides which one is ours")
    if not mine:
        return None
    row = mine[0]
    number = row.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise Stop(6, f"[S7] the pull request row has no number: {_short(json.dumps(row), 200)}")
    base = (row.get("base") or {}).get("ref") if isinstance(row.get("base"), dict) else None
    if base != ctx.base:
        raise Stop(6, f"[S7] PR #{number} has the head {ctx.head_name} but targets {base}, not "
                      f"{ctx.base}: a human decides")
    body = row.get("body")
    return {"number": number, "draft": bool(row.get("draft")),
            "sha": (row.get("head") or {}).get("sha"), "base": base,
            "body": body if isinstance(body, str) else "",
            "url": row.get("html_url") or f"https://github.com/{ctx.upstream}/pull/{number}"}


def choose_path(mode: str, pr: dict | None, head_name: str = "this head") -> tuple[str, str | None]:
    """S7': what this run does, and what it found already done.
    create  + none: create;  + any: report it (existing).
    first   + none: create;  + draft: ready it;  + ready: the first publication already
            happened (a crash after the create): converge as an update, recorded `ready` (Minor 8).
    update  + none: 6 before anything moves (F03);  + any: update.
    ready (--update --ready) + none: 6;  + draft: ready it;  + ready: readied already."""
    if mode == "create":
        return ("existing", None) if pr else ("create", None)
    if mode == "first":
        if pr is None:
            return "create", None
        return ("ready", None) if pr["draft"] else ("ready", "readied")
    if pr is None:
        raise Stop(6, f"[S7] no open pull request has the head {head_name}: --update squashes and "
                      "pushes nothing without the PR it updates (F03)")
    if mode == "update":
        return "update", None
    return ("ready", None) if pr["draft"] else ("ready", "readied")


# --- S8..S12: the fork, the squash, the push ---------------------------------------------------------

def fork_head(ctx: Ctx, step: str = "S8") -> str:
    """The fork's head of the branch, "" when absent. The FULL ref is asked and matched exactly:
    `ls-remote <remote> <branch>` also matches refs/heads/<anything>/<branch>."""
    ref = f"refs/heads/{ctx.branch}"
    rc, out, err = ctx.run(["git", "ls-remote", "--heads", ctx.fork_remote, ref], ctx.worktree,
                           env={"GIT_TERMINAL_PROMPT": "0"}, timeout=ctx.fetch_timeout)
    if rc != 0:
        raise Stop(6, f"[{step}] the fork could not be read (`git ls-remote` exited {rc}): "
                      f"{_short(err or out)}")
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            if not HEX40.match(parts[0]):
                raise Stop(6, f"[{step}] unreadable ls-remote line {line!r}")
            return parts[0]
    return ""


def merge_base(ctx: Ctx, head: str, base_sha: str) -> str:
    """S9."""
    rc, out, err = ctx.git("merge-base", head, base_sha)
    sha = out.strip()
    if rc == 1:
        raise Stop(1, f"[S9] {ctx.branch} shares no history with {ctx.base_ref}")
    if rc != 0 or not HEX40.match(sha):
        raise Stop(6, f"[S9] `git merge-base` exited {rc}: {_short(err or out)}")
    return sha


def _matches(full: str, want: str) -> bool:
    """--expect-remote: "" means absent; otherwise a 7..40 hex prefix of the fork's sha."""
    return full == "" if want == "" else bool(full) and full.startswith(want)


def converged(ctx: Ctx, fork: str, mb: str, tree: str) -> bool:
    """S10 (F05): the fork already carries the publication: one commit on M with the gated tree."""
    if not fork or ctx.try_rev(f"{fork}^{{commit}}") != fork:
        return False
    return ctx.parents(fork) == [mb] and ctx.try_rev(f"{fork}^{{tree}}") == tree


def accounted_for(ctx: Ctx, fork: str, head: str, tree: str) -> bool:
    """Without --expect-remote (create, --first) the fork's head is replaced only when nothing of
    it would be lost: it is in this branch's history, it holds the gated tree already, or it is in
    the pre-squash head that ORIG_HEAD names (a re-run after the squash) whose tree is the gated
    one."""
    if ctx.is_ancestor(fork, head):
        return True
    if ctx.try_rev(f"{fork}^{{tree}}") == tree:
        return True
    orig = ctx.try_rev("ORIG_HEAD^{commit}")
    return bool(orig) and ctx.try_rev(f"{orig}^{{tree}}") == tree and ctx.is_ancestor(fork, orig)


def plan_push(ctx: Ctx, fork: str, head: str, mb: str, tree: str) -> tuple[str | None, bool]:
    """S10: (the lease value, converged). The lease is the fork head --expect-remote vouches for
    (B3); without one, the head read at S8 once this worktree accounts for it, or '' (absent)."""
    done = converged(ctx, fork, mb, tree)
    if ctx.expect_remote is not None:
        if _matches(fork, ctx.expect_remote):
            return fork, done
        if done:
            return None, True
        raise Stop(6, f"[S10] another writer: the fork's {ctx.branch} is at {fork or 'nothing'}, "
                      f"expected {ctx.expect_remote or 'nothing'}, and it is not this "
                      "publication (contracts §7.5); nothing was squashed or pushed")
    if done:
        return None, True
    if not fork:
        return "", False
    if accounted_for(ctx, fork, head, tree):
        return fork, False
    raise Stop(6, f"[S10] the fork's {ctx.branch} is at {fork}, which this worktree does not "
                  f"contain: pass --expect-remote {fork} to replace it (nothing was squashed or "
                  "pushed)")


def oldest_subject(ctx: Ctx, mb: str, head: str) -> str:
    """N12: the subject of the OLDEST commit of M..HEAD - a fix round keeps the PR's commit name."""
    out = ctx.out("log", "--reverse", "--topo-order", "--format=%s", f"{mb}..{head}", code=1,
                  what="[S11] the commit subjects")
    return out.split("\n", 1)[0].strip()


def squash(ctx: Ctx, head: str, mb: str, tree: str, message: str) -> str:
    """S11 (M12): one commit on M with the gated tree, by compare-and-swap. The index already holds
    T (S2 found the tree clean and S10' found HEAD's tree to be T), so nothing rewrites it - a
    command that did could drop a concurrent writer's staged change; the result is checked."""
    rc, out, err = ctx.git("commit-tree", tree, "-p", mb, "-m", message)
    new = out.strip()
    if rc != 0 or not HEX40.match(new):
        raise Stop(1, f"[S11] the squash commit could not be made (nothing moved): "
                      f"{_short(err or out)}")
    # ORIG_HEAD first: whatever happens next, the pre-squash head has a name.
    if ctx.git("update-ref", "ORIG_HEAD", head)[0] != 0:
        print(f"publish: [S11] warning: ORIG_HEAD not set; the pre-squash head is {head}",
              file=sys.stderr)
    ref = f"refs/heads/{ctx.branch}"
    rc, out, err = ctx.git("update-ref", "-m", f"publish.py: squash onto {mb[:12]}", ref, new, head)
    if rc != 0:
        raise Stop(6, f"[S11] {ctx.branch} moved while it was squashed (another writer?): "
                      f"{_short(err or out)}; nothing was pushed")
    now = ctx.rev("HEAD^{commit}", code=6, what="[S11] HEAD after the squash")
    if now != new or ctx.try_rev(f"{now}^{{tree}}") != tree:
        raise Stop(1, f"[S11] after the squash HEAD is {now}, not {new} with the gated tree; the "
                      f"pre-squash head is ORIG_HEAD {head}")
    rc, out, _ = ctx.run(list(rules.DIRTY_ARGV), ctx.worktree, env=None, timeout=600)
    if rc != 0 or out.strip():
        raise Stop(1, f"[S11] the worktree is not clean after the squash into {new} (the "
                      f"pre-squash head is ORIG_HEAD {head}):\n{_short(out, 600)}")
    return new


def classify_push(rc: int, out: str, err: str) -> int:
    """S12: a lease the fork no longer holds (or a push cut short) is 6 - another writer, or not
    known; any other refusal is a real failure (1)."""
    text = f"{out}\n{err}"
    if rc == 124 or "stale info" in text:
        return 6
    if "[rejected]" in text and "remote rejected" not in text:
        return 6
    return 1


def push(ctx: Ctx, sha: str, lease: str, progress: dict) -> None:
    """S12: the verified sha (not whatever HEAD is by now), with the lease, then read back.
    Once git accepts the push under the lease, the loop vouches for `sha` (QA-I-40): `progress`
    holds it BEFORE the read-back, so a read-back that fails still records fork_expect = sha
    (fork_read: false) instead of leaving the old head, which the next round would read as
    another writer."""
    argv = ["git", "push", f"--force-with-lease={ctx.branch}:{lease}", ctx.fork_remote,
            f"{sha}:refs/heads/{ctx.branch}"]
    pushed_at = _now_iso()
    rc, out, err = ctx.run(argv, ctx.worktree, env={"GIT_TERMINAL_PROMPT": "0"},
                           timeout=ctx.push_timeout)
    if rc != 0:
        code = classify_push(rc, out, err)
        why = (f"the fork's {ctx.branch} moved since it was read: the lease "
               f"{ctx.branch}:{lease or '(absent)'} was refused - another writer; nothing was "
               "overwritten" if code == 6 else "the push was refused")
        raise Stop(code, f"[S12] {why} (exit {rc}): {_short(err or out)}")
    progress.update(p=sha, facts=True,
                    fork={"expect": sha, "head": sha, "at": pushed_at, "read": False})
    read_at = _now_iso()
    after = fork_head(ctx, "S12")  # 6 when the fork cannot be read: the push is recorded anyway
    progress["fork"].update(head=after, at=read_at, read=True)
    if after != sha:
        raise Stop(1, f"[S12] the fork does not carry {sha} after the push: it has "
                      f"{after or 'nothing'}")


# --- S13: the pull request ----------------------------------------------------------------------------

def read_body(ctx: Ctx, number: int) -> str:
    rc, out, err = ctx.gh("api", f"repos/{ctx.upstream}/pulls/{number}")
    if rc != 0:
        raise Stop(6, f"[S13] PR #{number} could not be read back (gh exited {rc}): "
                      f"{_short(err or out)}")
    try:
        data = json.loads(out)
    except ValueError:
        raise Stop(6, f"[S13] PR #{number} read back is not JSON: {_short(out, 200)}")
    body = data.get("body") if isinstance(data, dict) else None
    return body if isinstance(body, str) else ""


def _tmp_file(text: str, suffix: str) -> str:
    fd, path = tempfile.mkstemp(prefix="publish-", suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def patch_body(ctx: Ctx, number: int) -> None:
    """contracts §9.3: a body is edited with `gh api -X PATCH` (`gh pr edit` fails on this repo)."""
    path = _tmp_file(json.dumps({"body": ctx.body}, ensure_ascii=False), ".json")
    try:
        rc, out, err = ctx.gh("api", "-X", "PATCH", f"repos/{ctx.upstream}/pulls/{number}",
                              "--input", path)
    finally:
        os.unlink(path)
    if rc != 0:
        raise Stop(6, f"[S13] the body of PR #{number} could not be written (gh exited {rc}): "
                      f"{_short(err or out)}")


def create_pr(ctx: Ctx) -> tuple[int, str, bool]:
    """(number, url, it already existed). The body goes in a file (`--body @file` would store the
    literal path, contracts §9.2)."""
    path = _tmp_file(ctx.body, ".md")
    try:
        argv = ["pr", "create", "--repo", ctx.upstream, "--base", ctx.base, "--head",
                ctx.head_name, "--title", ctx.title, "--body-file", path]
        if ctx.draft:
            argv.append("--draft")
        rc, out, err = ctx.gh(*argv)
    finally:
        os.unlink(path)
    if rc != 0:
        if "already exists" in f"{out}\n{err}":
            # A PR appeared between the lookup and the create (or a crashed run made it): it is
            # looked up, never created twice (F05).
            pr = find_open_pr(ctx)
            if pr is None:
                raise Stop(1, f"[S13] gh says a PR for {ctx.head_name} already exists, and the "
                              f"lookup finds none: {_short(err or out)}")
            if ctx.first and pr["draft"]:
                raise Stop(6, f"[S13] a draft PR #{pr['number']} appeared during the create: "
                              "run again (it takes the ready path)")
            return pr["number"], pr["url"], True
        if rc == 127:
            raise Stop(6, f"[S13] {ctx.gh_bin} is not installed")
        raise Stop(1, f"[S13] gh pr create failed (exit {rc}): {_short(err or out)}\n"
                      f"body was:\n{ctx.body}")
    m = re.search(r"/pull/(\d+)", out)
    if not m:
        raise Stop(6, f"[S13] the PR was created but its number could not be read: "
                      f"{_short(out, 300)}")
    number = int(m.group(1))
    return number, f"https://github.com/{ctx.upstream}/pull/{number}", False


# --- S14: the work record -------------------------------------------------------------------------

MEASURED = ("head", "head_tree", "dirty", "on_branch")  # written together, with measured_at (§1.4)


def item_record(ctx: Ctx) -> dict:
    """--item, before anything moves: the record the outcome will be written to. A publication
    that could not be recorded would be repeated blindly, so a missing record stops the run (6);
    a closed item, or a record of another branch or worktree, is refused (1). Read unlocked."""
    try:
        import state
        rec = state.read(f"work/{ctx.item}")
    except SystemExit as exc:  # StateError (6) / StateUsage (2), printed by state.py
        raise Stop(6, f"the work record of {ctx.item} could not be read (exit {exc.code}): nothing "
                      "was done")
    except Exception as exc:
        raise Stop(6, f"the work record of {ctx.item} could not be read: {exc}; nothing was done")
    if not isinstance(rec, dict):
        raise Stop(6, f"{ctx.item} has no work record (state/work/{ctx.item}.json): the outcome "
                      "could not be recorded, so nothing was done")
    if rec.get("closed"):
        outcome = (rec["closed"] or {}).get("outcome") if isinstance(rec["closed"], dict) else "?"
        raise Stop(1, f"{ctx.item} is closed ({outcome}): nothing to publish")
    if rec.get("branch") and rec["branch"] != ctx.branch:
        raise Stop(1, f"the work record of {ctx.item} is on {rec['branch']}, not {ctx.branch}: "
                      "nothing was done")
    if rec.get("worktree") and Path(rec["worktree"]).resolve() != ctx.worktree:
        raise Stop(1, f"the work record of {ctx.item} names the worktree {rec['worktree']}, not "
                      f"{ctx.worktree}: nothing was done")
    return rec


def measure_local(ctx: Ctx) -> dict | None:
    """The worktree after the publication, measured with NO lock held (M15), with the rules of
    work.measure: measured_at is taken before git runs, dirty is rules.DIRTY_ARGV's answer (M13),
    on_branch is HEAD == --branch (M11). None when git cannot tell (then no measurement is
    written)."""
    at = _now_iso()
    head = ctx.try_rev("HEAD^{commit}")
    tree = ctx.try_rev(f"{head}^{{tree}}") if head else None
    rc, out, _ = ctx.run(list(rules.DIRTY_ARGV), ctx.worktree, env=None, timeout=600)
    rc_b, out_b, _ = ctx.git("symbolic-ref", "--short", "-q", "HEAD")
    if not head or not tree or rc != 0 or rc_b not in (0, 1):
        return None
    porcelain = rules.parse_porcelain(out)
    return {"head": head, "head_tree": tree,
            "dirty": bool(porcelain["tracked"] or porcelain["untracked"]),
            "on_branch": rc_b == 0 and out_b.strip() == ctx.branch, "measured_at": at}


def _not_older(at, recorded) -> bool:
    """§1.4 monotonic fields: a value is replaced only by an observation taken after it."""
    return not (isinstance(recorded, str) and isinstance(at, str) and recorded > at)


def record(ctx: Ctx, *, published: dict | None, fork: dict | None, measured: dict | None,
           pr: int | None, action: str) -> None:
    """S14: ONE update of work/<K> (B3, Minor 8), made only of facts measured before it opened -
    nothing runs under the state lock (M15). `published` is None for the partial record a failure
    after a mutation leaves (what is already true: the pushed sha, the PR created).
    `fork` = {"expect": the sha the loop vouches for (pushed and accepted, or found converged),
    "head": what the fork was seen at, "at", "read": False when it could not be read back - then
    head is the accepted push itself (QA-I-40)}; None when this run learned nothing of the fork."""
    p = fork["expect"] if fork else None
    import state
    now = _now_iso()
    wrote = []

    def fn(rec):
        if not isinstance(rec, dict) or rec.get("closed"):
            return state.UNCHANGED
        if published is not None:
            rec["published"] = published
        if fork:
            rec["fork_expect"] = fork["expect"]  # B3: the loop vouches for what it pushed/found
            if _not_older(fork["at"], rec.get("fork_head_at")):
                rec["fork_head"], rec["fork_head_at"] = fork["head"], fork["at"]
                rec["fork_read"] = fork["read"]
        if measured and _not_older(measured["measured_at"], rec.get("measured_at")) \
                and any(rec.get(k) != measured[k] for k in MEASURED):
            rec.update(measured)
        if pr is not None:  # write-once: the first non-null value wins
            if rec.get("pr") is None:
                rec["pr"] = pr
            if rec.get("pr_known_since") is None:
                rec["pr_known_since"] = now
        wrote.append(True)
        return rec

    name = f"work/{ctx.item}"
    try:
        state.update(name, fn, action, item=ctx.item, sha=p, pr=pr,
                     mode=(published or {}).get("mode"))
    except SystemExit as exc:  # the state could not be written (printed by state.py)
        raise Stop(6, f"[S14] {name} could not be written (exit {exc.code}): the fork carries "
                      f"{p or 'what it carried'}, PR #{pr}; run again to record it")
    if not wrote:
        raise Stop(6, f"[S14] {name} is gone or closed: the publication (fork {p}, PR #{pr}) was "
                      "not recorded")


# --- the run -------------------------------------------------------------------------------------------

def publish(ctx: Ctx) -> dict:
    mode = ctx.mode
    if not ctx.worktree.is_dir():
        raise Stop(1, f"the worktree {ctx.worktree} does not exist")
    if not os.access(ctx.worktree, os.R_OK | os.X_OK):
        raise Stop(6, f"the worktree {ctx.worktree} cannot be entered (permissions): nothing "
                      "could be checked, nothing was done")
    item = item_record(ctx) if ctx.item else None                    # before anything moves
    base_sha = fetch_base(ctx)                                        # S1
    head = clean_head(ctx)                                            # S2
    tree, gated_commit = gated_tree(ctx, head)                        # S3
    behind = behind_of(ctx, base_sha, head)                           # S4
    if behind and mode == "create":
        raise refuse_behind(ctx, behind)
    files = changed_files(ctx, base_sha, head)                        # S5
    if mode in ("create", "first", "ready"):                          # S6
        why = validate_body(ctx.body, files)
        if why:
            raise Stop(1, f"[S6] {why} (nothing was done)")
    pr = find_open_pr(ctx)                                            # S7
    path, resumed = choose_path(mode, pr, ctx.head_name)
    if item is not None and pr is not None and item.get("pr") not in (None, pr["number"]):
        raise Stop(6, f"[S7] the work record of {ctx.item} names PR #{item['pr']}, the open PR of "
                      f"{ctx.head_name} is #{pr['number']}: a human decides (nothing was done)")
    out = {"mode": "create" if path == "existing" else path, "requested": mode,
           "base_ref": ctx.base_ref, "base_sha": base_sha, "behind": behind, "files": files,
           "tree": tree, "number": pr["number"] if pr else None, "url": pr["url"] if pr else None,
           "item": ctx.item}
    if path == "existing":                       # v1: reported, never duplicated, nothing recorded
        out.update(published=False, existing=True, head=pr["sha"], resumed=None,
                   body_matches=_same_body(pr["body"], ctx.body))
        if ctx.dry_run:
            out["dry_run"] = True
        return out
    if behind and path in ("create", "ready") and resumed is None:
        raise refuse_behind(ctx, behind)                              # S4, the first publication
    fork_at = _now_iso()
    fork = fork_head(ctx)                                             # S8
    mb = merge_base(ctx, head, base_sha)                              # S9
    lease, done = plan_push(ctx, fork, head, mb, tree)                # S10
    if path == "ready" and not pr["draft"] and not _same_body(pr["body"], ctx.body):
        # Round-2 note 8 (the coordinator's ruling): the loop never edits the body of a PR the
        # maintainer already sees. Our ready PR with another body than the reviewed one is a
        # human's call - before anything moves. What is true is recorded (the PR; the fork's
        # commit when it already is this publication), never `published`: no advance.
        if item is not None and not ctx.dry_run:
            seen = {"expect": fork, "head": fork, "at": fork_at, "read": True} if done else None
            record(ctx, published=None, fork=seen, measured=measure_local(ctx),
                   pr=pr["number"], action="publish:partial")
        raise Stop(1, f"[S7'] the open PR's body is not the reviewed body: PR #{pr['number']} is "
                      "ready (the maintainer sees it), so the loop does not edit it - a human "
                      "decides (nothing was squashed, pushed or edited)")
    if done:
        resumed = _later(resumed, "pushed")
    elif ctx.try_rev(f"{head}^{{tree}}") != tree:                     # S10'
        raise Stop(1, f"[S10'] the worktree's tree is not the gated tree: HEAD {head} does not "
                      f"hold the tree of {ctx.gated_sha}; gate HEAD again (nothing was squashed "
                      "or pushed)")
    single = done or ctx.parents(head) == [mb]
    commits = 0 if single else int(ctx.out("rev-list", "--count", f"{mb}..{head}", code=6,
                                           what="[S11] the commits").strip() or 0)
    message = None
    if not single:
        message = ctx.message or oldest_subject(ctx, mb, head)
        if not message:
            raise Stop(1, f"[S11] the oldest commit of {mb[:12]}..{head[:12]} has no subject: pass "
                          "--message (nothing was done)")
    out.update(merge_base=mb, fork_head_before=fork, lease=lease)
    if ctx.dry_run:
        out.update(dry_run=True, would_squash=commits, message=message, head=head,
                   resumed=resumed, body_ok=True if mode != "update" else None)
        return out
    # From here on things move. `progress` holds what is already TRUE (the squash moved the
    # branch, P = the fork's commit, the PR number): a failure later still records it (S14).
    progress = {"p": fork if done else None,
                "fork": {"expect": fork, "head": fork, "at": fork_at, "read": True} if done
                else None, "pr": pr["number"] if pr else None, "facts": done or pr is not None}
    try:
        resumed = _mutate(ctx, out, progress, path, pr, head, mb, tree, gated_commit, lease, done,
                          single, message, resumed)
    except Stop:
        if item is not None and progress["facts"]:
            try:
                record(ctx, published=None, fork=progress["fork"], measured=measure_local(ctx),
                       pr=progress["pr"], action="publish:partial")
            except Stop as also:
                print(f"publish: {also}", file=sys.stderr)
        raise
    out.update(squashed=commits, message=message, local_head=ctx.try_rev("HEAD^{commit}"))
    if item is not None:                                              # S14
        measured = measure_local(ctx)
        published = {"sha": progress["p"], "tree": tree, "at": _now_iso(), "pr": out["number"],
                     "mode": path, "base_sha": base_sha, "behind": behind, "resumed": resumed}
        record(ctx, published=published, fork=progress["fork"], measured=measured,
               pr=out["number"], action=f"publish:{path}")
        out["recorded"] = f"work/{ctx.item}"
    return out


def _mutate(ctx: Ctx, out: dict, progress: dict, path: str, pr: dict | None, head: str, mb: str,
            tree: str, gated_commit: str | None, lease: str | None, done: bool, single: bool,
            message: str | None, resumed: str | None) -> str | None:
    """S11-S13. `progress` says what is already true when a step fails: the squash moved the
    branch, P (the fork's commit, pushed now or found pushed), the PR number once one exists."""
    if not done:
        if single:
            if gated_commit and head != gated_commit:
                resumed = _later(resumed, "squashed")                 # S11, done by a run before
        else:
            head = squash(ctx, head, mb, tree, message)               # S11
            progress["facts"] = True
        push(ctx, head, lease, progress)                              # S12
    out["head"] = progress["p"]
    number = out["number"]                                            # S13
    if path == "update":
        out.update(updated=True, resumed=resumed)
        return resumed
    if path == "ready":
        if pr["draft"]:
            if not _same_body(pr["body"], ctx.body):
                patch_body(ctx, number)
            if not _same_body(read_body(ctx, number), ctx.body):
                raise Stop(1, f"[S13] the body read back is not the body sent (PR #{number}, "
                              "still a draft)")
            rc, o, e = ctx.gh("pr", "ready", str(number), "--repo", ctx.upstream)
            if rc != 0:
                raise Stop(6, f"[S13] PR #{number} has its body but could not be marked ready "
                              f"(gh exited {rc}): {_short(e or o)}")
            out["body_matches"] = True
        else:                         # already ready: never rewrite a body the maintainer sees
            out["body_matches"] = _same_body(pr["body"], ctx.body)
        out.update(published=True, ready=True, resumed=resumed)
        return resumed
    number, url, existed = create_pr(ctx)
    progress.update(pr=number, facts=True)
    if existed:
        resumed = _later(resumed, "created")
    out.update(number=number, url=url)
    if not _same_body(read_body(ctx, number), ctx.body):
        raise Stop(1, f"[S13] the body read back is not the body sent (PR #{number}): fix it with "
                      "gh api -X PATCH")
    out.update(published=True, resumed=resumed, body_matches=True)
    return resumed


# --- the command line -------------------------------------------------------------------------------

def ctx_from_args(a) -> Ctx:
    """Every usage rule, checked before anything runs (exit 2)."""
    if a.ready and not a.update:
        raise Usage("--ready goes with --update (it is the draft path of --first)")
    if a.draft and (a.first or a.update):
        raise Usage("--draft opens a draft claim in create mode only")
    gated = a.gated_sha or a.reviewed_sha
    for flag, value in (("--gated-sha", a.gated_sha), ("--reviewed-sha", a.reviewed_sha)):
        if value is not None and not SHA_ARG.match(value.lower()):
            raise Usage(f"{flag} must be a commit sha (7 to 40 hex digits), not {value!r}")
    if a.gated_sha and a.reviewed_sha and a.gated_sha.lower() != a.reviewed_sha.lower():
        raise Usage("--gated-sha and --reviewed-sha (its v1 name) name different commits")
    expect = a.expect_remote
    if expect is not None and expect != "" and not SHA_ARG.match(expect.lower()):
        raise Usage(f"--expect-remote must be the fork's sha (7 to 40 hex digits) or '' for "
                    f"'absent', not {expect!r}")
    if a.update and expect is None:
        raise Usage("--update needs --expect-remote <the fork head the loop vouches for>: the "
                    "lease of a fix round is never on a value read a second ago (B3)")
    if a.item is not None and not rules.valid_key(a.item):
        raise Usage(f"--item {a.item!r} is not a work item key")
    try:
        rules.fetch_argv(a.base_remote, a.base)
        rules.fetch_argv(a.fork_remote, a.branch)  # the one rule of a safe remote/branch name
    except ValueError as exc:
        raise Usage(str(exc))
    if not REPO_SLUG.match(a.upstream or ""):
        raise Usage(f"--upstream must be owner/name, not {a.upstream!r}")
    owner = a.fork_owner
    if owner is None:
        owner = (os.environ.get("FORK_REPO") or DEFAULT_FORK_REPO).split("/", 1)[0]
    if not LOGIN.match(owner or ""):
        raise Usage(f"the fork owner {owner!r} is not a GitHub login (--fork-owner, or FORK_REPO)")
    body = ""
    if not (a.update and not a.ready):                 # create, --first, --update --ready (N15)
        if not a.title:
            raise Usage("--title is required to open or ready a pull request")
        if not a.body_file:
            raise Usage("--body-file is required to open or ready a pull request")
        try:
            body = Path(a.body_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise Usage(f"--body-file {a.body_file}: {exc}")
    return Ctx(worktree=Path(a.worktree).resolve(), branch=a.branch, base=a.base,
               upstream=a.upstream, fork_remote=a.fork_remote, fork_owner=owner,
               title=a.title or "", body=body, issue=a.issue,
               gated_sha=gated.lower() if gated else None,
               expect_remote=expect.lower() if expect else expect, message=a.message,
               dry_run=a.dry_run, draft=a.draft, update=a.update, first=a.first,
               ready=a.ready, base_remote=a.base_remote, fetch=not a.no_fetch, item=a.item,
               fetch_timeout=_int_env("FETCH_TIMEOUT_S", 120))


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="publish.py", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Open, ready or update one of our pull requests (docs/loop-v2.md §7.1).",
        epilog="exit: 0 done or already done, 1 real failure, 2 usage, 6 could not check / "
               "another writer / no open PR to update")
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--branch", required=True)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--first", action="store_true",
                      help="the graph's first publication: create, or ready the draft claim")
    mode.add_argument("--update", action="store_true",
                      help="a fix round under the open PR: squash and push, never create")
    ap.add_argument("--ready", action="store_true",
                    help="with --update: the draft path of --first (body, then ready)")
    ap.add_argument("--item", help="the work item (its record is written by S14)")
    ap.add_argument("--gated-sha", help="the commit whose tree was gated")
    ap.add_argument("--reviewed-sha", help="the v1 name of --gated-sha")
    ap.add_argument("--expect-remote",
                    help="the fork head this publication replaces (required with --update)")
    ap.add_argument("--title")
    ap.add_argument("--body-file")
    ap.add_argument("--message", help="the squash commit's message (default: the oldest subject)")
    ap.add_argument("--issue", help="v1, informative")
    ap.add_argument("--draft", action="store_true", help="create mode: open it as the claim")
    ap.add_argument("--dry-run", action="store_true", help="stop before the squash, print the plan")
    ap.add_argument("--no-fetch", action="store_true", help="use the last fetched base")
    ap.add_argument("--base", default=os.environ.get("BASE_BRANCH") or "develop",
                    help="the GitHub base NAME (default $BASE_BRANCH)")
    ap.add_argument("--base-remote", default=os.environ.get("UPSTREAM_REMOTE") or "origin",
                    help="the upstream's git remote (default $UPSTREAM_REMOTE)")
    ap.add_argument("--upstream", default=os.environ.get("UPSTREAM_REPO") or DEFAULT_UPSTREAM)
    ap.add_argument("--fork-remote", default=os.environ.get("FORK_REMOTE") or "fork")
    ap.add_argument("--fork-owner", default=None, help="default: the owner of $FORK_REPO")
    a = ap.parse_args(argv)
    try:
        ctx = ctx_from_args(a)
    except Usage as u:
        print(f"publish: usage: {u}", file=sys.stderr)
        return 2
    try:
        res = publish(ctx)
    except Stop as s:
        print(f"publish: {s}", file=sys.stderr)
        return s.code
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
