#!/usr/bin/env python3
"""reply.py - answer each finding of a fix round in its own thread: the sha that fixed it, or the
reason it was not changed.

WHY: a finding nobody answers stays open for the reviewer, and for triage it is still new work. The
answer must land where the finding lives (F20's reply node): an inline review comment is answered
IN ITS THREAD, at the thread's root (GitHub accepts no reply to a reply); a review body or a
conversation comment has no thread, so the answer is a conversation comment that quotes the
finding's first line and gives its URL - the explicit reference triage reads as "answered" (F45,
contract C19). The route comes from the task's `source` (M9), never from its id prefix: triage
gives `cr-` to inline and conversation findings alike, and a conversation finding posted to the
replies endpoint is a 404 that used to back GitHub off for every item. A crash between a POST and
its record must not post twice, and on a busy PR our reply may be on page 2 (M10): before posting,
every page is re-read (--paginate) for a comment of ours carrying this reply's marker, which names
the task and the published sha. A round holds CodeRabbit findings only: a maintainer comment is
never answered by the loop (Q2).

WHAT (docs/loop-v2.md §7.4)
  For each round task with an outcome and no W:round.replies entry:
    body     "Fixed in <sha7>: <note>" | "Not changed: <reason>", a blank line, then
             <!-- woodwork-orch reply task=<id> sha=<published sha|none> -->
    inline   GET --paginate repos/{u}/pulls/{pr}/comments, then
             POST repos/{u}/pulls/{pr}/comments/<in_reply_to_id or id>/replies
    review, conversation
             GET --paginate repos/{u}/issues/{pr}/comments, then POST repos/{u}/issues/{pr}/comments
             whose first line quotes the finding's first line that is not markup (OB-2: HTML
             comments, empty lines, code fences and tag-only lines are skipped) and whose
             second line is its URL
  A comment of ours (the owner of FORK_REPO) whose marker matches (task id, published sha), on
  any page, is recorded and not posted. Every POST is `gh api -X POST <path> --input <file>`.
  Each reply is recorded at once, W:round.replies[id] = {comment_id, url, at}, so a re-run after a
  failure continues where this one stopped.

USAGE
  python3 bin/reply.py --item <key> [--dry-run]

ENVIRONMENT
  ORCH_DIR; GH_BIN (gh), UPSTREAM_REPO (TomasDJo/solidcraft-woodwork), FORK_REPO
  (vdirienzo/solidcraft-woodwork: its owner is "ours")

EXIT CODES
  0 every answer is recorded (or nothing to answer)
  1 a contract violation (a task that is not a CodeRabbit finding; a `fixed` task while no
    publication of this round may be cited - M-1: rules.published_for_round, and the fork still
    carrying it; no such item) or GitHub answered a 4xx other than 403/429 (this item's problem:
    an attempt, never the global GitHub backoff, Minor 17)
  2 usage
  6 GitHub unreadable or unwritable (403, 429, 5xx, no network; what was posted is recorded) or
    the state could not be read
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import rules  # noqa: E402  task_source, TASK_KINDS_FOR_ROUNDS, valid_key
import state  # noqa: E402  the one writer of state/

DEFAULT_UPSTREAM = "TomasDJo/solidcraft-woodwork"
DEFAULT_FORK = "vdirienzo/solidcraft-woodwork"
REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MARKER = re.compile(r"<!--\s*woodwork-orch reply task=(\S+) sha=(\S+)\s*-->")
HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")
GH_TIMEOUT_S = 120


class Refused(Exception):
    """Exit 1: understood, and refused (a contract violation, or a 4xx that is this item's)."""


class GitHubError(Exception):
    """GitHub said no (code 1: a 4xx other than 403/429) or could not be read (code 6)."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def iso(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def _repo(name: str, default: str) -> str:
    repo = os.environ.get(name) or default
    if not REPO_SLUG.match(repo):
        raise Refused(f"{name} {repo!r} is not owner/name")
    return repo


# --------------------------------------------------------------------------- GitHub, through gh

def _code_for(stderr: str, stdout: str) -> int:
    """1 for a 4xx that is about this item (a thread or a PR that is not there), 6 for everything
    that says "GitHub cannot be used now": 403 (rate limit), 429, 5xx, or no status at all."""
    found = HTTP_STATUS.findall(stderr or "")
    status = int(found[-1]) if found else None
    if status is None:
        try:
            doc = json.loads(stdout or "")
            status = int(doc.get("status")) if isinstance(doc, dict) and doc.get("status") else None
        except (ValueError, TypeError):
            status = None
    if status is not None and 400 <= status < 500 and status not in (403, 429):
        return 1
    return 6


def gh(*args: str, input_doc: dict | None = None) -> str:
    """One `gh api ...`; its stdout, or GitHubError. The body of a POST goes through a file
    (--input): an argument would be visible in `ps` and limited in size."""
    argv = [os.environ.get("GH_BIN") or "gh", "api", *args]
    tmp = None
    try:
        if input_doc is not None:
            fd, tmp = tempfile.mkstemp(prefix="woodwork-reply-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(input_doc, fh, ensure_ascii=False)
            argv += ["--input", tmp]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=GH_TIMEOUT_S,
                                  stdin=subprocess.DEVNULL,
                                  env=dict(os.environ, GH_PROMPT_DISABLED="1"))
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitHubError(6, f"gh api {' '.join(args)}: {exc}") from exc
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    if proc.returncode != 0:
        why = (proc.stderr or proc.stdout).strip().splitlines()
        raise GitHubError(_code_for(proc.stderr, proc.stdout),
                          f"gh api {' '.join(args)} exited {proc.returncode}: "
                          f"{why[-1] if why else ''}")
    return proc.stdout


def json_values(text: str) -> list:
    """Every JSON value in text, in order: `gh api --paginate` joins the pages of an array into
    one array, but pages that come back to back ([..][..]) must read the same."""
    decoder, out, i = json.JSONDecoder(), [], 0
    text = text or ""
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return out
        value, i = decoder.raw_decode(text, i)
        out.append(value)


def listing(path: str) -> list[dict]:
    """Every comment of a listing, every page."""
    try:
        values = json_values(gh("--paginate", "-X", "GET", path, "-f", "per_page=100"))
    except ValueError as exc:
        raise GitHubError(6, f"gh api {path}: the answer is not JSON: {exc}") from exc
    rows = []
    for value in values:
        if isinstance(value, list):
            rows.extend(r for r in value if isinstance(r, dict))
        else:
            raise GitHubError(6, f"gh api {path}: a page is not a list")
    return rows


def post(path: str, body: str) -> dict:
    text = gh("-X", "POST", path, input_doc={"body": body})
    try:
        made = json.loads(text)
    except ValueError as exc:
        raise GitHubError(6, f"POST {path}: the answer is not JSON (the reply may exist: a re-run "
                             f"finds its marker): {exc}") from exc
    if not isinstance(made, dict) or made.get("id") is None:
        raise GitHubError(6, f"POST {path}: the answer names no comment")
    return made


# --------------------------------------------------------------------------- the round

def citable_sha(rec: dict) -> str | None:
    """The sha a reply may cite (M-1, round 2a): THIS round's publication - made at or after
    round.taken_at for the tree the item has (rules.published_for_round, the one rule reply,
    task.py done and the engine share) - and still the fork's head (someone else may have pushed
    over it). None: nothing this round published may be cited."""
    pub = rec.get("published") if isinstance(rec.get("published"), dict) else {}
    if rules.published_for_round(rec) is not True:
        return None
    sha = pub.get("sha")
    return sha if sha and sha == rec.get("fork_head") else None


def _login(comment: dict) -> str:
    user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
    return str(user.get("login") or comment.get("author") or "")


def _ours_with_marker(rows: list[dict], owner: str, task_id: str, sha: str) -> dict | None:
    for row in rows:
        if _login(row) != owner:
            continue
        for tid, at in MARKER.findall(str(row.get("body") or "")):
            if tid == task_id and at == sha:
                return row
    return None


def _comment_id(task_id: str) -> int | None:
    tail = str(task_id).rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else None


FENCE = re.compile(r"^\s*(```|~~~)")
TAG = re.compile(r"<[^>]*>")


def _first_line(text) -> str:
    """The first line of a finding that says something, verbatim (OB-2): every real CodeRabbit
    body starts with `<!-- coderabbit-ai-generated:v1 -->`, a line all its findings share, so
    HTML comments (one line or several), empty lines, code fences and what they hold, and lines
    with no letter or digit once the tags are gone (`<details>`, `---`) are skipped."""
    in_comment = in_fence = False
    for line in str(text or "").splitlines():
        if in_comment:
            in_comment = "-->" not in line
            continue
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        visible = re.sub(r"<!--.*?-->", "", line)
        if "<!--" in visible:              # a comment that opens here and closes further down
            in_comment = True
            visible = visible.split("<!--", 1)[0]
        if re.search(r"[^\W_]", TAG.sub("", visible)):
            return line.strip()
    return ""


def _find(rows, cid) -> dict | None:
    return next((r for r in rows or [] if isinstance(r, dict) and r.get("id") == cid), None)


def _snapshot_entry(snapshot: dict, source: str, pr: int, cid) -> dict | None:
    mapping = snapshot.get({"inline": "pr_comments", "review": "pr_reviews",
                            "conversation": "issue_comments"}[source])
    rows = mapping.get(str(pr)) if isinstance(mapping, dict) else None
    return next((r for r in rows or [] if isinstance(r, dict) and str(r.get("id")) == str(cid)),
                None)


class Round:
    """The replies of one round, built and posted in the round's order."""

    def __init__(self, key: str, rec: dict, queue: list, dry_run: bool):
        self.key, self.rec, self.dry_run = key, rec, dry_run
        self.rnd = rec["round"]
        self.repo = _repo("UPSTREAM_REPO", DEFAULT_UPSTREAM)
        self.owner = _repo("FORK_REPO", DEFAULT_FORK).split("/")[0]
        self.pr = rec.get("pr")
        self.by_id = {str(t.get("id")): t for t in queue if isinstance(t, dict)}
        self.lists: dict[str, list] = {}
        self._snapshot = None

    def todo(self) -> list[str]:
        outcomes = self.rnd.get("outcomes") or {}
        replies = self.rnd.get("replies") or {}
        return [tid for tid in self.rnd.get("tasks") or [] if tid in outcomes
                and tid not in replies]

    def check(self, todo: list[str]) -> str | None:
        """The contract, checked before anything is posted. Returns the sha to cite (None: no
        current publication, which only a round of dismissals may have)."""
        outcomes = self.rnd.get("outcomes") or {}
        for tid in todo:
            task = self.by_id.get(tid)
            if task is None:
                raise Refused(f"round task {tid} is not in the queue: nothing posted")
            if task.get("kind") not in rules.TASK_KINDS_FOR_ROUNDS:
                raise Refused(f"{tid} is a {task.get('kind')} task: a round holds CodeRabbit "
                              "findings only and the loop never answers a maintainer (Q2); "
                              "nothing posted")
            if (outcomes.get(tid) or {}).get("outcome") not in ("fixed", "dismissed"):
                raise Refused(f"{tid}: outcome {outcomes.get(tid)!r} is neither fixed nor "
                              "dismissed: nothing posted")
        if self.pr is None:
            raise Refused(f"{self.key} has no pull request to answer on")
        sha = citable_sha(self.rec)
        fixed = [t for t in todo if outcomes[t].get("outcome") == "fixed"]
        if fixed and sha is None:
            raise Refused(f"{', '.join(fixed)} fixed, but no publication of this round may be "
                          "cited (rules.published_for_round, and the fork still carrying it): "
                          "there is no sha to cite; nothing posted")
        return sha

    def snapshot(self) -> dict:
        if self._snapshot is None:
            snap = state.read("snapshot", {})
            self._snapshot = snap if isinstance(snap, dict) else {}
        return self._snapshot

    def rows(self, where: str) -> list[dict]:
        if where not in self.lists:
            path = (f"repos/{self.repo}/pulls/{self.pr}/comments" if where == "inline"
                    else f"repos/{self.repo}/issues/{self.pr}/comments")
            self.lists[where] = listing(path)
        return self.lists[where]

    def text(self, tid: str, sha: str | None) -> str:
        out = (self.rnd.get("outcomes") or {})[tid]
        note = str(out.get("note") or "").strip()
        if out.get("outcome") == "fixed":
            return f"Fixed in {sha[:7]}" + (f": {note}" if note else ".")
        return f"Not changed: {note or 'no reason was recorded'}"

    def finding(self, task: dict, source: str, cid) -> tuple[str, str]:
        """(first line, URL) of a review or conversation finding: the issue comments just read,
        else the snapshot, else (for a review) GitHub's review itself."""
        found = _find(self.rows("issue"), cid) if source == "conversation" else None
        found = found or _snapshot_entry(self.snapshot(), source, self.pr, cid)
        if found is None and source == "review" and cid is not None:
            try:
                found = json.loads(gh("-X", "GET",
                                      f"repos/{self.repo}/pulls/{self.pr}/reviews/{cid}"))
            except ValueError as exc:
                raise GitHubError(6, f"review {cid}: the answer is not JSON: {exc}") from exc
        found = found if isinstance(found, dict) else {}
        url = found.get("html_url") or found.get("url") or task.get("source_url") or ""
        return _first_line(found.get("body")), str(url)

    def one(self, tid: str, sha: str | None) -> dict:
        """The reply of one task: found (posted before) or posted now. Returns {id, url}."""
        task = self.by_id[tid]
        source = rules.task_source(task)
        where = "inline" if source == "inline" else "issue"
        cited = sha or "none"
        marker = f"<!-- woodwork-orch reply task={tid} sha={cited} -->"
        rows = self.rows(where)
        found = _ours_with_marker(rows, self.owner, tid, cited)
        if found is not None:
            print(f"{tid}: already answered ({found.get('html_url') or found.get('id')}): "
                  "recorded, not posted again")
            return {"id": found.get("id"), "url": found.get("html_url") or found.get("url")}
        cid = _comment_id(tid)
        text = self.text(tid, sha)
        if where == "inline":
            if cid is None:
                raise Refused(f"{tid}: no comment id in the task id: the thread cannot be named")
            head = _find(rows, cid) or {}
            root = head.get("in_reply_to_id") or cid
            path = f"repos/{self.repo}/pulls/{self.pr}/comments/{root}/replies"
            body = f"{text}\n\n{marker}"
        else:
            first, url = self.finding(task, source, cid)
            lead = [f"> {first}"] if first else []
            lead += [url] if url else []
            path = f"repos/{self.repo}/issues/{self.pr}/comments"
            body = "\n".join(lead) + ("\n\n" if lead else "") + f"{text}\n\n{marker}"
        if self.dry_run:
            print(f"{tid}: would POST {path}\n" + "\n".join(f"    {x}" for x in body.splitlines()))
            return {}
        made = post(path, body)
        rows.append(made)
        print(f"{tid}: answered ({made.get('html_url') or made.get('id')})")
        return {"id": made.get("id"), "url": made.get("html_url") or made.get("url")}


def record(key: str, number, tid: str, made: dict, now: float | None = None) -> None:
    """W:round.replies[tid], at once: a later failure must not lose what was posted."""
    entry = {"comment_id": made.get("id"), "url": made.get("url"), "at": iso(now)}

    def fn(rec):
        rnd = rec.get("round") if isinstance(rec, dict) else None
        if not isinstance(rnd, dict) or rnd.get("n") != number or rnd.get("closed_at"):
            return state.UNCHANGED   # the round changed meanwhile: its own run answers it
        if (rnd.get("replies") or {}).get(tid):
            return state.UNCHANGED
        rnd["replies"] = {**(rnd.get("replies") or {}), tid: entry}
        return rec

    state.update(f"work/{key}", fn, "reply:recorded", item=key, task=tid,
                 comment_id=entry["comment_id"])


def run(key: str, dry_run: bool) -> int:
    rec = state.read(f"work/{key}")
    if rec is None:
        raise Refused(f"no work item {key}")
    if not isinstance(rec, dict):
        raise state.StateError(f"state/work/{key}.json is not an object")
    rnd = rec.get("round") if isinstance(rec.get("round"), dict) else None
    if not rnd or rnd.get("closed_at") is not None:
        print(f"{key}: no open round: nothing to answer")
        return 0
    queue = state.read("queue", [])
    if not isinstance(queue, list):
        raise state.StateError("state/queue.json is not a list of tasks")
    r = Round(key, rec, queue, dry_run)
    todo = r.todo()
    if not todo:
        print(f"{key}: round {rnd.get('n')}: every task with an outcome is answered")
        return 0
    sha = r.check(todo)
    for tid in todo:
        made = r.one(tid, sha)
        if not dry_run:
            record(key, rnd.get("n"), tid, made)
    if dry_run:
        print("dry run: nothing posted, nothing written")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="reply.py", description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__[__doc__.index("USAGE"):])
    ap.add_argument("--item", required=True, help="the work item key (pr-340, ...)")
    ap.add_argument("--dry-run", action="store_true", help="read GitHub, post and write nothing")
    args = ap.parse_args(argv)  # a usage error exits 2, --help exits 0
    if not rules.valid_key(args.item):
        ap.error(f"--item {args.item!r} is not a work item key")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        return run(args.item, args.dry_run)
    except Refused as exc:
        print(f"reply: {exc}", file=sys.stderr)
        return 1
    except GitHubError as exc:
        print(f"reply: {'GitHub refused' if exc.code == 1 else 'could not check'}: {exc}",
              file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
