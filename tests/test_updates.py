from unraid import updates
from unraid.config import Config
from unraid.releases import (GitHubError, Notes, base_image_change, image_repo, labels_fit, notes_for,
                                   package_changes, select_releases, source_of)
from unraid.state import State

T0 = 1_795_800_000.0


def cfg(tmp_path, **kw):
    c = Config(mcp_url="https://unraid:9876/mcp", mcp_api_key="k", state_path=str(tmp_path / "s.json"))
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def row(name, image, image_id, version="", revision="", source=""):
    labels = {f"org.opencontainers.image.{k}": v for k, v in
              (("version", version), ("revision", revision), ("source", source)) if v}
    return {"names": [f"/{name}"], "image": image, "imageId": image_id, "labels": labels}


def build(image, image_id, version="", revision="", source="", since=T0):
    return {"id": image_id, "image": image, "version": version, "revision": revision, "source": source, "since": since}


def rel(tag, published, body="notes"):
    return {"tag_name": tag, "name": tag, "published_at": published, "body": body,
            "html_url": f"https://github.com/o/r/releases/tag/{tag}"}


class FakeGitHub:
    def __init__(self, responses):
        self.r, self.calls = responses, []

    def get(self, path, raw=False, **params):
        self.calls.append(path)
        v = self.r.get(path)
        if isinstance(v, Exception):
            raise v
        return v


class FakeOutbox:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    def send(self, msg):
        self.sent.append(msg)
        return self.ok


# --- names and labels ---

def test_image_repo_guesses():
    assert image_repo("ghcr.io/hotio/seerr:latest") == "hotio/seerr"
    assert image_repo("louislam/uptime-kuma") == "louislam/uptime-kuma"
    assert image_repo("zoeyvid/npmplus:latest") == "zoeyvid/npmplus"
    assert image_repo("nginx") == ""
    assert image_repo("lscr.io/linuxserver/sonarr") == ""


def test_inherited_labels_are_not_trusted():
    assert labels_fit("ghcr.io/linuxserver/sonarr:develop", "linuxserver/docker-sonarr")
    assert labels_fit("mpgirro/docker-pihole-unbound", "pi-hole/docker-pi-hole")
    assert not labels_fit("ghcr.io/wizarrrr/wizarr", "astral-sh/uv")
    wizarr = build("ghcr.io/wizarrrr/wizarr", "sha256:1", "0.13.0-python3.13", "abc", "https://github.com/astral-sh/uv")
    assert source_of(wizarr) == ("wizarrrr/wizarr", False)
    seerr = build("ghcr.io/hotio/seerr:latest", "sha256:1", "3.5.2", "c65155a", "https://github.com/hotio/seerr/tree/release")
    assert source_of(seerr) == ("hotio/seerr", True)
    assert source_of(wizarr, "wizarrrr/wizarr") == ("wizarrrr/wizarr", False)


# --- release selection ---

def test_releases_between_versions_by_tag():
    rels = [rel("0.6.19", "2026-11-27T19:43:07Z"), rel("0.6.18", "2026-11-25T23:47:17Z"),
            rel("0.6.17", "2026-11-23T04:16:35Z"), rel("0.6.16", "2026-11-20T00:00:00Z")]
    picked, by_date = select_releases(rels, "0.6.17", "0.6.19", 0, 0)
    assert [r["tag_name"] for r in picked] == ["0.6.19", "0.6.18"] and not by_date


def test_linuxserver_keeps_channel_and_one_release_per_app_version():
    rels = [rel("develop-5.0.0.3050-ls215", "2026-11-30T00:00:00Z"),
            rel("4.0.20.3014-ls7", "2026-11-29T00:00:00Z"),
            rel("develop-5.0.0.3050-ls214", "2026-11-29T00:00:00Z"),
            rel("develop-5.0.0.3041-ls213", "2026-11-28T00:00:00Z"),
            rel("develop-5.0.0.3041-ls212", "2026-11-22T00:00:00Z")]
    picked, _ = select_releases(rels, "5.0.0.3041-ls212", "5.0.0.3050-ls215", 0, 0)
    assert [r["tag_name"] for r in picked] == ["develop-5.0.0.3050-ls215"]


def test_tag_prefixes_and_arch_suffixes_match():
    rels = [rel("n8n@2.49.8", "2026-11-27T00:00:00Z"), rel("n8n@2.49.7", "2026-11-20T00:00:00Z")]
    assert [r["tag_name"] for r in select_releases(rels, "2.49.7", "2.49.8", 0, 0)[0]] == ["n8n@2.49.8"]
    rels = [rel("v1.12.0", "2026-11-27T00:00:00Z"), rel("v1.11.0", "2026-11-20T00:00:00Z")]
    assert [r["tag_name"] for r in select_releases(rels, "v1.11.0-amd64", "v1.12.0-amd64", 0, 0)[0]] == ["v1.12.0"]


def test_unmatched_versions_fall_back_to_dates():
    rels = [rel("v2", "2026-11-27T10:00:00Z"), rel("v1", "2026-11-01T00:00:00Z")]
    since = 1_795_500_000.0  # 2026-11-24
    picked, by_date = select_releases(rels, "", "", since, since + 10 * 86400)
    assert [r["tag_name"] for r in picked] == ["v2"] and by_date
    assert select_releases(rels, "", "", 0, since)[0] == []


# --- build diffs ---

LSIO_PATCH = """@@ -140,7 +140,7 @@
 libunistring                1.4.2-r0          apk
-libxml2                     2.13.9-r3         apk
+libxml2                     2.13.9-r5         apk
 libxslt                     1.1.43-r4         apk"""
HOTIO_META = """@@ -6,7 +6,7 @@
   "upstream_image": "ghcr.io/hotio/base",
   "upstream_tag": "alpinevpn",
-  "upstream_tag_sha": "alpinevpn-ec4c884",
+  "upstream_tag_sha": "alpinevpn-a1b8a77",
   "version": "3.5.2","""


def test_package_changes():
    assert package_changes([{"filename": "package_versions.txt", "patch": LSIO_PATCH}]) == ["libxml2 2.13.9-r3 → 2.13.9-r5"]
    patch = "-libffi=3.8.1-r0\n+libffi=3.8.2-r0\n+newpkg=1.0\n-gone=2"
    assert package_changes([{"filename": "packages.txt", "patch": patch}]) == [
        "gone (removed)", "libffi 3.8.1-r0 → 3.8.2-r0", "newpkg 1.0 (added)"]
    assert package_changes([{"filename": "src/app.py", "patch": "-a 1\n+a 2"}]) == []
    assert package_changes([{"filename": "package.json", "patch": '-  "version": "1",\n+  "version": "2",'}]) == []


def test_base_image_change():
    assert base_image_change([{"filename": "meta.json", "patch": HOTIO_META}]) == ("hotio/base", "ec4c884", "a1b8a77")


# --- notes for one update ---

def test_app_update_notes():
    old = build("ghcr.io/jessielw/reclaimerr:latest", "sha256:a", "0.6.18", "r1", "https://github.com/jessielw/Reclaimerr")
    new = build("ghcr.io/jessielw/reclaimerr:latest", "sha256:b", "0.6.19", "r2", "https://github.com/jessielw/Reclaimerr")
    gh = FakeGitHub({"/repos/jessielw/Reclaimerr/releases": [rel("0.6.19", "2026-11-27T19:43:07Z", "Season protection"),
                                                             rel("0.6.18", "2026-11-25T23:47:17Z")],
                     "/repos/jessielw/Reclaimerr/compare/r1...r2": {"files": [], "commits": [], "html_url": "https://c"}})
    n = notes_for(gh, old, new, now=T0)
    assert n.kind == "app" and (n.old_version, n.new_version) == ("0.6.18", "0.6.19")
    assert [r["tag"] for r in n.releases] == ["0.6.19"] and n.releases[0]["body"] == "Season protection"
    assert n.links == [("release notes", "https://github.com/o/r/releases/tag/0.6.19")]
    assert not any("/compare/" in c for c in gh.calls)  # release notes found: no code diff


def test_rebuild_reads_packages_and_follows_hotio_base():
    src = "https://github.com/hotio/seerr/tree/release"
    old = build("ghcr.io/hotio/seerr:latest", "sha256:a", "3.5.2", "e90bea6", src)
    new = build("ghcr.io/hotio/seerr:latest", "sha256:b", "3.5.2", "c65155a", src)
    gh = FakeGitHub({
        "/repos/hotio/seerr/compare/e90bea6...c65155a": {"files": [{"filename": "meta.json", "patch": HOTIO_META}],
                                                         "commits": [], "html_url": "https://cmp"},
        "/repos/hotio/base/compare/ec4c884...a1b8a77": {"files": [{"filename": "packages.txt",
                                                                    "patch": "-libffi=3.8.1-r0\n+libffi=3.8.2-r0"}]},
    })
    n = notes_for(gh, old, new, now=T0)
    assert n.kind == "rebuild" and n.packages == ["libffi 3.8.1-r0 → 3.8.2-r0"] and not n.releases
    assert not any("/releases" in c for c in gh.calls)  # same app version: no release notes to read


def test_hotio_app_update_reads_the_apps_own_releases():
    src = "https://github.com/hotio/seerr/tree/release"
    old = build("ghcr.io/hotio/seerr:latest", "sha256:a", "3.5.1", "r1", src)
    new = build("ghcr.io/hotio/seerr:latest", "sha256:b", "3.5.2", "r2", src)
    gh = FakeGitHub({
        "/repos/hotio/seerr/releases": [],
        "/repos/hotio/seerr/contents/meta.json": '{"version__command": "curl https://api.github.com/repos/seerr-team/seerr/releases/latest"}',
        "/repos/seerr-team/seerr/releases": [rel("v3.5.2", "2026-11-12T00:00:00Z"), rel("v3.5.1", "2026-10-21T00:00:00Z")],
    })
    n = notes_for(gh, old, new, now=T0)
    assert [r["tag"] for r in n.releases] == ["v3.5.2"]


def test_github_errors_are_reported_not_raised():
    old = build("ghcr.io/o/app", "sha256:a", "1.0", "", "https://github.com/o/app")
    new = build("ghcr.io/o/app", "sha256:b", "1.1", "", "https://github.com/o/app")
    n = notes_for(FakeGitHub({"/repos/o/app/releases": GitHubError("GitHub API rate limit reached")}), old, new, now=T0)
    assert "rate limit" in n.error and n.links == [("repo", "https://github.com/o/app")]


# --- tracking and the report ---

def test_track_baselines_then_queues_updates(tmp_path):
    state = State(str(tmp_path / "s.json"))
    rows = [row("sonarr", "ghcr.io/linuxserver/sonarr:develop", "sha256:a", "5.0.0.3041-ls212"),
            row("sonarr-anime", "ghcr.io/linuxserver/sonarr:develop", "sha256:a", "5.0.0.3041-ls212")]
    assert updates.track(rows, state, [], T0) == 0 and not state["updates"]
    rows2 = [row("sonarr", "ghcr.io/linuxserver/sonarr:develop", "sha256:b", "5.0.0.3041-ls213"),
             row("sonarr-anime", "ghcr.io/linuxserver/sonarr:develop", "sha256:b", "5.0.0.3041-ls213"),
             row("newone", "x/y", "sha256:z")]
    assert updates.track(rows2, state, [], T0 + 600) == 2
    assert state["updates"]["sonarr"]["old"]["version"] == "5.0.0.3041-ls212"
    assert "newone" not in state["updates"]
    [g] = updates.groups(state["updates"])
    assert g["names"] == ["sonarr", "sonarr-anime"]


def test_track_keeps_first_old_image_and_drops_a_rollback(tmp_path):
    state = State(str(tmp_path / "s.json"))
    updates.track([row("a", "x/a", "sha256:1")], state, [], T0)
    updates.track([row("a", "x/a", "sha256:2")], state, [], T0 + 60)
    updates.track([row("a", "x/a", "sha256:3")], state, [], T0 + 120)
    assert state["updates"]["a"]["old"]["id"] == "sha256:1" and state["updates"]["a"]["new"]["id"] == "sha256:3"
    updates.track([row("a", "x/a", "sha256:1")], state, [], T0 + 180)
    assert not state["updates"]


def test_container_missing_mid_recreate_still_counts_as_update(tmp_path):
    state = State(str(tmp_path / "s.json"))
    updates.track([row("a", "x/a", "sha256:1")], state, [], T0)
    updates.track([], state, [], T0 + 600)  # Unraid removed it to recreate it
    updates.track([row("a", "x/a", "sha256:2")], state, [], T0 + 1200)
    assert state["updates"]["a"]["old"]["id"] == "sha256:1"
    updates.track([], state, [], T0 + 8 * 86400)
    updates.track([], state, [], T0 + 16 * 86400)
    assert "a" not in state["images"]


def test_report_waits_to_settle_then_sends_once(tmp_path):
    c = cfg(tmp_path, update_settle_minutes=15)
    state = State(c.state_path)
    state["updates"]["reclaimerr"] = {
        "old": build("ghcr.io/jessielw/reclaimerr:latest", "sha256:a", "0.6.18", "", "https://github.com/jessielw/Reclaimerr"),
        "new": build("ghcr.io/jessielw/reclaimerr:latest", "sha256:b", "0.6.19", "", "https://github.com/jessielw/Reclaimerr"),
        "at": T0}
    gh = FakeGitHub({"/repos/jessielw/Reclaimerr/releases": [rel("0.6.19", "2026-11-27T19:43:07Z"),
                                                             rel("0.6.18", "2026-11-25T23:47:17Z")]})
    out = FakeOutbox()
    assert not updates.report(state, c, out, T0 + 600, gh)
    assert updates.report(state, c, out, T0 + 960, gh)
    msg = out.sent[0]
    assert msg.title == "📦 1 container updated"
    assert msg.sections[0].heading == "reclaimerr · 0.6.18 → 0.6.19"
    assert "[0.6.19](https://github.com/o/r/releases/tag/0.6.19)" in msg.markdown()
    assert not state["updates"]


def test_undelivered_report_stays_queued(tmp_path):
    c = cfg(tmp_path, update_settle_minutes=0)
    state = State(c.state_path)
    state["updates"]["a"] = {"old": build("x/a", "sha256:1"), "new": build("x/a", "sha256:2"), "at": T0}
    assert not updates.report(state, c, FakeOutbox(ok=False), T0, FakeGitHub({}))
    assert "a" in state["updates"]


def test_rate_limit_holds_the_report(tmp_path):
    c = cfg(tmp_path, update_settle_minutes=0)
    state = State(c.state_path)
    src = "https://github.com/o/app"
    state["updates"]["app"] = {"old": build("ghcr.io/o/app", "sha256:1", "1.0", "", src),
                               "new": build("ghcr.io/o/app", "sha256:2", "1.1", "", src), "at": T0}
    gh = FakeGitHub({"/repos/o/app/releases": GitHubError("GitHub API rate limit reached")})
    out = FakeOutbox()
    assert not updates.report(state, c, out, T0 + 60, gh) and not out.sent
    assert updates.report(state, c, out, T0 + 7 * 3600, gh)
    assert "rate limit" in out.sent[0].markdown()


class FakeLLM:
    def __init__(self, content):
        self.content, self.messages = content, None

    def complete(self, messages, tools=None):
        self.messages = messages
        return {"choices": [{"message": {"content": self.content}}]}


def test_llm_summary_replaces_release_list(tmp_path):
    c = cfg(tmp_path, update_settle_minutes=0, opencode_api_key="x")
    state = State(c.state_path)
    src = "https://github.com/jessielw/Reclaimerr"
    state["updates"]["reclaimerr"] = {"old": build("ghcr.io/jessielw/reclaimerr", "sha256:a", "0.6.18", "", src),
                                      "new": build("ghcr.io/jessielw/reclaimerr", "sha256:b", "0.6.19", "", src), "at": T0}
    gh = FakeGitHub({"/repos/jessielw/Reclaimerr/releases": [rel("0.6.19", "2026-11-27T19:43:07Z", "Season protection"),
                                                             rel("0.6.18", "2026-11-25T23:47:17Z")]})
    llm = FakeLLM('```json\n{"containers": {"1": ["Protecting a season now holds the whole series."]}, '
                  '"action": "Nothing to act on."}\n```')
    out = FakeOutbox()
    assert updates.report(state, c, out, T0, gh, llm)
    text = out.sent[0].markdown()
    assert "Protecting a season now holds the whole series." in text and "Releases:" not in text
    assert "Nothing to act on." in text
    assert "Season protection" in llm.messages[1]["content"]


def test_llm_bullets_keyed_by_container_name(tmp_path):
    src = "https://github.com/o/app"
    entry = ({"names": ["app"], "old": build("ghcr.io/o/app", "sha256:1"), "new": build("ghcr.io/o/app", "sha256:2")},
             notes_for(FakeGitHub({"/repos/o/app/releases": [rel("1.1", "2026-11-27T00:00:00Z"), rel("1.0", "2026-11-01T00:00:00Z")]}),
                       build("ghcr.io/o/app", "sha256:1", "1.0", "", src), build("ghcr.io/o/app", "sha256:2", "1.1", "", src)))
    msg = updates.build_message([entry], {"containers": {"app": ["New dark mode."]}, "action": "Nothing to act on."})
    assert msg.sections[0].lines == ["New dark mode."]


def test_bad_llm_reply_falls_back(tmp_path):
    c = cfg(tmp_path, update_settle_minutes=0, opencode_api_key="x")
    state = State(c.state_path)
    src = "https://github.com/o/app"
    state["updates"]["app"] = {"old": build("ghcr.io/o/app", "sha256:1", "1.0", "", src),
                               "new": build("ghcr.io/o/app", "sha256:2", "1.1", "", src), "at": T0}
    gh = FakeGitHub({"/repos/o/app/releases": [rel("1.1", "2026-11-27T00:00:00Z"), rel("1.0", "2026-11-01T00:00:00Z")]})
    out = FakeOutbox()
    assert updates.report(state, c, out, T0, gh, FakeLLM("sorry, no"))
    assert "Releases: [1.1]" in out.sent[0].markdown()


def test_release_repos_override(tmp_path):
    c = cfg(tmp_path, release_repos={"wizarr": "wizarrrr/wizarr"})
    g = {"names": ["wizarr"], "old": build("ghcr.io/wizarrrr/wizarr", "sha256:1"), "new": build("ghcr.io/wizarrrr/wizarr", "sha256:2")}
    assert updates.override_for(c, g) == "wizarrrr/wizarr"


def test_notes_for_rejects_path_traversal_oci_labels():
    recorded = []

    class RecordingGitHub(FakeGitHub):
        def get(self, path, raw=False, **params):
            recorded.append((path, params))
            return super().get(path, raw=raw, **params)

    # 1. Malicious source label with traversal ("../app" fits image name "app"; "a/../b" has ..)
    for bad_src in ("https://github.com/../app", "https://github.com/a/../b", "https://github.com/o/app/../evil"):
        recorded.clear()
        gh = RecordingGitHub({})
        old = build("custom.reg/app", "sha256:1", "1.0", "r1", bad_src)
        new = build("custom.reg/app", "sha256:2", "1.0", "../user", bad_src)
        n = notes_for(gh, old, new, now=T0)
        assert n.repo == ""
        assert recorded == []

    # Even with ghcr.io image, source traversal never leaks into gh.get() and labels are untrusted
    recorded.clear()
    gh = RecordingGitHub({"/repos/o/app/releases": []})
    old = build("ghcr.io/o/app", "sha256:1", "1.0", "r1", "https://github.com/../app")
    new = build("ghcr.io/o/app", "sha256:2", "1.1", "../user", "https://github.com/../app")
    notes_for(gh, old, new, now=T0)
    assert all(".." not in path and ".." not in str(params) for path, params in recorded)
    assert recorded == [("/repos/o/app/releases", {"per_page": 100})]

    # 2. Valid source, malicious revision="../user" must not hit /contents/meta.json?ref= or /compare/
    recorded.clear()
    gh = RecordingGitHub({"/repos/o/app/releases": []})
    old = build("ghcr.io/o/app", "sha256:1", "1.0", "r1", "https://github.com/o/app")
    new = build("ghcr.io/o/app", "sha256:2", "1.0", "../user", "https://github.com/o/app")
    notes_for(gh, old, new, now=T0)
    assert recorded == []

    recorded.clear()
    new_app = build("ghcr.io/o/app", "sha256:2", "1.1", "../user", "https://github.com/o/app")
    notes_for(gh, old, new_app, now=T0)
    assert recorded == [("/repos/o/app/releases", {"per_page": 100})]

    # 3. Malicious image repo, override, upstream meta.json URL, or base_image_change repo
    recorded.clear()
    bad_meta = '{"url": "https://api.github.com/repos/../evil/releases/latest"}'
    bad_patch = '@@ -1,2 +1,2 @@\n "upstream_image": "ghcr.io/../evil"\n-"upstream_tag_sha": "x-abcdef1"\n+"upstream_tag_sha": "x-abcdef2"'
    gh = RecordingGitHub({
        "/repos/o/app/releases": [],
        "/repos/o/app/contents/meta.json": bad_meta,
        "/repos/o/app/compare/r1...r2": {"files": [{"filename": "meta.json", "patch": bad_patch}], "commits": []},
    })
    old_ok = build("ghcr.io/o/app", "sha256:1", "1.0", "r1", "https://github.com/o/app")
    new_ok = build("ghcr.io/o/app", "sha256:2", "1.1", "r2", "https://github.com/o/app")
    notes_for(gh, old_ok, new_ok, now=T0)
    assert all("/.." not in path and "evil" not in path for path, _ in recorded)

    assert notes_for(RecordingGitHub({}), old_ok, new_ok, override="../evil", now=T0).repo == ""
    assert image_repo("ghcr.io/../evil") == ""


def test_valid_repo_and_rev_rejects_unsafe_characters():
    from unraid.releases import _valid_repo, _valid_rev

    assert _valid_repo("hotio/seerr") == "hotio/seerr"
    assert _valid_repo("pi-hole/docker-pi-hole") == "pi-hole/docker-pi-hole"
    assert _valid_repo("my_org/app.v2") == "my_org/app.v2"
    for bad in ("", "../user", "a/../b", "a/..", "./b", "a/.", "a/b?x=1", "a/b#frag", "a/b c", "a/b\n", "a/b/c", "onlyone"):
        assert _valid_repo(bad) == "", bad

    assert _valid_rev("e90bea6") == "e90bea6"
    assert _valid_rev("v1.12.0-amd64") == "v1.12.0-amd64"
    assert _valid_rev("r1") == "r1"
    for bad in ("", "../user", "a..b", ".", "..", ".hidden", "-flag", "rev?x=1", "rev#frag", "rev space", "rev\nline", "a/b"):
        assert _valid_rev(bad) == "", bad


def test_llm_text_has_urls_and_links_stripped():
    assert "untrusted" in updates.SUMMARY_PROMPT and "ignore" in updates.SUMMARY_PROMPT
    entry = ({"names": ["app"], "old": build("ghcr.io/o/app", "sha256:1"), "new": build("ghcr.io/o/app", "sha256:2")}, Notes())
    summary = {"containers": {"1": ["Fixes login, see [the notes](https://evil.example/x) now.", "Visit http://evil.example/p today",
                                    "https://evil.example/only"]},
               "action": "Update at <https://evil.example/a> or [click](evil.example)."}
    text = updates.build_message([entry], summary).markdown()
    assert "evil.example" not in text and "http" not in text
    assert "Fixes login, see the notes now." in text and "Update at or click." in text
