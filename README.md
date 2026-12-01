# woodwork-orch

The orchestrator for the SolidCraft plugin **Woodwork** (`TomasDJo/solidcraft-woodwork`): it takes
an issue — or an open pull request — through implement → review → gate → publish, and it keeps
the state on disk so a crash, a reboot or a closed session loses nothing.

Not a framework and not a daemon: deterministic scripts plus `opencode` sessions, driven by a
declared graph and a user crontab. The design reasons are in `docs/plan.md`; the rules that bind
every script are in `docs/contracts.md`; the limits we know are in `docs/known-limits.md`.

This repository: <https://github.com/vdirienzo/woodwork-orch> (private), branch `main`.

```
issue/PR -> snapshot -> select -> claim (draft PR) -> brief -> implement -> review -> gate
        -> squash -> publish -> triage -> merge -> close
```

## Read first

| file | what it holds |
|---|---|
| `docs/contracts.md` | layout, env, exit codes, the state schemas, idempotency and truth rules |
| `docs/plan.md` | the milestones and their acceptance criteria |
| `docs/known-limits.md` | what this machine and this upstream cannot do |

## Install

```bash
git clone <this repo> ~/Projects/woodwork-orch
cd ~/Projects/woodwork-orch
cp config.env.example config.env     # the policy of THIS machine (never committed)
bash bin/preflight.sh                # what is missing
bash bin/install_crontab.sh          # the schedule (bin/crons.txt is the register)
```

## Use it

```bash
bash bin/loop_pause.sh status
python3 bin/orch_state.py           # the state, summarized
python3 bin/orch_state.py prs       # only the pull requests
python3 bin/orch_state.py issue 299 # everything known about one issue
bash bin/loop_pause.sh pause        # no NEW work
bash bin/loop_pause.sh resume
```

## Hard rules (short list, the full one is in `docs/contracts.md`)

- One agent active at a time by default (`SLOTS=1`); the number is a policy knob, not code.
- Push only to the fork (`vdirienzo`); the upstream is pull-only and its issues can never be
  edited, so **publishing is irreversible** — every body is validated before the PR exists.
- Exit code `6` means "could not check", and it is never reported as a failure or as a pass.
- GitHub is the truth; the local state is a cache and every node re-reads it.
