#!/usr/bin/env python3
"""Tests for the manifest budget and the help links (bin/budget.py)."""
import json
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
