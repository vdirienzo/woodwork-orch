#!/usr/bin/env python3
"""triage.py - read CodeRabbit's three sources and the maintainer's comments, queue what is new.

WHY: a CodeRabbit finding lives in one of three places (docs/contracts.md §6):
      1. pulls/<n>/comments  - the inline findings, with a path and a line;
      2. pulls/<n>/reviews   - the review body, which carries the findings outside the diff;
      3. issues/<n>/comments - the conversation (a PR's conversation is an issue's comments).
    GitHub cannot post the outside-diff findings inline, so reading only one source loses them.
    A finding we already answered is not work; one we did not answer is, however old it is. This
    script is the one place that decides which is which.

WHAT: reads state/snapshot.json (contracts §6), classifies every finding, prints a human report
    grouped by pull request (newest push first), and merges the tasks into state/queue.json.
    Queue ids are stable, so a second run never duplicates a task, and an existing task keeps its
    status, note, holder (taken_by/taken_at) and done_sha (docs/loop-v2.md §7.3).

  answered, thread by thread (F45)
    an inline finding is answered by a later comment of ours IN ITS THREAD (`in_reply_to_id`;
    a snapshot without the field: the same path and the same line); a review or conversation
    finding by a later comment or review of ours that REFERS to it - its URL, its decimal id, or
    a quoted line (`> …`, 20 chars or more) of its body that no other finding of the PR holds,
    markup never (reply.py quotes the first non-markup line, contract C19; OB-2). Any later
    comment of ours is no longer an answer to everything before it. A maintainer comment is
    answered in its own thread or conversation (OB-7).
  thread replies
    CodeRabbit's own replies inside a thread (`in_reply_to_id` set: "thanks, that addresses
    it", an analysis chain) are the follow-up of the thread's finding, not findings: they are
    listed as `reply` and not queued (an acknowledgement would start a fix round, whose answer
    would draw the next acknowledgement). CodeRabbit's walkthrough comment (its body says
    "summarize by coderabbit.ai") is no finding either (B6).
  stale (F46)
    a finding older than the PR's last push that is not answered is queued `new` with
    `stale: true` (the push may not have addressed it): lower priority, never dropped.
  legacy (B6)
    a finding created at or before the first v2 triage run's cutoff is queued `legacy: true,
    stale: true`: what v1 left behind never starts a round by itself (rules.tasks_ready_for).
    That first run also flags every CodeRabbit task already `new` in the queue with no `legacy`
    field (the v1 tasks), with one `triage:legacy` history line that counts them, in the same
    transaction: activating v2 starts no automatic round and no public reply on a finding from
    before v2.
    The cutoff, marks.triage.legacy_before, is set by the first run that finds no
    marks.triage (or one without the key) to the fetched_at of the snapshot it read, and passed
    again at every mark. `legacy` is written when triage creates a task, never on an existing
    one (a task v1 queued has none, and reads false); task.py promote clears it for good.
  source (M9)
    every CodeRabbit and maintainer task says where it came from: inline | review |
    conversation (a task v1 queued gets the one rules.task_source infers: crrev- is review, with
    a path inline, else conversation).
  owners (N11)
    "ours" is the owner of FORK_REPO, the maintainer the owner of UPSTREAM_REPO.

  The watermark (F12): the snapshot's version is captured BEFORE it is read and recorded with
  state.mark("triage") in the same transaction as the queue merge, on every successful run,
  also when the queue did not change - that is how the engine knows this snapshot was triaged.
  The queue is read and written under one lock (F34): a `task.py done` during a triage is kept.

USAGE
  python3 bin/triage.py [--snapshot FILE] [--dry-run] [--max-age-min N]

ENVIRONMENT
  TRIAGE_MAX_AGE_MIN (60): a snapshot older than this is not a clean triage (N6: its own name;
  SNAPSHOT_MAX_AGE_MIN is the snapshot node's). FORK_REPO, UPSTREAM_REPO, ORCH_DIR.

EXIT CODES
  0 ok   2 usage   6 could not check (no snapshot, stale snapshot, unreadable state)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_ROOT = os.environ.get("ORCH_DIR") or os.path.expanduser("~/Projects/woodwork-orch")
DEFAULT_MAX_AGE_MIN = 60
PUSHED_ISSUE = re.compile(r"^fix/(\d+)-")
SUMMARY_MARK = "summarize by coderabbit.ai"   # CodeRabbit's walkthrough comment (B6)
TRIAGE_KINDS = ("coderabbit", "maintainer")    # the tasks triage writes; manual/question: never
PROTECTED = ("status", "note", "taken_by", "taken_at", "done_sha")  # never changed by triage
QUOTE_MIN = 20

# bin/state.py is the one writer of state/ (docs/contracts.md §5). Importing it is not a write.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import rules  # noqa: E402  task_source (M9)
import state  # noqa: E402


class CouldNotCheck(Exception):
    """A check that could not run. It is never a red and never a green (contracts §4)."""


# --------------------------------------------------------------------------- small helpers

def _root() -> Path:
    return Path(os.environ.get("ORCH_DIR") or DEFAULT_ROOT)


def owners() -> tuple[str, str]:
    """N11: (ours, maintainer) from the owners of FORK_REPO and UPSTREAM_REPO, read at call time."""
    ours = (os.environ.get("FORK_REPO") or "vdirienzo/solidcraft-woodwork").split("/")[0]
    maintainer = (os.environ.get("UPSTREAM_REPO") or "TomasDJo/solidcraft-woodwork").split("/")[0]
    return ours, maintainer


def _login(value) -> str:
    return str(value or "")


def _is_coderabbit(login: str) -> bool:
    return "coderabbit" in login.lower()


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _body(obj: dict) -> str:
    return obj.get("body") or ""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _url(obj: dict) -> str:
    return obj.get("url") or obj.get("html_url") or ""


def _line(obj: dict) -> int | None:
    value = obj.get("line")
    if value is None:
        value = obj.get("original_line")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _check_queue(value) -> list:
    if not isinstance(value, list):
        raise CouldNotCheck("state/queue.json is not a list of tasks")
    for task in value:
        if not isinstance(task, dict) or not task.get("id"):
            raise CouldNotCheck("state/queue.json has a task without an id")
    return value


def _is_summary(obj: dict) -> bool:
    return SUMMARY_MARK in _body(obj).lower()


def _thread_of(obj: dict):
    """The thread an inline comment belongs to: the id of the thread's first comment (GitHub's
    REST replies always point at it; a reply to a reply does not exist)."""
    return obj.get("in_reply_to_id") or obj.get("id")


def _inline_answered(c: dict, ours_inline: list[dict]) -> bool:
    """F45: a later comment of ours in c's thread; for a comment of ours without the field (a
    snapshot older than the field), the same path and the same line."""
    ts = _ts_of(c, "created_at")
    for o in ours_inline:
        when = _ts_of(o, "created_at")
        if when is None or ts is None or when <= ts:
            continue
        if "in_reply_to_id" in o:
            if _thread_of(o) == _thread_of(c):
                return True
        elif o.get("path") == c.get("path") and _line(o) == _line(c):
            return True
    return False


MARKUP = re.compile(r"^(?:<!--.*|.*-->|```.*|~~~.*|(?:</?[A-Za-z][^>]*>\s*)+)$")


def _quotes(text: str) -> list[str]:
    """The quoted lines (`> …`) of a comment that can name a finding: 20 chars or more once `>`
    and blanks are stripped, and not markup - an HTML comment (every CodeRabbit body starts with
    `<!-- coderabbit-ai-generated:v1 -->`), a fence, a line of tags only, a line of punctuation
    only (a table rule) (OB-2, v2.2)."""
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            quote = re.sub(r"^[>\s]+", "", stripped).strip()
            if len(quote) >= QUOTE_MIN and not MARKUP.match(quote) \
                    and any(ch.isalnum() for ch in quote):
                out.append(quote)
    return out


def _referenced(f: dict, ours_all: list[dict], candidates: list[str] | None = None) -> bool:
    """F45: a later comment or review of ours, in any source, that names the finding: its URL,
    its decimal id, or a quoted line of its body (contract C19) that no other finding of the PR
    holds - candidates are the bodies of the PR's review and conversation findings: a line they
    share (a CodeRabbit heading, its boilerplate) names none of them (OB-2). Without candidates
    the finding is the only one (the contract tests call it with one finding)."""
    ts = _ts_of(f, "created_at", "submitted_at")
    url, body = _url(f), _body(f)
    if candidates is None:
        candidates = [body]
    fid = re.compile(rf"(?<!\d){f.get('id')}(?!\d)") if f.get("id") is not None else None
    for o in ours_all:
        when = _ts_of(o, "created_at", "submitted_at")
        if when is None or ts is None or when <= ts:
            continue
        text = _body(o)
        if (url and url in text) or (fid is not None and fid.search(text)):
            return True
        for q in _quotes(text):
            if q in body and sum(1 for other in candidates if q in other) == 1:
                return True
    return False


def _is_legacy(created_at, cutoff) -> bool:
    """B6: created at or before the cutoff (an unknown creation time is on the safe side)."""
    if not cutoff:
        return False
    when, limit = _parse_ts(created_at), _parse_ts(cutoff)
    return when is None or (limit is not None and when <= limit)


# --------------------------------------------------------------------------- the snapshot

def _load_snapshot(path: Path, max_age_min: int) -> tuple[dict, float]:
    if not path.exists():
        raise CouldNotCheck(f"no snapshot at {path}: run bin/snapshot.py first")
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CouldNotCheck(f"cannot read {path}: {exc}") from exc
    if not isinstance(snapshot, dict):
        raise CouldNotCheck(f"{path} is not a snapshot object")
    fetched = _parse_ts(snapshot.get("fetched_at"))
    if fetched is None:
        raise CouldNotCheck(f"{path} has no usable fetched_at")
    age = (datetime.now(timezone.utc) - fetched).total_seconds() / 60.0
    if age > max_age_min:
        raise CouldNotCheck(
            f"stale snapshot: fetched_at {snapshot.get('fetched_at')} is {age:.0f} min old "
            f"(max {max_age_min}); a stale snapshot is not a clean triage - run bin/snapshot.py"
        )
    return snapshot, max(0.0, age)


def _mapping(snapshot: dict, name: str) -> dict:
    value = snapshot.get(name)
    return value if isinstance(value, dict) else {}


def _items(mapping: dict, key) -> list:
    value = mapping.get(str(key))
    return value if isinstance(value, list) else []


def _ts_of(obj: dict, *fields) -> datetime | None:
    for field in fields:
        parsed = _parse_ts(obj.get(field))
        if parsed is not None:
            return parsed
    return None


def _task_id(prefix: str, number: int, obj: dict) -> str:
    if obj.get("id") is None:
        raise CouldNotCheck(f"{prefix}-{number}: a comment has no id, so its task id is not stable")
    return f"{prefix}-{number}-{obj['id']}"


# --------------------------------------------------------------------------- classification

def _task(prefix: str, number: int, obj: dict, *, kind: str, source: str, pr, issue, path,
          line, stale: bool) -> dict:
    """A queue task in the shape of docs/loop-v2.md §1.3 (legacy is set by the merge, B6)."""
    return {"id": _task_id(prefix, number, obj), "kind": kind, "source": source, "pr": pr,
            "issue": issue, "path": path, "line": line,
            "created_at": obj.get("created_at") or obj.get("submitted_at"),
            "body_sha256": _sha256(_body(obj)), "source_url": _url(obj), "status": "new",
            "note": "", "stale": bool(stale), "legacy": False, "taken_by": None,
            "taken_at": None, "done_sha": None}


def _collect(snapshot: dict) -> dict:
    """Classify every finding and maintainer comment. Returns groups, issue groups and tasks."""
    ours_login, maintainer_login = owners()
    prs = snapshot.get("prs")
    if not isinstance(prs, list):
        raise CouldNotCheck("the snapshot has no prs list")
    pr_comments = _mapping(snapshot, "pr_comments")
    pr_reviews = _mapping(snapshot, "pr_reviews")
    issue_comments = _mapping(snapshot, "issue_comments")
    issues = snapshot.get("issues") if isinstance(snapshot.get("issues"), list) else []

    ours = [pr for pr in prs if _login(pr.get("author")) == ours_login]
    push_by_pr: dict[int, datetime] = {}
    for pr in ours:
        number = pr.get("number")
        if number is None:
            raise CouldNotCheck("an open pull request has no number")
        pushed = _parse_ts(pr.get("pushed_at"))
        if pushed is None:
            raise CouldNotCheck(
                f"PR #{number} has no usable pushed_at: cannot tell a new finding from an old one"
            )
        push_by_pr[int(number)] = pushed

    def ours_in(pr_number: int, source: str) -> list[dict]:
        mapping = {"comments": pr_comments, "reviews": pr_reviews,
                   "conversation": issue_comments}[source]
        return [c for c in _items(mapping, pr_number) if _login(c.get("author")) == ours_login]

    groups: list[dict] = []
    all_tasks: list[dict] = []

    for pr in ours:
        number = int(pr["number"])
        pushed = push_by_pr[number]
        ours_inline = ours_in(number, "comments")
        ours_conversation = ours_in(number, "conversation")
        ours_top = ours_in(number, "reviews") + ours_conversation
        ours_all = ours_inline + ours_top
        # the review and conversation findings of the PR: what a quote must single out (OB-2)
        candidates = [_body(r) for r in _items(pr_reviews, number)
                      if _is_coderabbit(_login(r.get("author"))) and not _is_summary(r)
                      and (_body(r).strip() or str(r.get("state") or "").upper()
                           == "CHANGES_REQUESTED")] + \
                     [_body(c) for c in _items(issue_comments, number)
                      if _is_coderabbit(_login(c.get("author"))) and not _is_summary(c)]
        items: list[dict] = []
        tasks: list[dict] = []

        def item_of(status: str, source: str, obj: dict, ts: datetime, path=None, line=None,
                    review_state=None) -> dict:
            return {"status": status, "source": source, "path": path, "line": line,
                    "created_at": obj.get("created_at") or obj.get("submitted_at"),
                    "minutes": (ts - pushed).total_seconds() / 60.0, "url": _url(obj),
                    "review_state": review_state, "body": _body(obj)}

        def add(source: str, obj: dict, path=None, line=None, review_state=None):
            ts = _ts_of(obj, "created_at", "submitted_at")
            if ts is None:
                raise CouldNotCheck(
                    f"PR #{number}: comment/review {obj.get('id')} has no usable timestamp"
                )
            prefix = "crrev" if source == "review" else "cr"
            answered = (_inline_answered(obj, ours_inline) if source == "inline"
                        else _referenced(obj, ours_all, candidates))
            older = ts <= pushed
            status = "answered" if answered else ("older" if older else "new")
            items.append(item_of(status, source, obj, ts, path, line, review_state))
            if not answered:  # F46: older and unanswered is queued too, flagged stale
                tasks.append(_task(prefix, number, obj, kind="coderabbit", source=source,
                                   pr=number, issue=None, path=path, line=line, stale=older))

        for comment in _items(pr_comments, number):
            if not _is_coderabbit(_login(comment.get("author"))) or _is_summary(comment):
                continue
            if comment.get("in_reply_to_id"):  # CodeRabbit inside a thread: a follow-up
                ts = _ts_of(comment, "created_at")
                if ts is None:
                    raise CouldNotCheck(f"PR #{number}: comment {comment.get('id')} has no "
                                        "usable timestamp")
                items.append(item_of("reply", "inline", comment, ts, comment.get("path"),
                                     _line(comment)))
                continue
            add("inline", comment, path=comment.get("path"), line=_line(comment))

        for review in _items(pr_reviews, number):
            if not _is_coderabbit(_login(review.get("author"))) or _is_summary(review):
                continue
            body = _body(review)
            state_value = str(review.get("state") or "").upper()
            # An empty review is a summary counter, not a finding - unless it asks for changes.
            if not body.strip() and state_value != "CHANGES_REQUESTED":
                continue
            add("review", review, review_state=review.get("state"))

        for comment in _items(issue_comments, number):
            if _is_coderabbit(_login(comment.get("author"))) and not _is_summary(comment):
                add("conversation", comment)

        # The maintainer's comments on our pull request (§7.3): an inline one is answered in its
        # thread, as a finding is; a conversation one by a later comment of ours in that
        # conversation; a review by a later review or conversation comment of ours. An inline
        # reply to CodeRabbit answers no question of his (OB-7).
        def last_of(comments: list[dict]):
            stamps = [_ts_of(c, "created_at", "submitted_at") for c in comments]
            return max((s for s in stamps if s is not None), default=None)
        last_reply = {"conversation": last_of(ours_conversation), "review": last_of(ours_top)}

        maintainer_items = []
        for source, mapping, stamp_fields in (
            ("inline", pr_comments, ("created_at",)),
            ("review", pr_reviews, ("submitted_at", "created_at")),
            ("conversation", issue_comments, ("created_at",)),
        ):
            for comment in _items(mapping, number):
                if _login(comment.get("author")) != maintainer_login:
                    continue
                ts = _ts_of(comment, *stamp_fields)
                if ts is None:
                    raise CouldNotCheck(
                        f"PR #{number}: maintainer comment {comment.get('id')} has no timestamp"
                    )
                if source == "inline":
                    is_new = not _inline_answered(comment, ours_inline)
                else:
                    is_new = last_reply[source] is None or ts > last_reply[source]
                path = comment.get("path") if source == "inline" else None
                line = _line(comment) if source == "inline" else None
                maintainer_items.append(dict(
                    item_of("new" if is_new else "answered", "maintainer", comment, ts, path, line,
                            comment.get("state") if source == "review" else None)))
                if is_new:
                    tasks.append(_task("mt", number, comment, kind="maintainer", source=source,
                                       pr=number, issue=None, path=path, line=line, stale=False))

        items.extend(maintainer_items)
        items.sort(key=lambda item: item["minutes"], reverse=True)
        groups.append({"number": number, "pr": pr, "pushed": pushed,
                       "items": items, "tasks": tasks})

    # Issues that carry a branch of ours: a pull request of ours closes/refs it, or its head is
    # fix/<n>-*. The snapshot has no branch list, so those two facts are what it can know.
    branch_issues: set[int] = set()
    for pr in ours:
        for value in pr.get("closing_issues") or []:
            try:
                branch_issues.add(int(value))
            except (TypeError, ValueError):
                continue
        match = PUSHED_ISSUE.match(str(pr.get("head") or ""))
        if match:
            branch_issues.add(int(match.group(1)))
    open_issues = {int(i["number"]) for i in issues if isinstance(i, dict) and i.get("number")}
    if not open_issues:  # a fixture without an issue list: the snapshot's keys are what it knows
        open_issues = {int(k) for k in issue_comments if str(k).isdigit()}
    targets = sorted(branch_issues & open_issues, reverse=True)

    issue_groups = []
    for issue_number in targets:
        comments = _items(issue_comments, issue_number)
        last_reply = max(
            (stamp for c in comments if _login(c.get("author")) == ours_login
             for stamp in [_ts_of(c, "created_at")] if stamp is not None),
            default=None,
        )
        items = []
        for comment in comments:
            if _login(comment.get("author")) != maintainer_login:
                continue
            ts = _ts_of(comment, "created_at")
            if ts is None:
                raise CouldNotCheck(
                    f"issue #{issue_number}: maintainer comment {comment.get('id')} has no timestamp"
                )
            is_new = last_reply is None or ts > last_reply
            items.append({
                "status": "new" if is_new else "answered",
                "source": "maintainer",
                "path": None,
                "line": None,
                "created_at": comment.get("created_at"),
                "minutes": None,
                "url": _url(comment),
                "review_state": None,
                "body": _body(comment),
            })
            if is_new:
                all_tasks.append(_task("mt", issue_number, comment, kind="maintainer",
                                       source="conversation", pr=None, issue=issue_number,
                                       path=None, line=None, stale=False))
        if items:
            issue = next((i for i in issues if isinstance(i, dict)
                          and int(i.get("number", -1)) == issue_number), {})
            items.sort(key=lambda item: _parse_ts(item["created_at"]) or datetime.min.replace(
                tzinfo=timezone.utc), reverse=True)
            issue_groups.append({"number": issue_number, "issue": issue, "items": items})

    for group in groups:
        all_tasks.extend(group["tasks"])
    groups.sort(key=lambda group: group["pushed"], reverse=True)  # newest push first
    return {
        "ours": ours,
        "groups": groups,
        "issue_groups": issue_groups,
        "tasks": all_tasks,
    }


# --------------------------------------------------------------------------- the queue

def _merge_queue(existing: list, desired: list, cutoff: str | None = None,
                 first: bool = False) -> tuple[list, int, int]:
    """Keep every task; add the ids that are new. An existing task keeps its status, note, holder,
    done_sha (§7.3) and legacy flag - legacy is written when triage creates a task (B6, v2.1
    §1.4) - while its body sha, location, source and stale are refreshed. Every CodeRabbit and
    maintainer task gets its source (M9; a task v1 queued: the one rules.task_source infers). A
    task triage did not write (manual, question) is never touched.

    first: this is the first v2 run (it sets legacy_before). Then every task ALREADY in the queue
    that is `new`, from CodeRabbit and without a `legacy` field - the v1 tasks - is flagged
    `legacy: true, stale: true` as well, listed by the current snapshot or not: activating v2 must
    start no automatic round and no public reply on a finding from before v2 (B6). A task a human
    took, closed, dismissed or promoted keeps its state; task.py promote lifts one.
    Returns (merged, added, flagged)."""
    index = {task["id"]: position for position, task in enumerate(existing)}
    merged = [dict(task) for task in existing]
    added = 0
    for task in desired:
        fresh = dict(task, legacy=_is_legacy(task.get("created_at"), cutoff))
        if task["id"] in index:
            position = index[task["id"]]
            old = merged[position]
            if old.get("kind") not in TRIAGE_KINDS:
                continue
            kept = dict(old)
            kept.update(fresh)
            for field in PROTECTED:
                if field in old:
                    kept[field] = old[field]
            kept["status"] = old.get("status", "new")
            if "legacy" in old:
                kept["legacy"] = bool(old["legacy"])
            else:
                kept.pop("legacy", None)  # legacy is set at creation only (v2.1 §1.4)
            kept["stale"] = bool(task.get("stale")) or bool(kept.get("legacy"))
            merged[position] = kept
        else:
            fresh["stale"] = bool(task.get("stale")) or fresh["legacy"]
            index[task["id"]] = len(merged)
            merged.append(fresh)
            added += 1
    for position, task in enumerate(merged):  # M9: every task triage owns says its source
        if task.get("kind") in TRIAGE_KINDS and "source" not in task:
            merged[position] = dict(task, source=rules.task_source(task))
    flagged = 0
    if first:
        for position, old in enumerate(existing):
            if old.get("kind") == "coderabbit" and old.get("status") == "new" \
                    and "legacy" not in old:  # what v1 queued and never handled
                merged[position] = dict(merged[position], legacy=True, stale=True)
                flagged += 1
    return merged, added, flagged


# --------------------------------------------------------------------------- the report

def _counts(items: list[dict]) -> dict:
    counts = {"new": 0, "answered": 0, "older": 0}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return counts


def _verdict(counts: dict) -> str:
    text = f"verdict: {counts['new']} new, {counts['answered']} answered, {counts['older']} older"
    if counts.get("reply"):
        text += f", {counts['reply']} thread repl{'y' if counts['reply'] == 1 else 'ies'}"
    return text


def _location(item: dict) -> str:
    if not item.get("path"):
        return "—"
    if item.get("line") is None:
        return item["path"]
    return f"{item['path']}:{item['line']}"


def _minutes(value) -> str:
    if value is None:
        return "—"
    return f"{int(round(value)):+d} min"


def _status(item: dict) -> str:
    return "NEW" if item["status"] == "new" else item["status"]


def _item_line(item: dict) -> str:
    return (f"  {_status(item):<8} {item['source']:<12} {_location(item):<40} "
            f"{str(item['created_at'] or '—'):<21} {_minutes(item['minutes']):>8}  {item['url']}")


def _report(result: dict, snapshot: dict, age: float, max_age: int,
            queued: int, added: int, dry_run: bool, legacy: int = 0) -> str:
    lines = [
        f"snapshot {snapshot.get('fetched_at')}  (age {age:.0f} min, max {max_age})",
        f"{len(snapshot.get('prs') or [])} open PRs, {len(result['ours'])} ours",
        "",
    ]
    finding_counts = {"new": 0, "answered": 0, "older": 0, "reply": 0}
    maintainer_counts = {"new": 0, "answered": 0, "older": 0}

    for group in result["groups"]:
        pr = group["pr"]
        lines.append(f"PR #{group['number']}  {pr.get('head') or '—'}  "
                     f"(pushed {pr.get('pushed_at')})")
        if not group["items"]:
            lines.append("  (no findings, no maintainer comment)")
        for item in group["items"]:
            lines.append(_item_line(item))
            if item["source"] == "maintainer":
                maintainer_counts[item["status"]] += 1
            else:
                finding_counts[item["status"]] += 1
        lines.append("  " + _verdict(_counts(group["items"])))
        lines.append("")

    for group in result["issue_groups"]:
        title = (group["issue"] or {}).get("title") or ""
        lines.append(f"ISSUE #{group['number']}  {title}".rstrip())
        for item in group["items"]:
            lines.append(_item_line(item))
            maintainer_counts[item["status"]] += 1
        lines.append("  " + _verdict(_counts(group["items"])))
        lines.append("")

    lines.append(f"findings:   {finding_counts['new']} new, {finding_counts['answered']} answered, "
                 f"{finding_counts['older']} older"
                 + (f" (queued stale), {finding_counts['reply']} thread replies (not findings)"
                    if finding_counts["reply"] else ""))
    lines.append(f"maintainer: {maintainer_counts['new']} new, "
                 f"{maintainer_counts['answered']} answered")
    lines.append(f"queued: {queued} task(s), {added} added to state/queue.json"
                 + (f"; {legacy} legacy (before the first v2 run: task.py promote <id>)"
                    if legacy else ""))
    if dry_run:
        lines.append("dry run: nothing written")
    return "\n".join(lines)


# --------------------------------------------------------------------------- main

def _max_age(args) -> int:
    """N6: --max-age-min, else TRIAGE_MAX_AGE_MIN, else 60 (SNAPSHOT_MAX_AGE_MIN is not triage's)."""
    if args.max_age_min is not None:
        return args.max_age_min
    raw = os.environ.get("TRIAGE_MAX_AGE_MIN")
    if raw in (None, ""):
        return DEFAULT_MAX_AGE_MIN
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"TRIAGE_MAX_AGE_MIN={raw!r} is not an integer") from exc


def _seen(snapshot_path: Path) -> dict:
    """F12: the version of the snapshot, captured BEFORE it is read (capturing first can only
    run triage once more, never once less). A --snapshot file is versioned from its own bytes:
    the mark never claims the state's snapshot when another file was read."""
    if snapshot_path == _root() / "state" / "snapshot.json":
        return state.inputs("triage")
    try:
        raw = snapshot_path.read_bytes()
    except OSError:
        raw = None
    return {"snapshot": state.version_of("snapshot", raw)}


def _cutoff(marks, snapshot: dict) -> tuple[str | None, bool]:
    """B6: (the legacy cutoff, is this the first v2 run). The first v2 run - no marks.triage, or
    one without legacy_before - sets the cutoff to the fetched_at of the snapshot it reads; later
    runs carry it."""
    prior = marks.get("triage") if isinstance(marks, dict) else None
    if not isinstance(prior, dict) or not prior.get("legacy_before"):
        return snapshot.get("fetched_at"), True
    return prior["legacy_before"], False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Triage CodeRabbit's three sources and the maintainer's comments.")
    parser.add_argument("--snapshot", help="the snapshot file (default: state/snapshot.json)")
    parser.add_argument("--dry-run", action="store_true", help="print only; write nothing")
    parser.add_argument("--max-age-min", type=int, default=None,
                        help="a snapshot older than this is not a clean triage "
                             "(default TRIAGE_MAX_AGE_MIN, or 60)")
    args = parser.parse_args(argv)

    try:
        max_age = _max_age(args)
    except ValueError as exc:
        print(f"triage: {exc}", file=sys.stderr)
        return 2
    if max_age < 0:
        print("triage: --max-age-min must not be negative", file=sys.stderr)
        return 2

    snapshot_path = Path(args.snapshot) if args.snapshot else _root() / "state" / "snapshot.json"

    try:
        seen = _seen(snapshot_path)
        snapshot, age = _load_snapshot(snapshot_path, max_age)
        result = _collect(snapshot)  # pure: computed before the lock is taken
        if args.dry_run:
            cutoff, first = _cutoff(state.read("marks", {}), snapshot)
            merged, added, flagged = _merge_queue(_check_queue(state.read("queue", [])),
                                                  result["tasks"], cutoff, first)
        else:
            # one lock for the read, the merge, the write and the mark (F34, F12)
            with state.transaction("triage", snapshot=snapshot.get("fetched_at")) as tx:
                cutoff, first = _cutoff(tx.read("marks", {}), snapshot)
                existing = tx.read("queue", None)
                merged, added, flagged = _merge_queue(_check_queue(existing or []),
                                                      result["tasks"], cutoff, first)
                if existing is None or merged != existing:
                    tx.write("queue", merged, "triage", queued=len(result["tasks"]), added=added)
                if first:  # B6: one line that counts the v1 tasks this first run flagged
                    tx.history("triage:legacy", tasks=flagged, legacy_before=cutoff)
                state.mark("triage", **seen,
                           **({"legacy_before": cutoff} if cutoff else {}))
    except CouldNotCheck as exc:
        print(f"triage: {exc}", file=sys.stderr)
        return 6
    except state.StateError:
        return 6  # state.py printed why

    legacy = sum(1 for t in merged if t.get("legacy") and t.get("status") == "new"
                 and t.get("kind") in TRIAGE_KINDS)
    print(_report(result, snapshot, age, max_age, len(result["tasks"]), added, args.dry_run,
                  legacy))
    if first:
        print(f"first v2 triage: {flagged} task(s) queued before v2 flagged legacy "
              f"(legacy_before {cutoff}; task.py promote <id> lifts one)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
