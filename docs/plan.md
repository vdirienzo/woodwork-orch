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
| **M0** | measure | the real duration of `cargo test` and `build.py`; the packed manifest built on `develop`; one `opencode run` leaves a commit; push to the fork works |
| **M1** | skeleton + state + pause | `orch_state.py` prints the same truth as `gh` for 18 issues / 15 PRs; `loop-pause.sh pause` stops the wave |
| **M2** | adoption | every worktree, branch and PR of the fork is classified; `#259` and `#299` are "branch, no PR"; nothing is duplicated |
| **M3** | watch + triage | CodeRabbit's three sources are read, timestamped against the last push; maintainer comments become queued tasks; reproduces the 2026-12-01 triage with zero findings lost |
| **M4** | slot + dispatch + ask | one issue reaches a pushed commit; a question is parked and resumed when answered |
| **M5** | gates | a real red, an `unknown` that is not a red, the manifest measured after a rebuild |
| **M6** | review + rounds | a diff with a known bug gets `❌` and climbs to `✅` with the fix; max 5 rounds |
| **M7** | rebase + squash + publish | the two known traps are automated; the PR body passes `pr-checks` before it exists; the tree equals the reviewed sha |
| **M8** | selector | DAG, file collisions with every open PR, manifest reservation, `MAX_OPEN_PRS`; `--explain` correct on four real scenarios |
| **M9** | wave + crons + graph runner | `workflow.py --validate` **fails** on a broken graph; the crons are in the register and the register matches the graph |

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
