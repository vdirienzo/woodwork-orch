"""Tests for bin/loop_pause.sh + bin/install_crontab.sh + bin/crons.txt (contracts §1, §2, §4).

Every test points ORCH_DIR at a TemporaryDirectory and the crontab at a file inside it: the real
state and the real user crontab are never touched. A `crontab` stub outside the PATH proves the
real-crontab path works without running the real one.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
LOOP = BIN / "loop_pause.sh"
INSTALL = BIN / "install_crontab.sh"
CRONS = BIN / "crons.txt"
BEGIN = "# BEGIN woodwork-orch"
END = "# END woodwork-orch"


def proc_state(pid: int) -> str | None:
    """The state letter of a process from /proc/<pid>/stat ('S' asleep, 'T' stopped)."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return text.rsplit(") ", 1)[-1].split(" ", 1)[0]


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self.crontab = self.tmp / "crontab"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("ORCH_DIR", "WT_DIR", "LOOP_DIR", "ORCH_CRONTAB_FILE",
                                 "CRONTAB", "CRONTAB_STORE")}
        self.env.update(ORCH_DIR=str(self.orch), WT_DIR=str(self.tmp / "wt"),
                        ORCH_CRONTAB_FILE=str(self.crontab))
        self.marker = self.orch / "locks" / "loop-paused"

    # -- helpers ---------------------------------------------------------------------------
    def run_sh(self, script: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
                              env=env or self.env, timeout=60)

    def loop(self, *args: str) -> subprocess.CompletedProcess:
        return self.run_sh(LOOP, *args)

    def install(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return self.run_sh(INSTALL, *args, env=env)

    def spawn(self, cwd: Path | None = None) -> subprocess.Popen:
        path = cwd if cwd is not None else self.orch
        path.mkdir(parents=True, exist_ok=True)
        child = subprocess.Popen(["sleep", "60"], cwd=str(path))
        self.addCleanup(self._reap, child)
        return child

    @staticmethod
    def _reap(child: subprocess.Popen) -> None:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)

    def write_slot(self, pid, n: int = 1, worktree: Path | None = None) -> None:
        directory = self.orch / "state" / "slots"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{n}.json").write_text(json.dumps({
            "n": n, "state": "working", "issue": 299, "branch": "fix/299-replay-extras",
            "node": "implement", "turns": 3, "pid": pid,
            "worktree": str(worktree or self.orch)}), encoding="utf-8")

    def crontab_text(self) -> str:
        return self.crontab.read_text(encoding="utf-8") if self.crontab.exists() else ""


class TestHelp(Base):
    def test_help_exits_zero_and_names_the_three_levels(self) -> None:
        proc = self.loop("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        for word in ("pause", "--freeze", "--stop", "resume", "status"):
            self.assertIn(word, out)

    def test_an_unknown_subcommand_is_a_usage_error(self) -> None:
        self.assertEqual(self.loop("nope").returncode, 2)
        self.assertEqual(self.loop("pause", "--bogus").returncode, 2)

    def test_help_does_not_touch_the_marker_or_the_crontab(self) -> None:
        self.loop("--help")
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.crontab.exists())


class TestPauseResume(Base):
    def test_status_on_an_empty_dir_is_running(self) -> None:
        proc = self.loop("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.split()[0], "running")
        self.assertRegex(proc.stdout, r"(?m)^slots\s+0\b")
        self.assertFalse(self.marker.exists(), "status is a report, not an action")

    def test_pause_writes_the_marker_and_removes_the_block(self) -> None:
        self.install()
        self.assertIn(BEGIN, self.crontab_text())
        proc = self.loop("pause")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.marker.exists())
        self.assertNotIn(BEGIN, self.crontab_text())
        status = self.loop("status")
        self.assertEqual(status.stdout.split()[0], "paused")
        self.assertEqual(self.loop("status", "--quiet").stdout.strip(), "paused")

    def test_pause_twice_is_safe_and_keeps_the_first_time(self) -> None:
        self.assertEqual(self.loop("pause").returncode, 0)
        first = self.marker.read_text(encoding="utf-8")
        second = self.loop("pause")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.marker.read_text(encoding="utf-8"), first,
                         "a second pause must not move the pause time")
        self.assertIn("already", second.stdout)

    def test_a_stronger_pause_upgrades_the_marker(self) -> None:
        self.loop("pause")
        self.assertIn('"mode": "soft"', self.marker.read_text(encoding="utf-8"))
        self.assertEqual(self.loop("pause", "--stop").returncode, 0)
        self.assertIn('"mode": "stop"', self.marker.read_text(encoding="utf-8"))

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_a_pause_that_cannot_write_the_marker_is_a_failure(self) -> None:
        """A pause that did not happen must not print "paused" and drop the schedule too."""
        self.install()
        (self.orch / "locks").mkdir(parents=True, exist_ok=True)
        os.chmod(self.orch / "locks", 0o500)
        self.addCleanup(os.chmod, self.orch / "locks", 0o700)
        proc = self.loop("pause")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("NOT paused", proc.stderr)
        self.assertFalse(self.marker.exists())
        self.assertIn(BEGIN, self.crontab_text(), "a failed pause must not remove the block")

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_a_resume_that_cannot_remove_the_marker_is_a_failure(self) -> None:
        self.loop("pause")
        os.chmod(self.orch / "locks", 0o500)
        self.addCleanup(os.chmod, self.orch / "locks", 0o700)
        proc = self.loop("resume")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("stays paused", proc.stderr)
        self.assertTrue(self.marker.exists())

    def test_resume_without_a_pause_is_safe_and_installs_the_block(self) -> None:
        proc = self.loop("resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.marker.exists())
        self.assertIn(BEGIN, self.crontab_text())
        self.assertEqual(self.loop("status").stdout.split()[0], "running")
        self.assertEqual(self.loop("resume").returncode, 0, "a second resume is safe")

    def test_pause_and_resume_keep_the_jobs_that_are_not_ours(self) -> None:
        self.crontab.write_text("0 1 * * * /usr/bin/true\n", encoding="utf-8")
        self.install()
        self.loop("pause")
        self.assertIn("/usr/bin/true", self.crontab_text())
        self.assertNotIn(BEGIN, self.crontab_text())
        self.loop("resume")
        text = self.crontab_text()
        self.assertIn("/usr/bin/true", text)
        self.assertEqual(text.count(BEGIN), 1)
        self.assertEqual(text.count(END), 1)


class TestSignals(Base):
    def test_stop_terminates_the_pid_the_slot_recorded(self) -> None:
        child = self.spawn(self.orch)
        self.write_slot(child.pid)
        proc = self.loop("pause", "--stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(child.wait(timeout=10) is not None)
        self.assertEqual(child.returncode, -signal.SIGTERM)
        self.assertRegex(proc.stdout, r"stopped\s+1")

    def test_stop_after_freeze_terminates_a_stopped_agent(self) -> None:
        """The levels are cumulative: a frozen agent must still die when the pause becomes --stop."""
        child = self.spawn(self.orch)
        self.write_slot(child.pid)
        self.assertEqual(self.loop("pause", "--freeze").returncode, 0)
        self.assertTrue(wait_for(lambda: proc_state(child.pid) == "T"))
        self.assertEqual(self.loop("pause", "--stop").returncode, 0)
        self.assertTrue(wait_for(lambda: child.poll() is not None, timeout=5),
                        "a stopped process ignored the SIGTERM")
        self.assertEqual(child.returncode, -signal.SIGTERM)

    def test_a_pid_that_is_not_ours_is_not_signalled(self) -> None:
        """A recorded pid may have been recycled: the cwd decides, not the number."""
        stranger = self.spawn(self.tmp / "somewhere-else")
        self.write_slot(stranger.pid)
        proc = self.loop("pause", "--stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        time.sleep(0.2)
        self.assertIsNone(stranger.poll(), "the script signalled a process that is not ours")
        self.assertIn("skipped", proc.stdout)
        self.assertIn(str(stranger.pid), proc.stdout)

    def test_pid_one_is_refused(self) -> None:
        self.write_slot(1)
        proc = self.loop("pause", "--stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("skipped", proc.stdout)
        self.assertIn("pid 1", proc.stdout)
        self.assertTrue(self.marker.exists(), "the pause happens even when no pid may be signalled")

    def test_a_gone_pid_is_reported_not_an_error(self) -> None:
        child = subprocess.Popen(["true"])
        child.wait(timeout=10)
        self.write_slot(child.pid)
        proc = self.loop("pause", "--stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("skipped", proc.stdout)
        self.assertIn("gone", proc.stdout)

    def test_freeze_stops_the_pid_and_resume_continues_it(self) -> None:
        child = self.spawn(self.orch)
        self.write_slot(child.pid)
        proc = self.loop("pause", "--freeze")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"frozen\s+1")
        self.assertTrue(wait_for(lambda: proc_state(child.pid) == "T"),
                        f"the process is {proc_state(child.pid)}, not stopped")
        self.assertEqual(self.loop("resume").returncode, 0)
        self.assertTrue(wait_for(lambda: proc_state(child.pid) not in (None, "T")),
                        "resume left the agent frozen")
        self.assertIsNone(child.poll(), "resume must not kill what it continues")

    def test_status_lists_the_slot_and_its_pid(self) -> None:
        child = self.spawn(self.orch)
        self.write_slot(child.pid)
        proc = self.loop("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"(?m)^slots\s+1\b")
        self.assertIn(str(child.pid), proc.stdout)
        self.assertIn("alive", proc.stdout)
        self.assertIn("299", proc.stdout)

    def test_status_says_when_a_recorded_pid_is_gone(self) -> None:
        child = subprocess.Popen(["true"])
        child.wait(timeout=10)
        self.write_slot(child.pid)
        self.assertIn("gone", self.loop("status").stdout)


class TestRegister(Base):
    def register(self) -> list[tuple[str, str, str]]:
        self.assertTrue(CRONS.exists(), "bin/crons.txt is the register")
        jobs = []
        for line in CRONS.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, schedule, script = shlex.split(line)
            jobs.append((name, schedule, script))
        return jobs

    def test_the_register_holds_the_four_jobs_the_brief_names(self) -> None:
        jobs = {name: (schedule, script) for name, schedule, script in self.register()}
        for name, schedule in (("woodwork-wave", "*/10 * * * *"),
                              ("woodwork-pipeline", "*/5 * * * *"),
                              ("woodwork-watch", "*/15 * * * *")):
            self.assertIn(name, jobs, f"the brief names {name}")
            self.assertEqual(jobs[name][0], schedule, name)
        self.assertRegex(jobs.get("woodwork-report", ("", ""))[0],
                         r"^[\d*/]+ [\d*]+ \* \* [\d*]+$", "woodwork-report")

    def test_every_register_line_is_well_formed(self) -> None:
        """A job added later (the e2e gate queue is one) must obey the same three fields."""
        for name, schedule, script in self.register():
            self.assertRegex(name, r"^[a-z0-9][a-z0-9-]*$")
            self.assertEqual(len(schedule.split()), 5, f"{name}: {schedule!r}")
            self.assertFalse(script.startswith("/"), f"{name}: the script is relative to ORCH_DIR")
            self.assertNotIn("..", script.split("/"), name)

    def test_dry_run_has_one_job_line_per_register_entry_and_nothing_else(self) -> None:
        proc = self.install("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(lines[0], BEGIN)
        self.assertEqual(lines[-1], END)
        jobs = [line for line in lines if line[:1].isdigit() or line[:1] == "*"]
        names = [name for name, _, _ in self.register()]
        self.assertEqual(len(jobs), len(names), jobs)
        for name in names:
            self.assertEqual(sum(1 for line in jobs if f"cron-{name}.log" in line), 1, name)
            self.assertEqual(sum(1 for line in jobs if name in line), 1, name)
        for line in jobs:
            self.assertIn("logs/cron-", line)
            self.assertIn("2>&1", line)
        self.assertIn("PATH=", proc.stdout, "cron's own PATH does not know gh, python3 or opencode")
        self.assertFalse(self.crontab.exists(), "a dry run writes nothing")

    def test_install_writes_one_block_and_is_idempotent(self) -> None:
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.install().returncode, 0)
        text = self.crontab_text()
        self.assertEqual(text.count(BEGIN), 1)
        self.assertEqual(text.count(END), 1)
        self.assertIn("PATH=", text)
        self.assertEqual(self.install("--status").stdout.split()[0], "installed")

    def test_remove_takes_only_our_block(self) -> None:
        self.crontab.write_text("0 1 * * * /usr/bin/true", encoding="utf-8")
        self.install()
        self.assertIn(BEGIN, self.crontab_text())
        self.assertEqual(self.install("--remove").returncode, 0)
        text = self.crontab_text()
        self.assertNotIn(BEGIN, text)
        self.assertNotIn(END, text)
        self.assertIn("/usr/bin/true", text)
        self.assertEqual(self.install("--status").stdout.split()[0], "absent")
        self.assertEqual(self.install("--remove").returncode, 0, "removing nothing is not an error")

    def test_an_unterminated_block_is_refused_not_swallowed(self) -> None:
        """A half block must not cost a human their cron lines: refuse, change nothing."""
        self.crontab.write_text("0 1 * * * /usr/bin/true\n# BEGIN woodwork-orch\n"
                                "*/10 * * * * /usr/bin/false\n", encoding="utf-8")
        before = self.crontab_text()
        proc = self.install()
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("BEGIN..END", proc.stderr + proc.stdout)
        self.assertEqual(self.crontab_text(), before)
        self.assertEqual(self.install("--status").stdout.split()[0], "broken")

    def test_the_real_crontab_path_works_through_a_stub(self) -> None:
        store = self.tmp / "crontab.store"
        store.write_text("0 1 * * * /usr/bin/true\n", encoding="utf-8")
        stub = self.tmp / "crontab-stub"
        stub.write_text(
            '#!/usr/bin/env bash\n'
            'f="${CRONTAB_STORE:?}"\n'
            'case "${1:-}" in\n'
            '  -l) [ -f "$f" ] && cat "$f" || { echo "no crontab for tester" >&2; exit 1; } ;;\n'
            '  -) cat > "$f" ;;\n'
            '  *) exit 2 ;;\n'
            'esac\n', encoding="utf-8")
        stub.chmod(0o755)
        env = {k: v for k, v in self.env.items() if k != "ORCH_CRONTAB_FILE"}
        env["CRONTAB"] = str(stub)
        env["CRONTAB_STORE"] = str(store)

        self.assertEqual(self.install(env=env).returncode, 0)
        self.assertIn(BEGIN, store.read_text(encoding="utf-8"))
        self.assertEqual(self.install("--status", env=env).stdout.split()[0], "installed")
        self.assertEqual(self.install(env=env).returncode, 0)
        self.assertEqual(store.read_text(encoding="utf-8").count(BEGIN), 1)
        self.assertEqual(self.install("--remove", env=env).returncode, 0)
        text = store.read_text(encoding="utf-8")
        self.assertNotIn(BEGIN, text)
        self.assertIn("/usr/bin/true", text)

    def test_the_block_carries_the_path_that_finds_the_tools(self) -> None:
        env = dict(self.env)
        env["PATH"] = "/opt/tools/bin:/usr/bin:/bin"
        self.assertEqual(self.install(env=env).returncode, 0)
        block = self.crontab_text()
        self.assertIn("PATH=/opt/tools/bin:/usr/bin:/bin", block)


class TestContract(Base):
    def test_no_absolute_home_path_in_bin(self) -> None:
        """contracts §2: only a default may carry an absolute path."""
        found = []
        for path in sorted(BIN.iterdir()):
            if not path.is_file():
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8",
                                                        errors="replace").splitlines(), 1):
                if "/home/user" in line and ":-/home/user" not in line:
                    found.append(f"{path.name}:{number}: {line.strip()}")
        self.assertEqual(found, [])

    def test_the_pause_script_never_uses_a_blunt_kill(self) -> None:
        source = LOOP.read_text(encoding="utf-8")
        for pattern in (r"\bpkill\b", r"\bkillall\b", r"kill\s+-9", r"SIGKILL", r"-KILL"):
            self.assertIsNone(re.search(pattern, source), f"loop_pause.sh must not use {pattern}")


if __name__ == "__main__":
    unittest.main()
