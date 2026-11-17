from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from typer.testing import CliRunner

from ig_archiver.cli import app
from ig_archiver.client import save_session
from ig_archiver.db import ArchiveDB


class StorageDBTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "state.sqlite3"

    def file(self, name, content=b"content"):
        path = self.root / name
        path.write_bytes(content)
        return path

    def test_files_have_sizes_hashes_and_atomic_manifest_replacement(self):
        db = ArchiveDB(self.db_path)
        a, b = self.file("a.jpg"), self.file("b.mp4")
        db.mark_seen("post", 1, "alice", paths=[a, b])
        self.assertTrue(db.has_seen("post", 1))
        self.assertTrue(all(row["sha256"] for row in db.files("post", 1)))
        with self.assertRaises(FileNotFoundError):
            db.mark_seen("post", 1, "alice", paths=[a, self.root / "missing"])
        self.assertEqual(len(db.files("post", 1)), 2)
        db.mark_seen("post", 1, "alice", a)
        self.assertEqual(len(db.files("post", 1)), 1)

    def test_size_and_hash_damage_detection_and_repair_queue(self):
        db = ArchiveDB(self.db_path)
        file = self.file("a.jpg", b"abc")
        db.mark_seen("post", 1, "alice", file)
        file.write_bytes(b"xyz")
        self.assertTrue(db.has_seen("post", 1))  # Cheap normal checks use size.
        self.assertEqual(len(db.broken_items(hashes=True)), 1)
        db.request_repair("post", "1")
        self.assertFalse(db.has_seen("post", 1))
        db.mark_seen("post", 1, "alice", file)
        self.assertTrue(db.has_seen("post", 1))
        file.write_bytes(b"truncated")
        self.assertFalse(db.has_seen("post", 1))

    def test_old_schema_migrates_album_sidecars_and_checkpoint_idempotently(self):
        a, b = self.file("alice_11.jpg"), self.file("alice_12.mp4")
        (self.root / "10.post.json").write_text(json.dumps({
            "user": {"username": "alice"},
            "resources": [
                {"pk": "11", "media_type": 1, "thumbnail_url": "https://example.invalid/11.jpg"},
                {"pk": "12", "media_type": 2, "video_url": "https://example.invalid/12.mp4"},
            ],
        }), encoding="utf-8")
        with closing(sqlite3.connect(self.db_path)) as con, con:
            con.executescript("""
                CREATE TABLE seen(kind TEXT,item_key TEXT,username TEXT,archived_at TEXT,path TEXT,
                                  PRIMARY KEY(kind,item_key));
                CREATE TABLE targets(username TEXT PRIMARY KEY,user_id TEXT,resolved_at TEXT);
            """)
            con.execute("INSERT INTO seen VALUES(?,?,?,?,?)", ("post", "10", "alice", "2026-01-01", str(a)))
            con.execute("INSERT INTO targets VALUES(?,?,?)", ("alice", "1", "2026-01-01"))
        db = ArchiveDB(self.db_path)
        self.assertEqual([Path(row["path"]) for row in db.files("post", 10)], [a, b])
        frontier = db.get_state("post_frontier:1")
        assert frontier is not None
        self.assertEqual(json.loads(frontier), ["10"])
        db = ArchiveDB(self.db_path)
        self.assertEqual(len(db.files("post", 10)), 2)
        self.assertTrue(db.has_seen("post", 10))

    def test_session_write_failure_preserves_previous_json_and_cleans_temp(self):
        path = self.file("session.json", b'{"old": true}')
        cl = Mock()
        cl.get_settings.return_value = {"new": True}
        with (
            patch("ig_archiver.storage.os.replace", side_effect=OSError("failed")),
            self.assertRaises(OSError),
        ):
            save_session(cl, path)
        self.assertEqual(json.loads(path.read_text()), {"old": True})
        self.assertEqual(list(self.root.glob(".session.json.*")), [])
        save_session(cl, path)
        self.assertEqual(json.loads(path.read_text()), {"new": True})

    def test_backfill_cli_forwards_manual_options(self):
        template = Path("src/ig_archiver/config.example.toml").read_text(encoding="utf-8")
        config = self.root / "config.toml"
        config.write_text(template.replace('"your_username"', '"me"'), encoding="utf-8")
        with patch("ig_archiver.cli.run_once", return_value={"posts": 2}) as run:
            result = CliRunner().invoke(app, ["backfill", "posts", "--refresh", "--config", str(config)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(run.call_args.kwargs, {"backfill": True, "refresh": True})
        self.assertEqual(run.call_args.args[1], "posts")

    def test_verify_cli_is_offline_and_queues_hash_mismatches(self):
        template = Path("src/ig_archiver/config.example.toml").read_text(encoding="utf-8")
        config = self.root / "config.toml"
        config.write_text(template.replace('"your_username"', '"me"'), encoding="utf-8")
        db = ArchiveDB(self.root / "state/archive.sqlite3")
        file = self.file("a.jpg", b"abc")
        db.mark_seen("post", 1, "alice", file)
        file.write_bytes(b"xyz")
        with patch("ig_archiver.scheduler.load_session") as login:
            result = CliRunner().invoke(app, ["verify", "--config", str(config), "--repair"])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("1 broken item(s); queued for repair", result.output)
        login.assert_not_called()
        self.assertFalse(db.has_seen("post", 1))
