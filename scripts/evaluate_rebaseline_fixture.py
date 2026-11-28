"""Synthetic-only fixed DAG for the zero-model launcher preflight."""

BASE = {f"{name}.py": "def value():\n    raise NotImplementedError\n" for name in ("alpha", "beta", "child", "join")}
OUTPUTS = {task: {f"{file}.py": f"def value():\n    return {value}\n"}
           for task, file, value in (("a", "alpha", 10), ("b", "beta", 20), ("c", "child", 30), ("d", "join", 40))}
PUBLIC = """import unittest
from bridge import call

class Fixture(unittest.TestCase):
    def test_a(self):
        self.assertEqual(call("alpha", "value"), 10)

    def test_b(self):
        self.assertEqual(call("beta", "value"), 20)

    def test_c(self):
        self.assertEqual(call("child", "value"), 30)

    def test_d(self):
        self.assertEqual(call("join", "value"), 40)
"""

GRAPH = [{"id": task, "title": f"Fixture task {task}", "instructions": f"Implement the fixed public contract for {file}",
          "depends_on": dependencies, "read_paths": [], "write_paths": [file], "priority": 1,
          "objective_ids": [f"objective-{task}"], "acceptance_refs": [f"test_{task}"]}
         for task, file, dependencies in (("a", "alpha.py", []), ("b", "beta.py", []),
                                           ("c", "child.py", ["a"]), ("d", "join.py", ["b", "c"]))]

FIXTURE = {"id": "local", "name": "Deterministic scheduling preflight", "base_files": BASE, "graph": GRAPH,
           "requirement": "Implement the four independent fixture behaviors and keep their frozen Python interfaces.",
           "public_acceptance": PUBLIC}
