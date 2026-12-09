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
- Expanding a folder lists its subfolders **and its files** with file sizes.
  Subfolders of a scanned folder get their sizes from the same scan.
- Click **Size** heading (or "Sort: name / size") to sort by size; **Name** heading sorts by name.
- Right-click: Open in Explorer / Rescan.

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
