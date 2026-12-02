#!/usr/bin/env bash
# gate_e2e_queue.sh - the cron entry point of the heavy lane (gate-e2e, one per tick, the oldest arrival first): docs/loop-v2.md §6.1.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/paths.sh"
# ORCH_WRAPPER: a lane wrapper started this tick, so its environment is the policy the runner
# records; a tick typed by hand uses the recorded one and writes none (RN-8)
ORCH_WRAPPER=gate_e2e_queue.sh exec python3 "$HERE/runner.py" --lane heavy "$@"
