#!/usr/bin/env python3
"""task.py - the queue, by hand: list it, take one, mark it done or dismissed.

WHY: a queue nobody can close fills with work already done, and the selector then keeps offering
it. `done` needs the sha that closed it; `dismissed` needs the reason (the repository's rule: a
finding that does not reproduce is dismissed **with the reason**, never silently).

USAGE
  python3 bin/task.py list [--new]
  python3 bin/task.py take <id>
  python3 bin/task.py done <id> [--note "fixed in 193a30a"]
  python3 bin/task.py dismiss <id> --note "does not reproduce: ..."
  python3 bin/task.py show <id>

EXIT CODES
  0 done   1 no such task (or a bad status)   2 usage   6 the queue could not be read
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ORCH = Path(os.environ.get("ORCH_DIR") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import state  # noqa: E402

STATUSES = ("new", "taken", "done", "dismissed")


def read_queue() -> list:
    p = ORCH / "state" / "queue.json"
    if not p.exists():
        return []
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"task: cannot read {p}: {exc}", file=sys.stderr)
        raise SystemExit(6) from exc
    return value if isinstance(value, list) else []


def find(queue: list, task_id: str) -> dict | None:
    return next((t for t in queue if str(t.get("id")) == task_id), None)


def set_status(task_id: str, status: str, note: str | None) -> int:
    if status not in STATUSES:
        print(f"task: '{status}' is not one of {', '.join(STATUSES)}", file=sys.stderr)
        return 2
    queue = read_queue()
    task = find(queue, task_id)
    if task is None:
        print(f"task: no task '{task_id}'", file=sys.stderr)
        return 1
    task["status"] = status
    if note:
        task["note"] = note
    elif status == "dismissed" and not task.get("note"):
        print("task: a dismissal needs --note (why it does not apply)", file=sys.stderr)
        return 2
    state.write("queue", queue, f"task:{status}", id=task_id)
    print(f"{task_id} {status}" + (f" — {note}" if note else ""))
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "list":
        queue = read_queue()
        if "--new" in rest:
            queue = [t for t in queue if t.get("status") == "new"]
        for t in queue:
            where = t.get("path") or ""
            if t.get("line"):
                where += f":{t['line']}"
            print(f"{t['id']:<24} {t.get('status'):<9} pr {str(t.get('pr') or '-'):<5} "
                  f"{t.get('kind'):<11} {where}")
        print(f"{len(queue)} task(s)")
        return 0
    if cmd == "show":
        if len(rest) != 1:
            return 2
        task = find(read_queue(), rest[0])
        if task is None:
            print(f"task: no task '{rest[0]}'", file=sys.stderr)
            return 1
        print(json.dumps(task, ensure_ascii=False, indent=2))
        return 0
    if cmd in ("take", "done", "dismiss"):
        if not rest:
            return 2
        note = None
        if "--note" in rest:
            i = rest.index("--note")
            note = " ".join(rest[i + 1:]) if i + 1 < len(rest) else None
            rest = rest[:i]
        status = {"take": "taken", "done": "done", "dismiss": "dismissed"}[cmd]
        return set_status(rest[0], status, note)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
