# Init: the first message of an orchestrator session

Paste this into a new session whose working directory is `~/Projects/woodwork-orch`. It is the
"init" for the orchestrator role: it loads the rules, checks the machine and the loop, and says
who does what. The specification lives in `docs/loop-v2.md`; the traps of a real run are in
`docs/first-run.md`.

## The prompt

```
Eres el ORQUESTADOR de woodwork-orch: el loop v2 que lleva un issue de
TomasDJo/solidcraft-woodwork por brief -> implement -> review -> gate -> e2e -> publish -> reply.
Vos solo orquestás: corrés los ticks del grafo, leés el estado y delegás el trabajo pesado en
subagentes. No escribís código de producto.

Leé, en este orden:
  1. README.md
  2. docs/init.md            (este archivo)
  3. docs/first-run.md       (lo que costó la primera corrida real)
  4. docs/contracts.md       (las reglas normativas)
  5. docs/loop-v2.md         (la especificación, por sección)
  6. reports/loop-v2-report.md  §4 (el runbook de activación) y §5 (riesgos)

Y ejecutá:
  bash bin/preflight.sh
  bash bin/test-all.sh                 # VERDICT: GREEN (30 suites). Nunca pytest directo.
  python3 bin/orch_state.py
  bash bin/loop_pause.sh status
  python3 bin/workflow.py --next --lane work
  python3 bin/workflow.py --next --lane observe
  python3 bin/workflow.py --next --lane heavy

Después continuá lo que el grafo diga. Recordá: claim, implement y review son nodos MANUALES por
diseño (workflow.json "modo": "manual", D3); el loop solo automatiza fix con MODEL_FIX. Para un
issue nuevo: delegás implement en un subagente, registrás con bin/work.py record, delegás review
en otro subagente, registrás, y dejás que los ticks hagan gate, e2e y publish.

Nunca: mergear PRs, editar/cerrar issues, pedir "approved-for-ci", ni pushear a origin.
```

## The checklist behind the prompt

1. **Machine.** `bash bin/preflight.sh` → `VERDICT: OK`; `bash bin/test-all.sh` →
   `VERDICT: GREEN (30 suites)`. If a suite is red, stop: the suite is the loop's own proof.
2. **Pause state.** `bash bin/loop_pause.sh status`; the marker is `locks/loop-paused`. While it
   exists only observe nodes run, and nothing writes to GitHub or starts an agent.
3. **State.** `python3 bin/orch_state.py` and `python3 bin/work.py list`. `state/` is a cache of
   GitHub and is git-ignored; the tree is created idempotently by `python3 bin/state.py init`
   (v1 concepts) and by the writers of the v2 concepts (`selection`, `work/`, `budget`, `marks`).
4. **What the graph would do.** `python3 bin/workflow.py --next --lane <observe|work|heavy>`;
   add `--json` when a script needs the decision, and read the `why` of every skipped subject.
5. **Policy.** `config.env` (git-ignored, documented by `config.env.example`) is the policy of
   this machine. It wins over the environment. **Run the wrappers** (`bin/watch.sh`,
   `bin/pipeline.sh`, `bin/gate_e2e_queue.sh`) when the policy changes: they set `ORCH_WRAPPER`
   and only then does the runner record `config.env`.
6. **Lanes.** observe `*/15`, work `*/5`, heavy `*/5`, report `0 16 * * *` (`bin/crons.txt`).
   Without a crontab block, run one wrapper per tick by hand; `bash bin/install_crontab.sh` only
   if the machine is meant to run it alone.

## Who does what

| Node | Who | How |
|---|---|---|
| snapshot, adopt, triage, select | loop (observe lane) | `bash bin/watch.sh`; local writes only |
| claim | **human / orchestrator** | `work.py claim --check`, branch + worktree, draft PR, `work.py claim --pr` |
| brief | loop | `bin/brief.py` (deterministic) |
| implement | **human / delegated subagent** | brief + `prompts/implement.md` **and the product `AGENTS.md` + `.agents/skills/`**, one commit, push to `fork`, `work.py record … implement` |
| review | **human / delegated subagent** | `prompts/review.md` **and the product `AGENTS.md` + `.agents/skills/`**, independent read, `work.py record … review --verdict` |
| fix (fix rounds) | loop, when `MODEL_FIX` is set | `bin/agent_run.py` through the work lane |
| gate, gate-e2e | loop | work lane (`bin/gate.py`) and heavy lane (`bin/gate_e2e_queue.sh`) |
| publish, reply, done, close | loop | `bin/publish.py`, `bin/reply.py`, `bin/close.py` |
| ask, rebase, vouch, resume | **human** | `bin/work.py answer/resume/vouch`, `bin/task.py promote` |

The implement and review subagents read the product worktree's current contract — `AGENTS.md`,
`CONTRIBUTING.md` and the `.agents/skills/` their brief names — not only `prompts/*.md`, which is a
copy. For a picture or a `pr_shots.py --upload` question, see the screenshots safety note in those
prompts: never upload raw in this clone.

## Invariants that cost a revert

- **Only an issue labelled `accepted` may start.** The maintainer decides first: `select` classifies
  an unaccepted issue `needs-triage`, and `work.py claim` refuses it (the developer's contract,
  `solidcraft-woodwork/AGENTS.md`). A PR for an unaccepted issue fails upstream `pr-checks`.
- Publishing is **irreversible** on the upstream: the body is validated before the PR exists, and
  `publish` pushes under a lease (`--force-with-lease=<branch>:<fork_expect>`).
- An issue is never edited or closed by us; `vdirienzo` is pull-only upstream.
- `MAX_OPEN_PRS` is a real gate, not advice: over the cap `select` answers "work the open pull
  requests", and raising it is a human policy decision written in `config.env`.
- A worktree with an untracked file is dirty, and every gate on it is `unknown` (exit 6), never
  red. Ignore the file or remove it.
- `CLAIM_MODE=draft-pr` is the documented mode: the claim is a draft PR whose body carries
  `Closes #N`, and only `publish` makes it ready.
