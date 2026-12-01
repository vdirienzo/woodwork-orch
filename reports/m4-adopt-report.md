# M4 — adoption of the work that already exists

**Status: done.** `bin/adopt.py`, `bin/gitfacts.py`, `deps.json`, `tests/test_adopt.py` and the two
real fixtures are in place; **28 tests green**; a real dry run classifies today's machine and writes
nothing; a real write run is idempotent byte for byte; every claim below is a command in this file.

The brief asked for the rules of `docs/contracts.md` §5 (issue, pr, slot) and §7 (truth,
idempotency) to be turned into one classification pass. It is, and the pass is the first thing that
says out loud what is already in flight: **12 of 18 issues are held, and 21 files are contested by two
or more of our own units of work** — so the eligible pool is **zero**. The one issue nothing holds,
#380, has no spec.

## Files

| file | what it is |
|---|---|
| `bin/gitfacts.py` | the local git reads, isolated: worktrees + dirty, `ls-remote --heads` of the fork, `behind`/`ahead`/`stale` per branch against `origin/develop`, and `git diff --name-only` from the merge base. JSON out, exit 6 when a read fails |
| `bin/adopt.py` | the classification, the print, and the three writes (`issues`, `prs`, `slots/<n>`) through `bin/state.py` |
| `deps.json` | the four human rulings of 2026-12-01 (`blocked_by`, `not_work`, `needs_design`, `maintainer`) |
| `tests/test_adopt.py` | 28 tests, offline |
| `tests/fixtures/adopt/snapshot-real-2026-12-01.json` | the real GitHub read (18 issues, 16 PRs, bodies verbatim, files + closing issues per PR) |
| `tests/fixtures/adopt/gitfacts-real-2026-12-01.json` | the real git read of the same moment (12 worktrees, 28 fork branches) |

`gitfacts.py` is a separate file for the reason the brief gives: adopt is then pure logic over two
JSON documents, and the reads have a schema and their own test (the `GitFacts` class builds a
throwaway repo with a local **bare** `fork` remote, so even `ls-remote` is offline). No test touches
the network or the real repo; every test gets its own `ORCH_DIR`.

`claim.kind` uses the contract's enum: `draft-pr` means "one of our open PRs holds it" (draft or
ready — the enum has no other value for a PR), `branch` a branch with no PR at all, `maintainer` for
his, `none` otherwise. That reading is in the module docstring so it can be argued with.

## The real classification

Snapshot `state/snapshot.json` fetched 2026-12-01T17:56:23Z (bin/snapshot.py), git read live
(upstream `develop` at `07c2243`, `origin/develop` at `e059777`).

### Issues — 18, exactly one verdict each

| # | verdict | claim |
|---|---|---|
| #125 | maintainer | #369 `feat/125-cabinets-panel` |
| #259 | taken | branch `fix/259-runner-pitch` |
| #261 | needs-design | deps.json |
| #262 | taken | #378 `fix/262-sled-drawer` |
| #297 | blocked | waits for #299 |
| #298 | taken | #356 `fix/298-spec-migration` |
| #299 | taken | branch `fix/299-replay-extras` |
| #300 | blocked | waits for #297 |
| #301 | not-work | deps.json |
| #304 | taken | #377 `fix/306-304-rails` |
| #305 | taken | #361 `fix/305-joinery-visibility` |
| #306 | taken | #377 `fix/306-304-rails` |
| #328 | taken | #368 `fix/328-sketch-cutout` |
| #334 | taken | #340 `fix/334-cutlist-scope` |
| #335 | taken | #341 `fix/335-cabinet-selection` |
| #346 | taken | #358 `fix/346-own-expression` |
| #363 | taken | #379 `fix/363-plugin-tests` |
| #380 | needs-design | deps.json |

taken 12 · blocked 2 · needs-design 2 · maintainer 1 · not-work 1 · **free 0**. `#304` and `#306`
are one PR (#377) and both read taken, which is the truth: the PR is the claim, not the issue.

### Pull requests — 16 open, 9 ours

| # | ours | holds | stale | collision | findings | files | head |
|---|---|---|---|---|---|---|---|
| #158 | his | - | yes | no | 0 | 5 | `fix/apply-applies-row` |
| #286 | his | - | yes | no | 0 | 11 | `docs/workshop-gallery` |
| #340 | ours | [334] | yes | no | 2 | 9 | `fix/334-cutlist-scope` |
| #341 | ours | [335] | yes | no | 0 | 9 | `fix/335-cabinet-selection` |
| #356 | ours | [298] | yes | no | 2 | 8 | `fix/298-spec-migration` |
| #358 | ours | [346] | yes | no | 2 | 9 | `fix/346-own-expression` |
| #361 | ours | [305] | yes | no | 4 | 16 | `fix/305-joinery-visibility` |
| #368 | ours | [328] | yes | no | 1 | 11 | `fix/328-sketch-cutout` |
| #369 | his | [125] | ? | no | 0 | 17 | `feat/125-cabinets-panel` |
| #372 | his | - | ? | no | 0 | 4 | `ci/shard-tests-2` |
| #373 | his | - | ? | no | 0 | 6 | `ci/nightly` |
| #374 | his | - | ? | no | 0 | 3 | `feat/update-offers` |
| #377 | ours | [304, 306] | yes | no | 1 | 13 | `fix/306-304-rails` |
| #378 | ours | [262] | yes | no | 1 | 15 | `fix/262-sled-drawer` |
| #379 | ours | [363] | yes | no | 3 | 23 | `fix/363-plugin-tests` |
| #381 | his | - | ? | no | 0 | 2 | `ci/coderabbit-once` |

**16 open findings** across 8 of our 9 PRs (`#341` has none); they come from `state/queue.json`
(bin/triage.py). 0 collisions: every worktree head equals the fork's head.

### Worktrees — 12, all with a branch

| worktree | branch | issue | state | behind | sha_pushed | dirty |
|---|---|---|---|---|---|---|
| fix-259-runner-pitch | `fix/259-runner-pitch` | 259 | orphan | 0 | caa69a1 | **14** |
| fix-262-sled-drawer | `fix/262-sled-drawer` | 262 | published | 6 | 61dd252 | 0 |
| fix-298-spec-migration | `fix/298-spec-migration` | 298 | published | 6 | 6c552e7 | 0 |
| fix-299-replay-extras | `fix/299-replay-extras` | 299 | orphan | 0 | 05ba411 | 0 |
| fix-305-joinery-visibility | `fix/305-joinery-visibility` | 305 | published | 14 | 67ac976 | 0 |
| fix-306-304-rails | `fix/306-304-rails` | 306 | published | 6 | de43cbc | 0 |
| fix-328-sketch-cutout | `fix/328-sketch-cutout` | 328 | published | 14 | 356928c | 0 |
| fix-334-cutlist-scope | `fix/334-cutlist-scope` | 334 | published | 6 | c1418e0 | 0 |
| fix-335-cabinet-selection | `fix/335-cabinet-selection` | 335 | published | 6 | 45e1ec2 | 0 |
| fix-346-own-expression | `fix/346-own-expression` | 346 | published | 6 | 32a1d9f | 0 |
| fix-359-deleted-base-component | `fix/359-deleted-base-component` | 359 | orphan | 14 | 17a1538 | 0 |
| fix-363-plugin-tests | `fix/363-plugin-tests` | 363 | published | 6 | a4e3abd | 0 |

published 9 · orphan 3 · collision 0 · no detached worktree.

### Slots written

One slot per branch with work in flight: **12 slots**, numbered by sorted branch name (a number an
existing slot already holds is never reused for another branch). `published` → `idle` (a parked
issue frees the slot, §5), `orphan` → `waiting`, `collision` → `waiting`: `working` in §5 is a slot
**this** orchestrator is running an agent in (a pid, a node), and adoption must never claim an agent
that does not exist — an orphan is a branch somebody may still be on, which is a different thing.
`target_dir` is `<ORCH_DIR>/targets/slot-<n>`. This says nothing about `SLOTS=1`: that bounds
**agents**, not issues in flight (§5), and a slot an agent already holds (`reviewing`, `turns`,
`node`) is kept exactly as it is.

## `contested` — 30 files, 21 of them by two or more units of **ours**

| file | touched by |
|---|---|
| `.github/workflows/build.yml` | #372, #373, #379 |
| `CLAUDE.md` | #158, #286 |
| `CONTRIBUTING.md` | #373, #379 |
| `PLAN.md` | #356, #361, #368, #369, #377 |
| `README.md` | #361, #369, #373, #374 |
| `build.py` | #369, #372, #373, #379 |
| `docs/dev/base.md` | #358, `fix/359-deleted-base-component` |
| `docs/dev/cabinet.md` | #358, #361, #377, #378, `fix/299-replay-extras` |
| `docs/dev/layout.md` | #369, #377 |
| `docs/dev/plugin-platform.md` | #341, #369, #379 |
| `docs/dev/settings.md` | #341, #356, #361, #378, `fix/299-replay-extras` |
| `docs/usage.md` | #158, #340, #341, #356, #358, #361, #368, #369, #377, #378, `fix/299-replay-extras` |
| `plugin.json` | #158, #341, #361, #368, #369, #374, #377, #378 |
| `src/cabinet/input.rs` | #377, #378, `fix/259-runner-pitch` |
| `src/cabinet/mod.rs` | #361, #377, `fix/259-runner-pitch` |
| `src/cabinet/tests.rs` | #361, #377, #378 |
| `src/cutlist/mod.rs` | #340, #377 |
| **`src/edit/mod.rs`** | #356, #358, #368, #377, #378, **`fix/299-replay-extras`** |
| `src/edit/tests.rs` | #356, #358, #378, `fix/299-replay-extras` |
| `src/kit/mod.rs` | #358, #378 |
| `src/lib.rs` | #158, #340, #341, #361, #368, #369, #378, `fix/299-replay-extras`, `fix/359-deleted-base-component` |
| `src/select/mod.rs` | #340, #369 |
| `src/select/tests.rs` | #340, #369 |
| `src/settings/mod.rs` | #361, #378 |
| `src/settings/tests.rs` | #361, #378 |
| `src/tests.rs` | #158, #340, #341, #361, #368, #369, `fix/299-replay-extras`, `fix/359-deleted-base-component` |
| `tests/test_base.py` | #358, `fix/359-deleted-base-component` |
| `tests/test_manifest.py` | #341, #369, #373, #374, #377, #378 |
| `tests/test_settings.py` | #341, #356 |
| `tests/test_tools.py` | #341, #369 |

`src/edit/mod.rs` has **six** units on it — the plan's claim that `#299` is un-startable today is
measured, and it got worse, not better: the brief named #356 and #358, and #368, #377 and #378 have
touched the same file since. Units are open PRs (files from the snapshot) plus worktree branches with
no open PR (files from `git diff` against the merge base); a published branch is counted **once**, as
its PR, not twice. His PRs count too — a file he is on is not startable either — which is why 9 of
the 30 have only one unit of ours. A unit's files come from the snapshot when GitHub has them, from
git otherwise (his `#158`/`#286`/`#372`/`#373`/`#374`/`#381` branches are not fetched locally, only
`ls-remote`'s sha is).

## What the rules got wrong against the real data

Each of these is a place where the brief's text and the machine disagree; I chose and then measured.

1. **15 PRs is now 16.** `#354`, `#355`, `#357` and `#360` were **merged** on 2026-12-01 (10:04–11:18)
   and `#381` (`ci/coderabbit-once`, his) appeared: 16 open, 9 ours (the 9 in the plan are all still
   ours). 18 issues and 12 worktrees are exact — but the worktrees only became 12 while this ran:
   the 14:56 read had a 13th, the detached `m0-measure` scratch at `07c2243`, which another session
   pruned at ~15:05. The fixture and this table are the read of 15:05.
   ```bash
   gh api "repos/TomasDJo/solidcraft-woodwork/pulls?state=open&per_page=100" --jq 'length'   # 16
   git -C ~/Projects/solidcraft-woodwork worktree list --porcelain | grep -c '^worktree'      # 15: 12 under WT_DIR
   ```

2. **"Two branches with commits and no PR" is three, and one of them is finished.** `fix/359`'s PR
   #360 merged at 10:04, so the branch now reads `orphan` exactly like work in flight — the snapshot
   holds **open** PRs only, so adoption cannot tell a leftover from work in progress. Nothing is
   lost (the worktree is clean, its head is the fork's head), but the right action for `fix/359` is
   *delete the worktree*, not *adopt*. A closed-PR read is M2's or M8's call; today it is a human
   question, and the orphan label is what raises it.
   ```bash
   gh api repos/TomasDJo/solidcraft-woodwork/pulls/360 --jq '.merged_at'   # 2026-12-01T10:04:27Z
   ```

3. **The table's order would make `#261` taken, forever.** The fork still carries
   `fix/261-285-runner-box` (`a901c55`), whose PR **#343 merged** on 2026-11-30, so "a `fix/<n>-*`
   branch exists in the fork" is true for a finished piece of work; with `taken` above
   `not-work`/`needs-design`, deps.json's `needs_design` for #261 would never fire. I put the
   **human's rulings first** and the detections after them: a ruling is a decision, a leftover branch
   is a fact about the past. On today's data this changes exactly one verdict (#261 →
   `needs-design`); `#125` has no `fix/125-*` branch and `#301`/`#380` have no branch at all, so the
   two orders agree everywhere else.
   ```bash
   gh api repos/TomasDJo/solidcraft-woodwork/pulls/343 --jq '.head.ref, .merged_at'  # fix/261-285-runner-box, merged
   ```

4. **A branch that is not in the fork is an orphan, not a collision.** `sha_pushed` is `null` for
   such a branch, and "the local head differs from `fork/<branch>`" has no second head to differ
   from. Reading it as a collision would have made `#299` a false alarm — it *is* pushed
   (`05ba411`), but only because a previous session pushed it; the rule has to work for the
   never-pushed case too. Collision = both heads known and different.

5. **`stale` is `?` for 5 of his 7 PRs, and that is honest.** `ls-remote` gives the sha, but counting
   `origin/develop..<sha>` needs the object in the local repo, and his `ci/*` and `feat/*` branches
   were never fetched. Unknown is neither red nor green (§4); `?`, never `yes`.
   ```bash
   git -C ~/Projects/solidcraft-woodwork cat-file -e ed7d7eb || echo missing   # #381's head
   ```

6. **`stale` here means develop moved, not that the branches were abandoned.** 7 of ours are 6
   commits behind (cut from `ebdf97a`, the tip of 2026-11-30) and 3 are 14 behind (cut from
   `07c2243`); `origin/develop` is at `e059777` (release 0.7.0 `#366`, `#367`, `#376`). Two
   branches (`fix/259`, `fix/299`) are `behind 0`: a previous session already rebased them onto
   `e059777`. Without this note the table reads as nine abandoned branches.
   ```bash
   git -C ~/Projects/solidcraft-woodwork rev-list --count 07c2243..origin/develop   # 14
   git -C ~/Projects/solidcraft-woodwork rev-list --count ebdf97a..origin/develop   # 6
   ```

7. **`fix/259` has 14 uncommitted paths on top of its pushed commit** (403 insertions across
   `src/cabinet/*`, `src/edit/mod.rs`, `src/lib.rs`, `docs/*`). It is the strongest "never start a
   second piece" case on this machine, and adoption reports it as a warning, not as a state: an
   orphan is *not* free work.
   ```bash
   git -C ~/Projects/solidcraft-woodwork/.worktrees/fix-259-runner-pitch status --porcelain | wc -l
   ```

8. **`holds` inherits the snapshot's definition of a closing reference**, which is
   `(closes|fixes|part of|refs) #N` — so a `Refs #332` body counts as holding #332. Today no open
   issue is misheld (#332 and #347 are closed, #354 merged), but M8 must know it before it treats
   `holds` as "closes".

9. **`open_findings = 0` can mean "no queue", not "clean".** With `state/queue.json` absent every PR
   reads 0 (the brief's rule); with the real queue from bin/triage.py, 16 findings are open. §4 says
   unknown is not green, so the selector should read `0` only when the queue exists — the field has
   no way to say "not read" and I did not invent one. Worth a contract note when M3 and M8 meet.

## Tests — 28, offline

`python3 -m unittest discover -s tests -p 'test_adopt.py'` → **28 passed**.

- `RealShape` (11): the real 2026-12-01 fixture — the six named verdicts; #259/#299 as branch claims;
  18/16/9 counts and the exact set of our PRs; 12 branch worktrees (9 published, 3 not); #356 stale
  and #298 taken-not-free; `src/edit/mod.rs` contested by #356 and #358; a clean dry run writes
  nothing; two write runs leave `state.json` **byte-identical** and `history.jsonl` unchanged, with
  12 slots; a slot in `reviewing` keeps its state, node and turns; a slot for a branch that is gone
  is **reported, not pruned**; an issue that is no longer open leaves `issues.json`.
- `Rules` (8): a **draft PR of ours is taken, not free** (and `holds: waiting`); a branch behind
  develop is taken and orphan, not free; local head ≠ fork head → **collision, exit 0** plus a §7.5
  warning; a `needs_design` ruling beats a leftover branch; `blocked` while the blocker is open,
  `free` once it is closed; an unheld issue is free; two branches on one file are contested; findings
  come from the queue (`new` + `taken`, not `done`).
- `Inputs` (5): missing snapshot → 6 and no `state/` created; a failed git read → 6; a broken
  deps.json → 1; bad usage → 2; the shipped `deps.json` is the documented shape.
- `GitFacts` (4): a throwaway repo with a local bare `fork` — the `WT_DIR` filter, dirty counting,
  a pushed branch's head/files/distance, a branch behind the base → stale, a missing repo → 6.

## Verify

```bash
cd /home/user/Projects/woodwork-orch
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -p 'test_adopt.py'   # 28 OK
python3 bin/gitfacts.py | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["errors"],len(d["worktrees"]),len(d["branches"]))'
python3 bin/adopt.py --dry-run       # the real classification, the real live git read, writes nothing
```

`--dry-run` with the real `ORCH_DIR` reads the real `state/snapshot.json` and `state/queue.json` and
leaves `state/` untouched (checked by comparing the directory before and after). The brief's literal
verify line, `ORCH_DIR=$(mktemp -d) python3 bin/adopt.py --dry-run`, exits **6** with "the snapshot
is missing" — correct behaviour on an empty dir, not a demo of the classification. For a real print
in a scratch dir:

```bash
d=$(mktemp -d); mkdir -p "$d/state"
cp state/snapshot.json state/queue.json "$d/state/"
ORCH_DIR=$d python3 bin/adopt.py --dry-run          # the table above; nothing written
ORCH_DIR=$d python3 bin/adopt.py && md5sum "$d/state.json" && ORCH_DIR=$d python3 bin/adopt.py
```

## Concerns for the next milestone

- **The eligible pool is 0, and it is not adoption's fault**: #380 has no spec, #300 waits for #297,
  #297 waits for #299, #299 waits for the 6 units on `src/edit/mod.rs`, #261 needs a design, #301 is
  not work, #125 is his. With `MAX_OPEN_PRS=6` and 9 of ours open, the loop has to be working the
  open PRs anyway (§plan decision 2) — adoption makes that measurable rather than debatable.
- **Adoption does not delete anything, but `issues`/`prs` are replaced, not merged**: the file that
  is written is exactly the open snapshot, so a closed issue **leaves** `issues.json` on the next run
  (tested) — right per §7.1 (GitHub is the truth), and it means a merged issue's `reads` and notes go
  with it. Slots are the opposite: a slot whose branch has no worktree any more is **kept and
  reported** as a warning, never pruned, so a number is never silently handed to another branch. If
  pruning issues is not wanted, the alternative is a `closed_at` field and a `state: closed` entry;
  not invented here.
- **`bin/adopt.py` was edited by another session at 14:59:56, one second after this agent's last
  write**: the change is `orphan` → `waiting` instead of `working` (with the §5 reasoning above). I
  kept it — it is the better reading — and `test_a_slot_for_a_branch_that_is_gone_is_reported_not_pruned`
  now pins it. Nothing else in the file differs from what this agent wrote. Another session also
  committed the tree mid-flight (73e9a2f, cc6bbac), so the last edits of this task are **uncommitted**
  in the working tree (`bin/adopt.py`, `tests/test_adopt.py`, the gitfacts fixture and this report).
- **`bin/select.py` (M8) re-derives the verdict and only falls back to adopt's**: its `classify()`
  repeats the deps rulings and checks `blocked` before `issue["verdict"]`, and its `blocked` arm does
  not ask whether the blocker is still open — today that agrees with adopt (#299 is open), the day
  #299 closes it would keep saying `blocked` where adopt says `taken`. The contracts say it: a rule
  that lives in two scripts stops being a rule and becomes a rumour. Adopt already writes `verdict`
  per issue; the selector should read it rather than classify again.
- **`bin/snapshot.py` (M2) and `bin/triage.py` (M3) landed while this was written**; adopt consumes
  their real output (16 PRs, 16 findings) and the shape matched on the first run, no adapter.
- **Two orders differ on #261 only** (see 3). If the maintainer prefers the brief's literal order,
  it is one line in `classify()` and the `deps.json` `needs_design` entry for #261 becomes dead.
- The manifest was not measured: adoption reserves no bytes (`manifest_bytes: 0`), that is M8's.
