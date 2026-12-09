"""Background folder-size scanner for SpaceSleuth.

Each checked folder gets its own scan job running in a worker thread.
Results are written into a shared cache (path -> DirStats) that the GUI
polls periodically. While a directory is being scanned its totals grow
incrementally, so the GUI can show partial values with a "scanning" color.
"""

from __future__ import annotations

import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

# Directory states
SCANNING = "scanning"
DONE = "done"
CANCELLED = "cancelled"

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def norm(path: str) -> str:
    """Normalized cache key for a path."""
    return os.path.normcase(os.path.abspath(path))


@dataclass
class DirStats:
    size: int = 0          # bytes in all files below this folder (so far)
    files: int = 0         # number of files below this folder (so far)
    folders: int = 0       # number of subfolders below this folder (so far)
    errors: int = 0        # folders that could not be read
    state: str = SCANNING


@dataclass
class ScanJob:
    root: str
    cancel: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)


def _is_link_or_junction(entry: os.DirEntry) -> bool:
    """True for symlinks and Windows junctions/reparse points (never followed)."""
    try:
        if entry.is_symlink():
            return True
        st = entry.stat(follow_symlinks=False)
        return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)
    except OSError:
        return True


class Scanner:
    def __init__(self, max_workers: int = 4) -> None:
        self.cache: dict[str, DirStats] = {}
        self.jobs: dict[str, ScanJob] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=max_workers,
                                        thread_name_prefix="scan")

    # ------------------------------------------------------------------ API
    def get(self, path: str) -> DirStats | None:
        return self.cache.get(norm(path))

    def start(self, path: str) -> bool:
        """Start scanning `path` unless it is already done or in progress."""
        key = norm(path)
        with self._lock:
            existing = self.cache.get(key)
            if existing and existing.state in (DONE, SCANNING):
                return False
            job = ScanJob(root=key)
            self.jobs[key] = job
            # Mark as scanning immediately so the GUI colors it right away.
            self.cache[key] = DirStats(state=SCANNING)
        self._pool.submit(self._run, job)
        return True

    def cancel(self, path: str) -> None:
        job = self.jobs.get(norm(path))
        if job and not job.finished.is_set():
            job.cancel.set()

    def rescan(self, path: str) -> None:
        """Forget cached results at and below `path`, then scan again."""
        key = norm(path)
        self.cancel(key)
        prefix = key.rstrip("\\/") + os.sep
        with self._lock:
            for k in [k for k in self.cache if k == key or k.startswith(prefix)]:
                del self.cache[k]
        self.start(key)

    def active_jobs(self) -> int:
        return sum(1 for j in self.jobs.values() if not j.finished.is_set())

    def shutdown(self) -> None:
        for job in self.jobs.values():
            job.cancel.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------ internals
    def _run(self, job: ScanJob) -> None:
        try:
            root_stats = self.cache.get(job.root) or DirStats()
            self._scan_dir(job.root, [], job.cancel, root_stats)
        finally:
            job.finished.set()

    def _scan_dir(self, path: str, stack: list[DirStats],
                  cancel: threading.Event,
                  stats: DirStats | None = None) -> None:
        cached = self.cache.get(path)
        if stats is None and cached is not None and cached.state == DONE:
            # Already fully known (e.g. scanned earlier): just roll it up.
            for anc in stack:
                anc.size += cached.size
                anc.files += cached.files
                anc.folders += cached.folders
                anc.errors += cached.errors
            return

        if stats is None:
            stats = DirStats(state=SCANNING)
            self.cache[path] = stats
        stack.append(stats)

        subdirs: list[str] = []
        own_size = 0
        own_files = 0
        try:
            with os.scandir(path) as it:
                for entry in it:
                    if cancel.is_set():
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not _is_link_or_junction(entry):
                                subdirs.append(norm(entry.path))
                        else:
                            own_size += entry.stat(follow_symlinks=False).st_size
                            own_files += 1
                    except OSError:
                        pass
        except OSError:
            for anc in stack:
                anc.errors += 1

        for anc in stack:
            anc.size += own_size
            anc.files += own_files
            anc.folders += len(subdirs)

        for sub in subdirs:
            if cancel.is_set():
                break
            self._scan_dir(sub, stack, cancel)

        stack.pop()
        stats.state = CANCELLED if cancel.is_set() else DONE


def list_drives() -> list[str]:
    """Drive roots such as 'C:\\'."""
    if hasattr(os, "listdrives"):
        try:
            return list(os.listdrives())
        except OSError:
            pass
    import string
    return [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]


def human(n: int | None) -> str:
    if n is None:
        return ""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:,.0f} {unit}" if unit == "B" else f"{size:,.1f} {unit}"
        size /= 1024
    return f"{n} B"
