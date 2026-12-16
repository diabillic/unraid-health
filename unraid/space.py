"""Daily report of what changed on a share: what was added and removed, and the space used or freed.

The scan runs on Unraid (deploy/unraid/userscripts-report.php, command "space") and returns one size per
item inside each top-level folder. It is compared with the list kept in state from the last sent report.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from . import userscripts
from .downloads import size
from .notice import Message, Outbox, Section
from .userscripts import ReportError, _zone

log = logging.getLogger(__name__)

SECTION = "space"  # state: items and when they were read, day last sent, delivery tries that day
AUTHOR = "Unraid agent"
TOP = 10  # changes listed each way; the rest are added up
TIMEOUT = 600  # seconds; the reporter gives up by itself a little sooner
OUTAGE_MINUTES = 30  # how long to retry a failed scan before saying so
MAX_TRIES = 3


@dataclass
class Change:
    path: str  # "movies/Title"
    bytes: int  # net change
    files: int  # net change
    note: str  # "new", "removed", or ""


def fetch(cfg: Any) -> dict:
    key = cfg.userscripts_key_path
    hosts = key + ".known_hosts"
    userscripts.ensure_ssh(key, hosts, cfg.userscripts_host, cfg.userscripts_host_key)
    return userscripts.run_remote(cfg.userscripts_host, key, hosts, ["space"], TIMEOUT)


def changes(old: dict, new: dict) -> list[Change]:
    out = []
    for path in old.keys() | new.keys():
        was, now = old.get(path, [0, 0]), new.get(path, [0, 0])
        if was[0] != now[0]:
            note = "new" if path not in old else "removed" if path not in new else ""
            out.append(Change(path, now[0] - was[0], now[1] - was[1], note))
    return sorted(out, key=lambda c: (-abs(c.bytes), c.path))


def _signed(n: int) -> str:
    return f"{'−' if n < 0 else '+'}{size(abs(n))}"


def _line(c: Change) -> str:
    folder, _, name = c.path.rpartition("/")
    name = name.replace("`", "'")
    line = (f"{folder}: " if folder else "") + f"`{name}` · {_signed(c.bytes)}"
    if c.note:
        return f"{line}, {c.note}"
    if c.files:
        n = abs(c.files)
        return f"{line}, {n} {'more' if c.files > 0 else 'fewer'} file{'' if n == 1 else 's'}"
    return line


def _section(heading: str, group: list[Change]) -> Section:
    lines = [_line(c) for c in group[:TOP]]
    rest = group[TOP:]
    if rest:
        lines.append(f"{len(rest)} smaller change{'' if len(rest) == 1 else 's'} · {_signed(sum(c.bytes for c in rest))}")
    return Section(f"{heading}: {size(abs(sum(c.bytes for c in group)))}", lines)


def _title(scan: dict) -> str:
    return f"💾 {str(scan.get('name') or 'data').capitalize()} share"


def _free(scan: dict) -> Section:
    return Section("", [f"{size(scan.get('free') or 0)} free"], bullets=False)


def build(scan: dict, before: dict, taken: float, tz: Any) -> Message:
    then = datetime.fromtimestamp(taken, tz)
    since = f"since {then:%b} {then.day}, {then.hour % 12 or 12}:{then:%M %p}"
    found = changes(before, scan["items"])
    if not found:
        return Message(f"{_title(scan)}: no changes {since}", "info", [_free(scan)], AUTHOR)
    sections = [_free(scan)]
    for heading, group in (("Added", [c for c in found if c.bytes > 0]), ("Freed", [c for c in found if c.bytes < 0])):
        if group:
            sections.append(_section(heading, group))
    return Message(f"{_title(scan)}: {_signed(sum(c.bytes for c in found))} {since}", "info", sections, AUTHOR)


def _started(scan: dict) -> Message:
    total = size(sum(v[0] for v in scan["items"].values()))
    return Message(f"{_title(scan)}: tracking started", "info",
                   [Section("", [f"{len(scan['items'])} items, {total}. {size(scan.get('free') or 0)} free. "
                                 "Changes show from the next report."], bullets=False)], AUTHOR)


def _unreadable(reason: str, name: str) -> Message:
    return Message(f"{_title({'name': name})}: couldn't read it", "warning",
                   [Section("", [f"No list of changes today: {reason}. The next report will cover this day too."],
                            bullets=False)], AUTHOR)


def run(state: Any, cfg: Any, outbox: Outbox, now: float, scan: Callable[[Any], dict] = fetch) -> None:
    """Send the report once a day, in the first cycle at or after SPACE_REPORT_HOUR."""
    if cfg.space_report_hour < 0 or not cfg.userscripts_enabled:
        return
    st = state[SECTION]
    tz = _zone(cfg.timezone)
    local = datetime.fromtimestamp(now, tz)
    today = local.date().isoformat()
    start = local.replace(hour=cfg.space_report_hour, minute=0, second=0, microsecond=0)
    if local < start or st.get("sent") == today:
        return
    result, reason = {}, ""
    try:
        result = scan(cfg)
    except (ReportError, OSError, subprocess.SubprocessError) as exc:
        reason = str(exc).rstrip(".") or type(exc).__name__
    if not reason and not result.get("configured"):
        return  # no space.conf on Unraid
    if not reason:
        items = result.get("items")
        # An empty share means it isn't mounted: never report that as everything being freed.
        reason = str(result.get("error") or "") or ("" if isinstance(items, dict) and items else "the share is empty or not mounted")
    good = not reason
    if not good:
        log.warning("Space scan failed: %s", reason)
        if "items" not in st:  # never worked: not set up, or a reporter from before this report
            return
        if local < start + timedelta(minutes=OUTAGE_MINUTES):
            return
        msg = _unreadable(reason, str(st.get("name") or ""))
    elif "items" in st:
        msg = build(result, st["items"], st["taken"], tz)
    else:
        msg = _started(result)
    st["tries"] = int(st.get("tries", 0)) + 1 if st.get("day") == today else 1
    st["day"] = today
    log.info("%s\n%s", msg.title, msg.markdown())
    delivered = outbox.send(msg)
    if delivered and good:
        st.update(items=result["items"], taken=float(result.get("now") or now), name=result.get("name"))
    if delivered or st["tries"] >= MAX_TRIES:
        st["sent"] = today
