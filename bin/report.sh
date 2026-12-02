#!/usr/bin/env bash
# report.sh - the daily report of the loop: what it holds, what waits for a human, what is stuck.
#
# WHY: the loop runs unattended (cron: woodwork-report "0 16 * * *", into
# logs/cron-woodwork-report.log), so once a day a human needs one page that answers "is anything
# waiting for me, and where did something get stuck?" - including the work the loop will never do
# by itself (manual and question tasks, legacy findings). Each section stands on its own: a tool
# that has not landed yet or that fails prints "unavailable: <reason>" for its section only, and
# the next section goes on; so does one entry of the state that cannot be read (OP-12). The exit
# is 6 when the state could not be read - by the report itself (state/, history.jsonl) or by a
# tool that exited 6 (a child's 6 propagates, OP-6): a report built on an unreadable state is
# never a green. Every section is printed first.
#
# WHAT, in this order (docs/loop-v2.md §7.5):
#   summary                      python3 bin/orch_state.py
#   work items                   python3 bin/work.py list
#   manual and question tasks    the open ones of state/queue.json, with the command that ends each
#   legacy tasks                 the open findings queued before the first v2 triage (legacy: true,
#                                B6), from state/queue.json: new ones, and taken ones with who
#                                took them (NR-16); done and dismissed ones are closed (OP-11). The
#                                loop never takes them, so a human decides each
#   policy problems              rules.policy_problems() of the environment the report runs in (B7):
#                                a value the loop cannot run on (not a number, below its minimum,
#                                an enum nobody defined)
#   backoffs                     the entries of state/backoff.json still in force, and every cooling
#                                provider (rules.provider_cooling, M7: its agent nodes run manual)
#   items stuck                  open work items whose node_since is older than STUCK_AFTER_H hours,
#                                each with python3 bin/workflow.py --explain <key>. An item at a rest
#                                node (kind reposo in workflow.json; waiting and parked when the
#                                graph cannot tell; the graph is ORCH_DIR's workflow.json, else the
#                                repo's own next to bin/, as the engine reads it, NR-17) waits by
#                                design: it is counted on one line, and
#                                listed only when idle beyond CLAIM_IDLE_DAYS days (contracts §8)
#   the last 20 decisions        the `decide` lines of history.jsonl (F74)
#   history rotation             only when HISTORY_ROTATE_MB is set: python3 bin/state.py
#                                rotate-history --max-mb "$HISTORY_ROTATE_MB" (F72), after the rest;
#                                a value that is not a finite number > 0 is skipped, with a note
#                                (OP-17: nan or a negative would rotate on every report)
# The report itself writes nothing (the tools it runs are what they are: orch_state.py rebuilds
# state.json, the rotation moves history.jsonl).
#
# USAGE
#   bash bin/report.sh            the report (no argument)
#   bash bin/report.sh --help
#
# ENVIRONMENT (bin/paths.sh gives the defaults)
#   STUCK_AFTER_H (24)            hours without a move after which an open item is listed as stuck
#   CLAIM_IDLE_DAYS (14)          days at a rest node after which a resting item is listed as idle
#   HISTORY_ROTATE_MB (unset)     rotate history.jsonl above this size; unset: never
#
# EXIT CODES
#   0 the report was printed (a section may say "unavailable")   2 usage   6 the state could not
#   be read, by the report or by a tool it ran (what could be read is still printed)
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$HERE/paths.sh"

usage() {
  cat <<'EOF'
report.sh - the daily report of the loop.

  bash bin/report.sh        summary (orch_state.py), work items (work.py list), the open manual and
                            question tasks, the legacy tasks (task.py list --legacy, B6), the
                            policy problems (B7), the backoffs in force and the cooling providers
                            (M7), the items
                            stuck for more than STUCK_AFTER_H hours (with workflow.py --explain; an
                            item at a rest node only when idle beyond CLAIM_IDLE_DAYS days), the
                            last 20 decisions; then rotate-history when HISTORY_ROTATE_MB is set

A section that cannot be produced says "unavailable: <reason>" and the others go on.
STUCK_AFTER_H (24), CLAIM_IDLE_DAYS (14) and HISTORY_ROTATE_MB (unset) come from bin/paths.sh.

Exit: 0 printed, 2 usage, 6 the state could not be read.
EOF
}

case "${1:-}" in
  "") ;;
  -h|--help|help) usage; exit 0 ;;
  *) echo "report.sh: unknown argument: $1" >&2; usage >&2; exit 2 ;;
esac

python3 -I - "$HERE" <<'PY'
"""The body of bin/report.sh: one section after another, each one on its own."""
from __future__ import annotations

import calendar
import collections
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(sys.argv[1])
sys.path.insert(0, str(HERE))
ISO = "%Y-%m-%dT%H:%M:%SZ"
TOOL_TIMEOUT_S = 300
EXPLAIN_LINES = 30
DECISIONS = 20
OPEN = ("new", "taken")
FALLBACK_REST = ("parked", "waiting")  # the rest nodes when workflow.json cannot tell (coordinator)

try:
    import state  # the reader of state/, used read-only here
except Exception as exc:  # noqa: BLE001 - without it nothing of the state can be read
    print(f"report: bin/state.py cannot be loaded: {exc}", file=sys.stderr)
    raise SystemExit(6) from exc

NOW = time.time()
unreadable: list[str] = []  # what of the state could not be read: the exit is then 6


def iso(t: float) -> str:
    return time.strftime(ISO, time.gmtime(t))


def epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(text, ISO)))
    except ValueError:
        return None


def short(value, size: int = 100) -> str:
    text = " ".join(str(value).split()) if value not in (None, "") else "-"
    return text if len(text) <= size else text[:size - 3] + "..."


def heading(title: str) -> None:
    print()
    print(f"== {title}")


def show(text: str, prefix: str = "  ", limit: int | None = None, more: str = "") -> None:
    lines = text.rstrip("\n").splitlines() or ["(no output)"]
    for line in lines[:limit]:
        print(prefix + line)
    if limit is not None and len(lines) > limit:
        print(f"{prefix}... {len(lines) - limit} more line(s){more}")


def unavailable(reason: str, prefix: str = "  ") -> None:
    print(f"{prefix}unavailable: {reason}")


def run(script: str, *args: str) -> tuple[bool, str, int | None]:
    """(True, stdout, 0) or (False, why, its exit or None) - a tool that is missing or fails is
    its section's problem; a 6 is also the report's (OP-6)."""
    path = HERE / script
    called = " ".join(("bin/" + script, *args))
    if not path.is_file():
        return False, f"bin/{script} is not there (yet)", None
    try:
        done = subprocess.run([sys.executable, str(path), *args], capture_output=True, text=True,
                              timeout=TOOL_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, f"{called} did not answer in {TOOL_TIMEOUT_S} s", None
    except OSError as exc:
        return False, f"{called} could not be run: {exc}", None
    if done.returncode != 0:
        if done.returncode == 6:
            unreadable.append(f"{called} (exit 6)")  # a child's 6 is the report's 6 (OP-6)
        said = next((line.strip() for line in done.stderr.splitlines() if line.strip()), "")
        return (False, f"{called} exited {done.returncode}" + (f": {short(said, 160)}" if said else ""),
                done.returncode)
    return True, done.stdout, 0


def tool_section(title: str, script: str, *args: str) -> None:
    heading(title)
    ok, text, _rc = run(script, *args)
    if ok:
        show(text)
    else:
        unavailable(text)


def read(name: str, default, kind: type):
    """A concept of state/, or None when it cannot be read (then the report exits 6)."""
    try:
        value = state.read(name, default)
    except state.StateError as exc:
        unreadable.append(f"state/{name}.json")
        return None, f"state/{name}.json cannot be read: {exc}"
    if not isinstance(value, kind):
        unreadable.append(f"state/{name}.json")
        return None, f"state/{name}.json cannot be read: it holds a {type(value).__name__}"
    return value, None


def loop_line() -> str:
    marker = state.root() / "locks" / "loop-paused"
    if not marker.exists():
        return "loop: running"
    try:
        doc = json.loads(marker.read_text(encoding="utf-8"))
        return f"loop: paused since {doc.get('paused_at', '?')} (mode {doc.get('mode', '?')})"
    except (OSError, ValueError, AttributeError):
        return "loop: paused (the marker locks/loop-paused cannot be read)"


def tasks_section(queue, why) -> None:
    heading("manual and question tasks (open: the loop waits for a human)")
    if why:
        unavailable(why)
        return
    rows = [t for t in queue if isinstance(t, dict) and t.get("kind") in ("manual", "question")
            and t.get("status") in OPEN]
    if not rows:
        print("  none")
    for task in rows:
        print(f"  {task.get('id')}  {task.get('status')}  {task.get('subject') or '-'}  "
              f"{task.get('node') or '-'}  {short(task.get('reason'))}")
        follow = task.get("record") if task.get("kind") == "manual" else task.get("resume")
        if follow:
            print(f"      {follow}")


def legacy_section(queue, why) -> None:
    heading("legacy tasks (open: queued before the first v2 triage, B6; never taken automatically)")
    if why:
        unavailable(why)
        return
    # Open is new AND taken (NR-16): a finding a human took is still theirs to finish.
    rows = [t for t in queue if isinstance(t, dict) and t.get("legacy") and t.get("status") in OPEN]
    if not rows:
        print("  none")
        return
    for task in rows:
        status = task.get("status")
        if status == "taken":
            status = f"taken by {task.get('taken_by') or '?'}"
        where = f"{task.get('path')}:{task.get('line')}" if task.get("path") else "-"
        print(f"  {task.get('id')}  {status}  pr {task.get('pr') or '-'}  {where}  "
              f"{task.get('created_at') or '-'}  {task.get('source_url') or '-'}")
    print("  for a human: fix by hand, dismiss with its reason (bin/task.py dismiss <id> --note "
          "...), or let the loop take it (bin/task.py promote <id>)")


def load_rules():
    """bin/rules.py, the one place the policy rules are written - or why it cannot be had."""
    try:
        import rules  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - a broken rules.py costs two lines, not the report
        return None, f"bin/rules.py cannot be loaded: {exc}"
    return rules, None


def policy_section(rules, why) -> None:
    heading("policy problems (B7: what in this environment the loop cannot run on)")
    if why:
        unavailable(why)
        return
    problems = rules.policy_problems(os.environ)
    if not problems:
        print("  none")
    for problem in problems:
        print(f"  {problem}")


def backoff_section(rules, rules_why) -> None:
    heading("backoffs (in force)")
    backoff, why = read("backoff", {}, dict)
    if why:
        unavailable(why)
        return
    policy = rules.policy_from_env(os.environ) if rules is not None else None
    rows, cooling, bad = [], [], []
    for key, entry in sorted(backoff.items()):
        # One entry the rules cannot read is unreadable state, not the end of the report (OP-12).
        try:
            if not isinstance(entry, dict):
                raise ValueError(f"a {type(entry).__name__}, not an object")
            until = entry.get("until")
            if entry.get("escalated"):
                rows.append((key, entry, "until a human runs bin/work.py resume"))
            elif until is not None and (epoch(until) is None or epoch(until) > NOW):
                rows.append((key, entry, f"until {until}"))
            # M7, the one definition: PROVIDER_MANUAL_AFTER failures and a backoff that is live
            # or escalated. An agent node whose model is cooling runs manual (D2).
            if policy is not None and key.startswith("provider:") \
                    and rules.provider_cooling(entry, policy, NOW):
                cooling.append(key)
        except (TypeError, ValueError, AttributeError) as exc:
            bad.append((key, exc))
    if not rows and not bad:
        print("  none")
    for key, entry, when in rows:
        print(f"  {key}  failures {entry.get('failures', '?')}  {when}  "
              f"last: {short(entry.get('last_error'), 80)}")
    for key, exc in bad:
        unreadable.append(f"state/backoff.json: {key}")
        print(f"  {key}  unreadable: {short(exc, 120)}")
    if rules is None:
        print(f"  cooling providers (M7): unavailable: {rules_why}")
        return
    print(f"  cooling providers (M7): {', '.join(cooling) if cooling else 'none'}")


def number_env(name: str, default: float) -> tuple[float, str]:
    """A non-negative number from the environment, or the default and a note that says why."""
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default, f" ({name}={raw!r} is not a number: {default:g} used)"
    if value < 0:
        return default, f" ({name}={raw!r} is negative: {default:g} used)"
    return value, ""


def rest_nodes() -> tuple[set, str]:
    """The nodes where an item waits by design: kind reposo in the graph the engine reads -
    ORCH_DIR/workflow.json, else the repo's own next to bin/ (workflow.graph_path, NR-17). When
    the graph cannot tell, waiting and parked, and the reason."""
    own = state.root() / "workflow.json"
    path = own if own.exists() else HERE.parent / "workflow.json"
    try:
        graph = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set(FALLBACK_REST), "workflow.json is not there"
    except (OSError, ValueError):
        return set(FALLBACK_REST), "workflow.json cannot be read"
    nodes = graph.get("nodos") if isinstance(graph, dict) else None
    ids = {node["id"] for node in nodes or [] if isinstance(node, dict)
           and node.get("kind") == "reposo" and isinstance(node.get("id"), str)}
    if not ids:
        return set(FALLBACK_REST), "workflow.json declares no rest node"
    return ids, ""


def item_line(key: str, item: dict, since: float | None) -> None:
    age = "age unknown" if since is None else f"{(NOW - since) / 3600:.0f} h"
    parked = item.get("parked") if isinstance(item.get("parked"), dict) else None
    print(f"  {key}  node {item.get('node') or '?'}  since {item.get('node_since') or 'unknown'}"
          f" ({age})" + (f"  parked: {parked.get('reason')}" if parked else ""))
    ok, text, _rc = run("workflow.py", "--explain", key)
    if ok:
        show(text, "      ", EXPLAIN_LINES, f": bin/workflow.py --explain {key}")
    else:
        unavailable(text, "      ")


def stuck_section() -> None:
    hours, note = number_env("STUCK_AFTER_H", 24.0)
    days, days_note = number_env("CLAIM_IDLE_DAYS", 14.0)
    rest, fallback = rest_nodes()
    heading(f"items stuck for more than {hours:g} h (STUCK_AFTER_H){note}")
    try:
        entries = state.read_many(prefixes=("work/",))
    except state.StateError as exc:
        unreadable.append("state/work/")
        unavailable(f"state/work/ cannot be read: {exc}")
        return
    stuck, idle, corrupt = [], [], 0
    resting: collections.Counter = collections.Counter()
    for name, (value, _version) in sorted(entries.items()):
        key = name.split("/", 1)[1]
        if isinstance(value, state.Corrupt):
            unreadable.append(f"state/{name}.json")
            print(f"  {key}  unreadable: {short(value.error)}")
            corrupt += 1
            continue
        if not isinstance(value, dict) or value.get("closed"):
            continue
        since = epoch(value.get("node_since"))
        age = None if since is None else NOW - since
        if value.get("node") in rest:
            # Resting is waiting by design (a PR on the maintainer's desk): not stuck, unless idle
            # for longer than the claim rule allows.
            resting[value.get("node")] += 1
            if age is None or age > days * 86400:
                idle.append((since, key, value))
            continue
        if age is not None and age <= hours * 3600:
            continue
        stuck.append((since, key, value))

    def oldest_first(row: tuple) -> tuple:
        return (row[0] if row[0] is not None else float("-inf"), row[1])

    if not stuck and not corrupt:
        print("  none")
    for since, key, item in sorted(stuck, key=oldest_first):
        item_line(key, item, since)
    total = sum(resting.values())
    counts = ", ".join(f"{node} {n}" for node, n in sorted(resting.items()))
    print(f"  resting at a rest node (not stuck): {total}" + (f" ({counts})" if total else "")
          + (f"; rest nodes {', '.join(sorted(rest))}: {fallback}" if fallback else ""))
    if not idle:
        print(f"  idle beyond CLAIM_IDLE_DAYS (contracts §8): none{days_note}")
        return
    print(f"  idle beyond CLAIM_IDLE_DAYS (contracts §8): at a rest node for more than {days:g} d"
          f"{days_note}")
    for since, key, item in sorted(idle, key=oldest_first):
        item_line(key, item, since)


def decisions_section() -> None:
    heading(f"the last {DECISIONS} decisions (history.jsonl, F74)")
    path = state.root() / "history.jsonl"
    last: collections.deque = collections.deque(maxlen=DECISIONS)
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"decide"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue  # a torn last line is not a decision
                if isinstance(record, dict) and record.get("action") == "decide":
                    last.append(record)
    except FileNotFoundError:
        pass
    except OSError as exc:
        unreadable.append("history.jsonl")
        unavailable(f"history.jsonl cannot be read: {exc}")
        return
    if not last:
        print("  none")
    for record in last:
        print(f"  {record.get('ts') or '-'}  {record.get('lane') or '-'}  "
              f"{record.get('node') or '-'}  {record.get('subject') or '-'}  "
              f"{record.get('accion') or '-'}  {short(record.get('why'), 160)}")


def rotation_section() -> None:
    limit = (os.environ.get("HISTORY_ROTATE_MB") or "").strip()
    if not limit:
        return
    heading("history rotation (HISTORY_ROTATE_MB, F72)")
    try:
        size = float(limit)
    except ValueError:
        size = math.nan
    if not (math.isfinite(size) and size > 0):
        # nan or a negative would rotate on every report, 0 would rotate any history: not a size.
        print(f"  skipped: HISTORY_ROTATE_MB={limit!r} is a configuration error: not a finite "
              "number > 0")
        return
    ok, text, rc = run("state.py", "rotate-history", "--max-mb", limit)
    if ok:
        show(text)
    elif rc == 2:
        # state.py refused the limit (v2.2, OP-17): fix the configuration; nothing was rotated.
        print(f"  configuration error: {text}")
    else:
        unavailable(text)


def guarded(name: str, section, *args) -> None:
    """A section that fails in a way nobody foresaw costs that section, never the report (OP-12):
    it says so, and counts as state that could not be read."""
    try:
        section(*args)
    except Exception as exc:  # noqa: BLE001
        unreadable.append(f"the {name} section")
        unavailable(f"the {name} section failed: {type(exc).__name__}: {short(exc, 160)}")


def main() -> int:
    print(f"woodwork-orch report  {iso(NOW)}  ORCH_DIR={state.root()}")
    print(loop_line())
    tool_section("summary (bin/orch_state.py)", "orch_state.py")
    tool_section("work items (bin/work.py list)", "work.py", "list")
    rules, rules_why = load_rules()
    queue, why = read("queue", [], list)
    guarded("manual and question tasks", tasks_section, queue, why)
    guarded("legacy tasks", legacy_section, queue, why)
    guarded("policy problems", policy_section, rules, rules_why)
    guarded("backoffs", backoff_section, rules, rules_why)
    guarded("stuck items", stuck_section)
    guarded("decisions", decisions_section)
    guarded("history rotation", rotation_section)
    if unreadable:
        print(f"\nreport: the state could not be read ({', '.join(dict.fromkeys(unreadable))}): "
              "exit 6", file=sys.stderr)
        return 6
    return 0


raise SystemExit(main())
PY
exit $?
