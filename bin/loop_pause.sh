#!/usr/bin/env bash
# loop_pause.sh - pause, resume and report the loop.
#
# WHY: a human must be able to stop NEW work without killing the agents that are mid-task, and a
# reboot must not lose that decision. So the pause is a file (locks/loop-paused) plus the absence
# of the crontab block, and the three levels are explicit: stop starting work, freeze the agents,
# stop them. Nothing here decides WHICH process is an agent from a name: a pid recorded in
# state/slots/<n>.json is signalled only when its own cwd (/proc/<pid>/cwd) is under ORCH_DIR or
# WT_DIR - a recorded pid can belong to another process by the time this runs (pid reuse), and
# the difference between "our agent" and "an unrelated process" must never be guessed. Pid 1 and
# this script are never signalled, and nothing here kills by name or forces a process: a loop that
# kills by name kills the next session's agent too.
#
# WHAT: pause / resume / status, three levels of pause:
#   pause            writes locks/loop-paused and removes the crontab block (no new work)
#   pause --freeze   ... and SIGSTOPs the agents recorded in state/slots/*.json
#   pause --stop     ... and SIGTERMs those agents (the same recorded-pid-and-cwd check)
#   resume           removes the marker, SIGCONTs what was frozen, reinstalls the block
#   status           prints paused|running, the slots and their pids (--quiet: just the word)
# Every command is safe to run twice: pause twice keeps the first pause time, resume without a
# pause installs the block, status never changes anything.
#
# USAGE
#   bash bin/loop_pause.sh status
#   bash bin/loop_pause.sh pause [--freeze|--stop]
#   bash bin/loop_pause.sh resume
#
# EXIT CODES
#   0 ok   2 usage   6 resume could not reinstall the block (the loop would not run again)
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$HERE/paths.sh"

MARKER="$ORCH_DIR/locks/loop-paused"
INSTALL="$HERE/install_crontab.sh"

usage() {
  cat <<'EOF'
loop_pause.sh - pause, resume and report the loop.

  bash bin/loop_pause.sh pause            no NEW work: write locks/loop-paused, drop the crontab block
  bash bin/loop_pause.sh pause --freeze   ... and SIGSTOP the agents recorded in state/slots/*.json
  bash bin/loop_pause.sh pause --stop     ... and SIGTERM those agents
  bash bin/loop_pause.sh resume           drop the marker, SIGCONT what was frozen, reinstall the block
  bash bin/loop_pause.sh status           paused|running, the slots and their pids
  bash bin/loop_pause.sh status --quiet    just the word

A recorded pid is signalled only when /proc/<pid>/cwd is under ORCH_DIR or WT_DIR: a slot file can
hold a pid that another process has taken since. Pid 1 and this script are never signalled, and
nothing here kills by name or forces a process.

The marker is locks/loop-paused (JSON: paused_at, mode, by). The crontab block belongs to
bin/install_crontab.sh; pause removes it, resume reinstalls it.

Exit: 0 ok, 2 usage, 6 resume could not reinstall the crontab block.
EOF
}

marker_field() {  # $1 = the field name; prints its value, or nothing
  [ -f "$MARKER" ] || return 0
  sed -n "s/.*\"$1\": \"\([^\"]*\)\".*/\1/p" "$MARKER" | head -n 1
}

write_marker() {  # $1 = mode
  mkdir -p "$ORCH_DIR/locks"
  local tmp="$ORCH_DIR/locks/.loop-paused.$$"
  printf '{"paused_at": "%s", "mode": "%s", "by": "loop_pause.sh"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" >"$tmp" && mv -f "$tmp" "$MARKER"
}

marker_rank() {  # soft < freeze < stop
  case "$1" in
    soft) echo 1 ;;
    freeze) echo 2 ;;
    stop) echo 3 ;;
    *) echo 0 ;;
  esac
}

slots_py() {  # status|freeze|stop|cont - the only code that signals anything
  python3 - "$1" <<'PY'
"""Read state/slots/*.json and report them, or signal the pids that are ours."""
import json
import os
import signal
import sys
from pathlib import Path

mode = sys.argv[1]
orch = Path(os.environ["ORCH_DIR"])
wt = Path(os.environ.get("WT_DIR") or os.environ["ORCH_DIR"])


def under(path, root) -> bool:
    try:
        target, base = Path(path).resolve(), Path(root).resolve()
    except OSError:
        return False
    return target == base or base in target.parents


def ours(slot, cwd: str) -> bool:
    roots = [orch, wt]
    if slot.get("worktree"):
        roots.append(Path(slot["worktree"]))
    return any(under(cwd, root) for root in roots)


def slots() -> list[dict]:
    directory = orch / "state" / "slots"
    if not directory.is_dir():
        return []
    found = []
    for path in sorted(directory.glob("*.json"), key=lambda p: (len(p.stem), p.stem)):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            value = {"state": "unreadable"}
        if not isinstance(value, dict):
            value = {"state": "unreadable"}
        value.setdefault("n", path.stem)
        found.append(value)
    return found


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def cwd_of(pid: int):
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def judge(slot: dict):
    """(pid, why) - the pid only when it is alive, it is not pid 1, and its cwd is ours."""
    pid = slot.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None, "no pid recorded"
    if pid <= 1:
        return None, f"refused: pid {pid} is not an agent"
    if pid == os.getpid():
        return None, "refused: it is this script"
    if not alive(pid):
        return None, "gone"
    where = cwd_of(pid)
    if where is None:
        return None, f"no /proc/{pid}/cwd (another user's process?)"
    if not ours(slot, where):
        return None, f"not ours: cwd {where}"
    return pid, f"cwd {where}"


def show() -> int:
    found = slots()
    print(f"slots         {len(found)}")
    for slot in found:
        pid = slot.get("pid")
        if pid in (None, "", 0):
            note = "no pid"
        elif isinstance(pid, bool) or not isinstance(pid, int):
            note = "pid is not a number"
        else:
            note = "alive" if alive(pid) else "gone"
        number = slot.get("n")
        issue = "-" if slot.get("issue") is None else slot.get("issue")
        print(f"              #{number}  {str(slot.get('state') or '?'):<10} issue {str(issue):<5} "
              f"pid {pid if pid is not None else '-'} {note}  {slot.get('branch') or '-'}")
    return 0


def act(which: str) -> int:
    sig, verb = {"freeze": (signal.SIGSTOP, "frozen"),
                 "stop": (signal.SIGTERM, "stopped"),
                 "cont": (signal.SIGCONT, "resumed")}[which]
    done, skipped = [], []
    for slot in slots():
        pid, why = judge(slot)
        if pid is None:
            skipped.append((slot.get("pid"), why))
            continue
        try:
            os.kill(pid, sig)
            if which == "stop":
                # A stopped process does not act on SIGTERM until something continues it: without
                # this, "pause --freeze" then "pause --stop" reports a stop that never happens.
                os.kill(pid, signal.SIGCONT)
        except OSError as exc:
            skipped.append((pid, f"could not be signalled: {exc}"))
            continue
        done.append(pid)
    print(f"pids          {verb} {len(done)}"
          + (f" ({', '.join(str(pid) for pid in done)})" if done else ""))
    for pid, why in skipped:
        print(f"pids          skipped pid {pid}: {why}")
    return 0


sys.exit(show() if mode == "status" else act(mode))
PY
}

cmd_status() {
  local quiet="${1:-}" state crontab
  if [ -f "$MARKER" ]; then state="paused"; else state="running"; fi
  if [ "$quiet" = "--quiet" ]; then
    echo "$state"
    return 0
  fi
  echo "$state"
  if [ -f "$MARKER" ]; then
    printf 'marker        %s (paused at %s, mode %s)\n' \
      "$MARKER" "$(marker_field paused_at)" "$(marker_field mode)"
  else
    printf 'marker        absent (%s)\n' "$MARKER"
  fi
  slots_py status
  if crontab="$(bash "$INSTALL" --status 2>/dev/null)"; then
    printf 'crontab       block %s\n' "$crontab"
  else
    printf 'crontab       unknown (the crontab could not be read: run bash %s --status)\n' "$INSTALL"
  fi
  return 0
}

cmd_pause() {
  local wants="${1:-soft}" detail upgrading=no
  mkdir -p "$ORCH_DIR/locks"
  if [ -f "$MARKER" ] && [ "$(marker_rank "$(marker_field mode)")" -ge "$(marker_rank "$wants")" ]; then
    detail="$(printf 'marker        already paused since %s (mode %s)' \
      "$(marker_field paused_at)" "$(marker_field mode)")"
  else
    [ -f "$MARKER" ] && upgrading=yes
    if ! write_marker "$wants"; then
      echo "loop_pause.sh: cannot write $MARKER: the loop is NOT paused" >&2
      return 1
    fi
    detail="$(printf 'marker        %s at %s (mode %s)' \
      "$([ "$upgrading" = yes ] && echo upgraded || echo written)" \
      "$(marker_field paused_at)" "$wants")"
  fi
  echo "paused"
  echo "$detail"
  if bash "$INSTALL" --remove >/dev/null 2>&1; then
    echo "crontab       block removed"
  else
    echo "crontab       unknown: the block could not be removed (the marker still stops the loop)"
  fi
  case "$wants" in
    freeze) slots_py freeze ;;
    stop) slots_py stop ;;
  esac
  return 0
}

cmd_resume() {
  local removed="was already absent ($MARKER)"
  if [ -f "$MARKER" ]; then
    if rm -f "$MARKER"; then
      removed="removed ($MARKER)"
    else
      echo "loop_pause.sh: cannot remove $MARKER: the loop stays paused" >&2
      return 1
    fi
  fi
  echo "running"
  echo "marker        $removed"
  slots_py cont
  if bash "$INSTALL" >/dev/null 2>&1; then
    echo "crontab       block installed"
    return 0
  fi
  echo "crontab       could NOT be installed: cron will not run the loop" >&2
  echo "crontab       run: bash $INSTALL   (and see its error above)" >&2
  return 6
}

command="${1:-status}"
shift || true

case "$command" in
  -h|--help|help)
    usage
    exit 0
    ;;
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
