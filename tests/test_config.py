from __future__ import annotations

import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from ig_archiver.config import load_config


class ConfigMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "config.toml"
        self.template = Path("config.example.toml").read_text(encoding="utf-8").replace(
            '"your_username"', '"me"',
        )
        start = self.template.index("[schedule.notes]")
        end = self.template.index("[instants]")
        self.without_notes = self.template[:start] + self.template[end:]

    def read_config(self):
        return tomllib.loads(self.path.read_text(encoding="utf-8"))

    def test_missing_notes_are_persisted_once_without_changing_other_settings(self):
        source = "# 私用の設定。コメントを残す\n" + self.without_notes
        self.path.write_text(source, encoding="utf-8")
        before = self.read_config()
        config = load_config(self.path)
        after = self.read_config()
        self.assertEqual(after["schedule"].pop("notes"), {
            "enabled": True, "times": ["07:30", "14:30", "21:30"], "jitter_minutes": 20,
        })
        self.assertEqual(after, before)
        self.assertTrue(config.note_schedule.enabled)
        updated = self.path.read_bytes()
        self.assertIn("# 私用の設定。コメントを残す".encode(), updated)
        self.assertEqual(updated.count(b"[schedule.notes]"), 1)
        with patch("ig_archiver.config.atomic_text") as write:
            load_config(self.path)
            write.assert_not_called()
        self.assertEqual(self.path.read_bytes(), updated)

    def test_partial_notes_preserve_explicit_disable_custom_times_and_comments(self):
        source = self.without_notes + '\n[schedule.notes]\nenabled = false # keep disabled\ntimes = ["12:34"]\n'
        self.path.write_text(source, encoding="utf-8")
        config = load_config(self.path)
        self.assertFalse(config.note_schedule.enabled)
        self.assertEqual(self.read_config()["schedule"]["notes"], {
            "enabled": False, "times": ["12:34"], "jitter_minutes": 20,
        })
        self.assertIn("enabled = false # keep disabled", self.path.read_text(encoding="utf-8"))

    def test_complete_notes_do_not_write_the_config(self):
        self.path.write_text(self.template, encoding="utf-8")
        before = self.path.read_bytes()
        with patch("ig_archiver.config.atomic_text") as write:
            load_config(self.path)
            write.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_crlf_and_no_final_newline_are_preserved(self):
        source = self.without_notes.rstrip() + "\n# last comment"
        self.path.write_bytes(source.replace("\n", "\r\n").encode())
        load_config(self.path)
        updated = self.path.read_bytes()
        self.assertNotIn(b"\n", updated.replace(b"\r\n", b""))
        self.assertIn(b"# last comment", updated)
        self.assertTrue(self.read_config()["schedule"]["notes"]["enabled"])

    def test_invalid_config_does_not_get_modified(self):
        for source in (
            self.without_notes.replace('username = "me"', 'username = "your_username"'),
            self.without_notes.replace('times = ["18:00"]', 'times = ["bad"]'),
            self.without_notes + "\n[schedule.notes]\nenabled = ???\n",
        ):
            with self.subTest(source=source[-80:]):
                self.path.write_text(source, encoding="utf-8")
                before = self.path.read_bytes()
                with self.assertRaises(ValueError):
                    load_config(self.path)
                self.assertEqual(self.path.read_bytes(), before)

    def test_failed_atomic_replace_keeps_original_and_removes_temporary_file(self):
        self.path.write_text(self.without_notes, encoding="utf-8")
        before = self.path.read_bytes()
        with (
            patch("ig_archiver.storage.os.replace", side_effect=PermissionError("read-only config")),
            self.assertRaises(PermissionError),
        ):
            load_config(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.root.glob(".config.toml.*.tmp")), [])

    def test_inline_schedule_gets_persisted_defaults_too(self):
        self.path.write_text(
            'schedule = {instants = {enabled = false}, stories = {enabled = false}, posts = {enabled = false}}\n'
            '[account]\nusername = "me"\n', encoding="utf-8",
        )
        load_config(self.path)
        self.assertEqual(self.read_config()["schedule"]["notes"], {
            "enabled": True, "times": ["07:30", "14:30", "21:30"], "jitter_minutes": 20,
        })


if __name__ == "__main__":
    unittest.main()
