from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from instagrapi.exceptions import ClientThrottledError
from typer.testing import CliRunner

from ig_archiver.archive import archive_notes, archive_stories
from ig_archiver.cli import app
from ig_archiver.config import JobSchedule, load_config
from ig_archiver.db import ArchiveDB
from ig_archiver.errors import PartialArchiveError
from ig_archiver.runtime import RuntimeStatus
from ig_archiver.scheduler import run_once


def raw_story():
    return {
        "pk": "123", "id": "123_2", "media_type": 1, "taken_at": 1760000000,
        "user": {"pk": "2", "username": "alice", "full_name": "Alice"},
        "image_versions2": {"candidates": [
            {"url": "https://example.invalid/image.jpg", "width": 100, "height": 100},
        ]},
        "story_link_stickers": [{
            "x": 0.4, "y": 0.5, "width": 0.3, "height": 0.1,
            "story_link": {"url": "https://example.org/path", "link_title": "Visit"},
        }],
        "story_questions": [{"question": "Ask me", "unknown_internal": {"a": 1}}],
        "story_music_stickers": [{"music_asset_info": {"audio_id": "456"}}],
        "future_api_field": {"nested": [1, 2, 3]},
    }


def raw_note(note_id="789"):
    return {
        "inbox_tray_item_id": note_id,
        "note_dict": {
            "author_id": "2", "text": "Hello <script>bad()</script>",
            "1lcreated_at": 1760000000, "note_style": 1,
            "music_note_create_info": {"audio_id": "456", "title": "Song"},
            "unknown": ["preserve me"],
        },
        "pog_info": {"pog_users": [{"id": "2", "username": "alice", "full_name": "Alice"}]},
    }


class MetadataNotesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        template = Path("config.example.toml").read_text(encoding="utf-8")
        path = self.root / "config.toml"
        path.write_text(template.replace('"your_username"', '"me"'), encoding="utf-8")
        self.cfg = replace(load_config(path), targets=[])
        self.db = ArchiveDB(self.cfg.database)
        self.cl = Mock()
        self.cl.get_reels_tray_feed.return_value = {"tray": [
            {"user": {"pk": "2", "username": "alice"}, "latest_reel_media": 1760000000},
        ]}
        self.cl.private_request.return_value = {"reel": {"items": [raw_story()]}}
        self.cl.private_graphql_query_request.return_value = {"data": {"xdt_get_inbox_tray_items": {
            "inbox_tray_items": [raw_note()],
        }}}
        def download(url, *, filename, folder):
            path = folder / f"{filename}.jpg"
            path.write_bytes(b"image")
            return path
        self.cl.story_download_by_url.side_effect = download

    def test_story_saves_normalized_links_and_lossless_raw_payload(self):
        original = deepcopy(self.cl.private_request.return_value)
        self.assertEqual(archive_stories(self.cl, self.cfg, self.db), 1)
        folder = Path(self.db.files("story", "123")[0]["path"]).parent
        raw = json.loads((folder / "123.story.raw.json").read_text(encoding="utf-8"))
        normalized = json.loads((folder / "123.story.json").read_text(encoding="utf-8"))
        self.assertEqual(raw, raw_story())
        self.assertEqual(normalized["links"][0]["webUri"], "https://example.org/path")
        self.assertEqual(normalized["stickers"][0]["x"], 0.4)
        self.assertEqual(self.cl.private_request.return_value, original)
        self.cl.private_request.assert_called_once()
        self.assertEqual(self.cl.private_request.call_args.args[0], "feed/user/2/story/")
        self.cl.user_stories.assert_not_called()
        self.assertEqual(archive_stories(self.cl, self.cfg, self.db), 0)
        self.cl.private_request.assert_called_once()  # Unchanged tray skipped.

    def test_old_story_checkpoint_gets_raw_metadata_without_downloading_again(self):
        self.assertEqual(archive_stories(self.cl, self.cfg, self.db), 1)
        with self.db.connect() as con:
            con.execute("DELETE FROM state WHERE key='story_raw_v1:2'")
        folder = Path(self.db.files("story", "123")[0]["path"]).parent
        (folder / "123.story.raw.json").unlink()
        self.assertEqual(archive_stories(self.cl, self.cfg, self.db), 0)
        self.assertTrue((folder / "123.story.raw.json").is_file())
        self.assertEqual(self.cl.story_download_by_url.call_count, 1)

    def test_raw_story_survives_typed_model_failure_and_checkpoint_does_not_advance(self):
        item = raw_story()
        item["media_type"] = "unsupported"
        self.cl.private_request.return_value = {"reel": {"items": [item]}}
        with self.assertRaises(PartialArchiveError):
            archive_stories(self.cl, self.cfg, self.db)
        files = list(self.cfg.archive_root.rglob("*.story.raw.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text(encoding="utf-8")), item)
        self.assertIsNone(self.db.get_state("story_latest:2"))
        self.assertFalse(self.db.has_seen("story", "123"))

    def test_notes_save_core_raw_music_metadata_and_deduplicate_without_seen_request(self):
        original = deepcopy(self.cl.private_graphql_query_request.return_value)
        self.assertEqual(archive_notes(self.cl, self.cfg, self.db), 1)
        path = Path(self.db.files("note", "789")[0]["path"])
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["text"], raw_note()["note_dict"]["text"])
        self.assertEqual(data["user"]["username"], "alice")
        self.assertEqual(data["raw"], raw_note())
        self.assertIn("expires_at", data)
        self.assertEqual(archive_notes(self.cl, self.cfg, self.db), 0)
        self.assertEqual(self.cl.private_graphql_query_request.return_value, original)
        self.cl.private_request.assert_not_called()
        self.cl.last_seen_update_note.assert_not_called()
        self.cl.get_notes.assert_not_called()
        self.assertEqual(self.db.broken_items(hashes=True), [])
        path.unlink()
        self.assertEqual(len(self.db.broken_items("note")), 1)
        self.assertEqual(archive_notes(self.cl, self.cfg, self.db), 1)
        self.assertTrue(self.db.has_seen("note", "789"))

    def test_notes_core_is_saved_even_when_optional_metadata_is_disabled(self):
        cfg = replace(self.cfg, save_metadata=False)
        self.assertEqual(archive_notes(self.cl, cfg, self.db), 1)
        path = Path(self.db.files("note", "789")[0]["path"])
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("text", data)
        self.assertNotIn("raw", data)

    def test_bad_note_is_reported_while_other_notes_continue(self):
        bad = raw_note("../bad")
        self.cl.private_graphql_query_request.return_value = {"data": {"tray": {
            "inbox_tray_items": [{"other_tray_item": True}, bad, raw_note()],
        }}}
        with self.assertRaises(PartialArchiveError) as error:
            archive_notes(self.cl, self.cfg, self.db)
        self.assertEqual(error.exception.archived, 1)
        self.assertTrue(self.db.has_seen("note", "789"))

    def test_note_throttle_is_not_swallowed(self):
        self.cl.private_graphql_query_request.side_effect = ClientThrottledError("wait")
        with self.assertRaises(ClientThrottledError):
            archive_notes(self.cl, self.cfg, self.db)

    def test_config_notes_defaults_validation_and_legacy_default_enabled(self):
        self.assertTrue(self.cfg.note_schedule.enabled)
        self.assertEqual(self.cfg.note_schedule.times, ["07:30", "14:30", "21:30"])
        self.assertIn("notes", RuntimeStatus(self.cfg).snapshot()["jobs"])
        text = self.cfg.path.read_text(encoding="utf-8")
        section = text[text.index("[schedule.notes]"):text.index("[instants]")]
        self.cfg.path.write_text(text.replace(section, ""), encoding="utf-8")
        self.assertEqual(
            load_config(self.cfg.path).note_schedule,
            JobSchedule(True, ["07:30", "14:30", "21:30"], 20),
        )
        for options, expected in (
            ("", JobSchedule(True, ["07:30", "14:30", "21:30"], 20)),
            ("enabled = false", JobSchedule(False, ["07:30", "14:30", "21:30"], 20)),
            ('times = ["12:00"]\njitter_minutes = 0', JobSchedule(True, ["12:00"], 0)),
        ):
            with self.subTest(options=options):
                self.cfg.path.write_text(
                    text.replace(section, f"[schedule.notes]\n{options}\n\n"), encoding="utf-8",
                )
                self.assertEqual(load_config(self.cfg.path).note_schedule, expected)
        self.cfg.path.write_text(text.replace('times = ["07:30", "14:30", "21:30"]', 'times = ["bad"]'), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(self.cfg.path)

    def test_once_notes_and_all_include_notes_but_backfill_does_not(self):
        import asyncio
        with (
            patch("ig_archiver.scheduler._load_client", AsyncMock(return_value=self.cl)),
            patch("ig_archiver.scheduler._run_job", AsyncMock(return_value=1)) as job,
        ):
            self.assertEqual(asyncio.run(run_once(self.cfg, "notes")), {"notes": 1})
            self.assertIn("notes", asyncio.run(run_once(self.cfg, "all")))
            self.assertNotIn("notes", asyncio.run(run_once(self.cfg, "all", backfill=True)))
            self.assertEqual(job.call_args_list[0].args[0], "notes")
        with patch("ig_archiver.cli.run_once", AsyncMock(return_value={"notes": 1})) as once:
            result = CliRunner().invoke(app, ["once", "notes", "-c", str(self.cfg.path)])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(once.call_args.args[1], "notes")


if __name__ == "__main__":
    unittest.main()
