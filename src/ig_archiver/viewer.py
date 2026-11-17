"""Local media browser and read-only scheduler dashboard."""

from __future__ import annotations

import html
import json
import re
import socket
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlencode, urlsplit

from .dashboard import STATUS_SCRIPT, render_status
from .runtime import RuntimeStatus

KINDS = ("post", "story", "instant", "note")
MEDIA_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".mp4": "video/mp4",
    ".mov": "video/quicktime", ".m4v": "video/x-m4v", ".webm": "video/webm",
}
PAGE_SIZE = 48
RANGE = re.compile(r"bytes=(\d*)-(\d*)\Z")


def _escape(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _safe_media(path_value: str | None, root: Path) -> Path | None:
    """Reject external paths, symlinks escaping the archive and non-media files."""
    if not path_value:
        return None
    path = Path(path_value).resolve()
    if path.suffix.lower() not in MEDIA_TYPES or not path.is_relative_to(root) or not path.is_file():
        return None
    return path


def _note_preview(path_value: str | None, item_key: str, root: Path) -> str:
    """Render only registered Note content; never serve JSON as a media file."""
    try:
        if not path_value:
            raise ValueError("Missing Note")
        path = Path(path_value).resolve()
        if (not path.is_relative_to(root) or path.name != f"{item_key}.note.json"
                or path.stat().st_size > 2 * 1024 * 1024):
            raise ValueError("Invalid Note path")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or str(payload.get("id")) != item_key:
            raise ValueError("Invalid Note content")
        return (
            f'<p>{_escape(payload.get("text", ""))}</p>'
            f'<p>投稿: {_escape(payload.get("created_at"))}<br>'
            f'有効期限: {_escape(payload.get("expires_at"))}</p>'
            '<details><summary>ノート情報（音楽などのメタデータを含む）</summary><pre>'
            + _escape(json.dumps(payload, ensure_ascii=False, indent=2))
            + '</pre></details>'
        )
    except (OSError, ValueError):
        return "ノートのファイルなし / 読み込み不可"


def _db_connection(path: Path) -> sqlite3.Connection:
    # The UI cannot create or write SQLite files.
    con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _item_files(con: sqlite3.Connection, kind: str, item_key: str, legacy_path: str | None) -> list:
    # Read old databases without requiring a writer or a schema migration.
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_files'").fetchone():
        rows = con.execute(
            "SELECT position,path FROM media_files WHERE kind=? AND item_key=? ORDER BY position",
            (kind, item_key),
        ).fetchall()
        if rows:
            return [(row["position"], row["path"]) for row in rows]
    return [(0, legacy_path)]


class ArchiveHTTPServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # Windows SO_REUSEADDR can allow a second writer to bind the same port.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def create_handler(database: Path, archive_root: Path,
                   runtime: RuntimeStatus | None = None) -> type[BaseHTTPRequestHandler]:
    database, root = database.resolve(), archive_root.resolve()

    class ArchiveHandler(BaseHTTPRequestHandler):
        server_version = "ig-archiver-viewer"

        def log_message(self, format: str, *args: object) -> None:
            """Silence HTTP request/protocol logs without suppressing service logs."""
            return

        def _send_headers(self, status: int, content_type: str, length: int, **headers: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; img-src 'self'; media-src 'self'; "
                "script-src 'self'; connect-src 'self'; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            )
            for key, value in headers.items():
                self.send_header(key.replace("_", "-"), value)
            self.end_headers()

        def _text(self, status: int, message: str, head: bool) -> None:
            content = message.encode("utf-8")
            self._send_headers(status, "text/plain; charset=utf-8", len(content))
            if not head:
                self.wfile.write(content)

        def do_GET(self) -> None:
            self._dispatch(head=False)

        def do_HEAD(self) -> None:
            self._dispatch(head=True)

        def _dispatch(self, head: bool) -> None:
            # Prevent DNS rebinding when bound to localhost.
            server = cast(ThreadingHTTPServer, self.server)
            if server.server_address[0] in {"127.0.0.1", "::1", "localhost"}:
                host = self.headers.get("Host", "").partition(":")[0].lower()
                if host not in {"127.0.0.1", "localhost", "[::1]"}:
                    self._text(403, "Forbidden host", head)
                    return

            url = urlsplit(self.path)
            try:
                params = parse_qs(url.query, max_num_fields=10)
            except ValueError:
                self._text(400, "Invalid query", head)
                return
            if url.path == "/":
                self._index(params, head)
            elif url.path == "/media":
                self._media(params, head)
            elif url.path == "/status":
                try:
                    with closing(_db_connection(database)) as con:
                        content = render_status(con, runtime).encode("utf-8")
                except sqlite3.Error:
                    self._text(503, "Archive database unavailable", head)
                    return
                self._send_headers(200, "text/html; charset=utf-8", len(content))
                if not head:
                    self.wfile.write(content)
            elif url.path == "/status.js":
                self._send_headers(200, "text/javascript; charset=utf-8", len(STATUS_SCRIPT))
                if not head:
                    self.wfile.write(STATUS_SCRIPT)
            else:
                self._text(404, "Not found", head)

        def _index(self, params: dict[str, list[str]], head: bool) -> None:
            kind = params.get("kind", [""])[0]
            username = params.get("user", [""])[0].strip()[:80]
            if kind not in (*KINDS, ""):
                self._text(400, "Invalid kind", head)
                return
            try:
                page = max(1, min(1000000, int(params.get("page", ["1"])[0])))
            except ValueError:
                page = 1

            filters: list[str] = []
            args: list[str] = []
            if kind:
                filters.append("kind = ?")
                args.append(kind)
            if username:
                filters.append("username = ?")
                args.append(username)
            where = " WHERE " + " AND ".join(filters) if filters else ""
            try:
                with closing(_db_connection(database)) as con:
                    dashboard = render_status(con, runtime)
                    count = con.execute("SELECT COUNT(*) FROM seen" + where, args).fetchone()[0]
                    rows = con.execute(
                        "SELECT kind, item_key, username, archived_at, path FROM seen"
                        + where + " ORDER BY archived_at DESC, item_key DESC LIMIT ? OFFSET ?",
                        [*args, PAGE_SIZE, (page - 1) * PAGE_SIZE],
                    ).fetchall()
                    files_by_item = {
                        (row["kind"], row["item_key"]): _item_files(
                            con, row["kind"], row["item_key"], row["path"]
                        ) if row["kind"] != "note" else [] for row in rows
                    }
            except sqlite3.Error:
                self._text(503, "Archive database unavailable", head)
                return

            def link(next_page: int) -> str:
                return "/?" + urlencode({"kind": kind, "user": username, "page": next_page})

            filters_html = (
                '<form method="get" action="/">'
                '<label>種類 <select name="kind">'
                + "".join(
                    f'<option value="{_escape(value)}"{" selected" if value == kind else ""}>'
                    f'{_escape(label)}</option>'
                    for value, label in (
                        ("", "すべて"), ("post", "投稿"), ("story", "ストーリー"),
                        ("instant", "インスタント"), ("note", "ノート")
                    )
                )
                + '</select></label> '
                + f'<label>ユーザー <input name="user" value="{_escape(username)}"></label> '
                + '<button type="submit">絞り込む</button> <a href="/">リセット</a></form>'
            )
            items = []
            for row in rows:
                previews, actions = [], []
                if row["kind"] == "note":
                    previews.append(_note_preview(row["path"], row["item_key"], root))
                for position, path_value in files_by_item[(row["kind"], row["item_key"])]:
                    file = _safe_media(path_value, root)
                    media_url = "/media?" + urlencode({
                        "kind": row["kind"], "id": row["item_key"], "file": position,
                    })
                    if file is None:
                        previews.append(f"{position + 1}: ファイルなし")
                        continue
                    if MEDIA_TYPES[file.suffix.lower()].startswith("image/"):
                        previews.append(
                            f'<a href="{_escape(media_url)}">'
                            f'<img src="{_escape(media_url)}" loading="lazy" width="180" alt="preview"></a>'
                        )
                    else:
                        previews.append(
                            f'<video controls preload="metadata" width="240" src="{_escape(media_url)}"></video>'
                        )
                    actions.append(f'<a href="{_escape(media_url)}">ファイル {position + 1}</a>')
                preview = "<br>".join(previews)
                action = "<br>".join(actions) or "—"
                items.append(
                    "<tr>"
                    f'<td>{preview}</td><td>{_escape(row["kind"])}</td>'
                    f'<td>{_escape(row["username"])}</td>'
                    f'<td>{_escape(row["archived_at"])}</td>'
                    f'<td>{_escape(row["item_key"])}</td><td>{action}</td>'
                    "</tr>"
                )

            previous = f'<a href="{_escape(link(page - 1))}">前へ</a>' if page > 1 else "前へ"
            following = f'<a href="{_escape(link(page + 1))}">次へ</a>' if page * PAGE_SIZE < count else "次へ"
            document = (
                '<!doctype html><html lang="ja"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>IG Archive</title><script src="/status.js" defer></script></head><body>'
                '<h1>IG Archive</h1>'
                + '<section id="crawl-status" aria-label="クロール状況">' + dashboard + '</section>'
                + '<h2>保存済みメディア</h2>'
                + filters_html
                + f'<p>{count} 件 / {page} ページ目（1ページ最大 {PAGE_SIZE} 件）</p>'
                + '<table border="1" cellpadding="6"><thead><tr>'
                '<th>プレビュー</th><th>種類</th><th>ユーザー</th>'
                '<th>保存日時 (UTC)</th><th>ID</th><th>ファイル</th>'
                '</tr></thead><tbody>'
                + "".join(items)
                + "</tbody></table>"
                + f"<p>{previous} | {following}</p>"
                + "</body></html>"
            ).encode("utf-8")
            self._send_headers(200, "text/html; charset=utf-8", len(document))
            if not head:
                self.wfile.write(document)

        def _media(self, params: dict[str, list[str]], head: bool) -> None:
            kind = params.get("kind", [""])[0]
            item_key = params.get("id", [""])[0]
            if kind not in KINDS or kind == "note" or not item_key or len(item_key) > 200:
                self._text(404, "Not found", head)
                return
            try:
                position = int(params.get("file", ["0"])[0])
                if position < 0 or position > 1000:
                    raise ValueError("Invalid file position")
            except ValueError:
                self._text(404, "Not found", head)
                return
            try:
                with closing(_db_connection(database)) as con:
                    row = con.execute(
                        "SELECT path FROM seen WHERE kind=? AND item_key=?", (kind, item_key)
                    ).fetchone()
                    files = _item_files(con, kind, item_key, row["path"]) if row else []
            except sqlite3.Error:
                self._text(503, "Archive database unavailable", head)
                return
            path = _safe_media(next((value for index, value in files if index == position), None), root)
            if path is None:
                self._text(404, "Media not found", head)
                return
            try:
                with path.open("rb") as media:
                    size = path.stat().st_size
                    start, end, status = 0, size - 1, 200
                    range_header = self.headers.get("Range")
                    if range_header:
                        match = RANGE.fullmatch(range_header)
                        if (
                            not match or not any(match.groups()) or size == 0
                            or any(len(group) > 20 for group in match.groups())
                        ):
                            self._send_headers(416, "text/plain", 0, Content_Range=f"bytes */{size}")
                            return
                        first, last = match.groups()
                        if first:
                            start = int(first)
                            end = min(int(last), size - 1) if last else size - 1
                        else:
                            start = max(0, size - int(last))
                        if start > end or start >= size:
                            self._send_headers(416, "text/plain", 0, Content_Range=f"bytes */{size}")
                            return
                        status = 206
                    headers = {"Accept_Ranges": "bytes"}
                    if status == 206:
                        headers["Content_Range"] = f"bytes {start}-{end}/{size}"
                    self._send_headers(
                        status, MEDIA_TYPES[path.suffix.lower()],
                        end - start + 1 if size else 0, **headers
                    )
                    if head:
                        return
                    media.seek(start)
                    remaining = end - start + 1 if size else 0
                    while remaining:
                        chunk = media.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                return
            except OSError:
                self.close_connection = True

    return ArchiveHandler


def serve_archive(
    database: Path, archive_root: Path, host: str = "127.0.0.1", port: int = 8765
) -> None:
    if not database.is_file():
        raise FileNotFoundError(f"Archive database not found: {database}")
    with ArchiveHTTPServer((host, port), create_handler(database, archive_root)) as server:
        print(f"Archive viewer: http://{host}:{server.server_port}/ (Ctrl+C to stop)")
        server.serve_forever()
