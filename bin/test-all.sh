#!/usr/bin/env bash
# test-all.sh - every suite, one verdict. A suite that cannot run is a FAILURE, never a skip:
# a suite that cannot run is not a green (the other orchestrator's rule, kept here).
# Each suite runs with an ORCH_DIR of its own (mktemp -d), removed when the suite ends, green or
# red, and when the run is interrupted - Ctrl-C, a kill, a hang-up, a quit (N9, OP-13). No temp
# dir, no run: with an empty ORCH_DIR a suite would fall back to the real orchestrator directory,
# so that suite fails instead (exit 6). A red suite prints the names of its failing and erroring
# tests first (unittest's FAIL:/ERROR: lines: a long traceback must not hide them), then its last
# TEST_ALL_TAIL lines (default 30); a green suite prints its one line, as always.
# Every suite runs with CRONTAB naming a stub that refuses
# and logs (OP-5): a suite that forgot its own fail-safe cannot reach the user's crontab, and a
# suite that ran the stub is a FAILURE even when its own tests passed.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE/.." || exit 6

filter="${1:-}"
tail_lines="${TEST_ALL_TAIL:-30}"
case "$tail_lines" in
  ''|*[!0-9]*) tail_lines=30 ;;
esac
fail=0
ran=0
suite_dir=""
run_dir=""
# chmod first: a suite may leave a read-only directory behind, and rm alone would keep it.
drop_suite_dir() {
  if [ -n "$suite_dir" ]; then
    chmod -R u+rwx -- "$suite_dir" 2>/dev/null
    rm -rf -- "$suite_dir"
    suite_dir=""
  fi
}
drop_dirs() {
  drop_suite_dir
  if [ -n "$run_dir" ]; then
    rm -rf -- "$run_dir"
    run_dir=""
  fi
}
# An interrupted run exits through the EXIT trap, which drops the suite's dir. Each signal gets
# its own trap: without one, a hang-up can end bash before the EXIT trap runs (OP-13).
trap drop_dirs EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 131' QUIT
trap 'exit 143' TERM
# The fail-safe of every suite: the installer's default `crontab` is never the user's.
if run_dir="$(mktemp -d 2>/dev/null)" && [ -d "$run_dir" ]; then
  cat > "$run_dir/crontab" <<'STUB'
#!/bin/sh
echo "$*" >> "$(dirname "$0")/crontab.calls"
echo "bin/test-all.sh: a suite ran the crontab command ($*) without its own stub: refused" >&2
exit 97
STUB
  chmod 755 "$run_dir/crontab"
  export CRONTAB="$run_dir/crontab"
else
  run_dir=""
  export CRONTAB=false
fi
for f in tests/test_*.py; do
  name="$(basename "$f" .py)"
  if [ -n "$filter" ] && [[ "$name" != *"$filter"* ]]; then continue; fi
  ran=$((ran + 1))
  if ! suite_dir="$(mktemp -d)" || [ ! -d "$suite_dir" ]; then
    suite_dir=""
    printf 'FAIL  %-24s (exit %s)\n' "$name" 6
    echo "      mktemp -d failed: no temporary ORCH_DIR, so the suite was not run"
    fail=1
    continue
  fi
  out="$(ORCH_DIR="$suite_dir" python3 -m unittest discover -s tests -p "$(basename "$f")" 2>&1)"
  rc=$?
  drop_suite_dir
  touched=""
  if [ -n "$run_dir" ] && [ -s "$run_dir/crontab.calls" ]; then
    touched="$(tr '\n' ';' < "$run_dir/crontab.calls")"
    rm -f -- "$run_dir/crontab.calls"
  fi
  if [ $rc -eq 0 ] && [ -z "$touched" ]; then
    printf 'ok    %-24s %s\n' "$name" "$(echo "$out" | grep -E '^Ran ' | tail -1)"
  else
    printf 'FAIL  %-24s (exit %s)\n' "$name" "$rc"
    if [ -n "$touched" ]; then
      echo "      the suite ran the crontab command without a stub of its own: $touched"
    fi
    if [ $rc -ne 0 ]; then
      echo "$out" | grep -E '^(FAIL|ERROR): ' | sed 's/^/      /'
      echo "$out" | tail -n "$tail_lines" | sed 's/^/      /'
    fi
    fail=1
  fi
done
if [ "$ran" = "0" ]; then
  echo "no suite matched '${filter}': that is a failure, not a skip"
  exit 1
fi
if [ "$fail" = "1" ]; then echo "VERDICT: RED"; exit 1; fi
echo "VERDICT: GREEN ($ran suites)"
