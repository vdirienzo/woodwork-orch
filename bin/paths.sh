#!/usr/bin/env bash
# paths.sh - every path of this machine, from a variable WITH a default.
# Sourced by the bash entry points; python reads the same variables from the environment.
# The acceptance test is the one in the other orchestrator, and it is a test here too:
#     grep -rn '/home/user' bin/ | grep -v ':-/home/user'    # must be EMPTY
set -uo pipefail

ORCH_DIR="${ORCH_DIR:-$HOME/Projects/woodwork-orch}"
WOODWORK_REPO="${WOODWORK_REPO:-$HOME/Projects/solidcraft-woodwork}"
WT_DIR="${WT_DIR:-$WOODWORK_REPO/.worktrees}"
LOOP_DIR="${LOOP_DIR:-$ORCH_DIR}"
UPSTREAM_REPO="${UPSTREAM_REPO:-TomasDJo/solidcraft-woodwork}"
FORK_REPO="${FORK_REPO:-vdirienzo/solidcraft-woodwork}"
FORK_REMOTE="${FORK_REMOTE:-fork}"
BASE_BRANCH="${BASE_BRANCH:-develop}"
GH_BIN="${GH_BIN:-gh}"

export ORCH_DIR WOODWORK_REPO WT_DIR LOOP_DIR UPSTREAM_REPO FORK_REPO FORK_REMOTE
export BASE_BRANCH GH_BIN

# The policy file, if the machine has one.
if [ -f "$ORCH_DIR/config.env" ]; then
  # shellcheck disable=SC1091
  . "$ORCH_DIR/config.env"
  SLOTS="${SLOTS:-1}"; MAX_OPEN_PRS="${MAX_OPEN_PRS:-6}"; MAX_TURNS="${MAX_TURNS:-40}"
  MANIFEST_CAP="${MANIFEST_CAP:-65536}"; E2E_GATE="${E2E_GATE:-before-publish}"
  CLAIM_MODE="${CLAIM_MODE:-draft-pr}"
else
  SLOTS="${SLOTS:-1}"; MAX_OPEN_PRS="${MAX_OPEN_PRS:-6}"; MAX_TURNS="${MAX_TURNS:-40}"
  MANIFEST_CAP="${MANIFEST_CAP:-65536}"; E2E_GATE="${E2E_GATE:-before-publish}"
  CLAIM_MODE="${CLAIM_MODE:-draft-pr}"
fi
export SLOTS MAX_OPEN_PRS MAX_TURNS MANIFEST_CAP E2E_GATE CLAIM_MODE

paths_json() {
  python3 - <<'PY'
import json, os
keys = ("ORCH_DIR","WOODWORK_REPO","WT_DIR","LOOP_DIR","UPSTREAM_REPO","FORK_REPO",
        "FORK_REMOTE","BASE_BRANCH","GH_BIN","SLOTS","MAX_OPEN_PRS","MAX_TURNS",
        "MANIFEST_CAP","E2E_GATE","CLAIM_MODE",
        "MODEL_IMPLEMENT","MODEL_REVIEW","MODEL_TRIAGE")
print(json.dumps({k: os.environ.get(k) for k in keys}, indent=2))
PY
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  echo "ORCH_DIR=$ORCH_DIR"
  echo "WOODWORK_REPO=$WOODWORK_REPO"
  echo "WT_DIR=$WT_DIR"
  echo "SLOTS=$SLOTS  MAX_OPEN_PRS=$MAX_OPEN_PRS  MANIFEST_CAP=$MANIFEST_CAP"
  [ "${1:-}" = "--json" ] && paths_json
fi
