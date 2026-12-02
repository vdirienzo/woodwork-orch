#!/usr/bin/env python3
"""state.py - the one writer of the orchestrator's state.

WHY: the state has to survive a crash, a reboot and a closed session, and it has to be readable by
many processes. One writer, atomic replaces made durable (the file AND its directory are fsynced),
one lock, read-modify-write inside that lock (a read outside it loses updates: F34), transactions
that a crash never leaves half-applied, and an append-only history: the things that keep a
JSON-on-disk state honest. The loop is level-triggered, so every input also has a VERSION a node
can record as the input it consumed (the observedGeneration pattern, docs/loop-v2.md §1.5).

WHAT: state/ holds one file per concept (docs/contracts.md §5, docs/loop-v2.md §1). state.json is
their merge, rebuilt after every write. Every write appends one line to history.jsonl. Names:
  a concept      policy issues prs queue answers marks selection attempts backoff budget snapshot
  slots/<n>      an agent lease (n = 1..9999)
  work/<key>     one unit of work (pr-340, issue-299, branch-…)
  results/<id>   the result an agent wrapper or a human recorded, until it is consumed
  archive/<g>/<name>  where consumed results and v1 slot files are moved (never merged)
The API (docs/loop-v2.md §2): read, read_many, write, update, delete, archive, transaction, mark,
inputs, version, version_of, list_names, merge, rotate_history, init, lock_held. Under the state
lock nothing may run a subprocess, the network or a sleep: an audit hook refuses it (M15).

USAGE
  python3 bin/state.py show                 # the merged artifact, as text
  python3 bin/state.py show --json [name]   # one part (or all), as JSON
  python3 bin/state.py set <name> <file|->  # write one name from a JSON file or stdin
  python3 bin/state.py merge                # rebuild state.json only
  python3 bin/state.py history [n]          # the last n actions (default 20)
  python3 bin/state.py init                 # create the tree (idempotent)
  python3 bin/state.py version <src>        # the version of an input (§1.5)
  python3 bin/state.py names <prefix>       # e.g. names work/
  python3 bin/state.py rotate-history --max-mb N   # move history.jsonl to logs/ above N MB

EXIT CODES
  0 ok   1 the input is not JSON (or cannot be read)   2 usage, or a name that is not a concept
  6 the state could not be read or written
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Iterator

DEFAULT_ROOT = os.environ.get("ORCH_DIR") or os.path.expanduser("~/Projects/woodwork-orch")
CONCEPTS = ("policy", "issues", "prs", "queue", "answers",
            "marks", "selection", "attempts", "backoff", "budget")
# The v1 concepts init creates; the v2 ones are created by their writers (an absent selection or
# budget means "not computed yet", which is not the same as an empty one).
INIT_CONCEPTS = ("policy", "issues", "prs", "queue", "answers")
# snapshot.json is a GitHub read, not state of ours: it is not merged into the artifact, whose
# readers want our decisions, not 1 MB of comment bodies. Its freshness is recorded instead.
NOT_MERGED = ("snapshot",)
PREFIXES = ("slots/", "work/", "results/", "archive/")
# What each global observer consumes (docs/loop-v2.md §1.5): the one table of watermarks.
WATERMARKS: dict[str, tuple[str, ...]] = {
    "adopt": ("snapshot", "deps"),
    "triage": ("snapshot",),
    "select": ("issues", "prs", "budget", "policy", "deps", "work:issues"),
}
PSEUDO_SOURCES = ("deps", "work:issues")
JOURNAL = ".journal.json"
RESULT_MUTABLE = ("consumed_at", "refused")  # the only fields of a result written after creation

_NAME_RES = {
    "slots/": re.compile(r"^slots/[1-9][0-9]{0,3}$"),
    "work/": re.compile(r"^work/[a-z][a-z0-9-]{0,62}[a-z0-9]$"),
    "results/": re.compile(r"^results/[A-Za-z0-9][A-Za-z0-9._-]{0,126}$"),
    "archive/": re.compile(r"^archive/[a-z0-9-]{1,32}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"),
}
_NODE_RE = re.compile(r"^[a-z][a-z0-9-]*$")


# --------------------------------------------------------------------------- errors and markers

class StateError(SystemExit):
    """Exit 6: the state could not be read or written. Never a red, never a green (contracts §4).

    The message is printed to stderr once, when it is raised: a SystemExit with an int code exits
    silently, and the reason must not be lost."""

    def __init__(self, message: str):
        super().__init__(6)
        self.message = message
        print(f"state: {message}", file=sys.stderr)

    def __str__(self) -> str:
        return self.message


class StateUsage(SystemExit):
    """Exit 2: a name that is not a concept, or an operation the name does not allow."""

    def __init__(self, message: str):
        super().__init__(2)
        self.message = message
        print(f"state: {message}", file=sys.stderr)

    def __str__(self) -> str:
        return self.message


class Corrupt:
    """What read_many gives for a file that exists and does not parse: a value, not an exception,
    so one corrupt work record cannot hide the others."""

    __slots__ = ("error",)

    def __init__(self, error: str):
        self.error = error

    def __eq__(self, other) -> bool:
        return isinstance(other, Corrupt) and other.error == self.error

    def __repr__(self) -> str:
        return f"Corrupt({self.error!r})"


class _Unchanged:
    __slots__ = ()

    def __repr__(self) -> str:
        return "UNCHANGED"


UNCHANGED = _Unchanged()  # an update fn returns it to say "no write"


# --------------------------------------------------------------------------- paths and names

def root() -> Path:
    return Path(os.environ.get("ORCH_DIR") or DEFAULT_ROOT)


def state_dir() -> Path:
    """The state directory, created (v1 behaviour). Reads never create it."""
    d = root() / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path(name: str) -> Path:
    return root() / "state" / f"{name}.json"


def _journal_path() -> Path:
    return root() / "state" / JOURNAL


def valid_name(name) -> bool:
    """A concept, or slots/<n>, work/<key>, results/<id>, archive/<group>/<name> (loop-v2 §1.2)."""
    if not isinstance(name, str):
        return False
    if name in CONCEPTS or name in NOT_MERGED:
        return True
    for prefix, rx in _NAME_RES.items():
        if name.startswith(prefix):
            return bool(rx.match(name))
    return False


def _check(name) -> None:
    if not valid_name(name):
        raise StateUsage(f"'{name}' is not a concept (docs/contracts.md §5, docs/loop-v2.md §1.2)")


def _now_iso(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def _natural(name: str) -> list:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


# --------------------------------------------------------------------------- bytes on disk

def _canonical(value) -> str:
    """The one serialisation: equal values have equal bytes (so a version is a content hash)."""
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n"


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateError(f"cannot read {path}: {exc}") from exc


def _try_parse(raw: bytes) -> tuple[object, str | None]:
    try:
        return json.loads(raw.decode("utf-8")), None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, str(exc)


def _parse(name: str, raw: bytes):
    value, err = _try_parse(raw)
    if err is not None:
        raise StateError(f"cannot read {_path(name)}: {err}")
    return value


def _fsync_dir(directory: Path) -> None:
    fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_text(path: Path, text: str) -> None:
    """Temp file in the same directory, fsync, rename, fsync the directory (N4). A reader sees the
    old file or the new one, never half; after a crash the rename is on disk or it is not."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _atomic_write(path: Path, value) -> None:
    """v1 helper, kept: write one JSON value atomically."""
    _atomic_write_text(path, _canonical(value))


# --------------------------------------------------------------------------- the lock

# One thread-local per PROCESS, shared by every copy of this module (bin/state.py run as __main__
# and imported as `state` are two module objects locking one file: their depth must be one).
_tls = getattr(sys, "_woodwork_state_tls", None) or threading.local()
sys._woodwork_state_tls = _tls

# M15: nothing runs a subprocess, the network or a sleep while holding the state lock - a slow
# `git status` under it stalls every reader and every heartbeat of the machine. Enforced with an
# audit hook (PEP 578) on the events that start one; ORCH_LOCK_GUARD=0 switches it off.
_GUARDED_EVENTS = frozenset({
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
    "os.forkpty", "pty.spawn", "time.sleep", "socket.connect", "socket.getaddrinfo",
    "socket.gethostbyname", "socket.gethostbyaddr", "urllib.Request"})


def lock_held() -> bool:
    """True while this thread holds the state lock (inside a transaction, a write, a merge)."""
    return bool(getattr(_tls, "depth", 0))


def _lock_guard(event: str, args) -> None:
    if event in _GUARDED_EVENTS and getattr(_tls, "depth", 0) \
            and os.environ.get("ORCH_LOCK_GUARD", "1") != "0":
        raise RuntimeError(f"state: {event} while this thread holds the state lock "
                           "(docs/loop-v2.md §2: no subprocess, network or sleep under the lock)")


if not getattr(sys, "_woodwork_state_guard", False):
    sys.addaudithook(_lock_guard)
    sys._woodwork_state_guard = True


def _sleep_guarded(real: Callable[[float], object]) -> Callable[[float], object]:
    """FD-7: the `time.sleep` audit event exists only from Python 3.11 (D5 allows 3.9), so on
    3.9/3.10 time.sleep itself is wrapped with the same guard."""
    def sleep(secs):
        _lock_guard("time.sleep", (secs,))
        return real(secs)
    sleep._woodwork_guarded = True
    return sleep


if sys.version_info < (3, 11) and not getattr(time.sleep, "_woodwork_guarded", False):
    time.sleep = _sleep_guarded(time.sleep)


@contextlib.contextmanager
def _lock(exclusive: bool = True, wait_s: float | None = None) -> Iterator[None]:
    """One writer at a time (LOCK_EX), consistent readers (LOCK_SH). The lock is a file, so it
    covers every process; it is re-entrant inside one thread (flock is not re-entrant across file
    descriptors, so a nested open would deadlock). Whoever holds it exclusively first finishes a
    transaction a crashed writer left in the journal."""
    if getattr(_tls, "depth", 0):
        if exclusive and not _tls.exclusive:
            raise RuntimeError("state: a shared lock cannot be upgraded from inside itself")
        _tls.depth += 1
        try:
            yield
        finally:
            _tls.depth -= 1
        return
    path = root() / "locks" / "state.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
    except OSError as exc:
        raise StateError(f"cannot open the lock {path}: {exc}") from exc
    try:
        try:
            _flock(fh, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH, wait_s, path)
            if not exclusive and _journal_path().exists():
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)  # only an exclusive holder may finish it
                exclusive = True
        except OSError as exc:
            raise StateError(f"cannot lock {path}: {exc}") from exc
        _tls.depth, _tls.exclusive = 1, exclusive
        try:
            if exclusive:
                _replay_journal()
            yield
        finally:
            _tls.depth, _tls.exclusive = 0, False
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _flock(fh, how: int, wait_s: float | None, path: Path) -> None:
    """flock, blocking (wait_s None) or polled for at most wait_s seconds (QA-I-41: a process
    frozen inside a transaction keeps the lock; a caller that must not hang - lease.thaw - gives
    up with StateError, exit 6). The polling sleep runs before this thread holds the lock, so the
    M15 guard does not apply to it."""
    if wait_s is None:
        fcntl.flock(fh.fileno(), how)
        return
    deadline = time.monotonic() + max(0.0, float(wait_s))
    while True:
        try:
            fcntl.flock(fh.fileno(), how | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise StateError(f"the state lock {path} is held by another process (frozen inside "
                                 f"a transaction?): gave up after {float(wait_s):g} s") from None
            time.sleep(0.05)


# --------------------------------------------------------------------------- history

def history_record(action: str, **fields) -> dict:
    return {"ts": _now_iso(), "action": action, **fields}


def _append_history(records: list[dict]) -> None:
    if not records:
        return
    text = "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in records)
    data = text.encode("utf-8", errors="surrogateescape")
    root().mkdir(parents=True, exist_ok=True)
    fd = os.open(str(root() / "history.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def append_history(action: str, **fields) -> None:
    """One line, under the lock (the engine's `decide` lines use it, F74)."""
    with _lock():
        try:
            _append_history([history_record(action, **fields)])
        except OSError as exc:
            raise StateError(f"cannot append to history.jsonl: {exc}") from exc


def _history_has_tx(tx_id: str) -> bool:
    path = root() / "history.jsonl"
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 262144))
            tail = fh.read()
    except FileNotFoundError:
        return False
    return f'"tx": "{tx_id}"'.encode() in tail


# --------------------------------------------------------------------------- applying ops

def _apply_op(op: dict) -> None:
    """One op of a commit. Idempotent, because a crashed commit is replayed from its journal."""
    kind = op["op"]
    if kind == "write":
        _atomic_write_text(_path(op["name"]), op["text"])
    elif kind == "delete":
        path = _path(op["name"])
        try:
            path.unlink()
        except FileNotFoundError:
            return
        _fsync_dir(path.parent)
    elif kind == "move":
        src, dst = _path(op["name"]), _path(op["to"])
        if not src.exists():
            return  # already moved (a replay)
        # A replay must move only the bytes the transaction meant to move: archive(slots/n) then
        # write(slots/n) (the migration, §1.7) leaves the NEW file at the source once both ops
        # ran, and moving it again would overwrite the archived bytes.
        want = op.get("sha256")
        if want is not None:
            if hashlib.sha256(src.read_bytes()).hexdigest() != want:
                return  # the move happened; a later op of the same transaction wrote the name
        elif dst.exists():
            return  # a journal without digests: the destination proves the move happened
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)  # the bytes are moved, never rewritten
        _fsync_dir(dst.parent)
        _fsync_dir(src.parent)
    else:
        raise StateError(f"unknown op in a transaction: {kind!r}")


def _write_journal(doc: dict) -> None:
    _atomic_write_text(_journal_path(), json.dumps(doc, ensure_ascii=True, sort_keys=True) + "\n")


def _unlink_journal() -> None:
    path = _journal_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _fsync_dir(path.parent)


def _replay_journal() -> None:
    """Finish the transaction a crashed writer journaled: re-apply its ops, rebuild the artifact,
    log the lines it had not logged yet, drop the journal (loop-v2 §2, commit step)."""
    raw = _read_bytes(_journal_path())
    if raw is None:
        return
    doc, err = _try_parse(raw)
    if err is not None or not isinstance(doc, dict) or not isinstance(doc.get("ops"), list):
        raise StateError(f"cannot read the journal {_journal_path()}: {err or 'not a journal'} "
                         "(a writer died mid-commit; look at it before removing it)")
    try:
        for op in doc["ops"]:
            _apply_op(op)
        _rebuild_artifact()
        if not _history_has_tx(str(doc.get("tx"))):
            _append_history(list(doc.get("history") or []))
        _unlink_journal()
    except OSError as exc:
        raise StateError(f"cannot finish the journaled transaction {doc.get('tx')}: {exc}") from exc


def _rebuild_artifact() -> None:
    """state.json after a commit or a replay (FD-1): the files under state/ are the truth and they
    have landed, so an artifact that cannot be rebuilt is reported, never raised - raising here
    would tell a writer its committed write failed and leave the journal to block every reader."""
    try:
        _merge_locked(strict=False)
    except (OSError, StateError) as exc:
        key = ("state.json", str(exc))
        if key not in _warned_corrupt:
            _warned_corrupt.add(key)
            print(f"state: state.json was not rebuilt ({exc}); the state itself is written",
                  file=sys.stderr)


# --------------------------------------------------------------------------- transactions

class Tx:
    """The writes of one transaction, buffered until the block ends, under one exclusive lock."""

    def __init__(self, action: str, fields: dict):
        self.action = action
        self.fields = dict(fields)
        self._ops: list[dict] = []
        self._pending: dict[str, tuple[str, str | None]] = {}  # name -> ("text", t) | ("gone", None)
        self._lines: list[dict] = []
        self._open = True

    def _alive(self) -> None:
        if not self._open:
            raise RuntimeError("state: this transaction is closed")

    def read(self, name: str, default=None, *, raw: bool = False):
        """Read-your-writes. raw=True: the file's text, unparsed (None when absent)."""
        self._alive()
        _check(name)
        if name in self._pending:
            kind, text = self._pending[name]
            if kind == "gone":
                return None if raw else copy.deepcopy(default)
            return text if raw else _parse(name, text.encode("utf-8", errors="surrogateescape"))
        data = _read_bytes(_path(name))
        if data is None:
            return None if raw else copy.deepcopy(default)
        if raw:
            return data.decode("utf-8", errors="surrogateescape")
        return _parse(name, data)

    def write(self, name: str, value, action: str | None = None, *, quiet: bool = False,
              **fields) -> None:
        self._alive()
        _check(name)
        if name.startswith("archive/"):
            raise StateUsage(f"{name}: the archive is written by archive() only")
        if name.startswith("results/"):
            self._check_write_once(name, value)
        text = _canonical(value)
        self._ops.append({"op": "write", "name": name, "text": text, "action": action,
                          "fields": fields, "quiet": quiet})
        self._pending[name] = ("text", text)

    def _check_write_once(self, name: str, value) -> None:
        """A result is written once: later writes may only set RESULT_MUTABLE fields (Minor 29),
        so a late heartbeat failure can never overwrite the DONE the agent reported."""
        old = self.read(name, raw=True)
        if old is None:
            return
        prev, err = _try_parse(old.encode("utf-8", errors="surrogateescape"))
        if err is not None:
            return  # a corrupt result may be repaired

        def fixed(doc):
            return {k: v for k, v in doc.items() if k not in RESULT_MUTABLE} \
                if isinstance(doc, dict) else doc
        if _canonical(fixed(prev)) != _canonical(fixed(value)):
            raise StateUsage(f"{name} is write-once: only {', '.join(RESULT_MUTABLE)} may change")

    def update(self, name: str, fn: Callable[[object], object], action: str | None = None,
               default=None, *, quiet: bool = False, **fields):
        """fn(a copy of the current value) -> the new value, or UNCHANGED. An equal value is no
        write. Returns the value that holds afterwards."""
        old = self.read(name, default)
        new = fn(copy.deepcopy(old))
        if new is UNCHANGED or _canonical(new) == _canonical(old):
            return old
        self.write(name, new, action, quiet=quiet, **fields)
        return copy.deepcopy(new)

    def delete(self, name: str, action: str | None = None, *, quiet: bool = False,
               **fields) -> bool:
        """Only slots/<n>, and never a slot that holds a lease. False when there is no file."""
        self._alive()
        _check(name)
        if not name.startswith("slots/"):
            raise StateUsage(f"{name} cannot be deleted: only slots/<n> can (loop-v2 §1.2)")
        text = self.read(name, raw=True)
        if text is None:
            return False
        doc, _ = _try_parse(text.encode("utf-8", errors="surrogateescape"))
        if isinstance(doc, dict) and doc.get("schema") == 2 \
                and doc.get("state") in ("leased", "draining"):
            raise StateUsage(f"{name} holds a lease ({doc['state']}): release it first")
        self._ops.append({"op": "delete", "name": name, "action": action, "fields": fields,
                          "quiet": quiet})
        self._pending[name] = ("gone", None)
        return True

    def archive(self, name: str, group: str, action: str | None = None, *, quiet: bool = False,
                **fields) -> str:
        """Move results/<id> or slots/<n> to archive/<group>/<basename> (a different file already
        there gets the suffix -<sha8 of the bytes>). Returns the archive name."""
        self._alive()
        _check(name)
        if not name.startswith(("results/", "slots/")):
            raise StateUsage(f"{name} cannot be archived: only results/ and slots/ are")
        target = f"archive/{group}/{name.split('/', 1)[1]}"
        _check(target)
        text = self.read(name, raw=True)
        if text is None:
            raise StateUsage(f"{name} does not exist: nothing to archive")
        there = self.read(target, raw=True)
        if there is not None and there != text:
            digest = hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()
            target = f"{target}-{digest[:8]}"
            _check(target)
        digest = hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()
        self._ops.append({"op": "move", "name": name, "to": target, "sha256": digest,
                          "action": action, "fields": fields, "quiet": quiet})
        self._pending[name] = ("gone", None)
        self._pending[target] = ("text", text)
        return target

    def names(self, prefix: str) -> list[str]:
        """The names under prefix: on disk, plus pending writes, minus pending deletes."""
        self._alive()
        found = set(list_names(prefix))
        for name, (kind, _) in self._pending.items():
            if name.startswith(prefix) and "/" not in name[len(prefix):]:
                (found.add if kind == "text" else found.discard)(name)
        return sorted(found, key=_natural)

    def _savepoint(self) -> tuple:
        return len(self._ops), dict(self._pending), len(self._lines)

    def _rollback(self, mark: tuple) -> None:
        ops, pending, lines = mark
        del self._ops[ops:]
        self._pending = pending
        del self._lines[lines:]

    def history(self, action: str, **fields) -> None:
        """An extra history line, written when the transaction commits."""
        self._alive()
        self._lines.append(history_record(action, **fields))

    def _commit(self) -> None:
        lines = []
        for op in self._ops:
            if not op["quiet"]:
                act = op["action"] or f"{self.action}:{op['name']}"
                lines.append(history_record(act, **{**self.fields, **op["fields"]}))
        lines += self._lines
        if not self._ops:
            try:
                _append_history(lines)
            except OSError as exc:
                raise StateError(f"cannot append to history.jsonl: {exc}") from exc
            return
        journaled = len(self._ops) > 1  # one atomic replace needs no journal
        current = self._ops[0]["name"]
        try:
            if journaled:
                tx_id = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{secrets.token_hex(4)}"
                for line in lines:
                    line["tx"] = tx_id
                _write_journal({"tx": tx_id, "action": self.action, "at": _now_iso(),
                                "ops": [{k: op[k] for k in ("op", "name", "text", "to", "sha256")
                                         if k in op} for op in self._ops],
                                "history": lines})
            for op in self._ops:
                current = op["name"]
                _apply_op(op)
            current = "state.json"
            _rebuild_artifact()
            current = "history.jsonl"
            _append_history(lines)
            if journaled:
                _unlink_journal()
        except OSError as exc:
            raise StateError(f"cannot write {current}: {exc}") from exc


@contextlib.contextmanager
def transaction(action: str = "tx", *, lock_wait_s: float | None = None, **fields) -> Iterator[Tx]:
    """One exclusive lock for the whole block. Writes land together when the block ends normally
    (crash-atomic: a commit of several ops is journaled first); an exception applies nothing. A
    transaction opened inside another one of the same thread joins it as a SAVEPOINT (FD-3): if
    the inner block raises, its writes and history lines are dropped before the exception
    propagates, so a caller that catches it commits only its own writes. lock_wait_s (QA-I-41):
    wait at most that long for the lock, then StateError (6) - a nested transaction never waits."""
    active = getattr(_tls, "tx", None)
    if active is not None:
        mark = active._savepoint()
        try:
            yield active
        except BaseException:
            active._rollback(mark)
            raise
        return
    with _lock(exclusive=True, wait_s=lock_wait_s):
        tx = Tx(action, fields)
        _tls.tx = tx
        try:
            yield tx
            tx._commit()
        finally:
            _tls.tx = None
            tx._open = False


# --------------------------------------------------------------------------- the module API

def read(name: str, default=None):
    """One file, unlocked (an atomic replace means never half a file). Missing → default;
    unreadable → StateError (exit 6; v1 exited 1, N2). Reads create nothing. Inside a transaction
    of this thread it reads through it (its pending writes included, Minor 28); read_many, version
    and inputs always read the disk as it was before the transaction."""
    _check(name)
    active = getattr(_tls, "tx", None)
    if active is not None and active._open:
        return active.read(name, default)
    data = _read_bytes(_path(name))
    if data is None:
        return copy.deepcopy(default)
    return _parse(name, data)


def write(name: str, value, action: str | None = None, *, quiet: bool = False, **fields) -> None:
    """Write one name (always), rebuild the artifact, log `action or write:<name>`."""
    _check(name)
    act = action or f"write:{name}"
    active = getattr(_tls, "tx", None)
    if active is not None:
        active.write(name, value, act, quiet=quiet, **fields)
        return
    with transaction(act) as tx:
        tx.write(name, value, act, quiet=quiet, **fields)


def update(name: str, fn: Callable[[object], object], action: str, default=None, *,
           quiet: bool = False, **fields):
    """Read-modify-write under ONE exclusive lock (F34). Returns the value that holds afterwards."""
    _check(name)
    active = getattr(_tls, "tx", None)
    if active is not None:
        return active.update(name, fn, action, default, quiet=quiet, **fields)
    with transaction(action) as tx:
        return tx.update(name, fn, action, default, quiet=quiet, **fields)


def delete(name: str, action: str | None = None, **fields) -> bool:
    _check(name)
    act = action or f"delete:{name}"
    active = getattr(_tls, "tx", None)
    if active is not None:
        return active.delete(name, act, **fields)
    with transaction(act) as tx:
        return tx.delete(name, act, **fields)


def archive(name: str, group: str, action: str | None = None, **fields) -> str:
    _check(name)
    act = action or f"archive:{name}"
    active = getattr(_tls, "tx", None)
    if active is not None:
        return active.archive(name, group, act, **fields)
    with transaction(act) as tx:
        return tx.archive(name, group, act, **fields)


def mark(node: str, **inputs) -> dict:
    """marks[node] = the input versions the node consumed, plus `at`. Always a write: the record
    that the observer ran, even when it changed nothing (F11, F12)."""
    if not isinstance(node, str) or not _NODE_RE.match(node):
        raise StateUsage(f"'{node}' is not a node id")
    record = {**inputs, "at": _now_iso()}
    with transaction(f"mark:{node}") as tx:
        marks = tx.read("marks", {})
        marks = dict(marks) if isinstance(marks, dict) else {}
        marks[node] = record
        tx.write("marks", marks, f"mark:{node}", node=node)
    return record


def list_names(prefix: str) -> list[str]:
    """The names on disk under slots/, work/, results/ or archive/<group>/, numbers in order."""
    if prefix not in PREFIXES[:3] and not re.match(r"^archive/[a-z0-9-]{1,32}/$", prefix or ""):
        raise StateUsage(f"'{prefix}' is not a prefix of names (slots/ work/ results/ archive/<g>/)")
    try:
        return _names_on_disk(prefix)
    except OSError as exc:  # every reader: could-not-read is 6, never a traceback (contracts §4)
        raise StateError(f"cannot list {root() / 'state' / prefix.rstrip('/')}: {exc}") from exc


def _names_on_disk(prefix: str) -> list[str]:
    """list_names without the error translation (an OSError propagates)."""
    directory = root() / "state" / prefix.rstrip("/")
    if not directory.is_dir():
        return []
    names = [prefix + p.name[:-5] for p in directory.iterdir()
             if p.name.endswith(".json") and p.is_file() and valid_name(prefix + p.name[:-5])]
    return sorted(names, key=_natural)


def _work_records() -> list:
    out = []
    for name in list_names("work/"):
        data = _read_bytes(_path(name))
        value, err = _try_parse(data) if data is not None else (None, "vanished")
        if err is None:
            out.append(value)
    return out


def version_of(src: str, raw: bytes | None = None, value=None) -> str:
    """The version of an input from what was already read (loop-v2 §1.5)."""
    if src == "work:issues":
        records = value if value is not None else _work_records()
        if isinstance(records, dict):
            records = list(records.values())
        held: set[int] = set()
        for rec in records or []:
            if not isinstance(rec, dict) or rec.get("closed") or rec.get("unreadable"):
                continue
            issues = rec.get("issues")
            if not isinstance(issues, list):
                # NR-6: a malformed field (a hand edit) never crashes a lane: it is skipped here
                # and the engine's shape check reports the record
                issues = []
            for n in [rec.get("issue"), *issues]:
                if isinstance(n, int) or (isinstance(n, str) and n.isdigit()):
                    held.add(int(n))
        return "sha256:" + hashlib.sha256(json.dumps(sorted(held)).encode()).hexdigest()
    if raw is None:
        return "absent"
    if src == "snapshot":
        doc = value
        if doc is None:
            doc, _ = _try_parse(raw)
        if isinstance(doc, dict) and isinstance(doc.get("fetched_at"), str):
            # QA-I-60: fetched_at has a one-second resolution, so the content decides too: two
            # reads within one second are two versions (readable prefix, content-based suffix)
            return f"fetched:{doc['fetched_at']}+{hashlib.sha256(raw).hexdigest()[:16]}"
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def version(src: str) -> str:
    """The version of an input: snapshot → fetched:<fetched_at>; a concept or name → sha256 of
    its bytes; deps → of ORCH_DIR/deps.json; work:issues → of the issues open items hold."""
    if src == "deps":
        return version_of("deps", _read_bytes(root() / "deps.json"))
    if src == "work:issues":
        return version_of("work:issues")
    _check(src)
    return version_of(src, _read_bytes(_path(src)))


def inputs(node: str) -> dict[str, str]:
    """{src: version(src)} for what WATERMARKS says the node consumes. Capture it BEFORE reading
    the inputs, mark with it after: that can over-trigger, never under-trigger (F12)."""
    if node not in WATERMARKS:
        raise StateUsage(f"'{node}' has no watermarks (state.WATERMARKS)")
    return {src: version(src) for src in WATERMARKS[node]}


def _read_entry(name: str) -> tuple[object, str]:
    try:
        data = _path(name).read_bytes()
    except FileNotFoundError:
        return None, "absent"
    except OSError as exc:
        return Corrupt(f"{name}: {exc}"), "unreadable"
    value, err = _try_parse(data)
    if err is not None:
        return Corrupt(f"{name}: {err}"), "sha256:" + hashlib.sha256(data).hexdigest()
    return value, version_of(name, data, value)


def read_many(names: Iterable[str] = (), prefixes: Iterable[str] = ()) -> dict[str, tuple]:
    """One consistent cut, under the shared lock: {name: (value, version)} for every name and
    every existing name under each prefix. Missing → (None, "absent"); a file that does not
    parse → (Corrupt(error), version). Used by workflow.View.load (F58)."""
    names = list(names)
    prefixes = list(prefixes)
    for name in names:
        _check(name)
    out: dict[str, tuple] = {}
    with _lock(exclusive=False):
        for name in names:
            out[name] = _read_entry(name)
        for prefix in prefixes:
            for name in list_names(prefix):
                out[name] = _read_entry(name)
    return out


_warned_corrupt: set = set()


def _merge_locked(strict: bool = True) -> dict:
    """Rebuild state.json. strict (merge(), init()): a concept that cannot be read is exit 6, as
    v1. Not strict (a commit, a replay; FD-1): the artifact is derived, so a hand-edited concept
    must not wedge every writer and reader - it is merged as {"unreadable": true, "error"} and
    reported once on stderr; the concept's own readers still get 6."""
    merged: dict = {"schema": 2, "rebuilt_at": _now_iso()}
    sdir = root() / "state"
    for name in CONCEPTS:
        path = sdir / f"{name}.json"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            if strict:
                raise StateError(f"cannot read {path}: {exc}") from exc
            value, err = None, str(exc)
        else:
            value, err = _try_parse(data)
        if err is not None:
            if strict:
                raise StateError(f"cannot read {path}: {err} (the state cannot be merged)")
            merged[name] = {"unreadable": True, "error": err}
            if (name, err) not in _warned_corrupt:
                _warned_corrupt.add((name, err))
                print(f"state: {path} cannot be read ({err}): state.json marks it unreadable and "
                      "its readers exit 6; fix or restore the file", file=sys.stderr)
            continue
        merged[name] = value
    for prefix, key, unreadable in (("slots/", "slots", {"state": "unreadable"}),
                                    ("work/", "work", {"unreadable": True}),
                                    ("results/", "results", {"unreadable": True})):
        if not (sdir / key).is_dir():
            continue
        try:
            names = _names_on_disk(prefix)
        except OSError as exc:
            if strict:
                raise StateError(f"cannot list {sdir / key}: {exc}") from exc
            merged[key] = {"unreadable": True, "error": str(exc)}
            continue
        part = {}
        for name in names:
            try:
                data = _path(name).read_bytes()
                value, err = _try_parse(data)
            except OSError as exc:
                value, err = None, str(exc)
            part[name.split("/", 1)[1]] = dict(unreadable) if err is not None else value
        merged[key] = part
    snap_at = _snapshot_at(sdir / "snapshot.json")
    if snap_at is not _ABSENT:
        merged["snapshot_at"] = snap_at
    _atomic_write_text(root() / "state.json", _canonical(merged))
    return merged


_ABSENT = object()
_snap_cache: dict = {}


def _snapshot_at(path: Path):
    """The snapshot's fetched_at for the artifact. The snapshot is ~1 MB and every write merges,
    so the parse is cached on the file's identity (inode, size, mtime)."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return _ABSENT
    except OSError:
        return "unreadable"  # the snapshot is not merged: its readers report it themselves
    key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
    if _snap_cache.get("key") != key:
        try:
            raw = path.read_bytes()
        except OSError:
            return "unreadable"
        value, err = _try_parse(raw)
        _snap_cache["key"] = key
        _snap_cache["value"] = (value.get("fetched_at") if isinstance(value, dict) else None) \
            if err is None else "unreadable"
    return _snap_cache["value"]


def merge() -> dict:
    """Rebuild state.json from state/, under the exclusive lock (a reader's merge must not
    overwrite a writer's newer artifact, N3). Creates nothing inside state/."""
    with _lock():
        try:
            return _merge_locked()
        except OSError as exc:
            raise StateError(f"cannot write {root() / 'state.json'}: {exc}") from exc


def rotate_history(max_mb: float) -> str | None:
    """Move history.jsonl to logs/history-<UTC>.jsonl when it is larger than max_mb (F72: an
    optional, documented step). Returns the new path relative to ORCH_DIR, or None."""
    if not isinstance(max_mb, (int, float)) or not math.isfinite(max_mb) or max_mb <= 0:
        raise StateUsage(f"rotate-history --max-mb must be a positive number, not {max_mb!r}")
    with _lock():
        path = root() / "history.jsonl"
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StateError(f"cannot read {path}: {exc}") from exc
        if size <= float(max_mb) * 1024 * 1024:
            return None
        logs = root() / "logs"
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        try:
            logs.mkdir(parents=True, exist_ok=True)
            target, i = logs / f"history-{stamp}.jsonl", 1
            while target.exists():
                target, i = logs / f"history-{stamp}-{i}.jsonl", i + 1
            os.replace(path, target)
            _fsync_dir(logs)
            _fsync_dir(root())
        except OSError as exc:
            raise StateError(f"cannot rotate {path}: {exc}") from exc
        return str(target.relative_to(root()))


def init() -> None:
    """Create the tree and the v1 concepts that are missing (idempotent). The policy recorded is
    the effective one (bin/rules.py policy_from_env: every key, with its default)."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import rules  # noqa: PLC0415 - state.py stays importable without it

    try:
        for d in ("state", "locks", "gates", "targets", "logs", "briefs", "reports"):
            (root() / d).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StateError(f"cannot create the tree under {root()}: {exc}") from exc
    defaults = {"policy": rules.policy_from_env(), "issues": {}, "prs": {}, "queue": [],
                "answers": {}}
    with _lock():
        try:
            for name in INIT_CONCEPTS:
                if not _path(name).exists():
                    _atomic_write_text(_path(name), _canonical(defaults[name]))
            _merge_locked()
        except OSError as exc:
            raise StateError(f"cannot initialise {root() / 'state'}: {exc}") from exc


# --------------------------------------------------------------------------- the command line

def _show_text(s: dict) -> str:
    out = []
    pol = s.get("policy") or {}
    issues = s.get("issues") or {}
    prs = s.get("prs") or {}
    slots = s.get("slots") or {}
    work = s.get("work") or {}
    queue = s.get("queue") or []
    answers = s.get("answers") or {}
    ours = [p for p in prs.values() if isinstance(p, dict) and p.get("ours")]
    out.append(f"slots   {len(slots)}  (policy SLOTS={pol.get('SLOTS', '?')})")
    for n, sl in sorted(slots.items(), key=lambda kv: _natural(str(kv[0]))):
        sl = sl if isinstance(sl, dict) else {"state": "unreadable"}
        holder = sl.get("holder") or {}
        out.append(f"  #{n}  {str(sl.get('state')):<10} "
                   f"{holder.get('subject') or ('issue ' + str(sl.get('issue', '-')))}  "
                   f"{holder.get('node') or sl.get('branch', '-')}")
    out.append(f"work    {len(work)} item(s), "
               f"{sum(1 for w in work.values() if isinstance(w, dict) and not w.get('closed'))} open")
    out.append(f"issues  {len(issues)}  "
               f"free {sum(1 for i in issues.values() if isinstance(i, dict) and i.get('verdict') == 'free')}  "
               f"taken {sum(1 for i in issues.values() if isinstance(i, dict) and i.get('verdict') == 'taken')}")
    out.append(f"prs     {len(prs)}  ours {len(ours)} open  "
               f"findings {sum(int(p.get('open_findings') or 0) for p in prs.values() if isinstance(p, dict))}")
    pending = [t for t in queue if isinstance(t, dict) and t.get("status") == "new"]
    out.append(f"queue   {len(queue)} tasks, {len(pending)} new")
    waiting = {k: v for k, v in answers.items() if isinstance(v, dict) and not v.get("answer")}
    out.append(f"asking  {len(waiting)} question(s) parked")
    if s.get("snapshot_at"):
        out.append(f"snapshot {s['snapshot_at']}")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd in ("-h", "--help"):
        print(__doc__)
        return 0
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
        try:
            raw = sys.stdin.read() if src == "-" else Path(src).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"state: cannot read {src}: {exc}", file=sys.stderr)
            return 1
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(f"state: {src} is not JSON: {exc}", file=sys.stderr)
            return 1
        write(name, value, f"set:{name}")
        return 0
    if cmd == "history":
        try:
            n = int(rest[0]) if rest else 20
        except ValueError:
            print("usage: state.py history [n]", file=sys.stderr)
            return 2
        p = root() / "history.jsonl"
        try:
            lines = p.read_text(encoding="utf-8").splitlines()[-n:] if p.exists() else []
        except OSError as exc:
            raise StateError(f"cannot read {p}: {exc}") from exc
        for line in lines:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                print(f"(unreadable line) {line[:120]}")
                continue
            extra = {k: v for k, v in rec.items() if k not in ("ts", "action")}
            print(f"{rec.get('ts')}  {rec.get('action')}  "
                  f"{json.dumps(extra, ensure_ascii=False) if extra else ''}".rstrip())
        return 0
    if cmd == "version":
        if len(rest) != 1:
            print("usage: state.py version <src>", file=sys.stderr)
            return 2
        print(version(rest[0]))
        return 0
    if cmd == "names":
        if len(rest) != 1:
            print("usage: state.py names <prefix>", file=sys.stderr)
            return 2
        for name in list_names(rest[0]):
            print(name)
        return 0
    if cmd == "rotate-history":
        if len(rest) != 2 or rest[0] != "--max-mb":
            print("usage: state.py rotate-history --max-mb N", file=sys.stderr)
            return 2
        try:
            max_mb = float(rest[1])
        except ValueError:
            print("usage: state.py rotate-history --max-mb N (a number)", file=sys.stderr)
            return 2
        moved = rotate_history(max_mb)
        print(f"rotated to {moved}" if moved else f"history.jsonl is not over {max_mb:g} MB: kept")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
