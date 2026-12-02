#!/usr/bin/env python3
"""Tests for the fast gate (bin/gate.py), v2: docs/loop-v2.md §7.1 steps 1-7 (F35, F38, F39, N5,
F71's delta, F37's verdict file) and the QA amendments M11 (the branch) and M13 (dirty is unknown).

The runner is injected: no cargo, no git, no network. It answers by the exact command line (a list
of answers is consumed in order: HEAD before and after the checks), and it records the env of every
call. The rule under test is the one that cost the other orchestrator the most: a check that could
not run is UNKNOWN, never a red and never a green - and a verdict belongs to ONE commit.
"""
import contextlib
import fcntl
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import budget  # noqa: E402
import gate  # noqa: E402
import rules  # noqa: E402

HELP = ("https://github.com/TomasDJo/solidcraft-woodwork/blob/main/docs/usage.md"
        "#edit-a-cabinet")
BASE = "b" * 40        # origin/develop, fetched
SHA0 = "a" * 40        # HEAD when the gate starts
TREE0 = "c" * 40
MB = "d" * 40          # merge-base(BASE, SHA0)
SHA1 = "e" * 40        # HEAD after a second writer committed
BRANCH = "fix/334-cutlist-scope"

FETCH = "git fetch --quiet --no-tags origin +refs/heads/develop:refs/remotes/origin/develop"
REV_BASE = "git rev-parse --verify --quiet refs/remotes/origin/develop^{commit}"
REV_HEAD = "git rev-parse --verify --quiet HEAD^{commit}"
REV_TREE = f"git rev-parse --verify --quiet {SHA0}^{{tree}}"
DIRTY = " ".join(rules.DIRTY_ARGV)
ON_BRANCH = "git symbolic-ref --short HEAD"
MERGE_BASE = f"git merge-base {BASE} {SHA0}"
FILES = f"git diff --name-only -z --no-renames {MB} {SHA0}"
BEHIND = f"git rev-list --count {SHA0}..{BASE}"
CARGO = ("cargo fmt --check", "cargo clippy --all-targets -- -D warnings", "cargo test --quiet")


def manifest(version="0.6.0", extra=0):
    m = {"version": version,
         "runtime": {"entries": [
             {"name": "settings-general",
              "input_schema": {"properties": {
                  "about": {"oneOf": [{"title": "Woodwork"}]},
                  "tool": {"x-solidcraft-help": HELP}}}},
         ]}}
    if extra:
        m["upstream_growth"] = "x" * extra  # bytes the base gained after the branch left it
    return m


def facts(files=("src/lib.rs",), behind=0, **over):
    """The git answers of a clean worktree on BRANCH at SHA0, MB ahead of nothing."""
    replies = {
        FETCH: (0, ""), REV_BASE: (0, BASE + "\n"), REV_HEAD: (0, SHA0 + "\n"),
        REV_TREE: (0, TREE0 + "\n"), DIRTY: (0, ""), ON_BRANCH: (0, BRANCH + "\n"),
        MERGE_BASE: (0, MB + "\n"), FILES: (0, "".join(f + "\0" for f in files)),
        BEHIND: (0, f"{behind}\n"),
    }
    replies.update(over)
    return replies


class Fake:
    """A runner that answers by the exact command line. Anything unlisted succeeds, silently."""

    def __init__(self, replies=None, hook=None):
        self.replies = dict(replies or {})
        self.seen = []
        self.envs = []
        self.hook = hook

    def __call__(self, argv, cwd, env=None, timeout=None):
        key = " ".join(argv)
        self.seen.append(key)
        self.envs.append((key, dict(env or {})))
        if self.hook:
            self.hook(key)
        reply = self.replies.get(key, (0, ""))
        if isinstance(reply, list):
            return reply.pop(0) if len(reply) > 1 else reply[0]
        return reply


class GateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ww-gate-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.orch = root / "orch"
        self.orch.mkdir()
        saved = os.environ.get("ORCH_DIR")
        os.environ["ORCH_DIR"] = str(self.orch)
        self.addCleanup(lambda: os.environ.__setitem__("ORCH_DIR", saved) if saved is not None
                        else os.environ.pop("ORCH_DIR", None))
        self.assertEqual(Path(os.environ["ORCH_DIR"]).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        self.wt = root / "wt"
        (self.wt / "docs").mkdir(parents=True)
        (self.wt / "docs" / "usage.md").write_text("## Edit a cabinet\n", encoding="utf-8")
        (self.wt / "plugin.json").write_text(json.dumps(manifest()), encoding="utf-8")

    def run_gate(self, replies=None, cap=None, only=None, files=("src/lib.rs",), behind=0,
                 hook=None, **kw):
        fake = Fake(facts(files, behind, **(replies or {})), hook=hook)
        res = gate.run_gate(self.wt, base="origin/develop", run=fake,
                            cap=cap if cap is not None else 10 ** 6, only=only, **kw)
        return res, fake

    def cli(self, *argv, replies=None, files=("src/lib.rs",)):
        fake = Fake(facts(files, **(replies or {})))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = gate.main(["--worktree", str(self.wt), *argv], run=fake)
        return rc, out.getvalue(), fake

    def status(self, res, name):
        return next(c["status"] for c in res["checks"] if c["check"] == name)

    def detail(self, res, name):
        return next(c["detail"] for c in res["checks"] if c["check"] == name)

    def read_state(self, name):
        path = self.orch / "state" / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def history(self):
        path = self.orch / "history.jsonl"
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()
                if l.strip()] if path.exists() else []

    def write_item(self, key, **fields):
        path = self.orch / "state" / "work" / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict({"schema": 1, "key": key, "branch": BRANCH}, **fields)),
                        encoding="utf-8")


# --- the v1 checks, against the merge-base ------------------------------------------------------

class Checks(GateTest):
    def test_all_green(self):
        res, _ = self.run_gate()
        self.assertEqual(res["verdict"], "green", res)
        self.assertEqual(res["failed"], [])

    def test_the_sha_and_tree_are_read_from_the_worktree(self):
        res, _ = self.run_gate()
        self.assertEqual((res["sha"], res["tree"]), (SHA0, TREE0))

    def test_a_failing_fmt_is_red(self):
        res, _ = self.run_gate({"cargo fmt --check": (1, "Diff in src/lib.rs")})
        self.assertEqual(res["verdict"], "red")
        self.assertEqual(res["failed"], ["fmt"])
        self.assertIn("Diff in src/lib.rs", " ".join(
            next(c for c in res["checks"] if c["check"] == "cargo fmt")["excerpt"]))

    def test_cargo_missing_is_unknown_not_red(self):
        res, _ = self.run_gate({"cargo test --quiet": (127, "cargo: not found")})
        self.assertEqual(res["verdict"], "unknown")
        self.assertEqual(self.status(res, "cargo test"), "unknown")

    def test_a_timeout_is_unknown(self):
        res, _ = self.run_gate({"cargo clippy --all-targets -- -D warnings": (124, "timed out")})
        self.assertEqual(res["verdict"], "unknown")

    def test_a_unit_failure_is_red(self):
        res, _ = self.run_gate({"cargo test --quiet": (101, "test result: FAILED. 427 passed; "
                                                             "1 failed")})
        self.assertEqual(res["verdict"], "red")

    def test_a_cargo_killed_by_a_signal_is_unknown_not_red(self):
        """PG-3: killed by a signal (rc < 0), or cargo reporting a test binary SIGKILLed (the OOM
        killer, a human's kill): not the commit's failure, so never a red that starts a round."""
        sigkill = ("error: test failed, to rerun pass `--lib`\n\nCaused by:\n  process didn't "
                   "exit successfully: `/t/debug/deps/woodwork-1f2e` (signal: 9, SIGKILL: kill)")
        for reply in ((-9, ""), (101, sigkill)):
            with self.subTest(rc=reply[0]):
                res, _ = self.run_gate({"cargo test --quiet": reply})
                self.assertEqual((res["verdict"], self.status(res, "cargo test")),
                                 ("unknown", "unknown"))
                self.assertEqual(res["failed"], [])

    def test_a_test_that_crashes_on_its_own_is_still_red(self):
        res, _ = self.run_gate({"cargo test --quiet": (101, "process didn't exit successfully: "
                                                            "`t` (signal: 11, SIGSEGV: invalid "
                                                            "memory reference)")})
        self.assertEqual(res["verdict"], "red")

    def test_the_unit_summary_counts_tests(self):
        res, _ = self.run_gate({"cargo test --quiet": (0, "test result: ok. 428 passed; 0 failed")})
        self.assertIn("428 passed", self.detail(res, "cargo test"))

    def test_the_budget_green_when_under_the_cap(self):
        res, _ = self.run_gate(cap=10 ** 6)
        self.assertEqual(self.status(res, "manifest budget"), "ok")

    def test_the_budget_red_when_over_the_cap(self):
        res, _ = self.run_gate(cap=10)
        self.assertEqual(self.status(res, "manifest budget"), "red")
        self.assertEqual(res["verdict"], "red")
        self.assertEqual(res["failed"], ["budget"])

    def test_the_examples_are_the_canary(self):
        res, _ = self.run_gate(files=("src/lib.rs", "examples/kitchen.sc"))
        self.assertEqual(self.status(res, "examples untouched"), "red")

    def test_a_hand_edited_generated_file_is_red(self):
        res, _ = self.run_gate(files=("docs/banner.png",))
        self.assertEqual(self.status(res, "generated files"), "red")

    def test_solidcraft_workshop_json_is_legal_with_a_version_bump(self):
        res, _ = self.run_gate({f"git show {SHA0}:plugin.json": (0, json.dumps(manifest("0.6.1"))),
                                f"git show {MB}:plugin.json": (0, json.dumps(manifest("0.6.0")))},
                               files=("solidcraft-workshop.json",))
        self.assertEqual(self.status(res, "generated files"), "ok")

    def test_solidcraft_workshop_json_without_a_version_bump_is_red(self):
        res, _ = self.run_gate({f"git show {SHA0}:plugin.json": (0, json.dumps(manifest("0.6.0"))),
                                f"git show {MB}:plugin.json": (0, json.dumps(manifest("0.6.0")))},
                               files=("solidcraft-workshop.json",))
        self.assertEqual(self.status(res, "generated files"), "red")

    def test_a_broken_help_link_is_red(self):
        m = manifest()
        m["runtime"]["entries"][0]["input_schema"]["properties"]["tool"][
            "x-solidcraft-help"] = HELP.replace("edit-a-cabinet", "gone")
        (self.wt / "plugin.json").write_text(json.dumps(m), encoding="utf-8")
        res, _ = self.run_gate()
        self.assertEqual(self.status(res, "help links"), "red")
        self.assertEqual(res["verdict"], "red")

    def test_missing_docs_is_a_warning_not_a_failure(self):
        res, _ = self.run_gate(files=("src/lib.rs",))
        self.assertEqual(self.status(res, "docs updated"), "warn")
        self.assertEqual(res["verdict"], "green")

    def test_behind_is_a_warning_not_a_failure(self):
        res, _ = self.run_gate(behind=6)
        self.assertEqual(self.status(res, "base"), "warn")
        self.assertIn("6 commit(s) behind origin/develop", self.detail(res, "base"))
        self.assertEqual(res["behind"], 6)
        self.assertEqual(res["verdict"], "green")

    def test_a_check_that_raises_is_unknown(self):
        def boom(key):
            if key.startswith("cargo fmt"):
                raise RuntimeError("no")
        res, _ = self.run_gate(hook=boom)
        self.assertEqual(res["verdict"], "unknown")

    def test_only_runs_the_named_checks(self):
        res, fake = self.run_gate(only=["budget"])
        self.assertEqual([c["check"] for c in res["checks"]], ["manifest budget"])
        self.assertFalse(any(s.startswith("cargo") for s in fake.seen))
        self.assertTrue(res["partial"])


# --- F38: the base is fetched once and resolved once ------------------------------------------

class Fetch(GateTest):
    def test_the_base_is_fetched_first_and_a_failure_is_6(self):
        res, fake = self.run_gate()
        self.assertEqual(fake.seen[0], FETCH)
        self.assertIsNotNone(res["fetched_at"])
        rc, out, fake = self.cli("--json", replies={FETCH: (128, "fatal: unable to access")})
        self.assertEqual(rc, 6)
        res = json.loads(out)
        self.assertEqual(res["verdict"], "unknown")
        self.assertIn("fetch", res["reason"])
        self.assertFalse(any(s.startswith("cargo") for s in fake.seen), "no check ran")

    def test_the_fetch_runs_with_no_prompt(self):
        _, fake = self.run_gate()
        env = dict(fake.envs)[FETCH]
        self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")

    def test_the_fetch_holds_the_fetch_lock(self):
        held = []

        def probe(key):
            if key == FETCH:
                fd = os.open(str(self.orch / rules.FETCH_LOCK), os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
                finally:
                    os.close(fd)
        self.run_gate(hook=probe)
        self.assertEqual(held, [True], "the fetch ran without rules.FETCH_LOCK")

    def test_the_base_sha_is_resolved_once_and_used_everywhere(self):
        res, fake = self.run_gate(files=("solidcraft-workshop.json",))
        self.assertEqual(fake.seen.count(REV_BASE), 1)
        later = [s for s in fake.seen[fake.seen.index(REV_BASE) + 1:]]
        self.assertFalse([s for s in later if "origin/develop" in s],
                         "a check used the ref, which a concurrent fetch can move")
        self.assertIn(f"git show {BASE}:plugin.json", later)
        self.assertEqual(res["base_sha"], BASE)
        self.assertEqual(res["merge_base"], MB)

    def test_no_fetch_skips_the_fetch(self):
        res, fake = self.run_gate(fetch=False)
        self.assertNotIn(FETCH, fake.seen)
        self.assertIsNone(res["fetched_at"])
        self.assertEqual(res["base_sha"], BASE)

    def test_an_unknown_base_is_unknown(self):
        res, fake = self.run_gate({REV_BASE: (1, "")})
        self.assertEqual(res["verdict"], "unknown")
        self.assertFalse(any(s.startswith("cargo") for s in fake.seen))

    def test_no_merge_base_is_unknown(self):
        res, _ = self.run_gate({MERGE_BASE: (1, "")})
        self.assertEqual(res["verdict"], "unknown")
        self.assertIn("merge-base", res["reason"])

    def test_the_base_follows_upstream_remote_and_base_branch(self):
        os.environ["UPSTREAM_REMOTE"], os.environ["BASE_BRANCH"] = "upstream", "main"
        self.addCleanup(os.environ.pop, "UPSTREAM_REMOTE", None)
        self.addCleanup(os.environ.pop, "BASE_BRANCH", None)
        fake = Fake(facts())
        res = gate.run_gate(self.wt, run=fake, cap=10 ** 6)
        self.assertEqual(fake.seen[0], " ".join(rules.fetch_argv("upstream", "main")))
        self.assertEqual(res["base"], "upstream/main")


# --- F35, M11, M13: one commit, one tree, a clean tree, the item's branch -------------------------

class Sha(GateTest):
    def test_a_head_that_moves_during_the_gate_is_unknown(self):
        res, _ = self.run_gate({REV_HEAD: [(0, SHA0 + "\n"), (0, SHA1 + "\n")]})
        self.assertEqual(res["verdict"], "unknown")
        self.assertIn("moved", res["reason"])
        self.assertEqual(res["sha"], SHA0, "the verdict names the commit it started on")

    def test_a_red_on_a_head_that_moved_is_unknown_too(self):
        res, _ = self.run_gate({REV_HEAD: [(0, SHA0 + "\n"), (0, SHA1 + "\n")],
                                "cargo fmt --check": (1, "Diff")})
        self.assertEqual(res["verdict"], "unknown")

    def test_an_expect_sha_mismatch_is_unknown(self):
        res, fake = self.run_gate(expect_sha="f" * 40)
        self.assertEqual(res["verdict"], "unknown")
        self.assertIn(f"HEAD is {SHA0}", res["reason"])
        self.assertIn("expected " + "f" * 40, res["reason"])
        self.assertFalse(any(s.startswith("cargo") for s in fake.seen), "no check ran")

    def test_an_expect_sha_that_matches_runs_the_gate(self):
        res, _ = self.run_gate(expect_sha=SHA0[:12])
        self.assertEqual(res["verdict"], "green")

    def test_a_dirty_tree_is_unknown_not_red(self):
        """M13: v1's red would have been recorded against a committed tree that may be fine."""
        res, fake = self.run_gate({DIRTY: (0, " M src/lib.rs\n?? notes.txt\n")})
        self.assertEqual(res["verdict"], "unknown")
        self.assertIn("src/lib.rs", res["reason"])
        self.assertEqual(res["failed"], [])
        self.assertFalse(any(s.startswith("cargo") for s in fake.seen), "no check ran")
        rc, _, _ = self.cli(replies={DIRTY: (0, "?? notes.txt\n")})
        self.assertEqual(rc, 6)

    def test_a_tree_dirtied_during_the_gate_is_unknown(self):
        res, _ = self.run_gate({DIRTY: [(0, ""), (0, " M Cargo.lock\n")]})
        self.assertEqual(res["verdict"], "unknown")
        self.assertIn("Cargo.lock", res["reason"])

    def test_a_worktree_on_another_branch_is_unknown(self):
        """M11: with an expected branch (the item's), another branch is unknown, never a verdict."""
        res, fake = self.run_gate({ON_BRANCH: (0, "fix/999-else\n")}, branch=BRANCH)
        self.assertEqual(res["verdict"], "unknown")
        self.assertIn("fix/999-else", res["reason"])
        self.assertFalse(any(s.startswith("cargo") for s in fake.seen))
        res, _ = self.run_gate({ON_BRANCH: (128, "fatal: ref HEAD is not a symbolic ref")},
                               branch=BRANCH)
        self.assertEqual(res["verdict"], "unknown")

    def test_the_items_branch_comes_from_its_work_record(self):
        self.write_item("pr-340", branch="fix/999-else")
        rc, out, _ = self.cli("--item", "pr-340", "--expect-sha", SHA0, "--json")
        self.assertEqual(rc, 6)
        self.assertIn("fix/999-else", json.loads(out)["reason"])
        self.write_item("pr-340")
        rc, out, _ = self.cli("--item", "pr-340", "--expect-sha", SHA0, "--json")
        self.assertEqual(rc, 0, out)

    def test_a_closed_item_is_unknown_and_nothing_runs(self):
        self.write_item("pr-340", closed={"at": "2026-12-01T16:00:00Z", "outcome": "merged",
                                          "by": "close", "note": ""})
        rc, out, fake = self.cli("--item", "pr-340", "--json")
        self.assertEqual(rc, 6)
        self.assertIn("closed", json.loads(out)["reason"])
        self.assertFalse(any(s.startswith("cargo") for s in fake.seen))

    def test_an_item_without_a_work_record_is_unknown(self):
        rc, out, fake = self.cli("--item", "pr-341", "--json")
        self.assertEqual(rc, 6)
        self.assertIn("pr-341", json.loads(out)["reason"])
        self.assertFalse(any(s.startswith("cargo") for s in fake.seen))


# --- F39: the lane's target dir reaches every cargo call -------------------------------------------

class Cargo(GateTest):
    def test_target_dir_reaches_every_cargo_call(self):
        target = str(self.orch / "targets" / "lane-work")
        _, fake = self.run_gate(target_dir=target)
        calls = [(k, e) for k, e in fake.envs if k.startswith("cargo")]
        self.assertEqual([k for k, _ in calls], list(CARGO))
        for key, env in calls:
            self.assertEqual(env.get("CARGO_TARGET_DIR"), target, key)

    def test_without_target_dir_the_environment_decides(self):
        _, fake = self.run_gate()
        for key, env in fake.envs:
            self.assertNotIn("CARGO_TARGET_DIR", env, key)

    def test_a_relative_target_dir_is_made_absolute(self):
        cwd = os.getcwd()
        os.chdir(self.orch)
        self.addCleanup(os.chdir, cwd)
        rc, out, fake = self.cli("--target-dir", "targets/lane-work", "--json")
        self.assertEqual(rc, 0, out)
        env = dict(fake.envs)["cargo test --quiet"]
        self.assertEqual(env["CARGO_TARGET_DIR"],
                         str((self.orch / "targets" / "lane-work").resolve()))


# --- N5, F71: the delta is against the merge-base, the base tip is measured -----------------------

class Budget(GateTest):
    def test_the_delta_is_against_the_merge_base(self):
        """N5: a branch behind its base must not show upstream's bytes as its own."""
        at_mb = manifest()                      # our branch started here: same bytes as HEAD
        at_tip = manifest(extra=300)            # upstream grew after we branched
        res, fake = self.run_gate({f"git show {MB}:plugin.json": (0, json.dumps(at_mb)),
                                   f"git show {BASE}:plugin.json": (0, json.dumps(at_tip))},
                                  behind=4)
        now = budget.packed_bytes(manifest())
        b = res["budget"]
        self.assertEqual(b["packed"], now)
        self.assertEqual(b["merge_base_packed"], budget.packed_bytes(at_mb))
        self.assertEqual(b["delta"], 0, "the branch added nothing; upstream's 300 bytes are not ours")
        self.assertEqual(b["base_tip"], {"ref": "origin/develop", "sha": BASE,
                                         "packed": budget.packed_bytes(at_tip)})
        self.assertIn("+0 vs the merge-base", self.detail(res, "manifest budget"))
        self.assertNotIn(f"git show origin/develop:plugin.json", fake.seen)

    def test_the_budget_is_written_through_state_py(self):
        """F36: a concept of state.py (locked, atomic, merged, a history line); v1 keys kept."""
        self.assertFalse(hasattr(gate, "_record_budget"), "the direct write_text is gone")
        self.write_item("pr-340")
        (self.orch / "state").mkdir(exist_ok=True)
        (self.orch / "state" / "budget.json").write_text(json.dumps(
            {"schema": 2, "items": {"pr-341": {"sha": "9" * 40, "delta": 12}}}), encoding="utf-8")
        at_mb, at_tip = manifest(), manifest(extra=300)
        self.cli("--item", "pr-340", replies={f"git show {MB}:plugin.json": (0, json.dumps(at_mb)),
                                              f"git show {BASE}:plugin.json":
                                                  (0, json.dumps(at_tip))})
        b = self.read_state("budget")
        now, tip = budget.packed_bytes(manifest()), budget.packed_bytes(at_tip)
        iso = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"
        self.assertEqual((b["schema"], b["cap"]), (2, budget.CAP))
        self.assertRegex(b["base_tip"].pop("measured_at"), iso)
        self.assertEqual(b["base_tip"], {"ref": "origin/develop", "sha": BASE, "packed": tip})
        item = b["items"]["pr-340"]
        self.assertRegex(item.pop("measured_at"), iso)
        self.assertEqual(item, {"sha": SHA0, "tree": TREE0, "packed": now,
                                "merge_base_packed": now, "delta": 0})
        self.assertEqual(b["items"]["pr-341"], {"sha": "9" * 40, "delta": 12}, "others kept")
        self.assertEqual((b["packed"], b["sha"], b["base"]), (now, SHA0, "origin/develop"))
        merged = json.loads((self.orch / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(merged["budget"]["items"]["pr-340"]["sha"], SHA0)
        self.assertIn("gate:budget", [h["action"] for h in self.history()])

    def test_a_gate_without_an_item_writes_the_base_tip_only(self):
        self.cli(replies={f"git show {BASE}:plugin.json": (0, json.dumps(manifest()))})
        b = self.read_state("budget")
        self.assertIn("base_tip", b)
        self.assertNotIn("items", b)
        self.assertFalse((self.orch / "state" / "work").exists())

    def test_an_unmeasured_budget_writes_nothing(self):
        (self.wt / "plugin.json").unlink()
        self.cli()
        self.assertIsNone(self.read_state("budget"))

    def test_a_gate_that_moved_records_its_verdict_and_no_budget(self):
        self.write_item("pr-340")
        self.cli("--item", "pr-340", replies={REV_HEAD: [(0, SHA0 + "\n"), (0, SHA1 + "\n")]})
        self.assertEqual(self.read_state("work/pr-340")["verdicts"]["fast"]["verdict"], "unknown")
        self.assertIsNone(self.read_state("budget"))

    def test_an_unmeasurable_base_tip_keeps_the_delta(self):
        res, _ = self.run_gate({f"git show {MB}:plugin.json": (0, json.dumps(manifest())),
                                f"git show {BASE}:plugin.json": (128, "fatal: bad object")})
        self.assertEqual(res["budget"]["delta"], 0)
        self.assertIsNone(res["budget"]["base_tip"]["packed"])
        self.assertEqual(self.status(res, "manifest budget"), "ok")


# --- F37 (the file half): one verdict file per sha, written atomically -------------------------------

class Verdict(GateTest):
    def test_the_verdict_file_is_written_per_item_and_sha(self):
        self.write_item("pr-340")
        rc, out, _ = self.cli("--item", "pr-340", "--json")
        self.assertEqual(rc, 0, out)
        path = self.orch / "gates" / "pr-340" / SHA0 / "fast.json"
        printed = json.loads(out)
        self.assertTrue(printed.pop("recorded"), "step 8 comes after the file (step 7)")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), printed)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["fast.json"],
                         "no temp file is left behind")

    def test_the_verdict_is_recorded_per_item_and_tree_with_its_file(self):
        """F37: W:verdicts.fast for the tree, the sha recorded, the file named (one per sha)."""
        self.write_item("pr-340")
        rc, out, _ = self.cli("--item", "pr-340", "--expect-sha", SHA0, "--json")
        self.assertEqual(rc, 0, out)
        fast = self.read_state("work/pr-340")["verdicts"]["fast"]
        iso = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"
        self.assertRegex(fast.pop("at"), iso)
        self.assertRegex(fast["base"].pop("fetched_at"), iso)
        self.assertIsInstance(fast.pop("duration_s"), int)
        self.assertEqual(fast, {"sha": SHA0, "tree": TREE0, "verdict": "green",
                                "file": f"gates/pr-340/{SHA0}/fast.json",
                                "base": {"ref": "origin/develop", "sha": BASE},
                                "merge_base": MB, "behind": 0, "files": ["src/lib.rs"],
                                "failed": [], "reason": None})
        on_disk = json.loads((self.orch / fast["file"]).read_text(encoding="utf-8"))
        self.assertEqual((on_disk["sha"], on_disk["tree"], on_disk["verdict"]),
                         (SHA0, TREE0, "green"))
        self.assertEqual([h["action"] for h in self.history() if h.get("name") == "work/pr-340"
                          or h.get("item") == "pr-340"][:1], ["gate:fast"])

    def test_an_unknown_verdict_is_recorded_too_and_a_red_one_names_its_checks(self):
        self.write_item("pr-340")
        self.cli("--item", "pr-340", replies={"cargo test --quiet": (127, "cargo: not found")})
        fast = self.read_state("work/pr-340")["verdicts"]["fast"]
        self.assertEqual((fast["verdict"], fast["tree"]), ("unknown", TREE0))
        self.cli("--item", "pr-340", replies={"cargo fmt --check": (1, "Diff")})
        fast = self.read_state("work/pr-340")["verdicts"]["fast"]
        self.assertEqual((fast["verdict"], fast["failed"]), ("red", ["fmt"]))

    def test_a_verdict_without_a_commit_is_not_recorded(self):
        """A fetch that failed measured no commit: the item's last verdict stands."""
        self.write_item("pr-340", verdicts={"fast": {"sha": SHA0, "tree": TREE0,
                                                     "verdict": "green"}})
        rc, _, _ = self.cli("--item", "pr-340", replies={FETCH: (128, "fatal: unreachable")})
        self.assertEqual(rc, 6)
        self.assertEqual(self.read_state("work/pr-340")["verdicts"]["fast"]["verdict"], "green")

    def test_nothing_runs_while_the_state_lock_is_held(self):
        """M15: measure first, then one short transaction."""
        import state
        self.write_item("pr-340")
        held = []
        fake = Fake(facts(), hook=lambda key: held.append(key) if state.lock_held() else None)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = gate.main(["--worktree", str(self.wt), "--item", "pr-340"], run=fake)
        self.assertEqual(rc, 0)
        self.assertEqual(held, [])

    def test_the_verdict_and_the_budget_land_in_one_transaction(self):
        self.write_item("pr-340")
        self.cli("--item", "pr-340")
        lines = [h for h in self.history() if h.get("action", "").startswith("gate:")]
        self.assertEqual(len(lines), 2, lines)
        ids = {h.get("tx") for h in lines}
        self.assertEqual(len(ids), 1, "one transaction")
        self.assertIsNotNone(ids.pop(), "state.py ids a transaction of several writes")

    def test_a_state_that_cannot_be_written_is_6(self):
        self.write_item("pr-340")
        work = self.orch / "state" / "work"
        work.chmod(0o500)
        self.addCleanup(work.chmod, 0o700)
        rc, out, _ = self.cli("--item", "pr-340", "--json")
        self.assertEqual(rc, 6)
        self.assertFalse(json.loads(out)["recorded"])

    def test_an_unknown_verdict_is_written_too(self):
        self.write_item("pr-340")
        rc, _, _ = self.cli("--item", "pr-340", replies={"cargo test --quiet": (124, "timeout")})
        self.assertEqual(rc, 6)
        res = json.loads((self.orch / "gates" / "pr-340" / SHA0 / "fast.json").read_text())
        self.assertEqual(res["verdict"], "unknown")

    def test_out_wins_over_the_item_path(self):
        self.write_item("pr-340")
        out_file = self.orch / "elsewhere" / "fast.json"
        rc, _, _ = self.cli("--item", "pr-340", "--out", str(out_file))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_file.read_text())["sha"], SHA0)
        self.assertFalse((self.orch / "gates").exists())

    def test_no_item_and_no_out_writes_no_file(self):
        rc, _, _ = self.cli()
        self.assertEqual(rc, 0)
        self.assertFalse((self.orch / "gates").exists())

    def test_the_exit_code_is_the_verdict(self):
        self.assertEqual(self.cli()[0], 0)
        self.assertEqual(self.cli(replies={"cargo fmt --check": (1, "Diff")})[0], 1)
        self.assertEqual(self.cli(replies={"cargo test --quiet": (127, "nope")})[0], 6)

    def test_the_json_output_gains_the_v2_fields(self):
        rc, out, _ = self.cli("--json", files=("src/lib.rs", "docs/usage.md"))
        res = json.loads(out)
        for key in ("verdict", "sha", "tree", "base", "base_sha", "fetched_at", "merge_base",
                    "behind", "files", "failed", "duration_s", "checks", "budget"):
            self.assertIn(key, res)
        self.assertEqual(res["files"], ["src/lib.rs", "docs/usage.md"])
        self.assertTrue(all("id" in c for c in res["checks"]))


class Process(GateTest):
    """gate.py as the runner runs it: a subprocess, the real Runner, no git ever reached."""

    def run_script(self, *args, env=None, timeout=30):
        import subprocess
        p = subprocess.run([sys.executable, str(Path(gate.__file__)), *map(str, args)],
                           capture_output=True, text=True, timeout=timeout,
                           env=dict(os.environ, ORCH_DIR=str(self.orch), **(env or {})))
        return p.returncode, p.stdout, p.stderr

    def test_a_worktree_that_is_a_file_or_unreadable_is_unknown_not_a_traceback(self):
        """PG-4: the runner reads a traceback's exit 1 as red."""
        afile = self.orch / "not-a-dir"
        afile.write_text("x", encoding="utf-8")
        locked = self.orch / "locked"
        locked.mkdir()
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o700)
        for wt in (afile, locked):
            with self.subTest(wt=wt.name):
                rc, out, err = self.run_script("--worktree", wt, "--no-fetch", "--json")
                self.assertEqual(rc, 6, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(json.loads(out)["verdict"], "unknown")

    def test_a_fetch_lock_held_by_another_process_is_6_after_the_bounded_wait(self):
        """PG-6 (Minor 22): bounded by FETCH_TIMEOUT_S, then unknown - never a hang."""
        lock = self.orch / rules.FETCH_LOCK
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            start = time.monotonic()
            rc, out, err = self.run_script("--worktree", self.wt, "--json",
                                           env={"FETCH_TIMEOUT_S": "1"})
            waited = time.monotonic() - start
        self.assertEqual(rc, 6, err)
        self.assertIn("another fetch", json.loads(out)["reason"])
        self.assertGreaterEqual(waited, 0.9)


class Usage(GateTest):
    def usage(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as e:
            gate.main(["--worktree", str(self.wt), *argv], run=Fake(facts()))
        self.assertEqual(e.exception.code, 2, err.getvalue())

    def test_help_exits_0(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as e:
            gate.main(["--help"])
        self.assertEqual(e.exception.code, 0)

    def test_a_base_without_a_remote_is_2(self):
        self.usage("--base", "develop")

    def test_an_unsafe_base_is_2(self):
        self.usage("--base", "origin/-x")

    def test_a_bad_item_key_is_2(self):
        self.usage("--item", "../x")

    def test_an_expect_sha_that_is_not_a_sha_is_2(self):
        self.usage("--expect-sha", "HEAD")

    def test_an_unknown_check_name_is_2(self):
        self.usage("--only", "budget,nonsense")

    def test_a_partial_gate_is_never_an_items_verdict(self):
        self.usage("--only", "budget", "--item", "pr-340")


if __name__ == "__main__":
    unittest.main(verbosity=2)
