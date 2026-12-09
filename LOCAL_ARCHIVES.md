# Local Archive Snapshots

Local Archive Snapshots let you seal your indexed MeterMesh usage history into compact, immutable, privacy-safe SQLite files (`*.mmarchive.sqlite`) so you can safely delete tens of gigabytes of old raw provider logs without losing statistics, duplicating events, or breaking **Usage**, **Requests**, **Wrapped**, **Historical API rates**, or **Multi-Host Federation**.

> **Important scope & safety contract**
> - MeterMesh **never** deletes raw provider files automatically.
> - Archives preserve **MeterMesh usage statistics only**. Deleting raw provider logs removes conversation transcripts and may affect provider app state.
> - An archive stored on the same disk is not a substitute for an off-disk backup — keep an external copy of your `*.mmarchive.sqlite` file before deleting raw logs you cannot re-create.

---

## Why full normalized events (and how small are they?)

Instead of storing daily totals (which break 24-hour clocks, streaks, 600s CLIProxy sessions, Requests, timezones/DST, partial-day overlaps, and dynamic tariff recalculation), each `*.mmarchive.sqlite` seals the winning normalized `event_variants` row per `(provider, event_key)` together with its frozen historical tariff, stream dictionary, and opaque verified file fingerprints:

- **Zero private content:** no prompts, transcripts, raw file paths, host display names, raw session/request IDs, or error strings.
- **Compact lossless footprint:** ~230 bytes per event (`WITHOUT ROWID`, stream dictionary, 32-byte binary `payload_hash`, inline frozen tariffs). In real-world usage, **~300,000 events (~40 GB of raw provider logs)** compress down to **~65 MiB** (~600× smaller; ~31 MiB if gzipped for off-disk storage).
- **Private storage:** stored in an owner-only (`0700`) `archives/` directory next to `unibase.sqlite3` (`~/.metermesh/archives/`, Docker `/data/unibase/archives/`), coordinated by an atomic `catalog.json` and inter-process lock `.metermesh-archives.lock`.

---

## Standard Workflow

### 1. Create & verify a snapshot

In **Settings → General → Local sources → Archives → Manage** (or via CLI):

- Before pruning OpenCode, quit OpenCode and wait for MeterMesh to finish importing its latest rows. Run **Resync** if needed and wait for it to complete before creating the archive.
- Leave **Before date** blank to create a full cumulative snapshot up to now, or enter `YYYY-MM-DD` to include events strictly before midnight UTC on that day.
- Click **Create & verify**. Creation runs asynchronously in the background: MeterMesh builds and `VACUUM`s the immutable archive, publishes it atomically via `os.link`, and runs a **2-scope 3-state restore parity check** in an isolated temporary Unibase before enabling it.
- For OpenCode, **Create & verify** snapshots the currently indexed Unibase and checks restore parity against that snapshot. Rows that have never been imported are outside that check. Codex, Claude, and Antigravity have additional file-based source verification.
- New snapshots are enabled by default so deleted logs are picked up seamlessly on the next Resync or Reset.

### 2. Choose how you want to use it

#### Option A — Keep as a passive backup (delete nothing)

- You do not have to delete anything. While raw logs remain on disk, **live sources always take precedence over archives** for the same `(provider, event_key)`.
- Dashboard totals change by **0**, no events are duplicated, and new usage continues accumulating from live logs as usual.
- You can optionally disable the archive if you want it completely inert, though leaving it enabled ensures you cannot forget to enable it before cleaning up logs later.

#### Option B — Selectively delete old raw logs (before date X)

- Deduplication happens **per event** by `(provider, event_key)`, not per day or per file:
  - Events removed from raw logs disappear from the live source and are seamlessly served from the enabled archive.
  - Events that remain in raw logs match the same `(provider, event_key)` and take precedence over the archive — **zero duplicates**.
- **Provider-specific notes:**
  - **Codex (`~/.codex/sessions/` + `state_5.sqlite`):** before deleting verified rollout `.jsonl` files still referenced in `state_5.sqlite`, click **Retire Codex** (or run `archive retire-codex <id>`). Strict **Reset** will then skip those exact retired rollouts while an enabled archive covers them, while continuing to fail loudly on any unretired missing rollout or broken `state_5.sqlite`. *(Note: `~/.codex/thread_history_1.sqlite` is Codex Desktop thread history and is not read by MeterMesh.)*
  - **OpenCode (`opencode.db`):** quit OpenCode, wait for the latest import or **Resync** to finish, then create and verify an archive covering the rows you plan to prune. Delete those rows from `opencode.db` only after verification succeeds, and run `VACUUM` afterward to reclaim disk space. MeterMesh re-indexes the smaller database and fills the pruned history from the archive.
  - **Partial files spanning `--before`:** files containing events on both sides of the cutoff have their earlier events archived, but are excluded from `File verified for retirement` so you do not accidentally delete unarchived events.

### 3. Advancing your cutoff later (Cumulative Roll-Up: Archive A → Archive B)

When you have already deleted older logs covered by **Archive A** and later want to move your cleanup cutoff forward (`X₁ → X₂`):

1. If the next cleanup includes OpenCode, quit OpenCode and wait for MeterMesh to import its latest rows. Keep **Archive A** enabled and click **Create & verify** again (blank **Before date** or new cutoff `X₂`).
2. Because Unibase's `active_events` already merges `(Archive A)` ∪ `(live logs since X₁)`, the new **Archive B** automatically contains **both** the historical events from **A** and all new live events up to `X₂` in one self-contained file with zero duplicates.
3. **Archive B** preserves each event's original `origin_priority` (`live` > `normalized_backup` > `legacy_backup`) across arbitrary generations and conservatively inherits verified retired Codex fingerprints from **A** (only when every event of that provider from **A** in **A**'s range is present in **B**).
4. Once **Archive A** displays the **`Superseded`** badge, disable **A** and then delete **A**. You are back to a single compact archive **B** and can safely delete raw logs up to `X₂`.

*(You can also keep multiple archives side by side — overlapping archives deduplicate cleanly by `(provider, event_key)`. Cumulative roll-up is simply more convenient to manage and back up as one file.)*

---

## Edge Cases & Safety Guarantees

| Scenario | Behavior |
|---|---|
| **Raw logs restored later** (e.g. from backup) | Live raw logs automatically win over archived copies on `(provider, event_key)` with zero double-counting. |
| **Retired Codex rollout is modified after retirement** | If a previously retired rollout is appended to or modified (even keeping identical byte size and `mtime_ns`) and re-indexed — even while its archive is temporarily disabled — MeterMesh automatically revokes the stale retirement fingerprint from `catalog.json`. Deleting the modified file will fail strict Reset loudly instead of silently losing the new events. |
| **Deleting live logs when older local backups still exist** | Unibase v17 tracks per-occurrence `origin_priority` (`1000` live, `500` normalized backup, `400` legacy backup) and preserves it across cumulative archives. Deleting a live log leaves an archive-of-live (`1000`) outranking an older backup (`500`), preventing silent fallback to older partial token counts. |
| **`Superseded` vs `unique_event_count == 0`** | `unique_event_count` is informational only. MeterMesh marks an archive **`Superseded`** ONLY after verifying that removing it leaves every winning event, final `cost_kind`, `cost_usd`, tariff natural key, and every retired Codex fingerprint 100% preserved by the remaining sources and enabled archives. |
| **Historical API rates & late-frozen estimates** | Genuine frozen estimates (`0 <= cost_usd <= MAX_EVENT_COST_USD`) and their tariffs are sealed inside the archive. Post-archive frozen estimates are preserved across **Reset** while at least one local archive is enabled. If two archives contain different frozen costs for the same event hash, conflicts resolve deterministically by `(created_at DESC, archive_id ASC)` and are surfaced in **Data Health**. |
| **ZCode unlinked `model_usage` → `message` linking** | If an unlinked ZCode `model_usage` row is archived and later linked to an assistant message, MeterMesh records a proven key alias (`model_usage:<id> → <message_key>`) and merges both archived and live occurrences into 1 request on both **Resync** and **Reset**. |
| **CLIProxy sessions & `failed` flag** | Archives seal raw CLIProxy `stream_key`, nanosecond-precision timestamps, and `failed` status; inferred 600s sessions recompute seamlessly across merged archive + live streams. |
| **Missing or corrupt enabled archive** | Strict **Reset** refuses to replace a healthy live Unibase and **Data Health** degrades to **Needs attention**. To recover a missing file from an off-disk copy, run `python3 dashboard_api.py archive import <backup-path>` — MeterMesh verifies the SHA-256 and atomically restores the missing file without ever overwriting a tampered file on disk. |
| **Verify vs Events verified** | **Create & verify** certifies 3-state restore parity (`Events verified`, `verified_at`). Clicking **Verify** later re-runs sealed SQLite integrity and pure-restore checks and records `integrity_verified_at` separately without overwriting the original `verified_at`. |
| **Same-host binding & Multi-Host Federation** | Local archives activate ONLY when `archive.origin_host_id == local_host_id`, preventing `host=all` double-counting if another machine is federated. An empty new Unibase may adopt a host ID before first indexing (`--host-id`), while an already-populated Unibase rejects foreign host re-binding. Normal `.mm.sqlite` v1 host exports transparently publish unified live + archive usage (within v1's `128 MiB` / `2M events` limits). |

---

## CLI Reference

```bash
# Create & 3-state verify a full cumulative snapshot (or cutoff before YYYY-MM-DD UTC)
python3 dashboard_api.py archive create [--before YYYY-MM-DD]

# List cataloged archives, recoverable orphans, unique event counts, and exact Superseded status
python3 dashboard_api.py archive list

# Re-verify a cataloged archive ID or external *.mmarchive.sqlite file (integrity + pure restore)
python3 dashboard_api.py archive verify <id|path>

# Import an archive file for the same host ID (disabled by default; also restores a missing registered file)
python3 dashboard_api.py archive import <path>

# Enable or disable a cataloged archive in the local Unibase projection
python3 dashboard_api.py archive enable <id>
python3 dashboard_api.py archive disable <id>

# Mark verified Codex rollouts covered by an enabled archive as retired for strict Reset
python3 dashboard_api.py archive retire-codex <id>

# Permanently remove a disabled archive from catalog and disk
python3 dashboard_api.py archive delete <id>
```

Common flags accepted before or after the subcommand: `--unibase-db <path>`, `--host-id <id>`, `--codex-db <path>`.
