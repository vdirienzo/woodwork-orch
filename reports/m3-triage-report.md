# M3 — CodeRabbit and maintainer triage

Date: 2026-12-01 (evening). Deliverable: `bin/triage.py`, `tests/test_triage.py`,
`tests/fixtures/triage/snapshot.json`.

## What it does

`python3 bin/triage.py` reads `state/snapshot.json` (contracts §6), classifies every CodeRabbit
finding and every maintainer comment on our work, prints a human report grouped by pull request
(newest push first), and merges the tasks that are new and unanswered into `state/queue.json`.
The queue write goes through `bin/state.py` (`state.write("queue", …)`), so `state.json` is rebuilt
and `history.jsonl` gets its line (contracts §5). `--dry-run` prints and writes nothing.

Exit codes: `0` done, `2` usage, `6` could not check (no snapshot, a snapshot older than
`SNAPSHOT_MAX_AGE_MIN`, or unreadable state). A stale snapshot is refused, never treated as a clean
triage.

## The three sources

Per pull request, all three are read (contracts §6):

| # | field | what it carries |
|---|---|---|
| 1 | `pr_comments[<n>]` | the inline findings, with `path` and `line` |
| 2 | `pr_reviews[<n>]` | the review body — the findings outside the diff, which GitHub cannot post inline |
| 3 | `issue_comments[<n>]` | the conversation on the PR (GitHub stores a PR's conversation comments under `issues/<n>`), where CodeRabbit quotes findings |

A comment is a finding when its author is CodeRabbit (`coderabbitai[bot]`). A review with an empty
body is kept in the snapshot (it is a timestamp) but not queued as a finding — unless its state is
`CHANGES_REQUESTED`, which is a request even when the text is short.

## The rules

**NEW** — the finding's `created_at` (or `submitted_at`) is **strictly later** than the PR's
`pushed_at` (the head commit's committer date). Equal is not later.

**UNANSWERED** — no comment by `vdirienzo` exists later than the finding in the same thread:
for an inline finding, a later comment on the same `path`; for a review or a conversation finding,
a later comment/review by us anywhere on the PR. `answered` takes precedence over `older` in the
report: a finding we already replied to is not work, whatever its age.

**Maintainer** — a `TomasDJo` comment (inline, review body, or PR conversation) later than our last
reply in that PR becomes a `maintainer` task. On an issue, the same applies when one of our PRs has
the issue in `closing_issues` or its head is `fix/<n>-*`; the issue must be open. The text is never
interpreted — the task is queued with its URL.

**Queue ids** (stable, contracts §5): `cr-<pr>-<comment_id>`, `crrev-<pr>-<review_id>`,
`mt-<pr>-<comment_id>`, `mt-<issue>-<comment_id>`. An id already in the queue keeps its `status`
and `note`; unknown existing tasks are kept; desired tasks update only the content fields.

## Tests

```
$ ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -p 'test_triage.py' -v
Ran 13 tests ... OK
```

The seven required cases plus six contract checks: 10 min after → `NEW`, 10 min before → `older`;
review body (source 2) queued; a later reply by us → `answered` and not queued; a short
`CHANGES_REQUESTED` review queued; maintainer on a PR queued, bot not; issue with our branch
queued, issue without it and the maintainer's own issue ignored; second run same length with
`dismissed`/`note` preserved and an unrelated old task kept; a 61-minute-old snapshot exits `6` and
writes nothing; a missing snapshot exits `6`; `--dry-run` writes nothing; ids match
`^(cr|crrev|mt)-<n>-<id>$`; tasks carry the contract fields; groups are newest-push-first and end
with `N new, M answered, K older`.

The offline demo (the brief's second Verify command):

```
$ ORCH_DIR=$(mktemp -d) python3 bin/triage.py --dry-run --snapshot tests/fixtures/triage/snapshot.json
snapshot 2099-12-31T23:59:59Z  (age 0 min, max 60)
5 open PRs, 4 ours
...
findings:   4 new, 2 answered, 1 older
maintainer: 3 new, 0 answered
queued: 7 task(s), 7 added to state/queue.json
dry run: nothing written
```

The fixture's `fetched_at` is deliberately in the future so the offline demo is not time-dependent;
the staleness test builds a snapshot at `now − 61 min` in its own temp dir.

## The real run

Snapshot: produced by `bin/snapshot.py --refresh` (M2, contracts §6) at **2026-12-01T17:54:12Z**,
into a throw-away `ORCH_DIR`; **18 open issues, 16 open PRs, 9 ours**. The brief said 17 open PRs;
the count moved between the brief and the run (the plan's baseline was 15). Only our PRs are
triaged. Command:

```
T=$(mktemp -d)
ORCH_DIR=$T python3 bin/snapshot.py --refresh          # writes $T/state/snapshot.json
ORCH_DIR=$T python3 bin/triage.py                     # writes $T/state/queue.json
```

### Counts per pull request

| PR | head | pushed | findings new | answered | older | new tasks |
|---|---|---|---|---|---|---|
| #368 | fix/328-sketch-cutout | 2026-12-01T17:10:48Z | 1 | 7 | 1 | 1 |
| #378 | fix/262-sled-drawer | 2026-12-01T16:39:03Z | 1 | 5 | 0 | 1 |
| #379 | fix/363-plugin-tests | 2026-12-01T16:36:10Z | 3 | 3 | 0 | 3 |
| #377 | fix/306-304-rails | 2026-12-01T16:31:30Z | 1 | 4 | 0 | 1 |
| #340 | fix/334-cutlist-scope | 2026-12-01T15:22:44Z | 2 | 5 | 1 | 2 |
| #341 | fix/335-cabinet-selection | 2026-12-01T15:21:12Z | 0 | 5 | 0 | 0 |
| #361 | fix/305-joinery-visibility | 2026-12-01T15:17:36Z | 4 | 4 | 1 | 4 |
| #358 | fix/346-own-expression | 2026-12-01T15:11:21Z | 2 | 8 | 4 | 2 |
| #356 | fix/298-spec-migration | 2026-12-01T14:44:34Z | 2 | 3 | 0 | 2 |
| **total** | | | **16** | **33** | **7** | **16** |

56 CodeRabbit findings in all. Maintainer comments on PRs: **11 answered, 0 new** (#340 ×2,
#341 ×1, #361 ×2, #358 ×5, #356 ×1; our last reply is later than each). Maintainer comments on
issues with our branch, no issue-thread reply: **8 new** — #328 ×1, #306 ×1, #305 ×1, #304 ×3,
#298 ×1, #262 ×1 (the 2026-11-30 21:36–21:42 spec rewrites).

Queue: **24 tasks, 24 added** (16 CodeRabbit + 8 maintainer). The CodeRabbit ids:

- #379 `cr-379-4757656370`, `crrev-379-6135671096`, `crrev-379-6135791199`
- #378 `cr-378-4757996988`
- #377 `crrev-377-6135612516`
- #368 `cr-368-4757977535`
- #361 `cr-361-4756465622`, `cr-361-4756465644`, `cr-361-4756465664`, `crrev-361-6134346818`
- #358 `cr-358-4756407997`, `crrev-358-6134275517`
- #356 `cr-356-4756138399`, `crrev-356-6133920076`
- #340 `cr-340-4756532939`, `crrev-340-6134430808`
- #341 none

A second run on the same snapshot leaves the queue at 24 and preserves a `dismissed` task's status
and note; it writes nothing when nothing changed.

### Compared with the 2026-12-01 manual triage

The ledger's night triage (`.superpowers/progress.md`, "The CodeRabbit triage, the squash and the
cleanup") found **8 findings on 7 PRs** (#340, #341, #354, #355, #356, #357, #358), all posted after
the last push. None of those old comments is queued now: #354, #355 and #357 are no longer open (they
merged), and on the four still-open PRs the old rounds (the 00:11 and 10:04–10:12 comments on #358,
the 10:59 comment on #341, the pre-15:03 rounds on #356 and the pre-15:30 rounds on #340) carry a
later reply by us and classify as `answered` — 33 answered in all. The 16 `new` findings are
CodeRabbit's *later* review rounds on the newer pushes, measured in minutes after each push (+2 on
#368, +6 on #377, +8 on #361/#340, +11 on #358, +13 on #379, +19 on #356, +35 on #378) — exactly the
"posted after the last push and nobody read it" pattern the orchestrator exists to catch, now with
zero findings lost between the three sources. The #358 `known-limits.md` finding is a re-raise of
the architecture point the night triage had already classified as our own documented limit, and it
is queued as new because the bot posted it after the 15:11 push.

## Concerns and decisions taken

1. **Same `path` is coarser than a GitHub thread.** The brief says "same thread (same `path` when
   there is one)". A single reply on `src/worktop/sketch.rs` therefore marks *every* earlier
   CodeRabbit comment on that file `answered`, even one on another line. Measured: #368's reply at
   17:11 on `sketch.rs:332` answers the 12:32 findings on `:322` and `:390`. A line/thread-level
   rule would leave those two as `older`. I implemented the brief literally; the difference on
   today's data is 2 findings (#368) and it is visible in the per-PR table.
2. **A branch with no PR is invisible to the snapshot.** "Issues with a branch of ours" is
   approximated by `closing_issues` and a `fix/<n>-*` head. `#299` (branch `fix/299-replay-extras`)
   and `#259` (branch `fix/259-runner-pitch`) have no open PR, and the snapshot carries no branch
   list, so the maintainer's comment on #299 (2026-11-30 21:36) is **not** queued. M4's
   `claim.branch` in `state/issues.json` can close this gap later; reading it now would make M3
   depend on M4, which runs after it.
3. **The 8 issue tasks are old spec comments, already applied in code.** The rule is "later than our
   last reply there" and our replies were on the PRs, not on the issue threads, so they queue. The
   text is not interpreted (by design); a human dismissing them with a note is the intended path.
4. **Review summaries are queued.** Every non-empty CodeRabbit review body is one finding, including
   a pure walkthrough. That is how the outside-diff findings are reached; the empty-body reviews are
   skipped unless `CHANGES_REQUESTED`. On today's data the conversation source (source 3) added no
   *new* finding (all its entries were older and answered), but the review bodies did add several
   that are not inline.
5. **Fixture time.** The demo fixture carries a future `fetched_at` so the brief's Verify command
   does not start failing 60 minutes after it was written; the age rule is still tested with a
   computed 61-minute-old snapshot.
