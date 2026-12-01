# Brief M4 — adoption of the work that already exists

Read `docs/contracts.md` §5 (issue, pr, slot) and §7 (truth, idempotency) first.

Today there are **12 worktrees**, **9 of our open PRs**, and two branches with commits and **no
PR** (`fix/259-runner-pitch`, `fix/299-replay-extras`). The orchestrator must adopt all of it and
never start a second piece of work on top of the first.

## Files you own (and only these)

- `bin/adopt.py`
- `bin/gitfacts.py` — the local git read, isolated and testable
- `deps.json` — the dependency edges and the "not work" markers (tracked, edited by a human)
- `tests/test_adopt.py`, `tests/fixtures/adopt/*.json`

Do not touch any other file.

## Inputs

- `state/snapshot.json` (contracts §6), or `--snapshot <file>` for a fixture.
- `gitfacts.py` reads the real repository and returns JSON: `git worktree list --porcelain`, the
  local head of each worktree, whether it is dirty, `git ls-remote --heads fork`,
  `git merge-base --is-ancestor origin/develop HEAD` per branch, and `git diff --name-only` for a
  branch against its merge base with `origin/develop`.
- `deps.json` (you create it): `{"blocked_by": {"297": [299], "300": [297]}, "not_work": {"301":
  "the upstream issue carries the asks; vdirienzo cannot close it"}, "needs_design": {"261": "the
  dado grooves need another design", "380": "no spec yet"}, "maintainer": {"125": "his own PR
  #369"}}`. The numbers are the ones in the product repo's `AGENTS.md`/ledger on 2026-12-01.

## Classification (the whole point)

For every open issue, exactly one `verdict`:

| verdict | rule |
|---|---|
| `taken` | one of **our** open PRs has it in `closing_issues`, or a `fix/<n>-*` branch exists in the fork |
| `maintainer` | the maintainer has an open PR closing it (his work: never ours) |
| `blocked` | a number in `blocked_by` is still open |
| `not-work` / `needs-design` | as `deps.json` says |
| `free` | none of the above |

For every open PR: `ours` (author `vdirienzo`), `holds` (its `closing_issues`), `stale` (the branch
is not an ancestor of `origin/develop`, i.e. `develop` moved), `collision` (the local worktree head
differs from `fork/<branch>`), `files`, `open_findings` (from the queue, when it exists; 0
otherwise).

For every worktree under `WT_DIR`: the issue parsed from its branch (`fix/<n>-<slug>`), its `state`
(`published` when an open PR has that head, `orphan` when the branch has commits and no PR,
`collision` when the heads differ, `idle` otherwise), its `sha_pushed` (the fork's head), and
`behind` (commits of `origin/develop` not in the branch).

Also emit `contested`: every file touched by two or more open PRs or branches, with who touches it.
That is what makes `#299` un-startable today (`src/edit/mod.rs` is in #356 and #358).

`--dry-run` prints the full classification and writes nothing. Writing goes through `bin/state.py`
(`write("issues", …)`, `write("prs", …)`, `write("slots/<n>", …)`). Re-running must be
**idempotent**: same input, same output, and a slot that is already `working` is not reset.

Exit `6` when the snapshot is missing or the git read fails.

## Tests (offline: fixtures for the snapshot and for gitfacts)

- The real 2026-12-01 shape: `#259` and `#299` → `taken` (branch, no PR); `#125` → `maintainer`;
  `#301` → `not-work`; `#297` → `blocked` by `#299`; `#380` → `needs-design`.
- An issue claimed by a **draft** PR of ours is `taken`, not `free`.
- A branch behind `develop` is `stale`, not `free`.
- Local head ≠ fork head → `collision`, and the exit is `0` (it is a finding, not a failure).
- `contested` lists `src/edit/mod.rs` with #356 and #358 when both touch it.
- Running `adopt.py` twice changes nothing on disk (compare `state.json` bytes).

## Verify

```bash
cd /home/user/Projects/woodwork-orch
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -v
ORCH_DIR=$(mktemp -d) python3 bin/adopt.py --dry-run     # prints the real classification
```

## Report

`reports/m4-adopt-report.md`: the real classification table (18 issues, 15 PRs, 12 worktrees),
`contested`, and anything the rules got wrong against the real data.
Final message: status, files, counts, concerns.
