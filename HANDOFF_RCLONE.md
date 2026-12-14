# CloudHop (rclone-First) — Architecture & Rebuild Handoff Document

> **Purpose**: This handoff document specifies how to build **CloudHop** cleanly from scratch on top of **`rclone`** as the cloud transport & authentication engine, incorporating every user requirement and every real-world lesson learned from the direct-API prototype (v0.1–v0.2).

---

## 1. Why We Are Pivoting to an `rclone` Backend

The v0.1–v0.2 prototype implemented direct Microsoft Graph API and Google Drive API v3 clients with custom OAuth2 PKCE flows. In real-world testing, **direct OAuth app registration proved to be the single biggest UX blocker**:

1. **High OAuth Setup Friction**: Users had to create developer apps in both Azure Portal and Google Cloud Console, navigate confusing tenant/audience settings (e.g., Azure's default single-tenant `AzureADMyOrg` causes `unauthorized_client` for personal Microsoft accounts; Google AI Studio `gen-lang-client-*` projects break `/auth/overview`; Google requires manually adding Test Users).
2. **Provider Scaling Overhead**: Every new cloud provider (Dropbox, iCloud, Box, pCloud, S3, WebDAV) requires implementing and maintaining a separate REST client, pagination, chunked upload session, and OAuth flow.
3. **Temp Disk Staging**: Direct download-then-upload requires local disk staging for in-flight files, whereas `rclone` streams cloud-to-cloud through RAM (**~0 GB PC disk space used**).

### What `rclone` Solves Immediately
- **30-second cloud login**: `rclone` ships built-in verified OAuth apps for OneDrive, Google Drive, Dropbox, Box, pCloud, and 50+ clouds. Users simply run `rclone config` (guided by CloudHop) and click Sign In in their browser—no Azure Portal or Google Cloud Console required.
- **Zero local disk usage during cloud-to-cloud sync**: `rclone copyto src:path dst:path` streams chunks in RAM directly between clouds.
- **Battle-tested transport**: Native rate-limit backoff (429/503), resumable chunked uploads, Google Workspace export flags (`--drive-export-formats`), OneDrive Recycle Bin & Google Drive Trash (`--drive-use-trash`), and server-side hash inspection (`rclone lsjson --hash`).
- **CloudHop focuses 100% on its unique value**: media folder structure profiling, structure-respecting target mapping, duplicate detection & post-migration review, unified non-media organization, and verified-only folder-level source cleanup.

---

## 2. Core Product Requirements (Non-Negotiable)

### 2.1 Target Scope & Interface
- **Interface**: **Interactive Terminal / TUI only** (Python 3.11+, `Textual` + `Rich` + `Typer`). Must work smoothly on **Windows PowerShell 5.1 / Windows ARM64** as well as macOS/Linux (pure-Python dependencies only).
- **Initial Clouds**: **Microsoft OneDrive** and **Google Drive** (Drive folders only—OneDrive `Pictures/Camera Roll`, Google Drive folders, and Google Takeout exports; no Google Photos Library API dependency).
- **Future Clouds**: Automatically supports every cloud `rclone` supports (Dropbox, Box, pCloud, iCloud, S3, MEGA, WebDAV, local folders, etc.) with provider-aware conventions where known and sensible generic defaults elsewhere.

### 2.2 Media Comparison, Structure-Aware Transfer & Duplicate Flagging
- **Compare two repositories for media files** (photos, videos, and sidecars: `.aae`, `.xmp`, Google Takeout `*.jpg.json` / `*.supplemental-metadata.json` / `photo.jpg(1).json`).
- **Profile folder structures** on both Source and Destination to classify media folders into three roles:
  1. `app_managed`: official photo/drive app folders (e.g., OneDrive `Pictures/Camera Roll/YYYY/MM`, `Pictures/Samsung Gallery`, `Pictures/Screenshots`; Google Drive `Google Photos/YYYY/MM`, `Takeout/Google Photos/Photos from YYYY`, `Camera Uploads`).
  2. `curated_album`: named user album folders (e.g., `Pictures/Trips/Kyoto 2025`, `Albums/Wedding`).
  3. `disorganized`: scattered user media in root `/`, `Desktop/`, `Downloads/`, `Misc/`, `Backup/`, `New folder`, `WhatsApp/`, etc.
- **Respect the destination repo's folder structure** during transfer:
  - `app_managed` media maps into `<target_media_root>/<target_date_pattern>/<filename>` (auto-detected from destination, overrideable by user).
  - `curated_album` media preserves its album folder under `<target_media_root>/Albums/<album_name>/<filename>`.
  - `disorganized` media can either be date-organized into `<target_media_root>/<target_date_pattern>/` (using capture date) or placed in `<target_media_root>/Unsorted/<original_subpath>`.
  - **Sidecar pairing**: `.aae`, `.xmp`, and Takeout `.json` sidecars must follow their parent photo/video into the exact same destination folder (and rename if the parent is disambiguated).
- **Duplicate handling policy**:
  - Detect **cross-repo duplicates** (`source` ↔ `target`), **source-internal duplicates** (e.g., same photo in `Camera Roll` AND `Desktop/Backup`), and **target-internal duplicates**.
  - **Duplicates are allowed**—never silently drop or destroy them. Support two user-selectable policies:
    - *Skip exact target duplicates & flag all clusters for review* (default)
    - *Transfer all (allow duplicates with collision-safe names) & flag all clusters for review*
  - Always surface **every duplicate cluster with exact folder paths across both clouds** in a dedicated post-migration review step and exportable Markdown/JSON report.

### 2.3 Unified Non-Media File & Folder Organization
- For all non-media files, suggest a **unified, cloud-agnostic folder/file layout** so both clouds converge on the **exact identical folder/file layout** for effortless future hopping:
  - `01_Documents/` (grouped by year or preserved topic subfolder)
  - `02_Work_and_Projects/` (**never split cohesive project folders**—detect marker files like `.git`, `pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod`, `Makefile`, `Dockerfile` and move the entire project intact)
  - `03_Audio_and_Music/`
  - `04_Archives_and_Backups/`
  - `05_Apps_and_Installers/`
  - `06_Inbox_Unsorted/`
- Support customizable user rules via `~/.cloudhop/rules.yaml` and write a `.cloudhop/layout.json` manifest to synced clouds so future hops automatically recognize and preserve the unified layout.
- Sanitize cross-cloud illegal filename characters (`: * ? " < > | # %`, leading/trailing spaces, trailing dots, Windows reserved names like `CON`/`PRN`/`NUL`, path length > 240 chars) and auto-disambiguate Google Drive duplicate filenames in the same folder (`file (2).ext`).

### 2.4 End-to-End Migration Safety & UX Flow
When launched (`cloudhop`), the UX must cater directly to: **"Move all files from OneDrive to Google Drive (or vice versa) safely"**:
1. **Copy → Verify Checksums → Review Duplicates → Optional Folder-Level Source Cleanup**.
2. **Resumable execution**: SQLite session store (`~/.cloudhop/sessions/<plan_id>.db`) tracks per-file status (`pending`, `in_progress`, `verified`, `skipped`, `failed`, `cleaned_up`) so interrupted migrations resume seamlessly and failed files can be explicitly retried (`retry_failed=True`).
3. **Optional Folder-Level Source Cleanup**:
   - User **chooses specific folders** to clean up (with a toggle between **Top-Level Folders** and **Granular Subfolders**).
   - **Hard safety invariant**: NEVER delete any source file unless its destination copy is **checksum-verified** (or an exact-hash cross-repo duplicate already verified on destination). Unverified, failed, or skipped-without-copy sidecar files are strictly protected even inside a selected folder.
   - Default to **Trash / Recycle Bin** (soft delete), require a **separate Confirm button** (never double-clicking the same button), and leave cleanup 100% optional.

---

## 3. `rclone` Backend Technical Design

### 3.1 Prerequisite Check & Zero-Friction Onboarding (Step 1)
Instead of OAuth Client ID forms, Step 1 checks for `rclone`:
1. Locate `rclone` via `shutil.which("rclone")` (and optional `~/.cloudhop/bin/rclone.exe`).
2. If not installed, display a 1-command install option right in Step 1:
   - Windows: `winget install Rclone.Rclone` (or offer a button to run it / download official binary).
   - macOS: `brew install rclone`
   - Linux: `curl https://rclone.org/install.sh | sudo bash`
3. **Listing & Adding Remotes**:
   - Run `rclone listremotes --long` to discover all already-configured remotes AND their backend types (`onedrive`, `drive`, `dropbox`, `local`, etc.) automatically!
   - Provide a **"+ Connect New Cloud"** button in Step 1 that runs `rclone config create <name> onedrive` or `rclone config create <name> drive` (suspending the Textual app cleanly with `with app.suspend():` so `rclone` can run its interactive browser OAuth flow cleanly in the terminal, then returning straight to the TUI with the new remote connected!).
   - Provide a **"Demo Sandbox"** button that creates local simulated `OneDrive_Demo` and `GoogleDrive_Demo` folders (which `rclone` handles natively via bare local paths—zero cloud login needed to test!).

### 3.2 Exact `rclone` Command Primitives

Wrap all `rclone` calls in a clean async adapter class `RcloneBackend` (`asyncio.create_subprocess_exec`, **never** `shell=True`, always passing args as a list so spaces/special chars in paths are 100% safe):

| Operation | Exact `rclone` Command | Notes |
|-----------|------------------------|-------|
| Health & version | `rclone version --check=false` | Verify binary works |
| List configured remotes | `rclone listremotes --long` | Returns `name: type` pairs (`onedrive`, `drive`, `dropbox`, ...) |
| Account quota / free space | `rclone about <remote>: --json` | Returns `total`, `used`, `free`, `trashed` bytes |
| Fast metadata + hash scan | `rclone lsjson --recursive --files-only --hash --metadata <remote>:<subpath>` | **Zero file downloads!** Returns JSON array with `Path`, `Name`, `Size`, `MimeType`, `ModTime`, `ID`, `Hashes` (`sha256`, `md5`, `quickxor`, `sha1`), and `Metadata` (btime/mtime/photo metadata where supported) |
| Single file metadata lookup | `rclone lsjson --hash --stat <remote>:<path>` | Used to fetch destination hash post-copy or check `.cloudhop/layout.json` |
| Streamed cloud-to-cloud copy (0 GB disk!) | `rclone copyto <src>:<src_path> <dst>:<dst_path> --stats-one-line --stats 1s --use-json-log --retries 3` | Streams directly through RAM! Add `--drive-export-formats docx,xlsx,pptx,pdf` when source is `drive` so Google Docs/Sheets/Slides export cleanly |
| Write small manifest/file | `rclone rcat <dst>:.cloudhop/layout.json` (pipe bytes to stdin) | Zero temp files needed to write `.cloudhop/layout.json`! |
| Read small manifest/sidecar | `rclone cat <remote>:<path>` | Fast in-memory read for `.cloudhop/layout.json` and Google Takeout `.json` sidecars (`< 1 MB`) |
| Safe soft-delete (Trash / Recycle Bin) | `rclone deletefile <src>:<src_path> --drive-use-trash` | OneDrive's Graph API moves deleted files to OneDrive Recycle Bin by default; `--drive-use-trash` ensures Google Drive moves files to Trash |
| Permanent delete (opt-in only) | `rclone deletefile <src>:<src_path> --drive-use-trash=false` | Only when user explicitly disables Trash toggle |

### 3.3 Checksum Verification Strategy Across Heterogeneous Clouds

One of the trickiest real-world details between OneDrive and Google Drive:
- **OneDrive** returns `quickxor` (and often `sha256` on SharePoint/newer accounts, or `sha1`).
- **Google Drive** returns `md5` and `sha256` (since 2023 Drive v3 exposes `sha256Checksum` on most uploaded files!).

**Verification algorithm in `TransferEngine`**:
1. **During Scan (`rclone lsjson --hash`)**: Collect all available hashes into `FileHashes(sha256, md5, quickxor, sha1)`.
   - Exact duplicate match: any shared hash algorithm matches (`sha256` > `md5` > `quickxor` > `sha1`).
   - Cross-hash fallback (when source only has `quickxor` and target only has `md5`): match on `(size > 0, lower(name))` or `(size > 0, taken_at)` and mark as `SIZE_AND_NAME` / `SIZE_AND_TIMESTAMP` likely duplicate for review.
2. **During Copy (`rclone copyto`)**:
   - Pass `--checksum` when both remotes share a hash algorithm (check via `rclone backend features` or inspecting returned `Hashes` keys).
   - After `rclone copyto` exits `0`, run `rclone lsjson --hash --stat <dst>:<target_path>`:
     - Verify `dst.Size == src.Size` (except exported Google Workspace docs whose size changes upon `.docx`/`.xlsx` conversion).
     - If source & destination share any hash (`sha256`, `md5`, `quickxor`, `sha1`), verify exact hash equality -> record `(verified_algorithm, verified_hash)` in SQLite!
     - If source & destination have **disjoint** hash types (e.g., personal OneDrive only returned `quickxor` and Google Drive only returned `md5`), run `rclone check` / or compute streaming `rclone hashsum sha256 <src>:<path>` vs `rclone hashsum sha256 <dst>:<target_path>` (or verify `rclone copyto` transfer integrity + size match + optional `--download` verify flag) so every file marked `VERIFIED` has explicit proof before cleanup is ever enabled!

### 3.4 Performance Optimization: Batching vs. Per-File `rclone`
- Spawning 10,000 individual `rclone copyto` subprocesses works well for small/medium libraries (100–2,000 files) with `concurrency=4..8` and gives crisp per-file SQLite persistence and exact path remapping (which `rclone copy` alone cannot do when renaming/reorganizing every file into a new target structure!).
- **Optimization for large libraries (5,000+ files)**: Use **`rclone rcd` (Remote Control Daemon)**!
  - Start a single local `rclone rcd --rc-addr 127.0.0.1:<free_port> --rc-user cloudhop --rc-pass <random_secret>` child process for the duration of the transfer session!
  - Call `POST /operations/copyfile` (`srcFs`, `srcRemote`, `dstFs`, `dstRemote`), `POST /operations/list`, `POST /operations/about`, `POST /operations/deletefile`, and poll `POST /core/stats` over local HTTP (`httpx`)!
  - **Why `rclone rcd` is a game-changer**:
    - Zero per-file process spawn overhead (10x–20x faster for thousands of small photos!).
    - Real-time byte-level progress, transfer speed, ETA, and per-file progress straight from `/core/stats`!
    - Shared OAuth token cache & HTTP keep-alive connection pool across all concurrent transfers!
    - Graceful cancellation via `/job/stop` and pause/resume without killing OS subprocesses!
  - **Recommendation**: Start with `RcloneClient` supporting `rclone rcd` for all runtime operations (falling back cleanly to CLI subprocesses for `rclone version`, `rclone listremotes`, and interactive `rclone config`).

---

## 4. Recommended Project Architecture (Clean Greenfield Layout)

```text
cloudhop/
  pyproject.toml                 # pure-Python deps: textual, rich, typer, httpx, pydantic, pyyaml (+ pytest, pytest-asyncio)
  README.md
  src/cloudhop/
    __init__.py
    models.py                    # CloudItem, FileHashes, MediaMetadata, MediaStructureProfile, DuplicateCluster,
                                 # OrganizationRule, UnifiedLayoutPlan, TransferAction, MigrationPlan, CleanupFolderNode
    config.py                    # ~/.cloudhop/config.yaml, rules.yaml (load/save/coerce), sessions_dir(), reports_dir()
    rclone/
      __init__.py
      runner.py                  # Detect rclone binary, version check, listremotes --long, interactive config create helper
      daemon.py                  # Async RcloneDaemon managing local `rclone rcd` lifecycle (random auth, free port, clean shutdown)
      backend.py                 # RcloneRepo adapter: list_items (lsjson --hash), about, copy_file (operations/copyfile),
                                 # stat_item, read_bytes, write_bytes, delete_file (trash-first), provider conventions lookup
      conventions.py             # ProviderConventions registry keyed by rclone remote type:
                                 # onedrive, drive, dropbox, icloud, box, pcloud, s3, local (plus generic fallback)
    core/
      __init__.py
      media.py                   # FileCategory classification, MediaStructureProfile detection (app_managed/curated_album/disorganized),
                                 # Google Takeout JSON timestamp parser, sidecar pairing (.aae/.xmp/.json), target path mapper
      organizer.py               # Unified non-media layout rules, cohesive project root detector, cross-cloud path sanitizer,
                                 # .cloudhop/layout.json manifest parse/render/auto-detection
      comparator.py              # Cross-repo & internal duplicate detector (Union-Find over hashes + size/name/timestamp fallback),
                                 # sidecar-following action builder, collision disambiguation, MigrationPlan builder
      session.py                 # SQLite resumable session store (denormalized header, read-only list_sessions(), reset_failed_actions())
      transfer.py                # Async TransferEngine driving RcloneRepo copy + checksum verification + pause/cancel/retry_failed
      cleanup.py                 # Verified-only folder cleanup tree builder (granular + top-level) & trash-first executor
      reports.py                 # Markdown & JSON report generators (summary, duplicate review, plan)
      demo.py                    # Local Demo Sandbox generator (OneDrive_Demo & GoogleDrive_Demo, works via rclone local backend!)
    tui/
      __init__.py
      app.py                     # CloudHopApp (6-step Textual wizard)
      styles.tcss                # Clean CSS (/* CSS comments only! */)
      widgets.py                 # 6-step StepBar widget
      screens/
        connect.py               # Step 1: rclone status, configured remotes picker, "+ Connect New Cloud" (rclone config),
                                 # Swap (S), Demo Sandbox (D), Recent Sessions panel
        scan.py                  # Step 2: Concurrent dual-repo scan, layout.json auto-detect, side-by-side summary
        plan.py                  # Step 3: 4-tab preview (Media Structure + side-by-side Trees, Duplicates, Unified Layout,
                                 # Transfer Manifest), live filter, target root/date overrides, duplicate policy toggle
        transfer.py              # Step 4: Live rclone rcd transfer dashboard (bytes/sec, ETA, Pause/Resume, Cancel, Retry Failed)
        duplicates.py            # Step 5: Post-migration Duplicate Review (scope filters, exact paths in both clouds, Markdown export)
        cleanup.py               # Step 6: Optional Source Cleanup (Top-Level vs Subfolder toggle, Trash default, separate Confirm button)
    cli.py                       # Typer CLI: `cloudhop` (TUI), `cloudhop demo`, `cloudhop remotes`, `cloudhop compare`,
                                 # `cloudhop migrate`, `cloudhop sessions`, `cloudhop resume <plan_id> [--retry-failed]`
  tests/
    test_rclone_backend.py       # Mocked rclone rcd HTTP + real local rclone integration tests (skipped cleanly if rclone absent)
    test_media_and_organizer.py  # Media profiling, Takeout JSON, sidecar pairing, unified rules, project preservation, sanitization
    test_comparator_and_engine.py# Duplicate clusters, cross-hash matching, resumable SQLite sessions, retry_failed, verified cleanup safety
    test_tui_wizard.py           # Full 6-step headless Textual Pilot tests (connect -> scan -> plan -> transfer -> dups -> cleanup)
```

---

## 5. UX Flow — 6-Step Terminal Wizard (`cloudhop`)

1. **Step 1 — Connect (`ConnectScreen`)**
   - Auto-detects `rclone` and lists all existing remotes (`rclone listremotes --long`) in Source & Destination dropdowns.
   - One-click **Swap (`S`)**, **+ Connect OneDrive / Google Drive / Other Cloud** (suspends TUI to run `rclone config create`), and **Load Demo Sandbox (`D`)**.
   - Displays free space / quota (`rclone about`) and a **Recent / Resumable Sessions** list with one-click **Resume**.
2. **Step 2 — Scan & Compare (`ScanScreen`)**
   - Scans Source and Destination concurrently via `rclone lsjson --recursive --hash --metadata` and auto-detects `.cloudhop/layout.json`.
   - Shows live file counts and a side-by-side comparison card (total files/GB, detected media roots & date patterns, disorganized media count, duplicate clusters, project folders detected).
3. **Step 3 — Plan & Organize (`PlanScreen`)**
   - Live controls: **Unified Non-Media Layout** switch, **Organize Loose Media by Date** switch, **Duplicate Policy** select, **Target Media Root & Date Pattern** overrides, and live **Search/Filter** box.
   - Four tabs:
     1. **Media & Structure**: Side-by-side visual `Tree` widgets (Source vs. Target) + folder role table.
     2. **Duplicate Locations**: Every cross-repo & internal duplicate cluster, match basis, extra bytes, primary vs. duplicate paths.
     3. **Unified Non-Media Layout**: Portable folder taxonomy, protected project roots, filename compatibility fixes, Before → After table.
     4. **Transfer Manifest**: Full searchable list of planned file actions.
4. **Step 4 — Transfer & Verify (`TransferScreen`)**
   - Streams cloud-to-cloud via `rclone rcd` (**0 GB local disk space**), showing live byte throughput, ETA, verified count, skipped exact duplicates, flagged duplicates, and failed count.
   - Supports **Pause/Resume (`P`)**, **Cancel (Resumable)**, and **Retry Failed** (only re-runs failed items; verified items are never re-transferred).
5. **Step 5 — Review Duplicates (`DuplicateReviewScreen`)**
   - Filterable (`All`, `Cross-Repo`, `Source Internal`, `Unreviewed`) list of every flagged duplicate cluster with a detail pane showing all stored paths & folder roles across both clouds, mark-as-reviewed persistence, and **Export Duplicate Review Report (.md)**.
6. **Step 6 — Optional Source Cleanup (`CleanupScreen`)**
   - **Folder selector** with **Group by Top-Level Folder** vs. **Granular Subfolders** toggle.
   - Displays verified count, exact-dup verified count, and **⚠ unverified PROTECTED** badges per folder.
   - Defaults to **Move to Trash / Recycle Bin** and requires clicking **Clean Selected Folders** → separate **Confirm Cleanup** button.
   - Ends with saved Markdown/JSON summary & duplicate review reports.

---

## 6. Hard-Won Gotchas & Lessons Learned (Do Not Repeat These!)

Every item below was actually hit and debugged during v0.1–v0.2—save hours by following these rules from line 1:

1. **Windows ARM64 / Pure-Python Dependencies**: Avoid C-extension packages that lack Windows ARM64 wheels. Stick to pure-Python / wheel-ready packages: `textual`, `rich`, `typer`, `httpx`, `pydantic`, `pyyaml`, `pytest`, `pytest-asyncio`.
2. **Textual `DOMNode._nodes` Collision**: **NEVER** name an instance attribute `self._nodes` on any Textual `Screen` or `Widget` (it overwrites Textual's internal `NodeList` and crashes with `AttributeError: 'list' object has no attribute '_append'`). Use descriptive names like `self._folder_nodes`.
3. **Textual `@work(exclusive=True)` Groups**: Always pass an explicit `group="..."` name to every `@work(exclusive=True)` decorator on a screen (e.g., `group="status"`, `group="auth"`). Without `group=`, Textual puts all exclusive workers on the screen in the same default group and silently cancels one when another triggers!
4. **Textual Two-Step Destructive Confirmation**: Never reuse the same `Button` for both arming and confirming a destructive action (Textual's `active_effect_duration` can swallow rapid double-clicks, and users can accidentally double-click delete). Always use a dedicated disabled `#btn-confirm-clean` button that enables only after clicking `#btn-clean` and disarms if selection changes.
5. **Textual `.tcss` Comments**: Always use `/* ... */` CSS comments in `.tcss` files, never Python docstrings.
6. **Windows SQLite Connection Cleanup**: `with sqlite3.connect(...) as conn:` only commits/rolls back—it does **not** close the connection! On Windows, unclosed handles cause `PermissionError: [WinError 32]` during cleanup/tests. Always wrap SQLite connections in a `@contextmanager` with `threading.Lock()`, `timeout=30.0`, and `finally: conn.close()`.
7. **Windows Concurrent `Path.resolve()` Race**: When validating local paths concurrently with `mkdir(parents=True, exist_ok=True)`, validate segments (reject `..` and `:`) and use `os.path.normpath` rather than racing `Path.resolve()` against directory creation.
8. **Google Takeout & Sidecar Edge Cases**:
   - Support all Takeout JSON patterns: `IMG_1234.jpg.json`, `IMG_1234.jpg.supplemental-metadata.json`, and Takeout's `IMG_1234.jpg(1).json` → `IMG_1234(1).jpg`.
   - Real EXIF `DateTimeOriginal` takes precedence over Takeout JSON, which takes precedence over filename-guessed dates.
   - When a parent photo is skipped as an exact target duplicate, its sidecar is also skipped—do **not** mark the uncopied sidecar as verified so source cleanup protects it from accidental deletion!
9. **Google Drive Quirks**:
   - Google Drive permits multiple files with the exact same name in the same folder and `/` inside filenames. Never key source items solely by path—always key by unique `item_id` (or `ID` from `rclone lsjson`) and disambiguate target paths cleanly (`(2)`, `(3)`).
   - Native Google Docs/Sheets/Slides have size `0` or `-1` in `lsjson` and change size when exported (`--drive-export-formats`), so skip source-size equality checks for exported Workspace docs.
10. **Non-Media Catch-All Safety**: Always merge user `rules.yaml` over `DEFAULT_UNIFIED_RULES` so `FileCategory.OTHER` always has a valid fallback folder and never raises `KeyError`.

---

## 7. Suggested Multi-Agent Build Plan (From Scratch)

When kicking off the clean `rclone`-first rebuild with an orchestrator + 2 parallel agents (**Claude Opus Medium** + **Gemini 4 Hydrogen Medium**) in isolated git worktrees:

### Phase 1 — Foundation & `rclone` Engine (Sequential or Track 1A + 1B)
- **Track 1A (Claude Opus Medium — `rclone` Layer & Core Engine)**:
  - `pyproject.toml`, `models.py`, `config.py` (`rules.yaml`, `config.yaml`)
  - `rclone/runner.py`, `rclone/daemon.py` (`rclone rcd`), `rclone/backend.py`, `rclone/conventions.py`
  - `core/media.py`, `core/organizer.py`, `core/comparator.py`, `core/session.py`, `core/transfer.py`, `core/cleanup.py`, `core/reports.py`, `core/demo.py`
  - `tests/test_rclone_backend.py`, `tests/test_core_engine.py`
- **Track 1B (Gemini 4 Hydrogen Medium — 6-Step TUI & CLI)**:
  - Once `models.py` + `RcloneRepo` interface contract is finalized (or using the exact interfaces in Section 3–4):
  - `tui/app.py`, `tui/styles.tcss`, `tui/widgets.py`
  - `tui/screens/connect.py`, `scan.py`, `plan.py`, `transfer.py`, `duplicates.py`, `cleanup.py`
  - `cli.py` (`cloudhop`, `demo`, `remotes`, `compare`, `migrate`, `sessions`, `resume`)
  - `tests/test_tui_wizard.py` (headless Textual Pilot tests against a mock/local `RcloneRepo`)

### Phase 2 — Orchestrator Review, Integration & Verification
1. Review both worktrees against the gotchas in Section 6.
2. Integrate onto `main` and wire `RcloneDaemon` lifecycle into `CloudHopApp` and `cli.py`.
3. Run full `pytest -v` (unit + mocked `rclone rcd` + real local `rclone` integration + 6-step Textual Pilot) and smoke-test `cloudhop demo` + `cloudhop remotes`.
4. Test live **OneDrive → Google Drive** dry-run `compare` on a small subfolder (`onedrive:/Pictures` → `gdrive:/CloudHop_Test`) before running a full-drive migration.

---

## 8. Reference: Reusable Logic in Current Prototype (`main` @ `d233071`)

Even when building from scratch, the domain algorithms already written and verified (71/71 tests passing) in `C:\Users\Maste\CloudHop` can serve as clean behavioral references (pure logic with zero direct-OAuth coupling):
- Media profiling, Takeout JSON parsing & sidecar pairing: `src/cloudhop/core/media.py`
- Unified non-media rules, project detection, path sanitization & `.cloudhop/layout.json`: `src/cloudhop/core/organizer.py`
- Union-Find duplicate clustering & sidecar-following plan builder: `src/cloudhop/core/comparator.py`
- Resumable SQLite session store with read-only `list_sessions()` & `reset_failed_actions()`: `src/cloudhop/core/session.py`
- Verified-only folder cleanup safety gate: `src/cloudhop/core/cleanup.py`
- Markdown/JSON report templates: `src/cloudhop/core/reports.py`
