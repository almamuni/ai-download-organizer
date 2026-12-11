---
name: ai-download-organizer
description: Complete architecture, build guide, and operational skill for AI Download Organizer (v2.9.0) — a standalone Windows desktop software that uses Gemini AI to automatically categorize, organize, search, and clean files in real time.
---

# AI Download Organizer (v2.9.0) — Project Skill & Architecture Guide

## 1. Overview
**AI Download Organizer** is a standalone, installable Windows 10/11 desktop application (`AI-Download-Organizer-Setup-v2.9.0.exe`) that requires **no Python** and **no Admin privileges** on the target PC. It monitors one or more folders in real time, analyzes newly downloaded or misplaced files using **Gemini AI (`gemini-3.5-flash-lite`)**, and automatically organizes them into clean, flat category or project folders.

---

## 2. Tech Stack & How It Was Built
- **Core Runtime:** Python 3.15 (bundled inside a standalone `.exe` via **PyInstaller 6.22.3**).
- **AI Engine:** `google-genai` (official modern Google GenAI SDK) using `gemini-3.5-flash-lite` with structured JSON output (`response_mime_type="application/json"`).
- **Image Speed Optimization:** `Pillow` resizes images in memory to max `512px` JPEG (~20–30 KB) before uploading to Gemini, achieving 5x–10x faster classification while leaving original files untouched.
- **File System Monitoring:** `watchdog` (`Observer` with `recursive=True`) listening to `on_created`, `on_moved`, and `on_modified`, paired with a 10-second periodic safety sweep.
- **Local Database:** `sqlite3` (`%APPDATA%\AI Download Organizer\organizer.db`) storing move history, SHA-256 hashes (duplicate detection), AI tags/reasons (semantic search), and 1-click Undo state.
- **Modern Desktop UI:** Built-in Python `ThreadingHTTPServer` on `127.0.0.1:<ephemeral_port>` serving a responsive Dark Glassmorphism HTML5/CSS3/JS dashboard (`ui/dashboard.html`), launched in a **chromeless native Windows app window** via Microsoft Edge/Chrome `--app` mode (`1180×760`) with a custom `/favicon.ico`.
- **System Tray & Windows Integration:** `pystray` for persistent System Tray icon + native Windows Toast notifications; Win32 `ctypes` (`CreateMutexW`, `EnumWindows`, `PostMessageW`, `SHFileOperationW`) for single-instance lock, single-window focus, auto-closing dashboard on Tray Quit, and safe Recycle Bin deletion.
- **Dual-Stage Versioned Installer:** `build_software.py` compiles `app_gui.py` → `build/payload-v<ver>/AIDownloadOrganizer.exe`, then embeds that binary inside `installer.py` → `dist/AI-Download-Organizer-Setup-v<ver>.exe` without ever overwriting older releases.

---

## 3. Project File Map
| File | Role |
|---|---|
| `organizer.py` | Core AI classification engine, 8 file buckets, strict rule enforcement, 512px image resize, SHA-256 duplicate guard, Free-Tier rate-limit handler, True Pause/Resume, Recycle Bin & Cold Archive helpers. |
| `organizer_db.py` | Thread-safe SQLite manager (`history` table) powering AI Semantic Search, Duplicate hash lookup (excluding self-matches), Undo Last / Restore All, Clear History, and Dashboard statistics. |
| `app_config.py` | App version (`APP_VERSION`), `%APPDATA%` / `%LOCALAPPDATA%` paths, `config.json` load/save, programmatic `.ico` icon generator, and Windows Startup shortcut helpers. |
| `app_gui.py` | `MultiFolderController` (parallel worker pool, Master Folder batch runner, live telemetry/ETA, True Pause/Resume) + `ModernOrganizerApp` (local HTTP JSON API, Edge `--app` window manager, System Tray, notifications). |
| `ui/dashboard.html` | Single-file responsive Dark Glassmorphism UI with 8 sidebar panels: `Dashboard`, `Folder Organizer`, `Search & History`, `Duplicates & Empty`, `Rules & Destinations`, `Cleanup & Archive`, `Settings`, and `API Key`. |
| `installer.py` | Standalone 4-step Windows Setup Wizard (`tkinter`): mandatory live-verified Gemini API Key gate → custom folder & options → lock-safe payload extraction + shortcuts + Windows Uninstall registry registration → launch. |
| `build_software.py` | Automated versioned PyInstaller build pipeline producing `dist/AI-Download-Organizer-Setup-v<APP_VERSION>.exe`. |

---

## 4. How Core Systems Work (v2.9.0)

### A. 8 Supported File Buckets (Per-Bucket Toggleable)
1. **Images** (`.jpg`, `.jpeg`, `.png`, `.webp`, `.gif`, `.bmp`, `.tiff`, `.avif`, `.heic`, `.svg`, `.ico`) — visual analysis via 512px JPEG thumbnail.
2. **Videos** (`.mp4`, `.mkv`, `.mov`, `.avi`, `.webm`, `.wmv`, `.flv`, `.m4v`, `.3gp`) — inline bytes (≤15 MB), Gemini Files API (≤100 MB), or filename fallback.
3. **Audio** (`.mp3`, `.wav`, `.m4a`, `.flac`, `.ogg`, `.aac`, `.opus`, `.wma`) — native Gemini audio understanding.
4. **Documents** (`.pdf`, `.doc`, `.docx`, `.xls`, `.xlsx`, `.ppt`, `.pptx`, `.txt`, `.csv`, `.md`, `.rtf`, `.epub`, `.json`, `.xml`) — native PDF & text preview analysis.
5. **Archives** (`.zip`, `.rar`, `.7z`, `.tar`, `.gz`, `.bz2`, `.xz`, `.iso`) — fast filename classification.
6. **Software** (`.exe`, `.msi`, `.apk`, `.msix`, `.dmg`, `.deb`, `.bat`, `.ps1`, `.sh`) — fast filename classification.
7. **Design** (`.psd`, `.psb`, `.ai`, `.eps`, `.fig`, `.xd`, `.blend`, `.sketch`, `.aep`, `.prproj`, `.xcf`) — fast filename classification.
8. **Code** (`.py`, `.js`, `.ts`, `.tsx`, `.jsx`, `.html`, `.css`, `.sql`, `.java`, `.cpp`, `.go`, `.rs`, `.php`, `.yaml`) — text preview classification.

### B. Flat Folder Structure & Strict Rule Enforcement
- Every organized file lives strictly 1 level deep inside its own type bucket:
  - `<TargetRoot>/<Bucket>/<CategoryOrProject>/<filename>` (e.g., `Images/Logos/logo.png`, `Videos/Brand Intro/intro.mp4`).
- **No Cross-Type Mixing:** Images never enter `Videos/`, videos never enter `Audio/`, etc. Any misplaced file or third-party created folder inside a watched folder is caught as `[RULE BREAK]` and moved cleanly to its proper bucket & category; empty rule-break subfolders are removed automatically.
- **No `Unsorted` / `Uncategorized`:** Both `sanitize_folder_name()` and Gemini's prompt forbid creating `Unsorted` or `Uncategorized`. Any pre-existing `Unsorted` folder is treated as unorganized so it gets cleaned up automatically.

### C. Master Folder Organizer (`Choose Folder & Organize`)
- **In-Place Isolation:** Whichever folder the user picks (e.g., `D:\MyPhotos`, `F:\Old_Downloads`) becomes its own **Master Folder** (`watch_dir = output_dir = selected_folder`). Files never cross drives or move into `C:\Downloads`.
- **Smart Skip:** Files already cleanly organized inside `<Bucket>/<RealCategory>/` are skipped automatically to save time & API quota, while files in `Unsorted/` or loose/unorganized folders are processed.
- **Fresh Categories Mode (`fresh_categories=True`):** Ignores old messy subfolder names on disk; only reuses clean categories created by AI during the current Master Folder session.
- **Live Telemetry & 1-Second Countdown:** Displays scanned folders, `completed / total (%)`, active parallel transfers, animated progress bar, and a live 1-second ETA countdown.
- **Auto Empty-Folder Cleanup:** Once all files in the Master Folder batch finish, all empty subfolders are removed bottom-up.

### D. True Pause & Resume + Done/Error Notifications
- `Pause Organizer` sets `pause_event` without terminating workers or clearing queues — all in-flight Master Folder and Watched Folder batches freeze cleanly and resume from the exact remaining file when `Resume Organizer` is clicked.
- Action buttons (`Choose Folder & Organize`, `Scan Watched`, `Quick Scan`) pulse **red** while actively running and return to normal on completion.
- Completing a batch or scan emits a Windows Desktop Toast + in-app notification (`✔ Done` or `✖ Error`). Single automatic downloads notify; batch/manual scans stay quiet until finished.

### E. Smart Free-Tier Rate-Limit Handler
- Parses Google's exact `retryDelay` from `429 RESOURCE_EXHAUSTED` responses and applies a shared cooldown gate (`_rate_limit_until`) across all parallel workers (up to 6 retries, interruptible by Pause/Stop), ensuring 100% AI classification on Free Tier (~15 RPM).

### F. Safety, Search & Cleanup Tools
- **Duplicate Guard:** SHA-256 hash check (never matching a file against itself) safely moves duplicate copies to `Duplicates/<Bucket>/` — never deletes originals.
- **Duplicates & Empty Panel:** Inspect default or any browsed `Duplicates` folder, recycle individual or all duplicates to Windows Recycle Bin, and scan/remove empty child folders inside any Mother Folder.
- **Private Vault:** Automatically routes NID, passport, bank, and tax files to `Private/Sensitive/`.
- **Search & History:** Full-text search across filenames, categories, AI reasons, and tags; supports Open, Show in Explorer, Undo Last, Restore All, and Clear History.
- **Rules & Destinations:** Optional separate Output Destination drive, Natural Language Custom Rules (English/Bengali), and interactive Ignore & Exclusion Chips (`.iso`, `.torrent` defaults; click to edit, `×` to remove, `+` to add).

---

## 5. How to Modify & Build a New Version
1. Edit the relevant Python/HTML files in `C:\Users\Mamun\.gemini\antigravity\scratch\ai-download-organizer\`.
2. Bump `APP_VERSION` in `app_config.py` (e.g., `"2.9.0"` → `"2.9.1"` or `"3.0.0"`).
3. Run the versioned build script:
   ```powershell
   .\.venv\Scripts\python.exe build_software.py
   ```
4. The new standalone installer is generated at `dist\AI-Download-Organizer-Setup-v<APP_VERSION>.exe` while all previous version installers in `dist\` remain untouched.
