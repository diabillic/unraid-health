"""Environment-driven configuration."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw and raw.strip() else default


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw and raw.strip() else default


def _list(name: str, default: str = "") -> list[str]:
    raw = os.environ.get(name, default)
    return [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]


def _arr_buses(name: str) -> dict[str, str]:
    """name=url pairs; the name is the assistant's tool prefix for that arr agent (mcp__<name>__...)."""
    out = {}
    for part in _list(name):
        key, _, url = part.partition("=")
        key, url = key.strip(), url.strip()
        if not re.fullmatch(r"[a-z0-9_]+", key) or not url.startswith(("http://", "https://")):
            raise SystemExit(f"{name}: {part!r} is not name=http(s)://host:port/mcp")
        out[key] = url
    return out


def _regex(name: str) -> list[str]:
    """One regex (agent.env holds one line per setting; join alternatives with |), checked at startup."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    try:
        re.compile(raw)
    except re.error as exc:
        raise SystemExit(f"{name}: {raw!r} is not a valid regex: {exc}")
    return [raw]


def _pairs(name: str) -> dict[str, str]:
    """"wizarr=wizarrrr/wizarr,seerr=seerr-team/seerr" -> {"wizarr": "wizarrrr/wizarr", ...}"""
    out = {}
    for part in _list(name):
        key, _, repo = part.partition("=")
        if not key.strip() or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo.strip()):
            raise SystemExit(f"{name}: {part!r} is not container=owner/repo")
        out[key.strip()] = repo.strip()
    return out


def _windows(name: str) -> list[tuple[int, int]]:
    """"05:00-05:10,23:50-00:20" -> [(300, 310), (1430, 20)]: minutes after midnight, end exclusive."""
    out = []
    for part in _list(name):
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)\s*-\s*([01]?\d|2[0-3]):([0-5]\d)", part)
        if not m:
            raise SystemExit(f"{name}: {part!r} is not HH:MM-HH:MM")
        h1, m1, h2, m2 = map(int, m.groups())
        out.append((h1 * 60 + m1, h2 * 60 + m2))
    return out


DEFAULT_USERSCRIPT_ERRORS = (
    r"\bERROR\b",  # rclone and most loggers
    r"(?i)\berror(:|\s+response\b)",  # "error: ...", docker's "Error response from daemon"
    r"(?i)\b(failed to|fatal|command not found|permission denied|no such file or directory)\b",
    r"(?i)traceback \(most recent call last\)|segmentation fault|out of memory|^\s*killed\b",
    r"Errors:\s+[1-9]",  # rclone's summary
)

DEFAULT_SYSLOG_PATTERNS = (
    r"I/O error|Buffer I/O error|blk_update_request|critical medium error",
    r"BTRFS (error|critical|warning)|XFS .*(corrupt|error|shutdown)|EXT4-fs error",
    r"ata\d+(\.\d+)?: .*(failed command|exception|link is slow|hard resetting link)",
    r"Machine Check|mce: \[Hardware Error\]",
    r"Out of memory|oom-kill|invoked oom-killer",
    r"md: disk\d+ (read|write) error|md: recovery thread",
    r"nvme\d+.*(timeout|reset controller|I/O)",
    # ZFS: ZED fault events, vdevs leaving ONLINE, suspended pools
    r"zed\[\d+\]: .*class=(checksum|io|data|deadman|probe_failure|vdev\.\w+)",
    r"vdev_state=(DEGRADED|FAULTED|REMOVED|UNAVAIL)",
    r"pool '[^']+' has encountered an uncorrectable I/O failure|zpool .*(DEGRADED|FAULTED|SUSPENDED)",
    # NUT UPS (Unraid's API only reads apcupsd): power loss, low battery, lost link, forced shutdown
    r"upsmon.*(on battery|battery is low|communications? (with UPS .* )?lost|replace battery|forced shutdown|FSD)",
)

# CPU and board sensors worth trusting. Super-I/O chips (e.g. nct6798) also expose voltage inputs
# (in0..in14), fans and unconnected AUXTIN headers as "temperatures"; disks and NVMe are checked
# by the disk check. TSI*_TEMP is left out: it's the board's copy of the AMD CPU reading that
# k10temp Tctl already reports, so including it doubles every CPU alert.
DEFAULT_TEMP_SENSORS = r"k10temp|coretemp|zenpower|Tctl|Tdie|Tccd|Package id|Core \d+|CPUTIN|SYSTIN|MB Temp"
# TEMP_SENSORS=auto follows Unraid: when the System Temp plugin has labelled a sensor "CPU Temp" (the one
# the dashboard shows), only Unraid's labelled CPU and board sensors are trusted; otherwise the list above.
UNRAID_TEMP_LABELS = r" (CPU Temp|MB Temp)$"
# Sensors that read the CPU itself, for CPU_TEMP_WARN/CPU_TEMP_CRIT. Unraid's API only treats names with
# "package" or "core" as CPU, so an AMD k10temp "CPU Temp" gets its generic 80/90 limits.
CPU_TEMP_SENSORS = r"CPU Temp|k10temp|coretemp|zenpower|Tctl|Tdie|Tccd|Package id|Core \d+"


def trusted_temp_sensors(setting: str, names: list[str]) -> "re.Pattern | None":
    """The sensors to trust among `names` for TEMP_SENSORS `setting` (None: the check is off)."""
    if not setting:
        return None
    if setting.lower() == "auto":  # follow what Unraid's dashboard shows, when it labels a CPU sensor
        labelled = any(re.search(UNRAID_TEMP_LABELS, n) and "CPU" in n for n in names)
        setting = UNRAID_TEMP_LABELS if labelled else DEFAULT_TEMP_SENSORS
    return re.compile(setting, re.I)


@dataclass
class Config:
    mcp_url: str
    mcp_api_key: str
    mcp_fingerprint: str = ""
    mcp_verify_tls: bool = True
    # Optional direct read-only access to Unraid's GraphQL API (pool disks; unraidclaw omits them)
    unraid_graphql_url: str = ""
    unraid_api_key: str = ""

    interval_minutes: int = 10
    state_path: str = "/var/lib/unraid-agent/state.json"
    notify_urls: list[str] = field(default_factory=list)
    renotify_hours: int = 12

    # Thresholds
    disk_temp_warn: int = 50
    disk_temp_crit: int = 55
    disk_usage_warn: float = 90.0
    smart_unknown_cycles: int = 2  # consecutive non-OK SMART readings before alerting
    parity_max_age_days: int = 45
    mem_warn_percent: float = 90.0
    load_warn: float = 0.0  # 15-min load average; 0 disables
    syslog_lines: int = 300
    syslog_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_SYSLOG_PATTERNS))
    notification_levels: list[str] = field(default_factory=lambda: ["warning", "alert"])

    docker_ignore: list[str] = field(default_factory=list)
    # Container growth inside docker.img (needs UNRAID_API_KEY), in GB
    docker_rw_warn_gb: float = 5.0
    docker_log_warn_gb: float = 1.0
    docker_rw_growth_gb: float = 2.0  # writable-layer growth within 24 h
    docker_updates: bool = True  # one-time notice per container with an image update
    # Daily local-time windows when containers stopping is expected (e.g. an appdata backup)
    docker_quiet_windows: list[tuple[int, int]] = field(default_factory=list)
    timezone: str = ""  # IANA zone for those windows; empty uses the system zone
    # Release notes for updated containers (needs UNRAID_API_KEY): one report per batch of updates
    release_notes: bool = True
    update_settle_minutes: int = 15  # report once no container has changed for this long
    github_token: str = ""  # read-only token: 5,000 GitHub API calls an hour instead of 60
    release_repos: dict[str, str] = field(default_factory=dict)  # container or image name -> owner/repo
    temp_sensors: str = "auto"  # "auto" (Unraid's labelled sensors), a regex over sensor names, or empty to disable
    cpu_temp_warn: int = 0  # CPU sensors' limits in °C instead of Unraid's (0 = Unraid's per-sensor limits)
    cpu_temp_crit: int = 0
    temp_grace_minutes: int = 10  # a CPU/board sensor must stay hot this long before alerting (load spikes)
    check_vms: bool = True
    vm_ignore: list[str] = field(default_factory=list)

    # User Scripts plugin, read over SSH through deploy/unraid/userscripts-report.php (empty host = off)
    userscripts_host: str = ""
    userscripts_host_key: str = ""  # Unraid's SSH host key, e.g. "ssh-ed25519 AAAA..."
    userscripts_key_path: str = "/var/lib/unraid-agent/userscripts_ed25519"
    userscripts_error_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_USERSCRIPT_ERRORS))
    userscripts_ignore_patterns: list[str] = field(default_factory=list)  # log lines that aren't errors
    userscripts_ignore: list[str] = field(default_factory=list)  # script names never to report
    userscripts_grace_minutes: int = 15  # how late a scheduled run may start before it counts as missed
    userscripts_max_runtime_hours: float = 12.0
    # Download folders, from the same SSH report (folders are set in downloads.conf on Unraid)
    downloads_stale_days: float = 7.0  # an item unchanged this long is reported once; 0 = off
    downloads_ignore: list[str] = field(default_factory=list)  # regex over "<category>/<item>" paths
    downloads_report_hour: int = 8  # daily summary of the download folders, local time; -1 = off
    space_report_hour: int = 8  # daily report of what changed on the share in space.conf, local time; -1 = off
    appdata_backup_report_hour: int = 8  # daily Appdata Backup details summary, local time; -1 = off
    appdata_backup_grace_minutes: int = 60  # how late a scheduled Appdata Backup may start before counting as missed
    appdata_backup_max_runtime_hours: float = 3.0  # warn if an Appdata Backup runs longer than this
    downloads_delete: bool = False  # delete stale items nothing tracks (else report "would delete")
    arr_buses: dict[str, str] = field(default_factory=dict)  # arr agent name (Hermes prefix) -> bus URL
    qbit_url: str = ""  # qBittorrent Web UI; empty = torrents can't be told apart, so nothing is deleted
    qbit_username: str = ""  # optional: not needed when the Web UI skips auth for this subnet
    qbit_password: str = ""
    assistant_url: str = ""  # webhook in the assistant's channel, for arr-tracked items
    assistant_user_id: str = ""  # the assistant's Discord user ID (mentioned)

    # LLM diagnosis via OpenCode Go
    opencode_api_key: str = ""
    server_notes: str = ""  # free text about this server, added to the diagnosis prompt
    opencode_model: str = "glm-5.3"
    opencode_base_url: str = "https://opencode.ai/inference/go/openai/v1"
    escalate_cooldown_hours: int = 24

    # Agent bus: MCP endpoint for the Discord bot, and where to hand it alerts
    bus_token: str = ""
    bus_port: int = 8765
    bot_alert_url: str = ""
    # unraidclaw actions the bot may offer (each needs the operator's approval in Discord)
    bus_action_tools: list[str] = field(default_factory=lambda: ["unraid_docker_start", "unraid_docker_restart"])
    # Where one-time approval codes for bus actions go: a channel the MCP client can't read
    approval_urls: list[str] = field(default_factory=list)
    approval_mode: str = "code"  # "code" (agent-enforced) or "client" (assistant asks; audited)

    @property
    def userscripts_enabled(self) -> bool:
        return bool(self.userscripts_host and self.userscripts_host_key)

    @property
    def escalation_enabled(self) -> bool:
        return bool(self.opencode_api_key)

    @property
    def pools_enabled(self) -> bool:
        return bool(self.unraid_graphql_url and self.unraid_api_key)

    @classmethod
    def from_env(cls) -> "Config":
        url = os.environ.get("UNRAIDCLAW_URL", "").strip()
        key = os.environ.get("UNRAIDCLAW_API_KEY", "").strip()
        if not url or not key:
            raise SystemExit("UNRAIDCLAW_URL and UNRAIDCLAW_API_KEY are required")
        patterns = _list("SYSLOG_PATTERNS")  # comma-separated; replaces the defaults when set
        assistant_url = os.environ.get("ASSISTANT_URL", "").strip()
        assistant_id = os.environ.get("ASSISTANT_USER_ID", "").strip()
        if bool(assistant_url) != bool(assistant_id):
            raise SystemExit("ASSISTANT_URL and ASSISTANT_USER_ID go together: set both or neither")
        if assistant_id and not assistant_id.isdigit():
            raise SystemExit("ASSISTANT_USER_ID must be a Discord user ID (digits only)")
        report_hour = _int("DOWNLOADS_REPORT_HOUR", 8)
        if not -1 <= report_hour <= 23:
            raise SystemExit("DOWNLOADS_REPORT_HOUR must be 0 to 23, or -1 for off")
        space_hour = _int("SPACE_REPORT_HOUR", 8)
        if not -1 <= space_hour <= 23:
            raise SystemExit("SPACE_REPORT_HOUR must be 0 to 23, or -1 for off")
        ab_hour = _int("APPDATA_BACKUP_REPORT_HOUR", 8)
        if not -1 <= ab_hour <= 23:
            raise SystemExit("APPDATA_BACKUP_REPORT_HOUR must be 0 to 23, or -1 for off")
        return cls(
            mcp_url=url,
            mcp_api_key=key,
            mcp_fingerprint=os.environ.get("UNRAIDCLAW_TLS_FINGERPRINT", "").strip(),
            mcp_verify_tls=_bool("UNRAIDCLAW_VERIFY_TLS", True),
            unraid_graphql_url=os.environ.get("UNRAID_GRAPHQL_URL", "").strip(),
            unraid_api_key=os.environ.get("UNRAID_API_KEY", "").strip(),
            interval_minutes=_int("INTERVAL_MINUTES", 10),
            state_path=os.environ.get("STATE_PATH", "/var/lib/unraid-agent/state.json"),
            notify_urls=_list("NOTIFY_URLS"),
            renotify_hours=_int("RENOTIFY_HOURS", 12),
            disk_temp_warn=_int("DISK_TEMP_WARN", 50),
            disk_temp_crit=_int("DISK_TEMP_CRIT", 55),
            disk_usage_warn=_float("DISK_USAGE_WARN", 90.0),
            smart_unknown_cycles=max(1, _int("SMART_UNKNOWN_CYCLES", 2)),
            parity_max_age_days=_int("PARITY_MAX_AGE_DAYS", 45),
            mem_warn_percent=_float("MEM_WARN_PERCENT", 90.0),
            load_warn=_float("LOAD_WARN", 0.0),
            syslog_lines=_int("SYSLOG_LINES", 300),
            syslog_patterns=patterns or list(DEFAULT_SYSLOG_PATTERNS),
            notification_levels=[l.lower() for l in _list("NOTIFICATION_LEVELS", "warning,alert")],
            docker_ignore=_list("DOCKER_IGNORE"),
            docker_rw_warn_gb=_float("DOCKER_RW_WARN_GB", 5.0),
            docker_log_warn_gb=_float("DOCKER_LOG_WARN_GB", 1.0),
            docker_rw_growth_gb=_float("DOCKER_RW_GROWTH_GB", 2.0),
            docker_updates=_bool("DOCKER_UPDATES", True),
            docker_quiet_windows=_windows("DOCKER_QUIET_WINDOWS"),
            timezone=os.environ.get("TZ", "").strip(),
            release_notes=_bool("RELEASE_NOTES", True),
            update_settle_minutes=max(0, _int("UPDATE_SETTLE_MINUTES", 15)),
            github_token=os.environ.get("RELEASES_GITHUB_TOKEN", "").strip(),
            release_repos=_pairs("RELEASE_REPOS"),
            temp_sensors=os.environ.get("TEMP_SENSORS", "auto").strip(),
            cpu_temp_warn=max(0, _int("CPU_TEMP_WARN", 0)),
            cpu_temp_crit=max(0, _int("CPU_TEMP_CRIT", 0)),
            temp_grace_minutes=max(0, _int("TEMP_GRACE_MINUTES", 10)),
            check_vms=_bool("CHECK_VMS", True),
            vm_ignore=_list("VM_IGNORE"),
            userscripts_host=os.environ.get("USERSCRIPTS_HOST", "").strip(),
            userscripts_host_key=os.environ.get("USERSCRIPTS_HOST_KEY", "").strip(),
            userscripts_key_path=os.environ.get("USERSCRIPTS_KEY_PATH", "").strip() or "/var/lib/unraid-agent/userscripts_ed25519",
            userscripts_error_patterns=list(DEFAULT_USERSCRIPT_ERRORS) + _regex("USERSCRIPTS_EXTRA_ERRORS"),
            userscripts_ignore_patterns=_regex("USERSCRIPTS_IGNORE_LINES"),
            userscripts_ignore=_list("USERSCRIPTS_IGNORE"),
            userscripts_grace_minutes=max(1, _int("USERSCRIPTS_GRACE_MINUTES", 15)),
            userscripts_max_runtime_hours=_float("USERSCRIPTS_MAX_RUNTIME_HOURS", 12.0),
            downloads_stale_days=_float("DOWNLOADS_STALE_DAYS", 7.0),
            downloads_ignore=_regex("DOWNLOADS_IGNORE"),
            downloads_report_hour=report_hour,
            space_report_hour=space_hour,
            appdata_backup_report_hour=ab_hour,
            appdata_backup_grace_minutes=max(1, _int("APPDATA_BACKUP_GRACE_MINUTES", 60)),
            appdata_backup_max_runtime_hours=_float("APPDATA_BACKUP_MAX_RUNTIME_HOURS", 3.0),
            downloads_delete=_bool("DOWNLOADS_DELETE", False),
            arr_buses=_arr_buses("ARR_BUSES"),
            qbit_url=os.environ.get("QBIT_URL", "").strip(),
            qbit_username=os.environ.get("QBIT_USERNAME", "").strip(),
            qbit_password=os.environ.get("QBIT_PASSWORD", ""),
            assistant_url=assistant_url,
            assistant_user_id=assistant_id,
            opencode_api_key=os.environ.get("OPENCODE_API_KEY", "").strip(),
            server_notes=os.environ.get("SERVER_NOTES", "").strip(),
            opencode_model=os.environ.get("OPENCODE_MODEL", "").strip() or "glm-5.3",
            opencode_base_url=os.environ.get("OPENCODE_BASE_URL", "").strip() or "https://opencode.ai/inference/go/openai/v1",
            escalate_cooldown_hours=_int("ESCALATE_COOLDOWN_HOURS", 24),
            bus_token=os.environ.get("AGENT_BUS_TOKEN", "").strip(),
            bus_port=_int("AGENT_BUS_PORT", 8765),
            bot_alert_url=os.environ.get("BOT_ALERT_URL", "").strip(),
            bus_action_tools=_list("BUS_ACTION_TOOLS", "unraid_docker_start,unraid_docker_restart"),
            approval_urls=_list("APPROVAL_NOTIFY_URLS"),
            approval_mode=os.environ.get("APPROVAL_MODE", "").strip().lower() or "code",
        )
