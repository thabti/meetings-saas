"""Tests for service.py: rendering of launchd/systemd/Task Scheduler definitions and the own-files-only policy.
Nothing is registered: no launchctl, systemctl or schtasks is run.

Run: python3 -I -m unittest discover -s tests -v
"""
import os
import plistlib
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.system import service  # noqa: E402

PY = "/home/u/.local/share/meetings/python"
APP = "/home/u/Library/Application Support/Meetings/app"
LOGS = "/home/u/Library/Logs/Meetings"
DASH, SYNC, PREP = service.JOBS


class CommandTests(unittest.TestCase):
    def test_command_is_python_utf8_isolated_script(self):
        self.assertEqual(service.command(DASH, PY, APP), [PY, "-X", "utf8", "-I", f"{APP}/src/meetings", "server.py"])
        self.assertEqual(service.command(PREP, PY, APP)[-3:], ["--upcoming", "--hours", "24"])

    def test_windows_paths(self):
        cmd = service.command(SYNC, r"C:\py\python.exe", r"C:\Users\u\AppData\Local\Meetings\app", "windows")
        self.assertEqual(cmd[-2:], [r"C:\Users\u\AppData\Local\Meetings\app\src\meetings", "anarlog.py"])

    def test_labels(self):
        self.assertEqual(service.label(DASH, "mac"), "com.meetings.dashboard")
        self.assertEqual(service.label(SYNC, "linux"), "meetings-sync")
        self.assertEqual(service.label(PREP, "windows"), "Meetings Prep")

    def test_env_passes_overrides_and_port_only(self):
        env = service.job_env({"MEETINGS_HOME": "/x", "SECRET": "no", "MEETING_NOTES_DIR": " "}, port=9000, home="/h")
        self.assertEqual(env["MEETINGS_HOME"], "/x")
        self.assertEqual(env["MEETING_DASH_PORT"], "9000")
        self.assertNotIn("SECRET", env)
        self.assertNotIn("MEETING_NOTES_DIR", env)  # blank values are not passed
        self.assertTrue(env["PATH"].startswith("/h/.local/bin:"))
        self.assertNotIn("PATH", service.job_env({}, platform="windows"))


class PlistTests(unittest.TestCase):
    def test_dashboard_keeps_running(self):
        text = service.render_plist(DASH, PY, APP, LOGS, {"MEETING_DASH_PORT": "9000"})
        self.assertIn(service.OWNED_MARK, text)
        d = plistlib.loads(text.encode())
        self.assertEqual(d["Label"], "com.meetings.dashboard")
        self.assertTrue(d["KeepAlive"] and d["RunAtLoad"])
        self.assertEqual(d["ProgramArguments"], [PY, "-X", "utf8", "-I", f"{APP}/src/meetings", "server.py"])
        self.assertEqual(d["StandardOutPath"], f"{LOGS}/dashboard.log")
        self.assertEqual(service.plist_port(text), 9000)

    def test_periodic_with_watch_paths(self):
        d = plistlib.loads(service.render_plist(SYNC, PY, APP, LOGS, {}, watch=("/a/app.db",)).encode())
        self.assertEqual(d["StartInterval"], 300)
        self.assertEqual(d["WatchPaths"], ["/a/app.db"])
        self.assertNotIn("KeepAlive", d)
        d = plistlib.loads(service.render_plist(PREP, PY, APP, LOGS, {}).encode())
        self.assertEqual(d["StartInterval"], 1800)
        self.assertFalse(d["RunAtLoad"])
        self.assertIsNone(service.plist_port(service.render_plist(PREP, PY, APP, LOGS, {})))

    def test_render_is_stable(self):
        self.assertEqual(service.render_plist(DASH, PY, APP, LOGS, {"B": "1", "A": "2"}),
                         service.render_plist(DASH, PY, APP, LOGS, {"A": "2", "B": "1"}))


class SystemdTests(unittest.TestCase):
    def test_quote(self):
        self.assertEqual(service.sd_quote('a "b" 50% $X'), '"a \\"b\\" 50%% $$X"')

    def test_dashboard_service(self):
        units = service.render_systemd(DASH, PY, APP, LOGS, {"MEETING_DASH_PORT": "9000"})
        self.assertEqual(list(units), ["meetings-dashboard.service"])
        text = units["meetings-dashboard.service"]
        self.assertIn(service.OWNED_MARK, text)
        self.assertIn("Restart=always", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertIn(f'ExecStart="{PY}" "-X" "utf8" "-I" "{APP}/src/meetings" "server.py"', text)
        self.assertIn(f"StandardOutput=append:{LOGS}/dashboard.log", text)
        self.assertEqual(service.unit_port(text), 9000)

    def test_periodic_gets_timer(self):
        units = service.render_systemd(PREP, PY, APP, LOGS, {})
        self.assertIn("Type=oneshot", units["meetings-prep.service"])
        timer = units["meetings-prep.timer"]
        self.assertIn("OnUnitActiveSec=30min", timer)
        self.assertIn("Unit=meetings-prep.service", timer)
        self.assertEqual(service.systemd_units(service.JOBS),
                         ["meetings-dashboard.service", "meetings-sync.timer", "meetings-prep.timer"])

    def test_cron_fallback(self):
        lines = service.render_cron(service.JOBS, PY, APP, LOGS, {"MEETING_DASH_PORT": "9000"})
        self.assertTrue(lines[0].startswith("@reboot "))
        self.assertTrue(lines[1].startswith("*/5 * * * * "))
        self.assertIn("'/home/u/Library/Application Support/Meetings/app'", lines[0])
        self.assertIn("MEETING_DASH_PORT=9000", lines[0])


class WindowsTests(unittest.TestCase):
    APPW = r"C:\Users\u\AppData\Local\Meetings\app"
    PYW = r"C:\uv\python\pythonw.exe"

    def test_task_command_runs_launcher_hidden(self):
        tr = service.win_tr(SYNC, self.PYW, self.APPW, r"C:\M\service\env.json")
        self.assertEqual(tr, f'"{self.PYW}" -X utf8 -I "{self.APPW}\\src\\meetings" service.py run sync --env-file "C:\\M\\service\\env.json"')

    def test_schtasks_args(self):
        a = service.schtasks_create(SYNC, self.PYW, self.APPW)
        self.assertEqual(a[:4], ["schtasks", "/Create", "/TN", "Meetings Sync"])
        self.assertEqual(a[a.index("/SC") + 1:a.index("/SC") + 4], ["MINUTE", "/MO", "5"])
        x = service.schtasks_create(DASH, self.PYW, self.APPW, xml_path=r"C:\t.xml")
        self.assertEqual(x[-3:], ["/XML", r"C:\t.xml", "/F"])
        o = service.schtasks_create(DASH, self.PYW, self.APPW, schedule="ONLOGON")
        self.assertIn("ONLOGON", o)

    def test_task_xml(self):
        text = service.render_task_xml(DASH, self.PYW, self.APPW, r"PC\u & co", "2026-01-01T00:00:00")
        self.assertIn(service.OWNED_MARK, text)
        self.assertIn(r"<UserId>PC\u &amp; co</UserId>", text)
        self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", text)
        self.assertIn("<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>", text)
        self.assertIn("run dashboard", text)
        from xml.dom import minidom
        minidom.parseString(text.replace('encoding="UTF-16"', 'encoding="UTF-8"').encode())  # well-formed

    def test_task_ownership(self):
        self.assertTrue(service.task_is_ours(f"<Description>{service.OWNED_MARK}</Description>", self.APPW))
        self.assertTrue(service.task_is_ours(f"<Arguments>-I \"{self.APPW}\\SERVICE.py\"</Arguments>", self.APPW))
        self.assertFalse(service.task_is_ours("<Arguments>something else</Arguments>", self.APPW))


class OwnFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.out = []

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, name):
        return os.path.join(self.d, name)

    def read(self, name):
        with open(self.p(name), encoding="utf-8") as f:
            return f.read()

    def test_new_same_ours_foreign(self):
        mine = f"# {service.OWNED_MARK}\nv1\n"
        self.assertEqual(service.write_owned(self.p("a"), mine, say=self.out.append), "new")
        self.assertEqual(service.write_owned(self.p("a"), mine, say=self.out.append), "same")
        self.assertEqual(service.write_owned(self.p("a"), mine + "v2\n", say=self.out.append), "ours")
        self.assertIn("v2", self.read("a"))
        with open(self.p("b"), "w", encoding="utf-8") as f:
            f.write("somebody else's unit\n")
        self.assertEqual(service.write_owned(self.p("b"), mine, say=self.out.append), "foreign")
        self.assertEqual(self.read("b"), "somebody else's unit\n")  # never replaced
        self.assertEqual(sorted(os.listdir(self.d)), ["a", "b"])  # no temp files left

    def test_dry_run_writes_nothing(self):
        self.assertEqual(service.write_owned(self.p("a"), "x", dry=True, say=self.out.append), "new")
        self.assertEqual(os.listdir(self.d), [])

    def test_move_aside_only_ours_never_onto_existing(self):
        with open(self.p("ours.plist"), "w", encoding="utf-8") as f:
            f.write(f"<!-- {service.OWNED_MARK} -->")
        with open(self.p("theirs.plist"), "w", encoding="utf-8") as f:
            f.write("x")
        dest = self.p("old")
        os.makedirs(dest)
        with open(os.path.join(dest, "ours.plist.T"), "w", encoding="utf-8") as f:
            f.write("earlier")
        moved = service.move_aside(self.p("ours.plist"), dest, say=self.out.append, stamp="T")
        self.assertEqual(moved, os.path.join(dest, "ours.plist.T_2"))
        self.assertFalse(os.path.exists(self.p("ours.plist")))
        with open(os.path.join(dest, "ours.plist.T"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "earlier")
        self.assertIsNone(service.move_aside(self.p("theirs.plist"), dest, say=self.out.append))
        self.assertTrue(os.path.exists(self.p("theirs.plist")))
        self.assertIsNone(service.move_aside(self.p("missing"), dest, say=self.out.append))

    def test_dry_run_commands_not_executed(self):
        ctx = service.Ctx(dry=True, app_dir=APP, python=PY, platform="linux", unit_dir=self.d)
        with mock.patch("subprocess.run") as run, mock.patch("builtins.print"):
            self.assertEqual(ctx.run(["systemctl", "--user", "enable", "x"]), (0, ""))
            run.assert_not_called()

    def test_previous_port_from_own_unit(self):
        ctx = service.Ctx(app_dir=APP, python=PY, platform="linux", unit_dir=self.d)
        text = service.render_systemd(DASH, PY, APP, LOGS, {"MEETING_DASH_PORT": "9100"})["meetings-dashboard.service"]
        with open(self.p("meetings-dashboard.service"), "w", encoding="utf-8") as f:
            f.write(text)
        self.assertEqual(service.previous_port(ctx), 9100)
        with open(self.p("meetings-dashboard.service"), "w", encoding="utf-8") as f:
            f.write(text.replace(service.OWNED_MARK, "someone else"))
        self.assertIsNone(service.previous_port(ctx))


if __name__ == "__main__":
    unittest.main()
