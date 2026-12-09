"""SpaceSleuth - track down what is eating your disk space, folder by folder.

* All drives are listed at the top level.
* Every folder (drive roots included) has a checkbox. Checking it starts a
  recursive background scan of that folder's size.
* While a scan is running the folder's (partial) values are shown in orange.
  Finished values are shown in the normal text color.
* Expanding a folder lists its subfolders and its files (with file sizes).

Run:  python spacesleuth.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk

from scanner import CANCELLED, DONE, SCANNING, Scanner, human, list_drives, norm

REFRESH_MS = 250
DUMMY = "__dummy__"

# Dark palette
BG = "#1e1e1e"
BG_ALT = "#252526"
FG = "#d4d4d4"
FG_DIM = "#8a8f98"
SELECT = "#264f78"
COLOR_SCANNING = "#f0a030"
COLOR_DONE = "#d4d4d4"
COLOR_CANCELLED = "#7a7a7a"
COLOR_ERROR = "#e06c75"
COLOR_FILE = "#9cb4cc"
COLOR_DRIVE = "#7ec699"


def make_checkbox_images(root: tk.Tk) -> tuple[tk.PhotoImage, tk.PhotoImage]:
    """Draw 16x16 unchecked / checked checkbox images."""
    size = 16

    def base() -> tk.PhotoImage:
        img = tk.PhotoImage(master=root, width=size, height=size)
        img.put(BG, to=(0, 0, size, size))
        img.put("#c0c0c0", to=(2, 2, 14, 3))
        img.put("#c0c0c0", to=(2, 13, 14, 14))
        img.put("#c0c0c0", to=(2, 2, 3, 14))
        img.put("#c0c0c0", to=(13, 2, 14, 14))
        return img

    unchecked = base()
    checked = base()
    checked.put("#3794ff", to=(3, 3, 13, 13))
    # check mark
    for x, y in [(5, 8), (6, 9), (7, 10), (8, 9), (9, 8), (10, 7), (11, 6),
                 (5, 7), (6, 8), (7, 9), (8, 8), (9, 7), (10, 6), (11, 5)]:
        checked.put("#ffffff", to=(x, y, x + 1, y + 1))
    return unchecked, checked


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.scanner = Scanner(max_workers=4)
        self.path_of: dict[str, str] = {}       # tree item -> path
        self.folder_items: set[str] = set()      # items that are folders
        self.file_size: dict[str, int] = {}      # file item -> bytes
        self.checked: set[str] = set()           # normalized checked paths
        self.last_render: dict[str, tuple] = {}  # item -> (values, tags)
        self.sort_by_size = False

        root.title("SpaceSleuth")
        root.geometry("1100x700")
        root.configure(bg=BG)
        self._style()

        self.img_off, self.img_on = make_checkbox_images(root)
        self._build_ui()
        self._load_drives()
        self.root.after(REFRESH_MS, self._refresh)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------ UI setup
    def _style(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background=BG, foreground=FG, fieldbackground=BG)
        style.configure("Treeview", background=BG, foreground=FG,
                        fieldbackground=BG, rowheight=22, borderwidth=0)
        style.map("Treeview", background=[("selected", SELECT)],
                  foreground=[("selected", "#ffffff")])
        style.configure("Treeview.Heading", background=BG_ALT, foreground=FG,
                        relief="flat")
        style.map("Treeview.Heading", background=[("active", "#333333")])
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("Dim.TLabel", background=BG, foreground=FG_DIM)
        style.configure("TButton", background=BG_ALT, foreground=FG)
        style.map("TButton", background=[("active", "#333333")])
        style.configure("Vertical.TScrollbar", background=BG_ALT,
                        troughcolor=BG, arrowcolor=FG)

    def _build_ui(self) -> None:
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Button(top, text="Refresh drives", command=self._load_drives).pack(side="left")
        ttk.Button(top, text="Sort: name / size",
                   command=self._toggle_sort).pack(side="left", padx=6)
        legend = ttk.Frame(top)
        legend.pack(side="right")
        for text, color in [("● scanning (partial)", COLOR_SCANNING),
                            ("● done", COLOR_DONE),
                            ("● cancelled", COLOR_CANCELLED),
                            ("● file", COLOR_FILE)]:
            tk.Label(legend, text=text, fg=color, bg=BG).pack(side="left", padx=6)

        frame = ttk.Frame(self.root)
        frame.pack(fill="both", expand=True, padx=8)
        cols = ("size", "pct", "files", "folders", "status")
        self.tree = ttk.Treeview(frame, columns=cols, selectmode="browse")
        self.tree.heading("#0", text="Name", command=lambda: self._set_sort(False))
        self.tree.heading("size", text="Size", command=lambda: self._set_sort(True))
        self.tree.heading("pct", text="% of parent")
        self.tree.heading("files", text="Files")
        self.tree.heading("folders", text="Folders")
        self.tree.heading("status", text="Status")
        self.tree.column("#0", width=480, stretch=True)
        self.tree.column("size", width=110, anchor="e", stretch=False)
        self.tree.column("pct", width=90, anchor="e", stretch=False)
        self.tree.column("files", width=100, anchor="e", stretch=False)
        self.tree.column("folders", width=90, anchor="e", stretch=False)
        self.tree.column("status", width=160, anchor="w", stretch=False)

        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        self.tree.tag_configure(SCANNING, foreground=COLOR_SCANNING)
        self.tree.tag_configure(DONE, foreground=COLOR_DONE)
        self.tree.tag_configure(CANCELLED, foreground=COLOR_CANCELLED)
        self.tree.tag_configure("error", foreground=COLOR_ERROR)
        self.tree.tag_configure("file", foreground=COLOR_FILE)
        self.tree.tag_configure("drive", foreground=COLOR_DRIVE)
        self.tree.tag_configure("idle", foreground=FG)

        self.tree.bind("<<TreeviewOpen>>", self._on_open)
        self.tree.bind("<Button-1>", self._on_click, add=True)
        self.tree.bind("<space>", self._on_space)
        self.tree.bind("<Button-3>", self._on_right_click)

        self.menu = tk.Menu(self.root, tearoff=0, bg=BG_ALT, fg=FG,
                            activebackground=SELECT, activeforeground="#ffffff")
        self.menu.add_command(label="Open in Explorer", command=self._open_explorer)
        self.menu.add_command(label="Rescan", command=self._rescan_selected)

        self.status = ttk.Label(self.root, style="Dim.TLabel", anchor="w")
        self.status.pack(fill="x", padx=8, pady=4)

    # ------------------------------------------------------------ tree data
    def _load_drives(self) -> None:
        existing = {self.path_of.get(i) for i in self.tree.get_children("")}
        for drive in list_drives():
            if drive in existing:
                continue
            try:
                total, used, free = shutil.disk_usage(drive)
                label = f"{drive}   ({human(used)} used of {human(total)}, {human(free)} free)"
            except OSError:
                label = f"{drive}   (not ready)"
            iid = self.tree.insert("", "end", text=" " + label, image=self.img_off,
                                   tags=("drive",))
            self._register_folder(iid, drive)

    def _register_folder(self, iid: str, path: str) -> None:
        self.path_of[iid] = path
        self.folder_items.add(iid)
        self.tree.insert(iid, "end", iid=f"{iid}{DUMMY}", text="…")

    def _on_open(self, _event=None) -> None:
        iid = self.tree.focus()
        dummy = f"{iid}{DUMMY}"
        if not self.tree.exists(dummy):
            return
        self.tree.delete(dummy)
        self._populate(iid)

    def _populate(self, iid: str) -> None:
        path = self.path_of[iid]
        dirs: list[tuple[str, str]] = []
        files: list[tuple[str, str, int]] = []
        try:
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            dirs.append((entry.name, entry.path))
                        else:
                            size = entry.stat(follow_symlinks=False).st_size
                            files.append((entry.name, entry.path, size))
                    except OSError:
                        pass
        except OSError as exc:
            self.tree.insert(iid, "end", text=f" ⚠ {exc.strerror or exc}",
                             tags=("error",))
            return

        parent_checked = self._effectively_checked(path)
        for name, full in sorted(dirs, key=lambda d: d[0].lower()):
            img = self.img_on if parent_checked else self.img_off
            child = self.tree.insert(iid, "end", text=" " + name, image=img,
                                     tags=("idle",))
            self._register_folder(child, full)
        for name, full, size in sorted(files, key=lambda f: f[0].lower()):
            child = self.tree.insert(iid, "end", text="    " + name,
                                     values=(human(size), "", "", "", "file"),
                                     tags=("file",))
            self.path_of[child] = full
            self.file_size[child] = size
        if self.sort_by_size:
            self._sort_children(iid)
        self._render_children(iid)

    # ------------------------------------------------------------ checking
    def _effectively_checked(self, path: str) -> bool:
        """A folder counts as checked if it or any ancestor is checked."""
        key = norm(path)
        for c in self.checked:
            if key == c or key.startswith(c.rstrip("\\/") + os.sep):
                return True
        return False

    def _on_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid or iid not in self.folder_items:
            return
        if self.tree.identify_element(event.x, event.y) == "image":
            self._toggle(iid)
            return "break"

    def _on_space(self, _event=None):
        iid = self.tree.focus()
        if iid in self.folder_items:
            self._toggle(iid)
            return "break"

    def _toggle(self, iid: str) -> None:
        path = self.path_of[iid]
        key = norm(path)
        if key in self.checked:
            self.checked.discard(key)
            self.scanner.cancel(key)
        else:
            self.checked.add(key)
            self.scanner.start(key)
        self._update_check_images()

    def _update_check_images(self) -> None:
        for iid in self.folder_items:
            if self.tree.exists(iid):
                on = self._effectively_checked(self.path_of[iid])
                self.tree.item(iid, image=self.img_on if on else self.img_off)

    # ------------------------------------------------------------ rendering
    def _row_for_folder(self, iid: str) -> tuple[tuple, tuple]:
        path = self.path_of[iid]
        st = self.scanner.get(path)
        base_tag = "drive" if self.tree.parent(iid) == "" else "idle"
        if st is None:
            return ("", "", "", "", ""), (base_tag,)
        pct = self._pct(iid, st.size)
        if st.state == SCANNING:
            status = "scanning…"
        elif st.state == CANCELLED:
            status = "cancelled (partial)"
        else:
            status = "done"
        if st.errors:
            status += f"  ({st.errors} unreadable)"
        values = (human(st.size), pct, f"{st.files:,}", f"{st.folders:,}", status)
        return values, (st.state,)

    def _pct(self, iid: str, size: int) -> str:
        parent = self.tree.parent(iid)
        if not parent:
            return ""
        pst = self.scanner.get(self.path_of[parent])
        if not pst or pst.size <= 0:
            return ""
        return f"{100.0 * size / pst.size:5.1f} %"

    def _render(self, iid: str) -> None:
        if iid in self.folder_items:
            values, tags = self._row_for_folder(iid)
        elif iid in self.file_size:
            size = self.file_size[iid]
            values = (human(size), self._pct(iid, size), "", "", "file")
            tags = ("file",)
        else:
            return
        if self.last_render.get(iid) != (values, tags):
            self.last_render[iid] = (values, tags)
            self.tree.item(iid, values=values, tags=tags)

    def _render_children(self, iid: str) -> None:
        for child in self.tree.get_children(iid):
            self._render(child)

    def _refresh(self) -> None:
        try:
            self._render_children("")
            stack = list(self.tree.get_children(""))
            while stack:
                iid = stack.pop()
                if self.tree.item(iid, "open"):
                    for child in self.tree.get_children(iid):
                        self._render(child)
                        if child in self.folder_items:
                            stack.append(child)
            active = self.scanner.active_jobs()
            self.status.configure(
                text=(f"{active} scan(s) running" if active else "Idle")
                + "   ·   Click a checkbox (or press Space) to measure a folder. "
                  "Right-click for Explorer / Rescan.")
        finally:
            self.root.after(REFRESH_MS, self._refresh)

    # ------------------------------------------------------------ sorting
    def _toggle_sort(self) -> None:
        self._set_sort(not self.sort_by_size)

    def _set_sort(self, by_size: bool) -> None:
        self.sort_by_size = by_size
        stack = [""]
        while stack:
            iid = stack.pop()
            self._sort_children(iid)
            for child in self.tree.get_children(iid):
                if child in self.folder_items and self.tree.item(child, "open"):
                    stack.append(child)

    def _size_of(self, iid: str) -> int:
        if iid in self.file_size:
            return self.file_size[iid]
        st = self.scanner.get(self.path_of.get(iid, ""))
        return st.size if st else -1

    def _sort_children(self, iid: str) -> None:
        children = list(self.tree.get_children(iid))
        if self.sort_by_size:
            children.sort(key=lambda c: -self._size_of(c))
        else:
            children.sort(key=lambda c: (c not in self.folder_items,
                                         self.tree.item(c, "text").strip().lower()))
        for index, child in enumerate(children):
            self.tree.move(child, iid, index)

    # ------------------------------------------------------------ menu
    def _on_right_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if iid:
            self.tree.selection_set(iid)
            self.tree.focus(iid)
            self.menu.tk_popup(event.x_root, event.y_root)

    def _open_explorer(self) -> None:
        iid = self.tree.focus()
        path = self.path_of.get(iid)
        if not path:
            return
        if iid in self.folder_items:
            subprocess.Popen(["explorer", path])
        else:
            subprocess.Popen(["explorer", "/select,", path])

    def _rescan_selected(self) -> None:
        iid = self.tree.focus()
        if iid in self.folder_items:
            path = self.path_of[iid]
            self.checked.add(norm(path))
            self.scanner.rescan(path)
            self._update_check_images()

    def _on_close(self) -> None:
        self.scanner.shutdown()
        self.root.destroy()


def main() -> None:
    threading.stack_size(64 * 1024 * 1024)  # deep folder trees
    sys.setrecursionlimit(20000)
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
