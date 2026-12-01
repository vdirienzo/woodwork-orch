# Contracts — the rules every script of this orchestrator obeys

This file is the interface between the scripts. A change here is a change to all of them.
It exists because the other orchestrator (`solidcraft-orch`) learned that a rule that lives in
two scripts (a `jq` here, a loop there) stops being a rule and becomes a rumour.

## 1. Layout

```
bin/          the scripts (python3 for logic, bash only for thin entry points)
docs/         the design, these contracts, the known limits
briefs/       one brief per task: the input an agent reads, written by the orchestrator
reports/      one report per task: what the agent measured and decided
tests/        fixtures + unit tests. NO test touches the network or the real repo
state/        the runtime state, one file per concept (git-ignored)
state.json    the artifact: state/ merged, rebuilt after every write (git-ignored)
history.jsonl append-only action log (git-ignored)
locks/        loop-paused, slot-<n>, heavy-build (git-ignored)
gates/        one verdict per slot and per sha (git-ignored)
targets/      one CARGO_TARGET_DIR per slot: a cache, rebuilt by cargo (git-ignored)
logs/         transcripts and cron logs (git-ignored)
```

The repo holds **code**; a machine's state never enters it (`.gitignore` is authoritative).

## 2. Environment (all paths come from a variable WITH a default)

| variable | default | what it is |
|---|---|---|
| `ORCH_DIR` | `$HOME/Projects/woodwork-orch` | this repo |
| `WOODWORK_REPO` | `$HOME/Projects/solidcraft-woodwork` | the product checkout (never written by the crons except through git in a worktree) |
| `WT_DIR` | `$WOODWORK_REPO/.worktrees` | one worktree per slot |
| `LOOP_DIR` | `$ORCH_DIR` | kept for parity with the other orchestrator; the loop lives here |
| `UPSTREAM_REPO` | `TomasDJo/solidcraft-woodwork` | `owner/name` of the upstream |
| `FORK_REPO` | `vdirienzo/solidcraft-woodwork` | `owner/name` of the fork (every push goes here) |
| `FORK_REMOTE` | `fork` | the git remote name of the fork in `WOODWORK_REPO` |
| `BASE_BRANCH` | `develop` | the base of every pull request |
| `GH_BIN` | `gh` | the GitHub CLI to use. A test points it at a stub OUTSIDE the PATH |

`grep -rn '/home/user' bin/ | grep -v ':-/home/user'` must be empty: only a default may carry an
absolute path.

## 3. Policy (`config.env`, never committed; `config.env.example` is the template)

| key | default | meaning |
|---|---|---|
| `SLOTS` | `1` | **agents that may work at once**. One by default; the state machine parks the rest |
| `MAX_OPEN_PRS` | `6` | with more of our PRs open, the loop runs no NEW issue: it works the open ones |
| `MAX_TURNS` | `40` | turns of one agent before the node escalates instead of spending |
| `MANIFEST_CAP` | `65536` | the packed manifest cap, in bytes |
| `E2E_GATE` | `before-publish` | `before-publish` \| `every-push` \| `geometry-only` |
| `CLAIM_MODE` | `draft-pr` | `draft-pr` (visible, survives the machine) \| `local` |
| `MODEL_IMPLEMENT` | *unset* | `provider/model`, passed to `opencode run -m` |
| `MODEL_REVIEW` | *unset* | ditto; a different model from the implementer is allowed |
| `MODEL_TRIAGE` | *unset* | ditto |

A repo that pins a model breaks on a machine whose provider differs: the policy lives in
`config.env`, never in code.

## 4. Exit codes — `6` is not `1`

| code | meaning |
|---|---|
| `0` | the thing was done and verified |
| `1` | a real, actionable failure |
| `2` | usage |
| `6` | **could not check** (GitHub unreadable, gate cut short, no verdict for this sha) |

A check that could not run is **never** reported as a red and **never** as a green. Every script
that receives `6` from a child propagates it.

## 5. The state — one file per concept

`state/` is the runtime state; `state.json` is their merge. Every write goes through
`bin/state.py`, which rebuilds `state.json` and appends one line to `history.jsonl`.

```
state/policy.json    the effective policy (config.env read once, then recorded)
state/issues.json    {"<n>": issue}
state/prs.json       {"<n>": pr}
state/snapshot.json  the last GitHub read (bin/snapshot.py); a cache, not the truth
state/queue.json     [task, ...]   what a human or a bot asked for
state/answers.json   {"<id>": parked_question}
state/slots/<n>.json slot
```

### issue

```json
{
  "number": 299,
  "title": "Edit and Apply settings: replay end panels, fillers and connector bolts",
  "labels": ["in progress"],
  "state": "open",
  "body_sha256": "…",
  "updated_at": "2026-11-30T…Z",
  "files": ["src/edit/mod.rs", "src/lib.rs"],
  "blocked_by": [356, 358],
  "manifest_bytes": 0,
  "claim": {"kind": "none|draft-pr|branch|maintainer", "pr": null, "branch": null},
  "verdict": "free|taken|blocked|maintainer|not-work|needs-design|spike|stale-label",
  "reads": "free"
}
```

`verdict` is the selector's classification, `reads` is the state machine's:
`free` → `claimed` → `briefed` → `implementing` → `reviewing` → `gated` → `published` → `merged`.

### pr

```json
{
  "number": 377,
  "title": "Cabinet: back rails and bottom rails …",
  "author": "vdirienzo",
  "head": "fix/306-304-rails",
  "base": "develop",
  "draft": false,
  "sha": "de43cbc…",
  "pushed_at": "2026-12-01T…Z",
  "files": ["src/cabinet/mod.rs", "…"],
  "closing_issues": [306, 304],
  "ours": true,
  "open_findings": 0,
  "gate": {"verdict": "green|red|unknown", "sha": "…"},
  "holds": [304, 306]
}
```

### slot

```json
{
  "n": 1,
  "state": "idle|preparing|working|reviewing|gating|publishing|waiting|closing",
  "issue": 299,
  "branch": "fix/299-replay-extras",
  "worktree": "/…/.worktrees/fix-299-replay-extras",
  "target_dir": "/…/targets/slot-1",
  "pid": 12345,
  "sha_pushed": "05ba411…",
  "node": "implement",
  "turns": 7,
  "started_at": "…",
  "heartbeat": "…"
}
```

An issue **parked** (PR open, waiting on the maintainer) keeps its data but frees the slot:
`slot.state = "idle"`, `issue.holds = "waiting"`. **`SLOTS` bounds agents, not issues in flight.**

### task (queue)

```json
{
  "id": "cr-379-2",
  "kind": "coderabbit|maintainer|review|gate|question",
  "pr": 379,
  "issue": null,
  "path": "tests/cases/settings-*.json",
  "line": 12,
  "created_at": "2026-12-01T…Z",
  "body_sha256": "…",
  "source_url": "https://github.com/…",
  "status": "new|taken|done|dismissed",
  "note": "why it was dismissed"
}
```

### parked question

```json
{
  "id": "q-357-1",
  "kind": "question",
  "pr": 357,
  "asked_at": "…",
  "question_sha256": "…",
  "answer": null,
  "answer_at": null
}
```

## 6. The snapshot (`bin/snapshot.py` → `state/snapshot.json`)

One read of GitHub, reused by every node for `SNAPSHOT_MAX_AGE_MIN` (default 15) minutes. A
truncated listing is **blind, not empty**: the collector pages until the API count is reached and
records the count.

```json
{
  "schema": 1,
  "fetched_at": "2026-12-01T12:00:00Z",
  "counts": {"issues_open": 18, "prs_open": 15},
  "issues": [{"number": 380, "title": "…", "labels": ["enhancement"], "body": "…",
              "body_sha256": "…", "comments": 2, "updated_at": "…", "created_at": "…"}],
  "prs": [{"number": 377, "title": "…", "author": "vdirienzo", "head": "fix/306-304-rails",
           "head_repo": "vdirienzo/solidcraft-woodwork", "base": "develop", "draft": false,
           "sha": "de43cbc…", "created_at": "…", "updated_at": "…", "mergeable": true,
           "files": ["src/cabinet/mod.rs"], "closing_issues": [306, 304]}],
  "issue_comments": {"380": [{"id": 1, "author": "TomasDJo", "created_at": "…",
                              "body": "…", "url": "…"}]},
  "pr_comments": {"379": [{"id": 2, "author": "coderabbitai[bot]", "created_at": "…",
                           "path": "tests/cases/settings-1.json", "line": 12,
                           "body": "…", "url": "…"}]},
  "pr_reviews": {"379": [{"id": 3, "author": "coderabbitai[bot]", "submitted_at": "…",
                          "state": "COMMENTED", "body": "…", "url": "…"}]},
  "checks": {"379": {"conclusion": "action_required", "status": "completed"}}
}
```

Rules: bodies are kept verbatim (truncated at 200 000 chars, and the truncation is flagged);
every body carries a `sha256` so a change is detectable; `fetched_at` is always UTC ISO-8601.

Amendments made while building it (2026-12-01), each because a consumer needed the field:

| field | why |
|---|---|
| `prs[].pushed_at` | the head commit's committer date — the line a finding is NEW against (triage) |
| `prs[].body`, `body_sha256` | the closing line and the body read-back (publish, verify) |
| `issue_comments["<pr number>"]` | GitHub stores a PR's conversation under `issues/<n>`; that is CodeRabbit's third source |
| `pr_comments[].original_line` | an *outdated* finding keeps `line: null` and only `original_line` survives |
| `body_truncated` | a truncated body says so, so nobody measures a sha256 of a half body |
| `mergeable` | read with one `GET pulls/<n>` per PR; it is `null` until GitHub computes it, and a node must not read `null` as `true` |

A **truncated listing is never written to the snapshot**: the snapshot keeps the last complete read,
`truncated: true` is printed on stdout and the exit is `6`. A blind list must not become a cache.

## 7. Truth and idempotency

1. **GitHub is the truth; `state/` is a cache.** Every node re-reads what it acts on. An entry
   that says "open" for a merged PR is worse than a missing entry.
2. **Publish is idempotent by head branch**: `bin/publish.py` looks for an open PR whose
   `head == branch` **before** it creates one. A crash between `gh pr create` and the state write
   must not produce a second PR.
3. **A verdict is per sha.** A gate verdict for another commit is `unknown`, never green.
4. **`dist/` is stale by nature.** Any manifest measurement rebuilds first; never read the
   committed `dist/`.
5. **A branch that another writer may have moved.** Before squashing or force-pushing, compare
   `git ls-remote --heads fork <branch>` with the sha this orchestrator expects there. If it
   differs, stop with `6` and report: another session (or a human) is on that branch. The truth is
   the **fork's** head, not the local one: a fix round legitimately has a local head the fork does
   not carry yet.
6. **Two modes, one entry point.** `bin/publish.py` opens a pull request (idempotent by head,
   body validated first) and `--update` squashes and pushes a fix round **under an existing one**;
   it never opens a second pull request for the same head.

## 8. Claims

- `CLAIM_MODE=draft-pr`: the claim is a **draft PR** whose body carries `Closes #N` — the same
  thing Woodwork's own claim bot reads (`scripts/claim/claim.js`), so the maintainer sees it and
  it survives the machine. The PR is passed to ready only by the publish node, after the review
  and the gates.
- A claim lapses in the bot after 72 h without a pull request. Our draft **is** the pull request,
  so the 14-day idle rule applies: the orchestrator re-touches or abandons, never silently keeps.
- The label `in progress` is **not** a claim: it lags (11 of 18 issues carry it today, most
  without an open PR). The claim is decided from PRs and branches, not labels.

## 9. Publishing is irreversible

`vdirienzo` has pull-only permission upstream: an issue can be created and commented, **never
edited**. So:

1. The body is validated against the repository's own `pr-checks.yml` **before** the PR exists:
   one line matching `(closes|fixes|part of|refs) #N` or `^No issue: .+`, and — when the diff
   touches `src/` or `plugin.json` — `![`, `<img`, or a line starting with `No picture: `.
2. `gh pr create --body-file <file>` (never `--body @file`, which stores the literal `@path`).
3. `gh api -X PATCH` to edit a body later; `gh pr edit` fails on this repo (GraphQL deprecation).
4. The body is read back after the call and compared byte for byte.

## 10. Nodes and the graph

`workflow.json` declares the nodes, their inputs, their exit codes and the edges. JSON, not YAML:
stdlib only, and the validator cannot disagree with the reader about what a line means.
`bin/workflow.py` validates it (with a **negative** test: a broken graph must fail), `--signals`
prints the vocabulary and `--next` prints the eligible node against the state on disk. The agent's
loop stays a loop; the orchestrator's flow is this graph.
