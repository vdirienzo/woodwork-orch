# The plan, and why each piece is shaped the way it is

Base measured on 2026-12-01: upstream `develop` at `07c2243`; **18 open issues**, of which 10
carry `in progress` (11 with the label counted twice for #125), **15 open PRs** (9 ours, 6 the
maintainer's), **12 worktrees** in flight under `.worktrees/`. Fork `develop` is at `971c019`,
six commits behind. Manifest on `develop` packs to **62 392 / 65 536** bytes.

## The three decisions taken (2026-12-01)

1. **The claim is a draft PR.** It is what Woodwork's claim bot reads, the maintainer can see it,
   and it survives a reboot. `CLAIM_MODE=draft-pr`.
2. **The loop works the open PRs as first-class work.** The eligible issue pool today is 0–1
   (`#380` has no spec, `#300` waits for `#297`, `#299` collides with open PRs on
   `src/edit/mod.rs`, `#297` waits for `#299`, `#261` needs a design, `#301` is not work). With
   `MAX_OPEN_PRS` PRs of ours open, the loop runs **no new issue**: it triages findings, fixes
   findings, rebases and answers questions.
3. **Adoption and triage come before dispatch** (M2, M3 before M4). The first useful act is to
   know the truth about the 12 worktrees and the 9 PRs, not to start a tenth piece of work.

## Shape

`SLOTS=1` by default: **one agent active at a time**, but many issues *parked* (PR open, waiting
on a reviewer or the maintainer). A slot is held by an agent, not by an issue. `SLOTS` is a policy
knob; every script derives `CARGO_TARGET_DIR` and `WOODWORK_TEST_JOBS` from it, so raising it later
does not need code.

Gate: **fast gate on every push** (`cargo fmt --check`, `clippy -D warnings`, `cargo test`, packed
manifest ≤ `MANIFEST_CAP`, `git diff develop -- examples/` empty, generated files untouched,
`x-solidcraft-help` anchors resolve, the `docs/usage.md` rule) and **the full `python3 build.py`
once, before publishing** (serialized: the plugin has a 30 s limit per run).

## Milestones

| # | milestone | acceptance |
|---|---|---|
| **M0** | measure | ✅ 2026-12-01: fast gate 25 s, e2e 14 min 44 s, packed manifest 62 398 / 65 536 (`reports/m0-measurements.md`) |
| **M1** | skeleton + state + pause | ✅ `bin/state.py`, `bin/orch_state.py`, `bin/loop_pause.sh`, `bin/install_crontab.sh` + register; 62 tests |
| **M2** | adoption | ✅ `bin/adopt.py` + `bin/gitfacts.py`: 18 issues, 16 PRs, 12 worktrees classified; 26 tests; idempotent |
| **M3** | watch + triage | ✅ `bin/triage.py`: three sources, timestamps vs the last push; 16 new findings on the live repo; 13 tests |
| **M4** | slot + dispatch + ask | ▶ `bin/dispatch.py` (stream verdict, nudge, quota trap) with 10 tests; the slot lifecycle and `ask` wait for a model with credit |
| **M5** | gates | ▶ `bin/gate.py` (9 checks, `unknown` never red) + `bin/budget.py`; the e2e queue node is not written yet |
| **M6** | review + rounds | ▶ `prompts/review.md` written; the node runner waits for M4 |
| **M7** | rebase + squash + publish | ▶ `bin/publish.py` (lease, merge-base squash, body read-back, idempotent) with 25 tests; `bin/rebase.py` pending |
| **M8** | selector | ✅ `bin/select.py`: DAG, budget reservation, `MAX_OPEN_PRS`, `--explain`; 13 tests |
| **M9** | wave + crons + graph runner | ▶ `workflow.json` + `bin/workflow.py` validate/next (12 tests, negative cases included); the wave is pending |

241 tests, 12 suites, `bash bin/test-all.sh` green on 2026-12-01.

## What the state of the art changed in this plan

| principle | where it lands |
|---|---|
| own your context window | each node declares exactly what the agent sees (issue body, area doc, diff, prior verdict); the brief is the whole context |
| unify execution and business state | `state/` is audited against GitHub; every node re-reads |
| contact humans with a tool, not a hope | node `preguntar`: a thread comment + a parked question + a resume when it is answered |
| compact errors | the gate returns the first failing test and 20 lines, not 3 000 |
| small focused agents with different permissions | implementer may push; reviewer may not write; triage may only comment |
| stateless reducer | every node is a function of the state on disk and can run twice |
| no framework | files + idempotent nodes; the durability is the point and an in-memory graph loses it |

## What is deliberately NOT ported from `solidcraft-orch`

Heavy build tokens with sccache, 5 GB artifact GC, `rules-sync` against a 6 800-issue upstream,
claim arbitration between competing agents, the 41 suites. Each answered a problem this repo does
not have: here the worst gate is minutes, the pool is a handful and the maintainer answers.

## What is copied, not redesigned

`workflow-validate` with its negative test, the one-node runner, the crons register, the slot
lock/busy/close lifecycle, `merge-state`, `loop-pause`, and the 31 lessons of its README — each
one becomes a test here instead of a paragraph.
