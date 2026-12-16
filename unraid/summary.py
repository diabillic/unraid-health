"""The daily downloads summary: everything in the download folders, sent even when nothing is wrong.

It only reports. What happens to a stale item is decided in cleanup.py.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from . import tracking
from .downloads import PREFIX, size
from .findings import Finding
from .notice import Message, Outbox, Section
from .tracking import Tracking
from .userscripts import _zone

log = logging.getLogger(__name__)

SECTION = "downloads_summary"  # state: day last sent, delivery tries that day, folders seen
TITLE = "📂 Downloads"
AUTHOR = "Unraid agent"
OUTAGE_MINUTES = 30  # how long to wait for an unreadable report before saying so
MAX_TRIES = 3  # with several targets, one broken target must not repeat the message all day


def _status(item: dict, days: float, track: Tracking, cfg: Any, tz: Any) -> str:
    """Who is using the item, and what happens to it next."""
    path = str(item["path"])
    kind, arr, _ = track.lookup(path.rsplit("/", 1)[-1])
    if kind == "qbit":
        return "in qBittorrent"
    if kind == "arr":
        return f"in {arr}'s queue"
    if any(re.search(p, path) for p in cfg.downloads_ignore):
        return "ignored (DOWNLOADS_IGNORE)"
    if track.failed:
        return f"couldn't check {', '.join(track.failed)}, so it won't be deleted"
    limit = cfg.downloads_stale_days
    if not cfg.downloads_delete or limit <= 0:
        return "nothing is using it"
    if days >= limit:
        return f"nothing is using it, past the {limit:g}-day limit, not deleted"
    due = datetime.fromtimestamp(item["newest"] + limit * 86400, tz).strftime("%b %d")
    return f"nothing is using it, deleted {due} unless it changes"


def build(report: dict, track: Tracking, findings: list[Finding], cfg: Any, now: float) -> Message:
    tz = _zone(str(report.get("timezone") or "")) or _zone(cfg.timezone)
    removed = [f.key for f in findings if f.key.startswith(f"{PREFIX}removed:")]
    sections, count, total, errors = [], 0, 0, False
    for folder in report.get("downloads") or []:
        root = str(folder.get("root") or "")
        if folder.get("error"):
            errors = True
            sections.append(Section(root, [f"Couldn't read it: {folder['error']}"], bullets=False))
            continue
        lines = []
        for item in sorted(folder.get("items") or [], key=lambda i: float(i.get("newest") or now)):
            path = str(item.get("path") or "")
            if not path or any(k.startswith(f"{PREFIX}removed:{root}/{path}:") for k in removed):
                continue
            item = {**item, "newest": float(item.get("newest") or now)}
            days = max(0.0, (now - item["newest"]) / 86400)
            bytes_ = int(item.get("bytes") or 0)
            count, total = count + 1, total + bytes_
            name = path.replace("`", "'")
            lines.append(f"`{name}` · {size(bytes_)} · unchanged {int(days)} d · {_status(item, days, track, cfg, tz)}")
        note = "Too many items to read at once, so this is only part of the list." if folder.get("truncated") else ""
        sections.append(Section(root, lines or ["Nothing in the downloads folder."], note, bullets=bool(lines)))
    if count:
        title = f"{TITLE}: {count} item{'' if count == 1 else 's'}, {size(total)}"
    else:
        title = f"{TITLE}: couldn't read it" if errors else f"{TITLE}: empty"
    return Message(title, "warning" if errors else "info", sections, AUTHOR)


def unreadable() -> Message:
    return Message(f"{TITLE}: couldn't read it", "warning",
                   [Section("", ["Couldn't read the downloads folder from Unraid, so there's no list today."],
                            bullets=False)], AUTHOR)


def run(report: dict | None, findings: list[Finding], state: Any, cfg: Any, outbox: Outbox, now: float) -> None:
    """Send the summary once a day, in the first cycle at or after DOWNLOADS_REPORT_HOUR."""
    if cfg.downloads_report_hour < 0 or not cfg.userscripts_enabled:
        return
    st = state[SECTION]
    if report is not None:
        st["folders"] = bool(report.get("downloads"))
    if not st.get("folders"):  # none configured, or not known yet
        return
    local = datetime.fromtimestamp(now, _zone(cfg.timezone))
    today = local.date().isoformat()
    start = local.replace(hour=cfg.downloads_report_hour, minute=0, second=0, microsecond=0)
    if local < start or st.get("sent") == today:
        return
    if report is None:
        if local < start + timedelta(minutes=OUTAGE_MINUTES):
            return
        msg = unreadable()
    else:
        msg = build(report, tracking.gather(cfg), findings, cfg, now)
    st["tries"] = int(st.get("tries", 0)) + 1 if st.get("day") == today else 1
    st["day"] = today
    log.info("%s\n%s", msg.title, msg.markdown())
    if outbox.send(msg) or st["tries"] >= MAX_TRIES:
        st["sent"] = today
