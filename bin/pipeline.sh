#!/usr/bin/env bash
# pipeline.sh - the cron entry point of the work lane (claim and every item node; the runner reaps and consumes the agents' results): docs/loop-v2.md §6.1.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/paths.sh"
# ORCH_WRAPPER: a lane wrapper started this tick, so its environment is the policy the runner
# records; a tick typed by hand uses the recorded one and writes none (RN-8)
ORCH_WRAPPER=pipeline.sh exec python3 "$HERE/runner.py" --lane work "$@"
