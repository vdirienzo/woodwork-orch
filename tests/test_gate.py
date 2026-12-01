#!/usr/bin/env python3
"""Tests for the fast gate (bin/gate.py).

The runner is injected: no cargo, no git, no network. The rule under test is the one that cost
the other orchestrator the most: a check that could not run is UNKNOWN, never a red and never a
green.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import budget  # noqa: E402
import gate  # noqa: E402

HELP = ("https://github.com/TomasDJo/solidcraft-woodwork/blob/main/docs/usage.md"
        "#edit-a-cabinet")


def manifest(version="0.6.0"):
    return {"version": version,
            "runtime": {"entries": [
                {"name": "settings-general",
                 "input_schema": {"properties": {
                     "about": {"oneOf": [{"title": "Woodwork"}]},
                     "tool": {"x-solidcraft-help": HELP}}}},
            ]}}


class Fake:
    """A runner that answers by the exact command line. Anything unlisted succeeds."""

    def __init__(self, replies=None):
        self.replies = replies or {}
        self.seen = []

    def __call__(self, argv, cwd, env=None):
        key = " ".join(argv)
        self.seen.append(key)
        return self.replies.get(key, (0, ""))


class GateTest(unittest.TestCase):
    def setUp(self):
        self.wt = Path(tempfile.mkdtemp())
        (self.wt / "docs").mkdir()
        (self.wt / "docs" / "usage.md").write_text("## Edit a cabinet\n", encoding="utf-8")
        (self.wt / "plugin.json").write_text(json.dumps(manifest()), encoding="utf-8")

    def run_gate(self, replies=None, cap=None, only=None):
        fake = Fake(replies)
        res = gate.run_gate(self.wt, base="origin/develop", run=fake,
                            cap=cap if cap is not None else 10 ** 6, only=only)
        return res, fake

    def status(self, res, name):
        return next(c["status"] for c in res["checks"] if c["check"] == name)

    def detail(self, res, name):
        return next(c["detail"] for c in res["checks"] if c["check"] == name)

    def test_all_green(self):
        res, _ = self.run_gate()
        self.assertEqual(res["verdict"], "green", res)

    def test_the_sha_is_read_from_the_worktree(self):
        res, _ = self.run_gate({"git rev-parse HEAD": (0, "abc123\n")})
        self.assertEqual(res["sha"], "abc123")

    def test_a_dirty_tree_is_red_because_the_verdict_would_not_be_the_commit(self):
        res, _ = self.run_gate({"git status --porcelain": (0, " M src/lib.rs\n")})
        self.assertEqual(res["verdict"], "red")
        self.assertEqual(self.status(res, "clean tree"), "red")

    def test_a_failing_fmt_is_red(self):
        res, _ = self.run_gate({"cargo fmt --check": (1, "Diff in src/lib.rs")})
        self.assertEqual(res["verdict"], "red")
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

    def test_the_unit_summary_counts_tests(self):
        res, _ = self.run_gate({"cargo test --quiet":
                                (0, "test result: ok. 428 passed; 0 failed")})
        self.assertIn("428 passed", self.detail(res, "cargo test"))

    def test_the_budget_green_when_under_the_cap(self):
        res, _ = self.run_gate(cap=10 ** 6)
        self.assertEqual(self.status(res, "manifest budget"), "ok")

    def test_the_budget_red_when_over_the_cap(self):
        res, _ = self.run_gate(cap=10)
        self.assertEqual(self.status(res, "manifest budget"), "red")
        self.assertEqual(res["verdict"], "red")

    def test_the_examples_are_the_canary(self):
        res, _ = self.run_gate({"git diff --name-only origin/develop -- examples/":
                                (0, "examples/kitchen.sc\n")})
        self.assertEqual(self.status(res, "examples untouched"), "red")

    def test_a_hand_edited_generated_file_is_red(self):
        res, _ = self.run_gate({"git diff --name-only origin/develop": (0, "docs/banner.png\n")})
        self.assertEqual(self.status(res, "generated files"), "red")

    def test_solidcraft_workshop_json_is_legal_with_a_version_bump(self):
        replies = {
            "git diff --name-only origin/develop": (0, "solidcraft-workshop.json\n"),
            "git show HEAD:plugin.json": (0, json.dumps(manifest("0.6.1"))),
            "git show origin/develop:plugin.json": (0, json.dumps(manifest("0.6.0"))),
        }
        res, _ = self.run_gate(replies)
        self.assertEqual(self.status(res, "generated files"), "ok")

    def test_solidcraft_workshop_json_without_a_version_bump_is_red(self):
        replies = {
            "git diff --name-only origin/develop": (0, "solidcraft-workshop.json\n"),
            "git show HEAD:plugin.json": (0, json.dumps(manifest("0.6.0"))),
            "git show origin/develop:plugin.json": (0, json.dumps(manifest("0.6.0"))),
        }
        res, _ = self.run_gate(replies)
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
        res, _ = self.run_gate({"git diff --name-only origin/develop": (0, "src/lib.rs\n")})
        self.assertEqual(self.status(res, "docs updated"), "warn")
        self.assertEqual(res["verdict"], "green")

    def test_a_check_that_raises_is_unknown(self):
        def boom(argv, cwd, env=None):
            if argv[:2] == ["cargo", "fmt"]:
                raise RuntimeError("no")
            return 0, ""
        res = gate.run_gate(self.wt, base="origin/develop", run=boom, cap=10 ** 6)
        self.assertEqual(res["verdict"], "unknown")

    def test_only_runs_the_named_checks(self):
        res, fake = self.run_gate(only=["budget"])
        self.assertEqual([c["check"] for c in res["checks"]], ["manifest budget"])
        self.assertFalse(any("cargo" in s for s in fake.seen))


if __name__ == "__main__":
    unittest.main(verbosity=2)
