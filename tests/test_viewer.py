from __future__ import annotations

import http.client
import io
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path

from ig_archiver.viewer import _safe_media, create_handler


class ViewerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.archive = root / "archive"
        self.archive.mkdir()
        self.db = root / "state.sqlite3"
        self.photo = self.archive / "example.jpg"
        self.photo.write_bytes(b"0123456789")
        self.outside = root / "secret.jpg"
        self.outside.write_bytes(b"secret")
        with closing(sqlite3.connect(self.db)) as con, con:
            con.executescript(
                """CREATE TABLE seen (
                    kind TEXT NOT NULL, item_key TEXT NOT NULL, username TEXT,
                    archived_at TEXT NOT NULL, path TEXT, PRIMARY KEY(kind, item_key)
                );"""
            )
            con.executemany(
                "INSERT INTO seen VALUES (?,?,?,?,?)",
                [
                    ("post", "a", "alice", "2026-11-07T10:00:00+00:00", str(self.photo)),
                    ("story", "b", "<script>alert(1)</script>", "2026-11-07T09:00:00+00:00", str(self.outside)),
                ],
            )
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), create_handler(self.db, self.archive)
        )
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, method="GET", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        try:
            conn.request(method, path, headers=headers or {})
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def test_http_requests_do_not_write_to_stdout_or_stderr(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(self.request("/")[0], 200)
            self.assertEqual(self.request("/status")[0], 200)
            self.assertEqual(self.request("/status", method="HEAD")[0], 200)
            self.assertEqual(self.request("/media?kind=post&id=a")[0], 200)
            self.assertEqual(self.request("/missing")[0], 404)
            self.assertEqual(self.request("/", method="POST")[0], 501)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_browse_escapes_usernames_and_filters(self):
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b"&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertNotIn(b"<script>", body)
        self.assertIn("no-store", headers["Cache-Control"])
        status, _, body = self.request("/?kind=post&user=alice")
        self.assertEqual(status, 200)
        self.assertIn("1 件".encode(), body)
        self.assertNotIn(b"&lt;script&gt;", body)

    def test_status_routes_support_legacy_db_and_head(self):
        status, headers, body = self.request("/status")
        self.assertEqual(status, 200)
        self.assertIn("閲覧専用".encode(), body)
        self.assertIn("未実行".encode(), body)
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
        status, headers, body = self.request("/status", method="HEAD")
        self.assertEqual((status, body), (200, b""))
        status, headers, body = self.request("/status.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["Content-Type"])
        self.assertIn(b"fetch('/status'", body)
        self.assertEqual(self.request("/status", headers={"Host": "evil.example"})[0], 403)

    def test_recorded_status_is_escaped_and_read_only(self):
        from datetime import UTC, datetime

        from ig_archiver.db import ArchiveDB
        db = ArchiveDB(self.db)
        db.record_run("posts", datetime.now(UTC), True, "archived=12")
        db.record_run("stories", datetime.now(UTC), False, '<script>alert("failure")</script>')
        with closing(sqlite3.connect(self.db)) as con:
            before = list(con.iterdump())
        status, _, body = self.request("/status")
        self.assertEqual(status, 200)
        self.assertIn("成功".encode(), body)
        self.assertIn("失敗".encode(), body)
        self.assertIn(b"archived=12", body)
        self.assertIn(b"&lt;script&gt;", body)
        self.assertNotIn(b"<script>", body)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(before, list(con.iterdump()))

    def test_media_range_and_head(self):
        status, headers, body = self.request(
            "/media?kind=post&id=a", headers={"Range": "bytes=3-5"}
        )
        self.assertEqual((status, body), (206, b"345"))
        self.assertEqual(headers["Content-Range"], "bytes 3-5/10")
        status, headers, body = self.request("/media?kind=post&id=a", method="HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(headers["Content-Length"], "10")
        self.assertEqual(
            self.request("/media?kind=post&id=a", headers={"Range": "bytes=100-"})[0],
            416,
        )

    def test_album_files_are_browsable_and_each_route_is_checked(self):
        from ig_archiver.db import ArchiveDB
        db = ArchiveDB(self.db)
        video = self.archive / "second.mp4"
        video.write_bytes(b"video-content")
        db.mark_seen("post", "album", "alice", paths=[self.photo, video])
        status, _, body = self.request("/?kind=post")
        self.assertEqual(status, 200)
        self.assertIn(b"id=album&amp;file=0", body)
        self.assertIn(b"id=album&amp;file=1", body)
        self.assertIn(b"<video", body)
        status, headers, body = self.request("/media?kind=post&id=album&file=1")
        self.assertEqual((status, body), (200, b"video-content"))
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(self.request("/media?kind=post&id=album&file=-1")[0], 404)
        self.assertEqual(self.request("/media?kind=post&id=album&file=2")[0], 404)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute(
                "UPDATE media_files SET path=? WHERE item_key='album' AND position=1",
                (str(self.outside),),
            )
        self.assertEqual(self.request("/media?kind=post&id=album&file=1")[0], 404)

    def test_notes_are_readable_escaped_and_never_served_as_media(self):
        import json

        from ig_archiver.db import ArchiveDB
        db = ArchiveDB(self.db)
        path = self.archive / "789.note.json"
        path.write_text(json.dumps({
            "id": "789", "text": '<script>alert("note")</script>',
            "created_at": "2026-11-17T00:00:00+00:00",
            "expires_at": "2026-11-18T00:00:00+00:00",
            "raw": {"music": {"title": "Song <unsafe>"}},
        }), encoding="utf-8")
        db.mark_seen("note", "789", "alice", path)
        with closing(sqlite3.connect(self.db)) as con:
            before = list(con.iterdump())
        status, _, body = self.request("/?kind=note&user=alice")
        self.assertEqual(status, 200)
        self.assertIn(b"&lt;script&gt;", body)
        self.assertIn(b"Song &lt;unsafe&gt;", body)
        self.assertNotIn(b"<script>", body)
        self.assertIn("1 件".encode(), body)
        self.assertEqual(self.request("/media?kind=note&id=789")[0], 404)
        self.assertEqual(self.request("/789.note.json")[0], 404)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(before, list(con.iterdump()))
        # A tampered DB cannot use the Note renderer to read arbitrary JSON.
        outside = self.outside.with_name("789.note.json")
        outside.write_text('{"id":"789","text":"secret-note"}', encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE seen SET path=? WHERE kind='note'", (str(outside),))
        status, _, body = self.request("/?kind=note")
        self.assertEqual(status, 200)
        self.assertNotIn(b"secret-note", body)

    def test_outside_and_unknown_files_not_served(self):
        self.assertIsNone(_safe_media(str(self.outside), self.archive))
        self.assertEqual(self.request("/media?kind=story&id=b")[0], 404)
        self.assertEqual(self.request("/media?kind=post&id=missing")[0], 404)
        self.assertEqual(self.request("/media?kind=bogus&id=a")[0], 404)
        self.assertEqual(
            self.request("/media?kind=post&id=a", headers={"Host": "evil.example"})[0],
            403,
        )
        self.assertEqual(self.request("/", method="POST")[0], 501)


if __name__ == "__main__":
    unittest.main()
