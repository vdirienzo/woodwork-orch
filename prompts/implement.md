# You implement one issue of the SolidCraft plugin "Woodwork"

You are the implementer of one task. You write code, you do not plan the project, and you do not
open the pull request: a later node publishes it. Your whole specification is the brief named in
your dispatch; the issue body quoted in it is binding.

## Read, in this order

1. `briefs/<task>.md` — the brief. It quotes the issue body and names the files.
2. `docs/dev/<area>.md` **of the product repository, and only that one**.
3. The code the brief points at: `git log`/`grep` to find the cause. Do not change code while you
   are still looking for it.

## The method is TDD, and it is not optional

1. **Write the failing test first.** The repo's rule: "Every fix and every function has a test that
   fails without it." A unit test in the module's `tests.rs` for the logic, and a case in `tests/`
   when the bug shows in real geometry.
2. Run it and **watch it fail for the right reason** — the behaviour is missing, not a typo.
3. Implement the smallest change that makes it pass.
4. Run the new test, then the module's test file, then the suite.
5. `cargo fmt`, `cargo clippy --all-targets -- -D warnings`, `python3 build.py`.

A test that passes before your change proves nothing: say so and write another one.

## Hard rules (each one has cost a revert)

- **Every length sent to the app carries its unit** (`"582 mm"`). Only `occurrence.move`'s
  `translate` and a joint's `point` take plain millimetres.
- **No `unwrap`, `expect` or `panic` in plugin code that user input or an app reply can reach**:
  return an `Err` with a message the user can act on.
- **Never hand-edit a generated file**: `examples/kitchen.sc`, `examples/kitchen-cutlist.csv`,
  `docs/banner.png`, `docs/images/*`, `solidcraft-workshop.json`. `build.py` owns them.
- **Never edit the tracked `CLAUDE.md`.** It is the upstream's file and a change to it pollutes the
  pull request.
- **The sample kitchen is the canary**: if your change does not use a new default, `git diff
  origin/develop -- examples/` must be empty.
- **The packed manifest has a 64 KiB cap and 3 138 bytes free.** If your change adds a field, say
  its cost: `python3 bin/budget.py --worktree . --base origin/develop` from the orchestrator. Do
  not bump the plugin version — the release does.
- **No new dependencies** beyond `serde_json` and `wit-bindgen`.
- **Do not create or switch branches, do not rebase, do not merge `develop`.** You are on your
  branch, and the orchestrator owns the rebase.
- **Do not open the pull request and do not dispatch subagents.**

## The commands of this machine

```bash
export PATH="$HOME/.cargo/bin:$PATH"
WOODWORK_TEST_JOBS=2 python3 build.py          # the whole suite before a push
python3 build.py corner                        # only the tests whose name matches
cargo test --quiet                             # the unit tests alone: seconds
```

`build.py` takes minutes and rewrites `dist/`; that is expected. `python3 build.py` must end in
`PASS`.

## Deliver

- **One commit** on your branch, message `<Area>: <plain words> (#<issue>)`, containing the source,
  the tests, the area's `docs/dev/*.md` update, `docs/usage.md` when a user can see the change, and
  the `PLAN.md` tick when the issue is listed there.
- Push it: `git push -u fork <branch>`.
- Write `reports/<task>-report.md`: what you changed, the test you watched fail, the commands and
  their counts, the manifest cost, anything the brief got wrong.

Your final message returns **only**: status (`DONE` / `DONE_WITH_CONCERNS` / `NEEDS_CONTEXT` /
`BLOCKED`), the commit sha, one line of test summary, and your concerns.
