#!/usr/bin/env python3
"""lease.py - agent leases in state/slots/<n>.json: who holds a slot, and whether it is still them.

WHY: v1 kept a LIVE slot state without ever checking the pid (F21: a crashed agent blocked the loop
forever) and judged "ours" by a process's cwd (F33: any shell in the repo qualified, a reused pid was
signalled, and cargo/rustc children kept running after a freeze). A slot is now a LEASE (the
Kubernetes Lease: holder, renew time, duration) held by one agent wrapper, whose identity is its pid
AND its start time (field 22 of /proc/<pid>/stat) AND the boot id: a pid alone is a number the
kernel hands out again. Signals go through a pidfd opened after the identity check and re-checked
after the open, to the process group the wrapper created with setsid - and only when the lease's
own process leads that group. Only agent leases count against SLOTS (F48).

WHAT (docs/loop-v2.md §3.1)
  boot_id, proc_start, proc_pgid, parse_stat, identity, identity_matches
  acquire(subject, node, slots_max, timeout_s)   one transaction: one lease per subject, at most
                                                 SLOTS leases, never over a v1 slot file
  bind(lease_id, pid=None)     the wrapper records its own identity
  heartbeat(lease_id)          renew (no history line); LeaseLost once the lease is not ours
  release(lease_id, outcome)   free the slot (idempotent)
  expired(lease, now, frozen=False) -> reboot | unbound | pid-gone | pid-reused | no-heartbeat |
                                       deadline | None
  signal(lease, sig) -> signalled-group | signalled-pid | gone | refused:<why> |
                        skipped:v1-legacy <why> (NR-2: reported, never a refusal)
  leases(), thaw(since, until=None)

USAGE
  python3 bin/lease.py list [--json]                 # every slot, and whether its holder is alive
  python3 bin/lease.py expired [--json]              # what the reaper would reap, and why
  python3 bin/lease.py signal (--all|--slot N) SIG   # SIG: STOP CONT TERM KILL
  python3 bin/lease.py thaw --since ISO              # after a freeze: renew, extend the deadlines

ENVIRONMENT
  LEASE_TTL_S (180) heartbeat TTL; LEASE_BIND_S (60) time to bind a new lease; ORCH_DIR

EXIT CODES
  0 ok (also when nothing was signalled)   2 usage   6 the state could not be read
"""
from __future__ import annotations

import calendar
import errno
import json
import os
import re
import secrets
import signal as _signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import state  # noqa: E402  the one writer of state/

BOOT_ID = "/proc/sys/kernel/random/boot_id"
LIVE = ("leased", "draining")
# QA-I-41: how long `thaw` waits for the state lock. A wrapper frozen inside its heartbeat's
# transaction keeps the lock until it is continued, so thaw must give up (6) rather than hang;
# resume sends its CONT first and retries. THAW_LOCK_WAIT_S in the environment overrides it.
THAW_LOCK_WAIT_S = 3.0
# Refusals that are not failures of `lease.py signal`: a pid reused by another process (ours is
# gone) and an unbound lease (the wrapper checks the pause itself once it binds, Minor 14).
_NOT_A_FAILURE = ("refused:not ours", "refused:no pid recorded")
SIGNALS = {"STOP": _signal.SIGSTOP, "CONT": _signal.SIGCONT, "TERM": _signal.SIGTERM,
           "KILL": _signal.SIGKILL}
_ID_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ISO = "%Y-%m-%dT%H:%M:%SZ"
_warned = {"fallback": False}


class NoSlot(Exception):
    """No lease could be acquired; `reason` says why (no free slot, already held, a v1 file)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class SlotUnreadable(NoSlot):
    """M-10 (round 2a): a slot file that cannot be read may hold a lease, and its holder is
    unknown, so no lease is granted at all while it exists (a NoSlot: a caller that skips on
    NoSlot never grants; a CLI maps it to exit 6, "could not check")."""


class LeaseLost(Exception):
    """The slot no longer holds this lease (released, reaped, or bound to someone else)."""


# --------------------------------------------------------------------------- small helpers

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def _iso(t: float) -> str:
    return time.strftime(_ISO, time.gmtime(t))


def _epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(text, _ISO)))
    except ValueError:
        return None


def _is_v2(doc) -> bool:
    return isinstance(doc, dict) and doc.get("schema") == 2


def _well_formed(doc) -> bool:
    """A slot doc lease.py can act on: an object whose holder, when present, is an object too
    (QA's k19: a string holder made acquire raise AttributeError). Anything else is unreadable."""
    return isinstance(doc, dict) and (doc.get("holder") is None or isinstance(doc.get("holder"), dict))


def _slot_doc(tx, name: str) -> dict:
    """A slot file as a dict; one that does not parse, or is malformed, is {"state": "unreadable"}
    (never a lease: its holder is unknown, M-10)."""
    text = tx.read(name, raw=True)
    try:
        doc = json.loads(text) if text is not None else None
    except ValueError:
        doc = None
    return doc if _well_formed(doc) else {"state": "unreadable"}


def _find(tx, lease_id: str):
    for name in tx.names("slots/"):
        doc = _slot_doc(tx, name)
        if _is_v2(doc) and doc.get("lease") == lease_id and doc.get("state") in LIVE:
            return int(name.split("/")[1]), doc
    return None


# --------------------------------------------------------------------------- identity

def boot_id() -> str | None:
    try:
        return Path(BOOT_ID).read_text(encoding="ascii").strip() or None
    except OSError:
        return None


def parse_stat(text: str) -> dict | None:
    """The fields of /proc/<pid>/stat the leases need. The command name (field 2) may contain
    spaces and parentheses, so the fields are read after the LAST ')'."""
    try:
        head, tail = text.rsplit(")", 1)
        fields = tail.split()
        return {"pid": int(head.split("(", 1)[0]), "state": fields[0], "ppid": int(fields[1]),
                "pgrp": int(fields[2]), "session": int(fields[3]), "starttime": int(fields[19])}
    except (ValueError, IndexError):
        return None


def _stat(pid) -> dict | None:
    try:
        text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError, TypeError):
        return None
    return parse_stat(text)


def proc_start(pid) -> int | None:
    """Field 22 (starttime, clock ticks since boot); None when the process does not exist or is
    already dead (a zombie cannot act)."""
    fields = _stat(pid)
    if fields is None or fields["state"] in ("Z", "X"):
        return None
    return fields["starttime"]


def proc_pgid(pid) -> int | None:
    fields = _stat(pid)
    return None if fields is None else fields["pgrp"]


def identity(pid: int | None = None) -> dict:
    pid = os.getpid() if pid is None else int(pid)
    return {"pid": pid, "pgid": proc_pgid(pid), "pid_start": proc_start(pid), "boot_id": boot_id()}


def identity_matches(lease: dict) -> bool | None:
    """True: this boot, the pid exists and started when the lease says. False: another boot, the
    pid is gone, or it was reused. None: an unbound lease, or /proc cannot tell."""
    pid = lease.get("pid") if isinstance(lease, dict) else None
    if pid is None:
        return None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    current = boot_id()
    if current is None or not os.path.exists("/proc/self/stat"):
        return None
    if lease.get("boot_id") != current:
        return False
    start = proc_start(pid)
    return start is not None and start == lease.get("pid_start")


# --------------------------------------------------------------------------- the lease lifecycle

def acquire(subject: str, node: str, slots_max: int, timeout_s: int, *, visit: int | None = None,
            lane: str = "work", kind: str = "agent", now: float | None = None) -> dict:
    """Take the lowest free slot for (subject, node), in one transaction. NoSlot when the subject
    already holds one, when SLOTS leases are held (over every slot file), or when a v1 slot file
    sits in 1..slots_max (it must be migrated first). A v1-legacy lease (v1_legacy_lease) counts
    like any other. Open manual tasks of agent nodes are not leases: the engine bounds them by
    MANUAL_SLOTS (manual_free, M3), never against SLOTS."""
    for what, value in (("subject", subject), ("node", node)):
        if not isinstance(value, str) or not _ID_PART.match(value):
            raise ValueError(f"lease: {what} {value!r} cannot name a result file")
    slots_max = int(slots_max)
    if slots_max < 1:
        raise ValueError("lease: slots_max must be at least 1")
    now = time.time() if now is None else float(now)
    with state.transaction("lease:acquire", subject=subject, node=node) as tx:
        docs = {int(name.split("/")[1]): _slot_doc(tx, name) for name in tx.names("slots/")}
        held = 0
        for n, doc in sorted(docs.items()):
            if _is_v2(doc) and doc.get("state") in LIVE:
                held += 1
                if (doc.get("holder") or {}).get("subject") == subject:
                    raise NoSlot(f"{subject} already holds slot {n}")
            elif doc.get("state") == "unreadable":
                raise SlotUnreadable(f"slots/{n} cannot be read: its holder is unknown, so no "
                                     "lease is granted until it is repaired (M-10)")
        for n in range(1, slots_max + 1):
            doc = docs.get(n)
            if doc is not None and not _is_v2(doc) and doc.get("state") != "unreadable":
                raise NoSlot(f"slots/{n} is a v1 slot file: bin/work.py migrate (adopt runs it)")
        if held >= slots_max:
            raise NoSlot(f"no free slot ({held}/{slots_max} leased or unreadable)")
        free = next((n for n in range(1, slots_max + 1)
                     if docs.get(n) is None or (_is_v2(docs[n]) and docs[n].get("state") == "free")),
                    None)
        if free is None:
            raise NoSlot(f"no free slot among 1..{slots_max}")
        lease_id = (f"L{time.strftime('%Y%m%dT%H%M%S', time.gmtime(now))}-{subject}-{node}-"
                    f"{secrets.token_hex(2)}")
        doc = {"schema": 2, "n": free, "state": "leased", "lease": lease_id,
               "holder": {"subject": subject, "node": node, "visit": visit, "lane": lane,
                          "kind": kind},
               "pid": None, "pgid": None, "pid_start": None, "boot_id": boot_id(),
               "acquired_at": _iso(now), "bind_by": _iso(now + _env_int("LEASE_BIND_S", 60)),
               "started_at": None, "heartbeat": _iso(now), "ttl_s": _env_int("LEASE_TTL_S", 180),
               "deadline": _iso(now + int(timeout_s)), "draining_since": None,
               "result": f"results/{lease_id}", "last": (docs.get(free) or {}).get("last")}
        tx.write(f"slots/{free}", doc, "lease:acquire", slot=free, lease=lease_id,
                 subject=subject, node=node)
    return doc


def bind(lease_id: str, pid: int | None = None) -> dict:
    """Record the identity of pid (default: this process, the setsid group leader the runner
    spawned) and started_at. Idempotent for the same identity."""
    ident = identity(pid)
    if ident["pid_start"] is None:
        raise LeaseLost(f"pid {ident['pid']} does not exist")
    with state.transaction("lease:bind", lease=lease_id) as tx:
        found = _find(tx, lease_id)
        if found is None:
            raise LeaseLost(f"no slot holds {lease_id}")
        n, doc = found
        if doc.get("state") != "leased":
            raise LeaseLost(f"{lease_id} is {doc.get('state')}")
        if doc.get("pid") is not None:
            if (doc.get("pid"), doc.get("pid_start"), doc.get("boot_id")) == \
                    (ident["pid"], ident["pid_start"], ident["boot_id"]):
                return doc
            raise LeaseLost(f"{lease_id} is bound to pid {doc.get('pid')}")
        doc.update(pid=ident["pid"], pgid=ident["pgid"], pid_start=ident["pid_start"],
                   boot_id=ident["boot_id"], started_at=_iso(time.time()))
        tx.write(f"slots/{n}", doc, "lease:bind", slot=n, lease=lease_id, pid=ident["pid"])
    return doc


def heartbeat(lease_id: str, *, now: float | None = None) -> dict:
    """Renew the lease (Kubernetes renewTime). Quiet: no history line. LeaseLost when the slot no
    longer holds it, or when the reaper is draining it (the wrapper must stop: fencing)."""
    now = time.time() if now is None else float(now)
    with state.transaction("lease:heartbeat") as tx:
        found = _find(tx, lease_id)
        if found is None:
            raise LeaseLost(f"no slot holds {lease_id}")
        n, doc = found
        if doc.get("state") != "leased":
            raise LeaseLost(f"{lease_id} is {doc.get('state')}: the reaper is ending it")
        doc["heartbeat"] = _iso(now)
        tx.write(f"slots/{n}", doc, quiet=True)
    return doc


def release(lease_id: str, outcome: str) -> dict | None:
    """Free the slot that holds lease_id. Unknown or already released → None, nothing written."""
    with state.transaction("lease:release", lease=lease_id) as tx:
        found = _find(tx, lease_id)
        if found is None:
            return None
        n, doc = found
        free = {"schema": 2, "n": n, "state": "free",
                "last": {"lease": lease_id, "holder": doc.get("holder"), "outcome": outcome,
                         "released_at": _iso(time.time())}}
        tx.write(f"slots/{n}", free, "lease:release", slot=n, lease=lease_id, outcome=outcome)
    return free


def drain(target, reason: str, *, now: float | None = None) -> dict | None:
    """The reaper's first step for a silent or overdue lease (§6.8): the slot goes leased ->
    draining, with draining_since = now and drain_reason, in one transaction; the caller then
    sends SIGTERM (signal) and, past REAP_GRACE_S, SIGKILL. target: the lease id (str) or the slot
    number (int). Idempotent: a slot already draining is returned unchanged (the first drain
    stands). None: no slot holds that lease, the slot is free, unreadable or a v1 file, or the
    lease is v1-legacy (never ours to drain). The wrapper's next heartbeat raises LeaseLost."""
    if isinstance(target, bool) or not isinstance(target, (str, int)):
        raise ValueError(f"lease: drain takes a lease id or a slot number, not {target!r}")
    now = time.time() if now is None else float(now)
    with state.transaction("lease:drain", reason=reason) as tx:
        if isinstance(target, str):
            found = _find(tx, target)
            if found is None:
                return None
            n, doc = found
        else:
            n, doc = int(target), _slot_doc(tx, f"slots/{int(target)}")
            if not (_is_v2(doc) and doc.get("state") in LIVE):
                return None
        if _is_legacy(doc):
            return None
        if doc.get("state") == "draining":
            return doc
        doc.update(state="draining", draining_since=_iso(now), drain_reason=str(reason))
        tx.write(f"slots/{n}", doc, "lease:drain", slot=n, lease=doc.get("lease"),
                 reason=str(reason))
    return doc


def expired(lease: dict, now: float, *, frozen: bool = False) -> str | None:
    """Why the reaper must end this lease, or None. A v1 slot file is never a lease. While the
    loop is frozen (pause --freeze/--stop) a silent or overdue agent is not reaped - a stopped
    process cannot heartbeat - but a dead one still is."""
    if not _is_v2(lease) or lease.get("state") not in LIVE:
        return None
    current = boot_id()
    if current is not None and lease.get("boot_id") and lease.get("boot_id") != current:
        return "reboot"
    pid = lease.get("pid")
    legacy = _is_legacy(lease)
    if pid is None and legacy:
        return None
    if pid is None:
        bind_by = _epoch(lease.get("bind_by"))
        if bind_by is None:
            bind_by = (_epoch(lease.get("acquired_at")) or now) + _env_int("LEASE_BIND_S", 60)
        return "unbound" if now > bind_by else None
    start = proc_start(pid)
    if start is None:
        return "pid-gone"
    if start != lease.get("pid_start") and not (legacy and lease.get("pid_start") is None):
        return "pid-reused"
    if frozen or legacy:  # a v1 process never heartbeats: only its end (or a reboot) frees it
        return None
    last = _epoch(lease.get("heartbeat"))
    ttl = lease.get("ttl_s") or _env_int("LEASE_TTL_S", 180)
    if last is None or now - last > ttl:
        return "no-heartbeat"
    deadline = _epoch(lease.get("deadline"))
    if deadline is not None and now > deadline:
        return "deadline"
    return None


# --------------------------------------------------------------------------- signals

def _pidfd_open(pid: int) -> int:
    opener = getattr(os, "pidfd_open", None)
    if opener is None:
        raise OSError(errno.ENOSYS, "os.pidfd_open is not available")
    return opener(pid)


def _not_ours(lease: dict) -> str | None:
    match = identity_matches(lease)
    if match is True:
        return None
    if match is None:
        return "refused:identity unknown (no /proc, or no boot id)"
    if lease.get("boot_id") != boot_id() or proc_start(lease.get("pid")) is None:
        return "gone"
    return "refused:not ours (the pid was reused: its start time differs)"


def _is_legacy(lease) -> bool:
    """Round-2 note 6: work.migrate_v1 turns a live v1 slot into a held lease of holder kind
    v1-legacy (the v1 pid's identity as /proc gave it, no deadline, a ten-year TTL), so it counts
    against SLOTS until that process ends. It is never signalled, thawed or reaped for silence."""
    return isinstance(lease, dict) and (lease.get("holder") or {}).get("kind") == "v1-legacy"


_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _boot_time() -> float | None:
    try:
        for line in Path("/proc/stat").read_text(encoding="ascii").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def orphan_bound(lease: dict) -> float | None:
    """OP-8: the latest start time (epoch seconds) a process may have and still be an orphan of
    this lease's group. The leader was alive at its last heartbeat; after a thaw with no
    heartbeat since, it died while frozen, and a frozen group spawns nothing: the pause's start
    (+60 s) is the bound. None: no heartbeat recorded (never reach anything)."""
    beat = _epoch(lease.get("heartbeat"))
    if beat is None:
        return None
    done = lease.get("thaw") if isinstance(lease.get("thaw"), dict) else {}
    since, at = _epoch(done.get("since")), _epoch(done.get("at"))
    if since is not None and at is not None and beat <= at:
        return since + 60
    return beat + float(lease.get("ttl_s") or _env_int("LEASE_TTL_S", 180))


def _orphans(lease: dict, started_before: float) -> list[int]:
    """The members left of the lease's group after its leader died: same process group AND same
    session as the leader's pid (setsid made it both), started no later than the bound - the
    kernel does not reuse a pid while a group or session holds it, and the bound keeps out a new
    session that a later process with a recycled pid may have opened."""
    pgid, pid, btime = lease.get("pgid"), lease.get("pid"), _boot_time()
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid != pid or pgid <= 1 \
            or btime is None:
        return []
    out = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        q = int(entry.name)
        if q in (pid, os.getpid()) or q <= 1:
            continue
        fields = _stat(q)
        if not fields or fields["pgrp"] != pgid or fields["session"] != pgid \
                or fields["state"] in ("Z", "X"):
            continue
        if btime + fields["starttime"] / _CLK_TCK > started_before:
            continue
        out.append(q)
    return sorted(out)


def _signal_orphans(lease: dict, sig: int, started_before: float) -> str:
    follow = (_signal.SIGCONT,) if sig == _signal.SIGTERM else ()
    pgid, done = lease.get("pgid"), 0
    for q in _orphans(lease, started_before):
        try:
            fd = _pidfd_open(q)
        except ProcessLookupError:
            continue
        except OSError:
            fd = None
        try:
            fields = _stat(q)  # checked again once the pidfd names the process
            if not fields or fields["pgrp"] != pgid or fields["session"] != pgid:
                continue
            for s in (sig, *follow):
                if fd is not None:
                    _signal.pidfd_send_signal(fd, s)
                else:
                    os.kill(q, s)
            done += 1
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            return f"refused:{exc}"
        finally:
            if fd is not None:
                os.close(fd)
    return f"signalled-orphans:{done}" if done else "gone"


def signal(lease: dict, sig: int, *, orphans_started_before: float | None = None) -> str:
    """Signal the lease's process, race-free. 1. the identity must match; 2. a pidfd is opened;
    3. the identity is checked again (the fd now names the process we verified); 4. when the
    lease's process leads its own group (setsid) the GROUP is signalled (killpg is safe: the
    group id is the leader's pid and the leader was just verified alive), else only that process,
    through the pidfd. SIGTERM is followed by SIGCONT (a stopped process acts on it only once
    continued). Without pidfd: the start-time checks alone (D5), reported once on stderr.
    A v1-legacy lease is skipped ("skipped:v1-legacy …": this loop never spawned that process;
    reported, not a failure, NR-2). When the leader is gone on this
    boot and orphans_started_before is given (orphan_bound), the rest of its group is signalled,
    each member through its own pidfd (OP-8: "signalled-orphans:<n>", else "gone")."""
    if _is_legacy(lease):
        # NR-2 (the orchestrator's ruling): skipped and reported, never a refusal - a refusal
        # made every resume exit 1 for as long as the v1 process lived
        return "skipped:v1-legacy (not ours to signal: a v1 process this loop never spawned)"
    pid = lease.get("pid") if isinstance(lease, dict) else None
    if isinstance(pid, bool) or not isinstance(pid, int):
        return "refused:no pid recorded (an unbound lease)"
    if pid <= 1:
        return f"refused:pid {pid} is never an agent"
    if pid == os.getpid():
        return "refused:it is this process"
    why = _not_ours(lease)
    if why == "gone" and orphans_started_before is not None and lease.get("boot_id") == boot_id():
        return _signal_orphans(lease, sig, orphans_started_before)
    if why:
        return why
    fd, fallback = None, None
    try:
        fd = _pidfd_open(pid)
    except ProcessLookupError:
        return "gone"
    except OSError as exc:
        fallback = str(exc)
    try:
        why = _not_ours(lease)
        if why:
            return why
        follow = (_signal.SIGCONT,) if sig == _signal.SIGTERM else ()
        if lease.get("pgid") == pid and proc_pgid(pid) == pid:
            for s in (sig, *follow):
                os.killpg(pid, s)
            how = "signalled-group"
        else:
            for s in (sig, *follow):
                if fd is not None:
                    try:
                        _signal.pidfd_send_signal(fd, s)
                        continue
                    except ProcessLookupError:
                        raise
                    except OSError as exc:  # a kernel without pidfd_send_signal
                        fallback = fallback or str(exc)
                os.kill(pid, s)
            how = "signalled-pid"
    except ProcessLookupError:
        return "gone"
    except PermissionError as exc:
        return f"refused:{exc}"
    finally:
        if fd is not None:
            os.close(fd)
    if fallback and not _warned["fallback"]:
        _warned["fallback"] = True
        print(f"lease: pidfd unavailable ({fallback}): the start-time check alone guards the "
              "signal", file=sys.stderr)
    return how


# --------------------------------------------------------------------------- views

def leases() -> dict[int, dict]:
    """Every slot file, parsed; one that does not parse is {"state": "unreadable"}."""
    out = {}
    for name in state.list_names("slots/"):
        try:
            doc = json.loads((state.root() / "state" / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        out[int(name.split("/")[1])] = doc if _well_formed(doc) else {"state": "unreadable"}
    return out


def thaw(since: str, *, now: float | None = None, until: float | None = None,
         lock_wait_s: float | None = None) -> list[str]:
    """After pause --freeze/--stop: renew every leased or draining slot and push its deadline
    (and a draining slot's draining_since, FD-5) back by the frozen time, so a frozen agent is not
    reaped as silent, overdue or out of grace the moment it is continued. v1-legacy leases are
    left alone.
    Idempotent per pause: the slot records thaw = {since, at}; a second thaw of the same pause (a
    resume retried after a failed CONT) adds only the time since the first one, so the pause is
    counted once. `until` (NR-14): when the frozen time ended - resume's first CONT - so a thaw
    retried later never credits the time the agents ran after it. Returns the leases it renewed.
    It waits at most lock_wait_s (default
    THAW_LOCK_WAIT_S, or the THAW_LOCK_WAIT_S variable) for the state lock, then StateError (6)."""
    start = _epoch(since)
    if start is None:
        raise ValueError(f"lease: --since {since!r} is not {_ISO}")
    now = time.time() if now is None else float(now)
    touched = []
    if lock_wait_s is None:
        try:
            lock_wait_s = float(os.environ.get("THAW_LOCK_WAIT_S") or THAW_LOCK_WAIT_S)
        except ValueError:
            lock_wait_s = THAW_LOCK_WAIT_S
    with state.transaction("lease:thaw", lock_wait_s=lock_wait_s, since=since) as tx:
        for name in tx.names("slots/"):
            doc = _slot_doc(tx, name)
            if not (_is_v2(doc) and doc.get("state") in LIVE) or _is_legacy(doc):
                continue
            before = json.dumps(doc, sort_keys=True)
            done = doc.get("thaw") if isinstance(doc.get("thaw"), dict) else {}
            applied = _epoch(done.get("at")) if done.get("since") == since else None
            end = now if until is None else min(now, float(until))
            frozen_for = max(0.0, end - (applied if applied is not None else start))
            doc["heartbeat"] = _iso(now)
            deadline = _epoch(doc.get("deadline"))
            if deadline is not None:
                doc["deadline"] = _iso(deadline + frozen_for)
            draining = _epoch(doc.get("draining_since"))
            if doc.get("state") == "draining" and draining is not None:
                doc["draining_since"] = _iso(draining + frozen_for)  # FD-5: the grace survives
            doc["thaw"] = {"since": since, "at": _iso(max(end, applied or end))}
            touched.append(doc.get("lease"))
            if json.dumps(doc, sort_keys=True) != before:
                tx.write(name, doc, "lease:thaw", slot=doc.get("n"), lease=doc.get("lease"))
    return touched


def pause_mode() -> str | None:
    """The mode of locks/loop-paused: None when there is no marker, else its mode ("soft" when it
    names none). An unreadable marker is the safe side: "freeze" (NR-15: the strongest level that
    loses nothing; loop_pause.sh writes its marker atomically, so a garbled one is an outside edit).
    Minor 14, AG-5: agent_run, bound after a pause began, waits (polling the marker) in freeze and
    terminates itself in stop."""
    marker = state.root() / "locks" / "loop-paused"
    try:
        doc = json.loads(marker.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # AG-6: stat again - a marker removed mid-read is no pause; one that is there but cannot
        # be read is the safe side
        return "freeze" if os.path.lexists(marker) else None
    if not isinstance(doc, dict):
        return "freeze"
    mode = doc.get("mode")
    return str(mode) if mode else "soft"


def paused_frozen() -> bool:
    """The pause marker says freeze or stop (an unreadable marker is the safe side: frozen)."""
    return pause_mode() in ("freeze", "stop")


def _alive_word(doc: dict) -> str:
    if not _is_v2(doc):
        return "v1 slot file (bin/work.py migrate)" if doc.get("state") != "unreadable" else "-"
    if doc.get("state") == "free":
        return "-"
    if _is_legacy(doc):
        why = expired(doc, time.time())
        return f"v1-legacy, {why}" if why else "v1-legacy, alive (never signalled)"
    match = identity_matches(doc)
    return {True: "alive", False: "gone or not ours", None: "unbound"}[match]


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd in ("-h", "--help"):
        print(__doc__)
        return 0
    if cmd in ("list", "expired"):
        if rest not in ([], ["--json"]):
            print(f"usage: lease.py {cmd} [--json]", file=sys.stderr)
            return 2
        docs = leases()
        if cmd == "list":
            if rest:
                print(json.dumps({str(n): d for n, d in docs.items()}, indent=2, sort_keys=True))
                return 0
            if not docs:
                print("no slot files")
            for n, doc in docs.items():
                holder = doc.get("holder") or {}
                print(f"slot {n}  {str(doc.get('state')):<10} {doc.get('lease') or '-'}  "
                      f"{holder.get('subject') or '-'}/{holder.get('node') or '-'}  "
                      f"pid {doc.get('pid') if doc.get('pid') is not None else '-'}  "
                      f"{_alive_word(doc)}  heartbeat {doc.get('heartbeat') or '-'}")
            return 0
        now, frozen = time.time(), paused_frozen()
        found = {str(n): why for n, doc in docs.items()
                 if (why := expired(doc, now, frozen=frozen)) is not None}
        if rest:
            print(json.dumps(found, indent=2, sort_keys=True))
        else:
            for n, why in found.items():
                print(f"slot {n}  {docs[int(n)].get('lease')}  {why}")
            if not found:
                print("no lease is expired")
        return 0
    if cmd == "signal":
        if len(rest) == 2 and rest[0] == "--all" and rest[1] in SIGNALS:
            targets = None
        elif len(rest) == 3 and rest[0] == "--slot" and rest[1].isdigit() and rest[2] in SIGNALS:
            targets = {int(rest[1])}
        else:
            print("usage: lease.py signal (--all | --slot N) STOP|CONT|TERM|KILL", file=sys.stderr)
            return 2
        sig = SIGNALS[rest[-1]]
        docs = leases()
        acted, unreadable, failed = 0, [], []
        for n, doc in docs.items():
            if targets is not None and n not in targets:
                continue
            if doc.get("state") == "unreadable":
                unreadable.append(n)
                print(f"slot {n}: unreadable (it may hold a lease: not signalled)")
                continue
            if not (_is_v2(doc) and doc.get("state") in LIVE):
                if targets is not None:
                    print(f"slot {n}: {doc.get('state')} (nothing to signal)")
                continue
            holder = doc.get("holder") or {}
            how = signal(doc, sig, orphans_started_before=orphan_bound(doc))
            print(f"slot {n} {doc.get('lease')} {holder.get('subject')}/{holder.get('node')}: {how}")
            acted += 1
            if how.startswith("refused:") and not how.startswith(_NOT_A_FAILURE):
                failed.append(n)
        if targets is not None and not (targets & set(docs)):
            print(f"slot {next(iter(targets))}: no slot file (nothing to signal)")
        elif targets is None and not acted and not unreadable:
            print("no lease to signal")
        # OP-4/FD-4: never 0 when something that should have been signalled was not
        if unreadable:
            return 6
        return 1 if failed else 0
    if cmd == "thaw":
        until = None
        if len(rest) == 4 and rest[2] == "--until":
            until = _epoch(rest[3])
            if until is None:
                print(f"lease: --until {rest[3]!r} is not {_ISO}", file=sys.stderr)
                return 2
            rest = rest[:2]
        if len(rest) != 2 or rest[0] != "--since":
            print("usage: lease.py thaw --since YYYY-MM-DDTHH:MM:SSZ [--until YYYY-MM-DDTHH:MM:SSZ]",
                  file=sys.stderr)
            return 2
        try:
            touched = thaw(rest[1], until=until)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"thawed {len(touched)} lease(s)" + (f": {', '.join(touched)}" if touched else ""))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
