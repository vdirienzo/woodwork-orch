"""Tests for bin/loop_pause.sh + bin/install_crontab.sh + bin/crons.txt (contracts §1, §2, §4;
docs/loop-v2.md §6.1, §6.11, §7.5: F15, F22, N8).

Every test points ORCH_DIR at a TemporaryDirectory and the crontab at a file inside it: the real
state and the real user crontab are never touched. A `crontab` stub outside the PATH proves the
real-crontab path works without running the real one. An installed line is run the way cron runs
it (`/bin/sh -c` with the block's variables), against fake wrappers inside the temp ORCH_DIR.
"""
from __future__ import annotations

import calendar
import fcntl
import json
import os
import re
import shlex
import shutil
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
# docs/loop-v2.md §6.1, §7.5: (name, schedule, script) of every job of the v2 register.
V2_JOBS = [
    ("woodwork-watch", "*/15 * * * *", "bin/watch.sh"),
    ("woodwork-pipeline", "*/5 * * * *", "bin/pipeline.sh"),
    ("woodwork-gate-e2e", "*/5 * * * *", "bin/gate_e2e_queue.sh"),
    ("woodwork-report", "0 16 * * *", "bin/report.sh"),
]


ISO = "%Y-%m-%dT%H:%M:%SZ"

# An agent wrapper in miniature (docs/loop-v2.md §6.6, §7.2): spawned with setsid, it binds the
# lease the test acquired with its OWN identity (lease.bind: pid, pgid, start time, boot id), starts
# children in its group (what cargo and rustc are to an agent), says who they are, and waits.
HOLDER = r'''
import json, os, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import lease
lease.bind(sys.argv[2])
kids = [subprocess.Popen(["sleep", "60"]) for _ in range(int(sys.argv[4]))]
tmp = sys.argv[3] + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump({"pid": os.getpid(), "kids": [kid.pid for kid in kids]}, fh)
os.replace(tmp, sys.argv[3])
time.sleep(60)
'''

# A wrapper mid-heartbeat (QA-I-41): it binds its lease, then holds a state transaction - and so
# locks/state.lock - until it has been stopped and continued (a SIGCONT handler marks that), and
# only then ends it, as a heartbeat ends once it runs again. state.py forbids a sleep under the
# lock, so the wait is a sigtimedwait; the cap keeps a lost test from holding the lock forever.
HOLDER_IN_A_BEAT = r'''
import os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import lease, state
lease.bind(sys.argv[2])
continued = []
signal.signal(signal.SIGCONT, lambda *_: continued.append(1))
with state.transaction("test:heartbeat"):
    with open(sys.argv[3] + ".tmp", "w") as fh:
        fh.write(str(os.getpid()))
    os.replace(sys.argv[3] + ".tmp", sys.argv[3])
    cap = time.monotonic() + 60
    while not continued and time.monotonic() < cap:
        signal.sigtimedwait([signal.SIGUSR1], 0.05)
time.sleep(60)
'''

# A lease.py that records every call (and whether the pause marker existed at that moment) and
# exits with the code the test asks for: the order and the failures of loop_pause.sh, pinned.
STUB_LEASE = r'''
import json, os, sys
if __name__ != "__main__":
    # Imported (loop_pause.sh asks lease.pause_mode(), and checks the groups of gone leaders):
    # the real rules, from the real module.
    import importlib.util
    _spec = importlib.util.spec_from_file_location("lease_real", os.environ["LEASE_STUB_REAL"])
    _real = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_real)
    globals().update({k: getattr(_real, k) for k in dir(_real) if not k.startswith("__")})
else:
    argv = sys.argv[1:]
    marker = os.path.join(os.environ["ORCH_DIR"], "locks", "loop-paused")
    with open(os.environ["LEASE_STUB_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "marker": os.path.exists(marker)}) + "\n")
    if argv == ["signal", "--all", "CONT"]:
        import time
        time.sleep(float(os.environ.get("LEASE_STUB_CONT_DELAY_S") or 0))
        if os.environ.get("LEASE_STUB_CONT_WRITES"):
            os.makedirs(os.path.dirname(marker), exist_ok=True)
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write(os.environ["LEASE_STUB_CONT_WRITES"] + "\n")
    key = argv[0] + (":" + argv[2] if argv[:2] == ["signal", "--all"] and len(argv) > 2 else "")
    print("stub " + " ".join(argv))
    sys.exit(json.loads(os.environ.get("LEASE_STUB_CODES") or "{}").get(key, 0))
'''


# OP-5: a crontab that refuses every call and logs it. The base class puts it in CRONTAB and first
# on the PATH; the teardown fails the test if it was ever called.
FAILSAFE = ('#!/bin/sh\necho "$*" >> "{log}"\n'
            'echo "fail-safe crontab stub of tests/test_loop_pause.py: refused $*" >&2\nexit 97\n')


def start_time(pid: int) -> int | None:
    """Field 22 of /proc/<pid>/stat: with the pid, the identity of a process this test spawned."""
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def kill_if_same(pid: int, start: int | None) -> None:
    """Kill a process this test caused, only while it is still the one it was (never a reused pid)."""
    if start is not None and start_time(pid) == start:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def iso(t: float) -> str:
    return time.strftime(ISO, time.gmtime(t))


def epoch(text: str) -> float:
    return float(calendar.timegm(time.strptime(text, ISO)))


def foundation():
    """bin/lease.py and bin/state.py, imported the way their own suites import them."""
    if str(BIN) not in sys.path:
        sys.path.insert(0, str(BIN))
    import lease  # noqa: PLC0415
    import state  # noqa: PLC0415
    return lease, state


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
        # OP-5, the fail-safe: no test may reach the user's real crontab. CRONTAB names a stub that
        # refuses and logs every call, a `crontab` of the same kind comes first on the PATH (for
        # anything that falls back to the bare name), and the teardown asserts neither was called:
        # a test that relied on ORCH_CRONTAB_FILE alone fails loudly instead of editing cron.
        self.failsafe_log = self.tmp / "crontab-failsafe.calls"
        failsafe_bin = self.tmp / "failsafe-bin"
        failsafe_bin.mkdir()
        self.failsafe = failsafe_bin / "crontab"
        self.failsafe.write_text(FAILSAFE.format(log=self.failsafe_log), encoding="utf-8")
        self.failsafe.chmod(0o755)
        self.addCleanup(self._assert_no_crontab_was_reached)
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("ORCH_DIR", "WT_DIR", "LOOP_DIR", "ORCH_CRONTAB_FILE",
                                 "CRONTAB", "CRONTAB_STORE")}
        self.env.update(ORCH_DIR=str(self.orch), WT_DIR=str(self.tmp / "wt"),
                        ORCH_CRONTAB_FILE=str(self.crontab), CRONTAB=str(self.failsafe),
                        PATH=f"{failsafe_bin}{os.pathsep}{os.environ.get('PATH', '')}")
        self.marker = self.orch / "locks" / "loop-paused"

    def _assert_no_crontab_was_reached(self) -> None:
        if self.failsafe_log.exists():
            self.fail("the test reached a crontab command: "
                      f"{self.failsafe_log.read_text(encoding='utf-8').strip()!r}")

    # -- helpers ---------------------------------------------------------------------------
    def run_sh(self, script: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
                              env=env or self.env, timeout=60)

    def loop(self, *args: str) -> subprocess.CompletedProcess:
        return self.run_sh(LOOP, *args)

    def install(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return self.run_sh(INSTALL, *args, env=env)

    def spawn(self, cwd: Path | None = None) -> subprocess.Popen:
        """A process of this test that holds no lease. Its own session: even a wrong group signal
        could never reach the test runner's group."""
        path = cwd if cwd is not None else self.orch
        path.mkdir(parents=True, exist_ok=True)
        child = subprocess.Popen(["sleep", "60"], cwd=str(path), start_new_session=True)
        self.addCleanup(self._reap, child)
        return child

    @staticmethod
    def _reap(child: subprocess.Popen) -> None:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)

    def write_marker(self, **fields) -> None:
        """A pause marker as loop_pause.sh writes it (contract C17), with the fields a test needs."""
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(json.dumps({"by": "loop_pause.sh", **fields}) + "\n", encoding="utf-8")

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
        self.assertRegex(proc.stdout, r"(?m)^leases\s+no slot files$")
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
        """OP-14: the first pause is seeded a day back, so a second pause that rewrote paused_at
        cannot hide inside the same second."""
        self.write_marker(paused_at="2026-11-30T08:00:00Z", mode="soft")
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


class LeaseBase(Base):
    """Real leases (bin/lease.py) in the temp ORCH_DIR, each bound by a process this test spawned
    with setsid, the way the runner spawns an agent wrapper (docs/loop-v2.md §6.6). Only processes
    this test spawned are ever signalled, and the cleanup kills one only while its start time is
    still the one recorded at spawn (never a recycled pid)."""

    def setUp(self) -> None:
        super().setUp()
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
        self.lease, self.state = foundation()
        # A test that writes the orchestrator's real state is worse than no test at all.
        self.assertEqual(Path(self.state.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        self.members: dict[int, list[tuple[int, int | None]]] = {}

    def holder(self, kids: int = 0, subject: str = "pr-340", node: str = "fix") -> dict:
        """A lease acquired here and bound by a setsid child to its own identity. The child runs
        outside ORCH_DIR and WT_DIR: in v2 the directory decides nothing."""
        doc = self.lease.acquire(subject, node, 4, 3600)
        ready = self.tmp / f"ready-{subject}-{node}.json"
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir(exist_ok=True)
        child = subprocess.Popen([sys.executable, "-c", HOLDER, str(BIN), doc["lease"], str(ready),
                                  str(kids)], cwd=str(elsewhere), env=self.env,
                                 start_new_session=True, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(self._end, child)
        self.assertTrue(wait_for(ready.exists, timeout=20), "the holder never bound its lease")
        info = json.loads(ready.read_text(encoding="utf-8"))
        self.members[child.pid] = [(pid, self.lease.proc_start(pid))
                                   for pid in (info["pid"], *info["kids"])]
        return {"child": child, "pid": info["pid"], "kids": info["kids"], "lease": doc["lease"],
                "n": doc["n"]}

    def _end(self, child: subprocess.Popen) -> None:
        for pid, start in self.members.get(child.pid, []):
            if start is not None and self.lease.proc_start(pid) == start:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)

    def lease_on_a_reused_pid(self, pid: int) -> dict:
        """A lease whose own process had `pid` and started at another time: the pid was reused."""
        doc = self.lease.acquire("pr-341", "fix", 4, 3600)
        self.lease.bind(doc["lease"], pid=pid)
        self.state.update(f"slots/{doc['n']}",
                          lambda slot: {**slot, "pid_start": slot["pid_start"] - 1},
                          "test:pid-reused")
        return doc

    def slot(self, n: int) -> dict:
        return self.lease.leases()[n]

    @staticmethod
    def states(pids) -> dict:
        return {pid: proc_state(pid) for pid in pids}


class Freeze(LeaseBase):
    """F33: the agents are the holders of the leases, signalled through bin/lease.py (identity =
    pid + start time + boot id, a pidfd, the setsid group), never a process judged by where it runs."""

    def test_freeze_stops_every_process_of_the_group(self) -> None:
        held = self.holder(kids=2)
        group = [held["pid"], *held["kids"]]
        proc = self.loop("pause", "--freeze")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("signalled-group", proc.stdout)
        self.assertTrue(wait_for(lambda: all(proc_state(pid) == "T" for pid in group)),
                        f"not every process of the group stopped: {self.states(group)}")
        resumed = self.loop("resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(wait_for(lambda: all(proc_state(pid) not in (None, "T") for pid in group)),
                        f"resume left part of the group frozen: {self.states(group)}")
        self.assertIsNone(held["child"].poll(), "resume must not kill what it continues")

    def test_a_reused_pid_is_never_signalled(self) -> None:
        """The lease's pid now belongs to another process (its start time differs): refused, even
        though that process runs in ORCH_DIR, where v1 trusted any process it found."""
        stranger = self.spawn(self.orch)
        self.lease_on_a_reused_pid(stranger.pid)
        for level in ("--freeze", "--stop"):
            proc = self.loop("pause", level)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("refused:not ours", proc.stdout)
        time.sleep(0.2)
        self.assertIsNone(stranger.poll(), "the process behind a reused pid was signalled")
        self.assertNotEqual(proc_state(stranger.pid), "T")

    def test_stop_after_freeze_really_terminates(self) -> None:
        """A stopped process acts on SIGTERM only once continued: lease.py sends CONT after TERM."""
        held = self.holder(kids=1)
        kid = held["kids"][0]
        kid_start = self.lease.proc_start(kid)
        self.assertEqual(self.loop("pause", "--freeze").returncode, 0)
        self.assertTrue(wait_for(lambda: proc_state(held["pid"]) == "T"))
        proc = self.loop("pause", "--stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(held["child"].wait(timeout=10), -signal.SIGTERM)
        self.assertTrue(wait_for(lambda: self.lease.proc_start(kid) != kid_start),
                        "a child of the group outlived the stop")

    def test_a_process_in_orch_dir_without_a_lease_is_never_touched(self) -> None:
        """v1 signalled a pid recorded in a slot file whenever it ran under ORCH_DIR; v2 signals
        lease holders only, and a v1 slot file is never a lease."""
        held = self.holder()
        idle = self.spawn(self.orch)
        self.state.write("slots/2", {"n": 2, "state": "working", "issue": 299, "pid": idle.pid,
                                     "worktree": str(self.orch)}, "test:v1-slot")
        proc = self.loop("pause", "--freeze")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(wait_for(lambda: proc_state(held["pid"]) == "T"))
        self.assertNotEqual(proc_state(idle.pid), "T", "a process without a lease was frozen")
        self.assertEqual(self.loop("pause", "--stop").returncode, 0)
        self.assertEqual(held["child"].wait(timeout=10), -signal.SIGTERM)
        time.sleep(0.2)
        self.assertIsNone(idle.poll(), "a process without a lease was stopped")


    def test_resume_reports_a_frozen_group_whose_leader_is_gone(self) -> None:
        """OP-8: the leader of a frozen group dies (SIGKILL, the one signal a stopped process acts
        on). lease.py's CONT reaches what is left of its group ("signalled-orphans"), and resume
        says so: those processes run again, and the reaper ends them (§6.8)."""
        held = self.holder(kids=2)
        self.install()
        self.assertEqual(self.loop("pause", "--freeze").returncode, 0)
        group = [held["pid"], *held["kids"]]
        self.assertTrue(wait_for(lambda: all(proc_state(pid) == "T" for pid in group)))
        held["child"].kill()  # our own holder, as the OOM killer would
        held["child"].wait(timeout=10)
        proc = self.loop("resume")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("signalled-orphans:2", proc.stdout)
        self.assertRegex(proc.stdout, r"note: the leader of slot \d+ is gone; its 2 orphaned")
        self.assertTrue(wait_for(lambda: all(proc_state(kid) not in (None, "T")
                                             for kid in held["kids"])),
                        "the group was left stopped")
        self.assertIn(BEGIN, self.crontab_text())


class Leases(LeaseBase):
    def test_status_lists_the_lease_and_its_pid(self) -> None:
        held = self.holder()
        proc = self.loop("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        line = next((line for line in proc.stdout.splitlines()
                     if line.startswith("leases") and held["lease"] in line), "")
        self.assertIn(f"pid {held['pid']}", line)
        self.assertIn("alive", line)
        self.assertIn("pr-340/fix", line)

    def test_status_says_when_a_holder_is_gone(self) -> None:
        held = self.holder()
        held["child"].kill()
        held["child"].wait(timeout=10)
        self.assertIn("gone or not ours", self.loop("status").stdout)

    def test_stop_without_a_freeze_terminates_the_group(self) -> None:
        held = self.holder(kids=1)
        proc = self.loop("pause", "--stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("signalled-group", proc.stdout)
        self.assertEqual(held["child"].wait(timeout=10), -signal.SIGTERM)

    def test_a_gone_holder_is_reported_not_an_error(self) -> None:
        held = self.holder()
        held["child"].kill()
        held["child"].wait(timeout=10)
        proc = self.loop("pause", "--stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(": gone", proc.stdout)
        self.assertTrue(self.marker.exists(), "the pause happens even when nothing is signalled")


class Thaw(LeaseBase):
    """resume after a freeze renews the leases and pushes their deadlines back by the frozen time
    (lease.py thaw), so the reaper does not take a continued agent for a silent or overdue one."""

    def frozen_since(self, seconds: int) -> None:
        marker = json.loads(self.marker.read_text(encoding="utf-8"))
        marker["paused_at"] = iso(time.time() - seconds)
        self.marker.write_text(json.dumps(marker) + "\n", encoding="utf-8")

    def test_resume_after_a_freeze_renews_the_lease_and_extends_its_deadline(self) -> None:
        held = self.holder()
        before = self.slot(held["n"])
        self.assertEqual(self.loop("pause", "--freeze").returncode, 0)
        self.frozen_since(3600)  # as if the freeze had lasted an hour
        started = int(time.time())
        proc = self.loop("resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("thawed 1 lease(s)", proc.stdout)
        after = self.slot(held["n"])
        self.assertGreaterEqual(epoch(after["heartbeat"]), started)
        self.assertGreaterEqual(epoch(after["deadline"]) - epoch(before["deadline"]), 3600 - 5)
        self.assertTrue(wait_for(lambda: proc_state(held["pid"]) not in (None, "T")))

    def test_resume_continues_a_holder_frozen_inside_a_state_transaction(self) -> None:
        """QA-I-41: a freeze can stop a wrapper mid-heartbeat, holding locks/state.lock, and
        thaw needs that lock. So resume sends CONT first: the wrapper ends its transaction and
        lets the lock go, then the thaw runs, then the marker goes - no resume waits forever."""
        doc = self.lease.acquire("pr-340", "fix", 4, 3600)
        ready = self.tmp / "in-a-beat.pid"
        child = subprocess.Popen([sys.executable, "-c", HOLDER_IN_A_BEAT, str(BIN), doc["lease"],
                                  str(ready)], cwd=str(self.tmp), env=self.env,
                                 start_new_session=True, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(self._end, child)
        self.assertTrue(wait_for(ready.exists, timeout=20), "the holder never began its beat")
        self.members[child.pid] = [(child.pid, self.lease.proc_start(child.pid))]
        self.assertEqual(self.loop("pause", "--freeze").returncode, 0)
        self.assertTrue(wait_for(lambda: proc_state(child.pid) == "T"))
        try:
            proc = subprocess.run(["bash", str(LOOP), "resume"], capture_output=True, text=True,
                                  env=self.env, timeout=30)
        except subprocess.TimeoutExpired:
            self.fail("resume hung on locks/state.lock, held by the holder it had not continued")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("thawed 1 lease(s)", proc.stdout)
        self.assertFalse(self.marker.exists())
        self.assertNotEqual(proc_state(child.pid), "T")

    def test_resume_after_a_soft_pause_leaves_the_lease_alone(self) -> None:
        """A soft pause froze nothing: its agents kept running, and their deadlines hold."""
        held = self.holder()
        before = self.slot(held["n"])
        self.assertEqual(self.loop("pause").returncode, 0)
        self.frozen_since(3600)
        proc = self.loop("resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("thawed", proc.stdout)
        after = self.slot(held["n"])
        self.assertEqual((after["heartbeat"], after["deadline"]),
                         (before["heartbeat"], before["deadline"]))


class MarkerRank(LeaseBase):
    """OP-3: the marker is read as JSON, ranked the way lease.pause_mode() reads it (an
    unreadable one is a freeze), and a pause never lowers it nor moves its time."""

    CASES = (
        ("", "pause"),
        ("{not json", "pause"),
        ('{"mode":"stop","paused_at":"2026-12-01T10:00:00Z"}', "pause --freeze"),
        ('{"mode":"freeze","paused_at":"2026-12-01T10:00:00Z"}', "pause"),
        ('{"paused_at": "2026-12-01T10:00:00Z", "by": "human"}', "pause"),
    )

    def put(self, text: str) -> None:
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text(text, encoding="utf-8")

    def test_a_pause_never_lowers_the_marker(self) -> None:
        for text, command in self.CASES:
            with self.subTest(marker=text, command=command):
                self.put(text)
                before = self.lease.pause_mode()
                proc = self.loop(*command.split())
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.marker.read_text(encoding="utf-8"), text,
                                 "the marker was rewritten")
                self.assertEqual(self.lease.pause_mode(), before)

    def test_a_stronger_pause_raises_a_compact_marker_and_starts_its_own_time(self) -> None:
        self.put('{"mode":"freeze","paused_at":"2026-11-30T08:00:00Z"}')
        proc = self.loop("pause", "--stop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(doc["mode"], "stop")
        self.assertNotEqual(doc["paused_at"], "2026-11-30T08:00:00Z")

    def test_status_reads_the_marker_as_json(self) -> None:
        self.put('{"mode":"freeze","paused_at":"2026-12-01T10:00:00Z"}')
        self.assertIn("paused at 2026-12-01T10:00:00Z, mode freeze", self.loop("status").stdout)


class ResumeOrder(Base):
    """loop_pause.sh over a stub lease.py: what it calls, in which order, and what it does when a
    call fails. Resume continues first (QA-I-41: a frozen wrapper may hold the state lock the thaw
    needs), then thaws, both while the marker still says frozen (the reaper does not act on a
    stale heartbeat while frozen, docs/loop-v2.md §6.8), and only then removes the marker."""

    def setUp(self) -> None:
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in ("loop_pause.sh", "paths.sh", "install_crontab.sh", "crons.txt"):
            shutil.copy2(BIN / name, self.bin / name)
        (self.bin / "rules.py").symlink_to(BIN / "rules.py")  # the installer's register reader (m-9)
        (self.bin / "lease.py").write_text(STUB_LEASE, encoding="utf-8")
        self.log = self.tmp / "lease-calls.jsonl"
        self.env["LEASE_STUB_LOG"] = str(self.log)
        self.env["LEASE_STUB_REAL"] = str(BIN / "lease.py")

    def stub(self, *args: str, codes: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(self.env, LEASE_STUB_CODES=json.dumps(codes or {}))
        return self.run_sh(self.bin / "loop_pause.sh", *args, env=env)

    def calls(self) -> list[tuple[list[str], bool]]:
        if not self.log.exists():
            return []
        return [(call["argv"], call["marker"])
                for call in map(json.loads, self.log.read_text(encoding="utf-8").splitlines())]

    def written_at(self, *when: int) -> str:
        stamp = calendar.timegm((*when, 0, 0, 0))
        os.utime(self.marker, (stamp, stamp))
        return iso(stamp)

    def test_resume_continues_then_thaws_and_only_then_removes_the_marker(self) -> None:
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="freeze")
        proc = self.stub("resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self.calls()
        self.assertEqual(calls[0], (["signal", "--all", "CONT"], True))
        self.assertEqual(calls[1][0][:4], ["thaw", "--since", "2026-12-01T10:00:00Z", "--until"])
        self.assertEqual(len(calls), 2)
        self.assertFalse(self.marker.exists())
        self.assertIn(BEGIN, self.crontab_text())
        self.assertEqual(proc.stdout.split()[0], "running")

    def test_resume_thaws_until_its_first_cont(self) -> None:
        """NR-14: the frozen time ends at the first CONT: thaw gets --until that time."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="freeze")
        before = int(time.time())
        proc = self.stub("resume")
        after = time.time()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        thaw = self.calls()[1][0]
        self.assertEqual(thaw[:4], ["thaw", "--since", "2026-12-01T10:00:00Z", "--until"])
        self.assertTrue(before <= epoch(thaw[4]) <= after, thaw)
        self.assertFalse(self.marker.exists())

    def test_a_retried_resume_thaws_until_the_first_cont(self) -> None:
        """NR-14: a thaw that gave up (the state lock, exit 6) is retried by a later resume; the
        agents ran since the first CONT, so that time - kept in the marker as cont_at - stays the
        end of the frozen time, and the resume's own write is not mistaken for a change (OP-2)."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="freeze")
        failed = self.stub("resume", codes={"thaw": 6})
        self.assertEqual(failed.returncode, 6, failed.stdout)
        first = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual((first["mode"], first["paused_at"]), ("freeze", "2026-12-01T10:00:00Z"))
        cont_at = first["cont_at"]
        time.sleep(1.1)  # the retry comes later: a fresh time would differ
        retried = self.stub("resume")
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        thaws = [argv for argv, _ in self.calls() if argv[0] == "thaw"]
        self.assertEqual(thaws[-1], ["thaw", "--since", "2026-12-01T10:00:00Z", "--until", cont_at])
        self.assertFalse(self.marker.exists())
        self.assertIn(BEGIN, self.crontab_text())

    def test_a_soft_resume_records_no_cont_at(self) -> None:
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="soft")
        proc = self.stub("resume", codes={"signal:CONT": 6})
        self.assertEqual(proc.returncode, 6)
        self.assertNotIn("cont_at", json.loads(self.marker.read_text(encoding="utf-8")))

    def test_a_stop_is_thawed_like_a_freeze(self) -> None:
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="stop")
        self.assertEqual(self.stub("resume").returncode, 0)
        self.assertEqual([argv[0] for argv, _ in self.calls()], ["signal", "thaw"])

    def test_a_soft_resume_continues_but_does_not_thaw(self) -> None:
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="soft")
        proc = self.stub("resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls(), [(["signal", "--all", "CONT"], True)])
        self.assertFalse(self.marker.exists())

    def test_a_marker_without_paused_at_thaws_since_it_was_written(self) -> None:
        self.write_marker(mode="freeze")
        since = self.written_at(2026, 11, 30, 8, 0, 0)
        self.assertEqual(self.stub("resume").returncode, 0)
        self.assertEqual(self.calls()[1][0][:3], ["thaw", "--since", since])

    def test_an_unreadable_marker_is_thawed_on_the_safe_side(self) -> None:
        """lease.paused_frozen() reads an unreadable marker as frozen; resume undoes it as one."""
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.marker.write_text("{not json", encoding="utf-8")
        since = self.written_at(2026, 11, 30, 9, 30, 0)
        self.assertEqual(self.stub("resume").returncode, 0)
        self.assertEqual(self.calls()[1][0][:3], ["thaw", "--since", since])

    def test_a_failed_thaw_keeps_the_loop_paused(self) -> None:
        """The agents run again (CONT came first), but their leases are not thawed: the marker
        stays, so the reaper still treats them as frozen, and the block stays out."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="freeze")
        proc = self.stub("resume", codes={"thaw": 6})
        self.assertEqual(proc.returncode, 6, proc.stdout)
        self.assertEqual([argv[:3] for argv, _ in self.calls()],
                         [["signal", "--all", "CONT"], ["thaw", "--since", "2026-12-01T10:00:00Z"]])
        self.assertTrue(self.marker.exists())
        self.assertNotIn(BEGIN, self.crontab_text())
        self.assertIn("stays paused", proc.stderr)

    def test_a_failed_continue_keeps_the_loop_paused(self) -> None:
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="freeze")
        proc = self.stub("resume", codes={"signal:CONT": 6})
        self.assertEqual(proc.returncode, 6, proc.stdout)
        self.assertEqual([argv for argv, _ in self.calls()], [["signal", "--all", "CONT"]],
                         "no thaw after a failed CONT")
        self.assertTrue(self.marker.exists())
        self.assertNotIn(BEGIN, self.crontab_text())
        self.assertIn("stays paused", proc.stderr)

    def test_a_marker_without_a_mode_is_a_soft_pause_and_is_not_thawed(self) -> None:
        """lease.pause_mode() reads a marker that names no mode as soft: nothing was frozen."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z")
        proc = self.stub("resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls(), [(["signal", "--all", "CONT"], True)])
        self.assertFalse(self.marker.exists())

    def test_an_unknown_mode_is_not_thawed(self) -> None:
        """Thaw only after freeze or stop (or an unreadable marker): what the reaper treats as
        frozen, and nothing else."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="sideways")
        self.assertEqual(self.stub("resume").returncode, 0)
        self.assertEqual([argv[0] for argv, _ in self.calls()], ["signal"])

    def test_a_failed_continue_without_a_marker_installs_nothing(self) -> None:
        """§7.5: a CONT failure skips the reinstall, paused or not."""
        proc = self.stub("resume", codes={"signal:CONT": 6})
        self.assertEqual(proc.returncode, 6, proc.stdout)
        self.assertNotIn(BEGIN, self.crontab_text())

    def test_a_pause_during_a_resume_waits_for_it(self) -> None:
        """OP-2: pause and resume hold locks/loop-pause.lock, so a freeze asked while a resume is
        between CONT and the removal of the marker runs after it, and wins."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="soft")
        env = dict(self.env, LEASE_STUB_CONT_DELAY_S="1.5")
        resume = subprocess.Popen(["bash", str(self.bin / "loop_pause.sh"), "resume"], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(resume.wait, 30)
        self.assertTrue(wait_for(lambda: ["signal", "--all", "CONT"] in
                                 [argv for argv, _ in self.calls()], timeout=10))
        paused = self.stub("pause", "--freeze")
        _out, err = resume.communicate(timeout=30)
        self.assertEqual(resume.returncode, 0, err)
        self.assertEqual(paused.returncode, 0, paused.stderr)
        self.assertIn('"mode": "freeze"', self.marker.read_text(encoding="utf-8"))
        self.assertNotIn(BEGIN, self.crontab_text(), "the freeze came last: the block stays out")
        self.assertEqual([argv for argv, _ in self.calls()],
                         [["signal", "--all", "CONT"], ["signal", "--all", "STOP"]])

    def test_resume_keeps_a_marker_that_changed_meanwhile(self) -> None:
        """OP-2: a writer that ignores the lock changes the marker while resume runs: resume
        re-reads it before the rm, keeps it, and leaves the block out."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="soft")
        newer = json.dumps({"paused_at": "2026-12-01T11:00:00Z", "mode": "freeze", "by": "someone"})
        proc = self.run_sh(self.bin / "loop_pause.sh", "resume",
                           env=dict(self.env, LEASE_STUB_CONT_WRITES=newer))
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(self.marker.read_text(encoding="utf-8").strip(), newer)
        self.assertNotIn(BEGIN, self.crontab_text())
        self.assertIn("changed", proc.stderr)

    def test_a_weaker_pause_signals_by_the_stronger_level(self) -> None:
        """OP-7: after --stop, a --freeze must not freeze agents that are terminating: the marker
        stays stop and the signal is stop's (TERM); a soft pause over a freeze re-sends STOP."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="stop")
        before = self.marker.read_text(encoding="utf-8")
        self.assertEqual(self.stub("pause", "--freeze").returncode, 0)
        self.assertEqual(self.marker.read_text(encoding="utf-8"), before)
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="freeze")
        self.assertEqual(self.stub("pause").returncode, 0)
        self.assertEqual([argv for argv, _ in self.calls()],
                         [["signal", "--all", "TERM"], ["signal", "--all", "STOP"]])

    def hold_the_pause_lock(self):
        """What a stuck pause or resume does: hold locks/loop-pause.lock (this test's own fd)."""
        lock = self.orch / "locks" / "loop-pause.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd

    def test_an_emergency_stop_does_not_wait_for_a_held_pause_lock(self) -> None:
        """NR-18: a stuck resume holds the pause lock; `pause --stop` waits for it only briefly,
        then stops anyway - the marker, the TERM - says it did not get the lock, and exits 1.
        A resume that wakes up later re-reads the marker and keeps it (OP-2)."""
        self.install()
        self.hold_the_pause_lock()
        started = time.monotonic()
        proc = self.stub("pause", "--stop")
        took = time.monotonic() - started
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertLess(took, 20, "the emergency stop waited like an ordinary pause")
        self.assertIn('"mode": "stop"', self.marker.read_text(encoding="utf-8"))
        self.assertEqual([argv for argv, _ in self.calls()], [["signal", "--all", "TERM"]])
        self.assertNotIn(BEGIN, self.crontab_text())
        self.assertIn("did not get", proc.stderr)

    def test_a_freeze_still_waits_for_the_pause_lock(self) -> None:
        """NR-18: only the emergency stop goes ahead without the lock: a freeze waits for it."""
        fd = self.hold_the_pause_lock()
        env = dict(self.env, LEASE_STUB_CODES="{}")
        freeze = subprocess.Popen(["bash", str(self.bin / "loop_pause.sh"), "pause", "--freeze"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(freeze.wait, 70)
        time.sleep(7)  # past the emergency stop's short wait
        self.assertIsNone(freeze.poll(), "the freeze went ahead without the lock")
        self.assertFalse(self.marker.exists())
        fcntl.flock(fd, fcntl.LOCK_UN)
        _out, err = freeze.communicate(timeout=30)
        self.assertEqual(freeze.returncode, 0, err)
        self.assertIn('"mode": "freeze"', self.marker.read_text(encoding="utf-8"))

    def test_a_freeze_that_missed_an_agent_keeps_the_pause(self) -> None:
        """OP-4: lease.py signal exits 1 for a refused signal and 6 for an unreadable slot; the
        pause stays, and its exit says what lease.py said."""
        for code in (1, 6):
            proc = self.stub("pause", "--freeze", codes={"signal:STOP": code})
            self.assertEqual(proc.returncode, code, proc.stdout)
            self.assertTrue(self.marker.exists())

    def test_a_refused_continue_keeps_the_marker_and_the_block_out(self) -> None:
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="freeze")
        proc = self.stub("resume", codes={"signal:CONT": 1})
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertTrue(self.marker.exists())
        self.assertNotIn(BEGIN, self.crontab_text())

    def test_a_crash_of_lease_py_is_a_failure_not_a_6(self) -> None:
        """A child's 6 propagates as 6; any other failure of lease.py is a real failure (1)."""
        self.write_marker(paused_at="2026-12-01T10:00:00Z", mode="freeze")
        proc = self.stub("resume", codes={"thaw": 1})
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertTrue(self.marker.exists())

    def test_each_level_of_pause_sends_its_signal(self) -> None:
        self.assertEqual(self.stub("pause").returncode, 0)
        self.assertEqual(self.calls(), [], "a soft pause signals nothing")
        self.assertEqual(self.stub("pause", "--freeze").returncode, 0)
        self.assertEqual(self.stub("pause", "--stop").returncode, 0)
        self.assertEqual([argv for argv, _ in self.calls()],
                         [["signal", "--all", "STOP"], ["signal", "--all", "TERM"]])

    def test_a_failed_freeze_is_relayed_and_the_pause_stays(self) -> None:
        self.install()
        proc = self.stub("pause", "--freeze", codes={"signal:STOP": 6})
        self.assertEqual(proc.returncode, 6, proc.stdout)
        self.assertIn('"mode": "freeze"', self.marker.read_text(encoding="utf-8"))
        self.assertNotIn(BEGIN, self.crontab_text(), "the pause itself happened")
        self.assertIn("NOT", proc.stderr)

    def test_status_shows_the_lease_list_and_relays_its_failure(self) -> None:
        proc = self.stub("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"(?m)^leases\s+stub list$")
        failed = self.stub("status", codes={"list": 6})
        self.assertEqual(failed.returncode, 6)
        self.assertEqual(failed.stdout.split()[0], "running")
        self.assertRegex(failed.stdout, r"(?m)^leases\s+unknown")
        quiet = self.stub("status", "--quiet", codes={"list": 6})
        self.assertEqual((quiet.returncode, quiet.stdout.strip()), (0, "running"))
        self.assertEqual([argv for argv, _ in self.calls()], [["list"], ["list"]])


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

    def test_the_register_holds_the_three_lanes_and_the_report(self) -> None:
        """docs/loop-v2.md §6.1, §7.5: one job per lane plus the daily report; the wave is gone."""
        self.assertEqual(sorted(self.register()), sorted(V2_JOBS))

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

    def test_the_installer_and_the_shared_reader_see_the_same_jobs(self) -> None:
        """m-9: install_crontab.sh reads bin/crons.txt with rules.parse_cron_register, the reader of
        the engine's validator: fed the same register, both give the same jobs, and both refuse
        the same broken lines with the same message."""
        if str(BIN) not in sys.path:
            sys.path.insert(0, str(BIN))
        import rules  # noqa: PLC0415

        def installer(text: str, at: int) -> subprocess.CompletedProcess:
            layout = self.tmp / f"bin-{at}"
            layout.mkdir()
            for name in ("install_crontab.sh", "paths.sh"):
                shutil.copy2(BIN / name, layout / name)
            (layout / "rules.py").symlink_to(BIN / "rules.py")
            (layout / "crons.txt").write_text(text, encoding="utf-8")
            return self.run_sh(layout / "install_crontab.sh", "--dry-run")

        tricky = ("# comments and blank lines are skipped\n\n"
                  '   woodwork-watch    "*/15 * * * *"    bin/watch.sh   \n'
                  "woodwork-report 0 16 * * * bin/report.sh\n"
                  'woodwork-gate-e2e "*/5  *  * * *" bin/gate_e2e_queue.sh\n')
        for at, text in enumerate((CRONS.read_text(encoding="utf-8"), tricky)):
            with self.subTest(register=at):
                proc = installer(text, at)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                jobs = []
                for line in proc.stdout.splitlines():
                    if line[:1].isdigit() or line[:1] == "*":
                        match = Crontab.LINE.match(line)
                        self.assertIsNotNone(match, line)
                        jobs.append((match["name"], match["schedule"], match["script"]))
                self.assertEqual(jobs, rules.parse_cron_register(text))
        broken = ('a "*/5 * * * *" bin/a.sh\na "*/5 * * * *" bin/b.sh\n',   # twice
                  'a "*/5 * * *" bin/a.sh\n',                               # four fields
                  'a "*/5 * * * *" /abs/a.sh\n',                            # absolute
                  'a "*/5 * * * * bin/a.sh\n',                              # an unbalanced quote
                  "# nothing but a comment\n")                              # no job
        for at, text in enumerate(broken, 2):
            with self.subTest(broken=text):
                with self.assertRaises(ValueError) as said:
                    rules.parse_cron_register(text)
                proc = installer(text, at)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertEqual(proc.stderr.strip(), str(said.exception))

    # CRLF lines, a form feed inside a line, trailing blank lines: none of it is ours to change.
    USER = b"# my jobs\r\n0 1 * * * /usr/bin/true\r\n30 2 * * * /usr/bin/backup\x0c--full\n\n\n"

    def test_remove_without_a_block_writes_nothing(self) -> None:
        """OP-10: no block of ours in the crontab: --remove leaves its bytes alone and says so."""
        self.crontab.write_bytes(self.USER)
        proc = self.install("--remove")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.crontab.read_bytes(), self.USER)
        self.assertIn("nothing to remove", proc.stdout)

    def test_install_then_remove_keeps_the_user_crontab_byte_for_byte(self) -> None:
        self.crontab.write_bytes(self.USER)
        self.assertEqual(self.install().returncode, 0)
        self.assertTrue(self.crontab.read_bytes().startswith(self.USER))
        self.assertEqual(self.install().returncode, 0, "a second install")
        self.assertEqual(self.install("--remove").returncode, 0)
        self.assertEqual(self.crontab.read_bytes(), self.USER)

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
        store.write_bytes(self.USER)  # OP-10 through the crontab command as well
        self.assertEqual(self.install(env=env).returncode, 0)
        self.assertEqual(self.install("--remove", env=env).returncode, 0)
        self.assertEqual(store.read_bytes(), self.USER)

    def test_the_block_carries_the_path_that_finds_the_tools(self) -> None:
        env = dict(self.env)
        env["PATH"] = "/opt/tools/bin:/usr/bin:/bin"
        self.assertEqual(self.install(env=env).returncode, 0)
        block = self.crontab_text()
        self.assertIn("PATH=/opt/tools/bin:/usr/bin:/bin", block)


class Crontab(Base):
    """The installed lines (docs/loop-v2.md §7.5): each job runs under a flock -n lock of its own
    (F22), and needs its script to exist, not to be executable (N8)."""

    LINE = re.compile(
        r"^(?P<schedule>\S+ \S+ \S+ \S+ \S+) cd (?P<dir>\S+) && "
        r"\{ \[ -f (?P<guarded>\S+) \] && flock -n -o (?P<lock>\S+) bash (?P<script>\S+); \} "
        r">> logs/cron-(?P<name>[a-z0-9-]+)\.log 2>&1$")

    def block_lines(self) -> list[str]:
        lines = self.crontab_text().splitlines()
        return lines[lines.index(BEGIN) + 1:lines.index(END)]

    def installed_jobs(self) -> list[str]:
        proc = self.install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [line for line in self.block_lines() if line[:1].isdigit() or line[:1] == "*"]

    def run_job(self, name: str) -> subprocess.CompletedProcess:
        """Run the installed line of job <name> as cron does: /bin/sh -c, the block's variables."""
        variables = dict(line.split("=", 1) for line in self.block_lines()
                         if re.match(r"^[A-Z_]+=", line))
        line = next(line for line in self.block_lines() if f"logs/cron-{name}.log" in line)
        command = line.split(None, 5)[5]
        env = {"HOME": str(self.tmp), "LOGNAME": "tester", **variables}
        return subprocess.run([variables["SHELL"], "-c", command], env=env, capture_output=True,
                              text=True, timeout=30)

    def fake_wrapper(self, script: str = "bin/watch.sh", mode: int = 0o644) -> Path:
        """A wrapper in the temp ORCH_DIR that leaves a file behind when it runs."""
        path = self.orch / script
        path.parent.mkdir(parents=True, exist_ok=True)
        ran = self.orch / f"ran-{path.stem}"
        path.write_text(f'printf "ran\\n" >> "$ORCH_DIR/{ran.name}"\n', encoding="utf-8")
        path.chmod(mode)
        return ran

    def test_every_line_is_wrapped_in_flock_n(self) -> None:
        """F22: an overlapping tick returns at once instead of running twice; one lock per job."""
        jobs = self.installed_jobs()
        self.assertEqual(len(jobs), len(V2_JOBS), jobs)
        locks = set()
        for line in jobs:
            match = self.LINE.match(line)
            self.assertIsNotNone(match, f"not the §7.5 line: {line}")
            self.assertEqual(match["dir"], str(self.orch))
            self.assertEqual(match["guarded"], match["script"])
            self.assertEqual(match["lock"], f"{self.orch}/locks/cron-{match['name']}.lock")
            locks.add(match["lock"])
        self.assertEqual(len(locks), len(jobs), "every job has a lock of its own")
        self.assertTrue((self.orch / "locks").is_dir(), "install creates locks/ for the flock files")

    def test_a_wrapper_without_its_mode_bit_still_runs(self) -> None:
        """N8: a wrapper committed as -rw-r--r-- must run, not be skipped in silence."""
        ran = self.fake_wrapper(mode=0o644)
        self.installed_jobs()
        self.run_job("woodwork-watch")
        self.assertTrue(ran.exists(), "the job skipped a wrapper that is not executable")
        self.assertTrue((self.orch / "logs" / "cron-woodwork-watch.log").exists())

    def test_a_held_cron_lock_skips_the_job_and_only_that_job(self) -> None:
        ran_watch = self.fake_wrapper("bin/watch.sh")
        ran_pipeline = self.fake_wrapper("bin/pipeline.sh")
        self.installed_jobs()
        fd = os.open(self.orch / "locks" / "cron-woodwork-watch.lock", os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the previous watch tick is still running
        started = time.monotonic()
        self.run_job("woodwork-watch")
        self.assertLess(time.monotonic() - started, 10, "flock -n waits for nobody")
        self.assertFalse(ran_watch.exists(), "a second watch tick ran while the first held the lock")
        self.run_job("woodwork-pipeline")
        self.assertTrue(ran_pipeline.exists(), "another job's lock blocked the pipeline")
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.run_job("woodwork-watch")
        self.assertTrue(ran_watch.exists(), "the lock was released and the job still did not run")

    def test_a_descendant_that_outlives_its_tick_does_not_hold_the_lock(self) -> None:
        """OP-9: flock -n -o - the lock is not handed to the job, so a process a wrapper leaves
        behind cannot make every later tick of its lane skip in silence."""
        wrapper = self.orch / "bin" / "watch.sh"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text('setsid sleep 5 </dev/null >/dev/null 2>&1 &\n'
                           'echo $! > "$ORCH_DIR/descendant.pid"\n'
                           'printf "ran\\n" >> "$ORCH_DIR/ran-watch"\n', encoding="utf-8")
        self.installed_jobs()
        self.run_job("woodwork-watch")
        pid = int((self.orch / "descendant.pid").read_text(encoding="utf-8"))
        self.addCleanup(kill_if_same, pid, start_time(pid))
        self.run_job("woodwork-watch")
        self.assertEqual((self.orch / "ran-watch").read_text(encoding="utf-8").count("ran"), 2,
                         "the second tick was skipped: a leftover process held the cron lock")

    def test_a_missing_script_is_a_silent_no_op(self) -> None:
        """A wrapper that has not landed yet costs nothing: no run, no error in the log."""
        self.installed_jobs()
        self.run_job("woodwork-report")
        log = self.orch / "logs" / "cron-woodwork-report.log"
        self.assertEqual(log.read_text(encoding="utf-8") if log.exists() else "", "")

    def test_the_block_holds_the_three_lanes_and_the_report_and_no_wave(self) -> None:
        found = []
        for line in self.installed_jobs():
            match = self.LINE.match(line)
            self.assertIsNotNone(match, line)
            found.append((match["name"], match["schedule"], match["script"]))
        self.assertEqual(sorted(found), sorted(V2_JOBS))
        self.assertNotIn("wave", self.crontab_text())

    def test_a_dry_run_creates_no_directory(self) -> None:
        self.assertEqual(self.install("--dry-run").returncode, 0)
        self.assertFalse((self.orch / "locks").exists())
        self.assertFalse((self.orch / "logs").exists())


class Pause(Base):
    NOTE = "paused: the lanes will run observe nodes only"

    def test_install_while_paused_warns(self) -> None:
        """F15, §6.11: the marker alone keeps the lanes to observe nodes, so a block installed
        while paused is allowed, and whoever installs it is told what it will do."""
        self.assertEqual(self.loop("pause").returncode, 0)
        proc = self.install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(self.NOTE, proc.stdout)
        self.assertIn(BEGIN, self.crontab_text())
        self.assertTrue(self.marker.exists(), "installing the block is not a resume")

    def test_install_while_running_says_nothing_of_a_pause(self) -> None:
        proc = self.install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("paused", proc.stdout + proc.stderr)


class Interlock(Base):
    """OP-1: ORCH_CRONTAB_FILE and CRONTAB are decided by PRESENCE. One that is set but empty (an
    unset shell variable, a failed mktemp) names nothing: exit 2 and nothing touched, in the
    installer and through it in loop_pause.sh. The fail-safe stub proves that no crontab ran."""

    def untouched(self) -> None:
        self.assertFalse(self.crontab.exists(), "the crontab file was written")
        self.assertFalse(self.marker.exists(), "the pause marker was written")
        self.assertFalse((self.orch / "logs").exists())
        self.assertFalse((self.orch / "locks").exists())

    def test_an_empty_orch_crontab_file_is_refused(self) -> None:
        env = dict(self.env, ORCH_CRONTAB_FILE="")
        for args in ((), ("--remove",), ("--status",), ("--dry-run",)):
            proc = self.install(*args, env=env)
            self.assertEqual(proc.returncode, 2, (args, proc.stdout, proc.stderr))
            self.assertIn("ORCH_CRONTAB_FILE", proc.stderr)
        self.untouched()

    def test_an_empty_crontab_is_refused(self) -> None:
        for keep_file in (False, True):
            env = dict(self.env, CRONTAB="")
            if not keep_file:
                env.pop("ORCH_CRONTAB_FILE")
            for args in ((), ("--remove",), ("--status",)):
                proc = self.install(*args, env=env)
                self.assertEqual(proc.returncode, 2, (keep_file, args, proc.stdout, proc.stderr))
                self.assertIn("CRONTAB", proc.stderr)
        self.untouched()

    def test_loop_pause_refuses_them_through_the_installer(self) -> None:
        for name in ("ORCH_CRONTAB_FILE", "CRONTAB"):
            env = dict(self.env, **{name: ""})
            for args in (("pause",), ("pause", "--freeze"), ("resume",), ("status",)):
                proc = self.run_sh(LOOP, *args, env=env)
                self.assertEqual(proc.returncode, 2, (name, args, proc.stdout, proc.stderr))
                self.assertIn(name, proc.stderr)
        self.untouched()


class Messages(Base):
    """OP-15: what the scripts say, and how they exit, matches what happened."""

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_a_failed_upgrade_says_the_pause_stays_as_it_was(self) -> None:
        self.assertEqual(self.loop("pause").returncode, 0)
        before = self.marker.read_text(encoding="utf-8")
        os.chmod(self.orch / "locks", 0o500)
        self.addCleanup(os.chmod, self.orch / "locks", 0o700)
        proc = self.loop("pause", "--freeze")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertNotIn("NOT paused", proc.stderr)
        self.assertIn("stays soft", proc.stderr)
        self.assertEqual(self.marker.read_text(encoding="utf-8"), before)

    def test_resume_shows_why_the_block_could_not_be_installed(self) -> None:
        spaced = self.tmp / "s p" / "orch"
        spaced.mkdir(parents=True)
        proc = self.run_sh(LOOP, "resume", env=dict(self.env, ORCH_DIR=str(spaced)))
        self.assertEqual(proc.returncode, 6, proc.stdout)
        self.assertIn("contains a space", proc.stderr, "the installer's own reason is shown")

    def test_status_is_6_when_the_crontab_cannot_be_read(self) -> None:
        broken = self.tmp / "crontab-broken"
        broken.write_text('#!/bin/sh\necho "crontab: cannot open the spool" >&2\nexit 1\n',
                          encoding="utf-8")
        broken.chmod(0o755)
        env = {k: v for k, v in self.env.items() if k != "ORCH_CRONTAB_FILE"}
        env["CRONTAB"] = str(broken)
        proc = self.run_sh(LOOP, "status", env=env)
        self.assertEqual(proc.returncode, 6, proc.stdout)
        self.assertRegex(proc.stdout, r"(?m)^crontab\s+unknown")

    def test_a_percent_sign_in_orch_dir_is_refused(self) -> None:
        """cron turns an unescaped % into a newline: such a path cannot be carried."""
        odd = self.tmp / "pct%x" / "orch"
        odd.mkdir(parents=True)
        env = dict(self.env, ORCH_DIR=str(odd))
        for args in ((), ("--dry-run",)):
            proc = self.install(*args, env=env)
            self.assertEqual(proc.returncode, 1, (args, proc.stdout))
            self.assertIn("%", proc.stderr)
        self.assertFalse(self.crontab.exists())


class CwdShadow(Base):
    """OP-16: the inline python3 blocks run isolated (-I): a module in the caller's current
    directory is never imported in place of the standard library's."""

    def setUp(self) -> None:
        super().setUp()
        self.cwd = self.tmp / "cwd"
        self.cwd.mkdir()
        for name in ("json", "shlex", "re"):
            (self.cwd / f"{name}.py").write_text(
                f'raise SystemExit("{name}.py of the current directory was imported")\n',
                encoding="utf-8")

    def run_in_cwd(self, script: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(script), *args], cwd=str(self.cwd), capture_output=True,
                              text=True, env=self.env, timeout=60)

    def test_the_installer_ignores_the_current_directory(self) -> None:
        for args in (("--dry-run",), ()):
            proc = self.run_in_cwd(INSTALL, *args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("was imported", proc.stderr)

    def test_loop_pause_ignores_the_current_directory(self) -> None:
        for args in (("pause", "--freeze"), ("status",), ("resume",)):
            proc = self.run_in_cwd(LOOP, *args)
            self.assertEqual(proc.returncode, 0, (args, proc.stderr))
            self.assertNotIn("was imported", proc.stderr)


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

    def test_the_pause_script_judges_no_process_itself(self) -> None:
        """F33: no process is judged here, by its directory or otherwise, and nothing is
        signalled here: lease.py checks the identity and signals the lease's group."""
        source = LOOP.read_text(encoding="utf-8")
        for pattern in (r"/proc", r"\bcwd\b", r"readlink", r"os\.kill", r"\bkillpg\b",
                        r"pidfd_send_signal", r"(?m)^\s*kill\b", r"\bkill\s+-"):
            self.assertIsNone(re.search(pattern, source), f"loop_pause.sh must not use {pattern}")
        for call in ("signal --all STOP", "signal --all TERM", "signal --all CONT", "thaw --since"):
            self.assertIn(call, source)

    def test_the_pause_script_never_uses_a_blunt_kill(self) -> None:
        source = LOOP.read_text(encoding="utf-8")
        for pattern in (r"\bpkill\b", r"\bkillall\b", r"kill\s+-9", r"SIGKILL", r"-KILL"):
            self.assertIsNone(re.search(pattern, source), f"loop_pause.sh must not use {pattern}")


if __name__ == "__main__":
    unittest.main()
