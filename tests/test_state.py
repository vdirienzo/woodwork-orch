"""Tests for bin/state.py - the one writer of the state (docs/contracts.md §5, §7).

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
        for name in st.CONCEPTS:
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
        self.assertEqual(merged["schema"], 1)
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
        self.assertNotEqual(proc.returncode, 0)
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


if __name__ == "__main__":
    unittest.main()
