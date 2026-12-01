#!/usr/bin/env python3
"""Tests for the publisher (bin/publish.py): the two squash traps, the lease, and the body.

No git, no gh, no network: the runner is injected and every command line is asserted.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import publish  # noqa: E402

BODY = "Closes #298\n\nNo picture: the cut list is unchanged.\n"


class Fake:
    def __init__(self, replies):
        self.replies = replies
        self.seen = []

    def __call__(self, argv, cwd, env=None):
        key = " ".join(argv)
        self.seen.append(key)
        for needle, reply in self.replies:
            if needle in key:
                if isinstance(reply, list):
                    return reply.pop(0) if len(reply) > 1 else reply[0]
                return reply
        return 0, ""


def ctx(fake, **kw):
    base = dict(worktree=Path("/tmp/wt"), branch="fix/298-spec-migration", base="develop",
                upstream="TomasDJo/solidcraft-woodwork", fork_remote="fork",
                fork_owner="vdirienzo", title="Edit: a spec migration", body=BODY,
                issue="298", reviewed_sha="aaa111", expect_remote="aaa111",
                message="Edit: a spec migration (#298)", run=fake)
    base.update(kw)
    return publish.Ctx(**base)


def happy(**extra):
    replies = [
        ("git diff --name-only develop...HEAD", (0, "src/edit/mod.rs\n")),
        ("git rev-parse HEAD", (0, "aaa111\n")),
        ("git merge-base", (0, "bbb222\n")),
        ("git merge-base --is-ancestor", (0, "")),
        ("git rev-list --count", (0, "1\n")),
        ("git ls-remote --heads fork fix/298-spec-migration",
         [(0, "aaa111\trefs/heads/x\n"), (0, "aaa111\trefs/heads/x\n")]),
        ("pr list", (0, "[]")),
        ("pr create", (0, "https://github.com/TomasDJo/solidcraft-woodwork/pull/400\n")),
        ("pulls/400 --jq .body", (0, BODY)),
    ]
    replies = [(k, v) for k, v in replies]
    for k, v in extra.items():
        replies = [(n, r) for n, r in replies if k not in n] + [(k, v)]
    return replies


class Preconditions(unittest.TestCase):
    def test_a_dirty_tree_stops_before_anything(self):
        f = Fake([("git status --porcelain", (0, " M src/lib.rs\n"))])
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertEqual(e.exception.code, 1)
        self.assertIn("uncommitted", str(e.exception))

    def test_a_branch_behind_its_base_is_refused_with_the_reason(self):
        f = Fake([("git merge-base --is-ancestor", (1, ""))])
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertIn("behind", str(e.exception))
        self.assertIn("rebase", str(e.exception))

    def test_a_branch_that_changes_nothing_is_refused(self):
        f = Fake(happy(**{"git diff --name-only develop...HEAD": (0, "")}))
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertIn("changes nothing", str(e.exception))

    def test_the_head_must_be_the_reviewed_sha(self):
        f = Fake(happy(**{"git rev-parse HEAD": (0, "999999\n")}))
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertEqual(e.exception.code, 6)

    def test_a_moved_remote_head_is_unknown_and_stops(self):
        f = Fake([("git diff --name-only develop...HEAD", (0, "src/edit/mod.rs\n")),
                  ("git merge-base --is-ancestor", (0, "")),
                  ("git ls-remote --heads fork fix/298-spec-migration",
                   (0, "ccc333\trefs/heads/x\n")),
                  ("pr list", (0, "[]"))])
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f, expect_remote="aaa111", reviewed_sha=None))
        self.assertEqual(e.exception.code, 6)
        self.assertIn("another writer", str(e.exception))


class Idempotence(unittest.TestCase):
    def test_an_existing_pr_is_reported_and_never_duplicated(self):
        f = Fake([("git diff --name-only develop...HEAD", (0, "src/edit/mod.rs\n")),
                  ("pr list", (0, '[{"number": 377}]')),
                  ("pulls/377 --jq .body", (0, BODY))])
        res = publish.publish(ctx(f))
        self.assertFalse(res["published"])
        self.assertTrue(res["existing"])
        self.assertEqual(res["number"], 377)
        self.assertTrue(res["body_matches"])
        self.assertFalse(any("pr create" in c for c in f.seen))


class Update(unittest.TestCase):
    """A fix round on an open PR: squash and push under it, never open a second one."""

    def update_ctx(self, fake, **kw):
        return ctx(fake, update=True, body="", **kw)

    def test_an_existing_pr_is_updated_instead_of_refused(self):
        f = Fake([("git diff --name-only develop...HEAD", (0, "src/cutlist/mod.rs\n")),
                  ("git rev-parse HEAD", (0, "eee555\n")),
                  ("git merge-base", (0, "bbb222\n")),
                  ("git merge-base --is-ancestor", (0, "")),
                  ("git rev-list --count", (0, "1\n")),
                  ("git push", (0, "ok")),
                  ("git ls-remote", [(0, "aaa111\trefs/heads/x\n"),
                                     (0, "eee555\trefs/heads/x\n")]),
                  ("pr list", (0, '[{"number": 340}]'))])
        res = publish.publish(self.update_ctx(f))
        self.assertTrue(res["updated"])
        self.assertEqual(res["number"], 340)
        self.assertFalse(any("pr create" in c for c in f.seen))

    def test_the_update_squashes_on_the_merge_base_without_a_reviewed_sha(self):
        f = Fake([("git diff --name-only develop...HEAD", (0, "src/cutlist/mod.rs\n")),
                  ("git rev-parse HEAD", (0, "eee555\n")),
                  ("git merge-base", (0, "bbb222\n")),
                  ("git merge-base --is-ancestor", (0, "")),
                  ("git rev-list --count", (0, "2\n")),
                  ("git push", (0, "ok")),
                  ("git ls-remote", [(0, "aaa111\trefs/heads/x\n"),
                                     (0, "eee555\trefs/heads/x\n")]),
                  ("pr list", (0, '[{"number": 340}]'))])
        publish.publish(self.update_ctx(f, reviewed_sha="aaa111"))
        self.assertIn("git reset --soft bbb222", f.seen)
        self.assertFalse(any("git diff --stat aaa111" in c for c in f.seen))

    def test_an_update_still_needs_a_body_to_open_one(self):
        import subprocess, sys
        r = subprocess.run([sys.executable, str(Path(__file__).resolve().parent.parent
                                                 / "bin" / "publish.py"),
                            "--worktree", "/tmp", "--branch", "b", "--title", "t"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


class Squash(unittest.TestCase):
    def test_a_single_commit_is_not_squashed(self):
        f = Fake(happy())
        publish.publish(ctx(f))
        self.assertFalse(any("reset --soft" in c for c in f.seen))

    def test_two_commits_are_squashed_on_the_merge_base_and_the_index_is_refreshed(self):
        f = Fake(happy(**{"git rev-list --count": (0, "3\n")}))
        publish.publish(ctx(f))
        reset = [c for c in f.seen if "reset --soft" in c]
        self.assertEqual(reset, ["git reset --soft bbb222"])
        i_add = f.seen.index("git add -A")
        i_commit = next(i for i, c in enumerate(f.seen) if c.startswith("git commit -m"))
        self.assertLess(i_add, i_commit)
        self.assertIn("(#298)", f.seen[i_commit])

    def test_a_tree_that_differs_from_the_reviewed_one_is_refused_before_the_push(self):
        f = Fake(happy(**{"git diff --stat aaa111": (0, " src/lib.rs | 2 +-\n")}))
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertIn("not the reviewed tree", str(e.exception))
        self.assertFalse(any("git push" in c for c in f.seen))

    def test_the_lease_names_the_branch_and_the_sha(self):
        f = Fake(happy())
        publish.publish(ctx(f))
        push = next(c for c in f.seen if "git push" in c)
        self.assertIn("--force-with-lease=fix/298-spec-migration:aaa111", push)
        self.assertNotIn("--force ", push)


class Body(unittest.TestCase):
    def test_a_body_without_a_closing_line_is_refused_before_the_pr_exists(self):
        f = Fake(happy())
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f, body="No link at all\n"))
        self.assertIn("Closes #N", str(e.exception))
        self.assertFalse(any("pr create" in c for c in f.seen))

    def test_src_changed_without_a_picture_line_is_refused(self):
        f = Fake(happy())
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f, body="Closes #298\n"))
        self.assertIn("No picture", str(e.exception))

    def test_docs_only_needs_no_picture(self):
        self.assertIsNone(publish.validate_body("Closes #1\n", ["docs/usage.md"]))

    def test_a_picture_is_enough(self):
        self.assertIsNone(publish.validate_body("Closes #1\n\n![shot](docs/images/x.png)\n",
                                                ["src/lib.rs"]))

    def test_an_html_image_is_enough(self):
        self.assertIsNone(publish.validate_body("Closes #1\n<img src='x.png'>\n",
                                                ["plugin.json"]))

    def test_no_issue_line_is_accepted(self):
        self.assertIsNone(publish.validate_body("No issue: housekeeping\nNo picture: x\n",
                                                ["src/lib.rs"]))

    def test_part_of_and_refs_are_accepted(self):
        for line in ("Part of #261", "Refs #332", "Fixes #306"):
            self.assertIsNone(publish.validate_body(line + "\nNo picture: x\n",
                                                    ["src/lib.rs"]))

    def test_the_body_is_read_back_and_must_match(self):
        f = Fake(happy(**{"pulls/400 --jq .body": (0, "Closes #298\n")}))
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertIn("read back", str(e.exception))

    def test_a_draft_claim_is_created_as_a_draft(self):
        f = Fake(happy())
        publish.publish(ctx(f, draft=True))
        create = next(c for c in f.seen if "pr create" in c)
        self.assertIn("--draft", create)

    def test_a_normal_pull_request_is_not_a_draft(self):
        f = Fake(happy())
        publish.publish(ctx(f))
        create = next(c for c in f.seen if "pr create" in c)
        self.assertNotIn("--draft", create)

    def test_the_create_uses_a_body_file_never_an_at_path(self):
        f = Fake(happy())
        publish.publish(ctx(f))
        create = next(c for c in f.seen if "pr create" in c)
        self.assertIn("--body-file /", create)
        self.assertNotIn("--body @", create)


class Failures(unittest.TestCase):
    def test_a_failed_push_is_a_real_failure(self):
        f = Fake(happy(**{"git push": (1, "rejected")}))
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertEqual(e.exception.code, 1)

    def test_the_fork_is_read_back(self):
        f = Fake(happy(**{"git ls-remote": [(0, ""), (0, "ddd444\trefs/heads/x\n")]}))
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f, expect_remote=None))
        self.assertIn("does not carry", str(e.exception))

    def test_gh_create_failing_is_a_real_failure(self):
        f = Fake(happy(**{"pr create": (1, "boom")}))
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertEqual(e.exception.code, 1)

    def test_a_create_without_a_number_is_unknown(self):
        f = Fake(happy(**{"pr create": (0, "something odd")}))
        with self.assertRaises(publish.Stop) as e:
            publish.publish(ctx(f))
        self.assertEqual(e.exception.code, 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
