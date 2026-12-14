import json
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from unraid_agent import __main__ as main
from unraid_agent import appdata_backup as ab
from unraid_agent import userscripts
from unraid_agent.bus import Runtime
from unraid_agent.checks import Checks
from unraid_agent.config import Config
from unraid_agent.state import State

NY = ZoneInfo("America/New_York")
GB = 1 << 30


def at(hour, minute=0, day=14):
    return datetime(2026, 12, day, hour, minute, tzinfo=NY).timestamp()


NOW = at(8, 5)
BOOTED = at(1, 0, day=1)


def cfg(**kw):
    c = Config(
        mcp_url="https://unraid:9876/mcp",
        mcp_api_key="k",
        timezone="America/New_York",
        userscripts_host="unraid",
        userscripts_host_key="ssh-ed25519 AAAA",
    )
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def sample_ab(
    *,
    installed=True,
    running=None,
    state="ok",
    latest_date="20261214_050001",
    latest_size=int(91.2 * GB),
    prev_size=int(90.0 * GB),
    duration=1211,
    started_at=None,
    finished_at=None,
    done=True,
    cron="0 5 * * *",
    errors=(),
    errors_total=None,
    warnings=(),
    warnings_total=None,
    containers_backed_up=None,
    containers_selected=None,
    flash_backup="ok",
    checksums="Checksums written for 4 archives",
    retention="Retention: deleted 1 old backup set",
    tail=("[14.12.2026 05:20:11][ℹ️][Main] DONE!",),
    backup_frequency="daily",
    include_log=True,
    sets=None,
):
    if not installed:
        return {"installed": False}
    start_ts = at(5, 0) if started_at is None else started_at
    fin_ts = (start_ts + duration) if finished_at is None and done and start_ts else finished_at
    if sets is None:
        sets = [
            {"date": "20261212_050001", "state": "ok", "size": int(89.5 * GB)},
            {"date": "20261213_050001", "state": "ok", "size": prev_size},
            {"date": latest_date, "state": state, "size": latest_size},
        ]
    if containers_backed_up is None:
        containers_backed_up = [
            {"name": "app1", "size": "450 MB", "archive_time": "00:00:15", "verified": True, "verify_time": "00:00:05"},
            {"name": "media", "size": "39.1 GB", "archive_time": "00:10:00", "verified": True, "verify_time": "00:02:10"},
            {"name": "db", "size": "12.5 GB", "archive_time": "00:03:00", "verified": True, "verify_time": "00:00:40"},
            {"name": "proxy", "size": "120 KB", "archive_time": "00:00:01", "verified": True, "verify_time": "00:00:01"},
            {"name": "worker", "size": "2.4 GB", "archive_time": "00:01:00", "verified": True, "verify_time": "00:00:12"},
        ]
    if containers_selected is None:
        containers_selected = [c["name"] for c in containers_backed_up]
    log_obj = None
    if include_log:
        log_obj = {
            "started": "14.12.2026 05:00:01" if start_ts else None,
            "started_at": start_ts,
            "finished": "14.12.2026 05:20:11" if fin_ts else None,
            "finished_at": fin_ts,
            "done": done,
            "log_source": "tmp",
            "truncated": False,
            "containers_selected": list(containers_selected),
            "containers_backed_up": list(containers_backed_up),
            "flash_backup": flash_backup,
            "checksums": checksums,
            "retention": retention,
            "errors": list(errors),
            "errors_total": len(errors) if errors_total is None else errors_total,
            "warnings": list(warnings),
            "warnings_total": len(warnings) if warnings_total is None else warnings_total,
            "tail": list(tail),
        }
    return {
        "installed": True,
        "running": running,
        "status": {
            "recorded": fin_ts or start_ts,
            "destination": "/mnt/backups/appdata",
            "duration": duration,
            "sets": sets,
        },
        "config": {
            "backupFrequency": backup_frequency,
            "backupFrequencyHour": 5,
            "backupFrequencyMinute": 0,
            "destination": "/mnt/backups/appdata",
            "deleteBackupsOlderThan": 7,
            "keepMinBackups": 3,
            "flashBackup": True,
            "backupMethod": "stopAll",
            "compression": "zstd",
        },
        "cron": cron,
        "log": log_obj,
    }


def make_report(ab_data=None, now=NOW, booted=BOOTED):
    rep = {"now": now, "timezone": "America/New_York", "booted": booted, "scripts": [], "schedule": [], "downloads": []}
    if ab_data is not None:
        rep["appdata_backup"] = ab_data
    return rep


class Outbox:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    def send(self, msg):
        self.sent.append(msg)
        return self.ok


def state(tmp_path):
    return State(str(tmp_path / "state.json"))


def keys(findings):
    return {f.key for f in findings}


# --- Health checks ---

def test_missing_or_uninstalled_returns_no_findings():
    assert ab.check(make_report(None), cfg()) == []
    assert ab.check(make_report(sample_ab(installed=False)), cfg()) == []


def test_healthy_backup_returns_no_findings():
    assert ab.check(make_report(sample_ab()), cfg()) == []


def test_error_lines_including_auto_update_failure_alert_with_exact_messages():
    errs = [
        {"time": "14.12.2026 05:18:01", "source": "db", "message": "tar verification failed"},
        {"time": "14.12.2026 05:19:10", "source": "app1", "message": "Auto-update failed: manifest unknown"},
    ]
    [f] = ab.check(make_report(sample_ab(state="ok", errors=errs)), cfg())
    assert f.key == "appdata_backup:failed:20261214_050001"
    assert f.severity == "error" and f.escalate and f.once
    assert "[db] tar verification failed" in f.summary
    assert "[app1] Auto-update failed: manifest unknown" in f.summary
    assert len(f.details["errors"]) == 2


def test_more_than_three_errors_notes_remaining_count():
    errs = [{"time": "14.12.2026 05:10:00", "source": f"app{i}", "message": f"boom {i}"} for i in range(5)]
    [f] = ab.check(make_report(sample_ab(state="failed", errors=errs)), cfg())
    assert "[app0] boom 0" in f.summary and "[app2] boom 2" in f.summary
    assert "[app3]" not in f.summary and "(+2 more)" in f.summary
    assert len(f.details["errors"]) == 5


@pytest.mark.parametrize("bad_state", ["failed", "incomplete"])
def test_failed_or_incomplete_state_alerts_even_without_log_errors(bad_state):
    [f] = ab.check(make_report(sample_ab(state=bad_state, errors=())), cfg())
    assert f.key == "appdata_backup:failed:20261214_050001"
    assert f.severity == "error" and f.escalate and f.once
    assert bad_state in f.summary


def test_aborted_run_without_done_alerts():
    rep = make_report(sample_ab(done=False, started_at=at(5, 0), latest_date="20261213_050001", sets=[
        {"date": "20261213_050001", "state": "ok", "size": int(90 * GB)},
    ]))
    [f] = ab.check(rep, cfg())
    assert f.key == f"appdata_backup:aborted:{int(at(5, 0))}"
    assert f.severity == "error" and f.escalate and f.once
    assert "never finished" in f.summary


def test_running_backup_only_alerts_when_exceeding_max_runtime():
    short = make_report(sample_ab(running={"active": True, "since": at(6, 30)}, done=False, state="failed"), now=at(8, 5))
    assert ab.check(short, cfg(appdata_backup_max_runtime_hours=3.0)) == []

    stuck = make_report(sample_ab(running={"active": True, "since": at(4, 30)}, done=False), now=at(8, 5))
    [f] = ab.check(stuck, cfg(appdata_backup_max_runtime_hours=3.0))
    assert f.key == "appdata_backup:long" and f.severity == "warning"
    assert "3.6 h" in f.summary


def test_missed_scheduled_run_respects_grace_boot_and_disabled():
    yesterday = at(5, 0, day=13)
    # Past 60-min grace (due 05:00, now 08:05)
    missed = make_report(sample_ab(started_at=yesterday, finished_at=yesterday + 900, latest_date="20261213_050001"))
    [f] = ab.check(missed, cfg(appdata_backup_grace_minutes=60))
    assert f.key == "appdata_backup:missed" and f.severity == "warning" and "Dec 14 05:00" in f.summary

    # Within 60-min grace (due 05:00, now 05:45)
    within = make_report(sample_ab(started_at=yesterday, finished_at=yesterday + 900, latest_date="20261213_050001"), now=at(5, 45))
    assert ab.check(within, cfg(appdata_backup_grace_minutes=60)) == []

    # Booted after scheduled time (booted 06:00, due 05:00)
    rebooted = make_report(sample_ab(started_at=yesterday, finished_at=yesterday + 900), now=at(8, 5), booted=at(6, 0))
    assert ab.check(rebooted, cfg()) == []

    # Disabled schedule
    disabled = make_report(sample_ab(started_at=yesterday, finished_at=yesterday + 900, backup_frequency="disabled"))
    assert ab.check(disabled, cfg()) == []

    # Log missing after reboot, but status.recorded proves today's run occurred
    after_reboot = make_report(sample_ab(include_log=False, started_at=at(5, 0), finished_at=at(5, 20)))
    assert ab.check(after_reboot, cfg()) == []


# --- Daily summary ---

def test_daily_summary_healthy_details():
    msg = ab.build(make_report(sample_ab()), cfg(), NOW)
    assert msg.level == "info"
    assert msg.title == "🗄️ Appdata backup: OK · 91.2 GB · 20m 11s"
    body = msg.markdown()
    assert "+1.2 GB vs previous" in body
    assert "3 sets kept" in body
    assert "5 containers backed up & verified" in body
    assert "largest: media 39.1 GB, db 12.5 GB, worker 2.4 GB" in body
    assert "Flash backup: OK" in body
    assert "Checksums written for 4 archives" in body
    assert "Retention: deleted 1 old backup set" in body
    assert "Errors" not in body


def test_daily_summary_negative_size_delta():
    msg = ab.build(make_report(sample_ab(latest_size=int(88.0 * GB), prev_size=int(90.0 * GB))), cfg(), NOW)
    assert "−2.0 GB vs previous" in msg.markdown()


def test_daily_summary_failed_shows_prominent_errors_and_caps_at_15():
    errs = [{"time": "14.12.2026 05:10:00", "source": f"app{i}", "message": f"failed step {i}"} for i in range(18)]
    msg = ab.build(make_report(sample_ab(state="failed", errors=errs)), cfg(), NOW)
    assert msg.level == "error"
    assert "FAILED (18 errors)" in msg.title
    body = msg.markdown()
    assert "**❌ Errors**" in body
    assert "[app0] failed step 0" in body
    assert "[app14] failed step 14" in body
    assert "[app15]" not in body
    assert "+3 more error(s)" in body
    assert body.index("❌ Errors") < body.index("**Summary**")


def test_daily_summary_running_and_warnings():
    warns = [
        {"time": "14.12.2026 05:01:00", "source": "media", "message": "Excluded path " + ("x" * 300)},
        {"time": "14.12.2026 05:02:00", "source": "db", "message": "Another warning"},
    ]
    msg = ab.build(make_report(sample_ab(running={"active": True, "since": at(7, 50)}, warnings=warns)), cfg(), NOW)
    assert msg.level == "warning" and "RUNNING" in msg.title and "15m 0s" in msg.title
    body = msg.markdown()
    assert "**⚠️ Warnings**" in body and "2 warnings" in body and "…" in body


def test_daily_summary_scheduling_and_outage_grace(tmp_path):
    st, out = state(tmp_path), Outbox()
    rep = make_report(sample_ab())

    # Before 8:00 AM -> nothing sent (but records installed=True)
    ab.run(rep, st, cfg(), out, at(7, 59))
    assert out.sent == []

    # At/after 8:00 AM -> sent once per day
    ab.run(rep, st, cfg(), out, at(8, 1))
    ab.run(rep, st, cfg(), out, at(14, 0))
    assert len(out.sent) == 1

    # Survives restart
    st.save()
    ab.run(rep, State(st.path), cfg(), out, at(15, 0))
    assert len(out.sent) == 1

    # Next day -> outage grace waits 30 min then sends unreadable
    ab.run(None, st, cfg(), out, at(8, 10, day=15))
    assert len(out.sent) == 1
    ab.run(None, st, cfg(), out, at(8, 31, day=15))
    ab.run(None, st, cfg(), out, at(8, 41, day=15))
    assert len(out.sent) == 2
    assert out.sent[1].title == "🗄️ Appdata backup: couldn't read it" and out.sent[1].level == "warning"


def test_daily_summary_off_uninstalled_and_retries(tmp_path):
    out = Outbox()
    ab.run(make_report(sample_ab()), state(tmp_path), cfg(appdata_backup_report_hour=-1), out, NOW)
    ab.run(make_report(sample_ab(installed=False)), state(tmp_path), cfg(), out, NOW)
    assert out.sent == []

    st, bad = state(tmp_path), Outbox(ok=False)
    for minute in range(0, 60, 10):
        ab.run(make_report(sample_ab()), st, cfg(), bad, at(8, minute))
    assert len(bad.sent) == 3


# --- MCP details payload & bus tool ---

def test_details_payload_installed_and_uninstalled_are_json_safe():
    expected_keys = {
        "installed", "running", "status", "last_run", "duration_seconds", "destination",
        "schedule", "latest_set", "sets", "containers_selected_count", "containers_backed_up",
        "flash_backup", "checksums", "retention", "errors", "errors_total",
        "warnings_total", "warnings_sample", "tail",
    }
    missing = ab.details_payload(make_report(sample_ab(installed=False)), cfg())
    assert set(missing) == expected_keys and missing["installed"] is False
    json.dumps(missing)

    payload = ab.details_payload(make_report(sample_ab()), cfg())
    assert set(payload) == expected_keys
    assert payload["installed"] is True
    assert payload["status"] == "ok"
    assert payload["duration_seconds"] == 1211
    assert payload["destination"] == "/mnt/backups/appdata"
    assert payload["containers_selected_count"] == 5
    assert len(payload["containers_backed_up"]) == 5
    assert payload["latest_set"]["date"] == "20261214_050001"
    assert payload["latest_set"]["size_human"] == "91.2 GB"
    assert payload["flash_backup"] == "ok"
    json.dumps(payload)


def test_bus_tools_registers_agent_appdata_backup_when_userscripts_enabled():
    with mock.patch.object(main, "MCPClient") as mcp_cls:
        mcp_cls.return_value.list_tools.return_value = []
        off = main.bus_tools(cfg(userscripts_host=""), Runtime("unraid"))
        assert "agent_appdata_backup" not in [t.name for t in off]

        on = main.bus_tools(cfg(), Runtime("unraid"))
        tool = next(t for t in on if t.name == "agent_appdata_backup")
        assert tool.read_only is True

    rep = make_report(sample_ab())
    with mock.patch.object(userscripts, "ensure_ssh"), \
            mock.patch.object(userscripts, "fetch_report", return_value=rep):
        res = tool.fn()
    assert res["installed"] is True and res["status"] == "ok"


# --- Wiring & config ---

def test_checks_includes_appdata_backup_findings():
    c = Checks.__new__(Checks)
    c.cfg, c.unchecked, c.report = cfg(), [], None
    rep = make_report(sample_ab(state="failed", errors=[{"time": "14.12.2026 05:10:00", "source": "db", "message": "disk full"}]))
    with mock.patch.object(userscripts, "ensure_ssh"), \
            mock.patch.object(userscripts, "fetch_report", return_value=rep):
        found = c.user_scripts()
    assert "appdata_backup:failed:20261214_050001" in keys(found)


@pytest.mark.parametrize("crash", [None, RuntimeError("boom")])
def test_cycle_runs_appdata_backup_summary_and_survives_crash(tmp_path, crash):
    notifier, rep = mock.Mock(outbox=Outbox()), make_report(sample_ab())
    fake = mock.Mock(report=rep, unchecked=[])
    fake.run.return_value = []
    with mock.patch.object(main, "Checks", return_value=fake), \
            mock.patch.object(main, "escalate", return_value=None), \
            mock.patch.object(main.summary, "run"), \
            mock.patch.object(main.space, "run"), \
            mock.patch.object(ab, "run", side_effect=crash) as ran:
        assert main.run_cycle(cfg(), mock.Mock(), state(tmp_path), notifier) == []
    assert ran.call_args.args[0] is rep


def test_config_appdata_backup_settings(monkeypatch):
    monkeypatch.setenv("UNRAIDCLAW_URL", "https://unraid:9876/mcp")
    monkeypatch.setenv("UNRAIDCLAW_API_KEY", "k")
    for k in ("APPDATA_BACKUP_REPORT_HOUR", "APPDATA_BACKUP_GRACE_MINUTES", "APPDATA_BACKUP_MAX_RUNTIME_HOURS"):
        monkeypatch.delenv(k, raising=False)
    c = Config.from_env()
    assert c.appdata_backup_report_hour == 8
    assert c.appdata_backup_grace_minutes == 60
    assert c.appdata_backup_max_runtime_hours == 3.0

    monkeypatch.setenv("APPDATA_BACKUP_REPORT_HOUR", "-1")
    monkeypatch.setenv("APPDATA_BACKUP_GRACE_MINUTES", "90")
    monkeypatch.setenv("APPDATA_BACKUP_MAX_RUNTIME_HOURS", "4.5")
    c2 = Config.from_env()
    assert c2.appdata_backup_report_hour == -1
    assert c2.appdata_backup_grace_minutes == 90
    assert c2.appdata_backup_max_runtime_hours == 4.5

    for bad in ("-2", "24"):
        monkeypatch.setenv("APPDATA_BACKUP_REPORT_HOUR", bad)
        with pytest.raises(SystemExit):
            Config.from_env()


# --- Regression tests: alignment, safe timestamps, build consistency ---

def test_newer_aborted_log_does_not_inherit_previous_failed_set():
    yesterday_sets = [{"date": "20261213_050001", "state": "failed", "size": int(90.0 * GB)}]
    today_start = at(5, 0, day=14)
    rep = make_report(sample_ab(
        started_at=today_start,
        finished_at=None,
        done=False,
        duration=1200,
        sets=yesterday_sets,
        errors=(),
        containers_backed_up=[],
        containers_selected=["app1", "db"],
        flash_backup=None,
        checksums=None,
        retention=None,
    ))
    found = ab.check(rep, cfg())
    assert keys(found) == {f"appdata_backup:aborted:{int(today_start)}"}

    msg = ab.build(rep, cfg(), NOW)
    assert msg.level == "error"
    assert "ABORTED" in msg.title
    assert "90.0 GB" not in msg.title and "20m 0s" not in msg.title
    assert "aborted or was killed before DONE!" in msg.markdown()
    assert "state: failed" not in msg.markdown()

    payload = ab.details_payload(rep, cfg())
    assert payload["status"] == "aborted"
    assert payload["duration_seconds"] is None
    assert payload["last_run"]["recorded"] is None


def test_manual_rerun_later_same_day_gets_distinct_run_id():
    rerun_ts = at(10, 0, day=14)
    rep = make_report(sample_ab(
        latest_date="20261214_050001",
        state="ok",
        started_at=rerun_ts,
        finished_at=rerun_ts + 300,
        done=True,
        errors=[{"time": "14.12.2026 10:04:00", "source": "app1", "message": "tar failed"}],
    ), now=at(10, 10, day=14))
    [f] = ab.check(rep, cfg())
    assert f.key == f"appdata_backup:failed:{int(rerun_ts)}"


def test_running_today_does_not_show_yesterday_size_or_duration():
    yesterday_sets = [{"date": "20261213_050001", "state": "ok", "size": int(90.0 * GB)}]
    rep = make_report(sample_ab(
        running={"active": True, "since": at(7, 50, day=14)},
        started_at=at(7, 50, day=14),
        done=False,
        duration=1200,
        sets=yesterday_sets,
    ), now=at(8, 5, day=14))
    msg = ab.build(rep, cfg(), at(8, 5, day=14))
    assert msg.title == "🗄️ Appdata backup: RUNNING · 15m 0s"
    assert "90.0 GB" not in msg.markdown()


def test_stale_log_older_than_latest_set_is_ignored():
    stale_start = at(5, 0, day=13)
    rep = make_report(sample_ab(
        latest_date="20261214_050001",
        state="ok",
        latest_size=int(91.2 * GB),
        duration=1211,
        started_at=stale_start,
        finished_at=None,
        done=False,
        errors=[{"time": "13.12.2026 05:10:00", "source": "db", "message": "old failure"}],
    ))
    rep["appdata_backup"]["status"]["recorded"] = at(5, 20, day=14)
    assert ab.check(rep, cfg()) == []

    msg = ab.build(rep, cfg(), NOW)
    assert msg.level == "info"
    assert msg.title == "🗄️ Appdata backup: OK · 91.2 GB · 20m 11s"
    assert "old failure" not in msg.markdown()

    payload = ab.details_payload(rep, cfg())
    assert payload["status"] == "ok"
    assert payload["errors"] == [] and payload["errors_total"] == 0


@pytest.mark.parametrize("recorded", ["2026-12-14T05:20:11-05:00", str(at(5, 20)), "not-a-timestamp", None])
def test_safe_timestamp_parsing_and_set_date_fallback(recorded):
    rep = make_report(sample_ab(include_log=False, latest_date="20261214_050001", state="ok"))
    rep["appdata_backup"]["status"]["recorded"] = recorded
    assert ab.check(rep, cfg()) == []
    msg = ab.build(rep, cfg(), NOW)
    assert msg.level == "info" and "Run: Dec 14" in msg.markdown()


def test_build_clips_15_long_errors_to_fit_single_embed():
    errs = [{"time": "14.12.2026 05:10:00", "source": f"app{i}", "message": "x" * 300} for i in range(15)]
    msg = ab.build(make_report(sample_ab(state="failed", errors=errs)), cfg(), NOW)
    err_sec = next(s for s in msg.sections if "Errors" in s.heading)
    assert all(len(line) <= 180 for line in err_sec.lines)
    assert len(msg.pages()) == 1

