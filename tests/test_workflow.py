#!/usr/bin/env python3
"""Tests for the declared graph (bin/workflow.py).

The validator has to FAIL on a broken graph: a validator that only ever passes protects nothing
(docs/plan.md, M9). Every negative case below is a graph that must be refused.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ORCH = Path(__file__).resolve().parent.parent
WORKFLOW = ORCH / "bin" / "workflow.py"


def minimal() -> dict:
    return {
        "version": 1,
        "senales": ["a", "b"],
        "estado": {"state_json": "state.json"},
        "nodos": [
            {"id": "one", "titulo": "one", "kind": "script", "script": "bin/one.py",
             "reads": [], "writes": [], "precondiciones": [], "si_falla": "retry",
             "implemented": False},
            {"id": "two", "titulo": "two", "kind": "agent", "script": None,
             "reads": [], "writes": [], "precondiciones": ["a"], "si_falla": "escalate",
             "implemented": False},
        ],
        "flujo": {"orden": ["one", "two"], "aristas": [{"de": "one", "a": "two", "si": "a"}]},
    }


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "bin").mkdir()
        (self.dir / "state").mkdir()
        self.write(minimal())

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, graph: dict):
        (self.dir / "workflow.json").write_text(json.dumps(graph), encoding="utf-8")

    def call(self, *args, env=None):
        e = dict(os.environ, ORCH_DIR=str(self.dir))
        e.update(env or {})
        return subprocess.run([sys.executable, str(WORKFLOW), *args], capture_output=True,
                              text=True, env=e, cwd=str(self.dir))

    def test_a_valid_graph_passes(self):
        r = self.call("--validate")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK", r.stdout)

    def test_duplicate_node_id(self):
        g = minimal()
        g["nodos"].append(dict(g["nodos"][0]))
        g["flujo"]["orden"] = ["one", "two"]
        self.write(g)
        r = self.call("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("duplicate node id", r.stdout)

    def test_edge_to_an_unknown_node(self):
        g = minimal()
        g["flujo"]["aristas"].append({"de": "two", "a": "nowhere", "si": "b"})
        self.write(g)
        r = self.call("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("unknown node 'nowhere'", r.stdout)

    def test_a_signal_used_but_not_declared(self):
        g = minimal()
        g["flujo"]["aristas"][0]["si"] = "invented"
        self.write(g)
        r = self.call("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("signal 'invented' is used", r.stdout)

    def test_a_precondition_that_is_not_a_signal(self):
        g = minimal()
        g["nodos"][1]["precondiciones"] = ["ghost"]
        self.write(g)
        r = self.call("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("signal 'ghost'", r.stdout)

    def test_order_and_nodes_disagree(self):
        g = minimal()
        g["flujo"]["orden"] = ["one"]
        self.write(g)
        r = self.call("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("flujo.orden and nodos disagree", r.stdout)

    def test_an_implemented_script_that_is_missing(self):
        g = minimal()
        g["nodos"][0]["implemented"] = True
        self.write(g)
        r = self.call("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("bin/one.py does not exist", r.stdout)

    def test_an_unreachable_node(self):
        g = minimal()
        g["nodos"].append({"id": "lonely", "titulo": "x", "kind": "agent", "script": None,
                           "reads": [], "writes": [], "precondiciones": [], "si_falla": "wait",
                           "implemented": False})
        g["flujo"]["orden"] = ["one", "two", "lonely"]
        self.write(g)
        r = self.call("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("unreachable", r.stdout)

    def test_a_cron_job_that_is_not_in_the_register(self):
        g = minimal()
        g["nodos"][0]["cron_job"] = "missing-job"
        self.write(g)
        (self.dir / "bin" / "crons.txt").write_text("other-job */5 * * * * bin/x.sh\n",
                                                    encoding="utf-8")
        r = self.call("--validate")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cron job 'missing-job' is not in bin/crons.txt", r.stdout)

    # --- the signals, against the state on disk ------------------------------------------

    def test_next_proposes_the_first_node_whose_preconditions_hold(self):
        g = minimal()
        g["nodos"][0].update(implemented=True, script="bin/one.py")
        (self.dir / "bin" / "one.py").write_text("print('one')\n", encoding="utf-8")
        g["nodos"][1]["precondiciones"] = ["a"]  # signal "a" has no evaluator: unknown
        self.write(g)
        r = self.call("--next")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("one\t"))

    def test_next_refuses_to_propose_on_a_broken_graph(self):
        g = minimal()
        g["nodos"][0]["implemented"] = False
        g["flujo"]["aristas"][0]["si"] = "nope"
        self.write(g)
        r = self.call("--next")
        self.assertEqual(r.returncode, 1)
        self.assertIn("graph is not valid", r.stderr)

    def test_paused_is_a_signal_over_the_marker_file(self):
        e = dict(os.environ, ORCH_DIR=str(self.dir))
        (self.dir / "locks").mkdir()
        (self.dir / "locks" / "loop-paused").write_text("", encoding="utf-8")
        (self.dir / "state" / "policy.json").write_text('{"SLOTS": 1}', encoding="utf-8")
        code = (f"import sys;sys.path.insert(0,{str(ORCH / 'bin')!r});import workflow;"
                "print(workflow.evaluate('paused'))")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=e,
                           cwd=str(self.dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("True", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
