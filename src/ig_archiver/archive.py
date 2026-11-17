from __future__ import annotations

import json
import os
import tempfile
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from instagrapi import Client
from instagrapi.extractors import extract_direct_message, extract_story_v1
from instagrapi.mixins.note import NoteMixin

from .api import note_items, story_items
from .config import Config
from .db import ArchiveDB
from .errors import ACCOUNT_ERRORS, PartialArchiveError
from .storage import atomic_json


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "dict"):
        return value.dict()
    return value


def _write_metadata(folder: Path, name: str, value: Any, enabled: bool) -> None:
    if enabled:
        atomic_json(folder / f"{name}.json", _jsonable(value))


def _target_dir(cfg: Config, username: str, kind: str, taken_at: datetime | None = None) -> Path:
    dt = taken_at or datetime.now(UTC)
    folder = cfg.archive_root / username / kind / dt.strftime("%Y") / dt.strftime("%m")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _download(folder: Path, callback) -> list[Path]:
    """Never mistake a download interrupted by process termination for a saved file."""
    with tempfile.TemporaryDirectory(prefix=".download-", dir=folder) as temporary:
        staging = Path(temporary).resolve()
        result = callback(staging)
        sources = result if isinstance(result, (list, tuple)) else [result]
        if not sources:
            raise ValueError("Download returned no files")
        files = [Path(source).resolve() for source in sources]
        for file in files:
            if not file.is_relative_to(staging) or not file.is_file() or file.stat().st_size == 0:
                raise ValueError(f"Invalid downloaded file: {file}")
        destinations = []
        for file in files:
            destination = folder / file.relative_to(staging)
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(file, destination)
            destinations.append(destination.resolve())
        return destinations


def _resolve_target(cl: Client, db: ArchiveDB, username: str) -> str:
    cached = db.get_target_id(username)
    if cached:
        return cached
    user_id = str(cl.user_id_from_username(username))
    db.set_target_id(username, user_id)
    return user_id


def resolve_targets(cl: Client, cfg: Config, db: ArchiveDB, errors: list[str] | None = None) -> dict[str, str]:
    failures = errors if errors is not None else []
    result = {}
    for username in cfg.targets:
        try:
            result[username] = _resolve_target(cl, db, username)
        except ACCOUNT_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001 -- isolate target failures
            failures.append(f"@{username} resolve: {exc!r}")
    if errors is None and failures:
        raise PartialArchiveError(failures, 0)
    return result


def _save_post(cl: Client, cfg: Config, db: ArchiveDB, username: str, media) -> bool:
    folder = _target_dir(cfg, username, "posts", getattr(media, "taken_at", None))
    media_type = int(media.media_type)
    if media_type == 1:
        download = lambda stage: cl.photo_download(media.pk, folder=stage, overwrite=True)
    elif media_type == 2:
        download = lambda stage: cl.video_download(int(media.pk), folder=stage, overwrite=True)
    elif media_type == 8:
        download = lambda stage: cl.album_download(int(media.pk), folder=stage, overwrite=True)
    else:
        return False
    paths = _download(folder, download)
    if media_type == 8 and getattr(media, "resources", None) and len(paths) != len(media.resources):
        raise ValueError(f"Incomplete album {media.pk}")
    _write_metadata(folder, f"{media.pk}.post", media, cfg.save_metadata)
    db.mark_seen("post", str(media.pk), username, paths=paths)
    return True


def archive_posts(cl: Client, cfg: Config, db: ArchiveDB, *, backfill: bool = False, refresh: bool = False) -> int:
    archived, errors = 0, []
    for username in cfg.targets:
        try:
            user_id = _resolve_target(cl, db, username)
            # Repairs must not depend on whether an old post is still in the latest page.
            repaired = set()
            for row in db.broken_items("post", username):
                try:
                    media = cl.media_info(str(row["item_key"]))
                    archived += _save_post(cl, cfg, db, username, media)
                    repaired.add(row["item_key"])
                except ACCOUNT_ERRORS:
                    raise
                except Exception as exc:  # noqa: BLE001 -- historical repairs are best-effort
                    # A deleted historical post must not block new posts forever.
                    errors.append(f"@{username} repair {row['item_key']}: {exc!r}")
            state_key = f"post_frontier:{user_id}"
            saved_frontier = db.get_state(state_key)
            pending = set(json.loads(saved_frontier or "[]"))
            cursor, visited, handled = "", set(), set(repaired)
            first_page = None
            while True:
                # A frontier contains a whole page, not a single possibly pinned post.
                page, next_cursor = cl.user_medias_paginated(
                    user_id, amount=max(12, cfg.post_scan_amount), end_cursor=cursor
                )
                ids = [str(media.pk) for media in page]
                if first_page is None:
                    first_page = ids
                    if saved_frontier is None:
                        # Keep this first snapshot as a retry boundary if bootstrap fails.
                        db.set_state(state_key, json.dumps(ids))
                for media in reversed(page):
                    key = str(media.pk)
                    if key in handled or (not refresh and db.has_seen("post", key)):
                        continue
                    archived += _save_post(cl, cfg, db, username, media)
                    handled.add(key)
                pending.difference_update(ids)
                if not next_cursor or (not backfill and not pending):
                    break
                if next_cursor == cursor or next_cursor in visited:
                    raise RuntimeError("Repeated post pagination cursor")
                visited.add(next_cursor)
                cursor = next_cursor
            # Advance only after this target's entire catch-up succeeds.
            db.set_state(state_key, json.dumps(first_page))
        except ACCOUNT_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001 -- report partial failure after other targets
            errors.append(f"@{username} posts: {exc!r}")
    if errors:
        raise PartialArchiveError(errors, archived)
    return archived


def _tray_user_id(reel: dict) -> str | None:
    user = reel.get("user") or {}
    value = user.get("pk") or user.get("id") or reel.get("id")
    return str(value) if value is not None else None


def _stories(cl: Client, cfg: Config, username: str, user_id: str):
    if not cfg.save_metadata:
        yield from cl.user_stories(user_id)
        return
    for raw in story_items(cl, user_id):
        # Write before model validation: new/unsupported sticker fields still survive.
        key = str(int(raw["pk"]))
        timestamp = raw.get("taken_at") or raw.get("device_timestamp") or raw.get("taken_at_timestamp")
        taken_at = datetime.fromtimestamp(timestamp, UTC) if timestamp else None
        folder = _target_dir(cfg, username, "stories", taken_at)
        _write_metadata(folder, f"{key}.story.raw", raw, True)
        yield extract_story_v1(deepcopy(raw))


def archive_stories(cl: Client, cfg: Config, db: ArchiveDB) -> int:
    errors: list[str] = []
    candidates: list[tuple[str, str, str | None]] = []
    broken_users = {row["username"] for row in db.broken_items("story")}

    if cfg.story_use_reels_tray:
        tray = cl.get_reels_tray_feed("pull_to_refresh")
        for reel in tray.get("tray", []):
            user_id = _tray_user_id(reel)
            if not user_id:
                continue
            # Feed discovery is not restricted to configured per-account targets.
            username = (reel.get("user") or {}).get("username") or user_id
            latest = reel.get("latest_reel_media")
            state_key = f"story_latest:{user_id}"
            if (latest is not None and db.get_state(state_key) == str(latest)
                    and username not in broken_users
                    and (not cfg.save_metadata or db.get_state(f"story_raw_v1:{user_id}") == "1")):
                continue
            candidates.append((username, user_id, str(latest) if latest is not None else None))
    else:
        targets = resolve_targets(cl, cfg, db, errors)
        candidates = [(username, user_id, None) for username, user_id in targets.items()]

    archived = 0
    for username, user_id, latest in candidates:
        try:
            stories = _stories(cl, cfg, username, user_id)
            for story in stories:
                key = str(story.pk)
                if db.has_seen("story", key):
                    continue
                folder = _target_dir(cfg, username, "stories", getattr(story, "taken_at", None))
                url = story.thumbnail_url if int(story.media_type) == 1 else story.video_url
                if url:
                    paths = _download(folder, lambda stage, url=url, story=story: cl.story_download_by_url(
                        str(url), filename=str(story.pk), folder=stage
                    ))
                else:
                    paths = _download(folder, lambda stage, story=story: cl.story_download(
                        story.pk, filename=str(story.pk), folder=stage
                    ))
                _write_metadata(folder, f"{story.pk}.story", story, cfg.save_metadata)
                db.mark_seen("story", key, username, paths=paths)
                archived += 1
            if latest is not None:
                db.set_state(f"story_latest:{user_id}", latest)
            if cfg.save_metadata:
                db.set_state(f"story_raw_v1:{user_id}", "1")
        except ACCOUNT_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001 -- report partial failure after other targets
            errors.append(f"@{username} stories: {exc!r}")
    if errors:
        raise PartialArchiveError(errors, archived)
    return archived


def archive_notes(cl: Client, cfg: Config, db: ArchiveDB) -> int:
    """Save currently visible Direct Notes, without marking them seen or replying.

    The JSON is the primary content, not an optional media sidecar. Music/sticker
    payloads remain in raw metadata; referenced audio/video is not downloaded.
    """
    archived, errors = 0, []
    for item in note_items(cl):
        if not item.get("note_dict"):
            continue  # Other tray entry types are not Notes.
        try:
            data = NoteMixin._note_dict_from_inbox_tray_item(deepcopy(item))
            key = data.get("note_id") or data.get("id")
            if key is None or not str(key).isdigit():
                raise ValueError("Note has no valid numeric ID")
            key = str(key)
            note = NoteMixin._note_from_note_dict(data)
            username = note.user.username or note.user_id
            if db.has_seen("note", key):
                continue
            folder = _target_dir(cfg, username, "notes", note.created_at)
            payload = _jsonable(note)
            if cfg.save_metadata:
                payload["raw"] = item
            path = folder / f"{key}.note.json"
            atomic_json(path, payload)
            db.mark_seen("note", key, username, path, source_id=note.user_id)
            archived += 1
        except ACCOUNT_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001 -- isolate malformed Notes/disk failures
            errors.append(f"note {item.get('inbox_tray_item_id', '?')}: {exc!r}")
    if errors:
        raise PartialArchiveError(errors, archived)
    return archived


def _best_visual_url(message) -> tuple[str | None, str | None]:
    vm = message.visual_media
    if not vm or not vm.media:
        return None, None
    media = vm.media
    if media.video_versions:
        # Prefer the largest listed candidate when dimensions are available.
        best = max(media.video_versions, key=lambda x: (x.width or 0) * (x.height or 0))
        return str(best.url), "video"
    if media.image_versions2 and media.image_versions2.candidates:
        best = max(
            media.image_versions2.candidates,
            key=lambda x: (x.width or 0) * (x.height or 0),
        )
        return str(best.url), "image"
    return None, None


def _thread_messages(cl: Client, thread, cfg: Config, frontier: str | None,
                     backfill: bool, repairs: set[str]) -> list:
    required = set(repairs)
    if frontier:
        required.add(frontier)
    # No frontier on first poll: take a snapshot unless full history was requested.
    if not backfill and required.issubset({str(message.id) for message in thread.messages}):
        return thread.messages
    messages, visited, ids = [], set(), set()
    cursor = None
    while True:
        params = {"visual_message_return_type": "unseen", "direction": "older",
                  "limit": str(cfg.instant_thread_message_limit)}
        if cursor:
            params["cursor"] = cursor
        data = cl.private_request(f"direct_v2/threads/{thread.id}/", params=params)["thread"]
        for item in data.get("items", []):
            message = extract_direct_message(item)
            if str(message.id) not in ids:
                messages.append(message)
                ids.add(str(message.id))
        required.difference_update(ids)
        next_cursor = data.get("oldest_cursor") if data.get("has_older", True) else None
        if not next_cursor or (not backfill and not required):
            break
        if next_cursor == cursor or next_cursor in visited:
            raise RuntimeError("Repeated Direct message pagination cursor")
        visited.add(next_cursor)
        cursor = next_cursor
    return messages


def archive_instants(cl: Client, cfg: Config, db: ArchiveDB, *, backfill: bool = False,
                     refresh: bool = False) -> int:
    archived, errors = 0, []
    cursor, visited, handled = "", set(), set()
    while True:
        # Scan every inbox page: thread_amount is no longer a total-history cap.
        threads, next_cursor = cl.direct_threads_chunk(
            thread_message_limit=cfg.instant_thread_message_limit, cursor=cursor
        )
        for thread in threads:
            if str(thread.id) in handled:
                continue
            handled.add(str(thread.id))
            try:
                peer_name = thread.users[0].username if thread.users else "direct"
                state_key = f"instant_frontier:{thread.id}"
                repairs = {row["item_key"] for row in db.broken_items("instant", source_id=str(thread.id))}
                frontier = db.get_state(state_key)
                messages = _thread_messages(cl, thread, cfg, frontier, backfill, repairs)
                if frontier is None and messages:
                    # Until bootstrap finishes, retry all the way to its oldest message.
                    db.set_state(state_key, str(messages[-1].id))
                for message in reversed(messages):
                    if message.item_type != "raven_media" or not message.visual_media:
                        continue
                    if cfg.instant_incoming_only and message.is_sent_by_viewer:
                        continue
                    key = str(message.id)
                    if not refresh and db.has_seen("instant", key):
                        continue
                    url, media_kind = _best_visual_url(message)
                    if not url:
                        # Leave unmarked; expired media cannot be recovered without a URL.
                        continue
                    sender = getattr(getattr(message.visual_media, "media", None), "user", None)
                    sender_name = getattr(sender, "username", None) or peer_name or "direct"
                    folder = _target_dir(cfg, sender_name, "instants", getattr(message, "timestamp", None))
                    filename = f"instant_{message.id}"
                    if media_kind == "video":
                        paths = _download(folder, lambda stage, url=url, filename=filename: cl.video_download_by_url(
                            url, filename=filename, folder=stage, overwrite=True
                        ))
                    else:
                        paths = _download(folder, lambda stage, url=url, filename=filename: cl.photo_download_by_url(
                            url, filename=filename, folder=stage, overwrite=True
                        ))
                    _write_metadata(folder, f"{message.id}.instant", message, cfg.save_metadata)
                    db.mark_seen("instant", key, sender_name, paths=paths, source_id=str(thread.id))
                    archived += 1
                if messages:
                    db.set_state(state_key, str(messages[0].id))
            except ACCOUNT_ERRORS:
                raise
            except Exception as exc:  # noqa: BLE001 -- isolate thread failures
                errors.append(f"thread {thread.id}: {exc!r}")
        if not next_cursor:
            break
        if next_cursor == cursor or next_cursor in visited:
            raise RuntimeError("Repeated Direct inbox pagination cursor")
        visited.add(next_cursor)
        cursor = next_cursor
    if errors:
        raise PartialArchiveError(errors, archived)
    return archived
