# Loop v2 — the report

Written on 2026-12-01, at the end of the v2 work on branch `fix/loop-graph-v2`, on top of
`c6ce49f`; updated on 2026-12-02 with QA's verification of the fixes (§3.1). v2 is specified by `docs/loop-v2.md` (v2.3 final), and its source of truth is the
findings register `reports/loop-graph-audit.md`. This report says what changed, proves that every
finding is closed, records the QA rounds, and ends with the **activation runbook** a human follows
to switch this machine from v1 to v2.

## 1. What v2 changes

| v1 | v2 |
|---|---|
| a "slot" was a worktree record that also held a pid; a crashed agent held it forever | **work items** (`state/work/<key>.json`, one per open PR or claimed issue) and **leases** (`state/slots/<n>.json`, one per agent run). A lease's identity is pid + start time + boot id. Signals go through a pidfd. A reaper frees what crashed or expired |
| one `wave` job and a pipeline that fired together, no `flock` | **three lanes** — observe, work, heavy — each its own cron job, wrapper, `flock -n -o` and lane lock, plus one decision lock across the lanes |
| `workflow.py --next` walked a fixed order of nodes, with signals aggregated over every slot | **graph v2** (`workflow.json`: 21 nodes, 41 edges, 54 signals). One decision per View, for one subject. Edges are the transition function. Watermarks (`marks`) make observers due by equality. A validator with 17 checks, each with a negative test, holds the graph to a node contract |
| a node that was not implemented blocked everything with exit 1 | manual nodes are human tasks (`bin/work.py record/answer/claim/vouch/resume`). `implement` and `review` are human work by design (D3); every agent node without a model is too (D2). Escalation is one question task with the exact command to run |
| no fix round on an open PR (the only flow ever exercised, by hand) | the **fix-round lane**: take → brief → fix → gate → [e2e] → publish `--update` → reply → done, with CodeRabbit findings only (Q2). Findings from before v2 are legacy and wait for a human (B6) |
| `publish.py` read the local `develop`, looked PRs up through GraphQL (never matched), validated the body after the push | the fetched upstream ref; a REST lookup; the body validated before any mutation; a compare-and-swap squash; and every push leased on `fork_expect`, **the fork head the loop vouches for**. A push by someone else is never overwritten (C-1) |
| writes were last-writer-wins, and a crash could leave half a change | `bin/state.py` v2: one lock (EX/SH), crash-atomic journaled transactions, savepoints, write-once results, a tolerant artifact rebuild. No subprocess, network or sleep runs under the lock; an audit hook enforces it |
| the e2e ran "once, before publishing" | before every push the maintainer sees (Q1), in the heavy lane, one at a time, with a verdict per tree |

## 2. The register, closed

Every finding of `reports/loop-graph-audit.md` (F01–F77) and every new finding of `docs/loop-v2.md`
§11.2 (N1–N18) is closed by a test that proves the new behaviour. For each **[R]** finding, the v1
defect is also reproduced by `tests/test_regressions_v1.py`, which runs it against the v1 files
extracted with `git show c6ce49f`. The table names the first test of each row; `docs/loop-v2.md` §9
names them all, and every one of its 322 references resolves to a real test.

| ID | owner | the test that proves it | v1 reproduced by |
|---|---|---|---|
| F01 **[R]** | publish-gate | `test_publish.py::BaseRef::test_the_git_base_is_the_fetched_upstream_ref` | `test_regressions_v1.py::F01::test_f01_v1_squashes_upstream_commits_as_ours` |
| F02 | publish-gate | `test_publish.py::Lookup::test_the_open_pr_is_found_by_rest_owner_and_branch` | — |
| F03 **[R]** | publish-gate | `test_publish.py::Update::test_update_without_an_open_pr_is_6_before_any_mutation` | `test_regressions_v1.py::F03::test_f03_v1_update_opens_a_pr` |
| F04 | publish-gate | `test_publish.py::Body::test_the_body_is_validated_before_the_squash_and_the_push` | — |
| F05 | publish-gate | `test_publish.py::Converge::test_rerun_after_the_squash_resumes` | — |
| F06 | publish-gate | `test_publish.py::Update::test_update_refuses_a_tree_that_is_not_the_gated_tree` | — |
| F07 | publish-gate | `test_publish.py::Defaults::test_fork_owner_comes_from_fork_repo` | — |
| F10 **[R]** | engine | `test_workflow.py::Exit::test_an_unreadable_state_file_is_6_without_a_traceback` | `test_regressions_v1.py::F10::test_f10_v1_unreadable_state_is_exit_1` |
| F11 **[R]** | engine, observers | `test_workflow.py::Watermarks::test_adopt_is_due_after_a_new_snapshot_and_done_after_its_mark` | `test_regressions_v1.py::F11::test_f11_v1_adopt_never_due_after_a_snapshot` |
| F12 **[R]** | engine, observers | `test_triage.py::Marks::test_triage_marks_when_the_queue_is_unchanged` | `test_regressions_v1.py::F12::test_f12_v1_triage_livelock` |
| F13 **[R]** | engine, observers | `test_select.py::Write::test_write_records_the_pick_and_its_inputs` | `test_regressions_v1.py::F13::test_f13_v1_select_forever` |
| F14 **[R]** | engine | `test_workflow.py::Modes::test_unimplemented_is_skipped_and_reported_exit_0` | `test_regressions_v1.py::F14::test_f14_v1_not_implemented_blocks_with_exit_1` |
| F15 **[R]** | engine, runner, ops | `test_workflow.py::Pause::test_paused_only_observa_nodes_are_eligible` | `test_regressions_v1.py::F15::test_f15_v1_next_ignores_the_pause_marker` |
| F16 | engine | `test_workflow.py::Edges::test_the_items_node_and_its_edges_choose_the_next_node` | — |
| F17 **[R]** | engine | `test_workflow.py::Validate::test_a_signal_read_from_a_field_nobody_writes_is_refused` | `test_regressions_v1.py::F17::test_f17_v1_signals_read_unwritten_slot_fields` |
| F18 **[R]** | engine | `test_workflow.py::Subjects::test_one_subject_and_one_sha_for_every_precondition` | `test_regressions_v1.py::F18::test_f18_v1_publish_eligible_from_three_slots` |
| F19 | engine, runner, observers | `test_workflow.py::Signals::test_item_gone_needs_a_snapshot_newer_than_the_item` | — |
| F20 | all | `test_integration_fix_round.py::FixRound::test_a_finding_goes_from_take_to_done_and_the_pr_is_updated` | — |
| F21 | tech-lead, runner, observers | `test_lease.py::Expired::test_pid_gone` | — |
| F22 | ops, runner | `test_loop_pause.py::Crontab::test_every_line_is_wrapped_in_flock_n` | — |
| F23 **[R]** | agents | `test_dispatch.py::Turns::test_no_nudge_without_a_session_id` | `test_regressions_v1.py::F23::test_f23_v1_cold_nudge_and_a_second_paid_call` |
| F24 | agents | `test_dispatch.py::Cli::test_nudges_default_to_dispatch_nudges_not_max_turns` | — |
| F30 **[R]** | agents | `test_agent_run.py::Result::test_the_result_carries_the_measured_head` | `test_regressions_v1.py::F30::test_f30_v1_task_id_read_as_sha` |
| F31 | agents | `test_dispatch.py::Stream::test_the_last_anchored_status_line_wins` | — |
| F32 **[R]** | agents | `test_dispatch.py::Turns::test_the_nudge_argv_is_rebuilt_without_a_stray_value` | `test_regressions_v1.py::F32::test_f32_v1_nudge_leaves_the_title_value` |
| F33 | tech-lead, ops | `test_lease.py::Signal::test_a_reused_pid_is_refused` | — |
| F34 | tech-lead, observers | `test_state.py::TestUpdate::test_concurrent_updates_from_processes_lose_nothing` | — |
| F35 | publish-gate | `test_gate.py::Sha::test_a_head_that_moves_during_the_gate_is_unknown` | — |
| F36 | publish-gate | `test_gate.py::Budget::test_the_budget_is_written_through_state_py` | — |
| F37 | publish-gate | `test_gate.py::Verdict::test_the_verdict_is_recorded_per_item_and_tree_with_its_file` | — |
| F38 | publish-gate, observers | `test_gate.py::Fetch::test_the_base_is_fetched_first_and_a_failure_is_6` | — |
| F39 | publish-gate, engine | `test_gate.py::Cargo::test_target_dir_reaches_every_cargo_call` | — |
| F40 | runner, engine | `test_runner.py::Backoff::test_exit_6_grows_the_github_backoff_with_full_jitter` | — |
| F41 | agents, engine, tech-lead | `test_brief.py::Record::test_the_brief_records_its_inputs` | — |
| F42 | agents | `test_brief.py::Determinism::test_same_inputs_same_bytes` | — |
| F43 | tech-lead, engine | `test_rules.py::E2E::test_e2e_required_table` | — |
| F44 | runner, publish-gate | `test_gate_e2e.py::Token::test_the_heavy_token_is_exclusive` | — |
| F45 | observers | `test_triage.py::Answered::test_an_inline_reply_answers_only_its_thread` | — |
| F46 | observers | `test_triage.py::Stale::test_an_older_unanswered_finding_is_queued_stale` | — |
| F47 | observers | `test_work.py::Migrate::test_v1_slots_become_work_records_idempotently` | — |
| F48 | tech-lead, engine | `test_lease.py::Acquire::test_at_most_slots_leases_and_one_per_subject` | — |
| F49 | observers | `test_adopt.py::Issues::test_reads_is_the_items_node` | — |
| F50 | engine | `test_workflow.py::Validate::test_a_signal_without_evaluator` | — |
| F51 | runner, engine | `test_close.py::Close::test_closed_without_merge_is_abandoned` | — |
| F52 | engine, runner | `test_workflow.py::Edges::test_ask_needs_a_blocked_result` | — |
| F53 | engine | `test_workflow.py::Rounds::test_max_rondas_escalates` | — |
| F54 | engine | `test_workflow.py::Edges::test_rebase_goes_back_to_gate` | — |
| F55 | runner | `test_runner.py::Backoff::test_gate_unknown_backs_off_without_a_round_then_escalates` | — |
| F56 | observers, engine | `test_work.py::Claim::test_claim_rereads_github_and_refuses_a_taken_issue` | — |
| F57 | engine | `test_workflow.py::Resources::test_an_agent_node_needs_a_free_slot` | — |
| F58 | engine | `test_workflow.py::View::test_one_read_many_per_decision_and_no_other_read` | — |
| F59 | engine | `test_workflow.py::Exit::test_next_json_exit_codes` | — |
| F70 | tech-lead, observers | `test_rules.py::Order::test_task_order_is_stale_last_then_oldest_push_then_created_then_id` | — |
| F71 | publish-gate, observers | `test_gate.py::Budget::test_the_delta_is_against_the_merge_base` | — |
| F72 | engine, tech-lead, ops | `test_workflow.py::View::test_staleness_reads_no_history` | — |
| F73 | engine | `test_workflow.py::View::test_one_now_per_view` | — |
| F74 | engine | `test_workflow.py::Log::test_a_decide_line_per_logged_decision` | — |
| F75 | tech-lead (end) | `test_regressions_docs.py::Docs::test_plan_states_the_real_test_count` | — |
| F76 | observers | `test_select.py::Rule::test_the_max_open_prs_rule_is_said_once` | — |
| F77 | agents | `test_dispatch.py::Turns::test_the_nudge_argv_is_rebuilt_without_a_stray_value` | — |
| N1 | observers | `test_select.py::Room::test_room_uses_the_base_tip_not_the_last_branch` | — |
| N2 | tech-lead | `test_state.py::TestErrors::test_an_unreadable_read_is_6` | — |
| N3 | tech-lead | `test_state.py::TestMerge::test_merge_takes_the_lock` | — |
| N4 | tech-lead | `test_state.py::TestDurability::test_the_directory_is_fsynced` | — |
| N5 | publish-gate | `test_gate.py::Budget::test_the_delta_is_against_the_merge_base` | — |
| N6 | observers | `test_triage.py::Age::test_triage_max_age_has_its_own_name` | — |
| N7 | ops | `test_ops.py::Preflight::test_python_3_9_is_accepted` | — |
| N8 | ops | `test_loop_pause.py::Crontab::test_a_wrapper_without_its_mode_bit_still_runs` | — |
| N9 | ops | `test_ops.py::TestAll::test_temp_dirs_are_removed` | — |
| N10 | observers | `test_adopt.py::Gitfacts::test_the_base_ref_follows_upstream_remote` | — |
| N11 | observers | `test_triage.py::Owners::test_owners_come_from_the_repo_variables` | — |
| N12 | publish-gate | `test_publish.py::Squash::test_the_message_is_the_oldest_commit_subject` | — |
| N13 | publish-gate | `test_publish.py::Update::test_a_plain_update_needs_no_title_and_no_body` | — |
| N14 | publish-gate, agents, observers | `test_publish.py::Safety::test_a_fork_branch_whose_name_ends_like_ours_is_not_our_head` | — |
| N15 | publish-gate | `test_publish.py::Converge::test_an_abbreviated_expect_remote_matches_the_full_sha` | — |
| N16 | publish-gate | `test_gate.py::Usage::test_an_unknown_check_name_is_2` | — |
| N17 | tech-lead | `test_state.py::TestErrors::test_an_unreadable_directory_is_6_for_every_reader` | — |
| N18 | tech-lead, ops | `test_lease.py::Thaw::test_thawing_twice_extends_once` | — |

**The QA IDs** are closed the same way, and §9 of the spec has one table per round, each row with
its tests:
- the spec review (B1–B7, M1–M17, Minor 1–30);
- round 1 (OP-, FD-, PG-, AG-, OB-);
- round 2a (C-1, M-1–M-10, m-1–m-13);
- qa-integration's QA-I items.

No test is marked `expectedFailure` any more. The last two were QA-I-60 (the snapshot version)
and QA-I-41 (a group frozen inside a state transaction). Both were fixed in v2.3, and their owners
dropped the markers: resume sends its CONT first, `lease.thaw` gives up after `THAW_LOCK_WAIT_S`
instead of hanging, and the snapshot version is content-based.

## 3. The QA rounds

| round | scope | found | outcome |
|---|---|---|---|
| spec review (`/tmp/ww-team/spec-review.md`) | the v2.0 spec, against the code at `c6ce49f` and today's state | 7 BLOCKER, 17 MAJOR, 30 MINOR, 4 cuts | spec v2.1: every BLOCKER and MAJOR applied, the 30 minors applied, cuts O1 and O2 applied, O3 withdrawn, O4 rejected (§11.5) |
| code review 1 (`/tmp/ww-team/code-review-1.md`) | the foundation, publish-gate, agents, observers, ops | 1 CRITICAL, 17 MAJOR, 36 MINOR | spec v2.2 and the owners' fixes. The foundation held under about 6,500 SIGKILLs in crash fuzzing, 35,075 lease cuts and the mutation checks |
| code review 2a (`/tmp/ww-team/code-review-2a.md`) | the engine and the graph; a randomized fake world driver | 1 CRITICAL (C-1), 10 MAJOR, 13 MINOR | spec v2.3, the orchestrator's rulings, the engine's fixes, validator check 17 |
| round 2b and integration | the runner; qa-integration's 6 suites | the QA-I items (QA-I-02, -05, -06, -40, -41, -60 among them), the runner's 10 RN items | the fixes and the spec text of §11.7 |
| round 2b, verification | the runner's fixes, and mutation testing of its suite | all 10 RN items **fixed**; 102 of 109 mutants killed; four regressions, REG-1 to REG-4 | the orchestrator's rulings, in the spec's §5.4, §6.2, §6.9, §6.10 and §7.3: a capacity wait is a machine park (`rules.human_parked`, REG-3); the unparseable-result and the record questions close by themselves (REG-1, REG-2); resume and move dismiss only `new` manual tasks, and a claim task is withdrawn only while `new` with no `fix/<N>-*` branch (REG-4) |
| verification of the spec review, round 1 and round 2a (`/tmp/ww-team/qa-verification-1-2a.md`) | the 102 findings of those rounds, re-checked against the converged code with the original repros, the mutants and a fresh driver run | first pass: 100 FIXED, M-1 still reproduced (by a human reset after the fix), m-2 rejected by the owner; new problems: 1 CRITICAL (NR-1), 9 MAJOR (NR-2 to NR-10), 13 MINOR (NR-11 to NR-23). **Final totals, on the frozen code: 101 of 102 FIXED, 0 still reproducing, m-2 rejected by its owner and accepted by QA** | the M-1 residue rule and signal 54, a fix for every NR item (§3.1), QA-I-11 and QA-I-12; the spec's §9 rows for every one of them |

**The driver, before the round-2a fixes:** 160 runs and 50,071 decisions. Its probes hit:
- a push that dropped an external commit: 19 runs (C-1);
- a reply citing a stale publication: 9 (M-1);
- a silent wait for the manual slot: 5 (M-4);
- an answered ask's task left open: 157 (m-13);
- the loop's own push called "another writer": 1 (M-2).

Each of these is now pinned by a test (§9, the v2.3 table).

**The driver, re-run for the verification** (40 seeds × 4 policies: `MODEL_FIX` set or unset ×
`E2E_GATE` before-publish or geometry-only; 220 ticks each): 160 runs, **49,958 engine
decisions**, 138,080 per-decision checks and 35,200 per-tick state checks. **143 of 160 runs were
clean.** The 17 others hit two problems, both fixed since:
- M-1's reset path: "Fixed in <sha>" without the fix, 11 hits in 10 runs, and a reply decided or
  run on `round.from_tree`, 8 + 8 runs. The M-1 residue rule (§3.1) closes it.
- NR-5: an answered ask's task left open, 7 runs. The engine's lane rule closes it.

**Zero violations** of everything else the driver probes:
- a push dropping an external commit, the loop's own push called "another writer", an advance
  writing `fork_expect`;
- liveness, I8 (progress) and B1 (a stranded item);
- acting while paused (by role), the publication verdict and the `--expect-remote` oracle;
- a legacy or maintainer task in a round, and I3;
- a visit going down, a closed item moving, a null reason, an early stall.

Against v2.2, the "another writer" loops are gone: refusals 1,566 → 455, publish runs 549 → 187,
publish-update runs 2,194 → 1,427. Take escalations rose 301 → 495 and rebase escalations 5 → 113,
as designed: a moved fork waits for a human (C-1).

**The engine's driver, final run on the frozen code** (after the NR fixes and signal 54): **155 of
160 runs clean**, and zero violations of:
- I8 (progress);
- a force-push over an external commit;
- the loop's own push called "another writer";
- an advance writing `fork_expect`;
- a reply on the round's starting tree.

Its two "Fixed in" hits came from the driver's emulation, which never wrote `round.fix_head`; the
real runner does.

**QA's final independent driver run, on the frozen code:** **160 of 160 runs clean**, about 50,000
engine decisions, every probe and every invariant at 0. QA also confirmed against the real scripts
that every "Fixed in" path is blocked, and that a legitimate round still publishes and cites a sha
that contains the fix.

**Before and after:** v1 ran 255 tests in 13 suites. v2 runs **1521 tests in 30 suites**, all
green with `bash bin/test-all.sh` on 2026-12-02, `docs/plan.md` states the count, and
`test_regressions_docs.py` (F75) checks it.

### 3.1 QA's verification: the new problems and their fixes

Every row is pinned by the test the spec's §9 names for it.

| id | severity | the problem | the fix (owner) |
|---|---|---|---|
| M-1 residue | MAJOR | a human resets the worktree after the fix was accepted; publish-update converges onto the pre-round commit, and reply posts "Fixed in" it | `rules.published_for_round` is False for a publication of `round.from_tree` while a task is `fixed` (tech-lead). The orchestrator's rulings add signal 54, `fix_in_worktree`: HUMAN_ONLY, a precondition of publish-update and of rebase (engine, observers, runner). Accepting a fix records its head and tree (`round.fix_head`, `round.fix_tree`). The fix is in the worktree while `fix_head` is an ancestor of `HEAD`, or `HEAD`'s tree is `fix_tree`, so publish's squash keeps it. An accepted rebase carries it forward only from a head that had it. A round from before the upgrade is judged by tree only. The question names the sha and the two ways out: restore the fix, or abandon the round. Together with the M-1 rule this closes every path on which the fix leaves the worktree, the last being a rebase after a reset, and every publication of the starting tree |
| NR-1 | CRITICAL | `task.py take` re-vouched a fork moved between the decision and its transaction: publish-update then force-pushed over another writer's commit | take never writes `fork_expect`. It re-checks that the head, the fork head and the vouched head are equal, else exit 1 and nothing is taken (observers) |
| NR-2 | MAJOR | a v1-legacy lease made every resume exit 1, for good | `signal` skips the kind, reported, exit 0. The reaper still ends it on pid-gone, pid-reused or a reboot (tech-lead) |
| NR-3 | MAJOR | a capacity wait parked the item for a human | = REG-3: a machine park, `wake_on: "capacity"` (engine, runner, tech-lead) |
| NR-4 | MAJOR | `vouch` mid-round could publish ungated code or drop the round's fix | vouch refuses while a round is open. A move to waiting abandons the round (`round.abandoned`) and gives its tasks back as `new`; then sync and vouch (observers) |
| NR-5 | MAJOR | the heavy lane stepped over an answered ask | an item whose `W:next` is pending for another lane's node is skipped (engine) |
| NR-6 | MAJOR | one record with `issues` not a list crashed every lane | `version_of` skips it, and the engine's shape check reports the record (tech-lead, engine) |
| NR-7, NR-8 | MAJOR | check 17 let `inicia_ronda` sit on any node, and the edge conditions of §4.4 change | check 17 pins `inicia_ronda` to take, and all 41 edges exactly as §4.4 writes them: NR-8 is fully closed (engine) |
| NR-9 | MAJOR | a task the human dismissed made an all-dismissed fix "no progress" | `result_refusal(…, queue=)` counts as decided a round task the item no longer holds: a human dismissed, finished, released or took it (tech-lead). `W:round.outcomes` is never touched, so reply posts nothing for it. The runner's consume and `work.py record` pass the queue |
| NR-10 | MAJOR | the provider-error pattern called an item's bad request a provider failure | no blanket `APIError`, and status codes only as HTTP statuses (agents) |
| NR-11 | MINOR | an unreadable result kept its item busy, unreported | = REG-1: one self-closing question per result (runner) |
| NR-12 | MINOR | a manual record made after the item moved on was applied | refused unless the loop waits for that step: `W:next`, `W:manual[node]` or an open manual task for it (observers). Behind it, the consume archives a manual result the loop never asked for as `stray`, with one question `q-stray-<lease>` (runner) |
| NR-13 | MINOR | `vouch` without a branch exited 6 | exit 1 (observers) |
| NR-14 | MINOR | a retried thaw over-credited deadlines | `thaw --until` ends the frozen time at the first CONT (tech-lead). Resume keeps its first CONT as `cont_at` in the marker and passes it (ops) |
| NR-15 | MINOR | a soft pause over a garbled marker froze every agent | judged: an unreadable marker stays a freeze, the strongest level that loses nothing. `loop_pause.sh` writes its marker atomically, so it never garbles one itself (tech-lead, ops) |
| NR-16, NR-17 | MINOR | the report dropped legacy tasks a human took, and missed the engine's graph fallback | the report reads the queue itself (new and taken) and the engine's graph (ops) |
| NR-18 | MINOR | a stuck pause lock could refuse the emergency stop | `pause --stop` waits 5 s, then stops anyway and exits 1 (ops) |
| NR-19, NR-20 | MINOR | an engine bug was reported as a malformed record, and a failed fork read escalated | an engine error is reported as one, and `fork_expect_known` waits for the next read (engine) |
| NR-21, NR-22 | MINOR | a held TERM could cut the fork read short, and outlast the reaper's grace | a held TERM lets the fork read finish, and is answered at `REAP_GRACE_S` − 5 s at the latest, with what was measured (agents) |
| NR-23 | MINOR | stale or missing §9 rows, and AG-5's self-SIGSTOP still in §6.11 and §7.2 | the rows for OP-1–3, OP-5–7, OP-9–16, OB-6–14 and every NR item. All 407 references of §9 resolve to a test. A frozen wrapper waits (tech-lead) |
| QA-I-11, QA-I-12 | MAJOR | the rebase rule moved the round's fix on the head the rebase started from, so a rebase that dropped the fix carried it forward in name; and a measure taken after a correct rebase read false | an accepted rebase moves `fix_head`/`fix_tree` only when the content check `work.fix_changes_in` holds: the round's diff (`from_head..fix_head`) applies in reverse to the rebased head. It alone decides (observers, qa-integration) |

## 4. Activation runbook (the human, in this order)

Everything below runs on this machine, in `~/Projects/woodwork-orch`. No step deletes anything:
the v1 slot files are archived, never removed.

1. **Stop v1 and keep a copy of its state.**
   ```bash
   bash bin/loop_pause.sh pause                  # writes locks/loop-paused, removes the cron block
   stamp=$(date -u +%Y%m%dT%H%M%SZ)
   mkdir -p ~/woodwork-orch-backup-$stamp
   cp -a state state.json history.jsonl ~/woodwork-orch-backup-$stamp/
   ```
2. **Check the machine and the suite.**
   ```bash
   cp -n config.env.example config.env           # then edit: MODEL_* unset = every agent step is a human's
   bash bin/preflight.sh                         # python >= 3.9, flock, pidfd (UNKNOWN = start-time fallback)
   bash bin/test-all.sh                          # VERDICT: GREEN (30 suites)
   ```
3. **Install the crontab, still paused.**
   ```bash
   bash bin/install_crontab.sh --dry-run         # the block it would write: three lanes and the report
   bash bin/install_crontab.sh                   # "paused: the lanes will run observe nodes only"
   ```
   While the marker exists, only the observe lane's nodes run: snapshot, adopt, triage, select.
   Nothing writes to GitHub and no agent runs.
4. **Watch the first observe ticks.** Either wait for `woodwork-watch` (every 15 minutes), or run
   one by hand: `bash bin/watch.sh`. In order:
   - **snapshot** reads GitHub.
   - **adopt** migrates the 12 v1 slot files. They are archived under `state/archive/slots-v1/`,
     `state/slots/1.json` becomes a free lease, and the work items are made: on today's disk, nine
     `pr-*` at `waiting`, two `issue-*` at `claimed` parked "adopted-branch", and one closed (its
     issue is closed). A v1 slot whose process is still alive becomes a `v1-legacy` lease that is
     never signalled.
   - **triage** sets the legacy cutoff and marks every older finding `legacy` — the 15 tasks v1
     queued and about 33 more.
   - **select** writes its pick.
5. **Check what to expect before going on.**
   ```bash
   python3 bin/work.py list                      # the items and their nodes
   python3 bin/task.py list --legacy --new       # the findings from before v2, for a human
   bash bin/report.sh                            # the whole picture, including policy problems
   python3 bin/workflow.py --next --lane work --json   # what the work lane would do next
   ```
   No fix round starts on a legacy finding. Only CodeRabbit findings newer than the cutoff open
   rounds, and the oldest push goes first.
6. **Let the loop work.** Run `bash bin/loop_pause.sh resume`: CONT, thaw, then the marker goes.
   - From the next work tick, items move through the graph.
   - With no `MODEL_*` set, every agent step (fix, implement, review), every rebase and every claim
     becomes a **manual task**. `bash bin/report.sh` lists them, with the exact `bin/work.py
     record …` command to run when the step is done.
   - Questions (`ask`, escalations) name the command that ends them: `work.py answer`, `work.py
     resume`, `work.py vouch`.
7. **Let a legacy finding into a round:** `python3 bin/task.py promote <id>`. Or fix it by hand,
   or dismiss it with its reason (`python3 bin/task.py dismiss <id> --note "…"`).
8. **Pause at any time:**
   - `bash bin/loop_pause.sh pause` takes no new work;
   - `pause --freeze` also stops the agents' process groups;
   - `pause --stop` terminates them;
   - `bash bin/loop_pause.sh resume` continues, and `bash bin/loop_pause.sh status` says where the
     loop stands.
9. **If something looks wrong,** pause and read `history.jsonl`, `logs/runner-<lane>.log` and the
   question tasks. The v1 state is in the backup of step 1. To go back to v1, restore it, check out
   v1 and reinstall its crontab: v2 deleted nothing.

## 5. Residual risks

- **No real agent run yet.** No provider has credit on this machine, so `dispatch.py` and
  `agent_run.py` are proven with stub agents only. The first real run is the check (D2's manual
  mode covers the wait).
- **The first real GitHub writes happen live.** Publish, reply and the draft-to-ready step have
  only met a stateful `gh` stub and bare repos. They are irreversible on the upstream. The body
  validation, the REST lookup, the fork lease and the exit-6 refusals guard them, but nothing
  replaces the first real round watched by a human.
- **The migration has only run on copies of today's state** (QA's smoke). Step 1's backup is the
  safety net.
- Reading CodeRabbit's text:
  - triage's quote rule ignores markup lines and needs a quote that matches exactly one finding;
  - a change in CodeRabbit's body format could make answers look missing, so findings are re-queued
    — the safe direction.
- **The limits of `docs/known-limits.md`.** All of these are by design or accepted, not bugs:
  - the pidfd fallback;
  - the manual lanes (D3);
  - the legacy findings;
  - the unvouched fork, which needs a human;
  - a draft PR with an open round escalating at the gate;
  - `CLAIM_MODE=local` needing a hand push;
  - the 100-PR page of `claim --check`;
  - an untracked file making every gate unknown;
  - a process frozen inside a transaction (resume sends CONT first);
  - a v1 process, which a pause neither freezes nor stops (NR-2);
  - an unreadable pause marker, which is a freeze (NR-15);
  - the emergency stop proceeding without a stuck pause lock (NR-18).
- **What the "Fixed in" rules cannot see.** Outside a rebase no rule reads the diff. A later
  commit that edits the fix away together with other changes is judged by the gates alone, and
  the `fixed` outcome stands.
- **A manual rebase that drops part of the fix is caught, conservatively.** A human who drops part
  of the fix while resolving a conflict in their own manual rebase is caught by the content check:
  the round's diff no longer applies in reverse to the rebased head. The check escalates
  conservatively, so a resolution that only moved the fix's surrounding lines escalates too, and a
  human looks.
- **A round from before the upgrade is judged by tree only.** A fix accepted before
  `round.fix_head` was recorded is checked only against a return to `round.from_tree`. No v2
  round has run on this machine, so this matters only for a state migrated mid-round.
- **A revert of the fix escalates without naming the cause.** A revert commit that restores the
  starting tree exactly keeps the fix in the history, so signal 54 holds. publish-update then
  converges, makes no progress, and escalates as "exit 0 without progress"; the engine's detail
  says the publication was "before" the round.
- **An implement whose tree did not change is not refused.** That would need a baseline tree per
  manual step, and nothing records one.
- **Python 3.9 and 3.10 were not run here.** This machine runs 3.14; on 3.9/3.10 the lock guard's
  `time.sleep` check is a wrapper rather than the audit event.
