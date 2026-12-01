#!/usr/bin/env python3
"""state.py - the one writer of the orchestrator's state.

WHY: the state has to survive a crash, a reboot and a closed session, and it has to be readable by
many processes. One writer, atomic replaces, a file lock for the writers and an append-only
history: the three things that keep a JSON-on-disk state honest.

WHAT: state/ holds one file per concept (docs/contracts.md §5). state.json is their merge, rebuilt
after every write. Every write appends one line to history.jsonl.

USAGE
  python3 bin/state.py show                 # the merged artifact, as text
  python3 bin/state.py show --json [name]   # one concept (or all), as JSON
  python3 bin/state.py set <name> <file|->  # write one concept from a JSON file or stdin
  python3 bin/state.py merge                # rebuild state.json only
  python3 bin/state.py history [n]          # the last n actions (default 20)
  python3 bin/state.py init                 # create the tree (idempotent)

EXIT CODES
  0 ok   1 bad usage or unreadable input   6 the state could not be read/written
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_ROOT = os.environ.get("ORCH_DIR") or os.path.expanduser("~/Projects/woodwork-orch")
CONCEPTS = ("policy", "issues", "prs", "queue", "answers")
# snapshot.json is a GitHub read, not state of ours: it is not merged into the artifact, whose
# readers want our decisions, not 300 KB of comment bodies. Its freshness is recorded instead.
NOT_MERGED = ("snapshot",)


def root() -> Path:
    return Path(os.environ.get("ORCH_DIR") or DEFAULT_ROOT)


def state_dir() -> Path:
    d = root() / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _atomic_write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2, sort_keys=True, default=str)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)  # atomic: a reader sees the old file or the new one, never half
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextlib.contextmanager
def _lock():
    """One writer at a time. The lock is a file, so it survives the process that took it."""
    lock_path = root() / "locks" / "state.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def read(name: str, default=None):
    p = state_dir() / f"{name}.json"
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"state: cannot read {p}: {exc}") from exc


def history_record(action: str, **fields) -> dict:
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "action": action, **fields}


def append_history(action: str, **fields) -> None:
    line = json.dumps(history_record(action, **fields), ensure_ascii=False)
    root().mkdir(parents=True, exist_ok=True)
    with open(root() / "history.jsonl", "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def write(name: str, value, action: str | None = None, **fields) -> None:
    """Write one concept, rebuild the artifact, log the action. Raises SystemExit(6) on failure."""
    if name not in CONCEPTS + NOT_MERGED and not name.startswith("slots/"):
        raise SystemExit(f"state: '{name}' is not a concept (docs/contracts.md §5)")
    with _lock():
        try:
            _atomic_write(state_dir() / f"{name}.json", value)
        except OSError as exc:
            print(f"state: cannot write {name}: {exc}", file=sys.stderr)
            raise SystemExit(6) from exc
        merge()
        append_history(action or f"write:{name}", **fields)


def merge() -> dict:
    """Rebuild state.json from state/. Slots are merged under their number."""
    merged: dict = {"schema": 1,
                    "rebuilt_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    for name in CONCEPTS:
        p = state_dir() / f"{name}.json"
        if p.exists():
            try:
                merged[name] = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                print(f"state: cannot read {p}: {exc} (the state cannot be merged)",
                      file=sys.stderr)
                raise SystemExit(6) from exc
    slots_dir = state_dir() / "slots"
    if slots_dir.is_dir():
        slots = {}
        for p in sorted(slots_dir.glob("*.json")):
            try:
                slots[p.stem] = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                slots[p.stem] = {"state": "unreadable"}
        merged["slots"] = slots
    snap = state_dir() / "snapshot.json"
    if snap.exists():
        try:
            merged["snapshot_at"] = json.loads(snap.read_text(encoding="utf-8")).get("fetched_at")
        except json.JSONDecodeError:
            merged["snapshot_at"] = "unreadable"
    _atomic_write(root() / "state.json", merged)
    return merged


def _read_env_policy() -> dict:
    """The policy of this machine, from the environment bin/paths.sh exports (contracts §3)."""
    out = {}
    for key, cast in (("SLOTS", int), ("MAX_OPEN_PRS", int), ("MAX_TURNS", int),
                      ("MANIFEST_CAP", int)):
        if os.environ.get(key):
            try:
                out[key] = cast(os.environ[key])
            except ValueError:
                pass
    for key in ("E2E_GATE", "CLAIM_MODE"):
        if os.environ.get(key):
            out[key] = os.environ[key]
    return out


def init() -> None:
    for d in ("state", "locks", "gates", "targets", "logs", "briefs", "reports"):
        (root() / d).mkdir(parents=True, exist_ok=True)
    policy = _read_env_policy()
    for name, default in (("policy", policy), ("issues", {}), ("prs", {}), ("queue", []),
                          ("answers", {})):
        if not (state_dir() / f"{name}.json").exists():
            _atomic_write(state_dir() / f"{name}.json", default)
    merge()


def _show_text(s: dict) -> str:
    out = []
    pol = s.get("policy") or {}
    issues = s.get("issues") or {}
    prs = s.get("prs") or {}
    slots = s.get("slots") or {}
    queue = s.get("queue") or []
    answers = s.get("answers") or {}
    ours = [p for p in prs.values() if p.get("ours")]
    out.append(f"slots   {len(slots)}  (policy SLOTS={pol.get('SLOTS', '?')})")
    for n, sl in sorted(slots.items(), key=lambda kv: str(kv[0])):
        out.append(f"  #{n}  {sl.get('state'):<10} issue {sl.get('issue', '-')}  "
                   f"{sl.get('branch', '-')}  node {sl.get('node', '-')}")
    out.append(f"issues  {len(issues)}  "
               f"free {sum(1 for i in issues.values() if i.get('verdict') == 'free')}  "
               f"taken {sum(1 for i in issues.values() if i.get('verdict') == 'taken')}")
    out.append(f"prs     {len(prs)}  ours {len(ours)} open  "
               f"findings {sum(int(p.get('open_findings') or 0) for p in prs.values())}")
    pending = [t for t in queue if t.get("status") == "new"]
    out.append(f"queue   {len(queue)} tasks, {len(pending)} new")
    waiting = {k: v for k, v in answers.items() if not v.get("answer")}
    out.append(f"asking  {len(waiting)} question(s) parked")
    if s.get("snapshot_at"):
        out.append(f"snapshot {s['snapshot_at']}")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "init":
        init()
        return 0
    if cmd == "merge":
        merge()
        return 0
    if cmd == "show":
        merged = merge()
        if "--json" in rest:
            rest = [r for r in rest if r != "--json"]
            value = merged.get(rest[0]) if rest else merged
            print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(_show_text(merged))
        return 0
    if cmd == "set":
        if len(rest) != 2:
            print("usage: state.py set <name> <file|->", file=sys.stderr)
            return 2
        name, src = rest
        raw = sys.stdin.read() if src == "-" else Path(src).read_text(encoding="utf-8")
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(f"state: {src} is not JSON: {exc}", file=sys.stderr)
            return 1
        write(name, value, f"set:{name}")
        return 0
    if cmd == "history":
        n = int(rest[0]) if rest else 20
        p = root() / "history.jsonl"
        lines = p.read_text(encoding="utf-8").splitlines()[-n:] if p.exists() else []
        for line in lines:
            rec = json.loads(line)
            extra = {k: v for k, v in rec.items() if k not in ("ts", "action")}
            print(f"{rec['ts']}  {rec['action']}  "
                  f"{json.dumps(extra, ensure_ascii=False) if extra else ''}".rstrip())
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
