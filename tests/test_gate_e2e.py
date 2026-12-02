#!/usr/bin/env python3
"""Tests for the heavy gate (bin/gate_e2e.py): docs/loop-v2.md §7.1 (F44, F37 for the e2e, M13,
and the M11 branch check of the fast gate).

Never the real build: each test makes a synthetic git repo on fix/334-cutlist-scope whose committed
`build.py` is a stub. The stub logs its argv and the env it was given to a file OUTSIDE the worktree
and does what STUB_MODE says (pass, fail, a missing tool, rc 127, rewrite a tracked file, leave an
untracked file, write the ignored dist/, commit, or hang with a grandchild). ORCH_DIR is a temp dir
holding the item's work record; the heavy token is ORCH_DIR/rules.HEAVY_LOCK. The script runs as a
subprocess, so state.py's lock guard (M15) is live in it.
"""
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
GATE_E2E = HERE.parent / "bin" / "gate_e2e.py"
sys.path.insert(0, str(HERE.parent / "bin"))
import rules  # noqa: E402
BRANCH = "fix/334-cutlist-scope"
ISO = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"

STUB = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path

log = os.environ.get("STUB_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(),
                             "CARGO_TARGET_DIR": os.environ.get("CARGO_TARGET_DIR"),
                             "WOODWORK_TEST_JOBS": os.environ.get("WOODWORK_TEST_JOBS")}) + "\n")
mode = os.environ.get("STUB_MODE", "pass")
if mode == "pass":
    print("build: 431 tests, PASS")
    sys.exit(0)
if mode == "fail":
    for i in range(40):
        print(f"line {i}")
    sys.exit(1)
if mode == "tool":
    print("running the e2e cases", flush=True)
    print("/bin/sh: 1: solidcraft-cli: not found", file=sys.stderr)
    sys.exit(1)
if mode == "rc127":
    sys.exit(127)
if mode == "rewrite":
    Path("examples/kitchen.sc").write_text("the default moved\n", encoding="utf-8")
    print("PASS")
    sys.exit(0)
if mode == "leftover":
    Path("leftover.txt").write_text("x\n", encoding="utf-8")
    print("PASS")
    sys.exit(0)
if mode == "ignored":
    Path("dist").mkdir(exist_ok=True)
    Path("dist/plugin.json").write_text("{}\n", encoding="utf-8")
    print("PASS")
    sys.exit(0)
if mode == "commit":
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "a second writer"], check=True)
    sys.exit(0)
if mode == "sigkill":
    os.kill(os.getpid(), 9)
if mode == "cargo-sigkill":
    print("process didn't exit successfully: `t/deps/woodwork` (signal: 9, SIGKILL: kill)")
    sys.exit(101)
if mode == "hang":
    child = subprocess.Popen(["sleep", "30"])
    Path(os.environ["STUB_PIDFILE"]).write_text(str(child.pid), encoding="utf-8")
    time.sleep(30)
sys.exit(3)
'''


class World:
    def __init__(self, root: Path, *, record=True):
        self.root = Path(root)
        self.orch = self.root / "orch"
        self.orch.mkdir()
        (self.root / "home").mkdir()
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root / "home"),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "ORCH_DIR": str(self.orch), "STUB_LOG": str(self.root / "stub.log"),
            "STUB_PIDFILE": str(self.root / "stub.pid"), "LC_ALL": "C", "TZ": "UTC",
        }
        self.wt = self.root / "wt"
        self.wt.mkdir()
        self.git("init", "-q", "-b", "develop")
        self.write({"build.py": STUB, ".gitignore": "dist/\n",
                    "examples/kitchen.sc": "the default\n", "src/lib.rs": "pub fn lib() {}\n"})
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "the base")
        self.git("checkout", "-q", "-b", BRANCH)
        self.write({"src/cutlist.rs": "pub fn boards() {}\n"})
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Cut list: ours only (#334)")
        self.sha = self.git("rev-parse", "HEAD")
        self.tree = self.git("rev-parse", "HEAD^{tree}")
        if record:
            self.write_item()

    def git(self, *args) -> str:
        p = subprocess.run(["git", *args], cwd=str(self.wt), env=self.env, capture_output=True,
                           text=True, timeout=60)
        if p.returncode:
            raise AssertionError(f"git {' '.join(args)}: {p.stderr}")
        return p.stdout.strip()

    def write(self, files):
        for rel, text in files.items():
            path = self.wt / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def write_item(self, key="pr-340", **fields):
        rec = {"schema": 1, "key": key, "kind": "pr", "pr": 340, "branch": BRANCH,
               "worktree": str(self.wt), "verdicts": {"fast": {"sha": self.sha, "tree": self.tree,
                                                               "verdict": "green"}},
               "closed": None}
        rec.update(fields)
        path = self.orch / "state" / "work" / f"{key}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def read_item(self, key="pr-340"):
        path = self.orch / "state" / "work" / f"{key}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def run(self, *args, mode="pass", env=None, item="pr-340"):
        argv = [sys.executable, str(GATE_E2E), "--worktree", str(self.wt)]
        if item:
            argv += ["--item", item]
        p = subprocess.run([*argv, *map(str, args)], cwd=str(self.root), capture_output=True,
                           text=True, timeout=120,
                           env=dict(self.env, STUB_MODE=mode, **(env or {})))
        return p.returncode, p.stdout, p.stderr

    def stub_calls(self):
        log = self.root / "stub.log"
        if not log.exists():
            return []
        return [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l]

    def verdict_file(self, sha=None):
        path = self.orch / "gates" / "pr-340" / (sha or self.sha) / "e2e.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


class E2ETest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ww-e2e-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.w = World(self.tmp)

    def code(self, result, expected):
        rc, out, err = result
        self.assertEqual(rc, expected, f"exit {rc}\nstdout: {out}\nstderr: {err}")
        return json.loads(out) if out.strip().startswith("{") else None

    def e2e(self):
        return self.w.read_item()["verdicts"].get("e2e")


class Token(E2ETest):
    def test_the_heavy_token_is_exclusive(self):
        """F44: one heavy build at a time, a human by hand included."""
        lock = self.w.orch / rules.HEAVY_LOCK
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc, out, err = self.w.run()
        self.assertEqual(rc, 6, err)
        self.assertIn("another heavy build", err)
        self.assertEqual(self.w.stub_calls(), [], "the build never started")
        self.assertIsNone(self.e2e(), "nothing was measured, so nothing is recorded")
        self.assertIsNone(self.w.verdict_file())

    def test_the_token_is_free_again_after_a_build(self):
        self.code(self.w.run(), 0)
        with open(self.w.orch / rules.HEAVY_LOCK, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


    def test_the_heavy_token_is_rules_heavy_lock(self):
        """v2.2: the lock path has one definition, rules.HEAVY_LOCK, read where it is used (a
        copy in gate_e2e.py would be a second rule, and the runner reads rules)."""
        import gate_e2e
        saved = rules.HEAVY_LOCK
        rules.HEAVY_LOCK = "locks/heavy-elsewhere"
        try:
            fd = gate_e2e.heavy_token(self.w.orch)
            self.assertIsNotNone(fd)
            os.close(fd)
        finally:
            rules.HEAVY_LOCK = saved
        self.assertTrue((self.w.orch / "locks" / "heavy-elsewhere").exists())
        self.assertFalse((self.w.orch / "locks" / "heavy-build").exists())


class Build(E2ETest):
    def test_a_passing_build_is_green_and_recorded_per_tree(self):
        res = self.code(self.w.run("--expect-sha", self.w.sha), 0)
        e2e = self.e2e()
        self.assertRegex(e2e.pop("at"), ISO)
        self.assertIsInstance(e2e.pop("duration_s"), int)
        self.assertEqual(e2e, {"sha": self.w.sha, "tree": self.w.tree, "verdict": "green",
                               "file": f"gates/pr-340/{self.w.sha}/e2e.json",
                               "summary": "build: 431 tests, PASS", "dirty_after": [],
                               "reason": None})
        self.assertEqual(self.w.verdict_file()["verdict"], "green")
        self.assertEqual(res["verdict"], "green")
        self.assertEqual(self.w.read_item()["verdicts"]["fast"]["verdict"], "green",
                         "the fast verdict is untouched")
        (call,) = self.w.stub_calls()
        self.assertEqual((call["argv"], call["cwd"]), ([], str(self.w.wt)))

    def test_a_failing_build_is_red_with_the_last_25_lines(self):
        res = self.code(self.w.run(mode="fail"), 1)
        self.assertEqual(res["excerpt"], [f"line {i}" for i in range(15, 40)])
        self.assertEqual(self.e2e()["verdict"], "red")

    def test_a_missing_tool_is_unknown(self):
        res = self.code(self.w.run(mode="tool"), 6)
        self.assertIn("solidcraft-cli", res["reason"])
        self.assertEqual(self.e2e()["verdict"], "unknown")

    def test_a_build_killed_by_a_signal_is_unknown(self):
        """PG-3 for the e2e: killed (rc < 0), or cargo reporting a SIGKILLed test binary."""
        for mode in ("sigkill", "cargo-sigkill"):
            with self.subTest(mode=mode):
                res = self.code(self.w.run(mode=mode), 6)
                self.assertIn("killed by a signal", res["reason"])

    def test_a_build_that_cannot_run_is_unknown(self):
        self.code(self.w.run(mode="rc127"), 6)

    def test_a_timeout_kills_the_whole_build_and_is_unknown(self):
        start = time.monotonic()
        res = self.code(self.w.run("--timeout", "0.5", mode="hang", env={"REAP_GRACE_S": "1"}), 6)
        self.assertLess(time.monotonic() - start, 20)
        self.assertIn("timed out", res["reason"])
        pid = int((self.tmp / "stub.pid").read_text())
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.05)
        self.assertFalse(_alive(pid), "the build's own children are gone too (its group)")

    def test_the_build_gets_the_target_dir_and_the_jobs(self):
        self.code(self.w.run("--target-dir", "targets/lane-heavy",
                             env={"E2E_TEST_JOBS": "3"}), 0)
        (call,) = self.w.stub_calls()
        self.assertEqual(call["CARGO_TARGET_DIR"], str((self.tmp / "targets" / "lane-heavy")
                                                       .resolve()))
        self.assertEqual(call["WOODWORK_TEST_JOBS"], "3")
        self.code(self.w.run("--jobs", "5"), 0)
        self.assertEqual(self.w.stub_calls()[-1]["WOODWORK_TEST_JOBS"], "5")

    def test_the_filter_names_the_build(self):
        self.code(self.w.run("--filter", "cutlist"), 0)
        self.assertEqual(self.w.stub_calls()[0]["argv"], ["cutlist"])


class Dirty(E2ETest):
    def test_a_dirty_tree_before_the_build_is_unknown(self):
        """M13: untracked files count; nothing runs on a tree that is not the commit's."""
        (self.w.wt / "notes.txt").write_text("x\n", encoding="utf-8")
        res = self.code(self.w.run(), 6)
        self.assertIn("notes.txt", res["reason"])
        self.assertEqual(self.w.stub_calls(), [])

    def test_tracked_files_rewritten_by_the_build_are_red(self):
        """The canary moved: red, and nothing is restored (no destructive git in a gate)."""
        res = self.code(self.w.run(mode="rewrite"), 1)
        self.assertIn("build.py rewrote tracked files", res["reason"])
        self.assertEqual(self.e2e()["dirty_after"], ["examples/kitchen.sc"])
        self.assertEqual((self.w.wt / "examples" / "kitchen.sc").read_text(),
                         "the default moved\n")

    def test_untracked_files_left_by_the_build_are_unknown_not_red(self):
        res = self.code(self.w.run(mode="leftover"), 6)
        self.assertIn("build.py left untracked files", res["reason"])
        self.assertIn("leftover.txt", res["reason"])
        e2e = self.e2e()
        self.assertEqual((e2e["verdict"], e2e["dirty_after"]), ("unknown", []))
        self.assertTrue((self.w.wt / "leftover.txt").exists(), "nothing is removed")

    def test_ignored_files_are_not_dirty(self):
        self.code(self.w.run(mode="ignored"), 0)


class Sha(E2ETest):
    def test_an_expect_sha_mismatch_is_unknown(self):
        res = self.code(self.w.run("--expect-sha", "f" * 40), 6)
        self.assertIn(f"HEAD is {self.w.sha}", res["reason"])
        self.assertEqual(self.w.stub_calls(), [])

    def test_a_head_that_moves_during_the_build_is_unknown(self):
        res = self.code(self.w.run(mode="commit"), 6)
        self.assertIn("moved", res["reason"])
        self.assertEqual(self.e2e()["sha"], self.w.sha, "the verdict names the commit it began on")

    def test_a_worktree_on_another_branch_is_unknown(self):
        self.w.git("checkout", "-q", "-b", "fix/999-something-else")
        res = self.code(self.w.run(), 6)
        self.assertIn("fix/999-something-else", res["reason"])
        self.assertEqual(self.w.stub_calls(), [])


class Record(E2ETest):
    def test_an_item_without_a_work_record_is_unknown(self):
        rc, out, err = self.w.run(item="pr-341")
        self.assertEqual(rc, 6, err)
        self.assertIn("pr-341", out + err)
        self.assertEqual(self.w.stub_calls(), [])

    def test_no_build_py_is_unknown(self):
        self.w.git("rm", "-q", "build.py")
        self.w.git("commit", "-q", "-m", "no build")
        self.w.write_item()
        rc, out, err = self.w.run()
        self.assertEqual(rc, 6, err)
        self.assertIn("build.py", json.loads(out)["reason"])

    def test_out_names_the_verdict_file(self):
        out_file = self.tmp / "elsewhere" / "e2e.json"
        self.code(self.w.run("--out", out_file), 0)
        self.assertEqual(json.loads(out_file.read_text())["verdict"], "green")
        self.assertEqual(self.e2e()["file"], str(out_file))

    def test_a_state_that_cannot_be_written_is_6(self):
        work = self.w.orch / "state" / "work"
        work.chmod(0o500)
        self.addCleanup(work.chmod, 0o700)
        res = self.code(self.w.run(), 6)
        self.assertFalse(res["recorded"])


class Usage(unittest.TestCase):
    def run_cli(self, *args):
        with tempfile.TemporaryDirectory(prefix="ww-e2e-usage-") as orch:
            p = subprocess.run([sys.executable, str(GATE_E2E), *args], capture_output=True,
                               text=True, timeout=60, env=dict(os.environ, ORCH_DIR=orch))
        return p.returncode, p.stderr

    def usage(self, *args):
        rc, err = self.run_cli(*args)
        self.assertEqual(rc, 2, err)
        self.assertIn("usage:", err, "argparse's usage, not python failing to start the script")

    def test_help_exits_0(self):
        rc, _ = self.run_cli("--help")
        self.assertEqual(rc, 0)

    def test_the_item_is_required(self):
        self.usage("--worktree", "/nonexistent")

    def test_bad_values_are_2(self):
        base = ("--worktree", "/nonexistent", "--item", "pr-340")
        for extra in (("--item", "../x"), ("--expect-sha", "HEAD"), ("--timeout", "0"),
                      ("--timeout", "x"), ("--jobs", "0"), ("--filter=-x",)):
            with self.subTest(extra=extra):
                self.usage(*base, *extra)


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


if __name__ == "__main__":
    unittest.main(verbosity=2)
