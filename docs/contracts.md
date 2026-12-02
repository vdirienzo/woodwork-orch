# Contracts — the rules every script of this orchestrator obeys

This file is the interface between the scripts. A change here is a change to all of them.
It exists because the other orchestrator (`solidcraft-orch`) learned that a rule that lives in
two scripts (a `jq` here, a loop there) stops being a rule and becomes a rumour.

This is the short, normative version for v2. The detail — every field, every signal, node and
edge, the evaluation and the runner — is in `docs/loop-v2.md` (v2.3 final). Where the two differ,
`docs/loop-v2.md` is right, and this file is fixed.

## 1. Layout

```
bin/          the scripts (python3 for logic, bash only for thin entry points)
docs/         the design, these contracts, the known limits, the v2 spec (loop-v2.md)
prompts/      the agents' prompts (fix.md, implement.md, review.md)
briefs/work/  one brief per item and round: what an agent reads (generated, git-ignored)
reports/      the project's reports; reports/work/<key>/ the agents' and humans' per-visit
              reports (generated, git-ignored)
tests/        fixtures + unit and integration tests. NO test touches the network or the real repo
workflow.json the graph: signals, nodes, edges, lanes (v2)
state/        the runtime state, one file per concept (git-ignored):
  policy.json issues.json prs.json snapshot.json queue.json answers.json
  marks.json      what each observer consumed (watermarks)
  selection.json  select's pick and the inputs it came from
  attempts.json   failed runs per (node, subject)
  backoff.json    the github, provider and node backoffs
  budget.json     the manifest budget (base tip, per-item deltas)
  work/<key>.json one work item: pr-<n>, issue-<n>, branch-<slug>
  slots/<n>.json  one agent lease
  results/<lease>.json  a pending agent or manual result
  archive/<group>/…     what was moved out, never deleted (results, v1 slots)
  .journal.json   a multi-op transaction in flight (replayed by the next writer)
state.json    the artifact: state/ merged, rebuilt after every write (git-ignored)
history.jsonl append-only action log (git-ignored)
locks/        state.lock, lane-<lane>.lock, decide.lock, cron-<job>.lock, heavy-build,
              git-fetch.lock, loop-pause.lock, and the pause marker loop-paused (git-ignored)
gates/        gates/<key>/<sha>/{fast,e2e}.json: one verdict file per item and sha (git-ignored)
targets/      CARGO_TARGET_DIR caches: slot-<n> for agents, lane-<lane> for scripts (git-ignored)
logs/         runner, node, agent and cron logs (git-ignored)
```

The repo holds **code**; a machine's state never enters it (`.gitignore` is authoritative).

## 2. Environment (all paths come from a variable WITH a default)

| variable | default | what it is |
|---|---|---|
| `ORCH_DIR` | `$HOME/Projects/woodwork-orch` | this repo, and the state's root |
| `WOODWORK_REPO` | `$HOME/Projects/solidcraft-woodwork` | the product checkout (never written by the crons except through git in a worktree) |
| `WT_DIR` | `$WOODWORK_REPO/.worktrees` | the worktrees |
| `LOOP_DIR` | `$ORCH_DIR` | kept for parity with the other orchestrator |
| `UPSTREAM_REPO` | `TomasDJo/solidcraft-woodwork` | `owner/name` of the upstream |
| `UPSTREAM_REMOTE` | `origin` | its git remote in `WOODWORK_REPO`; the git base ref is `$UPSTREAM_REMOTE/$BASE_BRANCH`, fetched first |
| `FORK_REPO` | `vdirienzo/solidcraft-woodwork` | `owner/name` of the fork (every push goes here; its owner is the fork owner) |
| `FORK_REMOTE` | `fork` | the git remote name of the fork |
| `BASE_BRANCH` | `develop` | the GitHub base of every pull request |
| `GH_BIN` | `gh` | the GitHub CLI. A test points it at a stub OUTSIDE the PATH |
| `AGENT_BIN` | `opencode` | the agent CLI |
| `ORCH_WRAPPER` | *set by the lane wrappers* | a tick without it decides on the recorded policy and never rewrites it |

The timing knobs — fetch timeout, lane budgets and steps, lease TTL/bind/heartbeat, reap grace,
backoff, retry delay, stuck hours — have their defaults in `bin/paths.sh` and are listed in
`docs/loop-v2.md` §7.6.

`grep -rn '/home/user' bin/ | grep -v ':-/home/user'` must be empty: only a default may carry an
absolute path.

## 3. Policy (`config.env`, never committed; `config.env.example` is the template)

The runner records the effective policy in `state/policy.json` at each wrapped tick
(`rules.policy_from_env`).
- A value that is not a number keeps its default.
- A number below its minimum, or an enum value nobody defined, is recorded **as written**, so the
  loop never acts on a guess.
- All three raise one policy question (`rules.policy_problems`).

| key | default | meaning |
|---|---|---|
| `SLOTS` | `1` | **agent leases that may run at once** |
| `MANUAL_SLOTS` | `1` | open manual tasks of agent nodes at once, bounded apart from `SLOTS` |
| `MAX_OPEN_PRS` | `6` | no new issue when `open_ours >= MAX_OPEN_PRS`: the loop works the open ones |
| `MANIFEST_CAP` | `65536` | the packed manifest cap, in bytes |
| `E2E_GATE` | `before-publish` | `before-publish`: the e2e before **every push the maintainer sees**, fix rounds included; `every-push`: also before a push to a draft; `geometry-only`: only when the diff touches `E2E_GEOMETRY_PATHS`; anything else is unknown and routes nothing |
| `E2E_GEOMETRY_PATHS` | `src/*,plugin.json,tests/*,build.py,examples/*` | fnmatch globs for `geometry-only` |
| `E2E_TEST_JOBS` | `2` | `WOODWORK_TEST_JOBS` of the e2e |
| `CLAIM_MODE` | `draft-pr` | `draft-pr` (visible, survives the machine) \| `local` |
| `MODEL_IMPLEMENT` / `MODEL_REVIEW` / `MODEL_TRIAGE` / `MODEL_FIX` | *unset* | `provider/model`. Unset, or the literal `manual`, makes that agent node **manual**: a human task. `MODEL_FIX` defaults to `MODEL_IMPLEMENT`, but `MODEL_FIX=manual` stays manual |
| `PROVIDER_MANUAL_AFTER` | `3` | consecutive provider failures before an agent node goes manual |
| `DISPATCH_NUDGES` | `2` | nudge turns after the first one |
| `AGENT_TURN_TIMEOUT_S` | `3600` | one agent turn |
| `ROUND_TASKS_MAX` / `ROUNDS_MAX` | `8` / `6` | tasks per fix round / rounds per item before escalating |
| `CLAIM_IDLE_DAYS` | `14` | the draft-PR idle rule (§8) |
| `SNAPSHOT_MAX_AGE_MIN` / `TRIAGE_MAX_AGE_MIN` | `15` / `60` | a snapshot is stale / too old to triage |
| `STALL_AFTER_S` | `1800` | an item without progress at one visit this long escalates once |
| `BACKOFF_BASE_S` | `60` | full-jitter backoff base (cap `BACKOFF_CAP_S` 3600) |
| `MAX_TURNS` | `40` | unused in v2 (`DISPATCH_NUDGES` replaced it); still recorded |

A repo that pins a model breaks on a machine whose provider differs: the policy lives in
`config.env`, never in code. `implement` and `review` are manual by design (D3), whatever the
models.

## 4. Exit codes — `6` is not `1`

| code | meaning |
|---|---|
| `0` | the thing was done and verified |
| `1` | a real, actionable failure |
| `2` | usage |
| `6` | **could not check** (GitHub unreadable, gate cut short, no verdict for this tree, the state could not be read, a lock not obtained in time) |

A check that could not run is **never** reported as a red and **never** as a green. Every script
that receives `6` from a child propagates it. Two v2 cases:
- `workflow.py --next [--json]` exits 0 when it evaluated, even with nothing eligible (`node:
  null`, with every skip's reason), 1 for an invalid graph, 2 for usage, 6 when the state cannot
  be read.
- `lease.py signal` exits 6 when a slot it should signal cannot be read, and 1 when a signal was
  refused, so a pause or a resume that did not land is never reported as done. A `v1-legacy`
  lease is skipped and reported, never a refusal (exit 0).

## 5. The state — one file per concept

Every write goes through `bin/state.py`. It writes atomically, rebuilds `state.json`, appends one
line per write to `history.jsonl`, and offers crash-atomic multi-file transactions (a journal
replayed by the next writer). The rules every caller relies on (`docs/loop-v2.md` §2):
- one exclusive lock for writers and a shared lock for readers;
- **no subprocess, network or sleep while the lock is held**;
- a nested transaction is a savepoint;
- results are write-once;
- a corrupt concept never wedges a commit;
- every reader turns an `OSError` into exit 6.

The shapes are in `docs/loop-v2.md` §1.3. In short:

- **work/<key>** — one unit of work, keyed `pr-<n>` / `issue-<n>` / `branch-<slug>`. A key never
  changes. One open item per branch and per PR. Its fields:
  - the facts: branch, worktree, head and tree, dirty, on_branch, fork_head;
  - the loop's position: node, visit, rondas, next, parked;
  - the open fix round: tasks, from_head, from_fork, from_tree, outcomes, replies;
  - the verdicts per tree, the publication, and `closed`;
  - `fork_expect`: the fork head the loop vouches for.
- **slots/<n>** — an **agent lease**, never an issue's slot:
  - its state is `free | leased | draining`;
  - the holder is {subject, node, visit, lane, kind};
  - the identity is pid + start time + boot id; it also has a heartbeat, a TTL and a deadline;
  - `bin/lease.py` is its only writer;
  - a `v1-legacy` lease, migrated from a live v1 slot, is never signalled (`signal` skips it and
    says so, exit 0) and ends only when that process does, or on a reboot.
- **results/<lease>** — what an agent run (`agent_run.py`) or a human (`work.py record`) produced
  for one visit. It is applied once by the runner, then archived.
- **queue** — tasks:
  - `coderabbit` and `maintainer` findings (with `source` ∈ inline, review, conversation; `stale`;
    `legacy`), `manual` tasks for a human, and `question` tasks;
  - a `legacy` finding (from before the first v2 triage) never enters a round until
    `task.py promote`;
  - maintainer findings never do (Q2).
- **marks** — the versions of the inputs each observer consumed (watermarks). "Stale" is
  inequality with `state.version_of`, never clock order and never a parse of the version string.
- **answers** — one record per question an `ask` raised, answered with `work.py answer`.
- **issues**, **prs**, **selection**, **attempts**, **backoff**, **budget**, **policy** — §1.3 of
  the spec.

**`SLOTS` bounds agent leases, not items in flight.** An item waiting on a reviewer holds no lease.

## 6. The snapshot (`bin/snapshot.py` → `state/snapshot.json`)

One read of GitHub, reused by every node for `SNAPSHOT_MAX_AGE_MIN` (default 15) minutes:
- A truncated listing is **blind, not empty**: it is never written, it is reported, and the exit
  is `6`.
- Bodies are kept verbatim and carry a `sha256`.
- `fetched_at` is UTC ISO-8601.
- `pr_comments[]` keep GitHub's `in_reply_to_id`, so a thread reply can be told from a finding.

Its version is `fetched:<fetched_at>+<16 hex of the sha256 of its bytes>`: two reads within one
second are two versions.

The fields added while building it, each because a consumer needed it: `prs[].pushed_at`,
`prs[].body`/`body_sha256`, `issue_comments["<pr>"]`, `pr_comments[].original_line`,
`body_truncated`, and `mergeable` (`null` until GitHub computes it, and never read as `true`).

## 7. Truth and idempotency

1. **GitHub is the truth; `state/` is a cache.** Every node re-reads what it acts on.
2. **Publish is idempotent by head branch, through REST.** `gh api -X GET repos/{upstream}/pulls
   -f head={owner}:{branch} -f state=open` keeps the rows whose `head.ref` and
   `head.repo.owner.login` match; more than one is `6`. A crash between `gh pr create` and the
   state write never produces a second PR (`"already exists"` → look it up).
3. **A verdict is per tree.** It is recorded with its sha, but it holds for any commit with the same
   tree; a verdict for another tree is `unknown`, never green. The squash keeps the tree, so a crash
   between the squash and the push does not re-gate.
4. **`dist/` is stale by nature.** Any manifest measurement rebuilds first.
5. **A branch someone else moved is never overwritten.** A push uses `--force-with-lease=<branch>:
   <fork_expect>`, where `fork_expect` is the head the loop vouches for. It is set by:
   - adopt, while it is null and only when the worktree's head is that fork head;
   - publish, after each push;
   - an accepted implement push;
   - `work.py vouch`, a human, and never while a round is open.

   It is **never** set from an observation, by an advance or by take. take re-checks, in its own
   transaction, that the head, the fork head and `fork_expect` are equal, and takes nothing
   otherwise. `publish.py --update` refuses to run
   without `--expect-remote` (exit 2). A fork that moved stops rebase and take (`fork_unmoved`) and
   escalates with the recovery — sync the worktree, `work.py vouch`, `work.py resume`.
6. **Two modes, one entry point.** `bin/publish.py --first` opens or readies the pull request
   (idempotent by head, body validated first). `--update` squashes and pushes a fix round **under
   an existing one**, and never opens a second pull request for the same head.

## 8. Claims

- **Only an issue labelled `accepted` can be claimed.** The upstream contract (`AGENTS.md`,
  `CONTRIBUTING.md`, `woodwork-contributing/SKILL.md`; #353/#389) leaves the decision to the
  maintainer: `select` and `adopt` classify an unaccepted issue `needs-triage`, never `free`, and
  `work.py claim --check` (and therefore the normal `claim`) refuses it with exit 1. `--no-check`
  keeps its documented bypass; a `--pr P` takeover of an accepted issue is unchanged.
- `CLAIM_MODE=draft-pr`: the claim is a **draft PR** whose body carries `Closes #N`, which is what
  Woodwork's own claim bot reads (`scripts/claim/claim.js`). The human runs `work.py claim --check`
  **before** opening it, and records it afterwards with `work.py claim … --pr P` (P is excluded
  from the check). The PR is made ready only by the publish node, after the review and the gates.
- A claim lapses in the bot after 72 h without a pull request. Our draft **is** the pull request,
  so the **14-day idle rule** applies instead: the graph's `draft_idle` signal sends the item to
  `ask` after `CLAIM_IDLE_DAYS` without activity. A human answers (re-touch or abandon); the claim
  is never kept silently.
- The label `in progress` is **not** a claim: it lags. The claim is decided from PRs and branches.

## 9. Publishing is irreversible

`vdirienzo` has pull-only permission upstream: an issue can be created and commented, **never
edited**. So:

1. The body is validated against the repository's own `pr-checks.yml` **before** the PR exists:
   - one line matching `(closes|fixes|part of|refs) #N` or `^No issue: .+`;
   - when the diff touches `src/` or `plugin.json`, also `![`, `<img`, or a line starting with
     `No picture: `.
2. `gh pr create --body-file <file>` (never `--body @file`, which stores the literal `@path`).
3. `gh api -X PATCH` to edit a body later; `gh pr edit` fails on this repo (GraphQL deprecation).
4. The body is read back after the call and compared, modulo line endings and outer whitespace.
   A first publication that finds a ready PR with another body stops with `1` and patches nothing.

## 10. Nodes and the graph (v2)

`workflow.json` (version 2) declares:
- the **signals**: every one with what it reads and who writes those fields;
- the **nodes**: kind, effect, lane, preconditions, `hecho_si`, retries and resources, each held
  to the node-contract table of `docs/loop-v2.md` §5.9;
- the **edges**: each with an id, E1–E37.

It is JSON, not YAML: stdlib only, and the validator cannot disagree with the reader about what a
line means. `bin/workflow.py --validate` proves the graph (17 checks, each with a negative test).
`--next --json` decides, for one lane, the next action — run, spawn, manual, advance, escalate or
nothing — for one subject, with every skip's reason.

`bin/runner.py` executes the decisions in three lanes, each its own cron job, wrapper and lock:
- **observe**: snapshot, adopt, triage, select;
- **work**: claim and the item nodes;
- **heavy**: the e2e, one at a time.

It also reaps expired leases, consumes results, and turns failures into retries (exit 1),
backoffs (exit 6) or one question for a human. While `locks/loop-paused` exists, only nodes that
observe run, whatever their label. The agent's loop stays a loop; the orchestrator's flow is this
graph.
