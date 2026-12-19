"""Every job name the app uses resolves to a module that imports (src/meetings/core/scripts.py). No network, no AI.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import importlib
import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import scripts  # noqa: E402
from meetings.system import service  # noqa: E402
from meetings.web import server  # noqa: E402


class ScriptNameTests(unittest.TestCase):
    def test_every_script_and_alias_resolves_to_a_module_that_imports(self):
        for name in [*scripts.SCRIPTS, *scripts.ALIASES]:
            mod = scripts.module_for(name)
            self.assertTrue(mod.startswith("meetings."), name)
            importlib.import_module(mod)

    def test_aliases_point_at_current_names(self):
        for old, new in scripts.ALIASES.items():
            self.assertIn(new, scripts.SCRIPTS, old)
            self.assertNotIn(old, scripts.SCRIPTS, f"{old} is an alias, not a current name")

    def test_names_used_by_the_service_and_the_dashboard_resolve(self):
        used = [j.script for j in service.JOBS] + [a for j in service.JOBS for a in j.args if a.endswith(".py")]
        used += [st[0] for _, st in server.STEPS] + list(server.STEP_PRIORITY)
        for name in used:
            scripts.module_for(name)   # KeyError = a job that would fail with "unknown script"

    def test_cmd_runs_the_package(self):
        cmd = scripts.cmd("anarlog.py", "--x")
        self.assertEqual(cmd[1:4], ["-X", "utf8", "-I"])
        self.assertTrue(cmd[4].endswith("meetings"))
        self.assertEqual(cmd[5:], ["anarlog.py", "--x"])
        with self.assertRaises(KeyError):
            scripts.cmd("nope.py")


if __name__ == "__main__":
    unittest.main()
