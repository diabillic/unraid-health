from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from unraid import __main__ as main
from unraid import downloads as d
from unraid import summary, tracking, userscripts
from unraid.checks import Checks
from unraid.config import Config
from unraid.findings import Finding
from unraid.state import State
from unraid.tracking import Tracking

DAY = 86400
ROOT = "/data/downloads"
NY = ZoneInfo("America/New_York")


def at(hour, minute=0, day=2):
    return datetime(2026, 12, day, hour, minute, tzinfo=NY).timestamp()


NOW = at(8, 5)


def cfg(**kw):
    c = Config(mcp_url="https://unraid:9876/mcp", mcp_api_key="k", timezone="America/New_York",
               userscripts_host="unraid", userscripts_host_key="ssh-ed25519 AAAA", downloads_delete=True)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def item(path, age_days, files=1, size=2 << 30):
    return {"path": path, "bytes": size, "files": files, "newest": NOW - age_days * DAY}


def report(*items, error=None, truncated=False):
    return {"now": NOW, "timezone": "America/New_York", "scripts": [], "schedule": [],
            "downloads": [{"root": ROOT, "items": list(items), "truncated": truncated, "error": error}]}


def text(rep, track=None, findings=(), **kw):
    return summary.build(rep, track or Tracking(), list(findings), cfg(**kw), NOW)


class Outbox:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    def send(self, msg):
        self.sent.append(msg)
        return self.ok


def state(tmp_path):
    return State(str(tmp_path / "state.json"))


def run(rep, st, outbox, now=NOW, **kw):
    with mock.patch.object(tracking, "gather", return_value=Tracking()):
        summary.run(rep, [], st, cfg(**kw), outbox, now)


# --- The message ---

def test_lists_every_item_oldest_first_with_totals():
    msg = text(report(item("tv/New", 1), item("torrents/Old.nup", 12)))
    assert msg.title == "📂 Downloads: 2 items, 4.0 GB" and msg.level == "info"
    body = msg.markdown()
    assert body.index("torrents/Old.nup") < body.index("tv/New")
    assert "2.0 GB" in body and "unchanged 12 d" in body


def test_empty_folder_still_gets_a_summary():
    msg = text(report())
    assert msg.title == "📂 Downloads: empty" and "Nothing in the downloads folder." in msg.markdown()


def test_item_in_qbittorrent_says_so():
    assert "in qBittorrent" in text(report(item("torrents/g.nup", 12)), Tracking(torrents={"g.nup"})).markdown()


def test_item_in_an_arr_queue_names_the_arr():
    track = Tracking(queues={"Show": ("sonarr", {"id": 1})})
    assert "in sonarr's queue" in text(report(item("tv/Show", 2)), track).markdown()


def test_untracked_item_shows_when_it_will_be_deleted():
    assert "deleted Dec 08 unless it changes" in text(report(item("tv/Show", 1))).markdown()


def test_no_delete_date_when_deleting_is_off():
    body = text(report(item("tv/Show", 1)), downloads_delete=False).markdown()
    assert "deleted" not in body and "nothing is using it" in body


def test_no_delete_date_when_tracking_is_unknown():
    body = text(report(item("tv/Show", 1)), Tracking(failed=["qbittorrent"])).markdown()
    assert "deleted Dec" not in body and "couldn't check qbittorrent" in body


def test_stale_untracked_item_still_there_is_flagged():
    assert "past the 7-day limit, not deleted" in text(report(item("tv/Show", 9))).markdown()


def test_ignored_item_is_listed_as_ignored():
    assert "ignored" in text(report(item("switch/x", 30)), downloads_ignore=["^switch/"]).markdown()


def test_item_deleted_this_cycle_is_left_out():
    gone = Finding(f"{d.PREFIX}removed:{ROOT}/tv/Show:{int(NOW)}", "Removed", "info", once=True)
    assert text(report(item("tv/Show", 9)), findings=[gone]).title == "📂 Downloads: empty"


def test_folder_error_is_shown():
    msg = text(report(error="not a directory"))
    assert msg.level == "warning" and "not a directory" in msg.markdown() and "empty" not in msg.title


def test_partial_list_is_marked():
    assert "only part" in text(report(item("tv/Show", 1), truncated=True)).markdown()


# --- When it is sent ---

def test_sent_once_a_day_from_the_report_hour(tmp_path):
    st, out = state(tmp_path), Outbox()
    run(report(), st, out, at(7, 59))
    assert out.sent == []
    run(report(), st, out, at(8, 1))
    run(report(), st, out, at(20))
    assert len(out.sent) == 1
    run(report(), st, out, at(8, 1, day=3))
    assert len(out.sent) == 2


def test_sent_day_survives_a_restart(tmp_path):
    st, out = state(tmp_path), Outbox()
    run(report(), st, out)
    st.save()
    run(report(), State(st.path), out)
    assert len(out.sent) == 1


def test_off_when_hour_is_negative(tmp_path):
    out = Outbox()
    run(report(), state(tmp_path), out, downloads_report_hour=-1)
    assert out.sent == []


def test_nothing_sent_when_no_folders_are_configured(tmp_path):
    out = Outbox()
    run({"now": NOW, "downloads": []}, state(tmp_path), out)
    assert out.sent == []


def test_failed_delivery_is_retried_but_not_forever(tmp_path):
    st, out = state(tmp_path), Outbox(ok=False)
    for minute in range(0, 60, 10):
        run(report(), st, out, at(8, minute))
    assert len(out.sent) == 3


def test_unreadable_folder_waits_half_an_hour_then_says_so(tmp_path):
    st, out = state(tmp_path), Outbox()
    run(report(), st, out, at(8, day=1))
    run(None, st, out, at(8, 10))
    assert len(out.sent) == 1
    run(None, st, out, at(8, 31))
    run(None, st, out, at(8, 41))
    assert len(out.sent) == 2
    assert out.sent[1].title == "📂 Downloads: couldn't read it" and out.sent[1].level == "warning"


def test_short_outage_still_gets_the_real_list(tmp_path):
    st, out = state(tmp_path), Outbox()
    run(None, st, out, at(8, 5))
    run(report(item("tv/Show", 1)), st, out, at(8, 15))
    assert [m.title for m in out.sent] == ["📂 Downloads: 1 item, 2.0 GB"]


# --- Wiring ---

def test_checks_keeps_the_report_for_the_summary():
    c = Checks.__new__(Checks)
    c.cfg, c.unchecked, c.report = cfg(), [], None
    rep = report(item("tv/New", 1))
    with mock.patch.object(userscripts, "ensure_ssh"), \
            mock.patch.object(userscripts, "fetch_report", return_value=rep):
        c.user_scripts()
    assert c.report is rep


@pytest.mark.parametrize("crash", [None, RuntimeError("boom")])
def test_cycle_sends_the_summary_and_survives_it_crashing(tmp_path, crash):
    notifier, rep = mock.Mock(outbox=Outbox()), report()
    fake = mock.Mock(report=rep, unchecked=[])
    fake.run.return_value = []
    with mock.patch.object(main, "Checks", return_value=fake), mock.patch.object(main, "escalate", return_value=None), \
            mock.patch.object(summary, "run", side_effect=crash) as ran:
        assert main.run_cycle(cfg(), mock.Mock(), state(tmp_path), notifier) == []
    assert ran.call_args.args[0] is rep


def test_report_hour_setting(monkeypatch):
    monkeypatch.setenv("UNRAIDCLAW_URL", "https://unraid:9876/mcp")
    monkeypatch.setenv("UNRAIDCLAW_API_KEY", "k")
    monkeypatch.delenv("DOWNLOADS_REPORT_HOUR", raising=False)
    assert Config.from_env().downloads_report_hour == 8
    monkeypatch.setenv("DOWNLOADS_REPORT_HOUR", "-1")
    assert Config.from_env().downloads_report_hour == -1
    monkeypatch.setenv("DOWNLOADS_REPORT_HOUR", "24")
    with pytest.raises(SystemExit):
        Config.from_env()
