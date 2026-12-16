from types import SimpleNamespace

from unraid import cleanup
from unraid.downloads import Stale
from unraid.state import State
from unraid.tracking import Tracking

DAY = 86400
NOW = 1_800_000_000
ROOT = "/dl"
GB = 1 << 30


def cfg(**kw):
    base = dict(downloads_delete=True, assistant_url="https://hook", assistant_user_id="123", timezone="America/New_York")
    base.update(kw)
    return SimpleNamespace(**base)


def stale(path, days=10, size=2 * GB, files=3):
    return Stale(root=ROOT, path=path, name=path.rsplit("/", 1)[-1], bytes=size, files=files,
                 newest=NOW - days * DAY, days=days)


class Fakes:
    def __init__(self, delete_result=None, post_ok=True):
        self.deleted, self.posted = [], []
        self.delete_result, self.post_ok = delete_result, post_ok

    def delete(self, root, path):
        self.deleted.append((root, path))
        if isinstance(self.delete_result, Exception):
            raise self.delete_result
        return self.delete_result or {"deleted": True, "bytes": 2 * GB, "files": 3}

    def post(self, text):
        self.posted.append(text)
        return self.post_ok


REC = {"id": 77, "downloadId": "SABnzbd_nzo_abc", "title": "Some.Show.S01E02", "status": "completed",
       "trackedDownloadState": "importPending", "statusMessages": [{"messages": ["No files found are eligible"]}]}


def run(items, tracking, fakes, state=None, **kw):
    state = state or State("/nonexistent/state.json")
    return cleanup.handle(items, tracking, cfg(**kw), state, NOW, fakes.delete, fakes.post), state


def test_tracking_failure_deletes_nothing():
    fakes = Fakes()
    out, _ = run([stale("tv/A"), stale("tv/B")], Tracking(failed=["sonarr"]), fakes)
    assert fakes.deleted == [] and fakes.posted == []
    assert out[0].key == "downloads:tracking" and out[0].severity == "warning" and "sonarr" in out[0].summary
    assert {f.key for f in out[1:]} == {f"downloads:{ROOT}/tv/A", f"downloads:{ROOT}/tv/B"}


def test_qbit_item_silent():
    fakes = Fakes()
    out, _ = run([stale("torrents/Game.nup")], Tracking(torrents={"Game.nup"}), fakes)
    assert out == [] and fakes.deleted == [] and fakes.posted == []


def test_arr_item_asked_once():
    fakes = Fakes()
    tr = Tracking(queues={"Some.Show.S01E02": ("sonarr", REC)})
    out, state = run([stale("tv/Some.Show.S01E02")], tr, fakes)
    assert len(fakes.posted) == 1 and fakes.deleted == []
    assert out[0].key == f"downloads:{ROOT}/tv/Some.Show.S01E02" and "asked" in out[0].summary
    out, _ = run([stale("tv/Some.Show.S01E02")], tr, fakes, state)
    assert len(fakes.posted) == 1  # not asked again


def test_ask_forgotten_after_item_leaves():
    fakes = Fakes()
    tr = Tracking(queues={"Some.Show.S01E02": ("sonarr", REC)})
    _, state = run([stale("tv/Some.Show.S01E02")], tr, fakes)
    run([], Tracking(), fakes, state)
    assert state["downloads_asked"] == {}


def test_ask_post_failure_not_marked():
    fakes = Fakes(post_ok=False)
    tr = Tracking(queues={"Some.Show.S01E02": ("sonarr", REC)})
    out, state = run([stale("tv/Some.Show.S01E02")], tr, fakes)
    assert state["downloads_asked"] == {} and "id 77" in out[0].summary


def test_no_assistant_configured():
    fakes = Fakes()
    tr = Tracking(queues={"Some.Show.S01E02": ("sonarr", REC)})
    out, _ = run([stale("tv/Some.Show.S01E02")], tr, fakes, assistant_url="", assistant_user_id="")
    assert fakes.posted == [] and "ask the assistant" in out[0].summary


def test_untracked_deleted_and_total():
    fakes = Fakes()
    out, _ = run([stale("tv/A"), stale("anime/B")], Tracking(), fakes)
    assert fakes.deleted == [(ROOT, "tv/A"), (ROOT, "anime/B")]
    removed = [f for f in out if f.key.startswith("downloads:removed:")]
    assert len(removed) == 2 and all(f.once and f.severity == "info" for f in removed)
    total = [f for f in out if f.key.startswith("downloads:recovered:")]
    assert len(total) == 1 and "4.0 GB" in total[0].summary and "2 stale" in total[0].summary


def test_delete_refused_warns():
    fakes = Fakes(delete_result={"deleted": False, "reason": "changed 0.1 days ago (minimum 7)"})
    out, _ = run([stale("tv/A")], Tracking(), fakes)
    assert [f.key for f in out] == [f"downloads:refused:{ROOT}/tv/A"]
    assert out[0].severity == "warning" and "changed 0.1 days" in out[0].summary


def test_delete_error_warns():
    fakes = Fakes(delete_result=OSError("ssh exit 255"))
    out, _ = run([stale("tv/A")], Tracking(), fakes)
    assert out[0].key == f"downloads:refused:{ROOT}/tv/A" and "ssh exit 255" in out[0].summary


def test_delete_off_would_delete():
    fakes = Fakes()
    out, _ = run([stale("tv/A")], Tracking(), fakes, downloads_delete=False)
    assert fakes.deleted == [] and "would be deleted" in out[0].summary


def test_ask_text_length_and_choices():
    rec = dict(REC, statusMessages=[{"messages": ["x" * 80] * 50}])
    s = stale("tv/" + "N" * 200)
    text = cleanup.ask_text(s, "sonarr_anime", rec, cfg())
    assert len(text) <= 2000 and text.startswith("<@123>")
    for label in ("Import", "Remove, blocklist and search again", "Remove only", "Leave it"):
        assert label in text
    for tool in ("mcp__sonarr_anime__get_manual_import_candidates", "mcp__sonarr_anime__import_files",
                 "mcp__sonarr_anime__remove_queue_item"):
        assert tool in text
    assert "77" in text and "SABnzbd_nzo_abc" in text
