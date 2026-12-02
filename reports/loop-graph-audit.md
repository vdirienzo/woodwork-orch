# Loop and graph audit — the findings register

Audited at `c6ce49f` on 2026-12-01. This file is the **source of truth** for the v2 work: every finding
has an ID, and every change and every test points back to one. A finding is closed only when a test
proves the new behaviour (and, for a finding marked **[R]**, when that test also reproduces the
original defect against the old code).

How the defects were reproduced (no network, no real state touched): a copy of the repo with
`ORCH_DIR` pointing at it (`/tmp/ww-audit/orch`), a synthetic git repo with an `origin` whose
`develop` is ahead of the local `develop` plus a bare `fork` (`/tmp/ww-audit/git`), and a `gh` stub
that logs its argv and answers `[]` to `pr list`. The suite was green before (255 tests, 13 suites).

## P0 — wrong today, or irreversible, or the loop cannot run

| ID | where | defect | required behaviour |
|---|---|---|---|
| F01 **[R]** | `bin/publish.py:113,140,173,220,254` | `--base` (default `develop`) is used as the **git ref** (is-ancestor, diff, merge-base) and as the **GitHub base**. In git it resolves to the LOCAL `develop`, 14 commits behind `origin/develop` on this machine; nothing in `bin/` runs `git fetch`. Sandbox: `would_squash: 6` (4 upstream + 2 ours), upstream files listed as ours. | Two notions: the GitHub base name (`develop`) and the git base ref (`<upstream remote>/<base>`), fetched first; a fetch failure is `6`. Create mode refuses a branch behind the base (rebase first); `--update` accepts a branch behind it (the squash on the branch's OWN merge-base is safe; the deletions lesson was a `reset --soft` onto a newer base) and reports `behind`. |
| F02 | `bin/publish.py:117-126` | `gh pr list --head owner:branch`: gh 2.63.2 sends `--head` as GraphQL `headRefName`, which is the bare branch name, so the lookup never matches; idempotency by head (contracts §7.2) is dead code against the real GitHub. | REST: `gh api -X GET repos/{upstream}/pulls -f head={owner}:{branch} -f state=open`, then keep rows whose `head.ref == branch` and `head.repo.owner.login == owner`; more than one is `6`. Return number and head sha. |
| F03 **[R]** | `bin/publish.py:153,206` | `--update` with no open PR found falls through to the CREATE path: in the sandbox it opened PR #99. Against GitHub with the PR open (F02): squash + force-push, then `gh pr create` fails as a duplicate → exit 1 AFTER the push; the retry is `6`. | `--update` and no open PR → `6` before any squash or push. |
| F04 | `bin/publish.py:211` | The body is validated after the push. | Validate (create mode) before any mutation. |
| F05 | `bin/publish.py:158-170` | Crash windows do not heal: after a squash the re-run sees `HEAD != reviewed` (6); after a push it sees `fork != expect_remote` (6). A crash after `gh pr create` relies on F02 (dead). | Compare TREES (`<rev>^{tree}`), not commit shas. If the fork already carries one commit on the merge-base whose tree is the reviewed tree, the push happened: continue at the PR step. `gh pr create` answering "already exists" → look the PR up → `0`. |
| F06 | `bin/publish.py:184` | In `--update` mode the squashed tree is never compared with the reviewed/gated tree. | Same tree check in both modes against the sha that was gated. |
| F07 | `bin/publish.py:258` | `--fork-owner` is hardcoded `vdirienzo` (contracts §2: every value from a variable with a default). | From `FORK_REPO`. |
| F10 **[R]** | `bin/workflow.py:165-167` | `except (...)` without `as exc` then `raise SystemExit(6) from exc` → `NameError`, exit 1, on an unreadable state file. | Exit `6`. |
| F11 **[R]** | `bin/workflow.py:185-195` | `state_stale` compares `snapshot.fetched_at` with `state.json.rebuilt_at`, which EVERY write refreshes (the snapshot's own write too) → after a snapshot `adopt` is never eligible. History shows adopt only ever ran by hand. | Watermarks (observedGeneration pattern): a node records which input it consumed (`marks.adopt.snapshot_at = fetched_at`) even when it changed nothing; staleness is inequality, not clock order. |
| F12 **[R]** | `bin/workflow.py:198-202`, `bin/triage.py:540` | `triage_stale` looks for a `triage` history line; triage writes (and logs) only when the queue changed → livelock (`next=triage` forever). Race: a snapshot whose fetch started before a triage run and was written after it is taken as triaged. | Watermark recorded on every successful run, compared by equality. |
| F13 **[R]** | `workflow.json:111-113`, `bin/select.py` | `select` declares `writes: state/selection.json` but writes nothing (and `state.py` refuses the name) → `next=select` forever. | `select` writes `selection` (pick + the watermarks it was computed from); the consumer clears it; select is eligible only when the selection is stale or consumed. |
| F14 **[R]** | `bin/workflow.py:342-344` | An eligible `implemented:false` node prints `ELIGIBLE BUT NOT IMPLEMENTED`, exits 1 (contracts §4: "a real failure") and blocks every later node (gate-e2e blocks publish). | Skip and report it; a node in `modo: manual` creates a human task and parks the item until a verdict for that sha is recorded. |
| F15 **[R]** | `bin/workflow.py` (no node uses `paused`) | `--next` ignores `locks/loop-paused`. Pause works only because the crontab block is removed; reinstalling the block while paused runs everything. | Every node declares `efecto`; while paused only `observa` nodes and the reaper are eligible. |
| F16 | `bin/workflow.py:284-293` | `next_node` walks `flujo.orden` and ignores the edges; edges only feed the static reachability check. | Edges are the transition function: an item's current node + its outgoing edges, evaluated for THAT item. |
| F17 **[R]** | `bin/workflow.py:255-266` | Eight signals read slot fields nobody writes (`gate`, `review`, `e2e`, `pushed`, `briefed`, `claim`, `behind`, `tree_matches_review`): slots only carry `n,state,issue,branch,worktree,target_dir,sha_pushed,pid,node,turns,started_at,heartbeat`. `behind_develop` is False while `prs.json` says 9/9 of our PRs are behind (6–14). | Signals read fields that a declared node writes; the validator proves it (F50). Verdicts are per (item, sha). |
| F18 **[R]** | same | Signals are "any slot" aggregates: publish's `gate_green ∧ e2e_green ∧ tree_matches_review` held from three different slots. `--next` names no subject (which PR? which sha?). | Per-subject evaluation; one item, one sha for every precondition of a node. |
| F19 | `bin/workflow.py:248-251`, `bin/adopt.py:273` | `pr_merged` reads `prs[].merged` (never written; adopt keeps open PRs only) → `close` unreachable. `pr_open_ours` reads `prs[].state` (never written) → always true. | Merge/close detection: a PR that leaves the snapshot is confirmed with `GET pulls/<n>` (`merged_at`, `state`). |
| F20 | `workflow.json` | No node consumes queue tasks (`tasks_new` unused); `select` picks a TASK (it did: `cr-356-…`) and no node can execute it. The fix round on an open PR — plan decision #2 and the only flow ever exercised (#340, by hand) — is absent. | Fix-round lane: `take → fix → gate → [gate-e2e] → publish --update → reply → done`. |
| F21 | `bin/adopt.py:471-472`, `bin/task.py` | No crash recovery: adopt keeps a LIVE slot state without checking the pid (with `SLOTS=1` a crashed agent blocks `select` forever); a `taken` task is never released; no reaper. | Leases (holder, pid, pgid, pid start time, boot id, heartbeat, deadline) and a reaper that frees and re-queues. |
| F22 | `bin/install_crontab.sh:162-163` | Cron lines have no `flock`; `wave` (*/10) and `pipeline` (*/5) fire together at :00, :10… | `flock -n` per job (and one decision lock in the runner). |
| F23 **[R]** | `bin/dispatch.py:109` | If turn 1 left no `sessionID` (provider error before a session, crash, non-JSON output) turn 2 is a NEW cold session with `--auto` whose only message is "finish the work" — no brief. A provider error (quota, 429) is also nudged. | No nudge without a session id; a provider error is `6` at once, no second paid call. |
| F24 | `bin/dispatch.py:142` | `--turn-cap` defaults to `MAX_TURNS` (40 from `paths.sh`): up to 40 nudges of up to 3600 s. | Its own knob (`DISPATCH_NUDGES`, default 2). |

## P1 — robustness

| ID | where | defect | required behaviour |
|---|---|---|---|
| F30 **[R]** | `bin/dispatch.py:125-127` | The sha is the first hex-looking token of the text: `cr-340-4756532939` yields `4756532939`. | The sha is measured (`git rev-parse HEAD`, `git ls-remote`); the text's sha is a cross-check only. |
| F31 | `bin/dispatch.py:33,121` | The FIRST `status:` wins. | Anchored line, the LAST one wins. |
| F32 **[R]** | `bin/dispatch.py:109-111` | The nudge filters `--title` out of argv and leaves its value `issue-299` as a stray positional. | Rebuild argv; never filter it. |
| F33 | `bin/loop_pause.sh:104-108,195` | A recorded pid is "ours" when its cwd is under `ORCH_DIR` or `WT_DIR` — an interactive session in the repo qualifies; pid reuse is not detected; only the pid is signalled (cargo/rustc children keep running after a freeze). | Identity = pid + start time (`/proc/<pid>/stat` field 22) + boot id; signal through a pidfd opened after the identity check; the process GROUP created at spawn (`setsid`), only when the group leader is the lease's own process. |
| F34 | `bin/task.py:52→63`, `bin/triage.py:536→542`, `bin/adopt.py` apply, `bin/state.py:99` | Read-modify-write outside the lock: a `task done` between triage's read and write is lost and the task is offered again. | `state.update(name, fn)` / a transaction holding the lock across read and write. |
| F35 | `bin/gate.py:249` | The sha is read at the END of a minutes-long gate: a second writer in the worktree gets the verdict of another commit. | Read before and after; a difference is `unknown`. |
| F36 | `bin/gate.py:256-274` | `state/budget.json` is written directly: no lock, not atomic, no history. | Through `state.py` (`budget` concept). |
| F37 | `bin/gate.py` | The verdict never reaches the state (only `--out`). | Verdict per (item, sha) recorded through `state.py`; verdict file per sha. |
| F38 | `bin/gitfacts.py`, `bin/gate.py` | Nobody fetches: `behind` and the gate's base are only as fresh as the last manual `git fetch`. | An explicit fetch before gate and publish (failure is `6`); the base's fetch age is visible. |
| F39 | `bin/gate.py` | `CARGO_TARGET_DIR` is not set (contracts: `targets/slot-<n>`). | `--target-dir` from the lease. |
| F40 | `bin/workflow.py`, `bin/snapshot.py` | A failing snapshot (exit 6) has no backoff: `snapshot` is first and stale, so with GitHub down every tick retries it and nothing else runs. | `backoff` state (exponential, full jitter, cap); a `github_backoff` signal; nodes that need GitHub are ineligible meanwhile; local nodes go on. |
| F41 | `bin/adopt.py`, known-limits | The issue body's sha256 is stored and never compared with the brief's ("a change re-opens the brief" is a promise nobody keeps). | The brief records the sha; `issue_body_changed` routes back to brief (before publish) or to ask (after). |
| F42 | `workflow.json:141-160` | `brief` is `kind: agent` for a deterministic assembly. | A script (`bin/brief.py`): the issue body verbatim, the area doc, the commands; records the body sha. |
| F43 | `bin/workflow.py:268` | `e2e_gate_enabled` compares with `never`, which contracts §3 does not define; `every-push`/`geometry-only` are not modelled; publish always needs `e2e_green`. | `e2e_required(policy, files)` → True / False / None (unknown policy is unknown). |
| F44 | contracts §1, `workflow.json:239` | The heavy token (`locks/heavy-build`) exists only on paper. | `flock` + an on-disk queue for the e2e lane: one build at a time. |
| F45 | `bin/triage.py:193-205` | `answered()`: any later comment of ours anywhere on the PR marks every non-inline finding before it answered. | Thread-aware: inline replies by `in_reply_to_id` (or same path+line), reviews/conversation by an explicit reference (quote, link or id); otherwise still new. |
| F46 | `bin/triage.py:227` | A finding posted before the last push is `older` and never queued, even if that push did not address it. | Queue it (status `new`, `stale: true`, lower priority) — never drop silently. |
| F47 | `bin/adopt.py:436-485` | Slots are a worktree registry: 12 slot files with `SLOTS=1`, a target dir per worktree, orphan slot files never removed. Contracts §5: "SLOTS bounds agents, not issues in flight". | `work/<key>` = one record per unit of work; `slots/1..SLOTS` = agent leases only; a migration for the old files. |
| F48 | `bin/workflow.py:142`, `bin/adopt.py:69` | `LIVE` counts script states (publishing, gating, closing) against the agent budget. | Only agent leases count. |
| F49 | `bin/adopt.py:268` | The `reads` lifecycle never advances (18/18 `free`, 12 of them taken). | Replaced by the item's current node. |
| F50 | `bin/workflow.py:62-125` | The validator does not check: a declared signal has an evaluator (and vice versa); a signal has a writer; sinks (`rebase` has no way out); `retry` has `reintentos_max`; a cron job's script exists. | All five, each with a negative test. |
| F51 | `workflow.json` close | No merged/closed detection, no 14-day draft rule (§8), no "closed without merge" → abandon. | Detection by `GET pulls/<n>`; the item is closed/abandoned; nothing is deleted. |
| F52 | `workflow.json` ask | `blocked_on_a_human` is read from `answers.json`, which only `ask` writes (chicken and egg); `question_answered` stays true forever. | Ask's precondition is a `BLOCKED`/`NEEDS_CONTEXT` result; an answer is consumed (`consumed_at`). |
| F53 | `workflow.json` | No limit on review↔implement / gate↔fix rounds. | `max_rondas` per node per item, then escalate. |
| F54 | `workflow.json:414-418` | `publish → rebase` (publish refuses a behind branch) and `rebase` has no outgoing edge. | `gate → rebase` (when required) `→ gate`. |
| F55 | `workflow.json` | `gate_unknown` has no edge: the item stays in limbo. | Backoff and retry without spending a round; escalate after N. |
| F56 | `workflow.json` claim | `issues_free` is global; claim does not re-read GitHub or re-check `MAX_OPEN_PRS` right before creating a visible draft PR. | Precondition on the selected issue, with a fresh read. |
| F57 | `workflow.json:172-175` | `implement` needs `slot_working`, which is true only once implement has started (circular). | Needs a free slot (a lease can be acquired). |
| F58 | `bin/workflow.py:217-227` | `evaluate()` re-reads six files per signal: one decision mixes several states of the disk. | One `View`, loaded once per decision. |
| F59 | `bin/workflow.py:329-346` | Exit 1 means "nothing eligible", "not implemented" and "invalid graph" alike. | `--next --json`: `0` when it evaluated (the node may be null), `1` invalid graph, `6` unreadable. |

## P2 — quality

| ID | where | defect | required behaviour |
|---|---|---|---|
| F70 | `bin/select.py:153-154` | Tasks are ordered by id, lexically. | By PR (oldest push first), then `created_at`. |
| F71 | `bin/adopt.py:265` | `manifest_bytes` is always 0: the manifest reservation the docs describe reserves nothing. | Reserve the gate's measured positive delta of each item in flight. |
| F72 | `bin/workflow.py:170-182` | `history.jsonl` is scanned whole by every staleness signal; it never rotates. | Watermarks remove the scan; rotation is a documented, optional step. |
| F73 | `bin/workflow.py:145-156` | Several `_now()` calls and second-resolution timestamps: a tie flipped `state_stale` in the sandbox. | One `now` per View; equality of watermarks. |
| F74 | `bin/workflow.py` | No record of decisions: "where did it get stuck" cannot be answered. | One `decide` history line per decision (node, subject, why, skipped). |
| F75 | `docs/plan.md` | Says 241 tests / 12 suites. | The real count. |
| F76 | `bin/select.py:10` | The docstring says "more than MAX_OPEN_PRS"; the code uses `>=`. | One rule, said once. |
| F77 | `bin/dispatch.py:110-111` | The `--archived` remove-and-re-add is a no-op. | Gone with F32. |

## Decisions taken for v2 (by the orchestrator, 2026-12-01)

- **D1** `publish --update` accepts a branch behind its base (F01); create mode refuses it.
- **D2** Agent nodes run automatically only when their `MODEL_*` is set and the provider is not cooling
  down; otherwise they run in **manual** mode (a human task, the item parked until a result is recorded).
- **D3** `claim`, `implement`/`review` of a NEW issue, `rebase` and `ask` are modelled correctly but stay
  manual in v2: the issue pool is 0–1 and `MAX_OPEN_PRS` holds (9 ≥ 6). The fix-round lane is the one
  that must run end to end.
- **D4** `close` records merged/closed/abandoned and releases what the orchestrator holds; it never
  deletes a worktree, a branch or a target dir (a human does).
- **D5** stdlib only, Python ≥ 3.9; pidfd where the kernel has it (this one does), start-time check always.
- **D6** No commit and no push in this session; the work lives on branch `fix/loop-graph-v2`.
- **D7** Exit codes stay `0/1/2/6`; `--next --json` answers `0` when it could evaluate.
