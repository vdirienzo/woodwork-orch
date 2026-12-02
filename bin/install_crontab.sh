#!/usr/bin/env bash
# install_crontab.sh - install, show or remove the woodwork-orch block in the user crontab.
#
# WHY: the loop runs from cron, and cron's environment is not a login shell's: its PATH does not
# know gh, python3 or opencode, and it does not know where this repo is. So the block carries the
# PATH, the SHELL and ORCH_DIR, and every job writes its own log. One block, one owner: this
# script rewrites it whole, so a job removed from bin/crons.txt disappears from the crontab.
# Cron starts a job whether or not its previous tick has finished, so every job runs under a
# lock of its own, `flock -n -o locks/cron-<name>.lock`: an overlapping tick returns at once
# instead of running twice (F22), and the lock is not handed to the job (-o), so a process a
# wrapper leaves behind cannot make every later tick of its lane skip in silence (OP-9). A job
# needs its script to EXIST (`[ -f ]`), not to be executable: it is run as `bash <script>`, and a
# wrapper committed without its mode bit must not be skipped in silence (N8).
#
# WHAT: bin/crons.txt is the register (one line per job: <name> "<schedule>" <script>). This script
# turns it into one block between "# BEGIN woodwork-orch" and "# END woodwork-orch". It is
# idempotent: any previous block is stripped before the new one is written, so running it twice
# leaves exactly one block and every line that is not ours is preserved byte for byte (CRLF, a form
# feed, trailing blank lines: the text is split on "\n" only, OP-10); --remove writes nothing when
# there is no block. Installing
# creates logs/ and locks/ under ORCH_DIR. Installing while the loop is paused is allowed: the
# marker locks/loop-paused alone keeps the lanes to observe nodes (docs/loop-v2.md §6.11), and the
# install says so.
#
# USAGE
#   bash bin/install_crontab.sh              # install (or update) the block
#   bash bin/install_crontab.sh --dry-run    # print what would be installed, write nothing
#   bash bin/install_crontab.sh --remove     # remove the block, keep every other line
#   bash bin/install_crontab.sh --status     # print "installed" or "absent"
#
# ENVIRONMENT
#   ORCH_CRONTAB_FILE  read and write this FILE instead of the user crontab. The real crontab is
#                      never touched when it is set (that is how the tests run).
#   CRONTAB            the crontab command (default: crontab). A test points it at a stub.
#   Both are decided by PRESENCE (OP-1): set but empty, either one names nothing, so the script
#   exits 2 before anything is read or written - an empty value never falls through to the user's
#   real crontab.
#
# EXIT CODES
#   0 ok (paused or not)   1 a broken register, a path cron cannot express (a space, a tab, a %),
#   or a directory that cannot be created   2 usage, or ORCH_CRONTAB_FILE/CRONTAB set but empty
#   6 the crontab could not be read or written (never reported as if the block were in place)
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$HERE/paths.sh"

REGISTER="$HERE/crons.txt"

usage() {
  cat <<'EOF'
install_crontab.sh - install, show or remove the woodwork-orch block of the user crontab.

  bash bin/install_crontab.sh              install (or update) the block, idempotent
  bash bin/install_crontab.sh --dry-run    print the block it would install, write nothing
  bash bin/install_crontab.sh --remove     remove the block, keep every other line
  bash bin/install_crontab.sh --status     print "installed" or "absent"

The register is bin/crons.txt: one job per line, <name> "<schedule>" <script>, the script relative
to ORCH_DIR. Every job writes logs/cron-<name>.log under ORCH_DIR and runs as
  [ -f <script> ] && flock -n -o <ORCH_DIR>/locks/cron-<name>.lock bash <script>
so a tick still running makes the next one return at once, and a script that does not exist yet
is a no-op. Installing while paused (locks/loop-paused) prints
  paused: the lanes will run observe nodes only

ORCH_CRONTAB_FILE=<file>  operate on that file instead of the user crontab
CRONTAB=<command>         the crontab command to use (default: crontab)
Either one set but empty is refused (exit 2): it never falls through to the user crontab.

Exit: 0 ok, 1 a broken register, 2 usage, 6 the crontab could not be read or written.
EOF
}

mode="install"
case "${1:-}" in
  ""|--install) mode="install" ;;
  --dry-run) mode="dry-run" ;;
  --remove) mode="remove" ;;
  --status) mode="status" ;;
  -h|--help|help) usage; exit 0 ;;
  *) echo "install_crontab.sh: unknown argument: ${1:-}" >&2; usage >&2; exit 2 ;;
esac
if [ "$#" -gt 1 ]; then
  echo "install_crontab.sh: one argument at most, got $#" >&2
  usage >&2
  exit 2
fi
# OP-1: these two choose WHICH crontab is read and written, so they are decided by presence. One
# that is set but empty (an unset shell variable, a failed mktemp) names nothing: refuse before
# anything is touched - an empty value must never fall through to the user's real crontab.
for name in ORCH_CRONTAB_FILE CRONTAB; do
  if [ "${!name+set}" = set ] && [ -z "${!name}" ]; then
    echo "install_crontab.sh: $name is set but empty: refusing (nothing was read or written)" >&2
    exit 2
  fi
done
if [ ! -f "$REGISTER" ]; then
  echo "install_crontab.sh: $REGISTER is missing: it is the register" >&2
  exit 1
fi

python3 -I - "$mode" "$REGISTER" "$HERE" <<'PY'
"""Turn bin/crons.txt into one crontab block, and install, show, check or remove it."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BEGIN = "# BEGIN woodwork-orch"
END = "# END woodwork-orch"
HEADER = ("# written by bin/install_crontab.sh from bin/crons.txt; do not edit inside this block, "
          "edit the register")
TOOLS = ("gh", "python3", "opencode")
PAUSED_NOTE = "paused: the lanes will run observe nodes only"

mode = sys.argv[1]
register = Path(sys.argv[2])
orch = Path(os.environ["ORCH_DIR"])
sys.path.insert(0, sys.argv[3])  # bin/, by its absolute path (python3 -I keeps the cwd out)
try:
    import rules  # the one reader of bin/crons.txt, shared with the engine's validator (m-9)
except Exception as exc:  # noqa: BLE001 - without it the register cannot be read
    raise SystemExit(f"install_crontab.sh: bin/rules.py cannot be loaded: {exc}") from exc


class CouldNot(Exception):
    """The crontab could not be read or written: exit 6, never a silent success."""


def crontab_file() -> Path | None:
    """ORCH_CRONTAB_FILE, decided by presence (OP-1): set means that file, never the user's."""
    if "ORCH_CRONTAB_FILE" not in os.environ:
        return None
    if not os.environ["ORCH_CRONTAB_FILE"]:
        print("install_crontab.sh: ORCH_CRONTAB_FILE is set but empty: refusing", file=sys.stderr)
        raise SystemExit(2)
    return Path(os.environ["ORCH_CRONTAB_FILE"])


def crontab_command() -> str:
    if "CRONTAB" not in os.environ:
        return "crontab"
    if not os.environ["CRONTAB"]:
        print("install_crontab.sh: CRONTAB is set but empty: refusing", file=sys.stderr)
        raise SystemExit(2)
    return os.environ["CRONTAB"]


def decode(data: bytes) -> str:
    """Bytes to text and back unchanged (OP-10): surrogateescape keeps what is not UTF-8."""
    return data.decode("utf-8", "surrogateescape")


def encode(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def read_register() -> list[tuple[str, str, str]]:
    """bin/crons.txt through rules.parse_cron_register (m-9): the validator and the installer read
    the register one way. A broken line is exit 1 with its "crons.txt:<n>: ..." reason."""
    try:
        text = register.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"install_crontab.sh: cannot read {register}: {exc}") from exc
    try:
        return rules.parse_cron_register(text)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc


def cron_path() -> str:
    """The PATH the jobs run with: the one that is installing, plus the two cron always has."""
    parts = [part for part in (os.environ.get("PATH") or "").split(":") if part]
    for standard in ("/usr/bin", "/bin"):
        if standard not in parts:
            parts.append(standard)
    return ":".join(parts)


def build(jobs: list[tuple[str, str, str]]) -> str:
    directory = str(orch)
    if " " in directory or "\t" in directory:
        raise SystemExit(f"install_crontab.sh: ORCH_DIR contains a space, which cron cannot carry: "
                         f"{directory!r}")
    if "%" in directory:
        raise SystemExit(f"install_crontab.sh: ORCH_DIR contains a %, which cron turns into a "
                         f"newline: {directory!r}")
    lines = [BEGIN, HEADER, f"PATH={cron_path()}", "SHELL=/bin/sh", "MAILTO=",
             f"ORCH_DIR={directory}"]
    for name, schedule, script in jobs:
        log = f"logs/cron-{name}.log"
        guarded = shlex.quote(script)
        lock = shlex.quote(f"{directory}/locks/cron-{name}.lock")
        # -f, not -x (N8): `bash <script>` runs a wrapper without its mode bit, and a job whose
        # script does not exist yet is a no-op, not an error in the log every 5 minutes.
        # flock -n (F22): while the previous tick of THIS job holds its lock, this one returns at
        # once; each job has its own lock, so a long heavy tick never delays the observe lane.
        # -o (OP-9): flock keeps the lock itself and does not hand it to the job, so a process the
        # wrapper leaves behind cannot hold it past the tick (the runner's lane lock still stops
        # an overlap if flock itself were killed).
        command = (f"cd {shlex.quote(directory)} && "
                   f"{{ [ -f {guarded} ] && flock -n -o {lock} bash {guarded}; }} >> {log} 2>&1")
        lines.append(f"{schedule} {command}")
    lines.append(END)
    return "\n".join(lines) + "\n"


def read_crontab() -> str:
    path = crontab_file()
    if path is not None:
        try:
            return decode(path.read_bytes()) if path.exists() else ""
        except OSError as exc:
            raise CouldNot(f"cannot read {path}: {exc}") from exc
    command = crontab_command()
    try:
        done = subprocess.run([command, "-l"], capture_output=True)
    except OSError as exc:
        raise CouldNot(f"{command} could not be run: {exc}") from exc
    said = (done.stdout + done.stderr).decode("utf-8", "replace")
    if done.returncode == 0:
        return decode(done.stdout)
    if "no crontab" in said.lower():
        return ""
    raise CouldNot(f"{command} -l failed: {said.strip()}")


def write_crontab(text: str) -> None:
    path = crontab_file()
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(encode(text))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return
    command = crontab_command()
    try:
        done = subprocess.run([command, "-"], input=encode(text), capture_output=True)
    except OSError as exc:
        raise CouldNot(f"{command} could not be run: {exc}") from exc
    if done.returncode != 0:
        said = (done.stderr or done.stdout).decode("utf-8", "replace").strip()
        raise CouldNot(f"{command} - failed: {said}")


def without_block(text: str) -> str:
    """Every line that is not ours, byte for byte: split on "\\n" only, so a CRLF, a form feed
    or a trailing blank line of the user stays what it was (OP-10)."""
    kept, inside = [], False
    for line in text.split("\n"):
        if line.strip() == BEGIN:
            inside = True
            continue
        if line.strip() == END:
            inside = False
            continue
        if not inside:
            kept.append(line)
    return "\n".join(kept)


def has_block(text: str) -> bool:
    return block_state(text) == "installed"


def block_state(text: str) -> str:
    """installed | absent | broken - a half block is broken, never silently ours to delete."""
    lines = [line.strip() for line in text.split("\n")]
    begins = [at for at, line in enumerate(lines) if line == BEGIN]
    ends = [at for at, line in enumerate(lines) if line == END]
    if not begins and not ends:
        return "absent"
    if len(begins) == 1 and len(ends) == 1 and begins[0] < ends[0]:
        return "installed"
    return "broken"


def require_whole(text: str) -> str:
    state = block_state(text)
    if state == "broken":
        raise SystemExit(
            "install_crontab.sh: the woodwork-orch block in the crontab is not one whole "
            "BEGIN..END pair (unterminated, or written twice); fix it by hand - nothing was "
            "changed, so no line that is not ours can be lost")
    return state


def where() -> str:
    path = crontab_file()
    return f"file {path}" if path is not None else "the user crontab"


def make_dirs() -> None:
    """logs/ for the >> of every line, locks/ for its flock: both exist before the first tick."""
    for name in ("logs", "locks"):
        try:
            (orch / name).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SystemExit(f"install_crontab.sh: cannot create {orch / name}: {exc}; "
                             "nothing was installed") from exc


def main() -> int:
    jobs = read_register()
    block = build(jobs)

    if mode == "dry-run":
        sys.stdout.write(block)
        return 0
    if mode == "status":
        print(block_state(read_crontab()))
        return 0

    current = read_crontab()
    if require_whole(current) == "absent" and mode == "remove":
        # Nothing of ours: the user's crontab is not rewritten at all (OP-10).
        print(f"no woodwork-orch block in {where()}: nothing to remove")
        return 0
    if mode == "remove":
        write_crontab(without_block(current))
        if has_block(read_crontab()):
            raise CouldNot("the block is still in the crontab after --remove")
        print(f"removed the woodwork-orch block from {where()} ({len(jobs)} job(s) uninstalled)")
        return 0

    make_dirs()
    base = without_block(current)
    if base and not base.endswith("\n"):
        base += "\n"  # a crontab needs its last line ended; nothing else of the user's changes
    text = base + block
    write_crontab(text)
    if not has_block(read_crontab()):
        raise CouldNot("the block is not in the crontab although the write reported success")
    print(f"installed {len(jobs)} job(s) in one block in {where()}: "
          + ", ".join(name for name, _, _ in jobs))
    if (orch / "locks" / "loop-paused").exists():
        # Not an error and not a refusal (F15, docs/loop-v2.md §6.11): the engine reads the marker,
        # so the jobs installed now run the observe nodes only until `loop_pause.sh resume`.
        print(PAUSED_NOTE)
    missing = [tool for tool in TOOLS if not shutil.which(tool, path=cron_path())]
    if missing:
        print(f"warning: {', '.join(missing)} not on the PATH this block installs", file=sys.stderr)
    return 0


try:
    raise SystemExit(main())
except CouldNot as exc:
    print(f"install_crontab.sh: {exc}", file=sys.stderr)
    raise SystemExit(6) from exc
PY
exit $?
