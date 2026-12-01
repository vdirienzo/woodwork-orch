# M2 — the GitHub snapshot: report

**Status: done.** `bin/snapshot.py` reads the open issues and pull requests once and writes
`state/snapshot.json` in the shape of `docs/contracts.md` §6, with the cache, the pagination
check and the exit-`6` rules the brief asks for. 41 offline tests pass. The real repo was read
once (`--refresh`) and the numbers are below.

## Files

| file | what it is |
|---|---|
| `bin/snapshot.py` | the collector: backends (`gh` / fixtures), the §6 builder, the cache, the exits |
| `tests/test_snapshot.py` | 41 tests, no network, no `gh`, `ORCH_DIR` in a temporary directory |
| `tests/fixtures/snapshot_raw/` | 136 files, 4.6 MB: the `gh api` replies as captured (`meta.json` lists all 135 calls) |
| `reports/m2-snapshot-report.md` | this file |

Nothing else in the repo was touched. (The script, when it runs, writes `state/snapshot.json` —
the cache it exists to write, git-ignored — and pulls, if it ever does, `state.json`.)

## Schema: no key of §6 is missing; five fields are ADDED (they are facts §6's example omits)

`docs/contracts.md` §6 fixes the shape, and every key it names is present with its type:
`schema`, `fetched_at`, `counts.issues_open`/`prs_open`, the eight issue fields, the thirteen PR
fields, `issue_comments`, `pr_comments` (`path`, `line`), `pr_reviews` (`state`, `submitted_at`)
and `checks.<n>.{status,conclusion}`.

The brief also demands things §6's *example* does not list. They are added, and the two scripts
that already read the snapshot (**`bin/adopt.py`, `bin/triage.py`**) use them, so the additions are
load-bearing, not decoration:

| added | why | who reads it |
|---|---|---|
| `prs[].pushed_at` | brief rule 3: `commits/<sha>` → `commit.committer.date`; §5's `pr` schema has it too | `bin/triage.py` **refuses to run without it** ("cannot tell a new finding from an old one"), `bin/adopt.py` |
| `prs[].body` + `body_sha256` | brief rule 2 ("every body carries `body_sha256`") and §6's own sentence: "every body carries a sha256 so a change is detectable" | `bin/adopt.py` (issue body sha), `bin/publish.py` reads the PR body back |
| `issue_comments[<pr>]` | `issues/<n>/comments` is CodeRabbit's **conversation** comment on a PR — the third of the three places AGENTS.md names. §6's example shows an issue number, but the field is keyed by number and PRs share the sequence | `bin/triage.py` (`source == "conversation"`) |
| `pr_comments[].original_line` | 37 of today's 94 inline findings are **outdated**: `line: null`, `original_line` set. Without it an outdated finding loses its line | `bin/triage.py` falls back to `original_line` |
| `body_truncated` (only when true) | brief rule 2: the truncation is flagged | — |

`checks` is aggregated: one `{status, conclusion}` per PR from `commits/<sha>/check-runs`, worst
first (`failure`, `timed_out`, `cancelled`, `startup_failure`, `action_required`, `stale`), then
`success`, `neutral`, `skipped`; a run that has not finished wins the `status`. **`action_required`
is kept** — a fork's run waiting for an approval is a fact, not a green (contract §6's own
example). No check-runs at all is `{"status": "none", "conclusion": "none"}`, also not a green:
the gate has to read the check-suites then. Today no PR is in that state, so the `action_required`
case is covered by a unit test on `combine_checks` (the capture has `success`, `skipped`,
`neutral` and `failure`).

`mergeable` comes from one `GET pulls/<n>` per open PR: **the `pulls?state=open` list reply has no
`mergeable` key at all** (36 keys, none of them it), so without that read the field could only be
a guess. It can still be `null` when GitHub has not computed it yet; the snapshot then says
`null` (a fact) rather than inventing `true`.

**Recommendation:** amend `docs/contracts.md` §6 with these five fields once the three consumers
agree — this report is the evidence, not the change (the contract is not mine to edit).

## Measured on the real repo — `TomasDJo/solidcraft-woodwork`, `fetched_at 2026-12-01T17:56:23Z`

| | |
|---|---|
| open issues | **18** (the API's own `search is:issue` count: 18) |
| open pull requests | **16** (the API's own `search is:pr` count: 16) — 9 of them `vdirienzo`'s, 7 the maintainer's, 1 draft (#369) |
| inline findings (`pulls/<n>/comments`) | **94** — 64 CodeRabbit, 23 maintainer, 7 ours; **37** of them outdated (`line: null`) |
| reviews (`pulls/<n>/reviews`) | **85** — 55 CodeRabbit, 23 maintainer, 7 ours; **35** with a body, **50 empty** (kept: the timestamp is the fact) |
| issue comments (`issues/<n>/comments`) | **63** — 30 on the 18 issues, 33 on the 16 PRs (CodeRabbit's 13–28 KB conversation comment, one per PR) |
| PRs whose body carries `closing_issues` | 10 (`377 → [306, 304]`, `379 → [363]`, `369 → [125]`, …); the maintainer's PRs use `No issue:` and correctly give `[]` |
| checks | 14 `completed/success`, 2 `completed/failure` (#369 the draft, #158) |
| `mergeable: false` | #286, #158 (both the maintainer's, both older) |
| `state/snapshot.json` | 1 039 047 bytes |

Per PR (`inline` / `reviews`(empty) / conversation / checks):

```
 381      1       1 ( 0)          1  success      359     7       6 ( 3)          3  success
 379      3       5 ( 2)          1  success      356     2       3 ( 1)          4  success
 378      4       4 ( 2)          1  success      341     2       3 ( 1)          3  success
 377      4       4 ( 2)          1  success      340     2       3 ( 0)          5  success
 374      2       1 ( 0)          1  success      286     0       0 ( 0)          1  success
 373     17      17 (11)          1  success      158     0       0 ( 0)          1  failure
 372     17      12 (11)          1  success
 369     23      19 (15)          2  failure      (369 is the draft)
 368      6       5 ( 2)          2  success
 361      4       2 ( 0)          5  success
 358      7       6 ( 3)          3  success
```

**The fixture-built snapshot and the live one agree exactly**: same 18/16 counts, same PR order,
the same `checks` map, the same `closing_issues`, the same number of comments per PR and the same
issue body shas. The capture was taken 6 minutes before the live read.

## The exact commands, with their output

```bash
cd /home/user/Projects/woodwork-orch
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -p 'test_snapshot.py' -v
# Ran 41 tests in 3.6s — OK
```
(the brief's `-v` without `-p` runs the whole suite; this task ran only its own file, as instructed)

```bash
ORCH_DIR=$(mktemp -d) python3 bin/snapshot.py --from-fixtures tests/fixtures/snapshot_raw
# snapshot: wrote /tmp/tmp.HSX3DoBSjb/state/snapshot.json: 18 issues, 16 prs
# {"api_counts": {"issues": 18, "prs": 16}, "comments": {"inline": 94, "issue": 63, "reviews": 85},
#  "counts": {"issues_open": 18, "prs_open": 16}, "fetched_at": "2026-12-01T17:56:18Z",
#  "fresh": false, "ok": true, "snapshot": "/tmp/.../state/snapshot.json", "source": "fixtures"}
# exit 0
```

```bash
python3 bin/snapshot.py --refresh && python3 -c "import json;d=json.load(open('state/snapshot.json'));print(d['counts'])"
# snapshot: wrote /home/user/Projects/woodwork-orch/state/snapshot.json: 18 issues, 16 prs
# {"api_counts": {"issues": 18, "prs": 16}, "comments": {"inline": 94, "issue": 63, "reviews": 85},
#  "counts": {"issues_open": 18, "prs_open": 16}, "fetched_at": "2026-12-01T17:56:23Z",
#  "fresh": false, "ok": true, "snapshot": ".../state/snapshot.json", "source": "gh"}
# {'issues_open': 18, 'prs_open': 16}
# real 1m32s — 134 gh calls
```

Capture of the fixtures (once, read-only, `gh api` only):

```bash
python3 /tmp/opencode/capture_snapshot.py tests/fixtures/snapshot_raw   # 135 calls, 4.6 MB
```

## The 41 tests (all offline: fixtures, or a stub `GH_BIN` outside the `PATH`)

| area | test |
|---|---|
| the artifact | keys of §6 exactly; counts == the captured `total_count`; `snapshot_at` in `state.json` (written through `bin/state.py`, contract §5) |
| pagination | the two real pages are joined (18 = 6 page-1 issues + 12 page-2 issues, and a page-2 number is present); `json_docs` splits `--paginate` output; overlapping pages are joined once |
| per PR | `files` from `pulls/<n>/files`, `sha` + `pushed_at` from `commits/<sha>`, `closing_issues` = `[306, 304]` for #377 |
| three comment sources | #379's conversation, inline (path/line/original_line) and reviews (state/submitted_at) are all present; an empty review body is kept with its timestamp |
| outdated findings | the 37 `line: null` + `original_line` entries survive with their path |
| bodies | `body_sha256` == sha256 of the **raw** UTF-8 body (issue #259, checked against the fixture); a 200 001-char body is cut to 200 000 and flagged, a 200 000-char one is not |
| shortened lists | a dropped issue page → exit 6, `counts.truncated: true`, nothing written, the old snapshot byte-identical; the same for a short PR list and for check-runs short of `total_count`; a list **longer** than the count is not blind (warned, written) |
| failed reads | a missing fixture, a missing API count, a non-existent fixture dir, a `gh` that exits 1 (the old snapshot survives byte-identical), `gh` output that is not JSON, a reply without `number` (exit 6 "not the shape contracts §6 expects") |
| `closing_issues` | `Closes #306`, `Part of #261`, `Fixes #12`, `refs #3`, several in one body, `Closes #`/`#N`/`#abc` refused, case-insensitive, `Part   of\t#8`, one number twice, and the real bodies of #377/#379/#381 |
| checks | no runs → `none`; failure beats success; `action_required` kept; `skipped`/`neutral` are not failures; a queued run is not a verdict |
| the cache | fresh → reused (no rewrite); `--refresh`; `--max-age-min 0`; `SNAPSHOT_MAX_AGE_MIN=0`; corrupt cache → re-read; `--max-age-min -1` → exit 2 |

## Decisions the brief left open

1. **A truncated read writes nothing.** The brief says a short list is "reported in `counts` with
   `truncated: true` and exit `6`"; rule 6 says a failed read "keeps the old snapshot". A blind
   list is the same danger as a failed read, so it is **not written**: `counts.truncated: true`
   appears in the stdout summary, the human reason on stderr, and `state/snapshot.json` keeps the
   last complete read. If the orchestrator prefers a written-but-flagged snapshot, that is a
   three-line change here and a rule change in §6 — not a decision to take silently.
2. **`body_sha256` is the sha of the RAW body**, computed before the 200 000-char cut, so a change
   past the cut is still detectable (that is what §6 says the sha is for). With `body_truncated`
   set, `sha256(stored body) != body_sha256` **by design**.
3. **`freshness` comes from `fetched_at`**, not the file's mtime: a copy of an old file is not
   fresh. A `fetched_at` in the future counts as stale.
4. **stdout is one JSON object** (machine-readable: `ok`, `fresh`, `counts`, `api_counts`,
   `truncated`, `short`, `comments`, `source`); the human lines go to stderr. Exit codes stay
   `0/1/2/6` as §4 demands.
5. **The API's own count** is `search/issues?q=repo:…+is:issue+is:open` / `is:pr` `total_count` —
   the only endpoint that reports a total for a filter. `GET /repos/…` `open_issues_count` mixes
   issues and PRs (34 today = 18 + 16) and cannot be used for either.

## Integration proof: a sibling consumer runs on the real snapshot

`bin/triage.py` (M3, another agent's script) reads `state/snapshot.json` and needs `pushed_at`,
the three comment sources keyed by PR number and `original_line` — exactly the additions above:

```bash
python3 bin/triage.py --dry-run
# snapshot 2026-12-01T17:56:23Z  (age 3 min, max 60)
# 16 open PRs, 9 ours
# PR #368  fix/328-sketch-cutout  (pushed 2026-12-01T17:10:48Z)
#   NEW      inline  src/worktop/sketch.rs:332  2026-12-01T17:13:01Z  +2 min  …#discussion_r4757977535
#   answered review  —                          2026-12-01T16:38:21Z  -32 min …
#   older    inline  src/worktop/mod.rs:1160    2026-12-01T12:32:35Z  -278 min …   ← line: null, original_line
#   …
# exit 0
```

## Concerns for the orchestrator

1. **The fixture tree is 4.6 MB** (136 files). Most of it is content the snapshot does not keep:
   `commits/<sha>.json` (656 K, patches) and `checks/<sha>.json` (532 K, run outputs), captured
   verbatim because the brief says "the `gh api` replies, as captured". If that is too heavy for
   the repo, recapture only the 3 PRs the tests name (#377 files, #379 comments/reviews) and keep
   the issues pages — but then the fixture-built snapshot is no longer complete and the "complete
   snapshot" test has to run against the live read instead.
2. **A refresh is 134 `gh api` calls and 1m32s**, sequential (the issue list, the PR list, 2 search
   counts, 18 issue-comment reads, and 7 reads for each of the 16 PRs). Inside the 15-minute cache
   that is 4 refreshes/hour ≈ 540 calls/hour against a 5 000/hour limit. If the loop needs a
   snapshot faster than that, the per-PR reads are independent and can be run in a small thread
   pool — deliberately not done here: sequential keeps the failure message single and the order
   deterministic.
3. **`state/snapshot.json` is written through `bin/state.py`** (`state.write("snapshot", …)`), so
   `state.json` gets `snapshot_at` and `history.jsonl` gets one line per read. `snapshot.json` is
   in `NOT_MERGED`, so the 1 MB of bodies never enters the artifact. `bin/state.py` changed under
   other agents while this task ran; `snapshot.py` uses only `state.write`, which did not change.
4. **`mergeable` may be `null`** on a fresh push (GitHub computes it lazily). A node that needs
   "will this conflict" must treat `null` as unknown, not as `true`.
5. **`checks` cannot see `action_required` if GitHub creates no check-run at all** for a fork PR
   whose workflows were never approved (some repos show it on the check-suite instead). Today
   every one of the 16 PRs has check-runs, and the aggregation keeps `action_required` when it
   appears; a `none` must never be read as green.
6. **The fixtures were captured with `per_page=20` for the issue list** (34 items → two real pages
   of 20 + 14) so the pagination test exercises a genuine second page instead of a hand-written
   one. `pulls` is one page of 16. Re-capturing requires the same shapes, or the tests that derive
   their expectations from the files (they mostly do) will still pass while the page test loses
   its point.
