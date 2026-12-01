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

## A second writer can move a branch

Two sessions were observed writing the same worktrees on 2026-11-30 (`#262`, `#328`). The
orchestrator compares `git ls-remote --heads fork <branch>` with the sha it last pushed before any
squash or force-push, and stops with `6` when they differ.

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
