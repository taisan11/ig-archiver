"""Thread-safe live scheduler state shared with the local HTTP viewer."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from threading import Lock
from typing import TypedDict, Unpack

from .config import Config


class JobStatus(TypedDict):
    enabled: bool
    next_run: str | None
    started_at: str | None


class JobUpdate(TypedDict, total=False):
    next_run: datetime | None
    started_at: datetime | None


class RuntimeSnapshot(TypedDict):
    phase: str
    error: str
    timezone: str
    jobs: dict[str, JobStatus]


class RuntimeStatus:
    def __init__(self, cfg: Config):
        self._lock = Lock()
        self._state: RuntimeSnapshot = {
            "phase": "starting", "error": "", "timezone": cfg.timezone,
            "jobs": {
                name: {"enabled": schedule.enabled, "next_run": None, "started_at": None}
                for name, schedule in (
                    ("instants", cfg.instant_schedule),
                    ("stories", cfg.story_schedule),
                    ("posts", cfg.post_schedule),
                    ("notes", cfg.note_schedule),
                )
            },
        }

    def update(self, *, phase: str, error: str | None = None) -> None:
        with self._lock:
            self._state["phase"] = phase
            if error is not None:
                self._state["error"] = error

    def job(self, name: str, **values: Unpack[JobUpdate]) -> None:
        with self._lock:
            job = self._state["jobs"][name]
            if "next_run" in values:
                value = values["next_run"]
                job["next_run"] = value.isoformat() if value is not None else None
            if "started_at" in values:
                value = values["started_at"]
                job["started_at"] = value.isoformat() if value is not None else None

    def snapshot(self) -> RuntimeSnapshot:
        with self._lock:
            return deepcopy(self._state)
