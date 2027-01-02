# Changelog

## 2.8.4 - 2027-01-02

- The dashboard now shows the current source and elapsed time during a refresh. File sources show how many files have been checked, including unchanged files. Database sources show the current step.
- Fixed extra zero-token days at the start of the daily heatmap. The grid now leaves dates before the selected range blank and still shows days with no usage inside the range.
- Restart MeterMesh after updating to enable the new progress counters. No Unibase reset is needed.

## 2.8.3 - 2026-12-29

- Fixed Windows Codex imports of compressed rollouts and duplicate extended paths. The next Windows scan refreshes cached model assignments automatically (#29).

## 2.8.2 - 2026-12-09

- Added **Exclude CLIProxy from All** (`exclude_cliproxy_from_all`, off by default) in Unibase schema v18 (`unibase.py`), Settings → General → Preferences, Usage, Requests, and Wrapped so users who route a local client through CLIProxy on the same machine can prevent double-counting in **All** while keeping the dedicated **CLIProxy** tab and **Data Health** intact; added a quiet conditional caveat below the **All** hero KPIs when CLIProxy is included alongside another active provider, and eliminated SQLite `TEMP B-TREE` sorting in `_activity_timestamps` when CLIProxy is excluded.
- Fixed Python 3.10 compatibility for 9-digit nanosecond CLIProxy timestamps across Requests, Local Archives, and Host Snapshots via a shared `parse_iso_timestamp()` helper in `unibase.py` with strict UTC offset range validation (preserving the raw nanosecond `timestamp_utc` string).
- Fixed Requests `24h` grouping bounds across midnight-skipping/folding DST transitions (`America/Havana`, `America/St_Johns`), added explicit UTC offset disambiguation in `formatRequestWindow` on offset-crossing windows, surfaced `host_coverage` and CLIProxy `failed` status in `/api/requests` and the Requests table, and replaced the hardcoded `"Recorded by OpenCode"` label with the event's actual provider (`"Recorded by ZCode"` for ZCode).
- Improved cost reporting accuracy without changing Wrapped or PNG card layouts: Wrapped share cards now render `N/A` instead of `$0` in the existing `EST. API VALUE` slot when zero events are priced (with `priced_requests`/`unpriced_requests` metadata in `wrapped_usage.py`), and the remote-host **API estimate** caption accurately distinguishes `Historical rates`, `Remote saved estimates`, `Live catalog`, and `Bundled fallback`.
- Switched `host_snapshots.APP_VERSION` to read from `package.json` (falling back to `unknown`) and copied `package.json` into the runtime stage of `Dockerfile` so exported host snapshots always record the live release version.
- Updated `LOCAL_ARCHIVES.md`, `README.md`, Settings Reset copy, and `package.json` `engines.node` (`^20.19.0 || >=22.12.0`): corrected OpenCode cleanup order (quit OpenCode → import/Resync → create & verify archive → clean DB), replaced outdated `Full reindex` references with actual `Resync`/`Reset Unibase` staging rebuild and local-archive estimate retention semantics, separated offline snapshots from optional HTTP peer pull in `README.md`, and documented all live POST API routes.

## 2.8.1 - 2026-12-08

- Optimized cold `/api/usage` aggregation queries in `dashboard_api.py` and `host_snapshots.py` with zero schema changes and bit-for-bit JSON parity (#27):
  - Added `FederatedReadContext.attached_sources` so usage SQL passes query local `main.active_events` and attached remote snapshots directly, bypassing the `UNION ALL` CTE co-routine while preserving arbitrary-precision Python int merging for int64 overflow safety.
  - Omitted the `disabled_models` subquery predicate when no models are disabled, enabling O(log N) covering-index seeks for `_usage_time_bounds` and avoiding temp B-tree sorts for `_activity_timestamps`.
  - Replaced per-row SQLite `date(...)` / Python `mm_local_day` UDF calls with integer local-day bucketing and pure-SQL piecewise `CASE` expressions across DST offset transitions (with automatic fallback for wide ranges or pre-epoch timestamps).
  - Reused already-computed usage aggregates for covered chart ranges (such as default `range=all, chart_range=30d`, with a midnight-fold DST guard) and skipped redundant `_repriced_models` scans when the chart window lies inside the usage range.
  - Accelerated `_activity_timestamps` and `activity_from_timestamps` via `cursor.row_factory = None`, cached local-day boundaries, and DST-transition-aware interval splitting (including midnight-fold transitions).
- Added thread-safe in-flight singleflight coalescing in `DashboardHandler.usage_payload` so concurrent cold misses for the same `cache_key` share one aggregation pass and receive independent payload copies, while keeping uncacheable active-sync reads unshared and guarding cache epoch invalidation with a reentrant `RLock` even on direct `USAGE_RESPONSE_CACHE.clear()` calls.
- Added comprehensive parity, query-plan, DST, int64-overflow, and singleflight concurrency tests in `tests/test_usage_query_optimization.py`.

## 2.8.0 - 2026-12-08

- Added **Local Archive Snapshots** (`local_archives.py`, detailed guide in `LOCAL_ARCHIVES.md`): compact, immutable, privacy-safe standalone SQLite archives (`*.mmarchive.sqlite`, `format_version=1`, `WITHOUT ROWID`, stream dictionary, 32-byte binary `payload_hash`, inline frozen tariffs, ~230 B/event) stored in an owner-only `0700` `archives/` directory with an atomic `catalog.json`, shared inter-process lock (`.metermesh-archives.lock`), `dir_fd` + `O_NOFOLLOW | O_NONBLOCK` + `os.link` publication, 2-scope 3-state restore parity verification, cumulative roll-up inheritance, exact `Superseded` evaluation, and explicit Codex rollout retirement with automatic revocation on file modification.
- Upgraded Unibase to **schema v17** (`unibase.py`): added `sources.kind = 'local_archive'`, per-occurrence `event_occurrences.origin_priority` ranking across both `rebuild_active_events` windows (preserving live > archive-of-live > backup precedence across arbitrary cumulative archive generations), canonical event normalization before `event_payload_hash()` with transactional legacy hash repair, CLIProxy `failed` flag threading, proven ZCode `model_usage → message` key aliasing across both Resync and Reset, and preservation of late-frozen estimates across Reset when archives are active.
- Added minimalist **Settings → General → Local sources → Archives** management UI (async background `archive_create` with live progress, confirmation guardrails, `Superseded` badge, separate `verified_at` and `integrity_verified_at` timestamps), **Data Health** archive status & error degradation, `/api/archives*` HTTP endpoints (same-origin protected with Vite proxy `Host` header preservation), and full CLI (`dashboard_api.py archive create|list|verify|import|enable|disable|retire-codex|delete`).
- Fixed `USAGE_RESPONSE_CACHE` TTL to start upon successful aggregation completion rather than before SQL execution so slow cold loads still receive the full 30-second cache reuse window (#27).
- Added `@alelyanov` to `Contributors` in `README.md` and `package.json`.

## 2.7.0 - 2026-12-08

- Added **Historical API rates** (on by default) backed by a bundled compact LiteLLM historical pricing seed (`pricing_history_seed.json`, covering 2025-12 through 2026-12-08 across 1,573 changed/removed models, plus `scripts/build_pricing_history_seed.py` for release refreshes) and automatic post-seed monthly snapshot sync (`pricing-history/<YYYY-MM>.json` using TOCTOU-safe `dir_fd` + `O_NOFOLLOW` + `O_NONBLOCK` + kernel-atomic `os.link`).
- Added local append-only estimate freezing in Unibase schema v16 (`usage_history.py`, `estimate_tariffs`, `frozen_estimates`, `restore_frozen_estimate` range-checked trigger, `app_settings.historical_pricing`, atomic `generation` invalidation for Wrapped and export snapshots, cold-start protection against cementing `bundled fallback`, and `METERMESH_FREEZE_ESTIMATES` env override for CLI/Docker).
- Updated Dashboard, Requests, Wrapped, and host snapshot v1 export to respect the effective Historical API rates setting (toggling on/off switches instantaneously without losing frozen history; exporting hosts omit frozen `estimated` amounts when disabled while preserving `recorded` costs).
- Added minimalist UI controls: **Historical API rates** toggle + **Sync rates** button (`POST /api/pricing/historical/sync`) in Settings → General → Preferences, a one-line pricing mode note in the **API estimate** hero card, and cost-basis tooltips in Requests.

## 2.6.1 - 2026-12-06

- Renamed the Settings → General `Sources` section to `Local sources` with explicit copy explaining that these entries index local sources on this machine into the local Unibase.
- Added a read-only `Remote hosts` section in Settings → General (automatically hidden in single-host setups) showing cached remote hosts (transport badge, provider badges, event count, and sync/error state), configured uncached HTTP peers, and forgotten hosts with an interactive **Restore** button (`POST /api/hosts/unforget`) that preserves unsaved Settings drafts, survives tab switches and close/reopen races, and offers **Retry refresh** if the post-restore refresh fails.
- Added a `Contributors` section in `README.md` and `contributors` metadata in `package.json` crediting `@Greenleaf77`, `@nisaev`, `@maximkuzmin`, and `@derban7ikus`.

## 2.6.0 - 2026-12-06

- Added offline, read-side multi-machine usage federation via standalone validated SQLite host snapshots (`*.mm.sqlite`, format v1) in `host_snapshots.py`, leaving `unibase.py` and `SCHEMA_VERSION = 15` untouched. Includes CLI export (`python3 dashboard_api.py export <path|-> [--refresh] [--host-id ...] [--host-name ...] [--meta-out ...]`), read-only inbox discovery (`--sync-dir` / `METERMESH_SYNC_DIR`), opt-in auto-export (`--export-dir` / `METERMESH_EXPORT_DIR`), private `0700`/`0600` immutable cache storage with `O_NOFOLLOW`, strict schema/UTF-8/NUL/overflow validation, coalesced background inbox scanning off the read path, and read-only `ATTACH DATABASE` (`trusted_schema = OFF`, `query_only = ON`) federation across Usage, Requests (`v2:` filter-bound pagination tokens), Wrapped (`(host, provider, stream)` session scoping), and Data Health (#13, #23).
- Added optional, opt-in live HTTP(S) peer pull sync (#24, #25): standalone read-only `export_server.py` (never imports dashboard write/admin routes; exposes only authenticated `GET`/`HEAD` on `/api/export/meta` and `/api/export` with mandatory Bearer auth, per-IP rate limiting, direct TLS via `--tls-cert`/`--tls-key` or loopback-only `--behind-tls-proxy`, weak `ETag` + `304 Not Modified`, gzip precompression, bounded request/write deadlines, and optional headless `--refresh-interval`), paired with `http_peer_sync.py` (`0600` file-only `peers.json`, strict HTTPS or explicit `allow_insecure_loopback: true` for `127.0.0.1`/`::1`, zero redirects, gzip-bomb/deadline/host-pinning guards, hot config reload, and async parallel pulls triggered on Refresh).
- Added multi-host UI support and lifecycle controls: two-row multi-host header layout (keeping single-host setups completely unchanged), `?host=` URL sync with cold-start bookmark preservation, host-scoped PNG/ZIP/PDF/poster export filenames and partial-coverage indicators, Wrapped explicit host-fallback guard (`host_unavailable`), `POST /api/hosts/forget`, `POST /api/hosts/unforget`, CLI `unforget`, and Data Health remote peer status + **Restore** action.
- Added Docker support for multi-machine workflows: `export`, `serve-export`, and `unforget` entrypoint subcommands, `METERMESH_PEERS_FILE`, and an opt-in `metermesh-export` Compose service under `profiles: ["export"]`.

## 2.5.2 - 2026-12-05

- Added CLIProxy (`cliproxy`) as a built-in read-only usage provider reading `cpa-usage-keeper`'s SQLite `app.db` + WAL via `--cliproxy-db`, `CLIPROXY_USAGE_DB`, or `~/.cliproxy/app.db` (non-intrusive when absent), with a strict column-level SQLite authorizer, privacy-safe model/provider normalization, Unibase schema v15 migration, and optional Docker mount support.
- Computed inferred 10-minute CLIProxy activity sessions (nanosecond-accurate) after global deduplication inside `active_events` so live sources, physical snapshots, Usage, and Wrapped stay conflict-free and consistent.
- Priced `:free` models and `openrouter/free` at `$0.00` via the shared pricing resolver when no explicit catalog rate exists, keeping them out of Usage's unpriced-model list.
- Added CLIProxy branding in the dashboard and Wrapped, horizontal scrolling for the 7-tab provider switcher on narrow viewports, URI escaping for SQLite paths containing `#` or `?`, and hid uninstalled zero-history sources from Data Health source rows and registered counts while keeping all six providers in Settings.
- Added zero-dependency client-side export for dashboard cards and Wrapped slides: save any individual card or slide as a crisp PNG, or export the active dashboard view / complete Wrapped story as a ZIP archive or multi-page PDF report while keeping Wrapped's existing 1080×1920 share poster export intact.

## 2.5.1 - 2026-12-05

- Added ZCode (Z.ai) as a built-in read-only usage provider with auto-discovery via `--zcode-db`, `ZCODE_USAGE_DB`, `ZCODE_STORAGE_DIR`, and `~/.zcode/cli/db/db.sqlite` (without creating directories when ZCode is not installed), plus a Unibase schema v14 migration and optional Docker mount support.
- Shared the OpenCode-compatible SQLite reader across OpenCode and ZCode with strict string-only `modelId`/`providerId` key fallbacks, unlinked `model_usage` ledger ingestion (`compact`, `session_title`) without double-counting, privacy-safe `account:*` provider normalization, and WAL-aware SQLite backup inventory tracking.
- Improved LiteLLM pricing lookup with `zai/` and `zhipu/` prefixes plus vendor-preserving case-insensitive matching so bare `GLM-*` models (and future Z.ai releases) price automatically.
- Updated the top provider switcher to display only `All` and connected/installed providers (with automatic fallback to `All` when an unavailable provider is selected) while keeping all five providers visible in Settings, and scoped Data Health provider cards cleanly.

## 2.5.0 - 2026-12-05

- Added MeterMesh 2026 Wrapped, an offline story of up to 12 slides with 12-month calendars, a 24-hour clock, a Time-Zone Twin globe, Provider Arena, cache and reasoning insights, and 1080×1920 PNG export. Set `METERMESH_WRAPPED_ENABLED=0` to disable it.
- Added a sync guard during Unibase scans and operations, and a Cover action to retry live pricing via `POST /api/pricing/refresh` when Wrapped uses bundled fallback rates.
- Added Claude Code v2.1.3xx log compatibility, including nested subagent logs, non-destructive deduplication on resync, and a Unibase v13 migration.
- Added Claude 5.x offline rates and separate Anthropic prompt-cache write pricing for 5-minute (`1.25×`) and 1-hour (`2.0×`) writes.

## 2.4.2 - 2026-11-30

- Refreshed the dark dashboard interface with a neutral space-black palette, frosted toolbar and modals, luminous layered bento metric tiles with glass icon medallions and subtle top specular highlights, and refined macOS-style segmented controls and toggle switches while preserving all existing content, hover tooltips, model highlighting, and sorting behavior.
- Upgraded metric sparklines to smooth vertical SVG gradient fills and eliminated x-axis end-label overlap on `Tokens over time` and `Active time` charts.
- Widened desktop layout balance and refined `Models` and `Daily Breakdown` table typography and single-line model names so all columns display cleanly without horizontal clipping on wide screens.
- Updated the README screenshot for `2.4.2` showing the `All` scope with `Tokens over time` and `Models` active and all table columns visible.
- Attributed model-less Antigravity `CHECKPOINT` usage records to the session's active model instead of `(unknown)` (with `PARSER_VERSION = 2` so existing Unibase indexes reimport affected transcripts automatically).

## 2.4.1 - 2026-11-30

- Ranked Models and Favorite model by total tokens including cached input, and used the same total to calculate each model's Share.
- Added clickable, keyboard-accessible sorting to every column in Models and Daily Breakdown.
- Added offline pricing for GPT-6 Luna, GPT-6.1 Terra, Claude Opus 4.6, and Claude Haiku 4.5.
- Improved live LiteLLM pricing with gzip downloads, an 8-second timeout, and a background fetch at startup. Failed refreshes retry after 30 seconds and reuse the last successful catalog from memory or disk.

## 2.4.0 - 2026-11-29

- Added a dedicated Antigravity tab with its own logo, All scope integration, a Gemini group in Settings Sources and Models, and Antigravity coverage in Data Health and Requests.
- Added automatic read-only transcript discovery for Antigravity Desktop/IDE (`~/.gemini/antigravity`), CLI (`~/.gemini/antigravity-cli`), and T3 Code ACP (`~/.t3/userdata/providers/antigravity/*/antigravity-acp`), with `ANTIGRAVITY_DATA_DIR` and `--antigravity-dir` overrides, `add_stat/` backups, and a Unibase schema v12 migration.
- Added API-equivalent pricing lookup for Gemini/Antigravity and GPT-6.x, recognizing LiteLLM's `gemini/`, `google/`, and `vertex_ai/` prefixes, normalizing effort suffixes, and updating offline fallback rates.
- Added support for OpenCode 2.0 (`session_message` and `session_v2`) and hybrid 1.x/2.0 databases, detecting WAL-only updates, skipping unchanged databases, and using LiteLLM estimates when recorded costs are zero.
- Fixed automatic refresh after idle periods with atomic Settings and Usage snapshot reads, mid-sync Usage updates that preserve Requests pagination, stale cache invalidation, and a launcher readiness wait in `dev.mjs` with transient startup retries.
- Batched checkpoint lookups and moved active-event counts to SQL for Codex, Claude, and OpenCode, and made compressed Codex rollout parsing and grouped Requests loading single-pass.
- Made Antigravity discovery work without creating directories on uninstalled hosts or non-root Docker runs, and closed SQLite handles to eliminate resource warnings.

## 2.3.0 - 2026-11-01

- Added streaming imports for Codex `.jsonl.zst` histories, including archived sessions, additional profiles, and compressed backup discovery.
- Kept plain and compressed representations under one checkpoint identity and the existing global deduplication policy, so compression migrations and overlapping histories do not double-count usage.
- Made live Codex refreshes reuse per-file checkpoints even when historical paths are unavailable, avoiding repeated full scans while preserving explicit full reimports and parser-version upgrades.
- Added rollback coverage for corrupt compressed histories and an actionable error when the required `zstd` command is missing.
- Included `zstd` in the Docker runtime and documented the local dependency without extracting transcripts to disk.

## 2.2.5 - 2026-10-23

- Opened overflowing heatmaps at the most recent dates while preserving manual scroll position when the same date range refreshes.
- Preserved previously indexed Codex history when the live state inventory references missing rollout files, while keeping full rebuilds blocked until the inventory is complete.
- Skipped never-installed providers during source refresh and rebuild without hiding errors for previously indexed sources that disappear.
- Made Codex imports tolerate non-object JSON records and malformed payload types without aborting the source scan.
- Refreshed Requests and diagnostics caches after background source synchronization so the dashboard shows newly indexed usage.
- Added model highlighting in Tokens over time from both legend hover and bar-segment hover, with keyboard focus support in the legend.
- Documented the intentional global Codex deduplication policy for copied subagent histories and overlapping backups without changing its accounting rules.

## 2.2.4 - 2026-10-01

- Fixed Codex usage model attribution to follow historical session metadata and turn contexts instead of assigning a thread's current model to all past usage.
- Updated the Codex parser version so existing indexed rollouts are automatically reimported with corrected models while preserving token totals and deduplication.

## 2.2.3 - 2026-08-09

- Added Codex `archived_sessions` ingestion so archived rollout files remain indexed without leaving the live source in an error state.

## 2.2.2 - 2026-07-17

- Added a multi-stage Docker runtime that serves the built dashboard and API from one non-root container bound to `127.0.0.1`.
- Mounted provider sources read-only at their host-absolute paths while keeping Unibase in an isolated writable volume with Linux UID/GID support.
- Made source discovery tolerate absent `add_stat/` directories on read-only mounts without hiding unexpected filesystem errors.
- Added Docker smoke coverage for startup, SPA/API routing, absolute Codex rollout paths, provider imports, volume permissions, and host-write isolation.
- Documented Docker setup, additional Codex profile mounts, platform limits, updates, and troubleshooting alongside the MeterMesh 2.2.1 features.

## 2.2.1 - 2026-07-17

- Added configurable non-working weekdays and a URL-backed Workdays-only Active time view with excluded activity retained as dimmed chart segments.
- Enabled matching-model merging by default in the All scope while preserving the user's post-migration setting.
- Assigned chart colors dynamically from the current legend order using a scalable accessible palette instead of persisted model slots.
- Updated chart granularity to daily through 90 days, weekly through 190 days, and monthly for longer ranges, with calendar-aligned weeks and months.
- Improved Active time keyboard details and handled 25-hour daylight-saving fall-back days without clipping or incorrect axis labels.

## 2.2.0 - 2026-07-17

- Replaced the misleading raw telemetry Diagnostics view with a compact Data Health workspace for Unibase integrity, provider coverage, and source freshness.
- Reordered Usage Details to Models, Requests, and Data Health.
- Added readable Requests timestamps and exact grouped time windows with an explicit calculation timezone footer.
- Added short Active time presets and a fixed 24-hour daily scale.
- Added optional cross-provider model merging in the All scope and retained known model inventory across index resets.
- Improved Codex deduplication when overlapping sources disagree on an unknown model and kept freshness anchored to live sources.
- Updated the release screenshot at a 2560x1440 viewport using synthetic privacy-safe data.

## 2.1.0 - 2026-07-16

- Added automatic Codex discovery for valid rollout paths registered in `state_5.sqlite`, including sessions outside the default `~/.codex` root.
- Kept additional Codex paths privacy-safe by storing only opaque checkpoint identifiers in Unibase.
- Restored an independent visualization range for Daily Heatmap and Tokens over time without changing the Usage tables.
- Updated Tokens over time buckets to daily through 90 days, weekly through six calendar months, and monthly for longer ranges.
- Fixed Tokens over time to use a true linear height scale without inflating small bars or model segments.
- Fit every chart bucket into the visible panel so recent peaks are not hidden behind horizontal scrolling.
- Collapsed identical OpenCode model rows across native providers and endpoints while preserving provider-level separation.
- Kept Full reindex progress inside the Unibase settings section at desktop and mobile widths.
- Gave Daily Heatmap an All-time default while Tokens over time retains a separate 30-day default.
- Made the first Usage snapshot wait for the active startup import so the All scope is complete immediately.

## 2.0.0 - 2026-07-16

- Renamed the product to MeterMesh and introduced the app-owned Unibase SQLite index.
- Added provider-neutral source/provenance tables, deterministic conflict selection, retained occurrences, and active SQL projections.
- Added live and backup adapters for Codex, Claude, and OpenCode with read-only provider access and privacy allowlists.
- Added the default All scope, provider-qualified models and sessions, and recorded/estimated/unavailable cost breakdowns.
- Added privacy-safe Requests with numbered pagination, stable snapshots, timezone grouping, and complete grouped children.
- Added Settings for backup sources, Codex auto-review filtering, Reset Unibase, and atomic staging Full reindex.
- Moved production Usage and Diagnostics reads to committed Unibase SQL instead of synchronous provider scans.

## 1.3.0 - 2026-07-15

- Added one shared `With cache` / `Without cache` accounting control for Daily heatmap and Tokens over time.
- Made cache-inclusive visualization and included `codex-auto-review` data the defaults while preserving explicit URL and cookie preferences.
- Extended chart buckets and per-model stacks with additive cache-inclusive totals without changing existing token or cost semantics.
- Renamed the README screenshot asset to `screenshot-v1.3.0.png` to prevent stale GitHub/CDN image caching.

## 1.2.0 - 2026-07-15

- Redesigned the dark interface as a warm graphite telemetry console while preserving all existing dashboard behavior.
- Added responsive hero metrics, semantic accent colors, and compact daily sparklines derived from the existing usage payload.
- Added billion-scale compact values in metric cards and chart axes while keeping full token counts in detailed tables.
- Centered metric icons within their accent backplates across hero and secondary cards.
- Kept `All time` as the default dashboard range and updated the README screenshot to include the heatmap and table rows.

## 1.1.0 - 2026-07-14

- Added telemetry compatibility for Codex models in the `gpt-5.6-*` family.
- Fixed inflated token and cost estimates caused by replayed `token_count` snapshots whose cumulative usage had not changed.
- Preferred exact `raw_response_completed` token usage when available, with deduplicated cumulative-component deltas as the fallback.
- Added an optional, lazily loaded `Diagnostics` workspace for replay rates and estimated local overcount while keeping the main Usage tables unchanged.
- Added honest loading indicators with elapsed time for longer rollout scans and cached Diagnostics results for the active filter.
- Clarified that local rollout telemetry is not an OpenAI server billing ledger and cannot prove that a request was accepted or rejected.
- Added focused telemetry-classification tests for baselines, cumulative deltas, replays, counter resets, exact response deduplication, and range filtering.

## 1.0.4 - 2026-07-13

- Redesigned the dashboard with a compact graphite visual system.
- Added distinct multicolor inline SVG icons for every summary metric.
- Improved responsive controls, keyboard focus, and reduced-motion support without changing dashboard behavior.

## 1.0.3 - 2026-06-28

- Added visualization tabs for `Daily heatmap` and `Tokens over time`.
- Added a stacked tokens-over-time bar chart split by model.
- Added independent chart date filters: all time, 1 year, 6 months, 90 days, 30 days, and custom dates.
- Added adaptive chart buckets: daily through 60 days, weekly through 6 months, and monthly for longer ranges.
- Updated the README screenshot for the new chart view.

## 1.0.2 - 2026-06-07

- Added Windows-friendly Python command resolution for the launcher and smoke-check.
- Added cached input token visibility while preserving the original total-without-cached token accounting.
- Added a total-with-cached token metric for daily usage, model breakdowns, and summary cards.
- Added 1-day and custom date range filters.
- Added an option to ignore the `codex-auto-review` model.
- Added expandable daily details for each model.
- Thanks @nisaev for the pull request that contributed the Windows support and cached-token dashboard improvements.

## 1.0.1 - 2026-05-28

- Added API-equivalent USD cost estimates for totals, daily usage, and model breakdowns.
- Fetches current model pricing from LiteLLM at dashboard load time, with bundled fallback prices for known Codex models.
- Documents that historical cost estimates are recalculated with the current price table.

## 1.0.0 - 2026-05-27

- Initial open-source release.
