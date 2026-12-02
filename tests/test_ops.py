"""Tests for the ops entry points: bin/paths.sh, bin/preflight.sh, bin/test-all.sh,
config.env.example and .gitignore (docs/loop-v2.md §7.5, §7.6; findings N7, N9, F76).

The crontab half of ops (install_crontab.sh, crons.txt: F22, N8, F15) is tested in
tests/test_loop_pause.py, where docs/loop-v2.md §9 names those tests.

Isolation. Every test builds its own TemporaryDirectory and points ORCH_DIR, HOME, WOODWORK_REPO
and WT_DIR inside it, and every child runs with an environment built from nothing, so no MODEL_*,
no config.env and no tool of this machine leaks in. preflight.sh looks at the machine, so it runs as
a byte-for-byte copy with a PATH made only of links and stubs inside the temp dir: the real gh is
never on it (preflight would ask GitHub), and the product checkout is a synthetic repo. test-all.sh
runs as a copy over fake suites, so a suite never runs the real suites from inside itself. No
network; the only git command on this repository is the read-only `git check-ignore`.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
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
PATHS = BIN / "paths.sh"
PREFLIGHT = BIN / "preflight.sh"
TEST_ALL = BIN / "test-all.sh"
EXAMPLE = ROOT / "config.env.example"
BASH = shutil.which("bash") or "/bin/bash"
SYSTEM_PATH = os.pathsep.join(dict.fromkeys(
    [str(Path(sys.executable).parent), str(Path(BASH).parent), "/usr/bin", "/bin"]))

# docs/loop-v2.md §7.6: every new variable that has a default, with that default.
DEFAULTS = {
    "UPSTREAM_REMOTE": "origin",
    "DISPATCH_NUDGES": "2",
    "AGENT_TURN_TIMEOUT_S": "3600",
    "AGENT_KILL_GRACE_S": "20",
    "PROVIDER_MANUAL_AFTER": "3",
    "E2E_TEST_JOBS": "2",
    "E2E_GEOMETRY_PATHS": "src/*,plugin.json,tests/*,build.py,examples/*",
    "ROUND_TASKS_MAX": "8",
    "ROUNDS_MAX": "6",
    "CLAIM_IDLE_DAYS": "14",
    "SNAPSHOT_MAX_AGE_MIN": "15",
    "TRIAGE_MAX_AGE_MIN": "60",
    "FETCH_TIMEOUT_S": "120",
    "LANE_BUDGET_OBSERVE_S": "840",
    "LANE_BUDGET_WORK_S": "270",
    "LANE_BUDGET_HEAVY_S": "60",
    "LANE_MAX_STEPS_OBSERVE": "10",
    "LANE_MAX_STEPS_WORK": "25",
    "LANE_MAX_STEPS_HEAVY": "1",
    "LEASE_HEARTBEAT_S": "30",
    "LEASE_TTL_S": "180",
    "LEASE_BIND_S": "60",
    "REAP_GRACE_S": "30",
    "BACKOFF_BASE_S": "60",
    "BACKOFF_CAP_S": "3600",
    "RETRY_DELAY_S": "240",
    "STUCK_AFTER_H": "24",
    "AGENT_BIN": "opencode",
    # spec v2.1 (QA M3, B7), recorded in the policy through rules.POLICY_KEYS
    "MANUAL_SLOTS": "1",
    "STALL_AFTER_S": "1800",
}
# §7.6 "unset": no default value at all, so nothing may be exported for them.
UNSET = ("HISTORY_ROTATE_MB", "ORCH_JITTER_SEED")
# The models have no default (D2: unset means manual); MODEL_FIX defaults to MODEL_IMPLEMENT.
MODELS = ("MODEL_IMPLEMENT", "MODEL_REVIEW", "MODEL_TRIAGE", "MODEL_FIX")
# contracts §3, unchanged by v2.
V1_POLICY = {"SLOTS": "1", "MAX_OPEN_PRS": "6", "MAX_TURNS": "40", "MANIFEST_CAP": "65536",
             "E2E_GATE": "before-publish", "CLAIM_MODE": "draft-pr"}


def _pidfd_works() -> bool:
    """What preflight.sh should find on this machine (D5: this kernel has pidfd)."""
    try:
        os.close(os.pidfd_open(os.getpid()))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return False
    return True


PIDFD_WORKS = _pidfd_works()


def wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.orch = self.tmp / "orch"
        self.orch.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()

    def clean_env(self, **extra: str) -> dict:
        """An environment from nothing: the temp dirs, and a PATH that finds bash and python3."""
        env = {"PATH": SYSTEM_PATH, "HOME": str(self.home), "ORCH_DIR": str(self.orch)}
        env.update(extra)
        return env

    def exported(self, env: dict) -> dict:
        """The environment a python child of a script that sourced paths.sh receives."""
        code = "import json, os; print(json.dumps(dict(os.environ)))"
        proc = subprocess.run([BASH, "-c", '. "$1" && exec python3 -c "$2"', "paths", str(PATHS),
                               code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"sourcing paths.sh failed: {proc.stderr}")
        return json.loads(proc.stdout)


# ------------------------------------------------------------------------------- paths.sh

class Paths(Base):
    def test_every_variable_of_7_6_is_exported_with_its_default(self) -> None:
        seen = self.exported(self.clean_env())
        for name, value in {**DEFAULTS, **V1_POLICY}.items():
            with self.subTest(name=name):
                self.assertEqual(seen.get(name), value)

    def test_an_unset_default_is_never_exported(self) -> None:
        """An empty MODEL_* is not a model (D2), and an empty HISTORY_ROTATE_MB is not a size."""
        seen = self.exported(self.clean_env())
        for name in UNSET + MODELS:
            self.assertNotIn(name, seen, f"{name} has no default and must stay unset")
        seen = self.exported(self.clean_env(MODEL_REVIEW="", HISTORY_ROTATE_MB=""))
        self.assertNotIn("MODEL_REVIEW", seen, "an empty model reached python as if it were one")
        self.assertNotIn("HISTORY_ROTATE_MB", seen)

    def test_model_fix_defaults_to_model_implement(self) -> None:
        seen = self.exported(self.clean_env(MODEL_IMPLEMENT="prov/impl"))
        self.assertEqual(seen.get("MODEL_IMPLEMENT"), "prov/impl")
        self.assertEqual(seen.get("MODEL_FIX"), "prov/impl")
        seen = self.exported(self.clean_env(MODEL_IMPLEMENT="prov/impl", MODEL_FIX="prov/fix"))
        self.assertEqual(seen.get("MODEL_FIX"), "prov/fix", "a configured MODEL_FIX wins")

    def test_a_value_of_the_environment_is_kept(self) -> None:
        seen = self.exported(self.clean_env(DISPATCH_NUDGES="5", UPSTREAM_REMOTE="upstream",
                                            ORCH_JITTER_SEED="7"))
        self.assertEqual(seen.get("DISPATCH_NUDGES"), "5")
        self.assertEqual(seen.get("UPSTREAM_REMOTE"), "upstream")
        self.assertEqual(seen.get("ORCH_JITTER_SEED"), "7")

    def test_config_env_is_sourced_and_its_plain_assignments_reach_python(self) -> None:
        """config.env holds plain assignments (no export): python must see them all the same."""
        (self.orch / "config.env").write_text(
            "ROUNDS_MAX=3\nMODEL_IMPLEMENT=prov/impl\nHISTORY_ROTATE_MB=50\n"
            "LANE_BUDGET_WORK_S=200\nE2E_TEST_JOBS=\n", encoding="utf-8")
        seen = self.exported(self.clean_env(ROUNDS_MAX="9"))
        self.assertEqual(seen.get("ROUNDS_MAX"), "3", "config.env is the policy of this machine")
        self.assertEqual(seen.get("LANE_BUDGET_WORK_S"), "200")
        self.assertEqual(seen.get("HISTORY_ROTATE_MB"), "50")
        self.assertEqual(seen.get("MODEL_IMPLEMENT"), "prov/impl")
        self.assertEqual(seen.get("MODEL_FIX"), "prov/impl",
                         "MODEL_FIX follows the MODEL_IMPLEMENT that config.env sets")
        self.assertEqual(seen.get("DISPATCH_NUDGES"), "2", "what config.env leaves out keeps its default")
        self.assertEqual(seen.get("E2E_TEST_JOBS"), "2", "an emptied knob gets its default back")

    def test_config_env_may_use_the_paths_as_v1_allowed(self) -> None:
        """v1 set the paths before sourcing config.env: a config.env that builds on them must keep
        working under set -u (an unbound variable there would stop every entry point)."""
        (self.orch / "config.env").write_text(
            "WOODWORK_REPO=$HOME/elsewhere/repo\nWT_DIR=$WOODWORK_REPO/.wt\n"
            "LOOP_DIR=$ORCH_DIR/loop\nFORK_REPO=me/$BASE_BRANCH\n", encoding="utf-8")
        seen = self.exported(self.clean_env())
        self.assertEqual(seen.get("WOODWORK_REPO"), f"{self.home}/elsewhere/repo")
        self.assertEqual(seen.get("WT_DIR"), f"{self.home}/elsewhere/repo/.wt")
        self.assertEqual(seen.get("LOOP_DIR"), f"{self.orch}/loop")
        self.assertEqual(seen.get("FORK_REPO"), "me/develop")

    def test_sourcing_is_safe_under_set_euo_pipefail(self) -> None:
        """The lane wrappers source it first thing: no unbound variable, and a status of 0."""
        for env in (self.clean_env(), self.clean_env(MODEL_IMPLEMENT="prov/impl")):
            proc = subprocess.run(
                [BASH, "-c", 'set -euo pipefail; . "$1"; echo "sourced $ROUNDS_MAX"', "paths",
                 str(PATHS)], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "sourced 6")
            self.assertEqual(proc.stderr, "")

    def test_the_defaults_agree_with_the_shared_policy_table(self) -> None:
        """rules.POLICY_KEYS is the other place a policy default is written (contract C3): the
        policy the runner records from this environment is the policy of an empty one."""
        spec = importlib.util.spec_from_file_location("rules_for_test_ops", BIN / "rules.py")
        rules = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rules)  # type: ignore[union-attr]
        seen = self.exported(self.clean_env())
        for key, _kind, default in rules.POLICY_KEYS:
            with self.subTest(key=key):
                if default is None:
                    self.assertNotIn(key, seen)
                else:
                    self.assertEqual(seen.get(key), str(default))
        self.assertEqual(rules.policy_from_env(seen), rules.policy_from_env({}))

    def test_run_directly_it_ignores_the_current_directory(self) -> None:
        """OP-16: --json runs python3 isolated (-I): a json.py where the human stands is ignored."""
        cwd = self.tmp / "cwd"
        cwd.mkdir()
        (cwd / "json.py").write_text('raise SystemExit("json.py of the current directory")\n',
                                     encoding="utf-8")
        proc = subprocess.run([BASH, str(PATHS), "--json"], env=self.clean_env(), cwd=str(cwd),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["ORCH_DIR"], str(self.orch))

    def test_run_directly_it_prints_the_values_and_exits_0(self) -> None:
        proc = subprocess.run([BASH, str(PATHS)], env=self.clean_env(), capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"ORCH_DIR={self.orch}", proc.stdout)
        proc = subprocess.run([BASH, str(PATHS), "--json"], env=self.clean_env(),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        values = json.loads(proc.stdout)
        for name, value in {**DEFAULTS, **V1_POLICY}.items():
            self.assertEqual(values.get(name), value, name)
        for name in UNSET + MODELS:
            self.assertIn(name, values)
            self.assertIsNone(values[name], name)


# ------------------------------------------------------------------------------- preflight.sh

STUBS = {
    # gh answers `auth status` only: anything else would be a call this test never meant to make.
    "gh": 'if [ "$1 $2" = "auth status" ]; then\n'
          '  echo "  Logged in to github.com account tester (keyring)" >&2; exit 0\nfi\n'
          'echo "gh stub: refusing $*" >&2; exit 97',
    "opencode": 'echo "0.0.0-test"',
    "cargo": 'echo "cargo 1.80.0 (376290515 2024-07-16)"',
    "solidcraft-cli": 'echo "solidcraft-cli 0.51.2"',
    "wasm-tools": 'echo "wasm-tools 1.219.1"',
    "crontab": 'echo "crontab stub: never run by preflight" >&2; exit 97',
    # 100 GB free wherever it is asked: the disk row must not depend on this machine's /tmp.
    "df": 'echo "Filesystem 1024-blocks Used Available Capacity Mounted on"\n'
          'echo "stub 209715200 0 104857600 0% /"',
}
LINKED = ("python3", "git", "flock", "dirname", "mkdir", "awk", "grep", "sed", "wc", "tr", "cut",
          "head")
ROW = re.compile(r"^(\S+)\s+(OK|MISSING|UNKNOWN)\s*(.*)$")


def rows(stdout: str) -> dict:
    found = {}
    for line in stdout.splitlines()[1:]:
        if not line.strip():
            break
        match = ROW.match(line)
        if match:
            found[match.group(1)] = (match.group(2), match.group(3).strip())
    return found


class Preflight(Base):
    """preflight.sh on a machine made of links and stubs where everything it checks is present."""

    def setUp(self) -> None:
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in ("preflight.sh", "paths.sh"):
            shutil.copy2(BIN / name, self.bin / name)
        self.farm = self.tmp / "farm"
        self.farm.mkdir()
        for tool in LINKED:
            real = shutil.which(tool)
            self.assertIsNotNone(real, f"{tool} is needed to run preflight.sh in a test")
            (self.farm / tool).symlink_to(real)
        for name, body in STUBS.items():
            stub = self.farm / name
            stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            stub.chmod(0o755)
        self.repo = self.tmp / "repo"
        self.git("init", "-q", str(self.repo))
        self.git("-C", str(self.repo), "symbolic-ref", "HEAD", "refs/heads/develop")
        self.git("-C", str(self.repo), "-c", "user.name=tester", "-c",
                 "user.email=tester@example.invalid", "commit", "-q", "--allow-empty", "-m", "init")
        self.git("-C", str(self.repo), "remote", "add", "fork", str(self.tmp / "fork.git"))

    def git(self, *args: str) -> None:
        env = {"PATH": SYSTEM_PATH, "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"}
        proc = subprocess.run(["git", *args], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def preflight(self, *args: str, python: tuple[int, int] | None = None,
                  pidfd: bool = True) -> subprocess.CompletedProcess:
        env = {"PATH": str(self.farm), "HOME": str(self.home), "ORCH_DIR": str(self.orch),
               "WOODWORK_REPO": str(self.repo), "WT_DIR": str(self.tmp / "wt"),
               "GIT_CONFIG_NOSYSTEM": "1"}
        if python is not None or not pidfd:
            # The python3 preflight runs is the real one; a sitecustomize makes it report another
            # version, or an os.pidfd_open that the kernel refuses (ENOSYS, as before Linux 5.3).
            site = self.tmp / "site"
            site.mkdir(exist_ok=True)
            code = ["import os, sys"]
            if python is not None:
                code.append(f"sys.version_info = ({python[0]}, {python[1]}, 0, 'final', 0)")
            if not pidfd:
                code += ["def _enosys(*args, **kwargs):",
                         "    raise OSError(38, 'Function not implemented')",
                         "os.pidfd_open = _enosys"]
            (site / "sitecustomize.py").write_text("\n".join(code) + "\n", encoding="utf-8")
            env["PYTHONPATH"] = str(site)
        return subprocess.run([BASH, str(self.bin / "preflight.sh"), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_a_complete_machine_is_ok(self) -> None:
        proc = self.preflight()
        found = rows(proc.stdout)
        self.assertEqual(found.get("flock", ("absent",))[0], "OK", proc.stdout)
        if PIDFD_WORKS:
            self.assertEqual(found.get("pidfd", ("absent",))[0], "OK", proc.stdout)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("VERDICT: OK", proc.stdout)
        else:
            self.assertEqual(found.get("pidfd", ("absent",))[0], "UNKNOWN", proc.stdout)
            self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertEqual([name for name, (state, _) in found.items() if state == "MISSING"], [])

    def test_python_3_9_is_accepted(self) -> None:
        """N7: D5 says 3.9 (the code relies on `from __future__ import annotations`), not 3.10."""
        proc = self.preflight(python=(3, 9))
        self.assertEqual(rows(proc.stdout).get("python3"), ("OK", "3.9"), proc.stdout)
        self.assertNotEqual(proc.returncode, 1, proc.stdout)

    def test_python_3_8_is_missing(self) -> None:
        proc = self.preflight(python=(3, 8))
        state, detail = rows(proc.stdout).get("python3", ("absent", ""))
        self.assertEqual(state, "MISSING", proc.stdout)
        self.assertIn("3.8", detail)
        self.assertIn("3.9", detail, "the row says what is needed")
        self.assertEqual(proc.returncode, 1)

    def test_without_flock_no_cron_line_can_run(self) -> None:
        (self.farm / "flock").unlink()
        proc = self.preflight()
        state, detail = rows(proc.stdout).get("flock", ("absent", ""))
        self.assertEqual(state, "MISSING", proc.stdout)
        self.assertIn("flock", detail)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("VERDICT: MISSING", proc.stdout)

    def test_without_pidfd_it_is_unknown_start_time_fallback(self) -> None:
        """Degraded, not broken: the identity check still runs; so the row is neither green nor red."""
        proc = self.preflight(pidfd=False)
        state, detail = rows(proc.stdout).get("pidfd", ("absent", ""))
        self.assertEqual(state, "UNKNOWN", proc.stdout)
        self.assertIn("start-time fallback", detail)
        self.assertEqual(proc.returncode, 6, proc.stdout)
        self.assertIn("VERDICT: UNKNOWN", proc.stdout)

    def test_the_json_is_valid_when_a_detail_holds_quotes(self) -> None:
        (self.farm / "cargo").unlink()  # its MISSING detail is: export PATH="$HOME/.cargo/bin:$PATH"
        proc = self.preflight("--json")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        checks = {row["check"]: row for row in json.loads(proc.stdout)}
        self.assertEqual(checks["cargo"]["state"], "MISSING")
        self.assertIn('"', checks["cargo"]["detail"])
        self.assertEqual(checks["python3"]["state"], "OK")
        self.assertIn("flock", checks)
        self.assertIn("pidfd", checks)


# ------------------------------------------------------------------------------- test-all.sh

SUITE = '''import os, time, unittest
from pathlib import Path


class Fake(unittest.TestCase):
    def test_it(self):
        orch = Path(os.environ["ORCH_DIR"])
        Path(os.environ["SEEN"], "{name}").write_text(str(orch))
        (orch / "state").mkdir()  # a suite leaves things in its ORCH_DIR
        (orch / "state" / "x.json").write_text("{{}}")
        {body}
'''


class TestAll(Base):
    """test-all.sh, run as a byte-for-byte copy over fake suites in a temp tree."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp / "repo"
        (self.repo / "bin").mkdir(parents=True)
        (self.repo / "tests").mkdir()
        shutil.copy2(TEST_ALL, self.repo / "bin" / "test-all.sh")
        self.scratch = self.tmp / "scratch"  # the TMPDIR the run makes its ORCH_DIRs in
        self.scratch.mkdir()
        self.seen = self.tmp / "seen"  # each fake suite writes the ORCH_DIR it got here
        self.seen.mkdir()

    def suite(self, name: str, body: str) -> None:
        (self.repo / "tests" / f"test_{name}.py").write_text(SUITE.format(name=name, body=body),
                                                            encoding="utf-8")

    def env(self, tmpdir: Path | None = None) -> dict:
        return self.clean_env(TMPDIR=str(tmpdir or self.scratch), SEEN=str(self.seen))

    def run_all(self, *args: str, tmpdir: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([BASH, str(self.repo / "bin" / "test-all.sh"), *args],
                              env=self.env(tmpdir), capture_output=True, text=True, timeout=120)

    def orch_of(self, name: str) -> Path:
        return Path((self.seen / name).read_text(encoding="utf-8"))

    def test_temp_dirs_are_removed(self) -> None:
        """N9: one mktemp -d per suite, removed when the suite ends, green or red."""
        self.suite("alpha", "pass")
        self.suite("beta", 'self.fail("red on purpose")')
        proc = self.run_all()
        self.assertEqual(proc.returncode, 1, proc.stdout)
        made = {name: self.orch_of(name) for name in ("alpha", "beta")}
        self.assertNotEqual(made["alpha"], made["beta"], "each suite has an ORCH_DIR of its own")
        for name, path in made.items():
            self.assertEqual(path.parent, self.scratch, f"{name}: not a mktemp dir: {path}")
            self.assertFalse(path.exists(), f"the ORCH_DIR of {name} was left behind: {path}")
        self.assertEqual(sorted(self.scratch.iterdir()), [], "test-all.sh left something in TMPDIR")

    def test_the_output_lines_are_unchanged(self) -> None:
        """Everyone reads these lines: the format is the v1 one, byte for byte."""
        self.suite("alpha", "pass")
        self.suite("beta", 'self.fail("red on purpose")')
        lines = self.run_all().stdout.splitlines()
        ok = "ok    %-24s " % "test_alpha"
        self.assertTrue(lines[0].startswith(ok), lines)
        self.assertRegex(lines[0][len(ok):], r"^Ran 1 test in \d+\.\d+s$")
        self.assertEqual(lines[1], "FAIL  %-24s (exit %s)" % ("test_beta", 1))
        tail = lines[2:-1]
        self.assertTrue(tail and all(line.startswith("      ") for line in tail), lines)
        self.assertIn("red on purpose", "\n".join(tail))
        self.assertEqual(lines[-1], "VERDICT: RED")

        green = self.run_all("alpha")
        self.assertEqual(green.returncode, 0, green.stdout)
        self.assertEqual(green.stdout.splitlines()[1:], ["VERDICT: GREEN (1 suites)"])
        self.assertTrue(green.stdout.startswith(ok))

        none = self.run_all("zzz")
        self.assertEqual(none.returncode, 1)
        self.assertEqual(none.stdout, "no suite matched 'zzz': that is a failure, not a skip\n")

    def red_suite(self) -> None:
        """A suite whose first failure sits above a 40-line traceback: a tail alone would hide it."""
        (self.repo / "tests" / "test_red.py").write_text(
            "import unittest\n\n\n"
            "class Red(unittest.TestCase):\n"
            "    def test_fails_first(self):\n"
            "        self.fail('first')\n\n"
            "    def test_passes(self):\n"
            "        pass\n\n"
            "    def test_raises_last(self):\n"
            "        raise RuntimeError('\\n'.join(f'line {n}' for n in range(40)))\n",
            encoding="utf-8")

    def red_lines(self, **env: str) -> list[str]:
        """The lines test-all prints under the FAIL line of the red suite."""
        proc = subprocess.run([BASH, str(self.repo / "bin" / "test-all.sh"), "red"],
                              env={**self.env(), **env}, capture_output=True, text=True,
                              timeout=120)
        self.assertEqual(proc.returncode, 1, proc.stdout)
        lines = proc.stdout.splitlines()
        self.assertEqual(lines[0], "FAIL  %-24s (exit %s)" % ("test_red", 1))
        self.assertEqual(lines[-1], "VERDICT: RED")
        self.assertTrue(all(line.startswith("      ") for line in lines[1:-1]), lines)
        return [line[6:] for line in lines[1:-1]]

    def test_a_red_suite_names_its_failing_and_erroring_tests_first(self) -> None:
        """The runner developer's request: the names come before the tail, so a long traceback
        can never hide which tests failed."""
        self.red_suite()
        body = self.red_lines()
        self.assertEqual(sorted(body[:2]),  # in unittest's order: its errors, then its failures
                         ["ERROR: test_raises_last (test_red.Red.test_raises_last)",
                          "FAIL: test_fails_first (test_red.Red.test_fails_first)"], body[:3])
        self.assertEqual(len(body), 2 + 30, "then the last 30 lines (TEST_ALL_TAIL's default)")
        self.assertIn("FAILED (failures=1, errors=1)", body[-1])

    def test_the_tail_length_is_test_all_tail(self) -> None:
        self.red_suite()
        self.assertEqual(len(self.red_lines(TEST_ALL_TAIL="5")), 2 + 5)
        self.assertEqual(len(self.red_lines(TEST_ALL_TAIL="0")), 2, "0: the names only")
        self.assertEqual(len(self.red_lines(TEST_ALL_TAIL="many")), 2 + 30, "not a count: 30")

    def test_a_suite_without_a_temp_dir_fails_and_never_runs(self) -> None:
        """With ORCH_DIR="" a suite would fall back to the REAL orchestrator dir (state.py's
        default): when mktemp cannot make a dir, the suite is a failure and is not run."""
        self.suite("alpha", "pass")
        proc = self.run_all(tmpdir=self.tmp / "no-such-dir")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        lines = proc.stdout.splitlines()
        self.assertEqual(lines[0], "FAIL  %-24s (exit %s)" % ("test_alpha", 6))
        self.assertTrue(lines[1].startswith("      "), lines)
        self.assertEqual(lines[-1], "VERDICT: RED")
        self.assertFalse((self.seen / "alpha").exists(), "the suite ran without its own ORCH_DIR")

    def test_an_interrupted_run_removes_the_temp_dir_of_its_suite(self) -> None:
        """N9 and OP-13: a terminal hang-up and a quit leave no ORCH_DIR behind either."""
        self.suite("slow", "time.sleep(30)")
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
            with self.subTest(signal=sig.name):
                for seen in self.seen.iterdir():
                    seen.unlink()
                child = subprocess.Popen([BASH, str(self.repo / "bin" / "test-all.sh")],
                                         env=self.env(), stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, start_new_session=True)
                self.addCleanup(self._kill_group, child)
                self.assertTrue(wait_for(lambda: (self.seen / "slow").exists()
                                         and (self.seen / "slow").read_text(encoding="utf-8")))
                made = self.orch_of("slow")
                self.assertTrue(made.is_dir())
                os.killpg(child.pid, sig)  # the group this test spawned: test-all.sh + its suite
                self.assertNotEqual(child.wait(timeout=20), 0)
                self.assertFalse(made.exists(), f"a {sig.name} left {made} behind")
                self.assertEqual(sorted(self.scratch.iterdir()), [])

    def test_a_suite_that_reaches_the_crontab_fails_even_when_it_passes(self) -> None:
        """v2.2, OP-5: the stub logs every call, and a suite that ran it is a FAILURE even if
        its own tests tolerated the refusal: it would have edited the developer's crontab."""
        self.suite("cron", 'import subprocess\n'
                   '        subprocess.run([os.environ["CRONTAB"], "-"], input="x", text=True, '
                   'capture_output=True)')
        self.suite("plain", "pass")
        proc = self.run_all()
        self.assertEqual(proc.returncode, 1, proc.stdout)
        lines = proc.stdout.splitlines()
        self.assertEqual(lines[0], "FAIL  %-24s (exit %s)" % ("test_cron", 0))
        self.assertTrue(lines[1].startswith("      ") and "crontab" in lines[1], lines)
        self.assertTrue(any(line.startswith("ok    test_plain ") for line in lines),
                        "the next suite starts with a clean log")
        self.assertEqual(lines[-1], "VERDICT: RED")
        self.assertEqual(sorted(self.scratch.iterdir()), [])

    def test_every_suite_runs_with_a_refusing_crontab(self) -> None:
        """OP-5: test-all.sh exports CRONTAB as a stub that refuses: a suite that forgot its own
        fail-safe cannot reach the user's crontab through the installer's default."""
        self.suite("cron", 'import subprocess\n'
                   '        done = subprocess.run([os.environ["CRONTAB"], "-l"], capture_output=True, '
                   'text=True)\n'
                   '        Path(os.environ["SEEN"], "cron-rc").write_text(str(done.returncode))\n'
                   '        Path(os.environ["SEEN"], "cron-err").write_text(done.stderr)')
        proc = self.run_all("cron")
        self.assertEqual(proc.returncode, 1, "v2.2: a suite that ran the stub is a failure")
        self.assertNotEqual((self.seen / "cron-rc").read_text(encoding="utf-8"), "0")
        self.assertIn("refused", (self.seen / "cron-err").read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.scratch.iterdir()), [], "the stub goes with the run")

    @staticmethod
    def _kill_group(child: subprocess.Popen) -> None:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=10)


# ------------------------------------------------------------------------------- config.env.example

def example_lines() -> list[tuple[str, str]]:
    """(name, value) of every `NAME=value` and `#NAME=value` line, quotes taken off the value."""
    found = []
    for name, value in re.findall(r"(?m)^#?([A-Z][A-Z0-9_]*)=(.*)$",
                                  EXAMPLE.read_text(encoding="utf-8")):
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        found.append((name, value))
    return found


class ConfigExample(Base):
    def test_every_knob_of_7_6_is_documented(self) -> None:
        documented = {name for name, _ in example_lines()}
        for name in list(DEFAULTS) + list(UNSET) + list(MODELS) + list(V1_POLICY):
            self.assertIn(name, documented, f"config.env.example does not document {name}")

    def test_a_documented_value_is_the_default(self) -> None:
        """Uncommenting a line of the example must not change the policy by accident."""
        for name, value in example_lines():
            with self.subTest(name=name):
                if name in DEFAULTS:
                    self.assertEqual(value, DEFAULTS[name])
                elif name in V1_POLICY:
                    self.assertEqual(value, V1_POLICY[name])
                elif name in UNSET or name in MODELS:
                    self.assertEqual(value, "", "no default: the example shows it empty")

    def test_copying_the_example_to_config_env_changes_no_default(self) -> None:
        without = self.exported(self.clean_env())
        shutil.copy(EXAMPLE, self.orch / "config.env")
        with_it = self.exported(self.clean_env())
        for name in list(DEFAULTS) + list(V1_POLICY) + list(UNSET) + list(MODELS):
            self.assertEqual(with_it.get(name), without.get(name), name)

    def test_the_max_open_prs_rule_says_greater_or_equal(self) -> None:
        """F76: one rule, said once - no new issue when open_ours >= MAX_OPEN_PRS."""
        text = " ".join(line.lstrip("#").strip()
                        for line in EXAMPLE.read_text(encoding="utf-8").splitlines())
        self.assertIn("no new issue when open_ours >= MAX_OPEN_PRS", text)
        self.assertNotIn("more of our pull requests open than this", text)

    def test_an_unset_model_is_documented_as_manual(self) -> None:
        """D2: an agent node runs by itself only when its model is set; unset is manual mode."""
        text = EXAMPLE.read_text(encoding="utf-8")
        self.assertNotIn("Leave unset to use the machine default", text)
        self.assertRegex(text, r"(?i)manual")

    def test_model_fix_manual_is_documented(self) -> None:
        """The literal value `manual` forces a node manual (the coordinator's decision): the way to
        keep fix by hand while MODEL_IMPLEMENT makes implement automatic."""
        self.assertIn("MODEL_FIX=manual", EXAMPLE.read_text(encoding="utf-8"))

    def test_lane_budget_observe_s_is_marked_ignored(self) -> None:
        """v2.1 (M2): the observe lane has no budget stop; the knob stays, and says so."""
        lines = EXAMPLE.read_text(encoding="utf-8").splitlines()
        at = next(i for i, line in enumerate(lines) if re.match(r"^#?LANE_BUDGET_OBSERVE_S=", line))
        self.assertIn("ignored since v2.1 (M2)", " ".join(lines[max(0, at - 3):at + 1]))

    def test_max_turns_is_marked_unused_in_v2(self) -> None:
        """F24 gave the nudges their own knob: nothing in v2 reads MAX_TURNS any more."""
        lines = EXAMPLE.read_text(encoding="utf-8").splitlines()
        at = next(i for i, line in enumerate(lines) if re.match(r"^#?MAX_TURNS=", line))
        comment = " ".join(lines[max(0, at - 3):at]).lower()
        self.assertIn("unused in v2", comment)
        self.assertIn("dispatch_nudges", comment)
        self.assertTrue(lines[at].startswith("#"), "an unused knob is not set by the example")


# ------------------------------------------------------------------------------- .gitignore

class GitIgnore(Base):
    def ignored(self, path: str) -> bool:
        proc = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", path],
                              env={"PATH": SYSTEM_PATH, "HOME": str(self.home),
                                   "GIT_CONFIG_NOSYSTEM": "1"},
                              capture_output=True, text=True, timeout=60)
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        return proc.returncode == 0

    def test_generated_briefs_and_reports_are_ignored(self) -> None:
        """docs/loop-v2.md §1.1: briefs/work/ and reports/work/ are runtime output."""
        self.assertTrue(self.ignored("briefs/work/pr-340/r1-fix.md"))
        self.assertTrue(self.ignored("reports/work/pr-340/notes.md"))
        self.assertFalse(self.ignored("briefs/m1-state.md"), "a written brief stays tracked")
        self.assertFalse(self.ignored("reports/loop-graph-audit.md"), "a written report stays tracked")


if __name__ == "__main__":
    unittest.main()
