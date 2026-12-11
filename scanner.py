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
    reuse: bool = False    # keep complete subfolders instead of re-reading them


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
    """Scans folders in background jobs.

    Every job works the same way: it removes the cached results at and below
    its folder, subtracts them from the cached ancestor folders, and adds the
    fresh results to those ancestors as it scans. Jobs never overlap: a job
    for a folder first cancels (and waits for) any job inside that folder,
    and a folder inside a running job is left to that job.
    """

    def __init__(self, max_workers: int = 4) -> None:
        self.cache: dict[str, DirStats] = {}
        self.jobs: dict[str, ScanJob] = {}
        # Roots of jobs that ended cancelled -> their root stats. A folder is
        # partial while any such root below it still has those stats cached.
        self.partial: dict[str, DirStats] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=max_workers,
                                        thread_name_prefix="scan")

    # ------------------------------------------------------------------ API
    def get(self, path: str) -> DirStats | None:
        return self.cache.get(norm(path))

    def state(self, path: str) -> str | None:
        """Status of a folder including everything below it.

        SCANNING while any scan at or below it is still running, CANCELLED
        (partial) while anything below it was left unfinished, else DONE.
        None if the folder has no results.
        """
        key = norm(path)
        with self._lock:
            st = self.cache.get(key)
            if st is None:
                job = self.jobs.get(key)   # started, waiting for inner scans
                return SCANNING if job and not job.finished.is_set() else None
            if st.state == SCANNING or self._active_within(key):
                return SCANNING
            if st.state == CANCELLED or self._partial_within(key):
                return CANCELLED
            return DONE

    def covered(self, path: str) -> bool:
        """True if a running scan (at `path` or above it) will reach it."""
        with self._lock:
            return self._active_covering(norm(path))

    def start(self, path: str) -> bool:
        """Scan `path` unless it is complete or a running scan covers it."""
        key = norm(path)
        with self._lock:
            st = self.cache.get(key)
            if st is not None and st.state == DONE and not self._partial_within(key):
                return False
            if self._active_covering(key):
                return False
            job, previous = self._register(key, reuse=True)
        self._launch(job, previous)
        return True

    def cancel(self, path: str) -> None:
        job = self.jobs.get(norm(path))
        if job and not job.finished.is_set():
            job.cancel.set()

    def rescan(self, path: str) -> str:
        """Scan `path` again from disk and correct every cached ancestor.

        Returns the folder actually being rescanned: an enclosing folder if
        its scan was still running, since that scan is restarted instead.
        """
        key = norm(path)
        with self._lock:
            for root in sorted(self.jobs, key=len):
                if not self.jobs[root].finished.is_set() and is_within(key, root):
                    key = root
                    break
            job, previous = self._register(key)
        self._launch(job, previous)
        return key

    def forget_file(self, path: str, size: int) -> None:
        """A file was deleted: subtract it from every cached ancestor folder."""
        key = norm(path)
        with self._lock:
            if not self._active_covering(key):
                for anc in self._cached_ancestors(key):
                    anc.size -= size
                    anc.files -= 1
                return
        # A running scan may or may not have counted the file yet: rescan.
        self.rescan(os.path.dirname(key))

    def active_jobs(self) -> int:
        with self._lock:
            return sum(1 for j in self.jobs.values() if not j.finished.is_set())

    def shutdown(self) -> None:
        with self._lock:
            jobs = list(self.jobs.values())
        for job in jobs:
            job.cancel.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------ internals
    # Methods named _..._within / _covering / _register expect the lock held.
    def _active_within(self, key: str) -> bool:
        return any(not j.finished.is_set() and is_within(r, key)
                   for r, j in self.jobs.items())

    def _active_covering(self, key: str) -> bool:
        return any(not j.finished.is_set() and is_within(key, r)
                   for r, j in self.jobs.items())

    def _partial_within(self, key: str) -> bool:
        return any(is_within(r, key) and self.cache.get(r) is st
                   for r, st in self.partial.items())

    def _register(self, key: str, reuse: bool = False) -> tuple[ScanJob, list[ScanJob]]:
        """New job for `key`; cancels the running jobs inside it."""
        for r in [r for r, j in self.jobs.items() if j.finished.is_set()]:
            del self.jobs[r]
        previous = [j for r, j in self.jobs.items() if is_within(r, key)]
        for j in previous:
            j.cancel.set()
        job = ScanJob(root=key, reuse=reuse)
        self.jobs[key] = job
        return job, previous

    def _launch(self, job: ScanJob, previous: list[ScanJob]) -> None:
        if previous:
            # Wait off the pool so queued, cancelled jobs can still run and end.
            threading.Thread(target=self._submit_after, args=(previous, job),
                             daemon=True).start()
        else:
            self._submit(job)

    def _submit_after(self, previous: list[ScanJob], job: ScanJob) -> None:
        for j in previous:
            j.finished.wait()
        self._submit(job)

    def _submit(self, job: ScanJob) -> None:
        try:
            self._pool.submit(self._run, job)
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

    def _take_subtree(self, key: str, reuse: bool = False
                      ) -> tuple[DirStats | None, list[str]]:
        """Remove cached entries at/below `key`. Caller holds the lock.

        Returns what they contributed to the ancestors (None if nothing was
        cached) and, with `reuse`, the complete subfolders (done, nothing
        partial below them) that stay cached so the scan can roll up their
        totals instead of re-reading them.
        """
        # Sorted so every folder is directly followed by its descendants.
        keys = sorted((k for k in self.cache if is_within(k, key)),
                      key=lambda k: k.replace(os.sep, "\0"))
        total = DirStats() if keys else None
        keep: list[str] = []
        top = None
        for k in keys:
            st = self.cache[k]
            if top is None or not is_within(k, top):
                top = k  # topmost entry: what was rolled up into ancestors
                total.size += st.size
                total.files += st.files
                total.folders += st.folders
                total.errors += st.errors
            if keep and is_within(k, keep[-1]):
                continue  # inside a kept subfolder: stays
            if (reuse and k != key and st.state == DONE
                    and not self._partial_within(k)):
                keep.append(k)
                continue
            del self.cache[k]
        for r in [r for r in self.partial if is_within(r, key)]:
            del self.partial[r]
        return total, keep

    def _drop(self, key: str) -> None:
        """Forget cached entries at/below `key` (no totals adjusted)."""
        with self._lock:
            for k in [k for k in self.cache if is_within(k, key)]:
                del self.cache[k]

    def _run(self, job: ScanJob) -> None:
        key = job.root
        try:
            if job.cancel.is_set():
                return  # superseded before it started; nothing was touched
            with self._lock:
                old, kept = self._take_subtree(key, job.reuse)
                ancestors = self._cached_ancestors(key)
                gone = not os.path.isdir(key)
                if old is not None:
                    for anc in ancestors:
                        anc.size -= old.size
                        anc.files -= old.files
                        anc.folders -= old.folders
                        anc.errors -= old.errors
                        if gone:
                            anc.folders -= 1   # the folder itself is gone
                if gone:
                    return
                root_stats = DirStats(state=SCANNING)
                self.cache[key] = root_stats
            self._scan_dir(key, list(ancestors), job.cancel, root_stats)
            for k in kept:
                if not os.path.isdir(k):
                    self._drop(k)   # deleted since: was not rolled up
            if job.cancel.is_set():
                with self._lock:
                    if self.cache.get(key) is root_stats:
                        self.partial[key] = root_stats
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
        if stats is None:
            cached = self.cache.get(path)
            if cached is not None and cached.state == DONE:
                # Complete subfolder kept from an earlier scan: roll it up.
                self._add(stack, cached.size, cached.files, cached.folders,
                          cached.errors)
                return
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
