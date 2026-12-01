#!/usr/bin/env bash
# preflight.sh - what this machine is missing before the orchestrator can work.
#
# WHY: the other orchestrator spent a whole night with NO crons installed and three "running"
# slots with no agent (docs/known-limits.md and its README). A missing tool has to be a verdict
# now, not a failure at 3 a.m.
#
# USAGE: bash bin/preflight.sh [--json]
# EXIT:  0 everything required is there | 1 something required is missing | 6 a check could not run
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$HERE/paths.sh"

JSON=0
[ "${1:-}" = "--json" ] && JSON=1
fail=0
unknown=0
declare -a rows

say() { rows+=("$1|$2|$3"); [ "$2" = "MISSING" ] && fail=1; [ "$2" = "UNKNOWN" ] && unknown=1; }

have() { command -v "$1" >/dev/null 2>&1; }

# --- the tools -------------------------------------------------------------------------------
if have python3; then
  v=$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')
  if python3 -c 'import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)'; then
    say python3 OK "$v"
  else say python3 MISSING "$v (needs 3.10+ for the type syntax)"; fi
else say python3 MISSING "not on PATH"; fi

if have git; then say git OK "$(git --version | cut -d' ' -f3)"; else say git MISSING "not on PATH"; fi

if have gh; then
  if gh auth status >/dev/null 2>&1; then say gh OK "$(gh auth status 2>&1 | grep -o 'account [^ ]*' | head -1)"
  else say gh MISSING "installed but not authenticated (gh auth login)"; fi
else say gh MISSING "not on PATH"; fi

if have opencode; then say opencode OK "$(opencode --version 2>&1 | head -1)"
else say opencode MISSING "the agent runtime"; fi

# --- the toolchain of the product ------------------------------------------------------------
if have cargo; then say cargo OK "$(cargo --version 2>&1 | cut -d' ' -f2)"
else say cargo MISSING "export PATH=\"\$HOME/.cargo/bin:\$PATH\""; fi

if have solidcraft-cli; then
  v=$(solidcraft-cli --version 2>&1 | head -1 | awk '{print $2}')
  case "$v" in
    0.51.*) say solidcraft-cli OK "$v" ;;
    *) say solidcraft-cli MISSING "$v (the repo pins 0.51.2)" ;;
  esac
else say solidcraft-cli MISSING "not on PATH (the e2e tests need it)"; fi

if have wasm-tools; then say wasm-tools OK "$(wasm-tools --version 2>&1 | head -1 | awk '{print $2}')"
else say wasm-tools MISSING "cargo install wasm-tools, or the release binary"; fi

if have crontab; then say crontab OK "available"; else say crontab MISSING "the schedule cannot be installed"; fi

# --- the product checkout --------------------------------------------------------------------
if [ -d "$WOODWORK_REPO/.git" ]; then
  branch=$(git -C "$WOODWORK_REPO" rev-parse --abbrev-ref HEAD 2>/dev/null)
  if [ "$branch" = "$BASE_BRANCH" ]; then say repo OK "$WOODWORK_REPO on $branch"
  else say repo UNKNOWN "$WOODWORK_REPO is on '$branch', not '$BASE_BRANCH'"; fi
  if git -C "$WOODWORK_REPO" remote get-url "$FORK_REMOTE" >/dev/null 2>&1; then
    say fork OK "$(git -C "$WOODWORK_REPO" remote get-url "$FORK_REMOTE")"
  else say fork MISSING "no '$FORK_REMOTE' remote in $WOODWORK_REPO"; fi
else say repo MISSING "$WOODWORK_REPO is not a checkout"; fi

if [ -d "$WT_DIR" ] || mkdir -p "$WT_DIR" 2>/dev/null; then say worktrees OK "$WT_DIR"
else say worktrees MISSING "$WT_DIR is not writable"; fi

# --- the disk: each worktree carries a target dir --------------------------------------------
avail=$(df -Pk "$WT_DIR" 2>/dev/null | awk 'NR==2{print int($4/1048576)}')
if [ -n "${avail:-}" ]; then
  if [ "$avail" -ge 8 ]; then say disk OK "${avail} GB free"
  else say disk UNKNOWN "${avail} GB free: each slot needs ~2 GB"; fi
else say disk UNKNOWN "df could not read $WT_DIR"; fi

# --- the portability rule: only a default may carry an absolute path -------------------------
# The needle is assembled so this check is not its own false positive (the other orchestrator
# learned that lesson with a secret scan: a self-reference is not a hit).
ABS="/home""/user"
bad=$(grep -rn -- "$ABS" "$HERE" | grep -v -- ":-/home""/user" | wc -l | tr -d ' ')
if [ "$bad" = "0" ]; then say portability OK "no absolute path outside a default"
else say portability MISSING "$bad line(s) with $ABS outside a default"; fi

# --- output ----------------------------------------------------------------------------------
if [ "$JSON" = "1" ]; then
  printf '%s\n' "${rows[@]}" | awk -F'|' 'BEGIN{print "["} {printf "%s{\"check\":\"%s\",\"state\":\"%s\",\"detail\":\"%s\"}",(NR>1?",":""),$1,$2,$3} END{print "]"}'
else
  printf '%-18s %-8s %s\n' CHECK STATE DETAIL
  for r in "${rows[@]}"; do IFS='|' read -r a b c <<<"$r"; printf '%-18s %-8s %s\n' "$a" "$b" "$c"; done
  echo
  if [ "$fail" = "1" ]; then echo "VERDICT: MISSING — fix the rows above before dispatching an agent"
  elif [ "$unknown" = "1" ]; then echo "VERDICT: UNKNOWN — nothing is broken for certain, but a check could not run"
  else echo "VERDICT: OK"; fi
fi
[ "$fail" = "1" ] && exit 1
[ "$unknown" = "1" ] && exit 6
exit 0
