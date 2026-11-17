from __future__ import annotations

import asyncio
import http.client
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from typer.testing import CliRunner

from ig_archiver.cli import app
from ig_archiver.config import JobSchedule, load_config
from ig_archiver.dashboard import render_status
from ig_archiver.db import ArchiveDB
from ig_archiver.runtime import RuntimeStatus
from ig_archiver.scheduler import COOLDOWN_KEY, _run_job, run_daemon
from ig_archiver.service import run_service
from ig_archiver.viewer import ArchiveHTTPServer


class ConfigFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        path = root / "config.toml"
        path.write_text(
            Path("src/ig_archiver/config.example.toml").read_text(encoding="utf-8")
            .replace('"your_username"', '"me"'), encoding="utf-8",
        )
        self.cfg = replace(load_config(path), timezone="Asia/Tokyo")


class DashboardTests(ConfigFixture):
    def setUp(self):
        super().setUp()
        self.db = ArchiveDB(self.cfg.database)
        self.runtime = RuntimeStatus(self.cfg)

    def render(self):
        with self.db.connect() as con:
            return render_status(con, self.runtime)

    def test_live_schedule_cooldown_disabled_and_snapshot_isolation(self):
        self.cfg = replace(self.cfg, post_schedule=JobSchedule(False, [], 0))
        self.runtime = RuntimeStatus(self.cfg)
        now = datetime.now(UTC)
        next_run = now + timedelta(minutes=5)
        cooldown = now + timedelta(hours=1)
        self.runtime.update(phase="waiting")
        self.runtime.job("stories", next_run=next_run)
        self.db.set_state(COOLDOWN_KEY, cooldown.isoformat())
        body = self.render()
        self.assertIn("クールダウン中", body)
        self.assertIn("クールダウン待ち", body)
        self.assertIn("無効", body)
        tz = ZoneInfo("Asia/Tokyo")
        self.assertIn(cooldown.astimezone(tz).strftime("%H:%M:%S JST"), body)
        self.assertNotIn(next_run.astimezone(tz).strftime("%H:%M:%S JST"), body)
        snapshot = self.runtime.snapshot()
        snapshot["jobs"]["stories"]["enabled"] = False
        self.assertTrue(self.runtime.snapshot()["jobs"]["stories"]["enabled"])

    def test_running_job_published_before_callback_and_cleared_after(self):
        client = Mock()
        client.get_settings.return_value = {}
        def callback(*args):
            state = self.runtime.snapshot()
            self.assertEqual(state["phase"], "running")
            self.assertIsNotNone(state["jobs"]["stories"]["started_at"])
            self.assertIn("実行中（開始:", self.render())
            return 3
        result = asyncio.run(_run_job("stories", callback, client, self.cfg, self.db, self.runtime))
        self.assertEqual(result, 3)
        self.assertIsNone(self.runtime.snapshot()["jobs"]["stories"]["started_at"])
        self.assertIn("archived=3", self.render())
        self.assertIn("成功", self.render())

    def test_startup_failure_clears_stale_schedule_and_escapes_error(self):
        with (
            patch("ig_archiver.scheduler._load_client", AsyncMock(side_effect=RuntimeError("<bad session>"))),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(run_daemon(self.cfg, self.runtime))
        state = self.runtime.snapshot()
        self.assertEqual(state["phase"], "error")
        self.assertTrue(all(job["next_run"] is None for job in state["jobs"].values()))
        body = self.render()
        self.assertIn("エラーで停止", body)
        self.assertIn("&lt;bad session&gt;", body)
        self.assertNotIn("<bad session>", body)

    def test_cli_view_is_offline_and_run_combines_collection_and_viewer(self):
        runner = CliRunner()
        with patch("ig_archiver.cli.run_service", AsyncMock()) as combined:
            result = runner.invoke(app, ["run", "--config", str(self.cfg.path), "--port", "9999"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(combined.call_args.kwargs, {"host": "127.0.0.1", "port": 9999})
        for flags in ([], ["--read-only"]):
            with (
                patch("ig_archiver.cli.serve_archive") as viewer,
                patch("ig_archiver.cli.run_service", AsyncMock()) as combined,
                patch("ig_archiver.cli.run_daemon", AsyncMock()) as daemon,
                patch("ig_archiver.cli.load_session") as login,
            ):
                result = runner.invoke(app, ["view", *flags, "--config", str(self.cfg.path), "--port", "9999"])
                self.assertEqual(result.exit_code, 0, result.output)
                viewer.assert_called_once_with(
                    self.cfg.database, self.cfg.archive_root, host="127.0.0.1", port=9999
                )
                combined.assert_not_called()
                daemon.assert_not_called()
                login.assert_not_called()
        with (
            patch("ig_archiver.cli.run_daemon", AsyncMock()) as daemon,
            patch("ig_archiver.cli.run_service", AsyncMock()) as combined,
        ):
            result = runner.invoke(app, ["run", "--no-view", "--config", str(self.cfg.path)])
            self.assertEqual(result.exit_code, 0, result.output)
            daemon.assert_awaited_once()
            combined.assert_not_called()


class ServiceTests(ConfigFixture, unittest.IsolatedAsyncioTestCase):
    async def test_empty_archive_and_startup_error_leave_viewer_available_until_shutdown(self):
        servers = []
        def create_server(*args):
            server = ArchiveHTTPServer(*args)
            servers.append(server)
            return server

        def request(port):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                conn.request("GET", "/")
                response = conn.getresponse()
                return response.status, response.read().decode()
            finally:
                conn.close()

        with (
            patch("ig_archiver.service.ArchiveHTTPServer", side_effect=create_server),
            patch("ig_archiver.scheduler._load_client", AsyncMock(side_effect=RuntimeError("session missing"))),
        ):
            task = asyncio.create_task(run_service(self.cfg, port=0))
            try:
                for _ in range(200):
                    await asyncio.sleep(.01)
                    if servers:
                        status, body = await asyncio.to_thread(request, servers[0].server_port)
                        if "session missing" in body:
                            break
                else:
                    self.fail("Viewer never showed startup error")
                self.assertEqual(status, 200)
                self.assertIn("エラーで停止", body)
                self.assertIn("0 件", body)
                self.assertFalse(task.done())
                with closing(sqlite3.connect(self.cfg.database)) as con:
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(servers[0].socket.fileno(), -1)

    async def test_bind_failure_does_not_start_scheduler(self):
        with (
            ArchiveHTTPServer(("127.0.0.1", 0), Mock()) as occupied,
            patch("ig_archiver.service.run_daemon", AsyncMock()) as daemon,
        ):
            with self.assertRaises(OSError):
                await asyncio.wait_for(run_service(self.cfg, port=occupied.server_port), timeout=2)
            daemon.assert_not_called()


if __name__ == "__main__":
    unittest.main()
