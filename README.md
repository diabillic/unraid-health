# unraid-health

A notify-only monitor for an Unraid server. It talks to the server through the
unraidclaw MCP server (`https://<unraid>:9876/mcp`, Streamable HTTP, `x-api-key` auth), reports problems
to Apprise targets (Discord, etc.), and asks an LLM via OpenCode Go to diagnose anything serious
using **read-only** tools. It changes the server only where you list something for it to look after:
[container updates](#automatic-container-updates), [VM repair](#vm-repair) and [stale downloads](#downloads).

## What it checks each cycle

| Area | Reported when | Sent for diagnosis |
|---|---|---|
| unraidclaw | MCP unreachable, auth/TLS-pin failure, or `degraded` (Unraid GraphQL API down) | no |
| Array | state is not `STARTED` | yes |
| Disks (array, parity, and pools via `UNRAID_API_KEY`) | status not `DISK_OK`/`DISK_NP`; temp ≥ `DISK_TEMP_WARN`/`DISK_TEMP_CRIT`; usage ≥ the disk's own Unraid utilization warning/critical % (else `DISK_USAGE_WARN`); read/write errors | status, errors |
| SMART (via `UNRAID_API_KEY`) | a spinning disk's SMART status isn't `OK` for `SMART_UNKNOWN_CYCLES` checks in a row (default 2). Unraid's API reports a failing self-assessment as `UNKNOWN`. `isSpinning` is ignored because the API reports it false for every disk, while drives in standby still read `OK`. Named by device, model and serial | yes |
| Parity | last check had errors or ended abnormally; older than `PARITY_MAX_AGE_DAYS`; none on record | errors |
| Docker | autostart container not running; running → stopped since last cycle; unhealthy; restarting. Stops during a `DOCKER_QUIET_WINDOWS` window (e.g. a nightly appdata backup) don't alert; a container still down when the window ends does | yes |
| CPU/board temperatures (via `UNRAID_API_KEY`) | a trusted sensor reaches its warning/critical limit and stays there for `TEMP_GRACE_MINUTES` (default 10), so a spike from a job that cools down doesn't alert. With checks every `INTERVAL_MINUTES`, the delay is the larger of the two. Trusted sensors (`TEMP_SENSORS=auto`, the default) are the ones Unraid's dashboard shows: the System Temp plugin's "CPU Temp" and "MB Temp". Without those labels, a built-in list covers CPU (k10temp/coretemp Tctl, Tccd, Package) and board (SYSTIN, CPUTIN, MB Temp) sensors; Super-I/O voltage inputs, fans, unconnected AUXTIN headers and TSI (a duplicate of Tctl) are ignored, and disks/NVMe are covered by the disk check. Limits are Unraid's, except that `CPU_TEMP_WARN`/`CPU_TEMP_CRIT` set the CPU's own: Unraid's API gives an AMD "CPU Temp" its generic 80/90°C, which a Ryzen passes under normal load | yes |
| Container updates (via `UNRAID_API_KEY`, `DOCKER_UPDATES`) | an image update is available (once per container) | no |
| What changed in updated containers (via `UNRAID_API_KEY`, `RELEASE_NOTES`) | a container is running a new image: one report per batch, with the release notes or OS package changes. See [Container update reports](#container-update-reports) | no (summarised by the LLM) |
| UPS (NUT) | `upsmon` syslog events: on battery, battery low, communications lost, replace battery, forced shutdown. Unraid's API only reads apcupsd, so NUT isn't visible there | yes |
| Docker image usage (via `UNRAID_API_KEY`) | a container's writable layer ≥ `DOCKER_RW_WARN_GB` (5), its log ≥ `DOCKER_LOG_WARN_GB` (1), or its writable layer grew ≥ `DOCKER_RW_GROWTH_GB` (2) within 24 h. The API has no docker.img % figure, so this catches the causes; Unraid's own docker.img utilization notifications are forwarded too | writable layer and growth |
| VMs (off when `CHECK_VMS=false`) | autostart VM not running; running → stopped; paused; crashed | yes |
| Listed VMs (same SSH access, `vm-heal.conf`) | a VM that is off, doesn't answer, or has a stopped service or missing mount is repaired and the repair reported; an alert if that fails. See [VM repair](#vm-repair) | no |
| Unraid notifications | new unarchived `warning`/`alert` (first run only summarises the backlog) | alerts |
| Syslog | new lines matching disk I/O, ATA link, BTRFS/XFS/EXT4, MCE, OOM, NVMe patterns | yes |
| System | memory ≥ `MEM_WARN_PERCENT`; 15-min load ≥ `LOAD_WARN` (if set) | memory |
| Plugins | update available (once per version) | no |
| User Scripts (via SSH, `USERSCRIPTS_HOST`) | a run logged error lines (once per run); a run started but its process is gone without "Script Finished" (killed, OOM); still running after `USERSCRIPTS_MAX_RUNTIME_HOURS`; a scheduled run didn't start within `USERSCRIPTS_GRACE_MINUTES`; a schedule points at a deleted script. See [User Scripts](#user-scripts) | no |
| Downloads (same SSH report) | an item in a download folder unchanged for `DOWNLOADS_STALE_DAYS` (7): deleted if nothing tracks it (`DOWNLOADS_DELETE`), asked about through the assistant if an arr queues it, left alone if qBittorrent holds it; a configured folder that doesn't exist. See [Downloads](#downloads) | no |
| Appdata Backup (same SSH report) | backup failed/incomplete or logged any `[❌]` error (including container auto-update failures); aborted before `DONE!`; running longer than `APPDATA_BACKUP_MAX_RUNTIME_HOURS` (3 h); missed its cron schedule past `APPDATA_BACKUP_GRACE_MINUTES` (60 min). Also sends a daily summary at `APPDATA_BACKUP_REPORT_HOUR` (8) and exposes `agent_appdata_backup` on the agent bus | failures & aborts |

**Notifications:** one digest per cycle. New issues are sent immediately and repeated every
`RENOTIFY_HOURS` while they persist. One-off items (forwarded notices, syslog batches, plugin
updates) are sent once. When an issue goes away you get `✅ Cleared`. A cycle where some checks
couldn't run (unraidclaw degraded or down) never counts as "cleared".

## Container update reports

When Unraid updates containers (for example the batch it applies after the nightly appdata backup),
the agent posts one report of what changed inside them, separate from the health digest:

```
📦 4 containers updated
reclaimerr · 0.6.18 → 0.6.19
  app update · release notes
  • Protecting a season now holds automatic deletion of that season and the whole series.
sonarr, sonarr-anime · 5.0.0.3041-ls212 → 5.0.0.3041-ls213
  image rebuild, app unchanged · changes
  • OS packages: libxml2 2.13.9-r3 → 2.13.9-r5
What to do: Nothing to act on.
```

How it works:

- Every cycle it reads each container's image ID and `org.opencontainers.image.*` labels (version,
  revision, source repo) from Unraid's API. A new image ID under the same container name is an
  update, and the stored labels are the "before". Unraid deletes the old image, so this record is the
  only reliable source for the previous version. The first run only records; it reports nothing.
- The report goes out once no container has changed for `UPDATE_SETTLE_MINUTES` (default 15).
  Containers that moved between the same two images (e.g. two Sonarr instances) share one entry.
- **App update:** the GitHub releases between the two versions, matched by tag (`v1.2.3`,
  `develop-1.2.3-ls10`, `name@1.2.3`), or by publish date when the tags don't match the version label.
  linuxserver.io publishes a release per rebuild, so only the newest per app version is used. hotio
  publishes no releases; the app's repo is read from its `meta.json`.
- **Image rebuild** (same app version): the OS packages that changed between the two build commits
  (`package_versions.txt`, `packages.txt`, and a hotio base-image bump).
- With `OPENCODE_API_KEY`, the LLM turns the release notes into a few bullets per container (breaking
  changes, behaviour changes, security fixes, steps to take) plus one "what to do" line. Without it,
  the report lists the releases with links.
- Labels inherited from a base image (a source repo unrelated to the image name, e.g. `astral-sh/uv`)
  are ignored. Without usable labels, the repo is guessed from the image name (`ghcr.io/owner/name`,
  `owner/name` on Docker Hub). `RELEASE_REPOS` sets it explicitly: `wizarr=wizarrrr/wizarr,...`
  (container or image name = GitHub owner/repo).
- GitHub allows 60 unauthenticated API calls an hour; a report uses 1 to 4 per container. Set
  `RELEASES_GITHUB_TOKEN` (a fine-grained token with public read-only access and no permissions) for
  5,000. When the limit is hit, the report waits up to 6 hours, then goes out without the notes.
- Undelivered reports stay queued and are retried next cycle. `RELEASE_NOTES=false` turns it off;
  `DOCKER_IGNORE` containers are skipped.

## Automatic container updates

The agent can install updates for chosen containers as soon as the registry has them. Unraid itself
only looks once a day, so otherwise the nightly Appdata Backup is often the first to try a new image,
and a registry that refuses the download (`toomanyrequests`) makes that backup run count as failed.

List the container names in `/boot/config/unraid-agent/auto-update.conf` on Unraid, one per line; no
file means off. It uses the [User Scripts](#user-scripts) SSH access, whose `update-containers`
command takes no arguments, so the agent can't choose anything outside that file. Every cycle:

- The image is downloaded first, with up to 3 tries. If the registry refuses, no container is touched
  and the next cycle tries again; an hour of failures sends an alert.
- Then Unraid's own `update_container` recreates every listed container that runs an older image. That
  includes one left behind when another container already downloaded the image they share.
- Each container is checked afterwards. One that is gone or didn't start again is reported at once,
  and the rest are left alone. A stopped container is updated and stays stopped.
- Nothing is touched while Appdata Backup runs or in the 15 minutes before it starts.

Updates are announced by the [container update report](#container-update-reports).

## VM repair

A VM can be "running" while everything in it is dead, or stay off after a short power cut: a UPS script
shuts it down, power returns, and the start comes while it is still shutting down. The agent can check
chosen VMs from the outside and the inside, and get them working again.

List them in `/boot/config/unraid-agent/vm-heal.conf` on Unraid, one per line; no file means off:

```
backup-server url=https://192.168.1.30:8007/api2/json/ping mount=/mnt/backups services=proxmox-backup,proxmox-backup-proxy
```

`url` must answer HTTP 200 without a login. `services` (systemd units) and `mount` are optional and are
checked in the VM through the QEMU guest agent. It uses the [User Scripts](#user-scripts) SSH access,
whose `heal-vms` command takes no arguments, so the agent can't choose anything outside that file.

| What is wrong | What Unraid does |
|---|---|
| the VM is off or crashed | starts it at once |
| no answer, a stopped service, or the mount is missing, for 5 minutes | mounts it and restarts the services, once |
| still broken, the guest agent is silent, or it is stuck shutting down | shuts it down, forces it off after 90 seconds, and starts it |
| paused, or the mount is there but doesn't answer (it may just be busy) | nothing; you get an alert |

- Nothing is touched while the UPS (NUT) is on battery or the nut-actions plugin is at work.
- After 3 repairs within 24 hours it stops trying and says so.
- **To keep a listed VM off on purpose, put a `#` in front of its line first**, or the next check starts it.

## User Scripts

The User Scripts plugin discards every script's exit code and always logs "Script Finished", so
the agent judges a run by its log (`/tmp/user.scripts/tmpScripts/<name>/log.txt`, where the plugin
appends each run between `Script Starting` and `Script Finished`). unraidclaw has no User Scripts
tool, so the agent reads this over SSH: its own key, made inside the container on first start and
kept in its volume, may only run `deploy/unraid/userscripts-report.php`, which prints a JSON
summary of each script's latest run. Its only commands that change anything are the guarded delete
([Downloads](#downloads)), [automatic container updates](#automatic-container-updates) and
[VM repair](#vm-repair).

- **Errors:** lines of the latest finished run matching the built-in patterns (`ERROR`,
  `error:`, `Error response`, `failed to`, `fatal`, `command not found`, `permission denied`,
  `no such file or directory`, Python tracebacks, `Killed`, OOM, rclone's `Errors: N`), minus
  `USERSCRIPTS_IGNORE_LINES`. Add your own with `USERSCRIPTS_EXTRA_ERRORS`. Each failed run is
  reported once.
- **Missed runs:** custom cron schedules, and hourly/daily/weekly/monthly at the times in root's
  crontab (Unraid's run-parts lines). Nothing is expected for times before the server booted, since
  `/tmp` starts empty. Array start/stop schedules aren't timed.
- **Exit codes:** to make a failure visible, have the script print a line the patterns catch, e.g.
  `... || echo "ERROR: backup failed"`.

Setup:

1. Set the variables `USERSCRIPTS_HOST` (Unraid's address) and `USERSCRIPTS_HOST_KEY` (the first
   two fields of `/boot/config/ssh/ssh_host_ed25519_key.pub` on Unraid) and deploy. Until step 2 the
   agent reports "Can't read the User Scripts status".
2. Install the reporter and the key on Unraid (both persist on the flash drive):
   `UNRAID=root@<unraid> PVE=<node> VM=<docker-host-vmid> FROM=<docker-host-ip> deploy/install-userscripts-access.sh`
   (`UNRAID_SSH_OPTS="-i <key>"` if you need a specific key).

## Downloads

The same SSH report lists the download folders named in `/boot/config/unraid-agent/downloads.conf`
on Unraid, one per line as `<path> [depth] [min_age=N]`. With depth 2 (the default) each subfolder is
a category (`tv`, `movies`, `torrents`, ...) and every entry inside it is an item; depth 1 makes each
entry of the folder itself an item. Names starting with `.` are skipped. An item whose newest file
hasn't changed for `DOWNLOADS_STALE_DAYS` days is stale (`DOWNLOADS_IGNORE`, one regex over
`<category>/<item>`, skips items entirely). What happens next depends on who still holds it:

- **qBittorrent has it loaded** (`QBIT_URL`; seeding or paused): left alone, no alert.
- **An arr's queue holds it** (`ARR_BUSES`: each arr agent's `get_queue`, matched on the record's
  output folder or title): the agent @mentions the assistant (`ASSISTANT_URL`, `ASSISTANT_USER_ID`)
  once per item. The assistant checks the import candidates and asks you with buttons: Import,
  Remove (blocklist and search again), Remove only, or Leave it. The choice runs through that arr
  agent's own tools, so you also get its Allow/Deny. After a Remove, the leftover files are no
  longer tracked and are deleted on a later cycle.
- **Nothing holds it:** with `DOWNLOADS_DELETE=true` it is deleted, and the digest lists what was
  removed and the space recovered. Otherwise it's reported as "would delete".

If qBittorrent or any arr agent can't be read, nothing is deleted or asked about that cycle (unknown
means keep). Deleting goes through the reporter's only write command, which Unraid checks itself:
the folder must be in `downloads.conf`, the path exactly `depth` levels below it, with no hidden or
`..` components and no symlinks, and nothing in it changed for `min_age` days (default 7).

**Daily summary:** at `DOWNLOADS_REPORT_HOUR` (8, local time; -1 = off) a separate message lists every
item with its size, its age, who is using it and when it will be deleted. It is sent even when nothing
is wrong or the folder is empty. If the folder can't be read for 30 minutes, it says that instead.

Set the folders when installing the key (re-run to change them; leaving `DOWNLOADS_DIRS` unset keeps
the current list):
`DOWNLOADS_DIRS=/mnt/cache/appdata/downloads UNRAID=... PVE=... VM=... FROM=... deploy/install-userscripts-access.sh`

## Space changes

A daily message shows what was added to or removed from one share, and the space that used or freed:

```
💾 Data share: +16.3 GB since Dec 2, 8:00 AM
51.0 TB free
Added: 61.4 GB
• movies: `Some Movie (2026)` · +28.1 GB, new
• tv: `Some Show` · +14.6 GB, 6 more files
Freed: 45.1 GB
• movies: `Old Movie (2012)` · −26.8 GB, removed by Reclaimerr (Unwatched Movies)
• tv: `Old Show` · −13.2 GB, removed
• movies: `Other Movie (2024)` · −5.1 GB, replaced by a Radarr upgrade
```

At `SPACE_REPORT_HOUR` (8, local time; -1 = off) the agent asks the reporter for a size per item inside
each top-level folder and compares it with the list from the last report. The 10 biggest changes each
way are listed and the rest added up. The first report only says that tracking started; a quiet day
says "no changes". Figures are net per item, so a replaced file shows only the difference, a rename
shows as one item removed and one added, and a file added and deleted between two reports doesn't show.

If the share is missing or empty, or any of it can't be read, nothing is compared: after 30 minutes the
message says it couldn't be read, and the next report covers that day too. The same goes for a message
that couldn't be sent.

**Why something was removed:** freed items say when a [Reclaimerr](https://github.com/jessielw/Reclaimerr)
cleanup deleted them, with the rule that matched, or when Radarr or Sonarr replaced files with an upgrade.
Anything else stays a plain "removed". List the apps' SQLite databases in
`/boot/config/unraid-agent/removals.conf` on Unraid, one `<name>=<path>` per line; no file means off:

```
Reclaimerr=/mnt/cache/appdata/reclaimerr/database/reclaimerr.db
Radarr=/mnt/cache/appdata/radarr/radarr.db
Sonarr=/mnt/cache/appdata/sonarr/sonarr.db
```

They are opened read-only by the reporter's `removals` command. Use the path on the pool or disk that the
container really uses: SQLite's locks don't carry over between `/mnt/user` and the disk behind it, unless the
share is exclusive. If a database can't be read, the report still goes out and says so. The installer
writes the file from `REMOVALS`.

The share and the top-level folders to leave out are set on Unraid in
`/boot/config/unraid-agent/space.conf` (the agent can't choose them; without the file the report is off):
`SPACE_DIR=/mnt/user/data SPACE_EXCLUDE=personal UNRAID=... PVE=... VM=... FROM=... deploy/install-userscripts-access.sh`

## unraidclaw prerequisites

Reference: [emaspa/unraidclaw](https://github.com/emaspa/unraidclaw) (built against v0.1.37).

- **MCP enabled:** Settings > UnraidClaw > Enable MCP. It's off by default.
- **Unraid API key (ADMIN role)** in Settings > UnraidClaw > Unraid API Key. unraidclaw uses it to
  query `GRAPHQL_URL` (built from "Unraid WebUI Port", default `http://localhost/graphql`). Without it,
  `unraid_health_check` reports `degraded` / `graphqlReachable: false`, and every GraphQL-backed tool
  (array, disks, Docker, VMs, shares, notifications, system info) fails with `INTERNAL_ERROR`. The
  agent reports this as one finding with these fix steps.
- **Pool disks are not in unraidclaw 0.1.37.** Its disk and array tools query only
  `array.disks` and `array.parities`, so a pool-only server shows no disks. Until that changes
  upstream, the agent reads pools (`array.caches`) straight from Unraid's GraphQL API when
  `UNRAID_GRAPHQL_URL` and `UNRAID_API_KEY` are set. Use a read-only Unraid API key, separate
  from unraidclaw's ADMIN key.
- **Read permissions** for the agent's key on the Permissions tab: array, disks, docker, vms,
  notifications, logs, system, plugins. A denial (`FORBIDDEN: Permission denied: docker:read`) is
  reported once, naming the exact grants missing.

## LLM diagnosis (OpenCode Go)

With `OPENCODE_API_KEY` set, the issues marked "yes" above go to `OPENCODE_MODEL` (default `glm-5.3`).
The model may call only unraidclaw tools that are **both** on the agent's read-only allowlist
(`escalate.py: READ_ONLY_TOOLS`) **and** annotated `readOnlyHint` by the server: health, array,
parity, disks, Docker list/inspect/logs, VMs, shares, system, services, notifications, network,
syslog, plugins. Results are redacted and truncated. The same issue set is diagnosed at most once
per `ESCALATE_COOLDOWN_HOURS`.

## TLS

unraidclaw uses a self-signed certificate. Rather than turning verification off, the agent
pins its SHA-256 fingerprint (`UNRAIDCLAW_TLS_FINGERPRINT`). unraidclaw never replaces a
certificate that already has subject alternative names, so the pin only breaks when someone clicks
**Regenerate certificate** (Settings > UnraidClaw > TLS Certificate, which also shows the new
fingerprint). The agent then reports a fingerprint mismatch until you update the variable. The
command to compute the fingerprint is in `.env.example`.

## Deployment

Every push to `main` runs the tests. The deploy job then sends the build context (the generated
`Dockerfile` and `.dockerignore`, `requirements.txt` and the package) and a rendered `agent.env` to
a Docker host. There, the root-owned `agent-deploy` builds the image and replaces the container,
and rolls back if the new one doesn't stay up. Each build pulls the newest base image and runs
`apt-get full-upgrade`, so every deployed image is fully patched. State lives in the
`unraid-data` volume.

| Variable | Expected value |
|---|---|
| `AGENT_HOST` | Address of the Docker host. |
| `PRIORITY` | `high` (default) or `low`. Picks the deploying runner (`[self-hosted, proxmox]` or `[self-hosted, low-priority]`) and sets the container label `homelab.priority`. |
| `BUS_HOST_PORT` | Optional. Host port for the agent bus when several agents share a host. The container still listens on `AGENT_BUS_PORT`. |

To prepare a Docker host, run `deploy/docker-host.sh` from the dockerfile repository. It
installs `agent-deploy`, creates the `deploy` user, allows only the given runners in, and turns
on unattended security upgrades. The LXC deployment below (`deploy/provision.sh`) still works as
an alternative.

### LXC deployment (alternative)

Same pattern as [sonarr-health](../../../sonarr-health): a systemd service
in an unprivileged Proxmox LXC, deployed by GitHub Actions through a self-hosted runner in a
second LXC.

```
 GitHub ──push──▶ runner LXC (gh-runner, runner instance /opt/actions-runner-<repo>)
                    └─ssh deploy@──▶ unraid LXC ──https:9876/mcp──▶ unraidclaw on Unraid
```

Each push to `main` runs the tests on a GitHub-hosted runner and then, once `AGENT_HOST` is set,
deploys through the root-owned installer `/usr/local/sbin/unraid-install`. The installer
rebuilds the venv when requirements change, writes the systemd unit, and rolls back if the
service isn't up after 20 seconds. Pull requests only run the tests.

One-time setup, from an admin workstation with root SSH to Proxmox and `gh` logged in, inside
your clone:

```bash
PVE_HOST=root@<proxmox-ip> deploy/provision.sh   # STORAGE=, BRIDGE=, VLAN=, RUNNER_CTID=, AGENT_CTID= to override
```

It creates (or reuses, by hostname) a `gh-runner` LXC and registers a runner instance for this
repository, creates the agent LXC, authorises the runner's deploy key on it, and sets
`AGENT_HOST`. Several repositories can share one runner LXC, each with its own instance
directory. The repository is detected from the clone; set `GH_REPO=owner/name` to override.
Re-run it after changing the installer.

### Self-hosted runners and public repositories

GitHub advises against attaching self-hosted runners to public repositories, because a pull
request from a fork could run code on your hardware. This workflow runs tests on GitHub-hosted
runners and never runs the deploy job for pull requests, but to be safe:

- Deploy from a **private** copy of this repository, or
- If you keep it public, set Settings → Actions → General → "Fork pull request workflows" to
  require approval for all outside collaborators, and never add the `self-hosted` label to a job
  that runs on `pull_request`.

## Secrets and variables (required before the first deploy)

This repository contains **no secrets**. Add them yourself under **GitHub → Settings → Secrets and
variables → Actions** before the first deploy. The deploy job stops with a clear error if a
required value is missing. Every setting is also documented in `.env.example`.

### Secrets

| Secret | Required | Expected value |
|---|---|---|
| `UNRAIDCLAW_API_KEY` | **yes** | The unraidclaw API key generated under Unraid → Settings → UnraidClaw → API Key Management (shown once). Give it read permissions for array, disks, docker, vms, notifications, logs, system and plugins. |
| `UNRAID_API_KEY` | recommended | A **VIEWER**-role Unraid API key from Unraid → Settings → Management Access → API. Enables pool disks, SMART, CPU/board temperatures, Docker image usage and container update checks. Don't reuse unraidclaw's ADMIN key. |
| `NOTIFY_URLS` | recommended | One or more [Apprise](https://github.com/caronc/apprise/wiki) URLs, comma separated, e.g. `discord://<webhook_id>/<webhook_token>`, `ntfy://ntfy.sh/<topic>`. Without it, findings only go to the agent's log. |
| `OPENCODE_API_KEY` | optional | An [OpenCode](https://opencode.ai/console) API key on the Go plan. Enables LLM diagnosis. |
| `RELEASES_GITHUB_TOKEN` | recommended | A fine-grained GitHub token with **Public repositories (read-only)** access and no permissions, for [container update reports](#container-update-reports). Raises GitHub's limit from 60 to 5,000 API calls an hour. |

### Variables

| Variable | Required | Expected value |
|---|---|---|
| `AGENT_HOST` | **yes** | IP or hostname of the agent LXC. `provision.sh` sets it; the deploy job is skipped until it exists. |
| `UNRAIDCLAW_URL` | **yes** | unraidclaw's MCP endpoint, e.g. `https://192.168.1.10:9876/mcp` (HTTPS; enable MCP in unraidclaw's settings). |
| `UNRAIDCLAW_TLS_FINGERPRINT` | recommended | SHA-256 of unraidclaw's certificate as 64 hex characters (see TLS). Without it, TLS is verified normally, which fails for the default self-signed certificate. |
| `UNRAID_GRAPHQL_URL` | with `UNRAID_API_KEY` | Unraid's GraphQL endpoint on the **WebGUI's HTTP port**, e.g. `http://192.168.1.10/graphql`, or `http://192.168.1.10:88/graphql` if the WebGUI was moved off port 80 (common when a reverse proxy owns 80/443). |
| `CHECK_VMS` | optional | `true` (default); `false` if the server runs no VMs. |
| `SERVER_NOTES` | optional | Free text about your server added to the diagnosis prompt, e.g. `ZFS pool of 8 disks, btrfs cache, no VMs, WebGUI on port 88`. Keeps server specifics out of the code. |
| `DOCKER_IGNORE`, `VM_IGNORE` | optional | Comma-separated container / VM names never to report. |
| `DOCKER_QUIET_WINDOWS` | optional | Comma-separated daily `HH:MM-HH:MM` windows, in the container's `TZ`, when containers stopping is expected, e.g. `05:00-05:10` while an appdata backup stops them one by one. |
| `RELEASE_NOTES`, `UPDATE_SETTLE_MINUTES`, `RELEASE_REPOS` | optional | [Container update reports](#container-update-reports): on/off (default on), quiet minutes before reporting (15), `container=owner/repo` overrides. |
| `USERSCRIPTS_HOST`, `USERSCRIPTS_HOST_KEY` | optional | Turn on the [User Scripts](#user-scripts) check. |
| `USERSCRIPTS_IGNORE` | optional | Comma-separated User Script names never to report. |
| `USERSCRIPTS_IGNORE_LINES`, `USERSCRIPTS_EXTRA_ERRORS` | optional | One regex each: log lines that are never errors / extra error patterns. |
| `DOWNLOADS_STALE_DAYS`, `DOWNLOADS_IGNORE` | optional | [Downloads](#downloads): days before an item is stale (7, 0 = off); one regex of item paths to skip. |
| `DOWNLOADS_REPORT_HOUR` | optional | [Downloads](#downloads): hour of the daily summary (8, local time; -1 = off). |
| `APPDATA_BACKUP_REPORT_HOUR`, `APPDATA_BACKUP_GRACE_MINUTES`, `APPDATA_BACKUP_MAX_RUNTIME_HOURS` | optional | Appdata Backup: daily summary hour (8, local time; -1 = off), missed-run grace (60 min), stuck runtime limit (3 h). |
| `DOWNLOADS_DELETE`, `ARR_BUSES`, `QBIT_URL`, `QBIT_USERNAME`, `QBIT_PASSWORD`, `ASSISTANT_URL`, `ASSISTANT_USER_ID` | optional | [Downloads](#downloads): delete untracked stale items; where the arr queues and qBittorrent are read; who asks you about arr-tracked items. |
| thresholds, `NOTIFICATION_LEVELS`, `TEMP_SENSORS`, `TEMP_GRACE_MINUTES`, `CPU_TEMP_WARN`, `CPU_TEMP_CRIT`, `DOCKER_UPDATES`, `SMART_UNKNOWN_CYCLES`, `INTERVAL_MINUTES`, `RENOTIFY_HOURS`, `OPENCODE_MODEL`, `USERSCRIPTS_GRACE_MINUTES`, `USERSCRIPTS_MAX_RUNTIME_HOURS` | optional | Overrides; see `.env.example` for defaults. |

Changing a variable or secret takes effect on the next deploy: re-run the workflow
(Actions → test-and-deploy → Run workflow).

### Operating

```bash
ssh root@<agent-ip> journalctl -u unraid -f
cat /opt/unraid/app/REVISION
```

The container has a Docker health check (`python -m unraid.health`): it turns `unhealthy` when a
check cycle is more than 15 minutes overdue (`INTERVAL_MINUTES` plus 15) or the agent bus stops
answering `/health`. `docker inspect --format '{{json .State.Health}}' unraid` shows why.

## Agent bus (MCP for an assistant such as Hermes Agent)

Optional. When `AGENT_BUS_TOKEN` is set, the agent serves its tools at `http://<agent>:8765/mcp`
(Streamable HTTP MCP, bearer token) so an assistant you chat with, for example
[Hermes Agent](https://hermes-agent.nousresearch.com) on Discord, can answer questions with live
data: `agent_status`, `agent_last_diagnosis`, `agent_run_check` and the agent's domain tools.

**Actions always need your approval.** MCP clients generally run any tool their model picks, so
destructive tools never run unapproved. `APPROVAL_MODE` picks who asks you:

- **`code`** (default, enforced by the agent): a call only queues the action and the agent sends a
  one-time 6-digit code to `APPROVAL_NOTIFY_URLS`, a channel your assistant **cannot read**. You
  give the assistant the code and it calls `confirm_action(action_id, code)`, which runs exactly
  the stored call. Codes expire in 15 minutes, work once, and three wrong codes cancel.
- **`client`** (buttons in your assistant): the Hermes plugin `integrations/hermes/homelab-approvals` in [sonarr-health](../../../sonarr-health) shows
  **Allow / Deny** buttons before every destructive agent tool, and the agent trusts that. Each
  action is announced to `APPROVAL_NOTIFY_URLS` **before** it runs (if the announcement fails, it
  doesn't run) and its result after, so you see everything that runs. Trade-off: if your assistant
  runs shell commands unsandboxed, its model could read the bus token and call the agent directly,
  bypassing the buttons; `code` mode isn't affected by that.

Without `APPROVAL_NOTIFY_URLS`, actions are refused in both modes.

Install the plugin: copy the folder to `~/.hermes/plugins/homelab-approvals/`, run
`hermes plugins enable homelab-approvals`, and restart the gateway. It gates the MCP servers named
in `AGENT_BUS_SERVERS` (default `sonarr,unraid`), reads which tools are destructive from the agents'
annotations, and asks for every tool if it can't.

| Kind | Name | Expected value |
|---|---|---|
| secret | `AGENT_BUS_TOKEN` | A long random string, also given to your MCP client as `Authorization: Bearer <token>`. Unset disables the endpoint. |
| variable | `APPROVAL_MODE` | `code` (default) or `client` (see above) |
| secret | `APPROVAL_NOTIFY_URLS` | Apprise URL(s) for a channel the assistant can't see, e.g. a Discord webhook `https://discord.com/api/webhooks/<id>/<token>` for a channel where the assistant's bot is denied View Channel. |
| variable | `AGENT_BUS_PORT` | optional, default `8765` |
| variable | `BOT_ALERT_URL` | optional: POST alerts to a bot endpoint instead of `NOTIFY_URLS` (falls back to `NOTIFY_URLS`) |
| variable | `BUS_ACTION_TOOLS` | optional, see above |

Example Hermes `~/.hermes/config.yaml` entry (token kept in `~/.hermes/.env`):

```yaml
mcp_servers:
  unraid:
    url: "http://192.168.1.21:8765/mcp"
    headers:
      Authorization: "Bearer ${AGENT_BUS_TOKEN}"
    timeout: 180
```

## Develop

```bash
pip install -r requirements.txt pytest
python -m pytest -q
python -m unraid --once   # with UNRAIDCLAW_* and STATE_PATH exported
```
