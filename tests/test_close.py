#!/usr/bin/env python3
"""Tests for bin/close.py - merged, closed or abandoned: confirmed with GitHub, recorded, released,
and nothing deleted (docs/loop-v2.md §7.4; F19, F51, D4, M16, Minor 6).

Every test runs in its own TemporaryDirectory with ORCH_DIR pointing at it; the real state/ is never
read or written. GitHub is a stub OUTSIDE the PATH (GH_BIN) that logs its argv and answers from a
JSON table; the real gh is never run. Git is a synthetic repo under the temp dir. No process is
signalled.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLOSE_PY = ROOT / "bin" / "close.py"
sys.path.insert(0, str(ROOT / "bin"))
import lease  # noqa: E402
import state as st  # noqa: E402
import work  # noqa: E402

UPSTREAM = "up/woodwork"
FORK = "me/woodwork"
ENV_KEYS = ("ORCH_DIR", "GH_BIN", "UPSTREAM_REPO", "FORK_REPO", "GH_STUB_LOG", "GH_STUB_TABLE")

# A gh stub: `gh api [-X METHOD] <path> ...` answers table["<METHOD> <path>"]; every call is logged.
GH_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
method = args[args.index("-X") + 1] if "-X" in args else "GET"
path = next((a for a in args[1:] if a.startswith("repos/")), None)
with open(os.environ["GH_STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"method": method, "path": path, "args": args}) + "\n")
table = json.load(open(os.environ["GH_STUB_TABLE"], encoding="utf-8"))
entry = table.get(f"{method} {path}")
if entry is None:
    sys.stdout.write('{"message": "Not Found"}')
    sys.stderr.write("gh: Not Found (HTTP 404)\n")
    sys.exit(1)
if entry.get("rc", 0) != 0:
    sys.stderr.write(entry.get("stderr", "gh: HTTP 502\n"))
    sys.exit(entry["rc"])
print(json.dumps(entry["json"]))
'''


def git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
    return env


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env=git_env(), check=True).stdout.strip()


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
        self.gh({})

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- helpers ---------------------------------------------------------------------------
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

    def gh_calls(self) -> list[dict]:
        if not self.gh_log.exists():
            return []
        return [json.loads(x) for x in self.gh_log.read_text().splitlines()]

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(CLOSE_PY), *args], capture_output=True,
                              text=True, env=dict(os.environ), timeout=120)

    def record(self, key: str, **fields) -> dict:
        n = int(key.split("-")[1]) if key.startswith(("pr-", "issue-")) else None
        rec = work.new_record(key, created_by="adopt", now="2026-12-01T10:00:00Z",
                              pr=n if key.startswith("pr-") else fields.pop("pr", None),
                              issue=n if key.startswith("issue-") else fields.pop("issue", None),
                              branch=fields.pop("branch", f"fix/{n}-thing"),
                              node=fields.pop("node", "waiting"))
        rec.update(fields)
        st.write(f"work/{key}", rec, "test:seed")
        return rec

    def read(self, name: str):
        return st.read(name)

    def queue(self) -> dict:
        return {t["id"]: t for t in st.read("queue", [])}

    def pull(self, n: int, *, state_: str, merged: bool) -> dict:
        return {f"GET repos/{UPSTREAM}/pulls/{n}": {"json": {
            "number": n, "state": state_, "merged": merged,
            "merged_at": "2026-12-01T17:00:00Z" if merged else None,
            "closed_at": "2026-12-01T17:00:00Z" if state_ == "closed" else None}}}

    def seed_queue(self) -> None:
        st.write("queue", [
            {"id": "cr-340-1", "kind": "coderabbit", "pr": 340, "status": "new", "note": ""},
            {"id": "cr-340-2", "kind": "coderabbit", "pr": 340, "status": "taken", "note": "",
             "taken_by": "pr-340"},
            {"id": "man-fix-pr-340-aaaaaaa-v3", "kind": "manual", "node": "fix",
             "subject": "pr-340", "status": "new", "note": ""},
            {"id": "q-pr-340-gate-v4-n1", "kind": "question", "node": "gate",
             "subject": "pr-340", "status": "new", "note": ""},
            {"id": "mt-340-9", "kind": "maintainer", "pr": 340, "status": "new", "note": ""},
            {"id": "cr-341-1", "kind": "coderabbit", "pr": 341, "status": "new", "note": ""},
        ], "test:seed")


class Close(Base):
    def test_a_merged_pr_is_confirmed_and_closed(self):
        """F19: a PR that left the snapshot is confirmed with GET pulls/<n> before anything."""
        self.record("pr-340", parked={"reason": "manual:fix", "node": "fix", "wake_on": "result",
                                      "since": "2026-12-01T11:00:00Z", "task": None})
        self.seed_queue()
        self.gh(self.pull(340, state_="closed", merged=True))
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self.gh_calls()
        self.assertEqual([(c["method"], c["path"]) for c in calls],
                         [("GET", f"repos/{UPSTREAM}/pulls/340")])
        rec = self.read("work/pr-340")
        self.assertEqual(rec["closed"]["outcome"], "merged")
        self.assertEqual(rec["closed"]["by"], "close")
        self.assertIsNone(rec["parked"])
        self.assertEqual(rec["gone"]["state"], "closed")
        self.assertTrue(rec["gone"]["merged"])
        self.assertEqual(rec["gone"]["merged_at"], "2026-12-01T17:00:00Z")
        self.assertEqual(rec["gone"]["closed_at"], "2026-12-01T17:00:00Z")
        self.assertTrue(rec["gone"]["checked_at"])
        q = self.queue()
        for tid in ("cr-340-1", "cr-340-2", "man-fix-pr-340-aaaaaaa-v3", "q-pr-340-gate-v4-n1"):
            self.assertEqual(q[tid]["status"], "dismissed", tid)
        self.assertEqual(q["mt-340-9"]["status"], "new", "a maintainer comment stays for a human")
        self.assertEqual(q["cr-341-1"]["status"], "new", "another PR's task is not touched")

    def test_a_merge_is_read_from_either_field(self):
        """RN-10: GitHub's `merged` flag and `merged_at` each prove the merge on their own."""
        for merged, merged_at in ((True, None), (None, "2026-12-01T17:00:00Z")):
            with self.subTest(merged=merged, merged_at=merged_at):
                self.record("pr-340")
                answer = {"number": 340, "state": "closed", "closed_at": "2026-12-01T17:00:00Z",
                          "merged_at": merged_at}
                if merged is not None:
                    answer["merged"] = merged
                self.gh({f"GET repos/{UPSTREAM}/pulls/340": {"json": answer}})
                self.assertEqual(self.cli("--item", "pr-340").returncode, 0)
                self.assertEqual(st.read("work/pr-340")["closed"]["outcome"], "merged")

    def test_closed_without_merge_is_abandoned(self):
        """F51: closed and not merged is `abandoned`."""
        self.record("pr-340")
        self.gh(self.pull(340, state_="closed", merged=False))
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rec = self.read("work/pr-340")
        self.assertEqual(rec["closed"]["outcome"], "abandoned")
        self.assertFalse(rec["gone"]["merged"])
        self.assertIn("without merge", rec["closed"]["note"])

    def test_an_open_pr_records_gone_and_closes_nothing(self):
        """The snapshot was stale: W:gone says open (item_gone becomes False), exit 0."""
        self.record("pr-340")
        self.seed_queue()
        before = self.queue()
        self.gh(self.pull(340, state_="open", merged=False))
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rec = self.read("work/pr-340")
        self.assertIsNone(rec["closed"])
        self.assertEqual(rec["gone"]["state"], "open")
        self.assertFalse(rec["gone"]["merged"])
        self.assertEqual(self.queue(), before)
        self.assertIn("open", proc.stdout)

    def test_an_issue_item_without_a_pr_reads_the_issue(self):
        self.record("issue-380", node="claimed")
        self.gh({f"GET repos/{UPSTREAM}/issues/380": {"json": {
            "number": 380, "state": "closed", "closed_at": "2026-12-01T16:00:00Z"}}})
        proc = self.cli("--item", "issue-380")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c["path"] for c in self.gh_calls()], [f"repos/{UPSTREAM}/issues/380"])
        rec = self.read("work/issue-380")
        self.assertEqual(rec["closed"]["outcome"], "issue-closed")
        self.assertEqual(rec["gone"]["state"], "closed")
        self.assertFalse(rec["gone"]["merged"])

    def test_an_issue_item_with_a_pr_reads_the_pr(self):
        """A key never changes: issue-380 that later got PR #401 is closed by its PR."""
        self.record("issue-380", pr=401)
        self.gh(self.pull(401, state_="closed", merged=True))
        proc = self.cli("--item", "issue-380")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c["path"] for c in self.gh_calls()], [f"repos/{UPSTREAM}/pulls/401"])
        self.assertEqual(self.read("work/issue-380")["closed"]["outcome"], "merged")

    def test_close_goes_through_close_item(self):
        """M16: the one closing rule is work.close_item, in one transaction with W:gone, and
        close.py writes no other field (Minor 6)."""
        before = self.record("pr-340", node="waiting", visit=3, rondas={"fix": 1})
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=4)
        self.gh(self.pull(340, state_="closed", merged=True))
        sys.path.insert(0, str(ROOT / "bin"))
        import close  # noqa: PLC0415 - the module under test, in-process for the spy
        calls = []
        real = work.close_item

        def spy(tx, key, outcome, by, note="", **kw):
            calls.append({"key": key, "outcome": outcome, "by": by, "note": note,
                          "in_tx": st.lock_held()})
            return real(tx, key, outcome, by, note, **kw)

        with mock.patch.object(work, "close_item", spy), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(close.main(["--item", "pr-340"]), 0)
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual((calls[0]["key"], calls[0]["outcome"], calls[0]["by"]),
                         ("pr-340", "merged", "close"))
        self.assertTrue(calls[0]["in_tx"], "close_item runs inside close.py's transaction")
        after = self.read("work/pr-340")
        changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
        self.assertEqual(changed, {"gone", "closed"}, "close.py writes gone, close_item closed")
        slot = st.read("slots/1")
        self.assertEqual(slot["state"], "free", "the item's lease is released in the state")
        self.assertEqual(slot["last"]["lease"], held["lease"])
        tx_ids = {line.get("tx") for line in self.history() if line["action"].startswith("close")
                  or line["action"].startswith("work:close") or line["action"] == "lease:release"}
        self.assertEqual(len(tx_ids), 1, "W:gone, closed and the release are one transaction")

    def test_close_deletes_nothing(self):
        """D4: the worktree, the branch, the target dirs and every state file stay."""
        repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", "-b", "develop", str(repo)], check=True,
                       env=git_env())
        (repo / "a.txt").write_text("one\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base")
        wt = self.tmp / "wt-340"
        git(repo, "worktree", "add", "-q", "-b", "fix/340-thing", str(wt))
        target = self.orch / "targets" / "slot-1" / "debug"
        target.mkdir(parents=True)
        (target / "artifact").write_text("x")
        self.record("pr-340", worktree=str(wt))
        self.seed_queue()
        st.write("results/L20261201T100000-pr-340-fix-abcd",
                 {"schema": 1, "lease": "L20261201T100000-pr-340-fix-abcd", "subject": "pr-340",
                  "node": "fix", "visit": 1, "kind": "agent", "exit": 0, "status": "DONE"},
                 "test:seed")
        files_before = {p.relative_to(self.tmp) for p in self.tmp.rglob("*") if p.is_file()
                        and ".git" not in p.parts}
        self.gh(self.pull(340, state_="closed", merged=True))
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        files_after = {p.relative_to(self.tmp) for p in self.tmp.rglob("*") if p.is_file()
                       and ".git" not in p.parts}
        self.assertEqual(files_before - files_after, set(), "close.py deleted a file")
        self.assertTrue(wt.is_dir())
        self.assertIn("fix/340-thing", git(repo, "branch", "--list", "fix/340-thing"))
        self.assertTrue((target / "artifact").exists())
        self.assertIn(str(wt), proc.stdout, "it prints what a human may remove")
        self.assertIn("fix/340-thing", proc.stdout)
        self.assertIn("deleted nothing", proc.stdout.lower())

    def test_a_closed_item_is_not_read_again(self):
        self.record("pr-340", closed={"at": "2026-12-01T12:00:00Z", "outcome": "merged",
                                      "by": "close", "note": ""})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.gh_calls(), [])

    def test_dry_run_writes_nothing(self):
        self.record("pr-340")
        before = self.tree_bytes()
        self.gh(self.pull(340, state_="closed", merged=True))
        proc = self.cli("--item", "pr-340", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.tree_bytes(), before)
        self.assertIn("merged", proc.stdout)

    def history(self) -> list[dict]:
        p = self.orch / "history.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def tree_bytes(self) -> dict:
        out = {str(p.relative_to(self.orch)): p.read_bytes()
               for p in (self.orch / "state").rglob("*") if p.is_file()}
        hist = self.orch / "history.jsonl"
        if hist.exists():
            out["history.jsonl"] = hist.read_bytes()
        return out


class Errors(Base):
    def test_github_unreadable_is_6_and_writes_nothing(self):
        self.record("pr-340")
        before = st.read("work/pr-340")
        self.gh({f"GET repos/{UPSTREAM}/pulls/340": {"rc": 1, "stderr": "gh: HTTP 502\n"}})
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertEqual(st.read("work/pr-340"), before)

    def test_a_close_that_cannot_finish_writes_nothing(self):
        """FD-3: close_item writes `closed` and releases the lease before it can find the queue
        unreadable; its exception must abort the WHOLE transaction (a nested transaction is no
        savepoint), so no half close reaches the disk."""
        before = self.record("pr-340")
        held = lease.acquire("pr-340", "fix", 1, 3600, visit=1)
        st.write("queue", {"not": "a list"}, "test:corrupt")
        self.gh(self.pull(340, state_="closed", merged=True))
        proc = self.cli("--item", "pr-340")
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertEqual(st.read("work/pr-340"), before, "a half close was committed")
        self.assertEqual(st.read("slots/1")["lease"], held["lease"])
        self.assertEqual(st.read("slots/1")["state"], "leased")

    def test_an_item_closed_while_github_is_read_is_left_as_it_was(self):
        """The record is read again inside the transaction: a human who abandoned the item while
        close.py read GitHub keeps that close - nothing is written over it - and the exit is 0
        (nothing for the runner to back off), whatever GitHub answered: a merge or a 404."""
        import close  # noqa: PLC0415 - the module under test, in-process to time the race
        real = close.confirm
        for key, table in (("pr-340", self.pull(340, state_="closed", merged=True)),
                           ("pr-341", {})):                      # no PR #341: a 404
            with self.subTest(key=key):
                self.record(key)
                self.gh(table)
                seen = {}

                def racing(rec, now, key=key, seen=seen):
                    with st.transaction("test:abandon", item=key) as tx:
                        work.close_item(tx, key, "abandoned", "humano", "not needed")
                    seen["rec"] = st.read(f"work/{key}")
                    return real(rec, now)

                with mock.patch.object(close, "confirm", racing), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    rc = close.main(["--item", key])
                self.assertEqual(rc, 0)
                self.assertEqual(st.read(f"work/{key}"), seen["rec"], "the human's close stays")
                self.assertEqual(seen["rec"]["closed"]["outcome"], "abandoned")

    def test_a_404_or_410_records_the_object_missing(self):
        """RN-5 (the coordinator's ruling): GitHub has no such PR (404) or the issue was deleted
        (410): W:gone records it missing - with the status - and nothing is concluded (no
        `closed`); the exit is 6, and the runner escalates it as this item's problem."""
        for key, path, status in (("pr-340", f"repos/{UPSTREAM}/pulls/340", 404),
                                  ("issue-380", f"repos/{UPSTREAM}/issues/380", 410)):
            with self.subTest(key=key):
                self.record(key)
                self.gh({f"GET {path}": {"rc": 1,
                                         "stderr": f"gh: Not Found (HTTP {status})\n"}})
                proc = self.cli("--item", key)
                self.assertEqual(proc.returncode, 6, proc.stderr)
                rec = st.read(f"work/{key}")
                self.assertIsNone(rec["closed"], "nothing concluded")
                self.assertEqual((rec["gone"]["missing"], rec["gone"]["status"],
                                  rec["gone"]["state"]), (True, status, None))
                self.assertTrue(rec["gone"]["checked_at"])

    def test_another_4xx_is_1_and_rate_limits_and_5xx_are_6(self):
        self.record("pr-340")
        before = st.read("work/pr-340")
        for stderr, code in (("gh: Validation Failed (HTTP 422)\n", 1),
                             ("gh: Bad credentials (HTTP 401)\n", 1),
                             ("gh: API rate limit exceeded (HTTP 403)\n", 6),
                             ("gh: Too Many Requests (HTTP 429)\n", 6),
                             ("gh: Server Error (HTTP 502)\n", 6),
                             ("error connecting to api.github.com\n", 6)):
            with self.subTest(stderr=stderr):
                self.gh({f"GET repos/{UPSTREAM}/pulls/340": {"rc": 1, "stderr": stderr}})
                self.assertEqual(self.cli("--item", "pr-340").returncode, code)
                self.assertEqual(st.read("work/pr-340"), before)

    def test_a_reply_that_is_not_json_is_6(self):
        self.record("pr-340")
        self.gh({f"GET repos/{UPSTREAM}/pulls/340": {"json": "not a pull request"}})
        self.assertEqual(self.cli("--item", "pr-340").returncode, 6)

    def test_an_unknown_item_is_1(self):
        proc = self.cli("--item", "pr-999")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(self.gh_calls(), [])

    def test_an_unreadable_record_is_6(self):
        path = self.orch / "state" / "work" / "pr-340.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json")
        self.assertEqual(self.cli("--item", "pr-340").returncode, 6)
        self.assertEqual(self.gh_calls(), [])

    def test_usage(self):
        self.assertEqual(self.cli().returncode, 2)
        self.assertEqual(self.cli("--item", "PR 340").returncode, 2)
        self.assertEqual(self.cli("--item").returncode, 2)
        proc = self.cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("EXIT CODES", proc.stdout)


if __name__ == "__main__":
    unittest.main()
