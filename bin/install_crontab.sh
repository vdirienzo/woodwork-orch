#!/usr/bin/env bash
# install_crontab.sh - install, show or remove the woodwork-orch block in the user crontab.
#
# WHY: the loop runs from cron, and cron's environment is not a login shell's: its PATH does not
# know gh, python3 or opencode, and it does not know where this repo is. So the block carries the
# PATH, the SHELL and ORCH_DIR, and every job writes its own log. One block, one owner: this
# script rewrites it whole, so a job removed from bin/crons.txt disappears from the crontab.
#
# WHAT: bin/crons.txt is the register (one line per job: <name> "<schedule>" <script>). This script
# turns it into one block between "# BEGIN woodwork-orch" and "# END woodwork-orch". It is
# idempotent: any previous block is stripped before the new one is written, so running it twice
# leaves exactly one block and every line that is not ours is preserved byte for byte.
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
#
# EXIT CODES
#   0 ok   1 a broken register, or a path cron cannot express   2 usage   6 the crontab could not
#   be read or written (never reported as if the block were in place)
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
to ORCH_DIR. Every job writes logs/cron-<name>.log under ORCH_DIR.

ORCH_CRONTAB_FILE=<file>  operate on that file instead of the user crontab
CRONTAB=<command>         the crontab command to use (default: crontab)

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
if [ ! -f "$REGISTER" ]; then
  echo "install_crontab.sh: $REGISTER is missing: it is the register" >&2
  exit 1
fi

python3 - "$mode" "$REGISTER" <<'PY'
"""Turn bin/crons.txt into one crontab block, and install, show, check or remove it."""
from __future__ import annotations

import os
import re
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
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

mode = sys.argv[1]
register = Path(sys.argv[2])
orch = Path(os.environ["ORCH_DIR"])


class CouldNot(Exception):
    """The crontab could not be read or written: exit 6, never a silent success."""


def fail(number: int, message: str) -> "SystemExit":
    return SystemExit(f"crons.txt:{number}: {message}")


def read_register() -> list[tuple[str, str, str]]:
    try:
        lines = register.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SystemExit(f"install_crontab.sh: cannot read {register}: {exc}") from exc
    jobs: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        tokens = shlex.split(line)  # the quoted schedule survives; an unquoted one does not
        if len(tokens) == 3:
            name, schedule, script = tokens
        else:
            parts = line.split()
            if len(parts) < 3:
                raise fail(number, f"expected <name> \"<schedule>\" <script>: {line!r}")
            name, script, schedule = parts[0], parts[-1], " ".join(parts[1:-1])
        if not NAME_RE.match(name):
            raise fail(number, f"a job name is lower case, digits and '-': {name!r}")
        if name in seen:
            raise fail(number, f"the job {name!r} is registered twice")
        seen.add(name)
        fields = schedule.split()
        if len(fields) != 5:
            raise fail(number, f"a cron schedule has five fields, {schedule!r} has {len(fields)}")
        if script.startswith("/") or ".." in script.split("/"):
            raise fail(number, f"the script must be relative to ORCH_DIR: {script!r}")
        jobs.append((name, " ".join(fields), script))
    if not jobs:
        raise SystemExit(f"{register} registers no job: an empty block is a silence, not a schedule")
    return jobs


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
    lines = [BEGIN, HEADER, f"PATH={cron_path()}", "SHELL=/bin/sh", "MAILTO=",
             f"ORCH_DIR={directory}"]
    for name, schedule, script in jobs:
        log = f"logs/cron-{name}.log"
        guarded = shlex.quote(script)
        # A job whose script does not exist yet is a no-op, not an error in the log every 5 minutes.
        command = (f"cd {shlex.quote(directory)} && "
                   f"{{ [ -x {guarded} ] && bash {guarded}; }} >> {log} 2>&1")
        lines.append(f"{schedule} {command}")
    lines.append(END)
    return "\n".join(lines) + "\n"


def read_crontab() -> str:
    target = os.environ.get("ORCH_CRONTAB_FILE")
    if target:
        path = Path(target)
        try:
            return path.read_text(encoding="utf-8") if path.exists() else ""
        except (OSError, UnicodeDecodeError) as exc:
            raise CouldNot(f"cannot read {path}: {exc}") from exc
    command = os.environ.get("CRONTAB") or "crontab"
    try:
        done = subprocess.run([command, "-l"], capture_output=True, text=True)
    except (FileNotFoundError, UnicodeDecodeError) as exc:
        raise CouldNot(f"{command} could not be run or read: {exc}") from exc
    if done.returncode == 0:
        return done.stdout
    if "no crontab" in (done.stdout + done.stderr).lower():
        return ""
    raise CouldNot(f"{command} -l failed: {(done.stderr or done.stdout).strip()}")


def write_crontab(text: str) -> None:
    target = os.environ.get("ORCH_CRONTAB_FILE")
    if target:
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return
    command = os.environ.get("CRONTAB") or "crontab"
    try:
        done = subprocess.run([command, "-"], input=text, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise CouldNot(f"{command} is not installed") from exc
    if done.returncode != 0:
        raise CouldNot(f"{command} - failed: {(done.stderr or done.stdout).strip()}")


def without_block(text: str) -> str:
    kept, inside = [], False
    for line in text.splitlines():
        if line.strip() == BEGIN:
            inside = True
            continue
        if line.strip() == END:
            inside = False
            continue
        if not inside:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept) + ("\n" if kept else "")


def has_block(text: str) -> bool:
    return block_state(text) == "installed"


def block_state(text: str) -> str:
    """installed | absent | broken - a half block is broken, never silently ours to delete."""
    lines = [line.strip() for line in text.splitlines()]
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
    target = os.environ.get("ORCH_CRONTAB_FILE")
    return f"file {target}" if target else "the user crontab"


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
    require_whole(current)
    if mode == "remove":
        write_crontab(without_block(current))
        if has_block(read_crontab()):
            raise CouldNot("the block is still in the crontab after --remove")
        print(f"removed the woodwork-orch block from {where()} ({len(jobs)} job(s) uninstalled)")
        return 0

    (orch / "logs").mkdir(parents=True, exist_ok=True)
    base = without_block(current)
    text = base + ("\n" if base else "") + block
    write_crontab(text)
    if not has_block(read_crontab()):
        raise CouldNot("the block is not in the crontab although the write reported success")
    print(f"installed {len(jobs)} job(s) in one block in {where()}: "
          + ", ".join(name for name, _, _ in jobs))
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
