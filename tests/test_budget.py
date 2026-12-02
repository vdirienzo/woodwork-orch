#!/usr/bin/env python3
"""Tests for the manifest budget and the help links (bin/budget.py)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import budget  # noqa: E402


def manifest(title="Woodwork", links=None, version="0.6.0"):
    m = {"version": version,
         "runtime": {"entries": [
             {"name": "settings-general",
              "input_schema": {"properties": {"about": {"oneOf": [{"title": title}]}}}},
         ]}}
    if links:
        m["runtime"]["entries"][0]["input_schema"]["properties"]["tool"] = {
            "x-solidcraft-help": links}
    return m


class Packing(unittest.TestCase):
    def test_the_about_title_carries_the_version_like_build_py_writes_it(self):
        text = budget.packed_text(manifest(version="0.6.0"))
        self.assertIn('"title":"Woodwork 0.6.0"', text)

    def test_the_packed_text_has_no_whitespace(self):
        text = budget.packed_text(manifest())
        self.assertNotIn(": ", text)
        self.assertNotIn(", ", text)

    def test_bytes_are_utf8_of_the_packed_text(self):
        m = manifest()
        self.assertEqual(budget.packed_bytes(m), len(budget.packed_text(m).encode("utf-8")))

    def test_a_manifest_without_the_about_shape_is_not_measured(self):
        m = {"version": "1", "runtime": {"entries": [{"name": "other"}]}}
        self.assertIsNone(budget.packed_bytes(m))
        self.assertIsNone(budget.packed_text(m))

    def test_the_substitution_does_not_mutate_the_caller(self):
        m = manifest()
        budget.packed_bytes(m)
        self.assertEqual(m["runtime"]["entries"][0]["input_schema"]["properties"]
                         ["about"]["oneOf"][0]["title"], "Woodwork")


class Slugs(unittest.TestCase):
    def test_the_ampersand_leaves_two_hyphens(self):
        self.assertEqual(budget.slug("Plinth & toe kick"), "plinth--toe-kick")

    def test_plain_words(self):
        self.assertEqual(budget.slug("Top and bottom rails"), "top-and-bottom-rails")

    def test_code_and_punctuation_are_dropped(self):
        self.assertEqual(budget.slug("The `runner` (dado)"), "the-runner-dado")

    def test_headings_are_collected(self):
        md = "# Title\n\n## Plinth & toe kick\n#### Deeper\n"
        self.assertEqual(budget.headings(md),
                         {"title", "plinth--toe-kick", "deeper"})


class Links(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "usage.md").write_text(
            "# Usage\n\n## Plinth & toe kick\n\n### Edit a cabinet\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# SolidCraft Woodwork\n", encoding="utf-8")

    def url(self, path, anchor):
        return f"https://github.com/TomasDJo/solidcraft-woodwork/blob/main/{path}#{anchor}"

    def test_a_good_link_resolves(self):
        res = budget.check_links(manifest(links=self.url("docs/usage.md", "plinth--toe-kick")),
                                 self.repo)
        self.assertTrue(res[0]["ok"], res)

    def test_a_missing_anchor_says_so(self):
        res = budget.check_links(manifest(links=self.url("docs/usage.md", "plinth-toe-kick")),
                                 self.repo)
        self.assertFalse(res[0]["ok"])
        self.assertIn("no heading", res[0]["reason"])

    def test_a_missing_file_says_so(self):
        res = budget.check_links(manifest(links=self.url("docs/nope.md", "x")), self.repo)
        self.assertFalse(res[0]["ok"])
        self.assertIn("does not exist", res[0]["reason"])

    def test_a_link_to_another_repository_is_refused(self):
        res = budget.check_links(manifest(links="https://example.com/x#y"), self.repo)
        self.assertFalse(res[0]["ok"])
        self.assertIn("not a link to this repository", res[0]["reason"])

    def test_every_link_is_walked_in_order(self):
        m = manifest(links=self.url("docs/usage.md", "edit-a-cabinet"))
        m["runtime"]["entries"].append({"input_schema": {"properties": {
            "again": {"x-solidcraft-help": self.url("README.md", "solidcraft-woodwork")}}}})
        res = budget.check_links(m, self.repo)
        self.assertEqual(len(res), 2)
        self.assertTrue(all(r["ok"] for r in res), res)


class Report(unittest.TestCase):
    def setUp(self):
        self.wt = Path(tempfile.mkdtemp())
        (self.wt / "plugin.json").write_text(json.dumps(manifest()), encoding="utf-8")

    def test_the_cap_is_reported_with_the_room_left(self):
        res = budget.report(self.wt, cap=budget.packed_bytes(manifest()) + 10)
        self.assertTrue(res["ok"])
        self.assertEqual(res["room"], 10)

    def test_over_the_cap_is_not_ok(self):
        res = budget.report(self.wt, cap=10)
        self.assertFalse(res["ok"])
        self.assertLess(res["room"], 0)

    def test_the_delta_against_the_base_uses_git_show(self):
        base = manifest(version="0.5.0")

        def run(argv, cwd):
            if argv[:2] == ["git", "show"]:
                return 0, json.dumps(base)
            return 1, ""

        res = budget.report(self.wt, base="origin/develop", run=run)
        self.assertIn("delta", res)
        self.assertEqual(res["delta"], budget.packed_bytes(manifest())
                         - budget.packed_bytes(base))

    def test_an_unreadable_manifest_is_not_a_measurement(self):
        (self.wt / "plugin.json").write_text("{not json", encoding="utf-8")
        res = budget.report(self.wt)
        self.assertIn("reason", res)


class MergeBase(unittest.TestCase):
    """§7.1: the delta against the MERGE-BASE when one is given (N5), the base still measured."""

    def setUp(self):
        self.wt = Path(tempfile.mkdtemp())
        self.now = manifest(version="0.6.1")
        (self.wt / "plugin.json").write_text(json.dumps(self.now), encoding="utf-8")
        self.at_mb = manifest(version="0.6.0")
        self.at_tip = manifest(version="0.6.0")
        self.at_tip["upstream_growth"] = "x" * 300

    def runner(self, missing=()):
        refs = {"TIP": self.at_tip, "MB": self.at_mb}

        def run(argv, cwd):
            ref = argv[2].split(":", 1)[0]
            if argv[:2] != ["git", "show"] or ref in missing or ref not in refs:
                return 128, "fatal: bad object"
            return 0, json.dumps(refs[ref])
        return run

    def test_the_delta_is_against_the_merge_base_when_given(self):
        res = budget.report(self.wt, budget.CAP, "TIP", self.runner(), merge_base="MB")
        now = budget.packed_bytes(self.now)
        self.assertEqual(res["base_packed"], budget.packed_bytes(self.at_tip))
        self.assertEqual(res["merge_base"], "MB")
        self.assertEqual(res["merge_base_packed"], budget.packed_bytes(self.at_mb))
        self.assertEqual(res["delta"], now - budget.packed_bytes(self.at_mb))

    def test_without_a_merge_base_the_delta_is_against_the_base_as_in_v1(self):
        res = budget.report(self.wt, budget.CAP, "TIP", self.runner())
        self.assertNotIn("merge_base_packed", res)
        self.assertEqual(res["delta"], budget.packed_bytes(self.now) - res["base_packed"])

    def test_an_unmeasurable_merge_base_gives_no_delta_never_the_tips(self):
        res = budget.report(self.wt, budget.CAP, "TIP", self.runner(missing=("MB",)),
                            merge_base="MB")
        self.assertIn("base_packed", res)
        self.assertNotIn("merge_base_packed", res)
        self.assertNotIn("delta", res, "a delta against the tip would show upstream's bytes")


class Cli(unittest.TestCase):
    """The CLI measures with git (v1 passed no runner, so --base never measured anything)."""

    def setUp(self):
        import shutil
        import subprocess
        self.sp = subprocess
        self.repo = Path(tempfile.mkdtemp())
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.repo),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_ALLOW_PROTOCOL": "file", "GIT_AUTHOR_NAME": "t",
                    "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.git("init", "-q", "-b", "develop")
        self.old = manifest(version="0.6.0")
        self.commit(self.old, "old")
        self.base = self.git("rev-parse", "HEAD")
        self.new = manifest(version="0.6.0")
        self.new["extra"] = "y" * 40
        self.commit(self.new, "new")

    def git(self, *args):
        return self.sp.run(["git", *args], cwd=self.repo, env=self.env, check=True,
                           capture_output=True, text=True).stdout.strip()

    def commit(self, m, subject):
        (self.repo / "plugin.json").write_text(json.dumps(m), encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", subject)

    def cli(self, *args):
        p = self.sp.run([sys.executable, str(Path(budget.__file__)), "--worktree", str(self.repo),
                         "--json", *args], env=self.env, capture_output=True, text=True,
                        timeout=60)
        return p.returncode, json.loads(p.stdout)

    def test_merge_base_flag(self):
        rc, res = self.cli("--merge-base", self.base)
        self.assertEqual(rc, 0)
        self.assertEqual(res["merge_base_packed"], budget.packed_bytes(self.old))
        self.assertEqual(res["delta"], budget.packed_bytes(self.new) - budget.packed_bytes(self.old))

    def test_nothing_to_measure_is_6_in_both_modes(self):
        """PG-5: --json exited 1 (a red) where text mode exits 6, as the docstring says."""
        (self.repo / "plugin.json").unlink()
        for json_flag in (True, False):
            with self.subTest(json=json_flag):
                argv = [sys.executable, str(Path(budget.__file__)), "--worktree", str(self.repo)]
                p = self.sp.run(argv + (["--json"] if json_flag else []), env=self.env,
                                capture_output=True, text=True, timeout=60)
                self.assertEqual(p.returncode, 6, p.stdout + p.stderr)
                if json_flag:
                    self.assertIn("reason", json.loads(p.stdout))

    def test_base_flag_measures_now(self):
        rc, res = self.cli("--base", self.base)
        self.assertEqual(rc, 0)
        self.assertEqual(res["base_packed"], budget.packed_bytes(self.old))


if __name__ == "__main__":
    unittest.main(verbosity=2)
