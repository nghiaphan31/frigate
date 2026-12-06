# Calypso Resource Conflict Audit & Architectural Mitigation Plan

> [!IMPORTANT]
> **Design Principle:** **Frigate NVR is Tier-0 (Home Security).** It must never lose frames, recordings, or live view due to background indexing, backups, scrubs, or memory leaks in CAS, Immich, or ancillary tools.

---

## 1. Executive Summary & Overnight Proof (2026-12-06 `00:35 – 09:00`)

Code audits across all Calypso repositories (`frigate`, `CAS_Management`, `CAS_Production`, `calypso-nas`, `amazon-photos-downloader`, `anonymization-tools`, `bank_scraper`, `split-flap-tv`) combined with live telemetry revealed **six compounding architectural defects**—not a single transient hiccup:

1. **10× Overnight OOM Kill Loop in `cas-core`:** Between `00:48` and `07:31`, `cas_visual_worker.py` leaked/grew to **`10.7–14.7 GiB` RSS** every ~40 minutes, exhausted all `31 GiB` RAM + `8 GiB` swap (`1.3 MiB` free), got OOM-killed 10 times (also killing `amazon-photos-session-refresher.service` at `00:48:13`), and was immediately respawned by `supervisord`. **Frigate has `OomScoreAdj=0` and `Memory=0`**, leaving it exposed to OOM kills.
2. **4-Way Sunday Morning RAID6 Storm (`09:02`):** `calypso-cold-backup.service` (`05:30`, `2.7–8.5 GiB` RSS), `mdcheck_start.service` (`07:59`, 6h RAID6 scrub), `cas-lsh.service` (`03:32`, 5.5h+ in `D`-state), and `cas-graph-reduce.service` (`04:30`, 4.5h+ in `D`-state, `2.75 GiB` RSS) were all hammering `/mnt/storage` (`md127` RAID6 Btrfs at **86% full**) simultaneously with Frigate (`PSI IO full avg300 = 48.54%`, `cas-core` cumulative reads = **`363 GB`**).
3. **Btrfs CoW + `btrbk` Snapshot Amplification:** `btrbk.conf` snapshots **all** of `/mnt/storage` daily (`7d 4w 3m` ≈ 14 snapshots), including `/mnt/storage/media/video_archive/frigate_calypso` (pinning deleted 1-day Frigate segments for up to 3 months!) and `/mnt/storage/vault/index/*.db` (causing severe Btrfs CoW fragmentation on SQLite writes). Neither directory has `+C` (NOCOW).
4. **All Existing I/O Throttling Is Silently Ineffective:**
   - `sd[a-e]` use **`[mq-deadline]`** (`bfq` is not loaded) → every `IOSchedulingClass=idle`, `IOWeight=10`, `ionice -c 3`, and `btrfs scrub -c 3` is silently ignored by the kernel.
   - `project_pipeline.sh`, `cas-ingest`, and `cas-ocr-reconcile` delegate via `docker exec cas-core ...`, escaping their host systemd `io-throttle.conf` cgroup.
   - `frigate-stack.service` (`Nice=-10`) is `Type=oneshot`, so `Nice` does not propagate to Docker containers.
5. **Continuous 5-Second Full-Vault Scans & 9× Sidecar Re-Reads:** Both `cas_visual_worker.py` and `cas_docling_worker.py` walk the entire Btrfs vault (`root.glob("*/*")`) every **5 seconds**; `cas_pivot_tree_builder.py` re-reads every `<h64>.json` **8–9 times** per run every 30 min; `ocr_reconcile.py` unconditionally triggers full-vault `backfill_all()` for both workers.
6. **Watchdog & Sentinel Defects:** `calypso-sentinel` publishes the wrong MQTT prefix for Frigate's storage circuit breaker (`frigate/...` instead of `calypso_frigate/...`), auto-restarts the crash-looping `cas-immich-server` every 300s (`253%` CPU), and can trigger an immediate host reboot on a single 3s `nvidia-smi` timeout (`gpu_fatal_strikes` never checked).

---

## 2. Current Resource Contention Topology

```mermaid
flowchart TD
    subgraph NVMe["NVMe 468 GB (/dev/nvme0n1p2, 59% used, 184 GB free)"]
        FRIG_DB["Frigate SQLite DB (22 MB)"]
        SWAP["/swap.img (8 GB — 100% FULL)"]
        HOT["/srv/hot (Immich DB/Redis/Thumbs, CAS Locks/Spool)"]
        DOCKER["/var/lib/docker (overlay2 + split-flap-tv)"]
    end

    subgraph RAID6["RAID6 Btrfs 15 TB (/dev/md127 → /mnt/storage, 86% used, mq-deadline)"]
        FRIG_MEDIA["Frigate Recordings (Tier-0 P0)"]
        CAS_IDX["CAS SQLite DBs (search_index, vector_index, health)"]
        CAS_VAULT["CAS Vault (cas/, ledger/)"]
        RESTIC["Restic Backups (/mnt/storage/backups)"]
        BTRBK["btrbk Daily Snapshots (7d 4w 3m — pins ALL above)"]
    end

    subgraph USB["External USB 20 TB (/dev/sde1 → /mnt/wd_backup)"]
        COLD["calypso-cold-backup rsync (10-12h, up to 10 GB RAM)"]
    end

    FRIG["Frigate (8.6 GB RAM, 5.8 GB VRAM, OomScoreAdj=0)"] --> FRIG_MEDIA
    FRIG --> FRIG_DB
    CAS_VIS["cas_visual_worker (10-14.7 GB OOM loop, 5s glob)"] --> CAS_VAULT
    CAS_DOC["cas_docling_worker (5s glob, races visual)"] --> CAS_VAULT
    CAS_PIV["cas_pivot_tree_builder (2.7-3.4 GB, 9x reads)"] --> CAS_VAULT
    CAS_PIV --> CAS_IDX
    CAS_BATCH["cas-lsh / graph-reduce / ocr-reconcile / hdbscan"] --> CAS_VAULT
    CAS_BATCH --> CAS_IDX
    MDCHECK["mdcheck_start / continue (6h/day RAID6 scrub)"] --> RAID6
    BTRFS_SCRUB["calypso-btrfs-scrub (15th 03:00)"] --> RAID6
    COLD_SVC["calypso-cold-backup (Sun 05:30)"] --> CAS_VAULT
    COLD_SVC --> COLD
```

---

## 3. Verified Conflict Matrix (Code-Level Findings)

### A. Memory, Swap & OOM Conflicts (31.27 GiB RAM + 8 GiB Swap)

| Component | Exact Code Location | Root Cause & Measured Impact |
| :--- | :--- | :--- |
| **`cas_visual_worker.py`** | [cas_scene_ocr.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_scene_ocr.py#L56-L391), [cas_geocoding.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_geocoding.py#L216), [cas_barcode_scanner.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_barcode_scanner.py#L108-L148), [cas_visual_worker.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_visual_worker.py#L545-L565) | Uncapped ONNX Runtime CPU BFCArena on 4K images + `rg.search()` defaulting to `mode=2` (16-process fork bomb) + unclosed/unscaled PIL handles + uncapped `warpPerspective` + zero `gc.collect()`/`malloc_trim(0)` + `autorestart=true` in [supervisord.conf](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/docker/cas-core/supervisord.conf#L333-L352). **10× OOM kills at 10.7–14.7 GiB RSS overnight.** |
| **`cas_vector_worker.py`** | [cas_vector_worker.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_vector_worker.py#L518-L637), [cas_vector_models.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_vector_models.py#L125-L820) | Buffers 64 full-res PIL images or `64×16=1024` video frames with zero per-batch `gc.collect()` or `torch.cuda.empty_cache()`. Currently `1.74 GiB` RSS + `2.94 GiB` swap + `2.08 GiB` VRAM. |
| **`cas_pivot_tree_builder.py`** | [cas_pivot_tree_builder.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_pivot_tree_builder.py#L713-L722) | `By-Email-Thread` loads **all** parsed `<h64>.json` dicts into RAM simultaneously (`2.62–3.37 GiB` RSS). |
| **`calypso-cold-backup.service`** | [calypso-cold-backup.service](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/calypso-nas/system/calypso-cold-backup.service#L1-L24) | `rsync` file-list over `/mnt/storage/vault/cas/` peaks at **`8.5–10.1 GiB` RSS** with no `MemoryMax`. |
| **Zero Container Limits** | [docker-compose.cas.yml](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Management/docker-compose.cas.yml#L41-L247), [docker-compose.immich.yml](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/docker-compose.immich.yml#L35-L305), [docker-compose.calypso.yml](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/docker-compose.calypso.yml#L1-L51) | **None** of `frigate`, `cas-core`, or `cas-immich-*` set `mem_limit`, `mem_reservation`, or `oom_score_adj`. Frigate (`8.57 GiB` RSS) sits at `OomScoreAdj=0`. |
| **Idle Ancillary RAM** | [presidio_engine.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/anonymization-tools/anonymizer/core/presidio_engine.py#L25-L36), [chrome_session_daemon.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/amazon-photos-downloader/scripts/chrome_session_daemon.py#L45-L57) | Two `anonymization-tools` processes permanently hold `~1.24 GiB` RSS + `2.85 GiB` swap (spaCy `fr_core_news_md` loaded twice); `amazon-photos-session-refresher` pins a persistent headless Chrome (`~580 MiB` RSS) even with no active downloads. |
| **Kernel VM Defaults** | Host `/proc/sys/vm/*` | `vm.swappiness=60`, `vm.dirty_ratio=20`, `vm.dirty_background_ratio=10` allow **3.1–6.2 GiB** of dirty pages to pile up before sudden multi-minute flush stalls to RAID6 HDDs. |

### B. Disk, Btrfs & Scheduler Conflicts

| Issue | Exact Location | Technical Impact |
| :--- | :--- | :--- |
| **`btrbk` snapshots Frigate & SQLite** | [btrbk.conf](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/calypso-nas/system/btrbk.conf#L13-L22) | Snapshots all of `/mnt/storage` (`7d 4w 3m`). Pins deleted Frigate motion clips for months (driving disk to 86%) and forces CoW fragmentation on SQLite DBs. |
| **CAS SQLite DBs on Btrfs RAID6** | `CAS_Production/.env` (`INDEXES_DIR=${VAULT_ROOT}/index`), [cas_pivot_tree_builder.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_pivot_tree_builder.py#L555-L558), [cas_pivot_tree_builder.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_pivot_tree_builder.py#L1210-L1218) | Random 16 KB SQLite writes (`search_index.db`, `vector_index.db`, `health_index.db`) on CoW Btrfs RAID6 without `+C` (NOCOW) or `PRAGMA wal_checkpoint(TRUNCATE)`. Full `DELETE` + rewrite of all 11 pivot trees every 30 min. |
| **5s Full-Vault Scans & Races** | [cas_visual_worker.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_visual_worker.py#L56-L96), [cas_visual_worker.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_visual_worker.py#L551-L564), [cas_docling_worker.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_docling_worker.py#L589-L605), [ocr_reconcile.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/ocr_reconcile.py#L474-L486) | Two daemons glob `/mnt/storage/vault/cas/*/*` every 5s; `cas_visual_worker` runs `Image.open()` on non-images; `cas_docling_worker` races on `.docling.md` and leaks FDs (L59); `ocr_reconcile.py` runs unthrottled `backfill_all()` for both. |
| **Broken I/O Throttling** | `/sys/block/sd[a-e]/queue/scheduler`, [project_pipeline.sh](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/project_pipeline.sh#L43-L60), [frigate-stack.service](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/frigate-stack.service#L17) | `mq-deadline` ignores `ionice`/`IOSchedulingClass`/`IOWeight`; `docker exec` escapes host `io-throttle.conf` cgroups; `Type=oneshot` `Nice=-10` does not apply to Docker containers. |
| **`frigate-cleanup.sh` Unthrottled + Bug** | [frigate-cleanup.sh](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/frigate-cleanup.sh#L77-L80), [frigate-cleanup.sh](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/frigate-cleanup.sh#L286-L316) | Runs at `03:17` daily with no `ionice`/`nice` (86% > 75% gate trips every night). Line 309 `prune_by_age 1 "$NAS_DIR/snapshots"` wipes person snapshots >1d old, overriding lines 301–306 (30d). |
| **Unthrottled Restic & RAID6 Scrub** | `/etc/systemd/system/calypso-backup.service`, `/etc/systemd/system/calypso-prune.service`, `/lib/systemd/system/mdcheck_start.timer`, `/sys/block/md127/md/*` | Restic backup (`05:00`) & prune (`Sun 04:00`) have zero CPU/IO/RAM limits; `mdcheck_start` has `RandomizedDelaySec=24h` + `sync_speed_max=200000` + `stripe_cache_size=256`. |

### C. Sentinel, Watchdog & Immich Bugs

| Component | Exact Location | Defect |
| :--- | :--- | :--- |
| **`calypso-sentinel` MQTT prefix** | [calypso-sentinel](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/gpu/calypso-sentinel#L655-L663) vs [config.yml](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/config.yml#L86) | Publishes `frigate/{cam}/recordings/set` instead of `calypso_frigate/{cam}/recordings/set` — storage circuit breaker silently fails. |
| **`calypso-sentinel` GPU reboot hair-trigger** | `/usr/local/bin/calypso-sentinel` L106, L795–797 | `gpu_fatal_strikes` is never incremented/checked; a single 3s `nvidia-smi` timeout under heavy I/O/swap can trigger `/sbin/reboot`. |
| **`calypso-sentinel` VRAM breaker gap** | [calypso-sentinel](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/gpu/calypso-sentinel#L45-L646) | Stops `cas-visual-worker` & `cas-vector-worker` on low VRAM, omits `cas-docling-worker` (which holds ~900 MiB VRAM). |
| **`gpu-throttle.sh` dead code** | [gpu-throttle.sh](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/gpu/gpu-throttle.sh#L22-L66) | Sets `MIN_FPS` (L22) but tests undefined `MIN_FPS_INT` (L43), exiting immediately every run. |
| **`cas-immich-server` crash loop** | [docker-compose.immich.yml](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/docker-compose.immich.yml#L207-L262) (`9bceef7`) + `calypso-sentinel` L442–499 | Floating `:release` tag pulled Immich v3, whose `StorageService.verifyWriteAccess()` crashes on `/data/upload:ro` (`EROFS`). Sentinel auto-restarts it every 300s (`253%` CPU). |

---

## 4. Phased Architectural Mitigation Plan (Frigate-First)

### Phase 0 — Stop the Bleeding & Armor Frigate (Immediate, ~30–45 min)
*Zero structural risk; eliminates the 10×/night OOM storm and protects Frigate from being killed or starved.*

1. **Protect Frigate (Tier-0) in [docker-compose.calypso.yml](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/docker-compose.calypso.yml):**
   - Add `oom_score_adj: -900` (un-killable by OOM killer).
   - Add `mem_reservation: 6g`, `mem_limit: 12g`, `blkio_config: { weight: 900 }`.
2. **Fix `cas_visual_worker.py` OOM leak & 5s scan bomb** (in `CAS_Management` / `CAS_Production`):
   - [cas_scene_ocr.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_scene_ocr.py): cap `DEFAULT_MAX_DIM` to `2048`, disable ORT `enable_cpu_mem_arena` (or cap via `SessionOptions`), bound `warpPerspective` output dims, explicitly `del` intermediate arrays.
   - [cas_geocoding.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_geocoding.py#L216): pass `mode=1` to `rg.search()` (eliminates the 16-process fork bomb).
   - [cas_barcode_scanner.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_barcode_scanner.py#L108): use `with Image.open(...)` + downscale before decode.
   - [cas_visual_worker.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/cas_visual_worker.py): add `gc.collect()` + `malloc_trim(0)` every N items, recycle worker after e.g. 200 items, stop calling `Image.open()` on non-images, increase poll interval from `5s` → `60s` (or use a cursor/spool instead of full-vault `glob`).
3. **Put hard memory ceilings on all non-Frigate containers & backup jobs:**
   - `cas-core`: `mem_limit: 8g`, `memswap_limit: 10g`, `oom_score_adj: 500`, `blkio_config: { weight: 100 }`.
   - `cas-immich-*`: explicit `mem_limit` (`immich-server: 2g`, `immich-ml: 3g`, `immich-database: 2g`, `immich-redis: 512m`).
   - `calypso-cold-backup.service`: add `MemoryMax=3G`, `MemoryHigh=2G`, and `--bwlimit=25000` (25 MB/s) in [calypso-cold-backup.sh](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/calypso-nas/system/calypso-cold-backup.sh#L34).
4. **Fix `calypso-sentinel` critical bugs:**
   - Fix MQTT topic prefix (`calypso_frigate/{cam}/recordings/set`).
   - Enforce `gpu_fatal_strikes >= 3` before reboot.
   - Include `cas-docling-worker` in VRAM soft-stop.
   - Add a maintenance/skip flag for intentionally stopped containers (so it doesn't fight `cas-immich-server`).

---

### Phase 1 — Decouple Hot Random I/O from Cold Btrfs RAID6 (Highest Architectural ROI)
*Eliminates Btrfs `btrfs-transaction` >120s stalls permanently.*

1. **Move CAS SQLite Indexes off Btrfs RAID6 → NVMe (`/srv/hot/cas_indexes`):**
   - `/dev/nvme0n1p2` has **184 GiB free** (`59%` used). Moving `INDEXES_DIR` (`search_index.db`, `vector_index.db`, `health_index.db`, `cursors.sqlite`) from `/mnt/storage/vault/index` to `/srv/hot/cas_indexes` eliminates 100% of CAS SQLite CoW random writes on `md127`, speeds up `cas-project` / `cas-graph-reduce` / `cas-lsh` by 10–50×, and stops `btrfs-cleaner` lockups.
   - Add a nightly SQLite `.backup` / `VACUUM INTO` snapshot to `/mnt/storage/vault/index_backup/` so cold backups still capture the DBs cleanly without live lock contention.
   - Add `PRAGMA busy_timeout=30000; PRAGMA journal_mode=WAL;` to `cas_pivot_tree_builder.py:555` and periodic `PRAGMA wal_checkpoint(TRUNCATE)` in reducer/maintenance scripts.
2. **Isolate Frigate Recordings from `btrbk` Snapshots & Btrfs CoW:**
   - Create a dedicated Btrfs subvolume `@frigate` (with `chattr +C` NOCOW) mounted at `/mnt/storage/media/video_archive/frigate_calypso` (or keep a 24h hot ring on NVMe if desired — at `motion.days: 1`, check actual daily GB size first).
   - **Result:** `btrbk` daily snapshots of `@syno` will **no longer pin deleted Frigate video segments** for 3 months, immediately stopping `/mnt/storage` bloat and CoW fragmentation.
   - Fix [frigate-cleanup.sh](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate/frigate-cleanup.sh#L309) snapshot over-pruning bug and wrap it in `nice -n 19`.
3. **Eliminate CAS Vault Read Amplification:**
   - Refactor `cas_pivot_tree_builder.py:1231` to load each sidecar **once** (or read from SQLite `search_index.db` on NVMe instead of re-reading `<h64>.json` 8–9 times from HDD!), and run `pivot-build` only when delta-sync actually ingested new items (not blindly every 30 min).
   - Remove the unconditional `backfill_all()` calls from [ocr_reconcile.py](file:///home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production/scripts/ocr_reconcile.py#L474-L486) and fix the `cas_docling_worker` vs `cas_visual_worker` `.docling.md` race + FD leak.

---

### Phase 2 — Fix Kernel I/O Scheduling, Dirty-Page Tuning & Cgroup Isolation
*Ensures background jobs physically cannot starve Frigate even during peak HDD activity.*

1. **Kernel VM & RAID6 Sysctl (`/etc/sysctl.d/99-calypso-io.conf`):**
   - `vm.swappiness = 10` (stop swapping out active workers when page cache fills during backups).
   - `vm.dirty_background_bytes = 67108864` (64 MiB) and `vm.dirty_bytes = 268435456` (256 MiB) — replaces `10%/20%` (`3.1–6.2 GiB` burst stalls) with smooth continuous writeback.
   - `vm.vfs_cache_pressure = 50` (keep dentries/inodes cached to reduce Btrfs metadata reads).
   - RAID6 tuning (`udev` / boot service): `stripe_cache_size = 4096` and `sync_speed_max = 30000` (30 MB/s cap on `mdcheck` scrubs).
2. **Real I/O Throttling (Don't Rely on `mq-deadline` + `ionice`):**
   - Enable `bfq` I/O scheduler on `sd[a-e]` (via `udev` rule + `bfq` kernel module if available in Ubuntu 6.17) **AND** set explicit cgroup v2 `IOReadBandwidthMax` / `IOWriteBandwidthMax` on all heavy systemd batch units (`calypso-backup`, `calypso-prune`, `calypso-cold-backup`, `calypso-btrfs-scrub`, `cas-lsh`, `cas-graph-reduce`, `cas-hdbscan`).
   - Add `noatime` to `/mnt/storage` in `/etc/fstab` (eliminates metadata write amplification on every read during `rsync`/`glob`).
   - Apply container-level limits (`--blkio-weight`, `--cpus`, `--memory`) directly in `docker-compose.cas.yml` so `docker exec` jobs cannot escape host cgroup limits.

---

### Phase 3 — De-Conflict & Spread Out All Scheduled Jobs (24h / Weekly / Monthly)

Eliminate the **03:00–05:30 daily wall** and **Sunday 4-way storm** by spreading background jobs across distinct non-overlapping windows and enforcing a shared `flock` mutex (`/run/lock/calypso-raid6-batch.lock`) for heavy RAID6 batch jobs:

| Window | Current Pile-Up | Proposed Spread-Out Schedule |
| :--- | :--- | :--- |
| **Daily `00:00`** | `btrbk` + `logrotate` + `cas-disk-cleanup` | `00:05` `btrbk` (excludes `@frigate` & NVMe SQLite) |
| **Daily `01:00–02:30`** | `cas-caption` (`02:00`), `cas-immich-db-backup` (`02:30`), `cas-iphone-backup` (hourly) | `01:30` `cas-immich-db-backup` (symlink `latest`, no duplicate `cp`); `02:00` `cas-caption` (GPU) |
| **Daily `03:00–05:30`** | **8 jobs stacked** (`03:00`, `03:17`, 3×`03:30`, `03:40`, `04:30`, `05:00`) | `03:00` `frigate-cleanup` (`nice -n 19`); `03:30` `cas-late-classify` (fix double-trigger!); `04:30` `calypso-backup` (Restic, `30M` IO cap) |
| **Daytime / Off-Peak** | Unused for batch jobs! | `10:00` `cas-gdrive-harvest`; `11:00` `cas-custody-manifest`; `13:00` `cas-lsh` (once indexes on NVMe, runs in minutes); `14:30` `cas-vector-dedup`; `16:00` `cas-graph-reduce` |
| **Weekly (Spread across week)** | All dumped on Sunday `02:00–05:30` | **Wed `04:00`**: `calypso-prune` (Restic); **Thu `13:00`**: `cas-hdbscan`; **Sat `04:00`**: `cas-immich-value-check` (fix daily double-trigger!); **Sun `10:00`**: `calypso-cold-backup` (`--bwlimit=25000`, `MemoryMax=3G`, waits for no RAID6 lock) |
| **Monthly** | 1st Sat `smartd` Long + 1st Sun `mdcheck` (random 24h) + 15th `btrfs-scrub` | **1st Tue `10:00`**: `mdcheck_start` (`RandomizedDelaySec=0`, `sync_speed_max=30000`, `duration=4h`); **10th `10:00`**: `smartd` Long; **20th `10:00`**: `calypso-btrfs-scrub` (capped) |
| **Continuous** | `cas-project` (30m), `cas-ingest` (15m), `cas-ocr-reconcile` (boot+24h) | Keep `cas-receive` (2m) & `cas-ingest` (15m) lightweight on NVMe; gate `cas-project` (`pivot-build`) to delta-only; move `cas-ocr-reconcile` to weekly or spool-driven |

---

### Phase 4 — Ancillary Services & Immich Cleanup
1. **Immich (`/data/upload:ro` vs v3 `verifyWriteAccess`):** Pin `IMMICH_VERSION` to a specific tested version instead of floating `release`, and choose between: (a) keeping `/data/upload` writable (`:rw`) while relying on Levels 1–3 (`immich.json` quota=0 / UI lock) so Immich v3 boots cleanly, or (b) keeping Immich stopped until a v3-compatible read-only workaround is tested.
2. **`anonymization-tools` (~1.24 GiB RAM + 2.85 GiB swap idle):** Either consolidate into a single process or lazy-load `PresidioEngine` on demand + add `MemoryMax=1.5G` / `Nice=15` to `anonymizer-watcher.service`.
3. **`amazon-photos-session-refresher.service` (~580 MiB RAM idle Chrome):** Stop/disable the persistent headless Chrome daemon when no Amazon Photos download is active (or run Chrome on-demand every 15 min only when `amazon-photos-downloader.service` is active).
4. **Clean orphaned units:** Disable/remove legacy `cas-paperless-*` systemd units still enabled in `/etc/systemd/system/`.

---

## 5. Decisions Needed Before Implementation

Please confirm how you want to proceed:
1. **Start with Phase 0 + Phase 2 (sysctl/limits/sentinel/OOM fix) immediately**, then execute **Phase 1** (move CAS SQLite to `/srv/hot/cas_indexes` + `@frigate` Btrfs subvolume) and **Phase 3** (timer de-confliction)?
2. **Immich `/data/upload:ro`:** Do you want to switch `/data/upload` back to `:rw` (relying on `immich.json` anti-upload policy) so Immich v3 starts cleanly, or keep `cas-immich-server` disabled for now?
3. **Idle RAM reclamation:** Okay to stop `amazon-photos-session-refresher.service` while no downloads are running, and remove the orphaned `cas-paperless-*` units?
