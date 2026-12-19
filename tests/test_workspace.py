"""Unit tests for Google Workspace access (gwscli + claude.ai connectors): no network, no gwscli calls, no AI.

Run: python3 -I -m unittest discover -s tests -v      (from the repo root)
"""
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "src"))

from meetings.ai import enrich  # noqa: E402
from meetings.google import gather  # noqa: E402
from meetings.sources import google_meet  # noqa: E402
from meetings.sources import transcripts  # noqa: E402
from meetings.google import gws_mcp  # noqa: E402
from meetings.google import mail_view  # noqa: E402
from meetings.google import workspace  # noqa: E402

HELP = """Retrieves an email thread.

Usage:
  gwscli gmail get_thread [flags]

Flags:
      --messageFormat string   Optional. The format.
                               Second line of the description.
      --threadId string        Required. The thread id.
      --pageSize int           Optional. How many.
      --participants stringArray   Optional. Emails.
      --pendingInvites             Optional. A switch.
      --schema                 Print the output schema and structure, then exit.
      --show-scopes            Show the OAuth scopes required for this command in the help output.

Global Flags:
  -h, --help                 Print help message
      --oauth_token string   OAuth token to authenticate requests directly
"""

APPROVAL = ('This agent wants to read **"2027 proposal"** from an external user. Do you want to allow this?\n'
            "approval_choice (Options: Allow once, Don't allow): Error: confirmation required via stdin, but received "
            "empty or closed input; expected one of [ALLOW_ONCE, DENY_ONCE]")


class ArgvTests(unittest.TestCase):
    def test_types(self):
        argv = workspace.args_to_argv({"threadId": "abc", "pageSize": 5, "flag": True, "off": False,
                                       "participants": ["a@x", "b@x"], "searchParameters": {"keywords": ["k"]},
                                       "none": None})
        self.assertEqual(argv, ["--threadId", "abc", "--pageSize", "5", "--flag=true", "--off=false",
                                "--participants", "a@x", "--participants", "b@x",
                                "--searchParameters", '{"keywords": ["k"]}'])

    def test_rejects_odd_flag_names(self):
        self.assertEqual(workspace.args_to_argv({"--x; rm": "1", "a b": 2}), [])


class ClassifyTests(unittest.TestCase):
    def test_approval_is_never_ok(self):
        kind, msg = workspace.classify(1, "", APPROVAL)
        self.assertEqual(kind, "approval")
        self.assertIn("2027 proposal", msg)

    def test_auth_and_errors(self):
        self.assertEqual(workspace.classify(1, "", "Error: unauthenticated, run gwscli auth login")[0], "auth")
        self.assertEqual(workspace.classify(2, "", "boom")[0], "error")
        self.assertEqual(workspace.classify(0, "{}", "")[0], "ok")
        # data that merely contains "401" or "auth login" is not an auth error
        self.assertEqual(workspace.classify(0, '{"t": "2026-12-06T10:34:31.914018Z", "n": "auth login guide"}', "")[0], "ok")

    def test_run_refuses_write_actions_without_calling(self):
        with mock.patch("subprocess.run") as sp:
            self.assertEqual(workspace.run("gmail", "send_message", {})[0], "error")
            self.assertEqual(workspace.run("drive", "trash_file", {})[0], "error")
            sp.assert_not_called()

    def test_run_never_reads_stdin(self):
        done = mock.Mock(returncode=0, stdout='{"ok": 1}', stderr="")
        with mock.patch.object(workspace, "binary", return_value="/bin/gwscli"), \
                mock.patch("subprocess.run", return_value=done) as sp:
            self.assertEqual(workspace.run("calendar", "list_calendars", {}), ("ok", {"ok": 1}))
            self.assertIs(sp.call_args.kwargs["stdin"], workspace.subprocess.DEVNULL)

    def test_run_maps_tool_errors(self):
        out = json.dumps({"content": [{"type": "text", "text": "Document not found or unavailable."}], "isError": True})
        with mock.patch.object(workspace, "binary", return_value="/bin/gwscli"), \
                mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=out, stderr="")):
            kind, msg = workspace.run("docs", "read_doc", {"documentId": "x"})
        self.assertEqual(kind, "error")
        self.assertIn("not found", msg)


class HelpTests(unittest.TestCase):
    def test_parse_help(self):
        desc, schema = workspace.parse_help(HELP)
        self.assertEqual(desc, "Retrieves an email thread.")
        p = schema["properties"]
        self.assertEqual(set(p), {"messageFormat", "threadId", "pageSize", "participants", "pendingInvites"})
        self.assertEqual(schema["required"], ["threadId"])
        self.assertEqual(p["pageSize"]["type"], "integer")
        self.assertEqual(p["participants"], {"type": "array", "description": "Optional. Emails.", "items": {"type": "string"}})
        self.assertEqual(p["pendingInvites"]["type"], "boolean")
        self.assertIn("Second line", p["messageFormat"]["description"])


class RouteTests(unittest.TestCase):
    G = ["mcp__claude_ai_Gmail__get_thread", "mcp__claude_ai_Google_Drive__search_files"]

    def mode(self, m):
        return mock.patch.dict(os.environ, {"MEETINGS_GOOGLE_SOURCE": m})

    def test_split_tool(self):
        self.assertEqual(workspace.split_tool("mcp__claude_ai_Gmail__get_thread"), ("gmail", "get_thread"))
        self.assertEqual(workspace.split_tool("mcp__claude_ai_Google_Sheets__get_values"), ("sheets", "get_values"))
        self.assertIsNone(workspace.split_tool("mcp__claude_ai_Gmail__download_gmail_attachment"))  # no gwscli action
        self.assertIsNone(workspace.split_tool("mcp__claude_ai_Gmail__send_message"))
        self.assertIsNone(workspace.split_tool("WebSearch"))

    def test_auto_keeps_connectors_as_fallback(self):
        with self.mode("auto"):
            allowed, gws, note = workspace.route(self.G + ["WebSearch"], healthy=True)
        self.assertEqual(gws, ["drive_search_files", "gmail_get_thread"])
        self.assertIn("mcp__gws__gmail_get_thread", allowed)
        self.assertIn("mcp__claude_ai_Gmail__get_thread", allowed)
        self.assertIn("WebSearch", allowed)
        self.assertIn("approval", note)

    def test_gwscli_only_drops_connectors(self):
        with self.mode("gwscli"):
            allowed, gws, _ = workspace.route(self.G, healthy=True)
        self.assertEqual(sorted(allowed), ["mcp__gws__drive_search_files", "mcp__gws__gmail_get_thread"])

    def test_connectors_mode_and_unhealthy_unchanged(self):
        with self.mode("connectors"):
            self.assertEqual(workspace.route(self.G, healthy=True), (self.G, [], ""))
        with self.mode("auto"):
            self.assertEqual(workspace.route(self.G, healthy=False), (self.G, [], ""))

    def test_direct_gws_tools(self):
        with self.mode("auto"):
            allowed, gws, _ = workspace.route(["mcp__gws__chat_search_messages", "mcp__gws__chat_send_message"], healthy=True)
        self.assertEqual(gws, ["chat_search_messages"])  # send is not a read action: dropped
        self.assertEqual(allowed, ["mcp__gws__chat_search_messages"])
        with self.mode("auto"):  # without gwscli the Chat tool simply isn't offered
            self.assertEqual(workspace.route(["mcp__gws__chat_search_messages"], healthy=False), ([], [], ""))

    def test_mcp_config(self):
        cfg = json.loads(workspace.mcp_config(["gmail_get_thread"]))
        args = cfg["mcpServers"]["gws"]["args"]
        self.assertEqual(args[:3], ["-X", "utf8", "-I"])
        self.assertTrue(args[3].endswith("meetings") and args[4] == "gws_mcp.py")
        self.assertEqual(args[-2:], ["--allow", "gmail_get_thread"])


class StatusTests(unittest.TestCase):
    def test_parse_mcp_list(self):
        out = ("Checking MCP server health…\n\nclaude.ai Gmail: https://gmailmcp.googleapis.com/mcp/v1 - ✔ Connected\n"
               "claude.ai Google Drive: https://drivemcp.googleapis.com/mcp/v1 - ! Needs authentication\n"
               "claude.ai Notion: https://mcp.notion.com/mcp - ! Needs authentication\n")
        st = workspace.parse_mcp_list(out)
        self.assertEqual(st, {"gmail": {"ok": True, "state": "Connected"},
                              "drive": {"ok": False, "state": "Needs authentication"}})

    def test_summarize_levels(self):
        st = {"gwscli": {"services": {"gmail": {"ok": False}, "drive": {"ok": True}, "chat": {"ok": False}}},
              "connectors": {"services": {"gmail": {"ok": True}, "drive": {"ok": True}}}}
        rows = {r["service"]: r for r in workspace.summarize(st)}
        self.assertEqual(rows["gmail"]["level"], "partial")
        self.assertEqual(rows["drive"]["level"], "ok")
        self.assertEqual(rows["chat"]["level"], "down")
        self.assertIsNone(rows["chat"]["connector"])
        self.assertEqual(rows["calendar"]["level"], "down")


class McpServerTests(unittest.TestCase):
    TOOLS = [{"name": "gmail_get_thread", "description": "d", "inputSchema": {"type": "object"}},
             {"name": "drive_search_files", "description": "d", "inputSchema": {"type": "object"}}]

    def call(self, msg, allowed):
        return gws_mcp.handle(msg, allowed, lambda: self.TOOLS)

    def test_allow_list(self):
        self.assertEqual(gws_mcp.allowed_from_argv(["x", "--allow", "gmail_get_thread,gmail_send_message,bogus"]),
                         {"gmail_get_thread"})
        res = self.call({"method": "tools/list"}, {"gmail_get_thread"})
        self.assertEqual([t["name"] for t in res["tools"]], ["gmail_get_thread"])
        self.assertTrue(res["tools"][0]["annotations"]["readOnlyHint"])

    def test_call_not_allowed(self):
        res = self.call({"method": "tools/call", "params": {"name": "drive_search_files"}}, {"gmail_get_thread"})
        self.assertTrue(res["isError"])

    def test_call_approval_is_reported_not_answered(self):
        with mock.patch.object(workspace, "run", return_value=("approval", "Google asks you to approve")), \
                mock.patch.object(workspace, "note") as note:
            res = self.call({"method": "tools/call", "params": {"name": "gmail_get_thread", "arguments": {"threadId": "a"}}},
                            {"gmail_get_thread"})
        self.assertTrue(res["isError"])
        self.assertIn("claude_ai connector", res["content"][0]["text"])
        note.assert_called_once()

    def test_call_ok(self):
        with mock.patch.object(workspace, "run", return_value=("ok", {"id": "t"})):
            res = self.call({"method": "tools/call", "params": {"name": "gmail_get_thread", "arguments": {}}},
                            {"gmail_get_thread"})
        self.assertEqual(json.loads(res["content"][0]["text"]), {"id": "t"})


class MailViewTests(unittest.TestCase):
    def test_strip_quoted(self):
        body = ("Thanks, see below.\n\nRegards,\nAli\n\nOn Thu, 27 Nov 2026 at 14:21, Rita <s@x.com>\nwrote:\n\n> old\n> text")
        self.assertEqual(mail_view.strip_quoted(body), "Thanks, see below.\n\nRegards,\nAli")
        outlook = "New text\n\n________________________________\nFrom: Bob\nSent: Monday\n\nold"
        self.assertEqual(mail_view.strip_quoted(outlook), "New text")
        legal = "Hi\n\nMohamed\n\n" + "ـ" * 40 + "\n\nDisclaimer, The information contained in this email..."
        self.assertEqual(mail_view.strip_quoted(legal), "Hi\n\nMohamed")
        self.assertTrue(mail_view.strip_quoted("x" * 20000).endswith("[…]"))

    def test_from_gws(self):
        d = {"viewUrl": "https://mail.google.com/mail/?#all/1", "messages": [
            {"internalDate": "2", "sender": "b@x.com", "toRecipients": ["a@x.com"], "date": "2026-11-30T12:00:00Z",
             "plaintextBody": "Second", "viewUrl": "https://mail.google.com/m2",
             "attachments": [{"filename": "image001.png"}, {"filename": "plan.xlsx", "mimeType": "application/x"}],
             "addressDisplayNames": [{"emailAddress": "b@x.com", "displayName": "Bob"}]},
            {"internalDate": "1", "sender": "a@x.com", "subject": "Plan", "date": "2026-11-29T12:00:00Z",
             "plaintextBody": "First", "viewUrl": "javascript:alert(1)"}]}
        out = mail_view.from_gws(d)
        self.assertEqual(out["subject"], "Plan")
        self.assertEqual([m["body"] for m in out["messages"]], ["First", "Second"])  # oldest first
        self.assertEqual(out["messages"][1]["from"], "Bob <b@x.com>")
        self.assertEqual(out["messages"][1]["attachments"], [{"filename": "plan.xlsx", "mime": "application/x"}])
        self.assertEqual(out["messages"][0]["url"], "")  # unsafe link dropped
        self.assertEqual(out["source"], "gwscli")


class ChatContextTests(unittest.TestCase):
    def test_chat_url(self):
        self.assertEqual(enrich.chat_url("spaces/AAAAbcdEfGh/messages/XyZ123abcDE.XyZ123abcDE"),
                         "https://chat.google.com/room/AAAAbcdEfGh/XyZ123abcDE")
        self.assertEqual(enrich.chat_url("javascript:x"), "")

    def test_clean_chats(self):
        out = enrich.clean_chats([{"text": "hi", "from": "A", "message_id": "spaces/S/messages/T.T"}, {"from": "no text"}]
                                 + [{"text": str(i)} for i in range(10)])
        self.assertEqual(len(out), 4)  # capped at 5 inputs, the one without text dropped
        self.assertEqual(out[0]["url"], "https://chat.google.com/room/S/T")


class DirectFetchTests(unittest.TestCase):
    """Pure fetches skip the AI when gwscli answers, and fall back when it doesn't."""

    def test_direct_respects_connectors_mode(self):
        with mock.patch.dict(os.environ, {"MEETINGS_GOOGLE_SOURCE": "connectors"}), \
                mock.patch.object(workspace, "run") as run:
            self.assertIsNone(workspace.direct("drive", "search_files", {}))
            run.assert_not_called()

    def test_gemini_list_pages_and_shortcuts(self):
        pages = [{"files": [{"id": "d1", "title": "A - Notes by Gemini", "mimeType": "application/vnd.google-apps.document"},
                            {"id": "s1", "title": "B", "mimeType": "application/vnd.google-apps.shortcut",
                             "shortcutDetails": {"targetFileId": "d2"}},
                            {"id": "x", "title": "pdf", "mimeType": "application/pdf"}], "nextPageToken": "t"},
                 {"files": [{"id": "d3", "title": "C", "mimeType": "application/vnd.google-apps.document"}]}]
        with mock.patch.object(workspace, "direct", side_effect=pages) as d:
            out = google_meet.list_docs_gws(__import__("datetime").date(2026, 12, 1))
        self.assertEqual([x["id"] for x in out], ["d1", "d2", "d3"])
        self.assertEqual(out[1]["url"], "https://docs.google.com/document/d/d2")
        self.assertIn("modifiedTime > '2026-12-01T00:00:00'", d.call_args_list[0].args[2]["query"])
        self.assertEqual(d.call_args_list[1].args[2]["pageToken"], "t")

    def test_gemini_list_unavailable(self):
        with mock.patch.object(workspace, "direct", return_value=None):
            self.assertIsNone(google_meet.list_docs_gws(__import__("datetime").date(2026, 12, 1)))

    def test_doc_text_direct_no_ai(self):
        with mock.patch.object(workspace, "direct", return_value={"fileContent": "# Notes"}), \
                mock.patch("subprocess.run") as sp:
            self.assertEqual(transcripts.doc_text("abcdefghijkl"), "# Notes")
            sp.assert_not_called()


class GatherJudgeTests(unittest.TestCase):
    """Plan -> gwscli gather -> text-model judge: the model only picks ids; facts and links come from Google."""
    THREAD = {"id": "t1", "viewUrl": "https://mail.google.com/mail/#all/t1", "messages": [
        {"internalDate": "1", "sender": "a@x.com", "subject": "Spec", "date": "2026-12-01T10:00:00Z",
         "plaintextBody": "See the spec\n<https://docs.google.com/document/d/abc>\njoin https://meet.google.com/x-y-z",
         "attachments": [{"filename": "image001.png"}, {"filename": "plan.pdf", "mimeType": "application/pdf"}],
         "addressDisplayNames": [{"emailAddress": "a@x.com", "displayName": "Ann"}]}]}

    def test_links_in(self):
        links = gather.links_in("Design guide\n<https://example.atlassian.net/wiki/spaces/x/pages/1>. Call https://zoom.us/j/1")
        self.assertEqual(links, [("https://example.atlassian.net/wiki/spaces/x/pages/1", "Design guide", "confluence")])

    def test_thread_record(self):
        r = gather.thread_record(self.THREAD)
        self.assertEqual((r["subject"], r["from"], r["url"]), ("Spec", "Ann", "https://mail.google.com/mail/#all/t1"))
        self.assertEqual(r["attachments"], [{"filename": "plan.pdf", "mimeType": "application/pdf"}])
        self.assertEqual([u for u, _, _ in r["links"]], ["https://docs.google.com/document/d/abc"])

    def test_idx(self):
        self.assertEqual(gather.idx("E2", "E", ["a", "b"]), "b")
        self.assertIsNone(gather.idx("E3", "E", ["a", "b"]))
        self.assertIsNone(gather.idx("https://evil", "E", ["a"]))

    def test_assemble_ignores_invented_items(self):
        t = gather.thread_record(self.THREAD)
        found = {"threads": [t], "docs": [{"title": "Doc", "url": "https://docs.google.com/d/1", "owner": "o", "modified": "2026-12-01", "snippet": ""}],
                 "chats": []}
        j = {"threads": [{"id": "E1", "why": "w", "kind": "decision"}, {"id": "E9", "why": "made up", "kind": "fyi"}],
             "links": [{"id": "L1.1", "title": "The spec", "kind": "doc"}, {"id": "L1.7", "title": "x", "kind": "doc"}],
             "docs": [{"id": "D1", "why": "d"}, {"id": "https://evil.example", "why": "x"}], "chats": [],
             "context": ["c"], "open_asks": [{"ask": "a", "who": "b"}, "junk"]}
        out = enrich.assemble(found, j)
        self.assertEqual(len(out["threads"]), 1)
        self.assertEqual(out["threads"][0]["url"], "https://mail.google.com/mail/#all/t1")
        self.assertEqual(out["threads"][0]["links"][0]["url"], "https://docs.google.com/document/d/abc")
        self.assertEqual(out["threads"][0]["links"][0]["title"], "The spec")
        self.assertEqual([d["url"] for d in out["docs"]], ["https://docs.google.com/d/1"])
        self.assertEqual(out["open_asks"], [{"ask": "a", "who": "b"}])

    def test_gmail_blocked_searches_are_not_read(self):
        def fake(service, action, args, timeout=0):
            if action == "search_threads":
                return ("approval", "needs approval") if "ext" in args["query"] else ("ok", {"threads": [{"id": "t1"}]})
            return "ok", self.THREAD
        import datetime as dt
        with mock.patch.object(workspace, "run", side_effect=fake), mock.patch.object(workspace, "note"):
            threads, blocked = gather.gmail(["ext", "spec"], dt.date(2026, 12, 1), dt.date(2026, 12, 9))
        self.assertEqual(len(blocked), 1)
        self.assertIn("after:2026/12/01 before:2026/12/09", blocked[0])
        self.assertEqual([t["subject"] for t in threads], ["Spec"])

    def test_gather_skipped_without_gwscli(self):
        with mock.patch.object(gather, "usable", return_value=False), mock.patch.object(gather, "plan") as plan:
            self.assertIsNone(gather.gather_all("meeting", "x", None, None, "t"))
            plan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
