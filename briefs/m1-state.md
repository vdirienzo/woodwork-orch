# Brief M1 — state, status and pause

Read `docs/contracts.md` first: it is binding. `bin/state.py` already exists (written by the
controller) and you **test it**, you do not rewrite it.

## Files you own (and only these)

- `bin/orch_state.py` — the state, by part, for a human and for scripts
- `bin/loop_pause.sh` — pause / resume / status, three levels
- `bin/install_crontab.sh` + `bin/crons.txt` — the register and its installer (no job runs yet:
  the register has the wave and the pipeline names, and `install_crontab.sh --dry-run` must print
  what it would install)
- `tests/test_state.py`, `tests/test_orch_state.py`, `tests/test_loop_pause.py`

Do not touch `bin/state.py`, `bin/snapshot.py`, `bin/triage.py`, `bin/adopt.py`, `docs/**`.

## What each must do

**`orch_state.py`**: `python3 bin/orch_state.py` (summary), `slots`, `prs`, `issues`, `issue N`,
`queue`, `history [n]`, `--json`. It reads the merged artifact through `bin/state.py`
(`import state`), never `state.json` directly. Exit `6` when the state cannot be read. It must
print something honest when `state/` is empty ("no state yet: run bin/snapshot.py and bin/adopt.py").

**`loop_pause.sh`**: `pause` writes `locks/loop-paused` and removes the crontab block;
`pause --freeze` also `SIGSTOP`s the pids recorded in `state/slots/*.json`; `pause --stop`
sends `SIGTERM` to those pids only (**never** `pkill`, `killall` or `-9`); `resume` removes the
marker and reinstalls the block; `status` prints `paused|running`, the slots and their pids.
It must be safe to run twice.

**`crons.txt`**: one line per job, `<name> <schedule> <script>`, and `install_crontab.sh` writes
a delimited block into the user crontab (`# BEGIN woodwork-orch` … `# END woodwork-orch`),
idempotent, `--dry-run` and `--remove`. The block sets `PATH` so `gh`, `python3` and `opencode`
resolve, and gives each job `logs/cron-<name>.log`. Jobs: `woodwork-wave */10`,
`woodwork-pipeline */5`, `woodwork-watch */15`, `woodwork-report 16 * * *`.

## Tests (they must fail before the code exists)

- Every test sets `ORCH_DIR` to a `tempfile.TemporaryDirectory` — the real state is never touched.
- `state.py`: atomic write (a reader sees the old or the new file, never half), merge rebuilds
  `state.json`, `history.jsonl` gets one line per write, a write of an unknown concept is refused,
  `state.json` never contains `snapshot`.
- `loop_pause.sh`: `pause` twice is safe; `resume` without a pause is safe; a fake pid in a slot
  file is not touched when it belongs to another process (write a slot file with `pid: 1` and
  assert the script does not signal it — the stop is by recorded pid **and** by cwd check).
- `install_crontab.sh --dry-run` contains one line per register entry and no other job.

## Verify

```bash
cd /home/user/Projects/woodwork-orch
ORCH_DIR=$(mktemp -d) python3 -m unittest discover -s tests -v
bash bin/loop_pause.sh --help || true
```

## Report

Write `reports/m1-state-report.md`: what you built, the tests and their counts, anything the
contract left open, and the exact command a reviewer runs. Your final message returns only:
status, files, test counts, concerns.
