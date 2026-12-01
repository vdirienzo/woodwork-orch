#!/usr/bin/env python3
"""orch_state.py - the orchestrator's state, by part, for a human and for scripts.

WHY: "what is going on?" is asked twice - by a human at a terminal and by every script of the
loop - and the two must see the same truth. So this view is derived from the artifact that
bin/state.py rebuilds out of state/ (docs/contracts.md §5): it never reads the stale state.json
and never prints a number it did not take from a file. When state/ is empty it says so instead of
printing an empty table that reads like "nothing to do".

WHAT: one view per question. The summary answers "is anything wrong?"; slots / prs / issues /
issue N / queue answer "what is this one doing?"; history answers "what happened last?".
--json gives the same data as one JSON document, for a script.

The view is built by state.merge(), the one function that knows how state/ becomes the artifact,
and that call also rebuilds state.json on the way. So a read-only ORCH_DIR exits 6 instead of
answering from the state.json already on disk: a view that silently serves an older artifact is
exactly how a stale state gets believed.

USAGE
  python3 bin/orch_state.py                  # the summary
  python3 bin/orch_state.py slots            # the slots and the agents in them
  python3 bin/orch_state.py prs              # our pull requests, with the gate's verdict
  python3 bin/orch_state.py issues           # every issue, with its verdict and its reads state
  python3 bin/orch_state.py issue 299        # everything known about one issue
  python3 bin/orch_state.py queue            # what a human or a bot asked for
  python3 bin/orch_state.py history [n]      # the last n actions (default 20)
  python3 bin/orch_state.py --json [view]    # the same, as JSON (also: view --json)

EXIT CODES
  0 ok   1 what was asked for is not in the state   2 usage   6 the state could not be read
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import state  # noqa: E402  the one writer and merger of the state; never state.json directly

EMPTY_HINT = "no state yet: run bin/snapshot.py and bin/adopt.py"
VIEWS = ("summary", "slots", "prs", "issues", "issue", "queue", "history")


class Unreadable(Exception):
    """The state exists but cannot be read: exit 6, never a green and never a red."""


# -- small readers -----------------------------------------------------------------------------
def _d(value, default: str = "-") -> str:
    return default if value is None or value == "" else str(value)


def _short(value, size: int = 12) -> str:
    text = _d(value)
    return text if len(text) <= size else text[:size] + "..."


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _joined(values, sep: str = ", ") -> str:
    if not values:
        return "-"
    if isinstance(values, (list, tuple)):
        return sep.join(str(v) for v in values) or "-"
    return str(values)


def _tally(values) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for value in values:
        key = _d(value, "none")
        counts[key] = counts.get(key, 0) + 1
    return sorted(counts.items())


def _sort_key(number) -> tuple[int, object]:
    text = str(number)
    return (0, int(text)) if text.isdigit() else (1, text)


def _verdict(entry, key: str) -> str:
    """The verdict of an issue, or the gate's verdict of a PR, tolerating an unreadable entry."""
    if not isinstance(entry, dict):
        return "unreadable"
    if key == "gate":
        return _d((entry.get("gate") or {}).get("verdict"), "unknown")
    return _d(entry.get("verdict"), "none")


def _load() -> dict | None:
    """The merged artifact, rebuilt from state/. None when nothing has ever been recorded."""
    directory = state.root() / "state"
    if not directory.exists():
        return None
    if not directory.is_dir():
        raise Unreadable(f"{directory} is not a directory")
    try:
        return state.merge()
    except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
        raise Unreadable(str(exc)) from exc


def _is_empty(merged: dict) -> bool:
    return not any(merged.get(key) for key in ("issues", "prs", "slots", "queue", "answers"))


# -- the summary -------------------------------------------------------------------------------
def _slot_line(number, slot: dict) -> str:
    return (f"#{number}  {_d(slot.get('state'), '?'):<10} "
            f"issue {_d(slot.get('issue')):<5} {_d(slot.get('branch')):<26} "
            f"node {_d(slot.get('node')):<10} turns {_int(slot.get('turns'))}  "
            f"pid {_d(slot.get('pid'))}")


def render_summary(merged: dict) -> list[str]:
    policy = merged.get("policy") or {}
    issues = merged.get("issues") or {}
    prs = merged.get("prs") or {}
    slots = merged.get("slots") or {}
    queue = merged.get("queue") or []
    answers = merged.get("answers") or {}
    ours = [pr for pr in prs.values() if pr.get("ours")]
    findings = sum(_int(pr.get("open_findings")) for pr in prs.values())
    pending = sum(1 for task in queue if task.get("status") == "new")
    asking = [a for a in answers.values() if not a.get("answer")]

    lines = [f"orch          {state.root()}",
             f"rebuilt       {_d(merged.get('rebuilt_at'))}  "
             f"snapshot {_d(merged.get('snapshot_at'), 'none')}",
             "policy        " + "  ".join(f"{key}={_d(policy.get(key), '?')}"
                                          for key in ("SLOTS", "MAX_OPEN_PRS", "E2E_GATE",
                                                      "CLAIM_MODE")),
             f"slots         {len(slots)}"]
    for number, slot in sorted(slots.items(), key=lambda kv: _sort_key(kv[0])):
        if isinstance(slot, dict):
            lines.append("              " + _slot_line(number, slot))
    lines.append(f"issues        {len(issues)}"
                 + "".join(f"  {name} {count}" for name, count in
                           _tally(_verdict(issue, "verdict") for issue in issues.values())))
    lines.append(f"prs           {len(prs)}  ours {len(ours)}  findings {findings}"
                 + "".join(f"  gate {name} {count}" for name, count in
                           _tally(_verdict(pr, "gate") for pr in prs.values())))
    lines.append(f"queue         {len(queue)} tasks, {pending} new")
    lines.append(f"asking        {len(asking)} parked question(s)")
    return lines


# -- the parts ---------------------------------------------------------------------------------
def render_slots(merged: dict) -> list[str]:
    slots = merged.get("slots") or {}
    if not slots:
        return ["no slots: no agent has taken one (state/slots/ is empty)"]
    lines = [f"{'slot':<5}{'state':<11}{'issue':<7}{'branch':<26}{'node':<12}{'turns':<7}"
             f"{'pid':<8}heartbeat"]
    for number, slot in sorted(slots.items(), key=lambda kv: _sort_key(kv[0])):
        if not isinstance(slot, dict):
            slot = {"state": "unreadable"}
        lines.append(f"{number:<5}{_d(slot.get('state'), '?'):<11}{_d(slot.get('issue')):<7}"
                     f"{_d(slot.get('branch')):<26}{_d(slot.get('node')):<12}"
                     f"{_int(slot.get('turns')):<7}{_d(slot.get('pid')):<8}"
                     f"{_d(slot.get('heartbeat'))}")
    return lines


def render_prs(merged: dict) -> list[str]:
    prs = merged.get("prs") or {}
    if not prs:
        return ["no pull requests in the state"]
    lines = []
    for number, pr in sorted(prs.items(), key=lambda kv: _sort_key(kv[0])):
        if not isinstance(pr, dict):
            lines.append(f"#{number}  unreadable")
            continue
        gate = _d((pr.get("gate") or {}).get("verdict"), "unknown")
        side = "ours" if pr.get("ours") else "theirs"
        lines.append(f"#{number}  {gate:<8}{side:<7}"
                     f"findings {_int(pr.get('open_findings'))}  "
                     f"{_d(pr.get('head'))} -> {_d(pr.get('base'))}  "
                     f"closes {_joined(pr.get('closing_issues'), ',')}  "
                     f"{_d(pr.get('title'))}")
    return lines


def render_issues(merged: dict) -> list[str]:
    issues = merged.get("issues") or {}
    if not issues:
        return ["no issues in the state"]
    lines = []
    for number, issue in sorted(issues.items(), key=lambda kv: _sort_key(kv[0])):
        if not isinstance(issue, dict):
            lines.append(f"#{number}  unreadable")
            continue
        labels = issue.get("labels") or []
        label_text = f"[{', '.join(str(label) for label in labels)}]  " if labels else ""
        lines.append(f"#{number}  {_d(issue.get('state'), '?'):<6} "
                     f"verdict={_d(issue.get('verdict'))}  reads={_d(issue.get('reads'))}  "
                     f"{label_text}"
                     f"blocked_by {_joined(issue.get('blocked_by'), ',')}  "
                     f"files {len(issue.get('files') or [])}  {_d(issue.get('title'))}")
    return lines


def _related_prs(merged: dict, number: int, issue: dict) -> list[dict]:
    prs = merged.get("prs") or {}
    claim = issue.get("claim") or {}
    found = []
    for key, pr in prs.items():
        if not isinstance(pr, dict):
            continue
        if number in (pr.get("closing_issues") or []) or claim.get("pr") == _int(key):
            found.append(pr)
    return sorted(found, key=lambda pr: _sort_key(pr.get("number")))


def render_issue(merged: dict, number: int) -> list[str]:
    issues = merged.get("issues") or {}
    issue = issues.get(str(number))
    if not isinstance(issue, dict):
        raise LookupError(number)
    claim = issue.get("claim") or {}
    claim_text = _d(claim.get("kind"), "none")
    if claim.get("pr") or claim.get("branch"):
        claim_text += (f" (pr #{_d(claim.get('pr'))}, branch {_d(claim.get('branch'))})"
                       if claim.get("pr") else f" (branch {_d(claim.get('branch'))})")
    lines = [f"issue #{number}  {_d(issue.get('title'))}"]
    for label, value in (("state", _d(issue.get("state"))),
                         ("verdict", _d(issue.get("verdict"))),
                         ("reads", _d(issue.get("reads"))),
                         ("labels", _joined(issue.get("labels"), ", ")),
                         ("files", _joined(issue.get("files"), ", ")),
                         ("blocked_by", _joined(issue.get("blocked_by"), ", ")),
                         ("manifest", f"{_int(issue.get('manifest_bytes'))} bytes"),
                         ("claim", claim_text),
                         ("updated_at", _d(issue.get("updated_at"))),
                         ("body_sha256", _short(issue.get("body_sha256")))):
        lines.append(f"{label:<12}{value}")

    slots = merged.get("slots") or {}
    for slot_number, slot in sorted(slots.items(), key=lambda kv: _sort_key(kv[0])):
        if isinstance(slot, dict) and _int(slot.get("issue")) == number:
            lines.append(f"{'slot':<12}#{slot_number}  {_d(slot.get('state'))}  "
                         f"node {_d(slot.get('node'))}  turns {_int(slot.get('turns'))}  "
                         f"pid {_d(slot.get('pid'))}")

    for pr in _related_prs(merged, number, issue):
        lines.append(f"{'pr':<12}#{_d(pr.get('number'))}  "
                     f"{_d((pr.get('gate') or {}).get('verdict'), 'unknown')}  "
                     f"{'ours' if pr.get('ours') else 'theirs'}  {_d(pr.get('head'))}  "
                     f"closes {_joined(pr.get('closing_issues'), ',')}")
    for task in merged.get("queue") or []:
        if isinstance(task, dict) and _int(task.get("issue")) == number:
            lines.append(f"{'queue':<12}{_d(task.get('id'))}  {_d(task.get('kind'))}  "
                         f"{_d(task.get('status'))}  {_d(task.get('path'))}")
    return lines


def render_queue(merged: dict) -> list[str]:
    queue = merged.get("queue") or []
    if not queue:
        return ["queue is empty"]
    lines = []
    for task in queue:
        if not isinstance(task, dict):
            lines.append(f"unreadable task: {task!r}")
            continue
        where = (f"pr {_d(task.get('pr'))}" if task.get("pr")
                 else f"issue {_d(task.get('issue'))}" if task.get("issue") else "-")
        target = _d(task.get("path"))
        if task.get("line"):
            target += f":{_d(task.get('line'))}"
        lines.append(f"{_d(task.get('status'), '?'):<9}{_d(task.get('id')):<14}"
                     f"{_d(task.get('kind')):<12}{where:<12}{target:<28} {_d(task.get('note'), '')}")
    return lines


def history_records(limit: int) -> list[dict]:
    path = state.root() / "history.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    except OSError as exc:
        raise Unreadable(str(exc)) from exc
    if limit > 0:
        lines = lines[-limit:]
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except ValueError:
            records.append({"ts": "-", "action": "unreadable history line"})
    return records


def render_history(records: list[dict]) -> list[str]:
    if not records:
        return ["no history yet"]
    lines = []
    for record in records:
        extra = {key: value for key, value in record.items() if key not in ("ts", "action")}
        lines.append(f"{_d(record.get('ts'))}  {_d(record.get('action'))}"
                     + (f"  {json.dumps(extra, ensure_ascii=False, sort_keys=True)}" if extra else ""))
    return lines


# -- entry point -------------------------------------------------------------------------------
def _usage(stream) -> None:
    print(__doc__, file=stream)


def _parse(argv: list[str]) -> tuple[str, list[str]]:
    """Validate the command line before anything is read: usage errors never touch the state."""
    args = [arg for arg in argv if arg != "--json"]
    view = args[0] if args else "summary"
    rest = args[1:]
    if view not in VIEWS:
        raise SystemExit(2)
    if view == "issue":
        if len(rest) != 1 or not rest[0].lstrip("#").isdigit():
            raise SystemExit(2)
        rest = [str(int(rest[0].lstrip("#")))]
    elif view == "history":
        if len(rest) > 1 or (rest and not rest[0].lstrip("-").isdigit()):
            raise SystemExit(2)
        rest = [str(int(rest[0]))] if rest else ["20"]
    elif rest:
        raise SystemExit(2)
    return view, rest


def main(argv: list[str]) -> int:
    if any(arg in ("-h", "--help") for arg in argv):
        _usage(sys.stdout)
        return 0
    want_json = "--json" in argv
    try:
        view, rest = _parse(argv)
    except SystemExit as exc:
        if exc.code == 2:
            _usage(sys.stderr)
        return int(exc.code or 0)

    try:
        merged = _load()
        if merged is None:
            merged = {}
        if _is_empty(merged) and not (state.root() / "history.jsonl").exists():
            if want_json:
                print(json.dumps({"schema": 1, "note": EMPTY_HINT}, ensure_ascii=False, indent=2))
            else:
                print(EMPTY_HINT)
            return 1 if view == "issue" else 0
        if view == "summary":
            value = dict(merged)
            if _is_empty(merged):
                value["note"] = EMPTY_HINT
            return _out(value, render_summary(merged), want_json)
        if view == "slots":
            return _out(merged.get("slots") or {}, render_slots(merged), want_json)
        if view == "prs":
            return _out(merged.get("prs") or {}, render_prs(merged), want_json)
        if view == "issues":
            return _out(merged.get("issues") or {}, render_issues(merged), want_json)
        if view == "queue":
            return _out(merged.get("queue") or [], render_queue(merged), want_json)
        if view == "history":
            records = history_records(int(rest[0]))
            return _out(records, render_history(records), want_json)
        if view == "issue":
            number = int(rest[0])
            try:
                lines = render_issue(merged, number)
            except LookupError:
                print(f"orch_state: no issue #{number} in the state", file=sys.stderr)
                return 1
            return _out((merged.get("issues") or {})[str(number)], lines, want_json)
    except Unreadable as exc:
        print(f"orch_state: cannot read the state: {exc}", file=sys.stderr)
        return 6
    return 2


def _out(value, lines: list[str], want_json: bool) -> int:
    if want_json:
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str))
    else:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
