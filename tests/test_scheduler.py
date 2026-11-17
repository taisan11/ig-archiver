from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from instagrapi.exceptions import ClientThrottledError, LoginRequired

from ig_archiver.config import JobSchedule, load_config
from ig_archiver.db import ArchiveDB
from ig_archiver.runtime import RuntimeStatus
from ig_archiver.scheduler import (
    COOLDOWN_KEY,
    ScheduledJob,
    _load_client,
    _plan_job,
    _run_job,
    next_anchor,
    run_daemon,
    run_once,
)


class StopDaemon(BaseException):
    pass


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        template = Path("src/ig_archiver/config.example.toml").read_text(encoding="utf-8")
        path = root / "config.toml"
        path.write_text(template.replace('"your_username"', '"me"'), encoding="utf-8")
        self.cfg = replace(
            load_config(path), run_on_start=True, timezone="UTC",
            note_schedule=JobSchedule(False, [], 0),
        )
        self.db = ArchiveDB(self.cfg.database)
        self.now = datetime(2026, 11, 12, 7, tzinfo=UTC)
        test = self
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return test.now.astimezone(tz) if tz else test.now.replace(tzinfo=None)
        self.clock = Clock

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)

    def test_negative_jitter_consumes_nominal_slot_including_after_restart(self):
        schedule = JobSchedule(True, ["08:00"], 30)
        job = ScheduledJob("posts", schedule, None)
        with patch("ig_archiver.scheduler.random.uniform", return_value=-10):
            _plan_job(job, self.now, self.db)
            assert job.next_run is not None
            assert job.anchor is not None
            self.assertEqual(job.next_run.hour, 7)
            self.assertEqual(job.next_run.minute, 50)
            self.db.set_state("schedule_last:posts", job.anchor.isoformat())
            _plan_job(job, job.next_run + timedelta(minutes=1), self.db)
            assert job.anchor is not None
            self.assertEqual(job.anchor.day, 13)
            restarted = ScheduledJob("posts", schedule, None)
            _plan_job(restarted, datetime(2026, 11, 12, 7, 51, tzinfo=UTC), ArchiveDB(self.cfg.database))
            self.assertEqual(restarted.next_run, job.next_run)

    def test_daemon_advances_and_persists_slot_after_early_execution(self):
        events = []
        def posts(*args):
            events.append(self.now)
            if len(events) == 2:
                raise StopDaemon()
            return 0
        cfg = replace(
            self.cfg, run_on_start=False,
            instant_schedule=JobSchedule(False, [], 0),
            story_schedule=JobSchedule(False, [], 0),
            post_schedule=JobSchedule(True, ["08:00"], 30),
        )
        cl = Mock()
        cl.get_settings.return_value = {}
        with (
            patch("ig_archiver.scheduler.datetime", self.clock),
            patch("ig_archiver.scheduler.asyncio.sleep", side_effect=self.sleep),
            patch("ig_archiver.scheduler.random.uniform", return_value=-10),
            patch("ig_archiver.scheduler._load_client", AsyncMock(return_value=cl)),
            patch("ig_archiver.scheduler.archive_posts", side_effect=posts),
            self.assertRaises(StopDaemon),
        ):
            asyncio.run(run_daemon(cfg))
        self.assertEqual([event.day for event in events], [12, 13])
        last_slot = self.db.get_state("schedule_last:posts")
        assert last_slot is not None
        self.assertEqual(datetime.fromisoformat(last_slot).hour, 8)

    def test_live_state_publishes_jittered_schedule_and_retry_deadlines(self):
        for failure in (RuntimeError("temporary"), ClientThrottledError("slow down")):
            with self.subTest(failure=type(failure).__name__):
                self.now = datetime(2026, 11, 12, 7, tzinfo=UTC)
                cfg = replace(
                    self.cfg, run_on_start=False,
                    instant_schedule=JobSchedule(False, [], 0),
                    story_schedule=JobSchedule(False, [], 0),
                    post_schedule=JobSchedule(True, ["08:00"], 30),
                )
                runtime = RuntimeStatus(cfg)
                planned = []
                calls = []
                async def sleep(seconds, planned=planned, runtime=runtime):
                    planned.append(runtime.snapshot())
                    await self.sleep(seconds)
                def posts(*args, calls=calls, runtime=runtime, failure=failure):
                    calls.append(self.now)
                    self.assertEqual(runtime.snapshot()["phase"], "running")
                    if len(calls) == 1:
                        raise failure
                    raise StopDaemon()
                with (
                    patch("ig_archiver.scheduler.datetime", self.clock),
                    patch("ig_archiver.scheduler.asyncio.sleep", side_effect=sleep),
                    patch("ig_archiver.scheduler.random.uniform", return_value=-10),
                    patch("ig_archiver.scheduler.random.randint", return_value=1),
                    patch("ig_archiver.scheduler._load_client", AsyncMock(return_value=Mock())),
                    patch("ig_archiver.scheduler.archive_posts", side_effect=posts),
                    self.assertRaises(StopDaemon),
                ):
                    asyncio.run(run_daemon(cfg, runtime))
                self.assertEqual(datetime.fromisoformat(planned[0]["jobs"]["posts"]["next_run"]), calls[0])
                self.assertEqual(datetime.fromisoformat(planned[1]["jobs"]["posts"]["next_run"]), calls[1])
                self.assertEqual((calls[1] - calls[0]).total_seconds(), 60)
                self.assertFalse(self.db.latest_runs()[0]["success"])
                self.assertEqual(runtime.snapshot()["phase"], "stopped")
                self.assertIsNone(runtime.snapshot()["jobs"]["posts"]["next_run"])

    def test_next_anchor_can_exclude_completed_slot(self):
        schedule = JobSchedule(True, ["08:00", "20:00"], 0)
        last = self.now.replace(hour=8)
        self.assertEqual(next_anchor(self.now, schedule, last).hour, 20)

    def test_startup_throttle_blocks_other_jobs_and_persists_cooldown(self):
        events = []
        def instants(*args):
            events.append(("instants", self.now))
            raise ClientThrottledError("slow down")
        def stories(*args):
            events.append(("stories", self.now))
            return 0
        def posts(*args):
            events.append(("posts", self.now))
            raise StopDaemon()
        cl = Mock()
        cl.get_settings.return_value = {}
        with (
            patch("ig_archiver.scheduler.datetime", self.clock),
            patch("ig_archiver.scheduler.asyncio.sleep", side_effect=self.sleep),
            patch("ig_archiver.scheduler.random.randint", return_value=1),
            patch("ig_archiver.scheduler._load_client", AsyncMock(return_value=cl)),
            patch("ig_archiver.scheduler.archive_instants", side_effect=instants),
            patch("ig_archiver.scheduler.archive_stories", side_effect=stories),
            patch("ig_archiver.scheduler.archive_posts", side_effect=posts),
            self.assertRaises(StopDaemon),
        ):
            asyncio.run(run_daemon(self.cfg))
        self.assertEqual([name for name, _ in events], ["instants", "stories", "posts"])
        self.assertGreaterEqual((events[1][1] - events[0][1]).total_seconds(), 60)
        self.assertIsNotNone(ArchiveDB(self.cfg.database).get_state(COOLDOWN_KEY))

    def test_restart_waits_before_startup_session_validation(self):
        deadline = self.now + timedelta(minutes=5)
        self.db.set_state(COOLDOWN_KEY, deadline.isoformat())
        def load(cfg):
            self.assertGreaterEqual(self.now, deadline)
            return "client"
        with (
            patch("ig_archiver.scheduler.datetime", self.clock),
            patch("ig_archiver.scheduler.asyncio.sleep", side_effect=self.sleep),
            patch("ig_archiver.scheduler.load_session", side_effect=load) as login,
        ):
            self.assertEqual(asyncio.run(_load_client(self.cfg, self.db)), "client")
        login.assert_called_once()

    def test_once_throttle_stops_remaining_jobs_and_sets_shared_cooldown(self):
        with (
            patch("ig_archiver.scheduler._load_client", AsyncMock(return_value=Mock())),
            patch("ig_archiver.scheduler.archive_instants", side_effect=ClientThrottledError("wait")),
            patch("ig_archiver.scheduler.archive_stories") as stories,
            self.assertRaises(ClientThrottledError),
        ):
            asyncio.run(run_once(self.cfg, "all"))
        stories.assert_not_called()
        self.assertIsNotNone(self.db.get_state(COOLDOWN_KEY))
        self.assertFalse(self.db.latest_runs()[0]["success"])

    def test_startup_login_error_stops_instead_of_running_other_jobs(self):
        with (
            patch("ig_archiver.scheduler._load_client", AsyncMock(return_value=Mock())),
            patch("ig_archiver.scheduler.archive_instants", side_effect=LoginRequired("expired")),
            patch("ig_archiver.scheduler.archive_stories") as stories,
            self.assertRaisesRegex(RuntimeError, "requires login"),
        ):
            asyncio.run(run_daemon(self.cfg))
        stories.assert_not_called()

    def test_notes_only_daemon_uses_shared_runner_and_publishes_schedule(self):
        cfg = replace(
            self.cfg, instant_schedule=JobSchedule(False, [], 0),
            story_schedule=JobSchedule(False, [], 0), post_schedule=JobSchedule(False, [], 0),
            note_schedule=JobSchedule(True, ["08:00"], 0),
        )
        runtime = RuntimeStatus(cfg)
        client = Mock()
        client.get_settings.return_value = {}
        calls = []
        def notes(*args):
            calls.append(self.now)
            self.assertEqual(runtime.snapshot()["phase"], "running")
            self.assertIsNotNone(runtime.snapshot()["jobs"]["notes"]["started_at"])
            if len(calls) == 2:
                raise StopDaemon()
            return 2
        with (
            patch("ig_archiver.scheduler.datetime", self.clock),
            patch("ig_archiver.scheduler.asyncio.sleep", side_effect=self.sleep),
            patch("ig_archiver.scheduler._load_client", AsyncMock(return_value=client)),
            patch("ig_archiver.scheduler.archive_notes", side_effect=notes),
            self.assertRaises(StopDaemon),
        ):
            asyncio.run(run_daemon(cfg, runtime))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.db.latest_runs()[0]["job"], "notes")
        self.assertEqual(runtime.snapshot()["phase"], "stopped")

    def test_job_uses_atomic_session_save(self):
        cl = Mock()
        cl.get_settings.return_value = {"session": "new"}
        self.assertEqual(asyncio.run(_run_job("posts", lambda *args: 4, cl, self.cfg, self.db)), 4)
        cl.dump_settings.assert_not_called()
        self.assertIn('"session": "new"', self.cfg.session_file.read_text(encoding="utf-8"))
