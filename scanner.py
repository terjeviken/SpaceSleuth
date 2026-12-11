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
    pending: int = 0       # rescans running somewhere below this folder

    @property
    def busy(self) -> bool:
        return self.state == SCANNING or self.pending > 0


@dataclass
class ScanJob:
    root: str
    cancel: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)


def is_within(path: str, root: str) -> bool:
    """True if normalized `path` equals `root` or lies below it."""
    return path == root or path.startswith(root.rstrip("\\/") + os.sep)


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

    def rescan(self, path: str) -> str:
        """Scan `path` again from disk and correct every cached ancestor.

        The old totals of `path` are subtracted from its cached parent
        folders, and the fresh scan adds its results to them as it goes, so
        parents end up with the right values without being rescanned.
        Returns the folder actually being rescanned (an enclosing folder if
        its scan was still running, since that scan is restarted instead).
        """
        key = norm(path)
        with self._lock:
            # A running scan of an enclosing folder would count this subtree
            # again, so restart that scan instead.
            for root in sorted(self.jobs, key=len):
                if not self.jobs[root].finished.is_set() and is_within(key, root):
                    key = root
                    break
            previous = [j for r, j in self.jobs.items()
                        if not j.finished.is_set() and is_within(r, key)]
            for j in previous:
                j.cancel.set()
            job = ScanJob(root=key)
            self.jobs[key] = job
        if previous:
            # Wait off the pool so queued, cancelled jobs can still run and end.
            threading.Thread(target=self._submit_after, args=(previous, job),
                             daemon=True).start()
        else:
            self._submit_rescan(job)
        return key

    def forget_file(self, path: str, size: int) -> None:
        """A file was deleted: subtract it from every cached ancestor folder."""
        key = norm(path)
        with self._lock:
            covered = any(not j.finished.is_set() and is_within(key, r)
                          for r, j in self.jobs.items())
            if not covered:
                for anc in self._cached_ancestors(key):
                    anc.size -= size
                    anc.files -= 1
                return
        # A running scan may or may not have counted the file yet: rescan.
        self.rescan(os.path.dirname(key))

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

    def _submit_after(self, previous: list[ScanJob], job: ScanJob) -> None:
        for j in previous:
            j.finished.wait()
        self._submit_rescan(job)

    def _submit_rescan(self, job: ScanJob) -> None:
        try:
            self._pool.submit(self._run_rescan, job)
        except RuntimeError:  # pool shut down
            job.finished.set()

    def _cached_ancestors(self, key: str) -> list[DirStats]:
        result = []
        cur = key
        while True:
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            st = self.cache.get(parent)
            if st is not None:
                result.append(st)
            cur = parent
        return result

    def _take_subtree(self, key: str) -> DirStats | None:
        """Remove cached entries at/below `key`; return what they contributed
        to the ancestors (None if nothing was cached). Caller holds the lock."""
        keys = [k for k in self.cache if is_within(k, key)]
        if not keys:
            return None
        if key in self.cache:
            tops = [key]
        else:
            # Only the topmost cached entries were rolled up into ancestors.
            tops, last = [], None
            for k in sorted(keys, key=lambda k: k.replace(os.sep, "\0")):
                if last is None or not is_within(k, last):
                    tops.append(k)
                    last = k
        total = DirStats()
        for k in tops:
            st = self.cache[k]
            total.size += st.size
            total.files += st.files
            total.folders += st.folders
            total.errors += st.errors
        for k in keys:
            del self.cache[k]
        return total

    def _run_rescan(self, job: ScanJob) -> None:
        key = job.root
        try:
            with self._lock:
                old = self._take_subtree(key)
                ancestors = self._cached_ancestors(key)
                gone = not os.path.isdir(key)
                for anc in ancestors:
                    if old is not None:
                        anc.size -= old.size
                        anc.files -= old.files
                        anc.folders -= old.folders
                        anc.errors -= old.errors
                        if gone:
                            anc.folders -= 1   # the folder itself is gone
                    if not gone:
                        anc.pending += 1
                if gone:
                    return
                root_stats = DirStats(state=SCANNING)
                self.cache[key] = root_stats
            try:
                self._scan_dir(key, list(ancestors), job.cancel, root_stats)
            finally:
                with self._lock:
                    for anc in ancestors:
                        anc.pending -= 1
        finally:
            job.finished.set()

    def _add(self, stack: list[DirStats], size: int = 0, files: int = 0,
             folders: int = 0, errors: int = 0) -> None:
        with self._lock:
            for anc in stack:
                anc.size += size
                anc.files += files
                anc.folders += folders
                anc.errors += errors

    def _scan_dir(self, path: str, stack: list[DirStats],
                  cancel: threading.Event,
                  stats: DirStats | None = None) -> None:
        cached = self.cache.get(path)
        if stats is None and cached is not None and cached.state == DONE:
            # Already fully known (e.g. scanned earlier): just roll it up.
            self._add(stack, cached.size, cached.files, cached.folders,
                      cached.errors)
            return

        if stats is None:
            stats = DirStats(state=SCANNING)
            with self._lock:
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
            self._add(stack, errors=1)

        self._add(stack, own_size, own_files, len(subdirs))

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
