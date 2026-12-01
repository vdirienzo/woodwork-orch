# PR #340 — the fix round the orchestrator chose

**Why this and not an issue.** On 2026-12-01 `bin/select.py` found **no free issue**: 12 of the 18
open issues are held, 2 blocked, 2 without a design, 1 the maintainer's, 1 not work. The only
candidate with no holder (#380, "Torsion Box top option") is a feature request from an end user
with no specification, and the repository's rule is that the issue body is the spec. So the loop
did what it is built to do: it worked the highest-priority **task**, a CodeRabbit finding on one of
our open pull requests.

## The finding

`cr-340-4756532939` — `src/lib.rs:2218`, posted 2026-12-01T15:30:46Z, **36 minutes after** the last
push of PR #340, so it had never been read.

> `cutlist::hardware` reads the whole `design["timeline"]` independently of `ours`, so a handle
> feature of a body the user made is still counted as a `Knob`.

## Verified against the code, then reproduced

`cutlist::hardware` took `measure` = `{"bodies": our_bodies}` (already Woodwork's) but read
`design["timeline"]` **unfiltered**. The unit test written first —
`a_handle_of_the_users_own_body_is_not_hardware` — failed with `Pull, 128 mm` qty **2** where 1 is
right, which is the finding reproducing exactly.

## The fix

The ownership of a feature now uses the cut list's own rule: the `<Cabinet> Side L` bodies name the
cabinets, and a feature or body under one of them is Woodwork's. With **no** cabinet named (a
design of a worktop alone) nothing is attributable, so nothing is dropped: under-counting screws is
worse than one extra.

`docs/usage.md` already promised this ("the hardware of Woodwork's own parts only, so a body you
added yourself is not counted as a leg either"): the sentence was true for bodies and false for
timeline features. It is true now, so no doc change was needed.

## The gate

| check | result |
|---|---|
| `cargo fmt --check` | clean |
| `cargo clippy --all-targets -- -D warnings` | clean |
| `cargo test` | **430 passed**, 0 failed |
| manifest | 62 399 / 65 536 (+0 against `origin/develop`) |
| examples / generated / help links | ok |
| base | **6 commits behind** `develop` — a warning, not a red |
| `python3 build.py` | **PASS**, 648 s, manifest 62 399 (the gate's model, byte for byte) |

`bin/gate.py` reported **RED on `examples/` and `docs/banner.png`** on the first run: it diffed
against `origin/develop`, which had moved, so the base's own commits read as the branch's. Fixed in
the gate (merge-base, and "behind" is its own warning) — the tool was wrong, not the change.

## Published

Squashed to one commit (`193a30a`) on the branch's merge-base, `git add -A`, the tree verified
against the reviewed head (`git diff --stat c1418e0 HEAD` = the fix only), and pushed with
`--force-with-lease=fix/334-cutlist-scope:c1418e0`.

## Closed

Answered in the thread (`discussion_r4758959549`) with the sha and the numbers, and the queue entry
is `done` with the note (`bin/task.py done`). Re-running the triage keeps that status: a task that
is closed is not offered again.

## What this exercise proved missing

`bin/publish.py` could only **open** a pull request; a fix round on an open one had to be done by
hand. It now has `--update` (squash and push under the existing PR, never a second one), tested,
and the lease is checked against **the fork's** head rather than the local one.
