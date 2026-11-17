from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit


class ArchiveDB:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @contextmanager
    def connect(self):
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        finally:
            con.close()

    def _init(self) -> None:
        with self.connect() as con:
            con.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS seen (
                    kind TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    username TEXT,
                    archived_at TEXT NOT NULL,
                    path TEXT,
                    PRIMARY KEY (kind, item_key)
                );
                CREATE TABLE IF NOT EXISTS media_files (
                    kind TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    size INTEGER,
                    sha256 TEXT,
                    PRIMARY KEY (kind, item_key, position)
                );
                CREATE TABLE IF NOT EXISTS state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS targets (
                    username TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    resolved_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    detail TEXT
                );
                """
            )
            columns = {row["name"] for row in con.execute("PRAGMA table_info(seen)")}
            if "source_id" not in columns:
                con.execute("ALTER TABLE seen ADD COLUMN source_id TEXT")
            if "needs_repair" not in columns:
                con.execute("ALTER TABLE seen ADD COLUMN needs_repair INTEGER NOT NULL DEFAULT 0")
            # Preserve old archives; unknown historical sizes/hashes remain NULL.
            con.execute(
                """INSERT OR IGNORE INTO media_files(kind,item_key,position,path)
                   SELECT kind,item_key,0,path FROM seen WHERE path IS NOT NULL"""
            )
            if not con.execute("SELECT 1 FROM state WHERE key='schema:files_v1'").fetchone():
                self._migrate_legacy(con)
                con.execute(
                    "INSERT INTO state VALUES('schema:files_v1','1',?)",
                    (datetime.now(UTC).isoformat(),),
                )

    @staticmethod
    def _migrate_legacy(con: sqlite3.Connection) -> None:
        # Recover album siblings from sidecars when available, without network access.
        for row in con.execute("SELECT * FROM seen WHERE kind='post' AND path IS NOT NULL").fetchall():
            try:
                path = Path(row["path"])
                metadata = json.loads((path.parent / f"{row['item_key']}.post.json").read_text(encoding="utf-8"))
                resources = metadata.get("resources", [])
                username = metadata.get("user", {}).get("username", "")
                if not resources or not re.fullmatch(r"[A-Za-z0-9_.]+", username):
                    continue
                files = []
                for position, resource in enumerate(resources):
                    pk = str(resource["pk"])
                    if not pk.isdigit():
                        raise ValueError("Invalid legacy resource")
                    url = resource.get("video_url") if resource["media_type"] == 2 else resource.get("thumbnail_url")
                    suffix = Path(urlsplit(url or "").path).suffix.lower()
                    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov"}:
                        suffix = ".mp4" if resource["media_type"] == 2 else ".jpg"
                    files.append((row["kind"], row["item_key"], position,
                                  str((path.parent / f"{username}_{pk}{suffix}").resolve())))
                if Path(files[0][3]).resolve() != path.resolve():
                    continue
                con.executemany(
                    "INSERT OR REPLACE INTO media_files(kind,item_key,position,path) VALUES(?,?,?,?)", files
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # No usable sidecar: retain the original first path. Manual refresh upgrades it.
                continue
        for target in con.execute("SELECT * FROM targets").fetchall():
            ids = [row[0] for row in con.execute(
                "SELECT item_key FROM seen WHERE kind='post' AND username=? ORDER BY archived_at DESC LIMIT 12",
                (target["username"],),
            )]
            if ids:
                con.execute(
                    "INSERT OR IGNORE INTO state VALUES(?,?,?)",
                    (f"post_frontier:{target['user_id']}", json.dumps(ids), datetime.now(UTC).isoformat()),
                )

    @staticmethod
    def _file_ok(row, hashes: bool = False) -> bool:
        try:
            path = Path(row["path"])
            size = path.stat().st_size
            if not path.is_file() or size == 0 or (row["size"] is not None and size != row["size"]):
                return False
            return not hashes or not row["sha256"] or ArchiveDB.digest(path) == row["sha256"]
        except OSError:
            return False

    @staticmethod
    def digest(path: Path) -> str:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def files(self, kind: str, item_key: str | int) -> list[sqlite3.Row]:
        with self.connect() as con:
            return list(con.execute(
                "SELECT * FROM media_files WHERE kind=? AND item_key=? ORDER BY position",
                (kind, str(item_key)),
            ))

    def has_seen(self, kind: str, item_key: str | int) -> bool:
        with self.connect() as con:
            row = con.execute(
                "SELECT needs_repair FROM seen WHERE kind=? AND item_key=?",
                (kind, str(item_key)),
            ).fetchone()
        if row is None or row["needs_repair"]:
            return False
        files = self.files(kind, item_key)
        return bool(files) and all(self._file_ok(file) for file in files)

    def mark_seen(
        self, kind: str, item_key: str | int, username: str | None,
        path: Path | None = None, *, paths: list[Path] | None = None,
        source_id: str | None = None,
    ) -> None:
        paths = paths if paths is not None else ([path] if path else [])
        if not paths:
            raise ValueError("Cannot mark an item saved without media files")
        manifest = []
        for position, file in enumerate(paths):
            file = Path(file).resolve()
            size = file.stat().st_size
            if not file.is_file() or size == 0:
                raise ValueError(f"Empty or invalid media file: {file}")
            manifest.append((kind, str(item_key), position, str(file), size, self.digest(file)))
        now = datetime.now(UTC).isoformat()
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO seen
                   (kind,item_key,username,archived_at,path,source_id,needs_repair)
                   VALUES(?,?,?,?,?,?,0)""",
                (kind, str(item_key), username, now, manifest[0][3], source_id),
            )
            con.execute("DELETE FROM media_files WHERE kind=? AND item_key=?", (kind, str(item_key)))
            con.executemany("INSERT INTO media_files VALUES(?,?,?,?,?,?)", manifest)

    def broken_items(
        self, kind: str | None = None, username: str | None = None,
        source_id: str | None = None, *, hashes: bool = False,
    ) -> list[sqlite3.Row]:
        filters, args = [], []
        for column, value in (("kind", kind), ("username", username), ("source_id", source_id)):
            if value is not None:
                filters.append(f"s.{column}=?")
                args.append(value)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self.connect() as con:
            rows = list(con.execute("SELECT s.* FROM seen s" + where, args))
            files = list(con.execute(
                "SELECT f.* FROM media_files f JOIN seen s USING(kind,item_key)" + where, args
            ))
        by_item: dict[tuple[str, str], list] = {}
        for file in files:
            by_item.setdefault((file["kind"], file["item_key"]), []).append(file)
        return [
            row for row in rows
            if row["needs_repair"]
            or not by_item.get((row["kind"], row["item_key"]))
            or not all(self._file_ok(file, hashes) for file in by_item[(row["kind"], row["item_key"])])
        ]

    def request_repair(self, kind: str, item_key: str) -> None:
        with self.connect() as con:
            con.execute("UPDATE seen SET needs_repair=1 WHERE kind=? AND item_key=?", (kind, item_key))
            if kind == "story":
                con.execute("DELETE FROM state WHERE key LIKE 'story_latest:%'")

    def get_state(self, key: str) -> str | None:
        with self.connect() as con:
            row = con.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_state(self, key: str, value: str | int) -> None:
        now = datetime.now(UTC).isoformat()
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO state(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, str(value), now),
            )

    def get_target_id(self, username: str) -> str | None:
        with self.connect() as con:
            row = con.execute("SELECT user_id FROM targets WHERE username=?", (username,)).fetchone()
        return None if row is None else str(row["user_id"])

    def set_target_id(self, username: str, user_id: str | int) -> None:
        now = datetime.now(UTC).isoformat()
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO targets(username,user_id,resolved_at) VALUES(?,?,?)
                ON CONFLICT(username) DO UPDATE SET user_id=excluded.user_id, resolved_at=excluded.resolved_at
                """,
                (username, str(user_id), now),
            )

    def record_run(self, job: str, started: datetime, success: bool, detail: str = "") -> None:
        ended = datetime.now(UTC)
        with self.connect() as con:
            con.execute(
                "INSERT INTO runs(job,started_at,ended_at,success,detail) VALUES(?,?,?,?,?)",
                (job, started.isoformat(), ended.isoformat(), 1 if success else 0, detail[:2000]),
            )

    def latest_runs(self) -> list[sqlite3.Row]:
        with self.connect() as con:
            return list(
                con.execute(
                    """
                    SELECT r.* FROM runs r
                    JOIN (SELECT job, MAX(id) id FROM runs GROUP BY job) x ON r.id=x.id
                    ORDER BY r.job
                    """
                ).fetchall()
            )
