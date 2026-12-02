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

`SLOTS=1` by default: **one agent lease at a time**, but many items *waiting* (PR open, waiting on
a reviewer or the maintainer). A lease is held by an agent run, never by an issue, and
`MANUAL_SLOTS=1` bounds the human tasks of agent nodes apart from it. Both are policy knobs. An
agent's `CARGO_TARGET_DIR` is its lease's `targets/slot-<n>`, a script's is its lane's
`targets/lane-<lane>`, so raising `SLOTS` later needs no code.

v2 (`docs/loop-v2.md`) replaced the v1 wave with **three lanes**, each its own cron job, wrapper
and lock:
- **observe** — snapshot, adopt, triage, select;
- **work** — claim and every item node;
- **heavy** — the e2e, one at a time.

Every unit of work — an open PR of ours, a claimed issue — is a work record, `state/work/<key>.json`.
`bin/runner.py` drives that record through the graph declared in `workflow.json`.

Gate: **fast gate on every push**:
- `cargo fmt --check`, `clippy -D warnings`, `cargo test`;
- the packed manifest ≤ `MANIFEST_CAP`;
- `git diff develop -- examples/` empty, and the generated files untouched;
- the `x-solidcraft-help` anchors resolve, and the `docs/usage.md` rule.

And **the full `python3 build.py` before every push the maintainer sees**, fix rounds included
(`E2E_GATE=before-publish`). It runs in the heavy lane, serialized, because the plugin has a 30 s
limit per run. A verdict holds for a tree, not a sha.

## Milestones

| # | milestone | acceptance |
|---|---|---|
| **M0** | measure | ✅ 2026-12-01: fast gate 25 s, e2e 14 min 44 s, packed manifest 62 398 / 65 536 (`reports/m0-measurements.md`) |
| **M1** | skeleton + state + pause | ✅ `bin/state.py`, `bin/orch_state.py`, `bin/loop_pause.sh`, `bin/install_crontab.sh` + register; 62 tests |
| **M2** | adoption | ✅ `bin/adopt.py` + `bin/gitfacts.py`: 18 issues, 16 PRs, 12 worktrees classified; 26 tests; idempotent |
| **M3** | watch + triage | ✅ `bin/triage.py`: three sources, timestamps vs the last push; 16 new findings on the live repo; 13 tests |
| **M4** | leases + dispatch + ask | ✅ v2: `bin/lease.py` (identity by pid + start time + boot, pidfd signals, reaper, thaw), `bin/agent_run.py` (the detached wrapper), `bin/dispatch.py`; `ask` is a human's question (`work.py answer`). A real agent run still waits for a model with credit (docs/known-limits.md) |
| **M5** | gates | ✅ v2: `bin/gate.py` (verdict per tree, dirty → unknown), `bin/gate_e2e.py` in the heavy lane, `bin/budget.py` against the merge-base |
| **M6** | review + rounds | ✅ v2: the fix-round lane (take → brief → fix → gate → [e2e] → publish --update → reply → done); `review` and `implement` are human work by design (D3) |
| **M7** | rebase + squash + publish | ✅ v2: `bin/publish.py --first/--update` (the fork lease `fork_expect`, compare-and-swap squash, REST lookup, body read-back); `rebase` is a human step (D3) |
| **M8** | selector | ✅ `bin/select.py`: DAG, budget reservation, `MAX_OPEN_PRS`, `--explain`; it writes `selection.json` with its inputs (v2) |
| **M9** | lanes + crons + graph runner | ✅ v2: the wave is gone; `workflow.json` v2 (21 nodes, 41 edges, 54 signals, 17 validator checks), `bin/workflow.py` (decide, `--next --json`), `bin/runner.py` (three lanes) |
| **M10** | loop v2 | ✅ 2026-12-01: every finding of `reports/loop-graph-audit.md` closed with a test (`docs/loop-v2.md` §9), three QA rounds, the activation runbook in `reports/loop-v2-report.md` |

1521 tests, 30 suites, `bash bin/test-all.sh` green on 2026-12-02 (v2.3 final, at the code freeze).

## What the state of the art changed in this plan

| principle | where it lands |
|---|---|
| own your context window | each node declares exactly what the agent sees (issue body, area doc, diff, prior verdict); the brief is the whole context |
| unify execution and business state | `state/` is audited against GitHub; every node re-reads |
| contact humans with a tool, not a hope | node `ask`, the manual tasks and the question tasks: a parked item, the exact command to run, and a resume when it is answered (`bin/work.py`) |
| compact errors | the gate returns the first failing test and 20 lines, not 3 000 |
| small focused agents with different permissions | implementer may push; reviewer may not write; triage may only comment |
| stateless reducer | every node is a function of the state on disk and can run twice |
| no framework | files + idempotent nodes; the durability is the point and an in-memory graph loses it |

## What is deliberately NOT ported from `solidcraft-orch`

Heavy build tokens with sccache, 5 GB artifact GC, `rules-sync` against a 6 800-issue upstream,
claim arbitration between competing agents, the 41 suites. Each answered a problem this repo does
not have: here the worst gate is minutes, the pool is a handful and the maintainer answers.

## What is copied, not redesigned

`workflow-validate` with its negative test, the one-node runner (here: one decision per View,
three lanes), the crons register, the lease lifecycle (v1's slot lock/busy/close, made race-free),
`merge-state`, `loop-pause`, and the 31 lessons of its README — each one becomes a test here instead
of a paragraph.
