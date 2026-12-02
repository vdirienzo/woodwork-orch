#!/usr/bin/env bash
# watch.sh - the cron entry point of the observe lane (snapshot, adopt, triage, select; the runner reaps): docs/loop-v2.md §6.1.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/paths.sh"
# ORCH_WRAPPER: a lane wrapper started this tick, so its environment is the policy the runner
# records; a tick typed by hand uses the recorded one and writes none (RN-8)
ORCH_WRAPPER=watch.sh exec python3 "$HERE/runner.py" --lane observe "$@"
