#!/usr/bin/env python3
"""triage.py - read CodeRabbit's three sources and the maintainer's comments, queue what is new.

WHY: a CodeRabbit finding lives in one of three places (docs/contracts.md §6):
      1. pulls/<n>/comments  - the inline findings, with a path and a line;
      2. pulls/<n>/reviews   - the review body, which carries the findings outside the diff;
      3. issues/<n>/comments - the conversation (a PR's conversation is an issue's comments).
    GitHub cannot post the outside-diff findings inline, so reading only one source loses them.
    A finding posted *after* the PR's last push may be untriaged; a finding we already answered is
    not work. This script is the one place that decides which is which.

WHAT: reads state/snapshot.json (contracts §6), classifies every finding, prints a human report
    grouped by pull request (newest push first), and merges the tasks that are new and unanswered
    into state/queue.json. Queue ids are stable, so a second run never duplicates a task and an
    existing task keeps its status and its note.

USAGE
  python3 bin/triage.py [--snapshot FILE] [--dry-run] [--max-age-min N]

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
OURS = "vdirienzo"
MAINTAINER = "TomasDJo"
PUSHED_ISSUE = re.compile(r"^fix/(\d+)-")

# bin/state.py is the one writer of state/ (docs/contracts.md §5). Importing it is not a write.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import state  # noqa: E402


class CouldNotCheck(Exception):
    """A check that could not run. It is never a red and never a green (contracts §4)."""


# --------------------------------------------------------------------------- small helpers

def _root() -> Path:
    return Path(os.environ.get("ORCH_DIR") or DEFAULT_ROOT)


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


def _read_queue(root: Path) -> list:
    path = root / "state" / "queue.json"
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CouldNotCheck(f"cannot read {path}: {exc}") from exc
    if not isinstance(value, list):
        raise CouldNotCheck(f"{path} is not a list of tasks")
    for task in value:
        if not isinstance(task, dict) or not task.get("id"):
            raise CouldNotCheck(f"{path} has a task without an id")
    return value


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

def _collect(snapshot: dict) -> dict:
    """Classify every finding and maintainer comment. Returns groups, issue groups and tasks."""
    prs = snapshot.get("prs")
    if not isinstance(prs, list):
        raise CouldNotCheck("the snapshot has no prs list")
    pr_comments = _mapping(snapshot, "pr_comments")
    pr_reviews = _mapping(snapshot, "pr_reviews")
    issue_comments = _mapping(snapshot, "issue_comments")
    issues = snapshot.get("issues") if isinstance(snapshot.get("issues"), list) else []

    ours = [pr for pr in prs if _login(pr.get("author")) == OURS]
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
        return [c for c in _items(mapping, pr_number) if _login(c.get("author")) == OURS]

    def answered(pr_number: int, source: str, path, ts: datetime) -> bool:
        """No comment by us later than the finding in the same thread (path when there is one)."""
        if source == "inline" and path:
            replies = [c for c in ours_in(pr_number, "comments") if c.get("path") == path]
            stamps = [_ts_of(c, "created_at") for c in replies]
        else:
            stamps = []
            for kind in ("comments", "reviews", "conversation"):
                for c in ours_in(pr_number, kind):
                    stamps.append(_ts_of(c, "created_at", "submitted_at"))
        return any(stamp is not None and stamp > ts for stamp in stamps)

    groups: list[dict] = []
    all_tasks: list[dict] = []

    for pr in ours:
        number = int(pr["number"])
        pushed = push_by_pr[number]
        items: list[dict] = []
        tasks: list[dict] = []

        def add(source: str, obj: dict, path=None, line=None, review_state=None):
            ts = _ts_of(obj, "created_at", "submitted_at")
            if ts is None:
                raise CouldNotCheck(
                    f"PR #{number}: comment/review {obj.get('id')} has no usable timestamp"
                )
            if source == "inline":
                prefix = "cr"
            elif source == "review":
                prefix = "crrev"
            else:
                prefix = "cr"
            status = "answered" if answered(number, source, path, ts) else (
                "new" if ts > pushed else "older")
            item = {
                "status": status,
                "source": source,
                "path": path,
                "line": line,
                "created_at": obj.get("created_at") or obj.get("submitted_at"),
                "minutes": (ts - pushed).total_seconds() / 60.0,
                "url": _url(obj),
                "review_state": review_state,
                "body": _body(obj),
            }
            items.append(item)
            if status == "new":
                tasks.append({
                    "id": _task_id(prefix, number, obj),
                    "kind": "coderabbit",
                    "pr": number,
                    "issue": None,
                    "path": path,
                    "line": line,
                    "created_at": item["created_at"],
                    "body_sha256": _sha256(item["body"]),
                    "source_url": item["url"],
                    "status": "new",
                    "note": "",
                })

        for comment in _items(pr_comments, number):
            if _is_coderabbit(_login(comment.get("author"))):
                add("inline", comment, path=comment.get("path"), line=_line(comment))

        for review in _items(pr_reviews, number):
            if not _is_coderabbit(_login(review.get("author"))):
                continue
            body = _body(review)
            state_value = str(review.get("state") or "").upper()
            # An empty review is a summary counter, not a finding - unless it asks for changes.
            if not body.strip() and state_value != "CHANGES_REQUESTED":
                continue
            add("review", review, review_state=review.get("state"))

        for comment in _items(issue_comments, number):
            if _is_coderabbit(_login(comment.get("author"))):
                add("conversation", comment)

        # Maintainer comments on our pull request, later than our last reply there.
        reply_stamps = []
        for kind in ("comments", "reviews", "conversation"):
            for comment in ours_in(number, kind):
                reply_stamps.append(_ts_of(comment, "created_at", "submitted_at"))
        last_reply = max((s for s in reply_stamps if s is not None), default=None)

        maintainer_items = []
        for source, mapping, stamp_fields in (
            ("inline", pr_comments, ("created_at",)),
            ("review", pr_reviews, ("submitted_at", "created_at")),
            ("conversation", issue_comments, ("created_at",)),
        ):
            for comment in _items(mapping, number):
                if _login(comment.get("author")) != MAINTAINER:
                    continue
                ts = _ts_of(comment, *stamp_fields)
                if ts is None:
                    raise CouldNotCheck(
                        f"PR #{number}: maintainer comment {comment.get('id')} has no timestamp"
                    )
                is_new = last_reply is None or ts > last_reply
                maintainer_items.append({
                    "status": "new" if is_new else "answered",
                    "source": "maintainer",
                    "path": comment.get("path") if source == "inline" else None,
                    "line": _line(comment) if source == "inline" else None,
                    "created_at": comment.get("created_at") or comment.get("submitted_at"),
                    "minutes": (ts - pushed).total_seconds() / 60.0,
                    "url": _url(comment),
                    "review_state": comment.get("state") if source == "review" else None,
                    "body": _body(comment),
                })
                if is_new:
                    task = {
                        "id": _task_id("mt", number, comment),
                        "kind": "maintainer",
                        "pr": number,
                        "issue": None,
                        "path": comment.get("path") if source == "inline" else None,
                        "line": _line(comment) if source == "inline" else None,
                        "created_at": comment.get("created_at") or comment.get("submitted_at"),
                        "body_sha256": _sha256(_body(comment)),
                        "source_url": _url(comment),
                        "status": "new",
                        "note": "",
                    }
                    tasks.append(task)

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
            (stamp for c in comments if _login(c.get("author")) == OURS
             for stamp in [_ts_of(c, "created_at")] if stamp is not None),
            default=None,
        )
        items = []
        for comment in comments:
            if _login(comment.get("author")) != MAINTAINER:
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
                all_tasks.append({
                    "id": _task_id("mt", issue_number, comment),
                    "kind": "maintainer",
                    "pr": None,
                    "issue": issue_number,
                    "path": None,
                    "line": None,
                    "created_at": comment.get("created_at"),
                    "body_sha256": _sha256(_body(comment)),
                    "source_url": _url(comment),
                    "status": "new",
                    "note": "",
                })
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

def _merge_queue(existing: list, desired: list) -> tuple[list, int]:
    """Keep every existing task and its status/note; add ids that are not there yet."""
    index = {task["id"]: position for position, task in enumerate(existing)}
    merged = [dict(task) for task in existing]
    added = 0
    for task in desired:
        if task["id"] in index:
            position = index[task["id"]]
            kept = dict(merged[position])
            kept.update(task)
            kept["status"] = merged[position].get("status", "new")
            if "note" in merged[position]:
                kept["note"] = merged[position]["note"]
            merged[position] = kept
        else:
            index[task["id"]] = len(merged)
            merged.append(dict(task))
            added += 1
    return merged, added


# --------------------------------------------------------------------------- the report

def _counts(items: list[dict]) -> dict:
    counts = {"new": 0, "answered": 0, "older": 0}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return counts


def _verdict(counts: dict) -> str:
    return f"verdict: {counts['new']} new, {counts['answered']} answered, {counts['older']} older"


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
            queued: int, added: int, dry_run: bool) -> str:
    lines = [
        f"snapshot {snapshot.get('fetched_at')}  (age {age:.0f} min, max {max_age})",
        f"{len(snapshot.get('prs') or [])} open PRs, {len(result['ours'])} ours",
        "",
    ]
    finding_counts = {"new": 0, "answered": 0, "older": 0}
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
                 f"{finding_counts['older']} older")
    lines.append(f"maintainer: {maintainer_counts['new']} new, "
                 f"{maintainer_counts['answered']} answered")
    lines.append(f"queued: {queued} task(s), {added} added to state/queue.json")
    if dry_run:
        lines.append("dry run: nothing written")
    return "\n".join(lines)


# --------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Triage CodeRabbit's three sources and the maintainer's comments.")
    parser.add_argument("--snapshot", help="the snapshot file (default: state/snapshot.json)")
    parser.add_argument("--dry-run", action="store_true", help="print only; write nothing")
    parser.add_argument("--max-age-min", type=int, default=None,
                        help="a snapshot older than this is not a clean triage (default 60)")
    args = parser.parse_args(argv)

    if args.max_age_min is not None:
        max_age = args.max_age_min
    else:
        raw = os.environ.get("SNAPSHOT_MAX_AGE_MIN")
        try:
            max_age = int(raw) if raw not in (None, "") else DEFAULT_MAX_AGE_MIN
        except ValueError:
            print(f"triage: SNAPSHOT_MAX_AGE_MIN={raw!r} is not an integer", file=sys.stderr)
            return 2
    if max_age < 0:
        print("triage: --max-age-min must not be negative", file=sys.stderr)
        return 2

    snapshot_path = Path(args.snapshot) if args.snapshot else _root() / "state" / "snapshot.json"

    try:
        snapshot, age = _load_snapshot(snapshot_path, max_age)
        existing = _read_queue(_root())
        result = _collect(snapshot)
        merged, added = _merge_queue(existing, result["tasks"])
        queue_path = _root() / "state" / "queue.json"
        if not args.dry_run and (merged != existing or not queue_path.exists()):
            try:
                state.write("queue", merged, "triage",
                            queued=len(result["tasks"]), added=added)
            except SystemExit as exc:
                raise CouldNotCheck(f"cannot write state/queue.json: {exc}") from exc
            except OSError as exc:
                raise CouldNotCheck(f"cannot write state/queue.json: {exc}") from exc
    except CouldNotCheck as exc:
        print(f"triage: {exc}", file=sys.stderr)
        return 6

    print(_report(result, snapshot, age, max_age, len(result["tasks"]), added, args.dry_run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
