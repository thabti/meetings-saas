"""Recorder discovery and setup API, using only synthetic files in temporary directories."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from meetings.core import paths  # noqa: E402
from meetings.sources import drop_folder as drop, find_notes as find  # noqa: E402
from meetings.web import setup_api as api  # noqa: E402

VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Avery>Ready for launch.</v>\n"
SRT = "1\n00:00:01,000 --> 00:00:03,000\nAvery: Ready for launch.\n"
TURNS = "Avery: Ready for launch.\nBlair: Which day?\nAvery: Tuesday.\nBlair: I can send the update.\n"


class FindNotesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="meetings-find-notes-")).resolve()
        self.home = self.root / "home"
        self.folder = self.home / "Downloads"
        self.notes = self.folder / "meetings"
        self.drop = self.folder / "drop"
        self.enterContext(mock.patch.multiple(paths, HOME=str(self.home), NOTES=str(self.notes)))
        self.enterContext(mock.patch.object(drop, "default_folder", return_value=str(self.drop)))
        self.enterContext(mock.patch.object(find, "_last", (None, [], {}, 90)))
        self.enterContext(mock.patch.object(api, "_FIND_PROGRESS", {"state": "idle"}))

    def file(self, name, content=VTT, folder=None):
        path = (folder or self.folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as f:
            f.write(content)
        return path

    def docx(self, name, content):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in content.splitlines())
        xml = f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>'
        with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED) as f:
            f.writestr("word/document.xml", xml)
        return path

    def scan(self, **kwargs):
        return find.scan([str(self.folder)], **kwargs)

    def post(self, action, **kwargs):
        return api.post(api.FIND_NOTES_PATH, {"action": action, **kwargs})

    def status(self, done=False):
        deadline = time.monotonic() + 3
        while True:
            code, data = api.get(api.FIND_NOTES_PATH)
            self.assertEqual(200, code)
            if not done or data["state"] != "scanning":
                return data
            self.assertLess(time.monotonic(), deadline, "background scan did not finish")
            time.sleep(.01)

    def test_classification_and_recorder_names(self):
        self.file("Zoom launch 2026-12-01.vtt")
        self.file("Teams launch.srt", SRT)
        self.file("Otter.txt", TURNS)
        self.docx("Export.docx", "Exported by Granola\n" + TURNS)
        self.file("Roadmap.markdown", "# Meeting notes\n\nWe agreed to launch Tuesday.")
        self.file("tl;dv.json", json.dumps({"title": "Planning", "sentences": [{"speaker": "Avery", "text": "Hello"}]}))
        self.file("Fireflies summary.txt", "We agreed to launch Tuesday.")
        self.file("Times.txt", "[00:01] Launch date\n[00:04] Tuesday")
        self.file("Ordinary.txt", "Buy carrots and beans.")
        self.docx("Ordinary.docx", "This is a short grocery list.")
        self.file("Ordinary.json", '{"name":"Avery","age":22}')
        rows = {row["name"]: row for row in self.scan()}
        self.assertEqual({"vtt", "srt", "docx", "txt", "md", "json"}, {r["kind"] for r in rows.values()})
        self.assertEqual({"zoom", "teams", "otter", "granola", "other", "tldv", "fireflies"},
                         {r["app_guess"] for r in rows.values()})
        self.assertEqual(8, len(rows))
        self.assertEqual("2026-12-01", rows["Zoom launch 2026-12-01.vtt"]["date"])
        self.assertEqual("Planning", rows["tl;dv.json"]["title"])
        self.assertTrue(all(not row["already_imported"] for row in rows.values()))

    def test_skip_rules(self):
        wanted = self.file("Wanted.vtt")
        old = self.file("Already.vtt")
        drop.append_log(drop.state_path(), {"op": "test", "status": "imported", "id": drop.note_id(str(old))})
        self.file(".hidden.vtt")
        self.file(".hidden-dir/transcript.vtt")
        self.file("partial.vtt.crdownload")
        self.file("download.crdownload/transcript.vtt")
        self.file("local-recording.m4a", "audio")
        self.file("inside.vtt", folder=self.notes)
        self.file("inside.vtt", folder=self.drop)
        with (self.folder / "huge.txt").open("xb") as f:
            f.seek(drop.MAX_BYTES)
            f.write(b"x")
        with mock.patch.object(find, "_open_file", wraps=find._open_file) as opened:
            self.assertEqual([str(wanted)], [r["path"] for r in self.scan()])
            self.assertTrue(all(call.args[0] == str(wanted) for call in opened.call_args_list))

    def test_limit_depth_and_days(self):
        self.file("root.vtt")
        self.file("one/one.vtt")
        self.file("one/two/two.vtt")
        self.file("one/two/three/three.vtt")
        self.file("one/two/three/four/four.vtt")
        older = self.file("old.vtt")
        old = time.time() - 95 * 86400
        os.utime(older, (old, old))
        self.assertEqual({"root.vtt", "one.vtt", "two.vtt", "three.vtt"}, {r["name"] for r in self.scan()})
        self.assertEqual({"root.vtt", "one.vtt", "old.vtt"}, {r["name"] for r in self.scan(days=100, max_depth=1)})
        self.assertEqual(1, len(self.scan(limit=1)))
        self.assertEqual([], self.scan(limit=0))

    def test_preview_limits_and_large_exports(self):
        self.file("late.txt", "x" * find.PREVIEW_BYTES + "\n" + TURNS)
        self.file("long.json", json.dumps({"sentences": [{"speaker": "Avery", "text": "Hello"}] * 3000}))
        self.docx("long.docx", TURNS + ("Additional discussion.\n" * 5000))
        self.assertEqual({"long.json", "long.docx"}, {r["name"] for r in self.scan()})
        sample = io.BytesIO(b"x" * (find.PREVIEW_BYTES + 1))
        preview = find._ZipPreview(sample)
        self.assertEqual(32, len(preview.read(32)))
        preview.seek(0)
        with self.assertRaises(ValueError):
            preview.read(find.PREVIEW_BYTES)

    @unittest.skipUnless(os.name == "posix", "Creating symlinks may require administrator privileges on Windows")
    def test_links_and_replacement_are_rejected(self):
        outside = self.file("private.vtt", folder=self.root / "unselected")
        known = self.file("known.vtt")
        (self.folder / "alias.vtt").symlink_to(outside)
        (self.folder / "alias-dir").symlink_to(outside.parent, target_is_directory=True)
        self.assertEqual([str(known)], [r["path"] for r in self.scan()])
        self.assertEqual([], find.scan([str(self.folder / "alias-dir")]))
        self.scan()
        os.rename(known, self.root / "relocated.vtt")
        known.symlink_to(outside)
        imported, errors = find.import_selected([str(known)])
        self.assertEqual([], imported)
        self.assertEqual(str(known), errors[0][0])
        self.assertEqual(VTT, outside.read_text(encoding="utf-8"))

    def test_import_uses_offered_paths_and_drop_log(self):
        wanted = self.file("Launch.vtt")
        self.scan()
        unknown = self.file("Created after scan.vtt")
        with self.assertRaises(ValueError):
            find.import_selected([str(wanted), str(unknown)])
        self.assertFalse((self.notes / "Inbox").exists())
        imported, errors = find.import_selected([str(wanted)])
        self.assertEqual([], errors)
        source, note, nid = imported[0]
        self.assertEqual(str(wanted), source)
        self.assertEqual(drop.note_id(source), nid)
        self.assertIn("## Transcript", Path(note).read_text(encoding="utf-8"))
        self.assertEqual(VTT, wanted.read_text(encoding="utf-8"))
        self.assertEqual(nid, drop.read_log(drop.state_path())[-1]["id"])
        self.assertEqual([], find.last_scan())
        self.assertNotIn(str(wanted), {r["path"] for r in self.scan()})

    def test_api_validation_and_background_progress(self):
        wanted = self.file("Wanted.vtt")
        unknown = self.file("Outside.vtt", folder=self.root / "unselected")
        with mock.patch.object(find, "scan", side_effect=AssertionError("unexpected scan")) as scan:
            self.assertEqual("idle", self.status()["state"])
            self.assertEqual((200, {"started": False}), self.post("check"))
            for body in (None, [], {"action": []}, {"action": "scan", "folders": str(self.folder)},
                         {"action": "scan", "folders": ["relative"]}, {"action": "scan", "folders": [str(self.notes)]},
                         {"action": "scan", "folders": [str(self.home / "Library")]},
                         {"action": "prompt", "value": True}, {"action": "dismiss", "ids": [42]},
                         {"action": "import", "paths": [str(wanted)]}, {"action": "check", "folders": [str(self.folder)]}):
                with self.subTest(body=body):
                    self.assertEqual(400, api.post(api.FIND_NOTES_PATH, body)[0])
            scan.assert_not_called()

        release = threading.Event()
        real_scan = find.scan

        def delayed(folders):
            release.wait(2)
            return real_scan(folders)

        with mock.patch.object(find, "scan", side_effect=delayed) as scan:
            try:
                self.assertEqual(202, self.post("scan")[0])
                self.assertEqual("scanning", self.status()["state"])
                self.assertEqual(409, self.post("import", paths=[str(wanted)])[0])
            finally:
                release.set()
                status = self.status(done=True)
            scan.assert_called_once_with(find.default_folders())
        self.assertEqual([str(wanted)], [r["path"] for r in status["candidates"]])
        self.assertEqual(400, self.post("import", paths=[str(unknown)])[0])
        self.assertEqual(400, self.post("import", paths=[str(wanted), "wanted.vtt"])[0])
        find.remember("folders", folders=[str(unknown.parent)])
        self.assertEqual(400, self.post("import", paths=[str(wanted)])[0])
        find.remember("folders", folders=[str(wanted.parent)])
        queue = mock.Mock()
        code, result = api.post(api.FIND_NOTES_PATH, {"action": "import", "paths": [str(wanted)]}, queue_imports=queue)
        self.assertEqual(200, code)
        self.assertEqual([drop.note_id(str(wanted))], result["imported"])
        queue.assert_called_once_with(result["imported"])

    def test_append_only_answers_and_daily_consent(self):
        wanted = self.file("Dismiss me.vtt")
        self.assertEqual(200, self.post("prompt", value="on")[0])
        self.assertEqual((200, {"started": False}), self.post("check"))
        self.assertEqual(202, self.post("scan", folders=[str(self.folder)])[0])
        self.assertEqual("done", self.status(done=True)["state"])
        log = Path(find.state_path())
        before = log.read_bytes()
        self.assertEqual(200, self.post("dismiss", ids=[drop.note_id(str(wanted))])[0])
        self.assertEqual([], self.status()["candidates"])
        self.assertEqual(400, self.post("import", paths=[str(wanted)])[0])
        self.assertEqual(202, self.post("check")[0])
        self.assertEqual([], self.status(done=True)["candidates"])
        self.assertEqual((200, {"started": False}), self.post("check"))
        self.assertEqual(200, self.post("prompt", value="off")[0])
        self.assertEqual((200, {"started": False}), self.post("check"))
        self.assertEqual("off", self.status()["prompt"])
        self.assertTrue(log.read_bytes().startswith(before))
        self.assertEqual(["prompt", "folders", "dismiss", "check", "prompt"],
                         [r["op"] for r in drop.read_log(str(log))])
