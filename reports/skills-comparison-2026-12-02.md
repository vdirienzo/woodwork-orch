# Skills comparison: upstream agent instructions vs. the orchestrator

Date: 2026-12-02. Scope: read-only comparison. No product code, no PR #395, no loop tick was
changed. The only file written is this report.

## Sources and freshness

- Upstream product: `/home/user/Projects/solidcraft-woodwork`, fetched with
  `git fetch origin --prune`; authoritative ref is `origin/develop` at `c908921`.
- Read from `origin/develop`: `AGENTS.md`, `CONTRIBUTING.md`,
  `.github/workflows/pr-checks.yml`, `.github/workflows/claim.yml`, and all six
  `.agents/skills/*/SKILL.md`.
- Branch audit: `origin/main` is older (merge #375, 2026-12-01) and lacks the newer instruction
  work; `feat/125-cabinets-panel` and `next/cabinets-panel` are older branches; `pictures/295` and
  `pr-media` are media branches with no instruction changes. No branch is newer than
  `origin/develop` on these files.
- Open PRs #379 (adds a `tests/cases/` rule to `CONTRIBUTING.md`) and #356 (replaces
  `AGENTS.md`'s "no backwards compatibility yet" with a migration rule) touch instruction files
  but are **not merged**. I treat them as proposals, not current rules.
- Local worktree
  `/home/user/Projects/solidcraft-woodwork/.worktrees/fix-392-cutlist-mesh-budget` already has
  the latest `AGENTS.md` and `.agents/skills/` (diff against `origin/develop` is empty), but the
  orchestrator's implement/review prompts do not point the agents at them.

---

## What the developer changed

| Commit | Area | What changed |
|---|---|---|
| `25d2291` (#351, 2026-11-30) | `.github/workflows/claim.yml`, claim bot | `/claim` and `/unclaim`; a PR that references an issue also claims it; claims lapse after 72 h without a PR and 14 days without a push. |
| `211f9fb` (#353, 2026-12-01) | `AGENTS.md`, `CONTRIBUTING.md`, `.agents/skills/` | The shared agent contract: hard rules, docs index, skill router, and the six skills. `CONTRIBUTING.md` now says "Using an AI agent? Point it at `AGENTS.md`". |
| `0736d40` (#389, 2026-12-02 11:24) | `AGENTS.md`, `CONTRIBUTING.md`, `pr-checks.yml`, triage | **Accepted-only**: only an issue labelled `accepted` may be claimed/built; an outside contributor's PR for an unaccepted issue fails `pr-checks`. |
| `7b817c5` (#390, 2026-12-02 12:48) | `pr-checks.yml`, `AGENTS.md`, `CONTRIBUTING.md`, new `woodwork-screenshots` skill, `scripts/pr_shots.py`, `scripts/dialog_shot.py` | PR body needs a picture **before and after** (or one and `No before:`, or `No picture:`); the skill renders and uploads to the fork's `pr-media` branch. |
| `0f83802` (#381) / `bb763f6` (#373) | CodeRabbit, nightly | One CodeRabbit review per PR, not on every push; nightly pre-release of `develop`. |

The developer's instruction is now a **three-layer contract**: `AGENTS.md` (hard rules and
router), `CONTRIBUTING.md` (human-facing version), and a task-specific `SKILL.md` that an agent
must read. Our prompts currently reproduce a subset of `AGENTS.md` but do not route the skills.

---

## Gap table

Legend: "required" means an explicit hard rule in `AGENTS.md`/`CONTRIBUTING.md` or a check in
`pr-checks.yml`; "suggested" means a skill's operational advice. I do not treat suggestions as
hard requirements.

| Developer recommends | What we do | Gap / conflict | Concrete fix (file + change) |
|---|---|---|---|
| **Accepted-only work.** `AGENTS.md:12`: "Work only on an issue labelled `accepted` (the maintainer decides first)." `CONTRIBUTING.md:23`: "Only an issue labelled `accepted` can be claimed." `woodwork-contributing/SKILL.md:15-16`: "An issue without the `accepted` label can't be claimed, and a PR for it fails the PR checks: don't start on it." | `bin/select.py:139-153` classifies an issue as `free` unless a human put it in `deps.json`; `bin/adopt.py:269-313` does the same; `bin/work.py:1251-1292` `claim_check` checks only that the issue is open, no other PR holds it, and the open-PR cap. No code reads the `accepted` label. `state.json` shows #385 and #386 as `free` with `needs-triage`. `docs/first-run.md:123-126` already documents this as a known gap. | **Hard conflict.** Our loop can select, claim, implement and publish #385/#386 even though upstream `pr-checks` will reject the PR. | `bin/select.py`: in `classify()`, after the deps checks, require `accepted` in `labels`; return `("needs-triage", "no accepted label: the maintainer decides first")`. `bin/work.py`: in `claim_check()`, read `doc["labels"]` and `Refused("#N is not accepted...")`. Add the same guard in `bin/adopt.py` for consistency. Update `docs/contracts.md` §8 and `docs/first-run.md:123-126`. Add tests to `tests/test_select.py` and `tests/test_work.py`. No human override: the developer says only accepted. |
| **Claim with `/claim` and verify the bot assignment.** `AGENTS.md:12-14`: "Claim it before working on it: comment `/claim`, check that the bot assigned you (or, if GitHub refused the assignment, replied \"Claimed by\" and labelled it `in progress`)". `CONTRIBUTING.md:28-30` repeats it. `woodwork-contributing/SKILL.md:17-21`: "comment exactly `/claim` ... check that the bot assigned you ... Don't start on an issue someone else holds." | `docs/contracts.md:210-218` makes the claim a draft PR whose body says `Closes #N`; `workflow.json:213-217` says the same. `bin/work.py:1251-1292` checks open PRs that reference the issue, but never posts `/claim`, never reads assignees, and never reads a `Claimed by` comment. `docs/first-run.md:51-79` opens the draft PR by hand then records it. | **Partial conflict, not a fatal one.** `CONTRIBUTING.md:32-33` also says "A PR that references a free issue that way claims it by itself", so our draft-PR claim is compatible with the bot. But we skip the developer's stated `/claim`/assignment check, so we can race a human who commented `/claim` but has not opened a PR yet; our check only sees existing PRs. | `bin/work.py claim_check()`: before opening the draft, POST `/claim` (or read assignees and issue comments) and refuse if another login holds it or the bot replied "Claimed by <other>"; after opening, re-read the issue and verify the assignment/label. Record the bot's response. Update `docs/contracts.md` §8 to say the draft PR is the durable claim vehicle, but `/claim` is still posted and checked. |
| **PR title: `Area: what the user now gets`; no issue number, no `feat:`/`fix:`.** `AGENTS.md:24-25`: "PR title: `Area: what the user now gets`, plain words, no issue number (the merge adds it), no `feat:`/`fix:`". `CONTRIBUTING.md:40`; `woodwork-contributing/SKILL.md:35-38` adds "present tense ... Area is what a user recognises ... no emoji." | `workflow.json:257-259` passes `--title {title}`; `bin/workflow.py:2957-2977` resolves `{title}` from `W:title`; `bin/adopt.py:300` sets `W:title` from the **issue title**; `bin/publish.py:952-953` only requires a non-empty title. There is no format or semantic validation, and `publish` never patches the title of an existing draft. | **Hard rule not enforced.** For a typical bug issue, the title describes the bug, not "what the user now gets". Current #395 is exactly this: `Cut list: a board with hundreds of holes stops the cut list (mesh over the plugin budget)` (the old failure), while the commit says the board "is listed at its box". CodeRabbit may not catch the semantic difference. | `bin/publish.py`: add `validate_title()` (non-empty; has an `Area:` prefix; no `#\d+`; no `feat:`/`fix:`), and a `patch_title()` call on the draft-ready path (same `gh api -X PATCH` pattern as `patch_body`, `publish.py:618-631`). Add a `Title:` line to the implementer's `pr-body.md` (or a `pr-title.txt`) and read it instead of `W:title`. For #392, set the final title before `publish`, e.g. `Cut list: a board with hundreds of holes is listed at its box`. |
| **PR body has `Closes #N` (or `Fixes`/`Part of`/`Refs`) or `No issue: <reason>`.** `AGENTS.md:21-22`; `pr-checks.yml:35-38`. | `bin/publish.py:252-256` validates exactly this before creating/readying; `reports/work/issue-392/pr-body.md:8` has `Closes #392`. | **No conflict for the issue line.** Our validator matches the current check. The only nuance is that `publish` owns the body, so the implementer's `pr-body.md` must be the final text (it is for #392). | Keep. When adding `Title:` to `pr-body.md`, keep the `Closes #392` line and the picture line in the same file. Update `docs/contracts.md:225-228` only for the picture geometry (next row). |
| **Before/after pictures for `plugin.json`/`src/` changes; use the screenshots skill and the fork's `pr-media` branch.** `AGENTS.md:21-23`: "a picture before and one after (or one and `No before: <reason>`, or `No picture: <reason>`) when it touches `plugin.json` or `src/`". `woodwork-contributing/SKILL.md:44-49`; `woodwork-screenshots/SKILL.md:8-9` and `54-63`: "This commits the pictures to the `pr-media` branch of your remote `origin`, which must be **your fork** ... Never push pictures to the upstream repository." | `bin/publish.py:94` defines `PICTURE` as any `![`, `<img`, or `No picture:` line; `publish.py:257-259` accepts a single picture with no `No before`. Current upstream `pr-checks.yml:43-48` requires **two** pictures, or one plus `^No before:`, or `No picture:`. Our implement/review prompts never mention the screenshots skill. In our checkout `origin` is **TomasDJo** and `fork` is **vdirienzo**, while `scripts/pr_shots.py:107-123` hardcodes `origin`, so following the skill literally would fetch/push the upstream `pr-media` branch. | **Two hard conflicts.** (1) Our pre-publication validator is weaker than upstream: it will approve a one-picture body that upstream then rejects. (2) The screenshots skill's `--upload` would push to the wrong remote in our clone and violates "never push pictures upstream". The picture **line** is a hard rule; actually rendering is a skill instruction and may be replaced by `No picture` when nothing is visible. | `bin/publish.py`: mirror `pr-checks.yml:43-48` exactly — count `![`/`<img`; require `>=2`, or `>=1` plus a line starting `No before:`, or a `No picture:` line. Update `docs/contracts.md:227-228`. Add a `bin/shots.py` wrapper (or a `GIT_CONFIG`/remote override) that renders with `scripts/pr_shots.py` but pushes to `fork`'s `pr-media`, never `origin`; add a guard that refuses if the remote resolves to `TomasDJo/solidcraft-woodwork`. Add the screenshots skill to the implementer reading list. For #392, `No picture` is valid (text-only cut list/CSV/PDF change), but the current draft body is still only `Closes #392`; see the current-run section. |
| **Docs: `docs/usage.md` for a visible change, the area's `docs/dev/*.md`, `README.md` for a new function.** `AGENTS.md:33-34`, `AGENTS.md:85-86` ("Read only the `docs/dev` file for the area you change; update it in the same PR"); `woodwork-contributing/SKILL.md:28-29` (also `PLAN.md` ticked). | `prompts/implement.md:9-12` tells the implementer to read only `docs/dev/<area>.md`; `prompts/implement.md:58-63` requires that doc, `docs/usage.md` for visible changes, and a `PLAN.md` tick when listed. `prompts/review.md:30-31` checks the same. But `bin/brief.py:186-189` derives "Read first" only from the PR's files and finding paths; on a new implement there is no PR yet, so #392's brief listed only `docs/dev/known-limits.md`, not `docs/dev/cutlist.md`. No prompt mentions the docs index or `AGENTS.md`. | **Mostly aligned in the prompts, broken in the brief.** The brief does not reliably name the area doc before the first push, and does not carry the docs index. | `bin/brief.py:areas()`: parse `docs/dev/...`/`docs/usage.md` references from the issue's "Where" section and/or the issue body, and always include `docs/usage.md` for a visible change. Add `AGENTS.md`, `CONTRIBUTING.md`, and the skill paths to the "Read first" list (see the skills row). Keep `PLAN.md` conditional as the developer's skill says "ticked" only when the issue is in it. |
| **Tests: every fix/function has a test that fails without it; unit test in the module's `tests.rs`; a case in the area's **existing** `tests/test_<function>.py` when it shows in real geometry; "never a file per bug".** `AGENTS.md:29-31`; `woodwork-tests/SKILL.md:8`, `24-25`, `31-32`. | `prompts/implement.md:16-24` and `prompts/fix.md:23-26` require the failing test and a unit test in `tests.rs`, and a case in `tests/` for geometry. `prompts/review.md:27-28` checks "a unit test ... and a case in `tests/`". None says "existing file, one file per function, never a file per bug". | **Partial gap.** A fixer could add `tests/test_<bug>.py`; a reviewer would not object because the prompt only says "`tests/`". | Add the exact sentence from `AGENTS.md:30-31`/`woodwork-tests/SKILL.md:24-25` to `prompts/implement.md`, `prompts/fix.md`, and `prompts/review.md`. Add a review finding for a new per-bug test file. |
| **"Done" definition.** `AGENTS.md:51-54`: "Done is: `python build.py`, fmt and clippy green; PR checks green; every CodeRabbit thread answered; the body has the issue line and the picture line; `docs/usage.md` updated for a visible change. Report it as \"open, not merged\"." `woodwork-review-loop/SKILL.md:37-40`: "green, every thread answered, description still true. Report \"open, not merged\" and stop: the maintainer merges." | `prompts/implement.md:58-68` defines only "one commit / push / report"; `prompts/review.md:58-62` returns two verdicts; `prompts/fix.md:94-101` defines `status: DONE` as tasks and commands, not PR checks/CodeRabbit/body. The loop's publish/reply nodes handle the mechanics, but no prompt or brief states the developer's Done gate. | **Process gap, not a CI conflict.** The agents can return `DONE` without the PR being green or every CodeRabbit thread answered; the loop may handle it later, but the agent's own final message is not aligned. | Add a `## Done` block to `prompts/implement.md` and `prompts/review.md` quoting `AGENTS.md:51-54`; require `status: DONE` only after fmt/clippy/build, PR body issue+picture lines, and (after publish) every CodeRabbit thread answered. Have the orchestrator/report say "open, not merged". The fix prompt already defers the publication; keep that, but say a fix is not Done until its round's replies are posted by the loop. |
| **No local paths, personal names or emails in code/docs/tests/commits/posts** (only a GitHub noreply in `Co-authored-by`). `AGENTS.md:46-47`; `woodwork-contributing/SKILL.md:49` adds "No private paths or names in [pictures]." | No implement/review/fix prompt mentions this. `prompts/review.md:35-37` lists traps but not paths/names/emails. The orchestration's own report paths are outside the worktree, which is good, but nothing stops a test/doc/commit from containing `/home/user` or a name. | **Hard rule not checked.** | Add the rule to `prompts/implement.md`, `prompts/fix.md`, and `prompts/review.md`; add a review/gate grep of the diff for `/home/`, `/Users/`, common email patterns, and absolute paths. Exempt the noreply `Co-authored-by` trailer. |
| **Never bump a version in a PR.** `AGENTS.md:45`; `woodwork-contributing/SKILL.md:32`. | `prompts/implement.md:40` says "Do not bump the plugin version"; `prompts/fix.md:59` says "no version bump". `prompts/review.md` has no version check. `bin/gate.py:286-300` actually permits `solidcraft-workshop.json` to change when `plugin.json`'s version moved, and never reds a version bump. | **Rule stated to the implementer, not enforced.** A version bump can pass review and gate. | Add a gate check (or review finding) that `plugin.json`'s `version` equals the merge-base's; keep the `solidcraft-workshop.json` exception only for a maintainer release. Add "check the version did not move" to `prompts/review.md:33-37`. |
| **No new dependencies (only `serde_json` and `wit-bindgen`); no abstractions for one use; a deliberate shortcut gets a `ponytail:` comment.** `AGENTS.md:41-42`. | `prompts/implement.md:41` and `prompts/fix.md:59` say "No new dependencies"; `prompts/review.md` does not check `Cargo.toml`, one-use abstractions, or `ponytail:`. | **Partial gap.** One of the two agents most likely to introduce a dependency (the fixer) is told, but the reviewer is not. The abstraction/shortcut rules are absent everywhere. | Add to `prompts/review.md` a check of `Cargo.toml`/`Cargo.lock`, new one-use abstractions, and a missing `ponytail:` comment. Keep the implement/fix text. |
| **Manifest stays within what the app's dialog can draw, packed under 64 KiB, every help link to a real heading: `tests/test_manifest.py`.** `AGENTS.md:35-36`; `docs/dev/plugin-platform.md`. | `prompts/implement.md:38-40` says 64 KiB and "3 138 bytes free" and points at `bin/budget.py`; `prompts/review.md:33-34` says measure the manifest; `bin/gate.py:238-267` measures the packed budget and checks help links, but not the dialog drawability or `tests/test_manifest.py`. | **Mostly aligned; two gaps.** The hardcoded "3 138 bytes free" is a snapshot and can go stale; the dialog-draw rule and the test file are not named to the agents. The gate does not run `tests/test_manifest.py` (the full `build.py` does, in the e2e lane). | Remove the fixed free-byte number from `prompts/implement.md:38`; say "measure with `bin/budget.py` and stay under `MANIFEST_CAP`". Add "within what the dialog can draw" and `tests/test_manifest.py` to `prompts/implement.md` and `prompts/review.md`. Keep the gate's budget/link checks. |
| **No `unwrap`, `expect` or `panic` in `src/` outside tests.** `AGENTS.md:39-40`: "Never crash: no `unwrap`, `expect` or `panic` in `src/` outside tests; return an `Err` with a message naming the fix". | `prompts/implement.md:30-31` and `prompts/fix.md:52-53` say "No `unwrap`, `expect` or `panic` **in plugin code that user input or an app reply can reach**"; `prompts/review.md:35` says "`unwrap` on input". | **Real conflict.** Our rule is narrower than the developer's: an `unwrap` on a value that is not user input/app reply is still forbidden upstream. | Change all three prompts to the exact upstream wording: no `unwrap`/`expect`/`panic` in `src/` outside tests. Make the reviewer grep all of `src/` and exclude `#[cfg(test)]`/tests modules, not just "input" paths. |
| **A new function goes into `examples/kitchen.py` in the same branch, rerun; redraw the banner when the cabinets look different.** `AGENTS.md:72-73`; `woodwork-contributing/SKILL.md:28-29`. | `prompts/implement.md:32-37` calls `examples/` the canary ("if your change does not use a new default, `git diff ... examples/` must be empty") and does not tell the implementer to add a new function to `examples/kitchen.py`. `prompts/review.md:32` says "`examples/` did not move (the canary)". `bin/gate.py:277-283` marks **any** `examples/` change red (`check_examples`). | **Hard conflict for the next new function.** A new function must change `examples/kitchen.py`, but our gate and review would reject it as a canary violation. It does not affect the #392 bugfix, which should not touch `examples/`. | Add "a new function goes in `examples/kitchen.py`; rerun it" to `prompts/implement.md:58-63`. Change `bin/gate.py:check_examples` to allow an `examples/` change when the issue/PR is a new function (e.g. an explicit `--allow-examples`/issue label or a brief fact), otherwise keep the canary red. Change `prompts/review.md:32` to "`examples/` did not move **unless this issue adds a function**". |
| **Skills: "read the one for your task" and the router table.** `AGENTS.md:100-111`; `CONTRIBUTING.md:3-4` ("Point it at `AGENTS.md`: the hard rules, and skills in `.agents/skills/`"); each skill says "Read `AGENTS.md` ... first". | `prompts/implement.md:9-12` reads only the brief, one `docs/dev` file, and the code. `prompts/review.md:9-12` reads the brief, report, and diff. `prompts/fix.md:12-16` reads the brief, area docs, and the finding. `bin/brief.py:354-355` emits only `docs/dev/...` and `known-limits`. `docs/init.md:67-68` tells the orchestrator to use `prompts/*.md`, not the product skills. | **The central gap.** The product worktree contains the skills, but our implement/review/fix agents are never told they exist. They therefore work from a partial copy of the rules in our prompts. | Add a fixed "Product rules" reading list to all three prompts and to `bin/brief.py`'s "Read first": `AGENTS.md`, `CONTRIBUTING.md`, `.agents/skills/woodwork-contributing/SKILL.md`, `.agents/skills/woodwork-tests/SKILL.md`; for fix also `woodwork-review-loop`; for visible changes also `woodwork-screenshots`. Update `docs/init.md:67-68` to say the subagent reads the product `AGENTS.md` + skills, not only `prompts/`. |
| **No backwards compatibility yet: no migration code unless the issue asks.** `AGENTS.md:43-44`. | No implement/review/fix prompt mentions migration/backwards compatibility. Open PR #356 proposes replacing this rule, but it is not merged; current `develop` still says no migration. | **Gap, low urgency for #392/#385/#386.** A fix could add migration code the maintainer did not ask for. Do not adopt #356's text until it merges. | Add to `prompts/review.md` and `prompts/implement.md`: "no migration/backwards-compatibility code unless the issue asks; old designs may need rebuilding." Watch #356; if it merges, update to its wording. |

### Rules where our older instruction is still valid

- **One branch, one PR, into `develop`; no stacked chains.** Our `BASE_BRANCH=develop`,
  `docs/contracts.md:57`, and the implement/fix "one branch, no checkout/switch" rules match
  `AGENTS.md:19-20`. The fact that our implementer does not open the PR (the publisher does) is
  a division of labour, not a conflict with the developer's "one PR" rule.
- **No merging/labelling your own PR.** Our implement/fix prompts forbid GitHub writes; `publish`
  only creates/readies. `AGENTS.md:48` is satisfied.
- **Do not hand-edit generated files.** Our `prompts/implement.md:32-37` and
  `prompts/fix.md:54-57` match `AGENTS.md`'s "build.py owns them" and the `examples/` canary,
  except for the new-function `examples/kitchen.py` exception above.
- **Draft-PR claim.** `CONTRIBUTING.md:32-33` explicitly allows a PR that references a free issue
  to claim it, so our `CLAIM_MODE=draft-pr` is compatible; the gap is the missing `/claim` and
  assignment check, not the draft PR itself.
- **`No picture:` for #392.** `pr-checks.yml:43` skips the picture geometry when the body has a
  `No picture:` line, and the screenshots skill says "Nothing visible (a refactor, a CI change):
  a line `No picture: <reason>` instead." #392 changes text in the cut list/CSV/PDF and the run
  message, with no dialog or model change, so `No picture` is valid. A cut-list screenshot would
  be nicer, but the developer does not require it here.

### Which skill applies to which node

| Node | Product material it must read | Why |
|---|---|---|
| claim (operator/human) | `AGENTS.md`, `CONTRIBUTING.md`, `woodwork-contributing/SKILL.md` | accepted gate, `/claim`, branch, draft PR. `woodwork-issues` is for writing issues and does not apply. |
| implement | `AGENTS.md`, `CONTRIBUTING.md`, `woodwork-contributing`, `woodwork-tests`; `woodwork-screenshots` when the change is visible | hard rules, PR title/body/branch, tests. `woodwork-review-loop` starts after a push, so it is not the primary implement skill. |
| review | `AGENTS.md`, `CONTRIBUTING.md`, `woodwork-contributing`, `woodwork-tests`; `woodwork-screenshots` when checking the body | spec + quality, test conventions, PR rules. |
| fix | `AGENTS.md`, `CONTRIBUTING.md`, `woodwork-contributing`, `woodwork-tests`, `woodwork-review-loop`; `woodwork-screenshots` if a finding needs a new picture | CodeRabbit findings, test-first, no push/comment from the fixer, review-loop rules. |
| takeover | `woodwork-takeover` + the above | only when finishing someone else's PR; not the #392 path. |

---

## High-impact conflicts for the current run

### #392 (draft PR #395)

- **Accepted:** #392 carries `accepted` (and `bug`), so the accepted-only rule is satisfied. Do
  not stop #392 for that reason.
- **Claim:** the draft PR #395 is the claim vehicle; #392 is not held by another PR. The missing
  `/claim`/assignment check is a process weakness, not a blocker for this already-open draft.
- **Title — must change before `publish` if we follow the developer's rule.** #395's title is
  the issue title: `Cut list: a board with hundreds of holes stops the cut list (mesh over the
  plugin budget)`. It has the `Area:` shape and no issue number/`feat:`, so the mechanical checks
  pass, but it describes the old failure, not "what the user now gets". The branch's commit
  message (`Cut list: a dense board meshed coarser, or listed at its box (#392)`) is closer.
  Replace the PR title before readying it, e.g.
  `Cut list: a board with hundreds of holes is listed at its box`. Our `publish` does not patch
  the title of an existing draft (`publish.py:637` only passes `--title` on create), so this must
  be a manual patch (via `gh api -X PATCH`, per `docs/contracts.md:230`) or a small `publish`
  change first.
- **Body:** #395 currently says only `Closes #392`, so its `pr-checks` run is red on the picture
  marker. That is expected and not a separate conflict: `reports/work/issue-392/pr-body.md`
  already has the final shape (`Closes #392` plus `No picture: ...`), and the publisher's
  draft-ready path patches the body from that file. Do **not** hand-edit #395 now; let `publish`
  do it. If the run is paused before publish, the red check is cosmetic, not a claim failure.
- **Review reading list:** the current review subagent was told to read `prompts/review.md`, not
  `AGENTS.md`/the skills. For this one run, add `AGENTS.md` and `woodwork-tests`/`contributing`
  to its inputs so it can catch the version/deps/unwrap/paths rules that our prompt omits. This
  is a prompt change, not a product change.
- **Screenshots:** not needed for #392; `No picture` is allowed. Do not force a model screenshot
  for a text-only cut-list change.

### #385 and #386 (queued next)

- **They may not be worked.** Both currently carry `enhancement, needs-triage` and **not
  `accepted`**. The developer is unambiguous: "Only an issue labelled `accepted` can be claimed"
  (`CONTRIBUTING.md:23`) and "an issue without the `accepted` label can't be claimed, and a PR for
  it fails the PR checks: don't start on it" (`woodwork-contributing/SKILL.md:15-16`).
- Our `state.json` currently calls both `free`; `select.py` would pick one once capacity allows.
  Right now `MAX_OPEN_PRS=12` and 11 of ours are open, so after #392 is published the cap blocks a
  new pick; that is accidental protection, not a rule. `docs/first-run.md:128-131` says the cap
  will be raised to 14 to start #385/#386 — **do not do that until the accepted gate is in
  `select`/`claim`**.
- **Immediate mitigation (choose one):** (a) add the accepted gate to `bin/select.py` +
  `bin/work.py` before raising the cap, or (b) put #385/#386 in `deps.json` under
  `needs_design`/`not_work` until they are accepted. (a) is the real fix; (b) is a one-line
  human stopgap.
- **Do not** ask the maintainer to label them accepted just to keep the queue moving; the
  developer says the maintainer decides first, and the issue may be declined.

### What can wait

- Screenshot automation and the `pr-media` remote wrapper can wait until a PR actually has a
  visible model/dialog change. #392 does not.
- The semantic title validator, the docs-index/brief enrichment, the test-convention wording,
  the Done block, the no-local-path/no-deps/no-version review checks, and the `examples/`
  new-function exception are all important but do not block #392.
- The `#356` migration wording is a proposal, not current `develop`; do not apply it yet.
- The full `tests/test_manifest.py` coverage is already in the full `build.py` e2e lane; adding a
  fast-gate check can wait.

---

## Recommended edits to the orchestrator, by impact

1. **Add the accepted gate (highest impact; before any new claim).**
   - `bin/select.py:139-153`: require `accepted` in the issue labels; return `needs-triage`
     otherwise. Keep the human `deps.json` overrides above it.
   - `bin/work.py:1251-1292`: read `doc["labels"]` in `claim_check`; refuse an unaccepted issue.
   - `bin/adopt.py:269-313`: mark unaccepted issues `needs-triage` for consistency.
   - Update `docs/contracts.md` §8 and `docs/first-run.md:123-126`; add tests.
2. **Put the product skills on every agent's reading list.**
   - `prompts/implement.md:9-12`: add `AGENTS.md`, `CONTRIBUTING.md`,
     `.agents/skills/woodwork-contributing/SKILL.md`, `.agents/skills/woodwork-tests/SKILL.md`,
     and `woodwork-screenshots` for visible changes.
   - `prompts/review.md:9-12`: add the same (minus screenshots unless checking the body).
   - `prompts/fix.md:12-16`: add `AGENTS.md`, `CONTRIBUTING.md`, `woodwork-contributing`,
     `woodwork-tests`, `woodwork-review-loop`.
   - `bin/brief.py:186-189` and `354-355`: emit those fixed files in "Read first", plus the
     area `docs/dev` from the issue's "Where" and `docs/usage.md`.
   - `docs/init.md:67-68`: say the delegated implementer/reviewer reads the product
     `AGENTS.md` and skills, not only `prompts/*.md`.
3. **Align `publish.py` with the current `pr-checks.yml` and title rule.**
   - `bin/publish.py:252-260`: replace the single `PICTURE` test with the two-picture /
     `No before` / `No picture` logic from `pr-checks.yml:43-48`.
   - Add `validate_title()` and `patch_title()`; read the title from a `Title:` line in
     `pr-body.md` (or a `pr-title.txt`) instead of blindly using the issue title.
   - Update `docs/contracts.md:225-228` to match.
4. **Make screenshots safe in our clone.**
   - Add a `bin/shots.py` (or an env-aware wrapper) that renders via `scripts/pr_shots.py` but
     pushes the `pr-media` ref to `fork`, never `origin`; refuse if `origin` resolves to
     `TomasDJo/solidcraft-woodwork`.
   - Add `woodwork-screenshots` to the implementer brief and a "Before and after" section to the
     `pr-body.md` template; require `No picture:` with a reason when nothing is visible.
   - Never run `scripts/pr_shots.py --upload` raw in this checkout.
5. **Verify the claim, not just the absence of a PR.**
   - `bin/work.py claim_check`: post `/claim` or read assignees/comments; refuse another holder;
     after opening the draft, verify the bot's assignment/`Claimed by`/`in progress`. Update
     `docs/contracts.md` §8. Keep draft-PR as the durable claim.
6. **Bring the hard-rule wording in line with `AGENTS.md`.**
   - `prompts/implement.md:30-31`, `prompts/fix.md:52-53`, `prompts/review.md:35`: exact "no
     `unwrap`/`expect`/`panic` in `src/` outside tests".
   - Add no local paths/names/emails, no version bump, no new dependencies, no one-use
     abstractions/`ponytail:`, and no migration unless asked, to the review checklist (and the
     implement/fix prompts where relevant).
7. **Fix the new-function path.**
   - `bin/gate.py:check_examples`: allow the required `examples/kitchen.py` change for a new
     function; keep the canary red for a change that does not use a new default.
   - `prompts/implement.md:58-63`: add `examples/kitchen.py` and "rerun it" for a new function;
     `prompts/review.md:32`: exception for a new function.
8. **Add the test convention and the Done block.**
   - `prompts/implement.md`, `prompts/fix.md`, `prompts/review.md`: "one file per function; add a
     case to the existing `tests/test_<function>.py`; never a file per bug."
   - `prompts/implement.md` and `prompts/review.md`: the `AGENTS.md:51-54` Done gate, ending
     "open, not merged".

---

## Bottom line

The largest conflict is not a wording difference: **we can start work on an issue the developer
has not accepted**, because neither `select`, `adopt`, nor `claim_check` reads the `accepted`
label. #392 is safe (it is accepted); #385 and #386 are not, and must not be started. The second
largest is that **our agents are not told to read the product skills at all**; they follow a copy
of the rules in `prompts/*.md` that omits the claim procedure, the title rule, the screenshot
skill, the test-file convention, and several hard review rules. The third is a concrete
publishing mismatch: our `publish` body validator is weaker than the current `pr-checks`
(two pictures / `No before`), and the screenshots skill would push to the wrong remote in this
clone (`origin` is upstream, not the fork).
