# The first real run: loop v2, driven by a human

This is the operator's log of the first time loop v2 was activated and driven on this machine
(2026-12-02, issue #392). The specification is `docs/loop-v2.md`; this page records what the
operator had to learn, the exact commands, and the traps. Update it as the run advances: it is the
evidence the report's "no real agent run yet" risk asked for.

Status: **paused** (2026-12-02T22:53Z, `locks/loop-paused`, mode stop) after validating every
lane. Issue #392 is [PR #395](https://github.com/TomasDJo/solidcraft-woodwork/pull/395), which
went through the first automatic fix round (3 CodeRabbit findings, a real `opencode run`) and is
waiting. #379 merged upstream and the loop closed it. #356, #368, #377, #383 and #384 were
rebased, gated, e2e green and pushed; #382 is rebased and gated/e2e green but its publish-update
was deliberately not run before the pause. New #399 and #400 are `needs-triage` (no `accepted`),
so there is nothing the gate lets start. Resume with `bash bin/loop_pause.sh resume`.

## What was done, in order

1. **Backup, then activate.** `bash bin/loop_pause.sh pause` was skipped (no crontab block was
   installed), but the state was copied first:
   `cp -a state state.json history.jsonl deps.json workflow.json ~/woodwork-orch-backup-<stamp>/`.
2. **Preflight and suite.** `bash bin/preflight.sh` → `VERDICT: OK`.
   `bash bin/test-all.sh` → `VERDICT: GREEN (30 suites)`.
3. **One observe tick by hand.** `bash bin/watch.sh`:
   - `snapshot` read GitHub (fresh `state/snapshot.json`);
   - `adopt` migrated the 12 v1 slot files: they are archived under `state/archive/slots-v1/`,
     11 work items were made at `waiting`, and 2 were closed because their issues are closed
     (#346, #359);
   - `triage` marked the findings from before the cut-off `legacy` (77 tasks);
   - `select` wrote `state/selection.json`.
4. **Policy change, said out loud.** `select` refused a new issue because 11 of our PRs were open
   and `MAX_OPEN_PRS=6`. The maintainer asked for an unassigned issue anyway, so `config.env` now
   has `MAX_OPEN_PRS=12` (git-ignored, one line, documented there). The next observe tick picked
   **#392** ("the cheapest free issue (0 bytes); the room is unknown").
5. **One work tick.** `bash bin/pipeline.sh` created the `claim` manual task. `claim` is
   `"modo": "manual"` in `workflow.json` (D3): the loop never opens a PR under a human's name.
6. **The claim, by hand** (see below): branch, worktree, empty claim commit, push to `fork`,
   draft PR, `work.py claim … --pr 395`.
7. **`implement` delegated to a subagent.** `implement` and `review` are manual by design, so the
   orchestrator delegates them and records the result. The loop still owns the item, the gates,
   the e2e and the publish.

## Two things the code says that are easy to get wrong

- **`implement` and `review` do not become automatic when `MODEL_*` is set.** Both carry
  `"modo": "manual"` in `workflow.json` (D3). Only `fix` (the fix-round lane on an open PR) can
  run by itself with `MODEL_FIX`; for a new issue `MODEL_IMPLEMENT`/`MODEL_REVIEW` only satisfy the
  node's `requiere` list. The intended path is: the graph parks the item on a manual task
  (`man-implement-…`, `man-review-…`), a human or a delegated subagent does the work, and
  `bin/work.py record` accepts it. **Delegating to subagents is exactly this**, and it is the
  pattern to use.
- **Run the lane wrappers, not `runner.py` directly.** `bin/watch.sh`, `bin/pipeline.sh` and
  `bin/gate_e2e_queue.sh` set `ORCH_WRAPPER`, and only then does the runner record the policy it
  reads from `config.env` (RN-8). `python3 bin/runner.py --lane work` typed by hand uses the
  recorded policy and writes none, so a changed `MAX_OPEN_PRS` or `MODEL_*` will not take effect.

## The claim, exactly

```bash
# 1. the fresh read, before anything is visible
python3 bin/work.py claim --check --issue 392

# 2. branch and worktree, from the fetched upstream, never from the local develop
cd ~/Projects/solidcraft-woodwork
git fetch origin --prune
git worktree add .worktrees/fix-392-cutlist-mesh-budget -b fix/392-cutlist-mesh-budget origin/develop

# 3. a commit is needed: GitHub will not open a PR for a branch with no commits.
#    It may be empty, and its subject becomes the squash message (publish uses the oldest
#    subject when no --message is passed), so name it like the final change.
cd .worktrees/fix-392-cutlist-mesh-budget
git commit --allow-empty -m "Cut list: a board with too many holes is listed at its box (#392)"
git push -u fork fix/392-cutlist-mesh-budget

# 4. the draft PR: body carries "Closes #392"
gh pr create --repo TomasDJo/solidcraft-woodwork --base develop \
  --head vdirienzo:fix/392-cutlist-mesh-budget --draft \
  --title "Cut list: a board with hundreds of holes stops the cut list (mesh over the plugin budget)" \
  --body "Closes #392"

# 5. record it (the loop closes the claim task and consumes the selection)
cd ~/Projects/woodwork-orch
python3 bin/work.py claim --issue 392 --branch fix/392-cutlist-mesh-budget \
  --worktree ~/Projects/solidcraft-woodwork/.worktrees/fix-392-cutlist-mesh-budget --pr 395
```

Traps seen:

- **Renaming the empty claim commit** takes `git commit --amend --allow-empty -m …`; a plain
  `--amend` says "No changes". A rewrite of a branch already on the fork needs a lease, and the
  lease names the **remote ref**, not the remote-tracking one:
  `git push --force-with-lease=fix/392-…:<old-sha> fork fix/392-…`.
- The claim's draft PR body only needs `Closes #N` while the diff is empty. Once the diff touches
  `src/` or `plugin.json`, `pr-checks.yml` demands a picture marker: two images, or one image plus
  `No before: …`, or a line `No picture: <reason>`. `publish` validates the body before it mutates
  anything, so the implementer writes `reports/work/<key>/pr-body.md` in that shape.
- `git worktree add` from `origin/develop`, not the local `develop`: on this machine the local
  branch was 23 commits behind.

## Delegating `implement` and `review`

- **implement**: a subagent reads `briefs/work/<key>/implement.md` (the issue body verbatim) and
  `prompts/implement.md`. It works only in the item's worktree, follows TDD, runs
  `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `cargo test --quiet` and
  `python3 build.py <case>` for the touched cases (never the bare full build: that is the heavy
  lane), makes **one** commit, pushes with `git push -u fork <branch>`, writes
  `reports/work/<key>/r0-implement.md` and `reports/work/<key>/pr-body.md`. It must not open,
  edit or ready a PR, and must leave the worktree clean.
- Then `python3 bin/work.py record <key> implement --status DONE`.
- **review**: a second, independent subagent reads the brief, the report and the diff, follows
  `prompts/review.md`, runs what it needs to check a claim, writes
  `reports/work/<key>/r0-review.md`, and returns `VERDICT: spec … quality …`.
  Then `python3 bin/work.py record <key> review --status DONE --verdict green|red`.
- After that the loop does the rest: work tick → `gate`; heavy tick → `gate-e2e`; publish.

## When something is "nothing eligible"

`python3 bin/workflow.py --next --lane work` prints one line per subject and says why, which is
usually enough: `parked: manual:implement`, `waiting for manual task …`, or the edge that does not
hold. Then `python3 bin/work.py show <key>` for the item, `python3 bin/task.py list --new` for new
tasks, and `bash bin/report.sh` for the whole picture.

## How #392 ended

The full new-issue lane ran: `select` → `claim` (manual) → `brief` → `implement` (subagent) →
`review` (a second subagent) → `gate` → `gate-e2e` → `publish`. The first review was red
(1 Critical, 2 Important); the implementer fixed them in a new commit; the second review approved
the quality and left the spec red only because the issue asks for a behaviour no current host can
deliver.

- Fast gate green on `71dcfe9` in 18 s; e2e green on the same tree in 13 m 26 s; `publish`
  squashed to one commit (`72f718a`), pushed it under the fork lease, patched the body from
  `reports/work/issue-392/pr-body.md` and readied the draft.
- The PR is open and `MERGEABLE`, `BLOCKED` on the maintainer's CI approval: a fork PR gets no
  checks until he approves the workflow run (`docs/known-limits.md`).
- The issue asked for a box fallback when `model.mesh` is refused. On **0.51.2 and 0.53.0** the
  app discards the whole run on a refused command (`docs/dev/plugin-platform.md:104`), so
  behaviours 2–3 cannot be delivered on any current host. The product docs and the PR body say
  so; the fallback code is kept, unit-tested, for a host that returns the refusal. The body says
  `Part of #392`, not `Closes`, so the issue stays open for the maintainer to amend (drop 2–3, or
  replace the catch with a pre-emptive cutoff).
- The item is at `waiting`. The fix-round lane (CodeRabbit finding → fix → gate → publish) is the
  part not exercised here; run the observe tick to triage findings when they arrive.

Two operator lessons:

- **`publish` does not patch the title of an existing draft.** Set the final title by hand
  (`gh api -X PATCH repos/<upstream>/pulls/<n> -f title=...`) before the publish tick. The body
  *is* patched by publish from `reports/work/<key>/pr-body.md`.
- **A red review whose only remaining finding is a platform/spec limit is not a reason to loop.**
  Record it, then `python3 bin/work.py move <key> --node gate --why …` — a human override — and
  let the gates and the maintainer decide. The graph's red edge would otherwise send it back to
  `brief` for a fix that cannot exist.

## The rebase lane, and two traps

- PR #379 was rebased onto `origin/develop` (one conflict in `.github/workflows/build.yml`:
  develop's sharded `e2e` job and the CLI composite action kept, the PR's plugin-test step kept;
  its duplicate full `build.py` step dropped), fast gate green, then the e2e came back **red**:
  5 of 234, all `test_base`/`test_match` "keeps the expression" tests that the PR does not touch.
- The 5 passed alone (5/5, 25 s). The e2e had run **while another subagent ran the full
  `bin/test-all.sh`**: the heavy token serializes `gate-e2e`, not every heavy suite on the
  machine. A red e2e under load is not evidence. Re-measure on a quiet machine:
  `python3 bin/gate_e2e.py --worktree <wt> --item <key> --expect-sha <sha> --target-dir targets/lane-heavy --jobs 2`
  → `PASS`, 754 s. Then the work tick saw `e2e_green` and E27 routed `gate-e2e →
  publish-update`; the rebased head was pushed and the item returned to `waiting`.
- **Graph gap.** A *published* PR with a red e2e and no open round has no edge out of
  `gate-e2e` (E25 needs `round_open`; E25c needs `not pr_published`). A green re-measure
  unblocks it; a genuinely red e2e leaves the item stuck, and the operator has to open a
  question by hand (`bin/work.py`) or the graph needs an edge. Do not force a verdict: re-measure.

## The first automatic fix round (PR #395), and a merge

- PR #379 (the one rebased earlier) was **merged upstream** (`52d1567`) while the loop ran; the
  next snapshot saw it and the `close` node closed `pr-379` — no human.
- CodeRabbit posted 3 findings on #395 (two inline, one review). `triage` queued them, the item
  took round 1 (`take → brief`), and the runner spawned the **first real agent run** with
  `MODEL_FIX` (`opencode run -m opencode-go/deepseek-v4.1-flash`, `prompts/fix.md`,
  `briefs/work/issue-392/r1-fix.md`). The lease was `L…-issue-392-fix-…` on slot 1.
- The agent fixed all three (2 commits), the gate was green, the e2e first came back red on
  `test_rails.test_drawer_inside_on_rails` with a **guest-time deadline** ("it used all 0.25 s of
  guest time"), a flake, not a fix regression (the rails test does not touch the cut list); the
  re-measure on a quiet machine was `PASS`. `publish-update` pushed the squashed fix (`e38d6b2`),
  the `reply` node answered the three threads, and the item returned to `waiting`.
- **Lessons.** The e2e is now ~20–22 min (235 tests, 2 jobs) and a single guest-time failure is
  not a fix round's fault: re-measure before asking the agent for more work. The auto fix lane
  works; the only human step was reading the result and running the ticks.

## Next after this run

- **#380 — not queued: taken.** TomasDJo is assigned, the issue carries `in progress` and
  `accepted`, and his draft PR #396 (`feat/380-torsion-box`) holds it. Do not touch it.
- **#385 and #386 — not free: they wait for `accepted`.** Both carry `enhancement, needs-triage`
  and **no `accepted` label**. The upstream contract (#353/#389; `AGENTS.md`,
  `CONTRIBUTING.md`, `woodwork-contributing/SKILL.md`) says only an accepted issue can be
  claimed, and a PR for an unaccepted issue fails `pr-checks.yml`. `select` and `adopt` now
  classify them `needs-triage`, and `work.py claim` (including `--check`) refuses them until the
  maintainer adds `accepted`. Do not raise the cap or queue them first: the maintainer decides.

The loop has no separate issue backlog: `select` writes one pick, `claim` consumes it, and the
next pick can only name another free issue while `open_ours < MAX_OPEN_PRS`. With #392 published
the count is 12; #385 and #386 still wait for the maintainer's `accepted` label before either can
start.

## The suite: always through `bin/test-all.sh`

It sets a temporary `ORCH_DIR` per suite. Running `python3 -m pytest` directly fails 24
integration tests with `ORCH_DIR must be a temporary directory (bin/test-all.sh sets one)`: the
tests are not broken, the invocation is.
