# CloudHop

Move all files between cloud storage providers with structure-aware media comparison, duplicate flagging, unified non-media organization, checksum verification, and folder-level source cleanup — right in your terminal.

Currently supports **Microsoft OneDrive** (Graph API v1.0), **Google Drive** (Drive API v3), and **Local Folders / Sync Mirrors**, built on a pluggable `CloudProvider` registry so future clouds (Dropbox, iCloud, S3, Box, etc.) drop right in.

---

## Key Features

1. **Media Structure Comparison & Respectful Transfers**
   - Profiles both repositories to distinguish **app-managed media** (e.g., OneDrive `Pictures/Camera Roll/YYYY/MM` vs. Google Drive `Google Photos/YYYY/MM` or Takeout `Photos from YYYY`), **curated albums**, and **disorganized loose media**.
   - Transfers incoming media so it respects the **destination repository's detected folder structure**.
   - Detects both **cross-repo** and **internal** duplicates (using SHA-256, MD5, Microsoft QuickXorHash, plus cross-hash size + name/timestamp matching).
   - **Duplicates are allowed and never silently lost**: every duplicate cluster is flagged with exact folder locations across both clouds for post-migration review and Markdown/JSON report export.

2. **Unified Non-Media File & Folder Layout**
   - Proposes a portable, cloud-agnostic top-level structure so both clouds share an identical layout for effortless future hops:
     - `01_Documents/` (grouped by year or preserved topic subfolder)
     - `02_Work_and_Projects/` (detects cohesive project folders via `.git`, `pyproject.toml`, `package.json`, etc. and keeps them intact)
     - `03_Audio_and_Music/`
     - `04_Archives_and_Backups/`
     - `05_Apps_and_Installers/`
     - `06_Inbox_Unsorted/`
   - Sanitizes cross-cloud illegal characters (`: * ? " < > | # %`, trailing dots/spaces, reserved OS names) and writes `.cloudhop/layout.json` to the destination.

3. **6-Step Interactive TUI Migration Wizard**
   - **Step 1 — Connect**: Pick Source & Destination clouds (OneDrive <-> Google Drive, swap with `S`, or launch the built-in **Demo Sandbox** with `D`).
   - **Step 2 — Scan & Compare**: Concurrently scans both repos and summarizes media structures, duplicates, and organization suggestions.
   - **Step 3 — Plan & Organize**: Interactive tabbed preview of Media Structure Mapping, Duplicate Locations, Unified Non-Media Layout, and Full Transfer Manifest — with live toggles before a single byte moves.
   - **Step 4 — Transfer & Verify**: SQLite-backed resumable transfer engine with per-file checksum verification (`sha256` / `md5` / `quickxor`) and pause/resume.
   - **Step 5 — Review Duplicates**: Inspect every flagged duplicate cluster, mark clusters reviewed, and export a Duplicate Review Report.
   - **Step 6 — Optional Source Cleanup (Choose Folders)**: Select specific source folders to move to Trash / Recycle Bin. **Hard safety rule**: unverified or failed files are strictly protected and never deleted, even inside a selected folder.

---

## Quick Start

### Install (from this repository)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

### Try It Immediately with the Built-In Demo Sandbox

No OAuth keys needed to experience the full 6-step flow!

```powershell
cloudhop demo
```

This creates realistic simulated `OneDrive_Demo` and `GoogleDrive_Demo` folders (with Camera Roll, Google Photos, curated albums, disorganized media duplicates, a project folder, loose documents, and illegal cross-cloud characters) and launches the interactive TUI.

### Launch the Interactive TUI

```powershell
cloudhop
```

### Connect Live OneDrive & Google Drive Accounts

CloudHop uses direct OAuth2 PKCE flows (tokens stored locally in `~/.cloudhop/tokens.json`):

```powershell
# 1. Save your OAuth Client IDs (or set CLOUDHOP_ONEDRIVE_CLIENT_ID / CLOUDHOP_GDRIVE_CLIENT_ID env vars)
cloudhop auth setup onedrive
cloudhop auth setup gdrive

# 2. Sign in via browser
cloudhop auth login onedrive
cloudhop auth login gdrive

# 3. Verify connections & free space
cloudhop auth status
```

#### Creating OAuth App Credentials
- **Microsoft OneDrive**: In [Azure Portal -> App Registrations](https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade), create a Mobile/Desktop app with redirect URI `http://localhost:8765/callback` and delegated permissions `User.Read`, `Files.ReadWrite.All`, `offline_access`.
- **Google Drive**: In [Google Cloud Console -> Credentials](https://console.cloud.google.com/apis/credentials), enable the **Google Drive API**, create an OAuth Desktop Client with redirect URI `http://localhost:8766/callback`.

---

## CLI Subcommands

In addition to the interactive TUI (`cloudhop`), you can run scriptable CLI commands:

```powershell
# Compare two repositories and export Markdown + JSON reports
cloudhop compare --source onedrive --target gdrive

# Compare local folders or sync mirrors
cloudhop compare --source local-onedrive:C:\Users\You\OneDrive --target local-gdrive:C:\Users\You\GoogleDrive

# Run a checksum-verified migration from CLI (optionally clean verified source folders afterward)
cloudhop migrate --source onedrive --target gdrive --cleanup-folder "Downloads"
```

---

## Adding Future Cloud Providers

Implement `CloudProvider` in `src/cloudhop/providers/base.py` and register it in `src/cloudhop/providers/registry.py`. All media profiling, duplicate flagging, unified organization, resumable verification, TUI screens, and verified folder cleanup work automatically for every registered provider.

---

## Running Tests

```powershell
pytest -v
```
