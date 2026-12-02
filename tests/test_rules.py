"""Tests for bin/rules.py - the pure rules several owners share (docs/loop-v2.md §3.2).

A rule two scripts need lives in rules.py once, so the engine, the observers, the agents and the
publisher cannot disagree about it. Nothing here touches the disk or the network.
"""
from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import rules  # noqa: E402  the module under test


def task(tid, kind="coderabbit", pr=340, issue=None, status="new", created="2026-12-01T15:00:00Z",
         stale=False, body="b"):
    return {"id": tid, "kind": kind, "pr": pr, "issue": issue, "status": status,
            "created_at": created, "stale": stale, "body_sha256": body}


ITEM = {"key": "pr-340", "kind": "pr", "pr": 340, "issue": 334, "issues": [334]}


class Keys(unittest.TestCase):
    def test_pr_and_issue_keys(self):
        self.assertEqual(rules.key_for_pr(340), "pr-340")
        self.assertEqual(rules.key_for_issue("299"), "issue-299")

    def test_a_branch_key_is_a_bounded_slug(self):
        self.assertEqual(rules.key_for_branch("fix/334-cutlist-scope"), "branch-fix-334-cutlist-scope")
        self.assertEqual(rules.key_for_branch("Feat/__Odd..Name--"), "branch-feat-odd-name")
        long = rules.key_for_branch("x/" + "a" * 200)
        self.assertLessEqual(len(long), len("branch-") + 56)
        self.assertTrue(rules.valid_key(long))
        with self.assertRaises(ValueError):
            rules.key_for_branch("///")

    def test_valid_key_is_the_work_name_rule(self):
        for good in ("pr-340", "issue-299", "branch-fix-1"):
            self.assertTrue(rules.valid_key(good), good)
        for bad in ("", "p", "PR-340", "pr-340-", "-pr", "pr/340", "../x", "a" * 65):
            self.assertFalse(rules.valid_key(bad), bad)


class Belongs(unittest.TestCase):
    def test_a_task_with_a_pr_belongs_to_that_pr_only(self):
        self.assertTrue(rules.belongs(task("cr-340-1", pr=340), ITEM))
        self.assertFalse(rules.belongs(task("cr-341-1", pr=341), ITEM))

    def test_a_task_on_an_issue_belongs_to_the_item_holding_the_issue(self):
        self.assertTrue(rules.belongs(task("mt-334-1", kind="maintainer", pr=None, issue=334), ITEM))
        self.assertFalse(rules.belongs(task("mt-299-1", kind="maintainer", pr=None, issue=299), ITEM))


class Order(unittest.TestCase):
    def test_task_order_is_stale_last_then_oldest_push_then_created_then_id(self):
        """F70: by PR (oldest push first), then created_at; the id only breaks ties."""
        a = task("cr-9-b", created="2026-12-01T10:00:00Z")
        b = task("cr-9-a", created="2026-12-01T09:00:00Z")
        c = task("cr-1-a", created="2026-12-01T08:00:00Z", stale=True)
        order = sorted([(a, "2026-12-01T05:00:00Z"), (b, "2026-12-01T06:00:00Z"),
                        (c, "2026-12-01T01:00:00Z")], key=lambda tp: rules.task_order(*tp))
        self.assertEqual([t["id"] for t, _ in order], ["cr-9-b", "cr-9-a", "cr-1-a"])
        # without a push date (unknown) a task sorts after the ones that have one
        self.assertLess(rules.task_order(b, "2026-12-01T06:00:00Z"), rules.task_order(b, None))


class BelongsMalformed(unittest.TestCase):
    def test_a_malformed_task_belongs_nowhere_and_never_raises(self):
        """M-9 (round 2a): one task with "pr": "#999" made tasks_ready None for EVERY item."""
        for bad in ({"pr": "#999"}, {"pr": [340]}, {"pr": True}, {"issue": "x"}, {"issue": 3.5},
                    {}, {"pr": None, "issue": None}):
            self.assertIs(rules.belongs(bad, ITEM), False, bad)
        self.assertIs(rules.belongs({"pr": 340}, {"pr": "three-forty"}), False)
        self.assertIs(rules.belongs({"issue": 334}, {"issues": ["x", None, 334]}), True)
        self.assertIs(rules.belongs({"pr": "340"}, ITEM), True, "a digit string is still that pr")
        queue = [{"id": "bad", "kind": "coderabbit", "status": "new", "pr": "#999"},
                 task("cr-340-1", created="2026-12-01T11:00:00Z")]
        self.assertEqual([t["id"] for t in rules.tasks_ready_for(ITEM, queue)], ["cr-340-1"])


class Rounds(unittest.TestCase):
    def test_legacy_tasks_never_enter_a_round(self):
        """B6 (orchestrator decision a): a finding from before the first v2 triage is for a human."""
        queue = [task("cr-340-old", created="2026-12-01T01:00:00Z"),
                 task("cr-340-new", created="2026-12-02T01:00:00Z")]
        queue[0]["legacy"] = True
        self.assertEqual([t["id"] for t in rules.tasks_ready_for(ITEM, queue)], ["cr-340-new"])
        queue[0]["legacy"] = False  # task.py promote
        self.assertEqual([t["id"] for t in rules.tasks_ready_for(ITEM, queue)],
                         ["cr-340-old", "cr-340-new"])

    def test_only_new_coderabbit_tasks_of_the_item_are_ready(self):
        queue = [task("cr-340-2", created="2026-12-01T12:00:00Z"),
                 task("cr-340-1", created="2026-12-01T11:00:00Z"),
                 task("cr-340-3", status="taken"),
                 task("cr-341-1", pr=341),
                 task("man-fix-pr-340-none-v1", kind="manual"),
                 task("q-pr-340-gate-v4", kind="question")]
        self.assertEqual([t["id"] for t in rules.tasks_ready_for(ITEM, queue)],
                         ["cr-340-1", "cr-340-2"])

    def test_maintainer_tasks_never_enter_a_round(self):
        """Q2 (orchestrator, 2026-12-01): a maintainer comment stays for a human."""
        self.assertEqual(rules.TASK_KINDS_FOR_ROUNDS, ("coderabbit",))
        queue = [task("mt-334-1", kind="maintainer", pr=None, issue=334),
                 task("mt-340-1", kind="maintainer", pr=340)]
        self.assertEqual(rules.tasks_ready_for(ITEM, queue), [])

    def test_stale_findings_come_after_fresh_ones(self):
        """F46: an older finding is queued stale and taken last, never dropped."""
        queue = [task("cr-340-old", created="2026-12-01T01:00:00Z", stale=True),
                 task("cr-340-new", created="2026-12-01T20:00:00Z")]
        self.assertEqual([t["id"] for t in rules.tasks_ready_for(ITEM, queue)],
                         ["cr-340-new", "cr-340-old"])


class E2E(unittest.TestCase):
    def test_e2e_required_table(self):
        """F43: one table, and an unknown policy is unknown (None), never 'not required'."""
        src = ["src/cutlist/mod.rs"]
        docs = ["docs/usage.md"]
        cases = [
            ("before-publish", src, True, True), ("before-publish", src, False, False),
            ("before-publish", src, None, None),
            ("every-push", src, True, True), ("every-push", src, False, True),
            ("every-push", None, None, True),
            ("geometry-only", src, True, True), ("geometry-only", docs, True, False),
            ("geometry-only", None, True, None),
            ("never", src, True, None), (None, src, True, None), ("", src, True, None),
            ("before_publish", src, True, None),
        ]
        for policy, files, visible, want in cases:
            with self.subTest(policy=policy, files=files, visible=visible):
                self.assertIs(rules.e2e_required(policy, files, visible), want)

    def test_before_publish_gates_every_visible_push(self):
        """Q1 (orchestrator, 2026-12-01): every push the maintainer sees, fix rounds included."""
        for files in (["src/lib.rs"], ["docs/usage.md"], []):
            self.assertIs(rules.e2e_required("before-publish", files, True), True)

    def test_geometry_paths_follow_the_policy(self):
        self.assertEqual(rules.geometry_globs(None), rules.geometry_globs(""))
        self.assertIn("src/*", rules.geometry_globs(None))
        self.assertEqual(rules.geometry_globs(" docs/* , build.py "), ("docs/*", "build.py"))
        self.assertIs(rules.e2e_required("geometry-only", ["docs/usage.md"], True,
                                         geometry="docs/*"), True)
        self.assertIs(rules.e2e_required("geometry-only", ["src/a/b.rs"], True,
                                         geometry="docs/*"), False)
        # "*" crosses "/": src/* covers a nested file
        self.assertIs(rules.e2e_required("geometry-only", ["src/a/b/c.rs"], True), True)


class Brief(unittest.TestCase):
    def snapshot(self, sha="i" * 64):
        return {"issues": [{"number": 299, "body_sha256": sha}]}

    def test_fix_body_sha_depends_on_the_task_bodies_not_their_order(self):
        queue = [task("cr-340-1", body="x"), task("cr-340-2", body="y")]
        one = rules.fix_body_sha(["cr-340-2", "cr-340-1"], queue)
        self.assertEqual(one, rules.fix_body_sha(["cr-340-1", "cr-340-2"], queue))
        self.assertTrue(one.startswith("sha256:"))
        expected = hashlib.sha256("cr-340-1:x\ncr-340-2:y".encode()).hexdigest()
        self.assertEqual(one, "sha256:" + expected)
        queue[1]["body_sha256"] = "z"
        self.assertNotEqual(one, rules.fix_body_sha(["cr-340-1", "cr-340-2"], queue))

    def test_the_brief_inputs_of_a_fix_round(self):
        item = dict(ITEM, round={"n": 2, "tasks": ["cr-340-1"], "closed_at": None},
                    verdicts={"fast": {"sha": "a" * 40, "verdict": "red"},
                              "e2e": {"sha": "b" * 40, "verdict": "green"}})
        queue = [task("cr-340-1", body="x")]
        answers = {"ask-pr-340-v4": {"subject": "pr-340", "answer": "do it", "consumed_at": "t"},
                   "ask-pr-340-v9": {"subject": "pr-340", "answer": None},
                   "ask-pr-341-v1": {"subject": "pr-341", "answer": "no"}}
        got = rules.brief_inputs(item, queue, {}, answers)
        self.assertEqual(got, {"round": 2, "body": rules.fix_body_sha(["cr-340-1"], queue),
                               "red": {"fast": "a" * 40, "e2e": None, "review": None},
                               "answers": ["ask-pr-340-v4"]})

    def test_the_brief_inputs_of_an_issue(self):
        """F41: a changed issue body changes the inputs, so the brief is stale."""
        item = {"key": "issue-299", "issue": 299, "round": None, "verdicts": {}}
        one = rules.brief_inputs(item, [], self.snapshot("1" * 64), {})
        self.assertEqual(one, {"round": None, "body": "1" * 64,
                               "red": {"fast": None, "e2e": None, "review": None}, "answers": []})
        two = rules.brief_inputs(item, [], self.snapshot("2" * 64), {})
        self.assertNotEqual(one, two)
        closed = dict(ITEM, round={"n": 1, "tasks": ["cr-340-1"], "closed_at": "t"})
        self.assertEqual(rules.brief_inputs(closed, [], {}, {})["round"], None)


class Ids(unittest.TestCase):
    def test_the_ids_of_manual_question_and_ask_records(self):
        self.assertEqual(rules.manual_task_id("fix", "pr-340", "c1418e03e48", 3),
                         "man-fix-pr-340-c1418e0-v3")
        self.assertEqual(rules.manual_task_id("claim", "issue-380", None, 0),
                         "man-claim-issue-380-none-v0")
        self.assertEqual(rules.question_id("pr-340", "gate", 4, 1), "q-pr-340-gate-v4-n1")
        self.assertEqual(rules.question_id("pr-340", "gate", 4, 2), "q-pr-340-gate-v4-n2")
        self.assertEqual(rules.question_id(None, "adopt", 0, 3), "q-adopt-n3")
        self.assertEqual(rules.question_id("pr-340", "gate", 4), "q-pr-340-gate-v4-n1")
        self.assertEqual(rules.ask_id("pr-340", 4), "ask-pr-340-v4")


class Fetch(unittest.TestCase):
    def test_the_one_fetch_of_the_base(self):
        """F38: one argv, so the gate, the publisher and gitfacts fetch the same way."""
        self.assertEqual(rules.fetch_argv("origin", "develop"),
                         ["git", "fetch", "--quiet", "--no-tags", "origin",
                          "+refs/heads/develop:refs/remotes/origin/develop"])

    def test_an_unsafe_remote_or_branch_is_refused(self):
        for remote, branch in (("-oops", "develop"), ("origin", "--upload-pack=x"),
                               ("ori gin", "develop"), ("origin", "dev:elop"), ("", "develop")):
            with self.assertRaises(ValueError):
                rules.fetch_argv(remote, branch)


class Policy(unittest.TestCase):
    def test_defaults_and_model_fix_falls_back_to_model_implement(self):
        pol = rules.policy_from_env({})
        self.assertEqual(pol["SLOTS"], 1)
        self.assertEqual(pol["MAX_OPEN_PRS"], 6)
        self.assertEqual(pol["E2E_GATE"], "before-publish")
        self.assertEqual(pol["E2E_GEOMETRY_PATHS"], rules.DEFAULT_GEOMETRY_PATHS)
        self.assertIsNone(pol["MODEL_FIX"])
        self.assertIsNone(pol["MODEL_IMPLEMENT"])
        self.assertEqual(rules.policy_from_env({"MODEL_IMPLEMENT": "p/m"})["MODEL_FIX"], "p/m")
        self.assertEqual(rules.policy_from_env({"MODEL_IMPLEMENT": "p/m",
                                                "MODEL_FIX": "q/n"})["MODEL_FIX"], "q/n")

    def test_numbers_are_numbers_and_a_bad_one_keeps_its_default(self):
        pol = rules.policy_from_env({"SLOTS": "2", "SNAPSHOT_MAX_AGE_MIN": "7.5",
                                     "ROUNDS_MAX": "lots"})
        self.assertEqual(pol["SLOTS"], 2)
        self.assertEqual(pol["SNAPSHOT_MAX_AGE_MIN"], 7.5)
        self.assertEqual(pol["ROUNDS_MAX"], 6)

    def test_every_policy_key_of_the_spec_is_recorded(self):
        keys = set(rules.policy_from_env({}))
        for k in ("SLOTS", "MAX_OPEN_PRS", "MAX_TURNS", "MANIFEST_CAP", "E2E_GATE", "CLAIM_MODE",
                  "MODEL_IMPLEMENT", "MODEL_REVIEW", "MODEL_TRIAGE", "MODEL_FIX", "DISPATCH_NUDGES",
                  "AGENT_TURN_TIMEOUT_S", "ROUND_TASKS_MAX", "ROUNDS_MAX", "CLAIM_IDLE_DAYS",
                  "SNAPSHOT_MAX_AGE_MIN", "PROVIDER_MANUAL_AFTER", "E2E_TEST_JOBS",
                  "E2E_GEOMETRY_PATHS"):
            self.assertIn(k, keys)


class Statuses(unittest.TestCase):
    def test_terminal_and_done_statuses(self):
        self.assertEqual(rules.DONE_OK, {"DONE", "DONE_WITH_CONCERNS"})
        self.assertEqual(rules.TERMINAL, rules.DONE_OK | {"BLOCKED", "NEEDS_CONTEXT"})



# --------------------------------------------------------------------------- spec v2.1

def fix_item(**over):
    item = {"key": "pr-340", "pr": 340, "issue": 334, "issues": [334], "visit": 4,
            "round": {"n": 1, "tasks": ["cr-340-1", "cr-340-2"], "from_head": "a" * 40,
                      "outcomes": {}, "closed_at": None},
            "verdicts": {}, "manual": {}}
    item.update(over)
    return item


def result(**over):
    res = {"visit": 5, "status": "DONE", "head": "b" * 40, "dirty": False, "kind": "manual",
           "tasks": {"cr-340-1": {"outcome": "fixed"}, "cr-340-2": {"outcome": "fixed"}}}
    res.update(over)
    return res


class Reports(unittest.TestCase):
    """The one report-naming rule (Minor 21): agent_run.py and work.py record file with it."""

    def test_the_brief_path_the_visit_name_and_the_free_suffixes(self):
        base = Path("/orch/reports/work/pr-340")
        self.assertEqual(rules.report_path(base, 1, "fix"), base / "r1-fix.md")
        self.assertEqual(rules.report_path(base, None, "implement"), base / "r0-implement.md")
        taken = {base / "r1-fix-v5.md", base / "r1-fix-v5-2.md"}
        self.assertEqual(rules.report_path(base, 1, "fix", 5, lambda p: False), base / "r1-fix-v5.md")
        self.assertEqual(rules.report_path(base, 1, "fix", 5, taken.__contains__),
                         base / "r1-fix-v5-3.md")

    def test_an_orphan_is_named_by_its_utc_time(self):
        base = Path("/orch/reports/work/pr-340")
        at = 1_800_000_000.0                                # 2027-01-15T08:00:00Z
        self.assertEqual(rules.report_path(base, 2, "fix", orphan_at=at, exists=lambda p: False),
                         base / "r2-fix-orphan-20270115T080000.md")
        taken = {base / "r2-fix-orphan-20270115T080000.md"}
        self.assertEqual(rules.report_path(base, 2, "fix", orphan_at=at, exists=taken.__contains__),
                         base / "r2-fix-orphan-20270115T080000-2.md")

    def test_bad_arguments_are_refused(self):
        base = Path("/x")
        for bad in (("../fix", 1, None), ("fix", -1, None), ("fix", 1, -2)):
            with self.assertRaises(ValueError, msg=bad):
                rules.report_path(base, bad[1], bad[0], bad[2])
        with self.assertRaises(ValueError):
            rules.report_path(base, 1, "fix", 3, orphan_at=1.0)   # one or the other


class PublishedForRound(unittest.TestCase):
    """M-1 (round 2a): one round-aware rule for "this round's fix was published", shared by the
    engine (signal 50 while a round is open), reply.py and task.py done."""

    def item(self, **over):
        item = {"head_tree": "t" * 40,
                "round": {"n": 1, "taken_at": "2026-12-01T18:58:00Z", "closed_at": None},
                "published": {"sha": "p" * 40, "tree": "t" * 40, "at": "2026-12-01T19:30:00Z"}}
        item.update(over)
        return item

    def test_a_publication_of_this_round_for_this_tree(self):
        self.assertIs(rules.published_for_round(self.item()), True)

    def test_a_publication_from_before_the_round_does_not_count(self):
        before = {"sha": "p" * 40, "tree": "t" * 40, "at": "2026-12-01T18:00:00Z"}
        self.assertIs(rules.published_for_round(self.item(published=before)), False)

    def test_another_tree_or_no_publication_does_not_count(self):
        self.assertIs(rules.published_for_round(self.item(head_tree="u" * 40)), False)
        self.assertIs(rules.published_for_round(self.item(published=None)), False)

    def test_unknown_inputs_are_unknown(self):
        self.assertIsNone(rules.published_for_round(self.item(head_tree=None)))
        self.assertIsNone(rules.published_for_round(self.item(round={"n": 1, "closed_at": None})))
        bad = {"sha": "p" * 40, "tree": "t" * 40, "at": "yesterday"}
        self.assertIsNone(rules.published_for_round(self.item(published=bad)))

    def test_a_fixed_round_published_with_its_starting_tree_published_nothing(self):
        """M-1 residue (QA's verification): the fix was accepted, then a human ran `git reset
        --hard P`; publish-update converged onto P and recorded it. While a task is `fixed`, a
        publication of the round's starting tree carries no fix: False, so reply never posts
        "Fixed in P"."""
        rnd = {"n": 1, "taken_at": "2026-12-01T18:58:00Z", "closed_at": None,
               "from_tree": "t" * 40, "outcomes": {"cr-340-1": {"outcome": "fixed"}}}
        self.assertIs(rules.published_for_round(self.item(round=rnd)), False)
        dismissed = dict(rnd, outcomes={"cr-340-1": {"outcome": "dismissed", "note": "x"}})
        self.assertIs(rules.published_for_round(self.item(round=dismissed)), True,
                      "nothing claims a fix: the same tree is fine")
        moved = dict(rnd, from_tree="s" * 40)
        self.assertIs(rules.published_for_round(self.item(round=moved)), True)

    def test_no_open_round_is_false(self):
        closed = {"n": 1, "taken_at": "2026-12-01T18:58:00Z", "closed_at": "2026-12-01T20:00:00Z"}
        self.assertIs(rules.published_for_round(self.item(round=closed)), False)
        self.assertIs(rules.published_for_round(self.item(round=None)), False)


class HumanPark(unittest.TestCase):
    """The one human-park rule (M6, v2.3), shared by the engine and the runner: only the parks the
    loop itself ends are machine parks; any other wake_on - human, missing, unknown - is a
    human's, ended only by work.py resume. REG-3: a capacity wait is a machine park."""

    def test_the_machine_wakes(self):
        self.assertEqual(rules.MACHINE_WAKES, ("result", "answer", "cooldown", "capacity"))
        for wake in rules.MACHINE_WAKES:
            self.assertIs(rules.human_parked({"reason": "x", "wake_on": wake}), False, wake)

    def test_everything_else_is_a_human_park(self):
        for parked in ({"wake_on": "human"}, {"wake_on": None}, {"reason": "x"},
                       {"wake_on": "someday"}, {"wake_on": ["result"]}):
            self.assertIs(rules.human_parked(parked), True, parked)

    def test_not_parked_is_no_park(self):
        for parked in (None, {}, "", []):
            self.assertIs(rules.human_parked(parked), False, parked)


class PauseRefusal(unittest.TestCase):
    """M-5 (round 2a): while paused, an agent node and a GitHub-writing node are refused by ROLE,
    whatever their efecto label says."""

    def test_roles_are_refused_whatever_the_label(self):
        self.assertIsNotNone(rules.pause_refusal({"id": "fix", "kind": "agent", "efecto": "observa"}))
        for node in ({"id": "publish", "script": "bin/publish.py", "efecto": "observa"},
                     {"id": "publish-update", "script": "bin/publish.py", "efecto": "observa"},
                     {"id": "reply", "script": "bin/reply.py", "efecto": "observa"},
                     {"id": "close", "script": "bin/close.py", "efecto": "observa"},
                     {"id": "claim", "script": None, "efecto": "observa"},
                     {"id": "renamed", "script": "/orch/bin/publish.py", "efecto": "observa"}):
            self.assertIsNotNone(rules.pause_refusal(node), node)

    def test_the_label_still_counts_and_observers_run(self):
        self.assertIsNotNone(rules.pause_refusal({"id": "gate", "script": "bin/gate.py",
                                                  "efecto": "local"}))
        for node in ({"id": "snapshot", "script": "bin/snapshot.py", "efecto": "observa"},
                     {"id": "triage", "script": "bin/triage.py", "efecto": "observa"},
                     {"id": "waiting", "kind": "reposo", "efecto": "observa"}):
            self.assertIsNone(rules.pause_refusal(node), node)


class CronRegister(unittest.TestCase):
    """m-9 (round 2a): one parser of bin/crons.txt for the validator and the installer."""

    def test_the_register_lines(self):
        text = ('# a comment\n\nwoodwork-watch "*/15 * * * *" bin/watch.sh\n'
                'woodwork-report 0 16 * * * bin/report.sh\n')
        self.assertEqual(rules.parse_cron_register(text),
                         [("woodwork-watch", "*/15 * * * *", "bin/watch.sh"),
                          ("woodwork-report", "0 16 * * *", "bin/report.sh")])

    def test_what_the_installer_refuses_is_refused(self):
        for bad in ('a "*/5 * * * *" bin/a.sh\na "*/5 * * * *" bin/b.sh\n',   # twice
                    'a "*/5 * * *" bin/a.sh\n',                                # four fields
                    'a "*/5 * * * *" bin/a.sh  # why\n',                       # trailing comment
                    'A "*/5 * * * *" bin/a.sh\n',                              # the name
                    'a "*/5 * * * *" /abs/a.sh\n', 'a "*/5 * * * *" ../a.sh\n',
                    'a "*/5 * * * *" bin/a%.sh\n', 'a "*/5 * * * *\n', "# nothing\n"):
            with self.assertRaises(ValueError, msg=bad):
                rules.parse_cron_register(bad)


class Refusal(unittest.TestCase):
    """B2: one acceptance rule for an agent's or a human's result, used by work.py and the runner."""

    def test_a_fix_that_moved_the_branch_is_accepted(self):
        self.assertIsNone(rules.result_refusal("fix", result(), fix_item()))

    def test_no_progress_is_measured_against_the_round_start_not_the_last_measure(self):
        """The human's commit was already measured into W:head: progress still holds."""
        item = fix_item(head="b" * 40)
        self.assertIsNone(rules.result_refusal("fix", result(head="b" * 40), item))
        why = rules.result_refusal("fix", result(head="a" * 40), item)
        self.assertIn("no progress", why)

    def test_a_fix_that_only_dismisses_needs_no_commit(self):
        dismissed = {"cr-340-1": {"outcome": "dismissed", "note": "x"},
                     "cr-340-2": {"outcome": "dismissed", "note": "y"}}
        self.assertIsNone(rules.result_refusal("fix", result(head="a" * 40, tasks=dismissed),
                                               fix_item()))
        one = {"cr-340-1": {"outcome": "dismissed", "note": "x"}}
        self.assertIn("no progress", rules.result_refusal("fix", result(head="a" * 40, tasks=one),
                                                          fix_item()))

    def test_a_second_fix_must_move_past_the_red_verdict(self):
        item = fix_item(verdicts={"fast": {"sha": "b" * 40, "verdict": "red"}})
        self.assertIn("no progress", rules.result_refusal("fix", result(head="b" * 40), item))
        self.assertIsNone(rules.result_refusal("fix", result(head="c" * 40), item))

    def test_a_done_whose_head_or_tree_state_was_never_measured_is_refused(self):
        """FD-2: an unknown head is not progress and an unknown dirtiness is not clean."""
        for node in ("fix", "implement", "review", "rebase"):
            for unmeasured in (result(head=None), result(dirty=None), result(head=None, dirty=None),
                               {k: v for k, v in result().items() if k != "dirty"}):
                why = rules.result_refusal(node, unmeasured, fix_item())
                self.assertIsNotNone(why, (node, unmeasured))
                self.assertIn("not measured", why)
        blocked = result(status="BLOCKED", head=None, dirty=None)
        self.assertIsNone(rules.result_refusal("fix", blocked, fix_item()),
                          "a question needs no measurement")

    def test_a_done_review_without_a_verdict_is_refused(self):
        """The runner's request: a review that is done must carry its VERDICT (green|red), for an
        agent's result and a manual record alike. A blocked review needs none."""
        item = fix_item(manual={"review": {"sha": "b" * 40}})
        why = rules.result_refusal("review", result(head="b" * 40, verdict=None), item)
        self.assertIn("no verdict", why)
        self.assertIn("no verdict", rules.result_refusal("review", result(head="b" * 40), item))
        self.assertIsNone(rules.result_refusal("review", result(head="b" * 40, verdict="red"), item))
        blocked = result(status="BLOCKED", head="b" * 40, verdict=None)
        self.assertIsNone(rules.result_refusal("review", blocked, item))

    def test_a_human_dismissal_in_the_queue_counts_as_decided(self):
        """NR-9: task.py dismiss writes the queue only. A fix result with no commit whose agent
        dismissed what was left is acceptable when every round task is dismissed - by the agent
        or by a human (the queue's status)."""
        item = fix_item()
        agent = {"cr-340-1": {"outcome": "dismissed", "note": "already fine"}}
        res = result(head="a" * 40, tasks=agent)
        self.assertIn("no progress", rules.result_refusal("fix", res, item))
        queue = [{"id": "cr-340-1", "status": "taken"}, {"id": "cr-340-2", "status": "dismissed"}]
        self.assertIsNone(rules.result_refusal("fix", res, item, queue=queue))
        undecided = [{"id": "cr-340-2", "status": "taken"}]
        self.assertIn("no progress", rules.result_refusal("fix", res, item, queue=undecided))

    def test_a_round_task_the_item_no_longer_holds_counts_as_decided(self):
        """NR-9, the coordinator's ruling: a round task the queue no longer has taken by this
        item - dismissed or done by a human, given back (new), taken over by a human - counts as
        decided. The rule lives here, never in task.py: W:round.outcomes stays the agent's, so
        reply.py never posts "Not changed" on a finding a human dismissed. A task the queue
        lacks, or one taken with no holder named, is still the item's."""
        item = fix_item()
        agent = {"cr-340-1": {"outcome": "dismissed", "note": "already fine"}}
        res = result(head="a" * 40, tasks=agent)
        mine = {"id": "cr-340-1", "status": "taken", "taken_by": "pr-340"}
        for gone in ({"status": "dismissed", "taken_by": None}, {"status": "done", "taken_by": None},
                     {"status": "new", "taken_by": None}, {"status": "taken", "taken_by": "humano"}):
            queue = [mine, {"id": "cr-340-2", **gone}]
            self.assertIsNone(rules.result_refusal("fix", res, item, queue=queue), gone)
        for held in ({"status": "taken", "taken_by": "pr-340"}, {"status": "taken"},
                     {"status": "taken", "taken_by": ""}):
            queue = [mine, {"id": "cr-340-2", **held}]
            self.assertIn("no progress", rules.result_refusal("fix", res, item, queue=queue), held)
        self.assertIn("no progress", rules.result_refusal("fix", res, item, queue=[mine]),
                      "a task the queue lacks is not known to be given up")
        self.assertIn("no progress", rules.result_refusal("fix", res, item),
                      "no queue, no knowledge: the outcomes alone decide")
        # the revert path (M-1's from_tree) counts the same way
        reverted = fix_item(round=dict(fix_item()["round"], from_tree="f" * 40))
        back = result(head="c" * 40, tree="f" * 40, tasks=agent)
        given_back = [mine, {"id": "cr-340-2", "status": "new"}]
        self.assertIn("no progress", rules.result_refusal("fix", back, reverted, queue=[mine]))
        self.assertIsNone(rules.result_refusal("fix", back, reverted, queue=given_back))
        # an item record with no key: only a closed or given-back task is known to be gone
        keyless = {k: v for k, v in item.items() if k != "key"}
        humans = [mine, {"id": "cr-340-2", "status": "taken", "taken_by": "humano"}]
        self.assertIn("no progress", rules.result_refusal("fix", res, keyless, queue=humans))
        self.assertIsNone(rules.result_refusal("fix", res, keyless,
                                               queue=[mine, {"id": "cr-340-2", "status": "done"}]))

    def test_an_implement_whose_fork_was_not_read_is_refused(self):
        """M-2 (round 2a): PG-1 must never be skipped silently; the record is made again once
        the fork can be read."""
        item = fix_item(manual={"implement": {"sha": "a" * 40}})
        unread = result(head="b" * 40, fork_read=False, fork_head=None)
        self.assertIn("fork not read", rules.result_refusal("implement", unread, item))
        read = result(head="b" * 40, fork_read=True, fork_head="b" * 40)
        self.assertIsNone(rules.result_refusal("implement", read, item))
        self.assertIsNone(rules.result_refusal("fix", dict(result(), fork_read=False), fix_item()),
                          "only implement vouches for its push")

    def test_a_fix_that_returns_to_the_rounds_starting_tree_is_no_progress(self):
        """M-1 (round 2a): a revert is a new sha with the old tree: no fix, unless all dismissed."""
        item = fix_item(round={"n": 1, "tasks": ["cr-340-1", "cr-340-2"], "from_head": "a" * 40,
                               "from_tree": "f" * 40, "outcomes": {}, "closed_at": None})
        why = rules.result_refusal("fix", result(head="c" * 40, tree="f" * 40), item)
        self.assertIn("no progress", why)
        self.assertIsNone(rules.result_refusal("fix", result(head="c" * 40, tree="g" * 40), item))
        dismissed = {"cr-340-1": {"outcome": "dismissed", "note": "x"},
                     "cr-340-2": {"outcome": "dismissed", "note": "y"}}
        self.assertIsNone(rules.result_refusal(
            "fix", result(head="c" * 40, tree="f" * 40, tasks=dismissed), item))

    def test_dirty_wrong_visit_and_a_non_outcome_are_refused(self):
        self.assertIn("dirty", rules.result_refusal("fix", result(dirty=True), fix_item()))
        self.assertIn("visit", rules.result_refusal("fix", result(visit=4), fix_item()))
        self.assertIn("not an outcome", rules.result_refusal("fix", result(status=None), fix_item()))

    def test_blocked_is_an_outcome_of_fix_but_not_of_rebase(self):
        self.assertIsNone(rules.result_refusal("fix", result(status="BLOCKED", head="a" * 40),
                                               fix_item()))
        self.assertIsNone(rules.result_refusal("fix", result(status="NEEDS_CONTEXT", dirty=True),
                                               fix_item()), "a question survives a dirty tree")
        item = fix_item(manual={"rebase": {"sha": "a" * 40}})
        self.assertIn("rebase", rules.result_refusal("rebase", result(status="BLOCKED"), item))
        self.assertIn("did not move",
                      rules.result_refusal("rebase", result(head="a" * 40), item))
        self.assertIsNone(rules.result_refusal("rebase", result(head="d" * 40), item))

    def test_implement_baselines_and_a_review_must_not_write(self):
        item = fix_item(round=None, manual={"implement": {"sha": "a" * 40},
                                            "review": {"sha": "a" * 40}})
        self.assertIn("no progress", rules.result_refusal("implement", result(head="a" * 40), item))
        self.assertIsNone(rules.result_refusal("implement", result(head="e" * 40), item))
        agent = result(head="f" * 40, kind="agent", head_before="f" * 40)
        self.assertIn("no progress", rules.result_refusal("implement", agent, item))
        self.assertIsNone(rules.result_refusal("review", result(head="a" * 40, verdict="green"),
                                               item))
        self.assertIn("must not change",
                      rules.result_refusal("review", result(head="9" * 40, verdict="green"), item))


class ManualIds(unittest.TestCase):
    def test_a_retry_gets_its_own_id(self):
        """B2/M7: a closed task never blocks a new one for the same step."""
        base = rules.manual_task_id("fix", "pr-340", "c1418e03", 3)
        self.assertEqual(base, "man-fix-pr-340-c1418e0-v3")
        self.assertEqual(rules.manual_task_id("fix", "pr-340", "c1418e03", 3, retry=0), base)
        self.assertEqual(rules.manual_task_id("fix", "pr-340", "c1418e03", 3, retry=2),
                         base + "-r2")


class Provider(unittest.TestCase):
    """M7: one definition of a cooling provider, and one of when its manual task may go."""
    POLICY = {"PROVIDER_MANUAL_AFTER": 3, "BACKOFF_BASE_S": 60}
    NOW = 1_800_000_000.0

    def entry(self, failures, until_delta, escalated=False):
        import time as _t
        until = _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(self.NOW + until_delta))
        return {"failures": failures, "until": until, "escalated": escalated}

    def test_cooling_needs_enough_failures_and_a_live_backoff(self):
        self.assertFalse(rules.provider_cooling(None, self.POLICY, self.NOW))
        self.assertFalse(rules.provider_cooling(self.entry(2, 100), self.POLICY, self.NOW))
        self.assertTrue(rules.provider_cooling(self.entry(3, 100), self.POLICY, self.NOW))
        self.assertFalse(rules.provider_cooling(self.entry(3, -1), self.POLICY, self.NOW))
        self.assertTrue(rules.provider_cooling(self.entry(9, -500, escalated=True), self.POLICY,
                                               self.NOW))

    def test_a_manual_task_is_withdrawn_only_once_the_provider_settled(self):
        self.assertTrue(rules.provider_withdrawable(None, self.POLICY, self.NOW))
        self.assertFalse(rules.provider_withdrawable(self.entry(3, 100), self.POLICY, self.NOW))
        self.assertFalse(rules.provider_withdrawable(self.entry(3, -30), self.POLICY, self.NOW))
        self.assertTrue(rules.provider_withdrawable(self.entry(3, -61), self.POLICY, self.NOW))
        self.assertFalse(rules.provider_withdrawable(self.entry(3, -999, escalated=True),
                                                     self.POLICY, self.NOW))


class PolicyProblems(unittest.TestCase):
    """B7: a policy the loop cannot run on is a question for a human, not a silent stall."""

    def test_a_clean_environment_has_no_problem(self):
        self.assertEqual(rules.policy_problems({}), [])
        self.assertEqual(rules.policy_problems({"E2E_GATE": "every-push", "SLOTS": "2",
                                                "CLAIM_MODE": "local"}), [])

    def test_unknown_enums_bad_numbers_and_out_of_range_values(self):
        problems = rules.policy_problems({"E2E_GATE": "before_publish", "CLAIM_MODE": "pr",
                                          "SLOTS": "two", "MANUAL_SLOTS": "0",
                                          "SNAPSHOT_MAX_AGE_MIN": "-1"})
        text = "\n".join(problems)
        self.assertEqual(len(problems), 5, text)
        for key in ("E2E_GATE", "CLAIM_MODE", "SLOTS", "MANUAL_SLOTS", "SNAPSHOT_MAX_AGE_MIN"):
            self.assertIn(key, text)

    def test_the_new_policy_keys_have_defaults(self):
        pol = rules.policy_from_env({})
        self.assertEqual((pol["MANUAL_SLOTS"], pol["STALL_AFTER_S"], pol["TRIAGE_MAX_AGE_MIN"],
                          pol["BACKOFF_BASE_S"]), (1, 1800, 60, 60))


class Dirty(unittest.TestCase):
    def test_one_definition_of_dirty(self):
        """M13: publish, gate, gate_e2e, agent_run and work.measure all run this argv."""
        self.assertEqual(rules.DIRTY_ARGV,
                         ["git", "status", "--porcelain", "--untracked-files=normal"])

    def test_porcelain_lines_split_into_tracked_and_untracked(self):
        out = " M src/lib.rs\n?? stray.txt\nR  old.rs -> new.rs\n\n?? dir/x\n"
        self.assertEqual(rules.parse_porcelain(out),
                         {"tracked": ["src/lib.rs", "new.rs"], "untracked": ["stray.txt", "dir/x"]})
        self.assertEqual(rules.parse_porcelain(""), {"tracked": [], "untracked": []})


class Sources(unittest.TestCase):
    def test_the_source_of_a_task_and_the_fallback_for_old_ones(self):
        """M9: reply and brief route by source, never by the id prefix."""
        self.assertEqual(rules.task_source({"id": "cr-1-2", "source": "conversation",
                                            "path": "x"}), "conversation")
        self.assertEqual(rules.task_source({"id": "crrev-1-2"}), "review")
        self.assertEqual(rules.task_source({"id": "cr-1-2", "path": "src/a.rs"}), "inline")
        self.assertEqual(rules.task_source({"id": "cr-1-2", "path": None}), "conversation")

    def test_the_heavy_build_lock_is_one_path(self):
        """publish-gate's request: gate_e2e and the heavy lane name one lock file."""
        self.assertEqual(rules.HEAVY_LOCK, "locks/heavy-build")

    def test_the_fetch_lock_is_one_path(self):
        self.assertEqual(rules.FETCH_LOCK, "locks/git-fetch.lock")


class ManualModel(unittest.TestCase):
    def test_the_literal_manual_forces_one_agent_node_manual(self):
        """Ops note (orchestrator): MODEL_FIX=manual keeps fix manual while implement runs on a model."""
        pol = rules.policy_from_env({"MODEL_IMPLEMENT": "p/m", "MODEL_FIX": "manual"})
        self.assertEqual(pol["MODEL_FIX"], "manual")
        self.assertIsNone(rules.agent_model(pol, "MODEL_FIX"))
        self.assertEqual(rules.agent_model(pol, "MODEL_IMPLEMENT"), "p/m")
        self.assertIsNone(rules.agent_model(rules.policy_from_env({}), "MODEL_FIX"))
        both = rules.policy_from_env({"MODEL_IMPLEMENT": "manual"})
        self.assertEqual(both["MODEL_FIX"], "manual", "fix follows implement, manual included")
        self.assertIsNone(rules.agent_model({"MODEL_REVIEW": " MANUAL "}, "MODEL_REVIEW"))


class RefusalKeywords(unittest.TestCase):
    def test_the_deprecated_keyword_form_applies_the_same_rule(self):
        refuse = rules.result_refusal
        self.assertIsNone(refuse("fix", "DONE", dirty=False, progress=True, outcomes={},
                                 round_tasks=["a"]))
        self.assertIn("no progress", refuse("fix", "DONE", dirty=False, progress=False,
                                            outcomes={}, round_tasks=["a"]))
        self.assertIsNone(refuse("fix", "DONE", dirty=False, progress=False,
                                 outcomes={"a": {"outcome": "dismissed", "note": "x"}},
                                 round_tasks=["a"]))
        self.assertIn("dirty", refuse("implement", "DONE", dirty=True, progress=True,
                                      outcomes={}, round_tasks=[]))
        self.assertIn("no progress", refuse("implement", "DONE", dirty=False, progress=None,
                                            outcomes={}, round_tasks=[]))
        self.assertIsNone(refuse("fix", "BLOCKED", dirty=False, progress=False, outcomes={},
                                 round_tasks=["a"]))

if __name__ == "__main__":
    unittest.main(verbosity=2)
