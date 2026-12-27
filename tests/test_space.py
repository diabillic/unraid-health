from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from unraid import __main__ as main
from unraid import space, userscripts
from unraid.config import Config
from unraid.state import State

GB = 1 << 30
NY = ZoneInfo("America/New_York")


def at(hour, minute=0, day=3):
    return datetime(2026, 12, day, hour, minute, tzinfo=NY).timestamp()


def cfg(**kw):
    c = Config(mcp_url="https://unraid:9876/mcp", mcp_api_key="k", timezone="America/New_York",
               userscripts_host="unraid", userscripts_host_key="ssh-ed25519 AAAA")
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def scan(items, now=None, **kw):
    return {"configured": True, "name": "data", "now": now or at(8, 1), "free": 51 * 1024 * GB, "error": None,
            "items": items, **kw}


class Outbox:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    def send(self, msg):
        self.sent.append(msg)
        return self.ok


def state(tmp_path):
    return State(str(tmp_path / "state.json"))


def run(result, st, outbox, now=None, removals=None, **kw):
    calls = []

    def why(_cfg, since):
        if isinstance(removals, Exception):
            raise removals
        return removals(since) if callable(removals) else removals or {}

    def fetch(_cfg):
        calls.append(1)
        if isinstance(result, Exception):
            raise result
        return result
    space.run(st, cfg(**kw), outbox, now or at(8, 5), fetch, why)
    return len(calls)


def started(tmp_path, items):
    st = state(tmp_path)
    run(scan(items, at(8, 1, 2)), st, Outbox(), at(8, 5, 2))
    return st


# --- The message ---

def text(new, old):
    return space.build(scan(new), old, at(8, 0, 2), NY)


def test_added_and_freed_with_net_total_and_since():
    msg = text({"movies/Dune": [28 * GB, 2], "tv/Slow": [20 * GB, 12]},
               {"tv/Slow": [10 * GB, 6], "tv/Old": [13 * GB, 22]})
    assert msg.title == "💾 Data share: +25.0 GB since Dec 2, 8:00 AM"
    body = msg.markdown()
    assert "51.0 TB free" in body
    assert "Added: 38.0 GB" in body and "Freed: 13.0 GB" in body
    assert "movies: `Dune` · +28.0 GB, new" in body
    assert "tv: `Slow` · +10.0 GB, 6 more files" in body
    assert "tv: `Old` · −13.0 GB, removed" in body
    assert body.index("Dune") < body.index("Slow")


def test_net_loss_is_negative():
    assert "−5.0 GB since" in text({}, {"tv/Old": [5 * GB, 1]}).title


def test_replaced_file_shows_only_the_difference():
    assert "movies: `A` · +4.0 GB\n" in text({"movies/A": [9 * GB, 1], "x/y": [1, 1]}, {"movies/A": [5 * GB, 1]}).markdown() + "\n"


def test_fewer_files_is_said():
    assert "−1.0 GB, 1 fewer file" in text({"tv/A": [GB, 1]}, {"tv/A": [2 * GB, 2]}).markdown()


def test_only_the_ten_biggest_are_listed_and_the_rest_added_up():
    msg = text({f"tv/S{i:02}": [(i + 1) * GB, 1] for i in range(13)}, {})
    body = msg.markdown()
    assert body.count("· +") == 11 and "3 smaller changes · +6.0 GB" in body
    assert "S12" in body and "S02" not in body


def test_one_smaller_change_is_singular():
    assert "1 smaller change ·" in text({f"tv/S{i:02}": [(i + 1) * GB, 1] for i in range(11)}, {}).markdown()


def test_no_changes():
    msg = text({"tv/A": [GB, 1]}, {"tv/A": [GB, 1]})
    assert msg.title == "💾 Data share: no changes since Dec 2, 8:00 AM"
    assert "51.0 TB free" in msg.markdown() and "Added" not in msg.markdown()


def test_backticks_in_names_dont_break_formatting():
    assert "`a'b`" in text({"movies/a`b": [GB, 1]}, {}).markdown()


def test_item_at_the_top_of_the_share_has_no_folder():
    assert "• `loose.iso` · +1.0 GB, new" in text({"loose.iso": [GB, 1]}, {}).markdown()


# --- Why something was removed ---

def reclaimed(path, rule="Unwatched Movies"):
    return {"app": "Reclaimerr", "why": "cleanup", "path": path, "rule": rule}


def upgraded(path, app="Radarr"):
    return {"app": app, "why": "upgrade", "path": path, "rule": None}


def freed(new, old, *records, **kw):
    why = {"removals": list(records), "failed": [], **kw}
    return space.build(scan({"x/y": [1, 1], **new}), {"x/y": [1, 1], **old}, at(8, 0, 2), NY, why).markdown()


def test_cleanup_names_the_rule():
    body = freed({}, {"movies/Old (2022)": [27 * GB, 2]}, reclaimed("/data/movies/Old (2022)/old.mkv"))
    assert "movies: `Old (2022)` · −27.0 GB, removed by Reclaimerr (Unwatched Movies)" in body


def test_cleanup_without_a_known_rule():
    assert freed({}, {"tv/Old": [GB, 9]}, reclaimed("/data/tv/Old", None)).endswith("removed by Reclaimerr")


def test_cleanup_of_one_season_keeps_the_file_count():
    body = freed({"tv/A": [GB, 10]}, {"tv/A": [9 * GB, 20]}, reclaimed("/data/tv/A/Season 01", "Old seasons"))
    assert "−8.0 GB, 10 fewer files, removed by Reclaimerr (Old seasons)" in body


def test_smaller_upgrade():
    body = freed({"movies/A": [2 * GB, 1]}, {"movies/A": [9 * GB, 1]}, upgraded("/movies/A/a.mkv"))
    assert body.endswith("movies: `A` · −7.0 GB, replaced by a Radarr upgrade")


def test_several_upgrades_in_one_show_are_counted():
    body = freed({"anime/N": [2 * GB, 9]}, {"anime/N": [9 * GB, 9]},
                 *[upgraded(f"/anime/N/Season 01/{i}.mkv", "Sonarr Anime") for i in range(3)])
    assert body.endswith("−7.0 GB, 3 files replaced by Sonarr Anime upgrades")


def test_upgrade_and_cleanup_in_one_show():
    body = freed({"tv/A": [GB, 1]}, {"tv/A": [9 * GB, 3]}, upgraded("/tv/A/S02/1.mkv", "Sonarr"), reclaimed("/data/tv/A/S01", "R"))
    assert "2 fewer files, removed by Reclaimerr (R), 1 file replaced by a Sonarr upgrade" in body


def test_upgrade_isnt_why_a_whole_item_is_gone():
    old, up = {"movies/A": [9 * GB, 2]}, upgraded("/movies/A/a.mkv")
    assert freed({}, old, up).endswith("−9.0 GB, removed")
    assert freed({}, old, up, reclaimed("/data/movies/A/a.mkv", "R")).endswith("−9.0 GB, removed by Reclaimerr (R)")


def test_upgrade_isnt_the_only_reason_when_files_are_gone():
    body = freed({"tv/A": [9 * GB, 10]}, {"tv/A": [60 * GB, 20]}, upgraded("/tv/A/S01/1.mkv", "Sonarr"))
    assert body.endswith("−51.0 GB, 10 fewer files, 1 file replaced by a Sonarr upgrade")


def test_neither_reason_stays_plain():
    body = freed({"tv/B": [GB, 1]}, {"tv/A": [9 * GB, 3], "tv/B": [2 * GB, 1]}, reclaimed("/data/tv/Another A"))
    assert "`A` · −9.0 GB, removed\n" in body and body.endswith("`B` · −1.0 GB")


def test_title_in_another_folder_isnt_matched():
    assert freed({}, {"4k/A": [GB, 1]}, upgraded("/movies/A/a.mkv")).endswith("removed")


def test_reasons_arent_put_on_added_items():
    assert "+4.0 GB\n" in freed({"movies/A": [9 * GB, 1]}, {"movies/A": [5 * GB, 1]}, upgraded("/movies/A/a.mkv")) + "\n"


def test_smaller_changes_say_how_many_had_a_reason():
    old = {f"tv/S{i:02}": [(i + 2) * GB, 1] for i in range(14)}
    body = freed({"tv/S01": [GB, 1], "tv/S02": [GB, 1]}, old, reclaimed("/data/tv/S00", None),
                 *[upgraded(f"/tv/S0{i}/a.mkv", "Sonarr") for i in (1, 2, 3)])  # S03 is gone, so not by its upgrade
    assert body.endswith("4 smaller changes · −12.0 GB (1 by Reclaimerr, 2 by upgrades)")


def test_unreadable_app_is_said_only_when_something_was_freed():
    said = "Couldn't read Radarr 4K. Their removals aren't marked."
    assert said in freed({}, {"4k/A": [GB, 1]}, failed=["Radarr 4K"])
    assert said not in freed({"4k/A": [GB, 1]}, {}, failed=["Radarr 4K"])


def test_reasons_are_asked_for_since_the_last_list(tmp_path):
    st, out, asked = started(tmp_path, {"tv/A": [GB, 1], "tv/B": [GB, 1]}), Outbox(), []

    def removals(since):
        asked.append(since)
        return {"removals": [reclaimed("/data/tv/A", "R")], "failed": []}
    run(scan({"tv/B": [GB, 1]}), st, out, removals=removals)
    assert asked == [at(8, 1, 2)] and "removed by Reclaimerr (R)" in out.sent[0].markdown()


def test_report_still_goes_out_when_reasons_cant_be_read(tmp_path):
    st, out = started(tmp_path, {"tv/A": [GB, 1], "tv/B": [GB, 1]}), Outbox()
    run(scan({"tv/B": [GB, 1]}), st, out, removals=userscripts.ReportError("ssh exit 1"))
    assert "`A` · −1.0 GB, removed" in out.sent[0].markdown() and "Couldn't check what removed these." in out.sent[0].markdown()
    assert st["space"]["items"] == {"tv/B": [GB, 1]}


# --- When it goes out ---

def test_first_run_only_says_tracking_started(tmp_path):
    st, out = state(tmp_path), Outbox()
    run(scan({"tv/A": [GB, 1]}), st, out)
    assert out.sent[0].title == "💾 Data share: tracking started"
    assert st["space"]["items"] == {"tv/A": [GB, 1]}


def test_next_day_reports_and_moves_the_list_forward(tmp_path):
    st, out = started(tmp_path, {"tv/A": [GB, 1]}), Outbox()
    run(scan({"tv/A": [3 * GB, 3]}), st, out)
    assert "+2.0 GB since Dec 2, 8:01 AM" in out.sent[0].title
    assert st["space"]["items"] == {"tv/A": [3 * GB, 3]} and st["space"]["taken"] == at(8, 1)


def test_only_once_a_day_and_not_scanned_again(tmp_path):
    st, out = started(tmp_path, {"tv/A": [GB, 1]}), Outbox()
    assert run(scan({"tv/A": [GB, 1]}), st, out) == 1
    assert run(scan({"tv/A": [GB, 1]}), st, out, at(9)) == 0 and len(out.sent) == 1


def test_waits_for_the_hour(tmp_path):
    out = Outbox()
    assert run(scan({"tv/A": [GB, 1]}), state(tmp_path), out, at(7, 59)) == 0 and not out.sent


@pytest.mark.parametrize("off", [{"space_report_hour": -1}, {"userscripts_host": ""}])
def test_off(tmp_path, off):
    out = Outbox()
    assert run(scan({"tv/A": [GB, 1]}), state(tmp_path), out, **off) == 0 and not out.sent


def test_not_configured_is_silent(tmp_path):
    out = Outbox()
    run({"configured": False}, state(tmp_path), out, at(12))
    assert not out.sent


def test_old_reporter_without_the_command_is_silent(tmp_path):
    out = Outbox()
    run(userscripts.ReportError("ssh exit 1"), state(tmp_path), out, at(12))
    assert not out.sent


BAD = [userscripts.ReportError("timed out"), scan({}, error="couldn't read movies"), scan({}), scan([])]


@pytest.mark.parametrize("bad", BAD)
def test_failed_scan_keeps_the_list_and_waits(tmp_path, bad):
    st, out = started(tmp_path, {"tv/A": [GB, 1]}), Outbox()
    run(bad, st, out, at(8, 5))
    assert not out.sent and st["space"]["items"] == {"tv/A": [GB, 1]}


@pytest.mark.parametrize("bad", BAD)
def test_failed_scan_is_reported_once_after_the_wait(tmp_path, bad):
    st, out = started(tmp_path, {"tv/A": [GB, 1]}), Outbox()
    run(bad, st, out, at(8, 30))
    run(bad, st, out, at(8, 40))
    assert len(out.sent) == 1 and "couldn't read it" in out.sent[0].title and out.sent[0].level == "warning"
    assert st["space"]["items"] == {"tv/A": [GB, 1]}


def test_report_after_a_failed_day_covers_the_gap(tmp_path):
    st, out = started(tmp_path, {"tv/A": [GB, 1]}), Outbox()
    run(scan({}), st, out, at(8, 30))
    run(scan({"tv/A": [4 * GB, 1]}, at(8, 1, 4)), st, out, at(8, 5, 4))
    assert "+3.0 GB since Dec 2" in out.sent[-1].title


def test_failed_send_is_retried_then_kept_for_tomorrow(tmp_path):
    st, bad = started(tmp_path, {"tv/A": [GB, 1]}), Outbox(ok=False)
    for minute in (5, 15, 25, 35):
        run(scan({"tv/A": [2 * GB, 1]}), st, bad, at(8, minute))
    assert len(bad.sent) == 3 and st["space"]["items"] == {"tv/A": [GB, 1]}
    out = Outbox()
    run(scan({"tv/A": [5 * GB, 1]}, at(8, 1, 4)), st, out, at(8, 5, 4))
    assert "+4.0 GB since Dec 2" in out.sent[0].title


# --- Wiring ---

def test_fetch_runs_the_space_command_with_the_long_timeout():
    with mock.patch.object(userscripts, "ensure_ssh"), mock.patch.object(userscripts, "run_remote", return_value={}) as r:
        space.fetch(cfg())
    assert r.call_args.args[3] == ["space"] and r.call_args.args[4] == 600


def test_removals_are_asked_for_in_whole_seconds():
    with mock.patch.object(userscripts, "ensure_ssh"), mock.patch.object(userscripts, "run_remote", return_value={}) as r:
        space.fetch_removals(cfg(), 1798000000.7)
    assert r.call_args.args[3] == ["removals", "1798000000"]


@pytest.mark.parametrize("hour", ["24", "-2"])
def test_bad_hour_is_refused(monkeypatch, hour):
    monkeypatch.setenv("UNRAIDCLAW_URL", "https://u:9876/mcp")
    monkeypatch.setenv("UNRAIDCLAW_API_KEY", "k")
    monkeypatch.setenv("SPACE_REPORT_HOUR", hour)
    with pytest.raises(SystemExit):
        Config.from_env()


def test_state_survives_a_restart(tmp_path):
    st = started(tmp_path, {"tv/A": [GB, 1]})
    st.save()
    assert State(st.path)["space"]["items"] == {"tv/A": [GB, 1]}


def test_cycle_survives_a_crashing_report():
    with mock.patch.object(main, "Checks") as checks, mock.patch.object(main, "escalate", return_value=None), \
            mock.patch.object(main.summary, "run"), mock.patch.object(main.space, "run", side_effect=RuntimeError) as r:
        checks.return_value.run.return_value = []
        checks.return_value.unchecked = []
        main.run_cycle(cfg(), mock.Mock(), mock.Mock(), mock.Mock())
    assert r.called
