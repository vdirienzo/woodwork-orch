#!/usr/bin/env bash
# test-all.sh - every suite, one verdict. A suite that cannot run is a FAILURE, never a skip:
# a suite that cannot run is not a green (the other orchestrator's rule, kept here).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE/.." || exit 6

filter="${1:-}"
fail=0
ran=0
for f in tests/test_*.py; do
  name="$(basename "$f" .py)"
  if [ -n "$filter" ] && [[ "$name" != *"$filter"* ]]; then continue; fi
  ran=$((ran + 1))
  out="$(ORCH_DIR="$(mktemp -d)" python3 -m unittest discover -s tests -p "$(basename "$f")" 2>&1)"
  rc=$?
  if [ $rc -eq 0 ]; then
    printf 'ok    %-24s %s\n' "$name" "$(echo "$out" | grep -E '^Ran ' | tail -1)"
  else
    printf 'FAIL  %-24s (exit %s)\n' "$name" "$rc"
    echo "$out" | tail -30 | sed 's/^/      /'
    fail=1
  fi
done
if [ "$ran" = "0" ]; then
  echo "no suite matched '${filter}': that is a failure, not a skip"
  exit 1
fi
if [ "$fail" = "1" ]; then echo "VERDICT: RED"; exit 1; fi
echo "VERDICT: GREEN ($ran suites)"
