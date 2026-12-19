"""Sign-in helpers for the setup page (cli_login.py, setup_api accounts/sign-in): parsing and safety, no real logins.

Run: python3 -X utf8 -I -m unittest discover -s tests -v      (from the repo root)
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.web import cli_login  # noqa: E402
from meetings.web import setup_api  # noqa: E402


class ParseTests(unittest.TestCase):
    def test_claude_status_keeps_no_personal_fields(self):
        out = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": "someone@example.com", "orgName": "X"})
        self.assertEqual(cli_login.parse_claude(out, 0), {"signed_in": True, "detail": "Claude subscription"})
        self.assertFalse(cli_login.parse_claude(json.dumps({"loggedIn": False}), 1)["signed_in"])
        self.assertFalse(cli_login.parse_claude("Error: something", 1)["signed_in"])

    def test_codex_status(self):
        self.assertEqual(cli_login.parse_codex("Logged in using ChatGPT\n", 0), {"signed_in": True, "detail": "via ChatGPT"})
        self.assertFalse(cli_login.parse_codex("Not logged in\n", 1)["signed_in"])
        self.assertFalse(cli_login.parse_codex("Not logged in\n", 0)["signed_in"])

    def test_install_commands_per_system(self):
        for plat in ("mac", "linux", "windows"):
            with mock.patch.object(cli_login.paths, "PLATFORM", plat):
                self.assertTrue(cli_login.install_commands("claude")["commands"])
                self.assertTrue(cli_login.install_commands("codex")["commands"])


class SigninViewTests(unittest.TestCase):
    def test_only_the_tools_own_sign_in_pages_reach_the_browser(self):
        ok = setup_api._signin_view("claude", {"state": "waiting", "url": "https://claude.ai/oauth/authorize?x=1"})
        self.assertTrue(ok["url"])
        self.assertTrue(setup_api._signin_view("codex", {"url": "https://auth.openai.com/oauth/authorize"})["url"])
        for bad in ("https://evil.example/claude.ai", "https://claude.ai.evil.example/", "http://claude.ai/"):
            self.assertIsNone(setup_api._signin_view("claude", {"url": bad})["url"], bad)
        self.assertIsNone(setup_api._signin_view("codex", {"url": "https://claude.ai/x"})["url"])

    def test_unknown_tool_refused(self):
        self.assertEqual(setup_api.signin({"tool": "bash"})[0], 400)


class GoogleClientTests(unittest.TestCase):
    def test_rejects_files_that_are_not_desktop_clients(self):
        for raw in ("not json", json.dumps({"x": 1}), json.dumps({"web": {"client_id": "a.apps.googleusercontent.com", "client_secret": "s"}}),
                    json.dumps({"installed": {"client_id": "a@b", "client_secret": "s"}})):
            self.assertEqual(setup_api.google_client({"json": raw})[0], 400, raw)

    def test_saves_privately_and_never_replaces(self):
        raw = json.dumps({"installed": {"client_id": "1-a.apps.googleusercontent.com", "client_secret": "s"}})
        with tempfile.TemporaryDirectory() as d, mock.patch.object(setup_api.paths, "APP_HOME", d), \
                mock.patch.object(setup_api.paths, "which", lambda *a: "/bin/gwscli"), \
                mock.patch.object(setup_api.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as run:
            code, res = setup_api.google_client({"json": raw})
            self.assertEqual(code, 200)
            self.assertTrue(os.path.isfile(res["saved"]))
            if os.name != "nt":
                self.assertEqual(os.stat(res["saved"]).st_mode & 0o777, 0o600)
            self.assertIn(f"--oauth_client_file={res['saved']}", run.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
