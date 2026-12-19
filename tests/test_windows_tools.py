"""Outside tools start safely on Windows: npm .cmd shims are run as node + script (meetings.core.compat.argv), so
cmd.exe never parses our arguments. No network, no AI.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import compat  # noqa: E402
from meetings.web import setup_api  # noqa: E402
from unittest import mock  # noqa: E402

# what `npm i -g @anthropic-ai/claude-code` writes as %APPDATA%\npm\claude.cmd (cmd-shim)
NPM_SHIM = r"""@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0

IF EXIST "%dp0%\node.exe" (
  SET "_prog=%dp0%\node.exe"
) ELSE (
  SET "_prog=node"
  SET PATHEXT=%PATHEXT:;.JS;=;%
)

endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\node_modules\@anthropic-ai\claude-code\cli.js" %*
"""
OLD_SHIM = '@"%~dp0\\node_modules\\pkg\\bin\\tool.exe"   %*\n'


def touch(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class ArgvTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="meetings-shim-")

    def test_unchanged_off_windows_and_for_exes(self):
        self.assertEqual(compat.argv(["claude", "-p"], windows=False), ["claude", "-p"])
        self.assertEqual(compat.argv([r"C:\x\claude.exe", "-p"], windows=True), [r"C:\x\claude.exe", "-p"])

    def test_npm_shim_runs_node_and_the_script(self):
        shim = os.path.join(self.d, "claude.cmd")
        touch(shim, NPM_SHIM)
        script = os.path.join(self.d, "node_modules", "@anthropic-ai", "claude-code", "cli.js")
        touch(script)
        node = os.path.join(self.d, "node.exe")
        touch(node)
        schema = '{"type": "object", "description": "a & b | <c> ^ %PATH% \\"q\\""}'
        got = compat.argv([shim, "-p", "--json-schema", schema], windows=True)
        self.assertEqual(got, [node, script, "-p", "--json-schema", schema])   # arguments untouched

    def test_shim_wrapping_an_exe(self):
        shim = os.path.join(self.d, "tool.cmd")
        touch(shim, OLD_SHIM)
        exe = os.path.join(self.d, "node_modules", "pkg", "bin", "tool.exe")
        touch(exe)
        self.assertEqual(compat.argv([shim, "--version"], windows=True), [exe, "--version"])

    def test_unknown_shims_are_left_alone(self):
        shim = os.path.join(self.d, "odd.cmd")
        touch(shim, "@echo hello %*\n")
        self.assertEqual(compat.argv([shim, "x"], windows=True), [shim, "x"])
        missing = os.path.join(self.d, "gone.cmd")
        touch(missing, NPM_SHIM)   # its script is not there
        self.assertEqual(compat.argv([missing], windows=True), [missing])

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_a_real_cmd_tool_gets_its_arguments_intact(self):
        """End to end on Windows: a node-less shim that wraps python, called with cmd.exe's special characters."""
        exe = os.path.join(self.d, "node_modules", "pkg", "bin", "echoargs.exe")
        os.makedirs(os.path.dirname(exe))
        import shutil
        shutil.copy(sys.executable, exe)   # a real .exe: python itself
        shim = os.path.join(self.d, "echoargs.cmd")
        touch(shim, OLD_SHIM.replace("tool.exe", "echoargs.exe"))
        tricky = '{"a": "x & y | <z> ^ %PATH% \\"q\\""}'
        import subprocess
        r = subprocess.run(compat.argv([shim, "-c", "import sys; print(sys.argv[1])", tricky]), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), tricky)


class TimezoneTests(unittest.TestCase):
    def test_names_are_accepted_without_a_zone_database(self):
        """Windows has no zone database (no tzdata package): valid-looking names must still save."""
        with mock.patch.object(setup_api, "_tz_database", return_value=False):
            self.assertEqual(setup_api._timezone("Asia/Riyadh"), "Asia/Riyadh")
            with self.assertRaises(ValueError):
                setup_api._timezone("Arab Standard Time")

    def test_unknown_names_are_refused_with_a_database(self):
        if not setup_api._tz_database():
            self.skipTest("no zone database here")
        self.assertEqual(setup_api._timezone("Europe/Paris"), "Europe/Paris")
        with self.assertRaises(ValueError):
            setup_api._timezone("Mars/Olympus")

    def test_windows_never_reports_a_windows_zone_name(self):
        with mock.patch.object(setup_api.os, "name", "nt"), mock.patch.dict(os.environ, {"TZ": ""}):
            self.assertEqual(setup_api.local_timezone(), "")   # the page then uses the browser's IANA zone


if __name__ == "__main__":
    unittest.main()
