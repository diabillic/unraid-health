"""Download folders: items left behind (failed or unimported downloads, finished torrents).

The data comes from the same SSH report as the User Scripts check (deploy/unraid/userscripts-report.php),
which lists the folders configured in downloads.conf on Unraid's flash drive. What happens to a stale
item (deleted, asked about, left alone) is decided in cleanup.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .findings import Finding
from .userscripts import _zone

PREFIX = "downloads:"


@dataclass
class Stale:
    root: str
    path: str  # relative to root, e.g. "tv/Some.Release"
    name: str  # last path component
    bytes: int
    files: int
    newest: float  # newest mtime inside the item
    days: float  # age of that mtime at report time


def size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def stale(report: dict, cfg: Any) -> list[Stale]:
    """Items unchanged for downloads_stale_days, minus DOWNLOADS_IGNORE matches."""
    if cfg.downloads_stale_days <= 0:
        return []
    now = float(report.get("now") or 0)
    ignore = [re.compile(p) for p in cfg.downloads_ignore]
    out = []
    for folder in report.get("downloads") or []:
        if folder.get("error"):
            continue
        root = str(folder.get("root") or "")
        for item in folder.get("items") or []:
            rel = str(item.get("path") or "")
            if not rel or any(rx.search(rel) for rx in ignore):
                continue
            newest = float(item.get("newest") or now)
            days = (now - newest) / 86400
            if days >= cfg.downloads_stale_days:
                out.append(Stale(root, rel, rel.rsplit("/", 1)[-1], int(item.get("bytes") or 0),
                                 int(item.get("files") or 0), newest, days))
    return out


def item_finding(s: Stale, note: str, tz: Any = None) -> Finding:
    """The standing "has sat in" alert for an item the agent doesn't act on, with what it found."""
    what = f"{size(s.bytes)}, {s.files} file{'s' if s.files != 1 else ''}" if s.files else "empty"
    since = datetime.fromtimestamp(s.newest, tz).strftime("%b %d")
    summary = f"Download `{s.path}` has sat in {s.root} for {s.days:.0f} days ({what}, last change {since})."
    return Finding(f"{PREFIX}{s.root}/{s.path}", f"{summary} {note}".strip(), once=True,
                   details={"root": s.root, "path": s.path, "bytes": s.bytes, "files": s.files})


def check(report: dict, cfg: Any) -> list[Finding]:
    """Problems with the configured folders themselves."""
    out: list[Finding] = []
    for folder in report.get("downloads") or []:
        root = str(folder.get("root") or "")
        if folder.get("error"):
            out.append(Finding(f"{PREFIX}{root}:error", f"Can't read the downloads folder {root}: {folder['error']}. "
                               "Fix downloads.conf with deploy/install-userscripts-access.sh (DOWNLOADS_DIRS)."))
        elif folder.get("truncated"):
            out.append(Finding(f"{PREFIX}{root}:truncated", f"The downloads folder {root} holds too many items to read "
                               "in one report, so only part of it was checked for stale items.", "info", once=True))
    return out
