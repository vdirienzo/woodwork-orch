"""Tests for bin/report.sh - the daily report (docs/loop-v2.md §7.5; F72's rotation; B6's legacy
tasks).

Isolation. ORCH_DIR is a TemporaryDirectory holding fixture state written through bin/state.py;
the real state is never read. report.sh runs as a byte-for-byte copy in a temp bin/ next to links
to the real bin/state.py and bin/rules.py (the report reads the state with them, and rotates the
history with state.py), and next to STUB tools in place of orch_state.py, work.py and workflow.py:
the stubs log their argv and answer what each test asks, so a section that degrades is tested
without waiting for the owners of those tools. No network, no real crontab.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
BASH = shutil.which("bash") or "/bin/bash"
ISO = "%Y-%m-%dT%H:%M:%SZ"
TOOLS = ("orch_state.py", "work.py", "workflow.py", "task.py")
HEADINGS = ("== summary", "== work items", "== manual and question tasks", "== legacy tasks",
            "== policy problems", "== backoffs", "== items stuck", "== the last 20 decisions")

# A tool that logs its argv, then fails when the test says so, or prints "<NAME> <args>".
STUB = r'''
import json, os, sys
name = os.path.basename(sys.argv[0])
with open(os.environ["REPORT_STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps([name, *sys.argv[1:]]) + "\n")
codes = json.loads(os.environ.get("REPORT_STUB_CODES") or "{}")
rc = codes.get(name + ":" + sys.argv[-1], codes.get(name, 0))
if rc:
    print(name + " broke on purpose", file=sys.stderr)
    sys.exit(rc)
print((name.upper() + " " + " ".join(sys.argv[1:])).strip())
'''


# A state.py that is the real one when imported (the report reads the state with it) and, run as a
# command, refuses every rotation the way the real one refuses nan: exit 2.
STATE_REFUSING_ROTATION = r'''
import os, sys
if __name__ != "__main__":
    import importlib.util
    _spec = importlib.util.spec_from_file_location("state_real", os.environ["STATE_REAL"])
    _real = importlib.util.module_from_spec(_spec)
    sys.modules[__name__] = _real
    _spec.loader.exec_module(_real)
else:
    print("state: rotate-history --max-mb must be a positive number, not 5 (a stricter rule)",
          file=sys.stderr)
    sys.exit(2)
'''


def iso(t: float) -> str:
    return time.strftime(ISO, time.gmtime(t))


class Report(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in ("report.sh", "paths.sh"):
            shutil.copy2(BIN / name, self.bin / name)
        for name in ("state.py", "rules.py"):
            (self.bin / name).symlink_to(BIN / name)
        for name in TOOLS:
            (self.bin / name).write_text(STUB, encoding="utf-8")
        self.log = self.tmp / "tools.jsonl"

        saved = {key: os.environ.get(key) for key in ("ORCH_DIR", "WT_DIR", "LOOP_DIR")}

        def restore() -> None:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore)
        os.environ.pop("LOOP_DIR", None)
        os.environ["ORCH_DIR"] = str(self.orch)
        os.environ["WT_DIR"] = str(self.tmp / "wt")
        if str(BIN) not in sys.path:
            sys.path.insert(0, str(BIN))
        import state  # noqa: PLC0415  the fixtures go through the one writer of the state
        self.state = state
        # A test that writes the orchestrator's real state is worse than no test at all.
        self.assertEqual(Path(state.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")

    # -- helpers ---------------------------------------------------------------------------
    def report(self, *args: str, codes: dict | None = None, **env: str) -> subprocess.CompletedProcess:
        full = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp),
                "ORCH_DIR": str(self.orch), "WT_DIR": str(self.tmp / "wt"),
                "REPORT_STUB_LOG": str(self.log), "REPORT_STUB_CODES": json.dumps(codes or {})}
        full.update(env)
        return subprocess.run([BASH, str(self.bin / "report.sh"), *args], env=full,
                              capture_output=True, text=True, timeout=120)

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    @staticmethod
    def section(stdout: str, heading: str) -> str:
        """The lines of one section: from its heading to the next one."""
        lines = stdout.splitlines()
        at = next(i for i, line in enumerate(lines) if line.startswith(heading))
        end = next((i for i in range(at + 1, len(lines)) if lines[i].startswith("== ")), len(lines))
        return "\n".join(lines[at + 1:end])

    def work(self, key: str, node: str, since: str, **fields) -> None:
        self.state.write(f"work/{key}", {"schema": 1, "key": key, "kind": "pr", "node": node,
                                         "visit": 1, "node_since": since, "parked": None,
                                         "closed": None, **fields}, "test:fixture")

    def graph(self, rest=("claimed", "waiting"), version: int = 2) -> None:
        """A workflow.json where the engine reads it (ORCH_DIR), declaring these rest nodes."""
        nodes = [{"id": node, "kind": "reposo"} for node in rest]
        nodes += [{"id": node, "kind": "script"}
                  for node in ("fix", "gate", "review", "publish", "waiting", "claimed")
                  if node not in rest]
        (self.orch / "workflow.json").write_text(json.dumps({"version": version, "nodos": nodes}),
                                                 encoding="utf-8")

    def stuck_lines(self, proc: subprocess.CompletedProcess) -> list[str]:
        return self.section(proc.stdout, "== items stuck").splitlines()

    def idle_part(self, proc: subprocess.CompletedProcess) -> str:
        lines = self.stuck_lines(proc)
        at = next(i for i, line in enumerate(lines) if "idle beyond CLAIM_IDLE_DAYS" in line)
        return "\n".join(lines[at:])

    def fixture(self) -> None:
        now = time.time()
        self.graph()
        self.state.write("queue", [
            {"id": "man-fix-pr-340-c1418e0-v3", "kind": "manual", "node": "fix",
             "subject": "pr-340", "status": "new", "reason": "MODEL_FIX is not set (D2)",
             "record": "python3 bin/work.py record pr-340 fix --status DONE"},
            {"id": "q-pr-341-gate-v4", "kind": "question", "node": "gate", "subject": "pr-341",
             "status": "new", "reason": "gate failed 3 times",
             "resume": "python3 bin/work.py resume pr-341"},
            {"id": "man-review-pr-339-aaaaaaa-v1", "kind": "manual", "node": "review",
             "subject": "pr-339", "status": "done", "reason": "closed long ago"},
            {"id": "cr-340-1111", "kind": "coderabbit", "pr": 340, "path": "src/lib.rs",
             "line": 12, "status": "new", "stale": True, "legacy": True,
             "created_at": "2026-11-20T10:00:00Z", "source_url": "https://example.invalid/c/1111"},
            {"id": "cr-340-2222", "kind": "coderabbit", "pr": 340, "status": "new"},
            {"id": "cr-341-3333", "kind": "coderabbit", "pr": 341, "status": "dismissed",
             "legacy": True, "note": "does not reproduce"},
            {"id": "cr-340-4444", "kind": "coderabbit", "pr": 340, "path": "src/cut.rs", "line": 7,
             "status": "taken", "taken_by": "humano", "legacy": True, "stale": True},
        ], "test:fixture")
        self.state.write("backoff", {
            "github": {"failures": 3, "until": iso(now + 3600), "last_error": "gh api ... 502"},
            "node:adopt:-": {"failures": 9, "until": None, "escalated": True, "last_error": "boom"},
            "provider:prov/model": {"failures": 1, "until": iso(now - 3600), "last_error": "429"},
        }, "test:fixture")
        self.work("pr-340", "fix", "2020-01-01T00:00:00Z",
                  parked={"reason": "manual:fix", "since": "2020-01-01T00:00:00Z"})
        self.work("pr-341", "waiting", iso(now))
        self.work("pr-342", "fix", "2020-01-01T00:00:00Z",
                  closed={"at": "2020-02-01T00:00:00Z", "outcome": "merged", "by": "close"})
        for n in range(1, 26):
            self.state.append_history("decide", lane="work", node="gate", subject=f"d{n}",
                                      accion="run", why=f"decision {n}")
            self.state.append_history("lease:heartbeat-free-line", n=n)

    # -- the command line --------------------------------------------------------------------
    def test_help_exits_0_and_an_argument_is_a_usage_error(self) -> None:
        proc = self.report("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STUCK_AFTER_H", proc.stdout)
        self.assertEqual(self.report("--bogus").returncode, 2)
        self.assertEqual(self.calls(), [], "a usage error runs nothing")

    # -- the sections ------------------------------------------------------------------------
    def test_every_section_from_fixture_state(self) -> None:
        self.fixture()
        proc = self.report()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = proc.stdout
        places = [out.find(heading) for heading in HEADINGS]
        self.assertTrue(all(at >= 0 for at in places), out)
        self.assertEqual(places, sorted(places), "the sections are out of order")

        self.assertIn("ORCH_STATE.PY", self.section(out, "== summary"))
        self.assertIn("WORK.PY list", self.section(out, "== work items"))

        manual = self.section(out, "== manual and question tasks")
        self.assertIn("man-fix-pr-340-c1418e0-v3", manual)
        self.assertIn("python3 bin/work.py record pr-340 fix --status DONE", manual)
        self.assertIn("q-pr-341-gate-v4", manual)
        self.assertIn("python3 bin/work.py resume pr-341", manual)
        self.assertNotIn("man-review-pr-339", manual, "a closed manual task is not open work")

        legacy = self.section(out, "== legacy tasks")
        self.assertIn("cr-340-1111  new", legacy)
        self.assertIn("src/lib.rs:12", legacy)
        self.assertNotIn("cr-340-2222", legacy, "a task that is not legacy is the loop's")
        self.assertNotIn("cr-341-3333", legacy, "a dismissed legacy task is closed")
        self.assertEqual(self.section(out, "== policy problems").strip(), "none")

        backoffs = self.section(out, "== backoffs")
        self.assertIn("github", backoffs)
        self.assertIn("node:adopt:-", backoffs)
        self.assertIn("work.py resume", backoffs, "an escalated backoff waits for a human")
        self.assertNotIn("provider:prov/model", backoffs, "an expired backoff is over")
        self.assertIn("cooling providers (M7): none", backoffs)

        stuck = self.section(out, "== items stuck")
        self.assertIn("pr-340", stuck)
        self.assertIn("WORKFLOW.PY --explain pr-340", stuck)
        self.assertIn("manual:fix", stuck, "a parked item says why it waits")
        self.assertNotIn("pr-341", stuck, "an item at a rest node is not stuck")
        self.assertIn("resting at a rest node (not stuck): 1 (waiting 1)", stuck)
        self.assertNotIn("pr-342", stuck, "a closed item is not stuck")
        explained = [call for call in self.calls() if call[0] == "workflow.py"]
        self.assertEqual(explained, [["workflow.py", "--explain", "pr-340"]])

        decisions = self.section(out, "== the last 20 decisions").splitlines()
        self.assertEqual(len(decisions), 20, decisions)
        self.assertIn("d6", decisions[0])
        self.assertIn("d25", decisions[-1])
        self.assertTrue(all("decision" in line for line in decisions), "only decide lines")

    def test_an_empty_orch_dir_reports_none_and_exits_0(self) -> None:
        proc = self.report()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for heading in ("== manual and question tasks", "== legacy tasks", "== policy problems",
                        "== backoffs", "== items stuck", "== the last 20 decisions"):
            self.assertEqual(self.section(proc.stdout, heading).splitlines()[0].strip(), "none",
                             heading)
        self.assertIn("resting at a rest node (not stuck): 0", self.section(proc.stdout,
                                                                             "== items stuck"))

    def test_the_report_itself_writes_no_state(self) -> None:
        self.fixture()
        before = {path.relative_to(self.orch): path.read_bytes()
                  for path in self.orch.rglob("*") if path.is_file() and "locks" not in path.parts}
        self.assertEqual(self.report().returncode, 0)
        after = {path.relative_to(self.orch): path.read_bytes()
                 for path in self.orch.rglob("*") if path.is_file() and "locks" not in path.parts}
        self.assertEqual(after, before)

    def test_stuck_after_h_decides_what_is_stuck(self) -> None:
        self.work("pr-350", "gate", iso(time.time() - 2 * 3600))
        self.assertIn("pr-350", self.section(self.report(STUCK_AFTER_H="1").stdout, "== items stuck"))
        self.assertNotIn("pr-350",
                         self.section(self.report(STUCK_AFTER_H="3").stdout, "== items stuck"))

    # -- degrading, section by section --------------------------------------------------------
    def test_a_missing_tool_degrades_only_its_section(self) -> None:
        self.fixture()
        (self.bin / "work.py").unlink()
        proc = self.report()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("unavailable: bin/work.py is not there", self.section(proc.stdout, "== work items"))
        self.assertIn("ORCH_STATE.PY", self.section(proc.stdout, "== summary"))
        self.assertIn("cr-340-1111", self.section(proc.stdout, "== legacy tasks"))

    def test_a_failing_tool_degrades_only_its_section(self) -> None:
        """OP-6: a tool that could not read the state (6) makes the report a 6 too (RULES 8),
        after every section has been printed; only that section says unavailable."""
        self.fixture()
        proc = self.report(codes={"orch_state.py": 6})
        self.assertEqual(proc.returncode, 6, proc.stderr)
        self.assertTrue(all(heading in proc.stdout for heading in HEADINGS), proc.stdout)
        summary = self.section(proc.stdout, "== summary")
        self.assertIn("unavailable", summary)
        self.assertIn("exited 6", summary)
        self.assertIn("broke on purpose", summary)
        self.assertIn("WORK.PY list", self.section(proc.stdout, "== work items"))

    def test_an_explain_that_fails_is_reported_for_that_item_only(self) -> None:
        self.work("pr-340", "fix", "2020-01-01T00:00:00Z")
        self.work("pr-343", "gate", "2020-06-01T00:00:00Z")
        proc = self.report(codes={"workflow.py:pr-340": 1})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stuck = self.section(proc.stdout, "== items stuck")
        self.assertIn("unavailable: bin/workflow.py --explain pr-340 exited 1", stuck)
        self.assertIn("WORKFLOW.PY --explain pr-343", stuck)

    def test_an_unreadable_state_is_6_and_the_rest_is_still_reported(self) -> None:
        self.fixture()
        # Corruption cannot be written through state.py, which writes JSON: the fixture is raw.
        (self.orch / "state" / "queue.json").write_text("[{not json", encoding="utf-8")
        proc = self.report()
        self.assertEqual(proc.returncode, 6, proc.stdout)
        for heading in ("== manual and question tasks", "== legacy tasks"):
            self.assertIn("unavailable: state/queue.json cannot be read",
                          self.section(proc.stdout, heading))
        self.assertIn("github", self.section(proc.stdout, "== backoffs"))
        self.assertEqual(len(self.section(proc.stdout, "== the last 20 decisions").splitlines()), 20)

    def test_a_corrupt_work_record_is_6_and_the_other_items_are_still_listed(self) -> None:
        self.work("pr-340", "fix", "2020-01-01T00:00:00Z")
        (self.orch / "state" / "work" / "pr-344.json").write_text("{not json", encoding="utf-8")
        proc = self.report()
        self.assertEqual(proc.returncode, 6, proc.stdout)
        stuck = self.section(proc.stdout, "== items stuck")
        self.assertIn("pr-344", stuck)
        self.assertIn("unreadable", stuck)
        self.assertIn("WORKFLOW.PY --explain pr-340", stuck)

    # -- v2.1: the legacy tasks through task.py, the policy problems, the cooling providers ---
    def test_legacy_tasks_and_policy_problems_are_shown(self) -> None:
        """B6 through the real task.py, B7 from the environment the report runs in, M7 from
        state/backoff.json: what only a human can fix is on the page."""
        (self.bin / "task.py").unlink()
        (self.bin / "task.py").symlink_to(BIN / "task.py")
        self.fixture()
        now = time.time()
        self.state.write("backoff", {
            "provider:prov/model": {"failures": 3, "until": iso(now + 600), "last_error": "429"},
            "provider:prov/other": {"failures": 1, "until": iso(now + 600), "last_error": "429"},
        }, "test:fixture")
        proc = self.report(SLOTS="two", E2E_GATE="before_publish")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        legacy = self.section(proc.stdout, "== legacy tasks")
        self.assertIn("cr-340-1111", legacy)
        self.assertNotIn("cr-340-2222", legacy, "a task that is not legacy is the loop's")
        self.assertNotIn("cr-341-3333", legacy, "OP-11: a dismissed legacy task is closed")
        problems = self.section(proc.stdout, "== policy problems")
        self.assertIn("SLOTS='two' is not a number", problems)
        self.assertIn("E2E_GATE='before_publish' is not one of", problems)
        backoffs = self.section(proc.stdout, "== backoffs")
        cooling = next(line for line in backoffs.splitlines() if "cooling providers" in line)
        self.assertIn("provider:prov/model", cooling)
        self.assertNotIn("provider:prov/other", cooling,
                         "one failure is a backoff, not a cooling provider (PROVIDER_MANUAL_AFTER)")
        self.assertIn("provider:prov/other", backoffs, "it is still a backoff in force")

    def test_without_rules_py_the_policy_and_the_cooling_are_unavailable(self) -> None:
        self.fixture()
        (self.bin / "rules.py").unlink()
        proc = self.report()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("unavailable: bin/rules.py cannot be loaded",
                      self.section(proc.stdout, "== policy problems"))
        self.assertIn("cooling providers (M7): unavailable",
                      self.section(proc.stdout, "== backoffs"))
        self.assertIn("github", self.section(proc.stdout, "== backoffs"))

    def test_a_legacy_task_a_human_took_is_still_listed_with_its_status(self) -> None:
        """NR-16: "still open" is new AND taken: a legacy finding a human took stays on the page,
        with its status and who took it, until it is done or dismissed."""
        self.fixture()
        proc = self.report()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        legacy = self.section(proc.stdout, "== legacy tasks")
        self.assertIn("cr-340-1111  new", legacy)
        self.assertIn("cr-340-4444  taken by humano", legacy)
        self.assertIn("src/cut.rs:7", legacy)
        self.assertNotIn("cr-341-3333", legacy)

    # -- rest nodes: an item that rests is not stuck (the coordinator's decision) --------------
    def test_a_resting_item_is_counted_not_listed(self) -> None:
        """An item at a rest node (kind reposo) waits by design: one count line, no explanation."""
        self.graph()
        self.work("pr-360", "waiting", iso(time.time() - 2 * 86400))
        self.work("pr-361", "claimed", iso(time.time() - 3 * 86400))
        proc = self.report()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stuck = self.section(proc.stdout, "== items stuck")
        self.assertEqual(stuck.splitlines()[0].strip(), "none")
        self.assertIn("resting at a rest node (not stuck): 2 (claimed 1, waiting 1)", stuck)
        self.assertIn("idle beyond CLAIM_IDLE_DAYS (contracts §8): none", stuck)
        self.assertNotIn("pr-360", stuck)
        self.assertNotIn("pr-361", stuck)
        self.assertEqual([call for call in self.calls() if call[0] == "workflow.py"], [])

    def test_a_resting_item_idle_beyond_claim_idle_days_is_listed_apart(self) -> None:
        self.graph()
        self.work("pr-362", "waiting", iso(time.time() - 20 * 86400))
        self.work("pr-340", "fix", "2020-01-01T00:00:00Z")
        lines = self.stuck_lines(self.report())
        at = next(i for i, line in enumerate(lines)
                  if line.strip().startswith("idle beyond CLAIM_IDLE_DAYS (contracts §8)"))
        self.assertTrue(any("pr-340" in line for line in lines[:at]), "the stuck item comes first")
        self.assertFalse(any("pr-362" in line for line in lines[:at]))
        after = "\n".join(lines[at + 1:])
        self.assertIn("pr-362", after)
        self.assertIn("WORKFLOW.PY --explain pr-362", after)
        self.assertIn("resting at a rest node (not stuck): 1 (waiting 1)", "\n".join(lines))

    def test_claim_idle_days_decides_what_is_idle(self) -> None:
        self.graph()
        self.work("pr-363", "waiting", iso(time.time() - 2 * 86400))
        self.assertIn("pr-363", self.idle_part(self.report(CLAIM_IDLE_DAYS="1")))
        self.assertNotIn("pr-363", self.idle_part(self.report(CLAIM_IDLE_DAYS="3")))

    def test_without_a_graph_in_orch_dir_the_repos_own_gives_the_rest_nodes(self) -> None:
        """NR-17: the engine reads $ORCH_DIR/workflow.json, else the repo's own next to bin/
        (workflow.graph_path); the report reads the same one before it falls back."""
        nodes = [{"id": "claimed", "kind": "reposo"}, {"id": "waiting", "kind": "reposo"},
                 {"id": "gate", "kind": "script"}]
        (self.tmp / "workflow.json").write_text(json.dumps({"version": 2, "nodos": nodes}),
                                                encoding="utf-8")  # the layout's repo is self.tmp
        self.work("issue-380", "claimed", iso(time.time() - 2 * 86400))
        stuck = self.section(self.report().stdout, "== items stuck")
        self.assertNotIn("issue-380", stuck, "claimed rests in the graph the engine uses")
        self.assertIn("resting at a rest node (not stuck): 1 (claimed 1)", stuck)
        self.assertNotIn("rest nodes parked, waiting", stuck, "no fallback")
        self.graph(rest=("review",))  # ORCH_DIR's own graph wins over the repo's, as for the engine
        self.assertIn("issue-380", self.section(self.report().stdout, "== items stuck"))

    def test_the_rest_nodes_are_the_ones_the_graph_declares(self) -> None:
        self.graph(rest=("review",))
        self.work("pr-364", "review", iso(time.time() - 2 * 86400))
        self.work("pr-365", "waiting", iso(time.time() - 2 * 86400))
        stuck = self.section(self.report().stdout, "== items stuck")
        self.assertIn("pr-365", stuck, "waiting is not a rest node of this graph")
        self.assertNotIn("pr-364", stuck)
        self.assertIn("resting at a rest node (not stuck): 1 (review 1)", stuck)

    def test_without_a_usable_graph_waiting_and_parked_are_the_rest_nodes(self) -> None:
        """No workflow.json, a v1 one (no kind reposo) or a corrupt one: the rest nodes are
        waiting and parked, the line says why, and the exit stays 0 (the graph is not the state)."""
        for key, node in (("pr-366", "waiting"), ("pr-367", "parked"), ("pr-368", "claimed")):
            self.work(key, node, iso(time.time() - 2 * 86400))
        for setup in (lambda: None, lambda: self.graph(rest=(), version=1),
                      lambda: (self.orch / "workflow.json").write_text("{not json")):
            setup()
            proc = self.report()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            stuck = self.section(proc.stdout, "== items stuck")
            self.assertIn("pr-368", stuck, "claimed is not a rest node without the graph")
            self.assertNotIn("pr-366", stuck)
            self.assertNotIn("pr-367", stuck)
            self.assertIn("resting at a rest node (not stuck): 2 (parked 1, waiting 1)", stuck)
            self.assertIn("rest nodes parked, waiting", stuck)

    # -- QA round 1 -----------------------------------------------------------------------------
    def test_a_malformed_backoff_entry_is_unreadable_not_a_crash(self) -> None:
        """OP-12: one entry the rules cannot read (failures "3 (429)") is unreadable state (6);
        the other entries and every other section are still reported."""
        self.fixture()
        self.state.write("backoff", {
            "provider:prov/m": {"failures": "3 (429)", "until": iso(time.time() + 600)},
            "github": {"failures": 2, "until": iso(time.time() + 600), "last_error": "502"},
        }, "test:fixture")
        proc = self.report()
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertTrue(all(heading in proc.stdout for heading in HEADINGS), proc.stdout)
        backoffs = self.section(proc.stdout, "== backoffs")
        self.assertIn("github", backoffs)
        self.assertIn("provider:prov/m", backoffs)
        self.assertIn("unreadable", backoffs)

    def test_the_report_ignores_the_current_directory(self) -> None:
        """OP-16: the inline python3 runs isolated (-I): a json.py where the human stands is not
        imported in place of the standard library's."""
        self.fixture()
        cwd = self.tmp / "cwd"
        cwd.mkdir()
        (cwd / "json.py").write_text('raise SystemExit("json.py of the current directory")\n',
                                     encoding="utf-8")
        full = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.tmp),
                "ORCH_DIR": str(self.orch), "REPORT_STUB_LOG": str(self.log)}
        proc = subprocess.run([BASH, str(self.bin / "report.sh")], env=full, cwd=str(cwd),
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("== the last 20 decisions", proc.stdout)

    def test_a_rotation_state_py_refuses_is_a_configuration_error(self) -> None:
        """v2.2: state.py rotate-history refuses a limit with exit 2 (OP-17); should its rule
        ever be stricter than the report's own check, that is a configuration error to fix, not a
        rotation and not an unreadable state."""
        self.fixture()
        (self.bin / "state.py").unlink()
        (self.bin / "state.py").write_text(STATE_REFUSING_ROTATION, encoding="utf-8")
        proc = self.report(STATE_REAL=str(BIN / "state.py"), HISTORY_ROTATE_MB="5")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rotation = self.section(proc.stdout, "== history rotation")
        self.assertIn("configuration error", rotation)
        self.assertIn("exited 2", rotation)
        self.assertNotIn("rotated", rotation)
        self.assertIn("== the last 20 decisions", proc.stdout, "the rest of the report is there")

    # -- F72: the optional rotation ----------------------------------------------------------
    def test_rotation_only_when_configured(self) -> None:
        self.fixture()
        history = self.orch / "history.jsonl"
        proc = self.report()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("== history rotation", proc.stdout)
        self.assertTrue(history.exists())
        self.assertEqual(list((self.orch / "logs").glob("history-*.jsonl"))
                         if (self.orch / "logs").exists() else [], [])

        proc = self.report(HISTORY_ROTATE_MB="0.000001")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("rotated to logs/history-", self.section(proc.stdout, "== history rotation"))
        rotated = list((self.orch / "logs").glob("history-*.jsonl"))
        self.assertEqual(len(rotated), 1)
        self.assertIn('"decide"', rotated[0].read_text(encoding="utf-8"))
        self.assertEqual(len(self.section(proc.stdout, "== the last 20 decisions").splitlines()), 20,
                         "the decisions are read before the history is rotated")

    def test_an_invalid_rotation_limit_is_skipped_with_a_note(self) -> None:
        """OP-17: HISTORY_ROTATE_MB must be a finite number > 0; anything else would rotate on
        every report (nan, a negative) or never mean anything: skipped, and said so."""
        self.fixture()
        history = self.orch / "history.jsonl"
        before = history.read_bytes()
        for value in ("nan", "-1", "0", "inf", "many"):
            with self.subTest(value=value):
                proc = self.report(HISTORY_ROTATE_MB=value)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                rotation = self.section(proc.stdout, "== history rotation")
                self.assertIn("skipped", rotation)
                self.assertIn("configuration error", rotation, "v2.2: said as what it is")
                self.assertIn(repr(value), rotation)
                self.assertNotIn("rotated", rotation)
                self.assertEqual(history.read_bytes(), before, "the history was rotated")
        self.assertFalse((self.orch / "logs").exists() and list((self.orch / "logs").glob("history-*")))


if __name__ == "__main__":
    unittest.main()
