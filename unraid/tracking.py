"""Who still holds a download: qBittorrent's loaded torrents and the arr agents' queues.

A source that can't be read is listed in Tracking.failed; callers then act on nothing (unknown = keep).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import requests

from .mcp import MCPClient

log = logging.getLogger(__name__)


def _last(path: Any) -> str:
    """The last non-empty component of a path (either slash), or ''."""
    parts = [p for p in str(path or "").replace("\\", "/").split("/") if p]
    return parts[-1] if parts else ""


@dataclass
class Tracking:
    torrents: set[str] = field(default_factory=set)
    queues: dict[str, tuple[str, dict]] = field(default_factory=dict)  # item name -> (arr, queue record)
    failed: list[str] = field(default_factory=list)

    def lookup(self, name: str) -> tuple[str, str | None, dict | None]:
        if name in self.torrents:
            return "qbit", None, None
        if name in self.queues:
            arr, record = self.queues[name]
            return "arr", arr, record
        return "none", None, None


def _torrents(cfg: Any) -> set[str]:
    base = cfg.qbit_url.rstrip("/")
    session = requests.Session()
    if cfg.qbit_username:
        resp = session.post(f"{base}/api/v2/auth/login", data={"username": cfg.qbit_username,
                                                               "password": cfg.qbit_password}, timeout=20)
        resp.raise_for_status()
        if resp.text.strip() != "Ok.":
            raise RuntimeError("qBittorrent login refused")
    resp = session.get(f"{base}/api/v2/torrents/info", timeout=20)
    resp.raise_for_status()
    names = set()
    for torrent in resp.json():
        names.update(n for n in (str(torrent.get("name") or ""), _last(torrent.get("content_path"))) if n)
    return names


def _queue(url: str, token: str) -> list[dict]:
    records = MCPClient(url, token, timeout=20).call_tool("get_queue")
    if not isinstance(records, list):
        raise RuntimeError(f"get_queue returned {str(records)[:120]!r}")
    return records


def gather(cfg: Any) -> Tracking:
    out = Tracking()
    if not cfg.qbit_url:
        out.failed.append("qbittorrent")
    else:
        try:
            out.torrents = _torrents(cfg)
        except Exception as exc:  # any failure means "unknown": keep everything
            log.warning("qBittorrent torrent list unavailable: %s", exc)
            out.failed.append("qbittorrent")
    if not cfg.arr_buses:
        out.failed.append("arr")
    for arr, url in cfg.arr_buses.items():
        try:
            records = _queue(url, cfg.bus_token)
        except Exception as exc:
            log.warning("%s queue unavailable: %s", arr, exc)
            out.failed.append(arr)
            continue
        for rec in records:
            for name in (_last(rec.get("outputPath")), str(rec.get("title") or "")):
                if name and name not in out.queues:
                    out.queues[name] = (arr, rec)
    return out
