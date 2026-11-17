from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

from instagrapi.exceptions import ClientThrottledError

from ig_archiver.archive import (
    _best_visual_url,
    _download,
    archive_instants,
    archive_posts,
    archive_stories,
)
from ig_archiver.config import load_config
from ig_archiver.db import ArchiveDB
from ig_archiver.errors import PartialArchiveError


def media(pk, media_type=1):
    return NS(pk=pk, media_type=media_type, taken_at=datetime(2026, 1, 1, tzinfo=UTC))


def raw_message(pk):
    return {
        "item_id": str(pk), "timestamp": 1760000000000000, "user_id": "2",
        "item_type": "raven_media", "is_sent_by_viewer": False,
        "visual_media": {"view_mode": "replayable", "media": {
            "media_type": 1, "image_versions2": {"candidates": [
                {"width": 100, "height": 100, "url": "https://example.invalid/image.jpg"}
            ]},
        }},
    }


def message(pk):
    from instagrapi.extractors import extract_direct_message
    return extract_direct_message(raw_message(pk))


def thread(pk, messages):
    return NS(id=str(pk), users=[NS(username="alice")], messages=messages)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        template = Path("src/ig_archiver/config.example.toml").read_text(encoding="utf-8")
        config = self.root / "config.toml"
        config.write_text(template.replace('"your_username"', '"me"'), encoding="utf-8")
        self.cfg = replace(load_config(config), targets=["alice"], save_metadata=False)
        self.db = ArchiveDB(self.cfg.database)
        self.db.set_target_id("alice", "1")
        self.cl = Mock()
        self.cl.photo_download.side_effect = self.download_post
        self.cl.photo_download_by_url.side_effect = self.download_url

    @staticmethod
    def download_post(pk, *, folder, overwrite):
        path = folder / f"{pk}.jpg"
        path.write_bytes(f"photo-{pk}".encode())
        return path

    @staticmethod
    def download_url(url, *, folder, filename, overwrite):
        path = folder / f"{filename}.jpg"
        path.write_bytes(b"photo")
        return path

    def test_first_pass_is_snapshot_not_automatic_backfill(self):
        self.cl.user_medias_paginated.return_value = ([media(3), media(2)], "older")
        self.assertEqual(archive_posts(self.cl, self.cfg, self.db), 2)
        self.assertEqual(self.cl.user_medias_paginated.call_count, 1)

    def test_posts_catch_up_across_pages_even_with_pinned_known_post(self):
        self.db.set_state("post_frontier:1", json.dumps(["3", "2"]))
        self.cl.user_medias_paginated.side_effect = [
            ([media(3), media(7)], "a"), ([media(6), media(5)], "b"),
            ([media(4), media(2)], "unneeded"),
        ]
        self.assertEqual(archive_posts(self.cl, self.cfg, self.db), 6)
        self.assertEqual(self.cl.user_medias_paginated.call_count, 3)
        frontier = self.db.get_state("post_frontier:1")
        assert frontier is not None
        self.assertEqual(json.loads(frontier), ["3", "7"])

    def test_manual_backfill_reads_all_pages_and_is_idempotent(self):
        pages = [([media(3), media(2)], "a"), ([media(1)], "")]
        self.cl.user_medias_paginated.side_effect = pages
        self.assertEqual(archive_posts(self.cl, self.cfg, self.db, backfill=True), 3)
        self.cl.user_medias_paginated.side_effect = pages
        self.assertEqual(archive_posts(self.cl, self.cfg, self.db, backfill=True), 0)

    def test_target_failure_does_not_advance_checkpoint_or_block_next_target(self):
        cfg = replace(self.cfg, targets=["alice", "bob"])
        self.db.set_target_id("bob", "2")
        self.db.set_state("post_frontier:1", '["1"]')
        self.cl.user_medias_paginated.side_effect = [RuntimeError("not available"), ([media(8)], "")]
        with self.assertRaises(PartialArchiveError) as error:
            archive_posts(self.cl, cfg, self.db)
        self.assertEqual(error.exception.archived, 1)
        self.assertTrue(self.db.has_seen("post", "8"))
        self.assertEqual(self.db.get_state("post_frontier:1"), '["1"]')

    def test_resolution_failure_continues_but_account_throttle_stops(self):
        cfg = replace(self.cfg, targets=["missing", "alice"])
        self.cl.user_id_from_username.side_effect = ValueError("no such account")
        self.cl.user_medias_paginated.return_value = ([media(8)], "")
        with self.assertRaises(PartialArchiveError):
            archive_posts(self.cl, cfg, self.db)
        self.assertTrue(self.db.has_seen("post", "8"))
        self.cl.user_id_from_username.side_effect = ClientThrottledError("slow down")
        self.cl.user_medias_paginated.reset_mock()
        with self.assertRaises(ClientThrottledError):
            archive_posts(self.cl, cfg, self.db)
        self.cl.user_medias_paginated.assert_not_called()

    def test_failed_bootstrap_keeps_boundary_for_later_catchup(self):
        self.cl.user_medias_paginated.return_value = ([media(3), media(2)], "older")
        self.cl.photo_download.side_effect = OSError("disk full")
        with self.assertRaises(PartialArchiveError):
            archive_posts(self.cl, self.cfg, self.db)
        frontier = self.db.get_state("post_frontier:1")
        assert frontier is not None
        self.assertEqual(json.loads(frontier), ["3", "2"])
        self.cl.photo_download.side_effect = self.download_post
        self.cl.user_medias_paginated.side_effect = [([media(5), media(4)], "a"), ([media(3), media(2)], "b")]
        self.assertEqual(archive_posts(self.cl, self.cfg, self.db), 4)

    def test_album_registers_every_file(self):
        album = media(10, 8)
        album.resources = [NS(pk=11), NS(pk=12)]
        def download(pk, *, folder, overwrite):
            a, b = folder / "11.jpg", folder / "12.mp4"
            a.write_bytes(b"image")
            b.write_bytes(b"video")
            return [a, b]
        self.cl.album_download.side_effect = download
        self.cl.user_medias_paginated.return_value = ([album], "")
        self.assertEqual(archive_posts(self.cl, self.cfg, self.db), 1)
        self.assertEqual(len(self.db.files("post", 10)), 2)
        self.assertTrue(self.db.has_seen("post", 10))
        Path(self.db.files("post", 10)[1]["path"]).unlink()
        self.assertFalse(self.db.has_seen("post", 10))

    def test_empty_download_is_not_marked_saved(self):
        self.cl.album_download.return_value = []
        self.cl.user_medias_paginated.return_value = ([media(10, 8)], "")
        with self.assertRaises(PartialArchiveError):
            archive_posts(self.cl, self.cfg, self.db)
        self.assertFalse(self.db.has_seen("post", 10))

    def test_missing_old_post_is_repaired_outside_latest_pages(self):
        old = self.root / "old.jpg"
        old.write_bytes(b"old")
        self.db.mark_seen("post", 1, "alice", old)
        old.unlink()
        self.cl.media_info.return_value = media(1)
        self.cl.user_medias_paginated.return_value = ([media(10)], "")
        self.assertEqual(archive_posts(self.cl, self.cfg, self.db), 2)
        self.cl.media_info.assert_called_once_with("1")
        self.assertTrue(self.db.has_seen("post", 1))

    def test_unrecoverable_old_post_does_not_block_new_posts(self):
        self.db.mark_seen("post", 1, "alice", self._file("old.jpg"))
        self.db.request_repair("post", "1")
        self.cl.media_info.side_effect = ValueError("deleted")
        self.cl.user_medias_paginated.return_value = ([media(10)], "")
        with self.assertRaises(PartialArchiveError):
            archive_posts(self.cl, self.cfg, self.db)
        self.assertTrue(self.db.has_seen("post", 10))

    def _file(self, name):
        path = self.root / name
        path.write_bytes(b"content")
        return path

    def test_interrupted_download_keeps_previous_file_and_does_not_reuse_it(self):
        folder = self.root / "downloads"
        folder.mkdir()
        existing = folder / "x.jpg"
        existing.write_bytes(b"old-partial")
        def failure(stage):
            (stage / "x.jpg").write_bytes(b"partial")
            raise OSError("interrupted")
        with self.assertRaises(OSError):
            _download(folder, failure)
        self.assertEqual(existing.read_bytes(), b"old-partial")
        def success(stage):
            result = stage / "x.jpg"
            result.write_bytes(b"complete")
            return result
        _download(folder, success)
        self.assertEqual(existing.read_bytes(), b"complete")
        self.assertEqual(list(folder.glob(".download-*")), [])

    def test_direct_reads_all_inbox_pages(self):
        self.cl.direct_threads_chunk.side_effect = [
            ([thread(1, [message(1)])], "a"), ([thread(2, [message(2)])], None),
        ]
        self.assertEqual(archive_instants(self.cl, self.cfg, self.db), 2)
        self.assertEqual(self.cl.direct_threads_chunk.call_count, 2)
        self.cl.private_request.assert_not_called()

    def test_direct_is_not_restricted_to_configured_accounts(self):
        for index, targets in enumerate((["missing"], [])):
            with self.subTest(targets=targets):
                cfg = replace(self.cfg, targets=targets)
                peer = thread(index + 1, [message(index + 20)])
                peer.users = [NS(username="bob")]
                self.cl.direct_threads_chunk.return_value = ([peer], None)
                self.assertEqual(archive_instants(self.cl, cfg, self.db), 1)
                self.assertTrue(self.db.has_seen("instant", index + 20))
        self.cl.user_id_from_username.assert_not_called()

    def test_direct_gap_pages_until_previous_message(self):
        self.db.set_state("instant_frontier:1", "1")
        self.cl.direct_threads_chunk.return_value = ([thread(1, [message(5), message(4)])], None)
        self.cl.private_request.side_effect = [
            {"thread": {"items": [raw_message(5), raw_message(4)], "oldest_cursor": "a"}},
            {"thread": {"items": [raw_message(3), raw_message(2)], "oldest_cursor": "b"}},
            {"thread": {"items": [raw_message(1)], "oldest_cursor": "unneeded"}},
        ]
        self.assertEqual(archive_instants(self.cl, self.cfg, self.db), 5)
        self.assertEqual(self.cl.private_request.call_count, 3)
        self.assertEqual(self.db.get_state("instant_frontier:1"), "5")

    def test_direct_backfill_reads_history_without_frontier(self):
        self.cl.direct_threads_chunk.return_value = ([thread(1, [message(3)])], None)
        self.cl.private_request.side_effect = [
            {"thread": {"items": [raw_message(3)], "oldest_cursor": "a"}},
            {"thread": {"items": [raw_message(2)], "has_older": False, "oldest_cursor": "a"}},
        ]
        self.assertEqual(archive_instants(self.cl, self.cfg, self.db, backfill=True), 2)

    def test_direct_bootstrap_failure_keeps_oldest_snapshot_message(self):
        self.cl.direct_threads_chunk.return_value = ([thread(1, [message(3), message(2)])], None)
        self.cl.photo_download_by_url.side_effect = OSError("disk full")
        with self.assertRaises(PartialArchiveError):
            archive_instants(self.cl, self.cfg, self.db)
        self.assertEqual(self.db.get_state("instant_frontier:1"), "2")
        self.cl.photo_download_by_url.side_effect = self.download_url
        self.cl.direct_threads_chunk.return_value = ([thread(1, [message(5), message(4)])], None)
        self.cl.private_request.side_effect = [
            {"thread": {"items": [raw_message(5), raw_message(4)], "oldest_cursor": "a"}},
            {"thread": {"items": [raw_message(3), raw_message(2)], "oldest_cursor": "unneeded"}},
        ]
        self.assertEqual(archive_instants(self.cl, self.cfg, self.db), 4)

    def test_direct_thread_failure_continues_and_keeps_frontier(self):
        self.db.set_state("instant_frontier:1", "old")
        self.cl.direct_threads_chunk.return_value = ([thread(1, [message(3)]), thread(2, [message(4)])], None)
        self.cl.private_request.side_effect = ValueError("thread missing")
        with self.assertRaises(PartialArchiveError):
            archive_instants(self.cl, self.cfg, self.db)
        self.assertTrue(self.db.has_seen("instant", "4"))
        self.assertEqual(self.db.get_state("instant_frontier:1"), "old")

    def test_direct_repair_searches_past_frontier(self):
        old = self._file("old.jpg")
        self.db.mark_seen("instant", 1, "alice", old, source_id="1")
        old.unlink()
        self.db.set_state("instant_frontier:1", "3")
        self.cl.direct_threads_chunk.return_value = ([thread(1, [message(4), message(3)])], None)
        self.cl.private_request.return_value = {"thread": {"items": [raw_message(4), raw_message(3), raw_message(1)]}}
        self.assertEqual(archive_instants(self.cl, self.cfg, self.db), 3)
        self.assertTrue(self.db.has_seen("instant", "1"))

    def _story(self, pk):
        story = media(pk)
        story.thumbnail_url = "https://example.invalid/a.jpg"
        return story

    def _download_story(self, url, *, filename, folder):
        return self.download_url(url, filename=filename, folder=folder, overwrite=True)

    def test_story_tray_is_not_restricted_to_configured_accounts(self):
        for index, targets in enumerate((["missing"], [])):
            with self.subTest(targets=targets):
                cfg = replace(self.cfg, targets=targets)
                self.cl.get_reels_tray_feed.return_value = {"tray": [
                    {"user": {"pk": "2", "username": "bob"}, "latest_reel_media": 100 + index},
                    {"user": {"pk": "3", "username": "carol"}},
                ]}
                self.cl.user_stories.side_effect = [
                    [self._story(20 + index * 2)], [self._story(21 + index * 2)],
                ]
                self.cl.story_download_by_url.side_effect = self._download_story
                self.assertEqual(archive_stories(self.cl, cfg, self.db), 2)
                self.assertTrue(self.db.has_seen("story", 20 + index * 2))
                self.assertTrue(self.db.has_seen("story", 21 + index * 2))
                self.assertEqual(self.db.get_state("story_latest:2"), str(100 + index))
        self.assertEqual([call.args for call in self.cl.user_stories.call_args_list],
                         [("2",), ("3",), ("2",), ("3",)])
        self.cl.user_id_from_username.assert_not_called()
        self.assertTrue((self.cfg.archive_root / "bob" / "stories").is_dir())
        self.assertTrue((self.cfg.archive_root / "carol" / "stories").is_dir())

    def test_story_tray_skips_unchanged_unconfigured_account(self):
        self.db.set_state("story_latest:2", "123")
        self.cl.get_reels_tray_feed.return_value = {"tray": [
            {"user": {"pk": "2", "username": "bob"}, "latest_reel_media": 123},
        ]}
        self.assertEqual(archive_stories(self.cl, self.cfg, self.db), 0)
        self.cl.user_stories.assert_not_called()
        self.cl.user_id_from_username.assert_not_called()

    def test_story_tray_missing_username_uses_user_id(self):
        self.cl.get_reels_tray_feed.return_value = {"tray": [{"id": "2"}, {}]}
        self.cl.user_stories.return_value = [self._story(20)]
        self.cl.story_download_by_url.side_effect = self._download_story
        self.assertEqual(archive_stories(self.cl, self.cfg, self.db), 1)
        self.cl.user_stories.assert_called_once_with("2")
        self.assertTrue((self.cfg.archive_root / "2" / "stories").is_dir())
        self.cl.user_id_from_username.assert_not_called()

    def test_story_tray_failure_continues_to_next_unconfigured_account(self):
        self.cl.get_reels_tray_feed.return_value = {"tray": [
            {"user": {"pk": "2", "username": "bob"}, "latest_reel_media": 123},
            {"user": {"pk": "3", "username": "carol"}, "latest_reel_media": 456},
        ]}
        self.cl.user_stories.side_effect = [ValueError("gone"), [self._story(20)]]
        self.cl.story_download_by_url.side_effect = self._download_story
        with self.assertRaises(PartialArchiveError) as error:
            archive_stories(self.cl, self.cfg, self.db)
        self.assertEqual(error.exception.archived, 1)
        self.assertIsNone(self.db.get_state("story_latest:2"))
        self.assertEqual(self.db.get_state("story_latest:3"), "456")

    def test_story_damage_bypasses_unchanged_tray_checkpoint(self):
        self.db.mark_seen("story", 9, "alice", self._file("old.jpg"))
        (self.root / "old.jpg").unlink()
        self.db.set_state("story_latest:1", "123")
        self.cl.get_reels_tray_feed.return_value = {
            "tray": [{"user": {"pk": "1", "username": "alice"}, "latest_reel_media": 123}]
        }
        story = media(9)
        story.thumbnail_url = "https://example.invalid/a.jpg"
        self.cl.user_stories.return_value = [story]
        self.cl.story_download_by_url.side_effect = (
            lambda url, *, filename, folder: self.download_url(
                url, filename=filename, folder=folder, overwrite=True
            )
        )
        self.assertEqual(archive_stories(self.cl, self.cfg, self.db), 1)
        self.assertTrue(self.db.has_seen("story", 9))

    def test_story_failure_continues_to_next_target(self):
        cfg = replace(self.cfg, story_use_reels_tray=False, targets=["alice", "bob"])
        self.db.set_target_id("bob", "2")
        story = media(9)
        story.thumbnail_url = "https://example.invalid/a.jpg"
        self.cl.user_stories.side_effect = [ValueError("gone"), [story]]
        def download(url, *, filename, folder):
            return self.download_url(url, filename=filename, folder=folder, overwrite=True)
        self.cl.story_download_by_url.side_effect = download
        with self.assertRaises(PartialArchiveError) as error:
            archive_stories(self.cl, cfg, self.db)
        self.assertEqual(error.exception.archived, 1)
        self.assertTrue(self.db.has_seen("story", "9"))

    def test_visual_url_selection_preserves_image_fallback(self):
        visual = NS(media=NS(video_versions=None, image_versions2=NS(candidates=[
            NS(width=10, height=10, url="image")
        ])))
        self.assertEqual(_best_visual_url(NS(visual_media=visual)), ("image", "image"))

    def test_repeated_cursor_fails_instead_of_looping(self):
        self.cl.user_medias_paginated.return_value = ([media(1)], "same")
        with self.assertRaises(PartialArchiveError):
            archive_posts(self.cl, self.cfg, self.db, backfill=True)
        self.assertEqual(self.cl.user_medias_paginated.call_count, 2)
