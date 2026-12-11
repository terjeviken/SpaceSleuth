# SpaceSleuth

Track down what is eating your disk space. A desktop app (Python + tkinter, no extra
packages) for drilling into disk usage folder by folder, with live background scans.

> **AI-assisted project:** this code was written with the help of Claude (Anthropic)
> via Claude Code, and reviewed and tested by a human.

## Run

```powershell
python spacesleuth.py
```

or double-click `run.bat`.

## How it works

- All drives are listed at the top, with used/free space.
- Every folder, drive roots included, has a checkbox. Checking it starts a recursive
  background scan of that folder. You can check several at once (up to 4 run in parallel).
- **Orange** values = scan still running (partial totals that grow live).
  Normal color = done. Grey = cancelled (partial). Unchecking cancels a running scan.
- The checkbox shows the status of the folder and everything below it: **orange** while
  any scan below it is still running, **blue** when all of it is done, **grey** when
  part of it was left unfinished.
- Expanding a folder lists its subfolders **and its files** with file sizes.
  Subfolders of a scanned folder get their sizes from the same scan.
- Click **Size** heading (or "Sort: name / size") to sort by size; **Name** heading sorts by name.
- Hidden items are dimmed; system items are ghosted (dimmer, italic). The attributes
  come from the directory listing itself, so this costs no extra disk access.
- Right-click:
  - **Open in Explorer**
  - **Rescan**: scans the folder fresh from disk, reloads its rows, and corrects the
    totals of the scanned folders above it by the difference.
  - **Delete**: files are deleted straight away; folders ask for confirmation first.
    Deletion is permanent (not to the Recycle Bin) and runs with your own rights only.
    Anything Windows refuses (system files, files in use, no permission) is reported
    and left alone. The app never asks for administrator rights; use Explorer for that.

## Build an executable

Commit first, then double-click `build.bat` (or run it from a terminal). It:

1. warns and asks if there are uncommitted changes (the exe should match a commit),
2. runs the tests and stops if any fail,
3. builds a single-file `SpaceSleuth.exe` with PyInstaller in a private `.venv-build`
   (nothing is installed into your normal Python),
4. saves it as `releases\SpaceSleuth-<commit date>-<hash>.exe`, plus
   `releases\SpaceSleuth.exe` as the latest build.

The commit is shown in the window title, so you can tell which build is running.
`build\`, `releases\` and `.venv-build\` are not committed.

## Tests

```powershell
python -m unittest discover -s tests -v
```

Sizes are logical file sizes. Symlinks and junctions are not followed, so nothing
is counted twice.

## Files

- `scanner.py` – background scanner + shared size cache
- `spacesleuth.py` – GUI

## Requirements

Python 3.8+ (tkinter is included in the standard Windows installer). Built and tested on Windows.

## AI assistance

This project was developed with AI assistance (Claude Opus 5.5 via Claude Code).
The design, code and documentation were produced in collaboration with the AI;
the maintainer reviewed and tested the result.

## License

MIT, see [LICENSE](LICENSE).
