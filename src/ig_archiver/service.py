"""Run the scheduler and local viewer as one supervised process."""

from __future__ import annotations

import asyncio
import threading

from rich.console import Console

from .config import Config
from .db import ArchiveDB
from .runtime import RuntimeStatus
from .scheduler import run_daemon
from .viewer import ArchiveHTTPServer, create_handler

console = Console()


async def run_service(cfg: Config, host: str = "127.0.0.1", port: int = 8765) -> None:
    # Initialize even an empty archive, and bind before any Instagram request.
    ArchiveDB(cfg.database)
    runtime = RuntimeStatus(cfg)
    with ArchiveHTTPServer(
        (host, port), create_handler(cfg.database, cfg.archive_root, runtime)
    ) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        console.print(f"Archive viewer: http://{host}:{server.server_port}/ (Ctrl+C to stop)")

        async def supervise() -> None:
            try:
                await run_daemon(cfg, runtime)
            except Exception as exc:  # noqa: BLE001 -- supervision boundary; keep errors visible
                # Keep the archive and the failure visible, including login/startup errors.
                console.print(f"[red]Scheduler stopped:[/red] {type(exc).__name__}: {exc}")
                console.print("The viewer remains available. Fix the error and restart to resume.")

        scheduler = asyncio.create_task(supervise())
        try:
            await asyncio.Event().wait()
        finally:
            scheduler.cancel()
            await asyncio.gather(scheduler, return_exceptions=True)
            await asyncio.to_thread(server.shutdown)
            thread.join()
