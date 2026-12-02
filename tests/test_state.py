"""Tests for bin/state.py - the one writer of the state (docs/contracts.md §5, §7; docs/loop-v2.md §2).

Every test runs in its own TemporaryDirectory and points ORCH_DIR at it: the real state of this
machine is never read and never written. Nothing here touches the network.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE_PY = ROOT / "bin" / "state.py"

sys.path.insert(0, str(ROOT / "bin"))
import state as st  # noqa: E402  the module under test, imported the way orch_state.py does


class Base(unittest.TestCase):
    """One throwaway ORCH_DIR per test, and a guard that it really is the one we use."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self._saved = {k: os.environ.get(k) for k in ("ORCH_DIR", "WT_DIR", "LOOP_DIR")}
        for key in self._saved:
            os.environ.pop(key, None)
        os.environ["ORCH_DIR"] = str(self.orch)
        os.environ["WT_DIR"] = str(self.tmp / "wt")
        self.addCleanup(self._restore)

        # A test that writes the orchestrator's real state is worse than no test at all.
        self.assertEqual(Path(st.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- helpers ---------------------------------------------------------------------------
    def cli(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["ORCH_DIR"] = str(self.orch)
        return subprocess.run([sys.executable, str(STATE_PY), *args], input=stdin,
                              capture_output=True, text=True, env=env, timeout=60)

    def concept(self, name: str) -> Path:
        return self.orch / "state" / f"{name}.json"

    def merged(self) -> dict:
        return json.loads((self.orch / "state.json").read_text(encoding="utf-8"))

    def history_lines(self) -> list[str]:
        return (self.orch / "history.jsonl").read_text(encoding="utf-8").splitlines()


class TestWrite(Base):
    def test_init_creates_the_tree_and_is_idempotent(self) -> None:
        self.assertEqual(self.cli("init").returncode, 0)
        for name in ("state", "locks", "gates", "targets", "logs"):
            self.assertTrue((self.orch / name).is_dir(), name)
        for name in st.INIT_CONCEPTS:  # v2: CONCEPTS grew; init still creates the v1 five
            self.assertTrue(self.concept(name).exists(), name)
        before = (self.orch / "state.json").read_text(encoding="utf-8")
        self.assertEqual(self.cli("init").returncode, 0)
        issues = json.loads(self.concept("issues").read_text(encoding="utf-8"))
        self.assertEqual(issues, {}, "init must not wipe what is there")
        self.assertEqual(json.loads((self.orch / "state.json").read_text(encoding="utf-8"))["issues"],
                         {})
        self.assertNotEqual(before, "")

    def test_merge_rebuilds_state_json_after_every_write(self) -> None:
        st.write("issues", {"299": {"number": 299, "state": "open"}})
        self.assertEqual(self.merged()["issues"]["299"]["state"], "open")
        st.write("prs", {"377": {"number": 377, "ours": True}})
        merged = self.merged()
        self.assertEqual(merged["prs"]["377"]["ours"], True)
        self.assertEqual(merged["issues"]["299"]["state"], "open", "the old concept must survive")
        self.assertEqual(merged["schema"], 2)  # v2 artifact (docs/loop-v2.md §1.6)
        self.assertIn("rebuilt_at", merged)

    def test_a_slot_is_merged_under_its_number(self) -> None:
        st.write("slots/1", {"n": 1, "state": "working", "issue": 299})
        self.assertEqual(self.merged()["slots"]["1"]["issue"], 299)

    def test_an_unreadable_slot_is_reported_not_dropped(self) -> None:
        (self.orch / "state" / "slots").mkdir(parents=True, exist_ok=True)
        (self.orch / "state" / "slots" / "2.json").write_text("{not json", encoding="utf-8")
        merged = st.merge()
        self.assertEqual(merged["slots"]["2"], {"state": "unreadable"})

    def test_history_gets_one_line_per_write(self) -> None:
        st.write("issues", {"1": {"number": 1}}, "set:issues")
        st.write("prs", {"2": {"number": 2}}, "set:prs")
        st.write("queue", [], "set:queue")
        lines = self.history_lines()
        self.assertEqual(len(lines), 3)
        records = [json.loads(line) for line in lines]
        self.assertEqual([r["action"] for r in records], ["set:issues", "set:prs", "set:queue"])
        for rec in records:
            self.assertRegex(rec["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(self.cli("history", "2").stdout.count("\n"), 2)

    def test_an_unknown_concept_is_refused(self) -> None:
        st.write("issues", {"1": {"number": 1}})
        with self.assertRaises(SystemExit):
            st.write("bogus", {})
        self.assertFalse((self.orch / "state" / "bogus.json").exists())
        proc = self.cli("set", "bogus", "-", stdin="{}")
        self.assertEqual(proc.returncode, 2, "an unknown name is a usage error (N2), v1 exited 1")
        self.assertIn("not a concept", proc.stderr + proc.stdout)
        self.assertFalse(self.merged().get("bogus"))

    def test_the_artifact_never_carries_the_snapshot(self) -> None:
        body = "x" * 5000
        st.write("snapshot", {"schema": 1, "fetched_at": "2026-12-01T12:00:00Z",
                              "issues": [{"number": 1, "body": body}]})
        merged = self.merged()
        self.assertNotIn("snapshot", merged, "the snapshot is a cache, not our decisions")
        self.assertIsNone(merged.get("snapshot"))
        self.assertEqual(merged["snapshot_at"], "2026-12-01T12:00:00Z")
        raw = (self.orch / "state.json").read_text(encoding="utf-8")
        self.assertNotIn("xxxxxxxxxx", raw, "300 KB of comment bodies must not reach the artifact")
        self.assertLess(len(raw), 2000)


class TestAtomicity(Base):
    def test_the_replace_is_a_rename_not_a_rewrite(self) -> None:
        """A reader holding the old file keeps reading the old bytes: os.replace, not truncate."""
        st.write("issues", {"299": {"number": 299, "state": "open"}})
        handle = open(self.concept("issues"), encoding="utf-8")
        self.addCleanup(handle.close)
        old = handle.read()
        st.write("issues", {"299": {"number": 299, "state": "merged"}})
        self.assertIn("merged", self.concept("issues").read_text(encoding="utf-8"))
        handle.seek(0)
        self.assertEqual(handle.read(), old, "the write truncated the file in place")

    def test_no_temp_file_is_left_behind(self) -> None:
        st.write("issues", {"1": {"number": 1}})
        st.write("prs", {"2": {"number": 2}})
        leftovers = [p.name for p in (self.orch / "state").iterdir() if ".tmp" in p.name]
        self.assertEqual(leftovers, [])
        self.assertEqual([p.name for p in self.orch.iterdir() if ".tmp" in p.name], [])

    def test_a_reader_never_sees_half_a_file(self) -> None:
        """The property the contract asks for, measured on a real concurrent reader."""
        st.write("issues", {"299": {"number": 299, "pad": "a" * 40000}})
        stop = threading.Event()
        errors: list[str] = []
        seen: list[str] = []

        def reader() -> None:
            while not stop.is_set():
                try:
                    value = json.loads(self.concept("issues").read_text(encoding="utf-8"))
                except Exception as exc:  # noqa: BLE001 - any failure is the finding
                    errors.append(repr(exc))
                    return
                pad = value["299"].get("pad")
                if not isinstance(pad, str) or len(pad) != 40000:
                    errors.append(f"half a file: {value!r}"[:120])
                    return
                seen.append(pad[:1])

        thread = threading.Thread(target=reader)
        thread.start()
        try:
            for i in range(40):
                st.write("issues", {"299": {"number": 299, "pad": "abcdefghij"[i % 10] * 40000}})
        finally:
            stop.set()
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertGreater(len(seen), 0)

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_a_failed_write_leaves_the_old_value_and_the_artifact(self) -> None:
        st.write("issues", {"299": {"number": 299, "state": "open"}})
        before = self.merged()
        os.chmod(self.orch / "state", 0o500)
        self.addCleanup(os.chmod, self.orch / "state", 0o700)
        proc = self.cli("set", "issues", "-", stdin='{"1": {"number": 1}}')
        self.assertEqual(proc.returncode, 6, "the contract's exit code for a state that cannot be "
                                             "written is 6, not 1")
        self.assertIn("cannot write", proc.stderr)
        os.chmod(self.orch / "state", 0o700)
        self.assertEqual(json.loads(self.concept("issues").read_text(encoding="utf-8"))["299"]["state"],
                         "open")
        self.assertEqual(self.merged()["issues"], before["issues"])


class TestCli(Base):
    def test_set_from_a_file_and_from_stdin_then_show_json(self) -> None:
        src = self.tmp / "issues.json"
        src.write_text(json.dumps({"299": {"number": 299, "title": "Edit and Apply"}}),
                       encoding="utf-8")
        self.assertEqual(self.cli("set", "issues", str(src)).returncode, 0)
        self.assertEqual(self.cli("set", "queue", "-", stdin='[{"id": "q1"}]').returncode, 0)
        out = self.cli("show", "--json", "issues")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["299"]["title"], "Edit and Apply")
        every = json.loads(self.cli("show", "--json").stdout)
        self.assertEqual(every["queue"][0]["id"], "q1")

    def test_usage_errors_exit_2_and_a_bad_json_exits_1(self) -> None:
        self.assertEqual(self.cli().returncode, 2)
        self.assertEqual(self.cli("show", "--json", "nosuch").returncode, 0)  # null, honest
        self.assertEqual(self.cli("set", "issues").returncode, 2)
        self.assertEqual(self.cli("set", "issues", "-", stdin="{oops").returncode, 1)

    def test_merge_and_show_text(self) -> None:
        st.write("policy", {"SLOTS": 1})
        self.assertEqual(self.cli("merge").returncode, 0)
        text = self.cli("show").stdout
        self.assertIn("slots", text)
        self.assertIn("issues", text)

    def test_a_corrupt_concept_is_exit_6_not_a_traceback(self) -> None:
        # orch_state.py answers 6 for an unreadable state; state.py must not answer 1.
        self.assertEqual(self.cli("init").returncode, 0)
        self.concept("issues").write_text("{not json", encoding="utf-8")
        r = self.cli("show")
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn("cannot read", r.stderr)
        self.assertNotIn("Traceback", r.stderr)



# ------------------------------------------------------------------------------- v2 (loop-v2 §2)

BIN = str(ROOT / "bin")


class TestNames(Base):
    def test_the_names_state_py_accepts(self) -> None:
        good = ("issues", "snapshot", "marks", "selection", "attempts", "backoff", "budget",
                "slots/1", "slots/12", "work/pr-340", "work/issue-299", "work/branch-fix-1",
                "results/L20261201T183012-pr-340-fix-7f3a", "results/M20261201T183012-pr-1-fix-00ab",
                "archive/slots-v1/7", "archive/results/L1", "archive/slots-v1/7-1a2b3c4d")
        bad = ("bogus", "", "slots/0", "slots/01", "slots/x", "slots/12345", "work/", "work/PR-1",
               "work/pr-1-", "work/../x", "results/a/b", "results/../x", "archive/x",
               "archive/../x/y", "../issues", "/etc/passwd", "issues/x", "Issues")
        for name in good:
            self.assertTrue(st.valid_name(name), name)
        for name in bad:
            self.assertFalse(st.valid_name(name), name)

    def test_a_path_traversal_is_a_usage_error_and_writes_nothing(self) -> None:
        for name in ("work/../../escape", "results/../escape", "../escape", "archive/a/../../escape"):
            with self.assertRaises(SystemExit) as e:
                st.write(name, {"x": 1})
            self.assertEqual(e.exception.code, 2, name)
        self.assertEqual(sorted(p.name for p in self.tmp.rglob("escape*")), [])
        self.assertFalse((self.orch / "history.jsonl").exists())


class TestErrors(Base):
    def test_an_unreadable_read_is_6(self) -> None:
        """N2: v1 raised SystemExit(<message>), i.e. exit 1; could-not-read is 6 (contracts §4)."""
        st.write("issues", {})
        self.concept("issues").write_text("{nope", encoding="utf-8")
        with self.assertRaises(SystemExit) as e:
            st.read("issues")
        self.assertEqual(e.exception.code, 6)
        self.assertIsInstance(e.exception, st.StateError)
        self.assertIn("cannot read", str(e.exception))

    def test_a_missing_name_reads_as_its_default(self) -> None:
        self.assertEqual(st.read("queue", []), [])
        self.assertIsNone(st.read("work/pr-1"))
        self.assertFalse((self.orch / "state").exists(), "a read creates nothing")

    def _unreadable_dir(self, sub: str) -> Path:
        d = self.orch / "state" / sub
        d.mkdir(parents=True, exist_ok=True)
        (d / "1.json").write_text("{}", encoding="utf-8")
        d.chmod(0)
        self.addCleanup(d.chmod, 0o755)
        return d

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads mode-000 dirs")
    def test_an_unreadable_directory_is_6_for_every_reader(self) -> None:
        """Ops' finding: list_names let PermissionError escape (a traceback, exit 1). Every reader
        turns an OSError into StateError (exit 6, contracts §4)."""
        st.write("issues", {})
        self._unreadable_dir("slots")
        for call in (lambda: st.list_names("slots/"),
                     lambda: st.read_many(prefixes=["slots/"]),
                     lambda: st.merge()):
            with self.assertRaises(st.StateError) as e:
                call()
            self.assertEqual(e.exception.code, 6)
        self._unreadable_dir("work")
        with self.assertRaises(st.StateError):
            st.version("work:issues")
        with self.assertRaises(st.StateError):
            with st.transaction("t") as tx:
                tx.names("work/")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads mode-000 files")
    def test_an_unreadable_snapshot_does_not_stop_the_merge(self) -> None:
        st.write("issues", {})
        snap = self.orch / "state" / "snapshot.json"
        snap.write_text('{"fetched_at": "2026-12-01T18:00:00Z"}', encoding="utf-8")
        snap.chmod(0)
        self.addCleanup(snap.chmod, 0o644)
        self.assertEqual(st.merge()["snapshot_at"], "unreadable")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads mode-000 dirs")
    def test_the_cli_names_of_an_unreadable_directory_is_6_without_a_traceback(self) -> None:
        self._unreadable_dir("slots")
        r = self.cli("names", "slots/")
        self.assertEqual(r.returncode, 6, r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class TestCorruptConcept(Base):
    """FD-1: one hand-edited concept file must not wedge commits, the journal or the readers."""

    def corrupt_policy(self) -> None:
        st.init()
        self.concept("policy").write_text('{"SLOTS": 1,}\n', encoding="utf-8")

    def test_a_corrupt_concept_never_wedges_a_commit(self) -> None:
        self.corrupt_policy()
        with st.transaction("pair") as tx:          # neither op reads or writes policy
            tx.write("work/pr-1", {"key": "pr-1"})
            tx.write("slots/2", {"schema": 2, "n": 2, "state": "free"})
        self.assertEqual(st.read("work/pr-1"), {"key": "pr-1"})
        self.assertFalse((self.orch / "state" / ".journal.json").exists(), "no journal left")
        actions = [json.loads(x)["action"] for x in self.history_lines()]
        self.assertEqual(actions[-2:], ["pair:work/pr-1", "pair:slots/2"])
        self.assertEqual(self.merged()["policy"]["unreadable"], True)
        self.assertIn("work", self.merged())
        st.write("slots/1", {"schema": 2, "n": 1, "state": "free"}, quiet=True)   # a heartbeat
        self.assertEqual(st.read("slots/1")["state"], "free")

    def test_a_transaction_that_reads_the_corrupt_concept_applies_nothing(self) -> None:
        self.corrupt_policy()
        with self.assertRaises(st.StateError):
            with st.transaction("t") as tx:
                tx.write("work/pr-1", {"key": "pr-1"})
                tx.read("policy")
        self.assertIsNone(st.read("work/pr-1"))

    def test_a_replay_with_a_corrupt_concept_finishes_and_readers_go_on(self) -> None:
        st.init()
        code = ("import os, sys; sys.path.insert(0, %r)\nimport state\n"
                "state._unlink_journal = lambda: os._exit(9)\n"
                "with state.transaction('pair') as tx:\n"
                "    tx.write('issues', {'1': {}})\n"
                "    tx.write('prs', {'2': {}})\n") % BIN
        r = subprocess.run([sys.executable, "-c", code], env=dict(os.environ, ORCH_DIR=str(self.orch)),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 9, r.stderr)
        self.assertTrue((self.orch / "state" / ".journal.json").exists())
        self.concept("policy").write_text('{"SLOTS": 1,}\n', encoding="utf-8")
        cut = st.read_many(["issues", "prs"])           # the reader replays the journal
        self.assertEqual(cut["prs"][0], {"2": {}})
        self.assertFalse((self.orch / "state" / ".journal.json").exists())
        self.assertEqual(st.read_many(["queue"])["queue"][0], [], "the next reader is not blocked")

    def test_the_explicit_merge_still_refuses_a_corrupt_concept(self) -> None:
        """orch_state.py relies on merge() exiting 6 rather than serving a half artifact."""
        self.corrupt_policy()
        with self.assertRaises(st.StateError) as e:
            st.merge()
        self.assertEqual(e.exception.code, 6)


class TestUpdate(Base):
    def test_update_writes_the_new_value_once(self) -> None:
        st.write("queue", [{"id": "a", "status": "new"}])
        before = len(self.history_lines())
        got = st.update("queue", lambda q: [dict(t, status="done") for t in q], "task:done", id="a")
        self.assertEqual(got, [{"id": "a", "status": "done"}])
        self.assertEqual(json.loads(self.concept("queue").read_text())[0]["status"], "done")
        lines = self.history_lines()
        self.assertEqual(len(lines), before + 1)
        self.assertEqual(json.loads(lines[-1])["action"], "task:done")
        self.assertEqual(json.loads(lines[-1])["id"], "a")

    def test_an_unchanged_value_writes_nothing(self) -> None:
        st.write("queue", [{"id": "a"}])
        state_json = (self.orch / "state.json").read_bytes()
        lines = self.history_lines()
        self.assertEqual(st.update("queue", lambda q: q, "noop"), [{"id": "a"}])
        self.assertEqual(st.update("queue", lambda q: st.UNCHANGED, "noop"), [{"id": "a"}])
        self.assertEqual(st.update("queue", lambda q: [{"id": "a"}], "noop"), [{"id": "a"}])
        self.assertEqual((self.orch / "state.json").read_bytes(), state_json)
        self.assertEqual(self.history_lines(), lines)

    def test_a_missing_name_starts_from_the_default_and_fn_gets_a_copy(self) -> None:
        seen = []

        def fn(value):
            seen.append(value)
            value["n"] = 1
            return value
        default = {}
        self.assertEqual(st.update("attempts", fn, "count", default=default), {"n": 1})
        self.assertEqual(default, {}, "the caller's default must not be mutated")
        self.assertEqual(st.read("attempts"), {"n": 1})
        self.assertIsNone(st.update("budget", lambda v: v, "noop"))
        self.assertFalse(self.concept("budget").exists(), "a no-op on a missing name creates nothing")

    def test_concurrent_updates_from_processes_lose_nothing(self) -> None:
        """F34: read-modify-write under one lock; v1 read outside the lock and lost updates."""
        code = ("import sys; sys.path.insert(0, %r)\nimport state\n"
                "for _ in range(25):\n"
                "    state.update('attempts', lambda a: {**a, 'n': a.get('n', 0) + 1}, 'count',"
                " default={}, quiet=True)\n") % BIN
        env = dict(os.environ, ORCH_DIR=str(self.orch))
        procs = [subprocess.Popen([sys.executable, "-c", code], env=env) for _ in range(4)]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=120), 0)
        self.assertEqual(st.read("attempts")["n"], 100)


class TestTransaction(Base):
    def test_the_writes_land_together_with_one_history_line_each(self) -> None:
        with st.transaction("adopt", run=1) as tx:
            tx.write("issues", {"1": {"number": 1}})
            tx.write("prs", {"2": {"number": 2}}, "adopt:prs", prs=1)
            self.assertFalse(self.concept("issues").exists(), "nothing lands before the commit")
        self.assertEqual(st.read("issues"), {"1": {"number": 1}})
        self.assertEqual(self.merged()["prs"], {"2": {"number": 2}})
        records = [json.loads(x) for x in self.history_lines()]
        self.assertEqual([r["action"] for r in records], ["adopt:issues", "adopt:prs"])
        self.assertEqual(records[0]["run"], 1)
        self.assertEqual(records[1]["prs"], 1)
        self.assertFalse((self.orch / "state" / ".journal.json").exists())

    def test_an_exception_applies_nothing(self) -> None:
        st.write("issues", {"old": {}})
        lines = self.history_lines()
        with self.assertRaises(RuntimeError):
            with st.transaction("boom") as tx:
                tx.write("issues", {"new": {}})
                tx.write("prs", {"new": {}})
                raise RuntimeError("stop")
        self.assertEqual(st.read("issues"), {"old": {}})
        self.assertFalse(self.concept("prs").exists())
        self.assertEqual(self.history_lines(), lines)

    def test_read_your_writes_names_and_a_nested_write_joins(self) -> None:
        st.write("work/pr-1", {"key": "pr-1"})
        with st.transaction("t") as tx:
            tx.write("work/pr-2", {"key": "pr-2"})
            self.assertEqual(tx.read("work/pr-2"), {"key": "pr-2"})
            self.assertEqual(tx.names("work/"), ["work/pr-1", "work/pr-2"])
            st.write("work/pr-3", {"key": "pr-3"})      # module-level write inside: joins the tx
            st.update("work/pr-1", lambda w: dict(w, node="waiting"), "t:node")
            self.assertFalse((self.orch / "state" / "work" / "pr-3.json").exists())
            self.assertEqual(tx.read("work/pr-1")["node"], "waiting")
            got = tx.read("work/pr-2")
            got["mutated"] = True
            self.assertNotIn("mutated", tx.read("work/pr-2"), "a read returns a copy")
        self.assertEqual(st.read("work/pr-3"), {"key": "pr-3"})
        self.assertEqual(st.read("work/pr-1")["node"], "waiting")
        self.assertEqual(st.list_names("work/"), ["work/pr-1", "work/pr-2", "work/pr-3"])

    def test_an_empty_transaction_writes_nothing_but_its_explicit_lines(self) -> None:
        with st.transaction("idle") as tx:
            tx.read("issues")
        self.assertFalse((self.orch / "state.json").exists())
        self.assertFalse((self.orch / "history.jsonl").exists())
        with st.transaction("decide") as tx:
            tx.history("decide", node=None, why="nothing eligible")
        self.assertEqual(json.loads(self.history_lines()[0])["action"], "decide")
        self.assertFalse((self.orch / "state.json").exists(), "a line alone rebuilds nothing")

    def test_names_sort_slots_by_number(self) -> None:
        for n in (10, 2, 1):
            st.write(f"slots/{n}", {"schema": 2, "n": n, "state": "free", "last": None})
        self.assertEqual(st.list_names("slots/"), ["slots/1", "slots/2", "slots/10"])

    def test_delete_is_for_slots_only_and_never_for_a_held_lease(self) -> None:
        st.write("slots/3", {"schema": 2, "n": 3, "state": "free", "last": None})
        self.assertTrue(st.delete("slots/3"))
        self.assertFalse((self.orch / "state" / "slots" / "3.json").exists())
        self.assertFalse(st.delete("slots/3"))
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "L1"})
        with self.assertRaises(SystemExit) as e:
            st.delete("slots/1")
        self.assertEqual(e.exception.code, 2)
        self.assertTrue((self.orch / "state" / "slots" / "1.json").exists())
        st.write("work/pr-1", {"key": "pr-1"})
        with self.assertRaises(SystemExit):
            st.delete("work/pr-1")
        self.assertTrue((self.orch / "state" / "work" / "pr-1.json").exists())

    def test_archive_moves_the_bytes_and_never_overwrites_another_archive(self) -> None:
        results = self.orch / "state" / "results"
        results.mkdir(parents=True)
        (results / "L1.json").write_text('{"consumed_at": "t",  "odd spacing": 1}\n', encoding="utf-8")
        raw = (results / "L1.json").read_bytes()
        self.assertEqual(st.archive("results/L1", "results"), "archive/results/L1")
        self.assertFalse((results / "L1.json").exists())
        self.assertEqual((self.orch / "state" / "archive" / "results" / "L1.json").read_bytes(), raw,
                         "the bytes are moved, not rewritten")
        (results / "L1.json").write_text('{"another": 2}\n', encoding="utf-8")
        second = st.archive("results/L1", "results")
        self.assertRegex(second, r"^archive/results/L1-[0-9a-f]{8}$")
        self.assertEqual(json.loads((self.orch / "state" / f"{second}.json").read_text()), {"another": 2})
        self.assertEqual((self.orch / "state" / "archive" / "results" / "L1.json").read_bytes(), raw)
        self.assertNotIn("archive", self.merged())
        actions = [json.loads(x)["action"] for x in self.history_lines()]
        self.assertEqual(actions.count("archive:results/L1"), 2)

    def test_a_corrupt_file_can_be_read_raw_and_archived(self) -> None:
        slots = self.orch / "state" / "slots"
        slots.mkdir(parents=True)
        (slots / "4.json").write_text("{not json", encoding="utf-8")
        with st.transaction("migrate") as tx:
            self.assertEqual(tx.read("slots/4", raw=True), "{not json")
            self.assertEqual(tx.archive("slots/4", "slots-v1"), "archive/slots-v1/4")
        self.assertEqual((self.orch / "state" / "archive" / "slots-v1" / "4.json").read_text(),
                         "{not json")
        self.assertFalse((slots / "4.json").exists())

    def test_a_bounded_wait_for_the_lock_gives_up_with_6(self) -> None:
        """QA-I-41: a process frozen inside a transaction keeps locks/state.lock. A transaction
        opened with lock_wait_s gives up after that wait (StateError, exit 6), applies nothing,
        and never blocks forever."""
        st.write("issues", {})
        ready = self.tmp / "holder.ready"
        code = ("import fcntl, os, sys, time\n"
                "fh = open(%r, 'a+'); fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
                "open(%r, 'w').close(); time.sleep(30)\n") % (
            str(self.orch / "locks" / "state.lock"), str(ready))
        holder = subprocess.Popen([sys.executable, "-c", code])
        self.addCleanup(holder.wait, 30)
        self.addCleanup(holder.kill)
        deadline = time.time() + 10
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.02)
        t0 = time.monotonic()
        with self.assertRaises(st.StateError) as e:
            with st.transaction("t", lock_wait_s=0.5) as tx:
                tx.write("prs", {"1": {}})
        self.assertEqual(e.exception.code, 6)
        self.assertLess(time.monotonic() - t0, 5, "it gave up instead of blocking")
        self.assertIn("state lock", str(e.exception))
        holder.kill()
        holder.wait(30)
        self.assertIsNone(st.read("prs"), "nothing was applied")

    def test_a_nested_transaction_is_a_savepoint(self) -> None:
        """FD-3: an inner block that raises takes its own writes and lines with it; the outer
        transaction, which caught the exception, commits only what it wrote itself."""
        with st.transaction("outer") as tx:
            tx.write("issues", {"1": {}})
            with self.assertRaises(RuntimeError):
                with st.transaction("inner") as inner:
                    self.assertIs(inner, tx, "a nested transaction joins the outer one")
                    inner.write("prs", {"2": {}})
                    inner.history("inner:line")
                    raise RuntimeError("boom")
            self.assertIsNone(tx.read("prs"), "the inner write is gone at once")
            tx.write("queue", [])
        self.assertEqual(st.read("issues"), {"1": {}})
        self.assertEqual(st.read("queue"), [])
        self.assertIsNone(st.read("prs"))
        actions = [json.loads(x)["action"] for x in self.history_lines()]
        self.assertEqual(actions, ["outer:issues", "outer:queue"])

    def test_a_helper_that_writes_into_the_callers_transaction_is_undone_by_a_savepoint(self) -> None:
        """FD-3: work.close_item-like helpers write into the tx they are given and may raise after
        a write. The caller that catches wraps the call in a nested transaction (a savepoint)."""
        def helper(tx):
            tx.write("work/pr-1", {"key": "pr-1", "closed": {"outcome": "abandoned"}})
            raise ValueError("the queue is not a list")
        with st.transaction("caller") as tx:
            try:
                with st.transaction() as sp:
                    helper(sp)
            except ValueError:
                pass
        self.assertIsNone(st.read("work/pr-1"), "the half close was rolled back")

    def _crash(self, patch: str) -> None:
        code = ("import os, sys; sys.path.insert(0, %r)\nimport state\n%s\n"
                "with state.transaction('pair') as tx:\n"
                "    tx.write('issues', {'1': {}})\n"
                "    tx.write('prs', {'2': {}})\n") % (BIN, patch)
        r = subprocess.run([sys.executable, "-c", code], env=dict(os.environ, ORCH_DIR=str(self.orch)),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 9, r.stderr)

    def test_a_transaction_killed_after_its_first_write_is_replayed_by_the_next_lock_holder(self) -> None:
        self._crash("real = state._apply_op\ndone = []\n"
                    "def crash(op):\n    real(op)\n    done.append(op)\n"
                    "    if len(done) == 1: os._exit(9)\nstate._apply_op = crash")
        self.assertTrue((self.orch / "state" / ".journal.json").exists())
        self.assertEqual(json.loads(self.concept("issues").read_text()), {"1": {}})
        self.assertFalse(self.concept("prs").exists(), "the crash left a prefix on disk")
        cut = st.read_many(["issues", "prs"])                    # the next lock holder replays
        self.assertEqual(cut["prs"][0], {"2": {}})
        self.assertFalse((self.orch / "state" / ".journal.json").exists())
        actions = [json.loads(x)["action"] for x in self.history_lines()]
        self.assertEqual(actions, ["pair:issues", "pair:prs"])
        self.assertEqual(self.merged()["prs"], {"2": {}})

    def _crash_migration(self, patch: str) -> None:
        """§1.7's migration shape: archive slots/1 (a v1 file), then write a free lease there."""
        slots = self.orch / "state" / "slots"
        slots.mkdir(parents=True, exist_ok=True)
        (slots / "1.json").write_text('{"branch": "fix/259-runner-pitch", "v1": true}\n',
                                      encoding="utf-8")
        code = ("import os, sys; sys.path.insert(0, %r)\nimport state\n%s\n"
                "with state.transaction('migrate') as tx:\n"
                "    tx.archive('slots/1', 'slots-v1')\n"
                "    tx.write('slots/1', {'schema': 2, 'n': 1, 'state': 'free', 'last': None})\n"
                ) % (BIN, patch)
        r = subprocess.run([sys.executable, "-c", code],
                           env=dict(os.environ, ORCH_DIR=str(self.orch)),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 9, r.stderr)

    def test_a_replayed_archive_never_moves_a_later_write_over_the_archived_bytes(self) -> None:
        """Observers' finding: archive(slots/n) then write(slots/n), killed after both ops and
        before the journal is removed. The replay must not move the new free lease over
        archive/slots-v1/<n>: the v1 bytes stay intact, and slots/n is the free lease."""
        self._crash_migration("state._unlink_journal = lambda: os._exit(9)")
        self.assertTrue((self.orch / "state" / ".journal.json").exists())
        st.read_many(["queue"])                                   # the next lock holder replays
        self.assertFalse((self.orch / "state" / ".journal.json").exists())
        archived = self.orch / "state" / "archive" / "slots-v1" / "1.json"
        self.assertEqual(json.loads(archived.read_text(encoding="utf-8")),
                         {"branch": "fix/259-runner-pitch", "v1": True})
        self.assertEqual(st.read("slots/1")["state"], "free")

    def test_a_replay_after_the_move_alone_finishes_the_write(self) -> None:
        self._crash_migration("real = state._apply_op\ndone = []\n"
                              "def crash(op):\n    real(op)\n    done.append(op)\n"
                              "    if len(done) == 1: os._exit(9)\nstate._apply_op = crash")
        st.read_many(["queue"])
        archived = self.orch / "state" / "archive" / "slots-v1" / "1.json"
        self.assertEqual(json.loads(archived.read_text(encoding="utf-8"))["v1"], True)
        self.assertEqual(st.read("slots/1")["state"], "free")

    def test_a_transaction_killed_before_removing_its_journal_logs_each_line_once(self) -> None:
        self._crash("state._unlink_journal = lambda: os._exit(9)")
        self.assertTrue((self.orch / "state" / ".journal.json").exists())
        st.write("queue", [], "set:queue")
        actions = [json.loads(x)["action"] for x in self.history_lines()]
        self.assertEqual(actions, ["pair:issues", "pair:prs", "set:queue"])
        self.assertFalse((self.orch / "state" / ".journal.json").exists())


class TestMerge(Base):
    def test_merge_takes_the_lock(self) -> None:
        """N3: a reader's merge must not rebuild state.json under a writer's feet."""
        st.write("issues", {})
        held = self.tmp / "held"
        code = ("import fcntl, os, time, sys\n"
                "fh = open(%r, 'a+'); fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
                "open(%r, 'w').write('x'); time.sleep(1.5)\n") % (
            str(self.orch / "locks" / "state.lock"), str(held))
        holder = subprocess.Popen([sys.executable, "-c", code])
        self.addCleanup(holder.wait, 30)
        deadline = time.time() + 10
        while not held.exists() and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(held.exists())
        t0 = time.monotonic()
        st.merge()
        self.assertGreater(time.monotonic() - t0, 0.8, "merge did not wait for the lock")

    def test_the_v2_artifact(self) -> None:
        st.write("marks", {"adopt": {"snapshot": "fetched:x", "at": "t"}})
        st.write("work/pr-340", {"key": "pr-340", "node": "waiting"})
        st.write("results/L1", {"lease": "L1", "consumed_at": None})
        st.write("slots/1", {"schema": 2, "n": 1, "state": "free", "last": None})
        st.archive("results/L1", "results")
        st.write("results/L2", {"lease": "L2", "consumed_at": None})
        (self.orch / "state" / "work" / "broken.json").write_text("{x", encoding="utf-8")
        merged = st.merge()
        self.assertEqual(merged["schema"], 2)
        self.assertEqual(merged["marks"]["adopt"]["snapshot"], "fetched:x")
        self.assertEqual(merged["work"]["pr-340"]["node"], "waiting")
        self.assertEqual(merged["work"]["broken"], {"unreadable": True})
        self.assertEqual(sorted(merged["results"]), ["L2"])
        self.assertEqual(merged["slots"]["1"]["state"], "free")
        self.assertNotIn("archive", merged)

    def test_a_reader_merge_creates_nothing_inside_state(self) -> None:
        (self.orch / "state").mkdir()
        st.merge()
        self.assertEqual(list((self.orch / "state").iterdir()), [])
        self.assertEqual(self.merged()["schema"], 2)


class TestDurability(Base):
    def test_the_directory_is_fsynced(self) -> None:
        """N4: os.replace is durable only once the directory entry is on disk."""
        import stat as stat_mod
        from unittest import mock
        dirs = []
        real = os.fsync

        def spy(fd):
            if stat_mod.S_ISDIR(os.fstat(fd).st_mode):
                dirs.append(fd)
            return real(fd)
        with mock.patch("os.fsync", side_effect=spy):
            st.write("issues", {"1": {}})
        self.assertTrue(dirs, "no directory was fsynced")


class TestVersions(Base):
    def test_the_version_of_every_kind_of_input(self) -> None:
        import hashlib
        self.assertEqual(st.version("issues"), "absent")
        st.write("issues", {"1": {}})
        raw = self.concept("issues").read_bytes()
        self.assertEqual(st.version("issues"), "sha256:" + hashlib.sha256(raw).hexdigest())
        st.write("snapshot", {"schema": 1, "fetched_at": "2026-12-01T18:10:01Z"})
        snap = self.concept("snapshot").read_bytes()
        self.assertEqual(st.version("snapshot"), "fetched:2026-12-01T18:10:01Z+"
                         + hashlib.sha256(snap).hexdigest()[:16])
        self.assertEqual(st.version("deps"), "absent")
        (self.orch / "deps.json").write_text('{"blocked_by": {}}', encoding="utf-8")
        self.assertEqual(st.version("deps"),
                         "sha256:" + hashlib.sha256(b'{"blocked_by": {}}').hexdigest())
        with self.assertRaises(SystemExit) as e:
            st.version("nonsense")
        self.assertEqual(e.exception.code, 2)

    def test_a_snapshot_read_again_within_its_second_is_a_new_version(self) -> None:
        """QA-I-60: fetched_at has a one-second resolution, so two reads within one second had
        one version and the second read's findings waited for the next snapshot. The version is
        content-based: the same fetched_at with other bytes is another version; the same bytes
        are the same version."""
        st.write("snapshot", {"fetched_at": "2026-12-01T18:10:01Z", "pr_comments": {}})
        first = st.version("snapshot")
        st.write("snapshot", {"fetched_at": "2026-12-01T18:10:01Z",
                              "pr_comments": {"340": [{"id": 1}]}})
        second = st.version("snapshot")
        self.assertNotEqual(first, second)
        self.assertTrue(second.startswith("fetched:2026-12-01T18:10:01Z+"), "still readable")
        st.write("snapshot", {"fetched_at": "2026-12-01T18:10:01Z",
                              "pr_comments": {"340": [{"id": 1}]}})
        self.assertEqual(st.version("snapshot"), second, "equal bytes, equal version")
        raw = self.concept("snapshot").read_bytes()
        self.assertEqual(st.version_of("snapshot", raw), second)
        self.assertEqual(st.read_many(["snapshot"])["snapshot"][1], second, "the engine's cut agrees")

    def test_work_issues_counts_the_open_items_only(self) -> None:
        empty = st.version("work:issues")
        st.write("work/pr-340", {"key": "pr-340", "issue": 334, "issues": [334], "closed": None})
        one = st.version("work:issues")
        self.assertNotEqual(one, empty)
        st.write("work/issue-359", {"key": "issue-359", "issue": 359, "closed": {"outcome": "merged"}})
        self.assertEqual(st.version("work:issues"), one, "a closed item holds no issue")
        st.write("work/pr-340", {"key": "pr-340", "issue": 334, "issues": [334], "node": "fix",
                                 "closed": None})
        self.assertEqual(st.version("work:issues"), one, "only the held issues matter")

    def test_a_malformed_issues_field_never_crashes_the_version(self) -> None:
        """NR-6: one work record whose `issues` is not a list crashed every lane (TypeError in the
        work:issues version). The malformed field is skipped; its `issue` still counts."""
        st.write("work/pr-1", {"key": "pr-1", "issue": 7, "issues": 5, "closed": None})
        st.write("work/pr-2", {"key": "pr-2", "issue": 8, "issues": {"x": 1}, "closed": None})
        healthy = st.version_of("work:issues", value=[{"issue": 7}, {"issue": 8}])
        self.assertEqual(st.version("work:issues"), healthy)
        self.assertEqual(st.version_of("work:issues", value={"a": {"issues": "334"}}),
                         st.version_of("work:issues", value=[]))

    def test_inputs_follow_the_watermarks_table_and_version_of_agrees(self) -> None:
        self.assertEqual(st.WATERMARKS["triage"], ("snapshot",))
        st.write("snapshot", {"fetched_at": "2026-12-01T18:10:01Z"})
        self.assertEqual(st.inputs("triage"), {"snapshot": st.version("snapshot")})
        self.assertTrue(st.version("snapshot").startswith("fetched:2026-12-01T18:10:01Z+"))
        self.assertEqual(set(st.inputs("select")), set(st.WATERMARKS["select"]))
        raw = self.concept("snapshot").read_bytes()
        self.assertEqual(st.version_of("snapshot", raw), st.version("snapshot"))
        self.assertEqual(st.version_of("issues", None), "absent")
        with self.assertRaises(SystemExit):
            st.inputs("nobody")


class TestMark(Base):
    def test_mark_records_the_consumed_inputs_even_when_nothing_changed(self) -> None:
        """F11/F12: the watermark is written on every successful run, not only on a change."""
        st.write("snapshot", {"fetched_at": "2026-12-01T18:10:01Z"})
        seen = st.inputs("triage")
        st.mark("triage", **seen)
        st.mark("triage", **seen)
        marks = st.read("marks")
        self.assertEqual(marks["triage"]["snapshot"], st.version("snapshot"))
        self.assertRegex(marks["triage"]["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        actions = [json.loads(x)["action"] for x in self.history_lines()]
        self.assertEqual(actions.count("mark:triage"), 2)

    def test_the_marks_of_other_nodes_survive(self) -> None:
        st.mark("adopt", snapshot="fetched:a", deps="absent")
        st.mark("triage", snapshot="fetched:b")
        marks = st.read("marks")
        self.assertEqual(marks["adopt"]["snapshot"], "fetched:a")
        self.assertEqual(marks["triage"]["snapshot"], "fetched:b")


class TestReadMany(Base):
    def test_one_cut_with_versions_and_prefixes(self) -> None:
        st.write("issues", {"1": {}})
        st.write("work/pr-1", {"key": "pr-1"})
        st.write("work/pr-2", {"key": "pr-2"})
        cut = st.read_many(["issues", "queue"], prefixes=["work/"])
        self.assertEqual(cut["issues"], ({"1": {}}, st.version("issues")))
        self.assertEqual(cut["queue"], (None, "absent"))
        self.assertEqual(cut["work/pr-1"][0], {"key": "pr-1"})
        self.assertEqual(sorted(k for k in cut if k.startswith("work/")), ["work/pr-1", "work/pr-2"])

    def test_an_unreadable_file_is_a_corrupt_marker_not_an_exception(self) -> None:
        st.write("work/pr-1", {"key": "pr-1"})
        (self.orch / "state" / "work" / "pr-1.json").write_text("{bad", encoding="utf-8")
        value, version = st.read_many([], prefixes=["work/"])["work/pr-1"]
        self.assertIsInstance(value, st.Corrupt)
        self.assertIn("work/pr-1", value.error)
        self.assertTrue(version.startswith("sha256:"))


class TestQuietAndRotate(Base):
    def test_a_quiet_write_logs_nothing(self) -> None:
        st.write("slots/1", {"schema": 2, "n": 1, "state": "free", "last": None}, quiet=True)
        self.assertFalse((self.orch / "history.jsonl").exists())
        self.assertEqual(self.merged()["slots"]["1"]["state"], "free")

    def test_rotate_history(self) -> None:
        """F72: rotation is an optional, documented step, done under the lock."""
        for i in range(20):
            st.write("queue", [i], "set:queue")
        self.assertIsNone(st.rotate_history(10.0))
        self.assertEqual(len(self.history_lines()), 20)
        moved = st.rotate_history(0.0001)
        self.assertIsNotNone(moved)
        self.assertFalse((self.orch / "history.jsonl").exists())
        self.assertEqual(len((self.orch / moved).read_text().splitlines()), 20)
        st.write("queue", [], "set:queue")
        self.assertEqual(len(self.history_lines()), 1)
        r = self.cli("rotate-history", "--max-mb", "0.00001")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cli("rotate-history").returncode, 2)


class TestCliV2(Base):
    def test_version_and_names(self) -> None:
        st.write("work/pr-2", {"key": "pr-2"})
        st.write("work/pr-1", {"key": "pr-1"})
        r = self.cli("names", "work/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.split(), ["work/pr-1", "work/pr-2"])
        r = self.cli("version", "work:issues")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip().startswith("sha256:"))
        self.assertEqual(self.cli("version").returncode, 2)
        self.assertEqual(self.cli("version", "bogus").returncode, 2)

    def test_set_and_show_a_work_record(self) -> None:
        r = self.cli("set", "work/pr-340", "-", stdin='{"key": "pr-340", "node": "waiting"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        shown = json.loads(self.cli("show", "--json", "work").stdout)
        self.assertEqual(shown["pr-340"]["node"], "waiting")


class TestRotateArguments(Base):
    def test_rotate_history_rejects_nan_inf_and_sizes_that_are_not_positive(self) -> None:
        """OP-17: --max-mb nan (or -1) rotated history.jsonl on every report."""
        st.write("queue", [], "set:queue")
        for bad in ("nan", "inf", "-inf", "0", "-1"):
            r = self.cli("rotate-history", "--max-mb", bad)
            self.assertEqual(r.returncode, 2, (bad, r.stdout, r.stderr))
        self.assertTrue((self.orch / "history.jsonl").exists(), "nothing was rotated")
        with self.assertRaises(st.StateUsage):
            st.rotate_history(float("nan"))
        self.assertEqual(self.cli("rotate-history", "--max-mb", "1").returncode, 0)


class TestEdges(Base):
    def test_append_history_is_one_line_under_the_lock(self) -> None:
        st.append_history("decide", lane="work", node=None)
        rec = json.loads(self.history_lines()[-1])
        self.assertEqual((rec["action"], rec["lane"], rec["node"]), ("decide", "work", None))

    def test_a_closed_transaction_cannot_be_used(self) -> None:
        with st.transaction("t") as tx:
            pass
        with self.assertRaises(RuntimeError):
            tx.write("issues", {})

    def test_a_system_exit_inside_a_transaction_applies_nothing(self) -> None:
        with self.assertRaises(SystemExit):
            with st.transaction("t") as tx:
                tx.write("issues", {"1": {}})
                raise SystemExit(6)
        self.assertFalse(self.concept("issues").exists())

    def test_the_archive_is_written_by_archive_only(self) -> None:
        with self.assertRaises(SystemExit) as e:
            st.write("archive/results/L1", {"x": 1})
        self.assertEqual(e.exception.code, 2)
        with self.assertRaises(SystemExit):
            st.archive("work/pr-1", "results")
        with self.assertRaises(SystemExit):
            st.archive("results/nothing-here", "results")

    def test_a_snapshot_without_fetched_at_is_versioned_by_its_bytes(self) -> None:
        st.write("snapshot", {"schema": 1})
        self.assertTrue(st.version("snapshot").startswith("sha256:"))
        self.assertIsNone(self.merged().get("snapshot_at"))

    def test_bad_cli_names_and_prefixes_are_usage(self) -> None:
        self.assertEqual(self.cli("names", "bogus/").returncode, 2)
        self.assertEqual(self.cli("names").returncode, 2)
        self.assertEqual(self.cli("history", "abc").returncode, 2)
        self.assertEqual(self.cli("set", "work/../x", "-", stdin="{}").returncode, 2)


# ------------------------------------------------------------------------------- spec v2.1


class TestLockGuard(Base):
    """M15: nothing runs a subprocess, the network or a sleep while holding the state lock."""

    def test_a_subprocess_a_sleep_and_a_connect_under_the_lock_are_refused(self) -> None:
        import socket
        self.assertFalse(st.lock_held())
        with st.transaction("t") as tx:
            self.assertTrue(st.lock_held())
            with self.assertRaises(RuntimeError) as e:
                subprocess.run(["true"])
            self.assertIn("state lock", str(e.exception))
            with self.assertRaises(RuntimeError):
                time.sleep(0)
            with self.assertRaises(RuntimeError):
                socket.socket().connect(("127.0.0.1", 9))
            tx.write("issues", {"1": {}})
        self.assertFalse(st.lock_held())
        self.assertEqual(subprocess.run(["true"]).returncode, 0)
        time.sleep(0)
        self.assertEqual(st.read("issues"), {"1": {}}, "the guard does not abort the commit")

    def test_the_sleep_guard_for_pythons_without_the_audit_event(self) -> None:
        """FD-7: time.sleep raises its audit event only from Python 3.11; before it, state.py
        wraps time.sleep with the same guard (D5: Python >= 3.9)."""
        calls = []
        guarded = st._sleep_guarded(calls.append)
        guarded(0)
        with st.transaction("t"):
            with self.assertRaises(RuntimeError):
                guarded(0)
        self.assertEqual(calls, [0], "the refused sleep did not run")
        if sys.version_info < (3, 11):
            self.assertTrue(getattr(time.sleep, "_woodwork_guarded", False))

    def test_another_thread_is_free_while_one_holds_the_lock(self) -> None:
        results = []
        started = threading.Event()
        release = threading.Event()

        def holder():
            with st.transaction("t"):
                started.set()
                release.wait(10)
        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(started.wait(10))
        try:
            results.append(subprocess.run(["true"]).returncode)
        finally:
            release.set()
            thread.join(10)
        self.assertEqual(results, [0])

    def test_the_guard_can_be_switched_off_for_an_emergency(self) -> None:
        os.environ["ORCH_LOCK_GUARD"] = "0"
        self.addCleanup(os.environ.pop, "ORCH_LOCK_GUARD", None)
        with st.transaction("t"):
            self.assertEqual(subprocess.run(["true"]).returncode, 0)


class TestReadThrough(Base):
    def test_a_module_read_inside_a_transaction_sees_its_writes_and_read_many_sees_the_disk(self) -> None:
        """Minor 28: helpers called inside a transaction must not read stale data unknowingly."""
        st.write("issues", {"old": {}})
        with st.transaction("t") as tx:
            tx.write("issues", {"new": {}})
            self.assertEqual(st.read("issues"), {"new": {}})
            self.assertEqual(st.read_many(["issues"])["issues"][0], {"old": {}})
            self.assertEqual(st.version("issues"), st.version_of("issues",
                                                                 self.concept("issues").read_bytes()))
        self.assertEqual(st.read("issues"), {"new": {}})


class TestResultsWriteOnce(Base):
    def test_a_result_is_write_once_except_consumed_at_and_refused(self) -> None:
        """Minor 29: a late lease-lost write can never overwrite a DONE result."""
        st.write("results/L1", {"lease": "L1", "status": "DONE", "consumed_at": None})
        st.write("results/L1", {"lease": "L1", "status": "DONE", "consumed_at": "2026-12-01T19:00:00Z"})
        st.update("results/L1", lambda r: {**r, "refused": "no progress"}, "runner:refuse")
        with self.assertRaises(SystemExit) as e:
            st.write("results/L1", {"lease": "L1", "status": None, "error_kind": "lease-lost",
                                    "consumed_at": None})
        self.assertEqual(e.exception.code, 2)
        self.assertEqual(st.read("results/L1")["status"], "DONE")
        with self.assertRaises(SystemExit):
            with st.transaction("t") as tx:
                tx.write("results/L2", {"status": "DONE"})
                tx.write("results/L2", {"status": "BLOCKED"})
        self.assertIsNone(st.read("results/L2"))

if __name__ == "__main__":
    unittest.main()
