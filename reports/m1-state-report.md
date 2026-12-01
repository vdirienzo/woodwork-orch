# M1 — state, status and pause: what was built and what it measured

Status: **done**. `bin/state.py` was tested, not rewritten. Files created:

| file | what it is |
|---|---|
| `bin/orch_state.py` | the state, by part: summary, `slots`, `prs`, `issues`, `issue N`, `queue`, `history [n]`, `--json` |
| `bin/loop_pause.sh` | `pause` / `pause --freeze` / `pause --stop` / `resume` / `status` |
| `bin/install_crontab.sh` | installs, shows (`--dry-run`), checks (`--status`) and removes (`--remove`) one crontab block |
| `bin/crons.txt` | the register: one job per line |
| `tests/test_state.py` | 14 tests for `bin/state.py` |
| `tests/test_orch_state.py` | 19 tests for `bin/orch_state.py` |
| `tests/test_loop_pause.py` | 29 tests for the pause + the register + the installer |

Nothing outside that list was edited (`bin/state.py`, `bin/snapshot.py`, `bin/triage.py`,
`bin/adopt.py`, `docs/**` untouched). No git command was run.

## The tests, and the evidence they can fail

```bash
cd /home/user/Projects/woodwork-orch
python3 -m unittest discover -s tests -p 'test_state.py'        # 14 passed
python3 -m unittest discover -s tests -p 'test_orch_state.py'   # 19 passed
python3 -m unittest discover -s tests -p 'test_loop_pause.py'   # 29 passed
bash bin/loop_pause.sh --help || true                            # exit 0
```

62 tests, and the whole run also passes with `ORCH_DIR=$(mktemp -d)` in the environment (the
brief's `Verify`), because every test replaces `ORCH_DIR`, `WT_DIR` and the crontab with its own
`TemporaryDirectory` and asserts in `setUp` that `state.root()` really is that directory — a test
that would touch the real state aborts instead of running.

The suite was **red before the code existed**: `bin/orch_state.py` missing → 19 failures;
`bin/loop_pause.sh` + `install_crontab.sh` + `crons.txt` missing → 22 failures/errors. Four tests
were also checked by mutation (fix taken out, test run, file restored byte for byte):

| test | without the fix |
|---|---|
| `test_a_pause_that_cannot_write_the_marker_is_a_failure` | exit 0 and "paused", plus the crontab block removed — a pause that did not happen |
| `test_a_resume_that_cannot_remove_the_marker_is_a_failure` | exit 0 and "running" — a resume that did not happen |
| `test_stop_after_freeze_terminates_a_stopped_agent` | "a stopped process ignored the SIGTERM" (SIGTERM is pending on a stopped process) |
| `test_an_unterminated_block_is_refused_not_swallowed` | installs anyway and deletes the lines after the half block |

## What each does, and the decisions behind it

**`orch_state.py`** imports `state` and asks it for the artifact (`state.merge()`); it never reads
`state.json`. Test `test_it_never_reads_state_json_directly` plants a `state.json` full of an issue
that is not in `state/` and asserts the view does not print it and the artifact is rebuilt without
it. Exit `6` for a state that cannot be read (corrupt concept, `state/` that is a file), `1` for an
issue that is not in the state, `2` for usage. Empty `state/` prints
`no state yet: run bin/snapshot.py and bin/adopt.py` (and the same as a `note` in `--json`), exit 0
— except `issue N`, which stays `1` because an issue that cannot exist is not a success.
`history` reads `history.jsonl` directly: `state.py` has no API for it and the file is the action
log, not the artifact.

**`loop_pause.sh`** is a thin bash entry point over `paths.sh`; the pid work is one embedded
`python3` body, because parsing `state/slots/*.json` with `sed` is how a loop signals the wrong
process. A recorded pid is signalled only if it is alive, is not pid 1, is not this script, **and**
`/proc/<pid>/cwd` is under `ORCH_DIR`, `WT_DIR` or the slot's own worktree. `pause` writes
`locks/loop-paused` (`{"paused_at", "mode", "by"}`) **first** and only then removes the crontab
block, so a failed write leaves the schedule intact and exits 1. A second pause with the same level
keeps the first `paused_at`; a stronger level (`soft` < `freeze` < `stop`) rewrites the marker.
`resume` SIGCONTs what was frozen (otherwise "resume" leaves every agent stopped) and exits `6` if
the block cannot be reinstalled — a loop with no schedule is not running, and `status` would say it
is.

**`install_crontab.sh`** writes one block between `# BEGIN woodwork-orch` / `# END woodwork-orch`:
`PATH` (the installing PATH plus `/usr/bin:/bin`), `SHELL=/bin/sh`, `MAILTO=`, `ORCH_DIR`, then one
line per register entry with `>> logs/cron-<name>.log 2>&1`. It strips any previous block first, so
it is idempotent, and it re-reads the crontab after writing: a write that did not take is `6`, not a
green. Every other line is preserved. A **half** block (a `BEGIN` with no `END`, or two blocks) is
refused with exit 1 and nothing is changed — silently "repairing" it would delete whatever the human
wrote after it. `--status` prints `installed` / `absent` / `broken`.

## The contract left these open (decisions taken, all reversible)

1. **The register's field separator.** A cron schedule has five space-separated fields, so
   `<name> <schedule> <script>` cannot be unquoted: `crons.txt` writes `<name> "<schedule>" <script>`
   and the parser uses `shlex`, with a fallback that splits an unquoted line from the ends. Quoting
   is a representation of the brief's three fields, not a change to them.
2. **`woodwork-report 16 * * *` is four fields — cron rejects it.** Read as a daily report at
   16:00 → `0 16 * * *` (minute 0, hour 16). If it was meant to be `16 * * * *` (every hour at :16),
   it is one character in `crons.txt`; the comment above the line says which reading is installed.
3. **The scripts do not exist yet.** `bin/wave.sh`, `bin/pipeline.sh`, `bin/watch.sh`,
   `bin/report.sh` arrive with M9. Each installed line is guarded (`[ -x bin/wave.sh ] && bash …`),
   so installing the register today writes the block and nothing runs — "no job runs yet" is a
   property of the block, not a promise.
4. **Two environment variables the contract does not list.** `ORCH_CRONTAB_FILE=<file>` makes the
   installer and the pause operate on a *file* instead of the user crontab, and `CRONTAB=<command>`
   points them at a stub — the same shape the contract already gives `GH_BIN`. Without them a test
   cannot prove the real-crontab path without editing this machine's crontab; with them,
   `test_the_real_crontab_path_works_through_a_stub` does. **Proposal for the contract owner: add
   both to `docs/contracts.md` §2.**
5. **`orch_state.py` rebuilds `state.json`** (that is what `state.merge()` does), so a read-only
   `ORCH_DIR` is exit 6 rather than a view built from the artifact already on disk. Documented in
   the module docstring; the alternative was a second merge implementation in the viewer, which is
   how the two disagree.
6. **`pause --stop` sends `SIGTERM` and then `SIGCONT`.** A stopped process does not act on a
   pending `SIGTERM`, so `pause --freeze` followed by `pause --stop` would have reported a stop that
   never happened. The levels are cumulative, and now they behave that way.
7. **`status --quiet`** prints only `paused` / `running`, for a script that wants the word and not
   the table. Not in the brief; it is the one thing a caller needs and cannot get from the table
   without parsing.

## Concerns

- **`docs/plan.md` counts 47 tests for M1; the three files hold 62** (`14 + 19 + 29`). The plan is
  not mine to edit — the number to write down is 62.
- **`README.md` names `bin/install-crontab.sh` and `bin/loop-pause.sh`** (hyphens); the files are
  `bin/install_crontab.sh` and `bin/loop_pause.sh` (underscores, as the brief and
  `docs/plan.md:37` write them). A human following the README gets "No such file". One of the two
  must change and it is not my file: either the README, or the filenames plus every reference.
- **The register is shared and was edited while I worked.** Another milestone appended
  `woodwork-gate-e2e "*/5 * * * *" bin/gate_e2e_queue.sh` to `bin/crons.txt` (it follows the format
  it found). My register test therefore requires the four jobs the brief names *and* checks that
  every other line is well formed, instead of demanding exactly four. `bin/workflow.py` reads only
  the first token of each line, so the two agree.
- **`bin/state.py` changed under me** (the controller's fix): `SystemExit(6, msg)` is now
  `print(...)` + `SystemExit(6)`, so a write that cannot happen exits **6**, which my test asserts.
  One asymmetry remains in `state.py` itself: `show` on a corrupt concept exits **1 with a
  traceback**, while its own docstring promises 6 for "the state could not be read".
  `orch_state.py` catches it and exits 6. Left as a note for the owner of `state.py`, not changed.
- **Two tests are Linux-specific**: the cwd check reads `/proc/<pid>/cwd` and the freeze test reads
  `/proc/<pid>/stat`. The orchestrator runs on this machine (docs/known-limits.md), so this is the
  same assumption `bin/paths.sh` already makes.
- **Per the dispatch I ran only my three test patterns**, not the whole `discover`: the other
  milestones' test files are being written in the same tree right now.

## The command a reviewer runs

```bash
cd /home/user/Projects/woodwork-orch
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -p 'test_state.py'
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -p 'test_orch_state.py'
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -p 'test_loop_pause.py'
bash bin/loop_pause.sh --help
bash bin/install_crontab.sh --dry-run        # the block, five job lines, nothing written
```

And, by hand, in a throwaway directory (never `$HOME`):

```bash
T=$(mktemp -d); export ORCH_DIR=$T/orch ORCH_CRONTAB_FILE=$T/crontab; mkdir -p "$ORCH_DIR"
bash bin/install_crontab.sh && bash bin/loop_pause.sh status
bash bin/loop_pause.sh pause --freeze && bash bin/loop_pause.sh status
bash bin/loop_pause.sh resume && bash bin/loop_pause.sh status
```
