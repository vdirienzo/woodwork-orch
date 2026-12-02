#!/usr/bin/env python3
"""Tests for bin/work.py - work records, the v1 slot migration, and the human's CLI (loop-v2 §1.7,
§1.8, §7.3).

Every test runs in its own TemporaryDirectory with ORCH_DIR pointing at it; the real state/ is never
read or written. Git is a synthetic repo under the temp dir; GitHub is a stub OUTSIDE the PATH
(GH_BIN) that logs its argv and answers from a JSON table. The only process signalled-checked is a
`sleep` this test spawned itself.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
WORK_PY = ROOT / "bin" / "work.py"
FIXTURES = ROOT / "tests" / "fixtures"
SLOTS_V1 = FIXTURES / "work" / "slots-v1-2026-12-01.json"
REAL_SNAPSHOT = FIXTURES / "adopt" / "snapshot-real-2026-12-01.json"
sys.path.insert(0, str(ROOT / "bin"))
import lease  # noqa: E402
import state as st  # noqa: E402
import work  # noqa: E402  the module under test

ENV_KEYS = ("ORCH_DIR", "SLOTS", "MAX_OPEN_PRS", "GH_BIN", "UPSTREAM_REPO", "FORK_REPO",
            "GH_STUB_LOG", "GH_STUB_TABLE", "ROUND_TASKS_MAX")

GH_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["GH_STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")
table = json.load(open(os.environ["GH_STUB_TABLE"], encoding="utf-8"))
path = next((a for a in args if a.startswith("repos/")), None)
answer = table.get(path)
if answer is None:
    sys.stderr.write("gh: Not Found (HTTP 404)\n")
    sys.exit(1)
if answer.get("rc", 0) != 0:
    sys.stderr.write(answer.get("stderr", "gh: HTTP 502\n"))
    sys.exit(answer["rc"])
print(json.dumps(answer["json"]))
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
        os.environ["ORCH_DIR"] = str(self.orch)
        self.addCleanup(self._restore)
        self.assertEqual(Path(st.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- helpers ---------------------------------------------------------------------------
    def cli(self, *args: str, **env) -> subprocess.CompletedProcess:
        full = dict(os.environ, ORCH_DIR=str(self.orch), **env)
        return subprocess.run([sys.executable, str(WORK_PY), *args], capture_output=True,
                              text=True, env=full, timeout=120)

    def path(self, name: str) -> Path:
        return self.orch / "state" / f"{name}.json"

    def read(self, name: str):
        return json.loads(self.path(name).read_text(encoding="utf-8"))

    def history(self) -> list[dict]:
        p = self.orch / "history.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def tree_bytes(self) -> dict[str, bytes]:
        """Every file under state/ (and the history), to prove a run wrote nothing."""
        out = {str(p.relative_to(self.orch)): p.read_bytes()
               for p in (self.orch / "state").rglob("*") if p.is_file()} \
            if (self.orch / "state").exists() else {}
        hist = self.orch / "history.jsonl"
        if hist.exists():
            out["history.jsonl"] = hist.read_bytes()
        return out

    def record(self, key: str, **fields) -> dict:
        n = int(key.split("-")[1]) if key.startswith(("pr-", "issue-")) else None
        rec = work.new_record(key, created_by="adopt", now="2026-12-01T10:00:00Z",
                              pr=n if key.startswith("pr-") else None,
                              issue=n if key.startswith("issue-") else fields.pop("issue", None),
                              branch=fields.pop("branch", f"fix/{n}-thing"),
                              node=fields.pop("node", "waiting"))
        rec.update(fields)
        st.write(f"work/{key}", rec, "test:seed")
        return rec

    def repo(self, name: str = "wt") -> tuple[Path, str]:
        """A synthetic worktree with one commit. Returns (path, head)."""
        path = self.tmp / name
        subprocess.run(["git", "init", "-q", "-b", "develop", str(path)], check=True, env=git_env())
        (path / "a.txt").write_text("one\n")
        git(path, "add", "-A")
        git(path, "commit", "-qm", "base")
        return path, git(path, "rev-parse", "HEAD")

    def commit(self, path: Path, text: str = "two\n") -> str:
        (path / "a.txt").write_text(text)
        git(path, "commit", "-qam", "change")
        return git(path, "rev-parse", "HEAD")

    def gh(self, table: dict) -> dict:
        stub = self.tmp / "bin-outside-path" / "gh"
        stub.parent.mkdir(exist_ok=True)
        stub.write_text(GH_STUB, encoding="utf-8")
        stub.chmod(0o755)
        log, tab = self.tmp / "gh.log", self.tmp / "gh-table.json"
        tab.write_text(json.dumps(table), encoding="utf-8")
        return {"GH_BIN": str(stub), "GH_STUB_LOG": str(log), "GH_STUB_TABLE": str(tab),
                "UPSTREAM_REPO": "up/repo", "FORK_REPO": "me/repo"}

    def gh_calls(self) -> list[list[str]]:
        log = self.tmp / "gh.log"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


V1_SLOT = {"branch": None, "heartbeat": None, "issue": None, "n": None, "node": None,
           "pid": None, "sha_pushed": None, "started_at": None, "state": "idle",
           "target_dir": None, "turns": 0, "worktree": None}


def v1_slot(n: int, branch: str, issue: int | None, sha: str, state_: str = "idle",
            pid: int | None = None) -> dict:
    return dict(V1_SLOT, n=n, branch=branch, issue=issue, sha_pushed=sha, state=state_, pid=pid,
                worktree=f"/worktrees/{branch.replace('/', '-')}",
                target_dir=f"/orch/targets/slot-{n}")


class Migrate(Base):
    """F47, §1.7: v1 slot files become work records; slots become leases; nothing is deleted."""

    def write_v1(self, docs: dict[int, dict]) -> dict[int, bytes]:
        for n, doc in docs.items():
            st.write(f"slots/{n}", doc, f"adopt:slots/{n}")  # as v1 adopt wrote them
        return {n: self.path(f"slots/{n}").read_bytes() for n in docs}

    def migrate(self, slots_max: int, prs_by_head: dict, open_issues: set | None):
        with st.transaction("migrate") as tx:
            return work.migrate_v1(tx, slots_max, prs_by_head, open_issues=open_issues)

    def test_v1_slots_become_work_records_idempotently(self):
        raw = self.write_v1({1: v1_slot(1, "fix/7-a", 7, "a" * 40),
                             2: v1_slot(2, "fix/8-b", 8, "b" * 40, state_="waiting")})
        with st.transaction("migrate") as tx:
            names = work.migrate_v1(tx, 1, {"fix/7-a": 70}, open_issues={7, 8},
                                    fetched_at="2026-12-01T18:10:01Z")
        self.assertIn("work/pr-70", names)

        pr = self.read("work/pr-70")
        self.assertEqual((pr["schema"], pr["key"], pr["kind"], pr["pr"], pr["issue"]),
                         (1, "pr-70", "pr", 70, 7))
        self.assertEqual((pr["node"], pr["visit"], pr["created_by"]), ("waiting", 0, "migrate"))
        self.assertEqual(pr["branch"], "fix/7-a")
        self.assertEqual(pr["worktree"], "/worktrees/fix-7-a")
        self.assertEqual(pr["fork_head"], "a" * 40)   # the observation (the v1 sha_pushed)
        self.assertIsNone(pr["fork_expect"], "B3: adopt sets it from the fork head it writes")
        self.assertEqual(pr["pr_known_since"], "2026-12-01T18:10:01Z", "Minor 9")
        self.assertIsNone(pr["parked"])
        self.assertEqual(pr["legacy_slot"], json.loads(raw[1]))

        issue = self.read("work/issue-8")
        self.assertEqual((issue["node"], issue["pr"], issue["issue"]), ("claimed", None, 8))
        self.assertIsNone(issue["pr_known_since"])
        self.assertEqual(issue["parked"]["reason"], "adopted-branch")
        self.assertEqual(issue["parked"]["wake_on"], "human")

        # slots are leases now: slot 1 (<= SLOTS) is a free lease, slot 2 is gone
        self.assertEqual(self.read("slots/1"), {"schema": 2, "n": 1, "state": "free", "last": None})
        self.assertFalse(self.path("slots/2").exists())
        # nothing is deleted: the v1 bytes are moved to the archive, byte for byte
        for n in (1, 2):
            self.assertEqual(self.path(f"archive/slots-v1/{n}").read_bytes(), raw[n])

        before = self.tree_bytes()
        self.assertEqual(self.migrate(1, {"fix/7-a": 70}, {7, 8}), [])
        self.assertEqual(self.tree_bytes(), before, "a second run writes nothing, no history line")
        for field in ("on_branch", "next", "stall_visit"):
            self.assertIn(field, pr)
        self.assertEqual(pr["rounds_base"], 0)

    def test_todays_twelve_slot_files(self):
        docs = {int(n): d for n, d in json.loads(SLOTS_V1.read_text())["slots"].items()}
        snap = json.loads(REAL_SNAPSHOT.read_text(encoding="utf-8"))
        ours = {p["head"]: p["number"] for p in snap["prs"] if p["author"] == "vdirienzo"}
        open_issues = {i["number"] for i in snap["issues"]}
        raw = self.write_v1(docs)
        st.write("snapshot", snap, "snapshot")  # Minor 9: the migration reads its fetched_at
        (self.orch / "targets" / "slot-3").mkdir(parents=True)
        self.migrate(1, ours, open_issues)

        expected = {1: ("issue-259", "claimed"), 2: ("pr-378", "waiting"),
                    3: ("pr-356", "waiting"), 4: ("issue-299", "claimed"),
                    5: ("pr-361", "waiting"), 6: ("pr-377", "waiting"),
                    7: ("pr-368", "waiting"), 8: ("pr-340", "waiting"),
                    9: ("pr-341", "waiting"), 10: ("pr-358", "waiting"),
                    11: ("issue-359", None), 12: ("pr-379", "waiting")}
        self.assertEqual(sorted(st.list_names("work/")),
                         sorted(f"work/{k}" for k, _ in expected.values()))
        for n, (key, node) in expected.items():
            rec = self.read(f"work/{key}")
            self.assertEqual(rec["branch"], docs[n]["branch"], key)
            self.assertEqual(rec["legacy_slot"], docs[n], key)
            if node is None:
                self.assertEqual(rec["closed"]["outcome"], "issue-closed", key)
                self.assertEqual(rec["closed"]["by"], "migrate", key)
            else:
                self.assertEqual(rec["node"], node, key)
                self.assertIsNone(rec["closed"], key)
                if node == "claimed":
                    self.assertEqual(rec["parked"]["reason"], "adopted-branch", key)
                else:
                    self.assertIsNone(rec["parked"], key)
            if node is None:  # OB-11: the v2.1 positions
                self.assertEqual(rec["node"], "close", key)
            elif node == "claimed":
                self.assertIsNone(rec["parked"]["node"], key)
            # OB-14 / Minor 9: a PR item knows since when its PR is known
            self.assertEqual(rec["pr_known_since"],
                             snap["fetched_at"] if key.startswith("pr-") else None, key)
        self.assertEqual(st.list_names("slots/"), ["slots/1"])
        self.assertEqual(self.read("slots/1")["state"], "free")
        self.assertEqual(st.list_names("archive/slots-v1/"),
                         [f"archive/slots-v1/{n}" for n in range(1, 13)])
        for n in range(1, 13):
            self.assertEqual(self.path(f"archive/slots-v1/{n}").read_bytes(), raw[n])
        self.assertTrue((self.orch / "targets" / "slot-3").is_dir(), "targets/ is untouched")

        lines = len(self.history())
        self.assertEqual(self.migrate(1, ours, open_issues), [])
        self.assertEqual(len(self.history()), lines, "a second run writes no history line")

    def test_a_live_v1_slot_is_parked_and_never_signalled(self):
        sleeper = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        self.write_v1({1: v1_slot(1, "fix/7-a", 7, "a" * 40, state_="working", pid=sleeper.pid)})
        with mock.patch("os.kill", side_effect=AssertionError("signalled")), \
                mock.patch("os.killpg", side_effect=AssertionError("signalled")), \
                mock.patch.object(lease, "signal", side_effect=AssertionError("signalled")):
            self.migrate(1, {"fix/7-a": 70}, {7})
        rec = self.read("work/pr-70")
        self.assertEqual(rec["node"], "waiting")
        self.assertEqual(rec["parked"]["reason"], "legacy-live")
        self.assertIn(str(sleeper.pid), rec["parked"]["detail"])
        self.assertIsNone(sleeper.poll(), "the process is still running")

    def test_a_live_v1_slot_becomes_a_held_v1_legacy_lease(self):
        # round-2 note 6: it counts against SLOTS (I3), is never signalled, and the usual reaper
        # rules end it - with the process (pid-gone, pid-reused) or the boot, never by silence
        sleeper = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        self.write_v1({1: v1_slot(1, "fix/7-a", 7, "a" * 40, state_="working", pid=sleeper.pid)})
        with mock.patch("os.kill", side_effect=AssertionError("signalled")), \
                mock.patch("os.killpg", side_effect=AssertionError("signalled")):
            self.migrate(1, {"fix/7-a": 70}, {7})
        slot = self.read("slots/1")
        self.assertEqual((slot["schema"], slot["state"]), (2, "leased"))
        self.assertEqual(slot["holder"]["kind"], "v1-legacy")
        self.assertEqual(slot["holder"]["subject"], "pr-70")
        self.assertEqual((slot["pid"], slot["pid_start"], slot["boot_id"]),
                         (sleeper.pid, lease.proc_start(sleeper.pid), lease.boot_id()))
        self.assertTrue(slot["lease"].startswith("L") and "-pr-70-v1-legacy-" in slot["lease"])
        # §1.3's shape: the migration time three times, ten years of TTL, nothing pending
        self.assertEqual(slot["holder"], {"subject": "pr-70", "node": "v1-legacy", "visit": None,
                                          "lane": "work", "kind": "v1-legacy"})
        self.assertEqual(slot["acquired_at"], slot["bind_by"])
        self.assertEqual(slot["heartbeat"], slot["acquired_at"])
        self.assertEqual(slot["started_at"], slot["acquired_at"], "v1 recorded no start")
        self.assertEqual(slot["ttl_s"], work.V1_LEGACY_TTL_S)
        self.assertEqual((slot["deadline"], slot["draining_since"], slot["result"]),
                         (None, None, None))
        # lease.py's semantics for the kind: never signalled, never thawed
        self.assertIn(":v1-legacy", lease.signal(slot, signal.SIGTERM))  # NR-2: skipped
        self.assertIsNone(sleeper.poll())
        lease.thaw("2026-12-01T00:00:00Z", now=time.time() + 3600)
        self.assertEqual(self.read("slots/1")["heartbeat"], slot["heartbeat"])
        self.assertEqual(self.read("archive/slots-v1/1")["pid"], sleeper.pid)
        with self.assertRaises(lease.NoSlot):
            lease.acquire("pr-71", "fix", 1, 600)
        self.assertIsNone(lease.expired(slot, time.time() + 86400 * 30), "silence never ends it")
        sleeper.kill()
        sleeper.wait()
        self.assertEqual(lease.expired(slot, time.time()), "pid-gone")
        self.assertIn(slot["lease"], self.read("work/pr-70")["parked"]["detail"])

    def test_a_dead_live_state_is_not_parked(self):
        self.write_v1({1: v1_slot(1, "fix/7-a", 7, "a" * 40, state_="working", pid=999999)})
        with mock.patch.object(lease, "proc_start", return_value=None):
            self.migrate(1, {"fix/7-a": 70}, {7})
        self.assertIsNone(self.read("work/pr-70")["parked"])

    def test_an_unreadable_slot_file_is_left_alone_and_reported(self):
        # M-10: it may hide a live lease - never rewritten as free, never archived; it stays,
        # is reported, and lease.acquire refuses while it exists
        raw = self.write_v1({2: v1_slot(2, "fix/8-b", 8, "b" * 40)})
        self.path("slots/1").write_text("{not json", encoding="utf-8")
        report: list[str] = []
        with st.transaction("migrate") as tx:
            names = work.migrate_v1(tx, 1, {}, open_issues={8}, report=report)
        self.assertEqual(self.path("slots/1").read_text(), "{not json", "left alone")
        self.assertFalse(self.path("archive/slots-v1/1").exists())
        self.assertNotIn("slots/1", names)
        self.assertTrue(any("slots/1" in line for line in report), report)
        self.assertEqual(self.path("archive/slots-v1/2").read_bytes(), raw[2], "v1 still moves")
        with self.assertRaises(lease.NoSlot):
            lease.acquire("pr-70", "fix", 1, 600)
        res = self.cli("migrate")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("slots/1", res.stdout + res.stderr)

    def test_an_existing_item_is_filled_never_overwritten(self):
        self.record("pr-70", branch="fix/7-a", worktree="/elsewhere", fork_head="f" * 40)
        self.write_v1({2: v1_slot(2, "fix/7-a", 7, "a" * 40)})
        self.migrate(1, {"fix/7-a": 70}, {7})
        rec = self.read("work/pr-70")
        self.assertEqual(rec["worktree"], "/elsewhere")
        self.assertEqual(rec["fork_head"], "f" * 40)
        self.assertEqual(rec["issue"], 7, "a null field is filled")
        self.assertEqual(rec["created_by"], "adopt")
        self.assertEqual(rec["legacy_slot"]["n"], 2)

    def test_an_unknown_issue_state_is_never_closed(self):
        self.write_v1({1: v1_slot(1, "fix/8-b", 8, "b" * 40)})
        self.migrate(1, {}, None)  # no snapshot, no issues.json: open or not is unknown
        rec = self.read("work/issue-8")
        self.assertIsNone(rec["closed"])
        self.assertEqual(rec["parked"]["reason"], "adopted-branch")

    def test_lease_acquire_refuses_v1_slots_and_works_after_the_migration(self):
        self.write_v1({1: v1_slot(1, "fix/7-a", 7, "a" * 40)})
        with self.assertRaises(lease.NoSlot) as ctx:
            lease.acquire("pr-70", "fix", 1, 600)
        self.assertIn("v1 slot", ctx.exception.reason)
        self.migrate(1, {"fix/7-a": 70}, {7})
        got = lease.acquire("pr-70", "fix", 1, 600)
        self.assertEqual(got["n"], 1)

    def test_the_cli_reads_prs_json_and_a_dry_run_writes_nothing(self):
        st.write("prs", {"70": {"number": 70, "ours": True, "head": "fix/7-a"},
                         "71": {"number": 71, "ours": False, "head": "fix/8-b"}}, "test:seed")
        st.write("issues", {"7": {"number": 7}, "8": {"number": 8}}, "test:seed")
        self.write_v1({1: v1_slot(1, "fix/7-a", 7, "a" * 40), 2: v1_slot(2, "fix/8-b", 8, "b" * 40)})
        before = self.tree_bytes()
        dry = self.cli("migrate", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("work/pr-70", dry.stdout)
        self.assertIn("dry run", dry.stdout)
        self.assertEqual(self.tree_bytes(), before)

        res = self.cli("migrate", SLOTS="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read("work/pr-70")["node"], "waiting")
        self.assertEqual(self.read("work/issue-8")["node"], "claimed")  # #71 is not ours
        self.assertEqual(self.cli("migrate").returncode, 0)


class Find(Base):
    def test_find_by_pr_then_branch_then_issue_open_items_only(self):
        self.record("pr-70", branch="fix/7-a", issues=[7])
        self.record("issue-9", branch="fix/9-c")
        self.record("pr-80", branch="fix/8-b",
                    closed={"at": "x", "outcome": "merged", "by": "close", "note": ""})
        recs = {k: self.read(f"work/{k}") for k in ("pr-70", "issue-9", "pr-80")}
        self.assertEqual(work.find(recs, pr=70), "pr-70")
        self.assertEqual(work.find(recs, branch="fix/9-c"), "issue-9")
        self.assertEqual(work.find(recs, issue=7), "pr-70")
        self.assertEqual(work.find(recs, pr=99, branch="fix/9-c"), "issue-9")
        self.assertIsNone(work.find(recs, pr=80), "a closed item is not found")
        self.assertIsNone(work.find(recs, branch="nope"))


class Measure(Base):
    """head/head_tree/dirty: measured with no lock held (M15), written only when a value changed,
    never backwards."""

    def measure(self, key: str) -> dict | None:
        facts = work.measure(key)
        with st.transaction("test:measure") as tx:
            work.apply_measure(tx, key, facts)
        return facts

    ROUND = {"n": 1, "tasks": ["cr-70-1"], "taken_at": "2026-12-01T11:00:00Z", "outcomes": {},
             "replies": {}, "closed_at": None}

    def test_fix_in_worktree_says_whether_the_rounds_fix_is_still_in_the_worktree(self):
        # M-1's residue: a human reset drops the round's accepted fix - the measured fact says so
        wt, base = self.repo()
        fix = self.commit(wt)
        rnd = dict(self.ROUND, from_head=base)
        fixed = dict(rnd, fix_head=fix, fix_tree=git(wt, "rev-parse", "HEAD^{tree}"))
        self.record("pr-70", worktree=str(wt), branch="develop", round=fixed)
        self.assertIs(self.measure("pr-70")["fix_in_worktree"], True)
        self.assertIs(self.read("work/pr-70")["fix_in_worktree"], True)
        git(wt, "reset", "-q", "--hard", base)  # the fix is dropped: not an ancestor any more
        self.assertIs(self.measure("pr-70")["fix_in_worktree"], False)
        self.assertIs(self.read("work/pr-70")["fix_in_worktree"], False)
        for other, why in ((rnd, "no fix_head"),
                           (dict(rnd, fix_head=fix), "no fix_tree: the tree cannot be told"),
                           (dict(rnd, fix_head=fix, closed_at="2026-12-01T12:00:00Z"),
                            "no open round"),
                           (dict(rnd, fix_head="1" * 40), "git cannot tell: an unknown commit")):
            self.record("pr-70", worktree=str(wt), branch="develop", round=other)
            self.assertIsNone(work.measure("pr-70")["fix_in_worktree"], why)

    def squashed(self) -> tuple[Path, str, str, str]:
        """A round whose accepted fix is two commits, then publish's squash (S9): one commit on
        the base with the same tree. Returns (worktree, base, fix head, squashed head)."""
        wt, base = self.repo()
        self.commit(wt, "two\n")
        fix = self.commit(wt, "three\n")
        tree = git(wt, "rev-parse", "HEAD^{tree}")
        self.record("pr-70", worktree=str(wt), branch="develop",
                    round=dict(self.ROUND, from_head=base, fix_head=fix, fix_tree=tree))
        git(wt, "reset", "-q", "--soft", base)
        git(wt, "commit", "-qm", "the squash")
        return wt, base, fix, git(wt, "rev-parse", "HEAD")

    def test_a_squash_keeps_the_fix_in_the_worktree(self):
        # the design ruling: fix_head is no ancestor of the squash, its tree is the fix's
        wt, _base, fix, squash = self.squashed()
        rec = self.read("work/pr-70")
        rec["published"] = {"sha": squash, "tree": rec["round"]["fix_tree"], "pr": 70,
                            "at": "2026-12-01T12:00:00Z", "mode": "update"}
        st.write("work/pr-70", rec, "test:published")
        self.assertIs(self.measure("pr-70")["fix_in_worktree"], True)

    def test_a_squash_then_a_crash_before_the_push_keeps_the_fix(self):
        # publish squashed, then died before the push and before it recorded anything (S12)
        _wt, _base, fix, _squash = self.squashed()
        rec = self.read("work/pr-70")
        self.assertEqual((rec.get("head"), rec.get("published")), (None, None))
        self.assertIs(self.measure("pr-70")["fix_in_worktree"], True)

    def test_a_reset_to_the_rounds_starting_tree_drops_the_fix(self):
        wt, base, _fix, _squash = self.squashed()
        git(wt, "reset", "-q", "--hard", base)  # a human, by hand: the round's starting tree
        self.assertIs(self.measure("pr-70")["fix_in_worktree"], False)

    def test_a_fix_in_worktree_measured_for_another_fix_head_is_not_applied(self):
        wt, base = self.repo()
        fix = self.commit(wt)
        self.record("pr-70", worktree=str(wt), branch="develop",
                    round=dict(self.ROUND, from_head=base, fix_head=fix))
        facts = work.measure("pr-70")  # True, about `fix`
        rec = self.read("work/pr-70")
        rec["round"]["fix_head"], rec["fix_in_worktree"] = base, None  # another fix since
        st.write("work/pr-70", rec, "test:new-fix")
        with st.transaction("test:measure") as tx:
            self.assertTrue(work.apply_measure(tx, "pr-70", facts))
        rec = self.read("work/pr-70")
        self.assertEqual(rec["head"], fix, "the other facts are applied")
        self.assertIsNone(rec["fix_in_worktree"], "a fact about another fix head is not")

    def test_measure_runs_git_with_no_lock_and_apply_writes_on_change_only(self):
        wt, head = self.repo()
        self.record("pr-70", worktree=str(wt), branch="develop")
        lines = len(self.history())
        real_lock = st._lock

        def no_lock_here(*a, **k):  # git must never run while the state lock is held (M15)
            raise AssertionError("measure() took the state lock")
        with mock.patch.object(st, "_lock", no_lock_here):
            facts = work.measure("pr-70")
        self.assertIs(st._lock, real_lock)
        self.assertEqual(len(self.history()), lines, "measure() writes nothing")
        self.assertEqual((facts["key"], facts["worktree"], facts["head"]), ("pr-70", str(wt), head))
        self.assertEqual(facts["head_tree"], git(wt, "rev-parse", "HEAD^{tree}"))
        self.assertFalse(facts["dirty"])
        self.assertTrue(facts["on_branch"], "M11: HEAD is the item's branch")
        self.assertRegex(facts["measured_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        with st.transaction("test:measure") as tx:
            self.assertTrue(work.apply_measure(tx, "pr-70", facts))
        rec = self.read("work/pr-70")
        self.assertEqual((rec["head"], rec["measured_at"]), (head, facts["measured_at"]))
        lines = len(self.history())
        self.measure("pr-70")
        self.assertEqual(len(self.history()), lines, "an unchanged measurement writes nothing")
        (wt / "new.txt").write_text("x\n")
        self.assertTrue(self.measure("pr-70")["dirty"])
        self.assertTrue(self.read("work/pr-70")["dirty"])
        new = self.commit(wt, "three\n")
        self.measure("pr-70")
        self.assertEqual(self.read("work/pr-70")["head"], new)
        git(wt, "checkout", "-qb", "agent-made-this")  # an agent's checkout -b (M11)
        self.measure("pr-70")
        self.assertFalse(self.read("work/pr-70")["on_branch"])

    def test_a_missing_worktree_measures_nulls(self):
        self.record("pr-70", worktree=str(self.tmp / "gone"), head="a" * 40, head_tree="b" * 40,
                    dirty=False, measured_at="2026-12-01T10:00:00Z")
        self.measure("pr-70")
        rec = self.read("work/pr-70")
        self.assertEqual((rec["head"], rec["head_tree"], rec["dirty"]), (None, None, None))

    def test_an_older_measurement_never_replaces_a_newer_one(self):
        wt, head = self.repo()
        self.record("pr-70", worktree=str(wt), head="c" * 40, head_tree="d" * 40, dirty=False,
                    measured_at="2099-01-01T00:00:00Z")
        self.measure("pr-70")
        self.assertEqual(self.read("work/pr-70")["head"], "c" * 40)

    def test_facts_for_another_worktree_are_not_applied(self):
        wt, _ = self.repo()
        self.record("pr-70", worktree=str(wt))
        facts = work.measure("pr-70")
        self.record("pr-70", worktree=str(self.tmp / "moved"))
        with st.transaction("test:measure") as tx:
            self.assertFalse(work.apply_measure(tx, "pr-70", facts))

    def test_measure_all_skips_an_item_an_agent_holds(self):
        wt1, head1 = self.repo("one")
        wt2, _ = self.repo("two")
        self.record("pr-70", worktree=str(wt1))
        self.record("pr-71", worktree=str(wt2))
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-71-fix-abcd",
                             "holder": {"subject": "pr-71", "node": "fix"}, "pid": None},
                 "test:seed")
        self.assertEqual(work.measure_all(skip_busy=True), ["pr-70"])
        self.assertEqual(self.read("work/pr-70")["head"], head1)
        self.assertIsNone(self.read("work/pr-71")["head"])

    def test_measure_from_facts(self):
        self.record("pr-70", worktree="/worktrees/fix-7-a")
        self.record("pr-71", worktree="/worktrees/fix-8-b", head="e" * 40, head_tree="f" * 40,
                    dirty=False, measured_at="2099-01-01T00:00:00Z")
        facts = {"read_at": "2026-12-01T12:00:00Z", "worktrees": [
            {"path": "/worktrees/fix-7-a", "branch": "fix/70-thing", "head": "a" * 40,
             "tree": "b" * 40, "dirty": True},
            {"path": "/worktrees/fix-8-b", "branch": "fix/71-thing", "head": "c" * 40,
             "tree": "d" * 40, "dirty": False}]}
        with st.transaction("adopt") as tx:
            changed = work.measure_from_facts(tx, facts)
        self.assertEqual(changed, ["pr-70"])
        rec = self.read("work/pr-70")
        self.assertEqual((rec["head"], rec["head_tree"], rec["dirty"], rec["measured_at"]),
                         ("a" * 40, "b" * 40, True, "2026-12-01T12:00:00Z"))
        self.assertTrue(rec["on_branch"])
        self.assertEqual(self.read("work/pr-71")["head"], "e" * 40, "older facts lose")


class Record(Base):
    """C16, §1.8, B2: a human records the result the loop waits for; the runner consumes it."""

    MANUAL = "man-fix-pr-70-0000000-v4"

    def setUp(self):
        super().setUp()
        self.wt, self.base = self.repo()
        self.record("pr-70", worktree=str(self.wt), visit=3, node="fix", head=self.base,
                    round={"n": 1, "tasks": ["cr-70-1", "cr-70-2"], "taken_at": "2026-12-01T11:00:00Z",
                           "from_head": self.base, "outcomes": {}, "replies": {},
                           "closed_at": None})
        st.write("queue", [
            {"id": "cr-70-1", "kind": "coderabbit", "pr": 70, "status": "taken",
             "taken_by": "pr-70"},
            {"id": "cr-70-2", "kind": "coderabbit", "pr": 70, "status": "taken",
             "taken_by": "pr-70"},
            {"id": self.MANUAL, "kind": "manual", "node": "fix", "subject": "pr-70", "visit": 4,
             "sha": self.base, "pr": 70, "status": "new", "note": "",
             "created_at": "2026-12-01T11:00:05Z"}], "test:seed")

    def manual_task(self) -> dict:
        return next(t for t in self.read("queue") if t["id"] == self.MANUAL)

    def results(self) -> list[dict]:
        return [self.read(n) for n in st.list_names("results/")]

    def test_record_writes_a_manual_result_with_the_measured_head(self):
        head = self.commit(self.wt)
        res = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                       "--task", "cr-70-2=dismissed:does not reproduce: the guard exists")
        self.assertEqual(res.returncode, 0, res.stderr)
        (result,) = self.results()
        self.assertRegex(result["lease"], r"^M\d{8}T\d{6}-pr-70-fix-[0-9a-f]{4}$")
        self.assertEqual(st.list_names("results/"), [f"results/{result['lease']}"])
        self.assertEqual((result["kind"], result["subject"], result["node"], result["visit"]),
                         ("manual", "pr-70", "fix", 4))
        self.assertEqual((result["status"], result["exit"], result["session"]), ("DONE", 0, None))
        self.assertEqual(result["head"], head)
        self.assertEqual(result["tree"], git(self.wt, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(result["head_before"], self.base)
        self.assertTrue(result["progress"])
        self.assertFalse(result["dirty"])
        self.assertEqual(result["tasks"], {
            "cr-70-1": {"outcome": "fixed", "note": ""},
            "cr-70-2": {"outcome": "dismissed", "note": "does not reproduce: the guard exists"}})
        self.assertIsNone(result["consumed_at"])
        self.assertEqual(result["task"], self.MANUAL)
        self.assertEqual(result["started_at"], "2026-12-01T11:00:05Z")
        self.assertEqual(self.manual_task()["status"], "new", "only the runner closes it (§6.9)")
        for key in ("schema", "started_at", "ended_at", "status_line", "error", "error_kind",
                    "turns", "model", "fork_head", "fork_read", "sha_claimed", "sha_mismatch",
                    "verdict", "report", "log"):
            self.assertIn(key, result)

    def test_an_accepted_manual_fix_records_the_rounds_fix_head(self):
        # the cross-owner rule (M-1's residue, I8): round.fix_head := the measured head, in the
        # record's transaction; fix_in_worktree (about an older fix head) waits for a measure
        rec = self.read("work/pr-70")
        rec["fix_in_worktree"] = False
        st.write("work/pr-70", rec, "test:seed")
        head = self.commit(self.wt)
        res = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                       "--task", "cr-70-2=fixed")
        self.assertEqual(res.returncode, 0, res.stderr)
        rec = self.read("work/pr-70")
        self.assertEqual((rec["round"]["fix_head"], rec["round"]["fix_tree"]),
                         (head, git(self.wt, "rev-parse", "HEAD^{tree}")))
        self.assertIsNone(rec["fix_in_worktree"])
        self.assertIn("work:record:fix_head", [h["action"] for h in self.history()])

    def test_an_accepted_rebase_moves_the_rounds_fix_and_keeps_it_in_the_worktree(self):
        # rebase is manual in v2: its record is the one writer that moves the round's fix
        fix = self.commit(self.wt)
        fix_tree = git(self.wt, "rev-parse", "HEAD^{tree}")
        rec = self.read("work/pr-70")
        rec["round"].update(fix_head=fix, fix_tree=fix_tree)
        rec["next"] = {"node": "rebase", "edge": "E21", "run_visit": 4, "at": "x"}
        rec["manual"] = {"rebase": {"task": "man-rebase-pr-70-x-v4", "sha": fix, "visit": 4,
                                    "at": "2026-12-01T12:00:00Z"}}
        st.write("work/pr-70", rec, "test:seed")
        git(self.wt, "checkout", "-q", "-b", "upstream", self.base)  # the base moved on
        (self.wt / "b.txt").write_text("upstream\n")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "upstream")
        git(self.wt, "checkout", "-q", "develop")
        git(self.wt, "rebase", "-q", "upstream")
        rebased, tree = git(self.wt, "rev-parse", "HEAD"), git(self.wt, "rev-parse", "HEAD^{tree}")
        self.assertIs(work.fix_in_worktree(str(self.wt), fix, fix_tree=fix_tree, head_tree=tree),
                      False, "unmoved, the rebased fix would read as dropped")
        res = self.cli("record", "pr-70", "rebase", "--status", "DONE")
        self.assertEqual(res.returncode, 0, res.stderr)
        rnd = self.read("work/pr-70")["round"]
        self.assertEqual((rnd["fix_head"], rnd["fix_tree"]), (rebased, tree))
        self.assertIs(work.measure("pr-70")["fix_in_worktree"], True)

    def rebase_task_on_the_fix(self, files: dict | None = None, **rec_extra) -> tuple[str, str]:
        """The round's fix accepted (a commit of `files` on the round's start), a manual rebase
        task made while the worktree holds it (its head is the fix), and the base moved on
        (branch `upstream`, a new b.txt). Returns (fix, fix_tree); the worktree is at the fix."""
        for name, text in (files or {"a.txt": "two\n"}).items():
            (self.wt / name).write_text(text)
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "the round's fix")
        fix, fix_tree = git(self.wt, "rev-parse", "HEAD"), git(self.wt, "rev-parse", "HEAD^{tree}")
        rec = self.read("work/pr-70")
        rec["round"].update(fix_head=fix, fix_tree=fix_tree)
        rec.update(next={"node": "rebase", "edge": "E21", "run_visit": 4, "at": "x"},
                   manual={"rebase": {"task": "man-rebase-pr-70-x-v4", "sha": fix, "visit": 4,
                                      "at": "2026-12-01T12:00:00Z"}},
                   **{"fix_in_worktree": True, **rec_extra})
        st.write("work/pr-70", rec, "test:seed")
        git(self.wt, "checkout", "-q", "-b", "upstream", self.base)
        (self.wt / "b.txt").write_text("upstream\n")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "upstream")
        git(self.wt, "checkout", "-q", "develop")
        return fix, fix_tree

    def test_a_rebase_of_a_head_that_dropped_the_fix_never_moves_it(self):
        # QA-I-11: the task was made on the fix; the human then reset the worktree to the round's
        # start (no tick since: W:fix_in_worktree still reads true) and rebased THAT head - its
        # content lacks the round's changes, so the fix stays where it was
        fix, fix_tree = self.rebase_task_on_the_fix()
        git(self.wt, "reset", "-q", "--hard", self.base)
        git(self.wt, "rebase", "-q", "upstream")
        res = self.cli("record", "pr-70", "rebase", "--status", "DONE")
        self.assertEqual(res.returncode, 0, res.stderr)
        rnd = self.read("work/pr-70")["round"]
        self.assertEqual((rnd["fix_head"], rnd["fix_tree"]), (fix, fix_tree), "nothing moved")
        self.assertIs(work.measure("pr-70")["fix_in_worktree"], False, "the engine escalates")

    def test_a_rebase_whose_conflict_resolution_dropped_part_of_the_fix_does_not_move_it(self):
        fix, fix_tree = self.rebase_task_on_the_fix({"a.txt": "two\n", "c.txt": "fixed\n"})
        git(self.wt, "reset", "-q", "--hard", "upstream")  # the resolution kept a.txt only
        (self.wt / "a.txt").write_text("two\n")
        git(self.wt, "commit", "-qam", "the rebase, c.txt resolved away")
        self.assertEqual(self.cli("record", "pr-70", "rebase", "--status", "DONE").returncode, 0)
        rnd = self.read("work/pr-70")["round"]
        self.assertEqual((rnd["fix_head"], rnd["fix_tree"]), (fix, fix_tree))

    def test_a_measure_that_read_false_does_not_decide_the_rebase_its_content_does(self):
        # QA-I-12: a tick between the rebase and its record measures fix_in_worktree false (the
        # fix's sha is no ancestor any more, the tree changed) - the content check alone decides
        fix, fix_tree = self.rebase_task_on_the_fix(fix_in_worktree=False)
        git(self.wt, "rebase", "-q", "upstream")  # a clean rebase of the fix itself
        self.assertEqual(self.cli("record", "pr-70", "rebase", "--status", "DONE").returncode, 0)
        rnd = self.read("work/pr-70")["round"]
        self.assertEqual((rnd["fix_head"], rnd["fix_tree"]),
                         (git(self.wt, "rev-parse", "HEAD"),
                          git(self.wt, "rev-parse", "HEAD^{tree}")), "the content is there")

    def test_a_measure_that_read_false_and_a_rebase_without_the_content_move_nothing(self):
        fix, fix_tree = self.rebase_task_on_the_fix(fix_in_worktree=False)
        git(self.wt, "reset", "-q", "--hard", self.base)  # the fix dropped, then rebased
        git(self.wt, "rebase", "-q", "upstream")
        self.assertEqual(self.cli("record", "pr-70", "rebase", "--status", "DONE").returncode, 0)
        rnd = self.read("work/pr-70")["round"]
        self.assertEqual((rnd["fix_head"], rnd["fix_tree"]), (fix, fix_tree))

    def test_a_rebase_started_without_the_fix_moves_nothing_and_the_fix_reads_false(self):
        # seed 20: the fix was accepted, then a human reset the worktree to P; the manual rebase
        # started there (its task's head is P) - recording it must not vouch that the fix lives
        fix = self.commit(self.wt)
        fix_tree = git(self.wt, "rev-parse", "HEAD^{tree}")
        git(self.wt, "reset", "-q", "--hard", self.base)  # back to P: the fix is dropped
        rec = self.read("work/pr-70")
        rec["round"].update(fix_head=fix, fix_tree=fix_tree)
        rec["next"] = {"node": "rebase", "edge": "E21", "run_visit": 4, "at": "x"}
        rec["manual"] = {"rebase": {"task": "man-rebase-pr-70-x-v4", "sha": self.base,
                                    "visit": 4, "at": "2026-12-01T12:00:00Z"}}
        st.write("work/pr-70", rec, "test:seed")
        git(self.wt, "checkout", "-q", "-b", "upstream", self.base)
        (self.wt / "b.txt").write_text("upstream\n")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "upstream")
        git(self.wt, "checkout", "-q", "develop")
        git(self.wt, "rebase", "-q", "upstream")  # P onto the new base: no fix in it
        res = self.cli("record", "pr-70", "rebase", "--status", "DONE")
        self.assertEqual(res.returncode, 0, res.stderr)
        rnd = self.read("work/pr-70")["round"]
        self.assertEqual((rnd["fix_head"], rnd["fix_tree"]), (fix, fix_tree), "nothing moved")
        self.assertIs(work.measure("pr-70")["fix_in_worktree"], False, "the engine escalates")

    def test_a_round_task_a_human_dismissed_counts_as_decided(self):
        # NR-9: the human dismissed cr-70-2 (task.py: the queue only); the human's fix dismisses
        # the other one with no commit - every task is decided, so no progress is needed
        queue = self.read("queue")
        for t in queue:
            if t["id"] == "cr-70-2":
                t.update(status="dismissed", note="not a bug")
        st.write("queue", queue, "test:dismissed")
        res = self.cli("record", "pr-70", "fix", "--status", "DONE",
                       "--task", "cr-70-1=dismissed:does not reproduce")
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_a_blocked_fix_records_no_fix_head(self):
        res = self.cli("record", "pr-70", "fix", "--status", "BLOCKED", "--note", "which one?")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("fix_head", self.read("work/pr-70")["round"], "no fix was accepted")

    def test_a_record_for_a_step_the_loop_is_not_waiting_for_is_refused(self):
        # NR-12: the item moved on (here: at gate-e2e v6, its round's fix long consumed) and
        # nothing waits for a fix at v7 - no W:next, no manual task for it: a record would be
        # applied wherever the item is now
        self.commit(self.wt)
        rec = self.read("work/pr-70")
        rec.update(node="gate-e2e", visit=6, next=None, manual={})
        st.write("work/pr-70", rec, "test:seed")
        argv = ["record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                "--task", "cr-70-2=fixed"]
        res = self.cli(*argv)
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("not waiting for fix at visit 7", res.stderr)
        self.assertEqual(self.results(), [], "nothing written")
        rec["next"] = {"node": "fix", "edge": "E10", "run_visit": 7, "at": "2026-12-01T12:00:00Z"}
        st.write("work/pr-70", rec, "test:seed")
        self.assertEqual(self.cli(*argv).returncode, 0, "the loop waits for fix at v7 now")

    def test_a_sha_that_is_not_the_head_is_refused(self):
        self.commit(self.wt)
        res = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                       "--task", "cr-70-2=fixed", "--sha", "0000000")
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("not 0000000", res.stderr)
        self.assertEqual(self.results(), [])
        task = self.manual_task()
        self.assertEqual((task["status"], task["note"]), ("new", ""),
                         "a refused result keeps its manual task open, untouched")

    def test_progress_is_against_the_rounds_starting_head(self):
        # the runner measured a newer head since the round began: it is not the reference (B2)
        head = self.commit(self.wt)
        rec = self.read("work/pr-70")
        rec["head"] = head
        st.write("work/pr-70", rec, "test:seed")
        done = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                        "--task", "cr-70-2=fixed")
        self.assertEqual(done.returncode, 0, done.stderr)
        (result,) = self.results()
        self.assertEqual(result["head_before"], self.base)
        self.assertTrue(result["progress"])

    test_progress_is_against_the_round_start_not_the_last_measure = \
        test_progress_is_against_the_rounds_starting_head  # QA's name for the same test (B2)

    def test_the_report_is_filed_under_the_visit(self):
        # Minor 21: the human writes the path the brief names; record files it under the visit
        report = self.orch / "reports" / "work" / "pr-70" / "r1-fix.md"
        report.parent.mkdir(parents=True)
        report.write_text("what I did\n", encoding="utf-8")
        self.commit(self.wt)
        res = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                       "--task", "cr-70-2=fixed")
        self.assertEqual(res.returncode, 0, res.stderr)
        (result,) = self.results()
        self.assertEqual(result["report"], "reports/work/pr-70/r1-fix-v4.md")
        self.assertFalse(report.exists())
        self.assertEqual((report.parent / "r1-fix-v4.md").read_text(), "what I did\n")

    def test_a_refused_result_files_no_report(self):
        report = self.orch / "reports" / "work" / "pr-70" / "r1-fix.md"
        report.parent.mkdir(parents=True)
        report.write_text("not done yet\n", encoding="utf-8")
        res = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                       "--task", "cr-70-2=fixed")
        self.assertEqual(res.returncode, 1, "no new commit since the round started")
        self.assertTrue(report.exists(), "a refused result leaves the report where it is")

    def test_an_unconsumed_result_makes_the_item_busy(self):
        st.write("results/L20261201T120000-pr-70-fix-abcd",
                 {"schema": 1, "lease": "L20261201T120000-pr-70-fix-abcd", "kind": "agent",
                  "subject": "pr-70", "node": "fix", "visit": 3, "consumed_at": None},
                 "test:seed")
        res = self.cli("record", "pr-70", "fix", "--status", "BLOCKED")
        self.assertEqual(res.returncode, 1)
        self.assertIn("L20261201T120000-pr-70-fix-abcd", res.stderr)
        self.assertEqual([r["kind"] for r in self.results()], ["agent"])

    def test_a_fix_without_a_commit_is_refused_unless_every_task_is_dismissed(self):
        res = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                       "--task", "cr-70-2=dismissed:not a bug")
        self.assertEqual(res.returncode, 1)
        self.assertIn("no progress", res.stderr)
        self.assertEqual(self.manual_task()["status"], "new")
        self.assertEqual(self.results(), [])
        ok = self.cli("record", "pr-70", "fix", "--status", "DONE",
                      "--task", "cr-70-1=dismissed:not a bug", "--task", "cr-70-2=dismissed:dup")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        (result,) = self.results()
        self.assertFalse(result["progress"])

    def test_every_task_of_the_round_needs_an_outcome_and_only_those(self):
        self.commit(self.wt)
        missing = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("cr-70-2", missing.stderr)
        alien = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                         "--task", "cr-70-2=fixed", "--task", "cr-99-1=fixed")
        self.assertEqual(alien.returncode, 1)
        no_reason = self.cli("record", "pr-70", "fix", "--status", "DONE",
                             "--task", "cr-70-1=fixed", "--task", "cr-70-2=dismissed:")
        self.assertEqual(no_reason.returncode, 2)
        self.assertEqual(self.results(), [])

    def test_uncommitted_changes_are_not_a_done(self):
        (self.wt / "a.txt").write_text("dirty\n")
        res = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                       "--task", "cr-70-2=fixed")
        self.assertEqual(res.returncode, 1)
        self.assertIn("uncommitted", res.stderr)
        blocked = self.cli("record", "pr-70", "fix", "--status", "BLOCKED", "--note", "needs a call")
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        (result,) = self.results()
        self.assertEqual((result["status"], result["exit"]), ("BLOCKED", 1))

    def test_a_busy_item_is_refused(self):
        self.commit(self.wt)
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-70-fix-abcd",
                             "holder": {"subject": "pr-70", "node": "fix"}, "pid": None},
                 "test:seed")
        res = self.cli("record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
                       "--task", "cr-70-2=fixed")
        self.assertEqual(res.returncode, 1)
        self.assertIn("busy", res.stderr)
        self.assertEqual(self.results(), [])

    def with_fork(self) -> Path:
        fork = self.tmp / "fork.git"
        if not fork.exists():
            subprocess.run(["git", "init", "--bare", "-q", str(fork)], check=True, env=git_env())
            git(self.wt, "remote", "add", "fork", str(fork))
        return fork

    def test_an_implement_whose_fork_cannot_be_read_is_refused(self):
        # M-2: an implement recorded without its fork read would skip PG-1 for good: try again
        rec = self.read("work/pr-70")
        rec.update(node="implement", round=None, fork_expect="e" * 40,
                   manual={"implement": {"task": "man-implement-pr-70-x-v4", "sha": self.base,
                                         "visit": 4, "at": "2026-12-01T12:00:00Z"}})
        st.write("work/pr-70", rec, "test:seed")
        self.commit(self.wt)  # no `fork` remote in this worktree: ls-remote fails
        code, err = self.main_quiet(["record", "pr-70", "implement", "--status", "DONE"])
        self.assertEqual(code, 6, err)
        self.assertIn("fork not read", err, "v2.3: refused by rules.result_refusal")
        self.assertEqual(self.results(), [])
        self.assertEqual(self.read("work/pr-70")["fork_expect"], "e" * 40)

    def test_a_manual_tasks_head_is_the_baseline_of_an_implement(self):
        self.with_fork()
        head = self.commit(self.wt)
        rec = self.read("work/pr-70")
        rec["manual"] = {"implement": {"task": "man-implement-pr-70-x-v4", "sha": head,
                                       "visit": 4, "at": "2026-12-01T12:00:00Z"}}
        st.write("work/pr-70", rec, "test:seed")
        res = self.cli("record", "pr-70", "implement", "--status", "DONE")
        self.assertEqual(res.returncode, 1, "nothing was committed since the task was created")
        self.assertIn("no progress", res.stderr)
        self.commit(self.wt, "four\n")
        self.assertEqual(self.cli("record", "pr-70", "implement", "--status", "DONE").returncode, 0)
        (result,) = self.results()
        self.assertEqual((result["head_before"], result["progress"]), (head, True))

    def main_quiet(self, argv) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = work.main(argv)
        return code, err.getvalue()

    DONE = ["record", "pr-70", "fix", "--status", "DONE", "--task", "cr-70-1=fixed",
            "--task", "cr-70-2=fixed"]

    def test_a_second_record_while_git_measures_is_seen_under_the_lock(self):
        # OB-1: every check runs again inside the transaction - here, the pending result
        self.commit(self.wt)
        real = work.git_measure

        def another_record_meanwhile(*a, **k):
            work.git_measure = real
            self.assertEqual(self.main_quiet(self.DONE)[0], 0)
            return real(*a, **k)
        with mock.patch.object(work, "git_measure", another_record_meanwhile):
            code, err = self.main_quiet(self.DONE)
        self.assertEqual(code, 1, err)
        self.assertEqual(len(self.results()), 1, "one result for one visit")

    def test_a_lease_taken_while_git_measures_is_seen_under_the_lock(self):
        # OB-1: the runner's lease.acquire during the measurement makes the item busy
        self.commit(self.wt)
        real = work.git_measure

        def the_runner_leases_meanwhile(*a, **k):
            lease.acquire("pr-70", "fix", 1, 600, visit=4)
            return real(*a, **k)
        with mock.patch.object(work, "git_measure", the_runner_leases_meanwhile):
            code, err = self.main_quiet(self.DONE)
        self.assertEqual(code, 1)
        self.assertIn("busy", err)
        self.assertEqual(self.results(), [])

    def test_a_round_closed_while_git_measures_refuses_the_record(self):
        # OB-1: the facts the checks used must still hold under the lock
        self.commit(self.wt)
        real = work.git_measure

        def the_round_closes_meanwhile(*a, **k):
            rec = self.read("work/pr-70")
            rec["round"]["closed_at"] = "2026-12-01T12:30:00Z"
            st.write("work/pr-70", rec, "test:done")
            return real(*a, **k)
        with mock.patch.object(work, "git_measure", the_round_closes_meanwhile):
            code, err = self.main_quiet(self.DONE)
        self.assertEqual(code, 1)
        self.assertEqual(self.results(), [])

    def test_an_earlier_report_of_the_visit_is_never_overwritten(self):
        # OB-8: the same rule as agent_run's filing - -v<visit>, then -v<visit>-2, -3 ...
        reports = self.orch / "reports" / "work" / "pr-70"
        reports.mkdir(parents=True)
        (reports / "r1-fix-v4.md").write_text("FIRST attempt\n")
        (reports / "r1-fix.md").write_text("second attempt\n")
        self.commit(self.wt)
        code, err = self.main_quiet(self.DONE)
        self.assertEqual(code, 0, err)
        self.assertEqual((reports / "r1-fix-v4.md").read_text(), "FIRST attempt\n")
        self.assertEqual((reports / "r1-fix-v4-2.md").read_text(), "second attempt\n")
        (result,) = self.results()
        self.assertEqual(result["report"], "reports/work/pr-70/r1-fix-v4-2.md")

    def test_the_report_is_named_by_rules_report_path(self):
        # v2.2: one report rule for agent_run and record (rules.report_path), no copy here
        report = self.orch / "reports" / "work" / "pr-70" / "r1-fix.md"
        report.parent.mkdir(parents=True)
        report.write_text("what I did\n", encoding="utf-8")
        self.commit(self.wt)
        calls = []
        real = work.rules.report_path

        def spy(*args, **kw):
            calls.append((args, kw))
            return real(*args, **kw)
        with mock.patch.object(work.rules, "report_path", spy):
            code, err = self.main_quiet(self.DONE)
        self.assertEqual(code, 0, err)
        filed = [c for c in calls if c[0][3:4] == (4,) or c[1].get("visit") == 4]
        self.assertTrue(filed, calls)
        (result,) = self.results()
        self.assertEqual(result["report"], "reports/work/pr-70/r1-fix-v4.md")

    def test_an_implement_the_human_pushed_sets_fork_expect(self):
        # PG-1: the fork head is measured (the exact ref, N14); when it is the recorded head, the
        # loop vouches for it - W:fork_expect - in the result's transaction
        fork = self.tmp / "fork.git"
        subprocess.run(["git", "init", "--bare", "-q", str(fork)], check=True, env=git_env())
        git(self.wt, "remote", "add", "fork", str(fork))
        rec = self.read("work/pr-70")
        rec.update(node="implement", round=None, fork_expect="e" * 40,
                   manual={"implement": {"task": "man-implement-pr-70-x-v4", "sha": self.base,
                                         "visit": 4, "at": "2026-12-01T12:00:00Z"}})
        st.write("work/pr-70", rec, "test:seed")
        head = self.commit(self.wt)
        git(self.wt, "push", "-q", str(fork), "HEAD:refs/heads/x/fix/70-thing")  # a look-alike
        code, err = self.main_quiet(["record", "pr-70", "implement", "--status", "DONE"])
        self.assertEqual(code, 0, err)
        (first,) = self.results()
        self.assertEqual((first["fork_read"], first["fork_head"]), (True, None))
        self.assertEqual(self.read("work/pr-70")["fork_expect"], "e" * 40, "not pushed: no vouch")
        st.write(f"results/{first['lease']}", dict(first, consumed_at="x"), "test:consumed")
        rec = self.read("work/pr-70")
        rec["visit"] = 4
        st.write("work/pr-70", rec, "test:advance")
        head = self.commit(self.wt, "five\n")
        git(self.wt, "push", "-q", str(fork), "HEAD:refs/heads/fix/70-thing")
        rec["manual"]["implement"].update(sha=self.base, visit=5)  # the next manual task
        st.write("work/pr-70", rec, "test:seed")
        code, err = self.main_quiet(["record", "pr-70", "implement", "--status", "DONE"])
        self.assertEqual(code, 0, err)
        result = next(r for r in self.results() if r["visit"] == 5)
        self.assertEqual((result["fork_read"], result["fork_head"]), (True, head))
        self.assertEqual(self.read("work/pr-70")["fork_expect"], head)

    def test_one_result_per_visit(self):
        self.assertEqual(self.cli("record", "pr-70", "fix", "--status", "BLOCKED").returncode, 0)
        again = self.cli("record", "pr-70", "fix", "--status", "BLOCKED")
        self.assertEqual(again.returncode, 1)
        self.assertIn("already", again.stderr)

    def test_a_review_needs_its_verdict(self):
        rec = self.read("work/pr-70")
        rec["next"] = {"node": "review", "edge": "E16", "run_visit": 4, "at": "x"}  # NR-12
        st.write("work/pr-70", rec, "test:seed")
        self.assertEqual(self.cli("record", "pr-70", "review", "--status", "DONE").returncode, 2)
        res = self.cli("record", "pr-70", "review", "--status", "DONE", "--verdict", "green")
        self.assertEqual(res.returncode, 0, res.stderr)
        (result,) = self.results()
        self.assertEqual(result["verdict"], "green")
        self.assertEqual(self.cli("record", "pr-70", "fix", "--status", "BLOCKED",
                                  "--verdict", "red").returncode, 2)

    def test_unknown_items_and_nodes_are_refused(self):
        self.assertEqual(self.cli("record", "pr-99", "fix", "--status", "BLOCKED").returncode, 1)
        self.assertEqual(self.cli("record", "pr-70", "gate", "--status", "DONE").returncode, 1)
        self.assertEqual(self.cli("record", "pr-70", "fix", "--status", "MAYBE").returncode, 2)


class Answer(Base):
    def question(self, qid: str, source: str = "agent", answer=None, about=None) -> dict:
        return {"id": qid, "kind": "question", "subject": "pr-70", "node": "fix", "visit": 4,
                "pr": 70, "source": source, "about": about, "asked_at": "2026-12-01T12:00:00Z",
                "question": "which one?", "question_sha256": "x", "answer": answer,
                "answer_at": None, "consumed_at": None, "task": "man-ask-pr-70-none-v5"}

    def test_answer_sets_the_items_open_question(self):
        self.record("pr-70")
        st.write("answers", {"ask-pr-70-v4": self.question("ask-pr-70-v4"),
                             "ask-pr-71-v1": dict(self.question("ask-pr-71-v1"), subject="pr-71")},
                 "test:seed")
        res = self.cli("answer", "pr-70", "--text", "keep the guard")
        self.assertEqual(res.returncode, 0, res.stderr)
        answers = self.read("answers")
        self.assertEqual(answers["ask-pr-70-v4"]["answer"], "keep the guard")
        self.assertRegex(answers["ask-pr-70-v4"]["answer_at"], r"^\d{4}-")
        self.assertIsNone(answers["ask-pr-70-v4"]["consumed_at"])
        self.assertIsNone(answers["ask-pr-71-v1"]["answer"])
        self.assertEqual(self.cli("answer", "pr-70", "--text", "again").returncode, 1,
                         "no open question left")

    def test_the_open_ask_record_is_found_by_its_id(self):
        self.record("pr-70")
        record = self.question("ask-pr-70-v6")
        record.pop("subject")  # the id names the item: ask-<key>-v<visit>
        st.write("answers", {"ask-pr-70-v6": dict(record, visit=6),
                             "ask-pr-70-v2": dict(self.question("ask-pr-70-v2"), visit=2,
                                                  answer="an old answer")}, "test:seed")
        self.assertEqual(self.cli("answer", "pr-70", "--text", "go on").returncode, 0)
        answers = self.read("answers")
        self.assertEqual(answers["ask-pr-70-v6"]["answer"], "go on")
        self.assertEqual(answers["ask-pr-70-v2"]["answer"], "an old answer")

    def test_answer_closes_the_answered_ask_task(self):
        # RN-6: the human answered: the queue stops asking
        self.record("pr-70")
        st.write("answers", {"ask-pr-70-v4": self.question("ask-pr-70-v4")}, "test:seed")
        st.write("queue", [
            {"id": "man-ask-pr-70-none-v5", "kind": "manual", "node": "ask", "subject": "pr-70",
             "visit": 5, "status": "new", "note": ""},
            {"id": "man-ask-pr-71-none-v2", "kind": "manual", "node": "ask", "subject": "pr-71",
             "visit": 2, "status": "new", "note": ""}], "test:seed")
        answers = self.read("answers")
        answers["ask-pr-70-v4"]["task"] = "man-ask-pr-70-none-v5"
        st.write("answers", answers, "test:seed")
        self.assertEqual(self.cli("answer", "pr-70", "--text", "keep it").returncode, 0)
        q = {t["id"]: t for t in self.read("queue")}
        self.assertEqual(q["man-ask-pr-70-none-v5"]["status"], "done")
        self.assertIn("answered", q["man-ask-pr-70-none-v5"]["note"])
        self.assertEqual(q["man-ask-pr-71-none-v2"]["status"], "new")

    def test_an_issue_body_answer_acknowledges_the_new_body(self):
        self.record("pr-70", issues=[7], issue_bodies={"7": "old"})
        st.write("snapshot", {"schema": 1, "fetched_at": "2026-12-01T12:00:00Z",
                              "issues": [{"number": 7, "body_sha256": "new"}], "prs": []},
                 "test:seed")
        st.write("answers", {"ask-pr-70-v4": self.question("ask-pr-70-v4", "issue-body",
                                                           about={"7": "new"})}, "test:seed")
        self.assertEqual(self.cli("answer", "pr-70", "--text", "still valid").returncode, 0)
        self.assertEqual(self.read("work/pr-70")["issue_bodies"], {"7": "new"})

    def test_ack_body(self):
        self.record("pr-70", issues=[7, 8], issue_bodies={"7": "old", "8": "same"})
        self.assertEqual(self.cli("ack-body", "pr-70").returncode, 6, "no snapshot: cannot check")
        st.write("snapshot", {"schema": 1, "fetched_at": "2026-12-01T12:00:00Z",
                              "issues": [{"number": 7, "body_sha256": "new"},
                                         {"number": 8, "body_sha256": "same"}], "prs": []},
                 "test:seed")
        self.assertEqual(self.cli("ack-body", "pr-70").returncode, 0)
        self.assertEqual(self.read("work/pr-70")["issue_bodies"], {"7": "new", "8": "same"})

    def test_an_unreadable_answers_file_is_6(self):
        self.record("pr-70")
        (self.orch / "state" / "answers.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.cli("answer", "pr-70", "--text", "x").returncode, 6)


class Claim(Base):
    """F56: a claim re-reads GitHub right before it records anything."""

    def table(self, issue_state="open", prs=None, labels=None) -> dict:
        labels = [{"name": "accepted"}] if labels is None else labels
        return {"repos/up/repo/issues/400": {"json": {
                    "number": 400, "state": issue_state, "title": "Drawers: a sled",
                    "body": "Body", "labels": labels}},
                "repos/up/repo/pulls": {"json": prs or []}}

    def pr(self, number, login, body="", head="x"):
        return {"number": number, "user": {"login": login}, "head": {"ref": head}, "body": body,
                "draft": False}

    def setUp(self):
        super().setUp()
        self.wt = self.tmp / "wt-400"
        self.wt.mkdir()
        st.write("selection", {"schema": 1, "at": "2026-12-01T12:00:00Z", "inputs": {},
                               "pick": {"kind": "issue", "issue": 400, "cost": 0, "reason": "r"},
                               "open_ours": 1, "room": None, "consumed_at": None,
                               "consumed_by": None, "consumed_note": None}, "test:seed")

    def claim(self, *extra, **env):
        return self.cli("claim", "--issue", "400", "--branch", "fix/400-sled", "--worktree",
                        str(self.wt), *extra, **env)

    def test_claim_rereads_github_and_refuses_a_taken_issue(self):
        env = self.gh(self.table(prs=[self.pr(501, "maint", "Closes #400")]))
        before = self.tree_bytes()
        res = self.claim(**env)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("#501", res.stderr)
        self.assertEqual(self.tree_bytes(), before, "a refused claim writes nothing")
        paths = [next(a for a in call if a.startswith("repos/")) for call in self.gh_calls()]
        self.assertIn("repos/up/repo/issues/400", paths)
        self.assertIn("repos/up/repo/pulls", paths)

    def test_a_closed_issue_is_refused(self):
        res = self.claim(**self.gh(self.table(issue_state="closed")))
        self.assertEqual(res.returncode, 1)
        self.assertFalse(self.path("work/issue-400").exists())

    def test_max_open_prs_of_ours_is_refused(self):
        prs = [self.pr(n, "me", head=f"fix/{n}-x") for n in range(600, 606)]
        res = self.claim(**self.gh(self.table(prs=prs)), MAX_OPEN_PRS="6")
        self.assertEqual(res.returncode, 1)
        self.assertIn("MAX_OPEN_PRS", res.stderr)

    def test_github_unreadable_is_6(self):
        table = self.table()
        table["repos/up/repo/pulls"] = {"rc": 1, "stderr": "gh: HTTP 502\n"}
        self.assertEqual(self.claim(**self.gh(table)).returncode, 6)
        self.assertFalse(self.path("work/issue-400").exists())

    def test_check_reads_github_and_writes_nothing(self):
        before = self.tree_bytes()
        ok = self.cli("claim", "--check", "--issue", "400", **self.gh(self.table()))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        taken = self.cli("claim", "--check", "--issue", "400",
                         **self.gh(self.table(prs=[self.pr(501, "maint", "Fixes #400")])))
        self.assertEqual(taken.returncode, 1)
        self.assertEqual(self.tree_bytes(), before)

    def test_an_unaccepted_issue_is_refused_by_check_and_by_the_claim(self):
        # upstream (#353/#389): only an issue labelled `accepted` may be claimed - the maintainer
        # decides first. #385/#386 carry enhancement, needs-triage and no accepted label.
        labels = [{"name": "enhancement"}, {"name": "needs-triage"}]
        env = self.gh(self.table(labels=labels))
        before = self.tree_bytes()
        check = self.cli("claim", "--check", "--issue", "400", **env)
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertIn("accepted", check.stderr)
        self.assertIn("maintainer decides first", check.stderr)
        claim = self.claim(**env)
        self.assertEqual(claim.returncode, 1, claim.stdout + claim.stderr)
        self.assertIn("accepted", claim.stderr)
        self.assertFalse(self.path("work/issue-400").exists())
        self.assertEqual(self.tree_bytes(), before, "a refused claim writes nothing")

    def test_an_accepted_issue_can_be_checked_and_claimed(self):
        env = self.gh(self.table())
        check = self.cli("claim", "--check", "--issue", "400", **env)
        self.assertEqual(check.returncode, 0, check.stderr)
        claim = self.claim(**env)
        self.assertEqual(claim.returncode, 0, claim.stderr)
        self.assertTrue(self.path("work/issue-400").exists())

    def test_the_claims_own_draft_pr_is_not_a_conflict(self):
        # M14: the human opened the draft (it closes #400 and is one of ours) before claiming;
        # with --pr it counts neither as a holder nor against MAX_OPEN_PRS
        own = self.pr(777, "me", "Closes #400", head="fix/400-sled")
        five = [self.pr(n, "me", head=f"fix/{n}-x") for n in range(600, 605)]
        env = self.gh(self.table(prs=[own, *five]))
        self.assertEqual(self.claim(**env, MAX_OPEN_PRS="6").returncode, 1,
                         "without --pr the draft is a conflict")
        res = self.claim("--pr", "777", **env, MAX_OPEN_PRS="6")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.read("work/issue-400")["pr"], 777)

    def test_a_claim_creates_the_item_and_consumes_the_selection(self):
        own = self.pr(777, "me", "Closes #400", head="fix/400-sled")
        st.write("queue", [{"id": "man-claim-issue-400-none-v1", "kind": "manual",
                            "node": "claim", "subject": "issue-400", "status": "new",
                            "note": ""}], "test:seed")
        res = self.claim("--pr", "777", **self.gh(self.table(prs=[own])))
        self.assertEqual(res.returncode, 0, res.stderr)
        (task,) = self.read("queue")
        self.assertEqual(task["status"], "done", "the claim closes its own manual task (M8)")
        rec = self.read("work/issue-400")
        self.assertEqual((rec["key"], rec["kind"], rec["node"], rec["visit"]),
                         ("issue-400", "issue", "claimed", 0))
        self.assertEqual((rec["issue"], rec["issues"], rec["branch"]), (400, [400], "fix/400-sled"))
        self.assertEqual(rec["worktree"], str(self.wt))
        self.assertEqual(rec["pr"], 777)
        self.assertIsNotNone(rec["pr_known_since"])
        self.assertEqual(rec["title"], "Drawers: a sled")
        self.assertEqual(list(rec["issue_bodies"]), ["400"])
        sel = self.read("selection")
        self.assertIsNotNone(sel["consumed_at"])
        self.assertEqual(sel["consumed_by"], "humano")
        self.assertEqual(self.claim(**self.gh(self.table(prs=[own]))).returncode, 1,
                         "the issue is held now")

    def test_the_claim_closes_its_manual_task(self):
        # M8: the runner created man-claim-issue-<N>-none-v0 (subject issue-N, visit 0, sha none)
        st.write("queue", [
            {"id": "man-claim-issue-400-none-v0", "kind": "manual", "node": "claim",
             "subject": "issue-400", "visit": 0, "sha": None, "status": "new", "note": ""},
            {"id": "man-claim-issue-401-none-v0", "kind": "manual", "node": "claim",
             "subject": "issue-401", "visit": 0, "sha": None, "status": "new", "note": ""}],
            "test:seed")
        res = self.claim("--no-check")
        self.assertEqual(res.returncode, 0, res.stderr)
        tasks = {t["id"]: t for t in self.read("queue")}
        self.assertEqual((tasks["man-claim-issue-400-none-v0"]["status"],
                          tasks["man-claim-issue-400-none-v0"]["note"]),
                         ("done", "claimed as issue-400"))
        self.assertEqual(tasks["man-claim-issue-401-none-v0"]["status"], "new")

    def adopted(self, number=777, branch="fix/400-sled", **extra):
        rec = work.new_record(f"pr-{number}", created_by="adopt", now="2026-12-01T12:05:00Z",
                              pr=number, issues=extra.pop("issues", []), branch=branch,
                              worktree=str(self.wt), node="waiting")
        rec.update(pr_known_since="2026-12-01T12:05:00Z", **extra)
        st.write(f"work/pr-{number}", rec, "adopt:work")
        return rec

    def test_claim_takes_over_the_item_adopt_made_for_its_pr(self):
        # OB-3 (the coordinator's ruling): idempotent over adopt, one item, its key kept
        self.adopted()
        st.write("queue", [{"id": "man-claim-issue-400-none-v0", "kind": "manual",
                            "node": "claim", "subject": "issue-400", "visit": 0, "sha": None,
                            "status": "new", "note": ""}], "test:seed")
        own = self.pr(777, "me", "Closes #400", head="fix/400-sled")
        res = self.claim("--pr", "777", **self.gh(self.table(prs=[own])))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(st.list_names("work/"), ["work/pr-777"], "never a second item")
        rec = self.read("work/pr-777")
        self.assertEqual((rec["key"], rec["pr"], rec["issue"], rec["issues"]),
                         ("pr-777", 777, 400, [400]))
        self.assertEqual((rec["node"], rec["visit"]), ("claimed", 1), "it goes to brief next")
        self.assertEqual(self.read("queue")[0]["status"], "done")
        self.assertEqual(self.read("selection")["consumed_by"], "humano")
        again = self.claim("--pr", "777", "--no-check")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.read("work/pr-777")["visit"], 1, "a second claim changes nothing")

    def test_claim_never_makes_a_second_item_for_a_pr(self):
        # OB-5: --pr P names the item that holds P; another branch is a typo, not a claim
        self.adopted(number=801, branch="fix/401-a")
        res = self.claim("--pr", "801", "--no-check")
        self.assertEqual(res.returncode, 1, "the item for PR #801 is on fix/401-a")
        self.assertEqual(st.list_names("work/"), ["work/pr-801"])

    def test_two_open_items_for_one_pr_is_6(self):
        self.adopted(number=801, branch="fix/400-sled")
        twin = work.new_record("issue-500", created_by="humano", now="2026-12-01T12:00:00Z",
                               issue=500, branch="fix/400-other", node="claimed")
        twin["pr"] = 801  # legacy data: two open items hold PR #801
        st.write("work/issue-500", twin, "test:seed")
        before = self.tree_bytes()
        res = self.claim("--pr", "801", "--no-check")
        self.assertEqual(res.returncode, 6)
        self.assertEqual(self.tree_bytes(), before, "exit 6 touches nothing")

    def test_an_item_that_already_worked_is_taken_over_in_place(self):
        # v2.2: only an item adopt just created (waiting, visit 0, no results, no round) moves
        self.adopted(round={"n": 1, "tasks": ["cr-777-1"], "closed_at": "2026-12-01T13:00:00Z"})
        res = self.claim("--pr", "777", "--no-check")
        self.assertEqual(res.returncode, 0, res.stderr)
        rec = self.read("work/pr-777")
        self.assertEqual((rec["node"], rec["visit"], rec["issue"]), ("waiting", 0, 400))

    def test_the_pr_must_be_headed_by_the_branch(self):
        other = self.pr(777, "me", "Closes #400", head="fix/400-other")
        res = self.claim("--pr", "777", **self.gh(self.table(prs=[other])))
        self.assertEqual(res.returncode, 1)
        self.assertIn("fix/400-other", res.stderr)

    def test_no_check_reads_no_github(self):
        env = self.gh(self.table())
        res = self.claim("--no-check", **env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.gh_calls(), [])
        self.assertTrue(self.path("work/issue-400").exists())


class Humans(Base):
    """park / resume / move / close: the human's levers on an item."""

    def test_resume_clears_parked_attempts_backoffs_and_rondas(self):
        self.record("pr-70", parked={"reason": "escalated:gate", "since": "x", "wake_on": "human",
                                     "task": "q-pr-70-gate-v4", "detail": "3 failures"},
                    rondas={"fix": 3}, round={"n": 4, "tasks": [], "closed_at": "x"})
        st.write("attempts", {"gate:pr-70": {"count": 3}, "gate:pr-71": {"count": 1},
                              "adopt:-": {"count": 2}}, "test:seed")
        st.write("backoff", {"node:gate:pr-70": {"failures": 2}, "github": {"failures": 1},
                             "node:adopt:-": {"failures": 9, "escalated": True}}, "test:seed")
        st.write("queue", [{"id": "q-pr-70-gate-v4", "kind": "question", "node": "gate",
                            "subject": "pr-70", "status": "new", "note": ""},
                           {"id": "q-adopt-20261201T120000", "kind": "question", "node": "adopt",
                            "subject": None, "status": "new", "note": ""}], "test:seed")
        res = self.cli("resume", "pr-70")
        self.assertEqual(res.returncode, 0, res.stderr)
        statuses = {t["id"]: t["status"] for t in self.read("queue")}
        self.assertEqual(statuses, {"q-pr-70-gate-v4": "done", "q-adopt-20261201T120000": "new"})
        rec = self.read("work/pr-70")
        self.assertIsNone(rec["parked"])
        self.assertEqual(rec["rondas"], {})
        self.assertEqual(rec["rounds_base"], 4, "M4: rounds are counted from the resume")
        q = {t["id"]: t for t in self.read("queue")}
        self.assertEqual(q["q-pr-70-gate-v4"]["note"], "resumed by humano")
        self.assertEqual(set(self.read("attempts")), {"gate:pr-71", "adopt:-"})
        self.assertEqual(set(self.read("backoff")), {"github", "node:adopt:-"})
        node = self.cli("resume", "--node", "adopt")
        self.assertEqual(node.returncode, 0, node.stderr)
        self.assertEqual(set(self.read("attempts")), {"gate:pr-71"})
        self.assertEqual(set(self.read("backoff")), {"github"})
        self.assertTrue(all(t["status"] == "done" for t in self.read("queue")))

    def test_resume_closes_the_items_question_tasks(self):
        self.record("pr-70", parked={"reason": "escalated:gate", "wake_on": "human"})
        st.write("queue", [
            {"id": "q-pr-70-gate-v4-n1", "kind": "question", "node": "gate", "subject": "pr-70",
             "visit": 4, "n": 1, "status": "new", "note": ""},
            {"id": "q-pr-70-fix-v2-n1", "kind": "question", "node": "fix", "subject": "pr-70",
             "visit": 2, "n": 1, "status": "taken", "note": ""},
            {"id": "q-pr-71-gate-v1-n1", "kind": "question", "node": "gate", "subject": "pr-71",
             "status": "new", "note": ""},
            {"id": "q-adopt-n1", "kind": "question", "node": "adopt", "subject": None,
             "status": "new", "note": ""}], "test:seed")
        self.assertEqual(self.cli("resume", "pr-70").returncode, 0)
        q = {t["id"]: t for t in self.read("queue")}
        for tid in ("q-pr-70-gate-v4-n1", "q-pr-70-fix-v2-n1"):
            self.assertEqual((q[tid]["status"], q[tid]["note"]), ("done", "resumed by humano"))
        self.assertEqual((q["q-pr-71-gate-v1-n1"]["status"], q["q-adopt-n1"]["status"]),
                         ("new", "new"))
        self.assertEqual(self.read("work/pr-70")["rounds_base"], 0, "0 without a round")
        self.assertEqual(self.cli("resume", "--node", "adopt").returncode, 0)
        self.assertEqual({t["id"]: t["status"] for t in self.read("queue")}["q-adopt-n1"], "done")

    def test_a_pending_result_makes_move_refuse(self):
        # OB-4 (B5: an unconsumed result makes its item busy)
        self.record("pr-70", visit=3, node="fix")
        st.write("results/L20261201T120000-pr-70-fix-abcd",
                 {"schema": 1, "lease": "L20261201T120000-pr-70-fix-abcd", "kind": "agent",
                  "subject": "pr-70", "node": "fix", "visit": 4, "consumed_at": None},
                 "test:seed")
        res = self.cli("move", "pr-70", "--node", "gate", "--why", "x")
        self.assertEqual(res.returncode, 1)
        self.assertIn("L20261201T120000-pr-70-fix-abcd", res.stderr)
        self.assertEqual((self.read("work/pr-70")["node"], self.read("work/pr-70")["visit"]),
                         ("fix", 3))

    def test_resume_clears_stall_visit_and_sets_stall_from(self):
        # round-2 note 5 (v2.2): the stall clock restarts at the resume, so a stall whose cause
        # survives it escalates again after STALL_AFTER_S
        self.record("pr-70", visit=6, stall_visit=6,
                    parked={"reason": "escalated:gate", "wake_on": "human"})
        self.assertIsNone(self.read("work/pr-70")["stall_from"], "a new record has none")
        before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.assertEqual(self.cli("resume", "pr-70").returncode, 0)
        rec = self.read("work/pr-70")
        self.assertIsNone(rec["stall_visit"])
        self.assertGreaterEqual(rec["stall_from"], before)

    def test_vouch_needs_the_worktree_to_be_the_fork_head(self):
        # M-2: the human synced the worktree and accepts the fork's content - only then
        wt, base = self.repo()
        self.record("pr-70", worktree=str(wt), branch="develop", fork_expect="e" * 40)
        res = self.cli("vouch", "pr-70")
        self.assertEqual(res.returncode, 6, "no fork to read: could not check")
        fork = self.tmp / "fork.git"
        subprocess.run(["git", "init", "--bare", "-q", str(fork)], check=True, env=git_env())
        git(wt, "remote", "add", "fork", str(fork))
        git(wt, "push", "-q", str(fork), "HEAD:refs/heads/develop")
        head = self.commit(wt)
        before = self.tree_bytes()
        res = self.cli("vouch", "pr-70")
        self.assertEqual(res.returncode, 1, "the worktree holds a commit the fork lacks")
        self.assertIn(head[:7], res.stderr)
        self.assertEqual(self.tree_bytes(), before)
        git(wt, "push", "-q", str(fork), "HEAD:refs/heads/develop")
        lines = len(self.history())
        res = self.cli("vouch", "pr-70")
        self.assertEqual(res.returncode, 0, res.stderr)
        rec = self.read("work/pr-70")
        self.assertEqual((rec["fork_expect"], rec["fork_head"]), (head, head), "v2.3: its own read")
        self.assertRegex(rec["fork_head_at"] or "", r"^\d{4}-\d\d-\d\dT")
        new = self.history()[lines:]
        self.assertEqual([h["action"] for h in new], ["work:vouch"], "one history line")
        self.assertEqual(self.cli("vouch", "pr-99").returncode, 1)

    def synced(self) -> tuple[Path, str]:
        """A worktree on develop whose head is the fork's (a bare repo named `fork`)."""
        wt, head = self.repo()
        fork = self.tmp / "fork.git"
        subprocess.run(["git", "init", "--bare", "-q", str(fork)], check=True, env=git_env())
        git(wt, "remote", "add", "fork", str(fork))
        git(wt, "push", "-q", "fork", "HEAD:refs/heads/develop")
        return wt, head

    def test_vouch_refuses_while_a_round_is_open_and_a_move_to_waiting_abandons_it(self):
        # NR-4 (the orchestrator's ruling): mid-round, syncing with the fork either pushes
        # ungated code or drops the round's fix - vouch refuses; moving the item back to
        # `waiting` abandons the round (its tasks return to the queue), then vouch
        wt, head = self.synced()
        self.record("pr-70", worktree=str(wt), branch="develop", fork_expect="e" * 40,
                    round={"n": 1, "tasks": ["cr-70-1"], "taken_at": "2026-12-01T12:00:00Z",
                           "from_head": head, "from_fork": head, "from_tree": None,
                           "outcomes": {"cr-70-1": {"outcome": "fixed", "note": ""}},
                           "replies": {}, "closed_at": None})
        st.write("queue", [{"id": "cr-70-1", "kind": "coderabbit", "pr": 70, "status": "taken",
                            "taken_by": "pr-70", "taken_at": "2026-12-01T12:00:00Z",
                            "note": ""}], "test:seed")
        before = self.tree_bytes()
        res = self.cli("vouch", "pr-70")
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("a round is open", res.stderr)
        self.assertIn("bin/work.py move pr-70 --node waiting", res.stderr)
        self.assertEqual(self.tree_bytes(), before)
        res = self.cli("move", "pr-70", "--node", "waiting", "--why", "the fork moved")
        self.assertEqual(res.returncode, 0, res.stderr)
        rnd = self.read("work/pr-70")["round"]
        self.assertTrue(rnd["closed_at"])
        self.assertEqual((rnd["abandoned"]["by"], rnd["abandoned"]["why"]),
                         ("humano", "the fork moved"))
        (task,) = self.read("queue")
        self.assertEqual((task["status"], task["taken_by"]), ("new", None))
        self.assertIn("round 1 abandoned", task["note"])
        self.assertEqual(self.cli("vouch", "pr-70").returncode, 0)
        self.assertEqual(self.read("work/pr-70")["fork_expect"], head)

    def test_vouch_without_a_branch_is_refused_not_unreadable(self):
        # NR-13: no branch is a fact about the record (exit 1), not a fork that failed to read
        wt, _head = self.synced()
        self.record("pr-70", worktree=str(wt), branch=None)
        res = self.cli("vouch", "pr-70")
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("no branch", res.stderr)

    def manual(self, tid, node, subject, visit, status="new"):
        return {"id": tid, "kind": "manual", "node": node, "subject": subject, "visit": visit,
                "sha": "a" * 40, "status": status, "note": ""}

    def test_move_supersedes_the_items_open_manual_tasks(self):
        # RN-3: a manual task left at the old visit would fill MANUAL_SLOTS for every item
        self.record("pr-70", node="brief", visit=2,
                    manual={"fix": {"task": "man-fix-pr-70-aaaaaaa-v3", "sha": "a" * 40,
                                    "visit": 3, "at": "2026-12-01T12:00:00Z"}},
                    parked={"reason": "manual:fix", "wake_on": "result"})
        st.write("queue", [self.manual("man-fix-pr-70-aaaaaaa-v3", "fix", "pr-70", 3),
                           self.manual("man-fix-pr-71-aaaaaaa-v3", "fix", "pr-71", 3)],
                 "test:seed")
        res = self.cli("move", "pr-70", "--node", "brief", "--why", "redo the brief")
        self.assertEqual(res.returncode, 0, res.stderr)
        q = {t["id"]: t for t in self.read("queue")}
        self.assertEqual((q["man-fix-pr-70-aaaaaaa-v3"]["status"],
                          q["man-fix-pr-70-aaaaaaa-v3"]["note"]),
                         ("dismissed", "superseded: moved to brief v3"))
        self.assertEqual(q["man-fix-pr-71-aaaaaaa-v3"]["status"], "new", "another item's")
        self.assertEqual(set(self.read("work/pr-70")["manual"]), {"fix"},
                         "W:manual is the runner's (§1.4): a human's move leaves it")

    def test_resume_supersedes_the_items_open_manual_tasks(self):
        self.record("pr-70", node="fix", visit=4,
                    manual={"fix": {"task": "man-fix-pr-70-aaaaaaa-v4", "sha": "a" * 40,
                                    "visit": 4, "at": "2026-12-01T12:00:00Z"}},
                    parked={"reason": "escalated:fix", "wake_on": "human"})
        st.write("queue", [self.manual("man-fix-pr-70-aaaaaaa-v4", "fix", "pr-70", 4)],
                 "test:seed")
        self.assertEqual(self.cli("resume", "pr-70").returncode, 0)
        (task,) = self.read("queue")
        self.assertEqual(task["status"], "dismissed")
        self.assertTrue(task["note"].startswith("superseded: resumed"), task["note"])
        self.assertEqual(set(self.read("work/pr-70")["manual"]), {"fix"}, "the runner's (§1.4)")

    def test_move_and_resume_leave_a_taken_manual_task_open(self):
        # REG-4: a task a human has taken is theirs, mid-work - only `new` ones are superseded
        taken = dict(self.manual("man-fix-pr-70-aaaaaaa-v3", "fix", "pr-70", 3, status="taken"),
                     taken_by="humano")
        fresh = self.manual("man-review-pr-70-aaaaaaa-v3", "review", "pr-70", 3)
        for verb in (["move", "pr-70", "--node", "brief", "--why", "redo"], ["resume", "pr-70"]):
            self.record("pr-70", node="brief", visit=2,
                        parked={"reason": "escalated:fix", "wake_on": "human"})
            st.write("queue", [dict(taken), dict(fresh)], "test:seed")
            res = self.cli(*verb)
            self.assertEqual(res.returncode, 0, res.stderr)
            q = {t["id"]: t for t in self.read("queue")}
            self.assertEqual(q[taken["id"]]["status"], "taken", verb[0])
            self.assertEqual(q[fresh["id"]]["status"], "dismissed", verb[0])
            self.assertIn(f"task {taken['id']} is taken by a human: left open", res.stdout)

    def test_park_and_close(self):
        self.record("pr-70")
        self.assertEqual(self.cli("park", "pr-70", "--reason", "waiting for the maintainer")
                         .returncode, 0)
        parked = self.read("work/pr-70")["parked"]
        self.assertEqual((parked["wake_on"], parked["detail"]),
                         ("human", "waiting for the maintainer"))
        self.assertEqual(self.cli("close", "pr-70", "--note", "x").returncode, 2, "--abandon")
        self.assertEqual(self.cli("close", "pr-70", "--abandon", "--note", "superseded by #80")
                         .returncode, 0)
        closed = self.read("work/pr-70")["closed"]
        self.assertEqual((closed["outcome"], closed["by"], closed["note"]),
                         ("abandoned", "humano", "superseded by #80"))
        self.assertEqual(self.cli("close", "pr-70", "--abandon", "--note", "y").returncode, 1,
                         "closed is write-once")

    def test_move_is_a_compare_and_set_on_the_visit(self):
        self.record("pr-70", visit=4, node="gate")
        self.assertEqual(self.cli("move", "pr-70", "--node", "brief", "--why", "re-brief",
                                  "--visit", "3").returncode, 1)
        res = self.cli("move", "pr-70", "--node", "brief", "--why", "re-brief", "--visit", "4")
        self.assertEqual(res.returncode, 0, res.stderr)
        rec = self.read("work/pr-70")
        self.assertEqual((rec["node"], rec["visit"]), ("brief", 5))
        self.assertTrue(any(h.get("why") == "re-brief" for h in self.history()))
        self.assertEqual(self.cli("move", "pr-70", "--node", "nowhere", "--why", "x").returncode, 1)

    def test_a_busy_item_is_not_moved(self):
        self.record("pr-70")
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-70-fix-abcd",
                             "holder": {"subject": "pr-70", "node": "fix"}, "pid": None},
                 "test:seed")
        self.assertEqual(self.cli("move", "pr-70", "--node", "brief", "--why", "x").returncode, 1)


class Close(Base):
    """M16: one way to close an item, for a human and for the loop."""

    def test_close_item_releases_dismisses_and_unparks_and_deletes_nothing(self):
        self.record("pr-70", issues=[7], parked={"reason": "manual:fix", "wake_on": "result"},
                    round={"n": 2, "tasks": ["cr-70-1"], "closed_at": None})
        self.record("pr-71")
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-70-fix-abcd",
                             "holder": {"subject": "pr-70", "node": "fix"}, "pid": None},
                 "test:seed")
        st.write("queue", [
            {"id": "cr-70-1", "kind": "coderabbit", "pr": 70, "status": "taken",
             "taken_by": "pr-70"},
            {"id": "cr-70-2", "kind": "coderabbit", "pr": 70, "status": "new"},
            {"id": "cr-70-3", "kind": "coderabbit", "pr": 70, "status": "done", "note": "fixed"},
            {"id": "mt-70-4", "kind": "maintainer", "pr": 70, "status": "new"},
            {"id": "man-fix-pr-70-aaaaaaa-v3", "kind": "manual", "subject": "pr-70",
             "status": "new"},
            {"id": "q-pr-70-gate-v4", "kind": "question", "subject": "pr-70", "status": "new"},
            {"id": "cr-71-1", "kind": "coderabbit", "pr": 71, "status": "new"}], "test:seed")
        files = set((self.orch / "state").rglob("*.json"))
        with st.transaction("close") as tx:
            done = work.close_item(tx, "pr-70", "merged", "close", "merged at 12:00")
        self.assertEqual(done["released"], ["L1-pr-70-fix-abcd"])
        self.assertEqual(sorted(done["dismissed"]), ["cr-70-1", "cr-70-2",
                                                     "man-fix-pr-70-aaaaaaa-v3", "q-pr-70-gate-v4"])
        rec = self.read("work/pr-70")
        self.assertEqual((rec["closed"]["outcome"], rec["closed"]["by"]), ("merged", "close"))
        self.assertIsNone(rec["parked"])
        slot = self.read("slots/1")
        self.assertEqual(slot["state"], "free")
        self.assertEqual(slot["last"]["lease"], "L1-pr-70-fix-abcd")
        queue = {t["id"]: t for t in self.read("queue")}
        self.assertEqual(queue["cr-70-1"]["note"], "PR #70 merged")
        self.assertEqual(queue["cr-70-2"]["note"], "PR #70 merged")
        self.assertEqual(queue["man-fix-pr-70-aaaaaaa-v3"]["note"], "item closed (merged)")
        self.assertEqual(queue["q-pr-70-gate-v4"]["note"], "item closed (merged)")
        self.assertEqual(queue["cr-70-3"]["status"], "done")
        self.assertEqual(queue["mt-70-4"]["status"], "new", "the maintainer's comment stays")
        self.assertEqual(queue["cr-71-1"]["status"], "new")
        self.assertLessEqual(files, set((self.orch / "state").rglob("*.json")), "nothing deleted")
        with st.transaction("close") as tx:  # write-once: a second close changes nothing
            again = work.close_item(tx, "pr-70", "abandoned", "humano", "")
        self.assertEqual(again["closed"]["outcome"], "merged")
        self.assertEqual((again["released"], again["dismissed"]), ([], []))

    def test_an_unreadable_queue_closes_nothing(self):
        # FD-3: close_item validates before it writes, so a caller's catch commits no half close
        self.record("pr-70")
        st.write("queue", {"not": "a list"}, "test:seed")
        with st.transaction("test:close") as tx:
            with self.assertRaises(work.CouldNotCheck):
                work.close_item(tx, "pr-70", "merged", "close", "")
        self.assertIsNone(self.read("work/pr-70")["closed"])

    def test_closing_a_busy_item_releases_its_lease_in_the_state_only(self):
        self.record("pr-70")
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-70-fix-abcd",
                             "holder": {"subject": "pr-70", "node": "fix"}, "pid": 4321},
                 "test:seed")
        out = io.StringIO()
        with mock.patch("os.kill", side_effect=AssertionError("signalled")), \
                mock.patch("os.killpg", side_effect=AssertionError("signalled")), \
                mock.patch.object(lease, "signal", side_effect=AssertionError("signalled")), \
                contextlib.redirect_stdout(out):
            code = work.main(["close", "pr-70", "--abandon", "--note", "superseded"])
        self.assertEqual(code, 0)
        self.assertIn("released L1-pr-70-fix-abcd", out.getvalue())
        self.assertEqual(self.read("slots/1")["state"], "free")
        self.assertEqual(self.read("work/pr-70")["closed"]["outcome"], "abandoned")


class Cli(Base):
    def test_help_usage_list_and_show(self):
        self.assertEqual(self.cli("--help").returncode, 0)
        self.assertEqual(self.cli().returncode, 2)
        self.assertEqual(self.cli("nope").returncode, 2)
        empty = self.cli("list")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertFalse((self.orch / "state").exists(), "a read creates nothing")

        self.record("pr-70", head="a" * 40, verdicts={"fast": {"tree": "t", "verdict": "green"},
                                                       "e2e": None, "review": None},
                    head_tree="t")
        self.record("issue-9", node="claimed",
                    parked={"reason": "adopted-branch", "wake_on": "human"})
        self.record("pr-80", closed={"at": "x", "outcome": "merged", "by": "close", "note": ""})
        listing = self.cli("list")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertRegex(listing.stdout, r"(?m)^pr-70\s+waiting\s+0\s+aaaaaaa\s+green")
        self.assertRegex(listing.stdout, r"(?m)^issue-9\s+claimed.*adopted-branch")
        self.assertNotIn("pr-80", listing.stdout)
        self.assertIn("pr-80", self.cli("list", "--all").stdout)
        as_json = json.loads(self.cli("list", "--json").stdout)
        self.assertEqual(sorted(as_json), ["issue-9", "pr-70"])

        shown = self.cli("show", "pr-70", "--json")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(json.loads(shown.stdout)["key"], "pr-70")
        self.assertIn("pr-70", self.cli("show", "pr-70").stdout)
        self.assertEqual(self.cli("show", "pr-99").returncode, 1)

    def test_a_capacity_park_is_listed_as_automatic(self):
        # REG-3's park waits for a slot, not for a human: the views say so
        self.record("pr-70", node="fix", parked={"reason": "escalated:fix", "wake_on": "capacity"})
        self.record("pr-71", node="claimed",
                    parked={"reason": "adopted-branch", "wake_on": "human"})
        listing = self.cli("list").stdout
        self.assertRegex(listing, r"(?m)^pr-70\s.*escalated:fix \(automatic: capacity\)$")
        self.assertRegex(listing, r"(?m)^pr-71\s.*adopted-branch$")
        self.assertIn("(automatic: capacity)", self.cli("show", "pr-70").stdout)

    def test_an_unreadable_record_is_listed_not_fatal(self):
        self.record("pr-70")
        self.path("work/pr-71").write_text("{not json", encoding="utf-8")
        listing = self.cli("list")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertRegex(listing.stdout, r"(?m)^pr-71\s+unreadable")


if __name__ == "__main__":
    unittest.main()
