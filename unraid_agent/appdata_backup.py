"""Unraid Appdata Backup plugin: immediate error/abort/missed alerts, daily summary, and MCP details.

Reads the read-only `appdata_backup` section of the SSH report produced by
deploy/unraid/userscripts-report.php.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from . import userscripts
from .downloads import size
from .findings import Finding
from .notice import Message, Outbox, Section
from .userscripts import _when, _zone

log = logging.getLogger(__name__)

PREFIX = "appdata_backup:"
SECTION = "appdata_backup_summary"
TITLE = "🗄️ Appdata backup"
AUTHOR = "Unraid agent"
OUTAGE_MINUTES = 30
MAX_TRIES = 3
ALIGN_TOLERANCE_SECONDS = 1800

_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(b|k|kb|kib|m|mb|mib|g|gb|gib|t|tb|tib)?\s*$", re.I)
_SIZE_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
}


def _size_to_bytes(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val) if val >= 0 else None
    if isinstance(val, str):
        m = _SIZE_RE.match(val)
        if m:
            unit = (m.group(2) or "").lower()
            return float(m.group(1)) * _SIZE_UNITS[unit]
    return None


def _format_duration(seconds: float | int | None) -> str:
    if seconds is None or isinstance(seconds, bool):
        return ""
    total = max(0, int(round(float(seconds))))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _format_entry(entry: Any, limit: int = 240) -> str:
    if isinstance(entry, dict):
        src = str(entry.get("source") or "").strip()
        msg = str(entry.get("message") or "").strip()
        text = f"[{src}] {msg}" if src else msg
    else:
        text = str(entry).strip()
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _sorted_sets(ab: dict) -> list[dict]:
    status = ab.get("status")
    sets = status.get("sets") if isinstance(status, dict) else None
    if not isinstance(sets, list):
        return []
    valid = [s for s in sets if isinstance(s, dict)]
    return sorted(valid, key=lambda s: str(s.get("date") or ""), reverse=True)


def _set_timestamp(date_str: Any, tz: Any) -> float | None:
    if not isinstance(date_str, str) or not re.fullmatch(r"\d{8}_\d{6}", date_str):
        return None
    try:
        dt = datetime.strptime(date_str, "%Y%m%d_%H%M%S")
        return dt.replace(tzinfo=tz).timestamp() if tz else dt.timestamp()
    except ValueError:
        return None


def _parse_ts(val: Any, tz: Any) -> float | None:
    """Parse a unix timestamp (int/float/numeric string) or ISO-8601 string safely."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if val > 0 else None
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            num = float(text)
            return num if num > 0 else None
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None and tz is not None:
                dt = dt.replace(tzinfo=tz)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _align_run(ab: dict, tz: Any) -> dict[str, Any]:
    """Align `log` and `status.sets` latest entry so mismatched runs never cross-contaminate.

    - Same run (`abs(started_at - set_ts) <= 1800`): use both, key `run_id` on `latest["date"]`.
    - Newer log (`started_at > set_ts + 1800`): `log` is a newer run (running, aborted, or re-run)
      not yet reflected in `status.json`; key `run_id` on `started_at` and do not inherit the
      earlier set's `state`, `size`, or `duration`.
    - Stale log (`started_at < set_ts - 1800`): `log` belongs to an older run than `latest`;
      ignore stale `log` fields and key `run_id` on `latest["date"]`.
    """
    sets = _sorted_sets(ab)
    latest = sets[0] if sets else None
    prev = sets[1] if len(sets) > 1 else None
    raw_log = ab.get("log") if isinstance(ab.get("log"), dict) else {}
    latest_date = str(latest.get("date") or "").strip() if latest else ""
    set_ts = _set_timestamp(latest_date, tz)
    started_at = _parse_ts(raw_log.get("started_at"), tz)

    if started_at is not None and set_ts is not None:
        if abs(started_at - set_ts) <= ALIGN_TOLERANCE_SECONDS:
            same_run = True
            eff_latest, eff_prev, eff_log = latest, prev, raw_log
            run_id = latest_date
            log_newer = False
        elif started_at > set_ts + ALIGN_TOLERANCE_SECONDS:
            same_run = False
            eff_latest, eff_prev, eff_log = None, latest, raw_log
            run_id = str(int(started_at))
            log_newer = True
        else:
            same_run = False
            eff_latest, eff_prev, eff_log = latest, prev, {}
            run_id = latest_date
            log_newer = False
    elif latest_date:
        same_run = False
        eff_latest, eff_prev, eff_log = latest, prev, raw_log
        run_id = latest_date
        log_newer = False
    elif started_at is not None:
        same_run = False
        eff_latest, eff_prev, eff_log = None, prev, raw_log
        run_id = str(int(started_at))
        log_newer = True
    else:
        same_run = False
        eff_latest, eff_prev, eff_log = latest, prev, raw_log
        run_id = "unknown"
        log_newer = False

    return {
        "sets": sets,
        "raw_latest": latest,
        "latest": eff_latest,
        "prev": eff_prev,
        "log": eff_log,
        "run_id": run_id,
        "same_run": same_run,
        "log_newer": log_newer,
        "started_at": _parse_ts(eff_log.get("started_at"), tz),
        "finished_at": _parse_ts(eff_log.get("finished_at"), tz),
        "set_ts": set_ts,
    }


def _duration_seconds(ab: dict, aligned: dict[str, Any], now: float, tz: Any) -> float | None:
    running = ab.get("running")
    if isinstance(running, dict) and running.get("active"):
        since = _parse_ts(running.get("since"), tz)
        return max(0.0, now - since) if since is not None else None
    if aligned["latest"] is not None:
        status = ab.get("status") if isinstance(ab.get("status"), dict) else {}
        dur = status.get("duration")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur >= 0:
            return float(dur)
    started_at, finished_at = aligned["started_at"], aligned["finished_at"]
    if started_at is not None and finished_at is not None and finished_at >= started_at:
        return finished_at - started_at
    return None


# --- immediate health checks ---

def check(report: dict, cfg: Any) -> list[Finding]:
    """Immediate findings for the Appdata Backup plugin."""
    ab = report.get("appdata_backup")
    if not isinstance(ab, dict) or not ab.get("installed"):
        return []

    now = float(report.get("now") or 0)
    tz = _zone(str(report.get("timezone") or "")) or _zone(cfg.timezone)
    booted = float(report.get("booted") or 0)
    running = ab.get("running")
    active = bool(isinstance(running, dict) and running.get("active"))
    status = ab.get("status") if isinstance(ab.get("status"), dict) else {}
    cfg_meta = ab.get("config") if isinstance(ab.get("config"), dict) else {}

    aligned = _align_run(ab, tz)
    latest = aligned["latest"]
    log_data = aligned["log"]
    state = str((latest or {}).get("state") or "").lower()
    errors = log_data.get("errors") if isinstance(log_data.get("errors"), list) else []
    errors_total = max(int(log_data.get("errors_total") or 0), len(errors))
    tail = log_data.get("tail") if isinstance(log_data.get("tail"), list) else []
    started_at = aligned["started_at"]
    done = bool(log_data.get("done"))
    run_id = aligned["run_id"]

    out: list[Finding] = []

    if active:
        since = _parse_ts(running.get("since"), tz) or now
        hours = (now - since) / 3600
        if hours >= cfg.appdata_backup_max_runtime_hours:
            out.append(Finding(
                f"{PREFIX}long",
                f"Appdata backup has been running for {hours:.1f} h "
                f"(limit {cfg.appdata_backup_max_runtime_hours:g} h): it may be stuck.",
                "warning",
                details={"since": since, "tail": tail[-15:]},
            ))
        return out

    if started_at is not None and not done:
        out.append(Finding(
            f"{PREFIX}aborted:{run_id}",
            f"Appdata backup started {_when(started_at, tz)} but never finished "
            "(aborted or killed before DONE!).",
            "error",
            escalate=True,
            once=True,
            details={"errors": errors[:25], "tail": tail[-15:]},
        ))

    if state in ("failed", "incomplete") or errors_total > 0:
        preview = "; ".join(_format_entry(e, limit=180) for e in errors[:3])
        if errors_total > 3:
            preview = f"{preview} (+{errors_total - 3} more)"
        if state in ("failed", "incomplete") and preview:
            msg = f"Appdata backup {state} ({errors_total} error{'s' if errors_total != 1 else ''}): {preview}"
        elif preview:
            msg = f"Appdata backup logged {errors_total} error{'s' if errors_total != 1 else ''}: {preview}"
        elif errors_total > 0:
            msg = f"Appdata backup logged {errors_total} error{'s' if errors_total != 1 else ''}."
        else:
            msg = f"Appdata backup ended with state '{state}'."
        out.append(Finding(
            f"{PREFIX}failed:{run_id}",
            msg,
            "error",
            escalate=True,
            once=True,
            details={"state": state or None, "errors": errors[:25], "tail": tail[-15:]},
        ))

    cron = ab.get("cron")
    freq = str(cfg_meta.get("backupFrequency") or "").lower()
    if cron and tz and now > 0 and freq != "disabled":
        try:
            local_now = datetime.fromtimestamp(now - cfg.appdata_backup_grace_minutes * 60, tz).replace(tzinfo=None)
            due = userscripts.previous_fire(str(cron), local_now)
        except ValueError as exc:
            log.warning("Appdata backup has unreadable cron %r: %s", cron, exc)
            due = None
        if due is not None:
            due_ts = due.replace(tzinfo=tz).timestamp()
            if due_ts > booted:
                recorded_ts = _parse_ts(status.get("recorded"), tz)
                latest_set_ts = _set_timestamp((aligned["raw_latest"] or {}).get("date"), tz)
                candidates = [t for t in (started_at, recorded_ts, latest_set_ts) if t is not None]
                latest_ts = max(candidates) if candidates else 0.0
                if latest_ts < due_ts - 120:
                    last = f"last run {_when(latest_ts, tz)}" if latest_ts else "no run recorded"
                    out.append(Finding(
                        f"{PREFIX}missed",
                        f"Appdata backup didn't run at {due:%b %d %H:%M} ({cron}); {last}.",
                        "warning",
                    ))

    return out


# --- daily summary ---

def build(report: dict, cfg: Any, now: float) -> Message:
    """Rich daily summary of the latest Appdata Backup run."""
    ab = report.get("appdata_backup") if isinstance(report.get("appdata_backup"), dict) else {}
    tz = _zone(str(report.get("timezone") or "")) or _zone(cfg.timezone)
    running = ab.get("running")
    active = bool(isinstance(running, dict) and running.get("active"))
    status = ab.get("status") if isinstance(ab.get("status"), dict) else {}
    cfg_meta = ab.get("config") if isinstance(ab.get("config"), dict) else {}

    aligned = _align_run(ab, tz)
    sets = aligned["sets"]
    latest = None if active else aligned["latest"]
    prev = aligned["prev"]
    log_data = aligned["log"]
    state = str((latest or {}).get("state") or "").lower()
    errors = log_data.get("errors") if isinstance(log_data.get("errors"), list) else []
    errors_total = max(int(log_data.get("errors_total") or 0), len(errors))
    warnings = log_data.get("warnings") if isinstance(log_data.get("warnings"), list) else []
    warnings_total = max(int(log_data.get("warnings_total") or 0), len(warnings))
    started_at = aligned["started_at"]
    done = bool(log_data.get("done"))

    failed = state == "failed" or errors_total > 0
    aborted = not active and started_at is not None and not done
    incomplete = state == "incomplete"

    if active:
        status_label, level = "RUNNING", "warning"
    elif failed:
        status_label = f"FAILED ({errors_total} error{'s' if errors_total != 1 else ''})" if errors_total else "FAILED"
        level = "error"
    elif aborted:
        status_label, level = "ABORTED", "error"
    elif incomplete:
        status_label, level = "INCOMPLETE", "warning"
    elif not latest and started_at is None:
        status_label, level = "no runs recorded", "warning"
    else:
        status_label, level = "OK", "info"

    latest_bytes = _size_to_bytes((latest or {}).get("size")) if latest else None
    size_str = size(latest_bytes) if latest_bytes is not None else (
        str(latest.get("size")) if latest and latest.get("size") else ""
    )
    dur_str = _format_duration(_duration_seconds(ab, aligned, now, tz))
    title_parts = [p for p in (size_str, dur_str) if p]
    title = f"{TITLE}: {status_label}" + (f" · {' · '.join(title_parts)}" if title_parts else "")

    summary_lines: list[str] = []
    if active:
        since = _parse_ts(running.get("since"), tz)
        when_txt = f" since {_when(since, tz)}" if since is not None else ""
        summary_lines.append(f"In progress{when_txt}" + (f" ({dur_str})" if dur_str else ""))
    else:
        run_ts = started_at
        if run_ts is None and latest is not None:
            run_ts = _parse_ts(status.get("recorded"), tz) or _set_timestamp(latest.get("date"), tz)
        if run_ts is not None:
            line = f"Run: {_when(run_ts, tz)}"
            if dur_str:
                line += f" · took {dur_str}"
            if state:
                line += f" · state: {state}"
            summary_lines.append(line)
        if aborted:
            summary_lines.append("Run aborted or was killed before DONE! (no completion marker in log).")

    if size_str:
        delta_txt = ""
        if latest_bytes is not None and prev:
            prev_bytes = _size_to_bytes(prev.get("size"))
            if prev_bytes is not None:
                diff = latest_bytes - prev_bytes
                sign = "−" if diff < 0 else "+"
                delta_txt = f" ({sign}{size(abs(diff))} vs previous)"
        kept_txt = f" · {len(sets)} set{'s' if len(sets) != 1 else ''} kept" if sets else ""
        summary_lines.append(f"Size: {size_str}{delta_txt}{kept_txt}")
    elif sets:
        summary_lines.append(f"Sets kept: {len(sets)}")

    backed = log_data.get("containers_backed_up") if isinstance(log_data.get("containers_backed_up"), list) else []
    selected = log_data.get("containers_selected") if isinstance(log_data.get("containers_selected"), list) else []
    if backed:
        verified_n = sum(1 for c in backed if isinstance(c, dict) and c.get("verified"))
        total_n = len(backed)
        if verified_n == total_n:
            c_txt = f"{total_n} container{'s' if total_n != 1 else ''} backed up & verified"
        elif verified_n:
            c_txt = f"{total_n} container{'s' if total_n != 1 else ''} backed up ({verified_n} verified)"
        else:
            c_txt = f"{total_n} container{'s' if total_n != 1 else ''} backed up"
        if selected and len(selected) != total_n:
            c_txt += f" (of {len(selected)} selected)"
        sized = [c for c in backed if isinstance(c, dict) and c.get("name") and c.get("size")]
        sized.sort(key=lambda c: _size_to_bytes(c.get("size")) or -1.0, reverse=True)
        top3 = [f"{c['name']} {c['size']}" for c in sized[:3]]
        if top3:
            c_txt += f" (largest: {', '.join(top3)})"
        summary_lines.append(f"Containers: {c_txt}")
    elif selected:
        summary_lines.append(f"Containers: {len(selected)} selected")

    flash = log_data.get("flash_backup")
    if flash == "ok":
        summary_lines.append("Flash backup: OK")
    elif flash == "failed":
        summary_lines.append("Flash backup: FAILED")
    elif cfg_meta.get("flashBackup") and not active and not aborted:
        summary_lines.append("Flash backup: enabled")

    if log_data.get("checksums"):
        summary_lines.append(str(log_data["checksums"]))
    if log_data.get("retention"):
        summary_lines.append(str(log_data["retention"]))

    if not summary_lines:
        summary_lines.append("No backup run details available yet.")

    sections: list[Section] = []
    if failed:
        err_lines = [_format_entry(e, limit=180) for e in errors[:15]]
        if errors_total > 15:
            err_lines.append(f"+{errors_total - 15} more error(s)")
        if not err_lines:
            err_lines = ["Backup set state is 'failed' (no error lines in log)."]
        sections.append(Section("❌ Errors", err_lines))

    sections.append(Section("Summary", summary_lines))

    if warnings_total > 0:
        first_w = _format_entry(warnings[0], limit=180) if warnings else ""
        w_line = f"{warnings_total} warning{'s' if warnings_total != 1 else ''}"
        if first_w:
            w_line += f" (e.g. {first_w})"
        sections.append(Section("⚠️ Warnings", [w_line], bullets=False))

    return Message(title, level, sections, AUTHOR)


def unreadable() -> Message:
    return Message(
        f"{TITLE}: couldn't read it",
        "warning",
        [Section("", ["Couldn't read the Appdata Backup status from Unraid, so there's no summary today."],
                 bullets=False)],
        AUTHOR,
    )


def run(report: dict | None, state: Any, cfg: Any, outbox: Outbox, now: float) -> None:
    """Send the daily summary once per local day at or after APPDATA_BACKUP_REPORT_HOUR."""
    if cfg.appdata_backup_report_hour < 0 or not cfg.userscripts_enabled:
        return
    st = state[SECTION]
    if report is not None:
        ab = report.get("appdata_backup")
        st["installed"] = bool(isinstance(ab, dict) and ab.get("installed"))
    if not st.get("installed"):
        return
    local = datetime.fromtimestamp(now, _zone(cfg.timezone))
    today = local.date().isoformat()
    start = local.replace(hour=cfg.appdata_backup_report_hour, minute=0, second=0, microsecond=0)
    if local < start or st.get("sent") == today:
        return
    if report is None:
        if local < start + timedelta(minutes=OUTAGE_MINUTES):
            return
        msg = unreadable()
    else:
        msg = build(report, cfg, now)
    st["tries"] = int(st.get("tries", 0)) + 1 if st.get("day") == today else 1
    st["day"] = today
    log.info("%s\n%s", msg.title, msg.markdown())
    if outbox.send(msg) or st["tries"] >= MAX_TRIES:
        st["sent"] = today


# --- MCP details payload ---

def details_payload(report: dict, cfg: Any) -> dict:
    """Structured JSON-safe payload for the agent_appdata_backup MCP tool."""
    ab = report.get("appdata_backup")
    if not isinstance(ab, dict) or not ab.get("installed"):
        return {
            "installed": False,
            "running": None,
            "status": "not_installed",
            "last_run": None,
            "duration_seconds": None,
            "destination": None,
            "schedule": None,
            "latest_set": None,
            "sets": [],
            "containers_selected_count": 0,
            "containers_backed_up": [],
            "flash_backup": None,
            "checksums": None,
            "retention": None,
            "errors": [],
            "errors_total": 0,
            "warnings_total": 0,
            "warnings_sample": [],
            "tail": [],
        }

    now = float(report.get("now") or 0)
    tz = _zone(str(report.get("timezone") or "")) or _zone(cfg.timezone)
    running = ab.get("running")
    active = bool(isinstance(running, dict) and running.get("active"))
    status_obj = ab.get("status") if isinstance(ab.get("status"), dict) else {}
    cfg_meta = ab.get("config") if isinstance(ab.get("config"), dict) else {}

    aligned = _align_run(ab, tz)
    sets = aligned["sets"]
    latest = aligned["latest"]
    log_data = aligned["log"]
    state = str((latest or {}).get("state") or "").lower()
    errors = log_data.get("errors") if isinstance(log_data.get("errors"), list) else []
    errors_total = max(int(log_data.get("errors_total") or 0), len(errors))
    warnings = log_data.get("warnings") if isinstance(log_data.get("warnings"), list) else []
    warnings_total = max(int(log_data.get("warnings_total") or 0), len(warnings))
    tail = log_data.get("tail") if isinstance(log_data.get("tail"), list) else []
    started_at = aligned["started_at"]
    done = bool(log_data.get("done"))

    if active:
        overall = "running"
    elif state == "failed" or errors_total > 0:
        overall = "failed"
    elif started_at is not None and not done:
        overall = "aborted"
    elif state == "incomplete":
        overall = "incomplete"
    elif latest or started_at is not None:
        overall = state or "ok"
    else:
        overall = "unknown"

    def _enrich_set(s: dict) -> dict:
        b = _size_to_bytes(s.get("size"))
        return {
            "date": s.get("date"),
            "state": s.get("state"),
            "size": s.get("size"),
            "size_human": size(b) if b is not None else s.get("size"),
        }

    enriched_sets = [_enrich_set(s) for s in sets]
    selected = log_data.get("containers_selected") if isinstance(log_data.get("containers_selected"), list) else []
    backed = log_data.get("containers_backed_up") if isinstance(log_data.get("containers_backed_up"), list) else []

    return {
        "installed": True,
        "running": running if active else None,
        "status": overall,
        "last_run": {
            "started": log_data.get("started"),
            "started_at": started_at,
            "finished": log_data.get("finished"),
            "finished_at": aligned["finished_at"],
            "done": done,
            "log_source": log_data.get("log_source"),
            "recorded": status_obj.get("recorded") if not aligned["log_newer"] else None,
        },
        "duration_seconds": _duration_seconds(ab, aligned, now, tz),
        "destination": status_obj.get("destination") or cfg_meta.get("destination"),
        "schedule": {
            "cron": ab.get("cron"),
            "frequency": cfg_meta.get("backupFrequency"),
            "hour": cfg_meta.get("backupFrequencyHour"),
            "minute": cfg_meta.get("backupFrequencyMinute"),
            "delete_older_than_days": cfg_meta.get("deleteBackupsOlderThan"),
            "keep_min_backups": cfg_meta.get("keepMinBackups"),
            "backup_method": cfg_meta.get("backupMethod"),
            "compression": cfg_meta.get("compression"),
        },
        "latest_set": enriched_sets[0] if enriched_sets else None,
        "sets": enriched_sets,
        "containers_selected_count": len(selected),
        "containers_backed_up": backed,
        "flash_backup": log_data.get("flash_backup"),
        "checksums": log_data.get("checksums"),
        "retention": log_data.get("retention"),
        "errors": errors[:50],
        "errors_total": errors_total,
        "warnings_total": warnings_total,
        "warnings_sample": warnings[:5],
        "tail": tail[-25:],
    }
