from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from rich.console import Console

from .archive import archive_instants, archive_notes, archive_posts, archive_stories
from .client import load_session, save_session
from .config import Config, JobSchedule
from .db import ArchiveDB
from .errors import AUTH_ERRORS, THROTTLE_ERRORS, PartialArchiveError
from .runtime import RuntimeStatus

console = Console()
COOLDOWN_KEY = "account_cooldown_until"


@dataclass(slots=True)
class ScheduledJob:
    name: str
    schedule: JobSchedule
    callback: object
    next_run: datetime | None = None
    anchor: datetime | None = None


def _parse_time(value: str) -> tuple[int, int]:
    h, m = value.split(":", 1)
    return int(h), int(m)


def _next_slot(now: datetime, schedule: JobSchedule,
               last_anchor: datetime | None = None) -> tuple[datetime, datetime]:
    candidates: list[datetime] = []
    for day_offset in (0, 1, 2):
        day = (now + timedelta(days=day_offset)).date()
        for raw in schedule.times:
            hour, minute = _parse_time(raw)
            base = datetime(day.year, day.month, day.day, hour, minute, tzinfo=now.tzinfo)
            if base > now and (last_anchor is None or base > last_anchor):
                candidates.append(base)
    if not candidates:
        raise RuntimeError("No future schedule candidate")
    anchor = min(candidates)
    run_at = anchor
    if schedule.jitter_minutes:
        run_at += timedelta(minutes=random.uniform(-schedule.jitter_minutes, schedule.jitter_minutes))
        if run_at <= now:
            run_at = now + timedelta(seconds=random.uniform(15, 60))
    return anchor, run_at


def next_anchor(now: datetime, schedule: JobSchedule, last_anchor: datetime | None = None) -> datetime:
    return _next_slot(now, schedule, last_anchor)[1]


def _plan_job(job: ScheduledJob, now: datetime, db: ArchiveDB) -> None:
    saved = db.get_state(f"schedule_last:{job.name}")
    last_anchor = datetime.fromisoformat(saved) if saved else None
    job.anchor, job.next_run = _next_slot(now, job.schedule, last_anchor)


def _cooldown_until(db: ArchiveDB) -> datetime:
    saved = db.get_state(COOLDOWN_KEY)
    return datetime.fromisoformat(saved) if saved else datetime.min.replace(tzinfo=UTC)


def _set_cooldown(cfg: Config, db: ArchiveDB) -> datetime:
    minutes = random.randint(cfg.backoff_min_minutes, cfg.backoff_max_minutes)
    deadline = max(_cooldown_until(db), datetime.now(UTC) + timedelta(minutes=minutes))
    db.set_state(COOLDOWN_KEY, deadline.isoformat())
    console.print(f"[yellow]Account cooldown until {deadline.isoformat(timespec='minutes')}[/yellow]")
    return deadline


async def _wait_cooldown(db: ArchiveDB) -> None:
    # Recheck after sleeping; another serial command may have extended the cooldown.
    while (delay := (_cooldown_until(db) - datetime.now(UTC)).total_seconds()) > 0:
        await asyncio.sleep(delay)


async def _load_client(cfg: Config, db: ArchiveDB):
    # Includes the startup account_info() request, even after a daemon restart.
    await _wait_cooldown(db)
    try:
        return await asyncio.to_thread(load_session, cfg)
    except THROTTLE_ERRORS:
        _set_cooldown(cfg, db)
        raise


async def _run_job(name: str, callback, cl, cfg: Config, db: ArchiveDB,
                   runtime: RuntimeStatus | None = None) -> int:
    await _wait_cooldown(db)
    started = datetime.now(UTC)
    if runtime:
        runtime.update(phase="running")
        runtime.job(name, started_at=started)
    try:
        count = await asyncio.to_thread(callback, cl, cfg, db)
        save_session(cl, cfg.session_file)
        db.record_run(name, started, True, f"archived={count}")
        console.print(f"[green]{name}[/green]: archived {count}")
        return count
    except THROTTLE_ERRORS as exc:
        _set_cooldown(cfg, db)
        db.record_run(name, started, False, repr(exc))
        raise
    except Exception as exc:
        db.record_run(name, started, False, repr(exc))
        raise
    finally:
        if runtime:
            runtime.job(name, started_at=None)
            runtime.update(phase="waiting")


async def run_daemon(cfg: Config, runtime: RuntimeStatus | None = None) -> None:
    try:
        await _daemon(cfg, runtime)
    except Exception as exc:
        if runtime:
            runtime.update(phase="error", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        if runtime:
            if runtime.snapshot()["phase"] != "error":
                runtime.update(phase="stopped")
            for name in runtime.snapshot()["jobs"]:
                runtime.job(name, next_run=None, started_at=None)


async def _daemon(cfg: Config, runtime: RuntimeStatus | None) -> None:
    db = ArchiveDB(cfg.database)
    tz = ZoneInfo(cfg.timezone)
    jobs = [
        ScheduledJob("instants", cfg.instant_schedule, archive_instants),
        ScheduledJob("stories", cfg.story_schedule, archive_stories),
        ScheduledJob("posts", cfg.post_schedule, archive_posts),
        ScheduledJob("notes", cfg.note_schedule, archive_notes),
    ]
    jobs = [job for job in jobs if job.schedule.enabled]
    if not jobs:
        raise RuntimeError("No enabled jobs")

    now = datetime.now(tz)
    for job in jobs:
        _plan_job(job, now, db)
        if cfg.run_on_start:
            # Startup runs use exactly the same cooldown/error handling as normal runs.
            job.next_run, job.anchor = now, None
        if runtime:
            runtime.job(job.name, next_run=job.next_run)

    cl = await _load_client(cfg, db)
    if runtime:
        runtime.update(phase="waiting")
    console.print("Scheduler started")
    while True:
        job = min(jobs, key=lambda x: x.next_run or datetime.max.replace(tzinfo=tz))
        assert job.next_run is not None
        await asyncio.sleep(max(0.0, (job.next_run - datetime.now(tz)).total_seconds()))
        try:
            await _run_job(job.name, job.callback, cl, cfg, db, runtime)
            if job.anchor is not None:
                # Persist the nominal slot, not the jittered execution time.
                db.set_state(f"schedule_last:{job.name}", job.anchor.isoformat())
            _plan_job(job, datetime.now(tz), db)
        except THROTTLE_ERRORS:
            # Every job (including those already due) waits on this shared deadline.
            job.next_run = _cooldown_until(db).astimezone(tz)
        except AUTH_ERRORS as exc:
            console.print("[red]Session needs attention. Run `ig-archive login` again.[/red]")
            raise RuntimeError("Instagram session requires login") from exc
        except Exception as exc:  # noqa: BLE001 -- daemon job boundary, failure is recorded
            minutes = random.randint(cfg.backoff_min_minutes, cfg.backoff_max_minutes)
            job.next_run = datetime.now(tz) + timedelta(minutes=minutes)
            console.print(f"[red]{job.name}: {exc!r}; retry in {minutes} min[/red]")
        if runtime:
            runtime.job(job.name, next_run=job.next_run)
        console.print(f"next {job.name}: {job.next_run.isoformat(timespec='minutes')}")


async def run_once(cfg: Config, job_name: str, *, backfill: bool = False,
                   refresh: bool = False) -> dict[str, int]:
    db = ArchiveDB(cfg.database)
    cl = await _load_client(cfg, db)
    callbacks = {
        "instants": partial(archive_instants, backfill=backfill, refresh=refresh),
        "posts": partial(archive_posts, backfill=backfill, refresh=refresh),
    } if backfill else {
        "instants": archive_instants,
        "stories": archive_stories,
        "posts": archive_posts,
        "notes": archive_notes,
    }
    names = list(callbacks) if job_name == "all" else [job_name]
    result: dict[str, int] = {}
    errors = []
    for name in names:
        try:
            result[name] = await _run_job(name, callbacks[name], cl, cfg, db)
        except PartialArchiveError as exc:
            result[name] = exc.archived
            errors.append(f"{name}: {exc}")
    if errors:
        raise PartialArchiveError(errors, sum(result.values()))
    return result
