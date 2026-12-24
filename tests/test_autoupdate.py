from types import SimpleNamespace

from unraid import autoupdate, userscripts
from unraid.state import State

CFG = SimpleNamespace(userscripts_enabled=True)


def image(updated=(), error=None, broken=(), name="ghcr.io/x/radarr"):
    return {"image": name, "containers": ["radarr", "radarr4k"], "updated": list(updated), "error": error,
            "broken": list(broken)}


def result(*images, skipped=None, configured=True):
    return {"configured": configured, "skipped": skipped, "images": list(images)}


def state():
    return State("/nonexistent/state.json")


def run(st, res, cfg=CFG):
    def call():
        if isinstance(res, Exception):
            raise res
        return res
    return autoupdate.run(cfg, st, call)


def test_success_and_nothing_to_do_are_silent():
    st = state()
    assert run(st, result(image(updated=["radarr", "radarr4k"]))) == []
    assert run(st, result(image())) == []
    assert run(st, result(configured=False)) == []


def test_not_called_without_ssh():
    def call():
        raise AssertionError("must not connect")
    assert autoupdate.run(SimpleNamespace(userscripts_enabled=False), state(), call) == []


def test_refused_download_alerts_only_after_an_hour_then_clears():
    st = state()
    bad = result(image(error="toomanyrequests"))
    for _ in range(autoupdate.ALERT_AFTER - 1):
        assert run(st, bad) == []
    [f] = run(st, bad)
    assert f.key == "autoupdate:ghcr.io/x/radarr" and f.severity == "warning"
    assert "toomanyrequests" in f.summary and "radarr, radarr4k" in f.summary
    assert run(st, result(image())) == []
    assert run(st, bad) == []  # counts from zero again


def test_broken_container_alerts_at_once():
    [f] = run(state(), result(image(error="radarr4k no longer exists", broken=["radarr4k"])))
    assert f.severity == "error" and "radarr4k" in f.summary


def test_known_problem_is_kept_when_a_cycle_cannot_check():
    st = state()
    run(st, result(image(error="gone", broken=["radarr"])))
    assert len(run(st, userscripts.ReportError("ssh exit 255"))) == 1
    assert len(run(st, result(skipped="the appdata backup is running"))) == 1
    assert run(st, result(image())) == []


def test_image_dropped_from_the_list_is_forgotten():
    st = state()
    run(st, result(image(error="gone", broken=["radarr"])))
    assert run(st, result(image(name="ghcr.io/x/sonarr"))) == []


def test_garbage_reply_is_ignored():
    assert run(state(), {"error": "unknown command"}) == []
    assert run(state(), []) == []
