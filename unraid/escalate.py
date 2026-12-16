"""LLM diagnosis via OpenCode Go, using unraidclaw's read-only MCP tools plus the agent's own.

Only MCP tools that are BOTH on READ_ONLY_TOOLS and annotated readOnlyHint by the server are
offered to the model, so a server-side annotation change can't widen what the model may do.
With an Unraid API key, the agent_* tools add what unraidclaw can't see (pool disks, SMART,
trusted temperature sensors, container sizes); they are read-only queries too.
OPENCODE_MODEL must be a Chat Completions model on Go (glm-*, kimi-*, deepseek-*, ...).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from typing import Any, Callable

import requests

from .checks import number
from .config import Config, trusted_temp_sensors
from .findings import Finding
from .graphql import GraphQLError, UnraidGraphQL
from .mcp import MCPClient, MCPError
from .state import State

log = logging.getLogger(__name__)

USER_AGENT = "unraid-health/1.0"
MAX_TURNS = 15
MAX_RESULT_CHARS = 12000

_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|(?=\"|'|$))")
_DISCORD_WEBHOOK_RE = re.compile(
    r"(?i)((?:https?://)?(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/webhooks/)\d+/[^\s\"'<>,)}\]]+"
)
_URL_CRED_RE = re.compile(r"(://)([^/\s\"':@?#>]*):([^/\s\"'@?#>]+)@")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(?P<hdr>\bauthorization[ \t]*[\"']?[ \t]*[:=][ \t]*)"
    r"(?:"
    r"\"(?P<qscheme>(?:bearer|basic|token|apikey|digest|negotiate)[ \t]+)?(?P<qval>(?:\\.|[^\"\\\r\n])+)\""
    r"|'(?P<sscheme>(?:bearer|basic|token|apikey|digest|negotiate)[ \t]+)?(?P<sval>[^'\r\n]+)'"
    r"|(?P<uscheme>(?:bearer|basic|token|apikey|digest|negotiate)[ \t]+)?(?P<uval>[^\s\"',}\][{]+)"
    r")"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer[ \t]+)([A-Za-z0-9._~+/=-]{6,})")
_COOKIE_HEADER_RE = re.compile(r"(?i)\b((?:set-)?cookie[ \t]*[\"']?[ \t]*[:=][ \t]*[\"']?)(?![\[{])([^\r\n\"'}]+)")
_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{6,}|github_pat_[A-Za-z0-9_]{6,}|sk-[A-Za-z0-9_-]{6,}"
    r"|AKIA[0-9A-Z]{8,}|GOCSPX-[A-Za-z0-9_-]{6,}|xox[abprs]-[A-Za-z0-9-]{8,})"
)
# Key names are matched loosely and judged by _secret_name, so no regex nests optional runs (linear time).
_SECRET_SEGMENTS = {"key", "keys", "token", "tokens", "secret", "secrets", "pass", "passwd", "password", "passwords",
                    "passphrase", "pwd", "pwds", "auth", "cookie", "cookies", "credential", "credentials", "cred", "creds"}
_SECRET_SUBSTR = ("apikey", "secret", "token", "passw", "credential")
_SEGMENT_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
SECRET_RE = re.compile(
    r"(?P<key>\b[\w.-]{1,96})(?P<sep>[ \t]{0,8}[\"']?[ \t]{0,8}[:=][ \t]{0,8})"
    r"(?:\"(?P<dq>(?:\\.|[^\"\\\r\n])+)\"|'(?P<sq>[^'\r\n]+)'|(?P<uq>[^\s&\"',}\][{][^\s&\"',}\]]*))"
)
_CLI_FLAG_RE = re.compile(
    r"(?<![\w-])(?P<flag>--[\w-]{1,64})"
    r"(?:"
    r"(?P<jsep>\"[ \t]{0,8},[ \t]{0,8}\")(?!--)(?P<jval>(?:\\.|[^\"\\\r\n])+)\""
    r"|(?P<csep>[ \t]{1,8})(?!--)(?:\"(?P<cdq>(?:\\.|[^\"\\\r\n])+)\"|'(?P<csq>[^'\r\n]+)'|(?P<cuq>[^\s\"',}\][{-][^\s\"',}\]]*))"
    r")"
)
_AUTH_SCHEMES = {"bearer", "basic", "token", "apikey", "digest", "negotiate"}
_ENV_FALLBACK_RE = re.compile(r'(?is)("env"\s*:\s*\[)((?:[^"\[\]]|"(?:\\.|[^"\\])*")*(?:"(?:\\.|[^"\\])*)?)(\]|$)')
_ENV_ITEM_KV_RE = re.compile(r'"([^"\\=]+)=([^"\\]*(?:\\.[^"\\]*)*)("|$)')
_ENV_ITEM_OBJ_RE = re.compile(r'("(?:value|Value)"\s*:\s*)"([^"\\]*(?:\\.[^"\\]*)*)("|$)')

READ_ONLY_TOOLS = {
    "unraid_health_check", "unraid_array_status", "unraid_parity_status", "unraid_disk_list",
    "unraid_disk_details", "unraid_docker_list", "unraid_docker_inspect", "unraid_docker_logs",
    "unraid_vm_list", "unraid_vm_inspect", "unraid_share_list", "unraid_share_details",
    "unraid_system_info", "unraid_system_metrics", "unraid_service_list", "unraid_notification_list",
    "unraid_network_info", "unraid_syslog", "unraid_plugins_list", "unraid_plugin_info",
}

VM_TOOLS = {"unraid_vm_list", "unraid_vm_inspect"}

SYSTEM_PROMPT = """You are the on-call diagnostician for a home Unraid server that runs \
Docker containers (including the *arr media stack). A rule-based monitor found the problems \
below. You have read-only tools that query the server through its unraidclaw MCP API; you cannot \
change anything.

Investigate with the tools before concluding: check the syslog around the time of the problem, \
container logs and inspect output for stopped or unhealthy containers, disk status and \
temperatures for disk issues. Common root causes: failing or overheating disks (SMART, CRC/link \
errors), a full cache or array disk, a container whose appdata or image path is missing, \
port conflicts, out-of-memory kills, and the Unraid API service (unraid-api) being down.

Your reply is sent as a push notification, so keep it under 200 words of plain text: one line per \
problem with the likely cause, then numbered concrete steps for the human (exact Unraid page, \
command, or setting). Say plainly when evidence is inconclusive rather than guessing. Never \
recommend stopping the array, rebooting, or a correcting parity check without stating the risk."""

AGENT_TOOLS_PROMPT = """

unraidclaw's disk and array tools list only array and parity disks, so on a server that keeps its \
disks only in pools (such as a ZFS pool) they return empty lists. That is not \
missing data. Use agent_disk_health for disks and SMART, agent_temperatures for CPU and board \
temperatures, and agent_container_sizes for what is filling docker.img; they read Unraid's own API."""


def _gb(v: Any) -> float | None:
    n = number(v)
    return round(n / 1e9, 2) if n is not None else None


def agent_tools(gql: UnraidGraphQL, cfg: Config) -> dict[str, tuple[dict, Callable[[], Any]]]:
    """Read-only tools backed by the agent's direct Unraid API access: name -> (spec, function)."""

    def disk_health() -> dict:
        pools = []
        for p in gql.pool_disks():
            size, used = number(p.get("fsSize")), number(p.get("fsUsed"))
            pools.append({
                "name": p.get("name"), "device": p.get("device"), "status": p.get("status"), "fsType": p.get("fsType"),
                "tempC": p.get("temp"), "usedPercent": round(used / size * 100, 1) if size and used is not None else None,
                "usageWarnPercent": p.get("warning"), "usageCritPercent": p.get("critical"), "errors": p.get("numErrors"),
            })
        physical = [{"device": d.get("device"), "model": " ".join(str(x) for x in (d.get("vendor"), d.get("name")) if x),
                     "serial": d.get("serialNum"), "smart": d.get("smartStatus"), "tempC": d.get("temperature")}
                    for d in gql.physical_disks()]
        return {"poolDisks": pools, "physicalDisks": physical,
                "notes": "Pool usage is reported on each pool's first device only. smart is OK or UNKNOWN; "
                         "Unraid reports a failing self-assessment as UNKNOWN."}

    def temperatures() -> dict:
        sensors = gql.temperature_sensors()
        wanted = trusted_temp_sensors(cfg.temp_sensors, [str(s.get("name") or "") for s in sensors
                                                         if s.get("type") not in ("DISK", "NVME")])
        trusted, excluded = [], 0
        for s in sensors:
            name = str(s.get("name") or "")
            if s.get("type") in ("DISK", "NVME") or not wanted or not wanted.search(name):
                excluded += 1
                continue
            cur = s.get("current") or {}
            trusted.append({"name": name, "value": cur.get("value"), "unit": cur.get("unit"), "status": cur.get("status"),
                            "warning": s.get("warning"), "critical": s.get("critical")})
        return {"sensors": trusted, "excludedSensors": excluded,
                "notes": "Only CPU and board sensors the monitor trusts. Excluded: disks/NVMe (see agent_disk_health) "
                         "and Super-I/O voltage inputs, fans and unconnected AUXTIN headers that report bogus values."}

    def container_sizes() -> list[dict]:
        rows = [{"name": str((r.get("names") or ["?"])[0]).lstrip("/"), "state": r.get("state"),
                 "writableLayerGB": _gb(r.get("sizeRw")), "logGB": _gb(r.get("sizeLog")),
                 "updateAvailable": r.get("isUpdateAvailable")} for r in gql.container_sizes()]
        return sorted(rows, key=lambda r: -(r["writableLayerGB"] or 0))

    def spec(name: str, description: str) -> dict:
        return {"type": "function", "function": {
            "name": name, "description": description,
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}

    return {
        "agent_disk_health": (spec("agent_disk_health",
                                   "Pool and array disks (status, temperature, usage %, errors) and SMART status, model "
                                   "and serial of every physical disk, from Unraid's own API."), disk_health),
        "agent_temperatures": (spec("agent_temperatures",
                                    "CPU and board temperature sensors with Unraid's warning/critical limits "
                                    "(trusted sensors only)."), temperatures),
        "agent_container_sizes": (spec("agent_container_sizes",
                                       "Per-container writable layer and log size in GB and image update availability, "
                                       "largest writable layer first."), container_sizes),
    }


def _secret_name(name: str) -> bool:
    low = name.lower()
    return any(w in low for w in _SECRET_SUBSTR) or any(g.lower() in _SECRET_SEGMENTS for g in _SEGMENT_RE.findall(name))


def _sub_checked(rx: re.Pattern, text: str, resume: str, repl: Callable[[re.Match], str | None]) -> str:
    """Like rx.sub, but a None from repl keeps the text and rescans from the end of group `resume`."""
    out, pos, last = [], 0, 0
    while (m := rx.search(text, pos)):
        r = repl(m)
        if r is None:
            pos = max(m.end(resume), m.start() + 1)
            continue
        out.append(text[last:m.start()])
        out.append(r)
        last = pos = m.end()
    out.append(text[last:])
    return "".join(out)


def _auth_header(m: re.Match) -> str | None:
    scheme = m["qscheme"] or m["sscheme"] or m["uscheme"] or ""
    val = m["qval"] or m["sval"] or m["uval"] or ""
    if not scheme and val.lower() in _AUTH_SCHEMES:  # a bare scheme word, e.g. already redacted
        return None
    return m["hdr"] + scheme + "[redacted]"


def _cli_flag(m: re.Match) -> str | None:
    if not _secret_name(m["flag"]):
        return None
    if m["jsep"]:
        return m["flag"] + m["jsep"] + '[redacted]"'
    return m["flag"] + m["csep"] + "[redacted]"


def _redact(text: str) -> str:
    """Mask secrets before text reaches the LLM. Every pattern is linear-time and the result is idempotent."""
    text = _PEM_RE.sub("[redacted private key]", text)
    text = _DISCORD_WEBHOOK_RE.sub(r"\1[redacted]", text)
    text = _URL_CRED_RE.sub(r"\1[redacted]@", text)
    text = _AUTH_HEADER_RE.sub(lambda m: _auth_header(m) or m[0], text)
    text = _BEARER_RE.sub(r"\1[redacted]", text)
    text = _COOKIE_HEADER_RE.sub(r"\1[redacted]", text)
    text = _TOKEN_PREFIX_RE.sub("[redacted]", text)
    text = _sub_checked(_CLI_FLAG_RE, text, "flag", _cli_flag)
    return _sub_checked(SECRET_RE, text, "sep",
                        lambda m: f"{m['key']}{m['sep']}[redacted]" if _secret_name(m["key"]) else None)


def _sanitize_docker_inspect(text: str) -> str:
    """Blank every environment value in docker inspect output (env names are kept); _redact still runs after."""
    def env_item(item: Any) -> Any:
        if isinstance(item, str):
            return item.split("=", 1)[0] + "=[redacted]" if "=" in item else item
        if isinstance(item, dict):
            return {k: "[redacted]" if k in ("value", "Value") else v for k, v in item.items()}
        return item

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: [env_item(i) for i in v] if isinstance(k, str) and k.lower() == "env" and isinstance(v, list)
                    else walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(i) for i in node]
        return node

    try:
        return json.dumps(walk(json.loads(text)))
    except ValueError:  # truncated or not JSON: blank what follows each "env": [
        def fallback(m: re.Match) -> str:
            body = _ENV_ITEM_OBJ_RE.sub(r'\1"[redacted]\3', m[2])
            return m[1] + _ENV_ITEM_KV_RE.sub(r'"\1=[redacted]\3', body) + m[3]
        return _ENV_FALLBACK_RE.sub(fallback, text)


def _fingerprint(findings: list[Finding]) -> str:
    return hashlib.sha256("|".join(sorted(f.key for f in findings)).encode()).hexdigest()[:16]


def read_only_tools(mcp_tools: list[dict], exclude: set[str] = frozenset()) -> list[dict]:
    """OpenAI function specs for the allowed read-only MCP tools."""
    specs = []
    for t in mcp_tools:
        if t.get("name") in exclude:
            continue
        if t.get("name") in READ_ONLY_TOOLS and (t.get("annotations") or {}).get("readOnlyHint") is True:
            specs.append({"type": "function", "function": {
                "name": t["name"],
                "description": (t.get("description") or "")[:1000],
                "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
            }})
    return specs


class OpenCodeGo:
    """Minimal OpenAI-compatible Chat Completions client for OpenCode Go."""

    def __init__(self, cfg: Config):
        self.url = cfg.opencode_base_url.rstrip("/") + "/chat/completions"
        self.model = cfg.opencode_model
        self.http = requests.Session()
        self.http.headers.update({
            "Authorization": f"Bearer {cfg.opencode_api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            # Required by OpenCode Go: one stable id per conversation.
            "x-opencode-session": str(uuid.uuid4()),
        })

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        body = {"model": self.model, "messages": messages, "max_tokens": 4096}
        if tools:
            body.update(tools=tools, tool_choice="auto")
        for attempt in range(3):
            resp = self.http.post(self.url, json=body, timeout=180)
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenCode Go {resp.status_code}: {resp.text[:300]}")
            return resp.json()
        raise RuntimeError("unreachable")


def run_agent(client: OpenCodeGo, mcp: MCPClient, tools: list[dict], problems: str,
              local: dict[str, Callable[[], Any]] | None = None, server_notes: str = "") -> str | None:
    """`tools` holds every spec offered (MCP and agent_*); `local` maps agent_* names to their functions."""
    local = local or {}
    allowed = {t["function"]["name"] for t in tools}
    system = SYSTEM_PROMPT + (AGENT_TOOLS_PROMPT if local else "")
    if server_notes:
        system += f"\n\nAbout this server, from its operator: {server_notes}"
    messages: list[dict] = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Problems found this cycle:\n{_redact(problems)}"},
    ]
    for _ in range(MAX_TURNS):
        choice = client.complete(messages, tools)["choices"][0]
        msg = choice["message"]
        calls = msg.get("tool_calls") or []
        # Echo the assistant turn back unchanged (some reasoning models require their reasoning field).
        messages.append({k: v for k, v in msg.items() if v is not None})
        if not calls:
            text = (msg.get("content") or "").strip()
            if choice.get("finish_reason") == "length":
                text += "\n[truncated]"
            return text or None
        for call in calls:
            name = call.get("function", {}).get("name")
            try:
                args = json.loads(call.get("function", {}).get("arguments") or "{}")
                if name not in allowed:
                    result = f"Error: tool {name} is not available"
                else:
                    data = local[name]() if name in local else mcp.call_tool(name, args)
                    result = data if isinstance(data, str) else json.dumps(data, default=str)
                    if name == "unraid_docker_inspect":
                        result = _sanitize_docker_inspect(result)
            except json.JSONDecodeError as exc:
                result = f"Error: invalid arguments ({exc})"
            except (MCPError, GraphQLError, requests.RequestException) as exc:
                result = f"Error: {exc}"
            if len(result) > MAX_RESULT_CHARS:
                result = result[:MAX_RESULT_CHARS] + f"\n[truncated {len(result) - MAX_RESULT_CHARS} chars]"
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": _redact(result)})
    log.warning("Diagnosis stopped after %d turns without a final answer", MAX_TURNS)
    return None


def escalate(mcp: MCPClient, state: State, cfg: Config, findings: list[Finding],
             gql: UnraidGraphQL | None = None) -> str | None:
    pending = [f for f in findings if f.escalate]
    if not pending or not cfg.escalation_enabled:
        return None
    fp = _fingerprint(pending)
    if state.within("escalated", fp, cfg.escalate_cooldown_hours):
        log.info("Escalation for this issue set already sent within %sh; skipping", cfg.escalate_cooldown_hours)
        return None

    problems = _redact(json.dumps([{"summary": f.summary, "details": f.details} for f in pending],
                                  default=str)[:MAX_RESULT_CHARS])
    try:
        tools = read_only_tools(mcp.list_tools(), exclude=set() if cfg.check_vms else VM_TOOLS)
        extra = agent_tools(gql, cfg) if gql else {}
        tools += [spec for spec, _ in extra.values()]
        text = run_agent(OpenCodeGo(cfg), mcp, tools, problems, {name: fn for name, (_, fn) in extra.items()},
                         cfg.server_notes)
    except (requests.RequestException, MCPError, RuntimeError, KeyError, IndexError, ValueError) as exc:
        log.error("Diagnosis via OpenCode Go failed: %s", exc)
        return None
    state.mark("escalated", fp)
    return text
