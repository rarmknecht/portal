"""Watcher setup must never block startup, even when a library's disk stalls."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path

from portal import indexer


class _FakeObserver:
    """Stands in for watchdog's Observer. start() blocks while the root is in
    `blocked`, the way the real recursive inotify walk does on a stalled disk,
    and raises for roots in `failing`."""

    blocked: dict[str, threading.Event] = {}
    failing: set[str] = set()
    started: list[str] = []

    def schedule(self, handler, path: str, recursive: bool = False) -> None:
        assert recursive
        self._path = path

    def start(self) -> None:
        gate = self.blocked.get(self._path)
        if gate is not None:
            gate.wait(timeout=10)
        if self._path in self.failing:
            raise OSError(28, "inotify watch limit reached")
        self.started.append(self._path)


def _install(monkeypatch, blocked=None, failing=()):
    _FakeObserver.blocked = blocked or {}
    _FakeObserver.failing = set(failing)
    _FakeObserver.started = []
    monkeypatch.setattr(indexer, "Observer", _FakeObserver)


def _wait_for(predicate, timeout=5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_stalled_root_does_not_block_startup_or_other_roots(tmp_path: Path, monkeypatch):
    slow, fast = tmp_path / "slow", tmp_path / "fast"
    gate = threading.Event()
    _install(monkeypatch, blocked={str(slow): gate})

    async def run() -> float:
        t0 = time.monotonic()
        await indexer.start_watcher([slow, fast], tmp_path / "index.db")
        return time.monotonic() - t0

    try:
        elapsed = asyncio.run(run())
        assert elapsed < 1.0
        assert _wait_for(lambda: str(fast) in _FakeObserver.started)
        assert str(slow) not in _FakeObserver.started
    finally:
        gate.set()
    assert _wait_for(lambda: str(slow) in _FakeObserver.started)


def test_slow_root_is_reported(tmp_path: Path, monkeypatch, caplog):
    slow = tmp_path / "slow"
    gate = threading.Event()
    _install(monkeypatch, blocked={str(slow): gate})
    monkeypatch.setattr(indexer, "_WATCH_SLOW_WARNING", 0.05)

    with caplog.at_level(logging.INFO, logger="portal.indexer"):
        try:
            asyncio.run(indexer.start_watcher([slow], tmp_path / "index.db"))
            assert _wait_for(lambda: "Still setting up file watches" in caplog.text)
        finally:
            gate.set()
        assert _wait_for(lambda: f"Watching {slow} for changes" in caplog.text)


def test_failed_root_is_logged_and_others_still_watched(tmp_path: Path, monkeypatch, caplog):
    bad, good = tmp_path / "bad", tmp_path / "good"
    _install(monkeypatch, failing={str(bad)})

    with caplog.at_level(logging.INFO, logger="portal.indexer"):
        asyncio.run(indexer.start_watcher([bad, good], tmp_path / "index.db"))
        assert _wait_for(lambda: str(good) in _FakeObserver.started)
        assert _wait_for(lambda: f"Could not watch {bad} for changes" in caplog.text)
    assert str(bad) not in _FakeObserver.started
