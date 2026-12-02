# Loop v2: the specification (the interface between the v2 owners)

Status: **v2.3 final**, 2026-12-01, branch `fix/loop-graph-v2`, written against `c6ce49f`. v2.3
applies QA's code review round 2a of the engine (`/tmp/ww-team/code-review-2a.md`) with the
orchestrator's rulings (§11.7), then QA's verification of the fixes, its new findings (NR-1…
NR-23) and the ruling on signal 54 (the end of §11.7). The code had converged on v2.3 before that
(the full suite green, 30 suites); the last blocks of §11.7 name what the owners still land. The report of the whole v2 work is `reports/loop-v2-report.md`. v2.1 applied
the QA review of the spec (`/tmp/ww-team/spec-review.md`: B1–B7, M1–M17, Minor 1–30, cuts O1–O2;
O3 withdrawn, O4 rejected, §11.5) and the ops notes. v2.2 applies the orchestrator's rulings on QA's
code review, round 1 (`/tmp/ww-team/code-review-1.md`), the foundation fixes it asked for, and the
deviations the owners reported since v2.1 (§11.6). The per-owner changelog is
`/tmp/ww-team/spec-changes-v2.1.md` (with its v2.2 sections).
The source of truth for the work is `reports/loop-graph-audit.md` (findings F01…F77, decisions
D1…D7). Every rule below is normative ("must"). This document is the **only** interface between the
owners of §8: when two owners touch the two sides of an API, the API is written here, and a
disagreement between this file and code is a bug in the code (or a question for the tech lead,
never a silent local choice).

| § | what | who reads it first |
|---|---|---|
| 0 | principles and the references they come from | everybody |
| 1 | state model v2: files, schemas, one writer per field, versions, migration | everybody |
| 2 | `bin/state.py` v2 API | everybody (tech lead implements) |
| 3 | `bin/lease.py` API (+ `bin/rules.py`, the shared pure rules) | runner, agents, ops, engine |
| 4 | `workflow.json` v2: schema and the full catalog | engine (writes it), everybody |
| 5 | evaluation semantics of `bin/workflow.py` | engine, runner |
| 6 | the runner: ticks, exit-code policy, agents, manual mode, pause, heavy lane, logs | runner, agents, ops |
| 7 | per-script change specs, one per owner, and the new environment variables | each owner |
| 8 | ownership map and every cross-owner contract | everybody |
| 9 | traceability: finding → section → owner → test | QA |
| 10 | test plan (unit, fake world, crash/reboot/pid reuse, regressions) | QA |
| 11 | deviations from the register, new findings, open questions | orchestrator |

Notation. `W:` is `state/work/<key>.json:`, `S:` is `state/snapshot.json:`, `Q:` is
`state/queue.json`, `A:` is `state/answers.json`, `M:` is `state/marks.json:`, `SEL:` is
`state/selection.json:`, `B:` is `state/backoff.json:`, `SL:` is `state/slots/<n>.json:`, `P:` is
`state/policy.json:`. `workflow.json` always spells the full path. All timestamps are UTC ISO-8601
`YYYY-MM-DDTHH:MM:SSZ`. "sha" is a 40-hex commit id, "tree" a 40-hex tree id.

---

## 0. Principles (each one is applied where it is cited)

| principle | the rule here | reference |
|---|---|---|
| level-triggered reconciliation | every decision is a pure function of the state on disk, re-read for every step; no event queue, no in-memory plan | Kubernetes controllers |
| observedGeneration | a node records the **versions of the inputs it consumed** (`marks`), even when it changed nothing; "stale" is **inequality**, never clock order | Kubernetes `status.observedGeneration` |
| idempotent activities | every node may run twice; an outcome already recorded is not recomputed (the engine *advances* without re-running) | Temporal activities |
| start-to-close and heartbeat timeouts | an agent lease has a deadline (`timeout_s`) and a heartbeat TTL; either one expires the lease | Temporal activity timeouts |
| retry policy | exit `1` is an attempt (bounded by `reintentos_max`), exit `6` is a backoff (never an attempt) | Temporal RetryPolicy |
| leases | `holder`, `acquired_at`, `heartbeat` (renewTime), `ttl_s` (leaseDurationSeconds) | Kubernetes `coordination.k8s.io/Lease` |
| full jitter | `delay = U(0, min(cap, base·2^(n−1)))` | AWS Architecture Blog, *Exponential Backoff And Jitter* (2015) |
| race-free signalling | identity (pid + start time + boot id) checked, then a **pidfd** is opened and re-checked; signals go through the pidfd or to the group whose leader is that pidfd's process | Linux `pidfd_open(2)` (5.3), `pidfd_send_signal(2)` (5.1) |
| overlap control | `flock -n` per cron job, one lock per lane, one state lock (EX writers, SH readers) | `flock(1)`, `flock(2)` |
| structured decision log | one `decide` JSON line per decision the runner acts on | — |

Invariants every owner preserves (QA asserts them in the fake world, §10.2):

- **I1** every write of `state/` goes through `bin/state.py`; **I2** one writer per field (§1.4);
- **I3** at most `SLOTS` agent leases and at most `MANUAL_SLOTS` **live** manual tasks of agent nodes
  at once — an open task holds a manual slot while its item is open and still at the visit it was
  made for (v2.3, RN-3: a task its item moved past, or of a closed item, holds nothing; one of an
  unreadable item still holds it) — and at most one agent work (a lease or a live manual task) per
  subject (M3); **I4** a verdict is never used for another tree; **I5** while paused only
  `efecto: observa` nodes run; **I6** exit `6` never counts an attempt and is never reported green
  or red; **I7** nothing deletes a worktree, a branch, a target dir, a work record or a result;
- **I8** progress: after a node run that exited `0`, the same `(node, subject, sha, visit)` is never
  decided again (§5.6).

---

## 1. State model v2

### 1.1 Files

| concept | file | merged into `state.json` as | writer(s) (per field in §1.4) |
|---|---|---|---|
| policy | `state/policy.json` | `policy` | `state.py init`; runner (each tick, only when it changed) |
| issues | `state/issues.json` | `issues` | adopt |
| prs | `state/prs.json` | `prs` | adopt |
| queue | `state/queue.json` | `queue` | triage (coderabbit/maintainer tasks), task.py (status, `promote`), runner (manual/question tasks), adopt (one question task when it cannot tell an item's PR, QA-I-05), work.py (`claim` closes its claim task, `resume` closes questions, `close_item` dismisses an item's open tasks; close.py calls it) |
| answers | `state/answers.json` | `answers` | runner (the question record), work.py `answer` (`answer`, `answer_at`), brief (`consumed_at`, informational) |
| snapshot | `state/snapshot.json` | **not merged**; `snapshot_at` | snapshot |
| marks | `state/marks.json` | `marks` | each global observer writes its own key (adopt, triage) |
| selection | `state/selection.json` | `selection` | select (a new pick, `consumed_*` reset to null), work.py `claim` (`consumed_*`) |
| attempts | `state/attempts.json` | `attempts` | runner; work.py `resume` (clears) |
| backoff | `state/backoff.json` | `backoff` | runner; work.py `resume` (clears) |
| budget | `state/budget.json` | `budget` | gate |
| work | `state/work/<key>.json` | `work.<key>` | §1.4 |
| slots | `state/slots/<n>.json`, n ∈ 1..SLOTS | `slots.<n>` | `bin/lease.py` (called by runner, agent_run, close, and loop_pause through its CLI); the v1→v2 migration (§1.7) writes the first free leases |
| results | `state/results/<lease>.json` | `results.<lease>` (only pending results live here) | agent_run / work.py `record` (creation; **write-once**: later writes may set only `consumed_at` and `refused`, `state.RESULT_MUTABLE`), runner (`consumed_at`, `refused`, then the move to `archive/results/`) |
| archive | `state/archive/<group>/<name>.json` | **not merged** | `state.archive()` only: work.py `migrate` (group `slots-v1`), runner (group `results`) |

Files outside `state/` that the loop writes: `gates/<key>/<sha>/{fast,e2e}.json` (gate, gate_e2e),
`briefs/work/<key>/r<round>-<node>.md` (brief), `reports/work/<key>/…` (agents, humans),
`logs/…` (runner, agent_run), `locks/…` (§6.1). `briefs/work/` and `reports/work/` are runtime
output and must be added to `.gitignore` (owner: ops).

### 1.2 Names `state.py` accepts

| pattern | example | merged | `delete()` allowed |
|---|---|---|---|
| a concept of §1.1 | `queue` | yes (snapshot: no) | no |
| `slots/<n>`, `^slots/[1-9][0-9]{0,3}$` | `slots/1` | yes | yes, unless the lease is `leased`/`draining` |
| `work/<key>`, `^work/[a-z][a-z0-9-]{0,62}[a-z0-9]$` | `work/pr-340` | yes | no |
| `results/<lease>`, `^results/[A-Za-z0-9][A-Za-z0-9._-]{0,126}$` | `results/L20261201T183012-pr-340-fix-7f3a` | yes | no — moved by `archive()` once consumed |
| `archive/<group>/<name>`, `^archive/[a-z0-9-]{1,32}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` | `archive/slots-v1/7` | no | no (written by `archive()` only) |

Anything else is refused with exit `2` (usage) and nothing is written. Names are validated by regex
before any path is built, so `work/../x` cannot escape `state/`.

**Item keys** (`bin/rules.py`, §3.2): `pr-<n>` for an item created from an open PR of ours,
`issue-<n>` for an item created from an issue (a claim, or a `fix/<n>-*` branch without a PR),
`branch-<slug>` otherwise (slug: the branch lower-cased, every char outside `[a-z0-9]` → `-`,
squeezed, stripped of leading/trailing `-`, ≤ 56 chars). **A key never changes**: an `issue-380` item that later gets PR #401 keeps
its key and records `pr: 401`. Uniqueness invariants: one open item per `branch`, one per `pr`.

### 1.3 Schemas

Unchanged concepts keep their contracts §5 shape; the additions are listed. A reader must accept
a missing new field (old files on disk) and treat it as `null`/absent.

**policy** — the effective policy, recorded by the runner at each tick from the environment
(`paths.sh` + `config.env`). Keys: `SLOTS, MAX_OPEN_PRS, MAX_TURNS, MANIFEST_CAP, E2E_GATE,
CLAIM_MODE, MODEL_IMPLEMENT, MODEL_REVIEW, MODEL_TRIAGE, MODEL_FIX, DISPATCH_NUDGES,
AGENT_TURN_TIMEOUT_S, ROUND_TASKS_MAX, ROUNDS_MAX, CLAIM_IDLE_DAYS, SNAPSHOT_MAX_AGE_MIN,
PROVIDER_MANUAL_AFTER, E2E_TEST_JOBS, E2E_GEOMETRY_PATHS, MANUAL_SLOTS, STALL_AFTER_S,
TRIAGE_MAX_AGE_MIN, BACKOFF_BASE_S` (`rules.POLICY_KEYS` holds each default). An unset `MODEL_*` is
recorded as `null`, except `MODEL_FIX`, which falls back to `MODEL_IMPLEMENT`; the literal value
`manual` (any case) is recorded as is and forces that agent node manual (D2, `rules.agent_model`), so
`MODEL_FIX=manual` makes fix manual while implement runs automatically. A value that is not a
number is recorded as its default (as v1); a number below its minimum and a value outside its enum
(`E2E_GATE`, `CLAIM_MODE`) are recorded **as written** — `rules.policy_from_env` never guesses —
so the engine sees the unknown value (`e2e_required` None, for example) and never routes on it.
All three are reported by `rules.policy_problems`, which raises the policy question (B7, §6.2).

**issues** (adopt) — v1 shape plus: `work` (the key of the open item holding it, or `null`);
`reads` now **is that item's node** (`"free"` when none: F49); `manifest_bytes` is the positive
delta the gate measured for that item (`budget.items[<key>].delta`, 0 when unmeasured: F71).

**prs** (adopt) — v1 shape plus: `state: "open"` (every entry of `prs.json` is open; a PR that
leaves is handled by `close`, F19), `work` (item key or `null`), and `gate` is now **derived** from
`W:verdicts.fast` when its tree is the PR head's tree, else `{"verdict": "unknown", "sha": <pr sha>}`.

**snapshot** — contracts §6 unchanged, one amendment required by F45: every `pr_comments[]` entry
carries `in_reply_to_id` (the REST field, `null` for a thread's first comment).

**queue task** — v1 fields plus the ones below; `kind` gains `manual` and `question` (and `gate`
stays reserved/unused). Existing tasks without the new fields read as `stale: false`,
`legacy: false`, `taken_by: null`, and `source` as `rules.task_source` infers it.

```json
{"id": "cr-340-4756532939", "kind": "coderabbit", "pr": 340, "issue": null,
 "path": "src/lib.rs", "line": 2218, "created_at": "2026-12-01T15:30:46Z",
 "body_sha256": "…", "source_url": "https://github.com/…", "status": "taken", "note": "",
 "source": "inline", "stale": false, "legacy": false,
 "taken_by": "pr-340", "taken_at": "2026-12-01T19:02:11Z", "done_sha": null}
```
```json
{"id": "man-fix-pr-340-c1418e0-v3", "kind": "manual", "node": "fix", "subject": "pr-340",
 "visit": 3, "sha": "c1418e03e4846e62ec3831e981f3e4a8009d7700", "retry": 0, "pr": 340, "issue": 334,
 "path": null, "line": null, "created_at": "…", "status": "new", "note": "",
 "reason": "MODEL_FIX is not set (D2)",
 "instruction": "Fix the findings of round 1 of PR #340 (brief: briefs/work/pr-340/r1-fix.md) …",
 "brief": "briefs/work/pr-340/r1-fix.md",
 "record": "python3 bin/work.py record pr-340 fix --status DONE --task cr-340-4756532939=fixed"}
```
```json
{"id": "q-pr-340-gate-v4-n1", "kind": "question", "node": "gate", "subject": "pr-340", "visit": 4,
 "n": 1, "pr": 340, "issue": 334, "created_at": "…", "status": "new", "note": "",
 "reason": "gate failed 3 times (reintentos_max 2): …", "resume": "python3 bin/work.py resume pr-340"}
```

| field | writer | meaning |
|---|---|---|
| `source` | triage | `inline` (a review comment on a line: `pulls/comments`), `review` (a review body: `crrev-*`), `conversation` (an issue comment) — how reply.py and brief.py address the finding (M9); `rules.task_source(task)` reads it, and infers it for a task queued before triage wrote it |
| `stale` | triage | the finding is older than the last push and not answered (F46): queued, lower priority |
| `legacy` | triage, once per task (true: created at or before `M:triage.legacy_before`; every v1 `new` CodeRabbit task gets it in the first v2 run); `task.py promote <id>` (false) | a finding from before the loop's first v2 triage (B6): queued `stale: true, legacy: true`, listed for a human (`task.py list --legacy`, report.sh), never taken by a round (`rules.tasks_ready_for`) |
| `taken_by`, `taken_at` | task.py (`take --item` → the key; `take <id>` → `"humano"`) | who holds it |
| `done_sha` | task.py `done --item` | the published sha that addressed it |
| `node, subject, visit, sha, retry, n, reason, instruction, brief, record, resume` | runner | manual and question tasks only (`instruction`: the node's rendered `manual` text, §5.7; `retry`: the k of the id; `n`: the question's count) |

Ids (built by `bin/rules.py`, M7, M8):
- manual `man-<node>-<subject>-<sha7|none>-v<visit>[-r<k>]` — `rules.manual_task_id(node, subject,
  sha, visit, retry=k)`, k = the number of queue tasks (any status) whose id **is** the base id or
  `<base>-r<j>` — never "starts with": `…-v30` is not a retry of `…-v3` (v2.2, the engine's
  reading) — so a closed task never blocks a new one (B2); the global `claim`: visit 0, sha `none`;
- question `q-<subject>-<node>-v<visit>-n<n>`, global node `q-<node>-n<n>` — `rules.question_id(subject,
  node, visit, n)`, n = 1 + the number of question tasks already queued for that (subject, node, visit);
- the policy question `q-policy-<first 8 hex of the sha256 of the sorted problems>` (§6.2);
- the record question `q-<key>-record-v0-n<n>` — `rules.question_id(key, "record", 0, n)`, node
  `record` — for a work record the engine cannot use (v2.3, M-8, §6.10);
- the ask record (in `answers`) `ask-<subject>-v<visit>` — `rules.ask_id(subject, visit)`.

**answers** (one entry per question asked by `ask`):

```json
{"ask-pr-340-v5": {"id": "ask-pr-340-v5", "kind": "question", "subject": "pr-340", "node": "fix",
  "visit": 5, "pr": 340, "source": "agent", "about": null,
  "asked_at": "…", "question": "…", "question_sha256": "…",
  "answer": null, "answer_at": null, "consumed_at": null, "task": "man-ask-pr-340-c1418e0-v5"}}
```
`source` ∈ `agent` (a BLOCKED/NEEDS_CONTEXT result, F52) | `draft-idle` (`about` = the PR's
`updated_at`) | `issue-body` (`about` = `{"<n>": "<new sha256>"}`). `node` is the node whose
outcome asked (the BLOCKED agent node; `waiting` for the two observed conditions) and `visit` the
ask's run_visit. Writers: runner (the record, §6.9), work.py `answer` (`answer`, `answer_at`), brief
(`consumed_at`: the brief that embedded the answer; informational — no signal reads it, M5).

**marks** (F11, F12) — one key per global observer; values are the input versions it consumed
(§1.5), captured **before** it read them, plus `at`:

```json
{"adopt":  {"snapshot": "fetched:2026-12-01T18:10:01Z", "deps": "sha256:9c1e…", "at": "2026-12-01T18:12:40Z"},
 "triage": {"snapshot": "fetched:2026-12-01T18:10:01Z", "legacy_before": "2026-12-01T18:10:01Z",
            "at": "2026-12-01T18:12:41Z"}}
```
`triage.legacy_before` (B6) is set once, by the first v2 triage run (the run that finds no
`marks.triage`, or one without `legacy_before`), to the `fetched_at` of the snapshot it consumed;
every later triage passes it again to `state.mark` (a mark replaces the record). A finding whose
`created_at` ≤ `legacy_before` is legacy. `legacy_before` is **not** a watermark source:
`triage_current` compares only `WATERMARKS["triage"]` (the snapshot).

**selection** (F13) — what the new-issue lane should start, and what it was computed from:

```json
{"schema": 1, "at": "2026-12-01T18:12:42Z",
 "inputs": {"issues": "sha256:…", "prs": "sha256:…", "budget": "sha256:…", "policy": "sha256:…",
            "deps": "sha256:…", "work:issues": "sha256:…"},
 "pick": {"kind": "none", "reason": "9 of our pull requests are open (MAX_OPEN_PRS=6)"},
 "open_ours": 9, "room": 3137,
 "consumed_at": null, "consumed_by": null, "consumed_note": null}
```
`pick` is `{"kind": "issue", "issue": 380, "cost": 0, "reason": "…"}` or `{"kind": "none", …}`.
Tasks are **not** picked by select any more: items take their own tasks (§4, node `take`; §11).

**attempts** — key `<node>:<subject>` (`-` for a global node):
```json
{"gate:pr-340": {"count": 1, "last_code": 1, "last_error": "…", "at": "…", "visit": 4,
                 "retry_after": "…"}}
```

**backoff** (F40, F55, D2) — keys `github`, `provider:<model>`, `node:<node>:<subject>`:
```json
{"github": {"failures": 3, "until": "2026-12-01T19:12:00Z", "delay_s": 211.4, "since": "…",
            "last_code": 6, "last_error": "gh api … 502", "escalated": false},
 "node:adopt:-": {"failures": 9, "until": null, "escalated": true, "last_error": "…"}}
```
`escalated: true` with `until: null` means "until a human runs `work.py resume`".

**budget** (F36, F71; v1 keys kept for v1 readers):
```json
{"schema": 2, "cap": 65536,
 "base_tip": {"ref": "origin/develop", "sha": "07c2243…", "packed": 62392, "measured_at": "…"},
 "items": {"pr-340": {"sha": "193a30a…", "tree": "4be1…", "packed": 62399,
                      "merge_base_packed": 62392, "delta": 7, "measured_at": "…"}},
 "packed": 62399, "sha": "193a30a…", "base": "origin/develop", "measured_at": "…"}
```
Room for a new issue = `cap − base_tip.packed − Σ max(0, items[k].delta)` over open items
(unknown when `base_tip` is absent). `delta` is measured against the item's **merge-base**, not the
base tip (§11, N5).

**work/<key>** (F47) — one record per unit of work:

```json
{"schema": 1, "key": "pr-340", "kind": "pr", "pr": 340, "issue": 334, "issues": [334],
 "title": "Cut list: only Woodwork's own parts are listed as boards",
 "branch": "fix/334-cutlist-scope",
 "worktree": "/home/…/solidcraft-woodwork/.worktrees/fix-334-cutlist-scope",
 "created_at": "…", "created_by": "migrate", "pr_known_since": "2026-12-01T18:10:01Z",
 "issue_bodies": {"334": "dc30…"},
 "fork_head": "193a30a…", "fork_head_at": "…", "fork_expect": "193a30a…",
 "head": "193a30a…", "head_tree": "4be1…", "dirty": false, "on_branch": true, "measured_at": "…",
 "fix_in_worktree": true,
 "node": "waiting", "visit": 0, "node_since": "…", "rondas": {}, "rounds_base": 0,
 "next": null, "stall_visit": null,
 "round": {"n": 1, "tasks": ["cr-340-4756532939"], "taken_at": "…", "from_head": "c1418e0…",
           "from_fork": "c1418e0…", "from_tree": "…", "fix_head": "193a30a…", "fix_tree": "4be1…",
           "outcomes": {"cr-340-4756532939": {"outcome": "fixed", "note": "", "by": "agent"}},
           "replies": {"cr-340-4756532939": {"comment_id": 4758959549, "url": "…", "at": "…"}},
           "closed_at": null},
 "brief": {"path": "briefs/work/pr-340/r1-fix.md", "at": "…",
           "inputs": {"round": 1, "body": "sha256:…", "red": {"fast": null, "e2e": null, "review": null},
                      "answers": []},
           "answers": []},
 "results": {"fix": {"lease": "L20261201T183012-pr-340-fix-7f3a", "kind": "agent", "visit": 3,
                     "status": "DONE", "exit": 0, "head": "…", "tree": "…", "progress": true,
                     "dirty": false, "at": "…", "file": "state/archive/results/L….json", "error": null}},
 "verdicts": {
   "fast": {"sha": "…", "tree": "…", "verdict": "green", "at": "…",
            "file": "gates/pr-340/193a30a…/fast.json",
            "base": {"ref": "origin/develop", "sha": "…", "fetched_at": "…"},
            "merge_base": "…", "behind": 6, "files": ["src/lib.rs"], "failed": [], "duration_s": 31},
   "e2e": {"sha": "…", "tree": "…", "verdict": "green", "at": "…", "file": "gates/pr-340/…/e2e.json",
           "duration_s": 648, "summary": "PASS", "dirty_after": []},
   "review": null},
 "published": {"sha": "193a30a…", "tree": "4be1…", "at": "…", "pr": 340, "mode": "update",
               "base_sha": "…", "behind": 6, "resumed": null},
 "running": null, "parked": null, "manual": {}, "gone": null, "closed": null,
 "last_error": null, "legacy_slot": null}
```

| object | shape |
|---|---|
| `running` | `{"node", "lane", "pid", "pid_start", "boot_id", "since"}` while the runner runs a script node for the item (the child's identity) |
| `next` | `{"node", "edge", "run_visit", "at"}` or `null` (B1): the step the runner is about to take; written before it runs a script, spawns an agent or creates a manual task; cleared by the advance (and on NoSlot, a failed spawn, a refuted run, a withdrawal) |
| `fork_expect` | the fork head the loop vouches for (B3): what `--force-with-lease` may name, and the **only** source of `{fork_expect}` (v2.3, M-2). Written by adopt only while it is null (at creation: the fork head it observed), by publish after a push (the sha it pushed), when an accepted `implement` result measured `fork_head == head` (PG-1: the implementer pushed its own head), and by a human's `work.py vouch` (only when the measured local head equals the fork head); never refreshed from observation, **never by an advance** (v2.3, C-1: the waiting→rebase rule of v2.1 vouched for someone else's push and is deleted), and **never by take** (NR-1: take re-checks, inside its own transaction, that the measured head, `W:fork_head` and `W:fork_expect` are equal — the engine checked `head_in_sync` and `fork_unmoved` only when it decided, and a push adopt recorded meanwhile must never be vouched for) |
| `round.from_fork` | `W:fork_head` when take opened the round (= `from_head`, since `head_in_sync` is take's precondition): the record of where the round started, no longer the lease (v2.3, M-2) |
| `round.from_tree` | `W:head_tree` when take opened the round (v2.3, M-1): a fix that returns to it is no progress (`rules.result_refusal`) |
| `round.fix_head`, `round.fix_tree` | the head and the tree of the round's accepted fix (the orchestrator's ruling on the M-1 residue): the measured `head` and `tree` of a DONE `fix` result (DONE or DONE_WITH_CONCERNS; never BLOCKED or NEEDS_CONTEXT, never a review), written together in the transaction that accepts it — by the runner's consume for an agent's fix, by `work.py record` for a manual one. An accepted `rebase` inside the round moves both to the rebased head and tree **only when the content check holds** (QA-I-11, QA-I-12, the orchestrator's rulings): `work.fix_changes_in` — the round's changes, `git diff <round.from_head> <fix_head>`, apply in reverse to the rebased head (§7.3). The content check alone decides: what was actually rebased, not the head the task was made on. False, or git cannot tell, and they stay where they were, so signal 54 reads False or unknown and the item escalates. Absent until a fix is accepted. A round whose fix was accepted before they were recorded (from before the upgrade) has neither, and signal 54 judges it by tree only |
| `fix_in_worktree` | `true`, `false` or `null`: whether the open round's accepted fix is still in the worktree (signal 54). `work.measure` measures it with the head, outside the lock: **true** when `round.fix_head` is an ancestor of `HEAD` (`git merge-base --is-ancestor`) **or** `HEAD^{tree} == round.fix_tree` — publish's squash (§7.1 S11) keeps the tree and loses the ancestry, also when it crashed before its push (F05); **false** only when both are definitely false (a reset, a checkout of another tree); **null** when either cannot be told, or with no open round or no `fix_head`. `apply_measure` writes it only while `round.fix_head` and `fix_tree` are the ones it was measured against; `work.py record` sets it to null when it writes a new fix |
| `round.abandoned` | `{"at", "by": "humano", "why"}` or absent (NR-4): a human moved the item back to `waiting` with the round open (`work.py move <key> --node waiting --why T`). The round is closed then (`closed_at = at`), and the tasks the item still held went back to the queue as `new`, with the note "round <n> abandoned: <why> …" — never closed as fixed, so there is no reply and no done for them |
| `rounds_base` | `W:round.n` when a human last ran `work.py resume` (M4): rounds are counted from it |
| `on_branch` | `git symbolic-ref --short HEAD` in the worktree equals `W:branch` (M11), measured with `head` |
| `fork_read` | the last `fork_head` came from a read of the fork (`true`, adopt's `ls-remote`), or a push's read-back failed (`false`, publish's partial record) — adopt's next read confirms it (QA-I-40) |
| `stall_visit` | the visit at which the stall rule escalated (B7: once per visit); `work.py resume` and the runner's capacity wake clear it |
| `stall_from` | when `work.py resume` last ran (v2.2), or when the runner woke a capacity wait (REG-3): the stall clock restarts there, so a stall whose cause survives a resume (or a new wait for capacity) at the same visit escalates again after `STALL_AFTER_S` |
| `parked` | `{"reason", "node", "since", "wake_on": "result"\|"answer"\|"cooldown"\|"capacity"\|"human", "task", "detail"}`; `node`: the node the item advances to once that node's `hecho_si` holds (B1) |
| `manual` | `{"<node>": {"task", "sha", "visit", "at"}}` (`sha`: the head the task was created on, the baseline of `rules.result_refusal` for implement, rebase and review) |
| `published` | `{"sha", "tree", "at", "pr", "mode": "create"\|"ready"\|"update", "base_sha", "behind", "resumed"}`; `create`: `--first` created the PR; `ready`: `--first` converged onto our existing PR (draft → ready, or already ready: Minor 8); `update`: `--update` pushed |
| `gone` | `{"checked_at", "state": "open"\|"closed"\|null, "merged": bool, "merged_at", "closed_at", "missing": bool, "status": int\|null}` (close's confirmation; `missing`/`status`: GitHub answered 404/410, v2.3 RN-5) |
| `closed` | `{"at", "outcome": "merged"\|"abandoned"\|"issue-closed", "by": "close"\|"humano"\|"migrate", "note"}` |
| `last_error` | `{"node", "code", "at", "message"}` |

**slots/<n>** (F21, F33, F48) — agent leases only; `n ∈ 1..SLOTS`:

```json
{"schema": 2, "n": 1, "state": "leased", "lease": "L20261201T183012-pr-340-fix-7f3a",
 "holder": {"subject": "pr-340", "node": "fix", "visit": 3, "lane": "work", "kind": "agent"},
 "pid": 41234, "pgid": 41234, "pid_start": 9182736, "boot_id": "4f0e…",
 "acquired_at": "…", "bind_by": "…", "started_at": "…", "heartbeat": "…", "ttl_s": 180,
 "deadline": "…", "draining_since": null, "result": "results/L20261201T183012-pr-340-fix-7f3a",
 "last": null}
```
A free slot is `{"schema": 2, "n": 1, "state": "free", "last": {"lease", "holder", "outcome",
"released_at"}}` (`last` may be `null`). `state` ∈ `free | leased | draining`. A slot file without
`"schema": 2` is a **v1 slot** (§1.7): never acquirable, never signalled, migrated by adopt.
A leased slot may also record `thaw = {"since", "at"}` (the last pause it was thawed for, §3.1); a
draining slot records `draining_since` and `drain_reason` (the reaper's reason, written by
`lease.drain`, v2.2).

A **v1-legacy lease** (v2.2, round-2 note 6) is what `work.migrate_v1` writes for a v1 slot whose
process was alive (legacy-live, §1.7): `state: "leased"`, `holder = {"subject": <key>, "node":
"v1-legacy", "visit": null, "lane": "work", "kind": "v1-legacy"}`; `pid`, `pgid`, `pid_start`,
`boot_id` = the v1 pid's identity as `/proc` gives it at the migration; `acquired_at`, `bind_by`,
`heartbeat` = the migration time; `started_at` = the v1 slot's, else the migration time; `ttl_s` =
ten years (`work.V1_LEGACY_TTL_S`); `deadline`, `draining_since` and `result` null. It counts against
`SLOTS` and one-per-subject like any lease (I3). `lease.py` gives the kind its semantics: it is
never signalled (`skipped:v1-legacy …`: this loop never spawned that process; reported, never a
refusal, NR-2), never thawed, never reaped for silence or a deadline; it ends only as `reboot`,
`pid-gone` or `pid-reused`, and the reaper then releases it without an attempt.

**results/<lease>** (written once by `bin/agent_run.py` or `bin/work.py record`, F30):

```json
{"schema": 1, "lease": "L20261201T183012-pr-340-fix-7f3a", "kind": "agent",
 "subject": "pr-340", "node": "fix", "visit": 3, "started_at": "…", "ended_at": "…",
 "exit": 0, "status": "DONE", "status_line": "status: DONE", "error": null, "error_kind": null,
 "session": "ses_…", "turns": 1, "model": "provider/model",
 "head_before": "c1418e0…", "head": "9d2f…", "tree": "…", "progress": true, "dirty": false,
 "fork_head": "c1418e0…", "fork_read": true, "sha_claimed": "9d2f1aa", "sha_mismatch": false,
 "tasks": {"cr-340-4756532939": {"outcome": "fixed", "note": ""}},
 "verdict": null, "report": "reports/work/pr-340/r1-fix-v3.md", "log": "logs/agents/L….log",
 "consumed_at": null, "refused": null}
```
A result is **write-once** (Minor 29): `state.py` refuses (exit 2) a later write that changes any
field other than `consumed_at` and `refused` (`state.RESULT_MUTABLE`). `refused` is the
`rules.result_refusal` reason the runner recorded when it did not apply the result (§6.7).
`status` ∈ `DONE | DONE_WITH_CONCERNS | BLOCKED | NEEDS_CONTEXT | null` (null with exit 6);
`error_kind` ∈ `provider | agent-error | timeout | crash | not-found | no-verdict | terminated |
lease-lost | null` (AG-3): `provider` is a provider-side failure — a quota or 429, a 5xx, billing,
payment, account or auth, "forbidden", a model not found, a request timeout or a reset connection
(it grows `B:provider:<model>`, D2); `agent-error` is any other error event of the agent CLI (a
node backoff only); an `exit: 2` result (agent_run's holder mismatch, §7.2) has `error_kind: null`
and escalates at once (§6.7);
`verdict` is `green|red` for a review result. A manual result has `kind: "manual"`, `lease`
`M<YYYYmmddTHHMMSS>-<subject>-<node>-<hex4>`, `session: null`, and the same fields.

### 1.4 One writer per field

`work/<key>.json` fields and their only writers (write-once fields: the first non-null write wins,
the others are ignored; *monotonic* fields: a writer replaces the value only with a measurement taken
after the recorded `*_at`):

| field(s) | writer(s) | rule |
|---|---|---|
| `schema, key, kind, branch, issue, created_at, created_by`, and the initial `node`, `visit: 0`, `node_since`, `parked`, `closed` of §1.7 | the creator: adopt, `work.py migrate`, `work.py claim` | write-once (creation) |
| `pr`, `pr_known_since` | adopt, `work.py claim`, publish (`--first` create) | write-once |
| `issues, title, worktree` | adopt | |
| `issue_bodies` | adopt (at creation only), brief (issue items), `work.py ack-body`/`answer` | |
| `fork_head, fork_head_at, fork_read` | adopt (its own `ls-remote`, never the snapshot: `fork_read: true`), publish (its read-back; `fork_read: false` when a push's read-back failed — adopt's next read confirms it, QA-I-40), `work.py vouch` (its own read, v2.3) | monotonic (an observation) |
| `fork_expect` | adopt (only while it is null — at creation or for a migrated record — and only when `work.vouchable(head, fork_head)` holds: the worktree's measured head **is** that fork head, QA-I-06), runner (consuming an accepted `implement` result with `fork_head == head`, PG-1), `work.py record` (the same rule for a manual `implement`), `work.py vouch` (a human, only when the measured head equals the fork head, v2.3), publish (after a push: the sha it pushed, also when a later step failed) | never refreshed from an observation, never by an advance (B3; v2.3, C-1), never by take (NR-1) |
| `head, head_tree, dirty, on_branch, measured_at` | `work.apply_measure(tx, key, facts)` with the facts `work.measure(key)` took **outside** the lock (called by adopt and the runner, M15), publish (after its squash) | monotonic, written only when a value changed |
| `node, visit, node_since, rondas, next, stall_visit` | runner; `work.py move`/`claim` (humano); `work.py resume` clears `stall_visit`; adopt, once, for the move to the PR lane (QA-I-05, with `parked`: below) | compare-and-set on `visit` |
| `stall_from` | `work.py resume` (now); runner (now, when it wakes a capacity park: REG-3, the orchestrator's ruling — with `stall_visit` cleared) | |
| `round` (opened whole: `n, tasks, taken_at, from_head, from_fork, from_tree`, `outcomes: {}`, `replies: {}`, `closed_at: null`) | take (`task.py take --item`, Minor 7; `from_tree` v2.3) | |
| `rounds_base` | `work.py resume` (`= round.n`, M4) | |
| `round.outcomes` | runner (from a consumed result) | |
| `round.replies` | reply | |
| `round.closed_at` | done (`task.py done --item`); `work.py move <key> --node waiting` (humano, NR-4: it abandons an open round) | |
| `round.abandoned` | `work.py move <key> --node waiting` (humano, NR-4), in the transaction that closes the round and gives the item's round tasks back to the queue (`new`, with a note) | write-once per round |
| `round.fix_head`, `round.fix_tree` | runner (consuming an agent's DONE `fix` result), `work.py record` (a manual DONE `fix`; an accepted manual `rebase` inside the round, only when the content check `work.fix_changes_in` holds — rebase is manual in v2, so record is its one writer) — never for BLOCKED/NEEDS_CONTEXT, never for a review | written together |
| `fix_in_worktree` | `work.apply_measure` (adopt, the runner: the facts `work.measure` took outside the lock), only while `round.fix_head`/`fix_tree` are the ones measured against; `work.py record` (null, with a new fix) | |
| `brief` | brief | |
| `results` | runner (when it consumes `results/<lease>`) | |
| `verdicts.fast` / `verdicts.e2e` / `verdicts.review` | gate / gate_e2e / runner | |
| `published` | publish | |
| `running, manual, last_error` | runner | |
| `parked` | runner; `work.py park/resume` (humano); `work.close_item` (clears it with `closed`) — close.py writes it no other way (Minor 6); adopt (clears it at the PR-lane move, QA-I-05) | |
| `gone` | close | |
| `closed` | `work.close_item` (called by close.py and `work.py close`), `work.py migrate` | write-once |
| `legacy_slot` | `work.py migrate` | write-once |

Other concepts: `marks.<node>` — that node; `selection.{at,inputs,pick,open_ours,room}` and the
reset of `consumed_*` to null — select; `selection.consumed_*` — `work.py claim`; `queue` — per
the tables in §1.1 and §1.3 (triage never changes `status`, `note`, `taken_*` or `done_sha` of
an existing task, and writes `legacy` once per task — at creation, or, for a v1 `new` CodeRabbit
task without the field, in the first v2 run — after which only `task.py promote` changes it, §7.3);
`slots/*` — `lease.py` (and the migration, once); `results/*` — the creator, then the runner's
`consumed_at`/`refused` and the move to `archive/results/` (write-once otherwise, §1.3);
`attempts`, `backoff`, `policy` — runner (`work.py resume` clears entries); `answers` — §1.1.

### 1.5 Versions and watermarks (F11, F12, F13, F72, F73)

`state.version(src)` gives the version of an input:

| src | version |
|---|---|
| `snapshot` | `"fetched:" + snapshot.fetched_at + "+" + <the first 16 hex of the sha256 of its bytes>` — v2.3 (QA-I-60): `fetched_at` has a one-second resolution, so the content decides too: a snapshot read again within the second of the last read is a new version, and its findings are triaged at once. A snapshot without a parseable `fetched_at`: `"sha256:" +` the sha256 of its bytes. snapshot.py needs no change: every reader versions through `state.version_of` |
| a concept | `"sha256:" + sha256(file bytes)` (files are written canonically, so equal values have equal bytes) |
| `deps` | `"sha256:" + sha256(ORCH_DIR/deps.json bytes)` |
| `work:issues` | `"sha256:" + sha256(json.dumps(sorted(held)))`, held = the ints of `{issue} ∪ issues` of every work record that is readable and whose `closed` is falsy (Minor 27); an `issues` that is not a list is skipped, never a crash (NR-6: the engine's shape check reports the record). The engine computes it from the View with `state.version_of("work:issues", value=view.work)` |
| missing file | `"absent"` |

`state.WATERMARKS` is the one table of what each node consumes:

```python
WATERMARKS = {"adopt": ("snapshot", "deps"),
              "triage": ("snapshot",),
              "select": ("issues", "prs", "budget", "policy", "deps", "work:issues")}
```

A global observer captures `seen = state.inputs(node)` **before** reading its inputs and calls
`state.mark(node, **seen)` after a successful run **even when it wrote nothing**. Capturing first
can only over-trigger (a run on a newer input re-runs once), never under-trigger: this closes the
F12 race (a snapshot fetched before triage and written after it is a new version). The engine
compares `marks[node][src] == view.versions[src]` for every `src` — equality, never clock order, no
history scan (F72), one `now` per View (F73). `select` records its `seen` as `selection.inputs`.

### 1.6 `state.json` v2

```json
{"schema": 2, "rebuilt_at": "…", "policy": {}, "issues": {}, "prs": {}, "queue": [], "answers": {},
 "marks": {}, "selection": {}, "attempts": {}, "backoff": {}, "budget": {},
 "slots": {"1": {}}, "work": {"pr-340": {}}, "results": {"L…": {}}, "snapshot_at": "…"}
```
A concept that is absent is absent from the merge. An unreadable concept is exit `6` (as v1). An
unreadable slot or work record is merged as `{"state": "unreadable"}` / `{"unreadable": true}` and
the engine skips that slot/item with the reason (one corrupt item never blocks the others).

### 1.7 Migration of the v1 slot files (F47)

A **v1 slot** is a `state/slots/<n>.json` without `"schema": 2` (today: 12 files, one per worktree,
with `branch`, no lease). `work.migrate_v1(tx, slots_max, prs_by_head=None)` (owner: observers)
runs **inside adopt's transaction, before its classification is written** (adopt passes its fresh
`{head branch: PR number}` of our open PRs; the CLI `python3 bin/work.py migrate [--dry-run]` reads
`prs.json`). It is idempotent and deletes nothing: each v1 file is moved to the archive and its
content is also kept in the work record (`legacy_slot`):

```
for each v1 slot n (sorted):                  # a file that parses and has no "schema": 2
    text = tx.read(f"slots/{n}", raw=True)
    old = json.loads(text)
    # v2.3 (M-10): a slot file that cannot be read or parsed is NOT a v1 slot to migrate - it may
    # be a torn v2 lease. It is left in place, never archived and never rewritten as free;
    # migrate_v1 reports it, legacy_slots is None for it, and lease.acquire refuses while it
    # exists (lease.SlotUnreadable). A human repairs or removes it.
    if old.branch:
        key = existing item with that branch (rules: one open item per branch)
              or "pr-<N>" when prs_by_head has an open PR of ours with head == branch
              or "issue-<old.issue>" (or the N of fix/<N>-*) or "branch-<slug>"
        rec = tx.read(f"work/{key}") or a new record (created_by "migrate", node/visit per below)
        fill only the fields that are null: branch, worktree, issue, pr, fork_head (= old.sha_pushed),
            pr_known_since (= S:fetched_at when pr is set, Minor 9)
        # fork_expect stays null: adopt sets it in the same transaction from the fork head it
        # writes (adopt writes fork_expect only while it is null, B3)
        rec.legacy_slot = rec.legacy_slot or old
        tx.write(f"work/{key}", rec)
    tx.archive(f"slots/{n}", "slots-v1")      # the v1 bytes move to archive/slots-v1/<n>.json
    if legacy_live(old): tx.write(f"slots/{n}", <the v1-legacy lease of §1.3>)            # v2.2
    elif n <= slots_max: tx.write(f"slots/{n}", {"schema": 2, "n": n, "state": "free", "last": None})
```

Initial position of a migrated (or adopted) item: open PR of ours → `waiting`; issue open, no PR →
`claimed` with `parked = {"reason": "adopted-branch", "wake_on": "human", "node": null}`; issue no
longer open → node `close` with `closed = {"outcome": "issue-closed", "by": "migrate"}`. A v1 slot in a v1 live state
(`preparing|working|reviewing|gating|publishing|closing`) whose `pid` is alive is **never
signalled**: v1 recorded no start time, so it cannot be proven ours; the item is parked
`{"reason": "legacy-live", "detail": "slot <n> claimed pid <pid> in state <s>"}`, and (v2.2,
round-2 note 6) `slots/<n>` is written as the v1-legacy lease of §1.3 instead of a free lease —
for any n, also n > SLOTS, since `lease.acquire` counts the leases of every slot file — so that
agent counts against `SLOTS` until it ends (I3). No such slot exists on today's disk.

Expected result on today's disk (QA builds this fixture from the shapes in `state/slots/`):

| v1 slot | branch | item | node / state |
|---|---|---|---|
| 1 | fix/259-runner-pitch | `issue-259` | claimed, parked adopted-branch |
| 2 | fix/262-sled-drawer | `pr-378` | waiting |
| 3 | fix/298-spec-migration | `pr-356` | waiting |
| 4 | fix/299-replay-extras | `issue-299` | claimed, parked adopted-branch |
| 5 | fix/305-joinery-visibility | `pr-361` | waiting |
| 6 | fix/306-304-rails | `pr-377` | waiting |
| 7 | fix/328-sketch-cutout | `pr-368` | waiting |
| 8 | fix/334-cutlist-scope | `pr-340` | waiting |
| 9 | fix/335-cabinet-selection | `pr-341` | waiting |
| 10 | fix/346-own-expression | `pr-358` | waiting |
| 11 | fix/359-deleted-base-component | `issue-359` | closed (issue-closed, migrate) |
| 12 | fix/363-plugin-tests | `pr-379` | waiting |

After it: `state/slots/1.json` is a free lease, `state/slots/2..12.json` are gone, and
`state/archive/slots-v1/1..12.json` hold the v1 bytes. A second run changes nothing and writes no
history line. Nothing else is deleted; `targets/` is untouched.

**The first ticks on today's disk** (no `marks.json`, no `work/`, twelve v1 slots): the work lane
finds no item and `lease.acquire` refuses the v1 `slots/1` (NoSlot), so nothing runs; the observe
lane runs `snapshot` (stale), then `adopt` (no mark, v1 slots present: it migrates and creates the
items), then `triage` (no mark), then `select` (now `adopt_current`). From the next work tick the
nine PR items sit at `waiting` and those with new tasks start fix rounds.

### 1.8 How a human records a manual result (summary; full CLI in §7.3)

`bin/work.py` (owner: observers) is the human's writer for everything the loop parks on:

| the loop waits for | the human runs | which writes |
|---|---|---|
| a manual agent node (`fix`, `implement`, `review`) | `work.py record <key> <node> --status DONE [--verdict green\|red] [--task <id>=fixed\|dismissed:<reason>]… [--note …]` | `results/M…` (kind manual, measured head/tree/dirty); refused with exit 1 and the reason when `rules.result_refusal` refuses it or while the item is busy (B2, Minor 30) |
| a manual `rebase` | `work.py record <key> rebase --status DONE` | `results/M…` (same rule) |
| a manual `claim` | first `work.py claim --check --issue N`, then the branch, worktree and draft PR, then `work.py claim --issue N --branch B --worktree W [--pr P] [--no-check]` (M14: `--pr P` is excluded from both checks) | `work/issue-N` at `claimed` — or, when adopt already made an item for P, that item taken over (v2.2, OB-3/OB-5) — `selection.consumed_*`, the claim task `done` (M8) |
| an `ask` question | `work.py answer <key> --text "…"` | `answers[ask-…].answer` (+ ack of the body / draft for those sources) |
| an escalation | `work.py resume <key>` or `work.py resume --node <id>` | closes the open question tasks, clears `parked`, attempts, node backoffs, `rondas`; sets `rounds_base = round.n` (M4, M8) |
| a finding from before v2 | `task.py promote <id>` | `legacy: false`: the next round may take it (B6) |
| a fork moved by someone else (`fork_unmoved` False, or a publication's "another writer") | look at the fork; with a round open, first `work.py move <key> --node waiting --why T` (NR-4: vouch refuses mid-round, and the move gives the round's tasks back to the queue); sync the worktree with it, then `work.py vouch <key>` and `work.py resume <key>` (v2.3) | `W:fork_expect` = the fork head, only when the measured local head equals it (C-1, M-2) |

The runner consumes a manual result exactly like an agent result (§6.7). The task is closed by the
runner when it consumes the result, not by `work.py record`.

---

## 2. `bin/state.py` v2 API (owner: tech lead) — implemented

The v1 functions keep their behaviour (`root`, `state_dir`, `read`, `write`, `merge`,
`history_record`, `append_history`, `init`, the CLI `show|set|merge|history|init`); `write(name,
value, action, **fields)` of a v1-shaped value (including `slots/<n>`) is still accepted. New and
changed (this is the implemented signature list; `tests/test_state.py` pins it):

```python
CONCEPTS = ("policy", "issues", "prs", "queue", "answers",
            "marks", "selection", "attempts", "backoff", "budget")
INIT_CONCEPTS = ("policy", "issues", "prs", "queue", "answers")   # what init creates (v1's five)
NOT_MERGED = ("snapshot",)
PREFIXES = ("slots/", "work/", "results/", "archive/")
WATERMARKS: dict[str, tuple[str, ...]]          # §1.5
RESULT_MUTABLE = ("consumed_at", "refused")     # the only fields of results/<id> written after creation
UNCHANGED                                       # sentinel an update fn may return

class StateError(SystemExit)   # code 6; the message is printed to stderr once, when raised (N2)
class StateUsage(SystemExit)   # code 2; an unknown or malformed name, or an op the name forbids
class Corrupt                  # read_many's value for a file that exists and does not parse; .error

def valid_name(name) -> bool
def read(name, default=None)
    # Unlocked (an atomic replace ⇒ never half a file). Missing → a copy of default; unreadable →
    # StateError (v1 exited 1). Creates nothing (v1 created state/). Inside a transaction of this
    # thread it reads THROUGH it (the pending writes included, Minor 28), like Tx.read.
def read_many(names=(), prefixes=()) -> dict[str, tuple[object, str]]
    # One consistent cut under the SHARED lock: {name: (value, version)} for every name and every
    # existing name under each prefix ("work/", "slots/", "results/", "archive/<group>/").
    # Missing → (None, "absent"); a file that does not parse → (Corrupt(error), "sha256:…") — a
    # value, not an exception, so one corrupt record cannot hide the others. A pending journal is
    # replayed first (the lock is converted to exclusive for that). Used by workflow.View.load.
def write(name, value, action=None, *, quiet=False, **fields) -> None
    # Always writes (v1). History action: `action or f"write:{name}"`. quiet=True: no history line
    # (lease heartbeats only). archive/ names are refused (archive() writes them). Inside an open
    # transaction of the same thread it joins that transaction. results/<id> is write-once: a
    # write that changes a field outside RESULT_MUTABLE is StateUsage (2) (Minor 29).
def update(name, fn, action, default=None, *, quiet=False, **fields) -> object
    # Read-modify-write under ONE exclusive lock (F34). fn gets a deep copy of the current value
    # (or of default); it returns the new value or UNCHANGED. A canonically equal value is no write,
    # no merge, no history line (a no-op on a missing name creates nothing). Returns the value that
    # holds afterwards. fn runs once, under the lock: keep it pure and fast.
def delete(name, action=None, **fields) -> bool
    # slots/<n> only; StateUsage (2) for a slot whose v2 state is leased|draining. False when there
    # was no file. History action: `action or f"delete:{name}"`.
def archive(name, group, action=None, **fields) -> str
    # A journaled MOVE (rename: the bytes are moved, never rewritten) of results/<id> or slots/<n>
    # to archive/<group>/<basename>; when a different file is already there, the target gets the
    # suffix -<first 8 hex of the sha256 of the bytes>. Returns the archive name. History action:
    # `action or f"archive:{name}"`.
@contextmanager
def transaction(action="tx", *, lock_wait_s=None, **fields) -> Iterator[Tx]
    # One exclusive lock for the whole block; the writes are buffered and land together when the
    # block ends normally; an exception (SystemExit included) applies nothing and propagates. A
    # transaction opened inside another one of the same thread joins it as a SAVEPOINT (FD-3):
    # when the inner block raises, its writes and history lines are dropped first. lock_wait_s
    # (v2.3, QA-I-41): wait at most that long for the lock, then StateError (6) — for a caller that
    # must never hang behind a process frozen inside its own transaction (lease.thaw).
class Tx:
    def read(self, name, default=None, *, raw=False)   # read-your-writes; raw=True: the text,
                                                      # unparsed (None if absent) - how a corrupt
                                                      # v1 slot file is archived
    def write(self, name, value, action=None, *, quiet=False, **fields) -> None
    def update(self, name, fn, action=None, default=None, *, quiet=False, **fields) -> object
    def delete(self, name, action=None, *, quiet=False, **fields) -> bool
    def archive(self, name, group, action=None, *, quiet=False, **fields) -> str
    def names(self, prefix) -> list[str]         # on disk + pending writes − pending deletes/moves
    def history(self, action, **fields) -> None  # an extra line, written at commit
def mark(node, **inputs) -> dict
    # marks[node] = {**inputs, "at": now}; always a write and a `mark:<node>` line, even when the
    # inputs did not change (F11, F12). Returns the record.
def inputs(node) -> dict[str, str]               # {src: version(src)} for src in WATERMARKS[node]
def version(src) -> str                          # §1.5; an unknown src → StateUsage
def version_of(src, raw=None, value=None) -> str # the same, from bytes (and value) already read
def list_names(prefix) -> list[str]              # slots/, work/, results/, archive/<group>/;
                                                 # numbers in numeric order (slots/2 < slots/10);
                                                 # an unreadable directory → StateError (6)
def lock_held() -> bool                          # this thread holds the state lock (a transaction,
                                                 # a write, a merge, a read_many)
def merge() -> dict                              # under the exclusive lock (N3); creates nothing in state/
def rotate_history(max_mb) -> str | None         # under the lock: history.jsonl → logs/history-<UTC>.jsonl
                                                 # when larger than max_mb; returns that path relative
                                                 # to ORCH_DIR, or None. max_mb must be a finite
                                                 # number > 0, else StateUsage (2) (OP-17: nan, inf,
                                                 # 0 and -1 are refused)
def init() -> None                               # the tree + INIT_CONCEPTS; policy = rules.policy_from_env()
```

Semantics that every caller can rely on:

1. **Locking.** `locks/state.lock`, `fcntl.flock`: exclusive for any write and for `merge()`,
   shared for `read_many`. Re-entrant per thread (a depth counter; flock is not re-entrant across
   file descriptors, so a nested open would deadlock); separate threads exclude each other.
2. **Commit.** No op: nothing (no merge), except explicit `tx.history` lines. One op: the atomic
   replace (or rename) itself, then `merge`, then the line — no journal is needed. Several ops:
   (a) `state/.journal.json` = `{"tx", "action", "at", "ops": [{"op": "write", "name", "text"} |
   {"op": "delete", "name"} | {"op": "move", "name", "to", "sha256"}], "history": [lines]}` written
   atomically; (b) every op applied (atomic replace + fsync of the file and of its directory, N4);
   (c) the artifact rebuilt; (d) the lines appended, each carrying `"tx": <id>`; (e) the journal
   removed. The next exclusive holder that finds a journal replays (b)–(e), appending the lines
   only when that `tx` id is not in the tail of `history.jsonl`. A crash never leaves a prefix of a
   transaction. **The artifact never fails a commit or a replay (FD-1):** `state.json` is derived,
   and the files under `state/` — already written — are the truth, so in (c) a concept that cannot
   be read is merged as `{"unreadable": true, "error": "…"}` (reported once per process on stderr)
   and a `state.json` that cannot be written is reported, never raised. One hand-edited concept
   therefore never wedges a writer (heartbeats, the reaper, consume go on), never leaves a journal
   behind and never blocks a reader's replay; its own readers still exit 6 (`read`/`Tx.read` raise,
   `read_many` returns `Corrupt`), and a transaction that reads it applies nothing. The explicit
   `merge()` (and `init()`) stays strict: exit 6, as v1 — `orch_state.py` relies on it rather than
   serve a half artifact.
   Every op is idempotent on replay; a **move** moves only the bytes it was journaled with (their
   `sha256`): `archive(slots/n)` followed by `write(slots/n)` — the migration of §1.7 — replayed
   after both ops ran must not move the new file over the archived v1 bytes (observers' finding).
   A journal without digests (older code) skips a move whose destination exists.
3. **History.** One line per written, deleted or moved name, `{"ts", "action", **tx fields, **op
   fields}`; inside `transaction(action)` an op without its own action logs `f"{action}:{name}"`.
   Second-resolution `ts`, appended under the lock and fsynced.
4. **Canonical bytes.** `json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False,
   default=str) + "\n"` (v1's format); equality in `update` is equality of these bytes, and a
   version is the sha256 of them.
5. **merge()** builds §1.6: the concepts (an unreadable one is exit 6), `slots`/`work`/`results`
   (an unreadable file is `{"state": "unreadable"}` / `{"unreadable": true}`; an unreadable
   directory is exit 6), `snapshot_at` (parsed once per snapshot file; `"unreadable"` when it
   cannot be read or parsed); `archive/` is never merged. Every reader turns an `OSError` into
   `StateError` (exit 6), never a traceback. The artifact rebuilt inside a commit or a replay is
   the tolerant one of item 2.
6. **CLI exit codes:** `0` ok, `1` the input is not JSON or cannot be read, `2` usage or an unknown
   name, `6` the state could not be read or written. Verbs added: `version <src>`, `names
   <prefix>`, `rotate-history --max-mb N`.
7. **Nothing slow under the lock (M15).** No subprocess, no network and no sleep may run while a
   thread holds the state lock: a slow `git status` under it would stall every reader, every
   heartbeat and so every lease of the machine. Measure first, then open the transaction
   (`work.measure` → `work.apply_measure`, §7.3). state.py enforces it with an audit hook (PEP 578)
   installed once per process: while `lock_held()`, the events `subprocess.Popen`, `os.system`,
   `os.exec`, `os.posix_spawn`, `os.spawn`, `os.fork`, `os.forkpty`, `pty.spawn`, `time.sleep`,
   `socket.connect`, `socket.getaddrinfo`, `socket.gethostbyname`, `socket.gethostbyaddr` and
   `urllib.Request` raise `RuntimeError("state: <event> while this thread holds the state lock …")`
   (the transaction then applies nothing). `ORCH_LOCK_GUARD=0` switches the guard off (an escape
   hatch for a bisect, never set by the loop). An update fn, a transaction body and a `lease.py`
   call are therefore pure computations on what was read. The `time.sleep` audit event exists only
   from Python 3.11; on 3.9 and 3.10 (D5) state.py wraps `time.sleep` with the same guard
   (`state._sleep_guarded`, FD-7).
8. **Reads inside a transaction (Minor 28).** Inside `transaction()`, `Tx.read` and the module
   `read()` of the same thread see the pending writes; `read_many`, `version`, `version_of` (from
   disk) and `inputs` read the disk as it was before the transaction. A helper called inside a
   transaction that needs the transaction's view must take the `tx` (or call `state.read`).
9. **Results are write-once (Minor 29).** The first write of `results/<id>` creates it; a later
   write (module or `Tx`) may change only `consumed_at` and `refused` — anything else is
   `StateUsage` (exit 2) and nothing is written. A result that does not parse may be rewritten (a
   repair). `archive()` moves it, so a consumed result never changes again.
10. **Savepoints (FD-3).** A `with state.transaction():` opened inside another transaction of the
   same thread is a savepoint: if its block raises, the ops and history lines it added are dropped
   before the exception propagates, and an outer block that catches the exception commits only its
   own writes. A helper that **takes** a `tx` and writes into it (`work.close_item(tx, …)`,
   `work.apply_measure(tx, …)`, `work.migrate_v1(tx, …)`) is not a savepoint by itself: a caller
   that wants to catch its exception and go on wraps the call —
   `with state.transaction() as sp: work.close_item(sp, …)` — inside its own transaction.
   `lease.py`'s functions open their own (nested) transactions, so their partial writes are always
   undone when they raise.

---

## 3. `bin/lease.py` API (owner: tech lead) and `bin/rules.py` — implemented

### 3.1 lease.py

Python ≥ 3.9 (D5). Every function that writes uses one `state.transaction()`.

```python
BOOT_ID = "/proc/sys/kernel/random/boot_id"
class NoSlot(Exception)    # .reason: "no free slot (1/1 leased or unreadable)" |
                           #   "pr-340 already holds slot 1" | "slots/1 is a v1 slot file: bin/work.py migrate …"
class SlotUnreadable(NoSlot) # v2.3 (M-10): a slot file cannot be read, so its holder is unknown and
                            # no lease is granted to anybody until it is repaired (a CLI: exit 6)
class LeaseLost(Exception) # the slot no longer holds this lease (released, reaped, draining, bound elsewhere)

def boot_id() -> str | None
def parse_stat(text) -> dict | None         # {"pid", "state", "ppid", "pgrp", "session", "starttime"},
                                            # read after the LAST ")" (comm may hold spaces and parens)
def proc_start(pid) -> int | None           # field 22; None when gone or a zombie (it cannot act)
def proc_pgid(pid) -> int | None            # field 5
def identity(pid=None) -> dict              # {"pid", "pgid", "pid_start", "boot_id"} (default: self)
def identity_matches(lease) -> bool | None
    # True: same boot, pid alive, start time equal. False: other boot, gone, or reused.
    # None: unbound (pid null), or /proc / the boot id cannot be read.
def acquire(subject, node, slots_max, timeout_s, *, visit=None, lane="work", kind="agent",
            now=None) -> dict
    # One transaction over every slot file: SlotUnreadable (a NoSlot) when ANY slot file cannot be
    # read (v2.3, M-10: its holder is unknown, so neither that subject nor any other gets a lease);
    # NoSlot when the subject already holds a leased|draining slot; when a v1 slot file sits in
    # 1..slots_max; when leased + draining ≥ slots_max (counted over ALL slot files, so a lease
    # left in slot 3 after SLOTS shrank still counts). Else the lowest free n (absent file or v2 free): state "leased", holder {subject,
    # node, visit, lane, kind}, pid/pgid/pid_start null, boot_id, acquired_at, bind_by (+LEASE_BIND_S),
    # heartbeat=now, ttl_s (LEASE_TTL_S), deadline (+timeout_s), draining_since null,
    # result "results/<id>", the slot's previous `last`. Lease id
    # "L<UTC %Y%m%dT%H%M%S>-<subject>-<node>-<4 hex>"; subject and node must match
    # ^[A-Za-z0-9][A-Za-z0-9._-]*$ (ValueError). Open manual tasks of agent nodes are not leases:
    # they count against MANUAL_SLOTS in the engine's manual_free (M3), never against SLOTS.
def bind(lease_id, pid=None) -> dict
    # The wrapper (the setsid group leader) records identity(pid or self) and started_at.
    # Idempotent for the same identity; LeaseLost for an unknown/draining lease, a lease bound to
    # another identity, or a pid that does not exist.
def heartbeat(lease_id, *, now=None) -> dict      # quiet write; LeaseLost unless the slot holds it leased
                                                  # (agent_run stops and joins its heartbeat thread
                                                  # before it writes the result, Minor 29)
def release(lease_id, outcome) -> dict | None     # free + last {lease, holder, outcome, released_at};
                                                  # unknown/released → None, nothing written
def drain(target, reason, *, now=None) -> dict | None
    # v2.2 (the runner's request): the reaper's first step for a silent or overdue lease — one
    # transaction: leased → draining, draining_since = now, drain_reason = reason; the caller then
    # sends SIGTERM (signal) and, past REAP_GRACE_S, SIGKILL. target: the lease id (str) or the slot
    # number (int). Idempotent (a draining slot is returned unchanged: the first drain stands).
    # None: no slot holds that lease, the slot is free, unreadable or v1, or the lease is
    # v1-legacy. The wrapper's next heartbeat raises LeaseLost (fencing). Bad target: ValueError.
def expired(lease, now, *, frozen=False) -> str | None
    # Not a v2 lease, or free → None; boot differs → "reboot"; pid null → "unbound" once now >
    # bind_by; proc_start None → "pid-gone"; start differs → "pid-reused"; frozen, or a
    # v1-legacy lease → None (a v1 process never heartbeats); now − heartbeat > ttl_s →
    # "no-heartbeat"; now > deadline → "deadline"; else None.
def signal(lease, sig, *, orphans_started_before=None) -> str
    # "signalled-group" | "signalled-pid" | "signalled-orphans:<n>" | "gone" | "refused:<why>".
    # Never pid ≤ 1, never this process, never an unbound lease, never a v1-legacy lease
    # ("skipped:v1-legacy (not ours to signal …)": a v1 process this loop never spawned, so
    # `pause --freeze` must not SIGSTOP it; reported, never a refusal — NR-2, the orchestrator's
    # ruling: a refusal made every resume exit 1 while that process lived). 1. identity_matches
    # must be True (False because of
    # another boot or a dead pid → "gone"; because of a different start time → "refused:not ours
    # …"; None → "refused:identity unknown …"); 2. fd = os.pidfd_open(pid); 3. the identity is
    # checked again (FD-6 pins it); 4. lease.pgid == pid and proc_pgid(pid) == pid →
    # os.killpg(pid, sig) (safe: the group id is the leader's pid and the leader was just verified
    # alive); else signal.pidfd_send_signal(fd, sig); SIGTERM is followed by SIGCONT. Without pidfd
    # (missing, or ENOSYS/EINVAL/EPERM): the start-time checks alone, reported once on stderr (D5).
    # OP-8: when the leader is gone on THIS boot, the lease led its group (pgid == pid) and
    # orphans_started_before is given, the members left of that group are signalled instead —
    # every process whose process group AND session are the lease's pgid (setsid made the leader
    # both), started no later than the bound, each through its own pidfd and checked again once
    # it is open ("signalled-orphans:<n>"; none → "gone"). The kernel never reuses a pid while a
    # group or session holds it; the bound keeps out a new session a recycled pid may have opened.
def orphan_bound(lease) -> float | None
    # The bound for signal() (epoch seconds): the last heartbeat + ttl_s (the leader was alive at
    # its heartbeat); after a thaw with no heartbeat since (the leader died while frozen, and a
    # frozen group spawns nothing): thaw.since + 60. No heartbeat → None (reach nothing).
def leases() -> dict[int, dict]                   # every slot file ({"state": "unreadable"} on error)
def thaw(since, *, now=None, until=None, lock_wait_s=None) -> list[str]
    # Leased and draining slots (v1-legacy leases excepted): heartbeat = now, deadline += the
    # frozen time, a draining slot's draining_since += the frozen time (FD-5: its grace survives
    # the freeze), and SL:thaw = {since, at: now}. Idempotent per pause (ops): a second thaw with
    # the same `since` (a resume retried after a failed CONT) adds only now − thaw.at, so a pause
    # is counted once; a new `since` starts over. An unchanged slot is not rewritten. Returns the
    # leases renewed. v2.3 (QA-I-41): it waits for the state lock at most lock_wait_s (default
    # THAW_LOCK_WAIT_S = 3 s, or the THAW_LOCK_WAIT_S variable), then StateError — the CLI exits 6.
    # until (NR-14; CLI `--until`): when the frozen time ended — resume's FIRST CONT — so a thaw
    # retried after one that gave up never credits the time the agents ran after the CONT.
def pause_mode() -> str | None                    # None (no marker, or one removed mid-read: AG-6) |
                                                  # the marker's mode ("soft" when it names none);
                                                  # present but unreadable → "freeze" (Minor 14)
def paused_frozen() -> bool                       # pause_mode() ∈ {freeze, stop}
```

CLI (used by `loop_pause.sh`, humans and tests):

```
python3 bin/lease.py list [--json]                  # every slot: state, lease, holder, pid, alive|gone|unbound
python3 bin/lease.py expired [--json]               # {slot: reason} the reaper would act on (read-only)
python3 bin/lease.py signal (--all|--slot N) SIG    # SIG ∈ STOP CONT TERM KILL; one line per lease:
                                                    #   "slot 1 L… pr-340/fix: signalled-group"
                                                    # (orphans reached with orphan_bound(slot), OP-8)
python3 bin/lease.py thaw --since YYYY-MM-DDTHH:MM:SSZ [--until YYYY-MM-DDTHH:MM:SSZ]
exit: 0 ok, 2 usage, 6 the state could not be read
signal (OP-4/FD-4) never exits 0 when something that should have been signalled was not: every
readable lease is signalled first, then exit 6 if a targeted slot file is unreadable (it may hold
a lease), else 1 if a signal was refused (`refused:<OSError>` such as EPERM, `refused:identity
unknown`, a pid ≤ 1 or this process); 0 otherwise — `gone`, `refused:not ours` (the pid was
reused: ours is gone), `refused:no pid recorded` (unbound: the wrapper checks the pause itself once
it binds, Minor 14), `skipped:v1-legacy` (NR-2) and "no lease to signal" are not failures.
```

Every reader of `lease.py` and `state.py` turns an `OSError` into `StateError` (ops: an unreadable
`state/slots` made `list`/`signal`/`thaw` exit 1 with a traceback; it is 6). Environment:
`LEASE_TTL_S` (180), `LEASE_BIND_S` (60), `LEASE_HEARTBEAT_S` (30, read by agent_run).
Tests inject identities by replacing `lease.proc_start`, `lease.proc_pgid`, `lease.boot_id` (module
functions looked up at call time) and `lease._pidfd_open` (to exercise the fallback).

### 3.2 rules.py (owner: tech lead; pure functions shared by several owners)

A rule two owners need lives here once (contracts preamble: a rule in two scripts is a rumour).
No disk, no network, no clock unless passed in; a bad argument raises ValueError.

```python
TERMINAL = frozenset({"DONE", "DONE_WITH_CONCERNS", "BLOCKED", "NEEDS_CONTEXT"})
DONE_OK = frozenset({"DONE", "DONE_WITH_CONCERNS"})
TASK_KINDS_FOR_ROUNDS = ("coderabbit",)   # Q2: only CodeRabbit findings enter automatic rounds; a
                                          # maintainer comment (mt-*) stays for a human, always
DEFAULT_GEOMETRY_PATHS = "src/*,plugin.json,tests/*,build.py,examples/*"   # E2E_GEOMETRY_PATHS default
DIRTY_ARGV = ["git", "status", "--porcelain", "--untracked-files=normal"]
    # M13: the ONE definition of a dirty worktree (run with cwd = the worktree). Every owner that
    # asks "is the tree clean?" runs exactly this argv: work.measure, publish S2, gate (before and
    # after its checks), gate_e2e (dirty_after), agent_run (the result's `dirty`).
FETCH_LOCK = "locks/git-fetch.lock"       # Minor 22: flock it (relative to ORCH_DIR) around every
                                          # run of fetch_argv — adopt/gitfacts, gate and publish
                                          # share one ref store through the worktrees
HEAVY_LOCK = "locks/heavy-build"          # v2.2 (publish-gate's request): the one e2e build at a
                                          # time — gate_e2e.py flocks it (§6.12)
MANUAL_MODEL = "manual"                   # MODEL_<X>=manual forces that agent node manual (D2)
POLICY_KEYS                               # ((key, kind, default), …): §1.3's policy, kinds int|num|str|opt
POLICY_ENUMS = {"E2E_GATE": ("before-publish", "every-push", "geometry-only"),
                "CLAIM_MODE": ("draft-pr", "local")}
POLICY_MINIMUMS                           # {key: the smallest value that makes sense} (SLOTS 1, …)

def key_for_pr(n) -> str ; def key_for_issue(n) -> str
def key_for_branch(b) -> str              # branch-<slug ≤ 56>; ValueError when nothing is left
def valid_key(key) -> bool                # ^[a-z][a-z0-9-]{0,62}[a-z0-9]$ (state.py's work/ rule)
def belongs(task, item) -> bool
    # task.pr set → task.pr == item.pr; else task.issue ∈ item.issues ∪ {item.issue}. Never raises
    # (v2.3, M-9): a number is an int or a string of digits; a malformed task or item → False
def published_for_round(item) -> bool | None
    # v2.3 (M-1), the ONE rule for "this round's fix is published" (signal 50 while a round is
    # open, reply.py before "Fixed in <sha>", task.py done): a round is open, and published.at ≥
    # round.taken_at and published.tree == head_tree. False: no open round, nothing published, an
    # older publication or another tree, or — while a round task's outcome is `fixed` — a
    # publication of round.from_tree (the M-1 residue: the fix was accepted, then discarded by a
    # `git reset --hard`, and publish-update converged onto the old commit). None: a time or the
    # tree is unknown.
def task_order(task, pushed_at) -> tuple
    # F70: (stale, pushed_at of its PR or "9999", created_at or "9999", id)
def tasks_ready_for(item, queue) -> list[dict]
    # status new, kind ∈ TASK_KINDS_FOR_ROUNDS, belongs(task, item), and NOT legacy (B6: a
    # finding from before the first v2 triage is for a human until `task.py promote`); sorted by
    # task_order(t, None). take takes the first ROUND_TASKS_MAX of them (Q3).
def task_source(task) -> str
    # M9: "inline" | "review" | "conversation". The task's `source` when triage wrote one; else
    # inferred: crrev-* → review, a task with a path → inline, otherwise conversation.
def geometry_globs(value=None) -> tuple[str, ...]
    # E2E_GEOMETRY_PATHS: comma-separated fnmatch globs ("*" crosses "/"); empty/None → the default
def e2e_required(policy_value, files, visible, geometry=None) -> bool | None
    # F43 + the orchestrator's Q1 decision. visible: the push lands on a PR the maintainer sees
    # (the first ready publication, or any push to a non-draft PR); False: a push to a draft PR.
    #   "before-publish" → visible (None stays None): the e2e before every push the maintainer
    #                      sees, fix rounds included;
    #   "every-push"     → True: also before a push to a draft PR;
    #   "geometry-only"  → None if files is None, else any file matches geometry_globs(geometry);
    #   anything else (unset, "never", a typo) → None (unknown: never routes, never green)
def fix_body_sha(task_ids, queue) -> str
    # "sha256:" + sha256("\n".join(f"{id}:{body_sha256 or ''}" for id in sorted(task_ids)))
def brief_inputs(item, queue, snapshot, answers) -> dict
    # F41/F42: {"round": round.n if the round is open else None,
    #           "body": fix_body_sha(round.tasks) if the round is open else the snapshot body_sha256
    #                   of item.issue (None when absent),
    #           "red": {k: verdicts[k].sha if verdicts[k].verdict == "red" else None
    #                   for k in ("fast", "e2e", "review")},
    #           "answers": sorted ids of answered questions of the item (consumed or not)}
def result_refusal(node, result, item, *, queue=None) -> str | None
    # B2, the ONE acceptance rule for a result (agent or manual): work.py `record` refuses to write
    # a result it refuses (exit 1 + the reason), the runner refuses to apply one (§6.7). None =
    # accepted. The checks, in this order (the first that fails is the reason):
    #   1. result.visit == W:visit + 1                      → "visit X is not W:visit+1 (Y)"
    #   2. result.status ∈ TERMINAL                         → "status … is not an outcome"
    #   3. rebase: status ∈ DONE_OK                         → "BLOCKED is not an outcome of rebase …"
    #   4. BLOCKED / NEEDS_CONTEXT: accepted, whatever the tree (refusing would lose the question;
    #      a dirty tree is caught by the stall rule, §5.4)
    #   4b. DONE_OK with no measured head (null/empty) or a `dirty` that is not a bool
    #                                                       → "not measured: …" (FD-2: unknown
    #                                                          is neither progress nor clean)
    #   5. DONE_OK and result.dirty                         → "dirty: uncommitted changes (commit,
    #                                                          stash or discard them first)"
    #   6. fix: result.head ∈ {round.from_head} ∪ {sha of a red fast/e2e verdict}, and not every
    #      round task is decided — dismissed in round.outcomes ∪ result.tasks, or (NR-9, the
    #      coordinator's ruling) no longer held by the item in the given queue: `done`,
    #      `dismissed` or `new` (a human closed it or gave it back), or `taken` by someone else
    #      (a human's take). A task taken with no holder named, or missing from the queue, is
    #      still the item's. task.py writes the queue only and never W:round.outcomes, so reply.py
    #      never posts "Not changed" on a finding a human dismissed. The runner and work.py record
    #      pass the queue
    #                                                       → "no progress: no new commit since the
    #                                                          round started or was gated red …"
    #   7. review: result.head ≠ baseline                   → "a review must not change the branch …"
    #      review: verdict ∉ {green, red}                  → "no verdict: a review that is done needs
    #                                                          its VERDICT line …" (v2.2, the runner's
    #                                                          request: manual records too)
    #   8. rebase: result.head == baseline                  → "no progress: the branch did not move …"
    #   9. implement: result.head ∈ {baseline} ∪ red shas   → "no progress: no new commit since the
    #                                                          step started …"
    #   10. implement: result.fork_read is False            → "fork not read: …" (v2.3, M-2: PG-1
    #                                                          is never skipped; record again)
    #   6b. fix: round.from_tree set, result.tree == from_tree, not all dismissed
    #                                                       → "no progress: the tree is the round's
    #                                                          starting tree (a revert is no fix) …"
    #                                                          (v2.3, M-1)
    # baseline = the agent's result.head_before, else W:manual[node].sha (the head the manual task
    # was created on) — never W:head, which a tick may already have re-measured onto the human's
    # commit. Deprecated, still accepted (v2.0 callers): result_refusal(node, status, dirty=…,
    # progress=…, outcomes=…, round_tasks=…), translated onto the same rule (no visit and no
    # red-verdict check: it carries neither).
def manual_task_id(node, subject, sha, visit, retry=0) -> str
    # man-<node>-<subject>-<sha7|none>-v<visit>, plus -r<retry> when retry > 0 (B2, M7). The runner
    # passes retry = the number of queue tasks whose id starts with the base id (any status).
def question_id(subject, node, visit, n=1, now=None) -> str
    # M8: q-<subject>-<node>-v<visit>-n<n>; subject None (a global node): q-<node>-n<n>.
    # n = 1 + the number of question tasks already queued for that (subject, node, visit).
    # `now` is accepted for v2.0 callers and ignored.
def ask_id(subject, visit) -> str                         # ask-<subject>-v<visit>
def provider_cooling(entry, policy, now) -> bool
    # M7, the ONE definition (effective_mode, the D2 switch, report.sh): entry = B:provider:<model>;
    # failures ≥ PROVIDER_MANUAL_AFTER ∧ (until > now ∨ escalated). now: epoch seconds.
def provider_withdrawable(entry, policy, now) -> bool
    # M7: a manual task a cooling provider caused may be withdrawn: no entry (a DONE_OK result
    # with that model deleted it), or not escalated and now ≥ until + BACKOFF_BASE_S.
def fetch_argv(remote, branch) -> list[str]
    # F38, the one fetch of the base: ["git", "fetch", "--quiet", "--no-tags", remote,
    #   f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"]; an unsafe name (leading "-", a
    #   space, ":", "..", a "/" in the remote) → ValueError. Run it under flock(FETCH_LOCK), with
    #   GIT_TERMINAL_PROMPT=0 and FETCH_TIMEOUT_S; rc ≠ 0 or a timeout is exit 6 for the caller.
def report_path(directory, round_n, node, visit=None, exists=None, *, orphan_at=None) -> Path
    # Minor 21, the ONE report-naming rule (v2.2: agent_run.py and `work.py record` file with it,
    # brief.py names the first form): no visit → <dir>/r<n>-<node>.md (the path the brief names);
    # visit V → <dir>/r<n>-<node>-v<V>.md, else -v<V>-2.md, -v<V>-3.md …; orphan_at T (epoch s)
    # → <dir>/r<n>-<node>-orphan-<UTC %Y%m%dT%H%M%S>.md, else -2 … — the first name exists(path)
    # does not claim (exists None: the first, unchecked); round_n None → r0. ValueError for a
    # bad node, round or visit, or for a visit and an orphan_at together.
MACHINE_WAKES = ("result", "answer", "cooldown", "capacity")
def human_parked(parked) -> bool
    # The one human-park rule (M6; v2.3, REG-3 added capacity): a non-empty W:parked whose wake_on
    # is not in MACHINE_WAKES — human, missing or unknown alike — is a human's, ended only by
    # work.py resume. The engine's wake and the runner's escalate, withdraw, consume and advance ask it.
GITHUB_WRITING_SCRIPTS = ("publish.py", "reply.py", "close.py"); GITHUB_WRITING_NODES = ("claim",)
def pause_refusal(node) -> str | None
    # v2.3 (M-5): why `node` must not run while paused, or None. By ROLE first — kind agent; a
    # script whose basename is in GITHUB_WRITING_SCRIPTS; a node in GITHUB_WRITING_NODES — and then
    # by label (efecto other than observa, rest nodes aside). The engine's pause gate and the
    # runner's re-check both ask it, so a relabelled node is still refused.
def parse_cron_register(text) -> list[tuple[str, str, str]]
    # v2.3 (m-9): the one reader of bin/crons.txt, for the validator (check 10) and
    # install_crontab.sh: (name, five-field schedule, script) per job; ValueError("crons.txt:<n>:
    # …") for a duplicate name, a name outside [a-z0-9][a-z0-9-]*, a schedule without five fields
    # (a trailing comment adds fields), an absolute or .. script, a % in it, an unbalanced quote,
    # or no job at all.
def parse_porcelain(text) -> dict
    # DIRTY_ARGV's output → {"tracked": [paths], "untracked": [paths]} (a rename keeps its new
    # path). Dirty = either list not empty. gate_e2e: tracked → red, untracked only → unknown.
def policy_from_env(env=None) -> dict
    # Every POLICY_KEYS key: unset/empty → its default; a value that is not a number → its default
    # (as v1); MODEL_FIX unset → MODEL_IMPLEMENT; a MODEL_* value is kept as written, so the
    # literal "manual" survives (and MODEL_FIX=manual does not fall back).
def policy_problems(env=None) -> list[str]
    # B7: one line per value the loop cannot run on — not a number ("… is not a number: the
    # default N is used"), below POLICY_MINIMUMS, or not one of POLICY_ENUMS. env: the raw
    # environment (default os.environ). The runner raises one question while it is not empty.
def agent_model(policy, key) -> str | None
    # D2: the model an agent node runs on (key: MODEL_IMPLEMENT | MODEL_REVIEW | MODEL_FIX |
    # MODEL_TRIAGE), or None = the node runs manual: unset, empty, or the literal "manual" (any case).
```

---

## 4. `workflow.json` v2 (owner: engine)

### 4.1 Schema

Top level: `{"version": 2, "name", "description", "carriles", "escritores", "defaults",
"senales": [signal…], "nodos": [node…], "aristas": [edge…]}`. `flujo`/`orden` are gone: the order of
global nodes is their order in `nodos`, the transitions are `aristas`.

**Signal**: `{"id", "ambito": "global"|"item", "lee": ["<file>:<field>"…], "escrito_por":
[<node id>|"runner"|"humano"…], "doc", "niega": <signal id>|null}`. `niega: X` means the value is
NOT3(X) (§5.2). Only graph signals are declared (v2.1, cut O2): the engine's gates are constants of
`workflow.py` (end of §4.2).

**Edge**: `{"id": "E1"…"E37" | "E20b" | "E20c" | "E25b" | "E25c", "de": <node id>|"*", "a": <node
id>, "si": <signal>, "si_todas": [<signal>…], "si_no": [<signal>…], "excepto": [<node id>…],
"doc"}` (v2.2: every edge carries the `id` of §4.4, the one the `decide` line and `--explain` name). An edge holds iff `si` is True, every `si_todas` is
True and every `si_no` is **False** (an unknown never routes, §5.2); no condition key = always.
`de: "*"` means "from any item node except the target, terminal nodes and `excepto`"; `*` edges are
tried before the node's own edges, in file order; within a node, edges are tried in file order and
**the first edge that holds decides the target** (later edges are not considered even if the target
is ineligible: the item then waits with the reason).

**Node** fields (`defaults` fills every field a node omits):

| field | values | meaning |
|---|---|---|
| `id`, `titulo` | str | unique id; one line |
| `kind` | `script` \| `agent` \| `reposo` | `reposo` runs nothing: entering it is a transition |
| `script` | path \| null | script nodes (null only when `modo: manual`); agent nodes: `bin/agent_run.py` |
| `prompt` | path \| null | agent nodes |
| `args` | [str] | argv template, placeholders §5.5 |
| `ambito` | `global` \| `item` | what a subject is (the slot scope is gone with the `reap` node, cut O1) |
| `carril` | `observe` \| `work` \| `heavy` | the lane that runs it |
| `efecto` | `observa` \| `local` \| `agente` \| `publica` | observa: writes only our state; local: git/builds/files in a worktree or ORCH_DIR; agente: spends a model; publica: visible on GitHub |
| `precondiciones` | [signal] | all True |
| `hecho_si` | [signal] | all True ⇔ the node's outcome for the current inputs is recorded; `[]` only for `reposo` |
| `recursos` | `{"slot", "heavy", "github"}` bools | a slot lease (agents), the heavy lane, GitHub (backoff) |
| `requiere` | [policy key] | non-empty policy values needed to run automatically (D2) |
| `timeout_s` | int > 0 | script: subprocess timeout; agent: the lease deadline (start-to-close) |
| `si_falla` | `retry` \| `escalate` | exit 1 policy (§6.4) |
| `reintentos_max` | int ≥ 0 | retries: `1 + reintentos_max` failed runs (exit 1) lead to `si_falla_tras_reintentos` |
| `si_falla_tras_reintentos` | `escalate` | |
| `si_6` | `{"backoff": "node"\|"github"\|"provider", "escalar_tras": int\|null}` | exit 6 policy (§6.5) |
| `max_rondas` | int \| policy key \| null | entries of the node per round; with `inicia_ronda`: rounds per item |
| `inicia_ronda` | bool | the node opens a round (resets `rondas`) |
| `modo` | `auto` \| `manual` | manual: a human task, the item parked (§6.9) |
| `manual` | str \| null | the manual task's instruction (placeholders §5.5); required when the node can be manual |
| `implemented` | bool | false: skipped and reported (F14) |
| `entrada`, `terminal` | bool | items are created here / no out-edge allowed |
| `lee`, `escribe` | ["<file>:<field>"…] | documentation, and the input of the F50 writer check |

`<file>:<field>` grammar: `state/work/<key>.json:verdicts.fast`, `…:{a,b,c}` (several fields),
`…:*` (every field), `<file>:exists`. `escritores` declares what `runner` and `humano` write, in
the same grammar, so every `escrito_por` entry has an `escribe` list.

```json
"carriles": {
  "observe": {"script": "bin/watch.sh",          "cron": "woodwork-watch",    "doc": "snapshot, adopt, triage, select; the runner reaps"},
  "work":    {"script": "bin/pipeline.sh",       "cron": "woodwork-pipeline", "doc": "item nodes, claim; the runner reaps and consumes results"},
  "heavy":   {"script": "bin/gate_e2e_queue.sh", "cron": "woodwork-gate-e2e", "doc": "gate-e2e, one at a time, FIFO by node_since"}},
"escritores": {
  "runner": {"escribe": ["state/work/<key>.json:{node,visit,node_since,rondas,next,stall_visit,fork_expect,results,round.outcomes,verdicts.review,running,manual,parked,last_error,head,head_tree,dirty,on_branch,measured_at}",
                         "state/attempts.json:*", "state/backoff.json:*", "state/policy.json:*", "state/queue.json:*",
                         "state/answers.json:*", "state/slots/<n>.json:*", "state/results/<lease>.json:consumed_at"]},
  "humano": {"escribe": ["locks/loop-paused:{exists,mode}", "deps.json:*", "state/policy.json:*",
                         "state/answers.json:{answer,answer_at}", "state/results/<lease>.json:*", "state/work/<key>.json:*",
                         "state/queue.json:{status,note,taken_by,taken_at}", "state/selection.json:{consumed_at,consumed_by,consumed_note}",
                         "state/attempts.json:*", "state/backoff.json:*", "reports/work/<key>/pr-body.md:exists",
                         "state/work/<key>.json:{rounds_base,parked,closed,rondas,stall_visit,stall_from,node,visit,node_since,issue_bodies,fork_expect,fork_head,fork_head_at}"]}},
"defaults": {"kind": "script", "script": null, "prompt": null, "args": [], "ambito": "item", "carril": "work",
  "efecto": "local", "precondiciones": [], "recursos": {"slot": false, "heavy": false, "github": false},
  "requiere": [], "timeout_s": 600, "si_falla": "retry", "reintentos_max": 2,
  "si_falla_tras_reintentos": "escalate", "si_6": {"backoff": "node", "escalar_tras": 8},
  "max_rondas": null, "inicia_ronda": false, "modo": "auto", "manual": null, "implemented": true,
  "entrada": false, "terminal": false, "lee": [], "escribe": []}
```

### 4.2 The signals (every graph signal; v2.1 renumbered them — the names are the contract)

Values are three-valued (True/False/None). `visit` is `W:visit`; "pending" results carry
`visit + 1` (the visit the item will have once it is at that node, §5.4); "current" results carry
`visit`. `fetched` is `S:fetched_at`; `version`, `inputs` per §1.5. Engine gates (paused, a slot
or a manual slot free, backoffs, busy, parked, rounds, stalls) are **not** signals in v2.1 (cut
O2): they are constants of `workflow.py`, named in skip reasons, listed after the table.

| # | id | ámbito | lee | escrito_por | value |
|---|---|---|---|---|---|
| 1 | `snapshot_present` | global | `S:fetched_at` | snapshot | the snapshot parses and `fetched_at` parses |
| 2 | `snapshot_fresh` | global | `S:fetched_at`, `P:SNAPSHOT_MAX_AGE_MIN` | snapshot, runner | present ∧ 0 ≤ now − fetched < 60·SNAPSHOT_MAX_AGE_MIN − 60 (M2: the previous tick's read is always stale, one read per tick) |
| 3 | `snapshot_recent` | global | `S:fetched_at`, `P:TRIAGE_MAX_AGE_MIN` | snapshot, runner | present ∧ now − fetched ≤ 60·TRIAGE_MAX_AGE_MIN (Minor 24: triage's precondition) |
| 4 | `legacy_slots` | global | `SL:schema` | adopt, humano | ∃ a slot file whose `schema` ≠ 2 (an unreadable slot file → None, never True: v2.3, M-10 — it may be a torn v2 lease, never a v1 file to migrate) |
| 5 | `adopt_current` | global | `M:adopt`, `SL:schema` | adopt | ∀ src ∈ WATERMARKS.adopt: `marks.adopt[src] == version(src)`, ∧ ¬legacy_slots (no mark → False); an unreadable slot (`legacy_slots` None) counts as nothing to migrate — `migrate_v1` leaves it in place (M-10), so otherwise adopt would rerun every tick (v2.3) |
| 6 | `triage_current` | global | `M:triage` | triage | ∀ src ∈ WATERMARKS.triage equal |
| 7 | `selection_current` | global | `SEL:{inputs,consumed_at}` | select, humano | selection present ∧ `inputs == inputs(select)` ∧ `consumed_at` null |
| 8 | `selection_picks_issue` | global | `SEL:pick` | select | selection_current ∧ `pick.kind == "issue"` |
| 9 | `claim_done` | global | `SEL:consumed_at` | select, humano | `consumed_at` not null |
| 10 | `item_gone` | item | `W:{pr,issue,pr_known_since,created_at,gone}`, `S:{prs,issues,fetched_at}` | adopt, close, snapshot | pr set: pr ∉ S.prs ∧ fetched > pr_known_since; else issue set ∧ issue ∉ S.issues ∧ fetched > created_at; and not (`gone.state == "open"` ∧ `gone.checked_at ≥ fetched`); no snapshot, or a snapshot whose `prs`/`issues` is not a list → None (v2.3, m-5) |
| 11 | `item_closed` | item | `W:closed` | close, humano | `closed` not null |
| 12 | `worktree_present` | item | `W:{worktree,head,on_branch}` | adopt, runner | worktree set ∧ head measured ∧ `on_branch` (M11: HEAD is the item's branch) |
| 13 | `tree_clean` | item | `W:dirty` | adopt, runner | `dirty` is False (null → None); dirty = `rules.DIRTY_ARGV` printed anything (M13) |
| 14 | `head_in_sync` | item | `W:{head,fork_head}` | adopt, runner, publish, publish-update | both set → head == fork_head; else None |
| 15 | `pr_open` | item | `W:{pr,gone}`, `S:{prs,fetched_at}` | adopt, snapshot, close | pr ∈ S.prs numbers (pr null → False; no snapshot, or a snapshot whose `prs` is not a list → None); **True** when `W:gone.state == "open"` with `gone.checked_at ≥ fetched` (v2.3, M-3: close read GitHub after the snapshot that missed the PR) |
| 16 | `pr_published` | item | `W:{pr,published}`, `S:{prs,fetched_at}` | adopt, snapshot, publish | (pr_open ∧ ¬S.prs[pr].draft) ∨ (`published.mode` ∈ {create, ready} ∧ (no snapshot ∨ `published.at` > fetched)) |
| 17 | `pr_conflicts` | item | `S:prs`, `W:{pr,fork_head}` | snapshot, adopt, publish-update | pr null → False (B4); S.prs[pr].sha ≠ fork_head → None; else `mergeable` False → True, True → False, null → None |
| 18 | `draft_idle` | item | `S:prs`, `A`, `P:CLAIM_IDLE_DAYS` | snapshot, humano, runner | S.prs[pr].draft ∧ now − updated_at ≥ 86400·CLAIM_IDLE_DAYS (14) ∧ no answered question with source `draft-idle` and `about == updated_at` |
| 19 | `issue_body_changed` | item | `W:issue_bodies`, `S:issues` | adopt, brief, humano, snapshot | ∃ n ∈ issue_bodies: n open in S ∧ S body_sha256 ≠ issue_bodies[n] |
| 20 | `pr_body_present` | item | `reports/work/<key>/pr-body.md:exists` | implement, humano | the file exists and is not empty |
| 21 | `tasks_ready` | item | `Q` | triage, take, done, close, humano | `rules.tasks_ready_for(item, queue)` not empty: new, CodeRabbit (Q2), not `legacy` (B6), the item's |
| 22 | `round_capacity` | global | `SL:{state,schema}`, `Q`, `P:{SLOTS,MANUAL_SLOTS,MODEL_FIX,MODEL_IMPLEMENT,PROVIDER_MANUAL_AFTER}`, `B` | fix, implement, review, runner, humano | the capacity the round's `fix` will need: effective_mode(fix) auto → leased + draining slots < SLOTS ∧ no v1 slot in 1..SLOTS; manual → open manual tasks of agent nodes < MANUAL_SLOTS (M3; take's precondition, so a round never waits for capacity with its tasks taken) |
| 23 | `round_open` | item | `W:round` | take, done | round set ∧ `closed_at` null |
| 24 | `round_closed` | item | `W:round` | done | round set ∧ `closed_at` set |
| 25 | `brief_current` | item | `W:{brief,round,verdicts}`, `Q`, `S:issues`, `A` | brief, take, gate, gate-e2e, runner, triage, humano, snapshot | `brief.inputs == rules.brief_inputs(…)` ∧ the brief file exists |
| 26 | `brief_stale` | item | — (`niega: brief_current`) | brief | |
| 27 | `fix_result` | item | `W:{results,visit}` | runner | pending: `results.fix.visit == visit+1` ∧ status ∈ TERMINAL |
| 28 | `fix_done` | item | `W:{results,visit,round,head}` | runner, take | current: `results.fix.visit == visit` ∧ status ∈ DONE_OK ∧ head ≠ `round.from_head` |
| 29 | `round_all_dismissed` | item | `W:{results,visit,round,head}` | runner, take | current: `results.fix.visit == visit` ∧ DONE_OK ∧ head == from_head ∧ tasks ≠ [] ∧ every outcome is `dismissed` |
| 30 | `agent_blocked` | item | `W:{results,node,visit}` | runner | node ∈ {fix, implement, review} ∧ `results[node].visit == visit` ∧ status ∈ {BLOCKED, NEEDS_CONTEXT} |
| 31 | `implement_result` | item | `W:{results,visit}` | runner | pending: `results.implement.visit == visit+1` ∧ TERMINAL |
| 32 | `implement_done` | item | `W:{results,visit}` | runner | current: `results.implement.visit == visit` ∧ DONE_OK ∧ `progress` |
| 33 | `review_finished` | item | `W:{verdicts,results,head_tree,visit}` | runner | (`verdicts.review.tree == head_tree` ∧ verdict ∈ {green, red}) ∨ (`results.review.visit == visit+1` ∧ status ∈ {BLOCKED, NEEDS_CONTEXT}) (Minor 3) |
| 34 | `review_green` | item | `W:{verdicts,head_tree}` | runner | `verdicts.review.tree == head_tree` ∧ green |
| 35 | `review_red` | item | `W:{verdicts,head_tree}` | runner | same ∧ red |
| 36 | `rebase_result` | item | `W:{results,visit}` | runner | pending: `results.rebase.visit == visit+1` ∧ DONE_OK |
| 37 | `ask_result` | item | `A`, `W:visit` | humano | pending (M5): `A[rules.ask_id(key, visit+1)].answer` is set — ask's `hecho_si` |
| 38 | `question_answered` | item | `A`, `W:visit` | humano | current (M5): `A[rules.ask_id(key, visit)].answer` is set — E35–E37 |
| 39 | `fast_current` | item | `W:{verdicts,head_tree}` | gate, adopt, runner, publish, publish-update | `verdicts.fast.tree == head_tree` ∧ verdict ∈ {green, red} |
| 40 | `fast_stale` | item | — (`niega: fast_current`) | gate | the tree moved under the gate (M1, E20b) |
| 41 | `fast_green` | item | `W:{verdicts,head_tree}` | gate, runner | fast_current ∧ green |
| 42 | `fast_red` | item | `W:{verdicts,head_tree}` | gate, runner | fast_current ∧ red |
| 43 | `behind_base` | item | `W:verdicts` | gate | fast_current → `behind > 0` (null → None); not current → None |
| 44 | `rebase_required` | item | `W:{verdicts,pr,published,fork_head}`, `S:prs` | gate, adopt, snapshot, publish | AND3(behind_base, OR3(NOT3(pr_published), pr_conflicts)) (B4: a branch that contains the fetched base tip cannot conflict with it; `mergeable` only decides whether a branch that IS behind must be rebased) |
| 45 | `e2e_required` | item | `P:{E2E_GATE,E2E_GEOMETRY_PATHS}`, `W:{verdicts,head_tree}` | runner, gate, humano | `rules.e2e_required(E2E_GATE, fast.files if fast_current else None, visible=True, geometry=E2E_GEOMETRY_PATHS)`: both publication nodes make their push visible to the maintainer (Q1) |
| 46 | `e2e_current` | item | `W:{verdicts,head_tree}` | gate-e2e, adopt, runner, publish, publish-update | `verdicts.e2e.tree == head_tree` ∧ verdict ∈ {green, red} |
| 47 | `e2e_green` | item | `W:{verdicts,head_tree}` | gate-e2e, runner | current ∧ green |
| 48 | `e2e_red` | item | `W:{verdicts,head_tree}` | gate-e2e, runner | current ∧ red |
| 49 | `e2e_ok` | item | `P:{E2E_GATE,E2E_GEOMETRY_PATHS}`, `W:{verdicts,head_tree}` | gate, gate-e2e, runner, humano | e2e_required False → True; True → e2e_green; None → None |
| 50 | `published_current` | item | `W:{published,head_tree,fork_head,round}` | publish, publish-update, adopt, runner, take, done | `published.tree == head_tree` ∧ `published.sha == fork_head`, and **while a round is open** also `rules.published_for_round(item)` (v2.3, M-1: `published.at ≥ round.taken_at` — a publication from before the round never satisfies a round's publish-update; and, QA's verification, the M-1 residue: while a round task's outcome is `fixed`, a publication of `round.from_tree` never does either — the fix was discarded, so publish-update's run converges without progress and escalates, §6.4, instead of reply citing a commit without the fix) |
| 51 | `replied` | item | `W:round` | reply, runner | round_open ∧ every task with an outcome has `round.replies[task]` |
| 52 | `fork_expect_known` | item | `W:fork_expect` | adopt, runner, publish, publish-update, humano | `W:fork_expect` is set (B3; v2.3: it is the only source of `{fork_expect}`). A precondition of **both** publications (in HUMAN_ONLY): publish-update (B3) and, since v2.2, publish `--first` (PG-1: a first publication after an implement push names the head the loop vouched for). It is a precondition of take and rebase too, **before** `fork_unmoved` (v2.3): a fork nobody vouched for is False — HUMAN_ONLY — so it escalates after `STALL_AFTER_S` with the way out in the question: "the loop vouches for no fork head (B3): look at the fork's <sha7>, sync the worktree with it, then python3 bin/work.py vouch <key>" — or, with no fork head known, "push the branch if the fork has none (adopt then records it), else sync the worktree with it and run python3 bin/work.py vouch <key>" (QA-I-06) |
| 53 | `fork_unmoved` | item | `W:{fork_head,fork_expect}` | adopt, runner, publish, publish-update, humano | both set → `fork_head == fork_expect` (the fork is where the loop last vouched it to be); else None. v2.3 (C-1): a precondition of `rebase` and `take`, in HUMAN_ONLY — a fork moved by someone else escalates, and is never vouched for automatically (`work.py vouch` is the human's way) |
| 54 | `fix_in_worktree` | item | `W:{fix_in_worktree, head_tree, round.fix_head, round.fix_tree, round.from_tree, round.outcomes, round.closed_at}` | adopt, runner, humano, take, done | while a round is open and any of its tasks' outcome is `fixed`: `W:fix_in_worktree` (§1.3: `fix_head` an ancestor of `HEAD`, or `HEAD`'s tree `fix_tree`) — True; False: the accepted fix is no longer in the worktree; None: not yet measured against this fix. A round with no `fix_head` (accepted before it was recorded) is judged by tree only: False when `W:head_tree == round.from_tree`, else True. With no open round or no fixed task it is True (there is no fix to keep). **HUMAN_ONLY**, a precondition of publish-update and of rebase (the orchestrator's rulings: no publication without the accepted fix, and no rebase from a worktree that lost it). False escalates after `STALL_AFTER_S` with a question naming the sha and the two ways out: restore the fix (`git cherry-pick <sha>`, or reset to it), or abandon the round with `python3 bin/work.py move <key> --node waiting --why T`. None waits for the next measure; unknown at a working node, like any HUMAN_ONLY precondition, it escalates as "could not measure" only after `STALL_AFTER_S` (m-1) |

**Every "Fixed in" path (signals 50 and 54; the orchestrator's ruling).** reply cites a
publication only when signal 50 holds, which in a round is `rules.published_for_round`. Two rules
keep it from citing a publication that lacks the round's accepted fix:
- **signal 54** stops publish-update while the accepted fix is not in the worktree: a reset (to
  the round's start, or to someone else's commit, NR-4), a checkout of another commit. No
  publication is made without the fix, and the item no longer loops through a publish-update
  that converges without progress (I8). It is a precondition of rebase too, and an accepted
  rebase carries the fix forward only when the round's diff applies in reverse to the rebased
  head (`work.fix_changes_in`, QA-I-11, QA-I-12), so neither a **rebase after a reset** nor a
  rebase that itself drops the fix launders the loss;
- **the M-1 residue in `published_for_round`** (unchanged) stops reply when the publication is of
  `round.from_tree` while a task is `fixed`. That is the revert commit that restores the starting
  tree exactly: the fix stays in the history, so signal 54 holds, but the squash publishes the old
  tree.
Together they close every path on which the fix's commit leaves the worktree, and every
publication of the starting tree. Outside a rebase, no rule reads the diff: a later commit on top
of the fix that edits it away together with other changes is new work by whoever made it, the
gates judge it like any other, and the `fixed` outcome stands as recorded. The rebase's content
check is conservative: a conflict resolved so that the fix's lines or their surroundings changed
fails it, and the item escalates for a human to look.

**Engine gates** (constants of `workflow.py`, cut O2; each names itself in the skip reason): `paused`
(`locks/loop-paused` exists), `paused_freeze` (its mode is freeze/stop or it is unreadable),
`github_backoff` (`B:github` escalated or live), `slot_free` (leased + draining < SLOTS, no v1 slot
in 1..SLOTS: the resource of agent nodes, F48/F57), `manual_free` (open manual tasks of agent nodes
< MANUAL_SLOTS: the resource of `accion: manual` of an agent node, M3), `item_busy` (a lease holds
the key, or `W:running` names a process `view.alive` does not know dead, or **`view.results` holds
an unconsumed result of the key**, B5), `item_parked` (§5.4 wake), `node_backoff`
(`B:node:<id>:<key>` escalated or live, or `attempts[<id>:<key>].retry_after` > now),
`provider_cooling` (`rules.provider_cooling(B:provider:<model>, policy, now)`, M7),
`rounds_exhausted` (§5.4), `stalled` (§5.4, B7). `lease_expired`/`lease_settled` and the `reap` node
are gone (cut O1): the runner reaps in-process (§6.8).

### 4.3 The nodes (every one; omitted fields take `defaults`)

`AGENT_ARGS` (written out in each agent node of the file): `["--lease", "{lease}", "--item",
"{key}", "--node", "{node}", "--visit", "{run_visit}", "--worktree", "{worktree}", "--branch",
"{branch}", "--brief", "{brief}", "--prompt", "{prompt}", "--model", "{model}", "--timeout",
"{turn_timeout_s}", "--nudges", "{nudges}", "--target-dir", "{target_dir}"]`.

```json
[
 {"id": "snapshot", "titulo": "One read of GitHub, reused by every node", "ambito": "global", "carril": "observe",
  "efecto": "observa", "script": "bin/snapshot.py", "args": ["--refresh"], "hecho_si": ["snapshot_fresh"],
  "recursos": {"github": true}, "timeout_s": 900, "reintentos_max": 3, "si_6": {"backoff": "github", "escalar_tras": 12},
  "escribe": ["state/snapshot.json:*"]},
 {"id": "adopt", "titulo": "Reconcile worktrees, branches, PRs and issues; create and refresh work items; migrate v1 slots",
  "ambito": "global", "carril": "observe", "efecto": "observa", "script": "bin/adopt.py",
  "precondiciones": ["snapshot_present"], "hecho_si": ["adopt_current"], "recursos": {"github": true}, "timeout_s": 900,
  "escribe": ["state/issues.json:*", "state/prs.json:*", "state/marks.json:adopt", "state/slots/<n>.json:*",
              "state/archive/slots-v1/<n>.json:*",
              "state/work/<key>.json:{schema,key,kind,branch,issue,created_at,created_by,pr,pr_known_since,issues,title,worktree,issue_bodies,fork_head,fork_head_at,fork_expect,head,head_tree,dirty,on_branch,measured_at,node,visit,node_since,parked,closed,legacy_slot}"]},
 {"id": "triage", "titulo": "CodeRabbit's three sources and the maintainer's comments become queued tasks",
  "ambito": "global", "carril": "observe", "efecto": "observa", "script": "bin/triage.py",
  "precondiciones": ["snapshot_recent"], "hecho_si": ["triage_current"], "timeout_s": 300,
  "escribe": ["state/queue.json:*", "state/marks.json:triage"]},
 {"id": "select", "titulo": "Whether a NEW issue may start, and which one", "ambito": "global", "carril": "observe",
  "efecto": "observa", "script": "bin/select.py", "args": ["--write"], "precondiciones": ["adopt_current"],
  "hecho_si": ["selection_current"], "timeout_s": 120,
  "escribe": ["state/selection.json:{schema,at,inputs,pick,open_ours,room,consumed_at,consumed_by,consumed_note}"]},
 {"id": "claim", "titulo": "Claim the selected issue: a draft PR (CLAIM_MODE=draft-pr) or a branch (manual in v2, D3)",
  "ambito": "global", "carril": "work", "efecto": "publica", "modo": "manual",
  "precondiciones": ["selection_picks_issue"], "hecho_si": ["claim_done"], "recursos": {"github": true},
  "manual": "Claim issue #{issue}, in this order (M14): 1. python3 bin/work.py claim --check --issue {issue} (the fresh read of F56, before anything is visible); 2. create fix/{issue}-<slug> and its worktree; 3. with CLAIM_MODE=draft-pr open the draft PR whose body says 'Closes #{issue}'; 4. python3 bin/work.py claim --issue {issue} --branch <branch> --worktree <path> [--pr <n>]",
  "escribe": ["state/selection.json:{consumed_at,consumed_by,consumed_note}", "state/work/<key>.json:*", "state/queue.json:{status,note}"]},
 {"id": "claimed", "titulo": "An item that holds a branch (and its draft PR) and is not briefed yet",
  "kind": "reposo", "efecto": "observa", "entrada": true, "hecho_si": []},
 {"id": "waiting", "titulo": "An open PR of ours at rest: waiting on CodeRabbit, the maintainer or a merge",
  "kind": "reposo", "efecto": "observa", "entrada": true, "hecho_si": []},
 {"id": "take", "titulo": "Open a fix round: take this PR's new, non-legacy CodeRabbit tasks, all at once (at most ROUND_TASKS_MAX)",
  "script": "bin/task.py", "args": ["take", "--item", "{key}"], "efecto": "local",
  "precondiciones": ["tasks_ready", "triage_current", "worktree_present", "fork_expect_known", "head_in_sync", "fork_unmoved", "round_capacity"], "hecho_si": ["round_open"],
  "timeout_s": 60, "inicia_ronda": true, "max_rondas": "ROUNDS_MAX",
  "escribe": ["state/queue.json:{status,taken_by,taken_at}", "state/work/<key>.json:{round}"]},
 {"id": "brief", "titulo": "The brief: the findings or the issue body verbatim, the area doc, the commands, the last red verdict, the answers",
  "script": "bin/brief.py", "args": ["--item", "{key}"], "efecto": "local", "precondiciones": ["worktree_present"],
  "hecho_si": ["brief_current"], "timeout_s": 120,
  "escribe": ["briefs/work/<key>/*", "state/work/<key>.json:{brief,issue_bodies}", "state/answers.json:consumed_at"]},
 {"id": "fix", "titulo": "Fix the round's findings in the worktree: commits, no push, an outcome per task",
  "kind": "agent", "script": "bin/agent_run.py", "prompt": "prompts/fix.md", "args": "AGENT_ARGS", "efecto": "agente",
  "precondiciones": ["round_open", "worktree_present", "tree_clean"], "hecho_si": ["fix_result"],
  "recursos": {"slot": true}, "requiere": ["MODEL_FIX"], "timeout_s": 12600,
  "si_6": {"backoff": "provider", "escalar_tras": 6}, "max_rondas": 3,
  "manual": "Fix round {round} of PR #{pr} by hand: read {brief}, commit in {worktree} (do not push), then: python3 bin/work.py record {key} fix --status DONE --task <id>=fixed|dismissed:<reason> …",
  "escribe": ["state/results/<lease>.json:*", "state/slots/<n>.json:*", "reports/work/<key>/*"]},
 {"id": "implement", "titulo": "TDD on a NEW issue: the failing test first, the smallest fix, one commit pushed to the fork (manual in v2, D3)",
  "kind": "agent", "script": "bin/agent_run.py", "prompt": "prompts/implement.md", "args": "AGENT_ARGS", "efecto": "agente",
  "modo": "manual", "precondiciones": ["worktree_present", "tree_clean"], "hecho_si": ["implement_result"],
  "recursos": {"slot": true}, "requiere": ["MODEL_IMPLEMENT"], "timeout_s": 14400,
  "si_6": {"backoff": "provider", "escalar_tras": 6}, "max_rondas": 3,
  "manual": "Implement issue #{issue} in {worktree} following {brief} (TDD, one commit, push to the fork) and write reports/work/{key}/pr-body.md, then: python3 bin/work.py record {key} implement --status DONE",
  "escribe": ["state/results/<lease>.json:*", "state/slots/<n>.json:*", "reports/work/<key>/*", "reports/work/<key>/pr-body.md:exists"]},
 {"id": "review", "titulo": "A second agent: the spec verdict and the quality verdict, per tree (manual in v2, D3)",
  "kind": "agent", "script": "bin/agent_run.py", "prompt": "prompts/review.md", "args": "AGENT_ARGS", "efecto": "agente",
  "modo": "manual", "precondiciones": ["worktree_present", "tree_clean"], "hecho_si": ["review_finished"],
  "recursos": {"slot": true}, "requiere": ["MODEL_REVIEW"], "timeout_s": 7200,
  "si_6": {"backoff": "provider", "escalar_tras": 6}, "max_rondas": 3,
  "manual": "Review {key} at {sha7} with prompts/review.md, then: python3 bin/work.py record {key} review --status DONE --verdict green|red",
  "escribe": ["state/results/<lease>.json:*", "state/slots/<n>.json:*", "reports/work/<key>/*"]},
 {"id": "gate", "titulo": "Fast gate: fmt, clippy -D warnings, tests, packed manifest, examples, generated files, help links",
  "script": "bin/gate.py", "args": ["--worktree", "{worktree}", "--item", "{key}", "--expect-sha", "{sha}", "--target-dir", "{target_dir}", "--json"],
  "efecto": "local", "precondiciones": ["worktree_present", "tree_clean"], "hecho_si": ["fast_current"],
  "recursos": {"github": true}, "timeout_s": 2400, "si_6": {"backoff": "node", "escalar_tras": 6}, "max_rondas": 10,
  "escribe": ["state/work/<key>.json:verdicts.fast", "state/budget.json:*", "gates/<key>/<sha>/fast.json"]},
 {"id": "gate-e2e", "titulo": "The full suite, one at a time: python3 build.py with the real CLI", "carril": "heavy",
  "script": "bin/gate_e2e.py", "args": ["--worktree", "{worktree}", "--item", "{key}", "--expect-sha", "{sha}", "--target-dir", "{target_dir}"],
  "efecto": "local", "precondiciones": ["fast_green", "worktree_present", "tree_clean"], "hecho_si": ["e2e_current"],
  "recursos": {"heavy": true}, "timeout_s": 2700, "reintentos_max": 1, "si_6": {"backoff": "node", "escalar_tras": 4},
  "max_rondas": 6, "escribe": ["state/work/<key>.json:verdicts.e2e", "gates/<key>/<sha>/e2e.json"]},
 {"id": "rebase", "titulo": "Rebase on the fetched base; the tree is gated again (manual in v2, D3)", "modo": "manual",
  "efecto": "local", "precondiciones": ["worktree_present", "fix_in_worktree", "fork_expect_known", "fork_unmoved"], "hecho_si": ["rebase_result"], "max_rondas": 3,
  "manual": "Rebase {branch} in {worktree} onto {base_ref} (conflicts on GitHub, or a first publication behind its base). Do not push. Then: python3 bin/work.py record {key} rebase --status DONE"},
 {"id": "publish", "titulo": "First publication: squash, push, open the PR or ready the draft claim, with a body that passes pr-checks",
  "script": "bin/publish.py", "args": ["--first", "--worktree", "{worktree}", "--branch", "{branch}", "--item", "{key}",
  "--gated-sha", "{gated_sha}", "--title", "{title}", "--body-file", "{pr_body}", "--expect-remote", "{fork_expect}"], "efecto": "publica",
  "precondiciones": ["fast_green", "e2e_ok", "pr_body_present", "tree_clean", "fork_expect_known"], "hecho_si": ["published_current"],
  "recursos": {"github": true}, "si_falla": "escalate", "reintentos_max": 0, "si_6": {"backoff": "node", "escalar_tras": 6},
  "escribe": ["state/work/<key>.json:{published,pr,pr_known_since,fork_head,fork_head_at,fork_expect,head,head_tree,dirty,on_branch,measured_at}"]},
 {"id": "publish-update", "titulo": "A fix round under the open PR: squash on the merge-base, verify the gated tree, push with the lease",
  "script": "bin/publish.py", "args": ["--update", "--worktree", "{worktree}", "--branch", "{branch}", "--item", "{key}",
  "--gated-sha", "{gated_sha}", "--expect-remote", "{fork_expect}"], "efecto": "publica",
  "precondiciones": ["fast_green", "e2e_ok", "pr_open", "tree_clean", "fix_in_worktree", "fork_expect_known"], "hecho_si": ["published_current"],
  "recursos": {"github": true}, "si_falla": "escalate", "reintentos_max": 0, "si_6": {"backoff": "node", "escalar_tras": 6},
  "escribe": ["state/work/<key>.json:{published,fork_head,fork_head_at,fork_expect,head,head_tree,dirty,on_branch,measured_at}"]},
 {"id": "reply", "titulo": "Answer each finding of the round in its own thread, with the sha or the reason",
  "script": "bin/reply.py", "args": ["--item", "{key}"], "efecto": "publica", "precondiciones": ["round_open"],
  "hecho_si": ["replied"], "recursos": {"github": true}, "timeout_s": 300, "si_6": {"backoff": "github", "escalar_tras": 8},
  "escribe": ["state/work/<key>.json:round.replies"]},
 {"id": "done", "titulo": "Close the round: fixed tasks done with the sha, dismissed ones with the reason, the rest released",
  "script": "bin/task.py", "args": ["done", "--item", "{key}"], "efecto": "observa", "precondiciones": ["round_open"],
  "hecho_si": ["round_closed"], "timeout_s": 60,
  "escribe": ["state/queue.json:{status,note,done_sha,taken_by,taken_at}", "state/work/<key>.json:round.closed_at"]},
 {"id": "ask", "titulo": "A decision the loop cannot take: a parked question, resumed on the answer (manual in v2, D3)",
  "modo": "manual", "efecto": "publica", "hecho_si": ["ask_result"],
  "manual": "Answer the question of {key} ({question_source}): {question} Then: python3 bin/work.py answer {key} --text \"…\"",
  "escribe": ["state/answers.json:{answer,answer_at}"]},
 {"id": "close", "titulo": "Merged, closed or abandoned: confirm with GET pulls/<n>, record it, release what the loop holds; delete nothing (D4)",
  "script": "bin/close.py", "args": ["--item", "{key}"], "efecto": "observa", "hecho_si": ["item_closed"],
  "recursos": {"github": true}, "timeout_s": 120, "terminal": true, "si_6": {"backoff": "github", "escalar_tras": 12},
  "escribe": ["state/work/<key>.json:{gone,closed}", "state/queue.json:{status,note}", "state/slots/<n>.json:*"]}
]
```

`"args": "AGENT_ARGS"` above is shorthand in this document only: the file carries the list.
D2/D3 in the catalog: `fix` is `modo: auto`, and runs manual while `rules.agent_model(policy,
"MODEL_FIX")` is None (unset, or the literal `manual`) or its provider is cooling (§5.4); `claim`,
`implement`, `review`, `rebase` and `ask` are `modo: manual` in v2. Nothing is
`implemented: false` in v2 (manual is an implementation), so F14's skip path is exercised only by
the negative tests. A global node never parks (§6.10).

### 4.4 The edges (every one, in file order)

| # | de | a | condition | why |
|---|---|---|---|---|
| E1 | `*` | close | si `item_gone`; excepto [close] | a PR or issue that left GitHub's open list (F19, F51); evaluated even for a parked item |
| E2 | `*` | ask | si `draft_idle`; excepto [ask, close] | the 14-day draft rule, contracts §8 (F51) |
| E3 | `*` | brief | si `issue_body_changed`, si_no [`pr_published`]; excepto [brief, ask, close] | the spec moved before publication (F41) |
| E4 | `*` | ask | si_todas [`issue_body_changed`, `pr_published`]; excepto [ask, close] | the spec moved after publication (F41) |
| E5 | claimed | brief | — | |
| E6 | waiting | rebase | si `pr_conflicts` | GitHub cannot merge the head we pushed |
| E7 | waiting | take | si `tasks_ready` | the fix-round lane starts (F20) |
| E8 | take | brief | — | |
| E9 | brief | brief | si `brief_stale` | refresh: a body, a red verdict or an answer changed (self-edge, §5.9 check 13) |
| E10 | brief | fix | si_todas [`brief_current`, `round_open`] | |
| E11 | brief | implement | si `brief_current`, si_no [`round_open`, `pr_published`] | the new-issue lane only (Minor 19) |
| E12 | fix | ask | si `agent_blocked` | F52 |
| E13 | fix | reply | si `round_all_dismissed` | nothing to publish: answer the reasons |
| E14 | fix | gate | si `fix_done` | |
| E15 | implement | ask | si `agent_blocked` | |
| E16 | implement | review | si `implement_done` | |
| E17 | review | ask | si `agent_blocked` | |
| E18 | review | brief | si `review_red` | the review's findings go into the next brief |
| E19 | review | gate | si `review_green` | |
| E20b | gate | gate | si `fast_stale` | M1: the tree moved under the gate: gate it again (self-edge, check 13) |
| E20 | gate | brief | si_todas [`fast_red`, `round_open`] | the red excerpt goes into the next brief, then fix |
| E20c | gate | brief | si `fast_red`, si_no [`round_open`, `pr_published`] | the new-issue lane: then implement. A published PR without a round has no edge: the stall rule escalates it (Minor 19) |
| E21 | gate | rebase | si_todas [`fast_green`, `rebase_required`] | F54: before the 15-minute e2e |
| E22 | gate | gate-e2e | si_todas [`fast_green`, `e2e_required`], si_no [`rebase_required`] | |
| E23 | gate | publish-update | si_todas [`fast_green`, `pr_published`], si_no [`e2e_required`, `rebase_required`] | |
| E24 | gate | publish | si `fast_green`, si_no [`round_open`, `pr_published`, `e2e_required`, `rebase_required`] | v2.3 (M-3): never inside a round |
| E25b | gate-e2e | gate | si_no [`fast_current`] | M1: the tree moved while it waited for the heavy lane |
| E25 | gate-e2e | brief | si_todas [`e2e_red`, `round_open`] | |
| E25c | gate-e2e | brief | si `e2e_red`, si_no [`round_open`, `pr_published`] | |
| E26 | gate-e2e | rebase | si_todas [`e2e_green`, `rebase_required`] | conflicts appeared during the e2e |
| E27 | gate-e2e | publish-update | si_todas [`e2e_green`, `pr_published`], si_no [`rebase_required`] | |
| E28 | gate-e2e | publish | si `e2e_green`, si_no [`round_open`, `pr_published`, `rebase_required`] | v2.3 (M-3): never inside a round |
| E29 | rebase | gate | — | F54: the rebased tree is gated again |
| E30 | publish | waiting | — | |
| E31 | publish-update | reply | si `round_open` | |
| E32 | publish-update | waiting | si_no [`round_open`] | a rebase-only update has nothing to answer |
| E33 | reply | done | — | |
| E34 | done | waiting | — | |
| E35 | ask | brief | si_todas [`question_answered`, `round_open`] | the answer goes into the brief |
| E36 | ask | brief | si `question_answered`, si_no [`round_open`, `pr_published`] | |
| E37 | ask | waiting | si_todas [`question_answered`, `pr_published`], si_no [`round_open`] | an acknowledgement (body changed, draft idle) |

The file keeps the gate edges in the order E20b, E20, E20c, E21…E24 and the gate-e2e edges in the
order E25b, E25, E25c, E26…E28 (their conditions exclude each other; the first that holds decides).
Every edge of the new-issue lane (E11, E20c, E24, E25c, E28, E36) carries `round_open` in its
`si_no` (v2.3, M-3): a snapshot that misses an open PR (`pr_published` False) can no longer send a
fix round to `implement` or to `publish --first`; such a gate has no edge and the stall rule
escalates it. A consequence the engine pointed out: a **draft** PR with an open round (rounds run
on any PR of ours, and a draft is not `pr_published`) has no publication edge either, so it
escalates at gate or gate-e2e — a human readies the draft, or finishes the publication by hand.
An unknown (`gate` exited 6, `e2e_required` None for an unknown `E2E_GATE`, `pr_conflicts` None on
a stale snapshot) never routes; the item waits and every decision names the unknown signal — and a
wait longer than `STALL_AFTER_S` escalates (§5.4). `gate` unknown is handled by the exit-6 policy
(§6.5), not by an edge. Every cycle of the edges goes through a node with `max_rondas` (§5.9 check
16): fix (3), implement (3), review (3), rebase (3), gate (10), gate-e2e (6), take (ROUNDS_MAX).

The two lanes, read through the edges (with the default `E2E_GATE=before-publish` every push the
maintainer sees is e2e-gated, so `gate-e2e` is on the fix-round path; only `geometry-only` with a
diff outside the geometry paths skips it):

```
fix-round lane:  waiting -E7-> take -E8-> brief -E10-> fix -E14-> gate -E22-> gate-e2e -E27-> publish-update -E31-> reply -E33-> done -E34-> waiting
   branches:     fix -E12-> ask -E35-> brief;  fix -E13-> reply;  gate/gate-e2e -E20/E25-> brief -> fix;  gate -E20b-> gate;
                 gate-e2e -E25b-> gate;  waiting/gate -E6/E21-> rebase -E29-> gate;  * -E1-> close;  exit 6 → backoff; exit 1 ×N → escalate
new-issue lane:  select ⇒ claim (manual) ⇒ claimed -E5-> brief -E11-> implement -E16-> review -E19-> gate -E24/E22->
                 [gate-e2e -E28->] [rebase -E29-> gate ->] publish -E30-> waiting ⇒ (fix rounds) … -E1-> close
```

---

## 5. Evaluation semantics (`bin/workflow.py`, owner: engine)

### 5.1 One View per decision (F58, F73)

```python
@dataclass(frozen=True)
class View:
    now: float; now_iso: str               # ONE clock for the whole decision (F73)
    graph: dict                            # loaded once per process, defaults applied, validated
    policy: dict                           # state/policy.json (the runner records it, §6.2)
    snapshot: dict | None
    issues: dict; prs: dict; queue: list; answers: dict; marks: dict
    selection: dict | None; attempts: dict; backoff: dict; budget: dict | None
    work: dict[str, dict]                  # key → record ({"unreadable": True} when it does not parse)
    slots: dict[int, dict]                 # n → lease ({"state": "unreadable"} …)
    results: dict[str, dict]               # unconsumed results only
    paused: dict | None                    # the marker's JSON ({} if not JSON), None when absent
    versions: dict[str, str]               # §1.5, for every WATERMARKS source
    files: dict[str, bool]                 # existence of every W:brief.path and reports/work/<key>/pr-body.md
    alive: dict[str, bool | None]          # lease.identity_matches of every lease and W:running marker, and
                                           # lease.expired of every lease: /proc is read once, at load
    errors: list[str]                      # an unreadable concept (read_many gave state.Corrupt) →
                                           # decide() raises Unreadable (exit 6)

    @classmethod
    def load(cls, *, now: float | None = None, orch: Path | None = None) -> "View": ...
```

`load` performs exactly one `state.read_many(CONCEPTS + ("snapshot",), prefixes=("work/", "slots/",
"results/"))`, one read of `locks/loop-paused`, one read of `deps.json` (for its version) and one
`stat` per brief/body path, and one `/proc` identity check per lease and `running` marker.
Signals never touch the disk; a test asserts it by counting
`state.read_many` calls and patching `open` (§10).

### 5.2 Three-valued signals

Every evaluator returns `(value, detail)` with value ∈ {True, False, None}. AND3/OR3/NOT3 are
Kleene's (False dominates AND, True dominates OR, NOT None is None). An evaluator that raises is
`None` with the exception in `detail`, never False. A precondition or a `si`/`si_todas` literal
needs **True**; a `si_no` literal needs **False**: an unknown never makes a node eligible and never
routes an item.

### 5.3 Subjects and priority

| subject | of | rendered as |
|---|---|---|
| none | global nodes (`snapshot`, `adopt`, `triage`, `select`; `claim` uses the selection's issue) | `null` (claim: `"issue-<n>"`) |
| an item | every readable, not closed work record | its key |

Item order in the `work` lane (F70, and in-flight first to bound work in progress):
`(0 if node ∉ {waiting, claimed} or round_open else 1, 1 if every ready task is stale else 0,
S:prs[pr].pushed_at or "9999", oldest created_at of its ready tasks or "9999", key)`.
In the `heavy` lane: `(node_since, key)` — the e2e queue of F44 is the set of items whose next
node is `gate-e2e`, oldest arrival first; there is no second queue file to disagree with.

### 5.4 `decide(view, lane)`

```python
HUMAN_ONLY = ("tree_clean", "head_in_sync", "worktree_present", "pr_body_present",
              "fork_expect_known", "fork_unmoved", "fix_in_worktree")  # B7, B3; C-1; 54 (v2.3)

def decide(view, lane, *, log=False) -> dict:          # the document of §5.7
    if view.errors: raise Unreadable(view.errors)      # exit 6
    skipped = []
    for node in nodes(ambito="global", carril=lane):   # file order
        r = consider(view, node, None)
        if r.ok: return emit(r)
        skipped.append(r.skip)
    for item in items_by_priority(view, lane):         # readable, not closed; none in a lane
                                                       # without item nodes (observe, v2.2)
        if item.get("unreadable"):  skip(item, "unreadable work record"); continue
        if malformed(item):         skip(item, "malformed work record: <field>"); continue   # v2.3, M-8
        # B1: a step the runner started whose outcome is already recorded advances, whatever the
        # edges say now (take falsifies tasks_ready, an answer falsifies draft_idle/issue_body…)
        nxt = item.get("next")
        if nxt and nxt["run_visit"] == item["visit"] + 1 and graph[nxt["node"]].carril == lane:
            if hecho(view, nxt["node"], item) is True and not human_parked(item):
                return emit(ok("advance", node=nxt["node"], edge=nxt["edge"]))
        if busy(item):              skip(item, "busy: lease L… (fix) | running gate since … | result L… not consumed"); continue
        if parked(item) and not wake(view, item):
            edge = E1 if value("item_gone", item) is True else None     # a parked item still closes
            if edge is None: skip(item, f"parked: {parked.reason}"); continue
        else:
            edge = first_edge(view, item)    # '*' edges (minus excepto/target/terminal), then item.node's edges
        if edge is None:
            # v2.2: never at a rest node (kind reposo: waiting is not stuck), only in the lane of
            # the item's node, never while paused
            if graph[item.node].kind != "reposo" and graph[item.node].carril == lane \
                    and not view.paused and stalled(view, item):
                return emit(ok("escalate", why=f"no edge out of {item.node} for {age}: <literals>"))
            skip(item, f"at {item.node}: no edge holds (<false/unknown literals>)"); continue
        node = graph[edge["a"]]
        if node.carril != lane: skip(item, f"next is {node.id} (lane {node.carril})"); continue
        r = consider(view, node, item, edge)
        if r.ok: return emit(r)
        skipped.append(r.skip)
    return emit(None)

def consider(view, node, item, edge=None):
    if hecho(view, node, item) is True:                               # outcome already recorded
        return ok("advance") if item else skip("done: <watermark/verdict detail>")
    for p in node.precondiciones:                                     # all True
        v = value(p, item)
        if v is not True:
            if item and p in HUMAN_ONLY and not view.paused and stalled(view, item) and (
                    v is False                                        # anywhere, waiting too
                    or (v is None and graph[item.node].kind != "reposo")):  # m-1: not at rest
                why = f"{p} is False" if v is False else f"could not measure {p}"
                return ok("escalate", why=f"stalled: {why} since {item.node_since}")   # B7
            return skip(f"precondition {p}={v}: {detail}")
    if view.paused and rules.pause_refusal(node):                     # F15; M-5 (v2.3): by ROLE
        return skip(f"paused: {rules.pause_refusal(node)}")           # (and the efecto label)
    if not node.implemented: return skip("not implemented")           # F14: skip and report
    if rounds_exhausted(node, item): return ok("escalate")            # F53, M4
    if open_manual_task(node, subject, run_visit):                    # v2.2: before the mode branch
        return skip(f"waiting for manual task {id}")
    mode, why = effective_mode(view, node)                            # D2, D3, M7
    if mode == "manual":
        if node.kind == "agent" and not manual_free(view):
            if item and not view.paused and stalled(view, item):      # M-4 (v2.3)
                return ok("escalate", why=f"no manual slot for {STALL_AFTER_S} s: held by {task_ids}")
            return skip("no manual slot (MANUAL_SLOTS)")
        return ok("manual", why)
    if node_backoff(node, subject): return skip(f"backoff until {until} ({failures} failures)")
    if node.recursos.github and github_backoff: return skip(f"github backoff until {until}")   # F40
    if node.recursos.slot and not slot_free(view):                    # F57
        if item and not view.paused and stalled(view, item):          # M-4 (v2.3)
            return ok("escalate", why=f"no free slot for {STALL_AFTER_S} s: held by {leases}")
        return skip(f"no free slot ({used}/{SLOTS})")
    return ok("spawn" if node.kind == "agent" else "run")
```

- **Advance.** When the target's `hecho_si` already holds (a manual result consumed, a crash
  after the node wrote its outcome but before the runner moved the item, a `reposo` node), the
  decision is `advance`: the runner records the transition without running anything. This is the
  Temporal rule "an activity whose result is recorded is not re-executed". **`W:next` (B1)** makes
  it reachable even when the edge that chose the step no longer holds: the runner writes `W:next =
  {node, edge, run_visit, at}` before it runs, spawns or creates a manual task, and the advance
  clears it. A `W:next` whose outcome is not recorded is ignored (the edges decide again, and the
  runner overwrites `next` when it acts on the new decision).
- **Visits.** `W:visit` increments on every transition. A run decided while the item is at visit
  `v` is tagged `run_visit = v + 1` (passed as `--visit` and stored in its result); `hecho_si` of a
  producer node checks `visit + 1` (pending), the edges out of it check `visit` (current). So the
  second `fix` of a round (after a red gate) cannot be mistaken for the first one, and an answer to
  an earlier question cannot answer this one (M5: `ask_result` / `question_answered`).
- **`busy`** (B5): a leased/draining slot holds the key; or `W:running` is set and `view.alive` does
  not know its process dead; or **`view.results` holds an unconsumed result whose subject is the
  key**. The work lane consumes results before every decision (§6.2), so the last case lasts only
  as long as a result is being written. **An unreadable slot file makes `busy` unknown for every
  item** (v2.3, M-10: its holder is unknown, so no agent is spawned for anyone; `lease.acquire`
  refuses as well, `lease.SlotUnreadable`).
- **Malformed records** (v2.3, M-8): a work record that parses but whose fields have the wrong type
  (`node`, `next.node`, `parked.node` not strings; `next`, `parked`, `round`, `results`,
  `verdicts`, `manual` not objects) and a slot whose `holder` is not an object are treated as
  unreadable by `View.load`; `decide` catches an error per item and skips that item with
  "malformed work record" — one record never stops the lane.
- **`effective_mode`**: `manual` when `modo == "manual"` ("modo manual (D3)"); when
  `rules.agent_model(policy, requiere[0])` is None — the key is unset or the literal `manual` ("MODEL_FIX
  is not set (D2)" / "MODEL_FIX=manual"); when `si_6.backoff == "provider"` and
  `rules.provider_cooling(B:provider:<model>, policy, now)` ("provider cooling (D2)"). Else `auto`.
- **`parked` and `wake`** (M6): `W:parked = {reason, node, since, wake_on, task, detail}`.
  `wake_on == "result"` → `hecho(parked.node)` holds (its result was consumed); `"answer"` →
  `ask_result` (`A[ask_id(key, visit+1)].answer` set); `"cooldown"` →
  `rules.provider_withdrawable(B:provider:<model>, policy, now)` (the runner withdraws the task, §6.9);
  `"capacity"` (v2.3, REG-3: a capacity-wait escalation, M-4) → the capacity it waited for is free
  again (`slot_free` for a spawn, `manual_free` for a manual task): the item wakes by itself, no
  resume needed; `"human"` → never: a human park (`work.py park`) and every other escalation end
  only with `work.py resume`. **The one human-park rule is `rules.human_parked(W:parked)`**: a
  non-empty park whose `wake_on` is outside `rules.MACHINE_WAKES = ("result", "answer",
  "cooldown", "capacity")` — `human`, a missing or an unknown `wake_on` alike. The engine and the
  runner's escalate, withdraw, consume and advance all ask it: even a recorded outcome waits for
  the resume (B1's `W:next` then advances it). Whatever the parking, `item_gone` (E1) is still
  evaluated: a PR merged while its item waits for a human closes the item.
- **`stalled(view, item)`** (B7, Minor 19): `now − max(W:node_since, W:stall_from) ≥
  STALL_AFTER_S` and `W:stall_visit != W:visit` — the item has made no progress at this visit for
  30 minutes. A HUMAN_ONLY precondition that is False then, or an item from which no edge holds, is
  a decision `escalate` (the runner records `stall_visit = visit`, so it escalates once per visit).
  "No edge holds" never escalates at a rest node (`kind: reposo`: an item resting at `waiting` is
  not stuck) and only in the lane of the item's node; no escalation is proposed while paused
  (v2.2: §6.11 is the rule). v2.3: a HUMAN_ONLY precondition that stays **None** (m-1: "could not
  measure <signal>") escalates like a False one, but only at a non-rest node (a False one escalates
  at a rest node too — these bullets are the rule where the code block above abbreviates); and a
  **capacity wait** — no
  free slot, or no manual slot — escalates after `STALL_AFTER_S` naming the leases or the manual
  tasks that hold the capacity (M-4: a round never waits silently with its tasks taken).
  A False HUMAN_ONLY precondition escalates from any node, a rest node included (`waiting → take`
  with `head_in_sync` False); an unknown (None) one escalates only at a non-rest node (m-1, "could
  not measure"). `work.py resume` clears `stall_visit`
  and sets `stall_from = now` (v2.2): a cause that survives the resume escalates again after
  `STALL_AFTER_S`, not at once and not never.
- **`rounds_exhausted`** (F53, M4): `W:rondas[node] ≥ max_rondas` (a policy-key `max_rondas` is
  resolved from the policy); for an `inicia_ronda` node, `W:round.n − W:rounds_base ≥ max_rondas`
  (`work.py resume` sets `rounds_base = round.n`, so a resume grants ROUNDS_MAX more rounds).
- **`manual_free` / `slot_free`** (M3): agent nodes need a free lease (`slot_free`) to spawn and a
  manual slot (`manual_free`, open manual tasks of agent nodes < MANUAL_SLOTS) to become a manual
  task; a manual task never holds a lease slot. `take` needs `round_capacity` (signal 22). An open
  manual task for (node, subject, run_visit) is checked **before** the mode branch (v2.2): the
  item waits for it whatever the mode is now (the withdrawal of §6.9 is the runner's).
- **Backoffs** (v2.2): a backoff entry holds while its `until` is ahead, or while it is escalated
  with no `until` (until `work.py resume`); an escalated entry whose `until` passed lets the node
  try again — so a global node's escalation keeps it running at the cap (Minor 25).
- **The graph** is `$ORCH_DIR/workflow.json`, or the repo's own when `ORCH_DIR` holds none (a
  test's temporary `ORCH_DIR`). Its relative paths — scripts, prompts, lane wrappers,
  `bin/crons.txt` — resolve against the directory that holds it (so, in production, under
  `ORCH_DIR`); the runtime paths (`{brief}`, `{pr_body}`, `{target_dir}`) are always under
  `ORCH_DIR`.

### 5.5 Rendering `args` (the runner executes exactly what the engine rendered)

| placeholder | value |
|---|---|
| `{key}`, `{node}` | the subject's key, the node id |
| `{worktree}`, `{branch}`, `{pr}`, `{issue}`, `{title}` | `W:` fields (`{issue}` of `claim`: `SEL:pick.issue`) |
| `{sha}` / `{sha7}`, `{tree}` | `W:head` / its first 7 chars, `W:head_tree` |
| `{visit}`, `{run_visit}`, `{round}` | `W:visit`, `W:visit + 1`, `W:round.n` |
| `{fork_head}`, `{gated_sha}` | `W:fork_head` (the last observation), `W:verdicts.fast.sha` |
| `{fork_expect}` | the fork head the loop vouches for (B3): always `W:fork_expect` (v2.3, M-2: a second publication inside one round names the round's first push, which S14 recorded) — the only value a `--force-with-lease` may name |
| `{brief}`, `{prompt}`, `{pr_body}` | `W:brief.path`, the node's prompt, `reports/work/<key>/pr-body.md` (absolute) |
| `{model}`, `{turn_timeout_s}`, `{nudges}` | policy `<requiere[0]>`, `AGENT_TURN_TIMEOUT_S`, `DISPATCH_NUDGES` |
| `{target_dir}` | scripts: `$ORCH_DIR/targets/lane-<lane>`; agents: left in place, the runner fills `$ORCH_DIR/targets/slot-<n>` after `lease.acquire` (F39) |
| `{base_ref}` | `$UPSTREAM_REMOTE/$BASE_BRANCH` |
| `{question}`, `{question_source}` | the question the runner is about to record (an `agent_blocked` result's status line and report path, or the `draft_idle` / `issue_body_changed` condition) and its source |
| `{lease}` | left in place by the engine; the runner substitutes it after `lease.acquire` |

An element that is exactly one placeholder rendering to null/"" is removed, together with the
element before it when that one starts with `--` (`["--title", "{title}"]` disappears when the
title is unknown). **Neither publication is decided while `{fork_expect}` is null** (v2.2): their
precondition `fork_expect_known` (signal 52, HUMAN_ONLY) is False, so the item waits and, after
`STALL_AFTER_S`, escalates — `publish.py --update` without `--expect-remote` is exit 2 (B3), and
`--first` must name the head the loop vouched for (the claim's push, or the implementer's: PG-1).
Consequence: with `CLAIM_MODE=local` (no draft PR, so no fork branch before the first publication)
nothing records a `fork_expect`, and the first publication escalates as "fork_expect is unknown"
until a human pushes the branch (adopt then records it) — accepted, `docs/known-limits.md`.
Script and prompt paths are made absolute under `ORCH_DIR`.

### 5.6 The progress property (I8) and how it is proved

Claim: after a run of node N for subject S that exits `0`, `decide` never again returns
`(N, S, sha, run_visit)` with the same values. Proof per node — the field its successful run
writes makes its `hecho_si` true; eligibility requires `hecho_si` false; the field changes back only
when an input of the node changes:

| node | hecho_si | its successful run writes | it can become eligible again only when |
|---|---|---|---|
| snapshot | snapshot_fresh | `S:fetched_at = now` | SNAPSHOT_MAX_AGE_MIN elapsed |
| adopt / triage | adopt_current / triage_current | `M:<node>` = the versions it consumed | an input version differs (a new snapshot, deps.json edited) |
| select | selection_current | `SEL:inputs` | an input version differs, or a human consumed the selection |
| claim | claim_done | `SEL:consumed_at` (work.py claim) | select writes a new selection that picks an issue |
| take | round_open | `W:round` (open) | `done` closes the round and new tasks arrive |
| brief | brief_current | `W:brief.inputs` = `rules.brief_inputs` | a task body, an issue body, a red verdict or an answer changes |
| fix / implement / rebase | fix_result / implement_result / rebase_result | a result with `visit + 1` | the item moved (visit changed) and an edge leads back |
| review | review_finished | `W:verdicts.review` for the tree | the tree changes |
| gate / gate-e2e | fast_current / e2e_current | a verdict green/red for `W:head_tree` | the tree changes |
| publish / publish-update | published_current | `W:published` for the tree and the fork head | the tree changes |
| reply / done | replied / round_closed | `W:round.replies` / `W:round.closed_at` | a new round |
| ask | ask_result | `A[ask_id(key, visit+1)].answer` (human) | a new question, at a later visit |
| close | item_closed | `W:closed` | never (closed items are not enumerated) |
| claimed / waiting | (reposo) | the transition itself | — |

Two guards turn the proof into behaviour: (1) the runner's **progress check** (§6.4): after exit 0
it reloads the View; if `hecho_si` is false **and** `decide` for that subject still returns the
same `(node, sha, run_visit)`, the run is a contract violation, recorded as an attempt with
`last_error = "exit 0 without progress"` (a node that refuted its own precondition with a fresh
read — e.g. `close` finding the PR still open and recording `W:gone` — changed the decision and is
not a violation); for a global node the check is `consider(view, node, None)` returning the same
run (Minor 10); (2) the **per-node test** in `tests/test_workflow.py::Progress`: for every node
of the real catalog, a fixture View where it is eligible, a fake run that applies only the `escribe`
fields the table above names, and the assertion that `decide` no longer returns that triple. The
fake world (§10.2) checks I8 globally over random histories.

### 5.7 `--next --json`

```json
{"schema": 1, "lane": "work", "at": "2026-12-01T19:04:12Z",
 "node": "gate", "accion": "run", "subject": "pr-340", "sha": "9d2f…", "tree": "4be1…",
 "visit": 4, "run_visit": 5, "kind": "script", "script": "/…/bin/gate.py", "prompt": null,
 "args": ["--worktree", "/…/fix-334-cutlist-scope", "--item", "pr-340", "--expect-sha", "9d2f…",
          "--target-dir", "/…/targets/lane-work", "--json"],
 "timeout_s": 2400, "efecto": "local", "edge": "E14 fix→gate",
 "why": "pr-340 at fix (visit 4): E14 fix→gate holds [fix_done=True]; gate not done (no verdict for tree 4be1…)",
 "manual": null,
 "skipped": [{"node": "triage", "subject": null, "why": "done: marks.triage.snapshot == fetched:2026-12-01T18:10:01Z"},
             {"node": "take", "subject": "pr-379", "why": "precondition head_in_sync=False: head a4e3… ≠ fork 77c1…"}],
 "trace": [{"signal": "fix_done", "subject": "pr-340", "value": true, "detail": "results.fix visit 4 DONE, head 9d2f… ≠ from c1418e0…"}]}
```

The document also carries `"malformed"` (v2.3, M-8): the records `View.load` could not use —
`[{"subject", "kind": "work"|"slot", "why"}]` — skipped per item and named once. It carries
`"woken"` too (REG-3): the capacity waits the free capacity ends now, `[{"subject", "node",
"task", "since", "why"}]`, in the work lane's priority order and no more than the free capacity
can serve, so one free slot never wakes two waiters. The runner records each wake: it unparks the
item, closes its question ("capacity freed"), sets `stall_from = now` and clears `stall_visit`. An
`escalate` carries `"stall": true` when the stall rule raised it (B7), and also `"capacity": true`
when the wait was for capacity (a lease slot or a manual slot, M-4); the runner parks that item
with `wake_on: "capacity"` (REG-3), never as a human park. An `ask` decision carries
`"question"`, the question its manual text asks.
`accion` ∈ `run | spawn | manual | advance | escalate | null`. With nothing eligible: `node`,
`accion`, `subject` are `null`, `why` is `"nothing eligible"`, `skipped` lists every global node
and item with its reason. `manual` (accion manual) is `{"task_id", "instruction", "reason",
"retry"}` (`task_id` already carries the `-r<k>` of §1.3). The text form (`--next` without `--json`) prints
`<node>\t<subject|->\t<accion>\t<why>` or `NOTHING ELIGIBLE`, then one line per skipped entry.

### 5.8 Exit codes (D7, F59)

| command | 0 | 1 | 2 | 6 |
|---|---|---|---|---|
| `--next [--json]` | it evaluated (the node may be null) | the graph is invalid | usage | the state could not be read |
| `--validate` | valid | invalid (every error printed) | usage | workflow.json unreadable |
| `--explain`, `--eval`, `--node` | printed | unknown key/signal/node | usage | unreadable |

F10: every unreadable file is `Unreadable` → exit 6 (no `NameError`, no traceback).

### 5.9 `--validate` (F50 and the v2 schema), each check with a negative test

1. top-level keys present, `version == 2`; 2. unique node ids and signal ids; 3. every node field
of §4.1 has a valid value (enums, `timeout_s > 0`, `reintentos_max ≥ 0`, `max_rondas` int|policy
key|null); 4. `script` exists when `implemented` and not manual-without-script; agent nodes have an
existing `prompt` and `script == "bin/agent_run.py"`; `modo: manual` with `script: null` needs a
`manual` text; 5. **(F50a)** every declared signal has an evaluator in `workflow.EVALUATORS` and
every evaluator is declared; 6. every signal used in `precondiciones`, `hecho_si`, `aristas` is
declared and has an `ambito` compatible with the node/edge (item edges and item nodes use item or
global signals; global nodes use global signals); 7. **(F50b, F17)** every signal has a non-empty
`escrito_por` whose entries are node ids, `runner` or `humano`, and every `lee` entry is covered
by the `escribe` of at least one of its writers (same file; the fields equal, or the written one a
dotted prefix of the read one — v2.3, m-7: one direction only, and `humano`'s wildcard covers
nothing, so the signals read precise fields (`verdicts.fast`, `round.closed_at`, …) and `humano`'s
`escribe` lists the work fields a human writes; `<key>`, `<n>`, `<lease>`, `<sha>` match any value); 8. **(F50c, F54)** every non-terminal item node has at least one out-edge (self-edges and
`*` edges excluded), a terminal node has none, and every item node is reachable from an `entrada`
node (counting `*` edges as edges from every node); 9. **(F50d)** `si_falla: retry` has
`reintentos_max ≥ 1`, and `si_falla_tras_reintentos` is set; 10. **(F50e)** every lane in
`carriles` has an existing `script` and a `cron` job registered in `bin/crons.txt` whose script is
that one, and every node's `carril` is a declared lane; 11. edges reference known nodes
(`de` may be `*`), `excepto` lists known nodes; 12. non-`reposo` nodes have a non-empty `hecho_si`
(the progress property needs it), `reposo` nodes have `[]`; 13. a self-edge's `si` is a signal
whose `niega` is one of the node's `hecho_si` signals (so the run falsifies the edge); 14.
`recursos.heavy` ⇔ `carril: heavy`; agent nodes have `recursos.slot`; 15. `requiere` keys are
known policy keys (§1.3), and an agent node's `requiere[0]` is a `MODEL_*` key;
16. **(B4)** every cycle of the edges — `*` edges and check-13 self-edges left out — contains a
node with `max_rondas` (v2.3, m-6: only `max_rondas` bounds a cycle, and an `inicia_ronda` node
must have `max_rondas` itself; negative test: gate↔rebase without `max_rondas` on rebase).
17. **(v2.3, M-7, M-5, m-12) the node contract.** Every node of the table below exists, with
exactly that `kind`, `efecto`, `carril`, `script`, `requiere` and the `recursos` marked; and
every node satisfies its "contract" column. Check 17 also pins the roles of the pause (M-5): a
`kind: agent` node has `efecto: agente`; a node whose script writes to GitHub or ends an item
(`publish.py`, `reply.py`, `close.py`) and the `claim` node have `efecto: publica`; `observa` is
only for nodes that write our own state. Check 17 also pins **`hecho_si: ["published_current"]`
on both publications** and the **edge contracts**: every one of the 41 edges, with its `de`,
`a`, `si`, `si_todas` and `si_no` exactly as §4.4 writes them (NR-8, fully closed: removing or
swapping any condition fails the validator). Each lane has its own cron job and its own wrapper (no two lanes share one), and
the node ids the engine names in code (`fix`, `take`, `waiting`,
`claimed`, `close`, `ask`, `gate`, `gate-e2e`, `publish`, `publish-update`, `reply`, `done`) exist.

| node | kind | efecto | carril | script (prompt) | requiere | recursos | contract |
|---|---|---|---|---|---|---|---|
| snapshot | script | observa | observe | `bin/snapshot.py` | — | github | args `["--refresh"]` |
| adopt | script | observa | observe | `bin/adopt.py` | — | github | precondition `snapshot_present` |
| triage | script | observa | observe | `bin/triage.py` | — | — | precondition `snapshot_recent` |
| select | script | observa | observe | `bin/select.py` | — | — | args `["--write"]`, precondition `adopt_current` |
| claim | script, `modo: manual`, no script | publica | work | — | — | github | `manual` text (M14 order) |
| claimed | reposo | observa | work | — | — | — | `entrada` |
| waiting | reposo | observa | work | — | — | — | `entrada` |
| take | script | local | work | `bin/task.py` | — | — | preconditions ⊇ {`tasks_ready`, `triage_current`, `worktree_present`, `fork_expect_known`, `head_in_sync`, `fork_unmoved`, `round_capacity`} (`fork_expect_known` before `fork_unmoved`); `inicia_ronda`; `max_rondas` |
| brief | script | local | work | `bin/brief.py` | — | — | precondition `worktree_present` |
| fix | agent | agente | work | `bin/agent_run.py` (`prompts/fix.md`) | `MODEL_FIX` | slot | preconditions ⊇ {`round_open`, `worktree_present`, `tree_clean`} |
| implement | agent, `modo: manual` (D3) | agente | work | `bin/agent_run.py` (`prompts/implement.md`) | `MODEL_IMPLEMENT` | slot | preconditions ⊇ {`worktree_present`, `tree_clean`} |
| review | agent, `modo: manual` (D3) | agente | work | `bin/agent_run.py` (`prompts/review.md`) | `MODEL_REVIEW` | slot | preconditions ⊇ {`worktree_present`, `tree_clean`} |
| gate | script | local | work | `bin/gate.py` | — | github | preconditions ⊇ {`worktree_present`, `tree_clean`}; `max_rondas` |
| gate-e2e | script | local | heavy | `bin/gate_e2e.py` | — | heavy | preconditions ⊇ {`fast_green`, `worktree_present`, `tree_clean`}; `max_rondas` |
| rebase | script, `modo: manual`, no script | local | work | — | — | — | preconditions ⊇ {`worktree_present`, `fix_in_worktree`, `fork_expect_known`, `fork_unmoved`} (`fork_expect_known` before `fork_unmoved`; `fix_in_worktree`: the ruling, while a round task is fixed); `max_rondas` |
| publish | script | publica | work | `bin/publish.py` | — | github | preconditions ⊇ {`fast_green`, `e2e_ok`, `pr_body_present`, `tree_clean`, `fork_expect_known`}; the adjacent args `"--expect-remote", "{fork_expect}"`; `si_falla: escalate`; `reintentos_max: 0` |
| publish-update | script | publica | work | `bin/publish.py` | — | github | preconditions ⊇ {`fast_green`, `e2e_ok`, `pr_open`, `tree_clean`, `fix_in_worktree`, `fork_expect_known`}; the same pair; `si_falla: escalate`; `reintentos_max: 0` |
| reply | script | publica | work | `bin/reply.py` | — | github | precondition `round_open` |
| done | script | observa | work | `bin/task.py` | — | — | precondition `round_open` |
| ask | script, `modo: manual`, no script | publica | work | — | — | — | `manual` text |
| close | script | **publica** (v2.3 ruling: close.py only reads GitHub, but it ends the item and dismisses its tasks, which a pause holds) | work | `bin/close.py` | — | github | `terminal` |

The rest of the validator (v2.3, the round-2a minors):
- **m-4:** a wrong-typed graph field is an `ERROR` line and exit 1, never a traceback.
- **m-7, check 7 made precise:**
  - a `lee` field is covered only by an equal field, or by an `escribe` field that is a dotted
    prefix of it (one direction only);
  - `humano`'s wildcard covers nothing;
  - a signal that is not a negation has a non-empty `lee`.
- **m-8:** an input the validator cannot read (`bin/crons.txt`, a prompt) is exit 6, not 1.
- **m-9, check 10:** `bin/crons.txt` is read with `rules.parse_cron_register`, the same reader
  `install_crontab.sh` uses. A job registered twice, a schedule without five fields or a trailing
  comment is refused.
- **m-10:**
  - an unknown top-level key, a duplicate JSON key (`object_pairs_hook`), an edge id outside
    §4.4's set, a fourth lane, an absolute or `..` script path, and an `entrada` node missing from
    `waiting` or `claimed` are refused.
  - every `{…}` token of an `args` list is a §5.5 placeholder.

### 5.10 The `decide` history line (F74)

`workflow.decide(view, lane, log=True)` appends (through `state.append_history`, under the lock):

```json
{"ts": "…", "action": "decide", "lane": "work", "node": "gate", "subject": "pr-340", "sha": "9d2f1aa",
 "accion": "run", "edge": "E14", "why": "…", "skipped": [["take", "pr-379", "precondition head_in_sync=False"]],
 "skipped_n": 9}
```
`why` ≤ 200 chars, at most 12 `skipped` triples (each `why` ≤ 80 chars), `skipped_n` the full
count. The runner always logs; a human `--next` logs only with `--log`. "Where did it get stuck"
is `state.py history | grep decide` or `workflow.py --explain <key>`.

### 5.11 CLI and in-process API

```
python3 bin/workflow.py --validate
python3 bin/workflow.py --signals [--json]        # id, ambito, lee, escrito_por, doc
python3 bin/workflow.py --graph                   # E-numbered edges as text
python3 bin/workflow.py --node <id>               # one node, defaults applied
python3 bin/workflow.py --next [--lane observe|work|heavy] [--json] [--now ISO] [--log]
python3 bin/workflow.py --explain <key> [--lane L] [--now ISO]   # every signal of the item, the edges tried, the target's gates
python3 bin/workflow.py --eval <signal> [--subject <key>] [--now ISO]
```
Without `--lane`, `--next` tries `observe`, then `work`, then `heavy`. v2.3 (m-11): the slot
subject is gone (cut O1), and `--next --log --now T` records `at: T` next to the wall-clock `ts`,
so a simulated decision never looks real in history. v2.3 (m-3): the read-only verbs (`--next`,
`--eval`, `--explain`) read through `state.read_many`, which takes the shared lock — creating
`locks/state.lock` when it is missing — and replays a pending journal, finishing a crashed writer's
transaction before it reads (§2): that is the only write they can cause. In-process (used by the
runner and the tests): `load_graph(path=None) -> dict`, `validate(graph, orch=None) -> list[str]`,
`View.load(now=None, orch=None)`, `evaluate(view, signal, subject=None) -> (value, detail)`,
`hecho(view, node_id, subject) -> bool|None`, `decide(view, lane, log=False) -> dict`,
`decide_for(view, lane, key) -> dict` (only that item: the progress check), `render_args(view,
node_id, subject, lane, slot=None, lease=None, *, target_dir=None) -> list[str]`, exceptions `Unreadable`,
`InvalidGraph`.

---

## 6. The runner (`bin/runner.py` + thin wrappers, owner: runner)

### 6.1 Lanes, wrappers, locks

| lane | cron job (`bin/crons.txt`) | wrapper | decides | reaps | consumes results |
|---|---|---|---|---|---|
| observe | `woodwork-watch` `*/15 * * * *` | `bin/watch.sh` | snapshot, adopt, triage, select | yes | no |
| work | `woodwork-pipeline` `*/5 * * * *` | `bin/pipeline.sh` | claim and every item node of lane work | yes | yes |
| heavy | `woodwork-gate-e2e` `*/5 * * * *` | `bin/gate_e2e_queue.sh` | gate-e2e, one per tick | no | no |

Each wrapper is three lines: `HERE=…; . "$HERE/paths.sh"; exec python3 "$HERE/runner.py" --lane
<lane> "$@"`, and it exports `ORCH_WRAPPER=<its name>` (v2.3, RN-8). `woodwork-wave`
(`bin/wave.sh`) is removed: its nodes (select, close) live in lanes. A tick **without**
`ORCH_WRAPPER` — a human running `runner.py` from a shell that never sourced `config.env` — decides
on the **recorded** policy: it never writes `policy.json` and raises no policy question (RN-8: a
shell's environment must not overwrite the machine's configuration).

| lock | taken by | how | when held |
|---|---|---|---|
| `locks/cron-<job>.lock` | the cron line (F22) | `flock -n -o` | `flock` exits 1 at once and the job does not run (cron ignores the code) |
| `locks/lane-<lane>.lock` | `runner.py` for the whole tick | `fcntl.flock(LOCK_EX\|LOCK_NB)` | exit 0, one line "another <lane> tick holds the lane" |
| `locks/decide.lock` | `runner.py`, every lane (v2.2): from loading the View until the act's claim is on disk — `W:running`, a lease, a park, a manual task — and **never while a node runs** | `fcntl.flock(LOCK_EX)` polled up to `runner.DECIDE_LOCK_WAIT_S` (60 s); taken outside any state transaction | not obtained in that wait: the tick stops deciding, with a log line; one decision at a time across the lanes, so two lanes never act on one View |
| `locks/heavy-build` (`rules.HEAVY_LOCK`) | `gate_e2e.py` (contracts §1, F44) | `LOCK_EX\|LOCK_NB` | exit 6 |
| `locks/git-fetch.lock` (`rules.FETCH_LOCK`) | every `rules.fetch_argv` run: adopt/gitfacts, gate, publish (Minor 22) | `LOCK_EX`, waits at most `FETCH_TIMEOUT_S` | exit 6 |
| `locks/loop-pause.lock` | `loop_pause.sh` pause/resume (v2.2, OP-2) | `flock` | waits |
| `locks/state.lock` | `state.py` | EX / SH | waits |
| `locks/loop-paused` | the pause marker, a file (not a lock) | | |

### 6.2 The tick (level-triggered: every step re-reads the state)

```
runner.py --lane L [--budget-s S] [--max-steps N] [--dry-run]
1. take locks/lane-L.lock (non-blocking); held → exit 0
2. record the effective policy (only in a tick a lane wrapper started, ORCH_WRAPPER set; RN-8):
   state.update("policy", rules.policy_from_env()) — no write when unchanged; a policy.json that cannot be read (a hand edit) is overwritten with state.write and
   reported once — the runner is its writer, and the file is derived from the environment (v2.2,
   FD-1); rules.policy_problems(os.environ) not empty → one global question task
   q-policy-<sha8 of the sorted problems> (created once; dismissed "policy fixed" when the list
   empties) (B7)
3. stale W:running markers of lane L (pid gone/reused/other boot): cleared, no attempt; W:next
   stays, so the next decision advances the item if its outcome was recorded (B1)
4. L ∈ {observe, work}: reap_all()                                                     §6.8
5. L = work: consume_results(); withdraw manual tasks whose node runs automatically again, and
   claim tasks select no longer picks (v2.3, RN-6)                                        §6.7, §6.9
6. L ∈ {work, heavy}: for every item not busy: facts = work.measure(key) (no lock, M15), then one
   transaction work.apply_measure(tx, key, facts) (written only on change)
7. loop:
     stop when steps ≥ max_steps (LANE_MAX_STEPS_<L>)
     work and heavy only: stop when elapsed ≥ budget (LANE_BUDGET_<L>_S), or when d.accion == "run",
       steps > 0 and the remaining budget < d.timeout_s; the observe lane has no budget stop: its
       observers run in order every tick, each bounded by its own timeout (M2)
     work only: consume_results() before every View.load (B5)
     d = workflow.decide(workflow.View.load(), L, log=True)          # one View per decision
     stop when d.node is None
     act(d)   # advance | run | spawn | manual | escalate ; steps += 1
8. one summary line in logs/runner-L.log; a "tick" history line {lane, steps, stopped, duration_s}
exit 0 the tick ran (or another tick held the lane), 1 invalid graph, 2 usage, 6 state unreadable/unwritable
```

`--dry-run` decides and prints what it would do (no lock other than the lane lock, no write, no
`decide` line). **advance** is one `state.transaction`: compare-and-set on `W:visit` (abort and log
if a human moved the item), `node = d.node`, `visit += 1`, `node_since = now`, `rondas[node] += 1`
(`rondas = {node: 1}` when `inicia_ronda`, and `rondas = {}` on entering `waiting`), `next = null`,
`manual.pop(node)`, and `parked = null` **only when `parked.wake_on` is one of
`rules.MACHINE_WAKES`** — `result`, `answer`, `cooldown`, `capacity` (M6: a human park and an
escalation survive; v2.3: any other `wake_on` — `human`, missing, unknown — is a human park,
`rules.human_parked`, the one rule of §5.4 that escalate, withdraw, consume and the advance all
use; REG-3 made `capacity` a machine wake). The advance into a node also closes that node's
open manual task, `W:manual[node].task`, if it is still open (done, "advanced"; v2.3, m-13: an
answered ask has no result to close it). **An advance never writes `fork_expect`** (v2.3, C-1: v2.1
had the advance from `waiting` into `rebase` set `W:fork_expect = W:fork_head`, which vouched for
another writer's push and let publish-update force-push over it; the rule is deleted — a moved
fork is caught by `fork_unmoved` and escalates).

### 6.3 Running a script node

1. One transaction before the run (B1): `W:next = {node, edge, run_visit, at}`.
2. Spawn: `argv = [sys.executable, script, *args]` (`.py`) or `["bash", script, *args]` (`.sh`),
   `cwd = ORCH_DIR`, `start_new_session=True`, env = environment + `ORCH_LANE`, `ORCH_NODE`,
   `ORCH_SUBJECT`, `ORCH_VISIT` (= run_visit); stdout+stderr →
   `logs/nodes/<YYYY-MM-DD>/<node>-<subject|global>-<HHMMSS>.log`.
3. One transaction right after the spawn: `W:running = {node, lane, pid, pid_start, boot_id,
   since}` with the **child's** identity (a runner that dies leaves a marker that stays valid while
   its child lives and becomes stale when it exits; measure and the engine skip a running item).
4. Timeout `d.timeout_s`: `killpg(TERM)`, `REAP_GRACE_S`, `killpg(KILL)`, rc = 124.
5. Clear `running`, reload the View, apply §6.4 (the advance clears `next`).

### 6.4 Exit-code policy (Temporal retry policy, contracts §4)

| rc | after the run | action |
|---|---|---|
| 0 | `hecho_si` True | advance; delete `attempts[N:S]` and `B:node:N:S`; `si_6.backoff == "github"` → delete `B:github` |
| 0 | `hecho_si` False, the decision changed | no advance, `next` cleared; attempts and node backoff deleted; logged "refuted: <why>" (a fresh read changed the facts); for a global node "the decision changed" is `consider(view, node, None)` no longer returning the run (Minor 10) |
| 0 | `hecho_si` False, same decision | progress violation → handled as rc 1 with `last_error = "exit 0 without progress"` |
| 1 | `hecho_si` True | advance (a red verdict, a BLOCKED result is an outcome); attempts deleted |
| 1 | `hecho_si` False | `attempts[N:S].count += 1`, `retry_after = now + RETRY_DELAY_S` (Temporal's initial interval: never a retry in the same tick); `si_falla == "escalate"` or `count > reintentos_max` → escalate (§6.10) |
| 6 | — | backoff (§6.5); **never** an attempt; `B:node:N:S.failures ≥ si_6.escalar_tras` → escalate |
| 2 | — | escalate at once: the runner rendered an argv the node refused (a bug), ERROR in the log |
| 124, 127, < 0, other | `hecho_si` True | advance, as rc 1 (Minor 11) |
| 124, 127, < 0, other | `hecho_si` False | as rc 1 |

`count > reintentos_max` means `1 + reintentos_max` failed runs: `reintentos_max: 0` escalates the
first failure (publish: an irreversible node is never retried blindly).

### 6.5 Backoff with full jitter (F40, F55, D2)

```python
def backoff_delay(failures: int, base_s: float, cap_s: float, rng) -> float:
    return rng.uniform(0.0, min(cap_s, base_s * 2 ** (failures - 1)))      # AWS "full jitter"
```
On rc 6 of node N for subject S: grow `node:N:S` (`failures += 1`, `until = now + delay`, `delay_s`,
`last_code`, `last_error` ≤ 300 chars, `since` kept); in addition grow `github` when
`si_6.backoff == "github"`, and `provider:<model>` when `si_6.backoff == "provider"` and the result's
`error_kind == "provider"`. Deleted: the node key on any success; `github` after a success of a
node whose `si_6.backoff` is github; `provider:<model>` after a DONE_OK result with that model.
`BACKOFF_BASE_S` 60, `BACKOFF_CAP_S` 3600; `ORCH_JITTER_SEED` (tests) makes the rng
`random.Random(seed)`, else `random.SystemRandom()`. With GitHub down the snapshot backs off and
every `recursos.github` node is skipped "github backoff until …", while local nodes (take, brief,
done, fix) go on. Whether a provider is cooling is `rules.provider_cooling` — one definition (M7).

### 6.6 Spawning an agent (detached)

```
transaction: W:next = {node, edge, run_visit, at}                       # B1, before acquire
lease = lease.acquire(d.subject, d.node, SLOTS,
                      timeout_s=max(d.timeout_s, (1 + DISPATCH_NUDGES) * AGENT_TURN_TIMEOUT_S + 600),
                      visit=d.run_visit, lane="work", kind="agent")     # NoSlot → clear W:next, skip, log
                                                                         # (SlotUnreadable, a NoSlot: the
                                                                         # same, with its reason, M-10)
argv = workflow.render_args(view, d.node, d.subject, "work", lease=lease["lease"],
                            target_dir=f"{ORCH_DIR}/targets/slot-{lease['n']}")
Popen([sys.executable, ORCH_DIR/bin/agent_run.py, *argv], cwd=ORCH_DIR, start_new_session=True,  # setsid (F33)
      close_fds=True,                         # v2.2: the cron flock fd never reaches the agent (OP-9)
      stdin=DEVNULL, stdout+stderr → logs/agents/<lease>.log opened with O_APPEND (v2.2: dispatch
                                      appends its turn logs to the same file),
      env = environment + CARGO_TARGET_DIR=ORCH_DIR/targets/slot-<n>)
history "runner:spawn" {node, subject, lease, slot, pid}       # the runner never waits for it
```
A spawn that fails outright — the spawner raises `OSError` (the binary is missing, the exec
fails) — is "could not run" (the orchestrator's ruling, v2.3): `lease.release(…, "spawn-failed")`,
`W:next` cleared, a **node backoff on (node, subject) and no attempt** — it is not the agent's
fault. The
wrapper binds the lease itself (`lease.bind`), so the identity recorded is the setsid group
leader's (§7.2).

### 6.7 Consuming results (work lane: at tick start and before every decision)

For each `results/<id>` (all of them are pending: a consumed result is archived), oldest
`ended_at` first. v2.3 (RN-2) — two outcomes keep a result **pending**, never archived unapplied:
`unreadable` (the result file does not parse: it may still be repaired, §2 item 9) and `waiting`
(its work record cannot be read now: it is applied once the record is readable again); only a
result for a work record that does not exist is archived without being applied. Otherwise:

1. `facts = work.measure(r.subject)` — **before** the transaction (M15: no git under the lock).
2. **One transaction** (B1: the advance is inside it):
   - release the lease if a slot still holds `id` (the wrapper normally released it);
   - the item is closed (M16) → `consumed_at = now`, archive the result, nothing else;
   - `work.apply_measure(tx, key, facts)`;
   - `r.exit == 6` (provider, agent-error, timeout, terminated, lease-lost, no-verdict, crash)
     → consumed + archived; §6.5 backoff (the provider's too only when `error_kind ==
     "provider"`; `agent-error` is a node backoff, AG-3); no attempt; stop;
   - `r.exit == 2` (v2.2, round-2 note 7: agent_run found the lease's holder is not the item,
     node or visit it was started for, and ran nothing; it writes this result under the holder's
     item) → consumed + archived; **escalate at once** (question: "the lease's holder does not
     match the wrapper's arguments: a runner bug"); no attempt; stop;
   - `why = rules.result_refusal(r.node, r, item)` (B2):
     - a **manual** result refused: `refused = why`, consumed + archived; its manual task stays
       open with the note "refused: <why>"; `W:last_error = why`; the item stays parked; **no
       attempt** (work.py refuses such a record before writing it, so this happens only when the
       item changed between the record and the consumption);
     - an **agent** result refused because it is `dirty` (a DONE with uncommitted changes, B7):
       consumed + archived with `refused`; escalate at once (question: "commit, stash or discard,
       then `work.py resume`"); no attempt; the same for an agent `implement` refused as "fork not
       read" (v2.3, M-2: re-running the agent would find nothing to do; the human checks the fork,
       `work.py vouch`, resume);
     - an agent result refused for any other reason (no progress, a stale visit): consumed +
       archived with `refused`; a stale visit counts nothing, the others count an attempt (rc 1);
   - **a manual result the loop never asked for** (no `W:next`, `W:manual[node]` or open manual
     task names that node at that visit; defence in depth behind NR-12, for a file written
     outside `work.py record`): archived as `stray`, nothing applied, and one question
     `q-stray-<lease>` names it; an unreadable queue makes it wait instead;
   - accepted: `W:results[r.node] = {lease, kind, visit, status, exit, head, tree, progress,
     dirty, at, file: "state/archive/results/<id>.json", error}` (unless a newer visit is already
     recorded); `fix` → `W:round.outcomes ∪= r.tasks` (the round's ids only) and, for an agent's
     DONE fix with the round open, `W:round.fix_head = r.head` and `W:round.fix_tree = r.tree`
     (signal 54, the orchestrator's ruling; never for BLOCKED/NEEDS_CONTEXT; a manual fix's, and
     a manual rebase's, are `work.py record`'s); `review` with DONE_OK
     and a verdict → `W:verdicts.review = {sha: r.head, tree: r.tree, verdict, at, file: r.report,
     by: r.kind}`; `implement` with `r.fork_read` and `r.fork_head == r.head` (the implementer
     pushed its own head) → `W:fork_expect = r.head` (PG-1, v2.2: otherwise `publish --first
     --expect-remote {fork_expect}` would call the implementer's own push "another writer");
     `consumed_at = now`; `state.archive("results/<id>", "results")`; the manual task → `done`;
     then **the advance into r.node** (its `hecho_si` now holds) — unless the item is human-parked
     (M6): then the result is recorded and `W:next` advances it after the resume; attempts and the
     node backoff are deleted.

Catching inside a transaction (FD-3, v2.2): a nested `with state.transaction():` is a savepoint
(§2, item 10). The runner may catch `work.Refused` / `work.CouldNotCheck` from `work.close_item`
(§7.4 close), or any helper that writes into the `tx` it is given, only around a savepoint —
`with state.transaction() as sp: work.close_item(sp, …)` — never directly in its own
transaction, which would commit a half-done close.

### 6.8 The reaper (F21)

```
reap_all(now):                                  # observe and work ticks, also while paused
  frozen = lease.paused_frozen()
  for every slot whose state is leased|draining:
    reason = lease.expired(slot, now, frozen=frozen)
    reboot | pid-gone | pid-reused | unbound:   # nothing of ours runs any more
        pid-gone: first lease.signal(slot, SIGKILL, orphans_started_before=lease.orphan_bound(slot))
          ends what the dead wrapper's group left running (OP-8, round-2 note 4; outside the lock);
        one transaction: freed = lease.release(id, f"reaped:{reason}") (joins it);
        freed is None → another lane reaped it first: nothing (Minor 13);
        a v1-legacy lease (holder.kind "v1-legacy": reboot, pid-gone or pid-reused only): nothing
          more — no result, no attempt, the item stays parked legacy-live for a human (v2.2);
        a result file exists → nothing more (consume_results applies it);
        else record the failure of (holder.node, holder.subject): reboot or unbound → a node
        backoff only, never an attempt — neither is the agent's fault (v2.3: a lease that was
        never bound means the runner died between lease.acquire and the spawn, or the spawn never
        ran the wrapper: a runner fault); otherwise (pid-gone, pid-reused) an attempt ("agent
        <reason>, no result"); W:last_error
    no-heartbeat | deadline:                    # alive and ours, but silent or overdue
        leased   → lease.drain(id, reason) (v2.2: lease.py writes draining, draining_since,
                   drain_reason), then lease.signal(slot, SIGTERM)
        draining and now − draining_since > REAP_GRACE_S → lease.signal(slot, SIGKILL)
```
The wrapper turns SIGTERM into a `terminated` result (exit 6) and releases, so a stop is a
backoff, not an attempt; a SIGKILLed wrapper leaves no result and is reaped as `pid-gone`.

### 6.9 Manual mode (D2, D3, F14)

`act(manual)` is one transaction:

1. `W:next = {node, edge, run_visit, at}` (B1; the global `claim` has no item: no `next`);
2. an **open** (new|taken) manual task for `(node, subject, run_visit)` already exists → nothing;
3. an open manual task of the same `(node, subject)` with another visit or sha → `dismissed`,
   note "superseded by <id>";
4. `id = rules.manual_task_id(node, subject, sha, run_visit, retry=k)`, k = the number of tasks
   (any status) whose id is that base id or `<base>-r<j>` (v2.2: not a prefix match, `-v30` is not
   a retry of `-v3`): a closed task never blocks a new one (B2, M7);
   the global `claim` uses subject `rules.key_for_issue(SEL:pick.issue)`, `run_visit` 0 and sha
   `none` — `man-claim-issue-380-none-v0`, the task `work.py claim` closes (M8);
5. append the `manual` task (§1.3): `instruction` = the rendered `manual` text, `record` = the
   command to run, `reason` from `effective_mode`, `retry` = k;
6. `ask`: write `A[rules.ask_id(key, run_visit)]` with the question (an `agent_blocked` result's
   status line and report path, or the `draft_idle` / `issue_body_changed` condition), `source`,
   `about`, `task`;
7. items: `W:parked = {reason: "manual:<node>", node, since, wake_on, task: id}` with `wake_on` =
   "answer" for ask, "cooldown" when the reason is a cooling provider, else "result";
   `W:manual[node] = {task, sha, visit: run_visit, at}`.

The item resumes when its result is consumed (§6.7: the advance clears `parked`). **Withdrawal**
(tick step 5; M7, Minor 16): a **`new`** manual task of an agent node is dismissed ("the node
runs automatically again"), and `W:parked`, `W:manual[node]` and `W:next` are cleared, when
`effective_mode(node)` is auto again **and** `rules.provider_withdrawable(B:provider:<model>, policy,
now)` (a model was set, the provider recovered, or its backoff ended at least `BACKOFF_BASE_S`
ago). A `taken` task is never withdrawn, nor a task whose item is human-parked
(`rules.human_parked`, §5.4). An open manual task of an agent node counts against
`MANUAL_SLOTS`, never against `SLOTS` (M3). Only the runner closes a manual task (done when its
result is consumed, or by the advance into its node — v2.3, m-13: an answered `ask` has no result
— dismissed when superseded or withdrawn). The claim task: `work.py claim` closes it when the
claim is recorded (M8), and the runner dismisses a **`new`** claim task whose issue select no
longer picks ("select no longer picks #N (it picks #M)"; v2.3, RN-6: the queue never offers a claim
nobody should make; never on an unreadable selection) — and only while **no `fix/<N>-*` branch
exists** (REG-4: a branch means a human has started the claim, so it stays theirs). `work.py resume`
and `work.py move` dismiss only the item's **`new`** manual tasks (superseded), never a `taken`
one, which a human is doing (REG-4). Every open task of an item:
`work.close_item` dismisses it (M16). A human who will not do a manual task does not dismiss it: `work.py park` keeps the item
aside, `work.py close --abandon` ends it, and a selected issue nobody should claim goes to
`deps.json` (`not_work`/`needs_design`), which changes select's inputs.

### 6.10 Escalation and parking

`escalate(node, subject, reason)` (one transaction): append the `question` task with id
`rules.question_id(subject, node, visit, n)`, n = 1 + the number of question tasks the queue
already holds for that (subject, node, visit) (M8: unique ids). For an **item**: `W:parked =
{reason: "escalated:<node>", node, wake_on: "human", task, detail: reason}`; a stall escalation
also sets `W:stall_visit = W:visit` (B7: once per visit). A **global node never parks**
(Minor 25): its escalation raises one question task `q-<node>-n<n>` — not again while that one is
open — and its backoff goes on at `BACKOFF_CAP_S`, so observation never stops. Triggers: attempts
exhausted, `si_falla: escalate`, `si_6.escalar_tras` reached, `rounds_exhausted`, a stall (§5.4), a
dirty DONE result (§6.7), rc 2. `work.py resume` is the only way back for an item: it closes the
item's open question tasks (done, "resumed by humano"), clears `parked`, `attempts[*:key]`,
`B:node:*:key` and `rondas`, and sets `rounds_base = round.n` (M4, M8); `work.py resume --node <id>`
closes the global node's open question and clears its attempts and backoff. **A malformed or
unreadable work record** (v2.3, M-8: the engine skips it, so no node runs for it and nothing could
stall) raises one question `q-<key>-record-v0-n<n>` (`rules.question_id(key, "record", 0, n)`; node
`record`, visit 0) — one while it is open — naming the record and why it cannot be used. It
**closes by itself** on the first decision that considered the item (decided it, or skipped it
for another reason) and no longer flags it (v2.3, REG-2), never on a decision that did not look at
the item, so a record flagged only while deciding does not flap. **A torn or malformed slot file**
(the decision's `malformed`, kind `slot`: its holder is unknown, so every item's busy check is
unknown and nothing runs for anyone, M-10) raises its own question `q-slot-<n>-n<k>`, which closes
on the first decision that no longer lists it. **A result file that does not
parse** (it stays pending, RN-2) raises one question per file, `q-result-<lease>-n<k>`, naming it;
it closes by itself once the file parses or is gone (REG-1). **A capacity-wait escalation** (M-4)
parks the item with `wake_on: "capacity"` (REG-3): it names the leases or the manual tasks that
hold the capacity, and the item wakes by itself when the capacity is free again (§5.4) — it is not
a human park.

### 6.11 Pause (F15)

While `locks/loop-paused` exists the engine proposes only `efecto: observa` nodes and advances; the
runner still records the policy, clears stale markers, reaps (bookkeeping only: no heartbeat or
deadline signalling while `paused_freeze`), consumes results and advances items. `loop_pause.sh`
keeps removing the crontab block, but the marker alone is sufficient: a block reinstalled while
paused runs observe nodes only. Freeze/stop/continue go through `lease.py signal` (F33).

**Resume order** (v2.3, QA-I-41, as ops implements it): **(1)** `lease.py signal --all CONT`,
always — first, because a wrapper frozen *inside* a state transaction (its heartbeat) keeps
`locks/state.lock` until it runs again, and every lock holder (the thaw, every tick) would wait for
it; harmless after a soft pause; it frees an agent left frozen by a lost marker. It is safe before
the thaw: the marker still says frozen, and the reaper honours `lease.paused_frozen()`, so nothing
is reaped as silent meanwhile. **(2)** `lease.py thaw --since <paused_at>` — only when the pause was
`freeze` or `stop`, or the marker is unreadable (a soft pause froze nothing, and a thaw would extend
the deadlines by the pause). The thaw waits for the state lock at most `lease.THAW_LOCK_WAIT_S` (3 s;
the `THAW_LOCK_WAIT_S` variable overrides it) and then exits 6 rather than hang. **(3)** only then
remove the marker and reinstall the crontab block. A CONT or thaw failure keeps the marker and does
not reinstall the block (exit ≠ 0, the loop stays paused): no tick runs unfrozen against stale
heartbeats, and the retry is safe because `lease.thaw` is idempotent per pause — and it also moves
a draining slot's `draining_since` (FD-5). `lease.py signal` exits 6 when a slot it should signal cannot be
read and 1 when a signal is refused (OP-4/FD-4), so a CONT that did not land keeps the loop
paused; the CONT reaches the stopped members of a group whose leader died while frozen (OP-8,
`lease.orphan_bound`). **Minor 14:** an agent spawned just
before `pause --freeze/--stop` binds after the STOP went out (`lease.signal` refuses unbound
leases), so `agent_run.py` checks `lease.pause_mode()` right after `lease.bind`: `stop` → a
`terminated` result (exit 6) and release; `freeze` → it **waits**, polling the marker every
`PAUSE_POLL_S`, until the freeze is over, and runs nothing meanwhile (AG-5: no self-SIGSTOP, so a
resume can never be missed). **The frozen time ends at the CONT** (NR-14): resume records when it
first sent CONT — `cont_at` in the marker, kept by a retried resume — and passes it as
`lease.py thaw --until`, so a thaw retried later never credits the time the agents ran after it. **An unreadable marker is a freeze** (NR-15, kept on purpose):
a pause nobody can read is of unknown strength, and freezing is the strongest level that loses
nothing (CONT undoes it, while a soft reading could let agents run through a stop a human asked
for); `loop_pause.sh` writes its marker atomically (a temporary file renamed over it), so its own
marker is never garbled — a garbled one is an outside edit, and `resume` thaws and continues it.
**The emergency stop never waits long** (NR-18): `pause` and `resume` wait up to 60 s for
`locks/loop-pause.lock`, but `pause --stop` waits 5 s; when a stuck resume or pause still holds
it, `--stop` proceeds without it — it writes the marker (never lowering a stronger one) and sends
TERM — and exits 1 to say it ran without the lock (that resume re-reads the marker before its
`rm`, OP-2, and keeps it).

### 6.12 The heavy lane (F44)

`gate-e2e` runs only in the heavy lane, at most one per tick (`LANE_MAX_STEPS_HEAVY` = 1), FIFO
by `W:node_since`. The work lane reports such items as "next is gate-e2e (lane heavy)". Three
layers keep it to one build: the cron flock, the heavy lane lock, and `locks/heavy-build` inside
`gate_e2e.py` (so a human running it by hand cannot overlap the lane either).

### 6.13 What the runner logs

| where | what |
|---|---|
| `history.jsonl` | `decide` (§5.10), `tick`, and one line per state write: `runner:advance`, `runner:run`, `runner:spawn`, `runner:manual`, `runner:park`, `runner:escalate`, `runner:backoff`, `runner:attempt`, `runner:consume`, `runner:reap`, `runner:withdraw`, `runner:policy` |
| `logs/runner-<lane>.log` | one text line per step: ts, lane, accion, node, subject, sha7, rc, outcome (advanced\|refuted\|attempt\|backoff\|escalated\|spawned\|manual), duration |
| `logs/nodes/<date>/<node>-<subject>-<HHMMSS>.log` | a script node's stdout+stderr |
| `logs/agents/<lease>.log` | the wrapper's lines and every dispatch turn |

### 6.14 In-process API (for tests and the fake world)

```python
def tick(lane: str, *, budget_s=None, max_steps=None, executor=None, spawner=None, decider=None,
         clock=time.time, rng=None, dry_run=False) -> dict      # {"lane", "steps": [...], "stopped", "duration_s"}
#   executor(argv, env, timeout_s, log_path, on_start) -> rc   default: subprocess (§6.3); on_start(pid)
#                                                       records W:running (a fake may pass None)
#   spawner(argv, env, log_path) -> pid                 default: Popen(start_new_session=True) (§6.6)
#   decider(view, lane) -> dict                         default: workflow.decide(view, lane, log=True)
def reap_all(now=None) -> list[dict]
def consume_results(now=None) -> list[dict]
def apply_outcome(node_id, subject, rc, *, error=None, error_kind=None, now=None, rng=None) -> str
def backoff_delay(failures, base_s, cap_s, rng) -> float
```

---

## 7. Per-script change specs (one section per owner)

Common to every script: module docstring with WHY / WHAT / USAGE / EXIT CODES; exit codes
`0/1/2/6` (a child's 6 propagates); every state write through `state.py`; `--help` exits 0; a
`--item <key>` flag means "record the outcome in `work/<key>` through `state.py`", without it the
script is the v1 human tool and writes no work record.

### 7.1 publish-gate: `publish.py`, `gate.py`, `gate_e2e.py`, `budget.py`

**`bin/publish.py`** — closes F01–F07, F38 (for publish), D1, N13; v2.1: B3, M11, M12, M13,
Minor 8, 18, 22, N14, N15 (phase A, accepted by the orchestrator).

```
publish.py --worktree W --branch B [--first | --update [--ready]] [--item K]
           [--gated-sha S] [--reviewed-sha S] [--expect-remote F] [--title T] [--body-file P]
           [--message M] [--issue N] [--draft] [--dry-run] [--no-fetch]
           [--base BASE_BRANCH] [--base-remote UPSTREAM_REMOTE] [--upstream UPSTREAM_REPO]
           [--fork-remote FORK_REMOTE] [--fork-owner <owner of FORK_REPO>]
```
`--base` is the **GitHub base name**; the **git base ref** is `<base-remote>/<base>` (F01).
`--reviewed-sha` is the v1 name of `--gated-sha`. `--fork-owner` defaults to the owner part of
`FORK_REPO` (F07). Modes: **create** (no flag; v1: an open PR for the head is reported, never
duplicated); **`--update`** (a fix round under an open PR); **`--first`** (the graph's first
publication: no PR → create; an open **draft** PR (the claim) → push + body + ready; an open
**ready** PR → the first publication already happened (a crash after `gh pr create`): converge with
`--update` semantics, recorded `mode: "ready"`); **`--update --ready`** = the draft path of
`--first` under the update rules (a human alias kept from phase A; no node renders it — cut O3 is
withdrawn, §11.5).

Usage checks (exit 2, nothing touched): `--update` without `--expect-remote` (B3: the loop must
name the fork head it vouches for, `{fork_expect}`; a human passes the sha they expect); `--ready`
without `--update`; `--draft` outside create; `--gated-sha`, `--reviewed-sha` not 7–40 hex, or the
two naming different commits; `--expect-remote` neither 7–40 hex nor `''` (`''` = "the branch must
be absent"); `--item` not a work key (`rules.valid_key`); `--upstream` not `owner/name`; a fork owner
that is not a GitHub login; `--title` or `--body-file` missing (or unreadable) for create,
`--first` and `--ready` (they are ignored by `--update`, N13).

| step | action | failure |
|---|---|---|
| S1 | unless `--no-fetch`: `rules.fetch_argv(base_remote, base)` in W, under `flock(ORCH_DIR/rules.FETCH_LOCK)` waiting at most `FETCH_TIMEOUT_S` (Minor 22); `base_sha = rev-parse --verify <base_remote>/<base>` | 6 (fetch failed, lock not obtained) |
| S2 | `rules.DIRTY_ARGV` prints nothing (M13); `git symbolic-ref --short HEAD` == `--branch` (M11: an agent's `checkout -b` must never be squashed and force-pushed as the branch) | 1 "uncommitted changes" / 1 "the worktree is on <x>, not <branch>" |
| S3 | `T` = `<gated-sha>^{tree}` (given), else `HEAD^{tree}` now | 6 (object missing) |
| S4 | `merge-base --is-ancestor base_sha HEAD`: rc 1 = behind; **create**: 1 "behind <ref>: rebase first" at once; `--first` and `--update --ready`: the same refusal, but only **after** S7 (Minor 18) and only when the lookup found no PR or a draft — our ready PR means the first publication already happened; `--update`: accepted, `behind = rev-list --count HEAD..base_sha` reported (D1); other rc | 6 |
| S5 | `files = diff --name-only base_sha...HEAD`; empty | 1 |
| S6 | create, `--first`, `--ready`: `validate_body(body, files)` **before any mutation** (F04) | 1 |
| S7 | PR lookup (F02): `gh api -X GET repos/{upstream}/pulls -f head={owner}:{branch} -f state=open -f per_page=100`; keep rows with `head.ref == branch` ∧ `head.repo.owner.login == owner`; returns `(number, head.sha, draft, base, body)`; a PR of ours into another base than `--base` → 6 | rc ≠ 0 or not JSON → 6; > 1 row → 6; other base → 6 |
| S7' | create (human mode) + found → return `{"existing": true, …}` (0, v1, nothing recorded); `--first` + found draft → push, then S13's body + ready; `--first` + found ready → continue as `--update` (S14 records `mode: "ready"`) — **unless that PR's body differs from `--body-file`: exit 1, no PATCH** (v2.2, round-2 note 8: the first publication's body is the reviewed one; a human decides between the two); `--update` + **none → 6 before any squash or push** (F03) | |
| S8 | `F` = the sha of exactly `refs/heads/<branch>` in `ls-remote --heads <fork-remote> refs/heads/<branch>` (empty = absent; N14: v1 took a suffix match, so `refs/heads/x/<branch>` could answer) | 6 |
| S9 | `M = merge-base HEAD base_sha` | 1 |
| S10 | **convergence (F05, B3)**: *converged* ⇔ F exists locally (`cat-file -e F`) ∧ F has exactly one parent, M ∧ `F^{tree} == T` (`F == HEAD` alone proves nothing). With `--expect-remote E`: F matches E (a 7–40 hex prefix; `''` = absent; N15: v1 compared an abbreviated E with the 40-hex F and never matched) → the lease is F; F ≠ E and converged → the push already happened: go to S13 (`resumed: "pushed"`); else **6** "another writer: the fork's <branch> is at F, expected E" (contracts §7.5) — the loop vouches only for `fork_expect`, never for the last observation. Without `--expect-remote` (create, `--first`): converged → S13; F absent → lease `''`; F accounted for by this worktree (an ancestor of HEAD, or `F^{tree} == T`, or an ancestor of `ORIG_HEAD` whose tree is T — a re-run after the squash) → the lease is F; else **6** "pass --expect-remote F to replace it" | 6 |
| S10' | `HEAD^{tree} ≠ T` → 1 "the worktree's tree is not the gated tree" (no mutation) | 1 |
| S11 | squash unless HEAD is one commit on M (`rev-list --count M..HEAD == 1`): message = `--message` or the subject of the **oldest** commit of `M..HEAD` (N12); `ORIG_HEAD = HEAD` first (the pre-squash head keeps a name); **`S = git commit-tree T -p M -m <msg>`, then `git update-ref refs/heads/<branch> S <old HEAD>`** — a compare-and-swap, and nothing else (M12): no `reset`, no `read-tree`, no `add -A` (the index already holds T: S2 found the tree clean and S10' found HEAD's tree to be T, so the worktree is clean at every instant and an untracked file can never enter the commit); then `S^{tree} == T` is asserted (F06) else 1 naming the old HEAD. HEAD already one commit on M with tree T → `resumed: "squashed"` when it differs from the gated commit. A kill between `commit-tree` and `update-ref` leaves a dangling object and an untouched branch: the re-run squashes again (`resumed: null`) | 1 |
| S12 | `git push --force-with-lease=<branch>:<the S10 lease> <fork-remote> <S>:refs/heads/<branch>` — the **verified sha S**, never the name HEAD; a lease rejection ("stale info", "rejected" with the lease) → 6; other failure → 1; read back `ls-remote` == S | 6 / 1 |
| S13 | update: done. `--first` + draft, `--ready`: PATCH the body (`gh api -X PATCH repos/{u}/pulls/{n} --input <tmp.json>`) unless it already matches, read it back (the JSON `.body`, compared modulo `\r\n` → `\n` and outer whitespace; 1 if it differs), `gh pr ready <n> --repo {upstream}` (6 on failure). create: `gh pr create --repo --base <base> --head <owner>:<branch> --title --body-file [--draft]`; output contains "already exists" → S7 lookup → found → continue with that number (F05, `resumed: "created"`), else 1; rc ≠ 0 → 1; number unreadable → 6; body read back ≠ sent → 1 | |
| S14 | `--item`: one update of `work/<K>`: `published = {sha: P, tree: T, at, pr, mode, base_sha, behind, resumed}` with `mode` ∈ `create` (`--first` created the PR) \| `ready` (`--first` readied the claim's draft, converged onto our ready PR, or `--update --ready`) \| `update` (Minor 8); `fork_head = P`, `fork_head_at`, **`fork_expect = P`** (B3), `head`, `head_tree`, `dirty: false`, `on_branch: true`, `measured_at` (the local worktree), `pr`/`pr_known_since` if null. **P is the fork's commit**: S when this run pushed, F when it converged onto an earlier push (then the output's `head` is F and `local_head` the worktree's HEAD; when they differ — a different local commit with the same tree — `head_in_sync` is False until a human syncs, and the stall rule says so) | 6 |

`resumed` ∈ `null | "squashed" | "pushed" | "created" | "readied"` (the furthest step a previous run
had already done). Output (stdout JSON): `{"mode", "requested", "published"|"updated"|"existing",
"number", "head", "local_head", "tree", "base_ref", "base_sha", "behind", "files", "merge_base",
"fork_head_before", "lease", "resumed", "body_matches", "url"}`. `--dry-run` stops before S11 and
prints the plan (`would_squash`, `merge_base`, `behind`, `message`). Exit: 0 done/already, 1 real
failure, 2 usage, 6 could not check / another writer / no PR to update / lookup ambiguous / a PR
into another base.

**v2.2: publish-gate's phase B** (accepted; all in the safer direction):
- **Preflight with `--item`**, before S1: a missing or unreadable work record → 6; a closed item,
  or a record of another branch or worktree → 1. After S7, a record naming a different PR → 6. An
  irreversible step never happens when its outcome cannot be recorded, or would land in the wrong
  record.
- **Partial record:** when a step fails after the squash, the push or the create, publish still
  records what is true — `fork_head` and `fork_expect` = the pushed sha, the local measurement,
  `pr` — and never `published`. Otherwise the next round would call the loop's own push "another
  writer" (B3).

**`bin/gate.py`** — closes F35, F36, F37, F38, F39; F71 (delta), N5; v2.1: M13, Minor 22.

```
gate.py --worktree W [--base <remote>/<branch>] [--item K] [--expect-sha S] [--target-dir D]
        [--cap N] [--only a,b] [--json] [--out F] [--no-fetch]
```
Usage (exit 2): `--base` that is not `<remote>/<branch>`; `--only` naming an unknown check (N16:
v1 ran nothing and reported green); `--only` with `--item` (a partial gate is never an item's
verdict).
1. Unless `--no-fetch`: fetch the base (`--base` split at its first `/` into remote and branch;
   default `$UPSTREAM_REMOTE/$BASE_BRANCH`) with `rules.fetch_argv`, under
   `flock(ORCH_DIR/rules.FETCH_LOCK)` waiting at most `FETCH_TIMEOUT_S` (Minor 22); failure or no
   lock → verdict unknown, 6.
   `base_sha` resolved **once**; every later check uses the sha, never the ref (a concurrent fetch
   cannot move it mid-gate).
2. `sha0, tree0 = HEAD, HEAD^{tree}`; `--expect-sha` given and ≠ `sha0` → unknown "HEAD is X,
   expected S", no check runs (F35). **Dirty** (`rules.DIRTY_ARGV` prints anything, M13) → unknown
   (6) "uncommitted changes: <paths>", no check runs: a dirty worktree says nothing about the
   committed tree, so it is never a red (v1's `check_clean` red is gone).
3. The v1 checks against `M = merge-base base_sha HEAD`, every cargo call with
   `CARGO_TARGET_DIR=<--target-dir>` (F39; default: the environment's).
4. Budget: `packed(HEAD)`, `packed(M)` → `delta = packed(HEAD) − packed(M)`; `packed(base_sha)` →
   `base_tip` (F71, N5).
5. `sha1, tree1` after the checks; ≠ `sha0, tree0` → unknown "the worktree moved during the gate"
   (F35); dirty after the checks (`rules.DIRTY_ARGV`) → unknown (6) "the checks left changes:
   <paths>" (M13), never red.
6. `files = diff --name-only M HEAD`; `behind = rev-list --count HEAD..base_sha`; `failed` = the
   red check names.
7. Verdict file (atomic: temp + rename): `--out`, else with `--item` `gates/<K>/<sha0>/fast.json`
   (F37, one file per sha).
8. One transaction (F36, F37): with `--item`, `W:verdicts.fast = {sha: sha0, tree: tree0, verdict,
   at, file, base: {ref, sha, fetched_at}, merge_base: M, behind, files, failed, duration_s}`
   (unknown verdicts are recorded too: `fast_current` ignores them); `budget.base_tip`,
   `budget.items[K]` (with `--item`) and the v1 keys, only when the budget check ran ok.
Exit 0 green, 1 red, 6 unknown (unchanged). The JSON output gains `tree`, `merge_base`, `behind`,
`files`, `base_sha`, `fetched_at`.

**`bin/gate_e2e.py`** (new) — closes F44 (with the heavy lane), F37 for the e2e; v2.1: M13.

```
gate_e2e.py --worktree W --item K [--expect-sha S] [--target-dir D] [--out F]
            [--timeout S] [--jobs E2E_TEST_JOBS] [--filter NAME]
```
1. `flock(ORCH_DIR/rules.HEAVY_LOCK, LOCK_EX|LOCK_NB)` (`locks/heavy-build`); held → 6 "another
   heavy build is running".
2. Dirty tree (`rules.DIRTY_ARGV` prints anything, M13) → unknown (6); `--expect-sha` ≠ HEAD →
   unknown (6).
3. `python3 build.py [NAME]` in W, env `CARGO_TARGET_DIR`, `WOODWORK_TEST_JOBS=<jobs>`, timeout
   (default the node's 2700 s − 60).
4. rc 0 → green; rc 124/126/127 or a missing tool (`solidcraft-cli`, `wasm-tools`, `cargo` "not
   found") → unknown; other rc → red with the last 25 lines.
5. After the build, `rules.parse_porcelain(<rules.DIRTY_ARGV output>)` (M13; ignored files such
   as `dist/` never appear): `dirty_after` = its `tracked` paths. Tracked paths changed → **red**
   "build.py rewrote tracked files: …" (the canary moved); only untracked files → **unknown** (6)
   "build.py left untracked files: …" (not the commit's fault, but the tree is no longer clean: the
   stall rule escalates it, B7). Nothing is restored (a human may be editing; no destructive git in
   a gate).
6. HEAD/tree after ≠ before → unknown.
7. File `gates/<K>/<sha>/e2e.json`; `W:verdicts.e2e = {sha, tree, verdict, at, file, duration_s,
   summary, dirty_after}`.
Exit 0 green, 1 red, 2 usage, 6 unknown.

**v2.2: publish-gate's phase B** (accepted):
- gate: the budget is recorded whenever it was **measured** — an over-cap (red) delta too, which
  stays reserved; nothing is recorded when the gate moved. A run that read no commit (a failed
  fetch, say) records no verdict, so the previous one stands. A closed item is refused before any
  check, in gate and gate_e2e.
- gate_e2e: the M11 branch check against the item's branch; a missing `build.py` → unknown; while
  the heavy lock (`rules.HEAVY_LOCK`) is held nothing is measured or recorded; on a timeout or a
  SIGTERM it stops its build's process group (TERM, then KILL — the runner leaves at least 5 s
  between its own TERM and KILL, `REAP_GRACE_S` 30); the build's output goes to stderr and its
  last 25 lines are the excerpt.

**`bin/budget.py`** — `report(worktree, cap, base, run, merge_base=None)` also returns
`merge_base_packed` and `delta` against the merge-base when given; CLI `--merge-base REF`. v2.2
(phase B): with a merge-base given the delta is never computed against the tip, and the CLI passes
a git runner (v1 passed none, so `--base` never measured anything). `budget.items[K].delta` may be
`null` when the merge-base could not be measured (select treats it as unknown).

### 7.2 agents: `dispatch.py`, `agent_run.py`, `brief.py`, `prompts/fix.md`

**`bin/dispatch.py`** — closes F23, F24, F30 (cross-check), F31, F32, F77.

- `build_argv(model, title=None, session=None) -> list[str]` builds the argv **from parts** (F32,
  F77): `[AGENT_BIN, "run", "--standalone", "--auto", "--format", "json", "--archived"]` +
  (`["--title", title]` on the first turn | `["--session", session]` on a nudge) + (`["-m",
  model]`). The message is appended by `one_turn`. No filtering of a previous argv.
- `parse_stream(out) -> (text, session, error, error_kind)`; an `"type":"error"` event →
  `error_kind = "provider"` when it is provider-like, else `"agent-error"` (v2.2, AG-3). Provider-
  like: a quota or rate limit (429, "too many requests"), a 5xx, billing, payment ("payment
  required", 402), an inactive account, auth — whole words only: `auth`, `authentication`,
  `authorization`, `unauthorized`/`unauthorised`, 401, 403, "forbidden"; "author" does not match,
  and a test pins it — a model not found, a request timeout, a reset or refused connection. `agent-error` is a node
  backoff only; `provider` also grows `B:provider:<model>` (D2).
- `status_of(text)`: `(?im)^\s*status:\s*(DONE_WITH_CONCERNS|DONE|NEEDS_CONTEXT|BLOCKED)\s*$`,
  **the last match wins** (F31).
- `claimed_sha(text)`: `(?<![\w-])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w-])`, last match; a
  cross-check only — `cr-340-4756532939` is not a sha (F30). `Turn.sha` stays as an alias.
- `dispatch(...)`: turn 1; a provider error → **stop: code 6, no second call** (F23); no verdict and
  **no session id → stop: code 6, `error_kind: "no-verdict"`, no cold nudge** (F23); else at most
  `nudges` nudge turns in the same session; rc 127 → 6 `not-found`; 124 → 6 `timeout`; rc ≠ 0 with
  no event → 6 `crash`. `Turn` gains `error_kind`, `turns`, `sha_claimed`.
- `--nudges N` default `DISPATCH_NUDGES` = 2 (F24); `--turn-cap` stays as a deprecated alias (=
  nudges + 1); `--timeout` default `AGENT_TURN_TIMEOUT_S`.
- **The freeze gap** (v2.2, agents' rule): a turn's timeout does not count the time the agent's
  process shows stopped, nor any gap between two polls longer than 5 poll periods — the real
  `pause --freeze` stops the wrapper too, so the wrapper sees one long gap after which the child
  already runs again. A frozen group therefore never spends its turn.
- On a turn timeout, when the process is its session's leader (`os.getsid(0) == os.getpid()`,
  i.e. under `agent_run.py`), every other process of its group gets TERM, then KILL after
  `AGENT_KILL_GRACE_S` (pgrp read from `/proc/<pid>/stat`); otherwise only the direct child (v1).
- Exit codes unchanged: 0 DONE*, 1 BLOCKED/NEEDS_CONTEXT, 2 usage, 6 could not judge.

**`bin/agent_run.py`** (new) — the detached wrapper; closes F30 (measured sha), F21 (heartbeat,
result), F33 (it is the setsid group leader the lease names); v2.1: M13, Minor 14, 21, 29.

```
agent_run.py --lease L --item K --node N --visit V --worktree W --branch B --brief P --prompt P
             [--model M] [--timeout S] [--nudges N] [--target-dir D] [--fork-remote FORK_REMOTE]
```
0. (v2.2, agents' additions) the lease's holder must be the item, node and visit given: a
   mismatch writes a result with **exit 2** under the holder's item (so the right item escalates,
   §6.7) and runs nothing. Before any paid call it refuses a recorded result, a missing worktree,
   brief or prompt, and a worktree on another branch.
1. `lease.bind(L)`; `LeaseLost`/missing → exit 6 without running anything. Then (Minor 14)
   `lease.pause_mode()`: `"stop"` → a `terminated` result (exit 6, nothing ran) and release;
   `"freeze"` → it waits, polling the marker every `PAUSE_POLL_S` (1 s), until the freeze is over,
   and runs nothing meanwhile (AG-5: no self-SIGSTOP, so a resume is never missed, §6.11);
   `None`/`"soft"` → go on.
2. A heartbeat thread: `lease.heartbeat(L)` every `LEASE_HEARTBEAT_S`; `LeaseLost` → terminate the
   group's other processes, result `error_kind: "lease-lost"`, exit 6 (fencing). **The main thread
   stops the heartbeat thread and joins it before step 8** (Minor 29): a heartbeat between the
   release and the exit would raise LeaseLost and try to write a `lease-lost` result over the DONE
   one (state.py refuses that write anyway: results are write-once).
3. SIGTERM: the handler only raises a `Terminated` exception in the main thread — it never writes
   state itself (a write from a handler that interrupted an open `state.transaction` would join
   that transaction and be discarded with it); the top level catches it, terminates the group's
   other processes, writes a `terminated` result (exit 6) in a fresh transaction, releases, exits 6.
   **Once dispatch has returned** (AG-1, v2.2), a TERM only sets a flag until the result-and-release
   transaction has committed, then the wrapper exits: a DONE the agent already reported is never
   thrown away for a `terminated`. A crash of the wrapper itself becomes a `crash` result (exit 6)
   instead of leaving the slot held.
4. `head_before = git rev-parse HEAD` in W.
5. `t = dispatch.dispatch(…)` with `CARGO_TARGET_DIR=D`, log `logs/agents/<L>.log`.
6. Measure (F30): `head`, `tree = HEAD^{tree}`, `dirty` = `rules.DIRTY_ARGV` printed anything (M13:
   untracked files count), `fork_head` = the sha of exactly `refs/heads/<branch>` from `ls-remote
   --heads <fork-remote> refs/heads/<branch>` (`fork_read: false` on failure; N14), `progress = head ≠
   head_before`, `sha_mismatch = sha_claimed and not head.startswith(sha_claimed)`.
7. Task outcomes from the final text: `(?im)^\s*task\s+(\S+)\s*:\s*(fixed|dismissed)(?:\s*:\s*(.+?))?\s*$`
   — v2.2 ruling on agents' question: a trailing period after `fixed` (`task X: fixed.`) is
   accepted; a dismissal without a reason counts as no outcome;
   review: `VERDICT: spec (✅|❌), quality (approved|not approved)` → `verdict = green` iff ✅ and
   approved, else red; the report (Minor 21: the second fix of a round must not overwrite the first
   one's): the agent writes the path the brief names, `reports/work/<K>/r<W:round.n or 0>-<node>.md`;
   right after the run agent_run renames it to `…/r<n>-<node>-v<V>.md` (then `-v<V>-2`, `-3` when
   that name is taken) and records that path as `report` (null when the agent wrote none). A file
   already at the unsuffixed path **before** the run (a crashed run's) is first renamed
   `…/r<n>-<node>-orphan-<UTC %Y%m%dT%H%M%S>.md`, so it is never attributed to this run. Nothing is
   deleted. Every one of these names comes from `rules.report_path` (v2.2: one copy of the rule).
8. `state.write(f"results/{L}", result, "agent:result", subject=K, node=N, status=…)` (§1.3; written
   once — state.py refuses any later change but `consumed_at`/`refused`) **and**
9. `lease.release(L, status or error_kind)` — in one transaction (v2.2: the result never exists
   without its release, nor the release without its result); exit `t.code`. It also stops what the
   agent left running before measuring, and checks the fence before each turn, after the dispatch
   and after the measure.

**`bin/brief.py`** (new) — closes F41 (the brief records the body sha), F42 (a script, not an
agent); v2.1: M9, Minor 20, 21.

```
brief.py --item K [--out PATH] [--dry-run]
```
- Inputs (one `state.read_many`): `work/K`, queue, snapshot, answers, prs. An open round → a fix
  brief `briefs/work/<K>/r<n>-fix.md`; else an issue brief `briefs/work/<K>/implement.md`
  (overwritten on re-brief).
- v2.2 (agents' interpretations, accepted): "no push" is a rule of the **fix** brief only — the
  implement brief says to push as `prompts/implement.md` and the node's manual text do; only
  answered questions are embedded (exactly the set `rules.brief_inputs` counts); the area docs are
  listed as paths, not embedded, so the bytes depend only on the inputs; the report path in the
  brief is absolute; the brief file is written before the state, so a crash between the two can
  only cause a second brief. A finding whose body is gone from the snapshot blocks only while its
  task is still in the round undecided (AG-7: a dismissed task needs no body).
- Content, deterministic (same inputs → same bytes; no clock): header with `inputs: <sha256 of
  the canonical JSON of rules.brief_inputs>`; for every round task the id, kind, URL, `path:line`
  and the **body verbatim** from the snapshot, looked up by `rules.task_source(task)` (M9):
  `inline` → `pr_comments[]` by comment id (with `path:line`), `review` → the review bodies by review
  id, `conversation` → the PR's issue comments by comment id (missing → exit 6);
  the issue title and body verbatim (issue lane); the PR (number, title, branch, base, files); the
  area docs `docs/dev/<area>.md` for every `src/<area>/` touched; the last red verdict's failing
  checks and excerpts (from its verdict file); the item's questions and answers; the commands
  (`cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `cargo test --quiet`, a
  targeted `python3 build.py <name>` only); the rules (no push, no rebase, no PR, no GitHub
  comment, no `git checkout`/`switch` to another branch: M11); the report path
  `reports/work/<K>/r<W:round.n or 0>-<node>.md` (agent_run and `work.py record` file it under
  `-v<visit>` afterwards, Minor 21: the brief stays independent of the visit); the final-message
  format of `prompts/fix.md`; for an issue whose body changed since
  the item recorded it, the **new body verbatim** with a line saying it changed (Minor 20).
- One transaction: `W:brief = {path, at, inputs: rules.brief_inputs(…), answers: [ids
  embedded]}`; **both lanes** (Minor 20): `W:issue_bodies[n] = body_sha256` for every issue the
  brief embedded (so E3 `issue_body_changed` does not fire again at every node of an open round);
  embedded answers → `consumed_at = now` (informational: no signal reads it, M5).
- Exit 0 written (or unchanged), 1 no open round and no issue (contract violation), 2 usage, 6 a
  needed body is not in the snapshot / state unreadable.

**`prompts/fix.md`** (new): the role (fix the findings of one open PR in its worktree); read the
brief and the area doc; for each task either fix it (TDD when behaviour changes: the failing test
first) or dismiss it with a reason a reviewer can check; commit (any number of commits; the
publisher squashes) and leave the tree clean (no untracked leftovers: a dirty DONE is refused,
B7/M13); **never push, rebase, merge, check out or switch to another branch (M11), open or edit a
PR, or comment on GitHub**; write the report to the path the brief names; never
run the full `build.py` (the heavy lane does), only targeted cases; never edit generated files or
the tracked `CLAUDE.md`; write the report; the final message ends with one line per task `task
<id>: fixed` or `task <id>: dismissed: <reason>`, then the **last** line `status: DONE |
DONE_WITH_CONCERNS | NEEDS_CONTEXT | BLOCKED` (NEEDS_CONTEXT when a finding asks for a decision the
agent cannot take). The brief carries CodeRabbit findings only: maintainer comments never reach an
agent in v2 (Q2).

### 7.3 observers: `adopt.py`, `gitfacts.py`, `snapshot.py` (one field), `triage.py`, `select.py`, `task.py`, `orch_state.py`, `work.py`

**`bin/adopt.py`** — closes F11 (its mark), F19 (`prs[].state`), F21 (no live state kept), F47,
F48, F49, F71 (`manifest_bytes`), the migration; v2.1: B3, M15, Minor 22, 26.
- `seen = state.inputs("adopt")` first; the git read is `gitfacts.py --compact --fetch` (fixtures:
  `--gitfacts F`, no fetch) and happens **before** the transaction (M15: no git under the lock).
  `deps.json` is read from `ORCH_DIR/deps.json`, the file the watermark hashes (Minor 26).
- **One transaction** at the end: `work.migrate_v1(tx, SLOTS, prs_by_head)` → `issues` → `prs` → work items →
  `state.mark("adopt", **seen)` — the mark is written even when nothing else changed (F11).
- Work items: every open PR of ours (author = owner of `FORK_REPO`) → the item found by `pr`, else
  by `branch`, else a new `pr-<n>` at `waiting` (`visit 0`, `pr_known_since = S:fetched_at`,
  `issue_bodies` = its closing issues' shas). A `fix/<n>-*` branch with commits, no PR, issue
  open, no item → `issue-<n>` at `claimed`, parked `adopted-branch`. Refresh of facts only
  (`issues, title, worktree, fork_head` from its own `ls-remote` read — the exact ref
  `refs/heads/<branch>`, N14 — with `fork_head_at`; measured `head/head_tree/dirty/on_branch` via
  `work.measure_from_facts(tx, facts)`, skipping busy items; with `--snapshot F` / `--deps F`
  — fixtures — the mark is the version of F's bytes, v2.2). **`fork_expect`** (B3): adopt writes
  it only while it is null (a new record, a migrated one), with the fork head it read
  (`fork_read: true`), and only when **`work.vouchable(head, fork_head)`** holds — the shared rule
  of `work.py vouch` too: the worktree's measured head is that fork head, so a lease on it loses
  nothing; someone else's push the worktree lacks is a human's to vouch for (QA-I-06, C-1). Adopt
  never writes the runner's fields after creation, with **one exception** (QA-I-05): an item at
  `claimed`, parked as an adopted branch or without a PR, whose open PR of ours adopt finds later
  enters the PR lane — `node: waiting`, the next visit, `node_since`, `rondas: {}`, `next` and
  `parked` cleared, one `adopt:pr-lane` history line; when adopt cannot tell which PR is the item's
  (two, or one on another branch) it opens **one question task** instead (`q-<key>-adopt-v<visit>-n<n>`)
  and moves nothing. **A claim's own draft PR stays in the issue lane**: a draft found for an item
  that `work.py claim` made (not an adopted branch) is the claim itself, so the item goes on to
  brief and implement. Adopt never writes `slots/*` except through the migration (F47); `LIVE`
  disappears (F48).
- `issues[].reads/work/manifest_bytes`, `prs[].state/work/gate` per §1.3.
- `--dry-run` writes nothing (not the mark, not the migration). Exit codes unchanged.

**`bin/gitfacts.py`** — closes F38 (visible freshness), N10; v2.1: M13, Minor 22.
- `--fetch`: `rules.fetch_argv(UPSTREAM_REMOTE, BASE_BRANCH)` before the reads, under
  `flock(ORCH_DIR/rules.FETCH_LOCK)` waiting at most `FETCH_TIMEOUT_S`; failure → an error (exit 6).
  Output `base: {"ref", "sha", "fetched": bool, "fetched_at"}`, `read_at`.
- `--base-ref` defaults to `$UPSTREAM_REMOTE/$BASE_BRANCH` (not a literal `origin/`).
- `worktrees[]`: `branch` (null when detached), `head`, `tree` = `HEAD^{tree}`, `dirty` =
  `rules.DIRTY_ARGV` printed anything (M13).

**`bin/snapshot.py`** (one amendment, F45): `pr_comments[]` keeps `in_reply_to_id`. The node now
passes the existing `--refresh` (Minor 23: the engine already decided the snapshot is stale).
Nothing else.

**`bin/triage.py`** — closes F12, F34 (triage), F45, F46, N11; v2.1: B6, M9.
- `seen = state.inputs("triage")` first; the queue merge is `state.update("queue", merge, "triage",
  …)` (read under the lock, F34); `state.mark("triage", **seen, legacy_before=<cutoff>)` in the same
  transaction, **also when the queue did not change** (F12).
- **Not a finding** (B6): CodeRabbit's walkthrough/summary comment (its body contains `summarize by
  coderabbit.ai`); and (v2.2, observers' deviation) a CodeRabbit comment that is itself a reply in
  a thread (`in_reply_to_id` set): it is listed as a `reply`, never queued — otherwise an
  acknowledgement would start a fix round whose reply draws another acknowledgement (GitHub refuses
  a reply to a reply anyway). The three such v1 tasks in today's queue become legacy with the
  other v1 tasks.
- **Legacy** (B6, the orchestrator's decision): the cutoff `M:triage.legacy_before` is set by the
  first v2 run (no `marks.triage`, or one without the key) to the `fetched_at` of the snapshot it
  reads, and passed again at every mark. A task triage creates is `legacy: true, stale: true` when
  its `created_at` ≤ the cutoff (an unknown `created_at` too). **The first v2 run** (the one that
  sets the cutoff) also marks every task already in the queue that is `kind: coderabbit`, `status:
  new` and has no `legacy` field — what v1 queued and never handled — `legacy: true, stale: true`
  (today: 15 tasks, part of B6's flood), whether or not the current snapshot still lists it. After
  that run triage never writes `legacy` on an existing task; `task.py promote` clears it.
- **Source** (M9): every CodeRabbit and maintainer task gets `source` ∈ `inline` (a review comment
  on a line), `review` (a review body, `crrev-*`), `conversation` (an issue comment); a task v1
  queued gets the one `rules.task_source` infers.
- Thread-aware `answered()` (F45). An inline finding c is answered iff a later comment of ours has
  `in_reply_to_id == c.id` (snapshot without the field: same `path` and same `line or
  original_line`). A review or conversation finding f is answered iff a later comment or review of
  ours (any source) contains `f.url`, or the decimal `f.id`, or the `task=<id>` marker of
  reply.py, or a quoted line (`> …`, ≥ 20 chars once `>` and blanks are stripped) that is a
  substring of `f.body` **and of no other candidate finding of that PR** (v2.2, OB-2/C19: a line
  every CodeRabbit body shares, such as `<!-- coderabbit-ai-generated:v1 -->` or
  `**Actionable comments posted: 1**`, answers nothing). Markup lines — an HTML comment, a line
  that is only markup or punctuation once the markup is stripped — never count as a quote.
  Maintainer comments: an inline one as an inline finding; a conversation one by a later comment
  of ours in that conversation (v1; OB-7 narrows "of ours" to that conversation's source).
- F46: a finding older than the last push and not answered is queued `new` with `stale: true`
  (an existing task keeps `status`, `note`, `taken_*`, `done_sha`, `legacy`; `stale`, `source` and
  the body sha are refreshed). Tasks of kind `manual`/`question` are never touched.
- `OURS`/`MAINTAINER` from the owners of `FORK_REPO`/`UPSTREAM_REPO` (N11). Its refusal of an old
  snapshot uses `TRIAGE_MAX_AGE_MIN` (default 60, the v1 value; N6). Exit codes unchanged.

**`bin/select.py`** — closes F13, F70, F71, F76, N1 (v2.2, observers' deviation: `--write` with the
same inputs writes nothing; an unknown room never drops an issue, as in v1; a `null`
`budget.items[K].delta` is an unknown room).
- `--write` (the node): `seen = state.inputs("select")`; compute; `state.update("selection", …)`
  = §1.3 with `inputs = seen` and `consumed_*` null; exit 0 whatever the pick. The human forms
  (plain, `--json`, `--list`, `--explain N`) keep their v1 output and exit codes.
- One rule, said once (F76): **no new issue when `open_ours >= MAX_OPEN_PRS`** (the docstring, the
  contracts, `config.env.example` and the README say exactly this).
- Room (F71, N1): `cap − budget.base_tip.packed − Σ max(0, budget.items[k].delta)` over open
  items; unknown without `base_tip`. Issues held by an open item are not candidates.
- Tasks in `--list` and the plain `TASK` line are ordered by `rules.task_order` (F70).

**`bin/task.py`** — closes F34 (task), F21 (released tasks), F20 (take/done of the lane); v2.1:
B3, B6, Minor 7.
- Every status change is `state.update("queue", …)` (F34). v1 commands unchanged; `take <id>`
  records `taken_by: "humano"`, `taken_at`.
- `take --item K` (node): one transaction; `tasks = rules.tasks_ready_for(item, queue)[:ROUND_TASKS_MAX]`
  (new, CodeRabbit, not legacy: a maintainer or legacy task is left for a human, Q2/B6); none, or
  an item without a measured head → exit 1; each → `taken`, `taken_by = K`, `taken_at`; `W:round`
  is written **whole** (Minor 7):
  `{n: old n + 1, tasks, taken_at, from_head: W:head, from_fork: W:fork_head (B3), from_tree:
  W:head_tree (v2.3, M-1), outcomes: {},
  replies: {}, closed_at: null}`. An open round → exit 0, no change.
- `done --item K` (node): one transaction: outcome `fixed` → `done`, note "fixed in <published.sha7>"
  (+ the outcome's note), `done_sha`; `dismissed` → `dismissed`, note = the reason; no outcome →
  `new`, `taken_by: null`, note "not addressed in round <n>" (F21); `W:round.closed_at = now`. A
  closed round → exit 0, no change; a `fixed` task while `rules.published_for_round(item)` is not
  True → exit 1 (there is no sha that fixed it; v2.3, M-1: the one rule the engine and reply.py
  use too). `take --item` records `round.from_head`, `round.from_fork` and `round.from_tree =
  W:head_tree` (M-1), and **never writes `W:fork_expect`** (NR-1, QA's verification: v2.3's
  `fork_expect = fork_head` re-vouched a fork that moved between the decision and take's
  transaction). Inside its transaction it re-checks that the measured head, `W:fork_head` and
  `W:fork_expect` are equal — what the engine checked when it decided (`head_in_sync`,
  `fork_unmoved`) — else exit 1, "… nothing taken (look at the fork, sync, then bin/work.py vouch
  <key>)", and nothing changes.
- `promote <id>` (human, B6): `legacy: false` (unknown id → 1; a task that is not legacy → 0, no
  change). `release <id>` (human): taken → new. `list [--new] [--kind K] [--legacy]` shows the new
  fields (`source`, `stale`, `legacy`); `--legacy` lists only the legacy tasks.
- v2.2 (observers' deviation): `done`/`dismiss` of a **manual** task is refused (the runner closes
  it, §6.9), and so is a human `take` of a task an item's round holds.

**`bin/orch_state.py`** — views gain `work` (one line per item: key, node, visit, sha7, fast/e2e,
parked), `item <key>`, `marks`, `backoff`; `slots` shows leases (and flags v1 files "run bin/work.py
migrate"); the summary adds paused/running, leases, items per node, parked items, active backoffs,
open manual/question tasks and the number of legacy tasks. v1 views and exit codes unchanged.

**`bin/work.py`** (new, library + the human CLI of §1.8) — closes F47 (migration), F56 (the claim's
fresh read), the manual results; v2.1: B2, M4, M8, M11, M13, M14, M15, M16, Minor 21, 30.

```
work.py list [--json] [--all]                     work.py show <key> [--json]
work.py record <key> <node> --status DONE|DONE_WITH_CONCERNS|BLOCKED|NEEDS_CONTEXT
               [--verdict green|red] [--task <id>=fixed|dismissed:<reason>]… [--note T] [--sha S]
work.py answer <key> --text T                     work.py ack-body <key>
work.py claim --check --issue N [--pr P]
work.py claim --issue N --branch B --worktree W [--pr P] [--no-check]
work.py park <key> --reason T                     work.py resume <key> | --node <id>
work.py move <key> --node <id> --why T            work.py close <key> --abandon --note T
work.py migrate [--dry-run]                       work.py vouch <key>
exit 0 done, 1 refused (unknown item/node, a check failed, a refused result), 2 usage, 6 state or GitHub unreadable
     (and a record refused as "fork not read": could not check, v2.3)
```
- `record` (B2) builds `results/M<ts>-<key>-<node>-<hex4>` (kind manual, `visit = W:visit + 1`,
  `exit` 0 for DONE_OK / 1 for BLOCKED|NEEDS_CONTEXT, measured `head/tree/dirty` (`rules.DIRTY_ARGV`),
  `head_before` = the baseline — `W:round.from_head` for fix, `W:manual[node].sha` for the other
  nodes, **never `W:head`** (a tick may already have measured the human's commit) — `progress`,
  `tasks`, `verdict`, `task` = the open manual task's id, `report` — filed like agent_run's (Minor
  21): `r<n>-<node>.md` renamed to `rules.report_path(dir, n, node, visit, exists)` once the result
  is accepted), then
  asks `rules.result_refusal(node, result, item, queue=…)` (NR-9: with the queue): a reason →
  **exit 1 with the reason, nothing written**, the manual task stays open. Also exit 1: the item
  is busy (a lease, `W:running`, an unconsumed result: Minor 30), a result for that visit is
  already pending, `--sha` differs from the measured head, and (NR-12) the loop is not waiting for
  that step — a record is accepted only when `W:next` names `(node, visit)`, `W:manual[node]` is
  for that visit, or the runner's manual task for it is open; otherwise "the loop is not waiting
  for <node> at visit <v> (its next step: …)", since the runner would apply it wherever the item
  is. **Every one of these checks runs again inside the `work:record` transaction**,
  on the locked view (OB-1: they are pure, so M15 allows them under the lock) — two records, or a
  record racing the runner's `lease.acquire`, can never both land. An accepted `implement` result
  whose measured `fork_head == head` (the human pushed, as the manual text says) also sets
  `W:fork_expect = head` in that transaction (PG-1, v2.2). An accepted DONE `fix` sets
  `W:round.fix_head`/`fix_tree` to the measured head and tree and `W:fix_in_worktree = null` in
  that transaction (signal 54). An accepted `rebase` inside the round does the same with the
  rebased head and tree **only when the content check holds** (QA-I-11, QA-I-12): `fix_changes_in(
  worktree, round.from_head, round.fix_head, rebased head)` — `git diff --binary --full-index
  <from_head> <fix_head>` applies in reverse (`git apply --cached --check -R`) to the rebased
  head's tree, read into a temporary index (`GIT_INDEX_FILE`, never the worktree's); an empty
  diff holds. It runs with git outside the lock and alone decides: a measure taken after a
  correct rebase reads `fix_in_worktree` false (the sha is no ancestor, the tree changed), so that
  fact is not asked. False, or git cannot tell: the rebase is recorded, nothing moves,
  `fix_in_worktree` reads false or unknown, and the engine escalates. A BLOCKED or NEEDS_CONTEXT result writes neither. The runner consumes the
  result (§6.7) and closes the task; `record` writes no queue.
- **`vouch <key>`** (v2.3, M-2: re-vouching is a HUMAN decision only). It refuses first, exit 1,
  an item with no branch (NR-13) and an item whose round is open (NR-4, the orchestrator's ruling:
  syncing with the fork mid-round either pushes ungated code or drops the round's fix): "a round
  is open (round <n>): abandon it with bin/work.py move <key> --node waiting --why T first (its
  tasks go back to the queue), then sync the worktree with the fork and vouch". Then it measures the worktree
  (`git_measure`) and reads the fork head (the exact ref `refs/heads/<branch>`), outside the lock;
  when the measured local head **equals** the fork head — the worktree contains it, so a lease on
  it loses nothing — one transaction sets `W:fork_expect` (and `W:fork_head`, `fork_head_at`) to it
  and writes a `work:vouch` history line; otherwise exit 1 "the worktree is at <x>, the fork at
  <y>: make them equal first (pull, or push what is yours), then vouch". The documented recovery
  when `fork_unmoved` or a publication's S10 says "another writer": look at the fork, (with a
  round open) `work.py move <key> --node waiting --why T`, sync the worktree with it, `work.py
  vouch <key>`, then `work.py resume <key>`. Nothing else, and no
  advance, ever re-vouches (C-1).
- `record` of an `implement` whose fork could not be read (`fork_read: false`) is refused by
  `rules.result_refusal` ("fork not read", v2.3, M-2) and exits **6**: record again once the fork
  can be read; PG-1 is never skipped silently.
- `answer` sets the item's open ask record (`answers[ask-<key>-v<visit>]` whose `answer` is null);
  source `issue-body` also sets `W:issue_bodies` to the snapshot's shas; `draft-idle` acknowledges
  `about`. `ack-body` sets `W:issue_bodies` only.
- `claim` (F56, M14): `--check` runs only the fresh GitHub read (`gh api repos/{u}/issues/N` open;
  `gh api -X GET repos/{u}/pulls -f state=open`: no PR closes N; ours open < `MAX_OPEN_PRS`; 100 or
  more open PRs → 6, one page cannot prove it) and exits 0/1/6 — the manual text runs it **before**
  the branch and the draft PR exist. `--pr P` excludes P from both checks (it is the claim's own
  draft) and must be open, ours, and headed by `--branch` (OB-5). The record (unless `--no-check`,
  the same read again) creates `work/issue-N` at `claimed` (visit 0, `pr`/`pr_known_since` when
  `--pr`), consumes the selection (`consumed_by: "humano"`) and closes the claim task
  `man-claim-issue-<N>-none-v0` (done, "claimed as issue-N", M8) in one transaction.
  **v2.2 (OB-3/OB-5, the orchestrator's ruling):** when an open item already holds P (adopt saw the
  draft PR before the claim was recorded), `claim --pr P` **takes that item over** instead of
  creating a second one: in the same transaction it sets `issue = N` (and adds N to `issues`),
  closes the claim task and consumes the selection; an item that adopt just created (`waiting`,
  visit 0, no results, no round) also moves to `claimed` (compare-and-set, `visit += 1`), so the
  new-issue lane runs. Never a second open item for P: two open items holding P already is exit 6
  (the state breaks §1.2's "one open item per pr").
- `resume <key>` (M4, M8): closes the item's open question tasks (done, "resumed by humano"),
  clears `parked`, `attempts[*:key]`, `B:node:*:key`, `rondas` **and `stall_visit`**, and sets
  `rounds_base = round.n` (0 without a round) and **`stall_from = now`** (v2.2: a stall whose cause
  survives the resume escalates again after `STALL_AFTER_S`); `--node <id>`: `attempts[<id>:-]`,
  `B:node:<id>:-`, and that node's open question task. `move`: compare-and-set, `visit += 1`, the
  reason in history; it refuses a **busy** item — an unconsumed result included (OB-4: moving
  would make that result stale and lose the round's outcomes). A move to `waiting` with a round
  open **abandons the round** (NR-4) in the same transaction: `round.closed_at` and
  `round.abandoned = {at, by: "humano", why}`, and the tasks the item still holds (`taken` by its
  key) go back to the queue as `new`, with the note "round <n> abandoned: <why> (bin/work.py move
  <key> --node waiting)". `resume` and `move` dismiss only the
  item's **`new`** manual tasks (superseded), never a `taken` one (REG-4: a human is doing it).
- `close <key> --abandon` → `work.close_item(tx, key, "abandoned", "humano", note)`.
- Library (the runner, adopt and close import it):
  - `git_measure(worktree, run=None, branch=None) -> dict | None` — `{head, head_tree, dirty,
    on_branch}`: `rules.DIRTY_ARGV` (M13), `git symbolic-ref --short -q HEAD` == branch (M11; None
    without a recorded branch); a missing worktree → nulls, a git failure → None (write nothing);
  - `measure(key, *, run=None, now=None) -> dict | None` — **no lock** (M15): `{key, worktree, head,
    head_tree, dirty, on_branch, fix_head, fix_tree, fix_in_worktree, measured_at}` (measured_at
    taken before git runs; `fix_head`/`fix_tree` = the open round's accepted fix it measured
    against, and `fix_in_worktree` per §1.3 — `fix_head` an ancestor of `HEAD`, or `HEAD`'s tree
    `fix_tree`), None for a closed or unknown item;
  - `apply_measure(tx, key, facts, *, via="git") -> bool` — inside the caller's transaction,
    monotonic (an older measurement never replaces a newer one) and only on change; ignored when
    the item closed or moved to another worktree meanwhile;
  - `measure_all(*, skip_busy=True, run=None, now=None) -> list[str]` (measure everything, then
    one transaction), `measure_from_facts(tx, facts, *, now=None) -> list[str]` (adopt: a gitfacts
    read, no git run);
  - `close_item(tx, key, outcome, by, note="", *, now=None) -> dict` (M16) — `outcome` ∈
    `merged | abandoned | issue-closed`; `closed` is write-once (a closed item returns at once);
    in the same transaction: `parked = null`, the item's lease released in the state only (no
    signal: a live holder fences itself at its next heartbeat, and its result is archived
    unapplied, §6.7), its open manual and question tasks dismissed "item closed (<outcome>)", its
    taken round tasks and its `new` CodeRabbit tasks dismissed "PR #n <outcome>". Returns
    `{closed, released, dismissed}`; raises `work.Refused` (no such item; exit 1 in a CLI) or
    `work.CouldNotCheck` (an unreadable record or queue; exit 6). Nothing is deleted (D4);
  - `vouchable(head, fork_head) -> bool` — the one rule for vouching from a read (QA-I-06): the
    measured head is that fork head (both set and equal). `work.py vouch` and adopt both ask it;
  - `migrate_v1(tx, slots_max, prs_by_head=None, *, open_issues=None, fetched_at=None, now=None)
    -> list[str]` (§1.7; v2.2: keyword-only `open_issues` — unknown → nothing is closed —,
    `fetched_at`, `now`), `find(work, *, pr=None,
    branch=None, issue=None) -> str | None`.

### 7.4 runner: `runner.py`, `watch.sh`, `pipeline.sh`, `gate_e2e_queue.sh`, `reply.py`, `close.py`

**`bin/runner.py`** (new) — §6 entirely; closes F15 (runtime), F20, F21 (reaper), F22 (lane lock),
F40, F44 (heavy lane), F48, F52 (consumption), F53/F55 (policy), F74 (it logs every decision);
v2.1: B1 (`W:next`), B2 (refused results), B5 (consume before every decision), B7 (policy
question, stall escalation, dirty DONE), M2, M3, M6, M7, M8, M15, M16, Minor 10, 11, 13, 16, 25.
CLI: `runner.py --lane observe|work|heavy [--budget-s S] [--max-steps N] [--dry-run]`,
`runner.py --reap [--slot N]`, `runner.py --consume`. Exit 0 the tick ran, 1 invalid graph, 2
usage, 6 state unreadable/unwritable.

**`bin/watch.sh`, `bin/pipeline.sh`, `bin/gate_e2e_queue.sh`** (new): mode 0755, three lines each
(§6.1), `"$@"` passed through.

**`bin/reply.py`** (new) — closes the `reply` node of F20; its convention closes F45's loop.

```
reply.py --item K [--dry-run]
```
For each round task with an outcome and no `W:round.replies` entry: body = `Fixed in <sha7>:
<note>` or `Not changed: <reason>`, then a blank line and `<!-- woodwork-orch reply task=<id>
sha=<published sha|none> -->`. The route is **`rules.task_source(task)`** (M9), never the id
prefix (triage gives `cr-` to inline and conversation findings alike): `inline` → re-read `gh api
--paginate -X GET repos/{u}/pulls/{pr}/comments` and `POST repos/{u}/pulls/{pr}/comments/{root}/replies`
with `root` = the finding's `in_reply_to_id or id` (GitHub does not accept a reply to a
reply: a thread is answered at its root);
`review` and `conversation` → re-read `gh api --paginate -X GET repos/{u}/issues/{pr}/comments` and
`POST repos/{u}/issues/{pr}/comments` whose first line quotes the finding's **first meaningful
line** — the first line that is not markup: not an HTML comment such as `<!--
coderabbit-ai-generated:v1 -->`, not a line that is only markup or punctuation (v2.2, OB-2) — and
whose second line is its URL (the explicit reference F45 recognises; triage also accepts a quote
only when it matches exactly one finding of the PR). Before posting, a comment of ours
whose marker matches **(task id, published sha)** on any page (M10: `--paginate`) → recorded, not
posted (idempotent). A round holds CodeRabbit tasks only, so `reply.py` never answers a maintainer
comment (Q2); a non-coderabbit task in a round is a contract violation (exit 1, nothing posted).
Every POST is `gh api -X POST <path> --input <tmp.json>` (`{"body": …}`). Each posted reply →
`W:round.replies[id] = {comment_id, url, at}`. Exit 0 all recorded; 1 a `fixed` task while
`rules.published_for_round(item)` is not True **or** `published.sha != W:fork_head` (v2.3, M-1: a
publication from before the round, of another tree, or no longer on the fork is no sha to cite —
nothing claims "Fixed in <sha>" for a fix never pushed), or GitHub
answered a 4xx other than 403/429 (a 404 on one thread is this item's problem: an attempt, never
the global github backoff, Minor 17); 2 usage; 6 GitHub unreadable or unwritable (403, 429, 5xx,
no network; what was posted is recorded; a re-run continues).

**`bin/close.py`** (new) — closes F19, F51, D4.

```
close.py --item K [--dry-run]
```
`gh api repos/{u}/pulls/{pr}` (`state`, `merged_at`, `closed_at`); an issue item without a PR:
`gh api repos/{u}/issues/{issue}`. `W:gone = {checked_at, state, merged, merged_at, closed_at}`;
v2.3 (RN-5): GitHub answering **404/410** (no such PR or issue) records `W:gone = {checked_at,
state: null, …, missing: true, status: <404|410>}`, concludes nothing (not merged, not abandoned:
a human decides) and exits 6 — the runner then backs off **the close node only**, escalated, and
asks one question; the global github backoff is never touched; another 4xx except 403/429 exits 1
(this item's problem, an attempt); an item a human closed meanwhile (`work.py close --abandon`) is
exit 0 with no write — theirs stands. Then: open → exit 0 (the snapshot was stale; `item_gone` is
now False); merged → outcome `merged`;
closed unmerged → `abandoned` (F51); issue closed → `issue-closed`. Then, in one transaction,
`work.close_item(tx, K, outcome, "close", note)` (M16: the one closing rule, shared with `work.py
close --abandon`: `closed`, `parked = null`, the lease released in the state only, the item's open
manual/question tasks, taken round tasks and `new` CodeRabbit tasks dismissed, §7.3) and `W:gone`;
close.py writes no other field (Minor 6). Prints what a human may remove (worktree, branch,
`targets/…`); **deletes nothing** (D4). Exit 0, 2 usage, 6 GitHub unreadable.

### 7.5 ops: `loop_pause.sh`, `install_crontab.sh`, `crons.txt`, `report.sh`, `paths.sh`, `preflight.sh`, `test-all.sh`, `config.env.example`, `.gitignore`

- **`loop_pause.sh`** (F33, F15 at the pause level): the marker and the block as v1; `pause
  --freeze` → `python3 bin/lease.py signal --all STOP`; `--stop` → `… signal --all TERM` (then
  CONT, so a frozen agent acts on it); `resume` (§6.11; v2.3, QA-I-41: CONT first) → **(1)**
  `python3 bin/lease.py signal --all CONT` (always: a wrapper frozen inside a state transaction can
  end it, it is harmless after a soft pause, and it frees an agent left frozen by a lost marker),
  **(2)** `… thaw --since <paused_at> --until <the first CONT>` only after `--freeze`/`--stop` or
  when the marker is unreadable (bounded: it exits 6 after `THAW_LOCK_WAIT_S` while the state lock
  stays held; `--until` ends the frozen time at the first CONT, NR-14),
  **(3)** remove the marker, **(4)** reinstall the block (6 if it cannot); a CONT or thaw failure
  keeps the marker, skips (3)–(4) and exits ≠ 0 (a retry is safe: `thaw` is idempotent per
  pause). `status` → `lease.py list`. The embedded `slots_py` signalling code is
  removed: no process is judged by its cwd any more. Exit codes: `lease.py`'s 6 propagates, any
  other `lease.py` failure is 1. **v2.2 (ops' round-1 fixes):** `pause` and `resume` hold
  `locks/loop-pause.lock`, and `resume` reads the marker again, under that lock, before removing it
  — a concurrent `pause` is never lost (OP-2); the marker is read as JSON and ranked with
  `lease.pause_mode()` (soft < freeze < stop, unreadable = freeze), and a pause never lowers it
  (OP-3); the signals follow the stronger of the marker's level and the level asked — a `--freeze`
  after a `--stop` does not stop agents that are terminating (OP-7). **v2.3 (QA's verification):**
  `pause --stop` waits 5 s for `locks/loop-pause.lock` (the others wait 60 s), then proceeds
  without it — the marker (written atomically, never lowered) and the TERM — and exits 1 to say so (NR-18:
  the emergency stop is never refused by a stuck lock holder); the marker is always written with
  a temporary file renamed over it (NR-15: never garbled by its own writer); resume records its
  first CONT as `cont_at` in the marker and thaws with `--until` it (NR-14).
- **`install_crontab.sh`** (F22, N8): every line `<schedule> cd <ORCH> && { [ -f <script> ] &&
  flock -n -o <ORCH>/locks/cron-<name>.lock bash <script>; } >> logs/cron-<name>.log 2>&1` (`-f`,
  not `-x`: a wrapper committed without its mode bit must still run; a held lock makes `flock -n`
  exit 1 at once, which cron ignores; **`-o`** (v2.2, OP-9): the lock fd is closed before the
  command runs, so a descendant a wrapper leaves behind can never hold the lock); creates `locks/`;
  installing while paused prints "paused: the lanes will run observe nodes only" (exit 0).
- **`crons.txt`**: `woodwork-watch */15 bin/watch.sh`, `woodwork-pipeline */5 bin/pipeline.sh`,
  `woodwork-gate-e2e */5 bin/gate_e2e_queue.sh`, `woodwork-report "0 16 * * *" bin/report.sh`;
  `woodwork-wave` removed.
- **`report.sh`** (new, F72's optional rotation): prints the `orch_state.py` summary, `work.py
  list`, the open manual/question tasks, the **legacy tasks** that are still open, read straight
  from `state/queue.json` — `new` ones and `taken` ones with who took them, each with its status
  (B6; v2.2, OP-11: a done or dismissed legacy task is closed; v2.3, NR-16: a task a human took is
  still open, so the report no longer runs `task.py list --legacy --new`, which drops it), the
  **policy problems** (`rules.policy_problems()` of the environment, B7), the active backoffs and
  every cooling provider (`rules.provider_cooling`, M7), every item whose `node_since` is older than
  `STUCK_AFTER_H` with its `workflow.py --explain` reason — except the items at a rest node (`kind:
  reposo`, such as `waiting`), which are not stuck: they are counted on one line, and listed
  separately only when idle longer than `CLAIM_IDLE_DAYS` ("idle beyond CLAIM_IDLE_DAYS (contracts
  §8)"; the orchestrator's ruling on ops' question, v2.2) — and the last 20 `decide` lines; then
  `python3 bin/state.py rotate-history --max-mb "$HISTORY_ROTATE_MB"` when that is set. Exit 0, 6
  when the state cannot be read.
- **`paths.sh`**: exports every variable of §7.6 and every `rules.POLICY_KEYS` key with its default
  (v2.1 adds `MANUAL_SLOTS` 1 and `STALL_AFTER_S` 1800); `MODEL_FIX` defaults to `$MODEL_IMPLEMENT`
  when it is empty — the literal `manual` is a value, not empty, so `MODEL_FIX=manual` survives.
- **`preflight.sh`**: Python ≥ 3.9 (D5, N7); `flock` present; pidfd usable (`os.pidfd_open(os.getpid())`)
  → OK, else UNKNOWN "start-time fallback".
- **`test-all.sh`**: removes each suite's temporary `ORCH_DIR` (N9) and exports a refusing,
  logging `CRONTAB` stub to every suite (v2.2, OP-5: a regression of `ORCH_CRONTAB_FILE` can never
  reach the developer's real crontab); otherwise unchanged.
- **Every inline `python3 -` block** of the ops scripts (`report.sh`, `install_crontab.sh`,
  `loop_pause.sh`, `paths.sh`) runs as `python3 -I` (v2.2, OP-16): a `json.py` in the caller's
  current directory is never imported.
- **`config.env.example`**: documents every new policy knob, and that the literal `manual` in any
  `MODEL_*` forces that agent node manual (D2: `MODEL_FIX=manual` with `MODEL_IMPLEMENT` set makes
  fix manual and implement automatic); the `MAX_OPEN_PRS` sentence says ">= : no new issue" (F76).
- **`.gitignore`**: adds `briefs/work/` and `reports/work/`.

### 7.6 New environment variables (contracts §2/§3 style)

| variable | default | meaning | read by |
|---|---|---|---|
| `UPSTREAM_REMOTE` | `origin` | the upstream's git remote in `WOODWORK_REPO`; the git base ref is `$UPSTREAM_REMOTE/$BASE_BRANCH` | gitfacts, gate, publish, workflow |
| `MODEL_FIX` | `$MODEL_IMPLEMENT` | the fix agent's model; empty (and `MODEL_IMPLEMENT` empty) or the literal `manual` → `fix` runs manual (D2); `manual` works the same in every `MODEL_*` | runner (policy), agent_run |
| `MANUAL_SLOTS` | `1` | open manual tasks of agent nodes at once, bounded apart from `SLOTS` (M3) | workflow (via the policy) |
| `STALL_AFTER_S` | `1800` | an item without progress at one visit this long escalates once (B7) | workflow (via the policy) |
| `DISPATCH_NUDGES` | `2` | nudge turns after the first one (F24) | dispatch, runner |
| `AGENT_TURN_TIMEOUT_S` | `3600` | one agent turn | dispatch, runner |
| `AGENT_KILL_GRACE_S` | `20` | TERM → KILL inside the wrapper | agent_run, dispatch |
| `PROVIDER_MANUAL_AFTER` | `3` | consecutive provider failures before an agent node goes manual (D2) | workflow |
| `E2E_TEST_JOBS` | `2` | `WOODWORK_TEST_JOBS` of the e2e | gate_e2e |
| `E2E_GEOMETRY_PATHS` | `src/*,plugin.json,tests/*,build.py,examples/*` | comma-separated fnmatch globs: the diff paths that make `E2E_GATE=geometry-only` require the e2e | workflow (via the recorded policy) |
| `ROUND_TASKS_MAX` | `8` | tasks taken by one fix round | task.py |
| `ROUNDS_MAX` | `6` | fix rounds per item before escalation | workflow |
| `CLAIM_IDLE_DAYS` | `14` | the draft-PR idle rule (contracts §8) | workflow |
| `SNAPSHOT_MAX_AGE_MIN` | `15` | (existing, now documented) a snapshot older is stale | snapshot, workflow |
| `TRIAGE_MAX_AGE_MIN` | `60` | triage refuses an older snapshot (v1 default, now its own name) | triage |
| `FETCH_TIMEOUT_S` | `120` | the base fetch | gate, publish, gitfacts |
| `LANE_BUDGET_WORK_S`, `LANE_BUDGET_HEAVY_S` | `270`, `60` | a tick's time budget (work, heavy) | runner |
| `LANE_BUDGET_OBSERVE_S` | `840` | **ignored since v2.1** (M2: the observe lane has no budget stop; its observers run in order every tick, each bounded by its own timeout); kept in `paths.sh` so existing `config.env` files stay valid | — |
| `LANE_MAX_STEPS_OBSERVE`, `LANE_MAX_STEPS_WORK`, `LANE_MAX_STEPS_HEAVY` | `10`, `25`, `1` | steps per tick | runner |
| `LEASE_HEARTBEAT_S` | `30` | wrapper heartbeat period | agent_run |
| `LEASE_TTL_S` | `180` | heartbeat TTL | lease |
| `LEASE_BIND_S` | `60` | time a new lease has to be bound | lease |
| `REAP_GRACE_S` | `30` | TERM → KILL for reaped leases and timed-out scripts | runner |
| `BACKOFF_BASE_S`, `BACKOFF_CAP_S` | `60`, `3600` | full-jitter backoff | runner |
| `RETRY_DELAY_S` | `240` | the wait after an attempt (exit 1) before the next try (`attempts[…].retry_after`) | runner |
| `HISTORY_ROTATE_MB` | *unset* | rotate `history.jsonl` above this size | report.sh, state.py |
| `STUCK_AFTER_H` | `24` | the report lists items stuck longer | report.sh |
| `ORCH_JITTER_SEED` | *unset* | deterministic jitter (tests only) | runner |
| `AGENT_BIN` | `opencode` | (existing, now documented) the agent CLI | dispatch |

---

## 8. Ownership map and cross-owner contracts

### 8.1 Files (disjoint; a file has one owner)

| owner | code | tests |
|---|---|---|
| tech-lead | `docs/loop-v2.md`, `bin/state.py`, `bin/lease.py`, **`bin/rules.py`**; at the end `docs/contracts.md`, `docs/plan.md`, `docs/known-limits.md`, `README.md` | `tests/test_state.py`, `tests/test_lease.py`, **`tests/test_rules.py`** |
| engine | `bin/workflow.py`, `workflow.json` | `tests/test_workflow.py` |
| publish-gate | `bin/publish.py`, `bin/gate.py`, `bin/budget.py`, `bin/gate_e2e.py` | `tests/test_publish.py`, `tests/test_gate.py`, `tests/test_budget.py`, `tests/test_gate_e2e.py` |
| observers | `bin/adopt.py`, `bin/gitfacts.py`, `bin/triage.py`, `bin/select.py`, `bin/task.py`, `bin/orch_state.py`, `bin/work.py`, **`bin/snapshot.py`** (the F45 field only) | `tests/test_adopt.py`, `tests/test_triage.py`, `tests/test_select.py`, `tests/test_task.py`, `tests/test_orch_state.py`, `tests/test_work.py`, `tests/test_snapshot.py` |
| agents | `bin/dispatch.py`, `bin/agent_run.py`, `bin/brief.py`, `prompts/fix.md` | `tests/test_dispatch.py`, `tests/test_agent_run.py`, `tests/test_brief.py` |
| runner | `bin/runner.py`, `bin/watch.sh`, `bin/pipeline.sh`, `bin/gate_e2e_queue.sh`, `bin/reply.py`, `bin/close.py` | `tests/test_runner.py`, `tests/test_reply.py`, `tests/test_close.py` |
| ops | `bin/loop_pause.sh`, `bin/install_crontab.sh`, `bin/crons.txt`, `bin/report.sh`, `bin/paths.sh`, `bin/preflight.sh`, `bin/test-all.sh`, `config.env.example`, **`.gitignore`** | `tests/test_loop_pause.py`, `tests/test_report.py`, `tests/test_ops.py` |
| qa-integration | — | new files only: `tests/test_integration_*.py`, `tests/test_regressions_*.py` |

Bold = an addition to the orchestrator's map, approved by the orchestrator on 2026-12-01 (§11.1 D-g). Unchanged and unowned: `prompts/implement.md`,
`prompts/review.md` (its `VERDICT:` line is parsed by agent_run: contract C10), `deps.json`. Each
owner may add fixtures under `tests/fixtures/<own suite>/` only.

Order: the foundation (§2, §3: `state.py`, `lease.py`, `rules.py`) lands first. Every other owner
codes against the signatures written here, and every module takes injection points (`run=`,
`now=`, `executor=`, `spawner=`, `decider=`, monkeypatchable `lease.proc_start`/`boot_id`) so its
tests never wait for another owner's code.

### 8.2 Cross-owner contracts (each is a written interface; nobody waits for anybody)

| # | provider → consumer | the interface | written in |
|---|---|---|---|
| C1 | tech-lead → all | `state.py` v2 API, names, history, versions, `WATERMARKS` | §1.5, §2 |
| C2 | tech-lead → runner, agents, ops, engine, observers | `lease.py` API and CLI (`list`, `expired`, `signal` — exit 6 for an unreadable slot, 1 for a refused signal, orphans through `orphan_bound`; `thaw` — idempotent per pause, draining slots too), `pause_mode`/`paused_frozen`, the semantics of a `v1-legacy` lease (v2.2) | §3.1 |
| C3 | tech-lead → engine, observers, agents, publish-gate, runner, ops | `rules.py` (keys, `belongs`, `task_order`, `tasks_ready_for` (not legacy), `task_source`, `e2e_required`, `brief_inputs`, `result_refusal`, the ids with their counters, `provider_cooling`/`provider_withdrawable`, `DIRTY_ARGV`/`parse_porcelain`, `fetch_argv` under `FETCH_LOCK`, `policy_from_env`/`policy_problems`/`agent_model`) | §3.2 |
| C4 | engine → runner | `View.load`, `decide`, `decide_for`, `hecho`, `render_args`, the `--next --json` document, `Unreadable`/`InvalidGraph` | §5 |
| C5 | engine (`workflow.json` `args`) → every node script | the exact argv of each node; a script must accept it unchanged | §4.3 + §7 |
| C6 | runner → publish-gate | `publish.py --update …` / `--first …` | §4.3, §7.1 |
| C7 | runner → publish-gate | `gate.py --item --expect-sha --target-dir --json`, `gate_e2e.py --item --expect-sha --target-dir` | §4.3, §7.1 |
| C8 | publish-gate → engine, observers | `W:verdicts.fast`, `W:verdicts.e2e`, `W:published`, `budget` | §1.3, §4.2 |
| C9 | runner → agents | the `agent_run.py` argv; the lease protocol: runner `acquire` → wrapper `bind` → `heartbeat` → `release`; a holder mismatch is an `exit: 2` result under the holder's item, which the runner escalates at once (v2.2) | §6.6, §6.7, §7.2, §3.1 |
| C10 | agents → runner | `results/<lease>.json` (and the review `VERDICT:` parsing); `error_kind` ∈ the §1.3 list, `agent-error` included (v2.2, AG-3) | §1.3, §7.2 |
| C11 | agents → engine | `W:brief.inputs == rules.brief_inputs(…)`, the brief path | §3.2, §7.2 |
| C12 | observers → engine, runner | work records (creation, facts, `fork_expect` while null), `work.measure` (no lock) + `work.apply_measure` (in the caller's transaction), `work.close_item`, `work.migrate_v1`, `issues`/`prs` v2 fields | §1.3, §1.4, §1.7, §7.3 |
| C13 | observers → engine | `marks.adopt`, `marks.triage`, `selection` | §1.3, §1.5 |
| C14 | observers (task.py) → runner | `task.py take --item`, `task.py done --item` | §7.3 |
| C15 | runner → observers | the `manual`/`question` task shapes (task.py lists them, work.py records against them) | §1.3, §6.9 |
| C16 | humans (work.py) → runner | `results/M…` (kind manual) and `answers[].answer` | §1.3, §1.8 |
| C17 | ops → runner, tech-lead | the lane wrappers in `crons.txt`, the `locks/loop-paused` JSON (`paused_at`, `mode`, `by`), calls to `lease.py signal/thaw/list` | §6.1, §7.5 |
| C18 | ops → engine | the `crons.txt` format the validator reads (check 10) | §5.9 |
| C19 | runner (reply.py) → observers (triage.py) | a reply is an inline `in_reply_to` reply (to the thread's root), or carries the finding's URL, the `task=<id>` marker, and quotes its first **non-markup** line; triage reads a URL, an id or the marker as "answered", and a quote only when it matches exactly one finding of the PR (v2.2, OB-2) | §7.3, §7.4 |
| C20 | observers (snapshot.py) → observers (triage.py) | `pr_comments[].in_reply_to_id` | §1.3 |
| C21 | observers (triage.py) → runner (reply.py), agents (brief.py), engine | the task fields `source` ∈ {inline, review, conversation} (read through `rules.task_source`) and `legacy` (never taken by a round; `task.py promote` clears it) | §1.3, §7.3 |
| C22 | tech-lead (rules) → observers (work.py `record`), runner (§6.7) | `rules.result_refusal(node, result, item)`: one acceptance rule, applied before writing and before applying a result | §3.2, §6.7, §7.3 |
| C23 | publish-gate → engine, runner | `publish.py --update` requires `--expect-remote` (exit 2 without it); `{fork_expect}` is its value; S14 writes `fork_expect` = the fork's commit it published or converged onto | §5.5, §7.1 |

---

## 9. Traceability matrix (finding → section → owner → the test that closes it)

`R:` marks the regression half of an **[R]** finding, in `tests/test_regressions_v1.py` (§10.5).

| ID | section | owner | test (file::Class::name) |
|---|---|---|---|
| F01 [R] | §7.1 S1, S4, S5, S9 | publish-gate | `test_publish.py::BaseRef::test_the_git_base_is_the_fetched_upstream_ref`, `::test_create_refuses_a_branch_behind_the_fetched_base`, `::test_update_accepts_behind_and_reports_it`, `::test_a_failed_fetch_is_6`; R: `test_f01_v1_squashes_upstream_commits_as_ours` |
| F02 | §7.1 S7 | publish-gate | `test_publish.py::Lookup::test_the_open_pr_is_found_by_rest_owner_and_branch`, `::test_a_row_of_another_owner_is_ignored`, `::test_two_matching_prs_is_6` |
| F03 [R] | §7.1 S7' | publish-gate | `test_publish.py::Update::test_update_without_an_open_pr_is_6_before_any_mutation`; R: `test_f03_v1_update_opens_a_pr` |
| F04 | §7.1 S6 | publish-gate | `test_publish.py::Body::test_the_body_is_validated_before_the_squash_and_the_push` |
| F05 | §7.1 S10, S11, S13 | publish-gate | `test_publish.py::Converge::test_rerun_after_the_squash_resumes`, `::test_rerun_after_the_push_goes_to_the_pr_step`, `::test_already_exists_is_looked_up_and_is_0`; `test_integration_crash.py::Publish::*` |
| F06 | §7.1 S10', S11 | publish-gate | `test_publish.py::Update::test_update_refuses_a_tree_that_is_not_the_gated_tree` |
| F07 | §7.1 | publish-gate | `test_publish.py::Defaults::test_fork_owner_comes_from_fork_repo` |
| F10 [R] | §5.8 | engine | `test_workflow.py::Exit::test_an_unreadable_state_file_is_6_without_a_traceback`; R: `test_f10_v1_unreadable_state_is_exit_1` |
| F11 [R] | §1.5, §7.3 | engine, observers | `test_workflow.py::Watermarks::test_adopt_is_due_after_a_new_snapshot_and_done_after_its_mark`; `test_adopt.py::Marks::test_adopt_marks_even_when_nothing_changed`; R: `test_f11_v1_adopt_never_due_after_a_snapshot` |
| F12 [R] | §1.5, §7.3 | engine, observers | `test_triage.py::Marks::test_triage_marks_when_the_queue_is_unchanged`; `test_workflow.py::Watermarks::test_a_snapshot_fetched_before_triage_is_still_due`; R: `test_f12_v1_triage_livelock` |
| F13 [R] | §1.3, §7.3 | engine, observers | `test_select.py::Write::test_write_records_the_pick_and_its_inputs`; `test_workflow.py::Watermarks::test_select_is_done_until_an_input_changes`; R: `test_f13_v1_select_forever` |
| F14 [R] | §5.4 | engine | `test_workflow.py::Modes::test_unimplemented_is_skipped_and_reported_exit_0`, `::test_a_manual_node_yields_a_manual_decision`; R: `test_f14_v1_not_implemented_blocks_with_exit_1` |
| F15 [R] | §5.4, §6.11, §7.5 | engine, runner, ops | `test_workflow.py::Pause::test_paused_only_observa_nodes_are_eligible`; `test_runner.py::Pause::test_a_paused_work_lane_runs_no_effectful_node`; `test_loop_pause.py::Pause::test_install_while_paused_warns`; R: `test_f15_v1_next_ignores_the_pause_marker` |
| F16 | §4.4, §5.4 | engine | `test_workflow.py::Edges::test_the_items_node_and_its_edges_choose_the_next_node` |
| F17 [R] | §4.2, §5.9 (7) | engine | `test_workflow.py::Validate::test_a_signal_read_from_a_field_nobody_writes_is_refused`; R: `test_f17_v1_signals_read_unwritten_slot_fields` |
| F18 [R] | §5.3, §5.4 | engine | `test_workflow.py::Subjects::test_one_subject_and_one_sha_for_every_precondition`; R: `test_f18_v1_publish_eligible_from_three_slots` |
| F19 | §4.2 (15), §7.4 close, §7.3 adopt | engine, runner, observers | `test_workflow.py::Signals::test_item_gone_needs_a_snapshot_newer_than_the_item`; `test_close.py::Close::test_a_merged_pr_is_confirmed_and_closed`; `test_adopt.py::Prs::test_prs_carry_state_open` |
| F20 | §4.3, §4.4, §6 | all | `test_integration_fix_round.py::FixRound::test_a_finding_goes_from_take_to_done_and_the_pr_is_updated`; Q2: `test_rules.py::Rounds::test_maintainer_tasks_never_enter_a_round`, `test_task.py::Round::test_take_leaves_maintainer_tasks_for_a_human`, `test_reply.py::Reply::test_a_maintainer_task_is_never_answered` |
| F21 | §3.1, §6.8, §7.3 | tech-lead, runner, observers | `test_lease.py::Expired::test_pid_gone`, `::test_reboot`, `::test_unbound`; `test_runner.py::Reap::test_a_crashed_agent_is_reaped_and_counted`; `test_task.py::Round::test_done_releases_unaddressed_tasks` |
| F22 | §6.1, §7.5 | ops, runner | `test_loop_pause.py::Crontab::test_every_line_is_wrapped_in_flock_n`; `test_runner.py::Locks::test_a_second_tick_of_a_lane_exits_0_without_running` |
| F23 [R] | §7.2 | agents | `test_dispatch.py::Turns::test_no_nudge_without_a_session_id`, `::test_a_provider_error_is_6_after_one_call`; R: `test_f23_v1_cold_nudge_and_a_second_paid_call` |
| F24 | §7.2 | agents | `test_dispatch.py::Cli::test_nudges_default_to_dispatch_nudges_not_max_turns` |
| F30 [R] | §7.2 | agents | `test_agent_run.py::Result::test_the_result_carries_the_measured_head`; `test_dispatch.py::Stream::test_a_task_id_is_not_a_sha`; R: `test_f30_v1_task_id_read_as_sha` |
| F31 | §7.2 | agents | `test_dispatch.py::Stream::test_the_last_anchored_status_line_wins` |
| F32 [R] | §7.2 | agents | `test_dispatch.py::Turns::test_the_nudge_argv_is_rebuilt_without_a_stray_value`; R: `test_f32_v1_nudge_leaves_the_title_value` |
| F33 | §3.1, §7.5 | tech-lead, ops | `test_lease.py::Signal::test_a_reused_pid_is_refused`, `::test_the_group_is_signalled_when_the_lease_leads_it`, `::test_start_time_fallback_without_pidfd`; `test_loop_pause.py::Freeze::test_freeze_stops_every_process_of_the_group`, `::test_a_reused_pid_is_never_signalled` |
| F34 | §2, §7.3 | tech-lead, observers | `test_state.py::TestUpdate::test_concurrent_updates_from_processes_lose_nothing`; `test_task.py::Locking::test_a_done_during_triage_is_not_lost` |
| F35 | §7.1 gate | publish-gate | `test_gate.py::Sha::test_a_head_that_moves_during_the_gate_is_unknown`, `::test_an_expect_sha_mismatch_is_unknown` |
| F36 | §7.1 gate | publish-gate | `test_gate.py::Budget::test_the_budget_is_written_through_state_py` |
| F37 | §7.1 gate | publish-gate | `test_gate.py::Verdict::test_the_verdict_is_recorded_per_item_and_tree_with_its_file` |
| F38 | §3.2, §7.1, §7.3 | publish-gate, observers | `test_gate.py::Fetch::test_the_base_is_fetched_first_and_a_failure_is_6`; `test_adopt.py::Gitfacts::test_fetch_records_fetched_at` |
| F39 | §5.5, §7.1 | publish-gate, engine | `test_gate.py::Cargo::test_target_dir_reaches_every_cargo_call`; `test_workflow.py::Args::test_target_dir_per_lane_and_per_slot` |
| F40 | §6.5 | runner, engine | `test_runner.py::Backoff::test_exit_6_grows_the_github_backoff_with_full_jitter`; `test_workflow.py::Backoff::test_github_nodes_wait_local_nodes_go_on` |
| F41 | §3.2, §7.2, E3/E4 | agents, engine, tech-lead | `test_brief.py::Record::test_the_brief_records_its_inputs`; `test_workflow.py::Edges::test_a_changed_issue_body_goes_to_brief_before_and_to_ask_after_publication` |
| F42 | §7.2 | agents | `test_brief.py::Determinism::test_same_inputs_same_bytes` |
| F43 | §3.2 | tech-lead, engine | `test_rules.py::E2E::test_e2e_required_table`, `::test_before_publish_gates_every_visible_push`, `::test_geometry_paths_follow_the_policy`; `test_workflow.py::Edges::test_an_unknown_e2e_policy_never_routes`, `::test_a_fix_round_goes_through_gate_e2e_by_default` |
| F44 | §6.12, §7.1 | runner, publish-gate | `test_gate_e2e.py::Token::test_the_heavy_token_is_exclusive`; `test_runner.py::Heavy::test_one_e2e_per_tick_in_fifo_order` |
| F45 | §7.3 | observers | `test_triage.py::Answered::test_an_inline_reply_answers_only_its_thread`, `::test_a_review_finding_needs_an_explicit_reference`; `test_snapshot.py::Comments::test_in_reply_to_id_is_kept` |
| F46 | §7.3 | observers | `test_triage.py::Stale::test_an_older_unanswered_finding_is_queued_stale` |
| F47 | §1.7 | observers | `test_work.py::Migrate::test_v1_slots_become_work_records_idempotently`, `::test_todays_twelve_slot_files`; `test_adopt.py::Work::test_adopt_writes_no_slot_file` |
| F48 | §4.2 (12), §3.1 | tech-lead, engine | `test_lease.py::Acquire::test_at_most_slots_leases_and_one_per_subject`; `test_workflow.py::Resources::test_a_script_node_needs_no_slot` |
| F49 | §1.3 | observers | `test_adopt.py::Issues::test_reads_is_the_items_node` |
| F50 | §5.9 | engine | `test_workflow.py::Validate::test_a_signal_without_evaluator`, `::test_an_evaluator_without_signal`, `::test_a_signal_without_writer`, `::test_a_sink`, `::test_retry_without_reintentos_max`, `::test_a_lane_script_that_does_not_exist`, `::test_a_lane_not_in_crons` |
| F51 | §7.4, E1, E2 | runner, engine | `test_close.py::Close::test_closed_without_merge_is_abandoned`, `::test_close_deletes_nothing`; `test_workflow.py::Edges::test_a_draft_idle_14_days_goes_to_ask` |
| F52 | §1.3, §6.9, E12, E35 | engine, runner | `test_workflow.py::Edges::test_ask_needs_a_blocked_result`; `test_runner.py::Manual::test_an_answer_is_consumed_once` |
| F53 | §5.4 | engine | `test_workflow.py::Rounds::test_max_rondas_escalates` |
| F54 | E21, E29, §5.9 (8) | engine | `test_workflow.py::Edges::test_rebase_goes_back_to_gate`; `::Validate::test_a_sink` |
| F55 | §6.4, §6.5 | runner | `test_runner.py::Backoff::test_gate_unknown_backs_off_without_a_round_then_escalates` |
| F56 | §7.3 work.py, §4.3 claim | observers, engine | `test_work.py::Claim::test_claim_rereads_github_and_refuses_a_taken_issue`; `test_workflow.py::Modes::test_claim_needs_a_selected_issue` |
| F57 | §4.2 (12), §4.3 fix | engine | `test_workflow.py::Resources::test_an_agent_node_needs_a_free_slot` |
| F58 | §5.1 | engine | `test_workflow.py::View::test_one_read_many_per_decision_and_no_other_read` |
| F59 | §5.8 | engine | `test_workflow.py::Exit::test_next_json_exit_codes` |
| F70 | §3.2, §7.3 | tech-lead, observers | `test_rules.py::Order::test_task_order_is_stale_last_then_oldest_push_then_created_then_id`; `test_select.py::Order::test_tasks_by_oldest_push_then_created_at` |
| F71 | §7.1, §7.3 | publish-gate, observers | `test_gate.py::Budget::test_the_delta_is_against_the_merge_base`; `test_select.py::Room::test_room_reserves_positive_deltas_of_open_items` |
| F72 | §1.5, §2, §7.5 | engine, tech-lead, ops | `test_workflow.py::View::test_staleness_reads_no_history`; `test_state.py::TestQuietAndRotate::test_rotate_history`; `test_report.py::Report::test_rotation_only_when_configured` |
| F73 | §5.1 | engine | `test_workflow.py::View::test_one_now_per_view` |
| F74 | §5.10 | engine | `test_workflow.py::Log::test_a_decide_line_per_logged_decision` |
| F75 | `docs/plan.md` | tech-lead (end) | `test_regressions_docs.py::Docs::test_plan_states_the_real_test_count` |
| F76 | §7.3 | observers | `test_select.py::Rule::test_the_max_open_prs_rule_is_said_once` |
| F77 | §7.2 | agents | with F32: `test_dispatch.py::Turns::test_the_nudge_argv_is_rebuilt_without_a_stray_value` |
| N1 | §7.3 select | observers | `test_select.py::Room::test_room_uses_the_base_tip_not_the_last_branch` |
| N2 | §2 | tech-lead | `test_state.py::TestErrors::test_an_unreadable_read_is_6` |
| N3 | §2 | tech-lead | `test_state.py::TestMerge::test_merge_takes_the_lock` |
| N4 | §2 | tech-lead | `test_state.py::TestDurability::test_the_directory_is_fsynced` |
| N5 | §7.1 | publish-gate | (with F71) `test_gate.py::Budget::test_the_delta_is_against_the_merge_base` |
| N6 | §7.3 triage | observers | `test_triage.py::Age::test_triage_max_age_has_its_own_name` |
| N7 | §7.5 | ops | `test_ops.py::Preflight::test_python_3_9_is_accepted` |
| N8 | §7.5 | ops | `test_loop_pause.py::Crontab::test_a_wrapper_without_its_mode_bit_still_runs` |
| N9 | §7.5 | ops | `test_ops.py::TestAll::test_temp_dirs_are_removed` |
| N10 | §7.3 gitfacts | observers | `test_adopt.py::Gitfacts::test_the_base_ref_follows_upstream_remote` |
| N11 | §7.3 triage | observers | `test_triage.py::Owners::test_owners_come_from_the_repo_variables` |
| N12 | §7.1 S11 | publish-gate | `test_publish.py::Squash::test_the_message_is_the_oldest_commit_subject` |
| N13 | §7.1 | publish-gate | `test_publish.py::Update::test_a_plain_update_needs_no_title_and_no_body` |
| N14 | §7.1 S8, §7.2, §7.3 | publish-gate, agents, observers | `test_publish.py::Safety::test_a_fork_branch_whose_name_ends_like_ours_is_not_our_head` |
| N15 | §7.1 S10 | publish-gate | `test_publish.py::Converge::test_an_abbreviated_expect_remote_matches_the_full_sha` |
| N16 | §7.1 gate | publish-gate | `test_gate.py::Usage::test_an_unknown_check_name_is_2`, `::test_a_partial_gate_is_never_an_items_verdict` |
| N17 | §2, §3.1 | tech-lead | `test_state.py::TestErrors::test_an_unreadable_directory_is_6_for_every_reader`, `::test_the_cli_names_of_an_unreadable_directory_is_6_without_a_traceback`, `::test_an_unreadable_snapshot_does_not_stop_the_merge`; `test_lease.py::Cli::test_an_unreadable_slots_directory_is_6_not_a_traceback` |
| N18 | §3.1, §6.11 | tech-lead, ops | `test_lease.py::Thaw::test_thawing_twice_extends_once`, `::test_a_new_pause_is_thawed_from_its_own_since`; `test_loop_pause.py::ResumeOrder::test_a_failed_continue_keeps_the_loop_paused` |

**v2.1: the QA review** (`/tmp/ww-team/spec-review.md`). A name in *italics* is new: its owner
writes it under exactly that name. QA's own names are kept; where the owner already wrote the test
under another name, that name is the one listed.

| ID | section | owner | test (file::Class::name) |
|---|---|---|---|
| B1 | §1.3 `next`, §5.4, §6.2–§6.9 | engine, runner | `test_workflow.py::Advance::test_a_lost_advance_after_take_is_recovered`, `::test_an_answer_that_falsifies_its_edge_still_visits_ask`; `test_runner.py::Crash::test_runner_killed_between_child_exit_and_advance` (take; brief after ask; publish-update) |
| B2 | §3.2 `result_refusal`, §6.7, §6.9, §7.3 record | tech-lead, runner, observers | `test_rules.py::Refusal::*` (7), `test_rules.py::ManualIds::test_a_retry_gets_its_own_id`; `test_runner.py::Manual::test_a_refused_manual_result_keeps_the_task_open_and_says_why`; `test_work.py::Record::test_progress_is_against_the_rounds_starting_head`; §10.4 (a tick between the commit and the record) |
| B3 | §1.3 `fork_expect`, §5.5, §7.1 S10/S14, §7.3 adopt/take | publish-gate, engine, observers | `test_publish.py::Converge::test_a_push_by_another_writer_after_the_round_started_is_6`, `test_publish.py::Usage::test_update_needs_expect_remote`; `test_integration_fix_round.py::FixRound::test_an_external_push_mid_round_stops_publication`; `test_workflow.py::Render::test_fork_expect_is_always_w_fork_expect` (v2.3: the lease is always `W:fork_expect`), *`test_workflow.py::Preconditions::test_publish_update_waits_while_fork_expect_is_unknown`*; `test_adopt.py::Work::test_the_refresh_keeps_the_runners_fields_and_fork_expect` |
| B4 | §4.2 (17, 44), §5.9 (16) | engine | `test_workflow.py::Edges::test_a_rebased_branch_that_contains_the_base_goes_on_to_publish`, `::test_no_pr_and_not_behind_is_not_a_rebase`; `test_workflow.py::Validate::test_an_unbounded_cycle` |
| B5 | §4.1 gates, §5.4 `busy`, §6.2 | engine, runner | `test_workflow.py::Busy::test_an_unconsumed_result_makes_the_item_busy`; `test_runner.py::Tick::test_a_result_written_during_a_long_tick_is_consumed_before_the_next_decision` |
| B6 | §1.3 `legacy`, §3.2, §7.3 triage/task | tech-lead, observers, engine | `test_rules.py::Rounds::test_legacy_tasks_never_enter_a_round`; `test_triage.py::Legacy::test_pre_v2_findings_are_queued_legacy_and_never_taken`, `::test_the_walkthrough_comment_is_not_a_finding`, `::test_after_the_first_run_legacy_is_written_at_creation_only`; *`test_task.py::Promote::test_promote_clears_legacy_and_list_legacy_shows_them`*; *`test_workflow.py::Preconditions::test_take_waits_for_triage_current`* |
| B7 | §3.2 `policy_problems`, §5.4 stall, §6.2, §6.7 | tech-lead, engine, runner | `test_rules.py::PolicyProblems::*` (3); `test_workflow.py::Stall::test_a_human_only_precondition_escalates_once`; *`test_runner.py::Policy::test_policy_problems_raise_one_question_and_close_it_when_fixed`*; *`test_runner.py::Consume::test_a_dirty_done_escalates_at_once_without_an_attempt`* |
| M1 | §4.4 E20b, E25b | engine | `test_workflow.py::Edges::test_a_tree_that_moves_at_gate_is_gated_again` |
| M2 | §4.2 (2), §6.2 | engine, runner | `test_runner.py::Observe::test_snapshot_then_adopt_triage_select_in_one_tick` |
| M3 | §0 I3, §4.2 (22), §5.4 | engine | `test_workflow.py::Resources::test_a_manual_implement_task_does_not_block_an_automatic_fix` |
| M4 | §1.3 `rounds_base`, §5.4, §7.3 resume | engine, observers | `test_workflow.py::Rounds::test_resume_grants_rounds_max_more_rounds`; `test_work.py::Humans::test_resume_clears_parked_attempts_backoffs_and_rondas` (and sets `rounds_base`) |
| M5 | §4.2 (37, 38), §4.3 ask | engine | `test_workflow.py::Ask::test_an_unrelated_answer_does_not_answer_this_question` |
| M6 | §5.4 wake, §6.2 advance | engine, runner | `test_runner.py::Park::test_a_human_park_survives_a_consumed_result` |
| M7 | §3.2 `provider_cooling`/`provider_withdrawable`, §5.4, §6.9 | tech-lead, engine, runner | `test_rules.py::Provider::test_cooling_needs_enough_failures_and_a_live_backoff`, `::test_a_manual_task_is_withdrawn_only_once_the_provider_settled`; *`test_runner.py::Manual::test_a_cooling_provider_yields_one_live_task_and_withdraws_it_once`* |
| M8 | §1.3 ids, §6.9, §6.10, §7.3 claim/resume | tech-lead, runner, observers | `test_rules.py::Ids::test_the_ids_of_manual_question_and_ask_records`; *`test_runner.py::Escalate::test_a_second_escalation_at_one_visit_is_n2`*; *`test_work.py::Humans::test_resume_closes_the_items_question_tasks`*; *`test_work.py::Claim::test_the_claim_closes_its_manual_task`* |
| M9 | §1.3 `source`, §7.2 brief, §7.4 reply | observers, agents, runner | `test_reply.py::Reply::test_a_conversation_finding_is_answered_in_the_conversation`; `test_triage.py::Source::test_every_task_carries_its_source`; `test_rules.py::Sources::test_the_source_of_a_task_and_the_fallback_for_old_ones` |
| M10 | §7.4 reply | runner | *`test_reply.py::Reply::test_a_reply_on_the_second_page_is_not_posted_again`* (a two-page stub) |
| M11 | §4.2 (12), §7.1 S2, gate, §7.3 measure | publish-gate, observers, agents, engine | `test_publish.py::Safety::test_a_worktree_on_another_branch_is_refused`, `::test_a_detached_worktree_is_refused`; `test_gate.py::Sha::test_a_worktree_on_another_branch_is_unknown`; `test_agent_run.py::Start::test_a_worktree_on_another_branch_is_6_without_a_run`; *`test_workflow.py::Signals::test_worktree_present_needs_on_branch`* |
| M12 | §7.1 S11 | publish-gate | `test_publish.py::Converge::test_a_kill_between_commit_tree_and_update_ref_squashes_once_more`, `::test_the_squash_is_a_compare_and_swap_without_reset_or_add` |
| M13 | §3.2 `DIRTY_ARGV`, §7.1, §7.2, §7.3 | tech-lead, publish-gate, agents, observers | `test_rules.py::Dirty::test_one_definition_of_dirty`, `::test_porcelain_lines_split_into_tracked_and_untracked`; `test_gate.py::Sha::test_a_dirty_tree_is_unknown_not_red`, `::test_a_tree_dirtied_during_the_gate_is_unknown`; `test_publish.py::Preconditions::test_an_untracked_file_is_dirty_too`; `test_agent_run.py::Result::test_an_untracked_file_is_dirty`; *`test_gate_e2e.py::Dirty::test_untracked_files_left_by_the_build_are_unknown_not_red`* |
| M14 | §4.3 claim, §7.3 claim | observers | `test_work.py::Claim::test_the_claims_own_draft_pr_is_not_a_conflict`, `::test_check_reads_github_and_writes_nothing` |
| M15 | §2 (7), §6.2, §6.7, §7.3 | tech-lead, observers, runner | `test_state.py::TestLockGuard::test_a_subprocess_a_sleep_and_a_connect_under_the_lock_are_refused`, `::test_another_thread_is_free_while_one_holds_the_lock`, `::test_the_guard_can_be_switched_off_for_an_emergency`; `test_work.py::Measure::test_measure_runs_git_with_no_lock_and_apply_writes_on_change_only` |
| M16 | §6.7, §7.3 `close_item`, §7.4 close | observers, runner | `test_work.py::Close::test_close_item_releases_dismisses_and_unparks_and_deletes_nothing`, `::test_closing_a_busy_item_releases_its_lease_in_the_state_only`; *`test_runner.py::Consume::test_a_result_of_a_closed_item_is_archived_not_applied`*; *`test_close.py::Close::test_close_goes_through_close_item`* |
| M17 | §10.2–§10.4 | qa-integration, runner | `test_runner.py::Manual::test_a_manual_node_creates_one_task_parks_and_resumes_on_its_result`; the fake-world events of §10.2 |
| Minor 8 | §1.3 `published.mode`, §7.1 S14 | publish-gate | `test_publish.py::Modes::test_first_with_a_ready_pr_converges_as_an_update` |
| Minor 9 | §1.7 | observers | `test_work.py::Migrate::test_todays_twelve_slot_files` (`pr_known_since = S:fetched_at`) |
| Minor 13 | §6.8 | runner | *`test_runner.py::Reap::test_two_lanes_reaping_one_lease_count_one_failure`* |
| Minor 14 | §3.1 `pause_mode`, §6.11, §7.2 | tech-lead, agents | `test_lease.py::Paused::test_pause_mode_names_the_mode_for_agent_run`; `test_agent_run.py::Start::test_bound_during_a_freeze_it_waits_for_the_resume`, `::test_bound_during_a_stop_it_records_terminated_and_runs_nothing` |
| Minor 15 | §6.11, §7.5 | ops | `test_loop_pause.py::ResumeOrder::test_resume_continues_then_thaws_and_only_then_removes_the_marker` (v2.3: CONT first, QA-I-41), `::test_a_soft_resume_continues_but_does_not_thaw`, `::test_a_refused_continue_keeps_the_marker_and_the_block_out` |
| Minor 17 | §7.4 reply | runner | *`test_reply.py::Reply::test_a_404_is_an_attempt_not_a_github_backoff`* |
| Minor 18 | §7.1 S4/S7 | publish-gate | `test_publish.py::Modes::test_first_converges_on_a_published_pr_even_when_the_base_moved` |
| Minor 20 | §7.2 brief | agents | *`test_brief.py::Record::test_issue_bodies_are_recorded_in_both_lanes`* |
| Minor 21 | §7.2 agent_run, §7.3 record | agents, observers | *`test_agent_run.py::Result::test_the_report_path_carries_the_visit`*, *`::test_an_orphan_report_is_never_attributed_to_the_run`*; *`test_work.py::Record::test_the_report_is_filed_under_the_visit`* |
| Minor 22 | §3.2 `FETCH_LOCK` | tech-lead, publish-gate, observers | `test_rules.py::Sources::test_the_fetch_lock_is_one_path`; `test_gate.py::Fetch::test_the_fetch_holds_the_fetch_lock`; `test_adopt.py::Gitfacts::test_the_fetch_holds_the_fetch_lock` |
| Minor 25 | §6.10 | runner | *`test_runner.py::Escalate::test_a_global_node_never_parks_and_raises_one_question`* |
| Minor 26 | §7.3 adopt | observers | *`test_adopt.py::Inputs::test_deps_json_is_read_under_orch_dir`* |
| Minor 27 | §1.5 | tech-lead | `test_state.py::TestVersions::test_work_issues_counts_the_open_items_only` |
| Minor 28 | §2 (8) | tech-lead | `test_state.py::TestReadThrough::test_a_module_read_inside_a_transaction_sees_its_writes_and_read_many_sees_the_disk` |
| Minor 29 | §2 (9), §7.2 | tech-lead, agents | `test_state.py::TestResultsWriteOnce::test_a_result_is_write_once_except_consumed_at_and_refused`; `test_agent_run.py::Result::test_the_result_and_the_release_are_one_transaction` |
| Minor 30 | §7.3 record | observers | `test_work.py::Record::test_a_busy_item_is_refused`, `::test_one_result_per_visit` |
| ops (2) | §1.3 policy, §3.2 `agent_model` | tech-lead, ops | `test_rules.py::ManualModel::test_the_literal_manual_forces_one_agent_node_manual`; `test_ops.py::ConfigExample::test_model_fix_manual_is_documented` |

**v2.2: QA's code review, round 1** (`/tmp/ww-team/code-review-1.md`), the orchestrator's rulings and
the owners' deviations. *Italics*: a new test its owner writes under that name (or names the
existing test that already pins it, in its report).

| ID | section | owner | test (file::Class::name) |
|---|---|---|---|
| FD-1 | §2 (2, 5) | tech-lead | `test_state.py::TestCorruptConcept::test_a_corrupt_concept_never_wedges_a_commit`, `::test_a_transaction_that_reads_the_corrupt_concept_applies_nothing`, `::test_a_replay_with_a_corrupt_concept_finishes_and_readers_go_on`, `::test_the_explicit_merge_still_refuses_a_corrupt_concept` |
| FD-2 | §3.2 `result_refusal` 4b | tech-lead | `test_rules.py::Refusal::test_a_done_whose_head_or_tree_state_was_never_measured_is_refused` |
| FD-3 | §2 (10), §6.7 | tech-lead, runner | `test_state.py::TestTransaction::test_a_nested_transaction_is_a_savepoint`, `::test_a_helper_that_writes_into_the_callers_transaction_is_undone_by_a_savepoint` |
| OP-4/FD-4 | §3.1 CLI | tech-lead | `test_lease.py::Cli::test_signal_signals_the_readable_leases_then_exits_6_for_an_unreadable_slot`, `::test_signal_exits_1_when_a_signal_is_refused`, `::test_gone_and_not_ours_are_not_failures` |
| FD-5 | §3.1 `thaw` | tech-lead | `test_lease.py::Thaw::test_a_draining_lease_keeps_its_grace` |
| FD-6 | §3.1 `signal` step 3 | tech-lead | `test_lease.py::Signal::test_a_pid_reused_between_the_check_and_the_pidfd_open_is_refused` (it fails against the mutant without the re-check) |
| FD-7 | §2 (7) | tech-lead | `test_state.py::TestLockGuard::test_the_sleep_guard_for_pythons_without_the_audit_event` |
| AG-6 | §3.1 `pause_mode` | tech-lead | `test_lease.py::Paused::test_a_marker_that_vanishes_mid_read_is_no_pause` |
| OP-8 | §3.1 `signal`, `orphan_bound`; §6.8 | tech-lead, runner | `test_lease.py::Signal::test_the_stopped_orphans_of_a_dead_group_leader_are_continued`; *`test_runner.py::Reap::test_a_pid_gone_lease_ends_its_orphans_before_release`* |
| OP-17 | §2 `rotate_history` | tech-lead | `test_state.py::TestRotateArguments::test_rotate_history_rejects_nan_inf_and_sizes_that_are_not_positive` |
| note 6 | §1.3, §1.7, §3.1, §6.8 | tech-lead, observers, runner | `test_lease.py::Legacy::test_a_v1_legacy_lease_counts_against_slots_and_is_skipped_by_signal`, `::test_it_ends_on_pid_gone_pid_reused_or_reboot_never_on_silence`, `::test_thaw_leaves_it_alone`; *`test_work.py::Migrate::test_a_live_v1_slot_becomes_a_held_v1_legacy_lease`* |
| Minor 21 (one rule) | §3.2 `report_path`, §7.2, §7.3 | tech-lead, agents, observers | `test_rules.py::Reports::test_the_brief_path_the_visit_name_and_the_free_suffixes`, `::test_an_orphan_is_named_by_its_utc_time`, `::test_bad_arguments_are_refused` |
| HEAVY_LOCK | §3.2, §7.1 | tech-lead, publish-gate | `test_rules.py::Sources::test_the_heavy_build_lock_is_one_path` |
| `lease.drain` (runner's request) | §3.1, §6.8 | tech-lead, runner | `test_lease.py::Drain::test_drain_by_lease_or_slot_marks_it_draining_once`, `::test_a_v1_legacy_lease_is_never_drained`; FD-5 in the runner's scenario: `::test_a_lease_drained_before_a_freeze_is_not_killed_at_the_resume` |
| review verdict (runner's request) | §3.2 `result_refusal` 7 | tech-lead | `test_rules.py::Refusal::test_a_done_review_without_a_verdict_is_refused` |
| PG-1 | §1.4, §6.7, §7.3 record | runner, observers | *`test_runner.py::Consume::test_an_implement_result_with_its_own_push_vouches_for_it`*; *`test_work.py::Record::test_an_implement_the_human_pushed_sets_fork_expect`* |
| OB-3/OB-5 | §7.3 claim | observers | *`test_work.py::Claim::test_claim_takes_over_the_item_adopt_made_for_its_pr`*, *`::test_two_open_items_for_one_pr_is_6`*, *`::test_the_pr_must_be_headed_by_the_branch`* |
| note 8 | §7.1 S7' | publish-gate | *`test_publish.py::Modes::test_first_on_a_ready_pr_with_another_body_is_1_without_a_patch`* |
| note 7 | §6.7, C9 | runner | *`test_runner.py::Consume::test_a_holder_mismatch_result_escalates_at_once`* |
| AG-3 | §1.3, §6.7, §7.2 | agents, runner | `test_dispatch.py::Stream::test_provider_failures_beyond_the_quota_are_provider`, `test_dispatch.py::Turns::test_an_agent_error_is_6_after_one_call_and_not_a_provider_error` |
| OB-2/C19 | §7.3 triage, §7.4 reply, C19 | observers, runner, qa-integration | *`test_triage.py::Answered::test_a_quote_shared_by_two_findings_answers_neither`*, *`::test_a_markup_line_is_never_a_quote`*; *`test_reply.py::Reply::test_the_quote_is_the_first_non_markup_line`*; *`test_integration_contracts.py::C19::test_a_real_coderabbit_body`* |
| note 5 (stall_from) | §1.3, §5.4, §7.3 resume | engine, observers | *`test_workflow.py::Stall::test_a_stall_that_survives_a_resume_escalates_again`*; *`test_work.py::Humans::test_resume_clears_stall_visit_and_sets_stall_from`* |
| OB-1 | §7.3 record | observers | `test_work.py::Record::test_a_second_record_while_git_measures_is_seen_under_the_lock` |
| OB-4 | §7.3 move | observers | `test_work.py::Humans::test_a_pending_result_makes_move_refuse` |
| AG-1 | §7.2 step 3 | agents | *`test_agent_run.py::Process::test_a_term_after_the_dispatch_keeps_the_done_result`* |
| freeze gap | §7.2 dispatch | agents | `test_dispatch.py::…::test_a_frozen_group_does_not_spend_its_turn` (agents' test) |
| task regex | §7.2 step 7 | agents | *`test_agent_run.py::Result::test_a_trailing_period_after_fixed_is_read`* |
| thread replies | §7.3 triage | observers | `test_triage.py::Answered::test_coderabbits_replies_in_a_thread_are_not_new_findings` |

**v2.3: QA's code review, round 2a (the engine)** (`/tmp/ww-team/code-review-2a.md`) and the
orchestrator's rulings. *Italics*: a new test, written under that name by its owner (or the
owner names the existing test that pins it).

| ID | section | owner | test (file::Class::name) |
|---|---|---|---|
| C-1 | §1.3, §1.4, §4.2 (53), §4.3, §6.2 | engine, runner, qa-integration | *`test_workflow.py::Preconditions::test_a_moved_fork_stops_rebase_and_take_and_escalates`*; *`test_runner.py::Advance::test_the_advance_into_rebase_leaves_fork_expect_alone`*; *`test_integration_crash.py::Publish::test_an_external_push_is_never_force_pushed_over_after_a_rebase`* |
| M-1 | §3.2 `published_for_round`, §4.2 (50), §7.3, §7.4 | tech-lead, engine, runner, observers | `test_rules.py::PublishedForRound::*` (5), `test_rules.py::Refusal::test_a_fix_that_returns_to_the_rounds_starting_tree_is_no_progress`; *`test_workflow.py::Signals::test_a_publication_from_before_the_round_is_not_current`*; *`test_reply.py::Reply::test_no_fixed_reply_for_a_publication_from_before_the_round`*; `test_task.py::Round::test_a_fixed_task_needs_this_rounds_publication_of_the_current_tree` |
| M-2 | §1.3, §1.4, §5.5, §7.3 vouch/record | tech-lead, engine, observers | `test_rules.py::Refusal::test_an_implement_whose_fork_was_not_read_is_refused`; *`test_workflow.py::Render::test_fork_expect_is_always_w_fork_expect`*; `test_task.py::Round::test_take_refuses_when_the_fork_moved_since_the_decision`, `::test_take_records_the_tree_the_round_started_from`; `test_work.py::Humans::test_vouch_needs_the_worktree_to_be_the_fork_head`; `test_work.py::Record::test_an_implement_whose_fork_cannot_be_read_is_refused`; *`test_integration_fix_round.py::FixRound::test_two_publications_in_one_round`* |
| M-3 | §4.2 (15), §4.4 | engine | *`test_workflow.py::Edges::test_a_round_never_takes_the_new_issue_lane`*, *`test_workflow.py::Signals::test_pr_open_trusts_a_close_check_newer_than_the_snapshot`* |
| M-4 | §5.4 | engine | *`test_workflow.py::Stall::test_a_capacity_wait_escalates_naming_the_holder`* |
| M-5 | §3.2 `pause_refusal`, §5.4, §5.9 (17) | tech-lead, engine, runner | `test_rules.py::PauseRefusal::*` (2); *`test_workflow.py::Pause::test_publish_publish_update_and_reply_are_never_decided_while_paused`*, *`test_workflow.py::Validate::test_efecto_is_pinned_by_role`*; *`test_runner.py::Pause::test_a_relabelled_publish_is_refused_while_paused`* |
| M-6 | §4.3 take | engine | *`test_workflow.py::Preconditions::test_take_waits_for_head_in_sync_and_escalates`* |
| M-7 | §5.9 (17), the node-contract table | engine | *`test_workflow.py::Validate::test_the_node_contract`* (one case per row of the review's "survives" table) |
| M-8 | §5.4 | engine | *`test_workflow.py::View::test_a_malformed_record_is_skipped_not_fatal`* |
| M-9 | §3.2 `belongs` | tech-lead | `test_rules.py::BelongsMalformed::test_a_malformed_task_belongs_nowhere_and_never_raises` |
| M-10 | §1.7, §3.1 `acquire`, §4.2 (4), §5.4 | tech-lead, engine, observers | `test_lease.py::AcquireUnreadable::test_no_lease_is_granted_while_a_slot_file_is_unreadable`; *`test_workflow.py::Busy::test_an_unreadable_slot_makes_every_item_busy_unknown`*; `test_work.py::Migrate::test_an_unreadable_slot_file_is_left_alone_and_reported` |
| m-1 | §5.4 | engine | *`test_workflow.py::Stall::test_a_none_human_only_precondition_escalates_once`* |
| m-9 | §3.2 `parse_cron_register`, §5.9 (10) | tech-lead, engine, ops | `test_rules.py::CronRegister::*` (2) |
| m-13 | §6.2, §6.9 | runner | *`test_runner.py::Advance::test_the_advance_closes_the_nodes_manual_task`* |
| m-4, m-6, m-7, m-8, m-10, m-12 | §5.9 | engine | *`test_workflow.py::Validate::*`*, one negative test per rule |
| OP-1 | §7.5 | ops | `test_loop_pause.py::Interlock::test_an_empty_orch_crontab_file_is_refused`, `::test_an_empty_crontab_is_refused` |
| OP-2 | §6.11, §7.5 | ops | `test_loop_pause.py::ResumeOrder::test_a_pause_during_a_resume_waits_for_it`, `::test_resume_keeps_a_marker_that_changed_meanwhile` |
| OP-3 | §7.5 | ops | `test_loop_pause.py::MarkerRank::test_a_pause_never_lowers_the_marker`, `::test_status_reads_the_marker_as_json` |
| OP-5 | §7.5 | ops | `test_ops.py::TestAll::test_every_suite_runs_with_a_refusing_crontab`, `::test_a_suite_that_reaches_the_crontab_fails_even_when_it_passes` |
| OP-6 | §7.5 | ops | `test_report.py::Report::test_a_failing_tool_degrades_only_its_section` |
| OP-7 | §7.5 | ops | `test_loop_pause.py::ResumeOrder::test_a_weaker_pause_signals_by_the_stronger_level` |
| OP-9 | §6.1, §7.5 | ops, runner | `test_loop_pause.py::Crontab::test_a_descendant_that_outlives_its_tick_does_not_hold_the_lock`; `test_runner.py::Scripts::test_a_script_node_holds_no_lock_of_the_runner_or_of_cron` |
| OP-10 | §7.5 | ops | `test_loop_pause.py::TestRegister::test_remove_without_a_block_writes_nothing`, `::test_the_real_crontab_path_works_through_a_stub` |
| OP-11 | §7.5 | ops | `test_report.py::Report::test_legacy_tasks_and_policy_problems_are_shown` |
| OP-12 | §7.5 | ops | `test_report.py::Report::test_a_malformed_backoff_entry_is_unreadable_not_a_crash` |
| OP-13 | §7.5 | ops | `test_ops.py::TestAll::test_an_interrupted_run_removes_the_temp_dir_of_its_suite` |
| OP-14 | §7.5 | ops | `test_loop_pause.py::TestPauseResume::test_pause_twice_is_safe_and_keeps_the_first_time` |
| OP-15 | §7.5 | ops | `test_loop_pause.py::Messages::test_a_failed_upgrade_says_the_pause_stays_as_it_was`, `::test_status_is_6_when_the_crontab_cannot_be_read` |
| OP-16 | §7.5 | ops | `test_ops.py::Paths::test_run_directly_it_ignores_the_current_directory`; `test_report.py::Report::test_the_report_ignores_the_current_directory` |
| OB-6 | §7.3 | observers | `test_task.py::Locking::test_a_done_during_triage_is_not_lost` |
| OB-7 | §7.3 triage | observers | `test_triage.py::Answered::test_a_maintainer_comment_is_answered_in_its_conversation_only` |
| OB-8 | §7.3 record | observers | `test_work.py::Record::test_an_earlier_report_of_the_visit_is_never_overwritten` |
| OB-9 | §7.3 adopt | observers | `test_adopt.py::Inputs::test_a_gitfacts_timeout_is_6`, `test_adopt.py::Gitfacts::test_a_git_call_that_times_out_is_6` |
| OB-10 | §7.3 select | observers | `test_select.py::Write::test_an_issue_whose_issue_item_was_closed_is_not_offered` |
| OB-11 | §1.7 | observers | `test_adopt.py::Work::test_a_fix_branch_without_a_pr_is_a_claimed_item_parked_for_a_human`, `test_work.py::Migrate::test_todays_twelve_slot_files` |
| OB-12 | §7.3 take | observers | `test_task.py::Round::test_take_without_a_measured_head_is_1` |
| OB-13 | §7.3 adopt | observers | `test_adopt.py::Gitfacts::test_adopt_runs_the_real_gitfacts_outside_the_lock` |
| OB-14 | §1.7, §9 | observers | `test_work.py::Migrate::test_todays_twelve_slot_files` (it asserts `pr_known_since`) |
| NR-1 | §1.3, §1.4, §7.3 take | observers, engine | `test_task.py::Round::test_take_refuses_when_the_fork_moved_since_the_decision` |
| NR-2 | §3.1 `signal`, §6.11 | tech-lead, ops | `test_lease.py::Legacy::test_a_v1_legacy_lease_counts_against_slots_and_is_skipped_by_signal`; `test_work.py::Migrate::test_a_live_v1_slot_becomes_a_held_v1_legacy_lease`; `test_integration_contracts.py::C2::test_signal_is_never_0_when_a_targeted_slot_is_unreadable_or_a_signal_is_refused` |
| NR-3 | = REG-3 (§3.2 `human_parked`, §6.10) | engine, runner, tech-lead | `test_workflow.py::Stall::test_a_capacity_wait_wakes_by_itself_when_the_slot_frees`, `::test_one_free_manual_slot_wakes_one_capacity_wait`; `test_rules.py::HumanPark::test_the_machine_wakes` |
| NR-4 | §1.8, §7.3 vouch | observers | `test_work.py::Humans::test_vouch_refuses_while_a_round_is_open_and_a_move_to_waiting_abandons_it` |
| NR-5 | §5.4, §6.1 lanes | engine | `test_workflow.py::Lanes::test_an_answered_ask_is_never_stepped_over_by_the_heavy_lane` |
| NR-6 | §1.5, §5.7 | tech-lead, engine | `test_state.py::TestVersions::test_a_malformed_issues_field_never_crashes_the_version`; `test_workflow.py::View::test_every_field_the_view_computes_on_is_shape_checked` |
| NR-7, NR-8 | §5.9 check 17 | engine | `test_workflow.py::Validate::test_the_node_contract` (`inicia_ronda` only on take; all 41 edges pinned as §4.4 writes them) |
| NR-9 | §3.2 `result_refusal`, §6.7, §7.3 record | tech-lead, runner, observers | `test_rules.py::Refusal::test_a_human_dismissal_in_the_queue_counts_as_decided`, `::test_a_round_task_the_item_no_longer_holds_counts_as_decided`; `test_runner.py::Consume::test_a_fix_whose_other_tasks_a_human_dismissed_is_accepted`; `test_work.py::Record::test_a_round_task_a_human_dismissed_counts_as_decided` |
| NR-10 | §7.2 dispatch | agents | `test_dispatch.py::Stream::test_a_bad_request_is_the_agents_own` |
| NR-11 | = REG-1 (§6.7) | runner | `test_runner.py::Consume::test_an_unparsable_result_gets_one_question_until_it_parses_or_goes`, `::test_a_result_that_does_not_parse_stays_pending` |
| NR-12 | §7.3 record | observers | `test_work.py::Record::test_a_record_for_a_step_the_loop_is_not_waiting_for_is_refused` |
| NR-13 | §7.3 vouch | observers | `test_work.py::Humans::test_vouch_without_a_branch_is_refused_not_unreadable` |
| NR-14 | §3.1 `thaw`, §6.11, §7.5 | tech-lead, ops | `test_lease.py::Thaw::test_the_frozen_time_ends_at_the_cont`; `test_loop_pause.py::ResumeOrder::test_resume_thaws_until_its_first_cont`, `::test_a_retried_resume_thaws_until_the_first_cont`, `::test_a_soft_resume_records_no_cont_at` |
| NR-15 | §3.1 `pause_mode`, §6.11 | tech-lead, ops | `test_lease.py::Paused::test_pause_mode_names_the_mode_for_agent_run`, `::test_the_pause_marker_freezes_the_reaper_only_in_freeze_or_stop` (kept: unreadable = freeze); `test_loop_pause.py::ResumeOrder::test_an_unreadable_marker_is_thawed_on_the_safe_side` |
| NR-16 | §7.5 report.sh | ops | `test_report.py::Report::test_a_legacy_task_a_human_took_is_still_listed_with_its_status` |
| NR-17 | §7.5 report.sh | ops | `test_report.py::Report::test_without_a_graph_in_orch_dir_the_repos_own_gives_the_rest_nodes` |
| NR-18 | §6.11, §7.5 | ops | `test_loop_pause.py::ResumeOrder::test_an_emergency_stop_does_not_wait_for_a_held_pause_lock`, `::test_a_freeze_still_waits_for_the_pause_lock` |
| NR-19 | §5.7 | engine | `test_workflow.py::View::test_an_engine_error_is_reported_as_one_not_as_a_malformed_record` |
| NR-20 | §4.2 (52) | engine | `test_workflow.py::Preconditions::test_a_failed_fork_read_waits_for_the_next_one` |
| NR-21, NR-22 | §6.6, §7.2 | agents | `test_agent_run.py::Fencing::test_a_term_held_after_an_implement_finishes_the_fork_read`, `test_agent_run.py::Process::test_a_term_after_the_dispatch_keeps_the_done_result`, `::test_a_held_term_never_outlasts_the_reapers_grace` |
| NR-23 | §9, §6.11, §7.2 | tech-lead | this matrix: every reference resolves to a test that exists (checked by script, 2026-12-02) |
| signal 54 (the rulings on the M-1 residue and I8) | §1.3 `round.fix_head`/`fix_tree`, `fix_in_worktree`, §1.4, §4.2 (54), §4.3 rebase, §6.7, §7.3 measure/record | engine, observers, runner, qa-integration | `test_workflow.py::Preconditions::test_publish_update_needs_the_accepted_fix_in_the_worktree`, `::test_a_rebase_never_launders_a_dropped_fix`; `test_work.py::Measure::test_fix_in_worktree_says_whether_the_rounds_fix_is_still_in_the_worktree`, `::test_a_squash_keeps_the_fix_in_the_worktree`, `::test_a_squash_then_a_crash_before_the_push_keeps_the_fix`, `::test_a_reset_to_the_rounds_starting_tree_drops_the_fix`, `::test_a_fix_in_worktree_measured_for_another_fix_head_is_not_applied`; `test_work.py::Record::test_an_accepted_manual_fix_records_the_rounds_fix_head`, `::test_an_accepted_rebase_moves_the_rounds_fix_and_keeps_it_in_the_worktree`, `::test_a_rebase_started_without_the_fix_moves_nothing_and_the_fix_reads_false`; `test_runner.py::Consume::test_an_accepted_fix_records_the_rounds_fix_head_and_fix_tree`; `test_integration_fake_world.py::Scenarios::test_a_reset_to_the_rounds_start_after_an_accepted_fix_escalates_once`, `::test_a_squash_after_an_accepted_fix_never_escalates`, `::test_a_publication_that_squashed_and_crashed_before_its_push_never_escalates`, `::test_an_accepted_rebase_inside_a_round_moves_its_accepted_fix` |
| QA-I-11, QA-I-12 | §1.3 `round.fix_head`, §1.4, §4.2 (54), §7.3 record | observers, qa-integration | `test_work.py::Record::test_a_rebase_of_a_head_that_dropped_the_fix_never_moves_it`, `::test_a_measure_that_read_false_does_not_decide_the_rebase_its_content_does`; `test_integration_fake_world.py::Scenarios::test_a_rebase_of_a_head_that_dropped_the_fix_never_moves_the_accepted_fix`, `::test_a_rebase_recorded_after_a_measure_still_moves_the_accepted_fix` |
| a stray manual result | §6.7 | runner | `test_runner.py::Consume::test_a_manual_result_the_loop_did_not_ask_for_is_archived_as_stray` |
| M-1 residue | §3.2 `published_for_round`, §4.2 (50) | tech-lead | `test_rules.py::PublishedForRound::test_a_fixed_round_published_with_its_starting_tree_published_nothing` (the runner's "exit 0 without progress" then escalates publish-update, §6.4) |
| REG-1 | §6.10 | runner | `test_runner.py::Consume::test_an_unparsable_result_gets_one_question_until_it_parses_or_goes` |
| REG-2 | §6.10 | runner | `test_runner.py::Records::test_the_record_question_closes_once_the_record_reads_fine`, `test_runner.py::Closing::test_a_record_that_does_not_parse_is_named_in_a_question`, `::test_a_torn_slot_is_named_in_a_question_until_it_is_repaired` |
| REG-4 | §6.9, §6.10, §7.3 resume/move | runner, observers | `test_runner.py::Manual::test_a_claim_task_is_never_withdrawn_mid_claim`; `test_work.py::Humans::test_move_and_resume_leave_a_taken_manual_task_open` |
| withdrawal and a human park (v2.3 final) | §6.9 | runner | `test_runner.py::Manual::test_a_withdrawal_never_clears_a_humans_park`, `::test_a_taken_task_is_never_withdrawn` |
| REG-3 | §3.2 `human_parked`, §5.4, §6.2, §6.10 | tech-lead, engine, runner | `test_rules.py::HumanPark::test_the_machine_wakes`, `::test_everything_else_is_a_human_park`, `::test_not_parked_is_no_park` |
| QA-I-60 | §1.5 snapshot version | tech-lead | `test_state.py::TestVersions::test_a_snapshot_read_again_within_its_second_is_a_new_version`; `test_integration_fix_round.py::FixRound::test_a_snapshot_read_again_within_its_second_is_triaged_again` (its marker removed) |
| QA-I-41 | §2 `transaction(lock_wait_s)`, §3.1 `thaw`, §6.11, §7.5 | tech-lead, ops | `test_state.py::TestTransaction::test_a_bounded_wait_for_the_lock_gives_up_with_6`; `test_lease.py::Thaw::test_thaw_gives_up_on_a_held_state_lock_after_its_wait`; `test_integration_crash.py::Freeze::test_a_group_frozen_inside_a_state_transaction_can_still_be_resumed` (passing: QA's stub holder now ends its transaction once continued, and the marker is gone) |

The test **function** name is the contract (Minor 1): `tests/test_state.py` names its classes
`Test<Name>` (`TestUpdate`, `TestErrors`, …), and a traceability check matches `file::Class::name`
exactly against the rows above.

---

## 10. Test plan

### 10.1 Unit suites (every owner, TDD)

- The failing test first, for every finding; for an **[R]** finding the owner runs it against the
  v1 code before the fix and says so in the report.
- Isolation: `ORCH_DIR` = a `TemporaryDirectory` (asserted in `setUp`, as `test_state.py` does);
  `GH_BIN` = a stub **outside** the PATH that logs its argv and answers from a JSON table; git =
  synthetic repos under the temp dir with a bare `origin` (upstream) and a bare `fork`;
  `AGENT_BIN` = a stub that prints a JSON event stream; cargo/build.py = stub executables in a temp
  `PATH` directory; processes = only ones the test spawned (`sleep`, `python3 -c`), with
  `start_new_session=True` where groups matter; identities = monkeypatched `lease.proc_start`,
  `lease.proc_pgid`, `lease.boot_id`; the clock = `now=` parameters, never `time.sleep` beyond a
  few hundred ms.
- Every new CLI: `--help` exits 0, a usage error exits 2, an unreadable state exits 6.

### 10.2 The fake world (qa-integration, `tests/test_integration_fake_world.py`; stdlib only)

- **World**: 2–6 PRs of ours with branches and heads (strings, no git), a fake clock, one
  `random.Random(seed)`; the real `state.py`, `lease.py`, `rules.py`, `workflow.py` and
  `runner.tick` with an injected `executor` and `spawner`. The executor implements every node's
  contract by writing exactly its `escribe` fields (§4.3) through `state.py` and returning its exit
  code; the spawner creates a fake lease holder whose result appears after k ticks.
- **Events** per tick, drawn from the seed: a new CodeRabbit finding; a finding or an issue body
  edited; the maintainer merges or closes a PR; GitHub down for k ticks (every `recursos.github`
  node exits 6); an agent that finishes DONE with a commit, DONE without one, BLOCKED, with a
  provider error, crashes without a result, or hangs without heartbeats; a reboot (`boot_id`
  changes); a pid reuse (`proc_start` changes); pause/resume (soft and freeze); a gate
  green/red/unknown. **v2.1 (M17)** adds the events that broke the lane in the review: the runner
  killed between a child's exit and its advance (B1); an agent finishing during a long tick (B5);
  `work.py record` after a tick re-measured the head (B2); a human answer that falsifies the edge
  that asked (E2/E4, B1); a dirty tree — an untracked leftover, a moved canary (`dirty_after`) —
  (B7, M13); an external commit in the worktree and an external push to the fork (B3, B7); a
  `checkout -b` in the worktree (M11); `mergeable: null` (B4); a human park while an agent runs
  (M6); an unknown policy value (B7); a merge mid-round (M16).
- **Invariants** after every tick: I1–I8 of §0, plus: attempts never exceed `reintentos_max + 1`
  without a park; no `publica` node ran while paused; at most one **open** manual task per `(node,
  subject, visit)`, and no two queue rows share an id (B2, M8); a closed item never moves and none
  of its results is applied (M16); `W:visit` only increases; a recorded outcome is never stranded
  (`W:next` set with its `hecho_si` True ⇒ the next decision for the item is its advance, B1); a
  push to the fork always names `fork_expect` (B3); every `decide` line names a reason when its
  node is null.
- **Liveness**: once the events stop, within 40 ticks every item is `waiting` or closed, or parked
  with an **open** question/manual task that names it (B7: a stall always ends in a question, never
  in silence).
- 40 seeds × 150 ticks in under 60 s; a failure prints the seed and its event log so it replays.

### 10.3 Crash, reboot, pid reuse (`tests/test_integration_crash.py`)

`kill -9` of a real wrapper running a stub agent → reaped `pid-gone`, an attempt, the slot free;
`boot_id` changed → `reboot`, no attempt; a lease naming a live unrelated process (the test's own
`sleep`) with a wrong start time → `refused`, never signalled; `pause --freeze` of a stub agent's
group → every process of the group stopped, then `resume` continues them and `thaw` prevents a
no-heartbeat reap; a resume retried after a failed CONT extends the deadlines once (N18); the
crash windows of `publish.py` (between `commit-tree` and `update-ref`, after the squash and after
the push, in `--update` and in create mode; after `gh pr create`, in create/`--first` mode) on a
synthetic repo + bare fork + gh stub → the re-run exits 0 with no second push and no second PR —
**every `--update` run passes `--expect-remote`** (the sha the test vouches for: without it
publish exits 2, B3); a `state.transaction` killed between the journal and the apply → the next
writer replays it and the state is whole; the runner killed between a child's exit and its
advance (B1) → the next tick advances through `W:next` without running the node again.

### 10.4 The fix round end to end (`tests/test_integration_fix_round.py`)

A synthetic upstream/fork/worktree, a gh stub serving one open PR of ours with one inline
CodeRabbit finding, a snapshot built from it, stub `cargo`/`build.py`. Observe tick → work ticks:
take, brief, fix (manual: the test commits in the worktree and runs `work.py record … --task
<id>=fixed`; **a work tick runs between the commit and the record**, B2: the record must still be
accepted, because progress is measured from `round.from_head`, not from the re-measured `W:head`),
gate, gate-e2e (a heavy tick: the default `before-publish` gates every push the maintainer sees),
publish-update (pushes to the bare fork with `--expect-remote` = `W:fork_expect`, which take
checked equals the round's starting fork head, NR-1), reply (the
stub logs the POST with the marker), done → `waiting`. A second variant pushes an external commit
to the bare fork mid-round: publish-update exits 6 and nothing is overwritten (B3,
`test_an_external_push_mid_round_stops_publication`). Asserts: the fork head is one commit on the merge-base with the gated
tree; the task is `done` with `done_sha`; the reply carries the marker and is `in_reply_to` the
finding; triage on the next snapshot (which includes the reply) does not re-queue it; one `decide`
line per action. The same test with `MODEL_FIX` set and the stub agent covers the automatic path.

### 10.5 Regressions (`tests/test_regressions_v1.py`)

For each [R] finding (F01, F03, F10, F11, F12, F13, F14, F15, F17, F18, F23, F30, F32) the v1 file
and the v1 siblings it imports are extracted with `git show c6ce49f:<path>` (read-only git) into a
temp `bin/`; the scenario runs against v1 and asserts the defect, then against v2 and asserts the
required behaviour. Without git the v1 half is skipped (never failed); the v2 half always runs.
`tests/test_regressions_docs.py` checks F75 (the plan's test count equals
`unittest.TestLoader().discover("tests").countTestCases()`).

### 10.6 Contract tests (`tests/test_integration_contracts.py`)

For every node of the real `workflow.json`: `workflow.py --validate` passes (this needs every
owner's script, so it is an integration test); its rendered `args` are accepted by the script
(every flag appears in the script's `--help`); `brief.py`'s recorded inputs equal the engine's
`rules.brief_inputs`; an `agent_run.py` result and a `work.py record` result have the §1.3 keys;
`triage.py` reads a `reply.py` body as an answer (C19).

### 10.7 Running

Each owner: `bash bin/test-all.sh <suite>`; at the end the whole suite once (`bash bin/test-all.sh`),
failures outside one's files reported, not fixed. Target: the whole suite under 3 minutes.

---

## 11. Deviations from the register, new findings, open questions

### 11.1 Where this spec departs from the register's "required behaviour" (and why)

| id | finding | the register says | this spec | why |
|---|---|---|---|---|
| D-a | F39 | `--target-dir` from the lease | from the lease for agents (`targets/slot-<n>`), per lane for scripts (`targets/lane-<lane>`) | a gate is not an agent: giving it a lease would make it count against SLOTS, which F48 forbids |
| D-b | F44 | an on-disk queue for the e2e lane | the queue is derived: items whose next node is `gate-e2e`, FIFO by `node_since` | one source of truth; a queue file would be a second state to reconcile after every crash |
| D-c | F13, F20 | select writes the pick, the consumer clears it | select picks only NEW issues; PR items take their own tasks (`take`); the selection is *consumed* (kept for audit), not cleared | the fix-round lane is per item (level-triggered: an item with new tasks moves); a global pick of one task serialises PRs for nothing |
| D-d | F37 (contracts §7.3) | a verdict per (item, sha) | per (item, **tree**), sha recorded | the squash keeps the tree (F05/F06 prove it); keying by sha re-gates — and re-runs a 15-minute e2e — after every crash between squash and push |
| D-e | D2 | manual while the provider cools down | manual after `PROVIDER_MANUAL_AFTER` (3) consecutive provider failures, and such tasks are withdrawn when the provider recovers | a 60-second 429 must not hand a fix to a human; a quota error repeats and still goes manual |
| D-f | F15 | while paused only observa nodes and the reaper | the same, and no manual task is created while paused | a manual task asks a human for new work |
| D-g | ownership | (map given) | + `bin/rules.py`/`tests/test_rules.py` (tech lead), `bin/snapshot.py`/`tests/test_snapshot.py` (observers, one field), `.gitignore` (ops) | shared rules in one place; F45 needs one snapshot field; generated briefs must not pollute `git status` |
| D-h | F20 | `take → fix → gate → …` | `take → brief → fix → gate → …` | the fix agent needs its brief, and F41/F42 apply to a finding's body as much as to an issue's |
| D-i | manual mode | one manual task per (node, subject, sha) | per (node, subject, sha, **visit**), plus `-r<k>` when a closed task holds that id (B2) | a second visit with the same sha (an answer brought the item back to `fix`) is a new step, not a duplicate |
| D-j | F48 (M3) | only agent leases count against SLOTS | the same, and the open manual tasks of agent nodes are bounded apart, by `MANUAL_SLOTS` (1) | a human implementing a new issue for days must not starve every automatic fix round; one human still gets one manual agent task at a time |
| D-k | Q3 (B6) | all new CodeRabbit tasks of a PR at once | all new, **non-legacy** CodeRabbit tasks, at most `ROUND_TASKS_MAX` | the orchestrator's decision (a): what v1 left behind (≈49 findings today, v1-queued ones included) is for a human until promoted |

No finding is wrong on the facts: all 60 were checked against the code at `c6ce49f` (line numbers
included) and the state on disk (e.g. F17: 9/9 of our PRs `behind` 6–14 in `prs.json` while no slot
has a `behind` field; F49: 18/18 issues `reads: free`, 12 of them `taken`; F75: the suite runs 255
tests in 13 suites). Nuances: F19's "always true" holds because 9 of our PRs are open; F22's
collision disappears with the wave job (D-c), the flock is added anyway.

### 11.2 New findings (not in the register), closed by this spec

| id | where | defect | evidence | closed by |
|---|---|---|---|---|
| N1 | `bin/select.py:113`, `bin/gate.py:256-274` | the room uses `budget.packed`, the packed size of whichever **branch** was gated last (62 399 for `193a30a`), as the base, and reserves nothing for the others | `state/budget.json` holds a branch sha | F71's `base_tip` + reservations |
| N2 | `bin/state.py:85,102` | `read()` of an unreadable file raises `SystemExit(<str>)` → exit **1**, not 6; an unknown name exits 1, not 2 | `SystemExit("…")` exits 1 | `StateError`/`StateUsage` (§2) |
| N3 | `bin/orch_state.py:107`, `bin/state.py:113` | `merge()` runs unlocked from readers and can write a `state.json` older than a concurrent locked write | `merge` takes no lock | `merge()` takes the lock |
| N4 | `bin/state.py:50-62` | `os.replace` without an fsync of the directory: a crash can lose the rename | no `fsync(dirfd)` | §2 commit step (b) |
| N5 | `bin/gate.py:227` | the manifest delta is measured against the base **tip**, not the merge-base: a branch behind its base shows upstream's bytes as its own | `check_budget(run, wt, base, cap)` gets `base`, not `diff_base` | §7.1 gate step 4 |
| N6 | `bin/triage.py:35,524` vs `bin/snapshot.py:50`, `bin/workflow.py:221` | one variable `SNAPSHOT_MAX_AGE_MIN`, two defaults (60 in triage, 15 elsewhere) | the three constants | `TRIAGE_MAX_AGE_MIN` |
| N7 | `bin/preflight.sh:28` | requires Python 3.10 while D5 says 3.9 (the code uses `from __future__ import annotations`) | the version test | §7.5 |
| N8 | `bin/install_crontab.sh:163` | a job runs only if its script is **executable**: `loop_pause.sh` and `install_crontab.sh` are `-rw-rw----` today, so a wrapper committed without its mode bit would never run, silently | `[ -x … ] && bash …` | `[ -f … ]` (§7.5) |
| N9 | `bin/test-all.sh:15` | one `mktemp -d` per suite, never removed | no cleanup | §7.5 |
| N10 | `bin/gitfacts.py:198` | the base ref hardcodes the remote `origin/` (contracts §2: every value from a variable) | `"origin/" + DEFAULT_BASE` | `UPSTREAM_REMOTE` |
| N11 | `bin/triage.py:36-37` | `OURS`/`MAINTAINER` hardcoded (the F07 class) | the constants | from `FORK_REPO`/`UPSTREAM_REPO` |
| N12 | `bin/publish.py:179` | without `--message` the squash takes the **newest** commit's subject: an automated fix round would rename the PR's commit after its last fix | `git log -1 --format=%s` | the oldest subject of `M..HEAD` (§7.1 S11) |
| N13 | `bin/publish.py:248` | `--title` is required even for `--update`, where it is unused: a fix-round push has to invent one | `required=True` | §7.1: create/`--first`/`--ready` only |
| N14 | `bin/publish.py` (v1 `ls-remote --heads fork <branch>`) | `ls-remote` matches a **suffix**: `refs/heads/x/<branch>` answers for `<branch>` (found by publish-gate) | git's pattern rule | the exact ref `refs/heads/<branch>` (§7.1 S8, agent_run, adopt) |
| N15 | `bin/publish.py` v1 `--expect-remote` | an abbreviated sha never matched the 40-hex `ls-remote` value: every abbreviated expectation was "another writer" (found by publish-gate) | string equality | a 7–40 hex prefix match (§7.1 S10) |
| N16 | `bin/gate.py` v1 `--only` | `--only <unknown>` ran no check and reported green (found by publish-gate) | no check, no red | exit 2 (§7.1 gate) |
| N17 | `bin/state.py` v2 `list_names` (foundation) | an unreadable `state/slots` raised `PermissionError`: `lease.py list/signal/thaw` exited 1 with a traceback (found by ops) | `iterdir()` unguarded | every reader turns `OSError` into `StateError` (6) (§2, §3.1) |
| N18 | `bin/lease.py` v2 `thaw` (foundation) | cumulative: a resume retried after a failed CONT extended the deadlines twice (found by ops) | `deadline += now − since` each call | `SL:thaw = {since, at}`: idempotent per pause (§3.1) |

### 11.3 Questions, as decided by the orchestrator (2026-12-01)

| # | question | decision (applied in this spec) |
|---|---|---|
| Q1 | What does `E2E_GATE=before-publish` gate? | **every push the maintainer sees**: before the first ready publication and before every `publish --update` of a non-draft PR (fix rounds included); `every-push` also gates pushes to a draft PR; `geometry-only` gates only a diff that touches `E2E_GEOMETRY_PATHS`; an unknown value is unknown (None). No `config.env` change (§3.2 `e2e_required`, signal 47, §7.6) |
| Q2 | Do maintainer comments (`mt-*` tasks) enter fix rounds? | **no**: they stay for a human (listed by `task.py` as today); the runner never takes them and never replies to the maintainer; only CodeRabbit findings enter automatic rounds (`TASK_KINDS_FOR_ROUNDS = ("coderabbit",)`) |
| Q3 | One task per round, or all at once? | **all new CodeRabbit tasks of the PR at once**, bounded by `ROUND_TASKS_MAX` = 8 (one push, one gate, one e2e, one re-review); narrowed by B6 (decision a): **non-legacy** ones only (D-k) |

### 11.4 Contract amendments the tech lead folds in at the end

**Done in the docs pass of v2.3 (2026-12-01):** `docs/contracts.md` is the short normative v2
version; `docs/plan.md` has the milestone status, lanes instead of the wave, and the real test
count (F75 passes); `docs/known-limits.md` has the v2 limits; `README.md` has the lanes and the
human verbs; `reports/loop-v2-report.md` has the closed register and the activation runbook. What
follows is the list as it was planned.

`docs/contracts.md` §1 (layout: `state/work/`, `results/`, `archive/`, the new concepts, the locks
of §6.1, `targets/lane-*`), §2 and §3 (the variables of §7.6, `MODEL_FIX`, `E2E_GEOMETRY_PATHS`, and the meaning
of each `E2E_GATE` value as decided in Q1: `before-publish` = every push the maintainer sees, fix
rounds included; `every-push` = also pushes to a draft; `geometry-only` = only a diff touching
`E2E_GEOMETRY_PATHS`; anything else unknown), §5 (queue: maintainer tasks are for a human only,
Q2), §4 (unchanged), §5 (the schemas of §1.3; slots are leases), §6 (the
`in_reply_to_id` amendment), §7.2 (the REST lookup), §7.3 (a verdict per tree), §8 (the 14-day
rule is `draft_idle`), §10 (graph v2). `docs/plan.md`: the milestones v2 closes, the real test
count (F75), and line 45, which still describes the wave (ops note 3). `docs/known-limits.md`:
pidfd fallback, the manual lanes of D3 (the M13 limit — an untracked file the product does not
ignore makes every gate unknown — is already written). `README.md`: the lanes, `work.py`, the flow
of §4.4, `task.py promote` and the legacy tasks.

### 11.5 v2.1: the QA review, the ops notes and publish-gate's phase A

**Applied** — every BLOCKER and MAJOR, none rejected or deferred:

| item | where | in one line |
|---|---|---|
| B1 | §1.3, §5.4, §6.2–§6.9 | `W:next = {node, edge, run_visit, at}` before a run/spawn/manual task; the first rule of decide advances it when its `hecho_si` holds; `W:parked.node` for wakes; consume and its advance are one transaction |
| B2 | §3.2, §6.7, §6.9, §7.3 | one `rules.result_refusal(node, result, item)`, against the round's starting head (or `W:manual[node].sha`); a refused manual result keeps its task open, no attempt; `-r<k>` manual ids |
| B3 | §1.3, §5.5, §7.1, §7.3 | `fork_expect` (adopt while null, publish after a push; v2.3: `work.py vouch`, and no longer the waiting→rebase advance, C-1, nor take, NR-1) and `round.from_fork`; `{fork_expect}`; `--update` requires `--expect-remote` (2); signal 52 `fork_expect_known` |
| B4 | §4.2 (17, 44), §5.9 | `rebase_required = AND3(behind_base, OR3(NOT3(pr_published), pr_conflicts))`, `pr_conflicts` False without a PR; check 16 (every cycle is bounded) |
| B5 | §4.1, §5.4, §6.2 | an unconsumed result makes its item busy; the work lane consumes before every View |
| B6 | §1.3, §3.2, §7.3 | the walkthrough is no finding; `legacy` (created ≤ `M:triage.legacy_before`, v1-queued tasks included), never taken, `task.py promote`, `list --legacy`, report.sh; take waits for `triage_current` |
| B7 | §3.2, §5.4, §6.2, §6.7 | `HUMAN_ONLY` preconditions and "no edge holds" escalate once per visit after `STALL_AFTER_S`; a dirty DONE escalates at once; `rules.policy_problems` raises one policy question |
| M1 | §4.4 | E20b `gate→gate si fast_stale`, E25b `gate-e2e→gate si_no [fast_current]` |
| M2 | §4.2 (2), §6.2 | no budget stop in the observe lane; `snapshot_fresh` < `60·MAX − 60` |
| M3 | §0, §4.2 (22), §5.4 | manual tasks count against `MANUAL_SLOTS`, never `SLOTS`; take needs `round_capacity` (D-j) |
| M4 | §1.3, §5.4, §7.3 | `rounds_base`; resume grants `ROUNDS_MAX` more rounds |
| M5 | §4.2 (37, 38) | `ask_result` (pending) and `question_answered` (current) name this visit's ask record |
| M6 | §5.4, §6.2 | the advance clears `parked` only for `wake_on` ∈ {result, answer, cooldown} |
| M7 | §3.2, §5.4, §6.9 | one `provider_cooling`; withdrawal by `provider_withdrawable` (+`BACKOFF_BASE_S`); unique manual ids; `auto_withdraw` dropped |
| M8 | §1.3, §6.9, §6.10, §7.3 | question ids `-n<n>`; resume closes the questions; the claim closes its task (`man-claim-issue-<N>-none-v0`) |
| M9 | §1.3, §7.2, §7.4 | task `source` ∈ {inline, review, conversation}; reply and brief route by `rules.task_source` |
| M10 | §7.4 | reply re-reads with `--paginate` and matches (task id, published sha) |
| M11 | §4.2 (12), §7.1, §7.3 | `W:on_branch`; publish S2 and gate check the branch; `worktree_present` needs it |
| M12 | §7.1 S11 | `commit-tree` + `update-ref` compare-and-swap, no reset |
| M13 | §3.2, §7.1–§7.3 | `rules.DIRTY_ARGV` everywhere; a dirty gate is unknown, never red; e2e: tracked → red, untracked only → unknown |
| M14 | §4.3 claim, §7.3 | `work.py claim --check` before the draft PR; `--pr P` excluded from both checks |
| M15 | §2 (7), §6.2, §6.7, §7.3 | nothing slow under the state lock, enforced by an audit hook; `work.measure` + `work.apply_measure` |
| M16 | §6.7, §7.3, §7.4 | one `work.close_item`; a closed item's result is archived, never applied |
| M17 | §10 | the missing fake-world events, the crash and fix-round variants |

**Minor items**: all 30 applied (Minor 2: N13 defined; Minor 12 with O1). **Cuts**: O1 and O2
applied. **O3 withdrawn**: publish-gate's phase A implemented and tested `--update --ready` with
the same checks as `--first`'s draft path, so removing it would cost a change for nothing; no node
renders it and it stays a human alias. **O4 rejected**: the orchestrator's decision (d) chose M7's
fix — one cooling rule, withdrawal only once the provider settled, unique ids — over removing the
manual-while-cooling path, and D-e (a quota error repeats, so a human should get the work rather
than wait for `escalar_tras`) still holds.

**The ops notes**: (1) §6.1 says that a held cron lock makes `flock -n` exit 1 at once (cron
ignores the code); (2) the literal `manual` in any `MODEL_*` forces that agent node manual
(`rules.agent_model`, `rules.policy_from_env` keeps it; test `test_rules.py::ManualModel`); (3)
`docs/plan.md:45` still mentions the wave: fixed in the final docs pass (§11.4). Ops' phase B
findings: an unreadable `state/slots` made `lease.py` exit 1 with a traceback (N17: every reader
now raises `StateError`, 6); `lease.thaw` was cumulative (N18: idempotent per pause); the resume
order of §6.11 is ops' implementation.

**publish-gate's phase A** (accepted by the orchestrator, folded into §7.1): no reset or read-tree
after the compare-and-swap (a kill between `commit-tree` and `update-ref` re-squashes,
`resumed: null`); S12 pushes the verified sha; `F == HEAD` alone is not "already pushed"; without
`--expect-remote` the lease is F only when the worktree accounts for F; the behind refusal of
`--first`/`--update --ready` comes after the lookup; a PR of ours into another base is 6; the body
read-back is compared modulo line endings and outer whitespace; `resumed` gains `created` and
`readied`; the usage checks of §7.1; gate's `--base` must be `<remote>/<branch>`; `FETCH_LOCK`
waits at most `FETCH_TIMEOUT_S`; N14–N16. In the converged case S14 records the fork's commit as
`published.sha`, `fork_head` and `fork_expect`.

**One change against code already written** (the orchestrator's B6 ruling, being added by
observers): the first v2 triage marks every v1 `new` CodeRabbit task legacy — today's 15 were
queued by v1 and are part of B6's flood; observers' phase A wrote `legacy` at creation only.

### 11.6 v2.2: QA's code review (round 1), the orchestrator's rulings, the owners' deviations

**Foundation, implemented test-first** (each test failed on the code it fixes; FD-6 is a test gap:
its test fails against the mutant without the re-check):
- **FD-1:** the artifact never fails a commit or a replay (§2, items 2 and 5). One corrupt concept
  is merged as `{"unreadable": true}` and reported once; writers, the journal and readers go on;
  `merge()` (`orch_state.py`) stays strict. *Why not QA's "raise before mutating"*: refusing every
  commit on one hand-edited file would stop heartbeats, the reaper and consume — and once the file
  was fixed, reap every agent as silent. A transaction that reads the corrupt concept still
  applies nothing.
- **FD-2:** `rules.result_refusal` refuses a DONE whose head or dirtiness was not measured.
- **FD-3:** a nested `state.transaction()` is a savepoint. The runner may catch
  `work.Refused`/`work.CouldNotCheck` only around `with state.transaction() as sp:` (§2, item 10;
  §6.7).
- **OP-4/FD-4:** `lease.py signal` exits 6 for an unreadable slot, 1 for a refused signal, after
  signalling every readable lease.
- **FD-5:** `thaw` also moves a draining slot's `draining_since`.
- **FD-6:** the pidfd re-check has its test.
- **FD-7:** `time.sleep` is guarded on Python 3.9/3.10 too.
- **AG-6:** a pause marker removed mid-read is no pause.
- **OP-8:** `lease.signal(…, orphans_started_before=lease.orphan_bound(slot))` reaches the members
  left of a group whose leader died; the CLI uses it, and the reaper uses it with SIGKILL for a
  pid-gone lease.
- **OP-17:** `rotate-history --max-mb` refuses nan, inf and ≤ 0 (exit 2).
- **Observers' replay hazard** (v2.1 late): a replayed move moves only the bytes it was journaled
  with.
- **Observers' requests:** `lease.signal` never signals a `v1-legacy` lease (v2.2 said
  `refused:v1-legacy`, exit 1; QA's verification, NR-2, the orchestrator's ruling: it is
  `skipped:v1-legacy`, exit 0 — reported, never a refusal, or every resume exits 1 while a v1
  process lives); the report-naming rule is `rules.report_path`, one copy for agent_run.py and
  work.py.
- **Publish-gate's request:** `rules.HEAVY_LOCK`.

**The orchestrator's rulings, folded in:**
- **PG-1:** an accepted `implement` result whose measured `fork_head == head` sets `W:fork_expect`
  — the runner's consume (§6.7) and `work.py record` (§7.3).
- **OB-3/OB-5:** `claim --pr P` takes over the open item that already holds P, and never creates a
  second one; two open items for P is exit 6 (§7.3).
- **Round-2 note 8:** `publish --first` converging onto a ready PR whose body differs exits 1, with
  no PATCH (§7.1 S7').
- **Round-2 note 6:** a legacy-live v1 slot is held as a `v1-legacy` lease that counts against
  SLOTS (§1.3, §1.7, §3.1, §6.8).
- **AG-3:** `agent-error` joins `error_kind`; provider-like failures are `provider` (§1.3, §7.2).
- **OB-2/C19:** reply.py quotes the first non-markup line, and triage accepts a quote only when it
  matches exactly one finding (§7.3, §7.4, C19).
- **Round-2 note 7:** agent_run's exit-2 holder-mismatch result escalates at once (§6.7, C9).

**Contract fixes beyond the rulings** (they close round-2 notes and review items whose owners
need one rule):
- **Note 5:** `work.py resume` clears `stall_visit` and sets `stall_from`, and the stall clock
  restarts there (§1.3, §5.4, §7.3).
- **Notes 2 and 3:** the agent log is opened with O_APPEND and spawned with `close_fds` (§6.6).
- **Note 4 / OP-8:** the reaper ends a dead wrapper's orphans before release (§6.8).
- **OB-1:** record re-checks inside its transaction.
- **OB-4:** move refuses an item with an unconsumed result.
- **AG-1:** a TERM after dispatch returned waits for the result to commit.
- **AG-7:** a dismissed task needs no body in the brief.

**Owners' deviations since v2.1, accepted and folded in:**
- **publish-gate, phase B (§7.1):** the `--item` preflight, the partial record, the gate budget
  and verdict rules, the gate_e2e additions, budget.py's merge-base.
- **agents (§7.2):** the freeze-gap rule, the provider pattern, the holder check (exit 2), the
  pre-run refusals, the one result-and-release transaction, a dismissal without a reason being no
  outcome, a wrapper crash becoming a `crash` result, and the brief interpretations. Ruling on
  their question: a trailing period after `fixed` is read.
- **observers (§7.3):**
  - a CodeRabbit reply in a thread is not a finding;
  - `migrate_v1`'s keyword-only arguments;
  - marks from fixture files;
  - legacy tasks are stale (≤ the cutoff);
  - record writes no queue;
  - task.py's refusals of manual tasks and of round tasks;
  - select writes nothing for the same inputs.
- **ops (§6.11, §7.5):** the resume order and its exit codes, folded into v2.1 already.

**The engine's landing** (`workflow.py` v2 and `workflow.json` v2: `--validate` OK with 21 nodes,
41 edges, 52 signals), folded in:
- **Catalog:** every edge carries its `id`; `runner` writes `fast_green`, `fast_red`, `e2e_green`
  and `e2e_red` too (check 7 is per field, and they read `head_tree`); fuller `lee` lists
  (`draft_idle` + `P:CLAIM_IDLE_DAYS`, `round_capacity` + `SL:schema` + `P:PROVIDER_MANUAL_AFTER`);
  `publish` requires `fork_expect_known` (PG-1).
- **Two conflicts, resolved as the engine did:**
  - no escalation is proposed while paused (§5.4's code checked the stall rule before the pause
    gate; §6.11 is the rule);
  - the manual retry count matches the exact base id or `<base>-r<j>`, not a prefix.
- **Refinements:**
  - the stall rule never escalates "no edge holds" at a rest node, and escalates only in the lane
    of the item's node;
  - the observe lane iterates no items;
  - an open manual task is checked before the mode branch;
  - where the graph lives and how its relative paths resolve;
  - an escalated backoff blocks only while its `until` is ahead or null (§5.4).

**Ops' round-1 fixes** (§7.5):
- `flock -n -o` (OP-9);
- `task.py list --legacy --new` in the report (OP-11; since NR-16 the report reads the queue
  itself, new and taken);
- every inline python block runs as `python3 -I` (OP-16);
- `locks/loop-pause.lock`, and a marker re-read before it is removed (OP-2);
- the marker is ranked with `lease.pause_mode()` and never lowered (OP-3);
- signals follow the stronger level (OP-7);
- a refusing `CRONTAB` exported to every suite (OP-5).

**`CLAIM_MODE=local` (accepted by the orchestrator, recorded in `docs/known-limits.md`):** with no
draft PR there is no fork branch before the first publication, so nothing records `fork_expect`,
and `publish` requires `fork_expect_known`. The first publication of a locally claimed issue
therefore escalates as "fork_expect is unknown" until a human pushes the branch; adopt then records
it. That is kept: `draft-pr` is the default and the documented mode.

**Ops' question, ruled by the orchestrator** (and implemented by ops): the report's stuck list
leaves out the items at a rest node; it counts them on one line and lists them only when idle
beyond `CLAIM_IDLE_DAYS` (§7.5). **Not changed:** `prompts/implement.md` and `review.md`
(unowned) do not spell out the status line; the dispatch message does.

### 11.7 v2.3: QA's code review round 2a (the engine) and the orchestrator's rulings

**The orchestrator's rulings, applied:**
- **C-1 (CRITICAL):** the v2.1 rule "the advance from waiting into rebase sets `fork_expect =
  fork_head`" is deleted everywhere (§1.3, §1.4, §6.2, the B3 rows of §9 and §11.5); an advance
  never writes `fork_expect`. New HUMAN_ONLY signal 53 `fork_unmoved` (`W:fork_head ==
  W:fork_expect`) is a precondition of `rebase` and `take`: a moved fork escalates, and it is never
  vouched for automatically.
- **M-1:** `rules.published_for_round(item)` is the one round-aware rule (`published.at ≥
  round.taken_at` and `published.tree == head_tree`); signal 50 uses it while a round is open,
  and so do reply.py and task.py done. With it, `round.from_tree` makes a fix that only returns to
  the round's starting tree no progress.
- **M-2:**
  - `{fork_expect}` is always `W:fork_expect`. (v2.3 had take record it; QA's verification, NR-1,
    removed that write: take re-checks the fork lease and never vouches.)
  - Re-vouching is a human's `work.py vouch <key>`, only when the measured head equals the fork
    head.
  - An implement result with `fork_read: false` is refused, and never sets `fork_expect`.
- **M-4:** a capacity wait escalates after `STALL_AFTER_S`, naming the leases or the manual tasks
  that hold the capacity.
- **M-5:** the validator pins `efecto` by role, and the engine and the runner refuse agent and
  GitHub-writing nodes while paused, whatever their label (`rules.pause_refusal`). `close` is
  `publica`.
- **M-7:** the node-contract table and validator check 17 (§5.9).
- **M-9:** `rules.belongs` never raises.
- **M-10:** `lease.acquire` raises `SlotUnreadable` while any slot file is unreadable;
  `migrate_v1` never rewrites an unreadable slot as free; the engine treats `item_busy` and
  `legacy_slots` as unknown for one.

**Applied as the review proposed, no ruling needed:**
- M-3: `pr_open` trusts a newer close check, and `round_open` is in the `si_no` of every
  new-issue-lane edge.
- M-6: tests only.
- M-8: a malformed record is unreadable, skipped per item.

**Minors:**
- **Applied:**
  - m-1: a None HUMAN_ONLY precondition escalates as "could not measure".
  - m-3: the read path's lock file and journal replay are documented (§5.11).
  - m-4, m-7, m-8, m-10, m-12: the validator rules of §5.9.
  - m-5: a snapshot whose `prs` is not a list is unknown, signal 15.
  - m-6: only `max_rondas` bounds a cycle, check 16.
  - m-9: one cron register parser, `rules.parse_cron_register`.
  - m-11: the §5.11 drift.
  - m-13: the advance closes its node's manual task.
- **Not applied — m-2** (`rondas = {}` on entering `waiting` resets rebase's bound): rebase is
  manual (D3), so a human is in every pass, and each pass follows a real move of the base. A
  lifetime bound would block legitimate rebases over a PR's life. If rebase ever becomes automatic,
  the bound must be revisited.

**Notes from the review:**
- The runner archives an unreadable result; round 2b tests the runner side.
- `CLAIM_MODE=local` keeps its recovery, "push the branch": adopt then records `fork_expect`,
  since it is null. `work.py vouch` covers a branch whose `fork_expect` is stale.
- FW-9 was not reproduced.

**v2.3, second pass (qa-integration's landing and the runner's round 2b):**
- **QA-I-60:** the snapshot's version is content-based, `"fetched:<fetched_at>+<16 hex of the
  sha256 of the bytes>"` (§1.5), so a snapshot read again within one second is a new version.
  snapshot.py needs no change. Tests that pin the old `"fetched:<fetched_at>"` literal compare with
  `state.version("snapshot")` instead.
- **QA-I-41:** resume sends its CONT first, then thaws, then removes the marker (§6.11, §7.5; ops).
  `lease.thaw` waits at most `THAW_LOCK_WAIT_S` for the state lock, then exits 6 — through
  `state.transaction(lock_wait_s=…)` — so a process frozen inside a transaction can never hang a
  resume.
- **Policy text (§1.3):** an enum value nobody defined, and a number below its minimum, are
  recorded as written; `policy_problems` raises the question (B7).
- **An unbound lease's expiry is a runner fault** (§6.8): a node backoff, never an attempt.
- **The runner's round 2b (§6):**
  - RN-8: `ORCH_WRAPPER`, and the recorded policy for a tick no wrapper started.
  - RN-5: `W:gone.missing`/`status`, close.py's exits, a close-node backoff and one question.
  - M-8: the record question `q-<key>-record-v0-n<n>`.
  - RN-2: the consume outcomes `waiting` and `unreadable`.
  - RN-6: the runner withdraws a claim task select no longer picks.
  - The one human-park rule.
  - reply.py also needs `published.sha == W:fork_head`.
- **The orchestrator's rulings:** a never-bound lease that expires costs a node backoff, not an
  attempt; a spawn that fails outright (OSError) is "could not run", a node backoff and no attempt
  (§6.6, §6.8).
- **k19 (QA):** a slot whose `holder` is not an object is unreadable to `lease.py` (`acquire`
  raises `SlotUnreadable`, `signal` exits 6).
- **The engine's 2a deviations, recorded:**
  - a False HUMAN_ONLY precondition escalates anywhere, a None one only at a non-rest node;
  - `adopt_current` and an unreadable slot;
  - precise reads in check 7;
  - edge contracts and `hecho_si` in check 17;
  - I3's live manual tasks (RN-3);
  - the draft PR with an open round;
  - the `malformed` field of §5.7.
- **The snapshot version change** broke no code: every consumer compares through `state.py`, by
  equality. Six tests that pinned the old literal were handed to their owners (observers,
  qa-integration).
- **QA's verification of round 2b** (all 10 RN items fixed; mutation 102 of 109 killed) and the
  orchestrator's last rulings:
  - **REG-3:** a capacity-wait escalation parks with `wake_on: "capacity"`, a machine park the
    engine wakes when the capacity frees. The one human-park rule is now
    `rules.human_parked`/`rules.MACHINE_WAKES` (`result`, `answer`, `cooldown`, `capacity`).
  - **REG-1:** one self-closing question per result file that does not parse,
    `q-result-<lease>-n<k>`.
  - **REG-2:** the record question closes by itself once the record reads fine.
  - **REG-4:** resume and move dismiss only `new` manual tasks, and a claim task is withdrawn only
    while it is `new` and no `fix/<N>-*` branch exists (§6.9, §6.10, §7.3).
- **QA's verification of the spec review, round 1 and round 2a** (`/tmp/ww-team/qa-verification-1-2a.md`:
  100 of 102 FIXED, M-1 still reproduced by a human reset, m-2 rejected and accepted; 1 CRITICAL,
  9 MAJOR and 13 MINOR new problems) and the orchestrator's rulings:
  - **M-1 residue (§3.2, signal 50):** while a round task is `fixed`, `published_for_round` is
    False for a publication of `round.from_tree`. Refusing at acceptance an implement or fix that
    leaves the tree unchanged is already the rule for a fix (`from_tree`, M-1); for an implement it
    would need a baseline tree recorded per manual step, which nothing records — not done.
  - **NR-1 (CRITICAL, §1.3, §1.4, §7.3):** take never writes `fork_expect`; it re-checks the fork
    lease in its own transaction.
  - **NR-2 (§3.1):** `signal` skips a v1-legacy lease, reported, exit 0 — never a refusal.
  - **NR-3 = REG-3**, **NR-11 = REG-1** (above).
  - **NR-4 (§1.3, §1.4, §1.8, §7.3):** `work.py vouch` refuses while a round is open; a move to
    `waiting` abandons it (`round.closed_at`, `round.abandoned`) and gives its tasks back as `new`.
  - **NR-12 (§7.3):** `work.py record` accepts a result only for the step the loop waits for.
  - **REG-3's wake (§1.3, §1.4):** the runner is `stall_from`'s second writer.
  - **Signal 54 `fix_in_worktree`** (the orchestrator's ruling on the M-1 residue and the I8 loop;
    §1.3, §1.4, §4.2, §6.7, §7.3): `round.fix_head` and `W:fix_in_worktree`. HUMAN_ONLY, a
    precondition of publish-update. With the M-1 rule (unchanged) it closes every "Fixed in"
    path the note after §4.2's table lists. **The final rulings:** (1) `fix_in_worktree` is
    `fix_head` an ancestor of `HEAD`, or `HEAD`'s tree `round.fix_tree` (a squash keeps the
    tree), and accepting a fix writes both (the runner for an agent's, `work.py record` for a
    manual one); (2) an accepted rebase moves them only when the content check
    `work.fix_changes_in` holds — the round's diff applies in reverse to the rebased head
    (QA-I-11, QA-I-12: it alone decides; the starting-head check is gone); (3) `fix_in_worktree`
    is also a precondition of rebase; (4) a round with no `fix_head` (from before the upgrade) is
    judged by tree only. (2) and (3) close the last path, a rebase after a reset.
  - **The frozen code:** check 17 pins all 41 edges (NR-8, fully closed); the consume archives a
    manual result the loop never asked for as `stray`, with one question (§6.7).
  - **NR-9 and NR-14, landed by their owners:** the runner's consume and `work.py record` pass
    `queue=`; resume stores its first CONT as `cont_at` in the marker and passes `thaw --until`.
  - **The runner's landing, recorded:** the decision's `woken`, `stall` and `capacity` (§5.7); the
    capacity wake as `stall_from`'s second writer, clearing `stall_visit`; REG-1's result question
    and REG-2's record and slot questions, each closing by itself (§6.10); a claim task withdrawn
    only while `new` with no `fix/<N>-*` branch (REG-4); and never a manual task whose item a
    human parked (§6.9).
  - **NR-6 (§1.5):** `version_of` skips an `issues` that is not a list; the engine flags it.
  - **NR-9 (§3.2):** `result_refusal(…, queue=)` counts as decided a round task the item no
    longer holds in the queue (a human dismissed, finished, released or took it); never through
    `W:round.outcomes`, so reply.py posts nothing for it.
  - **NR-14 (§3.1, §6.11):** `thaw --until` ends the frozen time at resume's first CONT.
  - **NR-15 (§6.11), judged:** an unreadable marker stays a freeze (the strongest level that loses
    nothing); the writer guarantees its own marker is never garbled (temporary file, rename).
  - **NR-18 (§6.11, §7.5):** `pause --stop` waits 5 s for the pause lock, then stops anyway, exit 1.
  - **NR-23 (§9, §6.11, §7.2):** the rows for OP-1–3, OP-5–7, OP-9–16, OB-6–14 and every NR item;
    the AG-3 and M-10 rows; agent_run waits under a freeze (AG-5), with no self-SIGSTOP.
  - The other owners' NR fixes (engine NR-5, NR-7, NR-8, NR-19, NR-20; agents NR-10, NR-21,
    NR-22; observers NR-12, NR-13; ops NR-16, NR-17) are in §9.
