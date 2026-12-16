"""What happens to a stale download item, by who still holds it.

- qBittorrent has it loaded: left alone, silently.
- An arr's queue holds it: the assistant is asked, once, to put Import / Remove to the operator
  (it calls the arr agent's own approval-gated tools).
- Nothing holds it: deleted through the guarded delete verb on Unraid (DOWNLOADS_DELETE).
If any tracking source couldn't be read, nothing is deleted or asked about (unknown = keep).
"""

from __future__ import annotations

import logging
from typing import Any, Callable

import requests

from .downloads import PREFIX, Stale, item_finding, size
from .findings import Finding
from .tracking import Tracking
from .userscripts import _zone

log = logging.getLogger(__name__)

ASKED = "downloads_asked"
CHOICES = ("Import", "Remove, blocklist and search again", "Remove only", "Leave it")
DISCORD_LIMIT = 2000


def _messages(record: dict) -> str:
    msgs = [m for s in record.get("statusMessages") or [] for m in s.get("messages") or []]
    text = "; ".join(str(m) for m in msgs) or str(record.get("errorMessage") or "") or "none"
    return text if len(text) <= 300 else text[:299] + "…"


def ask_text(s: Stale, arr: str, record: dict, cfg: Any) -> str:
    """The @mention that has the assistant offer Import / Remove buttons for one queued item."""
    did, qid = record.get("downloadId"), record.get("id")
    path = s.path if len(s.path) <= 250 else s.path[:249] + "…"
    tool = f"mcp__{arr}__"
    text = (
        f"<@{cfg.assistant_user_id}> A stale download is still in **{arr}**'s queue: `{path}` "
        f"({size(s.bytes)}, untouched {s.days:.0f} days). Queue id {qid}, downloadId `{did}`, "
        f"status {record.get('status')}/{record.get('trackedDownloadState')}: {_messages(record)}\n"
        f"Please settle it with the operator:\n"
        f"1. Call `{tool}get_manual_import_candidates` with download_id `{did}`.\n"
        f"2. Ask the operator with clarify, choices: \"{CHOICES[0]}\" (only if a candidate has a matched "
        f"series/movie and episodes), \"{CHOICES[1]}\", \"{CHOICES[2]}\", \"{CHOICES[3]}\".\n"
        f"3. {CHOICES[0]}: `{tool}import_files` with download_id `{did}` and the matched candidates' paths. "
        f"{CHOICES[1]}: `{tool}remove_queue_item` with queue_id {qid}, blocklist true, search_again true. "
        f"{CHOICES[2]}: `{tool}remove_queue_item` with queue_id {qid}, blocklist false, search_again false. "
        f"{CHOICES[3]}: do nothing.\n"
        f"Files left behind after a Remove are deleted automatically once nothing tracks them."
    )
    return text[:DISCORD_LIMIT]


def post_mention(url: str, user_id: str, text: str) -> bool:
    """A plain webhook message (not an embed) that mentions only the assistant, in a channel it reads."""
    try:
        resp = requests.post(url, json={"content": text, "allowed_mentions": {"users": [user_id]}}, timeout=15)
        return resp.status_code < 300
    except requests.RequestException as exc:
        log.warning("Couldn't post to the assistant: %s", exc)
        return False


def handle(items: list[Stale], tracking: Tracking, cfg: Any, state: Any, now: float,
           delete: Callable[[str, str], dict], post: Callable[[str], bool]) -> list[Finding]:
    tz = _zone(cfg.timezone)
    asked = state[ASKED]
    if tracking.failed:
        sources = ", ".join(tracking.failed)
        return [Finding(f"{PREFIX}tracking", f"Couldn't read {sources}, so no stale download was deleted or asked "
                        "about this cycle (unknown means keep).")] + [item_finding(s, "", tz) for s in items]

    out: list[Finding] = []
    still_asked: set[str] = set()
    removed: list[tuple[Stale, dict]] = []
    for s in items:
        kind, arr, record = tracking.lookup(s.name)
        if kind == "qbit":
            continue
        if kind == "arr":
            key = f"{s.root}/{s.path}|{record.get('downloadId')}"
            if key in asked:
                still_asked.add(key)
                out.append(item_finding(s, f"It is in {arr}'s queue; the assistant was asked to check with you.", tz))
            elif cfg.assistant_url and cfg.assistant_user_id and post(ask_text(s, arr, record, cfg)):
                asked[key] = now
                still_asked.add(key)
                out.append(item_finding(s, f"It is in {arr}'s queue; asked the assistant to check with you.", tz))
            else:
                out.append(item_finding(s, f"It is in {arr}'s queue (id {record.get('id')}): ask the assistant "
                                           "to import or remove it.", tz))
            continue
        if not cfg.downloads_delete:
            out.append(item_finding(s, "Nothing tracks it, so it would be deleted (DOWNLOADS_DELETE is off).", tz))
            continue
        try:
            result = delete(s.root, s.path)
        except Exception as exc:  # SSH or reporter failure: report, try again next cycle
            result = {"deleted": False, "reason": str(exc)}
        if result.get("deleted"):
            removed.append((s, result))
            out.append(Finding(f"{PREFIX}removed:{s.root}/{s.path}:{int(now)}",
                               f"Removed `{s.path}` from {s.root}: {size(result.get('bytes') or s.bytes)}, "
                               f"{result.get('files', s.files)} files, untouched {s.days:.0f} days. Nothing tracked it.",
                               "info", once=True))
        else:
            out.append(Finding(f"{PREFIX}refused:{s.root}/{s.path}",
                               f"Couldn't delete stale download `{s.path}` from {s.root}: {result.get('reason')}.",
                               once=True))
    if removed:
        total = sum(int(r.get("bytes") or s.bytes) for s, r in removed)
        out.append(Finding(f"{PREFIX}recovered:{int(now)}",
                           f"Removed {len(removed)} stale download(s) nothing tracked, recovered {size(total)}.",
                           "info", once=True))
    for key in [k for k in asked if k not in still_asked]:
        del asked[key]
    return out
