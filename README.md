# CloudHop

Move everything between clouds **safely**: OneDrive ⇄ Google Drive today, and any of the 50+ clouds
[rclone](https://rclone.org) supports. CloudHop runs in your terminal and adds what plain copying doesn't:

- **Structure-aware media transfer.** Photos and videos go into the destination's own layout
  (e.g. OneDrive `Pictures/Camera Roll/2024/05` → Google Drive `Google Photos/2024/05`). Albums stay albums,
  and loose photos in `Desktop/`, `Downloads/` and similar folders are sorted by capture date.
- **Duplicates are flagged, never lost.** Duplicates within and across clouds are found by SHA-256, MD5 or
  QuickXor hash. When two clouds share no hash type, CloudHop falls back to size + name/date matching.
  Every duplicate cluster is listed with its exact paths for you to review.
- **One shared layout for other files.** `01_Documents`, `02_Work_and_Projects` (projects are never split up),
  `03_Audio_and_Music`, `04_Archives_and_Backups`, `05_Apps_and_Installers`, `06_Inbox_Unsorted`.
- **Copy → verify checksums → review → optional cleanup.** Every copied file is checksum-verified.
  Interrupted runs resume where they stopped. Source cleanup only ever removes verified files.
- **No local disk staging.** rclone streams data from cloud to cloud through memory.

---

## 1. Install rclone (one time, you do this yourself)

CloudHop uses rclone for every cloud connection and transfer. It does not install rclone for you.

| OS | Command |
|---|---|
| **Windows** (PowerShell) | `winget install Rclone.Rclone` |
| **macOS** | `brew install rclone` |
| **Linux** | `curl https://rclone.org/install.sh \| sudo bash` |

Or download the binary from <https://rclone.org/downloads/>.

Open a **new** terminal, then check it:

```powershell
rclone version
```

CloudHop looks for rclone in this order:
1. the `CLOUDHOP_RCLONE` environment variable,
2. `rclone_path:` in `~/.cloudhop/config.yaml`,
3. your `PATH`,
4. `~/.cloudhop/bin/rclone(.exe)`,
5. the winget shim folder `%LOCALAPPDATA%\Microsoft\WinGet\Links` (found even when that folder isn't on `PATH`).

Run `cloudhop doctor` at any time to see what it found.

## 2. Install CloudHop

Python 3.11+ is required. All dependencies are pure Python, so this works on Windows ARM64 too.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

## 3. Connect your clouds (about 30 seconds each, no developer accounts)

rclone ships its own verified sign-in apps, so you **don't** need the Azure Portal or Google Cloud Console.

**From the CloudHop wizard (recommended):** in Step 1, pick a type under **+ Connect New Cloud**
(OneDrive, Google Drive, Dropbox, …), type a short name such as `onedrive` or `gdrive`, and press **Connect**.
CloudHop steps aside while rclone opens your browser. Click **Sign in / Allow**, answer rclone's few
questions in the terminal, and you're returned to the wizard with the new cloud listed.

**Or with rclone directly:**

```powershell
rclone config create onedrive onedrive     # Microsoft OneDrive (browser sign-in)
rclone config create gdrive drive scope=drive  # Google Drive (browser sign-in)
rclone config                              # any other cloud, interactive menu
cloudhop remotes                           # list what CloudHop can see
```

> Tip: for a first real run, try a small folder, e.g. Source `onedrive:` + path `Pictures/Trips`,
> Destination `gdrive:` + path `CloudHop_Test`. Use `cloudhop compare` (a dry run) before moving a whole drive.

### Troubleshooting: OneDrive `Failed to query root for drive "b!…" … ObjectHandle is Invalid`

Your sign-in worked, but rclone gave up while picking which OneDrive "drive" to use. Some personal Microsoft
accounts list an extra hidden drive (its ID starts with `b!`) that can't be opened. The remote is saved
without a `drive_id`, so every command fails with `unable to get drive_id and drive_type`.
`cloudhop doctor` and Step 1 of the wizard flag this.

Fix it in a minute:

1. Find your real drive ID. OneDrive no longer shows `cid=` in the address bar, so ask Microsoft Graph:
   open [Graph Explorer](https://developer.microsoft.com/graph/graph-explorer), sign in, and run
   `GET https://graph.microsoft.com/v1.0/me/drive`. Copy the `"id"` value (16 hex characters,
   e.g. `aa69c7b55b06c4a7`) and the `"driveType"` value (`personal`).
   `GET /me/drives` lists the hidden `b!…` drives too, such as `ODCMetadataArchive`; ignore those.
2. Save it to the remote:
   `rclone config update onedrive drive_id <id> drive_type personal`
3. Check it with `rclone about onedrive:` (or `cloudhop doctor`).

If `rclone about` shows *Used* above *Total* with *Free: off*, OneDrive considers the account over its storage
limit. Moving files **out** (OneDrive → elsewhere) normally still works, but uploads **into** that OneDrive will be refused.

## 4. Try it with no cloud at all: the Demo Sandbox

```powershell
cloudhop demo
```

This creates local `OneDrive_Demo` and `GoogleDrive_Demo` folders under `~/.cloudhop/demo_sandbox` and opens
the wizard with them selected. They include a Camera Roll, Google Photos folders, a Takeout export with JSON
sidecars, an album, scattered duplicates, a code project and awkward file names. rclone handles local folders
natively, so no sign-in is needed. Without rclone installed, the demo still works through a built-in
pure-Python fallback.

---

## The 6-step wizard (`cloudhop`)

| Step | What happens | Keys |
|---|---|---|
| **1 Connect** | Shows rclone status and your configured clouds. You pick a Source and a Destination (a cloud plus an optional path, or a local folder) and see free space (`rclone about`). Also here: connect a new cloud, load the demo, or resume a recent session. | `S` swap, `D` demo, `N` next |
| **2 Scan & Compare** | Lists both sides at once with `rclone lsjson --hash`, so no file is downloaded. Reads Takeout JSON capture dates and `.cloudhop/layout.json`. Shows a side-by-side summary: files, sizes, media roots, date patterns, folder roles, duplicates, projects and free space. | `N` next |
| **3 Plan & Organize** | Live options: unified layout on/off, loose media by date, duplicate policy, and target media root/date pattern overrides (press Enter to apply). Four tabs: Media & Structure (source and destination trees), Duplicate Locations, Unified Non-Media Layout, Transfer Manifest. Use `/` to filter. | `T` start |
| **4 Transfer & Verify** | Streams files cloud to cloud through a private `rclone rcd`. Shows live throughput, ETA, and verified/skipped/failed counts. | `P` pause/resume, Cancel (resumable), Retry Failed |
| **5 Review Duplicates** | Every duplicate cluster, filterable (All / Cross-Repo / Source Internal / Target Internal / Unreviewed), with all paths in both clouds. You can mark clusters reviewed and export a Markdown report. | `R` reviewed, `E` export |
| **6 Optional Cleanup** | Pick source folders, by top level or individual subfolders. Each folder shows its verified count and a **⚠ unverified PROTECTED** badge. **Clean Selected Folders** arms the cleanup; a *separate* **Confirm** button then runs it. Files go to Trash / Recycle Bin by default. **Finish** saves the reports. | `G` toggle granular |

### Safety rules CloudHop always follows

- **A source file is deleted only after its destination copy is checksum-verified**, or after it was verified
  as an exact duplicate already on the destination. Failed, pending and skipped-without-copy files
  (including the sidecars of skipped photos) are protected, even inside a selected folder. Before deleting
  anything, CloudHop re-reads every file's status from the session database.
- **Cleanup moves files to Trash / Recycle Bin by default**: Google Drive uses Trash, OneDrive uses the Recycle Bin,
  and local folders use `.cloudhop/trash/` inside the source. Permanent deletion is a separate opt-in.
- **Existing files at the destination are never overwritten.** If a name collides, the incoming file is
  renamed `name (2).ext`. If a different file shows up at a planned path after planning, that file fails
  instead of being overwritten.
- **When the two clouds share no hash type** (personal OneDrive `quickxor` vs Google Drive `md5`),
  CloudHop streams the source through `rclone hashsum --download` to compute the destination's own hash
  type, so every verified file is backed by a hash match.
- **Exported Google Docs/Sheets/Slides** (saved as `.docx`/`.xlsx`/`.pptx`) are copied but always protected
  from cleanup, because the export isn't byte-identical to the original.

### How media is placed

| Source folder role | Example | Destination |
|---|---|---|
| `app_managed` | `Pictures/Camera Roll/2024/05`, `Takeout/Google Photos/Photos from 2019` | `<media root>/<date pattern>/` (e.g. `Google Photos/2024/05/`) |
| `curated_album` | `Pictures/Trips/Kyoto 2025` | `<media root>/Albums/Trips/Kyoto 2025/` |
| `disorganized` | `/`, `Desktop/`, `Downloads/`, `New folder/`, `WhatsApp/` | by capture date, or `<media root>/Unsorted/<original path>` |

The media root and date pattern come from (first match wins): your override, the destination's
`.cloudhop/layout.json`, the destination's existing folders, and finally that provider's convention.
Capture dates come from (first match wins): EXIF metadata, Takeout JSON, the file name, the folder name,
and finally the file's modification time.
Sidecars (`.aae`, `.xmp`, Takeout `.json`, including `IMG_1.jpg(1).json` → `IMG_1(1).jpg`) always go to the
same folder as their photo and are renamed along with it.

### Customizing the unified layout: `~/.cloudhop/rules.yaml`

```yaml
folders:
  document: 01_Documents
  audio: Music            # rename a top-level folder
  other: 06_Inbox_Unsorted
extensions:
  .sketch: document       # classify extra extensions
```

Your rules are merged over the defaults, so unknown files always have a folder to go to. After a transfer,
CloudHop writes `.cloudhop/layout.json` to the destination. The next hop reads it and keeps the same layout.

### `~/.cloudhop/config.yaml` (optional)

```yaml
rclone_path: C:\Tools\rclone.exe   # if rclone lives somewhere unusual
concurrency: 4                     # parallel transfers
use_daemon: true                   # rclone rcd (fast). false = one rclone process per call
takeout_json_reads: 2000           # max Takeout sidecars read for capture dates
```

---

## CLI

```powershell
cloudhop                         # interactive wizard
cloudhop demo [--no-tui]         # demo sandbox
cloudhop doctor                  # is rclone installed? which clouds are configured?
cloudhop remotes                 # list rclone remotes
cloudhop compare -s onedrive:Pictures -t gdrive:CloudHop_Test     # dry run + Markdown/JSON reports
cloudhop migrate -s onedrive: -t gdrive: [--policy transfer_all] [--no-unified] [--no-by-date]
                 [--media-root "Google Photos"] [--date-pattern "{YYYY}/{MM}"]
                 [--cleanup-folder Pictures] [--permanent] [-y]
cloudhop sessions                # saved / resumable sessions
cloudhop resume <plan_id> [--retry-failed] [--tui]
cloudhop cleanup <plan_id> [--folder Pictures ...] [--permanent] [-y]
```

Sessions are stored in `~/.cloudhop/sessions/<plan_id>.db` and reports in `~/.cloudhop/reports/`.
Set `CLOUDHOP_HOME` to keep them somewhere else.

## Development

```powershell
pytest -v
```

The tests cover:
- mocked rclone subprocess and `rclone rcd` HTTP calls, plus real local-folder rclone integration (skipped when rclone isn't installed);
- media profiling, Takeout and sidecar handling, unified rules and filename sanitization;
- duplicate clustering, resumable sessions, `retry_failed`, and cleanup safety;
- a headless Textual Pilot run through all 6 steps.

Layout: `src/cloudhop/rclone/` (runner, daemon, backend, conventions), `src/cloudhop/core/` (media,
organizer, comparator, session, transfer, cleanup, reports, demo, pipeline), `src/cloudhop/tui/` (app and screens),
`src/cloudhop/cli.py`.

### Build a standalone `cloudhop.exe` (Windows)

```powershell
pip install -e ".[build]"
.\packaging\build.ps1
```

This writes a single `dist\cloudhop.exe` (about 19 MB) that runs without Python installed.
rclone is still needed on the target machine. The exe is built for the CPU of the Python that
built it, so ARM64 Python produces an ARM64-only exe.

The script signs the exe when the maintainer's local `signing\` folder is present. That folder is
git-ignored and never pushed. Everyone else should use `-NoSign`.

### Releasing

The version lives in one place: `__version__` in `src/cloudhop/__init__.py`.

1. Set `__version__`, commit, then tag and push:
   ```powershell
   git tag v1.0.0
   git push origin main v1.0.0
   ```
2. The **Release** workflow (`.github/workflows/release.yml`) runs the tests, builds unsigned
   `cloudhop-<version>-windows-x64.exe` and `-windows-arm64.exe`, and creates a **draft** release.
   It fails if the tag doesn't match `__version__`.
3. Download both exes from the draft into one folder and sign them locally:
   ```powershell
   .\signing\sign-release.ps1 $HOME\Downloads\cloudhop-1.0.0
   ```
   This signs each exe, then writes `SHA256SUMS.txt` and copies the public certificate into the folder.
4. On the draft release page, delete the two unsigned exes and upload the signed exes,
   `SHA256SUMS.txt` and `CloudHop-CodeSigning.cer`. Then click **Publish release**.

No signing key, certificate or password is stored on GitHub.

### Trusting the signed exe on another Windows machine

The exes are signed with a self-signed certificate. Download `CloudHop-CodeSigning.cer` from the
release, then in **PowerShell as Administrator**:

```powershell
Import-Certificate -FilePath .\CloudHop-CodeSigning.cer -CertStoreLocation Cert:\LocalMachine\Root
Import-Certificate -FilePath .\CloudHop-CodeSigning.cer -CertStoreLocation Cert:\LocalMachine\TrustedPublisher
```

`Get-AuthenticodeSignature .\cloudhop-1.0.0-windows-x64.exe` should then report `Status : Valid`.
Only install the certificate on machines you control. SmartScreen may still warn on downloads.
