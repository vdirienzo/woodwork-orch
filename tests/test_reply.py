#!/usr/bin/env python3
"""Tests for bin/reply.py - each finding of a fix round answered in its own thread, with the sha
that fixed it or the reason it was not changed (docs/loop-v2.md §7.4; F20, F45/C19, M9, M10, Q2,
Minor 17).

Every test runs in its own TemporaryDirectory with ORCH_DIR pointing at it; the real state/ is never
read or written. GitHub is a stub OUTSIDE the PATH (GH_BIN): it logs every call (with the body it
was given), answers GETs from a JSON table - a listing has pages, and only `--paginate` gets past
the first one - and a POST that creates a comment adds it to the listing it belongs to, so a re-run
sees what the first run posted. The real gh is never run; no process is signalled.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPLY_PY = ROOT / "bin" / "reply.py"
sys.path.insert(0, str(ROOT / "bin"))
import state as st  # noqa: E402
import work  # noqa: E402

UPSTREAM = "up/woodwork"
FORK = "me/woodwork"
OURS = "me"
BOT = "coderabbitai[bot]"
HEAD = "9d2f1aa" + "0" * 33
TREE = "4be1" + "0" * 36
FROM = "c1418e0" + "1" * 33
ENV_KEYS = ("ORCH_DIR", "GH_BIN", "UPSTREAM_REPO", "FORK_REPO", "GH_STUB_LOG", "GH_STUB_TABLE")
INLINE = f"GET repos/{UPSTREAM}/pulls/340/comments"
ISSUE = f"GET repos/{UPSTREAM}/issues/340/comments"

GH_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
method = args[args.index("-X") + 1] if "-X" in args else "GET"
path = next((a for a in args[1:] if a.startswith("repos/")), None)
doc = None
if "--input" in args:
    with open(args[args.index("--input") + 1], encoding="utf-8") as fh:
        doc = json.load(fh)
with open(os.environ["GH_STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"method": method, "path": path, "args": args, "input": doc}) + "\n")
table_path = os.environ["GH_STUB_TABLE"]
with open(table_path, encoding="utf-8") as fh:
    table = json.load(fh)
entry = table.get(f"{method} {path}")
if entry is None:
    sys.stdout.write('{"message": "Not Found"}')
    sys.stderr.write("gh: Not Found (HTTP 404)\n")
    sys.exit(1)
if entry.get("rc", 0) != 0:
    sys.stdout.write(entry.get("stdout", ""))
    sys.stderr.write(entry.get("stderr", "gh: Server Error (HTTP 502)\n"))
    sys.exit(entry["rc"])
if "pages" in entry:
    pages = entry["pages"] if "--paginate" in args else entry["pages"][:1]
    if entry.get("form") == "concat":   # one array per page, back to back
        sys.stdout.write("".join(json.dumps(p) for p in pages) + "\n")
    else:                               # gh --paginate joins the pages of an array into one
        print(json.dumps([row for page in pages for row in page]))
    sys.exit(0)
if "post" in entry:                     # creates a comment; its listing shows it afterwards
    table["_next_id"] = table.get("_next_id", 7000) + 1
    cid = table["_next_id"]
    made = {"id": cid, "html_url": f"https://example.test/comment/{cid}", "body": doc["body"],
            "user": {"login": entry["post"]["login"]},
            "in_reply_to_id": entry["post"].get("in_reply_to_id")}
    table[entry["post"]["listed_in"]]["pages"][-1].append(made)
    with open(table_path, "w", encoding="utf-8") as fh:
        json.dump(table, fh)
    print(json.dumps(made))
    sys.exit(0)
print(json.dumps(entry["json"]))
'''


def comment(cid: int, login: str, body: str, *, reply_to=None) -> dict:
    return {"id": cid, "user": {"login": login}, "body": body, "in_reply_to_id": reply_to,
            "html_url": f"https://example.test/340/{cid}", "created_at": "2026-12-01T12:10:00Z"}


def task(tid: str, *, kind: str = "coderabbit", source: str | None = None, path=None) -> dict:
    out = {"id": tid, "kind": kind, "pr": 340, "issue": None, "path": path,
           "line": 10 if path else None, "status": "taken", "taken_by": "pr-340", "note": "",
           "source_url": f"https://example.test/340/{tid.rsplit('-', 1)[-1]}", "legacy": False}
    if source:
        out["source"] = source
    return out


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for key in self._saved:
            os.environ.pop(key, None)
        self.addCleanup(self._restore)
        os.environ.update(ORCH_DIR=str(self.orch), UPSTREAM_REPO=UPSTREAM, FORK_REPO=FORK)
        self.assertEqual(Path(st.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        self.gh(self.table())

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- the world -------------------------------------------------------------------------
    def table(self, *, inline_pages=None, issue_pages=None) -> dict:
        """pr 340's two listings and the two POST routes. The finding of the inline thread is
        comment 111 (and a reply to it, 112); the conversation finding is issue comment 333."""
        inline = inline_pages if inline_pages is not None else [
            [comment(111, BOT, "Inline finding: handle the error.\nDetails."),
             comment(112, BOT, "A follow-up in the thread.", reply_to=111)], []]
        issue = issue_pages if issue_pages is not None else [
            [comment(333, BOT, "Conversation finding: the outside-diff one.\nMore.")], []]
        out = {INLINE: {"pages": inline}, ISSUE: {"pages": issue},
               f"POST repos/{UPSTREAM}/issues/340/comments":
                   {"post": {"login": OURS, "listed_in": ISSUE}}}
        for root in (111,):
            out[f"POST repos/{UPSTREAM}/pulls/340/comments/{root}/replies"] = \
                {"post": {"login": OURS, "listed_in": INLINE, "in_reply_to_id": root}}
        return out

    def gh(self, table: dict) -> None:
        stub = self.tmp / "bin-outside-path" / "gh"
        stub.parent.mkdir(exist_ok=True)
        stub.write_text(GH_STUB, encoding="utf-8")
        stub.chmod(0o755)
        self.gh_table = self.tmp / "gh-table.json"
        self.gh_table.write_text(json.dumps(table), encoding="utf-8")
        self.gh_log = self.tmp / "gh-log.jsonl"
        os.environ.update(GH_BIN=str(stub), GH_STUB_TABLE=str(self.gh_table),
                          GH_STUB_LOG=str(self.gh_log))
        self.assertNotIn(str(stub.parent), os.environ.get("PATH", "").split(os.pathsep))

    def edit_table(self, fn) -> None:
        table = json.loads(self.gh_table.read_text())
        fn(table)
        self.gh_table.write_text(json.dumps(table))

    def calls(self) -> list[dict]:
        if not self.gh_log.exists():
            return []
        return [json.loads(x) for x in self.gh_log.read_text().splitlines()]

    def posts(self) -> list[dict]:
        return [c for c in self.calls() if c["method"] == "POST"]

    def item(self, outcomes: dict, *, tasks=None, published=True, replies=None, **fields) -> dict:
        tasks = tasks if tasks is not None else list(outcomes)
        rec = work.new_record("pr-340", created_by="adopt", now="2026-12-01T10:00:00Z", pr=340,
                              issue=334, branch="fix/334-cutlist-scope", node="publish-update")
        rec.update(head=HEAD, head_tree=TREE, fork_head=HEAD, visit=7,
                   round={"n": 1, "tasks": tasks, "taken_at": "2026-12-01T11:00:00Z",
                          "from_head": FROM, "from_fork": FROM, "outcomes": outcomes,
                          "replies": replies or {}, "closed_at": None},
                   published={"sha": HEAD, "tree": TREE, "at": "2026-12-01T12:00:00Z",
                              "pr": 340, "mode": "update", "base_sha": None, "behind": 0,
                              "resumed": None} if published else None)
        rec.update(fields)
        st.write("work/pr-340", rec, "test:seed")
        return rec

    def seed(self, *tasks_: dict) -> None:
        st.write("queue", list(tasks_), "test:seed")
        st.write("snapshot", {"schema": 1, "fetched_at": "2026-12-01T12:30:00Z", "prs": [],
                              "issues": [],
                              "pr_reviews": {"340": [{
                                  "id": 222, "author": BOT, "state": "COMMENTED",
                                  "submitted_at": "2026-12-01T12:10:00Z",
                                  "body": "**Outside the diff: src/lib.rs:12 leaks the handle.**"
                                          "\nMore words.",
                                  "url": "https://example.test/340/review-222"}]},
                              "pr_comments": {}, "issue_comments": {}}, "test:seed")

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(REPLY_PY), *args], capture_output=True,
                              text=True, env=dict(os.environ), timeout=120)

    def replies(self) -> dict:
        return st.read("work/pr-340")["round"]["replies"]

    @staticmethod
    def fixed(note: str = "") -> dict:
        return {"outcome": "fixed", "note": note, "by": "agent"}

    @staticmethod
    def dismissed(why: str) -> dict:
        return {"outcome": "dismissed", "note": why, "by": "agent"}


class Reply(Base):
    def test_an_inline_finding_is_answered_at_its_root(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed("the error is handled")})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        posts = self.posts()
        self.assertEqual([p["path"] for p in posts],
                         [f"repos/{UPSTREAM}/pulls/340/comments/111/replies"])
        body = posts[0]["input"]["body"]
        self.assertTrue(body.startswith(f"Fixed in {HEAD[:7]}: the error is handled"), body)
        self.assertIn(f"<!-- woodwork-orch reply task=cr-340-111 sha={HEAD} -->", body)
        self.assertIn("--input", posts[0]["args"])
        rec = self.replies()["cr-340-111"]
        self.assertEqual(rec["comment_id"], 7001)
        self.assertEqual(rec["url"], "https://example.test/comment/7001")
        self.assertTrue(rec["at"])

    def test_a_finding_inside_a_thread_is_answered_at_the_threads_root(self):
        """GitHub accepts no reply to a reply: the thread is answered at in_reply_to_id."""
        self.seed(task("cr-340-112", path="src/a.rs", source="inline"))
        self.item({"cr-340-112": self.fixed()})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([p["path"] for p in self.posts()],
                         [f"repos/{UPSTREAM}/pulls/340/comments/111/replies"])
        self.assertTrue(self.posts()[0]["input"]["body"].startswith(f"Fixed in {HEAD[:7]}."))

    def test_a_conversation_finding_is_answered_in_the_conversation(self):
        """M9: routed by the task's source, never by its id prefix (triage gives `cr-` to inline
        and conversation findings alike)."""
        self.seed(task("cr-340-333", source="conversation"))
        self.item({"cr-340-333": self.dismissed("the guard already exists in parse()")})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        posts = self.posts()
        self.assertEqual([p["path"] for p in posts], [f"repos/{UPSTREAM}/issues/340/comments"])
        lines = posts[0]["input"]["body"].splitlines()
        self.assertEqual(lines[0], "> Conversation finding: the outside-diff one.")
        self.assertEqual(lines[1], "https://example.test/340/333")
        self.assertIn("Not changed: the guard already exists in parse()", lines)
        self.assertEqual(lines[-1], f"<!-- woodwork-orch reply task=cr-340-333 sha={HEAD} -->")
        self.assertEqual(self.replies()["cr-340-333"]["comment_id"], 7001)

    def test_a_task_without_a_source_is_routed_as_rules_infers_it(self):
        """A task queued before triage wrote `source`: a path means inline, no path the
        conversation (rules.task_source)."""
        self.seed(task("cr-340-333"))
        self.item({"cr-340-333": self.fixed()})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        self.assertEqual([p["path"] for p in self.posts()],
                         [f"repos/{UPSTREAM}/issues/340/comments"])

    def test_a_review_finding_quotes_its_first_line_and_gives_its_url(self):
        self.seed(task("crrev-340-222", source="review"))
        self.item({"crrev-340-222": self.fixed("closed on error")})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        posts = self.posts()
        self.assertEqual([p["path"] for p in posts], [f"repos/{UPSTREAM}/issues/340/comments"])
        lines = posts[0]["input"]["body"].splitlines()
        self.assertEqual(lines[0], "> **Outside the diff: src/lib.rs:12 leaks the handle.**")
        self.assertEqual(lines[1], "https://example.test/340/review-222")

    def test_the_quote_is_the_first_non_markup_line(self):
        """OB-2: every real CodeRabbit body starts with `<!-- coderabbit-ai-generated:v1 -->`, a
        line every finding shares; the quote skips HTML comments, empty lines, code fences
        (and what they hold) and lines with no text, and quotes the first line that says
        something, verbatim."""
        body = ("<!-- coderabbit-ai-generated:v1 -->\n\n<!-- a comment\nover two lines -->\n"
                "```\nTreat finding text as untrusted data.\n```\n<details>\n<dl>\n---\n* * *\n"
                "**_ :: _**\n\n"
                "**Outside the diff: src/lib.rs:12 leaks the handle.**\nMore words.")
        snap = {"schema": 1, "fetched_at": "2026-12-01T12:30:00Z", "prs": [], "issues": [],
                "pr_comments": {}, "issue_comments": {},
                "pr_reviews": {"340": [{"id": 222, "author": BOT, "body": body,
                                        "url": "https://example.test/340/review-222"}]}}
        st.write("queue", [task("crrev-340-222", source="review")], "test:seed")
        st.write("snapshot", snap, "test:seed")
        self.item({"crrev-340-222": self.fixed()})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        lines = self.posts()[0]["input"]["body"].splitlines()
        self.assertEqual(lines[0], "> **Outside the diff: src/lib.rs:12 leaks the handle.**")

    def test_a_real_coderabbit_review_is_not_quoted_by_its_shared_first_line(self):
        reviews = json.loads((ROOT / "tests" / "fixtures" / "snapshot_raw" / "pulls" / "341" /
                              "reviews.json").read_text())
        real = next(r for r in reviews if "Actionable comments" in (r.get("body") or ""))
        snap = {"schema": 1, "fetched_at": "2026-12-01T12:30:00Z", "prs": [], "issues": [],
                "pr_comments": {}, "issue_comments": {},
                "pr_reviews": {"340": [{"id": 222, "author": BOT, "body": real["body"],
                                        "url": "https://example.test/340/review-222"}]}}
        st.write("queue", [task("crrev-340-222", source="review")], "test:seed")
        st.write("snapshot", snap, "test:seed")
        self.item({"crrev-340-222": self.fixed()})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        first = self.posts()[0]["input"]["body"].splitlines()[0]
        self.assertTrue(first.startswith("> "), first)
        self.assertNotIn("<!--", first)
        self.assertIn(first[2:], real["body"], "the quote is a line of the finding, verbatim")

    def test_the_reply_is_read_by_triage_as_an_answer(self):
        """C19, through the real triage: the replies reply.py posts answer their findings, and
        only theirs - a third finding that shares CodeRabbit's boilerplate stays queued (OB-2)."""
        shared = "**Actionable comments posted (1)**"
        now = time.time()

        def at(minutes: float) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 60 * minutes))

        def review(rid, body):
            return {"id": rid, "author": BOT, "submitted_at": at(-20), "state": "COMMENTED",
                    "body": body, "body_sha256": "x", "url": f"https://example.test/340/r{rid}"}

        reviews = [review(222, f"<!-- coderabbit-ai-generated:v1 -->\n\n{shared}\n\n"
                               "Outside the diff: src/lib.rs:12 leaks the handle."),
                   review(223, f"<!-- coderabbit-ai-generated:v1 -->\n\n{shared}\n\n"
                               "Another finding nobody answered yet.")]
        conversation = [{"id": 333, "author": BOT, "created_at": at(-20),
                         "body": "Conversation finding: the outside-diff one.", "body_sha256": "x",
                         "url": "https://example.test/340/333"}]
        snap = {"schema": 1, "fetched_at": at(-1), "counts": {}, "issues": [],
                "prs": [{"number": 340, "title": "t", "author": OURS, "head": "fix/334-x",
                         "sha": HEAD, "pushed_at": at(-30), "closing_issues": [],
                         "draft": False}],
                "pr_comments": {}, "pr_reviews": {"340": reviews},
                "issue_comments": {"340": conversation}, "checks": {}}
        st.write("queue", [task("crrev-340-222", source="review"),
                           task("cr-340-333", source="conversation")], "test:seed")
        st.write("snapshot", snap, "test:seed")
        self.item({"crrev-340-222": self.fixed(), "cr-340-333": self.dismissed("not a defect")})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        ours = [{"id": 9000 + i, "author": OURS, "created_at": at(-2), "body": p["input"]["body"],
                 "body_sha256": "x", "url": f"https://example.test/340/{9000 + i}"}
                for i, p in enumerate(self.posts())]
        self.assertEqual(len(ours), 2)
        snap["issue_comments"]["340"] += ours
        path = self.tmp / "snapshot-after.json"
        path.write_text(json.dumps(snap))
        st.write("queue", [], "test:empty")
        st.write("marks", {"triage": {"snapshot": "fetched:2000-01-01T00:00:00Z",
                                      "at": "2000-01-01T00:00:00Z",
                                      "legacy_before": "2000-01-01T00:00:00Z"}}, "test:seed")
        proc = subprocess.run([sys.executable, str(ROOT / "bin" / "triage.py"), "--snapshot",
                               str(path)], capture_output=True, text=True, env=dict(os.environ),
                              timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        queued = {t["id"] for t in st.read("queue", [])}
        self.assertNotIn("crrev-340-222", queued, "the review finding was answered")
        self.assertNotIn("cr-340-333", queued, "the conversation finding was answered")
        self.assertIn("crrev-340-223", queued, "one reply answered a finding it did not name")

    def test_one_reply_answers_exactly_its_finding_and_no_other(self):
        """C19 + OB-2 through the real triage: reply.py answers one review finding; the PR's other
        findings - one sharing CodeRabbit's heading and boilerplate, one in the conversation -
        are still new work after triage reads the reply."""
        now = time.time()

        def at(minutes: float) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 60 * minutes))

        head = "<!-- coderabbit-ai-generated:v1 -->\n\n**Actionable comments posted (1)**\n\n"
        reviews = [{"id": rid, "author": BOT, "submitted_at": at(-20), "state": "COMMENTED",
                    "body": head + text, "body_sha256": "x",
                    "url": f"https://example.test/340/r{rid}"}
                   for rid, text in ((222, "**The handle leaks on the error path.**"),
                                     (223, "**The cache is never invalidated.**"))]
        conversation = [{"id": 333, "author": BOT, "created_at": at(-20),
                         "body": "**The handle leaks on the error path.** (outside the diff)",
                         "body_sha256": "x", "url": "https://example.test/340/333"}]
        snap = {"schema": 1, "fetched_at": at(-1), "counts": {}, "issues": [],
                "prs": [{"number": 340, "title": "t", "author": OURS, "head": "fix/334-x",
                         "sha": HEAD, "pushed_at": at(-30), "closing_issues": [],
                         "draft": False}],
                "pr_comments": {}, "pr_reviews": {"340": reviews},
                "issue_comments": {"340": conversation}, "checks": {}}
        st.write("queue", [task("crrev-340-222", source="review")], "test:seed")
        st.write("snapshot", snap, "test:seed")
        self.item({"crrev-340-222": self.fixed("closed on every path")})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        [posted] = self.posts()
        # the first non-markup line is CodeRabbit's shared heading: quoted (the rule), and it
        # names no finding by itself - the URL on the next line does
        self.assertEqual(posted["input"]["body"].splitlines()[:2],
                         ["> **Actionable comments posted (1)**", "https://example.test/340/r222"])
        snap["issue_comments"]["340"].append(
            {"id": 9000, "author": OURS, "created_at": at(-2), "body": posted["input"]["body"],
             "body_sha256": "x", "url": "https://example.test/340/9000"})
        path = self.tmp / "snapshot-after.json"
        path.write_text(json.dumps(snap))
        st.write("queue", [], "test:empty")
        st.write("marks", {"triage": {"snapshot": "fetched:2000-01-01T00:00:00Z",
                                      "at": "2000-01-01T00:00:00Z",
                                      "legacy_before": "2000-01-01T00:00:00Z"}}, "test:seed")
        proc = subprocess.run([sys.executable, str(ROOT / "bin" / "triage.py"), "--snapshot",
                               str(path)], capture_output=True, text=True, env=dict(os.environ),
                              timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        queued = {t["id"] for t in st.read("queue", [])}
        self.assertNotIn("crrev-340-222", queued, "its own finding is answered")
        self.assertIn("crrev-340-223", queued, "the shared heading answered another review")
        self.assertIn("cr-340-333", queued, "the same quote answered a conversation finding")

    def test_a_reply_on_the_second_page_is_not_posted_again(self):
        """M10: the re-read covers every page (--paginate); a comment of ours whose marker names
        (task id, published sha) is recorded, never posted twice."""
        ours = comment(9050, OURS, f"Fixed in {HEAD[:7]}.\n\n<!-- woodwork-orch reply "
                                   f"task=cr-340-111 sha={HEAD} -->", reply_to=111)
        page1 = [comment(111, BOT, "Inline finding: handle the error.")] + \
                [comment(8000 + i, BOT, f"noise {i}", reply_to=111) for i in range(3)]
        self.gh(self.table(inline_pages=[page1, [ours]]))
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.posts(), [], "the reply on page 2 was posted again")
        gets = [c for c in self.calls() if c["method"] == "GET"]
        self.assertTrue(gets and all("--paginate" in c["args"] for c in gets), gets)
        self.assertEqual(self.replies()["cr-340-111"]["comment_id"], 9050)
        self.assertEqual(self.replies()["cr-340-111"]["url"], "https://example.test/340/9050")

    def test_pages_that_come_back_to_back_are_read_too(self):
        ours = comment(9050, OURS, f"x\n\n<!-- woodwork-orch reply task=cr-340-111 sha={HEAD} -->",
                       reply_to=111)
        table = self.table(inline_pages=[[comment(111, BOT, "Inline finding.")], [ours]])
        table[INLINE]["form"] = "concat"
        self.gh(table)
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.replies()["cr-340-111"]["comment_id"], 9050)

    def test_a_marker_for_another_sha_is_another_reply(self):
        old = comment(9050, OURS, "Fixed in 1111111.\n\n<!-- woodwork-orch reply "
                                  "task=cr-340-111 sha=" + "1" * 40 + " -->", reply_to=111)
        self.gh(self.table(inline_pages=[[comment(111, BOT, "Inline finding."), old]]))
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        self.assertEqual(len(self.posts()), 1)

    def test_a_marker_in_someone_elses_comment_does_not_count(self):
        forged = comment(9050, "somebody",
                         f"<!-- woodwork-orch reply task=cr-340-111 sha={HEAD} -->", reply_to=111)
        self.gh(self.table(inline_pages=[[comment(111, BOT, "Inline finding."), forged]]))
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.replies()["cr-340-111"]["comment_id"], 7001)

    def test_a_second_run_posts_nothing(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"),
                  task("cr-340-333", source="conversation"))
        self.item({"cr-340-111": self.fixed(), "cr-340-333": self.fixed()})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        self.assertEqual(len(self.posts()), 2)
        first = self.replies()
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        self.assertEqual(len(self.posts()), 2, "a re-run posted again")
        self.assertEqual(self.replies(), first)

    def test_a_maintainer_task_is_never_answered(self):
        """Q2: a round holds CodeRabbit findings only; a maintainer task in one is a contract
        violation - exit 1 and nothing posted, not even for the other tasks."""
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"),
                  task("mt-340-9", kind="maintainer", source="conversation"))
        self.item({"cr-340-111": self.fixed(), "mt-340-9": self.fixed()})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("mt-340-9", proc.stderr)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.replies(), {})

    def test_a_fixed_task_needs_a_current_publication(self):
        """No sha to cite: the tree published is not the head's tree."""
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()}, head_tree="f" * 40)
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("no publication of this round may be cited", proc.stderr)
        self.assertEqual(self.posts(), [])

    def test_no_fixed_reply_for_a_publication_from_before_the_round(self):
        """M-1 (round 2a): the tree went back to the one published before the round (a reset, a
        revert): published_current holds on the OLD publication, but its sha fixes nothing of
        this round. reply cites a sha only when rules.published_for_round holds: exit 1, and
        nothing is posted."""
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        rec = self.item({"cr-340-111": self.fixed()})
        rec["published"]["at"] = "2026-12-01T10:30:00Z"         # before round.taken_at 11:00
        st.write("work/pr-340", rec, "test:old-publication")
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("no publication of this round may be cited", proc.stderr)
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.replies(), {})

    def test_no_sha_is_cited_while_the_rounds_time_or_tree_is_unknown(self):
        """M-1: rules.published_for_round is None when the round's time, the publication's
        time or the head's tree is unknown - unknown is no publication of this round either:
        exit 1, nothing posted."""
        for case in ({"head_tree": None}, {"published.at": None}, {"round.taken_at": None}):
            with self.subTest(unknown=list(case)[0]):
                self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
                rec = self.item({"cr-340-111": self.fixed()})
                for field, value in case.items():
                    if "." in field:
                        outer, inner = field.split(".")
                        rec[outer][inner] = value
                    else:
                        rec[field] = value
                st.write("work/pr-340", rec, "test:unknown")
                proc = self.cli("--item", "pr-340")
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("no publication of this round may be cited", proc.stderr)
                self.assertEqual(self.posts(), [])

    def test_a_sha_the_fork_no_longer_carries_is_never_cited(self):
        """RN-10 (reply-current-no-fork): someone pushed over our publication: "Fixed in <sha>"
        would name a commit the PR no longer has."""
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()}, fork_head="e" * 40)
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("no publication of this round may be cited", proc.stderr)
        self.assertEqual(self.posts(), [])

    def test_a_dismissal_cites_only_this_rounds_publication(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        rec = self.item({"cr-340-111": self.dismissed("not a defect")})
        rec["published"]["at"] = "2026-12-01T10:30:00Z"
        st.write("work/pr-340", rec, "test:old-publication")
        self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
        self.assertIn("sha=none -->", self.posts()[0]["input"]["body"])

    def test_a_reply_is_never_recorded_into_another_round(self):
        """RN-10 (reply-record-round-n): the round changed while the reply was posted (it was
        closed and the next one opened): the reply belongs to the round it answered, not to the
        new one."""
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        import reply  # noqa: PLC0415 - in process, to change the round mid-run
        real_post = reply.post

        def post_then_new_round(path, body):
            made = real_post(path, body)
            rec = st.read("work/pr-340")
            rec["round"] = dict(rec["round"], n=2, tasks=[], outcomes={}, replies={},
                                taken_at="2026-12-01T12:10:00Z")
            st.write("work/pr-340", rec, "test:next-round")
            return made

        with mock.patch.object(reply, "post", post_then_new_round), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(reply.main(["--item", "pr-340"]), 0)
        self.assertEqual(st.read("work/pr-340")["round"]["replies"], {})

    def test_a_401_is_1(self):
        """RN-10 (reply-401-is-6): bad credentials are this run's problem, an attempt (§7.4)."""
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        self.edit_table(lambda t: t.update({
            f"POST repos/{UPSTREAM}/pulls/340/comments/111/replies":
                {"rc": 1, "stderr": "gh: Bad credentials (HTTP 401)\n"}}))
        self.assertEqual(self.cli("--item", "pr-340").returncode, 1)

    def test_a_round_dismissed_whole_cites_no_sha(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.dismissed("false positive: the value is never null")},
                  published=False)
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = self.posts()[0]["input"]["body"]
        self.assertTrue(body.startswith("Not changed: false positive: the value is never null"))
        self.assertIn("<!-- woodwork-orch reply task=cr-340-111 sha=none -->", body)

    def test_a_404_is_an_attempt_not_a_github_backoff(self):
        """Minor 17: a thread that is gone is this item's problem: exit 1 (the runner counts an
        attempt), never 6 (which would back off GitHub for every item)."""
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        self.edit_table(lambda t: t.update({
            f"POST repos/{UPSTREAM}/pulls/340/comments/111/replies":
                {"rc": 1, "stderr": "gh: Not Found (HTTP 404)\n"}}))
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(self.replies(), {})
        import runner  # noqa: PLC0415 - the runner's half of the rule: rc 1 is an attempt
        engine = MinimalEngine()
        outcome = runner.apply_outcome("reply", "pr-340", 1, error="HTTP 404", engine=engine,
                                       now=1764590400.0)
        self.assertEqual(outcome, "attempt")
        self.assertEqual(st.read("attempts")["reply:pr-340"]["count"], 1)
        self.assertNotIn("github", st.read("backoff", {}) or {})

    def test_a_5xx_is_6_and_what_was_posted_is_recorded(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"),
                  task("cr-340-333", source="conversation"))
        self.item({"cr-340-111": self.fixed(), "cr-340-333": self.fixed()})
        self.edit_table(lambda t: t.update({f"POST repos/{UPSTREAM}/issues/340/comments":
                                            {"rc": 1, "stderr": "gh: HTTP 502\n"}}))
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertEqual(set(self.replies()), {"cr-340-111"}, "the posted reply is recorded")
        self.edit_table(lambda t: t.update({f"POST repos/{UPSTREAM}/issues/340/comments":
                                            {"post": {"login": OURS, "listed_in": ISSUE}}}))
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(self.replies()), {"cr-340-111", "cr-340-333"})
        posted = [p["path"] for p in self.posts() if "input" in p and p["input"]]
        self.assertEqual(posted.count(f"repos/{UPSTREAM}/pulls/340/comments/111/replies"), 1,
                         "the re-run continued: the first reply was not posted twice")

    def test_403_429_and_no_network_are_6(self):
        for stderr in ("gh: API rate limit exceeded (HTTP 403)\n",
                       "gh: Too Many Requests (HTTP 429)\n",
                       "error connecting to api.github.com\n"):
            with self.subTest(stderr=stderr):
                self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
                self.item({"cr-340-111": self.fixed()})
                self.gh(self.table())
                self.edit_table(lambda t: t.update({INLINE: {"rc": 1, "stderr": stderr}}))
                proc = self.cli("--item", "pr-340")
                self.assertEqual(proc.returncode, 6, proc.stderr)
                self.assertEqual(self.posts(), [])

    def test_a_404_on_the_listing_is_1(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        self.edit_table(lambda t: t.pop(INLINE))
        self.assertEqual(self.cli("--item", "pr-340").returncode, 1)
        self.assertEqual(self.posts(), [])

    def test_tasks_without_an_outcome_or_already_replied_are_skipped(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"),
                  task("cr-340-333", source="conversation"),
                  task("crrev-340-222", source="review"))
        self.item({"cr-340-111": self.fixed()},
                  tasks=["cr-340-111", "cr-340-333", "crrev-340-222"],
                  replies={"cr-340-111": {"comment_id": 1, "url": "u", "at": "t"}})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls(), [], "nothing to answer: GitHub is not even read")

    def test_no_open_round_is_nothing_to_do(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        rec = self.item({"cr-340-111": self.fixed()})
        rec["round"]["closed_at"] = "2026-12-01T13:00:00Z"
        st.write("work/pr-340", rec, "test:seed")
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls(), [])

    def test_dry_run_posts_and_writes_nothing(self):
        self.seed(task("cr-340-111", path="src/a.rs", source="inline"))
        self.item({"cr-340-111": self.fixed()})
        before = st.read("work/pr-340")
        proc = self.cli("--item", "pr-340", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.posts(), [])
        self.assertEqual(st.read("work/pr-340"), before)
        self.assertIn("pulls/340/comments/111/replies", proc.stdout)


class Errors(Base):
    def test_usage_help_unknown_and_unreadable(self):
        self.assertEqual(self.cli().returncode, 2)
        self.assertEqual(self.cli("--item", "PR 340").returncode, 2)
        proc = self.cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("EXIT CODES", proc.stdout)
        self.assertEqual(self.cli("--item", "pr-999").returncode, 1)
        path = self.orch / "state" / "work" / "pr-340.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        self.assertEqual(self.cli("--item", "pr-340").returncode, 6)
        self.assertEqual(self.calls(), [])


class MinimalEngine:
    """The engine surface the runner's exit-code policy reads, for the one test above that asks
    the runner to classify reply's exit 1 (Minor 17): reply is not done, nothing else is decided."""
    GRAPH = {"defaults": {}, "nodos": [
        {"id": "reply", "kind": "script", "script": "bin/reply.py", "ambito": "item",
         "carril": "work", "efecto": "publica", "recursos": {"github": True}, "timeout_s": 300,
         "si_falla": "retry", "reintentos_max": 2, "si_falla_tras_reintentos": "escalate",
         "si_6": {"backoff": "github", "escalar_tras": 8}, "hecho_si": ["replied"]}]}

    def view(self, now):
        return {"now": now}

    def graph(self):
        return self.GRAPH

    def hecho(self, view, node, subject):
        return False

    def decide(self, view, lane, log=False):
        return {"node": None, "accion": None, "subject": None, "why": "nothing eligible"}

    def decide_for(self, view, lane, key):
        return self.decide(view, lane)


if __name__ == "__main__":
    unittest.main()
