"""Media indexer — full startup scan + incremental watchdog updates."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from portal import db
from portal.allowlist import within_any
from portal.media_types import media_type as _media_type
from portal.thumbnailer import reap

log = logging.getLogger(__name__)

_SCAN_CONCURRENCY = 64   # max concurrent ffprobe OS subprocesses during startup scan (spread across cores by OS)
_WATCHER_CONCURRENCY = 24  # max concurrent ffprobe OS subprocesses for live watchdog events
_PROGRESS_INTERVAL = 30  # seconds between progress log lines during scan
_FFPROBE_TIMEOUT = 10  # seconds
_WATCH_SLOW_WARNING = 30  # seconds before warning that a root's watch setup is still running

_progress: dict = {"active": False, "total": 0, "done": 0}


def scan_progress() -> dict:
    p = _progress
    return {
        "active": p["active"],
        "total": p["total"],
        "done": p["done"],
        "remaining": max(0, p["total"] - p["done"]),
    }


async def _probe_file(path: Path) -> tuple[float | None, str | None]:
    """Run ffprobe to get duration and codec. Returns (None, None) on failure."""
    cmd = [
        "ffprobe", "-v", "quiet",
        "-print_format", "json",
        "-show_streams", "-show_format",
        str(path),
    ]
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_FFPROBE_TIMEOUT)
        if proc.returncode != 0:
            return None, None

        data = json.loads(stdout)
        duration = float(data.get("format", {}).get("duration", 0)) or None
        streams = data.get("streams", [])
        codec = next((s.get("codec_name") for s in streams if s.get("codec_type") in ("video", "audio")), None)
        return duration, codec
    except (asyncio.TimeoutError, FileNotFoundError, Exception):
        return None, None
    finally:
        if proc is not None:
            await reap(proc)


async def _index_file(path: Path, db_path: Path, roots: list[Path] | None = None) -> None:
    """Index *path*. Always indexes under its resolved (symlink-free) real
    path, so the DB key matches what path_registry tokens point to. When
    *roots* is given, the resolved target is also required to sit inside one
    of them — a symlink planted in a watched/scanned folder that points
    outside the library must never be probed or stored."""
    try:
        real = path.resolve()
    except OSError:
        return

    if roots is not None and not within_any(real, [r.resolve() for r in roots]):
        log.warning("Refusing to index %s: resolved target %s is outside the allowlisted roots", path, real)
        return

    if not real.exists():
        return

    media_type = _media_type(real)
    if media_type is None:
        return

    try:
        stat = real.stat()
    except OSError:
        return

    # Skip if already indexed with the same mtime (file unchanged)
    existing = await db.get(db_path, str(real))
    if existing is not None and existing.mtime == stat.st_mtime:
        return

    duration, codec = await _probe_file(real)
    record = db.MediaRecord(
        path=str(real),
        media_type=media_type,
        size=stat.st_size,
        duration=duration,
        codec=codec,
        mtime=stat.st_mtime,
    )
    await db.upsert(db_path, record)


async def index_folder(files: list[Path], db_path: Path, roots: list[Path] | None = None) -> None:
    """Index only the given files (those in a single viewed folder)."""
    sem = asyncio.Semaphore(8)

    async def _bounded(path: Path) -> None:
        async with sem:
            await _index_file(path, db_path, roots)

    await asyncio.gather(*[_bounded(f) for f in files], return_exceptions=True)


async def full_scan(roots: list[Path], db_path: Path) -> None:
    _progress.update(active=True, total=0, done=0)

    async def _reporter() -> None:
        while _progress["active"]:
            await asyncio.sleep(_PROGRESS_INTERVAL)
            if _progress["active"]:
                p = _progress
                if p["total"] == 0:
                    log.info("Scan in progress: collecting file list…")
                else:
                    log.info("Scan progress: %d / %d complete (%d remaining)", p["done"], p["total"], p["total"] - p["done"])

    reporter = asyncio.create_task(_reporter())
    try:
        def _collect() -> list[Path]:
            # os.walk(followlinks=False) still yields symlinked *files* found
            # directly inside a walked directory (followlinks only controls
            # whether it descends into symlinked subdirectories), so resolve
            # each candidate and drop any whose real target escapes the
            # allowlisted roots before it's ever probed or indexed.
            resolved_roots = [r.resolve() for r in roots]
            seen: set[Path] = set()
            collected: list[Path] = []
            for root in roots:
                for dirpath, _, filenames in os.walk(root):
                    for fname in filenames:
                        candidate = Path(dirpath) / fname
                        try:
                            real = candidate.resolve()
                        except OSError:
                            continue
                        if not within_any(real, resolved_roots):
                            continue
                        if real in seen:
                            continue
                        seen.add(real)
                        collected.append(real)
            return collected

        all_files = await asyncio.to_thread(_collect)
        _progress["total"] = len(all_files)
        log.info("Scan started: %d files to index across %d roots", len(all_files), len(roots))

        sem = asyncio.Semaphore(_SCAN_CONCURRENCY)

        async def _bounded(path: Path) -> None:
            async with sem:
                await _index_file(path, db_path, roots)
            _progress["done"] += 1

        if all_files:
            await asyncio.gather(*[_bounded(f) for f in all_files], return_exceptions=True)
    finally:
        _progress["active"] = False
        reporter.cancel()

    log.info("Scan complete: %d / %d files indexed", _progress["done"], _progress["total"])


class _PortalEventHandler(FileSystemEventHandler):
    def __init__(self, db_path: Path, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        self._db_path = db_path
        self._loop = loop
        self._queue = queue

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, ("created", event.src_path))

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, ("modified", event.src_path))

    def on_deleted(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, ("deleted", event.src_path))


async def _resolved_delete_key(path_str: str) -> str:
    """Best-effort resolved DB key for a path that no longer exists. The file
    itself can't be resolved any more (it's gone), but its parent directory
    still exists, so resolve *that* and re-join the name — this mirrors how
    _index_file() would have stored the row (under its resolved path) even
    though the target is deleted and .resolve() on it would just return the
    lexical path unchanged."""
    p = Path(path_str)
    try:
        return str(await asyncio.to_thread(p.parent.resolve) / p.name)
    except OSError:
        return path_str


async def _process_events(queue: asyncio.Queue, db_path: Path, roots: list[Path]) -> None:
    # Debounce: track in-flight paths to skip duplicate inotify events (content + metadata writes)
    in_flight: set[str] = set()
    sem = asyncio.Semaphore(_WATCHER_CONCURRENCY)

    async def _handle(path_str: str) -> None:
        async with sem:
            try:
                await _index_file(Path(path_str), db_path, roots)
            finally:
                in_flight.discard(path_str)

    while True:
        kind, path_str = await queue.get()
        if kind in ("created", "modified"):
            if path_str in in_flight:
                continue
            in_flight.add(path_str)
            asyncio.create_task(_handle(path_str))
        elif kind == "deleted":
            # The row is keyed by the *resolved* path (see _index_file), but
            # watchdog only ever gives us the lexical event path. If the
            # library root itself is a symlink (e.g. ~/Videos -> /mnt/media),
            # the observer is scheduled on the link path, so delete events
            # arrive lexical while the row lives under the real path — remove
            # both so the stale row can't linger and 404 out of /search.
            key = await _resolved_delete_key(path_str)
            await db.remove(db_path, key)
            if key != path_str:
                await db.remove(db_path, path_str)


def _watch_root(root: Path, db_path: Path, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
    """Set up the recursive watch for one root. Blocking — see start_watcher()."""
    started = time.monotonic()
    slow = threading.Timer(
        _WATCH_SLOW_WARNING,
        log.warning,
        args=(
            "Still setting up file watches for %s after %ds — the disk may be slow or busy; "
            "the API is already serving and this root will be watched once setup finishes",
            root,
            _WATCH_SLOW_WARNING,
        ),
    )
    slow.daemon = True
    slow.start()
    try:
        observer = Observer()
        observer.schedule(_PortalEventHandler(db_path, loop, queue), str(root), recursive=True)
        observer.start()
    except Exception as exc:
        log.error("Could not watch %s for changes: %s", root, exc)
        return
    finally:
        slow.cancel()
    log.info("Watching %s for changes (setup took %.1fs)", root, time.monotonic() - started)


async def start_watcher(roots: list[Path], db_path: Path) -> None:
    """Start watching *roots* without blocking startup.

    watchdog's inotify backend adds a recursive watch by walking the whole
    tree inside Observer.start(), in the calling thread. On a large library
    or a saturated/sleeping disk that walk can take minutes or block in the
    kernel indefinitely, which used to stall startup before the API servers
    were up. Each root now gets its own observer, set up on its own daemon
    thread, so one slow disk delays only its own root's watching. Daemon
    threads rather than asyncio.to_thread(): a thread stuck in uninterruptible
    disk I/O can't be cancelled, and the default executor would hold up
    interpreter shutdown waiting for it.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    asyncio.create_task(_process_events(queue, db_path, roots))

    for root in roots:
        threading.Thread(
            target=_watch_root,
            args=(root, db_path, loop, queue),
            name=f"portal-watch:{root.name}",
            daemon=True,
        ).start()
    log.info("Setting up file watches for %d roots in the background", len(roots))
