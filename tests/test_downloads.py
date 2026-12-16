from unittest import mock

from unraid import downloads as d
from unraid import userscripts
from unraid.checks import Checks
from unraid.config import Config

DAY = 86400
NOW = 1_800_000_000
ROOT = "/mnt/cache/appdata/downloads"


def cfg(**kw):
    c = Config(mcp_url="https://unraid:9876/mcp", mcp_api_key="k", timezone="America/New_York")
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def item(path, age_days, files=1, size=2 << 30):
    return {"path": path, "dir": files != 1, "bytes": size, "files": files, "newest": NOW - age_days * DAY,
            "partial": False}


def report(*items, error=None, truncated=False):
    return {"now": NOW, "timezone": "America/New_York", "scripts": [], "schedule": [],
            "downloads": [{"root": ROOT, "depth": 2, "items": list(items), "truncated": truncated, "error": error}]}


def test_stale_items_by_threshold():
    out = d.stale(report(item("tv/Show.S01", 8, files=11), item("torrents/game.nup", 1), item("anime/Ep1", 29)), cfg())
    assert [(s.path, s.name, s.files, round(s.days)) for s in out] == [("tv/Show.S01", "Show.S01", 11, 8),
                                                                       ("anime/Ep1", "Ep1", 1, 29)]
    assert out[0].root == ROOT and out[0].bytes == 2 << 30


def test_threshold_ignore_and_off():
    r = report(item("torrents/game.nup", 12), item("tv/Show", 3))
    assert d.stale(r, cfg(downloads_ignore=["^torrents/"])) == []
    assert len(d.stale(r, cfg(downloads_stale_days=2))) == 2
    assert d.stale(r, cfg(downloads_stale_days=0)) == []


def test_item_finding_text():
    s = d.stale(report(item("tv/Show.S01", 8, files=11)), cfg())[0]
    f = d.item_finding(s, "Nothing tracks it.")
    assert f.key == f"{d.PREFIX}{ROOT}/tv/Show.S01" and f.once and f.severity == "warning"
    assert "8 days" in f.summary and "2.0 GB" in f.summary and "11 files" in f.summary
    assert f.summary.endswith("Nothing tracks it.")


def test_empty_item_and_old_reports():
    s = d.stale(report(item("tv/Empty.Folder", 10, files=0, size=0)), cfg())[0]
    assert "empty" in d.item_finding(s, "").summary
    assert d.stale({"now": NOW, "scripts": []}, cfg()) == []  # reporter without the downloads section


def test_check_reports_only_folder_problems():
    assert d.check(report(item("tv/Old", 30)), cfg()) == []
    assert [f.key for f in d.check(report(error="not a directory"), cfg())] == [f"{d.PREFIX}{ROOT}:error"]
    out = d.check(report(truncated=True), cfg())
    assert out[0].key == f"{d.PREFIX}{ROOT}:truncated" and out[0].once


def test_unreachable_report_keeps_download_findings_open():
    checks = Checks.__new__(Checks)
    checks.cfg = cfg(userscripts_host="unraid", userscripts_host_key="ssh-ed25519 AAAA")
    checks.unchecked = []
    with mock.patch.object(userscripts, "ensure_ssh"), \
            mock.patch.object(userscripts, "fetch_report", side_effect=userscripts.ReportError("timed out")):
        out = checks.user_scripts()
    assert [f.key for f in out] == ["userscripts:unreachable"]
    assert d.PREFIX in checks.unchecked and userscripts.PREFIX in checks.unchecked


def test_user_scripts_runs_cleanup():
    from unraid import tracking
    from unraid.state import State
    checks = Checks.__new__(Checks)
    checks.cfg = cfg(userscripts_host="unraid", userscripts_host_key="ssh-ed25519 AAAA", downloads_delete=True)
    checks.state = State("/nonexistent/state.json")
    checks.unchecked = []
    with mock.patch.object(userscripts, "ensure_ssh"), \
            mock.patch.object(userscripts, "fetch_report", return_value=report(item("tv/Old", 30))), \
            mock.patch.object(tracking, "gather", return_value=tracking.Tracking()), \
            mock.patch.object(userscripts, "delete_item", return_value={"deleted": True, "bytes": 5, "files": 1}) as rm:
        out = checks.user_scripts()
    assert rm.call_args.args[3:] == (ROOT, "tv/Old")
    keys = [f.key for f in out]
    assert any(k.startswith(f"{d.PREFIX}removed:{ROOT}/tv/Old") for k in keys)
    assert any(k.startswith(f"{d.PREFIX}recovered:") for k in keys)


def test_no_stale_items_skips_tracking():
    from unraid import tracking
    checks = Checks.__new__(Checks)
    checks.cfg = cfg(userscripts_host="unraid", userscripts_host_key="ssh-ed25519 AAAA")
    checks.unchecked = []
    with mock.patch.object(userscripts, "ensure_ssh"), \
            mock.patch.object(userscripts, "fetch_report", return_value=report(item("tv/New", 1))), \
            mock.patch.object(tracking, "gather") as gather:
        assert checks.user_scripts() == []
    gather.assert_not_called()


def test_config_parses_cleanup_settings(monkeypatch):
    import pytest
    env = {"UNRAIDCLAW_URL": "https://unraid:9876/mcp", "UNRAIDCLAW_API_KEY": "k", "DOWNLOADS_DELETE": "true",
           "ARR_BUSES": "sonarr=http://h:8765/mcp, radarr4k=http://h2:8770/mcp", "QBIT_URL": "http://q:8080",
           "ASSISTANT_URL": "https://hook", "ASSISTANT_USER_ID": "123"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    c = Config.from_env()
    assert c.downloads_delete is True and c.qbit_url == "http://q:8080"
    assert c.arr_buses == {"sonarr": "http://h:8765/mcp", "radarr4k": "http://h2:8770/mcp"}
    assert (c.assistant_url, c.assistant_user_id) == ("https://hook", "123")
    monkeypatch.setenv("ARR_BUSES", "Bad Name=http://x")
    with pytest.raises(SystemExit):
        Config.from_env()
    monkeypatch.setenv("ARR_BUSES", "")
    monkeypatch.setenv("ASSISTANT_USER_ID", "")
    with pytest.raises(SystemExit):
        Config.from_env()
