# Brief M2 — the GitHub snapshot

Read `docs/contracts.md` §6 first: the schema is fixed there and three other scripts consume it.

## Files you own (and only these)

- `bin/snapshot.py`
- `tests/test_snapshot.py`
- `tests/fixtures/snapshot_raw/*.json` (the `gh api` replies, as captured)
- `tests/fixtures/snapshot_expected.json`

Do not touch any other file.

## What it must do

`python3 bin/snapshot.py` refreshes `state/snapshot.json` unless the last one is younger than
`SNAPSHOT_MAX_AGE_MIN` (default 15); `--refresh` forces, `--max-age-min N` overrides.

Rules:

1. **Page, never truncate.** Issues and PRs are read with `gh api --paginate` and the collected
   count is compared with the API's own count; a short list is reported in `counts` with
   `truncated: true` and exit `6`. A truncated list is blind, not empty.
2. Bodies are kept verbatim (truncated at 200 000 chars, flagged `body_truncated`), and every body
   carries `body_sha256` (the raw text, UTF-8).
3. Per pull request: `files` from `pulls/<n>/files`, `closing_issues` parsed from the body with
   `(closes|fixes|part of|refs) #(\d+)`, `sha`/`pushed_at` from the head commit
   (`repos/…/commits/<sha>` → `commit.committer.date`).
4. Three comment sources, all collected: `issues/<n>/comments` (issues),
   `pulls/<n>/comments` (inline findings: keep `path`, `line`), `pulls/<n>/reviews` (keep
   `state`, `submitted_at`). Reviews with an empty body are kept (they still carry the timestamp).
5. Checks: `commits/<sha>/check-runs` → `{"status", "conclusion"}` per PR (the fork's PRs sit in
   `action_required`; keep it, it is a fact).
6. A read that fails is **not** an empty list: exit `6`, keep the old snapshot, print why.

## Tests (no network, no `gh`)

`--from-fixtures tests/fixtures/snapshot_raw` reads the captured replies instead of calling `gh`,
so the tests are offline. Cover: pagination joins two pages; a truncated page sets
`truncated: true` and exit `6`; `closing_issues` parses `Closes #306`, `Part of #261`, `Fixes
#N` and refuses `Closes #` with no number; the three comment sources are all present; the sha256
matches a known body; a 200 001-char body is truncated and flagged; a `gh` failure exits `6` and
leaves `state/snapshot.json` untouched.

Capture the fixtures from the real repo once (read-only):

```bash
gh api "repos/TomasDJo/solidcraft-woodwork/issues?state=open&per_page=100"
gh api "repos/TomasDJo/solidcraft-woodwork/pulls?state=open&per_page=100"
gh api "repos/TomasDJo/solidcraft-woodwork/pulls/377/files"
gh api "repos/TomasDJo/solidcraft-woodwork/pulls/379/comments"
gh api "repos/TomasDJo/solidcraft-woodwork/pulls/379/reviews"
```

## Verify

```bash
cd /home/user/Projects/woodwork-orch
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -v
ORCH_DIR=$(mktemp -d) python3 bin/snapshot.py --from-fixtures tests/fixtures/snapshot_raw
python3 bin/snapshot.py --refresh && python3 -c "import json;d=json.load(open('state/snapshot.json'));print(d['counts'])"
```

## Report

`reports/m2-snapshot-report.md`: schema deviations (there must be none without a contract change),
the measured counts on the real repo (issues, PRs, findings per PR), and the exact commands.
Final message: status, files, counts, concerns.
