"""What changed inside an updated container image, from GitHub.

An image's labels (org.opencontainers.image.*) name the repo that built it (source), the app version
it carries (version) and the build commit (revision). From the labels before and after an update:

- app update: the releases between the two versions (by tag, or by date when tags don't match).
  linuxserver.io images publish one release per rebuild; only the newest per app version is kept.
  hotio images publish none: their meta.json names the app's repo, whose releases are used instead.
- rebuild (same app version, e.g. 5.0.0.3041-ls212 -> -ls213), or no release found: the OS packages
  (and, without releases, the commit messages) that changed between the two build commits (package_versions.txt, packages.txt), following a hotio base-image bump once.

Labels inherited from a base image (source repo unrelated to the image's name) are ignored, and the
repo is guessed from the image name, as it is for images without labels.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

import requests

log = logging.getLogger(__name__)

API = "https://api.github.com"
OCI = "org.opencontainers.image."
NOT_VERSIONS = {"", "latest", "master", "main", "develop", "dev", "nightly", "edge", "beta", "stable", "release"}
BUILD_SUFFIX = re.compile(r"-ls\d+$")  # linuxserver.io build number
MAX_RELEASES = 10
MAX_BODY = 3000
MAX_COMMITS = 15
UPSTREAM_RE = re.compile(r"api\.github\.com/repos/([\w.-]+/[\w.-]+)/releases")
BASE_IMAGE_RE = re.compile(r'"upstream_image":\s*"ghcr\.io/([\w.-]+/[\w.-]+)"')
BASE_SHA_RE = re.compile(r'^([-+])\s*"upstream_tag_sha":\s*"[^"]*-([0-9a-f]{7,40})"', re.M)
BOT_COMMIT = re.compile(r"(?i)^(bot updating|modified: |merge |update (package|dependenc)|chore\(deps)")
# Package lists that image repos keep in git: linuxserver.io package_versions.txt, hotio packages.txt
PACKAGE_FILES = re.compile(r"(^|/)(package_versions|packages)\.txt$")


class GitHubError(RuntimeError):
    pass


class GitHub:
    """Unauthenticated GitHub allows 60 API calls an hour; a token (no scopes needed) allows 5,000."""

    def __init__(self, token: str = "", timeout: float = 20.0):
        self.http = requests.Session()
        self.http.headers.update({"Accept": "application/vnd.github+json", "User-Agent": "unraid-health",
                                  "X-GitHub-Api-Version": "2022-11-28"})
        if token:
            self.http.headers["Authorization"] = f"Bearer {token}"
        self.timeout = timeout
        self.cache: dict = {}

    def get(self, path: str, raw: bool = False, **params):
        """JSON (or raw file text), None for 404/422 (no such repo, commit or file)."""
        key = (path, raw, tuple(sorted(params.items())))
        if key in self.cache:
            return self.cache[key]
        headers = {"Accept": "application/vnd.github.raw"} if raw else {}
        r = self.http.get(API + path, params=params, headers=headers, timeout=self.timeout)
        if r.status_code in (404, 422):
            value = None
        elif r.status_code in (403, 429) and (r.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in r.text.lower()):
            hint = "" if "Authorization" in self.http.headers else "; set RELEASES_GITHUB_TOKEN"
            raise GitHubError(f"GitHub API rate limit reached{hint}")
        elif r.status_code >= 400:
            raise GitHubError(f"GitHub {path}: HTTP {r.status_code}")
        else:
            value = r.text if raw else r.json()
        self.cache[key] = value
        return value


@dataclass
class Notes:
    repo: str = ""
    kind: str = "image"  # app | rebuild | image (no usable version)
    old_version: str = ""
    new_version: str = ""
    releases: list[dict] = field(default_factory=list)  # {"tag", "name", "url", "body"}, newest first
    by_date: bool = False  # releases picked by publish date, not by version tag
    packages: list[str] = field(default_factory=list)  # "libxml2 2.13.9-r3 → 2.13.9-r5"
    commits: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)  # (label, url)
    error: str = ""


# --- names ---

_REPO_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _valid_repo(repo: str) -> str:
    """Validate GitHub owner/name has safe segments with no traversal, query, fragment, or whitespace."""
    if not isinstance(repo, str) or not repo or ".." in repo or any(c.isspace() for c in repo):
        return ""
    parts = repo.split("/")
    if len(parts) != 2 or not all(_REPO_PART_RE.fullmatch(p) for p in parts):
        return ""
    return repo


def _valid_rev(rev: str) -> str:
    """Validate a git SHA/tag/ref has only safe path characters (no traversal, query, fragment, or whitespace)."""
    if not isinstance(rev, str) or not rev or ".." in rev:
        return ""
    return rev if _REV_RE.fullmatch(rev) else ""


def github_repo(url: str) -> str:
    if ".." in (url or ""):
        return ""
    m = re.match(r"https?://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[/#?]|$)", url or "")
    return _valid_repo(f"{m[1]}/{m[2]}") if m else ""


def image_name(image: str) -> str:
    """ghcr.io/hotio/seerr:latest -> seerr"""
    return image.split("@")[0].rsplit("/", 1)[-1].split(":")[0]


def image_repo(image: str) -> str:
    """The usual GitHub repo for a ghcr.io or Docker Hub image: owner/name."""
    parts = image.split("@")[0].split("/")
    host = parts[0] if len(parts) > 2 or (len(parts) == 2 and ("." in parts[0] or ":" in parts[0])) else "docker.io"
    if host != "docker.io":
        parts = parts[1:]
    if host not in ("ghcr.io", "docker.io") or len(parts) != 2 or parts[0] == "library":
        return ""
    return _valid_repo(f"{parts[0]}/{parts[1].split(':')[0]}")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower()).removeprefix("docker")


def labels_fit(image: str, repo: str) -> bool:
    """False when the labels describe another image, e.g. inherited from a base image (astral-sh/uv)."""
    a, b = _norm(image_name(image)), _norm(repo.split("/")[-1])
    return bool(a and b) and (a in b or b in a)


def source_of(build: dict, override: str = "") -> tuple[str, bool]:
    """(owner/repo, whether the build's version/revision labels belong to it)."""
    labelled = github_repo(build.get("source", ""))
    if override:
        clean = _valid_repo(override)
        return clean, bool(clean) and labelled.lower() == clean.lower()
    if labelled and labels_fit(build.get("image", ""), labelled):
        return labelled, True
    return image_repo(build.get("image", "")), False


def version_of(v: str) -> str:
    v = (v or "").strip()
    return "" if v.lower() in NOT_VERSIONS else v


# --- releases ---

def _bare(tag: str) -> str:
    """develop-5.0.0.3041-ls213 -> 5.0.0.3041-ls213, n8n@2.49.8 -> 2.49.8, v3.5.2 -> 3.5.2"""
    return re.sub(r"^\D*", "", tag.rsplit("@", 1)[-1])


def _prefix(tag: str) -> str:
    """The channel part of a tag: "develop-" for develop-5.0.0..., "v" for v3.5.2."""
    m = re.match(r"^\D*", tag)
    return m.group() if m else ""


def _matches(tag: str, version: str) -> bool:
    t, v = _bare(tag), _bare(version)
    return bool(t) and (t == v or v.startswith(t + "-"))  # v1.11.0-amd64 is release v1.11.0


def _app(v: str) -> str:
    return BUILD_SUFFIX.sub("", _bare(v))


def _ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0.0


def select_releases(releases: list[dict] | None, old_v: str, new_v: str, since: float, until: float) -> tuple[list[dict], bool]:
    """Releases after old_v up to new_v, newest first; else those published between since and until.

    Returns (releases, picked_by_date).
    """
    rels = sorted((r for r in releases or [] if not r.get("draft") and r.get("tag_name")),
                  key=lambda r: r.get("published_at") or "", reverse=True)
    new_i = next((i for i, r in enumerate(rels) if new_v and _matches(r["tag_name"], new_v)), None)
    old_i = next((i for i, r in enumerate(rels) if old_v and _matches(r["tag_name"], old_v)), None)
    by_date = not (new_i is not None and old_i is not None and new_i < old_i)
    if not by_date:
        channel = _prefix(rels[new_i]["tag_name"])
        picked = [r for r in rels[new_i:old_i] if _prefix(r["tag_name"]) == channel]
    elif since:
        picked = [r for r in rels if since < _ts(r.get("published_at") or "") <= until]
    else:
        picked = []
    # linuxserver.io: one release per rebuild; keep the newest per app version, skip the old app version
    out, seen = [], {_app(old_v)} if old_v else set()
    for r in picked:
        app = _app(r["tag_name"])
        if app and app in seen:
            continue
        seen.add(app)
        out.append(r)
    return out[:MAX_RELEASES], by_date


# --- build diffs ---

def package_changes(files: list[dict] | None) -> list[str]:
    """Changed lines of package lists (linuxserver package_versions.txt, hotio packages.txt)."""
    old: dict[str, str] = {}
    new: dict[str, str] = {}
    for f in files or []:
        if not PACKAGE_FILES.search(str(f.get("filename", ""))):
            continue
        for line in (f.get("patch") or "").splitlines():
            if line[:1] not in ("+", "-") or line[:3] in ("+++", "---"):
                continue
            body = line[1:].strip()
            if not body or body.startswith("#"):
                continue
            if "=" in body and " " not in body:
                name, _, ver = body.partition("=")
            else:
                parts = body.split()
                if len(parts) < 2:
                    continue
                name, ver = parts[0], parts[1]
            (old if line[0] == "-" else new)[name] = ver
    out = []
    for name in sorted(set(old) | set(new)):
        a, b = old.get(name), new.get(name)
        if a == b:
            continue
        out.append(f"{name} {a} → {b}" if a and b else f"{name} {b} (added)" if b else f"{name} (removed)")
    return out


def base_image_change(files: list[dict] | None) -> tuple[str, str, str] | None:
    """hotio's meta.json: (base repo, old commit, new commit) when the base image changed."""
    for f in files or []:
        if not str(f.get("filename", "")).endswith("meta.json"):
            continue
        patch = f.get("patch") or ""
        repo = BASE_IMAGE_RE.search(patch)
        shas = dict(BASE_SHA_RE.findall(patch))
        if repo and _valid_repo(repo[1]) and shas.get("-") and shas.get("+"):
            return repo[1], shas["-"], shas["+"]
    return None


def commit_subjects(commits: list[dict] | None) -> list[str]:
    subjects = [str((c.get("commit") or {}).get("message") or "").splitlines()[0] for c in commits or []]
    return [s for s in reversed(subjects) if s and not BOT_COMMIT.match(s)][:MAX_COMMITS]


# --- one update ---

def notes_for(gh: GitHub, old: dict, new: dict, override: str = "", now: float = 0.0) -> Notes:
    """What changed between two builds (records from updates.record)."""
    repo, trusted = source_of(new, override)
    n = Notes(repo=repo)
    if trusted:
        n.old_version, n.new_version = version_of(old.get("version", "")), version_of(new.get("version", ""))
    if not repo:
        return n
    ov, nv = n.old_version, n.new_version
    same_app = bool(ov and nv) and _app(ov) == _app(nv)
    n.kind = "rebuild" if same_app else "app" if nv else "image"
    try:
        if not same_app:
            notes_repo, releases = repo, gh.get(f"/repos/{repo}/releases", per_page=100)
            new_rev = _valid_rev(new.get("revision", ""))
            if releases == [] and trusted and new_rev:  # a wrapper repo (hotio) names the app's repo
                meta = gh.get(f"/repos/{repo}/contents/meta.json", raw=True, ref=new_rev)
                m = UPSTREAM_RE.search(meta or "")
                upstream = _valid_repo(m[1]) if m else ""
                if upstream:
                    notes_repo, releases = upstream, gh.get(f"/repos/{upstream}/releases", per_page=100)
            picked, n.by_date = select_releases(releases, ov, nv, float(old.get("since") or 0), now)
            n.releases = [{"tag": r["tag_name"], "name": r.get("name") or r["tag_name"], "url": r.get("html_url", ""),
                           "body": (r.get("body") or "")[:MAX_BODY]} for r in picked]
            if len(picked) == 1:
                n.links.append(("release notes", picked[0].get("html_url") or f"https://github.com/{notes_repo}/releases"))
            elif picked:
                n.links.append(("release notes", f"https://github.com/{notes_repo}/releases"))
        ro, rn = (_valid_rev(old.get("revision", "")), _valid_rev(new.get("revision", ""))) if trusted else ("", "")
        if ro and rn and ro != rn and (same_app or not n.releases):  # an app repo's code diff can be huge
            cmp = gh.get(f"/repos/{repo}/compare/{ro}...{rn}")
            if cmp:
                n.packages = package_changes(cmp.get("files"))
                base = base_image_change(cmp.get("files"))
                if base and _valid_rev(base[1]) and _valid_rev(base[2]):
                    base_cmp = gh.get(f"/repos/{base[0]}/compare/{base[1]}...{base[2]}") or {}
                    n.packages += package_changes(base_cmp.get("files"))
                if not n.releases:
                    n.commits = commit_subjects(cmp.get("commits"))
                n.links.append(("changes", cmp.get("html_url") or f"https://github.com/{repo}/compare/{ro}...{rn}"))
    except (GitHubError, requests.RequestException, ValueError) as exc:
        log.warning("Release notes for %s: %s", repo, exc)
        n.error = str(exc)
    if not n.links:
        n.links.append(("repo", f"https://github.com/{repo}"))
    return n
