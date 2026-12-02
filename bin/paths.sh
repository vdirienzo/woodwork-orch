#!/usr/bin/env bash
# paths.sh - every path and every knob of this machine, each from a variable WITH a default.
#
# WHY: a script never carries a value of this machine (contracts §2): it reads a variable, and the
# variable gets its default here, once. Sourced by the bash entry points (the lane wrappers,
# install_crontab.sh, loop_pause.sh, preflight.sh, report.sh); python reads the same names from
# the environment, so every one is exported - config.env holds plain assignments, and a plain
# assignment alone would never reach a python child.
#
# WHAT, in this order: the paths and names (as v1, so a config.env may build on them: WT_DIR=
# $WOODWORK_REPO/...); config.env when present (the policy of THIS machine: it wins over the
# caller's environment); then the policy and every knob, each defaulted when still unset or empty
# (so an emptied knob gets its default back, and MODEL_FIX follows a MODEL_IMPLEMENT that config.env
# sets). A variable whose default is "unset" (the MODEL_*, HISTORY_ROTATE_MB, ORCH_JITTER_SEED) is
# exported only when it has a value, and unset when it is empty: an empty model is not a model (D2:
# no model means manual mode). The names, defaults and meanings are docs/loop-v2.md §7.6 and
# contracts §2/§3; config.env.example documents them.
#
# USAGE
#   . "$HERE/paths.sh"          from an entry point; safe under set -euo pipefail
#   bash bin/paths.sh           print the main values
#   bash bin/paths.sh --json    every variable as one JSON object (null: unset)
#
# The acceptance test is the one in the other orchestrator, and it is a test here too:
#     grep -rn '/home/user' bin/ | grep -v ':-/home/user'    # must be EMPTY
set -uo pipefail

# --- paths and names (contracts §2) ----------------------------------------------------------
ORCH_DIR="${ORCH_DIR:-$HOME/Projects/woodwork-orch}"
WOODWORK_REPO="${WOODWORK_REPO:-$HOME/Projects/solidcraft-woodwork}"
WT_DIR="${WT_DIR:-$WOODWORK_REPO/.worktrees}"
LOOP_DIR="${LOOP_DIR:-$ORCH_DIR}"
UPSTREAM_REPO="${UPSTREAM_REPO:-TomasDJo/solidcraft-woodwork}"
FORK_REPO="${FORK_REPO:-vdirienzo/solidcraft-woodwork}"
FORK_REMOTE="${FORK_REMOTE:-fork}"
UPSTREAM_REMOTE="${UPSTREAM_REMOTE:-origin}"
BASE_BRANCH="${BASE_BRANCH:-develop}"
GH_BIN="${GH_BIN:-gh}"
AGENT_BIN="${AGENT_BIN:-opencode}"
export ORCH_DIR WOODWORK_REPO WT_DIR LOOP_DIR UPSTREAM_REPO FORK_REPO FORK_REMOTE
export UPSTREAM_REMOTE BASE_BRANCH GH_BIN AGENT_BIN

# The policy file, if the machine has one: after the paths, before the policy and the knobs.
if [ -f "$ORCH_DIR/config.env" ]; then
  # shellcheck disable=SC1091
  . "$ORCH_DIR/config.env"
fi

# --- the policy (contracts §3; the runner records it at every tick, docs/loop-v2.md §1.3) -------
# MAX_TURNS is unused in v2 (F24: the nudges are DISPATCH_NUDGES); it stays a recorded policy key.
SLOTS="${SLOTS:-1}"; MAX_OPEN_PRS="${MAX_OPEN_PRS:-6}"; MAX_TURNS="${MAX_TURNS:-40}"
MANIFEST_CAP="${MANIFEST_CAP:-65536}"; E2E_GATE="${E2E_GATE:-before-publish}"
CLAIM_MODE="${CLAIM_MODE:-draft-pr}"
export SLOTS MAX_OPEN_PRS MAX_TURNS MANIFEST_CAP E2E_GATE CLAIM_MODE

# --- agents, rounds, the e2e gate, freshness (docs/loop-v2.md §7.6) ---------------------------
DISPATCH_NUDGES="${DISPATCH_NUDGES:-2}"
AGENT_TURN_TIMEOUT_S="${AGENT_TURN_TIMEOUT_S:-3600}"
AGENT_KILL_GRACE_S="${AGENT_KILL_GRACE_S:-20}"
PROVIDER_MANUAL_AFTER="${PROVIDER_MANUAL_AFTER:-3}"
ROUND_TASKS_MAX="${ROUND_TASKS_MAX:-8}"
ROUNDS_MAX="${ROUNDS_MAX:-6}"
CLAIM_IDLE_DAYS="${CLAIM_IDLE_DAYS:-14}"
E2E_TEST_JOBS="${E2E_TEST_JOBS:-2}"
E2E_GEOMETRY_PATHS="${E2E_GEOMETRY_PATHS:-src/*,plugin.json,tests/*,build.py,examples/*}"
SNAPSHOT_MAX_AGE_MIN="${SNAPSHOT_MAX_AGE_MIN:-15}"
TRIAGE_MAX_AGE_MIN="${TRIAGE_MAX_AGE_MIN:-60}"
FETCH_TIMEOUT_S="${FETCH_TIMEOUT_S:-120}"
# spec v2.1 (rules.POLICY_KEYS): open manual tasks of agent nodes, bounded apart from SLOTS (QA
# M3); how long a precondition only a human can restore may stay False before it escalates (B7).
MANUAL_SLOTS="${MANUAL_SLOTS:-1}"
STALL_AFTER_S="${STALL_AFTER_S:-1800}"
export DISPATCH_NUDGES AGENT_TURN_TIMEOUT_S AGENT_KILL_GRACE_S PROVIDER_MANUAL_AFTER
export ROUND_TASKS_MAX ROUNDS_MAX CLAIM_IDLE_DAYS E2E_TEST_JOBS E2E_GEOMETRY_PATHS
export SNAPSHOT_MAX_AGE_MIN TRIAGE_MAX_AGE_MIN FETCH_TIMEOUT_S MANUAL_SLOTS STALL_AFTER_S

# --- the lanes, the leases, the reaper, retries, the report (docs/loop-v2.md §7.6) ------------
# LANE_BUDGET_OBSERVE_S is ignored since v2.1 (M2: the observe lane has no budget stop); kept, §7.6.
LANE_BUDGET_OBSERVE_S="${LANE_BUDGET_OBSERVE_S:-840}"
LANE_BUDGET_WORK_S="${LANE_BUDGET_WORK_S:-270}"
LANE_BUDGET_HEAVY_S="${LANE_BUDGET_HEAVY_S:-60}"
LANE_MAX_STEPS_OBSERVE="${LANE_MAX_STEPS_OBSERVE:-10}"
LANE_MAX_STEPS_WORK="${LANE_MAX_STEPS_WORK:-25}"
LANE_MAX_STEPS_HEAVY="${LANE_MAX_STEPS_HEAVY:-1}"
LEASE_HEARTBEAT_S="${LEASE_HEARTBEAT_S:-30}"
LEASE_TTL_S="${LEASE_TTL_S:-180}"
LEASE_BIND_S="${LEASE_BIND_S:-60}"
REAP_GRACE_S="${REAP_GRACE_S:-30}"
BACKOFF_BASE_S="${BACKOFF_BASE_S:-60}"
BACKOFF_CAP_S="${BACKOFF_CAP_S:-3600}"
RETRY_DELAY_S="${RETRY_DELAY_S:-240}"
STUCK_AFTER_H="${STUCK_AFTER_H:-24}"
export LANE_BUDGET_OBSERVE_S LANE_BUDGET_WORK_S LANE_BUDGET_HEAVY_S
export LANE_MAX_STEPS_OBSERVE LANE_MAX_STEPS_WORK LANE_MAX_STEPS_HEAVY
export LEASE_HEARTBEAT_S LEASE_TTL_S LEASE_BIND_S REAP_GRACE_S
export BACKOFF_BASE_S BACKOFF_CAP_S RETRY_DELAY_S STUCK_AFTER_H

# --- no default: exported with a value, unset without one -------------------------------------
# MODEL_FIX defaults to MODEL_IMPLEMENT (§7.6), the way rules.policy_from_env reads it: an empty
# MODEL_FIX counts as unset.
if [ -z "${MODEL_FIX:-}" ] && [ -n "${MODEL_IMPLEMENT:-}" ]; then
  MODEL_FIX="$MODEL_IMPLEMENT"
fi
for _paths_var in MODEL_IMPLEMENT MODEL_REVIEW MODEL_TRIAGE MODEL_FIX HISTORY_ROTATE_MB \
    ORCH_JITTER_SEED; do
  if [ -n "${!_paths_var:-}" ]; then
    export "${_paths_var?}"
  else
    unset "${_paths_var?}"
  fi
done
unset _paths_var

paths_json() {
  python3 -I - <<'PY'
import json, os
keys = ("ORCH_DIR", "WOODWORK_REPO", "WT_DIR", "LOOP_DIR", "UPSTREAM_REPO", "FORK_REPO",
        "FORK_REMOTE", "UPSTREAM_REMOTE", "BASE_BRANCH", "GH_BIN", "AGENT_BIN",
        "SLOTS", "MAX_OPEN_PRS", "MAX_TURNS", "MANIFEST_CAP", "E2E_GATE", "CLAIM_MODE",
        "MODEL_IMPLEMENT", "MODEL_REVIEW", "MODEL_TRIAGE", "MODEL_FIX",
        "DISPATCH_NUDGES", "AGENT_TURN_TIMEOUT_S", "AGENT_KILL_GRACE_S", "PROVIDER_MANUAL_AFTER",
        "ROUND_TASKS_MAX", "ROUNDS_MAX", "CLAIM_IDLE_DAYS", "E2E_TEST_JOBS", "E2E_GEOMETRY_PATHS",
        "SNAPSHOT_MAX_AGE_MIN", "TRIAGE_MAX_AGE_MIN", "FETCH_TIMEOUT_S", "MANUAL_SLOTS",
        "STALL_AFTER_S",
        "LANE_BUDGET_OBSERVE_S", "LANE_BUDGET_WORK_S", "LANE_BUDGET_HEAVY_S",
        "LANE_MAX_STEPS_OBSERVE", "LANE_MAX_STEPS_WORK", "LANE_MAX_STEPS_HEAVY",
        "LEASE_HEARTBEAT_S", "LEASE_TTL_S", "LEASE_BIND_S", "REAP_GRACE_S",
        "BACKOFF_BASE_S", "BACKOFF_CAP_S", "RETRY_DELAY_S", "STUCK_AFTER_H",
        "HISTORY_ROTATE_MB", "ORCH_JITTER_SEED")
print(json.dumps({k: os.environ.get(k) for k in keys}, indent=2))
PY
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  if [ "${1:-}" = "--json" ]; then
    paths_json
  else
    echo "ORCH_DIR=$ORCH_DIR"
    echo "WOODWORK_REPO=$WOODWORK_REPO"
    echo "WT_DIR=$WT_DIR"
    echo "SLOTS=$SLOTS  MAX_OPEN_PRS=$MAX_OPEN_PRS  MANIFEST_CAP=$MANIFEST_CAP"
  fi
fi
