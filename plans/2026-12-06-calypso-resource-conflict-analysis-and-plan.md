# Plan Verrouillé d'Isolation des Ressources Calypso (Priorité Absolue Frigate NVR)

> **Statut :** VERROUILLÉ POUR EXÉCUTION (Zéro ambiguïté)
> **Date :** 2026-12-06
> **Cible :** Serveur **Calypso** (`192.168.50.12` / Tailscale `100.101.142.79` — Ryzen 7 5800X, 31.27 GiB RAM, 8 GiB swap, RTX 5060 Ti 16 GiB, NVMe 468 GiB [184 GiB libres], RAID6 Btrfs `md127` 15 TiB [86% plein, 2.1 TiB libres], WD USB 20 TiB `/mnt/wd_backup`).
> **Principe Directeur :** **Frigate NVR est Tier-0 (Sécurité Domicile).** Aucune tâche CAS, Immich, backup ou scrub ne doit pouvoir provoquer un OOM-kill de Frigate, un blocage `btrfs-transaction > 120s`, ou une coupure des flux/enregistrements.

---

## 1. Contrat d'Exécution pour l'Agent (Règles Inviolables)

1. **Isolation stricte des dépôts Git (`GEMINI.md` §4) :** Chaque dépôt a sa propre branche dédiée et ses propres commits atomiques. Ne jamais mélanger deux dépôts dans un commit.
   - `frigate` (`/home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/frigate`) → branche `refactor/frigate-tier0-hardening`
   - `CAS_Management` (`/home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Management`) → branche `refactor/cas-oom-io-isolation`
   - `CAS_Production` (`/home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production`) → **NE PAS éditer directement en detached HEAD**. Appliquer les modifications dans `CAS_Management`, committer + pousser, puis synchroniser `CAS_Production` (`git fetch origin && git checkout origin/refactor/cas-oom-io-isolation`) **en préservant impérativement `CAS_Production/.env`**.
   - `calypso-nas` (`/home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/calypso-nas`) → réutiliser la branche existante `fix/cold-backup-io-throttle` (ou créer `refactor/calypso-io-schedule-isolation` depuis `fix/cold-backup-io-throttle`).
2. **Cycle Atomique Obligatoire (`GEMINI.md` §7) :** Pour chaque tâche `Tx.y` : **Implémentation → Test & Validation → Documentation synchrone → Commit sémantique → Push**. Interdiction de passer à `Tx.(y+1)` si la validation de `Tx.y` échoue.
3. **Frontière de Privilèges (`sudo`) :**
   - `[USER]` : aucun `sudo` requis (édition fichiers, `docker`, `git`, `ionice`/`renice` UID 1000).
   - `[NOPASSWD]` : couvert par `/etc/sudoers.d/nghia-phan-*` (`systemctl {start,stop,restart,status,enable,disable,reset-failed} cas-*`, `systemctl daemon-reload`, `systemctl restart frigate-stack.service`, `systemctl restart calypso-sentinel.service`, `install -m 0644 * /etc/systemd/system/*`, `install -m 0755 * /usr/local/bin/*`, `pkill *`).
   - `[SUDO_INTERACTIVE]` : **non couvert par NOPASSWD** (`/etc/sysctl.d/*`, `/etc/modules-load.d/*`, `/etc/udev/rules.d/*`, `/etc/fstab`, `/etc/btrbk/btrbk.conf`, `/etc/smartd.conf`, `modprobe bfq`, `btrfs subvolume create`, `chattr +C`, `systemctl edit mdcheck_*`). Pour ces étapes, l'agent génère les fichiers/scripts idempotents dans `calypso-nas/system/`, vérifie leur syntaxe, puis **demande à l'opérateur d'exécuter le script d'installation root unique** (aucun contournement de permission).
4. **Invariants de Santé Frigate (Pre-flight & Post-flight après chaque phase) :**
   ```bash
   curl -sf http://127.0.0.1:5000/api/stats | jq -e '
     (.detectors.onnx1.pid > 0) and
     (.detectors.onnx1.inference_speed < 25) and
     ([.cameras[] | select(.camera_fps < 5)] | length == 0)
   '
   ```
   Toute régression de cet invariant impose un **rollback immédiat** de la tâche courante.

---

## 2. Diagnostic Factuel Verrouillé (Preuves Live 2026-12-06)

- **Fuite OOM 10×/nuit :** `cas_visual_worker.py` a été OOM-killed 10 fois entre `00:48` et `07:31` à `10.7–14.7 GiB` RSS (ONNX Runtime CPU BFCArena non borné dans `cas_scene_ocr.py:390` sur images 4K `3840px` + `reverse_geocoder` `mode=2` forkant 16 workers dans `cas_geocoding.py:216` + `Image.open()` non fermé/non redimensionné dans `cas_barcode_scanner.py:108` + zéro `gc.collect()`/`malloc_trim(0)` + `autorestart=true` dans `supervisord.conf:333-352`).
- **Sensationnel blocage RAID6 Btrfs (`PSI IO full avg300 = 48.54%`) :**
  - `sd[a-e]` utilisent `[mq-deadline]` alors que le module **`/lib/modules/6.17.0-35-generic/kernel/block/bfq.ko.zst` est présent** → sous `mq-deadline`, tous les `IOSchedulingClass=idle`, `IOWeight=10`, `ionice -c 3` et `btrfs scrub -c 3` sont silencieusement ignorés.
  - `btrbk.conf` snapshotte tout `/mnt/storage` (`7d 4w 3m` ≈ 14 snapshots), incluant `/mnt/storage/media/video_archive/frigate_calypso` (`85 GiB`) et `/mnt/storage/vault/index` (`2.4 GiB`), bloquant la libération d'espace Frigate pendant 3 mois et fragmentant SQLite en CoW.
  - `cas_visual_worker.py:551` et `cas_docling_worker.py:589` parcourent tout `/mnt/storage/vault/cas/*/*` toutes les **5 secondes** ; `cas_pivot_tree_builder.py:1231` relit chaque `<h64>.json` **8–9 fois** par run toutes les 30 min ; `ocr_reconcile.py:474-486` lance un `backfill_all()` complet sans curseur ni lock.
  - `project_pipeline.sh:43-60` fait `docker exec cas-core ...`, échappant au cgroup `io-throttle.conf` de `cas-project.service`.
- **Collisions de planning :** 8 jobs lourds empilés entre `03:00` et `05:30` chaque nuit + tempête du dimanche (`cas-hdbscan`, `e2scrub_all`, `calypso-prune`, `cas-immich-value-check` [bug double-trigger quotidien], `calypso-cold-backup` [12h, pic `8.5–10.1 GiB` RAM], `mdcheck_start` [1er Dim `RandomizedDelaySec=24h`, 6h/j]).
- **Bugs Sentinel / Watchdog / Immich :**
  - `calypso-sentinel:655-663` publie `frigate/{cam}/recordings/set` au lieu de `calypso_frigate/{cam}/recordings/set`.
  - `calypso-sentinel:795-797` n'incrémente/ne vérifie jamais `gpu_fatal_strikes` avant `/sbin/reboot`.
  - `calypso-sentinel:627` oublie `cas-docling-worker` lors du soft-stop VRAM.
  - `frigate/gpu/gpu-throttle.sh:22-66` teste `MIN_FPS_INT` (jamais défini) au lieu de `MIN_FPS`.
  - `frigate/frigate-cleanup.sh:309` supprime tous les snapshots > 1j malgré la rétention 30j prévue L301–306.
  - `cas-immich-server` boucle sur `EROFS` (`/data/upload:ro` intentionnel `9bceef7` vs check d'écriture Immich v3) et `calypso-sentinel:442-499` le redémarre toutes les 300s (`253%` CPU).

---

## 3. Décisions Architecturales Verrouillées

| Sujet | Décision Verrouillée | Justification |
| :--- | :--- | :--- |
| **Emplacement Enregistrements Frigate (`85 GiB`)** | Restent sur `/mnt/storage` dans un **nouveau sous-volume Btrfs dédié `@frigate` (`chattr +C` NOCOW)** exclu de `btrbk.conf`. | `85 GiB` sur le NVMe (`184 GiB` libres) saturerait `/`. Un sous-volume `@frigate` NOCOW hors `btrbk` supprime l'ancrage 3 mois et la fragmentation CoW sans consommer de NVMe. |
| **Emplacement Index SQLite CAS (`2.4 GiB`)** | Déplacés sur NVMe : **`/srv/hot/cas_indexes`** + sauvegarde quotidienne `.backup` vers `/mnt/storage/vault/index_backup/`. | `2.4 GiB` représente `1.3%` de l'espace NVMe libre (`184 GiB`) et supprime 100% des écritures aléatoires 16 Ko CoW sur RAID6. |
| **Ordonnanceur Disque HDD** | Activer **`bfq`** sur `sd[a-e]` (module `bfq.ko.zst` confirmé présent) **+** limites cgroup v2 `IOReadBandwidthMax`/`IOWriteBandwidthMax` + `rsync --bwlimit=25000`. | Double défense : `bfq` rend `IOWeight`/`IOSchedulingClass=idle` effectifs, et `io.max`/`--bwlimit` garantit un plafond dur. |
| **Immich (`cas-immich-server`)** | **Maintenu arrêté et exclu de l'auto-restart Sentinel** pendant les Phases 0–3. Aucune modification de `/data/upload:ro` sans validation explicite en Phase 4b. | Préserve le verrou anti-upload Niveau 4 (`9bceef7`) tout en stoppant immédiatement le crash-loop `253%` CPU. |
| **Services ancillaires inactifs** | `amazon-photos-session-refresher.service` arrêté/désactivé (démarrage manuel lors des téléchargements). Unités orphelines `cas-paperless-*` désactivées. `anonymization-tools` borné par `MemoryMax=1.5G` + `Nice=15`. | Libère ~`600 MiB` RAM immédiatement et supprime la dette systemd sans casser d'usage actif. |

---

## 4. Plan d'Exécution Verrouillé (Tâches Atomiques)

### PHASE 0 — Blindage Frigate, Arrêt de l'Hémorragie OOM & Correctifs Sentinel

#### `T0.1` — Blinder le conteneur Frigate (Tier-0) `[USER + NOPASSWD]`
- **Dépôt / Branche :** `frigate` → `git checkout -b refactor/frigate-tier0-hardening`
- **Fichier :** `docker-compose.calypso.yml` (sous `services.frigate:`)
- **Modification exacte :**
  ```yaml
    oom_score_adj: -900
    mem_reservation: 6g
    mem_limit: 12g
    memswap_limit: 12g
    blkio_config:
      weight: 900
  ```
- **Déploiement :** `docker compose -f docker-compose.calypso.yml up -d`
- **Validation PASS :**
  - `make test-config` → `142/142 OK`
  - `docker inspect frigate --format '{{.HostConfig.OomScoreAdj}} {{.HostConfig.Memory}} {{.HostConfig.BlkioWeight}}'` → `-900 12884901888 900`
  - Invariant Frigate `/api/stats` PASS.
- **Doc synchrone :** Mettre à jour `ARCHITECTURE.md` (§ ressources/isolation Frigate).
- **Commit :** `feat(frigate): enforce Tier-0 OOM protection, memory bounds, and blkio weight 900` → `git push -u origin refactor/frigate-tier0-hardening`.
- **Rollback :** `git revert HEAD && docker compose -f docker-compose.calypso.yml up -d`.

#### `T0.2` — Corriger les 4 bugs critiques de `calypso-sentinel` & `gpu-throttle.sh` `[USER + NOPASSWD]`
- **Dépôt / Branche :** `frigate` → `refactor/frigate-tier0-hardening`
- **Fichiers :**
  1. `gpu/calypso-sentinel` :
     - **L655–663 (`handle_nfs_circuit`) :** Remplacer le préfixe MQTT `frigate/{cam}/recordings/set` par `calypso_frigate/{cam}/recordings/set` (aligné sur `config.yml:86`).
     - **L795–797 (`handle_fatal_gpu`) :** Incrémenter `state.gpu_fatal_strikes` à chaque échec consécutif `nvidia-smi` / Xid, remettre à `0` sur succès, et n'appeler `handle_fatal_gpu` qu'à `state.gpu_fatal_strikes >= 3`.
     - **L627 & L645 (`handle_vram_and_batch`) :** Inclure `cas-docling-worker` dans `supervisorctl stop/start` (aligné sur `CAS_GPU_WORKERS` L45).
     - **L442–499 (`probe_all_docker_containers`) :** Lire une liste d'exclusion optionnelle `/etc/calypso-sentinel-skip-containers` (une ligne par conteneur) ; y inscrire `cas-immich-server` pour stopper le conflit tant que `:ro` n'est pas arbitré.
  2. `gpu/gpu-throttle.sh` :
     - **L43, L47, L55 :** Corriger `${MIN_FPS_INT:- -1}` en `${MIN_FPS:- -1}` (cast entier `MIN_FPS_INT=${MIN_FPS%.*}`).
- **Déploiement :**
  - `sudo -n install -m 0755 gpu/calypso-sentinel /usr/local/bin/calypso-sentinel`
  - `sudo -n install -m 0755 gpu/gpu-throttle.sh /usr/local/bin/gpu-throttle.sh`
  - `sudo -n systemctl restart calypso-sentinel.service`
  - `docker stop cas-immich-server`
- **Validation PASS :**
  - `python3 -m py_compile gpu/calypso-sentinel && bash -n gpu/gpu-throttle.sh`
  - `tests/test-sentinel.sh` PASS
  - `systemctl is-active calypso-sentinel.service` → `active`
  - Après 60s : `docker ps -a --filter name=cas-immich-server --format '{{.Status}}'` reste `Exited`.
- **Doc synchrone :** `gpu/README.md` ou `ARCHITECTURE.md` (note sur `/etc/calypso-sentinel-skip-containers` et seuil 3 strikes GPU).
- **Commit :** `fix(sentinel): fix Frigate MQTT prefix, 3-strike GPU reboot guard, docling VRAM stop, and gpu-throttle var` → push.

#### `T0.3` — Corriger le bug de rétention snapshot + `nice` dans `frigate-cleanup.sh` `[USER + NOPASSWD]`
- **Dépôt / Branche :** `frigate` → `refactor/frigate-tier0-hardening`
- **Fichier :** `frigate-cleanup.sh`
  - **L309 :** Restreindre `prune_by_age 1 "$NAS_DIR/snapshots"` avec `-maxdepth 1` (ou exclure les sous-dossiers caméras déjà purgés à 30j L301–306) pour ne plus détruire les snapshots `person` de 7–30j.
  - **L80 / cron :** Préfixer la commande cron dans `/etc/cron.d/frigate-cleanup` par `nice -n 19 ionice -c 3`.
- **Déploiement :** `sudo -n install -m 0755 frigate-cleanup.sh /usr/local/bin/frigate-cleanup.sh` + mise à jour `/etc/cron.d/frigate-cleanup`.
- **Validation PASS :** `bash -n frigate-cleanup.sh && /usr/local/bin/frigate-cleanup.sh --dry-run` (exit 0, 0 snapshot caméra <30j marqué pour suppression).
- **Commit :** `fix(cleanup): prevent 1-day snapshot prune from wiping 30-day camera subdirs and add nice/ionice` → push.

#### `T0.4` — Corriger la fuite OOM 14.7 GiB de `cas_visual_worker.py` & borner `cas-core` `[USER + NOPASSWD]`
- **Dépôt / Branche :** `CAS_Management` → `git checkout -b refactor/cas-oom-io-isolation`
- **Fichiers & modifications exactes :**
  1. `scripts/cas_scene_ocr.py` :
     - **L56 :** Réduire `DEFAULT_MAX_DIM = 2048` (au lieu de `3840`).
     - **L379–391 :** Initialiser `RapidOCR` avec options ONNX Runtime bornées (`intra_op_num_threads=2`, `inter_op_num_threads=1`, `enable_cpu_mem_arena=False` si supporté par la version installée — vérifier la signature dans `cas-core` avant édition ; à défaut, recycler le process worker tous les 150 items).
     - **L230 (`detect_and_rectify_document`) :** Borner `maxWidth = min(maxWidth, 2048)` et `maxHeight = min(maxHeight, 2048)` avant `cv2.warpPerspective`, et libérer explicitement `del rgb_array, bgr_array, gray, blurred, edged`.
  2. `scripts/cas_geocoding.py` :
     - **L216 :** Remplacer `rg.search([(lat, lon)])` par `rg.search([(lat, lon)], mode=1)` (supprime le fork de 16 workers `multiprocessing.Pool`).
  3. `scripts/cas_barcode_scanner.py` :
     - **L108–148 :** Remplacer `pil_img = Image.open(img_path)` par `with Image.open(img_path) as pil_img:` et redimensionner avec `pil_img.thumbnail((2048, 2048))` avant `zxingcpp` / `pyzbar`.
  4. `scripts/cas_visual_worker.py` :
     - **L56–96 (`is_image_blob`) :** Ne **jamais** appeler `Image.open(blob_path)` en fallback sur les fichiers non-images ; s'arrêter aux magic bytes (JPEG, PNG, WebP, HEIC/HEIF, TIFF, BMP, GIF).
     - **L545–565 (`run_daemon`) :**
       - Passer `interval_sec` de `5.0` → `60.0` (configurable via env `CAS_VISUAL_POLL_INTERVAL_SEC`, défaut `60`).
       - Appeler `gc.collect()` + `ctypes.CDLL("libc.so.6").malloc_trim(0)` tous les 10 items traités.
       - Ajouter un compteur `CAS_VISUAL_MAX_ITEMS_PER_PROCESS=150` : sortir proprement (`sys.exit(0)`) après 150 items traités pour que `supervisord` recycle l'arène mémoire à zéro.
  5. `scripts/cas_docling_worker.py` :
     - **L59 :** Fermer le descripteur avec `with blob_path.open("rb") as f: header = f.read(1024)`.
     - **L455–471 & L595–600 :** Ignorer les blobs images (laisser `cas_visual_worker.py` propriétaire exclusif de `<h64>.docling.md` pour les images afin de supprimer la race condition).
     - **L589–605 :** Passer l'intervalle de scan de `5.0` → `60.0`s (`CAS_DOCLING_POLL_INTERVAL_SEC`, défaut `60`) + `gc.collect()` + `torch.cuda.empty_cache()` après chaque document traité.
  6. `scripts/cas_vector_worker.py` :
     - **L518–637 :** Appeler `gc.collect()` et `torch.cuda.empty_cache()` à la fin de chaque batch.
     - **L528–553 :** Redimensionner chaque image PIL (`img.thumbnail((1024, 1024))`) à l'entrée du batch avant stockage en liste.
  7. `docker/cas-core/supervisord.conf` :
     - **L333–352 (`[program:cas-visual-worker]`) :** Ajouter `OMP_NUM_THREADS="2",ORT_INTRA_OP_NUM_THREADS="2",MALLOC_ARENA_MAX="2"` dans `environment=`.
  8. `docker-compose.cas.yml` :
     - Sous `services.cas-core:`, ajouter :
       ```yaml
         oom_score_adj: 500
         mem_limit: 8g
         memswap_limit: 10g
         cpus: "6.0"
         blkio_config:
           weight: 100
       ```
- **Sync `CAS_Production` & Déploiement :**
  - Committer + pousser dans `CAS_Management` (`refactor/cas-oom-io-isolation`).
  - Dans `CAS_Production` : vérifier `git diff .env` (sauvegarder `.env` en `.env.bak`), puis `git fetch origin && git checkout origin/refactor/cas-oom-io-isolation` (en restaurant `.env`).
  - Redémarrer `cas-core` (`sudo -n systemctl restart cas-core.service`).
- **Validation PASS :**
  - Suite de tests unitaires `CAS_Management` (`pytest` sur visual/docling/vector/geocoding/barcode).
  - `docker inspect cas-core --format '{{.HostConfig.Memory}} {{.HostConfig.OomScoreAdj}} {{.HostConfig.BlkioWeight}}'` → `8589934592 500 100`.
  - Surveiller 15 min : **0** OOM-kill dans `journalctl -k`, RSS `cas_visual_worker.py` < `1.5 GiB`, invariant Frigate PASS.
- **Commit :** `fix(cas-workers): fix cas_visual_worker OOM leak, cap cas-core at 8GB, eliminate 5s Btrfs scans and docling race` → push.

#### `T0.5` — Borner `calypso-cold-backup` en RAM & débit `rsync` `[USER + NOPASSWD]`
- **Dépôt / Branche :** `calypso-nas` → `fix/cold-backup-io-throttle` (déjà active)
- **Fichiers :**
  1. `system/calypso-cold-backup.service` : ajouter `MemoryMax=3G` et `MemoryHigh=2G`.
  2. `system/calypso-cold-backup.sh` L34 : ajouter `--bwlimit=25000` (25 Mo/s max) dans `RSYNC_COLD_OPTS`.
- **Déploiement :** `sudo -n install -m 0644 system/calypso-cold-backup.service /etc/systemd/system/calypso-cold-backup.service && sudo -n systemctl daemon-reload`.
- **Validation PASS :** `bash -n system/calypso-cold-backup.sh && systemd-analyze verify /etc/systemd/system/calypso-cold-backup.service`.
- **Doc synchrone :** `docs/architecture.md` (mentionner `MemoryMax=3G` et `--bwlimit=25000`).
- **Commit :** `fix(backup): cap cold-backup memory at 3G and rsync bandwidth at 25MB/s` → push.

---

### PHASE 1 — Découplage Stockage Chaud (NVMe) vs Froid (Btrfs RAID6)

#### `T1.1` — Déplacer les index SQLite CAS (`2.4 GiB`) de RAID6 vers NVMe (`/srv/hot/cas_indexes`) `[USER + NOPASSWD]`
- **Prérequis :** Vérifier `df -h /` (> `150 GiB` libres).
- **Procédure sans perte de données :**
  1. Mettre en pause les timers CAS (`sudo -n systemctl stop cas-project.timer cas-ingest.timer cas-lsh.timer cas-graph-reduce.timer cas-vector-dedup.timer cas-ocr-reconcile.timer`) et arrêter `cas-core` (`sudo -n systemctl stop cas-core.service`).
  2. Créer `/srv/hot/cas_indexes` (`mkdir -p /srv/hot/cas_indexes`) et synchroniser les DBs (`rsync -aH /mnt/storage/vault/index/ /srv/hot/cas_indexes/`).
  3. Vérifier l'intégrité SQLite (`sqlite3 /srv/hot/cas_indexes/search_index.db "PRAGMA integrity_check;"` et idem `vector_index.db`).
  4. Dans `CAS_Production/.env` (et `docker-compose.cas.yml` volumes si `INDEXES_DIR` est monté séparément) : définir `INDEXES_DIR=/srv/hot/cas_indexes` et ajouter le bind-mount `/srv/hot/cas_indexes:/srv/hot/cas_indexes` dans `docker-compose.cas.yml`.
  5. Dans `CAS_Management` (`refactor/cas-oom-io-isolation`) :
     - `scripts/cas_pivot_tree_builder.py:555-558` : ajouter `timeout=30.0`, `PRAGMA busy_timeout=30000;`, `PRAGMA journal_mode=WAL;`.
     - `scripts/cas_pivot_tree_builder.py:1210-1235` : mettre en cache la lecture des `<h64>.json` en une seule passe (ou lire depuis `search_index.db` sur NVMe) au lieu de 8–9 lectures disque par asset, et ne reconstruire les arbres que si `delta_sync` a modifié ≥ 1 asset.
     - `scripts/ocr_reconcile.py:474-486` : supprimer les appels inconditionnels `cas_docling_worker.backfill_all()` et `cas_visual_worker.backfill_all()`.
     - Ajouter un script `scripts/backup_cas_indexes.sh` qui exécute `sqlite3 <db> ".backup '/mnt/storage/vault/index_backup/<db>'"` + `PRAGMA wal_checkpoint(TRUNCATE);` 1×/jour (planifié en Phase 3 à `04:15`, avant `calypso-backup` Restic à `04:30`).
  6. Redémarrer `cas-core.service` et réactiver les timers CAS.
- **Validation PASS :**
  - `cas-core` healthy, `make -C /home/nghia-phan/AGENTIC_DEVELOPMENT_PROJECTS/APPLICATION-PROJECTS/CAS_Production pivot-build` termine en < 60s (vs > 4h sur RAID6).
  - `lsof` / `docker exec cas-core` confirme que les DBs ouvertes sont sous `/srv/hot/cas_indexes`.
  - Invariant Frigate PASS, `PSI IO full avg60 < 15%`.
- **Commit :** `perf(cas): move SQLite indexes to NVMe (/srv/hot/cas_indexes), deduplicate pivot sidecar reads, remove ocr_reconcile full backfill` → push.

#### `T1.2` — Isoler Frigate (`85 GiB`) dans un sous-volume Btrfs `@frigate` NOCOW hors `btrbk` `[SUDO_INTERACTIVE]`
- **Dépôt / Branche :** `calypso-nas` → `fix/cold-backup-io-throttle`
- **Objectif :** Créer un sous-volume Btrfs distinct `@frigate` monté sur `/mnt/storage/media/video_archive/frigate_calypso` (ou enfant direct de `@syno` : en Btrfs, les snapshots de `@syno` s'arrêtent automatiquement aux frontières de sous-volumes enfants !).
- **Script idempotent à préparer (`calypso-nas/system/migrate-frigate-subvol.sh`) pour exécution `sudo` par l'opérateur :**
  1. `docker stop frigate` (fenêtre maintenance ~2 min).
  2. `btrfs subvolume create /mnt/storage/media/video_archive/frigate_calypso_new`
  3. `chattr +C /mnt/storage/media/video_archive/frigate_calypso_new` (NOCOW avant toute copie).
  4. `chown nghia-phan:nghia-phan /mnt/storage/media/video_archive/frigate_calypso_new`
  5. `rsync -a /mnt/storage/media/video_archive/frigate_calypso/ /mnt/storage/media/video_archive/frigate_calypso_new/` (ou déplacement rapide des 24h de `recordings/` + `clips/` + `snapshots/`).
  6. Swap atomique : `mv frigate_calypso frigate_calypso_old && mv frigate_calypso_new frigate_calypso`.
  7. `systemctl start frigate-stack.service` → vérifier Invariant Frigate PASS.
  8. Une fois validé 24h : `rm -rf /mnt/storage/media/video_archive/frigate_calypso_old` (les anciens snapshots `btrbk` libéreront progressivement l'espace au fil de la rotation `7d 4w 3m`).
- **Validation PASS :**
  - `btrfs subvolume show /mnt/storage/media/video_archive/frigate_calypso` retourne un subvolume valide.
  - `lsattr -d /mnt/storage/media/video_archive/frigate_calypso` affiche le flag `C`.
  - Invariant Frigate PASS.
- **Doc synchrone :** `calypso-nas/docs/architecture.md` et `frigate/ARCHITECTURE.md`.
- **Commit :** `feat(storage): add Frigate NOCOW Btrfs subvolume migration script to exclude recordings from btrbk snapshots` → push.

---

### PHASE 2 — Tuning Kernel VM, Ordonnanceur `bfq` & Plafonds RAID6 `[SUDO_INTERACTIVE]`

#### `T2.1` — Déployer le pack système kernel/udev/RAID6 (`calypso-nas`)
- **Dépôt / Branche :** `calypso-nas` → `fix/cold-backup-io-throttle`
- **Fichiers à créer dans `calypso-nas/system/` :**
  1. `sysctl.d/99-calypso-io.conf` :
     ```ini
     vm.swappiness = 10
     vm.dirty_background_bytes = 67108864
     vm.dirty_bytes = 268435456
     vm.vfs_cache_pressure = 50
     ```
  2. `modules-load.d/bfq.conf` :
     ```text
     bfq
     ```
  3. `udev/60-calypso-ioschedulers.rules` :
     ```udev
     ACTION=="add|change", KERNEL=="sd[a-e]", ATTR{queue/scheduler}="bfq"
     ```
  4. `calypso-raid6-tune.service` (Type=oneshot, `After=local-fs.target`) :
     - `echo 4096 > /sys/block/md127/md/stripe_cache_size`
     - `echo 30000 > /sys/block/md127/md/sync_speed_max`
  5. `/etc/fstab` (mise à jour manuelle ou via script vérifié) : ajouter `noatime` sur `/mnt/storage` (`defaults,noatime,nofail`).
  6. Ajouter un script d'installation root `system/install-io-tuning.sh` qui installe ces 4 fichiers, exécute `modprobe bfq`, `udevadm trigger --subsystem-match=block`, `sysctl --system`, `systemctl enable --now calypso-raid6-tune.service`.
- **Validation PASS (après exécution `sudo system/install-io-tuning.sh`) :**
  - `grep "" /sys/block/sd[a-e]/queue/scheduler` → `[bfq]` sur tous les disques `sda..sde`.
  - `sysctl vm.swappiness vm.dirty_bytes vm.dirty_background_bytes` → `10`, `268435456`, `67108864`.
  - `cat /sys/block/md127/md/stripe_cache_size /sys/block/md127/md/sync_speed_max` → `4096` et `30000`.
- **Commit :** `feat(system): add bfq scheduler, vm.dirty byte limits, and RAID6 md127 throttle units` → push.

#### `T2.2` — Throttling cgroup v2 sur Restic (`calypso-backup`, `calypso-prune`) et `btrfs-scrub` `[SUDO_INTERACTIVE / NOPASSWD]`
- **Dépôt / Branche :** `calypso-nas` → `fix/cold-backup-io-throttle`
- **Drop-ins à créer et installer dans `/etc/systemd/system/<unit>.d/io-throttle.conf` :**
  - Cibles : `calypso-backup.service`, `calypso-prune.service`, `calypso-btrfs-scrub.service`, `cas-immich-db-backup.service`.
  - Contenu exact :
    ```ini
    [Service]
    Nice=19
    IOSchedulingClass=idle
    CPUWeight=20
    IOWeight=10
    IOReadBandwidthMax=/dev/md127 35M
    IOWriteBandwidthMax=/dev/md127 35M
    MemoryMax=2G
    ```
  - Dans `calypso-nas/system/calypso-immich-db-backup.sh` L94 : remplacer `cp -f "$FINAL_FILE" "$LATEST_FILE"` par `ln -sf "$(basename "$FINAL_FILE")" "$LATEST_FILE"` (supprime la double écriture sur RAID6).
- **Commit :** `fix(backup): enforce cgroup IO/CPU/RAM limits on restic, btrfs-scrub, and immich db backup` → push.

---

### PHASE 3 — Dé-confliction Complète du Planning (24h / Hebdo / Mensuel)

#### `T3.1` — Étalement des timers CAS (`CAS_Management` + `CAS_Production`) `[USER + NOPASSWD]`
- **Dépôt / Branche :** `CAS_Management` → `refactor/cas-oom-io-isolation`
- **Modifications exactes des timers (supprimer le mur `03:00–05:30` et les 2 bugs double-trigger) :**

| Unité `.timer` | Ancien déclenchement | Nouveau `OnCalendar=` verrouillé | Correctif associé |
| :--- | :--- | :--- | :--- |
| `cas-late-classify.timer` | `03:00` **+** `OnBootSec=1800` + `OnUnitActiveSec=86400s` | `*-*-* 03:30:00` (`RandomizedDelaySec=5m`) | **Supprimer** `OnBootSec` & `OnUnitActiveSec` (bug double-trigger). |
| `cas-immich-value-check.timer` | `Sun 04:00` **+** `OnBootSec=86400s` + `OnUnitActiveSec=86400s` | `Sat *-*-* 04:00:00` (`RandomizedDelaySec=5m`) | **Supprimer** `OnBootSec` & `OnUnitActiveSec` (bug double-trigger). |
| `cas-gdrive-harvest.timer` | `03:30` | `*-*-* 10:00:00` (`RandomizedDelaySec=5m`) | Ajouter `io-throttle.conf`. |
| `cas-custody-manifest.timer` | `03:40` | `*-*-* 11:00:00` (`RandomizedDelaySec=5m`) | Ajouter `io-throttle.conf`. |
| `cas-lsh.timer` | `03:30` | `*-*-* 13:00:00` (`RandomizedDelaySec=5m`) | Déplacé en journée (sur NVMe en Phase 1). |
| `cas-vector-dedup.timer` | `03:30` | `*-*-* 14:30:00` (`RandomizedDelaySec=5m`) | Déplacé en journée. |
| `cas-graph-reduce.timer` | `04:30` | `*-*-* 16:00:00` (`RandomizedDelaySec=5m`) | Déplacé en journée. |
| `cas-hdbscan.timer` | `Sun 02:00` | `Thu *-*-* 13:30:00` (`RandomizedDelaySec=5m`) | Sorti du dimanche + ajouter `io-throttle.conf`. |
| `cas-ocr-reconcile.timer` | `OnBootSec=30s` + 24h | `Sat *-*-* 11:30:00` (`RandomizedDelaySec=10m`) | Supprimer le thundering herd `boot+30s`. |

- **Déploiement :** `sudo -n install -m 0644 ... /etc/systemd/system/ && sudo -n systemctl daemon-reload && sudo -n systemctl restart cas-*.timer`.
- **Validation PASS :** `systemctl list-timers --all --no-pager | grep cas-` montre 0 chevauchement dans `03:00–05:30` et 0 double-trigger.
- **Commit :** `refactor(systemd): spread CAS timers across daytime windows and fix late-classify/immich-value-check double triggers` → push.

#### `T3.2` — Étalement des timers NAS, Scrub & RAID6 (`calypso-nas`) `[SUDO_INTERACTIVE]`
- **Dépôt / Branche :** `calypso-nas` → `fix/cold-backup-io-throttle`
- **Planning verrouillé (0 chevauchement) :**
  - `btrbk.timer` : `*-*-* 00:05:00` (quotidien, hors `@frigate` et hors SQLite NVMe).
  - `cas-immich-db-backup.timer` : `*-*-* 01:30:00`.
  - `frigate-cleanup` (`/etc/cron.d/frigate-cleanup`) : `00 03 * * *` (`03:00`, `nice -n 19 ionice -c 3`).
  - `calypso-backup.timer` (Restic) : `*-*-* 04:30:00`.
  - `calypso-prune.timer` (Restic) : `Wed *-*-* 04:00:00` (sorti du dimanche).
  - `calypso-cold-backup.timer` (WD 20TB) : `Sun *-*-* 10:00:00` (retirer `WantedBy=default.target` de `calypso-cold-backup.service` pour éviter un lancement involontaire au reboot !).
  - `mdcheck_start.timer` (drop-in `/etc/systemd/system/mdcheck_start.timer.d/schedule.conf`) : `OnCalendar=Tue *-*-1..7 10:00:00`, `RandomizedDelaySec=0` (1er mardi 10h, durée 4h via drop-in sur `mdcheck_start.service`).
  - `smartd.conf` : Long self-test le 10 du mois à 10h (`L/../10/./10`), Short le lundi 02h.
  - `calypso-btrfs-scrub.timer` : `*-*-20 10:00:00` (20 du mois à 10h, loin du `mdcheck` du 1er mardi et du `smartd` du 10).
- **Commit :** `refactor(schedule): de-conflict backup, prune, cold-backup, mdcheck, smartd, and btrfs-scrub windows` → push.

---

### PHASE 4 — Nettoyage Services Ancillaires & Arbitrage Immich

#### `T4.1` — Désactiver les unités orphelines `cas-paperless-*` et le Chrome inactif `amazon-photos` `[USER + NOPASSWD]`
- `sudo -n systemctl disable --now cas-paperless-compose.service cas-paperless-perms.service cas-paperless-webhook.service cas-paperless-value-check.timer cas-paperless-wakeup.timer` (ignorer si déjà inactif).
- `systemctl --user disable --now amazon-photos-session-refresher.service` (libère ~`580 MiB` RAM ; relancer manuellement avant un import Amazon Photos).
- **Validation PASS :** `pgrep -fa "chrome.*9222"` vide ; `systemctl list-unit-files 'cas-paperless*'` tous `disabled`.

#### `T4.2` — Borner `anonymization-tools` `[USER]`
- Ajouter `Nice=15`, `MemoryHigh=1G`, `MemoryMax=1.5G` dans `~/.config/systemd/user/anonymizer-watcher.service` + `systemctl --user daemon-reload && systemctl --user restart anonymizer-watcher.service`.

#### `T4.3` — Arbitrage Immich (hors chemin critique Frigate — nécessite validation explicite)
- **État actuel :** `cas-immich-server` reste arrêté et listé dans `/etc/calypso-sentinel-skip-containers` (0 impact Frigate).
- **Option A (recommandée pour réactiver Immich) :** Épingler `IMMICH_VERSION` dans `CAS_Production/.env` à la version exacte testée (ne plus utiliser le tag flottant `release`), repasser `/data/upload` en `:rw` dans `docker-compose.immich.yml:262` en conservant les niveaux 1–3 (`immich.json` quota=0 + lock UI), puis retirer `cas-immich-server` de `/etc/calypso-sentinel-skip-containers`.
- **Option B :** Maintenir Immich désactivé tant que le verrou hardware `:ro` Niveau 4 est exigé.

---

## 5. Critères d'Acceptation Globaux (Fin de Plan)

1. **Frigate Tier-0 :** `OomScoreAdj=-900`, `BlkioWeight=900`, `mem_limit=12g`, 8/8 caméras à `~10 fps`, **0** erreur `watchdog`/`record.maintainer` sur 48h continues (incluant un cycle nocturne + dimanche cold-backup).
2. **Mémoire & Swap :** **0** OOM-kill kernel sur 48h ; `/swap.img` utilisé `< 20%` (`< 1.6 GiB` vs `8.0 GiB` saturé).
3. **Disque & Btrfs :** `sd[a-e]` sous `[bfq]`, `PSI IO full avg300 < 15%` en régime nominal, `cas-project` (`pivot-build`) `< 60s` sur NVMe `/srv/hot/cas_indexes`, `/mnt/storage/media/video_archive/frigate_calypso` en sous-volume Btrfs NOCOW (`+C`) hors snapshots `btrbk`.
4. **Propreté Git :** Branches propres poussées sur `frigate`, `CAS_Management`, `calypso-nas`, documentation synchrone à jour, aucun secret committé.
