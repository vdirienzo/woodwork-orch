"""Tests for bin/lease.py - agent leases in state/slots/<n>.json (docs/loop-v2.md §3.1).

Every test runs in its own TemporaryDirectory with ORCH_DIR pointing at it. Identities are injected
by replacing lease.proc_start / lease.proc_pgid / lease.boot_id; the signal tests use only
processes this test spawned itself (sleep, bash), each in its own session, and kill them on cleanup.
Nothing here touches the network.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEASE_PY = ROOT / "bin" / "lease.py"
sys.path.insert(0, str(ROOT / "bin"))
import lease  # noqa: E402  the module under test
import state as st  # noqa: E402

NOW = 1_800_000_000.0  # a fixed clock for the logic tests


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def proc_state(pid: int) -> str | None:
    """The state letter of /proc/<pid>/stat ('S' asleep, 'T' stopped), None when gone."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return text.rsplit(")", 1)[1].split()[0]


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
        self._saved = {k: os.environ.get(k) for k in ("ORCH_DIR", "LEASE_TTL_S", "LEASE_BIND_S",
                                                       "SLOTS")}
        for key in self._saved:
            os.environ.pop(key, None)
        os.environ["ORCH_DIR"] = str(self.orch)
        self.addCleanup(self._restore)
        self.assertEqual(Path(st.root()).resolve(), self.orch.resolve(),
                         "ORCH_DIR is not the temp dir: refusing to run")
        # injected identities: one fake process table per test
        self.procs: dict[int, int] = {}          # pid -> start time
        self.pgids: dict[int, int] = {}
        self.boot = "boot-A"
        self._real = (lease.proc_start, lease.proc_pgid, lease.boot_id)
        self.addCleanup(self._unfake)

    def _restore(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def fake(self) -> None:
        lease.proc_start = lambda pid: self.procs.get(pid)
        lease.proc_pgid = lambda pid: self.pgids.get(pid)
        lease.boot_id = lambda: self.boot

    def _unfake(self) -> None:
        lease.proc_start, lease.proc_pgid, lease.boot_id = self._real

    def slot(self, n: int) -> dict:
        return json.loads((self.orch / "state" / "slots" / f"{n}.json").read_text())

    def history(self) -> list[dict]:
        p = self.orch / "history.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def spawn(self, argv: list[str]) -> subprocess.Popen:
        child = subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(self._kill, child)
        self.assertTrue(wait_for(lambda: proc_state(child.pid) is not None))
        return child

    @staticmethod
    def _kill(child: subprocess.Popen) -> None:
        try:
            os.killpg(child.pid, signal.SIGCONT)
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        child.wait(timeout=10)

    def bound_lease(self, target: int, **over) -> dict:
        """A lease that names this (real) process, as the wrapper would have bound it."""
        base = {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-1-fix-0000",
                "holder": {"subject": "pr-1", "node": "fix"}, **lease.identity(target),
                "heartbeat": iso(time.time()), "ttl_s": 180,
                "deadline": iso(time.time() + 3600)}
        base.update(over)
        return base


class Proc(Base):
    def test_proc_start_is_field_22_of_this_process(self):
        text = Path(f"/proc/{os.getpid()}/stat").read_text()
        want = int(text.rsplit(")", 1)[1].split()[19])
        self.assertEqual(lease.proc_start(os.getpid()), want)
        self.assertEqual(lease.proc_pgid(os.getpid()), os.getpgid(0))

    def test_a_command_name_with_spaces_and_parentheses_is_parsed(self):
        stat = "4242 (my (odd) name) S 1 4242 4242 0 -1 4194560 1 0 0 0 0 0 0 0 20 0 1 0 98765 0"
        fields = lease.parse_stat(stat)
        self.assertEqual(fields["pgrp"], 4242)
        self.assertEqual(fields["starttime"], 98765)

    def test_a_dead_pid_has_no_start_time(self):
        child = subprocess.Popen(["true"])
        child.wait(timeout=10)
        if proc_state(child.pid) is None:  # (unless the pid was reused in between)
            self.assertIsNone(lease.proc_start(child.pid))
        self.assertIsNone(lease.proc_start(2 ** 22 + 12345))

    def test_boot_id_and_identity(self):
        self.assertTrue(lease.boot_id())
        ident = lease.identity()
        self.assertEqual(ident["pid"], os.getpid())
        self.assertEqual(ident["pid_start"], lease.proc_start(os.getpid()))
        self.assertEqual(ident["boot_id"], lease.boot_id())


class Acquire(Base):
    def test_at_most_slots_leases_and_one_per_subject(self):
        """F48: only agent leases count, at most SLOTS of them, one per subject."""
        first = lease.acquire("pr-340", "fix", 2, 600, visit=3, now=NOW)
        self.assertEqual(first["n"], 1)
        self.assertEqual(first["state"], "leased")
        self.assertEqual(first["holder"]["subject"], "pr-340")
        self.assertEqual(first["holder"]["visit"], 3)
        self.assertIsNone(first["pid"])
        with self.assertRaises(lease.NoSlot) as e:
            lease.acquire("pr-340", "fix", 2, 600, now=NOW)
        self.assertIn("already holds slot 1", e.exception.reason)
        second = lease.acquire("pr-341", "fix", 2, 600, now=NOW)
        self.assertEqual(second["n"], 2)
        with self.assertRaises(lease.NoSlot) as e:
            lease.acquire("pr-342", "fix", 2, 600, now=NOW)
        self.assertIn("no free slot", e.exception.reason)
        self.assertEqual(self.slot(1)["lease"], first["lease"])

    def test_the_lease_fields_and_its_id(self):
        os.environ["LEASE_TTL_S"] = "99"
        os.environ["LEASE_BIND_S"] = "7"
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        self.assertRegex(got["lease"], r"^L\d{8}T\d{6}-pr-340-fix-[0-9a-f]{4}$")
        self.assertTrue(st.valid_name("results/" + got["lease"]))
        self.assertEqual(got["result"], "results/" + got["lease"])
        self.assertEqual(got["ttl_s"], 99)
        self.assertEqual(got["acquired_at"], iso(NOW))
        self.assertEqual(got["heartbeat"], iso(NOW))
        self.assertEqual(got["bind_by"], iso(NOW + 7))
        self.assertEqual(got["deadline"], iso(NOW + 600))
        self.assertEqual(got["schema"], 2)
        self.assertEqual(self.history()[-1]["action"], "lease:acquire")

    def test_a_v1_slot_file_is_never_acquirable(self):
        st.write("slots/1", {"n": 1, "state": "idle", "branch": "fix/259-runner-pitch"})
        with self.assertRaises(lease.NoSlot) as e:
            lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        self.assertIn("v1 slot", e.exception.reason)
        self.assertEqual(self.slot(1)["branch"], "fix/259-runner-pitch", "a v1 file is never touched")

    def test_a_lease_beyond_slots_still_counts(self):
        """SLOTS shrank from 2 to 1 while slot 2 was leased: the limit still holds."""
        lease.acquire("pr-1", "fix", 2, 600, now=NOW)
        lease.acquire("pr-2", "fix", 2, 600, now=NOW)
        lease.release(self.slot(1)["lease"], "DONE")
        with self.assertRaises(lease.NoSlot):
            lease.acquire("pr-3", "fix", 1, 600, now=NOW)

    def test_a_free_slot_is_reused_lowest_first(self):
        one = lease.acquire("pr-1", "fix", 2, 600, now=NOW)
        lease.acquire("pr-2", "fix", 2, 600, now=NOW)
        lease.release(one["lease"], "DONE")
        self.assertEqual(lease.acquire("pr-3", "fix", 2, 600, now=NOW)["n"], 1)

    def test_a_subject_or_node_that_cannot_name_a_result_is_refused(self):
        for subject, node in (("pr 1", "fix"), ("pr-1", "fi/x"), ("", "fix")):
            with self.assertRaises(ValueError):
                lease.acquire(subject, node, 1, 600, now=NOW)


class AcquireUnreadable(Base):
    def test_no_lease_is_granted_while_a_slot_file_is_unreadable(self):
        """M-10 (round 2a): with SLOTS=2, slot 1 holding pr-340's fix became unreadable, and
        slot 2 went to pr-340 again - two agents in one worktree. An unknown holder never
        yields a second agent: nothing is granted, for any subject."""
        lease.acquire("pr-340", "fix", 2, 600)
        (self.orch / "state" / "slots" / "1.json").write_text("{torn", encoding="utf-8")
        for subject in ("pr-340", "pr-341"):
            with self.assertRaises(lease.SlotUnreadable) as e:
                lease.acquire(subject, "fix", 2, 600)
            self.assertIsInstance(e.exception, lease.NoSlot, "callers that skip on NoSlot still skip")
            self.assertIn("slots/1", str(e.exception.reason))
        self.assertFalse((self.orch / "state" / "slots" / "2.json").exists(), "nothing granted")


class MalformedSlot(Base):
    def test_a_slot_whose_holder_is_not_an_object_is_unreadable(self):
        """QA's k19: a slot that parses but whose `holder` is a string made lease.acquire raise
        AttributeError. A malformed slot is an unreadable one: no lease for anybody, and the
        CLI's signal exits 6 for it; nothing raises anything else."""
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-340-fix-0000",
                             "holder": "pr-340", "pid": 12345}, "test:torn")
        with self.assertRaises(lease.SlotUnreadable):
            lease.acquire("pr-341", "fix", 2, 600)
        self.assertEqual(lease.main(["signal", "--all", "CONT"]), 6)
        self.assertEqual(lease.thaw(iso(NOW), now=NOW + 10), [])
        self.assertIsNone(lease.drain(1, "no-heartbeat", now=NOW))
        self.assertEqual(lease.leases()[1]["state"], "unreadable")


class BindHeartbeatRelease(Base):
    def test_bind_records_the_identity_and_is_idempotent(self):
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        bound = lease.bind(got["lease"])
        self.assertEqual(bound["pid"], os.getpid())
        self.assertEqual(bound["pid_start"], lease.proc_start(os.getpid()))
        self.assertEqual(bound["boot_id"], lease.boot_id())
        self.assertEqual(bound["pgid"], os.getpgid(0))
        self.assertTrue(bound["started_at"])
        self.assertEqual(lease.bind(got["lease"])["pid"], os.getpid())

    def test_bind_to_another_identity_or_an_unknown_lease_is_lost(self):
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        lease.bind(got["lease"])
        child = self.spawn(["sleep", "30"])
        with self.assertRaises(lease.LeaseLost):
            lease.bind(got["lease"], pid=child.pid)
        with self.assertRaises(lease.LeaseLost):
            lease.bind("L00000000T000000-nobody-fix-0000")

    def test_heartbeat_is_quiet_and_lost_after_release(self):
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        lines = len(self.history())
        hb = lease.heartbeat(got["lease"], now=NOW + 42)
        self.assertEqual(hb["heartbeat"], iso(NOW + 42))
        self.assertEqual(len(self.history()), lines, "a heartbeat writes no history line")
        self.assertEqual(lease.release(got["lease"], "DONE")["state"], "free")
        with self.assertRaises(lease.LeaseLost):
            lease.heartbeat(got["lease"], now=NOW + 60)

    def test_a_draining_lease_cannot_heartbeat(self):
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        doc = self.slot(1)
        doc["state"] = "draining"
        st.write("slots/1", doc)
        with self.assertRaises(lease.LeaseLost):
            lease.heartbeat(got["lease"], now=NOW + 1)

    def test_release_frees_the_slot_and_is_idempotent(self):
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        freed = lease.release(got["lease"], "DONE")
        self.assertEqual(freed, self.slot(1))
        self.assertEqual(freed["state"], "free")
        self.assertEqual(freed["last"]["lease"], got["lease"])
        self.assertEqual(freed["last"]["outcome"], "DONE")
        self.assertEqual(freed["last"]["holder"]["subject"], "pr-340")
        lines = len(self.history())
        self.assertIsNone(lease.release(got["lease"], "DONE"))
        self.assertIsNone(lease.release("L-unknown", "DONE"))
        self.assertEqual(len(self.history()), lines, "an idempotent release writes nothing")


class Expired(Base):
    def lease_at(self, **over) -> dict:
        base = {"schema": 2, "n": 1, "state": "leased", "lease": "L1", "pid": 4242, "pgid": 4242,
                "pid_start": 777, "boot_id": "boot-A", "bind_by": iso(NOW - 100),
                "heartbeat": iso(NOW - 10), "ttl_s": 180, "deadline": iso(NOW + 3600)}
        base.update(over)
        return base

    def setUp(self) -> None:
        super().setUp()
        self.fake()
        self.procs[4242] = 777

    def test_a_live_lease_is_not_expired(self):
        self.assertIsNone(lease.expired(self.lease_at(), NOW))

    def test_a_free_slot_and_a_v1_file_are_never_expired(self):
        self.assertIsNone(lease.expired({"schema": 2, "state": "free"}, NOW))
        self.assertIsNone(lease.expired({"n": 1, "state": "working", "pid": 4242}, NOW))

    def test_reboot(self):
        self.boot = "boot-B"
        self.assertEqual(lease.expired(self.lease_at(), NOW), "reboot")

    def test_pid_gone(self):
        del self.procs[4242]
        self.assertEqual(lease.expired(self.lease_at(), NOW), "pid-gone")

    def test_pid_reused(self):
        self.procs[4242] = 778
        self.assertEqual(lease.expired(self.lease_at(), NOW), "pid-reused")

    def test_unbound(self):
        unbound = self.lease_at(pid=None, pgid=None, pid_start=None, bind_by=iso(NOW + 30))
        self.assertIsNone(lease.expired(unbound, NOW))
        self.assertEqual(lease.expired(unbound, NOW + 31), "unbound")

    def test_no_heartbeat_and_deadline(self):
        self.assertEqual(lease.expired(self.lease_at(heartbeat=iso(NOW - 181)), NOW), "no-heartbeat")
        self.assertEqual(lease.expired(self.lease_at(deadline=iso(NOW - 1)), NOW), "deadline")

    def test_a_frozen_agent_is_not_reaped_for_silence_but_is_for_death(self):
        silent = self.lease_at(heartbeat=iso(NOW - 999), deadline=iso(NOW - 1))
        self.assertIsNone(lease.expired(silent, NOW, frozen=True))
        del self.procs[4242]
        self.assertEqual(lease.expired(silent, NOW, frozen=True), "pid-gone")

    def test_identity_matches(self):
        self.assertIs(lease.identity_matches(self.lease_at()), True)
        self.procs[4242] = 1
        self.assertIs(lease.identity_matches(self.lease_at()), False)
        self.assertIsNone(lease.identity_matches(self.lease_at(pid=None)))
        self.boot = "boot-B"
        self.assertIs(lease.identity_matches(self.lease_at()), False)


class Signal(Base):
    def test_the_group_is_signalled_when_the_lease_leads_it(self):
        """F33: cargo/rustc children stop with the agent, because the whole group is signalled."""
        leader = self.spawn(["bash", "-c", "sleep 30 & sleep 30 & wait"])
        self.assertTrue(wait_for(lambda: len(self.group(leader.pid)) >= 3))
        doc = self.bound_lease(leader.pid)
        self.assertEqual(lease.signal(doc, signal.SIGSTOP), "signalled-group")
        self.assertTrue(wait_for(lambda: all(proc_state(p) == "T" for p in self.group(leader.pid))))
        self.assertEqual(lease.signal(doc, signal.SIGCONT), "signalled-group")
        self.assertTrue(wait_for(lambda: all(proc_state(p) != "T" for p in self.group(leader.pid))))

    def test_a_process_that_does_not_lead_its_group_gets_only_its_own_signal(self):
        leader = self.spawn(["bash", "-c", "sleep 30 & wait"])
        self.assertTrue(wait_for(lambda: len(self.group(leader.pid)) >= 2))
        member = next(p for p in self.group(leader.pid) if p != leader.pid)
        doc = self.bound_lease(member, pgid=leader.pid)
        self.assertEqual(lease.signal(doc, signal.SIGSTOP), "signalled-pid")
        self.assertTrue(wait_for(lambda: proc_state(member) == "T"))
        self.assertNotEqual(proc_state(leader.pid), "T", "the leader was not part of the lease")
        lease.signal(doc, signal.SIGCONT)

    def test_a_reused_pid_is_refused(self):
        """F33: a pid whose start time is not the lease's is somebody else's process."""
        child = self.spawn(["sleep", "30"])
        doc = self.bound_lease(child.pid)
        doc["pid_start"] -= 1
        got = lease.signal(doc, signal.SIGSTOP)
        self.assertTrue(got.startswith("refused:"), got)
        time.sleep(0.1)
        self.assertNotEqual(proc_state(child.pid), "T", "a refused signal was delivered")

    def test_another_boot_or_a_dead_pid_is_gone(self):
        child = self.spawn(["sleep", "30"])
        doc = self.bound_lease(child.pid, boot_id="another-boot")
        self.assertEqual(lease.signal(doc, signal.SIGSTOP), "gone")
        dead = subprocess.Popen(["true"])
        dead.wait(timeout=10)
        got = lease.signal(self.bound_lease(child.pid, pid=dead.pid, pid_start=1), signal.SIGSTOP)
        self.assertTrue(got == "gone" or got.startswith("refused:"), got)
        self.assertNotEqual(proc_state(child.pid), "T")

    def test_pid_1_this_process_and_an_unbound_lease_are_refused(self):
        self.assertTrue(lease.signal(self.bound_lease(1), signal.SIGCONT).startswith("refused:"))
        self.assertTrue(lease.signal(self.bound_lease(os.getpid()),
                                     signal.SIGCONT).startswith("refused:"))
        self.assertTrue(lease.signal({"schema": 2, "state": "leased", "pid": None},
                                     signal.SIGCONT).startswith("refused:"))

    def test_start_time_fallback_without_pidfd(self):
        """D5: where pidfd_open is missing or refused, the start-time check still guards."""
        child = self.spawn(["sleep", "30"])
        real = lease._pidfd_open

        def refuse(pid):
            raise OSError(38, "Function not implemented")
        lease._pidfd_open = refuse
        self.addCleanup(setattr, lease, "_pidfd_open", real)
        doc = self.bound_lease(child.pid)
        self.assertEqual(lease.signal(doc, signal.SIGSTOP), "signalled-group")
        self.assertTrue(wait_for(lambda: proc_state(child.pid) == "T"))
        doc["pid_start"] += 1
        self.assertTrue(lease.signal(doc, signal.SIGCONT).startswith("refused:"))
        self.assertEqual(proc_state(child.pid), "T", "the fallback still refuses a wrong identity")

    def test_sigterm_is_followed_by_sigcont(self):
        """A stopped process acts on SIGTERM only once continued: stop then terminate works."""
        child = self.spawn(["sleep", "30"])
        doc = self.bound_lease(child.pid)
        lease.signal(doc, signal.SIGSTOP)
        self.assertTrue(wait_for(lambda: proc_state(child.pid) == "T"))
        self.assertEqual(lease.signal(doc, signal.SIGTERM), "signalled-group")
        child.wait(timeout=10)
        self.assertEqual(child.returncode, -signal.SIGTERM)

    def test_a_pid_reused_between_the_check_and_the_pidfd_open_is_refused(self):
        """FD-6 (F33): the identity is checked again once the pidfd is open; a pid that names
        another process by then is refused, and nothing is signalled."""
        child = self.spawn(["sleep", "30"])
        doc = self.bound_lease(child.pid)
        real_open, real_start = lease._pidfd_open, lease.proc_start
        self.addCleanup(setattr, lease, "_pidfd_open", real_open)
        self.addCleanup(setattr, lease, "proc_start", real_start)

        def reused_open(pid):
            fd = real_open(pid)
            lease.proc_start = lambda p: (real_start(p) or 0) + 1   # the pid names a new start now
            return fd
        lease._pidfd_open = reused_open
        got = lease.signal(doc, signal.SIGSTOP)
        self.assertTrue(got.startswith("refused:not ours"), got)
        time.sleep(0.1)
        self.assertNotEqual(proc_state(child.pid), "T", "the re-check let the signal through")

    def test_the_stopped_orphans_of_a_dead_group_leader_are_continued(self):
        """OP-8: a frozen group whose leader dies keeps its other members stopped; the CONT must
        reach them, members of the lease's own session only, never a process started later."""
        leader = self.spawn([sys.executable, "-c",
                             "import subprocess, sys, time\n"
                             "p = subprocess.Popen(['sleep', '30'])\n"
                             "print(p.pid, flush=True)\n"
                             "time.sleep(30)\n"])
        self.assertTrue(wait_for(lambda: len(self.group(leader.pid)) >= 2))
        member = next(p for p in self.group(leader.pid) if p != leader.pid)
        member_start = lease.proc_start(member)
        self.addCleanup(self._kill_if_ours, member, member_start)
        doc = self.bound_lease(leader.pid)
        self.assertEqual(lease.signal(doc, signal.SIGSTOP), "signalled-group")
        self.assertTrue(wait_for(lambda: proc_state(member) == "T"))
        os.kill(leader.pid, signal.SIGKILL)                 # our own child, as the OOM killer would
        leader.wait(timeout=10)
        self.assertEqual(proc_state(member), "T", "the orphan stays stopped by itself")
        self.assertEqual(lease.signal(doc, signal.SIGCONT), "gone",
                         "without a bound the orphans are never reached")
        too_early = time.time() - 3600                   # every member started after this bound
        self.assertEqual(lease.signal(doc, signal.SIGCONT, orphans_started_before=too_early), "gone")
        got = lease.signal(doc, signal.SIGCONT, orphans_started_before=time.time() + 5)
        self.assertEqual(got, "signalled-orphans:1")
        self.assertTrue(wait_for(lambda: proc_state(member) not in ("T", None)))

    @staticmethod
    def _kill_if_ours(pid: int, start) -> None:
        if start is not None and lease.proc_start(pid) == start:
            try:
                os.kill(pid, signal.SIGCONT)
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    @staticmethod
    def group(pgid: int) -> list[int]:
        out = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    fields = lease.parse_stat((entry / "stat").read_text())
                except OSError:
                    continue
                if fields and fields["pgrp"] == pgid and fields["state"] != "Z":
                    out.append(int(entry.name))
        return out


class Thaw(Base):
    def test_thaw_renews_the_heartbeat_and_extends_the_deadline_by_the_frozen_time(self):
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        touched = lease.thaw(iso(NOW + 100), now=NOW + 400)
        self.assertEqual(touched, [got["lease"]])
        doc = self.slot(1)
        self.assertEqual(doc["heartbeat"], iso(NOW + 400))
        self.assertEqual(doc["deadline"], iso(NOW + 600 + 300))

    def test_a_draining_lease_keeps_its_grace(self):
        """FD-5: a slot the reaper set draining before the freeze gets its draining_since moved by
        the frozen time, so the continued wrapper still has REAP_GRACE_S to write its result."""
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        doc = self.slot(1)
        doc.update(state="draining", draining_since=iso(NOW + 90))
        st.write("slots/1", doc, "test:drain")
        touched = lease.thaw(iso(NOW + 100), now=NOW + 400)
        self.assertEqual(touched, [got["lease"]])
        after = self.slot(1)
        self.assertEqual(after["draining_since"], iso(NOW + 90 + 300))
        self.assertEqual(after["heartbeat"], iso(NOW + 400))

    def test_thaw_gives_up_on_a_held_state_lock_after_its_wait(self):
        """QA-I-41: a wrapper frozen inside its heartbeat transaction keeps locks/state.lock.
        `lease.py thaw` waits THAW_LOCK_WAIT_S at most, then exits 6 - resume sends its CONT
        first and stays paused if the thaw still cannot run, but never hangs."""
        lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        ready = self.tmp / "holder.ready"
        code = ("import fcntl, sys, time\n"
                "fh = open(%r, 'a+'); fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
                "open(%r, 'w').close(); time.sleep(30)\n") % (
            str(self.orch / "locks" / "state.lock"), str(ready))
        holder = subprocess.Popen([sys.executable, "-c", code])
        self.addCleanup(self._end, holder)
        self.assertTrue(wait_for(ready.exists, 10))
        t0 = time.monotonic()
        with self.assertRaises(st.StateError):
            lease.thaw(iso(NOW + 100), now=NOW + 400, lock_wait_s=0.5)
        self.assertLess(time.monotonic() - t0, 5)
        env = dict(os.environ, ORCH_DIR=str(self.orch), THAW_LOCK_WAIT_S="0.5")
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, str(LEASE_PY), "thaw", "--since", iso(NOW + 100)],
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertLess(time.monotonic() - t0, 10, "the CLI gave up too")
        self.assertGreater(lease.THAW_LOCK_WAIT_S, 0)

    @staticmethod
    def _end(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(30)

    def test_the_frozen_time_ends_at_the_cont(self):
        """NR-14: resume sends its CONT first; when its thaw gives up and a retry thaws later, the
        agents have run since the CONT. `until` (the first CONT) ends the frozen time: 600 s
        frozen credits 600 s, never the 614 s up to the retry."""
        lease.acquire("pr-340", "fix", 1, 3600, now=NOW)
        lease.thaw(iso(NOW), now=NOW + 614, until=NOW + 600)
        self.assertEqual(self.slot(1)["deadline"], iso(NOW + 3600 + 600))
        self.assertEqual(self.slot(1)["heartbeat"], iso(NOW + 614))
        env = dict(os.environ, ORCH_DIR=str(self.orch))
        r = subprocess.run([sys.executable, str(LEASE_PY), "thaw", "--since", iso(NOW),
                            "--until", iso(NOW + 600)], capture_output=True, text=True, env=env,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.slot(1)["deadline"], iso(NOW + 3600 + 600), "counted once")

    def test_thawing_twice_extends_once(self):
        """Ops: a resume retried after a failed CONT must not extend the deadlines twice. The
        thaw records the `since` it applied; a second thaw for the same pause adds only the time
        frozen since the first one (none, at the same instant)."""
        lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        lease.thaw(iso(NOW + 100), now=NOW + 400)
        lines = len(self.history())
        lease.thaw(iso(NOW + 100), now=NOW + 400)
        doc = self.slot(1)
        self.assertEqual(doc["deadline"], iso(NOW + 600 + 300), "thawed twice, extended once")
        self.assertEqual(doc["thaw"], {"since": iso(NOW + 100), "at": iso(NOW + 400)})
        self.assertEqual(len(self.history()), lines, "an idempotent thaw writes nothing")
        lease.thaw(iso(NOW + 100), now=NOW + 500)          # retried 100 s later, still frozen
        doc = self.slot(1)
        self.assertEqual(doc["deadline"], iso(NOW + 600 + 400), "the whole pause, counted once")
        self.assertEqual(doc["heartbeat"], iso(NOW + 500))

    def test_a_new_pause_is_thawed_from_its_own_since(self):
        lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        lease.thaw(iso(NOW + 100), now=NOW + 400)          # pause 1: +300
        lease.thaw(iso(NOW + 1000), now=NOW + 1050)        # pause 2: +50
        self.assertEqual(self.slot(1)["deadline"], iso(NOW + 600 + 350))


class Cli(Base):
    def cli(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, ORCH_DIR=str(self.orch))
        return subprocess.run([sys.executable, str(LEASE_PY), *args], capture_output=True,
                              text=True, env=env, timeout=60)

    def test_list_and_expired_as_json(self):
        got = lease.acquire("pr-340", "fix", 1, 600)
        r = self.cli("list", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        listed = json.loads(r.stdout)
        self.assertEqual(listed["1"]["lease"], got["lease"])
        r = self.cli("expired", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {})  # bound_by is a minute away: not expired yet

    def test_signal_one_slot_and_usage_errors(self):
        child = self.spawn(["sleep", "30"])
        got = lease.acquire("pr-340", "fix", 1, 600)
        lease.bind(got["lease"], pid=child.pid)
        r = self.cli("signal", "--slot", "1", "STOP")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("signalled-group", r.stdout)
        self.assertTrue(wait_for(lambda: proc_state(child.pid) == "T"))
        r = self.cli("signal", "--all", "CONT")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(wait_for(lambda: proc_state(child.pid) != "T"))
        for bad in ((), ("signal",), ("signal", "--all", "HUP"), ("thaw",), ("nope",)):
            self.assertEqual(self.cli(*bad).returncode, 2, bad)

    def test_signal_signals_the_readable_leases_then_exits_6_for_an_unreadable_slot(self):
        """OP-4/FD-4: an unreadable slot was skipped and the exit was 0 ("no lease to signal")."""
        child = self.spawn(["sleep", "30"])
        got = lease.acquire("pr-340", "fix", 2, 600)
        lease.bind(got["lease"], pid=child.pid)
        (self.orch / "state" / "slots" / "2.json").write_text("{nope", encoding="utf-8")
        r = self.cli("signal", "--all", "STOP")
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn("slot 2: unreadable", r.stdout)
        self.assertTrue(wait_for(lambda: proc_state(child.pid) == "T"), "the readable one was signalled")
        self.assertEqual(self.cli("signal", "--slot", "2", "CONT").returncode, 6)
        self.assertEqual(self.cli("signal", "--slot", "1", "CONT").returncode, 0)

    def test_signal_exits_1_when_a_signal_is_refused(self):
        """OP-4/FD-4: a CONT the kernel refuses (EPERM) or an identity /proc cannot tell is a
        failure the caller must see (loop_pause.sh keeps its marker on it)."""
        child = self.spawn(["sleep", "30"])
        got = lease.acquire("pr-340", "fix", 1, 600)
        lease.bind(got["lease"], pid=child.pid)
        real = os.killpg

        def eperm(*args):
            raise PermissionError(1, "Operation not permitted")
        os.killpg = eperm
        try:
            self.assertEqual(lease.main(["signal", "--all", "CONT"]), 1)
        finally:
            os.killpg = real
        self.fake()
        self.boot = None                                   # no boot id: the identity is unknown
        self.assertEqual(lease.main(["signal", "--all", "CONT"]), 1)

    def test_gone_and_not_ours_are_not_failures(self):
        got = lease.acquire("pr-340", "fix", 1, 600)
        dead = subprocess.Popen(["true"])
        dead.wait(timeout=10)
        lease.bind(got["lease"], pid=os.getpid())
        doc = self.slot(1)
        doc.update(pid=dead.pid, pgid=dead.pid, pid_start=1)   # its process is gone
        st.write("slots/1", doc, "test:gone")
        self.assertEqual(lease.main(["signal", "--all", "CONT"]), 0)
        child = self.spawn(["sleep", "30"])
        doc.update(pid=child.pid, pgid=child.pid, pid_start=lease.proc_start(child.pid) + 1)
        st.write("slots/1", doc, "test:reused")                # a reused pid: not ours
        self.assertEqual(lease.main(["signal", "--all", "STOP"]), 0)
        self.assertNotEqual(proc_state(child.pid), "T")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads mode-000 dirs")
    def test_an_unreadable_slots_directory_is_6_not_a_traceback(self):
        """Ops' finding: list/signal/thaw exited 1 with a PermissionError traceback."""
        lease.acquire("pr-340", "fix", 1, 600)
        slots = self.orch / "state" / "slots"
        slots.chmod(0)
        self.addCleanup(slots.chmod, 0o755)
        for args in (("list",), ("expired",), ("signal", "--all", "CONT"),
                     ("thaw", "--since", iso(time.time() - 60))):
            r = self.cli(*args)
            self.assertEqual(r.returncode, 6, (args, r.stderr))
            self.assertNotIn("Traceback", r.stderr, args)

    def test_an_unreadable_slot_is_listed_as_unreadable(self):
        (self.orch / "state" / "slots").mkdir(parents=True)
        (self.orch / "state" / "slots" / "1.json").write_text("{nope", encoding="utf-8")
        r = self.cli("list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("unreadable", r.stdout)



class Paused(Base):
    def test_the_pause_marker_freezes_the_reaper_only_in_freeze_or_stop(self):
        locks = self.orch / "locks"
        locks.mkdir()
        self.assertFalse(lease.paused_frozen())
        for mode, frozen in (("soft", False), ("freeze", True), ("stop", True)):
            (locks / "loop-paused").write_text(json.dumps({"mode": mode}), encoding="utf-8")
            self.assertIs(lease.paused_frozen(), frozen, mode)
        (locks / "loop-paused").write_text("{garbled", encoding="utf-8")
        self.assertTrue(lease.paused_frozen(), "an unreadable marker is the safe side")

    def test_pause_mode_names_the_mode_for_agent_run(self):
        """Minor 14: agent_run, bound after a pause began, needs the mode (stop: terminate itself;
        freeze: wait, polling the marker - AG-5). An unreadable marker is the safe side: freeze
        (NR-15, kept)."""
        locks = self.orch / "locks"
        locks.mkdir()
        self.assertIsNone(lease.pause_mode())
        for mode in ("soft", "freeze", "stop"):
            (locks / "loop-paused").write_text(json.dumps({"mode": mode}), encoding="utf-8")
            self.assertEqual(lease.pause_mode(), mode)
        (locks / "loop-paused").write_text("{garbled", encoding="utf-8")
        self.assertEqual(lease.pause_mode(), "freeze")
        (locks / "loop-paused").write_text(json.dumps({"at": "x"}), encoding="utf-8")
        self.assertEqual(lease.pause_mode(), "soft", "a marker without a mode is a soft pause")

    def test_a_marker_that_vanishes_mid_read_is_no_pause(self):
        """AG-6: a resume that removes the marker between the check and the read is "not
        paused", never "freeze"; a marker that is there but cannot be read is "freeze"."""
        locks = self.orch / "locks"
        locks.mkdir()
        marker = locks / "loop-paused"
        marker.write_text(json.dumps({"mode": "soft"}), encoding="utf-8")
        real = Path.read_text

        def vanish(path, *args, **kwargs):
            if path == marker:
                path.unlink()
                raise FileNotFoundError(2, "No such file or directory", str(path))
            return real(path, *args, **kwargs)
        Path.read_text = vanish
        try:
            self.assertIsNone(lease.pause_mode())
        finally:
            Path.read_text = real
        marker.write_text("{garbled", encoding="utf-8")
        self.assertEqual(lease.pause_mode(), "freeze")

    def test_thaw_refuses_a_bad_date(self):
        with self.assertRaises(ValueError):
            lease.thaw("yesterday")
        env = dict(os.environ, ORCH_DIR=str(self.orch))
        r = subprocess.run([sys.executable, str(LEASE_PY), "thaw", "--since", "nope"],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 2)


class Drain(Base):
    """The runner's request: the reaper's draining state is written by lease.py, not by the runner."""

    def test_drain_by_lease_or_slot_marks_it_draining_once(self):
        got = lease.acquire("pr-340", "fix", 1, 600, now=NOW)
        doc = lease.drain(got["lease"], "no-heartbeat", now=NOW + 10)
        self.assertEqual((doc["state"], doc["draining_since"], doc["drain_reason"]),
                         ("draining", iso(NOW + 10), "no-heartbeat"))
        self.assertEqual(self.slot(1), doc)
        lines = len(self.history())
        self.assertEqual(self.history()[-1]["action"], "lease:drain")
        again = lease.drain(1, "deadline", now=NOW + 20)          # by slot number: already draining
        self.assertEqual((again["draining_since"], again["drain_reason"]),
                         (iso(NOW + 10), "no-heartbeat"), "the first drain stands")
        self.assertEqual(len(self.history()), lines, "a second drain writes nothing")
        with self.assertRaises(lease.LeaseLost):
            lease.heartbeat(got["lease"])                         # the wrapper is fenced
        self.assertIsNone(lease.drain("L20270115T080000-pr-1-fix-0000", "x"), "an unknown lease")
        self.assertIsNone(lease.drain(2, "x"), "no slot file")
        lease.release(got["lease"], "done")
        self.assertIsNone(lease.drain(1, "x"), "a free slot")
        with self.assertRaises(ValueError):
            lease.drain(1.5, "x")

    def test_a_v1_legacy_lease_is_never_drained(self):
        st.write("slots/1", {"schema": 2, "n": 1, "state": "leased", "lease": "L1-pr-356-v1-legacy-ab12",
                             "holder": {"subject": "pr-356", "node": "v1-legacy", "kind": "v1-legacy"},
                             "pid": 12345, "pid_start": 1, "boot_id": "b", "heartbeat": iso(NOW),
                             "ttl_s": 10 * 365 * 86400, "deadline": None, "draining_since": None},
                 "test:migrate")
        self.assertIsNone(lease.drain(1, "no-heartbeat", now=NOW))
        self.assertEqual(self.slot(1)["state"], "leased")

    def test_a_lease_drained_before_a_freeze_is_not_killed_at_the_resume(self):
        """The runner's scenario (FD-5): the reaper drains at T0 (TERM sent), the loop is frozen at
        T0+5 and resumed at T0+1000. After the thaw the slot has had 5 s of its grace, not 1000:
        the reaper's kill rule (now - draining_since > REAP_GRACE_S) does not fire at the resume."""
        grace = 30
        got = lease.acquire("pr-340", "fix", 1, 3600, now=NOW)
        lease.drain(got["lease"], "no-heartbeat", now=NOW)
        lease.thaw(iso(NOW + 5), now=NOW + 1000)
        since = lease._epoch(self.slot(1)["draining_since"])
        self.assertEqual(since, NOW + 995)
        self.assertFalse((NOW + 1000) - since > grace, "killed at the resume")
        self.assertTrue((NOW + 1000 + 26) - since > grace, "the grace still runs out")


class Legacy(Base):
    """Round-2 note 6: a v1 slot whose process was alive at the migration is held as a lease of
    holder kind v1-legacy (work.migrate_v1 writes it: the v1 pid's identity as /proc gave it, no
    deadline, a TTL of ten years). lease.py gives the kind its semantics."""

    def legacy(self, pid: int, **over) -> dict:
        ident = lease.identity(pid)
        doc = {"schema": 2, "n": 1, "state": "leased", "lease": "L20261201T120000-pr-356-v1-legacy-ab12",
               "holder": {"subject": "pr-356", "node": "v1-legacy", "visit": None, "lane": "work",
                          "kind": "v1-legacy"},
               "pid": pid, "pgid": ident["pgid"], "pid_start": ident["pid_start"],
               "boot_id": ident["boot_id"], "acquired_at": iso(NOW), "bind_by": iso(NOW),
               "started_at": iso(NOW), "heartbeat": iso(NOW), "ttl_s": 10 * 365 * 86400,
               "deadline": None, "draining_since": None, "result": None, "last": None}
        doc.update(over)
        return doc

    def test_a_v1_legacy_lease_counts_against_slots_and_is_skipped_by_signal(self):
        """Never signalled: pause --freeze must not SIGSTOP a process this loop never spawned. NR-2
        (the orchestrator's ruling): it is skipped as "not ours to signal" and reported, exit 0,
        never a refusal - a refusal made every resume exit 1 forever on migration day."""
        child = self.spawn(["sleep", "30"])
        st.write("slots/1", self.legacy(child.pid), "test:migrate")
        with self.assertRaises(lease.NoSlot):
            lease.acquire("pr-340", "fix", 1, 600)          # SLOTS=1: the v1 agent holds it
        with self.assertRaises(lease.NoSlot):
            lease.acquire("pr-356", "fix", 2, 600)          # one per subject
        got = lease.signal(self.slot(1), signal.SIGSTOP)
        self.assertTrue(got.startswith("skipped:v1-legacy"), got)
        time.sleep(0.1)
        self.assertNotEqual(proc_state(child.pid), "T")
        self.assertEqual(lease.main(["signal", "--all", "STOP"]), 0, "skipped and reported (NR-2)")
        self.assertEqual(lease.main(["signal", "--all", "CONT"]), 0, "a resume is never blocked")
        self.assertNotEqual(proc_state(child.pid), "T")

    def test_it_ends_on_pid_gone_pid_reused_or_reboot_never_on_silence(self):
        child = self.spawn(["sleep", "30"])
        doc = self.legacy(child.pid)
        self.assertIsNone(lease.expired(doc, time.time() + 10 ** 6), "no deadline, no heartbeat rule")
        self.assertEqual(lease.expired(dict(doc, boot_id="another-boot"), time.time()), "reboot")
        self.assertEqual(lease.expired(dict(doc, pid_start=doc["pid_start"] + 1), time.time()),
                         "pid-reused")
        dead = subprocess.Popen(["true"])
        dead.wait(timeout=10)
        self.assertEqual(lease.expired(dict(doc, pid=dead.pid), time.time()), "pid-gone")

    def test_thaw_leaves_it_alone(self):
        child = self.spawn(["sleep", "30"])
        st.write("slots/1", self.legacy(child.pid), "test:migrate")
        before = self.slot(1)
        self.assertEqual(lease.thaw(iso(NOW + 100), now=NOW + 400), [])
        self.assertEqual(self.slot(1), before)

if __name__ == "__main__":
    unittest.main(verbosity=2)
