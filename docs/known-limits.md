# Known limits

Nothing here is a bug to fix in a sprint; each is a fact measured on 2026-12-01 that shapes the
design. When one stops being true, delete the line and say so in `docs/plan.md`.

## The upstream's CI cannot gate us

`vdirienzo` has pull-only permission on `TomasDJo/solidcraft-woodwork`. A PR from the fork sits in
`action_required` with **zero jobs** until the maintainer approves the workflow run, and it cannot
be self-approved. So the gate is **local**; the upstream's CI is a second opinion that arrives
late, never a precondition.

The fork's Actions **is** enabled (`enabled:true`), so a fork-side CI gate is possible — but
`build.yml` only triggers on `push` to `main`/`develop` and on `pull_request`. Gating a
`fix/*` branch through it needs either a staging PR inside the fork or a `workflow_dispatch`
workflow carried by every branch (and then the branch differs from the reviewed tree). Revisit
only if the local gate exceeds ~10 minutes.

## The e2e suite is serialized by a 30 s limit

A cabinet's run can pass the plugin's 30 s limit when several e2e runs share the CPUs. Every slot
therefore uses `WOODWORK_TEST_JOBS` derived from `SLOTS` (2 for one slot), and the full
`build.py` takes a heavy token: **one at a time**.

## The manifest is a shared, depleting budget

The 64 KiB cap applies to the **packed** manifest as written: `json.dumps(d,
ensure_ascii=False, separators=(",",":"))` on the **built** `dist/woodwork/plugin.json`. On
`develop` that is 62 392 bytes, 3 144 free, while the known backlog asks for ~2 430. The
orchestrator reserves bytes per in-flight issue and refuses one that does not fit; it never
publishes over the cap.

`dist/woodwork/plugin.json` in the checkout was 61 521 on 2026-12-01 — **stale**. Any measurement
rebuilds first.

## Labels lag; PRs do not

11 of 18 open issues carry `in progress`, most without an open PR. The label says what an issue is
about, not who holds it. The claim is decided from open PRs, branches and the fork's heads.

## A second writer can move a branch, and the loop never vouches for it

Two sessions were observed writing the same worktrees on 2026-11-30 (`#262`, `#328`). Every push
names the fork head the loop vouches for (`W:fork_expect`, `--force-with-lease`), and `publish.py`
stops with `6` ("another writer") when the fork holds anything else. Nothing re-vouches by itself.
An advance never does, take never does (it re-checks the fork lease and takes nothing when the
fork moved, NR-1), and adopt does only while `fork_expect` is null and the worktree's head **is**
the fork head (`work.vouchable`).

So a push by someone else stops the item: `rebase` and `take` wait on `fork_unmoved`, and the
publications on `fork_expect_known`. After `STALL_AFTER_S` the item escalates with a question that
names the way out: look at the fork, sync the worktree with it (pull it, or push what is yours by
hand), then `python3 bin/work.py vouch <key>` and `python3 bin/work.py resume <key>`. `vouch`
refuses unless the measured head equals the fork head, and it refuses while a fix round is open
(NR-4): abandon the round first with `python3 bin/work.py move <key> --node waiting --why T`,
which gives its findings back to the queue. That is the price of never force-pushing over a
commit nobody vouched for.

## A fix round stops when its accepted fix leaves the worktree

Accepting a fix records its head and tree (`round.fix_head`, `round.fix_tree`). Until the round
is published and closed, publish-update and rebase wait on `fix_in_worktree` (signal 54): the fix
head must still be an ancestor of the worktree's head, or the worktree's tree must be the fix's
tree, which publish's squash keeps. A `git reset` or a checkout that drops the fix stops the
round. After `STALL_AFTER_S` the item escalates with the sha and the two ways out: restore the fix
(`git cherry-pick <sha>`, or reset to it), or abandon the round with `python3 bin/work.py move
<key> --node waiting --why T`. A rebase inside the round carries the fix forward only when the
round's diff still applies in reverse to the rebased head (`work.fix_changes_in`). A conflict
resolved so that the fix's lines or their surroundings changed fails that check, and the item
escalates for a human to look: conservative by design. Outside a rebase no rule reads the diff,
so a later commit that edits the fix away is judged by the gates alone.

## An untracked file makes every gate unknown

"Dirty" has one definition (`rules.DIRTY_ARGV`: `git status --porcelain --untracked-files=normal`),
used by the gates, the publisher, the measure and the agent wrapper. A worktree with an untracked
file that `.gitignore` does not cover is dirty, so the fast gate and the e2e gate report it as
`unknown` (exit 6) — never red, because it says nothing about the committed tree — and the item
waits, then escalates as stalled. When a product test or `build.py` leaves such a file on every run,
every gate of every item is unknown until the file is ignored: the fix belongs in the product's
`.gitignore`, not in the orchestrator.

## A local claim publishes only after its branch is pushed

The first publication names the fork head the loop vouches for (`--expect-remote`, the B3 lease),
and it is decided only once that head is known. With the default `CLAIM_MODE=draft-pr` the claim's
push gives it. With `CLAIM_MODE=local` there is no fork branch before the first publication, so
nothing records the head: the item waits at its first publication and then escalates as "fork_expect
is unknown". Push the branch by hand (`git push <fork-remote> <branch>`); the next adopt records its
head and the publication goes on.

## Signals are guarded by start time where pidfd is missing

A lease names its process by pid, start time (`/proc/<pid>/stat` field 22) and boot id. Signals go
through a pidfd (`os.pidfd_open`, Linux ≥ 5.3, Python ≥ 3.9) that is checked again once open, so
a pid reused between the check and the signal is refused. Where `pidfd_open` is missing or refused
(`ENOSYS`, `EINVAL`, `EPERM`), the start-time checks alone guard the signal, reported once on
stderr, and `bin/preflight.sh` reports it as UNKNOWN "start-time fallback". The window that
remains is a pid reused within the microseconds between the second start-time read and the
`kill(2)`. The kernel never reuses a pid that a live process group or session still holds.

A v1 slot whose process was alive at the migration recorded no start time, so the migration took
the pid's identity as `/proc` gave it then: it becomes a `v1-legacy` lease. Such a lease is **never
signalled**: `pause --freeze`, `pause --stop` and `resume` skip it and report it
(`skipped:v1-legacy`), and still exit 0, because a refusal would make every resume fail for as long
as that process lives (NR-2). So a pause neither freezes nor stops a v1 process: end it by hand if
it must not run. Its lease ends only when the process does (pid gone or reused) or on a reboot.

## Implement and review are human work (D3), and so is everything without a model

`implement` and `review` are `modo: manual`: the loop writes the brief and a manual task, and a
human does the work and records it (`bin/work.py record`). `fix` and the other agent nodes are
manual too while their `MODEL_*` is unset or the literal `manual`, and while their provider cools
down after `PROVIDER_MANUAL_AFTER` failures. Today no `MODEL_*` is set, so every agent step is a
human's.

`MANUAL_SLOTS=1` keeps one such task open at a time (apart from `SLOTS`, the agents' leases). A
round that waits for the slot escalates after `STALL_AFTER_S`, naming the task that holds it.
Finishing or parking that task frees the slot.

## Findings from before v2 wait for a human (B6)

The first v2 triage set a cutoff (`marks.triage.legacy_before`, the `fetched_at` of the snapshot it
read). Every CodeRabbit finding created at or before it is queued `legacy: true, stale: true`, and
so is every `new` task v1 had queued: about 49 on 2026-12-01. A legacy task never enters a fix
round, so nothing posts thirty public replies on the first day. They are listed for a human by
`python3 bin/task.py list --legacy --new` and by the daily report. Fix one by hand, dismiss it with
its reason, or let the loop take it in the next round with `python3 bin/task.py promote <id>`.

## A process frozen inside a state transaction holds the state lock

`pause --freeze` stops whole process groups. A wrapper stopped in the middle of its heartbeat —
one short state transaction — keeps `locks/state.lock` until it runs again, and every lock holder
waits for it. So `resume` sends its CONT **first**, then thaws. `lease.py thaw` waits at most
`THAW_LOCK_WAIT_S` (3 s) for the lock and exits 6 rather than hang; the loop then stays paused,
and `resume` can be run again. The agents run again from the first CONT, so the retried thaw
credits the frozen time only up to that CONT (`lease.py thaw --until`, NR-14), never the time
they ran since.

## An unreadable pause marker is a freeze

`locks/loop-paused` that exists but does not parse is read as `freeze` (NR-15, kept on purpose):
a pause nobody can read is of unknown strength, and freezing is the strongest level that loses
nothing, since CONT undoes it. The reaper then freezes deadlines, a wrapper that binds waits
instead of running, and even a soft `pause` over it signals as a freeze, because a pause never
lowers the marker. `loop_pause.sh` writes its marker to a temporary file and renames it, so it
never leaves one garbled itself; a garbled marker comes from an edit outside the loop.
`bash bin/loop_pause.sh resume` thaws and continues the agents and removes it.

## The emergency stop does not wait for a stuck pause lock

`pause` and `resume` wait up to 60 s for `locks/loop-pause.lock`. `pause --stop` waits 5 s, then
writes its marker and sends TERM without the lock, and exits 1 to say it did (NR-18). A resume
that still held the lock re-reads the marker before it removes it, and keeps the stop.

## A draft PR with an open round escalates at the gate

Fix rounds run on any open PR of ours, drafts included. A draft is not published, and the
publication edges of an open round lead only to `publish-update` (a round never takes the new-issue
lane's `publish --first`), so such an item has no edge out of `gate` or `gate-e2e` and escalates as
stalled. A human readies the draft, or publishes by hand, and resumes.

## The claim's check reads one page of open PRs

`work.py claim --check` re-reads GitHub's open pull requests in one page of 100. With 100 or more
open, one page cannot prove that none holds the issue, so the check exits 6 rather than guess.

## Pictures cannot be validated

`tests/test_docs.py` checks that every picture exists and is referenced; it never re-renders or
compares, so a stale picture passes CI. The review node is the only defence for a user-visible
change; a change that alters geometry may need a regenerated `docs/images/*.png` that no test can
catch.

## The issue pool is small and depends on the maintainer

Between 2026-11-30 and 2026-12-01 the maintainer rewrote nine issue bodies and closed five
issues. A brief built on an older body is invalid: the snapshot keeps a `sha256` of every body
and a change re-opens the brief.

## A headless run needs a model with credit, and a zero exit proves nothing

Measured on 2026-12-01 17:54 UTC: `opencode run --standalone --auto --format json` with the
machine's default model answered `provider.quota` (HTTP 402, "can only afford 8789 of the 64000
tokens") and with `minimax/MiniMax-M3.1-Flash` answered a 429, "Token Plan usage limit reached".
**Both came back with exit code 0.** So:

- `bin/dispatch.py` reads the verdict from the **stream** (`"type":"error"` is a failure, and a
  missing `status:` line is `unknown`), never from the exit code;
- `MODEL_IMPLEMENT` / `MODEL_REVIEW` must name a model whose provider has credit on this machine;
  the policy lives in `config.env`, and `bin/preflight.sh` cannot see the quota — the first
  dispatch is the check.

Until a provider has credit, the orchestrator's durable half works (snapshot, adopt, triage,
select, gate, publish, the graph) and the dispatching half waits. That is an external limit, not a
bug in this repo.

## Disk is not the constraint here

The worktrees and target dirs live under `/home` (421 GB, 232 GB free on 2026-12-01), not on the
47 GB root. A slot's `target/` is about 1–2 GB; the 15-minute e2e and the 30 s plugin limit are the
real constraints.

## Nothing here edits the tracked `CLAUDE.md`

It is the upstream's file; editing it pollutes every PR. Agent process notes live in this repo.
