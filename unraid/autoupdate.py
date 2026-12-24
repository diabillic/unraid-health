"""Keeps the containers listed in auto-update.conf on Unraid at the registry's current image.

Unraid looks for updates once a day, so the nightly appdata backup is often the first to try a new
image; when the registry refuses that download, the backup run is reported as failed. Every cycle the
agent asks Unraid (deploy/unraid/userscripts-report.php, command "update-containers") to download new
images for the listed containers and recreate each one that runs an older image, including one left
behind by another container that shares its image. A successful update is announced by updates.py.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from . import userscripts
from .config import Config
from .findings import Finding
from .state import State

log = logging.getLogger(__name__)

PREFIX = "autoupdate:"
SECTION = "autoupdate"
ALERT_AFTER = 6  # failed cycles in a row before a refused download is worth an alert
TIMEOUT = 900


def call_remote(cfg: Config) -> dict:
    key = cfg.userscripts_key_path
    hosts = key + ".known_hosts"
    userscripts.ensure_ssh(key, hosts, cfg.userscripts_host, cfg.userscripts_host_key)
    return userscripts.run_remote(cfg.userscripts_host, key, hosts, ["update-containers"], timeout=TIMEOUT)


def _findings(problems: dict[str, Any]) -> list[Finding]:
    out = []
    for image, p in sorted(problems.items()):
        if p["broken"]:
            out.append(Finding(PREFIX + image, f"Container auto-update left {', '.join(p['broken'])} broken: {p['error']}. "
                               "Check it on Unraid's Docker page.", "error"))
        elif p["fails"] >= ALERT_AFTER:
            out.append(Finding(PREFIX + image, f"Can't update {', '.join(p['containers'])}: {p['error']} "
                               f"({p['fails']} tries in a row). The containers weren't changed; still retrying."))
    return out


def run(cfg: Config, state: State, call: Callable[[], dict] | None = None) -> list[Finding]:
    """Update the listed containers; returns a finding per image that keeps failing or broke a container."""
    if not cfg.userscripts_enabled:
        return []
    problems = state[SECTION]
    try:
        result = call() if call else call_remote(cfg)
    except Exception as exc:  # unreachable: keep what is known; the User Scripts check reports SSH trouble
        log.warning("Container auto-update unavailable: %s", exc)
        return _findings(problems)
    if not isinstance(result, dict) or "configured" not in result:
        log.warning("Container auto-update: unexpected reply; is the reporter on Unraid up to date?")
        return _findings(problems)
    if result.get("skipped"):
        log.info("Container auto-update skipped: %s", result["skipped"])
        return _findings(problems)
    images = result.get("images") or []
    for r in images:
        if r["updated"]:
            log.info("Auto-updated %s (%s)", ", ".join(r["updated"]), r["image"])
        if r["error"]:
            log.warning("Auto-update of %s: %s", r["image"], r["error"])
            fails = problems.get(r["image"], {}).get("fails", 0) + 1
            problems[r["image"]] = {"fails": fails, "error": r["error"], "broken": r["broken"], "containers": r["containers"]}
        else:
            problems.pop(r["image"], None)
    for gone in set(problems) - {r["image"] for r in images}:
        del problems[gone]
    return _findings(problems)
