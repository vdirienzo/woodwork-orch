# woodwork-orch

The orchestrator for the SolidCraft plugin **Woodwork** (`TomasDJo/solidcraft-woodwork`): it takes
an issue — or an open pull request's review findings — through brief → implement or fix → review
→ gate → publish → reply, and it keeps the state on disk, so a crash, a reboot or a closed session
loses nothing.

Not a framework and not a daemon: deterministic scripts plus `opencode` sessions, driven by a
declared graph (`workflow.json`) and a user crontab. The design reasons are in `docs/plan.md`, the
rules that bind every script in `docs/contracts.md`, the v2 specification in `docs/loop-v2.md`,
and the limits we know in `docs/known-limits.md`.

This repository: <https://github.com/vdirienzo/woodwork-orch> (private), branch `main`.

```
fix-round lane:  waiting -> take -> brief -> fix -> gate -> [gate-e2e] -> publish-update -> reply -> done -> waiting
new-issue lane:  select -> claim (a human) -> claimed -> brief -> implement -> review -> gate -> [gate-e2e]
                 -> publish -> waiting
from any node:   close (the PR left GitHub's open list) | ask (a question for a human)
```

## Read first

| file | what it holds |
|---|---|
| `docs/init.md` | the "init" of a session: the first message, the checklist, and who does what (claim/implement/review are manual by design) |
| `docs/first-run.md` | the first real run, the exact commands and the traps (read it before driving the loop by hand) |
| `docs/contracts.md` | the short normative rules: layout, env, policy, exit codes, state, truth and idempotency, claims, publishing |
| `docs/loop-v2.md` | the v2 specification: state model, `state.py`/`lease.py`/`rules.py` APIs, the graph's signals, nodes and edges, the runner, every owner's script, the traceability matrix |
| `docs/known-limits.md` | what this machine and this upstream cannot do, and what a human must still do |
| `docs/plan.md` | the milestones, their status, and the real size of the test suite |
| `reports/loop-v2-report.md` | what v2 changed, the closed findings, and the **activation runbook** |

## The lanes

Three cron jobs (`bin/crons.txt`), each a thin wrapper around `bin/runner.py --lane <lane>`. Each
job runs under its own `flock -n -o` and lane lock, so a tick still running makes the next one
return at once.

| lane | job, schedule | what it decides |
|---|---|---|
| observe | `woodwork-watch`, `*/15` | snapshot of GitHub, adopt (the work items, the v1 migration), triage (findings → tasks), select (the next new issue); it reaps expired leases |
| work | `woodwork-pipeline`, `*/5` | claim and every item node: take, brief, fix/implement/review, gate, rebase, publish, reply, done, ask, close; it consumes the agents' and humans' results |
| heavy | `woodwork-gate-e2e`, `*/5` | the 15-minute e2e (`build.py`), one at a time, oldest first |

`woodwork-report` (`0 16 * * *`) prints a daily report: items, open human tasks, legacy findings,
policy problems, backoffs, stuck items.

## Install and activate

```bash
git clone <this repo> ~/Projects/woodwork-orch
cd ~/Projects/woodwork-orch
cp config.env.example config.env     # the policy of THIS machine (never committed)
bash bin/preflight.sh                # what is missing (python >= 3.9, flock, pidfd)
bash bin/test-all.sh                 # the whole suite, every test on a temporary ORCH_DIR
```

Before the first activation on a machine that ran v1, follow the runbook in
`reports/loop-v2-report.md`:
1. back up `state/`;
2. install the crontab (`bash bin/install_crontab.sh`);
3. watch the first observe ticks — snapshot, then adopt with the v1 migration, then triage marking
   the old findings legacy;
4. then let the work lane run.

## Use it

```bash
bash bin/loop_pause.sh status
python3 bin/orch_state.py                 # the state, summarized
python3 bin/orch_state.py work            # one line per work item
python3 bin/workflow.py --next --lane work --json   # what the loop would do next, and why not
bash bin/report.sh                        # the daily report, now
bash bin/loop_pause.sh pause [--freeze|--stop]      # no new work (freeze/stop the agents too)
bash bin/loop_pause.sh resume
```

A human's verbs — every one goes through `bin/state.py`, and every refusal says why:

```bash
python3 bin/work.py list                                # the work items
python3 bin/work.py record <key> <node> --status DONE [--verdict green|red] \
        [--task <id>=fixed|dismissed:<reason>]…         # a manual step you did (fix, implement, review, rebase)
python3 bin/work.py answer <key> --text "…"             # answer the item's open question
python3 bin/work.py claim --check --issue N             # before opening a claim's draft PR
python3 bin/work.py claim --issue N --branch B --worktree W --pr P   # record the claim
python3 bin/work.py vouch <key>                         # vouch for the fork head after syncing the worktree with it
python3 bin/work.py resume <key>                        # after an escalation: closes its questions, clears the park
python3 bin/work.py move <key> --node <id> --why T      # move an item by hand (refused while it is busy)
python3 bin/task.py list --legacy --new                 # findings from before v2, waiting for a human
python3 bin/task.py promote <id>                        # let a legacy finding enter the next fix round
```

## Hard rules (short list, the full one is in `docs/contracts.md`)

- `SLOTS=1` by default: one agent lease at a time, and `MANUAL_SLOTS=1` human task of an agent node.
  Both are policy knobs, not code.
- Push only to the fork (`vdirienzo`), always with the lease the loop vouches for
  (`--force-with-lease=<branch>:<fork_expect>`). The upstream is pull-only and its issues can never
  be edited, so **publishing is irreversible**: every body is validated before the PR exists.
- Exit code `6` means "could not check", and it is never reported as a failure or as a pass.
- GitHub is the truth; the local state is a cache, and every node re-reads it.
- While `locks/loop-paused` exists, nothing that writes to GitHub or runs an agent is decided.
