"""Keeps the VMs listed in vm-heal.conf on Unraid working, e.g. the backup server.

A VM can be "running" while everything in it is dead, or be left off after a power blip. Every cycle the
agent asks Unraid (deploy/unraid/userscripts-report.php, command "heal-vms") to check that each listed VM
is on, answers on its web address, and has its services and mount in place. Unraid repairs what it can
under its own limits; this module reports what happened.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from . import userscripts
from .config import Config
from .findings import Finding
from .state import State

log = logging.getLogger(__name__)

PREFIX = "vmheal:"
SECTION = "vmheal"
TIMEOUT = 600  # a clean shutdown, a boot and the checks in between


def call_remote(cfg: Config) -> dict:
    key = cfg.userscripts_key_path
    hosts = key + ".known_hosts"
    userscripts.ensure_ssh(key, hosts, cfg.userscripts_host, cfg.userscripts_host_key)
    return userscripts.run_remote(cfg.userscripts_host, key, hosts, ["heal-vms"], timeout=TIMEOUT)


def _open(problems: dict[str, Any]) -> list[Finding]:
    out = []
    for name, p in sorted(problems.items()):
        text = f"VM `{name}` isn't working: {p['problem']}."
        if p["action"]:
            text += f" The agent {p['action']}, but that didn't fix it" + (f": {p['error']}." if p["error"] else ".")
        if p["waiting"]:
            text += f" Not repaired: {p['waiting']}."
        out.append(Finding(PREFIX + name, text, "warning" if p["waiting"] else "error"))
        if p["gave_up"]:
            out.append(Finding(f"{PREFIX}{name}:gave-up", f"Stopped trying to repair VM `{name}`: too many repairs within "
                               "24 hours. Check it on Unraid's VMs page.", "error"))
    return out


def _fixed(vm: dict, now: float) -> Finding:
    minutes = max(1, round((now - vm["down_since"]) / 60))
    f = Finding(f"{PREFIX}{vm['name']}:fixed:{int(now)}", f"VM `{vm['name']}` wasn't working: {vm['problem']}. The agent "
                f"{vm['action']} and it works again, about {minutes} min after the problem was first seen.", "info", once=True)
    f.resolved = True  # listed under "Fixed" in the digest
    return f


def run(cfg: Config, state: State, now: float, call: Callable[[], dict] | None = None) -> list[Finding]:
    """Check and repair the listed VMs; returns a finding per repair and per VM that still doesn't work."""
    if not cfg.userscripts_enabled:
        return []
    problems = state[SECTION]
    try:
        result = call() if call else call_remote(cfg)
    except Exception as exc:  # unreachable: keep what is known; the User Scripts check reports SSH trouble
        log.warning("VM check unavailable: %s", exc)
        return _open(problems)
    if not isinstance(result, dict) or "vms" not in result:
        log.warning("VM check: unexpected reply; is the reporter on Unraid up to date?")
        return _open(problems)
    if result.get("skipped"):
        log.info("VM check skipped: %s", result["skipped"])
        return _open(problems)
    fixed = []
    for vm in result["vms"]:
        name = vm["name"]
        if vm["action"] or not vm["healthy"]:
            log.warning("VM %s: %s; action=%s fixed=%s waiting=%s error=%s", name, vm["problem"], vm["action"],
                        vm["fixed"], vm["waiting"], vm["error"])
        if vm["healthy"]:
            problems.pop(name, None)
            if vm["fixed"]:
                fixed.append(_fixed(vm, now))
        elif not vm["confirming"]:
            problems[name] = {k: vm[k] for k in ("problem", "action", "waiting", "gave_up", "error")}
    for gone in set(problems) - {vm["name"] for vm in result["vms"]}:
        del problems[gone]
    return fixed + _open(problems)
