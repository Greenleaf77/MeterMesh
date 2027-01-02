# MeterMesh

MeterMesh is a local, privacy-conscious usage dashboard for Codex, Claude Code, OpenCode, Antigravity, ZCode, and CLIProxy. It incrementally imports usage metadata into one app-owned SQLite index named **Unibase**, deduplicates overlapping live and backup sources, and serves Usage, Requests, and Data Health from committed SQL projections.

![MeterMesh 2.4.2 dashboard showing the All provider scope, Tokens over time, and Models](docs/screenshot-v2.4.2.png)

## Highlights

- The header selector shows **All** and connected providers. **Settings → General → Sources** lists all six supported providers, including those marked **Not installed**.
- During a refresh the header shows the current source and total elapsed time. File counts include unchanged files checked for updates. Database sources show the current step. Saved usage stays visible as each source finishes.
- Usage charts and provider-qualified model totals, with matching model names merged by default in the All scope.
- Dynamic chart colors that assign the strongest base colors to the current leading models before tonal variants.
- Independent visualization ranges with daily, weekly, and monthly token buckets.
- Active-time workday filtering with visible, dimmed non-working-day activity.
- Provider-aware Data Health with index integrity, coverage, and source freshness.
- Privacy-safe Requests with numbered pagination and grouping from 1 minute to 24 hours.
- Save individual dashboard cards or Wrapped slides as PNG, or download the current dashboard view or full Wrapped story as a ZIP of PNGs or a PDF.
- Settings for source and model filtering, non-working weekdays, All-scope aggregation, Resync, and Reset Unibase.
- Retained provenance: disabling one duplicate backup does not remove an event still supported by another source.
- Recorded OpenCode costs remain distinct from pricing estimates and unavailable costs.

## Unibase

The default database is:

```text
~/.metermesh/unibase.sqlite3
```

Override it with `METERMESH_UNIBASE_DB` or `--unibase-db`. Unibase is a rebuildable index. Provider files remain the source of truth and are opened read-only.

MeterMesh never resets or migrates `~/.codex/state_5.sqlite` or OpenCode's `opencode.db`. The old Claude `~/.claude/usage-dashboard.sqlite` is left untouched and is not used by MeterMesh 2.x.

### Historical API rates

**Settings → General → Historical API rates** is on by default. MeterMesh bundles LiteLLM rate history through December 8, 2026. It automatically downloads a month-end catalog for each completed month after the seed month with local usage. Use **Sync rates** to refresh the current catalog and retry missing months on demand. Unibase saves each estimate and its tariff when usable rates are available.

Turn the preference off to recalculate local estimates from the current catalog. Turn it back on to reuse the saved estimates. The backend environment variable `METERMESH_FREEZE_ESTIMATES` overrides the preference when set to `1` (on) or `0` (off), including in Docker.

**Reset Unibase** clears saved estimates and tariffs when no local archives are enabled. If Historical API rates is enabled, the rebuild can freeze eligible estimates again using available rates. While at least one local archive is enabled, Reset retains saved estimates and tariffs, including estimates frozen after archiving, and reapplies enabled archives' frozen costs and tariffs to matching events.

When Historical API rates is enabled on the exporting host, host snapshots v1 carry the saved amount as an estimated cost, which viewers honor even if their local preference is off. The tariff evidence stays in the originating Unibase.

Raw provider logs remain the source of truth for live sources. When an import reconciles a deleted live log, its requests disappear from the dashboard even if they have saved estimates.

To refresh the bundled seed before a release, run `python3 scripts/build_pricing_history_seed.py`.

## Data Sources

Defaults:

```text
Codex:       ~/.codex/sessions/**/rollout-*.jsonl
             ~/.codex/sessions/**/rollout-*.jsonl.zst
Claude:      ~/.claude/projects/**/*.jsonl
OpenCode:    $XDG_DATA_HOME/opencode/opencode.db
             or ~/.local/share/opencode/opencode.db
Antigravity: ~/.gemini/antigravity                           (Desktop/IDE)
             ~/.gemini/antigravity-cli                       (CLI)
             ~/.t3/userdata/providers/antigravity/*/antigravity-acp (T3 Code ACP)
ZCode:       ~/.zcode/cli/db/db.sqlite
             or $ZCODE_STORAGE_DIR/cli/db/db.sqlite
CLIProxy:    ~/.cliproxy/app.db (cpa-usage-keeper SQLite database and WAL sidecars)
```

For the live Codex source, MeterMesh also imports valid absolute rollout paths registered in `state_5.sqlite`. Direct runs automatically include additional Codex profiles such as `~/.codex-work/sessions` without storing their raw paths in Unibase. Docker runs must mount each additional profile at the same absolute path, as described below.

MeterMesh supports OpenCode 1.x, OpenCode 2.0, and databases that contain both schemas.

Antigravity discovery reads only `brain/*/.system_generated/logs/transcript.jsonl` under its source roots. It extracts usage metadata such as timestamps, model names, and token counts without retaining transcript text or reading credentials or account configuration.

Source path overrides:

```text
CODEX_USAGE_DB / --db
CLAUDE_PROJECTS_DIR / --claude-projects
OPENCODE_USAGE_DB / --opencode-db
ANTIGRAVITY_DATA_DIR / --antigravity-dir
ZCODE_USAGE_DB / --zcode-db
CLIPROXY_USAGE_DB / --cliproxy-db
```

`--claude-db` remains accepted for one transition release but does not select the Unibase path.

## Backup Snapshots

MeterMesh discovers backups in each provider's `add_stat/` directory:

```text
~/.codex/add_stat/
~/.claude/add_stat/
<opencode-data-dir>/add_stat/
<antigravity-data-dir>/add_stat/
<zcode-db-parent>/add_stat/
<cliproxy-db-parent>/add_stat/
```

Create the Antigravity `add_stat/` directory yourself if you want to add backups. MeterMesh does not create it during discovery.

For ZCode, create `add_stat/` next to the configured `db.sqlite` if you want to add backups (default: `~/.zcode/cli/db/add_stat/`). MeterMesh creates neither `~/.zcode` nor the ZCode `add_stat/` directory.

For CLIProxy, create `add_stat/` next to the configured database if you want to add backups (default: `~/.cliproxy/add_stat/`). Discovery leaves `~/.cliproxy` and `add_stat/` absent when they do not already exist.

Recommended immutable snapshot layout:

```text
20260701T120000Z--before-reset--8f31a2c4/
├── snapshot.json
└── root/
```

Example manifest:

```json
{
  "format": "metermesh-provider-snapshot",
  "version": 1,
  "id": "stable-snapshot-id",
  "provider": "codex",
  "created_at": "2026-07-01T12:00:00Z",
  "label": "Before reset",
  "root": "root"
}
```

Legacy full copies placed directly under `add_stat` are detected only at fixed safe roots. New backups are registered unchecked. Legacy copies require two stable inventory observations before import.

## Codex Accounting Policy

Codex usage is deduplicated globally across live files, copied subagent histories,
and backups by normalized `last_token_usage` plus canonicalized `rate_limits`.
The earliest available timestamp wins. Session IDs and timestamps deliberately
do not participate in the key: copied history can occur in another session.
Independent requests with identical usage and limits therefore count as one;
different limit snapshots count separately. This is an intentional accounting
tradeoff introduced in commits `c92078b` and `6f9a0db`, not an exact billing ledger.

An incomplete Codex state inventory retains previously indexed files, including
ordinary session files, while importing available new data. Full rebuild still
requires a complete inventory. Providers with no installation or indexed history
are skipped; a missing previously indexed source remains an error.

## CLIProxy Accounting

MeterMesh infers proxy activity sessions from request timing: a gap of more than 10 minutes starts a new session. Historical API rates treat models ending in `:free` and `openrouter/free` as free. In current catalog mode, an explicit rate can override the free-model default.

If a locally indexed Codex, Claude Code, OpenCode, or ZCode client routes requests through CLIProxy, **All** counts the local and proxy records separately by default. Enable **Exclude CLIProxy from All** in **Settings → General → Preferences** to keep CLIProxy out of **All** totals, Requests, and Wrapped. The dedicated **CLIProxy** tab and Data Health remain available.

CLIProxy imports records with non-zero token usage and preserves the `failed` status. Attempts with zero tokens are skipped.

## Privacy

Unibase stores usage metadata, hashed stream/event identities, token components, model/provider identifiers, cost semantics, and source provenance. It does not store prompts, responses, tool output, cwd, attachments, project paths, session titles, credentials, auth tokens, or account identity.

ZCode imports retain normalized usage metadata. Account or plan suffixes in provider identifiers and raw usage, message, and provider metadata payloads are not retained.

CLIProxy imports use strict column-level, read-only access to `usage_events`. MeterMesh reads token counts, model names, timestamps, vendor metadata, and event keys used for deduplication. It never reads `cpa_api_keys`, `usage_identities`, `auth_sessions`, `redis_usage_inboxes`, `api_group_key`, `source`, `auth_index`, `endpoint`, or raw `request_id`.

Requests and Settings APIs omit raw provider IDs and absolute source paths. Source errors are sanitized.

## Run

Requires Node.js `^20.19.0 || >=22.12.0` and Python 3.10+.

Reading compressed Codex histories (`.jsonl.zst`) also requires the `zstd` command
on `PATH` (for example, `brew install zstd` on macOS or `apt install zstd` on
Debian/Ubuntu). The Docker image includes it. Histories are decompressed as a
stream without writing extracted transcripts to disk. Plain and compressed
representations share a checkpoint identity and the same global deduplication.

```bash
npm install
npm run dev:all
```

Open <http://127.0.0.1:8765>.

On macOS, `Start MeterMesh.command` starts both the Python API and Vite frontend.

Direct API server:

```bash
python3 dashboard_api.py --host 127.0.0.1 --port 8766
```

### Run in Docker

`Dockerfile` + `docker-compose.yml` give you a sandboxed runtime: provider sources bind-mounted read-only, Unibase in an isolated volume, host port bound to `127.0.0.1`.

Requires Docker 24+ (or Docker Desktop) with Compose v2. The supplied Compose file supports Linux and macOS paths. On Windows, run it from WSL2 with provider data under the WSL home directory; native `C:\...` paths cannot be preserved inside the Linux container.

The default Compose file expects the Codex, Claude, and OpenCode source directories to exist. Create empty user-owned directories for those providers if they are not installed; fail-fast bind mounts prevent Docker from silently creating them as `root`:

```bash
mkdir -p "$HOME/.codex" "$HOME/.claude" "$HOME/.local/share/opencode"
```

```bash
docker compose up -d                                                # macOS or WSL2
METERMESH_UID=$(id -u) METERMESH_GID=$(id -g) docker compose up -d  # Linux
```

Open <http://127.0.0.1:8765>.

Linux needs the extra ids because bind mounts there preserve host ownership — see [Linux: run as yourself](#linux-run-as-yourself).

#### Path mapping

Provider sources are bind-mounted **read-only** at the *same absolute path* they occupy on the host: `~/.codex` appears inside the container as `/home/you/.codex` (or `/Users/you/.codex` on macOS), not at a rewritten location.

| Host path | Container path | Env var | What it is |
|-----------|----------------|---------|------------|
| `~/.codex` | identical | `CODEX_USAGE_DB=$HOME/.codex/state_5.sqlite` | Codex live source + `add_stat/` backups |
| `~/.claude` | identical | `CLAUDE_PROJECTS_DIR=$HOME/.claude/projects` | Claude `projects/**/*.jsonl` + `add_stat/` backups |
| `~/.local/share/opencode` | identical | `OPENCODE_USAGE_DB=$HOME/.local/share/opencode/opencode.db` | OpenCode live source + `add_stat/` backups |
| `~/.gemini/antigravity` (optional) | identical | `ANTIGRAVITY_DATA_DIR=$HOME/.gemini/antigravity` | Antigravity Desktop/IDE transcripts + `add_stat/` backups |
| `~/.zcode` (optional) | identical | Auto-detected, or `ZCODE_USAGE_DB=$HOME/.zcode/cli/db/db.sqlite` | ZCode live database + `cli/db/add_stat/` backups |
| `~/.cliproxy` (optional) | identical | Auto-detected, or `CLIPROXY_USAGE_DB=$HOME/.cliproxy/app.db` | CLIProxy Usage Keeper database, SQLite WAL sidecars, and `add_stat/` backups |
| — (named volume) | `/data/unibase` | `METERMESH_UNIBASE_DB=/data/unibase/unibase.sqlite3` | Rebuildable index and only persistent app data |

Mounting at identical paths is deliberate. Codex's `state_5.sqlite` records each session's rollout file as an **absolute** host path (`/home/you/.codex/sessions/…`). Mounted anywhere else, those paths would not resolve inside the container. Compose therefore reads `$HOME` from your shell and refuses to start if it is unset.

To index Antigravity Desktop/IDE, uncomment the optional read-only bind mount in `docker-compose.yml` if the host directory exists. For CLI or T3 Code ACP history, add same-path read-only bind mounts for the existing CLI source or individual ACP directories you want to index. No Antigravity directory is required to start the container.

To index ZCode, uncomment its optional read-only bind mount in `docker-compose.yml` if `~/.zcode` exists. For a custom location, mount the existing storage directory at the same absolute path and set `ZCODE_STORAGE_DIR` or `ZCODE_USAGE_DB` in the container. No ZCode directory is required to start the container.

To index CLIProxy, uncomment its optional read-only bind mount in `docker-compose.yml` if `~/.cliproxy` exists. Mount the keeper directory so SQLite can see `app.db` alongside `app.db-wal` and `app.db-shm` when present. For a custom location, mount the existing directory at the same absolute path and set `CLIPROXY_USAGE_DB` in the container. No CLIProxy directory is required to start the container.

If a read-only source has no `add_stat/` directory, backup discovery continues with the live source only. Existing snapshots remain visible through the read-only bind; MeterMesh never creates or writes `add_stat/` inside the container.

#### Linux: run as yourself

On macOS, Docker Desktop remaps ownership on bind mounts and the defaults work as-is. On Linux, bind mounts preserve host ownership and mode: `~/.codex` and `~/.claude` are commonly `0700` with `0600` files owned by you, so the container's default uid `10001` cannot even traverse them. Pass your own ids:

```bash
METERMESH_UID=$(id -u) METERMESH_GID=$(id -g) docker compose up -d
```

Persist it by putting the same two lines in a `.env` file next to `docker-compose.yml`:

```
METERMESH_UID=1000
METERMESH_GID=1000
```

The container still reaches the Unibase volume, which is owned by gid `10001` and group-writable — compose adds that gid as a supplementary group.

#### Custom source paths

If your provider data is not under the defaults, edit the `volumes` and `environment` blocks in `docker-compose.yml` together, keeping both sides of each mount identical:

```yaml
environment:
  CODEX_USAGE_DB: /opt/codex/state_5.sqlite   # ← must match the mount below
volumes:
  - type: bind
    source: /opt/codex
    target: /opt/codex                        # ← same absolute path
    read_only: true
    bind:
      create_host_path: false
```

Keep the host and container sides equal. Mapping a source to a different container path breaks Codex's absolute `rollout_path` lookups, as described above.

Additional Codex profiles referenced by `state_5.sqlite` need their own same-path read-only mounts. For example, add this alongside the default `~/.codex` mount:

```yaml
volumes:
  - type: bind
    source: ${HOME}/.codex-work
    target: ${HOME}/.codex-work
    read_only: true
    bind:
      create_host_path: false
```

#### Storing Unibase in a host directory

Unibase lives in a named volume by default. To inspect or back it up without `docker compose cp`, bind-mount it instead — but note this needs **both** steps on Linux, or the container cannot write its index:

```bash
mkdir -p ./unibase                                              # 1. create it yourself
METERMESH_UID=$(id -u) METERMESH_GID=$(id -g) docker compose up -d  # 2. run as its owner
```

```yaml
volumes:
  - type: bind
    source: ./unibase
    target: /data/unibase
    bind:
      create_host_path: false
  # …source mounts unchanged…
```

If Docker creates `./unibase` itself it makes it `root:root`, and the container — which never runs as root — cannot write there. `create_host_path: false` turns that silent failure into a startup error instead. Creating the directory without also passing `METERMESH_UID` fails the same way, since the default uid `10001` does not own it.

#### Sandbox guarantees

| Concern | Mitigation |
|---------|------------|
| Writes to provider sources | Blocked — bind-mounted read-only; absent `add_stat/` directories are treated as having no backups |
| Network exposure | Host port bound to `127.0.0.1:8765` only |
| Privilege escalation | `no-new-privileges`, `cap_drop: ALL`, non-root uid 10001 |
| Persistent app data | Only `/data/unibase` (group-writable to gid 10001, not world-writable) |

#### Updating to a new MeterMesh version

The version (`package.json`) and SPA (`dist/`) are baked in at build time; the container does no runtime git fetch.

```bash
git checkout main && git pull origin main          # latest, or:
git fetch && git checkout v2.2.1                  # pin a tag

docker compose build                               # rebuild image
docker compose up -d                               # recreate container
```

Unibase and the source bind mounts survive the rebuild. MeterMesh migrates existing Unibase indexes automatically. Use **Reset** in Settings if you need a clean rebuild of the index.

- Run `docker compose build --pull` periodically to refresh the pinned base images against security patches, independent of MeterMesh releases.

#### Smoke test

`tests/docker/smoke.sh` builds the image and runs it against throwaway fixtures: private `0700` sources, no pre-existing `add_stat/`, a Codex `state_5.sqlite` holding absolute rollout paths, and read-only ZCode and CLIProxy mounts. It checks indexed token totals (including a CLIProxy event committed only to the WAL) and the connected-provider list:

```bash
tests/docker/smoke.sh
```

It uses its own compose project name and tears itself down afterwards, so it will not disturb a running `docker compose up -d` instance. A few assertions cover Linux-only bind-mount ownership behaviour and report `SKIP` on macOS.

## Settings And Maintenance

- **Apply** persists source, model, non-working weekday, and All-scope aggregation preferences with optimistic revision checking.
- **Exclude CLIProxy from All** applies immediately to Usage, Requests, and Wrapped without Resync or Reset.
- **Resync** reloads enabled sources and local archives and deduplicates usage without clearing the existing index.
- **Reset Unibase** requires `RESET UNIBASE` and preserves settings and the source registry. It rebuilds usage in a staging database by restoring enabled local archives and fully scanning enabled sources. After `PRAGMA integrity_check` passes, SQLite's `backup()` atomically replaces the live index. If the rebuild fails before the swap, the previous index stays intact. A successful rebuild with nothing to import finishes in `ready` with 0 events.
- Usage, Requests, and Data Health continue reading the previous committed database while staging is built.

## Local Archive Snapshots

Create compact, immutable, privacy-safe SQLite snapshots (`*.mmarchive.sqlite`, ~230 B/event — ~65 MiB for ~300k events) so you can delete tens of gigabytes of old raw provider logs while keeping **Usage**, **Requests**, **Wrapped**, **Historical API rates**, and **Multi-Host Federation** intact with zero duplicates.

- Manage snapshots in **Settings → General → Local sources → Archives → Manage** (**Create & verify**, optional **Before date**, **Verify**, **Retire Codex**, **Disable/Enable**, **Delete**), or via CLI (`python3 dashboard_api.py archive create|list|verify|import|enable|disable|retire-codex|delete`).
- MeterMesh never auto-deletes raw logs; archives preserve **MeterMesh usage statistics only** (keep an off-disk copy before deleting transcripts or app state).
- Live logs always win over archives on `(provider, event_key)`, so keeping a snapshot as a backup changes dashboard totals by 0, and creating a new cumulative snapshot later automatically rolls up previous archives + new live logs so you can remove superseded older snapshots.

See **[LOCAL_ARCHIVES.md](LOCAL_ARCHIVES.md)** for the full step-by-step workflow (passive backup, selective log pruning, Codex rollout retirement, OpenCode `VACUUM`, cumulative roll-ups), edge-case guarantees, and CLI reference.

## Multi-Host Snapshots

Offline inbox snapshots let MeterMesh combine usage across multiple machines without network access from the dashboard process. When `peers.json` is configured, the dashboard can also run an opt-in background peer pull scheduler over HTTPS or explicitly allowed loopback HTTP.

Each machine indexes its own providers locally and exports a standalone, read-only SQLite snapshot (`*.mm.sqlite`) containing only `host_meta` and committed `active_events` (no prompts, credentials, or raw file paths):

```bash
# Export the last committed local index:
python3 dashboard_api.py export /path/to/myhost.mm.sqlite

# Refresh local sources first and stream binary SQLite to stdout (e.g. over SSH):
ssh myserver "python3 /path/to/MeterMesh/dashboard_api.py export --refresh -" \
  > ~/.metermesh/inbox/.myserver.mm.sqlite.tmp \
  && mv ~/.metermesh/inbox/.myserver.mm.sqlite.tmp ~/.metermesh/inbox/myserver.mm.sqlite
```

Incoming snapshots from `~/.metermesh/inbox/` and any read-only `--sync-dir` (`METERMESH_SYNC_DIR`, safe for Docker `:ro` mounts) are scanned in the background (at startup, periodically, and on Refresh), copied into MeterMesh's private cache (`~/.metermesh/remotes/<host_id>/`), validated strictly, and federated read-only via SQLite `ATTACH DATABASE`. Host IDs must be 2–64 lowercase alphanumeric/dash/underscore slugs (`^[a-z0-9][a-z0-9_-]{1,63}$`).

To automatically export this host's own snapshot after local refreshes into a shared folder (Syncthing, iCloud Drive, Dropbox, Tailscale Drive, NFS), set `--export-dir` / `METERMESH_EXPORT_DIR` explicitly alongside `--sync-dir` / `METERMESH_SYNC_DIR`.

To remove a cached remote host permanently from a viewer, call `POST /api/hosts/forget` with `{"host_id": "<id>", "confirmation": "FORGET <id>"}`, which deletes its cached files and records `<id>` in `~/.metermesh/remotes/ignored_hosts.json` so neither inbox scans nor HTTP peer pulls resurrect it. To restore a previously forgotten host later, click **Restore** in Data Health, call `POST /api/hosts/unforget` with `{"host_id": "<id>"}`, or run `python3 dashboard_api.py unforget <id>`.

### Optional Live HTTP(S) Peer Sync

For live pull-based sync from a remote host (such as a headless VPS running CLIProxy / `cpa-usage-keeper` or a second machine over Tailscale, WireGuard, or `ssh -L`), MeterMesh provides a standalone, read-only export server (`export_server.py`) and an opt-in viewer pull client (`peers.json`).

**Remote exporter (standalone process — never mounts dashboard write/admin routes):**

```bash
# 1. Create a high-entropy bearer token (>= 32 chars, owner-only 0600):
python3 -c 'import secrets; print(secrets.token_urlsafe(36))' > ~/.metermesh/export.token
chmod 600 ~/.metermesh/export.token

# 2a. Behind Caddy / nginx / tailscale serve (strictly binds to loopback):
python3 export_server.py --behind-tls-proxy --host 127.0.0.1 --port 8766 \
  --token-file ~/.metermesh/export.token --host-id vps-cliproxy --host-name "VPS CLIProxy" \
  --refresh-interval 300

# 2b. Direct TLS (Tailscale / WireGuard / private CA, stdlib ssl):
python3 export_server.py --host 100.64.0.10 --port 8766 \
  --tls-cert ~/.metermesh/certs/server.crt --tls-key ~/.metermesh/certs/server.key \
  --token-file ~/.metermesh/export.token --refresh-interval 300

# 2c. SSH tunnel (exporter on loopback 127.0.0.1:8766, viewer forwards ssh -L 18766:127.0.0.1:8766):
python3 export_server.py --host 127.0.0.1 --port 8766 --token-file ~/.metermesh/export.token
```

In Docker, place your `0600` token at `~/.metermesh/export.token` and TLS cert/key under `~/.metermesh/certs/` (`export.crt`, `export.key`) owned by `METERMESH_UID`/`METERMESH_GID` (or override `METERMESH_EXPORT_TOKEN_HOST_PATH` / `METERMESH_EXPORT_CERTS_HOST_DIR`), and start the exporter-only service without exposing the dashboard:

```bash
METERMESH_UID=$(id -u) METERMESH_GID=$(id -g) \
  docker compose --profile export up -d metermesh-export
```

For headless Docker hosts using `METERMESH_EXPORT_REFRESH_INTERVAL`, also uncomment the relevant read-only provider bind mount(s) (e.g. `~/.cliproxy`) in `docker-compose.yml`.

**Viewing host (`~/.metermesh/peers.json` or `--peers-file` / `METERMESH_PEERS_FILE`, strictly `0600` and read-only to the web UI):**

```json
{
  "version": 1,
  "peers": [
    {
      "host_id": "vps-cliproxy",
      "display_name": "VPS CLIProxy",
      "url": "https://cliproxy.tailnet.ts.net:8766",
      "token_file": "/home/user/.metermesh/tokens/vps-cliproxy.token",
      "ca_cert": "/home/user/.metermesh/certs/tailnet-ca.pem",
      "poll_interval_seconds": 300,
      "enabled": true
    }
  ]
}
```

- Non-loopback `http://` URLs are strictly rejected; only `https://` (with TLS verification) or literal loopback `http://127.0.0.1` / `http://[::1]` (for `ssh -L` tunnels, requiring explicit `"allow_insecure_loopback": true` on the peer entry) are permitted.
- Downloads never follow 3xx redirects, stream through a strict uncompressed byte cap, verify `host_meta.host_id == peer.host_id`, and publish through the same immutable validation cache as offline snapshots (preserving the last valid cached version on any error).
- Clicking **Refresh** triggers asynchronous peer pulls in parallel with local sync; `/api/unibase/status` exposes in-flight `peer_sync` state so the UI updates automatically as peers finish (`304 Not Modified` updates `last_success_at`).

Each host should index its own independent provider history; if two installations index the same copied provider files (or both local CLI logs and a shared CLIProxy instance proxying those same requests), federated totals will count overlapping turns twice.

## API

```text
GET  /api/usage
GET  /data.json              compatibility alias
GET  /api/requests
GET  /api/wrapped
GET  /api/settings
POST /api/settings
POST /api/sources/refresh
POST /api/pricing/refresh
POST /api/pricing/historical/sync
GET  /api/archives
POST /api/archives/create
POST /api/archives/verify
POST /api/archives/toggle
POST /api/archives/retire-codex
POST /api/archives/delete
POST /api/hosts/forget
POST /api/hosts/unforget
POST /api/unibase/reset
POST /api/unibase/resync
GET  /api/unibase/status
```

The default provider scope is `all`. Use `provider=codex`, `provider=claude`, `provider=opencode`, `provider=antigravity`, `provider=zcode`, or `provider=cliproxy` to select a single provider. When remote host snapshots are cached, use `host=all`, `host=local`, or `host=<host_id>` across `/api/usage`, `/data.json`, `/api/requests`, and `/api/wrapped`. Usage responses include `available_providers` scoped to the active host.

Active time accepts `workdays=1`. When enabled, configured non-working weekdays are excluded from totals and averages but remain visible as dimmed chart activity. The persistent **Workdays only** toggle switches the visualization back to all calendar days.

Archive creation returns HTTP 202 with an operation ID. Poll `/api/unibase/status?operation_id=<id>` for progress and the verification summary. The archive listing can return `busy: true` with a summary while Unibase maintenance is running. Archive actions use opaque archive IDs.

## Verification

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
node --test tests/*.test.mjs
npm run build
npm run check
```

`npm run check` uses configured local provider data. Unit tests use synthetic privacy-safe fixtures.

## Contributors

- [@Greenleaf77](https://github.com/Greenleaf77) — creator and maintainer
- [@nisaev](https://github.com/nisaev) — contributor
- [@maximkuzmin](https://github.com/maximkuzmin) — contributor
- [@derban7ikus](https://github.com/derban7ikus) — offline read-side host snapshot federation ([#23](https://github.com/Greenleaf77/MeterMesh/pull/23)) and optional export-only HTTP(S) peer pull sync ([#25](https://github.com/Greenleaf77/MeterMesh/pull/25))
- [@alelyanov](https://github.com/alelyanov) — local archive/snapshot design ideas ([#26](https://github.com/Greenleaf77/MeterMesh/pull/26)) and large-history cache & performance analysis ([#27](https://github.com/Greenleaf77/MeterMesh/issues/27))

## License

MIT. See [LICENSE](LICENSE).
