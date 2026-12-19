"""Unit tests for the setup page API (setup_api.py): temp folders only, no tools run, no network, no AI.

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
"""
import glob
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.core import paths  # noqa: E402
from meetings.web import setup_api  # noqa: E402


class SetupApiBase(unittest.TestCase):
    def setUp(self):
        root = self.root = tempfile.mkdtemp(prefix="meetings-setup-test-")  # left in the system temp folder
        self.home = os.path.join(root, "home")
        self.notes = os.path.join(root, "notes")
        self.cfg = os.path.join(self.home, "config.json")
        self.patches = [mock.patch.object(paths, "APP_HOME", self.home), mock.patch.object(paths, "NOTES", self.notes),
                        mock.patch.object(paths, "CONFIG", self.cfg), mock.patch.object(paths, "LOGS", os.path.join(root, "logs")),
                        mock.patch.object(setup_api, "_apply_live", lambda cfg: None)]
        for p in self.patches:
            p.start()
        setup_api._CACHE.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        setup_api._CACHE.clear()

    def write(self, data):
        os.makedirs(self.home, exist_ok=True)
        with open(self.cfg, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def read(self):
        with open(self.cfg, encoding="utf-8") as f:
            return json.load(f)

    def backups(self):
        return sorted(glob.glob(self.cfg + ".bak-*"))


class ConfigTests(SetupApiBase):
    def test_creates_config_without_backup(self):
        code, res = setup_api.post("/api/setup/config", {"me": "  Ada Lovelace "})
        self.assertEqual(code, 200, res)
        self.assertEqual(self.read(), {"me": "Ada Lovelace"})
        self.assertIsNone(res["backup"])
        self.assertEqual(self.backups(), [])

    def test_merge_keeps_unknown_keys_and_backs_up(self):
        self.write({"me": "Old", "projects": [{"name": "X"}], "prep_skip_titles": ["Standup"]})
        code, res = setup_api.post("/api/setup/config", {"me": "New", "llm_order": ["claude", "codex"]})
        self.assertEqual(code, 200, res)
        cfg = self.read()
        self.assertEqual(cfg["me"], "New")
        self.assertEqual(cfg["llm_order"], "claude,codex")
        self.assertEqual(cfg["projects"], [{"name": "X"}])
        self.assertEqual(cfg["prep_skip_titles"], ["Standup"])
        b = self.backups()
        self.assertEqual(len(b), 1)
        self.assertRegex(os.path.basename(b[0]), r"^config\.json\.bak-\d{8}T\d{6}$")
        with open(b[0], encoding="utf-8") as f:
            self.assertEqual(json.load(f)["me"], "Old")
        self.assertEqual(res["backup"], b[0])

    def test_second_backup_in_same_second_does_not_overwrite(self):
        self.write({"me": "A"})
        with mock.patch.object(setup_api, "_now_stamp", return_value="20260101T000000"):
            setup_api.post("/api/setup/config", {"me": "B"})
            setup_api.post("/api/setup/config", {"me": "C"})
        b = self.backups()
        self.assertEqual(len(b), 2)
        contents = []
        for p in b:
            with open(p, encoding="utf-8") as f:
                contents.append(json.load(f)["me"])
        contents.sort()
        self.assertEqual(contents, ["A", "B"])

    def test_unchanged_save_writes_nothing(self):
        self.write({"me": "Same"})
        code, res = setup_api.post("/api/setup/config", {"me": "Same"})
        self.assertEqual(code, 200)
        self.assertEqual(self.backups(), [])

    def test_whitelist_rejects_unknown_and_saves_nothing(self):
        self.write({"me": "Keep"})
        code, res = setup_api.post("/api/setup/config", {"me": "Other", "projects": []})
        self.assertEqual(code, 400)
        self.assertIn("projects", res["errors"])
        self.assertEqual(self.read(), {"me": "Keep"})
        self.assertEqual(self.backups(), [])
        code, res = setup_api.post("/api/setup/config", {"setup_done": True})
        self.assertEqual(code, 400)

    def test_validation(self):
        bad = [
            {"me": ""}, {"me": 5}, {"me": "x" * 121}, {"me": "a\nb"},
            {"llm_order": "claude,gpt"}, {"llm_order": []}, {"llm_order": "claude,claude"}, {"llm_order": [1]},
            {"google_source": "both"},
            {"port": 80}, {"port": 70000}, {"port": True}, {"port": "abc"},
            {"data_dir": "relative/path"}, {"data_dir": ""},
            {"watch_folder": "Drop"},
            {"hide_demo": "yes"},
            {"ignored_calendars": 3}, {"tech_stack": [f"x{i}" for i in range(41)]},
            {"timezone": "Not A Zone!"},
        ]
        for body in bad:
            code, res = setup_api.post("/api/setup/config", body)
            self.assertEqual(code, 400, body)
            self.assertTrue(res["errors"], body)
        self.assertFalse(os.path.exists(self.cfg))
        code, res = setup_api.post("/api/setup/config", {})
        self.assertEqual(code, 400)

    def test_valid_values_are_normalised(self):
        code, res = setup_api.post("/api/setup/config", {
            "me": "Ada", "llm_order": " Codex , claude ", "google_source": "gwscli", "port": "8800",
            "data_dir": "~/Notes", "watch_folder": "", "hide_demo": True,
            "ignored_calendars": "a@example.com, b@example.com\na@example.com", "tech_stack": ["Postgres", " ", "React"]})
        self.assertEqual(code, 200, res)
        cfg = self.read()
        self.assertEqual(cfg["llm_order"], "codex,claude")
        self.assertEqual(cfg["port"], 8800)
        self.assertEqual(cfg["data_dir"], "~/Notes")
        self.assertEqual(cfg["ignored_calendars"], ["a@example.com", "b@example.com"])
        self.assertEqual(cfg["tech_stack"], ["Postgres", "React"])
        self.assertTrue(res["restart_required"])

    def test_restart_only_when_data_dir_or_port_changes(self):
        self.write({"me": "A", "port": 8765})
        self.assertFalse(setup_api.post("/api/setup/config", {"me": "B"})[1]["restart_required"])
        self.assertFalse(setup_api.post("/api/setup/config", {"port": 8765})[1]["restart_required"])
        self.assertTrue(setup_api.post("/api/setup/config", {"port": 8766})[1]["restart_required"])
        self.assertTrue(setup_api.post("/api/setup/config", {"data_dir": os.path.join(tempfile.gettempdir(), "x")})[1]["restart_required"])

    def test_broken_config_is_never_replaced(self):
        os.makedirs(self.home, exist_ok=True)
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write("{not json")
        code, res = setup_api.post("/api/setup/config", {"me": "A"})
        self.assertEqual(code, 409)
        with open(self.cfg, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")
        self.assertEqual(self.backups(), [])

    def test_finish_sets_setup_done(self):
        self.write({"me": "A", "port": 8800, "other": 1})
        code, res = setup_api.post("/api/setup/finish", {})
        self.assertEqual(code, 200)
        self.assertEqual(res["url"], "/")
        self.assertEqual(res["dashboard"], "http://localhost:8800/")
        cfg = self.read()
        self.assertIs(cfg["setup_done"], True)
        self.assertEqual(cfg["other"], 1)

    def test_demo_hide_show_sets_config(self):
        with mock.patch.object(setup_api, "demo", return_value={"available": False, "loaded": None}):
            code, res = setup_api.post("/api/setup/demo", {"action": "hide"})
            self.assertEqual(code, 200, res)
            self.assertIs(self.read()["hide_demo"], True)
            setup_api.post("/api/setup/demo", {"action": "show"})
            self.assertIs(self.read()["hide_demo"], False)
        self.assertEqual(setup_api.post("/api/setup/demo", {"action": "drop"})[0], 400)

    def test_unknown_paths(self):
        self.assertEqual(setup_api.get("/api/setup/nope", {})[0], 404)
        self.assertEqual(setup_api.post("/api/setup/nope", {})[0], 404)


class StatusTests(SetupApiBase):
    def status(self):
        with mock.patch.object(paths, "which", return_value=""), \
                mock.patch.object(setup_api, "SOFFICE_EXTRA", ()), \
                mock.patch.object(setup_api, "google", return_value={"checking": True}), \
                mock.patch.object(setup_api, "demo", return_value={"available": False, "loaded": None}):
            return setup_api.get("/api/setup/status", {"refresh": ["1"]})

    def test_status_without_tools(self):
        code, st = self.status()
        self.assertEqual(code, 200)
        for k in ("platform", "python", "app_home", "notes", "config", "configured", "setup_done", "tools", "anarlog",
                  "google", "demo", "watch_folder", "settings", "timezone", "providers", "logs"):
            self.assertIn(k, st)
        self.assertEqual(set(st["tools"]), {"claude", "codex", "agy", "gemini", "gwscli", "soffice", "uv"})
        self.assertTrue(all(not t["installed"] for t in st["tools"].values()))
        self.assertFalse(st["configured"])
        self.assertEqual(st["app_home"]["path"], self.home)
        self.assertFalse(st["app_home"]["exists"])
        self.assertTrue(st["app_home"]["writable"])
        self.assertEqual(st["watch_folder"]["path"], os.path.join(self.notes, "Drop"))
        json.dumps(st)  # JSON-able

    def test_configured_and_watch_folder_from_config(self):
        drop = os.path.join(self.root, "drop")
        self.write({"me": "Ada", "watch_folder": drop, "setup_done": True, "projects": [1]})
        code, st = self.status()
        self.assertTrue(st["configured"])
        self.assertTrue(st["setup_done"])
        self.assertEqual(st["watch_folder"]["path"], drop)
        self.assertEqual(st["settings"]["me"], "Ada")
        self.assertNotIn("projects", st["settings"])

    def test_test_ai_version_only_by_default(self):
        with mock.patch.object(paths, "which", return_value=""):
            code, res = setup_api.post("/api/setup/test-ai", {"provider": "claude"})
        self.assertEqual(code, 200)
        self.assertFalse(res["ok"])
        self.assertFalse(res["installed"])
        self.assertEqual(setup_api.post("/api/setup/test-ai", {"provider": "gpt"})[0], 400)
        with mock.patch.object(paths, "which", return_value="/bin/fake"), \
                mock.patch.object(setup_api, "_version", return_value=("1.2.3", None)):
            code, res = setup_api.post("/api/setup/test-ai", {"provider": "codex"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "version")

    def test_login_url_filter(self):
        self.assertIsNone(setup_api._login_view({"state": "waiting", "url": "https://evil.example/x"})["url"])
        u = "https://accounts.google.com/o/oauth2/auth?x=1"
        self.assertEqual(setup_api._login_view({"state": "waiting", "url": u})["url"], u)


if __name__ == "__main__":
    unittest.main()
