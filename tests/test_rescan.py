"""Tests for rescan, delete and attribute ghosting.

Run from the project folder:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import ctypes
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scanner as scanner_mod  # noqa: E402
from scanner import CANCELLED, DONE, SCANNING, Scanner, norm  # noqa: E402

TIMEOUT = 20.0


def write(path: str, size: int) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * size)


def disk_totals(path: str) -> tuple[int, int, int]:
    """(size, files, folders) below `path`, counted independently of the scanner."""
    size = files = folders = 0
    for _root, dirs, names in os.walk(path):
        folders += len(dirs)
        for n in names:
            size += os.path.getsize(os.path.join(_root, n))
            files += 1
    return size, files, folders


def build_tree(base: str) -> str:
    """base/top/ with a target folder (where changes happen) and a sibling.

    top/
      top.bin              10
      sibling/s.bin        20
      target/
        keep.bin          100
        doomed.bin        300   <- deleted later
        keepdir/k.bin    1000
        doomed_dir/       <- deleted later (500 bytes, 2 files, 1 subfolder)
          d1.bin          200
          inner/d2.bin    300
    """
    top = os.path.join(base, "top")
    write(os.path.join(top, "top.bin"), 10)
    write(os.path.join(top, "sibling", "s.bin"), 20)
    t = os.path.join(top, "target")
    write(os.path.join(t, "keep.bin"), 100)
    write(os.path.join(t, "doomed.bin"), 300)
    write(os.path.join(t, "keepdir", "k.bin"), 1000)
    write(os.path.join(t, "doomed_dir", "d1.bin"), 200)
    write(os.path.join(t, "doomed_dir", "inner", "d2.bin"), 300)
    return top


def change_tree(top: str) -> None:
    """Delete a file and a folder; add a file and a folder of other sizes."""
    t = os.path.join(top, "target")
    os.remove(os.path.join(t, "doomed.bin"))
    shutil.rmtree(os.path.join(t, "doomed_dir"))
    write(os.path.join(t, "fresh.bin"), 777)                         # != 300
    write(os.path.join(t, "fresh_dir", "f1.bin"), 4000)              # != 500 total,
    write(os.path.join(t, "fresh_dir", "a", "b", "f2.bin"), 1234)    # deeper tree


class Gate:
    """Stands in for os.scandir and holds the scan when it reaches `path`."""

    def __init__(self, path: str) -> None:
        self.path = norm(path)
        self.reached = threading.Event()
        self.release = threading.Event()
        self.real = os.scandir

    def __call__(self, p):
        if norm(p) == self.path:
            self.reached.set()
            self.release.wait(TIMEOUT)
        return self.real(p)


class ScannerRescanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="spacesleuth_test_")
        self.top = build_tree(self.base)
        self.target = os.path.join(self.top, "target")
        self.scanner = Scanner()

    def tearDown(self) -> None:
        self.scanner.shutdown()
        shutil.rmtree(self.base, ignore_errors=True)

    def wait(self) -> None:
        deadline = time.monotonic() + TIMEOUT
        time.sleep(0.05)
        while self.scanner.active_jobs():
            if time.monotonic() > deadline:
                self.fail("scan did not finish")
            time.sleep(0.02)

    def assertMatchesDisk(self, path: str) -> None:
        st = self.scanner.get(path)
        self.assertIsNotNone(st, path)
        self.assertEqual(st.state, DONE, path)
        self.assertEqual(self.scanner.state(path), DONE, path)
        self.assertEqual((st.size, st.files, st.folders), disk_totals(path), path)
        self.assertEqual(st.errors, 0, path)

    def test_initial_scan(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        st = self.scanner.get(self.top)
        # 10+20+100+300+1000+200+300 bytes, 7 files, 5 folders
        self.assertEqual((st.size, st.files, st.folders), (1930, 7, 5))
        self.assertMatchesDisk(self.target)

    def test_rescan_subfolder_updates_parent_with_delta(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        change_tree(self.top)

        self.scanner.rescan(self.target)
        self.wait()

        # target: 100 + 1000 + 777 + 4000 + 1234; files keep, k, fresh, f1, f2;
        # folders keepdir, fresh_dir, a, b
        st = self.scanner.get(self.target)
        self.assertEqual((st.size, st.files, st.folders), (7111, 5, 4))
        # top = target + top.bin + sibling, folders + sibling + target
        st = self.scanner.get(self.top)
        self.assertEqual((st.size, st.files, st.folders), (7141, 7, 6))
        self.assertMatchesDisk(self.target)
        self.assertMatchesDisk(self.top)
        self.assertMatchesDisk(os.path.join(self.top, "sibling"))  # untouched
        # Deleted folders are forgotten, new ones are known.
        self.assertIsNone(self.scanner.get(os.path.join(self.target, "doomed_dir")))
        self.assertIsNone(self.scanner.get(os.path.join(self.target, "doomed_dir", "inner")))
        self.assertMatchesDisk(os.path.join(self.target, "fresh_dir"))
        self.assertMatchesDisk(os.path.join(self.target, "fresh_dir", "a", "b"))

    def test_rescan_scanned_root(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        change_tree(self.top)
        self.scanner.rescan(self.top)
        self.wait()
        self.assertMatchesDisk(self.top)
        self.assertMatchesDisk(self.target)

    def test_rescan_deleted_folder_removes_it_from_parents(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        doomed = os.path.join(self.target, "doomed_dir")
        shutil.rmtree(doomed)
        self.scanner.rescan(doomed)
        self.wait()
        self.assertIsNone(self.scanner.get(doomed))
        self.assertMatchesDisk(self.target)
        self.assertMatchesDisk(self.top)

    def test_repeated_rescans_do_not_double_count(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        change_tree(self.top)
        for _ in range(3):
            self.scanner.rescan(self.target)
            self.scanner.rescan(self.top)
            self.scanner.rescan(os.path.join(self.target, "keepdir"))
        self.wait()
        self.assertMatchesDisk(self.top)
        self.assertMatchesDisk(self.target)

    def test_forget_file(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        path = os.path.join(self.target, "doomed.bin")
        os.remove(path)
        self.scanner.forget_file(path, 300)
        self.wait()
        self.assertMatchesDisk(self.target)
        self.assertMatchesDisk(self.top)


class StatusFollowsChildrenTest(unittest.TestCase):
    """A parent shows scanning / partial until everything below it is done."""

    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="spacesleuth_test_")
        self.top = build_tree(self.base)
        self.target = os.path.join(self.top, "target")
        self.sibling = os.path.join(self.top, "sibling")
        self.slow = os.path.join(self.target, "keepdir")
        self.scanner = Scanner()

    def tearDown(self) -> None:
        self.scanner.shutdown()
        shutil.rmtree(self.base, ignore_errors=True)

    def wait(self) -> None:
        ScannerRescanTest.wait(self)

    def states(self) -> tuple:
        return tuple(self.scanner.state(p) for p in (self.top, self.target, self.sibling))

    def held(self):
        gate = Gate(self.slow)
        return gate, mock.patch.object(scanner_mod.os, "scandir", gate)

    def test_parent_scanning_until_child_rescan_finishes(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        gate, patch = self.held()
        with patch:
            self.scanner.rescan(self.target)
            self.assertTrue(gate.reached.wait(TIMEOUT))
            self.assertEqual(self.states(), (SCANNING, SCANNING, DONE))
            gate.release.set()
            self.wait()
        self.assertEqual(self.states(), (DONE, DONE, DONE))
        self.assertEqual(disk_totals(self.top)[0], self.scanner.get(self.top).size)

    def test_cancelled_child_leaves_parent_partial_until_rescanned(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        gate, patch = self.held()
        with patch:
            self.scanner.rescan(self.target)
            self.assertTrue(gate.reached.wait(TIMEOUT))
            self.scanner.cancel(self.target)
            gate.release.set()
            self.wait()
        self.assertEqual(self.states(), (CANCELLED, CANCELLED, DONE))

        self.scanner.rescan(self.target)
        self.wait()
        self.assertEqual(self.states(), (DONE, DONE, DONE))
        st = self.scanner.get(self.top)
        self.assertEqual((st.size, st.files, st.folders), disk_totals(self.top))

    def test_checking_partial_parent_again_completes_it(self) -> None:
        self.scanner.start(self.top)
        self.wait()
        gate, patch = self.held()
        with patch:
            self.scanner.rescan(self.target)
            self.assertTrue(gate.reached.wait(TIMEOUT))
            self.scanner.cancel(self.target)
            gate.release.set()
            self.wait()
        self.assertTrue(self.scanner.start(self.top))   # partial: scans again
        self.wait()
        self.assertEqual(self.states(), (DONE, DONE, DONE))
        st = self.scanner.get(self.top)
        self.assertEqual((st.size, st.files, st.folders), disk_totals(self.top))

    def test_parent_started_while_child_scans_waits_for_it(self) -> None:
        gate, patch = self.held()
        with patch:
            self.scanner.start(self.target)          # child first
            self.assertTrue(gate.reached.wait(TIMEOUT))
            self.scanner.start(self.top)             # then the parent
            self.assertEqual(self.scanner.state(self.top), SCANNING)
            self.assertEqual(self.scanner.state(self.target), SCANNING)
            gate.release.set()
            self.wait()
        self.assertEqual(self.states(), (DONE, DONE, DONE))
        st = self.scanner.get(self.top)
        self.assertEqual((st.size, st.files, st.folders), disk_totals(self.top))

    def test_child_inside_running_scan_is_left_to_it(self) -> None:
        gate, patch = self.held()
        with patch:
            self.scanner.start(self.top)
            self.assertTrue(gate.reached.wait(TIMEOUT))
            self.assertFalse(self.scanner.start(self.target))
            self.assertEqual(self.scanner.state(self.top), SCANNING)
            gate.release.set()
            self.wait()
        self.assertEqual(self.states(), (DONE, DONE, DONE))
        self.assertEqual(self.scanner.active_jobs(), 0)


class ReuseCompleteSubfoldersTest(unittest.TestCase):
    """Checking a parent reuses subfolders that are already complete."""

    def setUp(self) -> None:
        self.base = tempfile.mkdtemp(prefix="spacesleuth_test_")
        self.top = build_tree(self.base)
        self.target = os.path.join(self.top, "target")
        self.scanner = Scanner()
        self.read: list[str] = []
        real = os.scandir

        def counting(p):
            self.read.append(norm(p))
            return real(p)
        self.patch = mock.patch.object(scanner_mod.os, "scandir", counting)
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.scanner.shutdown()
        shutil.rmtree(self.base, ignore_errors=True)

    def wait(self) -> None:
        ScannerRescanTest.wait(self)

    def read_inside(self, path: str) -> list[str]:
        key = norm(path)
        return [p for p in self.read if p == key or p.startswith(key + os.sep)]

    def assertTopMatchesDisk(self) -> None:
        st = self.scanner.get(self.top)
        self.assertEqual((st.size, st.files, st.folders), disk_totals(self.top))
        self.assertEqual(self.scanner.state(self.top), DONE)

    def test_parent_does_not_reread_complete_child(self) -> None:
        self.scanner.start(self.target)
        self.wait()
        self.read.clear()
        self.scanner.start(self.top)
        self.wait()
        self.assertEqual(self.read_inside(self.target), [])
        self.assertIn(norm(os.path.join(self.top, "sibling")), self.read)
        self.assertTopMatchesDisk()
        # The child's own results are still there and complete.
        self.assertEqual(self.scanner.state(self.target), DONE)
        self.assertIsNotNone(self.scanner.get(os.path.join(self.target, "keepdir")))

    def test_rescan_still_rereads_everything(self) -> None:
        self.scanner.start(self.target)
        self.wait()
        self.scanner.start(self.top)
        self.wait()
        change_tree(self.top)
        self.read.clear()
        self.scanner.rescan(self.top)
        self.wait()
        self.assertIn(norm(os.path.join(self.target, "keepdir")), self.read)
        self.assertTopMatchesDisk()

    def test_partial_child_is_read_again(self) -> None:
        gate = Gate(os.path.join(self.target, "keepdir"))
        with mock.patch.object(scanner_mod.os, "scandir", gate):
            self.scanner.start(self.target)
            self.assertTrue(gate.reached.wait(TIMEOUT))
            self.scanner.cancel(self.target)
            gate.release.set()
            self.wait()
        self.assertEqual(self.scanner.state(self.target), CANCELLED)
        self.read.clear()
        self.scanner.start(self.top)
        self.wait()
        self.assertIn(norm(os.path.join(self.target, "keepdir")), self.read)
        self.assertTopMatchesDisk()

    def test_complete_child_deleted_meanwhile_is_not_counted(self) -> None:
        doomed = os.path.join(self.target, "doomed_dir")
        self.scanner.start(doomed)
        self.wait()
        shutil.rmtree(doomed)
        self.scanner.start(self.top)
        self.wait()
        self.assertIsNone(self.scanner.get(doomed))
        self.assertTopMatchesDisk()


try:
    import tkinter as tk
    _root = tk.Tk()
    _root.destroy()
    HAVE_TK = True
except Exception:  # no display / no tkinter
    HAVE_TK = False


@unittest.skipUnless(HAVE_TK, "tkinter not usable")
class GuiTest(unittest.TestCase):
    """Drives the real App without its main loop."""

    def setUp(self) -> None:
        import spacesleuth
        self.mod = spacesleuth
        self.base = tempfile.mkdtemp(prefix="spacesleuth_test_")
        self.top = build_tree(self.base)
        self.target = os.path.join(self.top, "target")
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = spacesleuth.App(self.root)
        # Add our test folder as a top-level item instead of a real drive.
        self.top_iid = self.app.tree.insert("", "end", text=" top")
        self.app._register_folder(self.top_iid, self.top)

    def tearDown(self) -> None:
        self.app._on_close()   # cancels timers, stops scans, destroys root
        shutil.rmtree(self.base, ignore_errors=True)

    def pump(self, until) -> None:
        deadline = time.monotonic() + TIMEOUT
        while not until():
            if time.monotonic() > deadline:
                self.fail("timed out")
            self.root.update()
            time.sleep(0.02)
        self.root.update()

    def idle(self) -> bool:
        return not self.app.scanner.active_jobs() and not self.app.deleting

    def expand(self, iid: str) -> None:
        self.app.tree.focus(iid)
        self.app._on_open()
        self.app.tree.item(iid, open=True)

    def child(self, parent: str, name: str) -> str:
        for c in self.app.tree.get_children(parent):
            if self.app.tree.item(c, "text").strip() == name:
                return c
        self.fail(f"{name} not listed under {self.app.path_of.get(parent)}")

    def names(self, parent: str) -> set[str]:
        return {self.app.tree.item(c, "text").strip()
                for c in self.app.tree.get_children(parent)}

    def scan_and_expand(self) -> str:
        self.app._toggle(self.top_iid)
        self.pump(self.idle)
        self.expand(self.top_iid)
        target_iid = self.child(self.top_iid, "target")
        self.expand(target_iid)
        return target_iid

    def test_rescan_refreshes_tree_and_parent(self) -> None:
        target_iid = self.scan_and_expand()
        self.expand(self.child(target_iid, "keepdir"))
        self.assertIn("doomed.bin", self.names(target_iid))

        change_tree(self.top)
        self.app.tree.focus(target_iid)
        self.app._rescan_selected()
        self.pump(self.idle)

        names = self.names(target_iid)
        self.assertNotIn("doomed.bin", names)
        self.assertNotIn("doomed_dir", names)
        self.assertIn("fresh.bin", names)
        self.assertIn("fresh_dir", names)
        # Expanded subfolders stay expanded after the reload.
        self.assertTrue(self.app.tree.item(self.child(target_iid, "keepdir"), "open"))
        st = self.app.scanner.get(self.top)
        self.assertEqual((st.size, st.files, st.folders), disk_totals(self.top))

    def row(self, iid: str) -> tuple[str, str]:
        """(status text, checkbox status) for a folder row."""
        status = self.app.tree.item(iid, "values")[4]
        image = str(self.app.tree.item(iid, "image")[0])
        names = {str(img): key for key, img in self.app.img.items()}
        return status, names[image]

    def test_base_folder_shows_scanning_until_all_children_done(self) -> None:
        gate = Gate(os.path.join(self.target, "keepdir"))
        with mock.patch.object(scanner_mod.os, "scandir", gate):
            self.app._toggle(self.top_iid)
            self.assertTrue(gate.reached.wait(TIMEOUT))
            for _ in range(20):          # let the refresh timer run
                self.root.update()
                time.sleep(0.02)
            self.assertEqual(self.row(self.top_iid), ("scanning…", SCANNING))
            gate.release.set()
            self.pump(self.idle)
        self.pump(lambda: self.row(self.top_iid)[0] == "done")
        self.assertEqual(self.row(self.top_iid), ("done", DONE))

    def test_checkbox_grey_while_something_below_is_partial(self) -> None:
        target_iid = self.scan_and_expand()
        gate = Gate(os.path.join(self.target, "keepdir"))
        with mock.patch.object(scanner_mod.os, "scandir", gate):
            self.app.tree.focus(target_iid)
            self.app._rescan_selected()
            self.assertTrue(gate.reached.wait(TIMEOUT))
            self.app._toggle(target_iid)         # uncheck: cancels the rescan
            gate.release.set()
            self.pump(self.idle)
        self.pump(lambda: self.row(self.top_iid)[1] == CANCELLED)
        self.assertEqual(self.row(self.top_iid), ("cancelled (partial)", CANCELLED))

    def test_delete_file_no_prompt(self) -> None:
        target_iid = self.scan_and_expand()
        file_iid = self.child(target_iid, "doomed.bin")
        self.app.tree.focus(file_iid)
        with mock.patch.object(self.mod.messagebox, "askyesno") as ask:
            self.app._delete_selected()
            ask.assert_not_called()
        self.pump(self.idle)
        self.assertFalse(os.path.exists(os.path.join(self.target, "doomed.bin")))
        self.assertNotIn("doomed.bin", self.names(target_iid))
        for p in (self.target, self.top):
            st = self.app.scanner.get(p)
            self.assertEqual((st.size, st.files, st.folders), disk_totals(p))

    def test_delete_folder_asks_and_can_be_declined(self) -> None:
        target_iid = self.scan_and_expand()
        dir_iid = self.child(target_iid, "doomed_dir")
        self.app.tree.focus(dir_iid)
        with mock.patch.object(self.mod.messagebox, "askyesno",
                               return_value=False) as ask:
            self.app._delete_selected()
            ask.assert_called_once()
            self.assertEqual(ask.call_args.kwargs.get("icon"), "warning")
        self.assertTrue(os.path.isdir(os.path.join(self.target, "doomed_dir")))
        self.assertIn("doomed_dir", self.names(target_iid))

    def test_delete_folder_confirmed(self) -> None:
        target_iid = self.scan_and_expand()
        dir_iid = self.child(target_iid, "doomed_dir")
        self.app.tree.focus(dir_iid)
        with mock.patch.object(self.mod.messagebox, "askyesno", return_value=True), \
                mock.patch.object(self.mod.messagebox, "showwarning") as warn:
            self.app._delete_selected()
            self.pump(self.idle)
            warn.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.target, "doomed_dir")))
        self.assertNotIn("doomed_dir", self.names(target_iid))
        for p in (self.target, self.top):
            st = self.app.scanner.get(p)
            self.assertEqual((st.size, st.files, st.folders), disk_totals(p))

    def test_drive_roots_cannot_be_deleted(self) -> None:
        self.app.tree.focus(self.top_iid)   # top-level item, like a drive
        with mock.patch.object(self.mod.messagebox, "askyesno") as ask, \
                mock.patch.object(self.mod.os, "remove") as rm, \
                mock.patch.object(self.mod.shutil, "rmtree") as rmtree:
            self.app._delete_selected()
            ask.assert_not_called()
            rm.assert_not_called()
            rmtree.assert_not_called()
        self.assertTrue(os.path.isdir(self.top))

    @unittest.skipUnless(sys.platform == "win32", "Windows file attributes")
    def test_hidden_and_system_items_are_ghosted(self) -> None:
        set_attrs = ctypes.windll.kernel32.SetFileAttributesW
        hidden = os.path.join(self.target, "keep.bin")
        system = os.path.join(self.target, "keepdir")
        self.assertTrue(set_attrs(hidden, self.mod.FILE_ATTRIBUTE_HIDDEN))
        self.assertTrue(set_attrs(system, self.mod.FILE_ATTRIBUTE_SYSTEM))
        try:
            target_iid = self.scan_and_expand()
            tags = lambda name: self.app.tree.item(self.child(target_iid, name), "tags")
            self.assertTrue(all(t.endswith("_hid") for t in tags("keep.bin")))
            self.assertTrue(all(t.endswith("_sys") for t in tags("keepdir")))
            self.assertFalse(any(t.endswith(("_hid", "_sys")) for t in tags("doomed.bin")))
        finally:
            set_attrs(hidden, 0x80)   # FILE_ATTRIBUTE_NORMAL, so cleanup works
            set_attrs(system, 0x10)   # FILE_ATTRIBUTE_DIRECTORY


if __name__ == "__main__":
    unittest.main()
