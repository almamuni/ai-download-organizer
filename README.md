# AI Download Organizer

**Your downloads, categorized and organized by AI — in real time.**

AI Download Organizer is a standalone Windows 10/11 desktop app that monitors your folders, understands every new file with **Gemini AI**, and automatically files it into a clean, flat category folder. No Python required, no Admin privileges needed.

## Tutorial

New here? Start with the step-by-step guide (Bengali):

**[AI Download Organizer — Tutorial & Presentation (PDF)](AI-Download-Organizer-Tutorial.pdf)** — installation, dashboard, folder organizer, search, duplicates, rules, and pro tips.

## Features

- **Real-time monitoring** — New downloads are caught the moment they arrive, with a 10-second safety sweep so nothing slips through.
- **8 automatic file buckets** — Images, Videos, Audio, Documents, Archives, Software, Design, and Code, each toggleable.
- **Flat, strict structure** — Every file lives one level deep: `<Bucket>/<Category>/<filename>`. No cross-type mixing, and never an "Unsorted" folder.
- **Master Folder Organizer** — Pick any folder on any drive and it is cleaned in place, with smart skip for already-organized files, live progress, and an ETA countdown.
- **True Pause & Resume** — Freeze a running batch and continue from the exact file where it stopped.
- **Duplicate guard** — SHA-256 fingerprinting sets duplicate copies aside in `Duplicates/`; originals are never deleted.
- **Private Vault** — NID, passport, bank, and tax files are routed straight to `Private/Sensitive/`.
- **AI semantic search** — Find files by name, tag, or the AI's own reason for filing them. Forgot the filename? Search "butterfly", "invoice", "meme".
- **Undo everything** — Full move history with one-click Undo Last and Restore All.
- **Your rules, your words** — Custom AI rules in plain English or Bengali, plus ignore/exclusion chips.
- **Cleanup & archive** — Recycle old installers and archive long-unused files by year, always via the Recycle Bin.
- **System tray & notifications** — Runs quietly in the tray with native Windows toast notifications.

## Installation

1. Download **[AI-Download-Organizer-Setup-v2.9.0.exe](https://github.com/almamuni/ai-download-organizer/releases/download/v2.9.0/AI-Download-Organizer-Setup-v2.9.0.exe)** from the [latest release](https://github.com/almamuni/ai-download-organizer/releases/latest).
2. Run the installer — no Admin permission needed.
3. Paste your **Gemini API key** (free from Google AI Studio). It is verified live before setup continues.
4. Choose your watch folder (default: Downloads) and options, then click **Install Now**.
   - Tip: enable **Start automatically with Windows** so it is always ready in the system tray.

## How It Works

1. **Watch** — Folder monitoring catches new or misplaced files instantly.
2. **Analyze** — Gemini AI classifies the file; images are resized in memory first, so classification stays fast and originals stay untouched.
3. **Organize** — The file moves to its bucket and category folder automatically.
4. **Review** — Search history, undo a move, or restore everything, anytime.

On the free Gemini tier (~15 requests/minute), the app reads Google's exact retry delay and waits politely, so large folders still finish fully AI-classified.

## Requirements

- Windows 10 or Windows 11
- A free Gemini API key from Google AI Studio
- Internet connection for AI classification

## Developer Notes

Architecture, build pipeline, and operational details are documented in [SKILL.md](SKILL.md).

## License

Released under the [MIT License](LICENSE).
