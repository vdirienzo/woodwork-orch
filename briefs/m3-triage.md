# Brief M3 — CodeRabbit and maintainer triage

Read `docs/contracts.md` §5 (task, parked question) and §6 (the snapshot) first.

The problem this solves is measured: on 2026-12-01, **every** CodeRabbit finding on our open pull
requests had been posted *after* the last push and nobody had read it; two Majors were merged that
way. A finding lives in one of **three** places and GitHub cannot post the ones outside the diff
inline.

## Files you own (and only these)

- `bin/triage.py`
- `tests/test_triage.py`
- `tests/fixtures/triage/*.json`

Do not touch any other file. `bin/snapshot.py` is another worker's; read its output through
`docs/contracts.md` §6 and build your own fixtures.

## What it must do

`python3 bin/triage.py` reads `state/snapshot.json`, writes `state/queue.json` and prints a human
report. `--dry-run` prints and writes nothing. Exit `6` when there is no snapshot or it is older
than `SNAPSHOT_MAX_AGE_MIN` (default 60) — and say so; a stale snapshot is not a clean triage.

**Sources** (all three, per our pull request):
1. `pr_comments[<n>]` — inline findings, with `path` and `line`.
2. `pr_reviews[<n>]` — the review body, which carries the findings outside the diff.
3. `issue_comments[<n>]` — findings quoted in the conversation.

**A finding is NEW** when `created_at` (or `submitted_at`) is **later than the PR's `pushed_at`**
(the head commit's committer date) — that is the measured rule. A finding older than the last push
may already be fixed: it is listed as `older` in the report, never queued.

**A finding is UNANSWERED** when no comment by `vdirienzo` exists later than it in the same thread
(same `path` when there is one). An answered finding is reported as `answered` and not queued.

**Maintainer comments** (`TomasDJo`) on our PRs and on issues with a branch of ours become tasks of
kind `maintainer` when they are later than our last reply there. Do not interpret the text: queue
it and keep the URL.

**Queue ids are stable**: `cr-<pr>-<comment_id>`, `crrev-<pr>-<review_id>`, `mt-<pr>-<comment_id>`,
`mt-<issue>-<comment_id>`. Re-running must not duplicate a task; an existing task keeps its
`status` and its `note` (something may have dismissed it).

**The report** is grouped by pull request, newest first, and every finding shows: source, path and
line, timestamp, how many minutes after the last push, and `NEW/older/answered`. End with a one
line verdict per PR: `N new, M answered, K older`.

## Tests (offline, fixtures only)

- A finding 10 minutes **after** the push is `new`; 10 minutes **before** is `older`.
- The same text as a review body is found too (source 2).
- A finding with a later comment by us is `answered` and not queued.
- A CodeRabbit review with `state: CHANGES_REQUESTED` is queued even if its body is short.
- A maintainer comment on a PR becomes a `maintainer` task; a bot comment does not.
- Running twice: same queue length, statuses preserved.
- A snapshot 61 minutes old exits `6` and writes nothing.

## Verify

```bash
cd /home/user/Projects/woodwork-orch
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -v
ORCH_DIR=$(mktemp -d) python3 bin/triage.py --dry-run --snapshot tests/fixtures/triage/snapshot.json
```

## Report

`reports/m3-triage-report.md`: the three sources, the dedupe rule, and **the real triage run
against the live snapshot** (17 open PRs, 9 ours) with the counts per pull request, so a reader can
compare it with the 2026-12-01 manual triage in the product repo's ledger.
Final message: status, files, counts, concerns.
