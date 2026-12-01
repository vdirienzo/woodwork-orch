# M0 — the measurements the design depends on (2026-12-01)

Machine: 12 CPUs, 15 GB RAM (7 free), `/home` 421 GB with 232 GB free. `solidcraft-cli` 0.51.2,
`wasm-tools` 1.263.0, cargo 1.99.1, git 2.53.0, `opencode` v2.4.3, Python 3.14.10.

Measured in a detached worktree of `develop` (`07c2243`), `WOODWORK_TEST_JOBS=2`:

| step | time | what it proves |
|---|---|---|
| `cargo fmt --check` | 0.40 s | the fast gate is free |
| `cargo clippy --all-targets -- -D warnings` | 9.10 s | ditto |
| `cargo test` | 15.50 s, **412 passed** | the unit gate fits in every push |
| `python3 build.py` | **884.16 s = 14 min 44 s**, `PASS` | the e2e gate is a separate, serialized node |
| packed manifest | **62 398 / 65 536** | 3 138 free, not 3 144 |
| `git status` after the build | empty | `build.py` did not dirty the tree at this version |

## What this changes

1. **Fast gate ≈ 25 s** — it can run on every push, and it did: `bin/gate.py` runs exactly these
   four checks plus the budget, the examples canary and the help links.
2. **E2E is 15 minutes**, not "a few minutes": one at a time, and a full sweep of our 9 open PRs is
   **2 h 15 min** of machine time. That is the argument for `E2E_GATE=before-publish` and for not
   re-running it on an unchanged diff.
3. **The budget model is exact.** `bin/budget.py` computes 62 398 from the source manifest, and the
   built `dist/woodwork/plugin.json` is 62 398 bytes. The number in the product repo's notes
   (62 392) is the **source** file, which the app never reads: the real room is **3 138**, not
   3 144. A budget that is 6 bytes optimistic is a budget that fails a pull request at the cap.
4. **`build.py` does not touch `solidcraft-workshop.json`** unless the plugin version moves, so the
   gate's rule (rewritten only with a version bump) holds on this tree.

## Correction to the earlier analysis

The first analysis said "18 GB free on `/`". The worktrees and targets live on `/home`, which has
**232 GB free**. Disk is not a constraint here; the constraint is the 15-minute e2e and the 30 s
plugin limit.

## Concurrency observed during the measurement

Two other `python3 build.py` runs were alive in `.worktrees/fix-259-runner-pitch` and
`.worktrees/fix-299-replay-extras` — another session's work, started before this one. That is why
`SLOTS=1` is the default and why the branch-head protocol in `docs/contracts.md` §7.5 exists: the
orchestrator must not squash a branch somebody else is building on.
