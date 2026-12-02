#!/usr/bin/env python3
"""close.py - an item whose pull request (or issue) left GitHub's open list: confirm it, record
it, release what the loop holds for it, and delete nothing.

WHY: v1 read `prs[].merged`, a field nobody wrote (F19: `close` was unreachable), had no rule for a
PR closed without a merge (F51) and specified the closing twice (M16). A PR that leaves the
snapshot may only be a stale snapshot, so the decision is confirmed with one direct read of
GitHub before anything changes; the closing itself is the ONE rule every closer shares,
work.close_item (the lease released in the state only, the item's open manual, question and round
tasks and its new CodeRabbit tasks dismissed, `parked` cleared). Nothing is deleted (D4): the
worktree, the branch and the target dirs are a human's to remove, and this script says which.

WHAT (docs/loop-v2.md §7.4)
  1. GET repos/{UPSTREAM_REPO}/pulls/<pr> (state, merged, merged_at, closed_at); an item without a
     PR: GET repos/{UPSTREAM_REPO}/issues/<issue>.
  2. W:gone = {checked_at, state, merged, merged_at, closed_at}.
     open     -> only W:gone (the snapshot was stale: item_gone is False now), exit 0
     merged   -> outcome merged;  closed unmerged -> abandoned (F51);  issue closed -> issue-closed
  3. one transaction: W:gone and work.close_item(tx, K, outcome, "close", note). close.py writes no
     other field (Minor 6).
  4. it prints what a human may remove: the worktree, the branch, the build dirs.

USAGE
  python3 bin/close.py --item <key> [--dry-run]

ENVIRONMENT
  ORCH_DIR; GH_BIN (gh), UPSTREAM_REPO (TomasDJo/solidcraft-woodwork)

EXIT CODES
  0 closed, already closed (or closed meanwhile, by a human), or still open (W:gone recorded)
  1 no such item, an item with neither a PR nor an issue to confirm, or GitHub answered a 4xx
  other than 403/404/410/429
  2 usage   6 GitHub or the state could not be read (403, 429, 5xx, no network), or GitHub has
  no such PR or issue (404/410: W:gone.missing recorded, nothing concluded - RN-5)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import rules  # noqa: E402  valid_key
import state  # noqa: E402  the one writer of state/
import work  # noqa: E402  close_item, the one closing rule (M16)

DEFAULT_UPSTREAM = "TomasDJo/solidcraft-woodwork"
REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GH_TIMEOUT_S = 120


class CouldNotRead(Exception):
    """Exit 6: GitHub did not answer, or answered something that is not the object asked for."""


class Missing(Exception):
    """GitHub answered 404/410: it has no such pull request or issue (RN-5). Recorded as
    W:gone.missing, exit 6, and the runner escalates it as this item's problem."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class GitHubRefused(Exception):
    """Exit 1: a 4xx other than 403/429/404/410 - this item's problem, an attempt."""


HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")


def _status(stderr: str, stdout: str) -> int | None:
    found = HTTP_STATUS.findall(stderr or "")
    if found:
        return int(found[-1])
    try:
        doc = json.loads(stdout or "")
        return int(doc["status"]) if isinstance(doc, dict) and doc.get("status") else None
    except (ValueError, TypeError, KeyError):
        return None


def iso(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def upstream() -> str:
    repo = os.environ.get("UPSTREAM_REPO") or DEFAULT_UPSTREAM
    if not REPO_SLUG.match(repo):
        raise SystemExit(f"close: UPSTREAM_REPO {repo!r} is not owner/name")
    return repo


def gh_get(path: str) -> dict:
    """One `gh api -X GET <path>`: the JSON object, or CouldNotRead. Never the network itself: the
    gh binary is GH_BIN (a stub in the tests)."""
    argv = [os.environ.get("GH_BIN") or "gh", "api", "-X", "GET", path]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=GH_TIMEOUT_S,
                              stdin=subprocess.DEVNULL,
                              env=dict(os.environ, GH_PROMPT_DISABLED="1"))
    except (OSError, subprocess.SubprocessError) as exc:
        raise CouldNotRead(f"gh api {path}: {exc}") from exc
    if proc.returncode != 0:
        why = (proc.stderr or proc.stdout).strip().splitlines()
        message = f"gh api {path} exited {proc.returncode}: {why[-1] if why else ''}"
        status = _status(proc.stderr, proc.stdout)
        if status in (404, 410):
            raise Missing(status, message)
        if status is not None and 400 <= status < 500 and status not in (403, 429):
            raise GitHubRefused(message)
        raise CouldNotRead(message)   # 403, 429, 5xx or no answer: GitHub cannot be used now
    try:
        doc = json.loads(proc.stdout)
    except ValueError as exc:
        raise CouldNotRead(f"gh api {path}: the answer is not JSON: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("state") not in ("open", "closed"):
        raise CouldNotRead(f"gh api {path}: the answer has no open/closed state")
    return doc


def confirm(rec: dict, now: float) -> tuple[dict, str | None, str]:
    """(W:gone, outcome or None when still open, note) from one read of GitHub."""
    repo = upstream()
    if rec.get("pr") is not None:
        n = int(rec["pr"])
        doc = gh_get(f"repos/{repo}/pulls/{n}")
        merged = bool(doc.get("merged") or doc.get("merged_at"))
        what = f"PR #{n}"
    elif rec.get("issue") is not None:
        n = int(rec["issue"])
        doc = gh_get(f"repos/{repo}/issues/{n}")
        merged = False
        what = f"issue #{n}"
    else:
        raise work.Refused(f"{rec.get('key')} has neither a pull request nor an issue to confirm")
    gone = {"checked_at": iso(now), "state": doc["state"], "merged": merged,
            "merged_at": doc.get("merged_at"), "closed_at": doc.get("closed_at")}
    if doc["state"] == "open":
        return gone, None, f"{what} is open"
    if rec.get("pr") is not None:
        if merged:
            return gone, "merged", f"{what} merged at {doc.get('merged_at') or '?'}"
        return gone, "abandoned", f"{what} closed without merge at {doc.get('closed_at') or '?'}"
    return gone, "issue-closed", f"{what} closed at {doc.get('closed_at') or '?'}"


def _with_gone(rec: dict, gone: dict) -> dict:
    rec = dict(rec)
    rec["gone"] = gone
    return rec


def run(key: str, dry_run: bool, now: float | None = None) -> int:
    now = time.time() if now is None else now
    rec = state.read(f"work/{key}")
    if rec is None:
        raise work.Refused(f"no work item {key}")
    if not isinstance(rec, dict):
        raise work.CouldNotCheck(f"state/work/{key}.json is not an object")
    if rec.get("closed"):
        print(f"{key} is already closed ({rec['closed'].get('outcome')}): nothing to do")
        return 0
    try:
        gone, outcome, note = confirm(rec, now)
    except Missing as exc:
        return missing(key, rec, exc, now, dry_run)
    if dry_run:
        print(f"{key}: {note}; would record gone={json.dumps(gone, sort_keys=True)}"
              + (f" and close it as {outcome}" if outcome else "") + " (dry run: nothing written)")
        return 0
    with state.transaction("close", item=key) as tx:
        current = tx.read(f"work/{key}")
        if not isinstance(current, dict):
            raise work.Refused(f"no work item {key}")
        if current.get("closed"):
            print(f"{key} was closed meanwhile ({current['closed'].get('outcome')})")
            return 0
        tx.write(f"work/{key}", _with_gone(current, gone), "close:gone", item=key,
                 state=gone["state"], merged=gone["merged"])
        done = work.close_item(tx, key, outcome, "close", note) if outcome else None
    if outcome is None:
        print(f"{key}: {note}: the snapshot was stale; W:gone recorded, nothing closed")
        return 0
    print(f"{key} closed: {outcome} ({note})"
          + (f"; released {', '.join(done['released'])}" if done["released"] else "")
          + (f"; dismissed {', '.join(done['dismissed'])}" if done["dismissed"] else ""))
    print("deleted nothing (D4). A human may remove, once sure:")
    print(f"  the worktree   {rec.get('worktree') or '-'}")
    print(f"  the branch     {rec.get('branch') or '-'} (local, and on the fork)")
    print(f"  build dirs     under {state.root() / 'targets'} that only this item used")
    return 0


def missing(key: str, rec: dict, exc: Missing, now: float, dry_run: bool) -> int:
    """RN-5 (the coordinator's ruling): GitHub has no such PR or issue. W:gone records it
    missing, and nothing is concluded: not merged, not abandoned - a human decides (the runner
    escalates one question and backs off only this node)."""
    gone = {"checked_at": iso(now), "state": None, "merged": False, "merged_at": None,
            "closed_at": None, "missing": True, "status": exc.status}
    what = f"PR #{rec.get('pr')}" if rec.get("pr") is not None else f"issue #{rec.get('issue')}"
    if not dry_run:
        closed = []

        def fn(current):
            if not isinstance(current, dict):
                raise work.Refused(f"no work item {key}")
            if current.get("closed"):
                closed.append(current["closed"])
                return state.UNCHANGED
            return _with_gone(current, gone)
        state.update(f"work/{key}", fn, "close:gone", item=key, missing=True, status=exc.status)
        if closed:
            # closed meanwhile (a human's abandon): theirs stands, and there is nothing to back off
            outcome = closed[0].get("outcome") if isinstance(closed[0], dict) else closed[0]
            print(f"{key} was closed meanwhile ({outcome})")
            return 0
    print(f"{key}: GitHub has no {what} (HTTP {exc.status}): recorded as missing; nothing is "
          "concluded - a human decides (work.py close --abandon, or resume)"
          + (" (dry run: nothing written)" if dry_run else ""), file=sys.stderr)
    return 6


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="close.py", description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__[__doc__.index("USAGE"):])
    ap.add_argument("--item", required=True, help="the work item key (pr-340, issue-380, ...)")
    ap.add_argument("--dry-run", action="store_true", help="read GitHub, write nothing")
    args = ap.parse_args(argv)  # a usage error exits 2, --help exits 0
    if not rules.valid_key(args.item):
        ap.error(f"--item {args.item!r} is not a work item key")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        return run(args.item, args.dry_run)
    except (work.Refused, GitHubRefused) as exc:
        print(f"close: {exc}", file=sys.stderr)
        return 1
    except (work.CouldNotCheck, CouldNotRead) as exc:
        print(f"close: could not check: {exc}", file=sys.stderr)
        return 6


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
