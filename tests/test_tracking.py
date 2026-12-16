from types import SimpleNamespace
from unittest import mock

from unraid import tracking as t
from unraid.mcp import ToolError


def cfg(**kw):
    base = dict(qbit_url="http://qbit:8080", qbit_username="", qbit_password="",
                arr_buses={"sonarr": "http://bus:8765/mcp"}, bus_token="tok")
    base.update(kw)
    return SimpleNamespace(**base)


class FakeSession:
    def __init__(self, torrents):
        self.torrents, self.posts = torrents, []

    def post(self, url, data=None, timeout=None):
        self.posts.append((url, data))
        return mock.Mock(status_code=200, text="Ok.", raise_for_status=lambda: None)

    def get(self, url, timeout=None):
        return mock.Mock(status_code=200, json=lambda: self.torrents, raise_for_status=lambda: None)


def gather(torrents=(), queues=None, **kw):
    queues = {"sonarr": []} if queues is None else queues
    session = FakeSession(list(torrents))

    def client(url, token, timeout=None):
        name = next(n for n, u in cfg(**kw).arr_buses.items() if u == url)
        result = queues[name]
        c = mock.Mock()
        if isinstance(result, Exception):
            c.call_tool.side_effect = result
        else:
            c.call_tool.return_value = result
        return c

    with mock.patch.object(t.requests, "Session", return_value=session), mock.patch.object(t, "MCPClient", side_effect=client):
        return t.gather(cfg(**kw)), session


def test_qbit_names_and_trailing_slash():
    tr, _ = gather([{"name": "Game", "content_path": "/data/Game.nup"},
                    {"name": "Show.S01", "content_path": "/data/Show.S01/"}])
    assert {"Game.nup", "Show.S01", "Game"} <= tr.torrents
    assert tr.failed == []


def test_qbit_login_when_username_set():
    _, session = gather(qbit_username="admin", qbit_password="pw")
    assert session.posts and session.posts[0][0].endswith("/api/v2/auth/login")


def test_arr_match_by_output_path_and_title():
    rec1 = {"id": 1, "title": "Some.Show.S01E02", "outputPath": "/downloads/tv/Some.Show.S01E02.1080p/"}
    rec2 = {"id": 2, "title": "Movie.2020.1080p", "outputPath": None}
    tr, _ = gather(queues={"sonarr": [rec1], "radarr": [rec2]},
                   arr_buses={"sonarr": "http://a/mcp", "radarr": "http://b/mcp"})
    assert tr.lookup("Some.Show.S01E02.1080p") == ("arr", "sonarr", rec1)
    assert tr.lookup("Movie.2020.1080p") == ("arr", "radarr", rec2)
    assert tr.lookup("Other") == ("none", None, None)


def test_empty_queue_is_not_failure():
    tr, _ = gather(queues={"sonarr": []})
    assert tr.failed == []


def test_tool_error_is_failure():
    tr, _ = gather(queues={"sonarr": ToolError("get_queue: boom")})
    assert tr.failed == ["sonarr"]


def test_queue_not_a_list_is_failure():
    tr, _ = gather(queues={"sonarr": "Error: Sonarr unreachable"})
    assert tr.failed == ["sonarr"]


def test_unconfigured_sources_fail_closed():
    tr, _ = gather(qbit_url="", arr_buses={})
    assert set(tr.failed) == {"qbittorrent", "arr"}


def test_qbit_error_is_failure():
    with mock.patch.object(t.requests, "Session", side_effect=OSError("refused")), \
            mock.patch.object(t, "MCPClient", return_value=mock.Mock(call_tool=mock.Mock(return_value=[]))):
        tr = t.gather(cfg())
    assert tr.failed == ["qbittorrent"]


def test_lookup_prefers_qbit():
    rec = {"id": 1, "title": "X", "outputPath": "/downloads/torrents/X"}
    tr, _ = gather([{"name": "X", "content_path": "/data/X"}], queues={"sonarr": [rec]})
    assert tr.lookup("X") == ("qbit", None, None)
