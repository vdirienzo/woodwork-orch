#!/usr/bin/env bash
# loop_pause.sh - pause, resume and report the loop.
#
# WHY: a human must be able to stop NEW work without killing the agents that are mid-task, and a
# reboot must not lose that decision. So the pause is a file (locks/loop-paused: while it exists
# the engine proposes observe nodes only, docs/loop-v2.md §6.11) plus the absence of the crontab
# block, and the three levels are explicit: stop starting work, freeze the agents, stop them.
# This script signals no process itself. v1 trusted a recorded pid whenever its working directory
# was under ORCH_DIR or WT_DIR, so any shell in the repo qualified, a reused pid was signalled, and
# an agent's cargo/rustc children kept running after a freeze (F33). The agents are now the
# holders of the leases in state/slots/, and bin/lease.py signals them: identity = pid + start
# time + boot id, checked, then a pidfd opened and checked again, and the whole process group the
# wrapper created with setsid when the lease's own process leads it. lease.py refuses pid 1, an
# unbound lease and a pid whose start time differs; a v1 slot file is never a lease.
#
# WHAT: pause / resume / status, three levels of pause:
#   pause            writes locks/loop-paused and removes the crontab block (no new work)
#   pause --freeze   ... and lease.py signal --all STOP: every lease's group stops where it is
#   pause --stop     ... and lease.py signal --all TERM (lease.py sends CONT after it, so a frozen
#                    agent acts on it)
#   The marker is read the way lease.pause_mode() reads it (JSON; an unreadable marker is a
#   freeze), raised to the level asked when that is stronger, never lowered, and its paused_at
#   kept unless the level rises (OP-3). The signal is the stronger level's (OP-7): a --freeze
#   after a --stop sends TERM again, never a STOP to agents that are terminating.
#   resume           §6.11: (1) lease.py signal --all CONT, which also reaches what is left of a
#                    group whose leader died while frozen (lease.py, OP-8; resume names those
#                    groups). It comes first (QA-I-41): a wrapper frozen mid-heartbeat holds
#                    locks/state.lock, which the thaw needs; continued, it ends its transaction.
#                    It is safe while the marker still says frozen: the reaper honours
#                    lease.paused_frozen() and reaps nothing for a stale heartbeat (§6.8);
#                    (2) lease.py thaw --since <paused_at> --until <the first CONT>, only when the
#                    pause is freeze or stop (an unreadable marker reads as freeze). The frozen time
#                    ends at the FIRST CONT (NR-14): its time is kept in the marker as cont_at, so
#                    a resume retried after a thaw that gave up never credits the time the agents
#                    ran since; (3) the marker goes, if it is still
#                    the one read (OP-2); (4) the block is reinstalled. A failure in (1)-(3) - a
#                    CONT lease.py could not deliver is one (its exit 1), and so is a thaw that
#                    gave up waiting for the state lock (its exit 6) - keeps the marker and the
#                    block out; a retry is safe (thaw is idempotent per pause).
#   status           paused|running, the marker, lease.py list, the block (--quiet: just the word)
# pause and resume hold locks/loop-pause.lock, so the two never interleave (OP-2); they wait up to
# 60 s for it, except the emergency stop: `pause --stop` waits 5 s, then stops anyway - the marker
# and the TERM go out without the lock, it says so, and it exits 1 (NR-18: a stuck resume must not
# refuse a stop; that resume re-reads the marker before its rm and keeps it). Every command is
# safe to run twice: pause twice keeps the first pause time, resume without a pause installs the
# block, status never changes anything.
#
# USAGE
#   bash bin/loop_pause.sh status [--quiet]
#   bash bin/loop_pause.sh pause [--freeze|--stop]
#   bash bin/loop_pause.sh resume
#
# ENVIRONMENT
#   ORCH_CRONTAB_FILE, CRONTAB   passed to bin/install_crontab.sh. Set but empty, either one is
#                                refused (exit 2) before anything is touched (OP-1).
#
# EXIT CODES
#   0 ok   1 the marker could not be written (the loop is NOT paused, or stays at its level) or
#   removed (it stays paused), the marker changed under a resume, or lease.py failed (a signal it
#   refused)   2 usage, or ORCH_CRONTAB_FILE/CRONTAB set but empty   6 lease.py could not
#   read the state (a child's 6), the crontab could not be read (status), or resume could not
#   reinstall the block (the loop would not run again)
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$HERE/paths.sh"

MARKER="$ORCH_DIR/locks/loop-paused"
LOCK="$ORCH_DIR/locks/loop-pause.lock"
INSTALL="$HERE/install_crontab.sh"
LEASE="$HERE/lease.py"

usage() {
  cat <<'EOF'
loop_pause.sh - pause, resume and report the loop.

  bash bin/loop_pause.sh pause            no NEW work: write locks/loop-paused, drop the crontab block
  bash bin/loop_pause.sh pause --freeze   ... and STOP every lease holder's process group
  bash bin/loop_pause.sh pause --stop     ... and TERM them (then CONT, so a frozen one acts on it)
  bash bin/loop_pause.sh resume           CONT the groups, thaw the leases (after --freeze/--stop),
                                          drop the marker, reinstall the block
  bash bin/loop_pause.sh status           paused|running, the marker, the leases, the block
  bash bin/loop_pause.sh status --quiet   just the word

The agents are the holders of the leases in state/slots/ (bin/lease.py list). bin/lease.py signals
them after checking each one's identity (pid + start time + boot id) through a pidfd; it refuses
pid 1, an unbound lease and a pid that was reused. Nothing here signals a process itself.

The marker is locks/loop-paused (JSON: paused_at, mode, by), read as lease.pause_mode() reads it;
a pause raises it, never lowers it. pause and resume hold locks/loop-pause.lock. The crontab block
belongs to bin/install_crontab.sh; pause removes it, resume reinstalls it. ORCH_CRONTAB_FILE or
CRONTAB set but empty is refused.

Exit: 0 ok, 1 the marker could not be written/removed or changed meanwhile, or lease.py failed,
2 usage, 6 the leases or the crontab could not be read, or resume could not reinstall the crontab
block.
EOF
}

refuse_empty_crontab_vars() {  # OP-1: these choose WHICH crontab is edited: decided by presence
  local name
  for name in ORCH_CRONTAB_FILE CRONTAB; do
    if [ "${!name+set}" = set ] && [ -z "${!name}" ]; then
      echo "loop_pause.sh: $name is set but empty: refusing (nothing was changed)" >&2
      return 2
    fi
  done
  return 0
}

take_lock() {  # $1 = what stays true without it; $2 = seconds to wait (60). 0 got it, 1 cannot
  local wait_s="${2:-60}"  # open it, 3 still held when the wait ended (the caller says what next)
  mkdir -p "$ORCH_DIR/locks" 2>/dev/null
  if ! ( : >>"$LOCK" ) 2>/dev/null; then
    echo "loop_pause.sh: cannot open $LOCK: $1" >&2
    return 1
  fi
  exec 9>>"$LOCK"
  flock -w "$wait_s" 9 && return 0
  return 3
}

lock_busy() {  # $1 = seconds waited, $2 = what stays true
  echo "loop_pause.sh: another pause or resume still holds $LOCK after $1 s: $2" >&2
}

marker_read() {  # three lines: lease.pause_mode() (the one rule), then paused_at and cont_at when
  python3 -I - "$HERE" "$MARKER" <<'PY'    # each is a time
import json
import re
import sys
sys.path.insert(0, sys.argv[1])
import lease
times = {"paused_at": "", "cont_at": ""}
try:
    with open(sys.argv[2], encoding="utf-8") as fh:
        doc = json.load(fh)
    for field in times:
        value = doc.get(field) if isinstance(doc, dict) else None
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
            times[field] = value
except (OSError, ValueError):
    pass
print(lease.pause_mode() or "")
print(times["paused_at"])
print(times["cont_at"])
PY
}

read_marker() {  # sets MODE (lease.pause_mode(), "" without a marker), AT (its paused_at) and
  local info lines  # CONT_AT (the time of the first CONT a resume sent, NR-14), "" when not set
  MODE=""
  AT=""
  CONT_AT=""
  [ -e "$MARKER" ] || return 0
  if info="$(marker_read)"; then
    mapfile -t lines <<<"$info"
    MODE="${lines[0]:-}"
    AT="${lines[1]:-}"
    CONT_AT="${lines[2]:-}"
  else
    MODE="freeze"  # lease.py could not even be asked: the safe side, as for an unreadable marker
  fi
  return 0
}

record_cont_at() {  # $1 = the time of the first CONT, $2 = paused_at for a marker that is unreadable
  python3 -I - "$MARKER" "$1" "$2" <<'PY'
import json
import os
import sys
path, cont_at, since = sys.argv[1:4]
try:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict):
        raise ValueError("not an object")
except FileNotFoundError:
    sys.exit(0)  # gone: nothing to record it in
except (OSError, ValueError):
    # Unreadable: lease.pause_mode() reads it as a freeze; written so, it can carry the time.
    doc = {"paused_at": since, "mode": "freeze", "by": "loop_pause.sh"}
if doc.get("cont_at"):
    sys.exit(0)  # the first CONT is the one that counts
doc["cont_at"] = cont_at
tmp = f"{path}.{os.getpid()}.tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    fh.write(json.dumps(doc) + "\n")
os.replace(tmp, path)
PY
}

marker_bytes() {  # what the marker holds now, to see whether it changed (OP-2)
  if [ -e "$MARKER" ]; then
    printf 'present:'
    cat "$MARKER" 2>/dev/null || printf '(unreadable)'
  else
    printf 'absent'
  fi
}

write_marker() {  # $1 = mode, $2 = paused_at
  mkdir -p "$ORCH_DIR/locks"
  local tmp="$ORCH_DIR/locks/.loop-paused.$$"
  printf '{"paused_at": "%s", "mode": "%s", "by": "loop_pause.sh"}\n' "$2" "$1" >"$tmp" \
    && mv -f "$tmp" "$MARKER"
}

rank() {  # soft < freeze < stop; no marker, or a mode nobody defined, ranks 0
  case "$1" in
    soft) echo 1 ;;
    freeze) echo 2 ;;
    stop) echo 3 ;;
    *) echo 0 ;;
  esac
}

relay() {  # $1 = lease.py's exit code: a 6 stays a 6 (could not read), any other failure is a 1
  case "$1" in
    0) return 0 ;;
    6) return 6 ;;
    *) return 1 ;;
  esac
}

show() {  # $1 = a heading, $2 = lines; one "<heading> <line>" per line
  [ -n "$2" ] && printf '%s\n' "$2" | sed "s/^/$1/"
  return 0
}

orphan_notes() {  # $1 = what lease.py's CONT printed; OP-8: say what it did to a leader's leftovers
  printf '%s\n' "$1" | sed -n 's/^\(slot [0-9]*\) .*: signalled-orphans:\([0-9]*\)$/note: the leader of \1 is gone; its \2 orphaned process(es) were continued (lease.py, OP-8): the reaper ends them (§6.8)/p'
}

cmd_status() {
  local quiet="${1:-}" state crontab listed rc
  if [ -e "$MARKER" ]; then state="paused"; else state="running"; fi
  if [ "$quiet" = "--quiet" ]; then
    echo "$state"
    return 0
  fi
  echo "$state"
  if [ -e "$MARKER" ]; then
    read_marker
    printf 'marker        %s (paused at %s, mode %s)\n' "$MARKER" "${AT:-?}" "$MODE"
  else
    printf 'marker        absent (%s)\n' "$MARKER"
  fi
  listed="$(python3 "$LEASE" list)"
  rc=$?
  show "leases        " "$listed"
  if [ "$rc" -ne 0 ]; then
    echo "leases        unknown: bin/lease.py list exited $rc (the slots could not be read)"
  fi
  if crontab="$(bash "$INSTALL" --status 2>/dev/null)"; then
    printf 'crontab       block %s\n' "$crontab"
  else
    printf 'crontab       unknown (the crontab could not be read: run bash %s --status)\n' "$INSTALL"
    # A check that could not run is never a green (OP-15): 6, unless lease.py said worse.
    [ "$rc" -eq 0 ] && rc=6
  fi
  relay "$rc"
}

cmd_pause() {
  local wants="${1:-soft}" level detail now sig="" said signalled rc stays="the loop is NOT paused"
  local wait_s=60 locked=yes
  read_marker
  [ -e "$MARKER" ] && stays="the pause stays $MODE"
  [ "$wants" = stop ] && wait_s=5
  take_lock "$stays" "$wait_s"
  rc=$?
  if [ "$rc" -eq 3 ] && [ "$wants" = stop ]; then
    locked=no
    echo "loop_pause.sh: warning: $LOCK is still held after $wait_s s (a stuck pause or resume?):" \
      "this stop did not get the lock and goes ahead without it - the marker and the TERM" >&2
  elif [ "$rc" -eq 3 ]; then
    lock_busy "$wait_s" "$stays"
    return 1
  elif [ "$rc" -ne 0 ]; then
    return 1
  fi
  read_marker  # again, under the lock
  [ -e "$MARKER" ] && stays="the pause stays $MODE"
  level="$MODE"
  if [ -e "$MARKER" ] && [ "$(rank "$MODE")" -ge "$(rank "$wants")" ]; then
    detail="marker        already paused since ${AT:-?} (mode $MODE)"
  else
    now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    if ! write_marker "$wants" "$now"; then
      echo "loop_pause.sh: cannot write $MARKER: $stays$([ -e "$MARKER" ] && echo " (not raised to $wants)")" >&2
      return 1
    fi
    detail="marker        $([ -n "$MODE" ] && echo "raised from $MODE" || echo written) at $now (mode $wants)"
    level="$wants"
  fi
  echo "paused"
  echo "$detail"
  if said="$(bash "$INSTALL" --remove 2>&1)"; then
    case "$said" in
      *"nothing to remove"*) echo "crontab       no block to remove" ;;
      *) echo "crontab       block removed" ;;
    esac
  else
    echo "crontab       unknown: the block could not be removed (the marker still stops the loop)"
    show "crontab       " "$said"
  fi
  case "$level" in
    freeze) sig="STOP" ;;
    stop) sig="TERM" ;;
  esac
  [ -n "$sig" ] || return 0
  signalled="$(python3 "$LEASE" signal --all "$sig")"
  rc=$?
  show "leases        " "$signalled"
  if [ "$rc" -ne 0 ]; then
    echo "loop_pause.sh: bin/lease.py signal --all $sig exited $rc: the loop is paused, but its" \
      "agents were NOT all signalled; run the same pause again once the leases can be read" >&2
    relay "$rc"
    return
  fi
  [ "$locked" = yes ] || return 1  # stopped, but without the lock (NR-18): a human looks at it
  return 0
}

cmd_resume() {
  local frozen=no before since cont_at="" thawed="" continued rc removed said
  local stays="nothing was changed"
  [ -e "$MARKER" ] && stays="the loop stays paused"
  take_lock "$stays" 60
  rc=$?
  if [ "$rc" -ne 0 ]; then
    [ "$rc" -eq 3 ] && lock_busy 60 "$stays"
    return 1
  fi
  read_marker  # under the lock: what this resume undoes
  before="$(marker_bytes)"
  if [ -e "$MARKER" ]; then
    case "$MODE" in
      freeze|stop) frozen=yes ;;
    esac
  fi
  if [ "$frozen" = yes ]; then
    since="${AT:-$(date -u -r "$MARKER" +%Y-%m-%dT%H:%M:%SZ)}"
    # NR-14: the frozen time ends at the FIRST CONT - an earlier resume's, when it left one.
    cont_at="${CONT_AT:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}"
  fi
  # (1) CONT first and always (QA-I-41): it lets a wrapper frozen inside a state transaction end
  # it, so the thaw can take the lock; harmless after a soft pause; and it frees an agent left
  # frozen by a lost marker. The marker still says frozen, so the reaper reaps nothing meanwhile.
  continued="$(python3 "$LEASE" signal --all CONT)"
  rc=$?
  if [ "$frozen" = yes ] && [ -z "$CONT_AT" ]; then
    # The CONT went out (lease.py signals every lease it can read before it reports a failure):
    # kept in the marker for a retried resume. Our own write is no change for the re-read (OP-2).
    if ! record_cont_at "$cont_at" "$since"; then
      echo "loop_pause.sh: warning: cont_at could not be recorded in $MARKER: a retried resume" \
        "would thaw to its own, later time" >&2
    fi
    before="$(marker_bytes)"
  fi
  if [ "$rc" -ne 0 ]; then
    show "leases        " "$continued"
    if [ -e "$MARKER" ]; then
      echo "loop_pause.sh: bin/lease.py signal --all CONT exited $rc: the loop stays paused" \
        "(its agents may still be frozen); run resume again once the leases can be read" >&2
    else
      echo "loop_pause.sh: bin/lease.py signal --all CONT exited $rc: an agent may still be" \
        "frozen, and the crontab block was not reinstalled; run resume again" >&2
    fi
    relay "$rc"
    return
  fi
  # (2) thaw, after a freeze or a stop: renew the leases, push their deadlines back by the time
  # from the pause to the first CONT.
  if [ "$frozen" = yes ]; then
    thawed="$(python3 "$LEASE" thaw --since "$since" --until "$cont_at")"
    rc=$?
    if [ "$rc" -ne 0 ]; then
      show "leases        " "$continued"
      show "leases        " "$thawed"
      echo "loop_pause.sh: bin/lease.py thaw exited $rc: the loop stays paused (its agents run" \
        "again, but their leases are not thawed); run resume again once the state lock is free" >&2
      relay "$rc"
      return
    fi
  fi
  if [ "$(marker_bytes)" != "$before" ]; then
    show "leases        " "$continued"
    show "leases        " "$thawed"
    echo "loop_pause.sh: $MARKER changed while resuming (written by something that does not take" \
      "$LOCK): it stays, and the crontab block stays out; look at it, then resume again" >&2
    return 1
  fi
  removed="was already absent ($MARKER)"
  if [ -e "$MARKER" ]; then
    if rm -f "$MARKER"; then
      removed="removed ($MARKER)"
    else
      show "leases        " "$continued"
      show "leases        " "$thawed"
      echo "loop_pause.sh: cannot remove $MARKER: the loop stays paused" >&2
      return 1
    fi
  fi
  echo "running"
  echo "marker        $removed"
  show "leases        " "$continued"
  show "leases        " "$(orphan_notes "$continued")"
  show "leases        " "$thawed"
  if ! said="$(bash "$INSTALL" 2>&1 >/dev/null)"; then
    echo "crontab       could NOT be installed: cron will not run the loop" >&2
    show "crontab       " "$said" >&2
    return 6
  fi
  echo "crontab       block installed"
  return 0
}

command="${1:-status}"
shift || true

case "$command" in
  -h|--help|help)
    usage
    exit 0
    ;;
esac
refuse_empty_crontab_vars || exit 2

case "$command" in
  status)
    quiet=""
    for arg in "$@"; do
      case "$arg" in
        --quiet|-q) quiet="--quiet" ;;
        *) echo "loop_pause.sh: unknown option for status: $arg" >&2; usage >&2; exit 2 ;;
      esac
    done
    cmd_status "$quiet"
    ;;
  pause)
    wants="soft"
    for arg in "$@"; do
      case "$arg" in
        --freeze) wants="freeze" ;;
        --stop) wants="stop" ;;
        *) echo "loop_pause.sh: unknown option for pause: $arg" >&2; usage >&2; exit 2 ;;
      esac
    done
    cmd_pause "$wants"
    ;;
  resume)
    if [ "$#" -gt 0 ]; then
      echo "loop_pause.sh: resume takes no option, got: $*" >&2
      usage >&2
      exit 2
    fi
    cmd_resume
    ;;
  *)
    echo "loop_pause.sh: unknown command: $command" >&2
    usage >&2
    exit 2
    ;;
esac
