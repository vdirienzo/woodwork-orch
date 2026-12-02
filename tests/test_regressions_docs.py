#!/usr/bin/env python3
"""F75: docs/plan.md states the real size of the test suite (docs/loop-v2.md §9, §10.5).

WHY: the plan said "241 tests / 12 suites" while the suite ran 255 tests in 13 suites (F75): a
number a reader trusts and nobody checks is a rumour. This test is the check: the plan's last
"<N> tests, <M> suites" statement must equal what `unittest` discovers in tests/ and the number
of tests/test_*.py files bin/test-all.sh runs as suites.

WHAT: the real counts are measured in a child process (discovery imports every test module; a
child keeps their import-time state out of this process), with ORCH_DIR a temp dir.

USAGE: bash bin/test-all.sh test_regressions_docs
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "docs" / "plan.md"
COUNT = ("import sys, unittest; "
         "print(unittest.TestLoader().discover('tests').countTestCases())")
STATED = re.compile(r"(\d[\d,]*)\s+tests?(?:,|\s+in)\s+(\d+)\s+suites?", re.IGNORECASE)


class Docs(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Measured here, not in the test: a broken measurement must be an error, never hidden by
        # the expected failure below.
        with tempfile.TemporaryDirectory(prefix="ww-docs-") as orch:
            env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
            env["ORCH_DIR"] = orch
            p = subprocess.run([sys.executable, "-B", "-c", COUNT], cwd=str(ROOT), env=env,
                               capture_output=True, text=True, timeout=300)
        if p.returncode != 0 or not p.stdout.strip().splitlines()[-1:][0].isdigit():
            raise AssertionError(f"the test count could not be measured: {p.stderr[-800:]}")
        cls.tests = int(p.stdout.strip().splitlines()[-1])
        cls.suites = len(list((ROOT / "tests").glob("test_*.py")))

    # F75 (closed by the docs pass of v2.3: docs/plan.md states the real count). A test added or
    # removed without the plan's line following it now fails here.
    def test_plan_states_the_real_test_count(self):
        text = PLAN.read_text(encoding="utf-8")
        stated = STATED.findall(text)
        self.assertTrue(stated, "docs/plan.md states no '<N> tests, <M> suites'")
        tests, suites = stated[-1]
        self.assertEqual((int(tests.replace(",", "")), int(suites)), (self.tests, self.suites),
                         f"docs/plan.md says {tests} tests in {suites} suites; the suite runs "
                         f"{self.tests} tests in {self.suites} suites")

    def test_the_measurement_itself(self):
        """The counts the plan is compared with are real numbers (this file is one of them)."""
        self.assertGreater(self.tests, 1000)
        self.assertGreaterEqual(self.suites, 25)
        self.assertTrue((ROOT / "tests" / "test_regressions_docs.py").exists())


if __name__ == "__main__":
    unittest.main()
